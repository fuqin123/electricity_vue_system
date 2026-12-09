"""飞书异常通知扫描（v1.9.0）。

规则（当前现场最关心的那条）：
  · 某个小时**没有产量**，但用电 / 用水 / 用汽超过系统配置的阈值 → 发飞书提醒。
  · 电按单条产线判断（只有电有分线计量）；水 / 汽按整个车间判断。
  · 同一「能源 + 范围 + 日期 + 小时」只提醒一次（FeishuAlertLog 唯一键）。

通知卡片包含：
  · 该小时的具体用量与产量、阈值；
  · 24 小时「用量柱 + 产量线」趋势图（异常小时红色高亮）；
  · @ 对应产线负责人（EnergyUser 绑定该线且有飞书 open_id）。
"""

from __future__ import annotations

import logging
from datetime import date as date_cls
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Sum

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
from . import business_day as B
from . import feishu as FS
from .feishu_chart import render_usage_chart_png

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
        qs = qs.filter(line=line)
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

    prod_day = B.production_day(datetime.combine(stat_date, time(stat_hour)))
    buckets = B.day_hours(prod_day)
    usages = _usage_series(energy, buckets, line=line)
    outputs = _output_series(buckets, line=line)
    highlight = B.hour_index(prod_day, stat_date, stat_hour)
    png = render_usage_chart_png(usages, outputs, highlight_index=highlight)
    image_key = FS.upload_image(png, cfg=cfg)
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
        image_key=image_key,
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
    prod_day = B.production_day(datetime.combine(stat_date, time(stat_hour)))
    buckets = B.day_hours(prod_day)
    usages = _usage_series(energy, buckets, line=line)
    outputs = _output_series(buckets, line=line)
    highlight = B.hour_index(prod_day, stat_date, stat_hour)
    png = render_usage_chart_png(usages, outputs, highlight_index=highlight)
    image_key = FS.upload_image(png, cfg=cfg)
    usage = usages[highlight] if highlight is not None and 0 <= highlight < len(usages) else None
    output = outputs[highlight] if highlight is not None and 0 <= highlight < len(outputs) else None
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
        image_key=image_key,
        users=_users_for(line),
    )
