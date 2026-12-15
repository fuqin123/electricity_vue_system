"""计量点数据链路诊断（v1.9.4）—— 现场反馈「数字不对 / 不更新」时先用它。

用法：
    python manage.py meter_diagnose --meter W-CARB-CITY-1 --since 2026-12-09
    python manage.py meter_diagnose --meter W-CARB-CITY-1 --days 7
    python manage.py meter_diagnose --meter W-CARB-CITY-1 --days 7 --gateway

输出按数据链路顺序分段，逐段看就能定位断在哪一层：
  ① 计量点与网关概况（启用、倍率、上限、最近成功读数时刻）
  ② 原始读数（每天成功 / 失败条数、最近成功值、最近失败原因）
     —— 成功条数为 0 的天 = 链路彻底断；偶发成功 = 传输不稳
  ③ 小时差值质量分布（ok / partial / missing / reset / spike）
     —— reset+spike 多 = 读数漂移；missing 多 = 采集缺数
  ④ 日汇总行（consumption / quality / 覆盖）—— 「每日用量没更新」直接看这里
  ⑤ 日边界补算现状（06:00 两端读数、补算值、被上限拒绝的原因）
     —— 回答「为什么那天没有日用量」
  `--gateway` 额外打印该网关最近采集轮次与当前活跃告警。

把本命令输出原样发给开发即可，不需要另外导表。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from ...models import (
    EnergyAlarm,
    EnergyCollectLog,
    EnergyDaily,
    EnergyHourly,
    EnergyMeter,
    EnergyRaw,
)
from ...services import business_day as B
from ...services import summary as S
from ...services.aggregate import boundary_reading


class Command(BaseCommand):
    help = "诊断一个计量点的采集 → 小时 → 日汇总数据链路"

    def add_arguments(self, parser):
        parser.add_argument("--meter", required=True, help="计量点编号，如 W-CARB-CITY-1")
        parser.add_argument("--since", help="起始自然日 YYYY-MM-DD（与 --days 二选一）")
        parser.add_argument("--days", type=int, default=7, help="最近 N 个自然日（默认 7）")
        parser.add_argument("--gateway", action="store_true", help="附加网关采集日志与活跃告警")

    def handle(self, *args, **opts):
        meter = EnergyMeter.objects.select_related("gateway", "energy_type", "line").filter(
            code__iexact=str(opts["meter"]).strip()
        ).first()
        if meter is None:
            raise CommandError(f"计量点不存在：{opts['meter']}")

        if opts.get("since"):
            # --since 给定时只看 since 起的 --days 天（默认 7），不一路拉到今天 ——
            # 现场排查的是「从出问题那天开始的一段」，不是至今的全部空日子
            first = datetime.strptime(str(opts["since"]), "%Y-%m-%d").date()
            last = min(first + timedelta(days=int(opts["days"]) - 1), datetime.now().date())
        else:
            first = datetime.now().date() - timedelta(days=int(opts["days"]) - 1)
            last = datetime.now().date()
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]

        self._meter_overview(meter)
        self._raw_section(meter, days)
        self._hourly_section(meter, days)
        self._daily_section(meter, days)
        self._fallback_section(meter, days)
        if opts.get("gateway"):
            self._gateway_section(meter)

    # ── 各段 ──────────────────────────────────────────────

    def _meter_overview(self, meter: EnergyMeter):
        self.stdout.write("══ ① 计量点概况 ══")
        gw = f"{meter.gateway.code}（{meter.gateway.host}:{meter.gateway.port}）" if meter.gateway else "-"
        self.stdout.write(
            f"{meter.code} {meter.name}｜类型 {meter.energy_type.type_code}｜单位 {meter.unit}"
            f"｜启用 {meter.enabled}｜倍率 {meter.scale}｜单小时上限 {meter.max_hourly}"
        )
        self.stdout.write(f"网关 {gw}｜数据类型 {meter.data_type}/{meter.byte_order}")
        self.stdout.write(
            f"最近成功读数 last_ok={meter.last_ok} last_at={meter.last_at or '-'} "
            f"last_value={meter.last_value or '-'}"
        )
        self.stdout.write("")

    def _raw_section(self, meter: EnergyMeter, days: list):
        self.stdout.write(f"══ ② 原始读数（{days[0]} → {days[-1]}）══")
        rows = list(
            EnergyRaw.objects.filter(
                meter=meter,
                collect_time__gte=datetime.combine(days[0], datetime.min.time()),
                collect_time__lt=datetime.combine(days[-1] + timedelta(days=1), datetime.min.time()),
            ).order_by("collect_time")
        )
        per_day: dict[object, list[EnergyRaw]] = {}
        for r in rows:
            per_day.setdefault(r.collect_time.date(), []).append(r)
        for d in days:
            day_rows = per_day.get(d, [])
            ok_rows = [r for r in day_rows if r.ok]
            self.stdout.write(f"{d}  成功 {len(ok_rows):>4} 条  失败 {len(day_rows) - len(ok_rows):>4} 条")
        ok_all = [r for r in rows if r.ok]
        if ok_all:
            self.stdout.write("最近 5 条成功读数：")
            for r in ok_all[-5:]:
                self.stdout.write(f"  {r.collect_time:%m-%d %H:%M:%S} = {r.reading}")
        else:
            self.stdout.write("⚠ 区间内没有任何成功读数 —— 采集链路已断")
        fail_all = [r for r in rows if not r.ok]
        if fail_all:
            self.stdout.write("最近 5 条失败记录：")
            for r in fail_all[-5:]:
                self.stdout.write(f"  {r.collect_time:%m-%d %H:%M:%S} {r.error[:80]}")
        self.stdout.write("")

    def _hourly_section(self, meter: EnergyMeter, days: list):
        self.stdout.write(f"══ ③ 小时差值质量（{days[0]} → {days[-1]}）══")
        rows = EnergyHourly.objects.filter(
            meter=meter, stat_date__gte=days[0], stat_date__lte=days[-1]
        ).values("stat_date", "quality")
        per_day: dict[object, dict[str, int]] = {}
        for r in rows:
            counts = per_day.setdefault(r["stat_date"], {})
            counts[r["quality"]] = counts.get(r["quality"], 0) + 1
        order = ("ok", "partial", "missing", "reset", "spike")
        self.stdout.write("日期        " + "  ".join(f"{q:>8}" for q in order))
        for d in days:
            counts = per_day.get(d, {})
            cells = "  ".join(f"{counts.get(q, 0):>8}" for q in order)
            self.stdout.write(f"{d}  {cells}")
        self.stdout.write("口径：reset=读数回退  spike=差值超上限  missing=缺读数；")
        self.stdout.write("     日汇总只累加 ok+partial，尖峰差值自 v1.9.3 起不入库")
        self.stdout.write("")

    def _daily_section(self, meter: EnergyMeter, days: list):
        self.stdout.write("══ ④ 日汇总行 ══")
        rows = {
            r.stat_date: r
            for r in EnergyDaily.objects.filter(
                line=meter.line, energy_type=meter.energy_type, stat_date__in=days
            )
        }
        self.stdout.write("日期        consumption      quality    covered/expected")
        for d in days:
            r = rows.get(d)
            if r is None:
                self.stdout.write(f"{d}  —— 无汇总行（当天没跑过 rollup？）")
                continue
            self.stdout.write(
                f"{d}  {str(r.consumption):>14}  {r.quality:>9}    "
                f"{r.covered_count}/{r.expected_count}"
            )
        self.stdout.write("")

    def _fallback_section(self, meter: EnergyMeter, days: list):
        self.stdout.write("══ ⑤ 日边界补算现状（06:00 → 次日 06:00）══")
        for d in days:
            start = boundary_reading(meter, B.day_start(d))
            end = boundary_reading(meter, B.day_end(d))
            value = S.day_boundary_usage(meter, d)
            s_txt = f"{start.reading}@{start.collect_time:%m-%d %H:%M}" if start else "无"
            e_txt = f"{end.reading}@{end.collect_time:%m-%d %H:%M}" if end else "无"
            self.stdout.write(f"{d}  起点 {s_txt}  终点 {e_txt}  补算值 {value if value is not None else 'None'}")
        if meter.max_hourly is not None:
            self.stdout.write(f"补算上限 = max_hourly×24 = {Decimal(meter.max_hourly) * 24}")
            self.stdout.write("两端读数都在但补算值为 None → 差值为负或超上限被 v1.9.3 校验拒绝")
        self.stdout.write("")

    def _gateway_section(self, meter: EnergyMeter):
        self.stdout.write("══ ⑥ 网关采集日志（最近 10 轮）══")
        if meter.gateway is None:
            self.stdout.write("计量点未绑定网关")
        else:
            logs = EnergyCollectLog.objects.filter(gateway=meter.gateway).order_by("-started_at")[:10]
            for r in logs:
                self.stdout.write(
                    f"{r.started_at:%m-%d %H:%M:%S} 点位 {r.total} 成功 {r.ok_count} "
                    f"失败 {r.fail_count} {r.message[:60]}"
                )
        self.stdout.write("")
        self.stdout.write("══ ⑦ 活跃告警（未处理）══")
        alarms = EnergyAlarm.objects.filter(status=EnergyAlarm.STATUS_ACTIVE).order_by("-last_at")[:20]
        if alarms:
            for a in alarms:
                self.stdout.write(
                    f"[{a.get_level_display()}] {a.source} {a.content[:80]} "
                    f"(最近 {a.last_at:%m-%d %H:%M} × {a.repeat})"
                )
        else:
            self.stdout.write("无")
        self.stdout.write("")
