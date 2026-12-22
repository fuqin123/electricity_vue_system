"""产量 PLC 采集（v1.8.0）。

现场设备是西门子 **S7-200 SMART**，通过以太网（默认 102 端口）读取 DB / M / I / Q / V 区。
传输层用 `python-snap7>=3`（纯 Python，不再需要 `snap7.dll`）；没有 PLC 时用
`PlcDevice.mode = simulated` 生成可重复的递增数据，页面、绑定、采集链路都能先跑通。

产量口径（与现有 `production_hourly` 对齐）：
  · 累计计数器：本次读数 − 上次读数 = 本区间增量，累加到读数**所属小时**；
  · 瞬时值：本次读数就是本区间产量，直接累加（只在 PLC 已经按区间计数时使用）；
  · 负数 / 超过单次上限的增量视为换表 / 归零 / 尖峰，**不写产量**，只重置基准；
  · 一个 PLC 点可以被多个绑定设备引用，增量按设备分别落到其 `line`；没有
    `line` 或 `counts_output=False` 的设备只采集、不计产；
  · 小时采集只负责小时箱数 / 标箱，不写 PLC；
  · 10 分钟实时采集用独立基准，写 `production_realtime`，并把
    最近 1 小时产量差值（滚动窗口，v1.9.4）写 VD200、
    最近 10 分钟箱数差值写 VD204（不写标箱值）。

⚠ 采集只在后台/命令行触发，接口层不直接连 PLC —— Web 请求不能被设备超时拖住。
"""

from __future__ import annotations

import logging
import struct
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum

from ..models import (
    CapacityCode,
    InCountCode,
    PlcDevice,
    PlcPoint,
    PlcReading,
    ProductionCaseHourly,
    ProductionCounterHourly,
    ProductionHourly,
    ProductionLine,
    ProductionRealtime,
    VarietyCode,
)
from . import data_quality as DQ

logger = logging.getLogger(__name__)

Q3 = Decimal("0.001")

#: 回写地址（v1.9.4）：VD200 = 最近 1 小时产量差值（滚动窗口，每 10 分钟刷新），
#: VD204 = 最近 10 分钟箱数差值。VD200 不再写「当前小时累计」/「小时差值」。
HOURLY_CASES_DB = 1
HOURLY_CASES_OFFSET = 200
REALTIME_CASES_OFFSET = 204

#: 产量实时采集节拍（秒）。v1.9.5 起判定不再按「距上次 ≥ 本值」，而是按
#: 「本 10 分钟槽是否已采」（见 collect_production_realtime._due_devices），
#: 槽位对齐 :00/:10/:20… 整分；本常量保留作节拍口径说明。
REALTIME_INTERVAL_SECONDS = 600

#: 库内数据类型 → struct 解码格式（S7 为大端）
_STRUCT_FMT = {
    PlcPoint.DT_BYTE: ">B",
    PlcPoint.DT_UINT16: ">H",
    PlcPoint.DT_INT16: ">h",
    PlcPoint.DT_UINT32: ">I",
    PlcPoint.DT_INT32: ">i",
    PlcPoint.DT_FLOAT32: ">f",
}

#: 库内区域 → python-snap7 的 Area 名称
_S7_AREA = {"DB": "DB", "M": "MK", "I": "PE", "Q": "PA"}


class PlcReadError(Exception):
    """PLC 连接 / 读取失败（带现场可读的原因）。"""


#: 未显式配置 sim_rate 时的默认速率（箱数每小时 1000）
SIMULATED_DEFAULT_RATE = {
    PlcPoint.ROLE_CASE: Decimal("1000"),
}


def simulated_value(point: PlcPoint, now: datetime) -> Decimal:
    """模拟读数。

    · 箱数：默认 1000/h（累计）；
    · 品相 / 容量 / 入数：按点位配置的 sim_base（默认 0），便于联调编码映射；
    · 其他情况：`sim_base + sim_rate × 从 epoch 起的小时数`。
    """
    rate = Decimal(point.sim_rate or 0)
    if rate == 0:
        rate = SIMULATED_DEFAULT_RATE.get(point.role, Decimal("0"))
    hours = Decimal(str(now.timestamp())) / Decimal(3600)
    return (point.sim_base + rate * hours).quantize(Q3)


def decode_value(raw: bytes, point: PlcPoint) -> Decimal:
    """按点位的数据类型解码原始字节（bool 取指定位）。"""
    if point.data_type == PlcPoint.DT_BOOL:
        if not raw:
            raise PlcReadError("bool 点位读到的字节为空")
        bit = int(point.bit_offset or 0)
        if not 0 <= bit <= 7:
            raise PlcReadError("bool 位偏移必须在 0—7")
        return Decimal(1 if (raw[0] >> bit) & 1 else 0)
    fmt = _STRUCT_FMT.get(point.data_type)
    if fmt is None:
        raise PlcReadError(f"不支持的数据类型：{point.data_type}")
    size = struct.calcsize(fmt)
    if len(raw) < size:
        raise PlcReadError(f"读取长度不足：需要 {size} 字节，实际 {len(raw)}")
    value = struct.unpack(fmt, raw[:size])[0]
    return Decimal(str(value)).quantize(Q3)


def _read_raw(client, point: PlcPoint) -> bytes:
    """从 snap7 Client 读取点位原始字节。"""
    from snap7.type import Area

    if point.area in (PlcPoint.AREA_DB, PlcPoint.AREA_V):
        # S7-200 SMART 的 V 区在协议上就是 DB1（VB302 → DB1.DBB302），
        # 现场验证过的读法统一用 read_area(Area.DB, db_number, start, size)。
        db_number = int(point.db_number or 1) if point.area == PlcPoint.AREA_DB else 1
        return bytes(client.read_area(Area.DB, db_number, int(point.start_offset), point.size))

    area = getattr(Area, _S7_AREA.get(point.area, "DB"))
    return bytes(client.read_area(area, 0, int(point.start_offset), point.size))


def _connect_client(device: PlcDevice):
    """建立一台西门子 PLC 的 snap7 连接（读取与回写共用同一套参数）。"""
    if not device.host:
        raise PlcReadError("PLC IP 未配置")
    try:
        from s7 import Client
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可执行提示
        raise PlcReadError(
            "未安装 python-snap7，请执行 pip install python-snap7==3.6.0"
        ) from exc

    client = Client()
    timeout = max(0.2, (device.timeout_ms or 3000) / 1000)
    try:
        # S7-200 SMART 现场实测需要 PG 连接类型（3），与 `scripts/plc_snap_test.py`
        # 一致；snap7 3.x 才有该方法，老版本 / 其他型号没有就保持默认。
        if hasattr(client, "set_connection_type"):
            try:
                client.set_connection_type(3)
            except Exception:  # noqa: BLE001 - 不支持时按默认连接类型继续
                pass
        client.connect(device.host, int(device.rack), int(device.slot), int(device.port or 102))
        if hasattr(client, "set_timeout"):
            try:
                client.set_timeout(timeout)
            except Exception:  # noqa: BLE001 - 超时设置失败不阻断读取
                pass
        return client
    except Exception:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        raise


def _read_snap7(device: PlcDevice, points: list[PlcPoint]) -> list[dict]:
    client = _connect_client(device)
    try:
        out: list[dict] = []
        for point in points:
            try:
                raw = _read_raw(client, point)
                out.append({"point": point, "value": decode_value(raw, point), "error": ""})
            except PlcReadError as exc:
                out.append({"point": point, "value": None, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - 单点失败不拖垮整台 PLC
                out.append({"point": point, "value": None, "error": str(exc)})
        return out
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass


def _hourly_cases_payload(cases: Decimal) -> bytearray:
    """VD200 的写入内容：32 位有符号整数（S7-200 SMART 的 VD = DB1.DBD）。"""
    value = int(Decimal(cases).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return bytearray(struct.pack(">i", value))


def _write_realtime_cases(
    device: PlcDevice, rolling_cases: Decimal, slot_cases: Decimal
) -> None:
    """把最近 1 小时产量差值与最近 10 分钟箱数差值写到对应 PLC。

    V 区在 S7-200 SMART 协议上就是 DB1：
      · VD200 = 最近 1 小时产量差值（滚动窗口，如 9:10 的读数 − 8:10 的读数）；
      · VD204 = 最近 10 分钟箱数差值。
    只写箱数，不写标箱值；写入失败由调用方记录，不反向影响采集。
    """
    client = _connect_client(device)
    try:
        client.db_write(
            HOURLY_CASES_DB, HOURLY_CASES_OFFSET, _hourly_cases_payload(rolling_cases)
        )
        client.db_write(
            HOURLY_CASES_DB, REALTIME_CASES_OFFSET, _hourly_cases_payload(slot_cases)
        )
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass


def read_points(device: PlcDevice, *, now: datetime | None = None, force_simulated: bool = False) -> list[dict]:
    """读取一台 PLC 的全部启用点位，返回 `[{point, value, error}]`。

    `force_simulated=True` 用于没有设备时联调：即使 mode=snap7 也走模拟值。
    """
    now = now or datetime.now()
    points = list(device.points.filter(enabled=True).order_by("sort", "code"))
    if not points:
        return []
    if force_simulated or device.mode == PlcDevice.MODE_SIMULATED:
        return [
            {"point": p, "value": simulated_value(p, now), "error": ""}
            for p in points
        ]
    try:
        return _read_snap7(device, points)
    except PlcReadError as exc:
        return [{"point": p, "value": None, "error": str(exc)} for p in points]
    except Exception as exc:  # noqa: BLE001
        return [{"point": p, "value": None, "error": str(exc)} for p in points]


def _scaled(value: Decimal, point: PlcPoint) -> Decimal:
    return (value * Decimal(point.scale or 1)).quantize(Q3)


def _hour_bucket(now: datetime) -> tuple[object, int]:
    """读数归到**刚结束的那个自然小时**（v1.8.4）。

    PLC 与能源一样每小时采一次：11:05 采到的累计值，与 10:05 的读数相减，
    得到的就是 10:00—11:00 这一个小时的产量，必须记在 10 点，而不是 11 点。
    若仍按「读数所在的小时」归属，切到小时采集后 11 点只会拿到 5 分钟的增量。
    """
    anchor = now.replace(minute=0, second=0, microsecond=0) - timedelta(seconds=1)
    return anchor.date(), anchor.hour


def _round_cases(value: Decimal) -> Decimal:
    """标箱数取整：现场口径是四舍五入，不用银行家舍入。"""
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _code_for_line(model, code: int, line_id: int | None):
    """线别优先的编码映射解析（v1.13.1 多线别版）：先查绑定该线的行，再回退全线通用行。

    映射行的 `lines` 可绑定**多个**产线（空 = 全线通用）；不同产线的 PLC 读到
    相同编码可对应不同映射。`line_id` 为 None（点位未绑定产线）时只查通用行。
    """
    candidates = list(model.objects.filter(code=code, enabled=True))
    if line_id is None:
        for row in candidates:
            if not row.lines.exists():
                return row
        return None
    for row in candidates:
        if row.lines.filter(id=line_id).exists():
            return row
    for row in candidates:
        if not row.lines.exists():
            return row
    return None


def collect_device(
    device: PlcDevice,
    *,
    now: datetime | None = None,
    force_simulated: bool = False,
) -> dict:
    """读取一台 PLC 并把增量写入 `production_hourly`。

    返回统计：`{ok, points, failed, written, lines, error}`，供命令/接口展示。
    """
    now = now or datetime.now()
    stat_date, stat_hour = _hour_bucket(now)
    results = read_points(device, now=now, force_simulated=force_simulated)
    if not results:
        return {"ok": False, "points": 0, "failed": 0, "written": 0, "lines": [], "error": "没有启用的点位"}

    # 每线累计：箱数 + 当前品相 / 容量 / 入数编码（瞬时）
    line_roles: dict[int, dict[str, object]] = {}
    failed = 0
    notes: list[str] = []
    code_roles = (PlcPoint.ROLE_VARIETY, PlcPoint.ROLE_CAPACITY, PlcPoint.ROLE_IN_COUNT)

    def bucket(line_id: int) -> dict[str, object]:
        return line_roles.setdefault(
            line_id,
            {
                "case": Decimal(0),
                "case_seen": False,
                "variety": None,
                "capacity": None,
                "in_count": None,
            },
        )

    with transaction.atomic():
        for item in results:
            point: PlcPoint = item["point"]
            value: Decimal | None = item["value"]
            error = item["error"]
            if value is None:
                failed += 1
                point.last_ok = False
                point.last_error = error[:200]
                point.save(update_fields=["last_ok", "last_error", "updated_at"])
                PlcReading.objects.create(
                    point=point, collect_time=now, value=None, ok=False, error=error[:200]
                )
                continue

            # 只有「箱数」是累计计数；品相 / 容量 / 入数是当前选择的编码，
            # 不参与差值，也不受单次增量上限约束。
            delta = Decimal(0)
            case_valid = False
            if point.role == PlcPoint.ROLE_CASE:
                if point.counter_mode == PlcPoint.MODE_INSTANT:
                    delta = _scaled(value, point)
                    case_valid = True
                elif point.last_value is not None:
                    diff = value - point.last_value
                    if diff < 0:
                        notes.append(f"{point.code} 累计值回退（{point.last_value}→{value}），只重置基准")
                    else:
                        delta = _scaled(diff, point)
                        # 真实的 0 增量是有效产量（停机一小时），必须照常写 0；
                        # 但回退 / 超上限属于异常读数，不能伪装成 0 产量。
                        case_valid = True
                if point.max_hourly is not None and delta > Decimal(point.max_hourly):
                    notes.append(f"{point.code} 增量 {delta} 超过上限 {point.max_hourly}，未计入产量")
                    delta = Decimal(0)
                    case_valid = False

            point.last_value = value
            point.last_at = now
            point.last_ok = True
            point.last_error = ""
            point.save(update_fields=["last_value", "last_at", "last_ok", "last_error", "updated_at"])
            PlcReading.objects.create(point=point, collect_time=now, value=value, ok=True)

            seen_lines: set[int] = set()
            for assignment in point.production_assignments.select_related("device").all():
                bound = assignment.device
                if not bound.counts_output or bound.line_id is None:
                    continue
                # 同一个点位可能被同一产线的多个设备勾选（共享计数器）——
                # 按「产线 × 点位」只计一次，避免重复放大产量。
                if bound.line_id in seen_lines:
                    continue
                seen_lines.add(bound.line_id)
                slot = bucket(bound.line_id)
                if point.role in code_roles:
                    slot[point.role] = int(value)
                    continue
                if point.role == PlcPoint.ROLE_CASE:
                    if case_valid:
                        slot["case_seen"] = True
                    if delta > 0:
                        slot["case"] = Decimal(slot["case"]) + delta

        written = 0
        for line_id, slot in line_roles.items():
            if not slot["case_seen"]:
                continue
            cases = Decimal(slot["case"])
            variety = (
                _code_for_line(VarietyCode, slot["variety"], line_id)
                if slot["variety"] is not None else None
            )
            capacity = (
                _code_for_line(CapacityCode, slot["capacity"], line_id)
                if slot["capacity"] is not None else None
            )
            in_code = (
                _code_for_line(InCountCode, slot["in_count"], line_id)
                if slot["in_count"] is not None else None
            )
            actual_in = in_code.in_count if in_code is not None else None
            standard_in = capacity.standard_in_count if capacity is not None else None
            matched = bool(variety and capacity and in_code and standard_in and standard_in > 0)

            missing = []
            if variety is None:
                missing.append("品相")
            if capacity is None:
                missing.append("容量")
            if in_code is None:
                missing.append("入数")
            if standard_in is None or standard_in <= 0:
                missing.append("标准入数")

            # v1.9.1：标箱 = 箱数 × 实际入数 ÷ 容量对应的标准入数
            counter_row, _ = ProductionCounterHourly.objects.get_or_create(
                line_id=line_id, stat_date=stat_date, stat_hour=stat_hour,
                defaults={"cases": Decimal(0)},
            )
            counter_row.cases = (counter_row.cases or Decimal(0)) + cases
            counter_row.variety_code = slot["variety"]
            counter_row.variety_name = variety.name if variety is not None else ""
            counter_row.capacity_code = slot["capacity"]
            counter_row.in_count_code = slot["in_count"]
            counter_row.in_count = actual_in
            counter_row.ml = capacity.capacity_ml if capacity is not None else None
            counter_row.factor = Decimal(standard_in) if standard_in is not None else None
            counter_row.save()

            standard_cases = Decimal(0)
            if matched and counter_row.cases > 0 and actual_in is not None and standard_in:
                standard_cases = _round_cases(
                    counter_row.cases * Decimal(actual_in) / Decimal(standard_in)
                )
            # v1.8.8：低于系统参数「小时单箱统计下限」的箱数按 0 写入。
            threshold = DQ.min_hourly_cases()
            if threshold > 0 and Decimal(0) < standard_cases < Decimal(str(threshold)):
                standard_cases = Decimal(0)

            note = ""
            if not matched:
                note = f"编码映射不完整（缺少{'、'.join(missing)}），未计算标箱"
                notes.append(
                    f"{line_id} 编码 {slot['variety']}/{slot['capacity']}/{slot['in_count']}：{note}"
                )

            ProductionCaseHourly.objects.update_or_create(
                line_id=line_id, stat_date=stat_date, stat_hour=stat_hour,
                defaults={
                    "standard_cases": standard_cases,
                    "variety_name": variety.name if variety is not None else "",
                    "in_count": actual_in,
                    "ml": capacity.capacity_ml if capacity is not None else None,
                    "factor": Decimal(standard_in) if standard_in is not None else None,
                    "rule_matched": matched,
                    "note": note,
                },
            )
            # 页面显示的产量统一取标箱数（覆盖写，避免重复累加）
            row, created = ProductionHourly.objects.get_or_create(
                line_id=line_id,
                stat_date=stat_date,
                stat_hour=stat_hour,
                defaults={
                    "output": standard_cases,
                    "quality": ProductionHourly.Q_OK,
                    "source": ProductionHourly.SOURCE_PLC,
                    "note": f"PLC {device.code} 标箱",
                },
            )
            if not created:
                row.output = standard_cases
                row.quality = ProductionHourly.Q_OK
                row.source = ProductionHourly.SOURCE_PLC
                row.note = f"PLC {device.code} 标箱"
                row.save(update_fields=["output", "quality", "source", "note", "updated_at"])

            # 产线主数据「当前产品」= 品相/容量/实际入数 三段式（v1.13.3，现场要求
            # 三段都要显示：百事/500/24）。入数映射缺失时以「-」占位，缺哪一段
            # 一眼可见；不依赖标准入数是否配置，避免映射不完整时产品名停在旧值。
            if variety is not None and capacity is not None:
                in_part = actual_in if actual_in is not None else "-"
                ProductionLine.objects.filter(pk=line_id).update(
                    product=f"{variety.name}/{capacity.capacity_ml}/{in_part}"
                )
            written += 1

    ok = failed == 0
    error = "" if ok else f"{failed}/{len(results)} 个点位读取失败"
    if ok:
        device.last_ok_at = now
        device.last_error = ""
    else:
        device.last_fail_at = now
        device.last_error = error[:200]
    device.save(update_fields=["last_ok_at", "last_fail_at", "last_error", "updated_at"])

    if notes:
        logger.info("PLC %s 采集提示：%s", device.code, "；".join(notes))
    return {
        "ok": ok,
        "points": len(results),
        "failed": failed,
        "written": written,
        "lines": list(line_roles.keys()),
        "error": error,
    }


def collect_device_realtime(
    device: PlcDevice,
    *,
    now: datetime | None = None,
    force_simulated: bool = False,
) -> dict:
    """读取一台 PLC 的产量点位，按 10 分钟节拍写实时表并回写 PLC。

    与小时采集 `collect_device` 完全独立：
      · 差值基准用 `PlcPoint.realtime_last_value / realtime_last_at`，
        不碰小时采集的 `last_value / last_at`，避免把小时差值切碎；
      · 不写 `production_hourly / production_counter_hourly / production_case_hourly`；
      · VD200 写最近 1 小时产量差值（滚动 60 分钟窗口，v1.9.4 起不再写
        当前小时累计 / 小时差值），VD204 写本次 10 分钟箱数差值。
    """
    now = now or datetime.now()
    results = read_points(device, now=now, force_simulated=force_simulated)
    if not results:
        return {
            "ok": False, "points": 0, "failed": 0, "written": 0,
            "lines": [], "error": "没有启用的点位",
        }

    line_roles: dict[int, dict[str, object]] = {}
    case_point_lines: set[int] = set()
    failed = 0
    notes: list[str] = []
    code_roles = (PlcPoint.ROLE_VARIETY, PlcPoint.ROLE_CAPACITY, PlcPoint.ROLE_IN_COUNT)

    def bucket(line_id: int) -> dict[str, object]:
        return line_roles.setdefault(
            line_id,
            {
                "cases": Decimal(0),
                "case_seen": False,
                "interval_start": None,
                "variety": None,
                "capacity": None,
                "in_count": None,
            },
        )

    with transaction.atomic():
        for item in results:
            point: PlcPoint = item["point"]
            value: Decimal | None = item["value"]
            error = item["error"]
            if value is None:
                failed += 1
                notes.append(f"{point.code} 读取失败：{error}")
                continue

            prev_at = point.realtime_last_at
            prev_value = point.realtime_last_value
            delta = Decimal(0)
            case_valid = False
            if point.role == PlcPoint.ROLE_CASE:
                if point.counter_mode == PlcPoint.MODE_INSTANT:
                    delta = _scaled(value, point)
                    case_valid = True
                elif prev_value is not None:
                    diff = value - prev_value
                    if diff < 0:
                        notes.append(
                            f"{point.code} 实时累计值回退（{prev_value}→{value}），只重置基准"
                        )
                    else:
                        delta = _scaled(diff, point)
                        case_valid = True
                if point.max_hourly is not None and delta > Decimal(point.max_hourly):
                    notes.append(
                        f"{point.code} 增量 {delta} 超过上限 {point.max_hourly}，未计入实时产量"
                    )
                    delta = Decimal(0)
                    case_valid = False

            point.realtime_last_value = value
            point.realtime_last_at = now
            point.save(
                update_fields=["realtime_last_value", "realtime_last_at", "updated_at"]
            )

            seen_lines: set[int] = set()
            for assignment in point.production_assignments.select_related("device").all():
                bound = assignment.device
                if not bound.counts_output or bound.line_id is None:
                    continue
                if bound.line_id in seen_lines:
                    continue
                seen_lines.add(bound.line_id)
                slot = bucket(bound.line_id)
                if point.role in code_roles:
                    slot[point.role] = int(value)
                    continue
                if point.role == PlcPoint.ROLE_CASE:
                    case_point_lines.add(bound.line_id)
                    if not case_valid:
                        continue
                    slot["case_seen"] = True
                    slot["cases"] = Decimal(slot["cases"]) + delta
                    interval_start = prev_at or now
                    current_start = slot["interval_start"]
                    if current_start is None or interval_start < current_start:
                        slot["interval_start"] = interval_start

        write_back: dict[int, tuple[Decimal, Decimal]] = {}
        for line_id, slot in line_roles.items():
            if not slot["case_seen"]:
                continue
            interval_start = slot["interval_start"] or now
            # 对齐到 10 分钟槽：同槽内的失败重试更新同一行，不会把已写入的
            # 10 分钟差值又覆盖成 0。
            stat_time = now.replace(
                minute=(now.minute // 10) * 10, second=0, microsecond=0
            )
            stat_date = interval_start.date()
            stat_hour = interval_start.hour
            cases = Decimal(slot["cases"])

            variety = (
                _code_for_line(VarietyCode, slot["variety"], line_id)
                if slot["variety"] is not None else None
            )
            capacity = (
                _code_for_line(CapacityCode, slot["capacity"], line_id)
                if slot["capacity"] is not None else None
            )
            in_code = (
                _code_for_line(InCountCode, slot["in_count"], line_id)
                if slot["in_count"] is not None else None
            )
            actual_in = in_code.in_count if in_code is not None else None
            standard_in = capacity.standard_in_count if capacity is not None else None

            row, _ = ProductionRealtime.objects.get_or_create(
                line_id=line_id,
                stat_time=stat_time,
                defaults={
                    "cases": Decimal(0),
                    "stat_date": stat_date,
                    "stat_hour": stat_hour,
                },
            )
            row.cases = (row.cases or Decimal(0)) + cases
            row.stat_date = stat_date
            row.stat_hour = stat_hour
            row.variety_code = slot["variety"]
            row.variety_name = variety.name if variety is not None else ""
            row.capacity_code = slot["capacity"]
            row.in_count_code = slot["in_count"]
            row.in_count = actual_in
            row.ml = capacity.capacity_ml if capacity is not None else None
            row.factor = Decimal(standard_in) if standard_in is not None else None
            row.save()

            # 当前小时累计仍留在表里供页面展示；VD200 的回写口径见下面 rolling。
            hour_total = (
                ProductionRealtime.objects.filter(
                    line_id=line_id, stat_date=stat_date, stat_hour=stat_hour
                ).aggregate(total=Sum("cases"))["total"]
                or Decimal(0)
            )
            row.hour_cases = hour_total
            row.save(update_fields=["hour_cases", "updated_at"])

            # v1.9.4：VD200 改写「滚动 1 小时产量差值」。10 分钟槽的差值首尾相接
            # （槽 T = 读数(T) − 读数(T−10 分)），所以 [stat_time−50 分, stat_time]
            # 共 6 槽求和在 telescoping 后正好等于「本次读数 − 60 分钟前的读数」
            # （如 9:10 的 6 槽 = 8:20…9:10，等于 9:10 − 8:10）；缺槽时按现有槽
            # 求和，宁可偏小也不伪造——那 10 分钟本来就没采到数。
            window_start = stat_time - timedelta(minutes=50)
            rolling_total = (
                ProductionRealtime.objects.filter(
                    line_id=line_id,
                    stat_time__gte=window_start,
                    stat_time__lte=stat_time,
                ).aggregate(total=Sum("cases"))["total"]
                or Decimal(0)
            )
            write_back[line_id] = (rolling_total, row.cases)

    # 只有「所有有箱数点位的线都算出了有效差值」才回写，避免写半截数据。
    if (
        write_back
        and set(write_back) == case_point_lines
        and not force_simulated
        and device.mode != PlcDevice.MODE_SIMULATED
    ):
        rolling_total = sum((item[0] for item in write_back.values()), Decimal(0))
        slot_total = sum((item[1] for item in write_back.values()), Decimal(0))
        try:
            _write_realtime_cases(device, rolling_total, slot_total)
        except Exception as exc:  # noqa: BLE001 - 回写失败不能反向影响实时入库
            notes.append(f"VD{HOURLY_CASES_OFFSET}/VD{REALTIME_CASES_OFFSET} 回写失败：{exc}")
            logger.warning(
                "PLC %s 实时箱数回写 VD%s/VD%s 失败：%s",
                device.code,
                HOURLY_CASES_OFFSET,
                REALTIME_CASES_OFFSET,
                exc,
            )

    if failed == 0:
        device.last_realtime_at = now
        device.save(update_fields=["last_realtime_at", "updated_at"])

    if notes:
        logger.info("PLC %s 实时采集提示：%s", device.code, "；".join(notes))

    return {
        "ok": failed == 0,
        "points": len(results),
        "failed": failed,
        "written": len(write_back),
        "lines": list(line_roles.keys()),
        "error": "" if failed == 0 else f"{failed}/{len(results)} 个点位读取失败",
    }


def collect_all(*, now: datetime | None = None, force_simulated: bool = False) -> dict:
    """采集所有启用的 PLC 设备。"""
    now = now or datetime.now()
    devices = list(PlcDevice.objects.filter(enabled=True).order_by("code"))
    rows = []
    for device in devices:
        rows.append({"device": device.code, **collect_device(device, now=now, force_simulated=force_simulated)})
    return {"devices": len(devices), "rows": rows}
