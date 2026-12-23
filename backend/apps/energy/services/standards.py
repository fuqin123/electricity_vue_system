"""标准单耗的取数与瓶型容量解析 —— 配置端与显示端共用这一份。"""

from __future__ import annotations

import re
from decimal import Decimal

from ..models import (
    EnergyMeter,
    EnergyType,
    ProductionLine,
    StandardUnitConsumption,
    WorkshopStandard,
)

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


# ══════════════════════════════════════════════════════════════
#  计量语义归类（v1.14.0）—— range 标准虚线与「单耗超标通知」共用
#  放在这里而不是 api.py：告警扫描（services 层）也要用，避免循环导入。
# ══════════════════════════════════════════════════════════════


def standard_meter_category(m: EnergyMeter) -> str:
    """标准虚线判定的**放宽版**归类。

    与日报分项的严格口径（节点优先、只认辅机节点）不同：计量绑定树允许把
    **产线节点上的设备表**绑进辅机设备组 —— 生产实测「冰水机」设备组里有
    E-A5-03（五线冰水机电表，挂 W104、usage_type=生产线用电）。选这个设备组
    看用量时，现场要的就是冰水口径。所以按**设备语义关键词**归类，不卡节点：

      ice / air / preform / blend / other（生产线、吹瓶机等不属于任何分项）。

    关键词顺序：调配 → 高压/低压 → 瓶胚 → 冰水（E-AUX-3-9 名称同时含
    「高压」「瓶胚」，现场归「高压」，高压必须先判）。
    """
    text = f"{m.device_name or ''}{m.name or ''}{m.usage_type or ''}"
    node = (m.line.line_code or "").upper() if m.line_id else ""
    if "BLEND" in node or "调配" in text:
        return "blend"
    if "高压" in text or "低压" in text:
        return "air"
    if "瓶胚" in text:
        return "preform"
    if "冰水" in text:
        return "ice"
    if m.line is not None and m.line.node_type == ProductionLine.NODE_AUX:
        return "ice"  # 辅机节点上未识别的表按冰水兜底（现场冰水泵 / 主机 / 塔）
    return "other"


def aux_standard_category_for(codes: list[str]) -> tuple[str | None, bool]:
    """按一组计量点编码判断辅机标准口径，返回 `(category, aux_only)`。

      · category：ice_water / air / aux_all，或 None；
      · aux_only：命中集合是否整体属于辅机分项语义。

    判定：
      · 含生产线 / 吹瓶机等 other 表（多线聚合、产线单表、线节点选择）
        → (None, False) —— 调用方回退既有口径（线标准 / 车间标准）；
      · 全部冰水 → (ice_water, True)；全部高低压 → (air, True)；
        冰水 + 高低压混合 → (aux_all, True)；
      · 纯辅机语义但混入瓶胚 / 调配 → (None, True) —— 无预设标准，
        调用方下发 null（配置了对应 bt/bd 行则更早命中，不会走到这里）。
    """
    if not codes:
        return None, False
    meters = list(EnergyMeter.objects.filter(code__in=codes).select_related("line", "energy_type"))
    if not meters or len(meters) != len(codes):
        return None, False
    cats: set[str] = set()
    for m in meters:
        if m.energy_type.type_code != EnergyType.ELECTRIC:
            return None, False
        cats.add(standard_meter_category(m))
    if "other" in cats:
        return None, False
    if cats == {"ice"}:
        return WorkshopStandard.CATEGORY_ICE_WATER, True
    if cats == {"air"}:
        return WorkshopStandard.CATEGORY_AIR, True
    if cats <= {"ice", "air"}:
        return WorkshopStandard.CATEGORY_AUX_ALL, True
    return None, True
