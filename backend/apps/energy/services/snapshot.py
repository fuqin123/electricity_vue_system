"""把数据库里的小时用量 / 小时产量组装成前端契约结构
（`frontend/packages/shared/src/types.ts`）。

原则：
  · **产量**优先读 `ProductionHourly`（产量侧接入后自动生效）。
    当前产量侧未改造，表里只有 `source=demo` 的占位 → 接口一律返回 **null**
    （v1.2.1 起占位统一为 null：0 会被读成「确实没产出」，与「还没接数据」是两回事），
    并且**不把它当作真实产量**（不据此判定停机、不算单位电耗）。
    绝不拿电量反推产量。
  · **缺数就是缺数**：某个小时任何一块表缺数据，该小时的产线合计就返回 null，
    而不是「有几块算几块」的偏小值。宁可空一格，也不要一个偏低的数被当成真实用电。
  · **日 / 月 / 年一律读 `eep_period_summary`**（与后台读同一张表）——
    这是保证「大屏与后台数字完全一致」的关键。表里缺行时才退化为现场现算。
  · 电量展示口径：**一律保留 3 位小数**（`round_kwh`，v1.8.5 起）。
    旧规则「≥20 取整」与后台表格的 1 位小数永远差 0.x，两边逐格核对必然被当成对不上。

查历史日期（接口带 `?date=`）时调用方必须传 `closed=True`：
这一天已经过完，24 个小时全部按聚合表结算，不能留一个「进行中」的实时窗口（B-522）。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date as date_cls
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Max, Sum

from eep import conf

from ..models import (
    EnergyAlarm,
    EnergyHourly,
    EnergyMeter,
    EnergyRaw,
    EnergyType,
    PeriodSummary,
    ProductionCaseHourly,
    ProductionHourly,
    ProductionLine,
)
from .aggregate import current_hour_usage
# 用具体函数名导入而不是 `from . import alerts`：本模块下面有个局部变量就叫
# alerts（大屏的告警条列表），会把模块名遮掉 —— 报 'list' object has no attribute
from .alerts import evaluate as evaluate_alerts
from .coverage import Q_UNCONNECTED, expected_ids, first_data_map
from . import business_day as B
from . import standards as STD
from . import summary as S

logger = logging.getLogger(__name__)

#: 与前端 HourPoint 对齐的「未采集 / 未来时段」占位
NULL = None

#: 演示占位不算真实产量（见 ingest_production 的说明）
DEMO_SOURCES = (ProductionHourly.SOURCE_DEMO, ProductionHourly.SOURCE_NONE)


def round_kwh(value: Decimal | None) -> float | None:
    """电量展示口径：**统一保留 3 位小数**（v1.8.5 起；原 1 位，B-524）。

    大屏与后台必须同源同精度，否则两边逐格核对时每一行都差 0.x，
    真正的问题（缺数、结算延迟）反而被这种纯显示差异淹掉。
    """
    if value is None:
        return None
    return round(float(value), 3)


def round_any(value: Decimal | None, digits: int = 3) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


class HourCell:
    """一个「小时 × 一组计量点」的电量聚合单元格。"""

    __slots__ = ("value", "quality", "future", "partial", "progress")

    def __init__(
        self,
        value: Decimal | None,
        quality: str,
        *,
        future: bool = False,
        partial: bool = False,
        progress: float | None = None,
    ):
        self.value = value
        self.quality = quality
        self.future = future
        self.partial = partial
        self.progress = progress


def hourly_cells(
    meters: list[EnergyMeter], day: date_cls, now: datetime | None = None, *, closed: bool = False
) -> dict[int, HourCell]:
    """算出生产日 `day`（06:00—次日 06:00）的 24 格小时用量。

    返回字典的键是**生产日序号 0—23**（0 = 当天 06:00，23 = 次日 05:00），
    不是自然时钟小时。区分的三种情况：
      · 已经过去的整点：读 EnergyHourly（聚合任务的产物）
      · 正在进行的小时：用「最新读数 − 上小时末读数」给参考值，标 partial + progress
      · 还没到的时段：value = null、future = true（前端画虚线，**绝不补 0**）

    `closed=True` 表示**这个生产日已经整日结束**（大屏/后台在查历史日期）。
    此时 24 个小时全部走聚合表，既没有「进行中」也没有「计划」。

    ⚠ 「这一天是否已经结束」必须由调用方显式传（B-522）：不能从时间戳反推，
    否则历史日的最后一格会被误判成「进行中」并改走实时窗口。
    """
    now = now or datetime.now()
    meters = list(meters)
    cells: dict[int, HourCell] = {}
    current_day = B.production_day(now)
    is_current = day == current_day
    ongoing = B.hour_index_at(day, now) if (is_current and not closed) else None

    # 「登记了但从未接线」的表没有否决权（口径与 ranges._hour_matrix 同源，
    # 见 coverage 模块）。不这么处理时，一块未接入的水表会让它所在组的
    # 24 格全部变 None —— 大屏水/汽整条断掉，混组时连电一起断。
    first_ok = first_data_map(meters) if meters else {}
    connected = [m for m in meters if m.id in first_ok]

    if not connected:
        # 有登记但一块都没接入过 → unconnected（区别于「查了但没有表」的 missing）
        return {
            i: HourCell(
                None,
                Q_UNCONNECTED if meters else EnergyHourly.Q_MISSING,
                future=(ongoing is not None and i > ongoing),
            )
            for i in range(24)
        }

    rows = EnergyHourly.objects.filter(
        meter__in=connected, stat_date__in=(day, day + timedelta(days=1))
    )
    grouped: dict[tuple[date_cls, int], list[EnergyHourly]] = defaultdict(list)
    for row in rows:
        if B.hour_index(day, row.stat_date, row.stat_hour) is not None:
            grouped[(row.stat_date, row.stat_hour)].append(row)

    for i in range(24):
        bucket = B.hour_bucket(day, i)
        if closed:
            cells[i] = _finished_hour_cell(connected, grouped.get(bucket, []), first_ok, bucket)
            continue
        if day > current_day:
            cells[i] = HourCell(None, "future", future=True)
            continue
        if is_current and ongoing is not None:
            if i > ongoing:
                cells[i] = HourCell(None, "future", future=True)
                continue
            if i == ongoing:
                cells[i] = _current_hour_cell(connected, now)
                continue
        cells[i] = _finished_hour_cell(connected, grouped.get(bucket, []), first_ok, bucket)

    return cells


def _finished_hour_cell(
    meters: list[EnergyMeter],
    rows: list[EnergyHourly],
    first_ok: dict[int, datetime] | None = None,
    bucket: tuple[date_cls, int] | None = None,
) -> HourCell:
    """一格的合计与质量。`meters` 必须是已接入的表，`rows` 是本小时的行。

    应有集合按小时算：中途才接入的表不该否决它接入之前的小时，
    否则新装一块表会让历史图表整体倒退。
    """
    if first_ok and bucket:
        exp = expected_ids(first_ok, meters, bucket)
        meters = [m for m in meters if m.id in exp]
    if not meters:
        # 这一格比组里任何表的接入时刻都早
        return HourCell(None, Q_UNCONNECTED)

    if not rows:
        return HourCell(None, EnergyHourly.Q_MISSING)

    if len(rows) < len(meters):
        # 有表没算出结果（比如聚合任务还没跑这个小时）→ 整个小时按缺数处理
        return HourCell(None, EnergyHourly.Q_MISSING)

    bad = [r for r in rows if r.quality in (EnergyHourly.Q_MISSING, EnergyHourly.Q_RESET)]
    if bad:
        # 任何一块表缺数/换表，合计就不成立 —— 不返回偏小的值
        return HourCell(None, bad[0].quality)

    usable = [r for r in rows if r.quality in EnergyHourly.SUMMABLE]
    if not usable:
        # ⚠ 一块表都没给出可计入值（全是 spike）时，合计必须是 None。
        #   宁可显示 `--`，也不要给一个看着正常的 0。
        return HourCell(None, EnergyHourly.Q_PARTIAL, partial=True)
    total = sum((r.consumption or Decimal(0) for r in usable), Decimal(0))
    # partial 行保留数值（现场要求不丢 5/10 分钟偏差的数据），但仍标成 partial
    partial = len(usable) != len(rows) or any(
        r.quality == EnergyHourly.Q_PARTIAL for r in usable
    )
    return HourCell(total, EnergyHourly.Q_PARTIAL if partial else EnergyHourly.Q_OK, partial=partial)


def _current_hour_cell(meters: list[EnergyMeter], now: datetime) -> HourCell:
    """进行中的小时：取各表参考值之和，并带上实际覆盖的占比。

    ⚠ progress 必须取各表算出来的值，**不能**用「本小时已过时间占比」：
    刚部署或采集中断后，参考值的基线是本小时的第一条读数，
    这时它只覆盖了很短的窗口，用「已过时间占比」会让人以为这是整小时的平均水平
    （曾经这么错过，现场看到 41 分钟用了 0.8 kWh 会以为产线停了）。
    """
    total = Decimal(0)
    got = 0
    best_progress: float | None = None
    for meter in meters:
        res = current_hour_usage(meter, now)
        if res and res.get("usage") is not None:
            total += res["usage"]
            got += 1
            if res.get("progress") is not None:
                best_progress = max(best_progress or 0.0, float(res["progress"]))

    if got == 0:
        return HourCell(None, EnergyHourly.Q_MISSING, partial=True, progress=best_progress)
    return HourCell(total, EnergyHourly.Q_PARTIAL, partial=True, progress=best_progress)


# ══════════════════════════════════════════════════════════════
#  产量（第二条腿）
# ══════════════════════════════════════════════════════════════


class ProdInfo:
    """某线某天的产量信息。

    `real` 为 False 表示**没有真实产量数据源**（表里只有演示占位或干脆没有），
    此时接口一律给 0，并且不据此判定停机、不算单位电耗。
    """

    __slots__ = ("by_hour", "real", "source", "quality")

    def __init__(self, by_hour: dict[int, Decimal | None], real: bool, source: str, quality: str):
        self.by_hour = by_hour
        self.real = real
        self.source = source
        self.quality = quality


def production_info(line: ProductionLine, day: date_cls) -> ProdInfo:
    """某线某个生产日的逐小时产量；by_hour 仍按**时钟小时**索引（06…23、00…05）。

    v1.8.5：优先读 `production_case_hourly`（标箱），只有没有标箱数据时才退回
    `production_hourly`（历史瓶数）。大屏所有产量都必须按标箱显示。
    """
    case_rows = [
        r
        for r in ProductionCaseHourly.objects.filter(
            line=line, stat_date__in=(day, day + timedelta(days=1))
        )
        if B.hour_index(day, r.stat_date, r.stat_hour) is not None
    ]
    if case_rows:
        by_hour = {r.stat_hour: r.standard_cases for r in case_rows}
        return ProdInfo(by_hour, True, ProductionHourly.SOURCE_PLC, ProductionHourly.Q_OK)

    rows = [
        r
        for r in ProductionHourly.objects.filter(
            line=line, stat_date__in=(day, day + timedelta(days=1))
        )
        if B.hour_index(day, r.stat_date, r.stat_hour) is not None
    ]
    if not rows:
        return ProdInfo({}, False, ProductionHourly.SOURCE_NONE, ProductionHourly.Q_NODATA)

    by_hour: dict[int, Decimal | None] = {}
    has_real = False
    src = ProductionHourly.SOURCE_NONE
    q = ProductionHourly.Q_NODATA
    for r in rows:
        if r.quality not in ProductionHourly.TRUSTED:
            continue
        by_hour[r.stat_hour] = r.output
        if r.source not in DEMO_SOURCES:
            has_real = True
            src = r.source
            q = r.quality
    if not has_real and rows:
        src = rows[0].source
        q = rows[0].quality
    return ProdInfo(by_hour, has_real, src, q)


def production_sum(line: ProductionLine, start: datetime, end: datetime) -> Decimal:
    """生产日窗口内的真实产量合计（演示占位不计入）。"""
    total = S.production_total([line], start, end)
    return total if total is not None else Decimal(0)


# ══════════════════════════════════════════════════════════════
#  组装前端结构
# ══════════════════════════════════════════════════════════════


def _hour_point(
    index: int,
    clock: int,
    cell: HourCell,
    prod: Decimal | None = None,
    real_prod: bool = False,
) -> dict:
    """→ HourPoint。

    `hour` 是**生产日序号** 0—23（0 = 06:00），`clock` 是实际时钟小时；
    前端用 `hour` 索引数组、用 `clock` 显示 `06:00` 这类标签。

    `real_prod=False`（产量未接入）时 output 给 **null**、unitKwh 给 null：
    null 是「还没接数据 / 算不出来」，0 是「确实没产出」—— 两者不能混。
    演示占位（source=demo / nodata）统一按 null 交付，等真实数据源接入后自动恢复数值。
    """
    output = (int(prod) if prod is not None else None) if real_prod else None
    if real_prod and prod is not None and cell.value is not None and prod > 0:
        unit = round(float(cell.value / prod * 1000), 3)
    else:
        unit = None
    return {
        "hour": index,
        "clock": clock,
        "dayOffset": 1 if clock < B.DAY_START_HOUR else 0,
        "output": output,
        "kwh": round_kwh(cell.value),
        "unitKwh": unit,
        "future": cell.future or None,
        "partial": cell.partial or None,
        "progress": round(cell.progress, 4) if cell.progress is not None else None,
        # 采集侧附加字段（前端可忽略）：数据质量，便于排障
        "quality": cell.quality,
    }


def _line_kwh_cells(line: ProductionLine, day: date_cls, now: datetime, closed: bool = False) -> dict[int, HourCell]:
    meters = [m for m in line.meters.all() if m.energy_type.type_code == EnergyType.ELECTRIC and m.enabled]
    return hourly_cells(meters, day, now, closed=closed)


def _workshop_kwh_cells(day: date_cls, now: datetime, closed: bool = False) -> dict[int, HourCell]:
    meters = list(EnergyMeter.objects.filter(energy_type__type_code=EnergyType.ELECTRIC, enabled=True))
    return hourly_cells(meters, day, now, closed=closed)


def _utility_meters(kind: str) -> list[EnergyMeter]:
    return list(
        EnergyMeter.objects.filter(
            energy_type__type_code=kind, scope=EnergyMeter.SCOPE_WORKSHOP, enabled=True
        )
    )


def _sum_cells(cells: dict[int, HourCell], *, upto: int | None = None, running: bool = False):
    """把若干小时的用量加起来 → `(合计, 已覆盖小时数, 应有小时数)`。

    两种情况必须区别对待，否则要么瞒报、要么把界面搞成一片「--」：

    · **已结束的周期**（`running=False`，如昨日、历史某天）：
      只要有一个「该有数」的格子缺数，就返回 `None` —— 合计宁可空白，也不给偏小值。
      （偏小的数看着正常，最危险：曾经因此把整条线的用电少算了。）

    · **进行中的周期**（`running=True`，如今天、本小时所在的那一轮）：
      给「已有数据的部分合计」，**同时如实报告覆盖度**。
      现场出现过这个情况：系统当天才上线，0—14 点本来就没有数据，
      若按严格口径，整个大屏的「今日用电」全变成 `--`，值班人员以为系统坏了；
      若直接把 1 小时的数据当「今日累计」，又会看起来像「今天几乎没用电」。
      两个都不对 —— 正确做法是给数 + 标注「已采集 N/M 小时」（对应 docs/02 的 B-403）。
    """
    total = Decimal(0)
    covered = 0
    expected = 0
    for hour, cell in cells.items():
        if upto is not None and hour > upto:
            continue
        if cell.future:
            continue
        expected += 1
        if cell.value is None:
            continue
        total += cell.value
        covered += 1
    if running:
        return (total if covered else None), covered, expected
    if covered < expected:
        return None, covered, expected
    return total, covered, expected


# ── 周期序列：一律优先读日/月/年汇总表 ──────────────────────
# v1.3.0 起这些表按「产线 × 能源类型」分行，`S.period_rows` 会把它们拼回
# 「一个周期一行、电水汽齐备」的旧形状（PeriodRow），读者代码因此不用改。


def _summary_rows(dim: str, scope: str, line: ProductionLine | None, keys: list[str]):
    return S.period_rows(dim, scope, line, keys)


def _labels_for(dim: str, day: date_cls) -> str:
    if dim == PeriodSummary.DIM_DAY:
        return day.strftime("%m-%d")
    if dim == PeriodSummary.DIM_MONTH:
        return day.strftime("%Y-%m")
    return day.strftime("%Y年")


def _range_kwh(meters_qs, start: datetime, end: datetime) -> Decimal | None:
    """按生产日窗口直接汇总电量（06:00 起止，不是自然日期区间）。

    未到的小时在 EnergyHourly 里**本来就没有行**，所以不需要再做时间截断。
    """
    agg = EnergyHourly.objects.filter(
        B.hour_q(start, end),
        meter__in=meters_qs,
        quality__in=EnergyHourly.SUMMABLE,
    ).aggregate(t=Sum("consumption"))
    return agg["t"]


def _period_series(
    dim: str,
    scope: str,
    line: ProductionLine | None,
    days: list[date_cls],
    *,
    prod_line: ProductionLine | None,
    now: datetime,
    real: bool = False,
) -> list[dict]:
    """生成周期趋势序列（近 N 日 / 近 12 月 / 近 5 年）。

    取数一律走 `summary.period_rows()`，与后台同一个函数 —— 但要注意 v1.4.2 的规则：
    **进行中的周期（今天 / 本月 / 本年）由 `period_rows` 直接从小时表现算**，
    已结束的周期才读汇总表（汇总表每天 00:30 结算一次，当天那一行整天都是旧的）。
    表里缺行时同样退化为现算，并在日志里留一条 warning。

    `real=False`（产量未接入）时 output 一律给 null ——
    汇总表里的 0 只是「没有真实产量记录」的占位，不能当作「确实产出为 0」交付给界面。
    """
    keys = [S.make_key(dim, d) for d in days]
    rows = _summary_rows(dim, scope, line, keys)
    missing = [k for k in keys if k not in rows]
    if missing:
        logger.warning(
            "period_summary 缺行（%s/%s/%s）：%s —— 已退化为现场现算，建议补跑 manage.py summarize",
            dim, scope, line.line_code if line else "车间", ", ".join(missing[:5]),
        )

    out: list[dict] = []
    for d, key in zip(days, keys):
        row = rows.get(key)
        if row is not None:
            out.append(
                {
                    "label": _labels_for(dim, d),
                    # row.output 为 NULL = 该周期没有可信产量 → 留空
                    "output": int(row.output) if (real and row.output is not None) else (0 if real else NULL),
                    "kwh": round_kwh(row.kwh),
                    "unitKwh": round_any(row.unit_kwh, 3) if row.unit_kwh is not None else NULL,
                }
            )
            continue

        # ── 退化路径：现算（表里缺行时才会走到，日志已 warning）──
        start, end = B.period_window(dim, key)
        meters = (
            [m for m in line.meters.all() if m.energy_type.type_code == EnergyType.ELECTRIC and m.enabled]
            if line is not None
            else list(EnergyMeter.objects.filter(energy_type__type_code=EnergyType.ELECTRIC, enabled=True))
        )
        kwh = _range_kwh(meters, start, end)
        prodv = production_sum(prod_line, start, end) if prod_line else Decimal(0)
        unit = round(float(kwh / prodv * 1000), 3) if (kwh and prodv > 0) else NULL
        out.append(
            {
                "label": _labels_for(dim, d),
                "output": int(prodv) if real else NULL,
                "kwh": round_kwh(kwh),
                "unitKwh": unit,
            }
        )
    return out


def build_line(line: ProductionLine, now: datetime | None = None, *, closed: bool = False) -> dict:
    """组装单条产线的前端结构。`closed=True` = 查的是已经结束的整天（见 `hourly_cells`）。"""
    now = now or datetime.now()
    today = B.production_day(now)
    yesterday = today - timedelta(days=1)
    current_index = None if closed else B.hour_index_at(today, now)
    upto = 23 if current_index is None else current_index

    cells = _line_kwh_cells(line, today, now, closed)
    y_cells = _line_kwh_cells(line, yesterday, now, closed=True)
    prod = production_info(line, today)

    hours = [
        _hour_point(i, B.hour_bucket(today, i)[1], cells[i], prod.by_hour.get(B.hour_bucket(today, i)[1]), prod.real)
        for i in range(24)
    ]
    # 当前生产日进行中：给部分合计 + 覆盖度；上一个已结束：严格口径
    today_kwh, cov, exp = _sum_cells(cells, upto=upto, running=True)
    y_kwh, _, _ = _sum_cells(y_cells, upto=23)

    # ── 产量：只认真实数据源；演示占位与「无数据」都按未接入处理（null，不是 0）──
    today_out = production_sum(line, *B.period_window(PeriodSummary.DIM_DAY, S.make_key("day", today))) if prod.real else None
    y_out = production_sum(line, *B.period_window(PeriodSummary.DIM_DAY, S.make_key("day", yesterday))) if prod.real else None

    # ── 日 / 月 / 年：优先读汇总表 ──
    day_rows = _summary_rows(PeriodSummary.DIM_DAY, PeriodSummary.SCOPE_LINE, line, [S.make_key("day", today)])
    today_row = day_rows.get(S.make_key("day", today))
    if today_row is not None:
        # 汇总表里今天是「进行中」的，直接用它的累计值
        month_kwh = _period_total(line, PeriodSummary.DIM_MONTH, now)
        year_kwh = _period_total(line, PeriodSummary.DIM_YEAR, now)
        month_out = _period_output(line, PeriodSummary.DIM_MONTH, now) if prod.real else None
        year_out = _period_output(line, PeriodSummary.DIM_YEAR, now) if prod.real else None
    else:
        month_kwh = _month_kwh(line, now)
        year_kwh = _year_kwh(line, now)
        month_out = None
        year_out = None

    # ── 状态判定 ──
    # 有真实产量 → 按产量判定（产能利用率）；否则按用电负荷判定。
    #
    # ⚠ 「用电负荷」必须取**最近一个已结束且有值的小时**，不能取当前小时（B-510）：
    #   每小时采样节奏下，当前小时的值要等下一个整点的边界采样做差才算得出来
    #   （见 slots.py）。取当前小时必然恒为 0，于是整点后的整整一个小时里，
    #   六条产线在大屏上会全部显示「停线」—— 而现场明明在用电
    #   （实测各线 6—44 kWh/h）。这类「口径没错但取值时机错」的问题，
    #   正是最容易被当成设备故障的一类。
    if prod.real:
        # v1.13.0（#6）：判定用「最近一个已结束且有值的小时」的产量，不再用当前
        # 小时 —— 当前小时刚开始时产量必然接近 0，整点后的整整一小时里几乎必然
        # 误判（生产实测 13:40：W101 已产 9802 仍显示停线）。与电力负荷分支的
        # B-510 同源同修法；生产日后半夜（钟点 0—5）往前找不到时，再回看昨日
        # 生产日的 23 点格，避免零点刚过时把在产线判成停线。
        ref = 0
        for h in range(now.hour - 1, -1, -1):
            v = prod.by_hour.get(h)
            if v is not None:
                ref = int(v)
                break
        if ref <= 0 and now.hour < 6:
            y_info = production_info(line, today - timedelta(days=1))
            v = y_info.by_hour.get(23)
            if v is not None:
                ref = int(v)
        if ref <= 0:
            status = "stopped"
        elif line.rated and ref < line.rated * 0.75:
            status = "slow"
        else:
            status = "running"
    else:
        latest_hour = max(
            (i for i, c in cells.items() if i <= upto and c.value is not None),
            default=None,
        )
        load = cells[latest_hour].value if latest_hour is not None else Decimal(0)
        base = float(conf.get("energy_defaults.base_load_kwh_per_hour", 20) or 20)
        if load is None or load <= 0:
            status = "stopped"
        elif float(load) < base * 0.6:
            status = "slow"
        else:
            status = "running"

    # ── 周期趋势序列 ──
    d30 = S.recent_days(30, now)
    m12 = S.recent_months(12, now)
    y5 = S.recent_years(5, now)
    case_ratio = _case_ratio(line)
    plan_now = _plan_for(line, today, now, ratio=case_ratio)
    standard_value = STD.standard_for_line(line)
    standard_kwh = float(standard_value) if standard_value is not None else NULL
    rated_cases = int((line.rated or 0) * case_ratio) if case_ratio else (line.rated or 0)

    return {
        "id": line.line_code,
        "name": line.line_name,
        "rated": line.rated or 0,
        # 额定产能换算成「标箱/小时」，大屏按标箱编排小时计划
        "ratedCases": rated_cases,
        "product": line.product or "",
        # 标准电单耗（kWh/标箱，v1.14.0 口径修正：现场按标箱配置，界面原值显示，
        # 不再做 ÷1000 的「千瓶」换算）；未标定为 null，界面显示 --
        "standardUnitKwh": standard_kwh,
        "status": status,
        "note": "" if prod.real else "产量数据源未接入",
        "hours": hours,
        "today": {
            "output": int(today_out) if today_out is not None else NULL,
            "kwh": round_kwh(today_kwh),
            "unitKwh": round(float(today_kwh / today_out * 1000), 3)
            if (today_kwh and today_out is not None and today_out > 0)
            else NULL,
            "plan": int(plan_now),
            "planFull": int((line.rated or 0) * 24 * 0.88 * (case_ratio or 1)) if line.rated else 0,
            "rate": round(float(today_out / plan_now * 100), 3)
            if (today_out is not None and plan_now > 0)
            else 0,
            # 今日用电的采集覆盖度 —— 界面必须显示，
            # 否则「今日累计」会在刚上线/采集中断时看起来像「今天几乎没用电」
            "kwhCoveredHours": cov,
            "kwhExpectedHours": exp,
        },
        "yesterday": {
            "output": int(y_out) if y_out is not None else NULL,
            "kwh": round_kwh(y_kwh),
            "unitKwh": round(float(y_kwh / y_out * 1000), 3)
            if (y_kwh and y_out is not None and y_out > 0)
            else NULL,
            "fullOutput": int(y_out) if y_out is not None else NULL,
            "fullKwh": round_kwh(y_kwh) or 0,
        },
        "daily30": _period_series(
            PeriodSummary.DIM_DAY, PeriodSummary.SCOPE_LINE, line, d30, prod_line=line, now=now, real=prod.real
        ),
        "monthly12": _period_series(
            PeriodSummary.DIM_MONTH, PeriodSummary.SCOPE_LINE, line, m12, prod_line=line, now=now, real=prod.real
        ),
        "yearly5": _period_series(
            PeriodSummary.DIM_YEAR, PeriodSummary.SCOPE_LINE, line, y5, prod_line=line, now=now, real=prod.real
        ),
        # 产量热力图：未接入时整片 null（≠ 0），前端渲染成「未上报」空格
        "heat": _heat(line, today, now, prod.real),
        "heatDays": [(today - timedelta(days=6 - i)).strftime("%m-%d") for i in range(7)],
        "month": {
            "output": int(month_out) if month_out is not None else NULL,
            "kwh": round_kwh(month_kwh),
        },
        "year": {
            "output": int(year_out) if year_out is not None else NULL,
            "kwh": round_kwh(year_kwh),
            "full": 0,
            "fullKwh": 0,
        },
        "dayOfYear": now.timetuple().tm_yday,
    }


def _heat(line: ProductionLine, today: date_cls, now: datetime, real: bool) -> list[list[int | None]]:
    """近 7 个生产日 × 24 格产量热力图，单位「百标箱」。未接入时整片 null。"""
    if not real:
        return [[NULL for _ in range(24)] for _ in range(7)]
    days = [today - timedelta(days=i) for i in reversed(range(7))]
    grid: list[list[int | None]] = [[NULL for _ in range(24)] for _ in range(7)]
    rows = ProductionHourly.objects.filter(
        line=line,
        stat_date__gte=today - timedelta(days=7),
        stat_date__lte=today + timedelta(days=1),
        quality__in=ProductionHourly.TRUSTED,
    ).exclude(source__in=DEMO_SOURCES)
    for r in rows:
        if r.output is None:
            continue
        d = B.day_of_hour(r.stat_date, r.stat_hour)
        if d not in days:
            continue
        idx = 6 - (today - d).days
        h = B.hour_index(d, r.stat_date, r.stat_hour)
        if 0 <= idx < 7 and h is not None:
            grid[idx][h] = int(r.output / 100)
    return grid


def _case_ratio(line: ProductionLine) -> float | None:
    """瓶 → 标箱的换算比例（factor / in_count），取该线最近一条标箱产量行。

    v1.8.6：额定产能是「瓶/小时」，而页面产量是**标箱**。计划产量与达成率
    必须先用这个比例换算，否则会把 30000 瓶/时 直接当成 30000 标箱/时。
    """
    row = (
        ProductionCaseHourly.objects.filter(
            line=line, in_count__gt=0, factor__isnull=False
        )
        .order_by("-stat_date", "-stat_hour")
        .values("in_count", "factor")
        .first()
    )
    if not row:
        return None
    return float(row["factor"]) / float(row["in_count"])


def _plan_for(
    line: ProductionLine, day: date_cls, now: datetime, *, ratio: float | None = None
) -> Decimal:
    """截至当前生产日已开始小时的应产（达成率分母，必须与统计窗口一致）。

    `ratio` 给定时把额定产能从「瓶」换算成「标箱」，与页面产量同口径。
    """
    if day == B.production_day(now):
        hours = B.started_hours(day, now)
    elif day < B.production_day(now):
        hours = 24
    else:
        hours = 0
    bottles = Decimal((line.rated or 0) * 0.88 * hours)
    return bottles * Decimal(str(ratio)) if ratio else bottles


def _period_total(line: ProductionLine, dim: str, now: datetime) -> Decimal | None:
    """从汇总表取某周期的电量；缺行则退化为现算。"""
    key = S.make_key(dim, B.production_day(now))
    row = _summary_rows(dim, PeriodSummary.SCOPE_LINE, line, [key]).get(key)
    if row is not None:
        return row.kwh  # 可能为 None（该周期无可信数据），由调用方按「未知」处理
    if dim == PeriodSummary.DIM_MONTH:
        return _month_kwh_raw(line, now)
    return _year_kwh_raw(line, now)


def _period_output(line: ProductionLine, dim: str, now: datetime) -> Decimal:
    key = S.make_key(dim, B.production_day(now))
    row = _summary_rows(dim, PeriodSummary.SCOPE_LINE, line, [key]).get(key)
    if row is not None:
        return row.output if row.output is not None else Decimal(0)
    start, end = B.period_window(dim, key)
    return production_sum(line, start, end)


def _month_kwh(line: ProductionLine, now: datetime) -> float | None:
    return round_kwh(_month_kwh_raw(line, now))


def _month_kwh_raw(line: ProductionLine, now: datetime) -> Decimal | None:
    key = S.make_key(PeriodSummary.DIM_MONTH, B.production_day(now))
    meters = [m for m in line.meters.all() if m.energy_type.type_code == EnergyType.ELECTRIC and m.enabled]
    start, end = B.period_window(PeriodSummary.DIM_MONTH, key)
    return _range_kwh(meters, start, end)


def _year_kwh(line: ProductionLine, now: datetime) -> float | None:
    return round_kwh(_year_kwh_raw(line, now))


def _year_kwh_raw(line: ProductionLine, now: datetime) -> Decimal | None:
    key = S.make_key(PeriodSummary.DIM_YEAR, B.production_day(now))
    meters = [m for m in line.meters.all() if m.energy_type.type_code == EnergyType.ELECTRIC and m.enabled]
    start, end = B.period_window(PeriodSummary.DIM_YEAR, key)
    return _range_kwh(meters, start, end)


def _utility_metric(kind: str, now: datetime, unit: str, closed: bool = False) -> dict:
    today = B.production_day(now)
    yesterday = today - timedelta(days=1)
    current_index = None if closed else B.hour_index_at(today, now)
    upto = 23 if current_index is None else current_index

    meters = _utility_meters(kind)
    cells = hourly_cells(meters, today, now, closed=closed)
    y_cells = hourly_cells(meters, yesterday, now, closed=True)

    trend = [round_any(cells[i].value, 3) if cells[i].value is not None else NULL for i in range(24)]

    today_total, cov, exp = _sum_cells(cells, upto=upto, running=True)
    y_total, y_cov, y_exp = _sum_cells(y_cells, upto=23)

    # v1.7.7：水表链路不稳，24 小时没采齐时用「06:00 → 次日 06:00」累计读数补算。
    # 今日只有在查历史整日（closed）时才补；昨天在本函数里始终是已结束的一天。
    if kind == EnergyType.WATER:
        if closed and (today_total is None or cov < exp):
            alt = S.day_boundary_total(meters, today)
            if alt is not None:
                today_total, cov, exp = alt, 24, 24
        if y_total is None or y_cov < y_exp:
            alt = S.day_boundary_total(meters, yesterday)
            if alt is not None:
                y_total = alt

    # 瞬时流量：设备响应里的瞬时字段（var2/var3/var4）含义尚未与现场核对，
    # 先用「当前小时用量 ÷ 已覆盖时长」作为平均流量（t/h）的估算值。
    # 查历史整日时没有「当前小时」，给 null —— 0 会被读成「此刻没有流量」。
    rate_now: float | None = None
    if current_index is not None:
        current = cells.get(current_index)
        if current and current.value is not None and current.progress:
            rate_now = round(float(current.value) / max(current.progress, 1e-6), 3)

    return {
        # 取不到就是 null（未知 ≠ 0）
        "today": round_any(today_total, 3),
        "yesterday": round_any(y_total, 3),
        "rateNow": rate_now,
        "unit": unit,
        "trend": trend,
        # 覆盖度：未采集的小时不补 0，但要让界面能说明「只统计了 N/M 小时」
        "coveredHours": cov,
        "expectedHours": exp,
    }


def build_workshop(now: datetime | None = None, *, closed: bool = False) -> dict:
    now = now or datetime.now()
    today = B.production_day(now)
    current_index = None if closed else B.hour_index_at(today, now)
    upto = 23 if current_index is None else current_index
    lines = list(ProductionLine.active_lines_qs())
    line_dicts = [build_line(ln, now, closed=closed) for ln in lines]

    # 是否有**真实**产量数据源（演示占位不算）—— build_line 已把结论写进 note
    real_any = any(not ln["note"] for ln in line_dicts)

    w_cells = _workshop_kwh_cells(today, now, closed)
    # v1.8.5：车间小时产量 = 已接入产量数据源的各产线该小时产量之和。
    # 「成功获取到数据」包括 0（确实没产出），所以 0 必须照常显示；
    # 只要任意一条已接入的产线该小时为 null（没采到），整小时就给 null，
    # 绝不拿部分线求和冒充车间合计。没有产量数据源的产线不参与求和。
    prod_lines = [ln for ln in line_dicts if not ln["note"]]
    w_hours: list[dict] = []
    for i in range(24):
        line_outs = [ln["hours"][i]["output"] for ln in prod_lines]
        hour_out = (
            sum(int(v) for v in line_outs)
            if line_outs and all(v is not None for v in line_outs)
            else None
        )
        w_hours.append(
            _hour_point(i, B.hour_bucket(today, i)[1], w_cells[i], hour_out, real_any)
        )
    w_today, w_cov, w_exp = _sum_cells(w_cells, upto=upto, running=True)
    w_yesterday, _, _ = _sum_cells(_workshop_kwh_cells(today - timedelta(days=1), now, closed=True), upto=23)

    water = _utility_metric(EnergyType.WATER, now, "t", closed)
    steam = _utility_metric(EnergyType.STEAM, now, "t", closed)

    # 车间产量 = 各线真实产量之和（演示占位已在上游被排除）
    # 只累加有值的产线：PLC 标箱数据是逐线写入的，可能一部分线已有产量、另一部分
    # 还没有；对 None 直接 int() 会让「数据中心 / 大屏 overview」整体 500（v1.8.3 修复）。
    today_outs = [ln["today"]["output"] for ln in line_dicts if ln["today"]["output"] is not None]
    y_outs = [ln["yesterday"]["output"] for ln in line_dicts if ln["yesterday"]["output"] is not None]
    w_today_out = sum(int(v) for v in today_outs) if today_outs else None
    w_y_out = sum(int(v) for v in y_outs) if y_outs else None

    # 车间告警条。
    #
    # 「产量未接入」是**数据源状态说明**而不是计量故障，仍按现算给 ——
    # 它不该以采集节奏往告警表里反复灌条目。其余一律读告警表：
    # 大屏与后台必须共用同一份告警，否则「大屏说没事、告警页挂着 3 条」
    # 这种分歧又会变成要现场自己核对的谜题。
    #
    # ⚠ 旧实现在这里现算点位失败，用的是 `last_ok=False .exclude(last_at=None)`，
    #   恰好把「从没成功过的表」整批漏掉（那正是最该报的一类），并且 [:10] 截断。
    #   这两条现在由告警引擎的「未接入」与「采集失败」规则分别覆盖。
    alerts: list[dict] = []
    if not real_any:
        alerts.append(
            {
                "level": "info",
                "text": "产量数据源未接入（可在「设备与采集 → PLC 设备」接入 S7-200 SMART），本期产量统一显示为 --",
                "time": "--:--:--",
            }
        )

    # 读路径兜底：只评估「采集停摆」这一条规则。
    # 为什么必须由读路径触发：采集进程一旦死掉，collect / summarize 都不会再跑，
    # 那条「采集停了」的告警反而没人去生成了 —— 而它恰恰是最该被看见的一条
    # （B-511 的原始动机就是「停摆时界面不会有任何提示」）。
    # 规则实现仍然只有 alerts 里那一份，这里只是触发，不另写一套判定。
    evaluate_alerts(now=now, categories={EnergyAlarm.CAT_COLLECT_STALE}, bump=False)

    # 告警表用的是契约四级，大屏只有三档灯：严重/重要 → err，次要 → warn
    _to_screen_level = {
        EnergyAlarm.LEVEL_CRITICAL: "err",
        EnergyAlarm.LEVEL_MAJOR: "err",
        EnergyAlarm.LEVEL_MINOR: "warn",
        EnergyAlarm.LEVEL_INFO: "info",
    }
    # v1.13.0（#4）：只展示「未处理」——已确认（acked）的告警在实时告警页确认后，
    # 数据中心与大屏的下一次轮询就该消失，而不是挂着直到自动恢复
    for a in EnergyAlarm.objects.filter(status=EnergyAlarm.STATUS_ACTIVE).order_by("-last_at")[:12]:
        alerts.append(
            {
                "level": _to_screen_level.get(a.level, "info"),
                "text": a.content,
                "time": a.last_at.strftime("%H:%M:%S") if a.last_at else "--:--:--",
            }
        )

    d30 = S.recent_days(30, now)
    m12 = S.recent_months(12, now)
    y5 = S.recent_years(5, now)
    workshop_total = lambda dim: _workshop_period(dim, now, real_any)  # noqa: E731

    month_row = workshop_total(PeriodSummary.DIM_MONTH)
    year_row = workshop_total(PeriodSummary.DIM_YEAR)
    w_plan = sum(int(ln["today"]["plan"]) for ln in line_dicts)  # type: ignore[index]

    # v1.13.0（#7）：实时车间电单耗 = 最近一个已结束生产日小时的 车间电 ÷ 车间产量
    # （与后台「车间电计量」小时单耗同口径：车间电 = 产线 + 辅机节点电表之和，
    # 生产实测电表全部挂在 line / aux 节点，两个集合一致）。产量缺失或为 0 的
    # 小时给 null（有电无产不算单耗，绝不补 0 伪装）。
    realtime_unit = NULL
    if current_index is not None and current_index > 0:
        i = current_index - 1
        hour_out = w_hours[i]["output"]
        hour_kwh = w_cells[i].value
        if hour_out is not None and hour_out > 0 and hour_kwh is not None:
            realtime_unit = round(float(hour_kwh / Decimal(int(hour_out)) * 1000), 3)

    return {
        "lines": line_dicts,
        "realtimeUnitKwh": realtime_unit,
        "today": {
            "output": w_today_out,
            "kwh": round_kwh(w_today),
            "unitKwh": round(float(w_today / w_today_out * 1000), 3)
            if (w_today and w_today_out is not None and w_today_out > 0)
            else NULL,
            "plan": w_plan,
            "waterT": water["today"],
            "steamT": steam["today"],
            "kwhCoveredHours": w_cov,
            "kwhExpectedHours": w_exp,
        },
        "yesterday": {
            "output": w_y_out,
            "kwh": round_kwh(w_yesterday),
            "unitKwh": NULL,
            "waterT": water["yesterday"],
            "steamT": steam["yesterday"],
        },
        "month": {"output": month_row["output"], "kwh": round_kwh(month_row["kwh"])},
        "year": {"output": year_row["output"], "kwh": round_kwh(year_row["kwh"])},
        "hours": w_hours,
        "daily30": _period_series(
            PeriodSummary.DIM_DAY, PeriodSummary.SCOPE_WORKSHOP, None, d30, prod_line=None, now=now, real=real_any
        ),
        "monthly12": _period_series(
            PeriodSummary.DIM_MONTH, PeriodSummary.SCOPE_WORKSHOP, None, m12, prod_line=None, now=now, real=real_any
        ),
        "yearly5": _period_series(
            PeriodSummary.DIM_YEAR, PeriodSummary.SCOPE_WORKSHOP, None, y5, prod_line=None, now=now, real=real_any
        ),
        "utility": {"water": water, "steam": steam},
        # 车间目标 = 已标定产线的算术平均；一条都没标定就是 null（不是 0）。
        # 不按产量加权：产量尚未接入时加权分母不存在，宁可给一个明确的“未标定”。
        "targetUnitKwh": STD.workshop_standard(),
        "alerts": alerts,
        # currentHour = 生产日序号锚点（0 = 06:00，查历史整日时 = 23）
        # ongoingHour = 真正「还没结束」的生产日序号；查历史整日时为 null。
        # 两者必须分开（B-522，与 B-518 同源）：拿锚点当进行中，
        # 界面就会在历史日的最后一格写「进行中」，而那一格其实早就结算完了。
        "currentHour": 23 if current_index is None else current_index,
        "ongoingHour": None if closed else current_index,
        "dayClosed": closed or None,
    }


def _workshop_period(dim: str, now: datetime, real: bool) -> dict:
    """车间级某周期的汇总（产量 + 电量），优先读汇总表。

    `real=False`（产量未接入）时 output 给 null —— 与线级口径一致。
    """
    key = S.make_key(dim, B.production_day(now))
    row = _summary_rows(dim, PeriodSummary.SCOPE_WORKSHOP, None, [key]).get(key)
    if row is not None:
        # output 为 NULL 表示该周期没有可信产量；real=False（产量未接入）时统一留空
        return {
            "output": int(row.output) if (real and row.output is not None) else (0 if real else NULL),
            "kwh": row.kwh,
        }
    start, end = B.period_window(dim, key)
    agg = EnergyHourly.objects.filter(
        B.hour_q(start, end),
        meter__energy_type__type_code=EnergyType.ELECTRIC,
        quality__in=EnergyHourly.SUMMABLE,
    ).aggregate(total=Sum("consumption"))
    out = S.production_total(list(ProductionLine.active_lines_qs()), start, end) or Decimal(0)
    return {"output": int(out) if real else NULL, "kwh": agg["total"] or Decimal(0)}


def build_overview(now: datetime | None = None, *, closed: bool = False) -> dict:
    now = now or datetime.now()
    return {"now": now.strftime("%Y-%m-%d %H:%M:%S"), "workshop": build_workshop(now, closed=closed)}
