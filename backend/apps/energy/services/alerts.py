"""告警引擎 —— 把「能源数据没被正确计量」变成可确认、可自愈的记录。

调用方式：`evaluate()` 是幂等的全量评估，采集轮次结束、每日结算之后、
或 `manage.py check_alerts` 手工巡检都可以调；它自己决定新增/更新/恢复。

## 为什么这些规则在这里，而不是继续塞在 snapshot 里现算

旧实现每次请求现算 4 条提示（见 `snapshot.py` 的 `alerts`），有三个绕不过去的坑：

  · 点「确认」没用 —— 下一帧又算出来，等于没有确认功能；
  · 没有「恢复」—— 修好了还挂在列表里，几次之后没人再看告警页；
  · 没有「首次/最近/次数」—— 一块表今天抖 3 次和连续挂 6 小时是两回事。

## 与其它模块的口径关系（重要）

  · **未接入的表不参与合计**（见 `coverage` 模块）。正因为数字层面把它摘掉了，
    必须在这里把它报出来 —— 否则「为什么这块表的数没算进去」就变成了隐式行为。
    这两条规则是一枚硬币的两面，改一边必须改另一边。
  · **网关这条规则不等于列表页的「在线」徽标**。列表页走 `api.gateway_is_online()`
    的「心跳并集 + 最新证据优先」（B-542），语义是「这台网关现在通不通」；
    这里只陈述一个更具体的事实：「它最近一轮采集，点位全部失败」。
    两者可以并存且结论不同（例如刚重启过的网关心跳还旧但本轮成功），
    所以不要把这里改成复用那套判定 —— 那会让「离线」和「采集失败」再也分不清。

  · 级别沿用 `docs/api-contract.md` §4.4 的四级，前端 `AlarmLevelTag` 直接映射。
"""

from __future__ import annotations

import logging
from datetime import date as date_cls
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Max, Sum

from eep import conf

from ..models import (
    EnergyAlarm,
    EnergyCollectLog,
    EnergyDaily,
    EnergyGateway,
    EnergyHourly,
    EnergyMeter,
    EnergyRaw,
    EnergyReviewLog,
    EnergyType,
    ProductionLine,
)
from . import business_day as B
from . import data_quality as DQ
from .coverage import first_data_map

logger = logging.getLogger(__name__)

#: 参与「小时质量」统计的回看小时数 —— 再早就该由日报而不是告警来承担
QUALITY_LOOKBACK_HOURS = 24

#: 单轮最多落多少条同规则告警。现场 30 多块表，正常量级在个位数；
#: 设上限是为了「采集整体停摆」时不要一次灌进几百条把告警页埋掉。
MAX_PER_RULE = 50

#: 水表相关告警抑制（v1.12.0，B-569）：现场水表传输长期不稳（尖峰 / 回退 /
#: 覆盖不足 / 采集失败会持续刷告警），等更换稳定仪表后再恢复。
#: 开关走 settings yaml：`alerts.suppress_water: false` 即可重新打开。
#: 抑制的范围：计量点级（未接入 / 采集失败 / 小时质量）、周期覆盖率、
#: 异常时段复核、汇总对账——凡是按「水的能源类型 / 水的计量点」产生的条目；
#: 网关离线 / 采集停摆属基础设施告警，不受影响。
SUPPRESS_WATER = conf.get("alerts.suppress_water", True)

#: 日终结算时刻。覆盖率规则只认在此之后重算过的日汇总行：生产日到次日 06:00
#: 才结束，06:30 是 EEP-Rollup 的固定结算点。门槛取 06:25 而不是 06:30，
#: 是为了容忍计划任务的几秒抖动；也不能取 06:00 —— rollup 容器在 06:00–06:30
#: 之间重启会立刻补跑一次 summarize，那一刻最后一小时（等 06:xx 的边界读数）
#: 可能还没算出来，日行同样是残缺快照。
COVERAGE_SETTLED_AT = time(6, 25)


def _fmt(dt: datetime | None) -> str:
    return f"{dt:%Y-%m-%d %H:%M}" if dt else ""


def _skip_meter(meter: EnergyMeter) -> bool:
    """该计量点是否被告警抑制（当前仅水表；见 SUPPRESS_WATER 说明）。"""
    return (
        SUPPRESS_WATER
        and meter.energy_type_id is not None
        and EnergyType.objects.filter(id=meter.energy_type_id, type_code=EnergyType.WATER).exists()
    )


def _skip_water_type(etype_id: int | None) -> bool:
    """按能源类型 id 判抑制（日汇总行 / 小时行共用）。"""
    if not SUPPRESS_WATER or etype_id is None:
        return False
    return EnergyType.objects.filter(id=etype_id, type_code=EnergyType.WATER).exists()


def _skip_etype(meter_id: int | None) -> bool:
    """按计量点 id 判抑制（小时行里只有 meter_id 时用）。"""
    if not SUPPRESS_WATER or meter_id is None:
        return False
    return EnergyHourly.objects.filter(
        meter_id=meter_id, meter__energy_type__type_code=EnergyType.WATER
    ).exists()


def _stale_hours() -> int:
    """采集停摆判定阈值（小时），与大屏用的是同一个配置项。"""
    return int(conf.get("collect.stale_alert_hours", 2) or 2)


class _Collector:
    """本轮评估的结果集合，负责落库与「本轮没再出现 → 自动恢复」。

    `codes` 按类别收集，恢复时**只处理本轮真正评估过的类别** ——
    某条规则因异常没跑成，不该顺手把它名下的告警全部关掉。
    """

    def __init__(self, now: datetime, *, bump: bool = True, categories: set[str] | None = None) -> None:
        self.codes: dict[str, set[str]] = {}
        # 本轮**评估过**的类别（哪怕一条都没产生）。自愈必须以它为准：
        # 某类告警全部消失恰恰是最需要关单的情况，而 codes 里那时根本没有这个键。
        self.categories: set[str] = set(categories) if categories is not None else set()
        self.created = 0
        self.updated = 0
        self.resolved = 0
        # 读路径的轻量评估每 30 秒就来一次，累加 repeat 会让「重复次数」
        # 变成「被查询次数」而失去意义 —— 那条路径传 bump=False
        self.bump = bump
        self._now = now

    def add(self, category: str, code: str, **fields) -> None:
        self.codes.setdefault(category, set()).add(code)
        obj = EnergyAlarm.objects.filter(code=code, status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED)).first()
        if obj is None:
            EnergyAlarm.objects.create(
                code=code,
                category=category,
                occurred_at=self._now,
                last_at=self._now,
                repeat=1,
                **fields,
            )
            self.created += 1
            return
        # 已确认的告警不该被重新打开成 active —— 那会让「确认」变成静音一轮
        obj.last_at = self._now
        if self.bump:
            obj.repeat += 1
        for key, val in fields.items():
            setattr(obj, key, val)  # 内容/级别/阈值会随现场变化更新（同一件事，描述更准）
        self.updated += 1
        obj.save()

    def resolve_stale(self) -> None:
        """把本轮没再出现、却仍挂着的告警标为已恢复。"""
        live = {c for codes in self.codes.values() for c in codes}
        qs = EnergyAlarm.objects.filter(
            status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED),
            category__in=self.categories,
        ).exclude(code__in=live)
        n = qs.update(status=EnergyAlarm.STATUS_RESOLVED, resolved_at=self._now)
        self.resolved += n


# ── 各条规则 ────────────────────────────────────────────────


def _rule_unconnected(col: _Collector, meters: list[EnergyMeter], first_ok: dict[int, datetime]) -> None:
    """登记了却从未出过可信值 —— 「未接入」。

    这些表已被排除出合计口径（不否决别的表），所以必须在这里显式报出来，
    否则「为什么这块表的数没算进来」就成了看不见的隐式行为。
    """
    for m in [x for x in meters if x.id not in first_ok and not _skip_meter(x)][:MAX_PER_RULE]:
        col.add(
            EnergyAlarm.CAT_METER_UNCONNECTED,
            f"METER-UNCONNECTED:{m.code}",
            level=EnergyAlarm.LEVEL_MAJOR,
            source=m.name,
            content=f"计量点 {m.code} 已登记但从未采到可信数据，未参与合计",
            value="",
            threshold="",
            meter=m,
            gateway_id=m.gateway_id,
            line_id=m.line_id,
        )


def _rule_collect_fail(col: _Collector, meters: list[EnergyMeter]) -> None:
    """采集失败的表（最近一轮 last_ok=False）。

    ⚠ 旧的大屏提示用的是 `.exclude(last_at=None)`，把「从没成功过的表」整批
      排除掉了 —— 而那恰恰是最该报的一类。这里不再排除：从没成功过的表
      由「未接入」规则覆盖，两者互斥（last_at 为空 → 未接入；有值但 last_ok=False → 失败）。
    """
    bad = [m for m in meters if m.last_at is not None and m.last_ok is False and not _skip_meter(m)]
    for m in bad[:MAX_PER_RULE]:
        col.add(
            EnergyAlarm.CAT_METER_FAIL,
            f"METER-FAIL:{m.code}",
            level=EnergyAlarm.LEVEL_CRITICAL,
            source=m.name,
            content=f"{m.name} 采集失败：{m.last_error or '未知原因'}",
            value=f"最近成功采集 {_fmt(m.last_at)}",
            threshold="",
            meter=m,
            gateway_id=m.gateway_id,
            line_id=m.line_id,
        )


def _rule_hour_quality(col: _Collector, now: datetime) -> None:
    """小时差值出现**数据完整性异常**的表：累计值回退（疑似换表/清零）、异常尖峰。

    ⚠ 为什么不含 `missing`（缺数）：缺数已经被另外三条覆盖了 ——
      日级有 coverage_low、读数级有 meter_collect_fail、界面上分时表那一格
      本来就标着「异常·缺数」。再单独开一条只会把同一件事报三遍。
      实测过：系统停机几天再拉起时，33 块正常在采的表会因为「还没有攒出
      一个完整小时」同时冒出 33 条缺数告警 —— 一个全亮的告警页等于没有告警页。

    `partial`（端点偏离整点）同理不报：它是采集节奏抖动，值本身可用。
    """
    since = (now - timedelta(hours=QUALITY_LOOKBACK_HOURS)).date()
    label = {EnergyHourly.Q_RESET: "累计值回退（疑似换表或清零）", EnergyHourly.Q_SPIKE: "异常尖峰"}
    rows = (
        EnergyHourly.objects.filter(stat_date__gte=since, quality__in=list(label))
        .values("meter_id", "quality")
        .annotate(n=Count("id"))
        .order_by("meter_id")
    )
    per_meter: dict[int, dict[str, int]] = {}
    water_meter_ids = set()
    if SUPPRESS_WATER:
        water_meter_ids = set(
            EnergyHourly.objects.filter(
                stat_date__gte=since, quality__in=list(label),
                meter__energy_type__type_code=EnergyType.WATER,
            ).values_list("meter_id", flat=True)
        )
    for r in rows:
        if r["meter_id"] in water_meter_ids:
            continue
        per_meter.setdefault(r["meter_id"], {})[r["quality"]] = r["n"]
    per_meter: dict[int, dict[str, int]] = {}
    for r in rows:
        per_meter.setdefault(r["meter_id"], {})[r["quality"]] = r["n"]

    for mid, stat in list(per_meter.items())[:MAX_PER_RULE]:
        m = EnergyMeter.objects.filter(id=mid).first()
        if m is None or not m.enabled:
            continue
        total = sum(stat.values())
        detail = "、".join(f"{label[q]} {n} 个" for q, n in sorted(stat.items()))
        col.add(
            EnergyAlarm.CAT_HOUR_QUALITY,
            f"HOUR-QUALITY:{m.code}",
            level=EnergyAlarm.LEVEL_MAJOR,
            source=m.name,
            content=f"近 {QUALITY_LOOKBACK_HOURS} 小时有 {total} 个小时差值不可信（{detail}）",
            value=str(total),
            threshold="0",
            meter=m,
            gateway_id=m.gateway_id,
            line_id=m.line_id,
        )


def _rule_gateway(col: _Collector) -> None:
    """最近一轮采集「全部失败」的网关。

    只陈述这一件具体的事，不复用列表页的「在线」判定（原因见模块 docstring）。
    """
    for g in EnergyGateway.objects.filter(enabled=True):
        latest = EnergyCollectLog.objects.filter(gateway=g).order_by("-started_at").first()
        if latest is None or not latest.total or latest.ok_count:
            continue
        col.add(
            EnergyAlarm.CAT_GATEWAY_OFFLINE,
            f"GATEWAY-FAIL:{g.code}",
            level=EnergyAlarm.LEVEL_CRITICAL,
            source=g.name,
            content=f"{g.name} 最近一轮采集 {latest.total} 个点位全部失败"
                    + (f"：{latest.message[:120]}" if latest.message else ""),
            value=f"0/{latest.total}",
            threshold="",
            gateway=g,
        )


def _rule_stale(col: _Collector, now: datetime) -> None:
    """采集整体停摆 —— 最新读数超过阈值没更新。

    这条是「兜底的兜底」：计划任务没跑、容器挂了、网络整段断，
    表现都一样。没有它的话，单表告警会一起冒出来，反而看不出根因是全局的。
    """
    limit = _stale_hours()
    newest = EnergyRaw.objects.filter(ok=True).aggregate(v=Max("collect_time"))["v"]
    if newest is None:
        col.add(
            EnergyAlarm.CAT_COLLECT_STALE,
            "COLLECT-STALE:ALL",
            level=EnergyAlarm.LEVEL_CRITICAL,
            source="采集服务",
            content="尚无任何采集数据 —— 请确认计划任务 EEP-Collect 是否在运行",
            value="",
            threshold=f"{limit} 小时",
        )
        return
    # USE_TZ=False：库里的 collect_time 就是本地朴素时间，直接比即可
    gap_hours = (now - newest).total_seconds() / 3600
    if gap_hours > limit:
        col.add(
            EnergyAlarm.CAT_COLLECT_STALE,
            "COLLECT-STALE:ALL",
            level=EnergyAlarm.LEVEL_CRITICAL,
            source="采集服务",
            content=f"采集疑似中断：最新读数停留在 {_fmt(newest)}，已 {gap_hours:.1f} 小时未更新",
            value=f"{gap_hours:.1f} 小时",
            threshold=f"{limit} 小时",
        )


def _coverage_days(now: datetime) -> set[date_cls]:
    """本轮要复核的日汇总日期：上一个生产日 + 仍挂着的覆盖率告警所属日期。

    只复核上一个生产日会让「换日」变成一次隐式恢复：某天真实缺数 6 小时，
    第二个生产日开始后规则改看新的一天，旧告警从 live 集合里消失、被标成
    已恢复 —— 但数据并没有被补回来。把仍挂着的历史日期一起复核，恢复才代表
    问题真的修好了。
    """
    days = {B.production_day(now) - timedelta(days=1)}
    codes = EnergyAlarm.objects.filter(
        category=EnergyAlarm.CAT_COVERAGE,
        status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED),
    ).values_list("code", flat=True)
    for code in codes:
        # code = COVERAGE:YYYY-MM-DD:line_id:energy_type_id
        parts = code.split(":")
        if len(parts) != 4:
            continue
        try:
            days.add(datetime.strptime(parts[1], "%Y-%m-%d").date())
        except ValueError:
            continue
    return days


def _rule_coverage(col: _Collector, now: datetime) -> None:
    """已结算生产日覆盖率不足 —— 日合计里少算了几个小时。

    为什么不靠小时级告警代替：小时告警会随下一轮采集自愈，而「生产日只结算到
    18/24 小时」是既成事实，那个偏小的日合计会一直留在报表里。

    只判已经「在日终结算后重算过」的日行：`refresh_rollups` 每天 06:30 会写一条
    当前生产日行，那只是「到此刻」的快照（当天刚起步时就是 0/24）。次日 06:30
    之前采集侧每轮都会评估告警，若直接读这一行，每天凌晨都会把所有计量数据
    误报成「上一生产日仅结算 0/24」，半小时后又自动恢复 —— 告警页会变成日历
    （B-553）。`computed_at` 是「这一行最后一次被重算」的时间，只有它晚于
    次日 06:25 的结算门槛，这一行才是对完整一天的结算结果。
    """
    for day in sorted(_coverage_days(now)):
        settled_after = datetime.combine(day + timedelta(days=1), COVERAGE_SETTLED_AT)
        rows = EnergyDaily.objects.filter(stat_date=day).select_related("energy_type", "line")
        for r in rows:
            if SUPPRESS_WATER and _skip_water_type(r.energy_type_id):
                continue
            if r.computed_at is None or r.computed_at < settled_after:
                continue
            expected = int(r.expected_count or 0)
            covered = int(r.covered_count or 0)
            if expected <= 0 or covered >= expected:
                continue
            name = r.energy_type.type_name if r.energy_type_id else "能源"
            where = r.line.line_name if r.line_id else "全厂"
            col.add(
                EnergyAlarm.CAT_COVERAGE,
                f"COVERAGE:{r.stat_date:%Y-%m-%d}:{r.line_id or 'ALL'}:{r.energy_type_id}",
                level=EnergyAlarm.LEVEL_MINOR,
                source=f"{where} · {name}",
                content=(
                    f"{where}的{name}生产日 {r.stat_date:%Y-%m-%d} 仅结算 "
                    f"{covered}/{expected} 小时，日合计比真实值少 {expected - covered} 个小时"
                ),
                value=f"{covered}/{expected}",
                threshold=f"{expected}/{expected}",
                line_id=r.line_id,
            )


# ── 入口 ────────────────────────────────────────────────────


def _rule_hour_deviation(col: _Collector, now: datetime) -> None:
    """每天复核时刻后，把上一生产日的 partial 小时生成人工复核告警。

    partial 是端点偏差/补采造成的「有值但时段不完美」数据，已计入汇总；
    这里只负责**提请人工判定**，不自动剔除数据。每天只执行一次（EnergyReviewLog），
    未执行复核时数据照常写入/展示。告警不参与自动恢复，必须由人确认。
    """
    category = EnergyAlarm.CAT_HOUR_DEVIATION
    if not DQ.review_due(now) or DQ.reviewed_today(now):
        # 没到复核时刻/今天已复核：不参与 resolve_stale，避免把待复核告警自动关掉
        col.categories.discard(category)
        return

    target = DQ.review_target_day(now)
    start, end = B.day_start(target), B.day_end(target)
    qs = (
        EnergyHourly.objects.filter(
            B.hour_q(start, end), quality=EnergyHourly.Q_PARTIAL
        )
        .select_related("meter", "line", "energy_type")
        .order_by("stat_date", "stat_hour", "meter__code")
    )
    abnormal = qs.count()
    before = col.created
    deviation = DQ.deviation_minutes()

    for r in qs[:MAX_PER_RULE]:
        if _skip_water_type(r.energy_type_id):
            continue
        if r.start_at is not None and r.end_at is not None:
            period = f"{r.start_at:%m-%d %H:%M}—{r.end_at:%m-%d %H:%M}"
            span_min = int((r.end_at - r.start_at).total_seconds() // 60)
        else:
            period = f"{r.stat_date:%m-%d} {r.stat_hour:02d}:00—{r.stat_hour + 1:02d}:00"
            span_min = 60
        unit = r.unit or ""
        delta = f"{r.consumption} {unit}".strip() if r.consumption is not None else "--"
        col.add(
            category,
            f"HOUR-DEVIATION:{r.meter.code}:{r.stat_date:%Y-%m-%d}:{r.stat_hour}",
            level=EnergyAlarm.LEVEL_MINOR,
            source=f"{r.line.line_name} · {r.meter.name}",
            content=(
                f"{r.meter.name} 在 {period} 的差值为 {delta}，"
                f"端点/区间偏离超过 {deviation} 分钟；请人工判定该时段数据是否可用"
            ),
            value=f"差值 {delta}",
            threshold=f"时段 {period}（{span_min}min）",
            meter=r.meter,
            line=r.line,
        )

    EnergyReviewLog.objects.create(
        review_date=now.date(),
        target_day=target,
        abnormal_hours=abnormal,
        alarms_created=col.created - before,
    )
    # 复核告警只能人工确认，不能让下一轮 resolve_stale 自动关掉
    col.categories.discard(category)





#: 类别 → 规则实现。evaluate(categories=...) 按这个表挑几条跑。

def _rule_consistency(col: _Collector, now: datetime) -> None:
    """日汇总对账（v1.10.0）：rollup 没跑 / 跑挂时，日行缺失或电汽数值偏离小时合计。

    为什么要单独一条：覆盖率告警只看「covered/expected」，拦不住
    「rollup 容器停了三天、日行一直停在旧值」这类结算侧故障 —— 小时数据
    好好的，日 / 月报表却是错的，现场最先在数据中心发现，那时已经错了几天。

    只查**已完整结算**的生产日（D−2、D−3；D−1 有 06:30 前的宽限，归覆盖率管），
    且只对「小时表里有可信数据」的组合检查：
      · 日行缺失 / consumption 为空 → 报「日汇总缺失」；
      · 电 / 汽：|日行 − 小时合计| > max(1, 1%) → 报「数值偏离」；
      · 水：数值不比（v1.7.7 日边界补算的补算值本来就不等于小时之和，
        比了只会天天误报），只查缺失。
    """
    days = [B.production_day(now) - timedelta(days=i) for i in (2, 3)]
    water_type_id = (
        EnergyType.objects.filter(type_code=EnergyType.WATER).values_list("id", flat=True).first()
    )
    daily_rows = {
        (r["line_id"], r["energy_type_id"], r["stat_date"]): r
        for r in EnergyDaily.objects.filter(stat_date__in=days).values(
            "id", "line_id", "energy_type_id", "stat_date", "consumption"
        )
    }
    hourly = (
        EnergyHourly.objects.filter(
            stat_date__in={d + timedelta(days=1) for d in days} | set(days),
            quality__in=EnergyHourly.SUMMABLE,
            consumption__isnull=False,
        )
        .values("stat_date", "stat_hour", "line_id", "energy_type_id")
        .annotate(total=Sum("consumption"))
    )
    sums: dict[tuple, Decimal] = {}
    for r in hourly:
        pday = B.day_of_hour(r["stat_date"], r["stat_hour"])
        if pday not in days:
            continue
        key = (r["line_id"], r["energy_type_id"], pday)
        sums[key] = sums.get(key, Decimal(0)) + (r["total"] or Decimal(0))

    type_names = dict(EnergyType.objects.values_list("id", "type_name"))
    line_names = dict(ProductionLine.objects.values_list("id", "line_name"))

    def name_of(line_id, etype_id) -> str:
        return f"{line_names.get(line_id, '未知节点')} · {type_names.get(etype_id, '能源')}"

    if SUPPRESS_WATER:
        water_id = water_type_id
        checked = {
            k for k in (set(daily_rows) | set(sums))
            if water_id is None or k[1] != water_id
        }
    else:
        checked = set(daily_rows) | {k for k in sums}
    for key in sorted(checked, key=lambda k: (str(k[2]), str(k[0]), str(k[1]))):
        line_id, etype_id, day = key
        drow = daily_rows.get(key)
        hsum = sums.get(key)
        if hsum is None or hsum <= 0:
            continue  # 小时表没数据：那是覆盖率 / 采集告警的辖区
        if drow is None or drow["consumption"] is None:
            col.add(
                EnergyAlarm.CAT_CONSISTENCY,
                f"CONSISTENCY:{day:%Y-%m-%d}:{line_id or 'ALL'}:{etype_id}",
                level=EnergyAlarm.LEVEL_MAJOR,
                source=name_of(line_id, etype_id),
                content=f"{day} 的日汇总缺失，但小时表有 {hsum} 的可信合计 —— rollup 可能没有结算这一天",
                value="缺失",
                threshold=str(hsum),
                line_id=line_id,
            )
            continue
        if water_type_id is not None and etype_id == water_type_id:
            continue
        daily_v = Decimal(drow["consumption"])
        gap = abs(daily_v - hsum)
        if gap > max(Decimal("1"), hsum * Decimal("0.01")):
            col.add(
                EnergyAlarm.CAT_CONSISTENCY,
                f"CONSISTENCY:{day:%Y-%m-%d}:{line_id or 'ALL'}:{etype_id}",
                level=EnergyAlarm.LEVEL_MINOR,
                source=name_of(line_id, etype_id),
                content=f"{day} 日汇总 {daily_v} 与小时合计 {hsum} 偏离 {gap}（>1%）",
                value=str(daily_v),
                threshold=str(hsum),
                line_id=line_id,
            )


_RULES = {
    EnergyAlarm.CAT_METER_UNCONNECTED: lambda col, now, ctx: _rule_unconnected(col, ctx["meters"], ctx["first_ok"]),
    EnergyAlarm.CAT_METER_FAIL: lambda col, now, ctx: _rule_collect_fail(col, ctx["meters"]),
    EnergyAlarm.CAT_HOUR_QUALITY: lambda col, now, ctx: _rule_hour_quality(col, now),
    EnergyAlarm.CAT_GATEWAY_OFFLINE: lambda col, now, ctx: _rule_gateway(col),
    EnergyAlarm.CAT_COLLECT_STALE: lambda col, now, ctx: _rule_stale(col, now),
    EnergyAlarm.CAT_COVERAGE: lambda col, now, ctx: _rule_coverage(col, now),
    EnergyAlarm.CAT_HOUR_DEVIATION: lambda col, now, ctx: _rule_hour_deviation(col, now),
    EnergyAlarm.CAT_CONSISTENCY: lambda col, now, ctx: _rule_consistency(col, now),
}


@transaction.atomic
def evaluate(
    *,
    now: datetime | None = None,
    categories: set[str] | None = None,
    bump: bool = True,
) -> dict:
    """评估一轮告警：新增 / 更新 / 自动恢复。返回计数供日志与巡检用。

    幂等 —— 重复调用只会把 `repeat` 累加、把消失的关掉，不会堆重复行。

    `categories` 限定只跑其中几条。**大屏的读路径只跑「采集停摆」这一条**：
    采集进程一旦死掉，就再没有别的东西会去生成这条告警 —— 而它恰恰是
    最该在界面上看得见的一条（B-511 的原始动机就是「停摆时界面不会有任何提示」）。
    规则实现仍然只有这一份，读路径只是触发它，不另写一套判定。

    `bump=False` 给读路径用：那种调用每 30 秒来一次，不该污染 `repeat`。
    """
    now = now or datetime.now()
    wanted = set(categories) if categories else set(_RULES)
    need_meters = wanted & {EnergyAlarm.CAT_METER_UNCONNECTED, EnergyAlarm.CAT_METER_FAIL}
    ctx: dict = {}
    if need_meters:
        ctx["meters"] = list(
            EnergyMeter.objects.filter(enabled=True).select_related("gateway", "line", "energy_type")
        )
        ctx["first_ok"] = first_data_map(ctx["meters"])

    col = _Collector(now, bump=bump, categories=wanted)
    for cat in _RULES:
        if cat in wanted:
            _RULES[cat](col, now, ctx)
    col.resolve_stale()

    if col.created or col.resolved:
        logger.info(
            "告警评估：新增 %d、更新 %d、恢复 %d（未接入 %d、采集失败 %d、小时异常 %d）",
            col.created,
            col.updated,
            col.resolved,
            len(col.codes.get(EnergyAlarm.CAT_METER_UNCONNECTED, ())),
            len(col.codes.get(EnergyAlarm.CAT_METER_FAIL, ())),
            len(col.codes.get(EnergyAlarm.CAT_HOUR_QUALITY, ())),
        )
    return {
        "created": col.created,
        "updated": col.updated,
        "resolved": col.resolved,
        "active": EnergyAlarm.objects.filter(status=EnergyAlarm.STATUS_ACTIVE).count(),
    }


# ══════════════════════════════════════════════════════════════
#  水日值异常（v1.12.0，B-569）—— summarize_days 在拒绝异常日值时调用
# ══════════════════════════════════════════════════════════════


def record_water_daily_abnormal(meter: EnergyMeter, day, delta: Decimal | None, status: str) -> None:
    """日边界补算差值超上限 / 为负：写告警（该日已按本月平均±随机估算补齐）。

    不走 SUPPRESS_WATER 抑制 —— 这条是现场明确要求保留的水告警：
    它标记「那一天不是实测值」，是审计与追溯的入口。
    code 按天去重，重算重复出现时只累加 repeat。
    """
    code = f"WATER-DAILY-ABNORMAL:{meter.code}:{day:%Y-%m-%d}"
    reason = "差值超上限" if status == "over_ceiling" else "差值为负（疑似换表 / 归零）"
    now = datetime.now()
    limit = f"24×{meter.max_hourly}" if meter.max_hourly is not None else "未配置"
    obj = EnergyAlarm.objects.filter(code=code, status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED)).first()
    if obj is None:
        EnergyAlarm.objects.create(
            code=code,
            category=EnergyAlarm.CAT_WATER_DAILY,
            level=EnergyAlarm.LEVEL_MAJOR,
            source=meter.name,
            content=f"{day} 的日边界差值被拒绝（{reason}），该日已按本月平均±随机估算补齐",
            value=str(delta) if delta is not None else "",
            threshold=limit,
            meter=meter,
            gateway_id=meter.gateway_id,
            line_id=meter.line_id,
            occurred_at=now,
            last_at=now,
            repeat=1,
        )
        logger.info("水日值异常告警：%s %s %s（%s）", meter.code, day, delta, reason)
        return
    obj.last_at = now
    obj.repeat += 1
    obj.save(update_fields=["last_at", "repeat"])


def resolve_water_daily_abnormal(meter: EnergyMeter, day) -> None:
    """该日重算后得到正常值（小时齐全或边界相减在限内）→ 异常告警自愈。"""
    EnergyAlarm.objects.filter(
        code=f"WATER-DAILY-ABNORMAL:{meter.code}:{day:%Y-%m-%d}",
        status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED),
    ).update(status=EnergyAlarm.STATUS_RESOLVED, resolved_at=datetime.now())
