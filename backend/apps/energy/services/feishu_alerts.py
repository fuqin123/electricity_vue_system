"""飞书异常通知扫描（v1.9.0）。

规则（当前现场最关心的那条）：
  · 某个小时**没有产量**，但用电 / 用水 / 用汽超过系统配置的阈值 → 发飞书提醒。
  · 电按单条产线判断（只有电有分线计量）；水 / 汽按整个车间判断。
  · 同一「能源 + 范围 + 日期 + 小时」只提醒一次（FeishuAlertLog 唯一键）。

通知卡片包含：
  · 该小时的具体用量与产量、阈值；
  · @ 对应产线负责人（EnergyUser 绑定该线且有飞书 open_id）。
"""

from __future__ import annotations

import logging
from datetime import date as date_cls
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Q, Sum

from ..models import (
    EnergyHourly,
    EnergyMeter,
    EnergyType,
    EnergyUser,
    FeishuAlertLog,
    ProductionCaseHourly,
    ProductionHourly,
    ProductionLine,
)
from . import feishu as FS

logger = logging.getLogger(__name__)

SCOPE_WORKSHOP = "WORKSHOP"
UNIT = {"electric": "kWh", "water": "t", "steam": "t"}
LABEL = {"electric": "用电", "water": "用水", "steam": "用汽"}


def _energy_code(energy: str) -> str:
    return {
        "electric": EnergyType.ELECTRIC,
        "water": EnergyType.WATER,
        "steam": EnergyType.STEAM,
    }[energy]


def _usage_series(
    energy: str,
    buckets: list[tuple[date_cls, int]],
    line: ProductionLine | None = None,
) -> list[float | None]:
    """按小时桶取用量；产线只统计该线电表，水 / 汽统计全车间总表。"""
    code = _energy_code(energy)
    if energy == "electric" and line is not None:
        meters = list(
            EnergyMeter.objects.filter(
                energy_type__type_code=code, enabled=True, line=line
            )
        )
    else:
        meters = list(EnergyMeter.objects.filter(energy_type__type_code=code, enabled=True))
    if not meters or not buckets:
        return [None for _ in buckets]
    dates = sorted({d for d, _h in buckets})
    rows = (
        EnergyHourly.objects.filter(
            meter__in=meters, stat_date__in=dates, quality__in=EnergyHourly.SUMMABLE
        )
        .values("stat_date", "stat_hour")
        .annotate(t=Sum("consumption"))
    )
    got = {(r["stat_date"], r["stat_hour"]): r["t"] for r in rows}
    return [float(got[b]) if got.get(b) is not None else None for b in buckets]


def _output_series(
    buckets: list[tuple[date_cls, int]], line: ProductionLine | None = None
) -> list[float | None]:
    """标箱产量：优先 production_case_hourly；没有数据时退回 production_hourly。"""
    if not buckets:
        return []
    dates = sorted({d for d, _h in buckets})
    qs = ProductionCaseHourly.objects.filter(stat_date__in=dates)
    if line is not None:
        qs = qs.filter(line=line)
    rows = qs.values("stat_date", "stat_hour").annotate(t=Sum("standard_cases"))
    got = {(r["stat_date"], r["stat_hour"]): r["t"] for r in rows}
    if got:
        return [float(got[b]) if got.get(b) is not None else None for b in buckets]

    qs2 = ProductionHourly.objects.filter(stat_date__in=dates)
    if line is not None:
        qs2 = qs2.filter(line=line)
    rows2 = (
        qs2.filter(quality__in=ProductionHourly.TRUSTED)
        .exclude(source__in=(ProductionHourly.SOURCE_DEMO, ProductionHourly.SOURCE_NONE))
        .values("stat_date", "stat_hour")
        .annotate(t=Sum("output"))
    )
    got2 = {(r["stat_date"], r["stat_hour"]): r["t"] for r in rows2}
    return [float(got2[b]) if got2.get(b) is not None else None for b in buckets]


def _hour_output(line: ProductionLine | None, stat_date: date_cls, stat_hour: int) -> float:
    bucket = [(stat_date, stat_hour)]
    vals = _output_series(bucket, line=line)
    return float(vals[0]) if vals and vals[0] is not None else 0.0


def _users_for(line: ProductionLine | None) -> list[dict]:
    qs = EnergyUser.objects.filter(
        status=EnergyUser.STATUS_ENABLED, feishu_open_id__gt=""
    )
    if line is not None:
        qs = qs.filter(Q(lines=line) | Q(line=line)).distinct()
    return [
        {"open_id": u.feishu_open_id, "name": u.nickname or u.username}
        for u in qs
    ]


def _notify(
    *,
    energy: str,
    line: ProductionLine | None,
    scope_key: str,
    scope_label: str,
    stat_date: date_cls,
    stat_hour: int,
    usage: float,
    output: float,
    threshold: float,
    cfg,
) -> str:
    """发一张异常卡片并记录；返回 message_id。"""
    if FeishuAlertLog.objects.filter(
        energy=energy, scope_key=scope_key, stat_date=stat_date, stat_hour=stat_hour
    ).exists():
        return ""

    users = _users_for(line)
    detail = {
        "action": "detail",
        "energy": energy,
        "line": line.line_code if line is not None else "",
        "date": stat_date.isoformat(),
        "hour": stat_hour,
    }
    card = FS.build_alert_card(
        energy_label=LABEL[energy],
        scope_label=scope_label,
        date_text=stat_date.isoformat(),
        hour_text=f"{stat_hour:02d}:00—{(stat_hour + 1) % 24:02d}:00",
        usage=usage,
        output=output,
        threshold=threshold,
        unit=UNIT[energy],
        users=users,
        detail_value=detail,
    )
    message_id = FS.send_card(card, cfg=cfg)
    FeishuAlertLog.objects.create(
        energy=energy,
        line=line,
        scope_key=scope_key,
        stat_date=stat_date,
        stat_hour=stat_hour,
        usage_value=Decimal(str(round(usage, 3))),
        output_value=Decimal(str(round(output, 3))),
        threshold=Decimal(str(round(threshold, 3))),
        message_id=message_id,
        note=f"{scope_label} 无产量但{LABEL[energy]}超阈值",
    )
    return message_id


def scan(now: datetime | None = None) -> dict:
    """扫描上一个已结束小时，发送异常提醒。返回统计信息（便于命令输出）。"""
    now = now or datetime.now()
    cfg = FS.load_config()
    result = {"enabled": cfg.enabled, "checked": 0, "sent": 0, "skipped": 0, "errors": []}
    if not cfg.enabled:
        return result
    if not cfg.app_id or not cfg.app_secret or not cfg.chat_id:
        result["errors"].append("飞书配置不完整")
        return result
    thresholds = {
        "electric": float(cfg.electric_threshold or 0),
        "water": float(cfg.water_threshold or 0),
        "steam": float(cfg.steam_threshold or 0),
    }
    if not any(v > 0 for v in thresholds.values()):
        return result

    closed = (now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1))
    stat_date, stat_hour = closed.date(), closed.hour

    lines = list(
        ProductionLine.active_lines_qs().filter(node_type=ProductionLine.NODE_LINE)
    )
    for line in lines:
        output = _hour_output(line, stat_date, stat_hour)
        if output > 0:
            continue
        usage = _usage_series("electric", [(stat_date, stat_hour)], line=line)[0]
        if usage is None:
            continue
        result["checked"] += 1
        threshold = thresholds["electric"]
        if threshold <= 0 or usage <= threshold:
            continue
        try:
            mid = _notify(
                energy="electric",
                line=line,
                scope_key=line.line_code,
                scope_label=f"{line.line_name}（{line.line_code}）",
                stat_date=stat_date,
                stat_hour=stat_hour,
                usage=float(usage),
                output=float(output),
                threshold=threshold,
                cfg=cfg,
            )
            if mid:
                result["sent"] += 1
            else:
                result["skipped"] += 1
        except FS.FeishuError as exc:
            logger.warning("飞书异常通知失败：%s", exc)
            result["errors"].append(str(exc))

    # 水 / 汽：车间总表口径；全车间该小时无产量且用量超阈值
    workshop_output = _hour_output(None, stat_date, stat_hour)
    for energy in ("water", "steam"):
        threshold = thresholds[energy]
        if threshold <= 0:
            continue
        usage = _usage_series(energy, [(stat_date, stat_hour)])[0]
        if usage is None:
            continue
        result["checked"] += 1
        if workshop_output > 0 or usage <= threshold:
            continue
        try:
            mid = _notify(
                energy=energy,
                line=None,
                scope_key=SCOPE_WORKSHOP,
                scope_label="全车间",
                stat_date=stat_date,
                stat_hour=stat_hour,
                usage=float(usage),
                output=float(workshop_output),
                threshold=threshold,
                cfg=cfg,
            )
            if mid:
                result["sent"] += 1
            else:
                result["skipped"] += 1
        except FS.FeishuError as exc:
            logger.warning("飞书异常通知失败：%s", exc)
            result["errors"].append(str(exc))

    return result


def detail_card_from_value(value: dict) -> dict:
    """卡片回传：按按钮 value 重新生成详情卡片（含趋势图）。"""
    cfg = FS.load_config()
    energy = str(value.get("energy") or "electric")
    line_code = str(value.get("line") or "")
    stat_date = date_cls.fromisoformat(str(value.get("date")))
    stat_hour = int(value.get("hour") or 0)
    line = ProductionLine.objects.filter(line_code=line_code).first() if line_code else None
    bucket = [(stat_date, stat_hour)]
    usage = _usage_series(energy, bucket, line=line)[0]
    output = _output_series(bucket, line=line)[0]
    threshold = {
        "electric": cfg.electric_threshold,
        "water": cfg.water_threshold,
        "steam": cfg.steam_threshold,
    }.get(energy)
    return FS.build_detail_card(
        energy_label=LABEL.get(energy, energy),
        scope_label=(
            f"{line.line_name}（{line.line_code}）" if line is not None else "全车间"
        ),
        date_text=stat_date.isoformat(),
        hour_text=f"{stat_hour:02d}:00—{(stat_hour + 1) % 24:02d}:00",
        usage=float(usage) if usage is not None else None,
        output=float(output) if output is not None else None,
        threshold=float(threshold) if threshold is not None else None,
        unit=UNIT.get(energy, ""),
        users=_users_for(line),
    )


# ══════════════════════════════════════════════════════════════
#  单耗超标通知（v1.14.0 现场新增）
#  绑定树的 车间 / 类型 / 设备 每个口径逐小时对比「实际单耗 vs 标准单耗」，
#  超过系统参数设定的 x% 就推飞书群。标准单耗的解析与 range 接口同源：
#  本口径行（bd/bt/bw）→ 语义归类预设分项（ice_water / air / aux_all）
#  → 单线行标准 → 车间标准。
# ══════════════════════════════════════════════════════════════

from ..models import SystemParam  # noqa: E402
from ..models import MeterBindingAssignment, MeterBindingDevice, MeterBindingType, MeterBindingWorkshop  # noqa: E402
from . import standards as STD  # noqa: E402

PARAM_STANDARD_OVER_PERCENT = "alert.standard_over_percent"
SCOPE_UNIT_PREFIX = "unit:"


def standard_over_percent() -> float:
    """单耗超标通知阈值（%）：实际单耗 > 标准 × (1 + x/100) 时提醒。

    NULL / 0 = 关闭（系统参数页「飞书通知」组维护）。
    """
    row = SystemParam.objects.filter(key=PARAM_STANDARD_OVER_PERCENT).first()
    if row is None or row.value is None:
        return 0.0
    try:
        return max(0.0, float(row.value))
    except (TypeError, ValueError):
        return 0.0


def _binding_units() -> list[dict]:
    """计量绑定树的检查单元：设备(bd) / 类型(bt) / 车间(bw)，各带成员电表。

    单元去重：同一块表可能被多个设备引用，各层各自按表 id 去重。
    label 带所属车间（现场要求消息里要有车间相关信息）。
    """
    def _dedup(ids: list[int]) -> list[EnergyMeter]:
        """按 id 去重并保持顺序，批量取回（避免逐块表打一次查询）。"""
        uniq_ids = list(dict.fromkeys(ids))
        rows = EnergyMeter.objects.filter(id__in=uniq_ids).select_related("line", "energy_type")
        by_id = {r.id: r for r in rows}
        return [by_id[i] for i in uniq_ids if i in by_id]

    units: list[dict] = []
    for w in MeterBindingWorkshop.objects.all().order_by("id"):
        ws_meter_ids: list[int] = []
        for t in MeterBindingType.objects.filter(workshop=w).order_by("id"):
            t_meter_ids: list[int] = []
            for d in MeterBindingDevice.objects.filter(type=t).order_by("id"):
                d_meters = [
                    a.meter
                    for a in d.assignments.select_related("meter", "meter__energy_type", "meter__line")
                    if a.meter.enabled and a.meter.energy_type.type_code == EnergyType.ELECTRIC
                ]
                if not d_meters:
                    continue
                ids = list(dict.fromkeys(m.id for m in d_meters))
                t_meter_ids.extend(ids)
                ws_meter_ids.extend(ids)
                units.append(
                    {
                        "scope": f"bd:{d.id}",
                        "label": f"{t.name}·{d.name}（设备）",
                        "workshop": w.name,
                        "meters": _dedup(ids),
                    }
                )
            if t_meter_ids:
                units.append(
                    {
                        "scope": f"bt:{t.id}",
                        "label": f"{t.name}（类型）",
                        "workshop": w.name,
                        "meters": _dedup(t_meter_ids),
                    }
                )
        if ws_meter_ids:
            units.append(
                {
                    "scope": f"bw:{w.id}",
                    "label": "全部口径（车间）",
                    "workshop": w.name,
                    "meters": _dedup(ws_meter_ids),
                }
            )
    return units


def _meters_hour_usage(meters: list[EnergyMeter], stat_date: date_cls, stat_hour: int) -> float | None:
    """该小时一组电表的用量（SUMMABLE 宽容合计；无任何行 → None）。"""
    if not meters:
        return None
    total = (
        EnergyHourly.objects.filter(
            meter__in=[m.id for m in meters],
            stat_date=stat_date,
            stat_hour=stat_hour,
            quality__in=EnergyHourly.SUMMABLE,
        ).aggregate(t=Sum("consumption"))["t"]
    )
    return float(total) if total is not None else None


def _unit_line(meters: list[EnergyMeter]) -> ProductionLine | None:
    """成员表全部落在同一条真实产线时返回该线（产量与 @负责人用），否则 None。"""
    line_ids = {m.line_id for m in meters if m.line is not None and m.line.is_line}
    if len(line_ids) != 1:
        return None
    return ProductionLine.objects.filter(id=line_ids.pop()).first()


def _unit_standard(scope: str, meters: list[EnergyMeter]) -> tuple[float | None, str]:
    """检查单元的标准单耗（与 range 虚线同一套解析链）。

      ① 本口径行（bd:<id> / bt:<id> / bw:<id>）；
      ② 语义归类预设分项（ice_water / air / aux_all）；
      ③ 单一产线 → 该线行标准；
      ④ 车间标准。
    归类为纯瓶胚 / 调配且①未配置 → None（不检查，没有标准就不评判）。
    """
    own = STD.category_standard(scope, EnergyType.ELECTRIC)
    if own is not None:
        return own, "本口径配置"
    codes = [m.code for m in meters]
    cat, aux_only = STD.aux_standard_category_for(codes)
    if aux_only:
        if cat is not None:
            return STD.category_standard(cat, EnergyType.ELECTRIC), "预设辅机分项"
        return None, ""
    line = _unit_line(meters)
    if line is not None:
        line_std = STD.standard_for_line(line, EnergyType.ELECTRIC)
        if line_std is not None:
            return float(line_std), f"线标准（{line.line_name}）"
    ws = STD.workshop_standard(EnergyType.ELECTRIC)
    return (ws, "车间标准") if ws is not None else (None, "")


def scan_standard_over(now: datetime | None = None) -> dict:
    """扫描上一个已结束小时，车间 / 类型 / 设备单耗超标准的推飞书。"""
    now = now or datetime.now()
    cfg = FS.load_config()
    result = {"enabled": cfg.enabled, "checked": 0, "sent": 0, "skipped": 0, "errors": []}
    if not cfg.enabled or not cfg.app_id or not cfg.app_secret or not cfg.chat_id:
        return result
    pct = standard_over_percent()
    if pct <= 0:
        return result

    closed = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    stat_date, stat_hour = closed.date(), closed.hour
    hour_text = f"{stat_hour:02d}:00—{(stat_hour + 1) % 24:02d}:00"

    for unit in _binding_units():
        usage = _meters_hour_usage(unit["meters"], stat_date, stat_hour)
        if usage is None:
            continue
        line = _unit_line(unit["meters"])
        output = _hour_output(line, stat_date, stat_hour)
        if output <= 0:
            continue  # 产量为 0 / 缺失 → 单耗算不出，不评判
        actual = usage / output
        std, std_src = _unit_standard(unit["scope"], unit["meters"])
        if not std or std <= 0:
            continue
        result["checked"] += 1
        over_pct = (actual / std - 1) * 100
        if over_pct <= pct:
            continue

        scope_key = f"{SCOPE_UNIT_PREFIX}{unit['scope']}"[:32]
        if FeishuAlertLog.objects.filter(
            energy="electric", scope_key=scope_key, stat_date=stat_date, stat_hour=stat_hour
        ).exists():
            result["skipped"] += 1
            continue
        try:
            card = FS.build_standard_over_card(
                scope_label=unit["label"],
                workshop_label=unit["workshop"],
                date_text=stat_date.isoformat(),
                hour_text=hour_text,
                usage=usage,
                output=output,
                actual=round(actual, 3),
                standard=round(std, 3),
                over_pct=round(over_pct, 1),
                threshold_pct=pct,
                users=_users_for(line),
            )
            message_id = FS.send_card(card, cfg=cfg)
            FeishuAlertLog.objects.create(
                energy="electric",
                line=line,
                scope_key=scope_key,
                stat_date=stat_date,
                stat_hour=stat_hour,
                usage_value=Decimal(str(round(usage, 3))),
                output_value=Decimal(str(round(output, 3))),
                threshold=Decimal(str(round(std, 3))),
                message_id=message_id,
                note=f"{unit['workshop']} · {unit['label']} 单耗 {actual:.3f} 超标准 {std:.3f} 达 {over_pct:.1f}%",
            )
            result["sent"] += 1
        except FS.FeishuError as exc:
            logger.warning("单耗超标通知失败：%s %s", unit["label"], exc)
            result["errors"].append(str(exc))
    return result
