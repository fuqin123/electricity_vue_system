"""成本水每日采集与水利用率（v1.8.8）。

外部接口：`GET http://10.113.2.196:5000/api/energy/carbohydrate`
返回（示例）：

    {"meta":{"status":200,"msg":"碳水车间 2026-12-01 总用量 2956.394（9 条）"},
     "data":{"date":"2026-12-01","workshop":"碳水车间",
             "total_water_usage":2956.394,"record_count":9,"non_zero_count":5}}

口径（与现场确认）：
  · 接口每天 11:00 更新**上一自然日**的数据 → 采集任务 11:30 拉取；
  · 成本水用量 = 接口的 `total_water_usage`；
  · 总用水量 = 本系统启用中的水表在**同一生产日 06:00—次日 06:00** 的小时用量合计
    （v1.8.8 起与用量计量统一，不再按自然日切分）；
  · 水利用率 = 成本水 × 0.65 ÷ 总用水量 × 100%，总用水量缺失 / ≤0 时为 None。

⚠ 只有每日数据，页面只提供「日」粒度；不要把它塞进小时/月序列。
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from datetime import date as date_cls
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from ..models import CostWaterDaily, EnergyDaily, EnergyHourly, EnergyMeter, EnergyType
from . import business_day as B

logger = logging.getLogger(__name__)

#: 现场接口地址；可用环境变量覆盖（测试 / 换地址不必改代码）
DEFAULT_URL = "http://10.113.2.196:5000/api/energy/carbohydrate"
#: 水利用率公式里的系数
FACTOR = Decimal("0.65")
#: 每天拉取上一日成本水的时刻
FETCH_HOUR = 11
FETCH_MINUTE = 30


class CostWaterError(Exception):
    """成本水接口 / 响应异常（带现场可读原因）。"""


def api_url() -> str:
    return os.environ.get("EEP_COST_WATER_URL", DEFAULT_URL)


def fetch_payload(url: str | None = None, timeout: float = 10.0) -> dict:
    """请求外部接口并返回原始 JSON（不落库）。"""
    target = url or api_url()
    req = urllib.request.Request(
        target,
        headers={"Accept": "application/json", "User-Agent": "eep-collector/1.8.8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise CostWaterError(f"成本水接口 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise CostWaterError(f"成本水接口网络错误：{exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001
        raise CostWaterError(f"成本水接口请求失败：{type(exc).__name__}: {exc}") from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CostWaterError(f"成本水响应不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise CostWaterError("成本水响应结构不是对象")
    return payload


def store_payload(payload: dict) -> CostWaterDaily:
    """校验并落库（按接口返回的日期 upsert）。"""
    meta = payload.get("meta") or {}
    status = meta.get("status")
    if status is not None and int(status) != 200:
        raise CostWaterError(f"成本水接口业务码异常：{meta}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise CostWaterError("成本水响应缺少 data 对象")
    raw_date = data.get("date")
    try:
        stat_date = date_cls.fromisoformat(str(raw_date))
    except ValueError as exc:
        raise CostWaterError(f"成本水日期无法解析：{raw_date}") from exc
    try:
        value = Decimal(str(data.get("total_water_usage")))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise CostWaterError(f"成本水用量无法转成数值：{data.get('total_water_usage')}") from exc

    obj, _created = CostWaterDaily.objects.update_or_create(
        stat_date=stat_date,
        defaults={
            "workshop": str(data.get("workshop") or "")[:64],
            "total_water_usage": value,
            "record_count": int(data.get("record_count") or 0),
            "non_zero_count": int(data.get("non_zero_count") or 0),
            "meta_msg": str(meta.get("msg") or "")[:200],
            "raw": payload,
        },
    )
    return obj


def fetch_and_store(url: str | None = None, timeout: float = 10.0) -> CostWaterDaily:
    return store_payload(fetch_payload(url=url, timeout=timeout))


def if_due(now: datetime) -> bool:
    """11:30 之后、且「上一自然日」还没有成本水记录时才需要拉取。

    ⚠ 用自然日而不是生产日：对方接口按自然日汇总（11:30 拉昨天）。
      如果对方数据滞后（返回的日期还不是昨天），下一轮会继续重试，
      不会因为「已经采到一条旧日期」就永远跳过昨天。
    """
    due_at = now.replace(hour=FETCH_HOUR, minute=FETCH_MINUTE, second=0, microsecond=0)
    if now < due_at:
        return False
    yesterday = (now - timedelta(days=1)).date()
    if CostWaterDaily.objects.filter(stat_date=yesterday).exists():
        return False
    # 对方数据滞后（例如周末不更新）时不要每 5 分钟打一次接口：
    # 30 分钟内已经拉过（哪怕拿到的是旧日期）就先跳过，半小时后再试。
    return not CostWaterDaily.objects.filter(
        updated_at__gte=now - timedelta(minutes=30)
    ).exists()


def _total_water_map(start: date_cls, end: date_cls, now: datetime | None = None) -> dict[date_cls, float]:
    """本系统水表按**生产日**（06:00—次日 06:00）的用量合计 —— v1.12.0 起读**日汇总**。

    v1.8.8 版本逐小时 SUMMABLE 求和；水表传输长期不稳后，小时合计缺数 / 偏小
    （v1.12.0 的日边界相减值与估算值只落在日汇总，小时表里没有），成本水页与
    水单耗的「总用水量」随之停更（B-567 同族）。现在的口径：
      · 已结算生产日（< 当前生产日）→ 优先读日汇总行（含 estimated 估算值），
        没有日行的天回退小时合计；
      · 当前生产日（还在进行）→ 优先小时合计（日行只是 06:30 的残缺快照），
        没有小时数据的时刻回退日行。
    缺数不补 0：两种来源都没有的天不出现在 map（调用方按 None 处理）。
    浮点累加的尾巴统一保留 3 位小数。
    """
    now = now or datetime.now()
    today_pd = B.production_day(now)
    meters = list(
        EnergyMeter.objects.filter(energy_type__type_code=EnergyType.WATER, enabled=True)
    )
    if not meters:
        return {}
    water_type_id = meters[0].energy_type_id
    line_ids = list({m.line_id for m in meters if m.line_id})

    # 来源①：日汇总（车间水行，含 estimated 估算值）
    daily_by_day: dict[date_cls, float] = {
        r["stat_date"]: float(r["consumption"])
        for r in EnergyDaily.objects.filter(
            energy_type_id=water_type_id,
            line_id__in=line_ids,
            stat_date__gte=start,
            stat_date__lte=end,
            consumption__isnull=False,
        ).values("stat_date", "consumption")
    }
    # 来源②：小时合计（按生产日归集）
    hourly_rows = EnergyHourly.objects.filter(
        B.hour_q(B.day_start(start), B.day_end(end)),
        meter__in=meters,
        quality__in=EnergyHourly.SUMMABLE,
        consumption__isnull=False,
    ).values_list("stat_date", "stat_hour", "consumption")
    hourly_by_day: dict[date_cls, float] = {}
    for stat_date, stat_hour, consumption in hourly_rows:
        day = B.day_of_hour(stat_date, stat_hour)
        hourly_by_day[day] = hourly_by_day.get(day, 0.0) + float(consumption or 0)

    out: dict[date_cls, float] = {}
    day = start
    while day <= end:
        if day == today_pd:
            primary, fallback = hourly_by_day.get(day), daily_by_day.get(day)
        else:
            primary, fallback = daily_by_day.get(day), hourly_by_day.get(day)
        value = primary if primary is not None else fallback
        if value is not None:
            out[day] = round(value, 3)
        day += timedelta(days=1)
    return out


def _utilization(cost: float | None, total: float | None) -> float | None:
    if cost is None or total is None or total <= 0:
        return None
    return round(float(Decimal(str(cost)) * FACTOR / Decimal(str(total)) * 100), 3)


def daily_series(start: date_cls, end: date_cls) -> dict:
    """按生产日返回「总用水量 / 成本水用量 / 水利用率」。

    成本水行按外部接口的 `data.date` 落库；这里用同一个日期作为生产日键，
    总用水量则取该生产日 06:00—次日 06:00 的水表合计。
    """
    totals = _total_water_map(start, end)
    cost_rows = {
        r.stat_date: r
        for r in CostWaterDaily.objects.filter(stat_date__gte=start, stat_date__lte=end)
    }
    rows: list[dict] = []
    cursor = start
    while cursor <= end:
        cost = cost_rows.get(cursor)
        total = totals.get(cursor)
        cost_t = round(float(cost.total_water_usage), 3) if cost is not None else None
        if total is not None or cost_t is not None:
            rows.append(
                {
                    "date": cursor.isoformat(),
                    "totalWaterT": total,
                    "costWaterT": cost_t,
                    "utilization": _utilization(cost_t, total),
                    "costWaterPresent": cost is not None,
                    "fetchedAt": cost.updated_at.isoformat() if cost is not None else None,
                }
            )
        cursor += timedelta(days=1)

    latest = None
    for row in reversed(rows):
        if row["costWaterT"] is not None:
            latest = row
            break
    if latest is None and rows:
        latest = rows[-1]
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "factor": float(FACTOR),
        "rows": rows,
        "latest": latest,
    }
