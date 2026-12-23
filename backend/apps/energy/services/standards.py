"""标准单耗的取数与瓶型容量解析 —— 配置端与显示端共用这一份。"""

from __future__ import annotations

import re
from decimal import Decimal

from ..models import EnergyType, ProductionLine, StandardUnitConsumption, WorkshopStandard

_CAPACITY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|mL|ML|l|L)\b")
#: v1.13.3 三段式「品相/容量/入数」的第 2 段（容量可带单位也可不带）
_SLASH_CAPACITY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|mL|ML|l|L)?")


def capacity_from_product(product: str | None) -> str:
    """提取瓶型容量，统一带单位返回（如「500ml」）；没有容量信息时返回空串。

    兼容三种历史格式：
      · v1.13.3 起「品相/容量/入数」三段式（如 百事/500/24）—— 取第 2 段，
        不带单位时补 ml（容量编码本身就是 ml 值）；
      · v1.9.1 的「品相 容量」（如 百事 500，空格两段式）—— 没有单位信息，
        正则不命中，仍返回空串（与旧口径一致，等下一轮采集写出三段式即自愈）；
      · 更早的「品相 容量ml」（如 冰红茶 500ml）—— 按原正则在全文里找。
    """
    text = (product or "").strip()
    parts = text.split("/")
    if len(parts) >= 2:
        match = _SLASH_CAPACITY_RE.fullmatch(parts[1].strip())
        if match:
            number, unit = match.group(1), (match.group(2) or "ml").lower()
            return f"{number}{'ml' if unit == 'ml' else 'L'}"
        return ""
    match = _CAPACITY_RE.search(text)
    if not match:
        return ""
    number, unit = match.group(1), match.group(2).lower()
    return f"{number}{'ml' if unit == 'ml' else 'L'}"


def standard_for_line(
    line: ProductionLine, energy_code: str = EnergyType.ELECTRIC
) -> Decimal | None:
    """某条产线当前瓶型的标准单耗。

    优先匹配 `line.product` 中的瓶型容量；没有匹配时退回该线第一条已标定值。
    `value=0` 视为未配置（界面显示 `-`，且不能画成 0 目标线）。
    """
    rows = StandardUnitConsumption.objects.filter(
        line=line,
        energy_type__type_code=energy_code,
        value__isnull=False,
        value__gt=0,
    )
    capacity = capacity_from_product(line.product)
    if capacity:
        row = rows.filter(bottle_capacity__iexact=capacity).first()
        if row is not None:
            return row.value
    row = rows.order_by("bottle_capacity", "id").first()
    return row.value if row is not None else None


def workshop_standard(energy_code: str = EnergyType.ELECTRIC) -> float | None:
    """车间标准单耗（v1.13.5）：优先读「车间标准单耗」配置（按能源一行）。

    电（kWh/标箱）未配置时退回旧行为 = 各线按当前瓶型标准的算术平均；
    水 / 汽（kg/标箱）没有分线实测，未配置时如实返回 None。
    配置值 NULL / 0 视为未标定。
    """
    row = WorkshopStandard.objects.filter(
        energy_type__type_code=energy_code,
        category=WorkshopStandard.CATEGORY_WORKSHOP,
    ).first()
    if row is not None and row.value is not None and row.value > 0:
        return float(row.value)
    if energy_code == EnergyType.ELECTRIC:
        return _line_average_standard()
    return None


def category_standard(category: str, energy_code: str = EnergyType.ELECTRIC) -> float | None:
    """某个统计口径的标准单耗（kWh/标箱）。

    v1.14.0：口径键除预设（workshop / ice_water / air / aux_all）外，还支持
    计量绑定树的选择对象（`bw:<id>` / `bt:<id>` / `bd:<id>`，现场要求调配等
    任何车间 / 类型 / 设备都可配标准）。未配置 / 0 如实返回 None，绝不回退
    到车间标准 —— 分项标准与车间标准是两笔账，混用会把「未标定」伪装成
    「已标定」。
    """
    if category == WorkshopStandard.CATEGORY_WORKSHOP:
        return workshop_standard(energy_code)
    row = WorkshopStandard.objects.filter(
        energy_type__type_code=energy_code, category=category
    ).first()
    if row is not None and row.value is not None and row.value > 0:
        return float(row.value)
    return None


def _line_average_standard() -> float | None:
    """旧行为兜底：每条线取当前瓶型标准后的算术平均；一条都没标定为 None。"""
    values: list[float] = []
    for line in ProductionLine.active_lines_qs():
        value = standard_for_line(line)
        if value is not None:
            values.append(float(value))
    return round(sum(values) / len(values), 2) if values else None


def workshop_standard_map() -> dict[str, float | None]:
    """一次取全三种能源的车间标准（range 接口 / 报表头用），缺配置为 None。"""
    out = {code: None for code in (EnergyType.ELECTRIC, EnergyType.WATER, EnergyType.STEAM)}
    for row in WorkshopStandard.objects.filter(
        category=WorkshopStandard.CATEGORY_WORKSHOP
    ).select_related("energy_type"):
        if row.value is not None and row.value > 0:
            out[row.energy_type.type_code] = float(row.value)
    # 电未配置时保持旧行为（各线平均），水 / 汽如实 None
    if out.get(EnergyType.ELECTRIC) is None:
        out[EnergyType.ELECTRIC] = _line_average_standard()
    return out
