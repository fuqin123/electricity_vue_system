"""数据接口。

分两组，前缀不同、权限要求也不同：

**能源只读**（大屏用，结构与 `frontend/packages/shared/src/types.ts` 对齐）
    GET  /api/energy/overview              大屏总览（EnergySnapshot 同构）
    GET  /api/energy/line/{code}           单线详情（LineData 同构，含 monthly12 / yearly5）
    GET  /api/energy/hourly                小时用量明细（可导出 / 复核）
    GET  /api/energy/meters                计量点台账 + 最近读数 + 今日用量
    GET  /api/energy/collect-logs          采集日志
    GET  /api/energy/collect-summary       采集总览（巡检 / 首页卡片）
    GET  /api/energy/period-summary        日 / 月 / 年总计（读 eep_period_summary）
    GET  /api/energy/range                 ★ 按时间段查询用量（大屏与后台共用，支持时/日/月粒度）
    GET  /api/energy/production            产量（当前未接入，如实返回 null + available=false）

**后台配置**（管理界面用，与 `/api/energy/*` 读**同一份库**）
    GET         /api/admin/overview        首页看板
    GET         /api/admin/lines           产线主数据
    GET/POST    /api/admin/gateways        网关列表 / 新增
    PUT/DELETE  /api/admin/gateways/{id}   修改 / 删除
    POST        /api/admin/gateways/{id}/test        连接测试
    GET/POST    /api/admin/meters          计量点列表 / 新增
    PUT/DELETE  /api/admin/meters/{id}     修改 / 删除
    POST        /api/admin/meters/{id}/test          试采一次（**返回真实读数**，会更新最近读数）
    POST        /api/admin/meters/{id}/current       ★ 读取当前值（只读，**一处都不落库**）
    GET         /api/admin/meter-bindings/tree        ★ 绑定树 + 计量点池（v1.7.4）
    POST        /api/admin/meter-binding-workshops    新增绑定车间
    PUT/DELETE  /api/admin/meter-binding-workshops/{id}
    POST        /api/admin/meter-binding-types        新增绑定类型
    PUT/DELETE  /api/admin/meter-binding-types/{id}
    POST        /api/admin/meter-binding-devices      新增绑定设备
    PUT/DELETE  /api/admin/meter-binding-devices/{id}
    PUT         /api/admin/meter-binding-devices/{id}/meters  保存右侧勾选
    GET         /api/admin/collect-logs    采集日志（后台分页结构）
    GET         /api/admin/quality         数据质量（按产线）

设计要求（改之前先看）：
  · **后台与大屏读同一张表、同一套口径** —— 这是「两边数字必须一致」的实现方式，
    不要为了省事在大屏侧另算一遍（历史教训：两处口径分叉，现场对不上账）。
  · 写操作统一把 `source` 置为 `admin`，这样 `seed_registry` 默认不会把后台的修改覆盖掉。
  · 试采接口是现场调试的主力工具：改完从站号/寄存器/倍率，不用等下一轮采集，
    点一下就能看到真实读数和原始报文。
"""

from __future__ import annotations

import calendar
import csv
import json
import logging
import re
from io import StringIO
from datetime import date as date_cls
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Count, Max, Prefetch, Sum
from django.http import HttpResponse, HttpRequest, JsonResponse
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from eep import conf

from .collectors import build_collector
from .models import (
    CostWaterDaily,
    EnergyAlarm,
    EnergyYearly,
    EnergyMonthly,
    EnergyDaily,
    EnergyCollectLog,
    EnergyGateway,
    EnergyHourly,
    EnergyMeter,
    EnergyRaw,
    EnergyType,
    EnergyUser,
    FeishuAlertLog,
    FeishuConfig,
    MeterBindingAssignment,
    MeterBindingDevice,
    MeterBindingType,
    MeterBindingWorkshop,
    PeriodSummary,
    ProductionHourly,
    ProductionLine,
    StandardUnitConsumption,
    WorkshopStandard,
    SystemParam,
    VideoChannel,
    VideoGatewayConfig,
)
from .services import business_day as B
from .services import standards as STD
from .services import cost_water as CW
from .services import feishu as FS
from .services import feishu_alerts as FA
from .services import ranges, slots
from .services import summary as S
from .services.snapshot import build_line, build_overview

logger = logging.getLogger(__name__)


class EepJSONEncoder(DjangoJSONEncoder):
    """Decimal 统一转 float（前端要数字，不要字符串）。"""

    def default(self, o):  # noqa: D102
        if isinstance(o, Decimal):
            return float(o)
        if isinstance(o, datetime):
            return o.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(o, date_cls):
            return o.isoformat()
        return super().default(o)


def json_ok(data, **kwargs) -> JsonResponse:
    """统一 JSON 出口。

    ⚠ 列表也要能直接返回（网关列表 / 数据质量等接口给的是数组）——
      JsonResponse 默认 safe=True 只允许 dict，传 list 会 500。
      之前 /api/admin/gateways、/api/admin/quality 一直因此 500，
      后台网关页拿不到真实数据（v1.2.1 修复）。
    """
    return JsonResponse(
        data, encoder=EepJSONEncoder, json_dumps_params={"ensure_ascii": False}, safe=False, **kwargs
    )


def json_err(message: str, status: int = 400, **extra) -> JsonResponse:
    return json_ok({"detail": message, **extra}, status=status)


# ══════════════════════════════════════════════════════════════
#  通用小工具
# ══════════════════════════════════════════════════════════════


def _query_date(request: HttpRequest) -> date_cls:
    """`?date=` 表示**生产日开始日期**；不传时取当前生产日（06:00 前仍是前一天）。"""
    raw = request.GET.get("date")
    if raw:
        parsed = parse_date(raw)
        if parsed:
            return parsed
    return B.production_day(datetime.now())


def _now_for(day: date_cls) -> datetime:
    """按指定生产日构造「现在」—— 决定接口把哪些小时算作「已过去」。

    · 当前生产日 → 真实当前时刻（只算到当前小时）
    · 历史生产日 → 次日 05:59:59（**整个生产日已结束**，24 小时全部计入）
    · 未来生产日 → 当天 06:00:00（什么都没有，避免把未来数据算进来）

    历史生产日这里必须用「日末」而不是「日首 + 当前时分」：
    否则上午 10 点去看上一个生产日，06—23 点会被当成「还没到」而全部留空。
    """
    now = datetime.now()
    current = B.production_day(now)
    if day == current:
        return now
    if day < current:
        return B.day_end(day) - timedelta(seconds=1)
    return B.day_start(day)


def _is_closed(day: date_cls) -> bool:
    """这个生产日是否**已经整日结束** —— 只能问调用方要，不能从 `_now_for` 反推（B-522）。

    `_now_for(历史生产日)` 给的是次日 05:59:59，若用 `day == now.date()` 判断，
    会把这天误当成「今天」，把最后一格改成实时窗口取数，日累计虚高。
    """
    return day < B.production_day(datetime.now())


def _body(request: HttpRequest) -> dict:
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"请求体不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return data


def _paged(request: HttpRequest, rows: list[dict]) -> dict:
    """内存分页。数据量都在千级以内（计量点、网关、采集日志），不值得为它上分页库。"""
    page = max(1, int(request.GET.get("page", 1) or 1))
    size = max(1, min(int(request.GET.get("pageSize", 20) or 20), 200))
    keyword = str(request.GET.get("keyword", "") or "").strip().lower()
    if keyword:
        rows = [r for r in rows if keyword in json.dumps(r, ensure_ascii=False).lower()]
    start = (page - 1) * size
    return {"list": rows[start : start + size], "total": len(rows), "page": page, "pageSize": size}


def _dec(raw, default=None):
    if raw is None or raw == "":
        return default
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return default


def _flatten_validation(exc: DjangoValidationError) -> dict[str, str]:
    """把 Django 的 ValidationError 拍平成 {字段: 说明}。

    `exc.message_dict` 只在错误是「按字段报的」时才有；纯字符串错误（如
    `ValidationError("xxx")`）没有它，直接访问会抛 AttributeError —— 那就把
    一个 400 变成 500 了。这里两条路径都兜住。
    """
    if hasattr(exc, "message_dict"):
        return {k: "；".join(v) for k, v in exc.message_dict.items()}
    return {"__all__": "；".join(exc.messages)}


# ══════════════════════════════════════════════════════════════
#  序列化（DB → 前端契约）
# ══════════════════════════════════════════════════════════════

CATEGORY = {EnergyType.ELECTRIC: "电", EnergyType.WATER: "水", EnergyType.STEAM: "汽"}
#: 前端短码 → 库里的能源编码。对外契约保持 elec/water/steam 不变，
#: 库里统一用 ELECTRIC/WATER/STEAM（与 energy_type 表的 type_code 一致）。
KIND_TO_CODE = {"elec": EnergyType.ELECTRIC, "water": EnergyType.WATER, "steam": EnergyType.STEAM}


def _resolve_energy_type(value) -> EnergyType:
    """把前端传来的能源标识（短码 elec 或编码 ELECTRIC 均可）解析成 EnergyType。"""
    raw = str(value).strip()
    code = KIND_TO_CODE.get(raw.lower(), raw.upper())
    return EnergyType.objects.get(type_code=code)


def _workshop_line(code: str | None = None) -> ProductionLine | None:
    """车间节点 —— 水/汽总表的归属。

    ⚠ 不能留空：日/月/年汇总表以 (line, energy_type, 周期) 建唯一键，
      而 MySQL 的唯一索引把多个 NULL 视为互不相同，留空会让唯一约束失效。

    ⚠ v1.5.2：多车间后**不要再 `get_or_create` 一条固定编码的哨兵行**。
      旧写法会凭空造出一条车间（或把请求路由到错误车间）。
      现在：
        · 给了 `code` → 必须已存在，不存在返回 None（由调用方给出 400）；
        · 没给 `code` → 返回唯一的车间（只有一个时）或第一个（多个时的兼容行为，
          调用方应尽量显式传 code）。
    """
    qs = ProductionLine.workshops_qs().order_by("sort", "line_code")
    if code:
        return qs.filter(line_code=code).first()
    return qs.first()


def _meter_node(m: EnergyMeter) -> ProductionLine:
    """计量点归属的组织节点（可能是产线 / 辅助单元 / 车间）。"""
    return m.line


def _meter_category_device(m: EnergyMeter) -> dict:
    """单个物理计量点 → 分类树叶子（原始模式与绑定模式的「单块仪表」共用）。"""
    node = _meter_node(m)
    return {
        "code": m.code,
        "name": m.name,
        "deviceName": m.device_name or m.name,
        # 第三级要既能显示设备、也要能定位到节点（产线 / 辅机 / 车间）
        "nodeCode": node.line_code if node else None,
        "nodeName": node.line_name if node else None,
        "nodeType": node.node_type if node else None,
        "lineCode": node.line_code if node and node.is_line else None,
        "kind": m.type_code,
        "kindLabel": m.energy_type.type_name,
        "unit": m.unit,
        "enabled": m.enabled,
        "gateway": m.gateway.code if m.gateway else None,
        # 生图/排障时直接显示「怎么读到的」
        "address": meter_address(m),
    }


def _binding_category_tree(binding_devices) -> list[dict]:
    """绑定树模式：车间 / 类型 / 设备完全按现场配置输出。

    只要该能源存在「已绑定至少一块启用表」的设备，这一能源就切到绑定树模式，
    不再返回原始按 `usage_type/device_name` 归类的树 —— 否则同一个页面会同时出现
    两套分类（固定分类 + 自定义分类），选哪个都像，数字却可能不是一回事。

    每个类型节点同时给：
      · `bindings`：设备列表（第三级「已绑定设备」）；
      · `devices`：该类型下所有设备引用到的物理表（去重，第三级「单块仪表」）。
    """
    workshops: dict[int, dict] = {}
    for device in binding_devices:
        btype = device.type
        ws = btype.workshop
        wnode = workshops.setdefault(
            ws.id,
            {
                "workshop": ws.name,
                "workshopCode": f"BWS-{ws.id}",
                "bindingDriven": True,
                "types": {},
            },
        )
        tnode = wnode["types"].setdefault(
            btype.id,
            {
                "id": btype.id,
                "usageType": btype.name,
                "energy": btype.energy_type.frontend_code,
                "energyName": btype.energy_type.type_name,
                "unit": btype.energy_type.unit,
                "bindingDriven": True,
                "sort": (btype.sort, btype.id),
                "bindings": [],
                "devices": {},
            },
        )
        meters = [a.meter for a in device.assignments.all() if a.meter.enabled]
        if not meters:
            continue
        tnode["bindings"].append(
            {
                "id": device.id,
                "name": device.name,
                "deviceName": device.name,
                "usageType": btype.name,
                "energy": btype.energy_type.frontend_code,
                "unit": btype.energy_type.unit,
                "meterCount": len(meters),
                "meterCodes": [m.code for m in meters],
                # 前端提示「这个设备由哪几块表组成」，不用再点进绑定页核对
                "meterNames": [m.name for m in meters],
                "sort": device.sort,
                "bound": True,
            }
        )
        for m in meters:
            tnode["devices"][m.id] = _meter_category_device(m)

    out: list[dict] = []
    for w in workshops.values():
        w["types"] = [
            {
                "id": t["id"],
                "usageType": t["usageType"],
                "energy": t["energy"],
                "energyName": t["energyName"],
                "unit": t["unit"],
                "bindingDriven": True,
                "deviceCount": len(t["bindings"]),
                "bindings": t["bindings"],
                "devices": list(t["devices"].values()),
            }
            for t in sorted(w["types"].values(), key=lambda x: x["sort"])
        ]
        out.append(w)
    return out


def _category_tree(energy_type: str | None = None) -> list[dict]:
    """按「车间 → 用能类型 → 设备」组织计量点，供后台三级联动筛选。

    两种模式（同一能源互斥）：

      ① **绑定树模式**：只要该能源配置了「设备 + 至少一块启用表」，就完全按
         绑定页维护的车间/类型/设备输出。分类不再依赖 `energy_meter.usage_type`
         或 `device_name`，现场可以自由命名（v1.7.4 起）。
      ② **原始模式**：还没有任何绑定配置时，退回按计量点台账的
         `usage_type / device_name / 组织节点` 分组，保证旧页面开箱可用。

    结构：
      [{ workshop, workshopCode, bindingDriven, types: [
            { id, usageType, energy, bindingDriven, bindings: [...], devices: [...] }
      ]}]
    """
    type_code = _resolve_energy_type(energy_type).type_code if energy_type else None

    visible_device_ids = MeterBindingAssignment.objects.filter(
        meter__enabled=True
    ).values("device_id")
    binding_devices = MeterBindingDevice.objects.filter(
        id__in=visible_device_ids
    ).select_related("type__workshop", "type__energy_type").prefetch_related(
        Prefetch(
            "assignments",
            queryset=MeterBindingAssignment.objects.select_related(
                "meter__energy_type", "meter__line", "meter__line__parent"
            ).order_by("sort", "id"),
        )
    )
    if type_code:
        binding_devices = binding_devices.filter(type__energy_type__type_code=type_code)
    binding_devices = binding_devices.order_by(
        "type__workshop__sort", "type__workshop_id",
        "type__sort", "type_id", "sort", "id",
    )
    if binding_devices.exists():
        return _binding_category_tree(binding_devices)

    # ── 原始模式 ──
    qs = EnergyMeter.objects.select_related("line", "line__parent", "energy_type", "gateway")
    if type_code:
        qs = qs.filter(energy_type__type_code=type_code)
    qs = qs.order_by(
        "line__parent__sort", "line__parent__line_code",
        "line__sort", "energy_type__sort", "usage_type", "code",
    )

    workshops: dict[str, dict] = {}
    for m in qs:
        ws = m.workshop
        ws_code = ws.line_code if ws else "__none__"
        ws_name = ws.line_name if ws else "未归属车间"
        wnode = workshops.setdefault(
            ws_code,
            {
                "workshop": ws_name,
                "workshopCode": ws_code,
                "bindingDriven": False,
                "types": {},
            },
        )
        # 未填 usage_type 时按能源类型兜底命名，避免界面出现空白选项
        usage = m.usage_type or f"{m.energy_type.type_name}（未分类）"
        tnode = wnode["types"].setdefault(
            usage,
            {
                "id": None,
                "usageType": usage,
                "energy": m.energy_type.frontend_code,
                "energyName": m.energy_type.type_name,
                "unit": m.energy_type.unit,
                "bindingDriven": False,
                "deviceCount": 0,
                "bindings": [],
                "devices": [],
            },
        )
        tnode["devices"].append(_meter_category_device(m))

    # 现场最常用的是生产线用电，其次辅机/瓶胚/调配；纯按字符串排序会把「瓶胚用电」
    # 排到第一，打开页面先看到的不是主要口径。
    usage_order = {"生产线用电": 0, "辅机用电": 1, "瓶胚用电": 2, "调配用电": 3}
    out: list[dict] = []
    for w in workshops.values():
        w["types"] = [
            {
                "id": t["id"],
                "usageType": t["usageType"],
                "energy": t["energy"],
                "energyName": t["energyName"],
                "unit": t["unit"],
                "bindingDriven": False,
                "deviceCount": 0,
                "bindings": [],
                "devices": t["devices"],
            }
            for t in sorted(
                w["types"].values(),
                key=lambda x: (usage_order.get(x["usageType"], 50), x["usageType"]),
            )
        ]
        out.append(w)
    return out


PROTOCOL = {EnergyGateway.KIND_MODBUS: "Modbus RTU over TCP", EnergyGateway.KIND_HTTP: "HTTP API"}


def gateway_offline_after(interval_seconds: int | None = None) -> timedelta:
    """网关心跳多久没动就算离线。

    ⚠ 这个阈值**必须跟采集节奏走**，不能写死 5 分钟。
      现场节奏是 `hourly`（每小时整点后 offset 秒采一次），心跳间隔天然就是一个小时；
      用 5 分钟判定会让网关在约 92% 的时间里显示「离线」——
      实测：最后心跳 10-09 15:04，当时 15:20，计量点位全部在线，
      但网关列表一片「离线」（v1.4.4 修复）。

    取「一个采样周期 + 宽限」：
      · hourly → (整点偏移 + 60 分钟) × 1.5、保底 90 分钟
        （真实一跳最长是「上轮刚过 offset」到「下轮 offset 后不久」≈ offset + 60min；
          再给 1.5 倍宽限，容忍计划任务晚点/重试）
      · minute → max(5 分钟, 3 × interval_seconds)
    需要收紧/放宽时配 `collect.gateway_offline_minutes`（分钟，优先级最高）。

    `interval_seconds` 传单台网关自己的采样周期；不传时按全局节奏算
    （v1.5.1 起网关可逐台配置周期，用全局值判会让「慢网关」被误判离线）。
    """
    override = conf.get("collect.gateway_offline_minutes")
    if override:
        return timedelta(minutes=max(1, int(override)))
    if slots.cadence() == slots.CADENCE_HOURLY:
        offset = int(conf.get("collect.hourly_offset_seconds", 60) or 0)
        return timedelta(minutes=max(90, int((offset + 3600) / 60 * 1.5)))
    seconds = interval_seconds or slots.minute_interval_seconds()
    return timedelta(seconds=max(300, seconds * 3))


def _gateway_last_heartbeat() -> dict:
    """用采集日志里**最近一次读成功**的时刻当作网关级心跳。

    ⚠ v1.5.2（B-542）修为「只认 ok_count > 0 的日志」：
      旧实现取「任意一条日志的 started_at」，于是**整轮全失败的采集**同样会
      刷新心跳 —— 一个彻底连不上的网关，只要计划任务照常跑，就会一直显示在线。
      日志是「我们试过」，不是「设备应了」；只有读到至少一个点位才证明它是通的。
    """
    return {
        row["gateway_id"]: row["last"]
        for row in EnergyCollectLog.objects.exclude(gateway=None)
        .filter(ok_count__gt=0)
        .values("gateway_id")
        .annotate(last=Max("started_at"))
    }


def _gateway_log_failure() -> dict:
    """**失败证据**：整轮采集一个点位都没读到的最近时刻。

    只有「有尝试（total > 0）且全部失败（ok_count == 0）」才算数 ——
    没有点位的网关是「无从判断」，不是「不通」，不能拿它判离线。
    """
    return {
        row["gateway_id"]: row["last"]
        for row in EnergyCollectLog.objects.exclude(gateway=None)
        .filter(total__gt=0, ok_count=0)
        .values("gateway_id")
        .annotate(last=Max("started_at"))
    }


def _gateway_meter_heartbeat() -> dict:
    """**点位级**心跳：该网关下最近一次「读取成功」的时刻。

    ⚠ 为什么网关在线不能只看采集日志（B-537）：
      采集日志是**整轮**采集才写的，节奏是 hourly —— 一个刚在后台配好、
      点「测试连接 / 试采」验证通过的新网关，要等下一轮整点采集才会有日志，
      在此之前网关页一律显示「离线」（最长约 60 分钟）。
      现场看到的就是「测试连接明明成功了，状态还是离线」，难免反复怀疑设备。

      而点位试采成功会写 `last_ok=True` + `last_at` —— 这一刻网关**确实**是通的
      （报文都收回来了），没有理由是「离线」。两个信号取**并集**即可。

    只认 `last_ok=True` 的 `last_at`，不能直接拿 `last_at` 当心跳：
      试采**失败**也会写 `last_at`（见 `admin_meter_test`），拿它当心跳等于
      「一次失败反而证明网关在线」。`last_at` 只在采集成功那一支被写成设备时刻，
      但为了不看字段语义的变化，这里仍显式要求 `last_ok=True` 兜一层。
    """
    return {
        row["gateway_id"]: row["last"]
        for row in EnergyMeter.objects.filter(last_ok=True, enabled=True)
        .exclude(last_at=None)
        .values("gateway_id")
        .annotate(last=Max("last_at"))
    }


def _gateway_test_heartbeat() -> dict:
    """网关自身「连接测试成功」的时刻（B-542）。"""
    return {
        row["id"]: row["last_ok_at"]
        for row in EnergyGateway.objects.exclude(last_ok_at=None).values("id", "last_ok_at")
    }


def _gateway_failures() -> dict:
    """网关的**最新失败证据** = max(连接测试失败, 整轮采集全失败)。

    单一出口：列表页与数据中心都必须读它，否则同一个网关会给两个答案。
    """
    fails: dict[int, datetime] = {}
    for gid, ts in _gateway_log_failure().items():
        if ts:
            fails[gid] = ts
    for row in EnergyGateway.objects.exclude(last_fail_at=None).values("id", "last_fail_at"):
        gid, ts = row["id"], row["last_fail_at"]
        if ts and (gid not in fails or ts > fails[gid]):
            fails[gid] = ts
    return fails


def _gateway_heartbeats() -> dict:
    """所有「证明它通」的信号取较新者：采集日志 ∪ 点位读数 ∪ 网关连接测试。"""
    beats = _gateway_last_heartbeat()
    for source in (_gateway_meter_heartbeat(), _gateway_test_heartbeat()):
        for gid, ts in source.items():
            if ts and (gid not in beats or beats[gid] is None or ts > beats[gid]):
                beats[gid] = ts
    return beats


def gateway_is_online(
    g: EnergyGateway,
    heartbeat: datetime | None,
    failure_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """★ 网关在线判定的**唯一规则**（列表页与数据中心共用）。

    两条都要满足：
      ① 心跳还新鲜：`now - heartbeat < gateway_offline_after(该网关周期)`
      ② **最新证据不是失败**：若存在比心跳更新的失败证据，则判离线 ——
         一次更新的失败（人工测试连接不通、整轮采集颗粒无收）本身就推翻了
         更早的成功，不能因为它早先通过过就继续显示在线（B-542）。

    ⚠ 只看 ① 会出现「刚测出连不上，状态仍是在线」（最长拖到心跳过期约 91 分钟）；
      只看 ② 则会把「从没成功过」的网关误判成在线。
    """
    now = now or datetime.now()
    if heartbeat is None:
        return False
    limit = gateway_offline_after(getattr(g, "interval_seconds", None))
    if (now - heartbeat) >= limit:
        return False
    if failure_at and failure_at > heartbeat:
        return False
    return True


def _online_gateway_ids(now: datetime | None = None) -> set[int]:
    """心脏还在跳的网关 id 集合（与列表页 `gateway_json` 同一套判定）。

    ⚠ 曾经这里只判「有过任意一条采集日志」（即永远在线），而列表页判 5 分钟 ——
      同一个「在线网关」在数据中心与网关页给出两个答案。统一到本函数（v1.4.4）。

    v1.5.2（B-542）：判定逻辑抽到 `gateway_is_online()`，这里改为**逐台**调用 ——
      因为失败证据要跟「该网关自己的心跳」比大小，按 id 集合批量算会丢掉这层信息；
      顺带每台网关用自己的采样周期判超时（慢网关不再被误判）。
    """
    now = now or datetime.now()
    beats = _gateway_heartbeats()
    fails = _gateway_failures()
    return {
        g.id
        for g in EnergyGateway.objects.all()
        if gateway_is_online(g, beats.get(g.id), fails.get(g.id), now)
    }


def gateway_json(
    g: EnergyGateway, *, point_count: int = 0, last_heartbeat=None, failure_at=None
) -> dict:
    """网关列表行。在线判定统一走 `gateway_is_online()`（B-542）。"""
    online = gateway_is_online(g, last_heartbeat, failure_at)
    return {
        "id": g.id,
        "code": g.code,
        "name": g.name,
        "kind": g.kind,
        "protocol": PROTOCOL.get(g.kind, g.kind),
        "ip": g.host or "",
        "port": g.port,
        "baseUrl": g.base_url or "",
        "endpoint": g.endpoint,
        "pointCount": point_count,
        "status": "online" if online else "offline",
        "lastHeartbeat": last_heartbeat.strftime("%Y-%m-%d %H:%M:%S") if last_heartbeat else "",
        # 最近一次失败证据：界面据此说明「为什么明明有心跳却判离线」
        "lastFailure": failure_at.strftime("%Y-%m-%d %H:%M:%S") if failure_at else "",
        "timeoutMs": g.timeout_ms,
        "intervalSeconds": g.interval_seconds,
        "enabled": g.enabled,
        "source": g.source,
        "remark": g.remark,
    }


def meter_address(m: EnergyMeter) -> str:
    """计量点的「怎么读到它」摘要：地址 / 从站 / 寄存器（或接口地址）。

    列表页与「读取当前值」弹窗共用，避免两处各拼一遍导致看到的地址不一致。
    """
    parts = []
    if m.gateway.host:
        parts.append(f"{m.gateway.host}:{m.gateway.port}" if m.gateway.port else m.gateway.host)
    if m.gateway.base_url:
        parts.append(m.gateway.base_url)
    if m.slave is not None:
        parts.append(f"从站 {m.slave}")
    if m.register is not None:
        parts.append(f"寄存器 {m.register}×{m.registers}")
    return " / ".join(parts) or "—"


def meter_json(m: EnergyMeter, *, today_usage=None, today_hours: int = 0) -> dict:
    """计量点 → 前端结构。既供列表展示，也供后台表单回填（字段一一对应）。"""
    if not m.enabled:
        status = "offline"
    elif m.last_ok:
        status = "online"
    elif m.last_at is not None:
        status = "fault"
    else:
        status = "offline"

    return {
        # ── 列表展示 ──
        "id": m.id,
        "code": m.code,
        "name": m.name,
        "category": m.energy_type.type_name,
        "lineCode": m.line.line_code if m.line else "—",
        "protocol": PROTOCOL.get(m.gateway.kind, m.gateway.kind),
        "address": meter_address(m),
        "unit": m.unit,
        "factor": float(m.scale),
        "status": status,
        "lastAt": m.last_at.strftime("%Y-%m-%d %H:%M:%S") if m.last_at else "",

        # ── 表单回填（可编辑配置）──
        "kind": m.energy_type.frontend_code,
        "scope": m.scope,
        "role": m.role,
        "gatewayId": m.gateway_id,
        "gatewayCode": m.gateway.code,
        "slave": m.slave,
        "register": m.register,
        # registers 是兼容镜像（由 dataType 推导），列表与表单都按它显示真实读取长度
        "registers": m.registers,
        "funcCode": m.func_code,
        "dataType": m.data_type,
        "byteOrder": m.byte_order,
        "wordOrder": m.word_order,
        "urlPath": m.url_path,
        "params": m.params or {},
        "valuePath": m.value_path,
        "timePath": m.time_path,
        "maxHourly": float(m.max_hourly) if m.max_hourly is not None else None,
        "enabled": m.enabled,
        "source": m.source,
        "remark": m.remark,
        "assetNo": m.asset_no,
        "installDate": m.install_date.isoformat() if m.install_date else "",

        # ── 最近状态 ──
        "lastValue": float(m.last_value) if m.last_value is not None else None,
        "lastOk": m.last_ok,
        "lastError": m.last_error,
        "todayUsage": float(today_usage) if today_usage is not None else None,
        "todayHours": today_hours,
    }


def line_json(ln: ProductionLine, *, meter_count: int = 0, counter: str = "") -> dict:
    """组织节点（车间 / 产线 / 辅助单元）的对外结构。

    ⚠ v1.5.2：这里原本把 `workshop` 写死成 "灌装车间"。单车间时代看不出问题，
      多车间后就是**错的标注** —— 辅机与调配单元的所属车间会被显示成「灌装车间」。
      现改为按 `parent` 实测（无父节点时才退回自身名称）。

    `nodeType` / `parentCode` 是前端「所属产线」下拉的数据来源：计量点可以挂在
    产线，也可以挂在辅机 / 调配这类 aux 节点上，下拉伸选项必须覆盖这三种节点，
    否则现场新增辅机点位根本选不到归属（B-541）。
    """
    parent = ln.parent if ln.parent_id else None
    return {
        "id": ln.id,
        "code": ln.line_code,
        "name": ln.line_name,
        "product": ln.product,
        "rated": ln.rated,
        # 组织节点树（v1.5.2）：前端靠 nodeType 分组、靠 parentCode 归属
        "nodeType": ln.node_type,
        "parentCode": parent.line_code if parent else None,
        "parentName": parent.line_name if parent else None,
        "workshop": parent.line_name if parent else (ln.line_name if ln.is_workshop else ""),
        "meterNo": f"{meter_count} 个电表点位",
        "counterNo": counter or "产量计数器待接入",
        # 产线状态：1 启用 / 0 停用（TINYINT，见 models.ProductionLine）
        "status": "running" if ln.status == ProductionLine.STATUS_ON else "maintenance",
        "commissionedAt": "",
    }


def collect_log_json(r: EnergyCollectLog) -> dict:
    return {
        "id": r.id,
        "taskName": f"轮询采集（{r.gateway.code}）" if r.gateway else "轮询采集",
        "gateway": r.gateway.name if r.gateway else "-",
        "pointCount": r.total,
        "rows": r.ok_count,
        "durationMs": r.duration_ms,
        "result": "success" if r.fail_count == 0 else ("partial" if r.ok_count else "failed"),
        "message": r.message,
        "startedAt": r.started_at.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _meter_today_usage() -> dict:
    now = datetime.now()
    day = B.production_day(now)
    return {
        row["meter_id"]: row
        for row in EnergyHourly.objects.filter(
            B.hour_q(B.day_start(day), B.day_end(day)),
            quality__in=EnergyHourly.SUMMABLE,
        )
        .values("meter_id")
        .annotate(total=Sum("consumption"), hours=Count("id"))
    }


# ══════════════════════════════════════════════════════════════
#  能源只读接口
# ══════════════════════════════════════════════════════════════


@require_GET
def overview(request: HttpRequest) -> JsonResponse:
    """大屏总览。结构与 `types.ts` 的 EnergySnapshot 对齐。

    `?date=` 是**已经过完的一天**时必须带 `closed=True`（见 `_is_closed`）：
    否则该日 23 点会被当成「进行中」的实时窗口，数字大一个数量级。
    """
    day = _query_date(request)
    return json_ok(build_overview(_now_for(day), closed=_is_closed(day)))


@require_GET
def line_detail(request: HttpRequest, code: str) -> JsonResponse:
    line = ProductionLine.objects.filter(line_code=code).first()
    if line is None:
        return json_err(f"产线不存在：{code}", 404)
    day = _query_date(request)
    return json_ok(build_line(line, _now_for(day), closed=_is_closed(day)))


@require_GET
def hourly(request: HttpRequest) -> JsonResponse:
    """小时用量明细（可导出 / 复核）。

    时间范围的两种写法：
      · `date=2026-09-22`                 —— 单日（大屏 / 简单场景）
      · `from=2026-09-01&to=2026-09-22`   —— 区间（后台查询页）

    带 `page`/`pageSize` 时分页返回，否则最多返回 5000 条（避免一次拖太多）。
    """
    from_raw, to_raw = request.GET.get("from"), request.GET.get("to")
    if from_raw or to_raw:
        start, end = ranges.parse_range(request)
        qs = EnergyHourly.objects.filter(stat_date__gte=start, stat_date__lte=end).select_related("meter", "meter__line")
        scope_desc = f"{start} ~ {end}"
    else:
        start = end = _query_date(request)
        # date 表示生产日：06:00—次日 06:00，而不是自然日 00—23
        qs = EnergyHourly.objects.filter(
            B.hour_q(B.day_start(start), B.day_end(start))
        ).select_related("meter", "meter__line")
        scope_desc = f"{start} 生产日（06:00—次日 06:00）"

    if request.GET.get("line"):
        qs = qs.filter(meter__line__line_code=request.GET["line"])
    if request.GET.get("meter"):
        qs = qs.filter(meter__code=request.GET["meter"])
    if request.GET.get("kind"):
        qs = qs.filter(meter__energy_type__type_code=KIND_TO_CODE.get(request.GET["kind"], request.GET["kind"].upper()))
    if request.GET.get("quality"):
        qs = qs.filter(quality=request.GET["quality"])

    qs = qs.order_by("-stat_date", "-stat_hour", "meter__code")
    total = qs.count()

    paged = request.GET.get("page") is not None
    if paged:
        page = max(1, int(request.GET.get("page", 1) or 1))
        size = max(1, min(int(request.GET.get("pageSize", 50) or 50), 500))
        qs = qs[(page - 1) * size : page * size]
    else:
        qs = qs[:5000]

    rows = [
        {
            "meter": r.meter.code,
            "meterName": r.meter.name,
            "line": r.meter.line.line_code if r.meter.line else None,
            "kind": r.meter.energy_type.frontend_code,
            "date": r.stat_date.isoformat(),
            "hour": r.stat_hour,
            "usage": float(r.consumption) if r.consumption is not None else None,
            "unit": r.unit,
            "quality": r.quality,
            "startAt": r.start_at.strftime("%Y-%m-%d %H:%M:%S") if r.start_at else None,
            "endAt": r.end_at.strftime("%Y-%m-%d %H:%M:%S") if r.end_at else None,
            "note": r.note,
        }
        for r in qs
    ]
    return json_ok(
        {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "scope": scope_desc,
            "count": len(rows),
            "total": total,
            "items": rows,
        }
    )


@require_GET
def meters(request: HttpRequest) -> JsonResponse:
    """计量点台账：给后台「计量点位」「数据质量」页用。"""
    usage = _meter_today_usage()
    items = []
    for m in EnergyMeter.objects.select_related("line", "gateway").order_by("energy_type__sort", "code"):
        agg = usage.get(m.id) or {}
        items.append(meter_json(m, today_usage=agg.get("total"), today_hours=agg.get("hours", 0)))
    return json_ok({"count": len(items), "items": items})


@require_GET
def collect_logs(request: HttpRequest) -> JsonResponse:
    limit = min(int(request.GET.get("limit", 50)), 500)
    rows = EnergyCollectLog.objects.select_related("gateway").order_by("-started_at")[:limit]
    items = [
        {
            "gateway": r.gateway.code if r.gateway else "-",
            "gatewayName": r.gateway.name if r.gateway else "",
            "startedAt": r.started_at.strftime("%Y-%m-%d %H:%M:%S"),
            "finishedAt": r.finished_at.strftime("%Y-%m-%d %H:%M:%S") if r.finished_at else None,
            "durationMs": r.duration_ms,
            "total": r.total,
            "okCount": r.ok_count,
            "failCount": r.fail_count,
            "status": "success" if r.fail_count == 0 else ("partial" if r.ok_count else "failed"),
            "message": r.message,
        }
        for r in rows
    ]
    return json_ok({"count": len(items), "items": items})


@require_GET
def collect_summary(request: HttpRequest) -> JsonResponse:
    """采集总览：给巡检 / 首页卡片用。"""
    since = datetime.now() - timedelta(hours=24)
    agg = EnergyCollectLog.objects.filter(started_at__gte=since).aggregate(
        rounds=Count("id"), ok=Sum("ok_count"), fail=Sum("fail_count"), last=Max("started_at")
    )
    stale = EnergyMeter.objects.filter(enabled=True).exclude(last_ok=True).count()
    return json_ok(
        {
            "windowHours": 24,
            "rounds": agg["rounds"] or 0,
            "okCount": agg["ok"] or 0,
            "failCount": agg["fail"] or 0,
            "lastCollectAt": agg["last"].strftime("%Y-%m-%d %H:%M:%S") if agg["last"] else None,
            "abnormalMeters": stale,
            "meterTotal": EnergyMeter.objects.filter(enabled=True).count(),
            "hourlyUsageRows": EnergyHourly.objects.filter(stat_date=datetime.now().date()).count(),
            "productionRows": ProductionHourly.objects.filter(stat_date=datetime.now().date()).count(),
            "summaryRows": (
                EnergyDaily.objects.count() + EnergyMonthly.objects.count() + EnergyYearly.objects.count()
            ),
            # 当前采集节奏（现场核对「是不是每小时采一次」时看这个）
            "cadence": slots.describe(),
        }
    )


@require_GET
def period_summary(request: HttpRequest) -> JsonResponse:
    """日 / 月 / 年总计 —— 读 `energy_daily / energy_monthly / energy_yearly`。

    v1.3.0 起这三张表按「产线 × 能源类型」分行，`summary.period_rows()` 会把它们
    拼回「一个周期一行、电水汽齐备」的形状，**对外结构一字未改**。

    参数：dim=day|month|year（默认 day）、scope=line|workshop（默认 workshop）、
          line=W103、limit=N（默认 40，按周期倒序）
    """
    dim = request.GET.get("dim", PeriodSummary.DIM_DAY)
    scope = request.GET.get("scope", PeriodSummary.SCOPE_WORKSHOP)
    if dim not in dict(PeriodSummary.DIM_CHOICES):
        return json_err(f"dim 取值必须是 day / month / year，收到 {dim}")
    if scope not in dict(PeriodSummary.SCOPE_CHOICES):
        return json_err(f"scope 取值必须是 line / workshop，收到 {scope}")

    # ── 先取出库里已有的周期键（倒序、取 limit 个）──
    model, year_mode = {
        PeriodSummary.DIM_DAY: (EnergyDaily, False),
        PeriodSummary.DIM_MONTH: (EnergyMonthly, False),
        PeriodSummary.DIM_YEAR: (EnergyYearly, True),
    }[dim]
    field = {PeriodSummary.DIM_DAY: "stat_date", PeriodSummary.DIM_MONTH: "stat_month", PeriodSummary.DIM_YEAR: "stat_year"}[dim]

    line_obj = None
    qs = model.objects.all()
    if scope == PeriodSummary.SCOPE_LINE:
        code = request.GET.get("line")
        if not code:
            return json_err("scope=line 时必须给 line 参数，如 line=W103")
        line_obj = ProductionLine.objects.filter(line_code=str(code).upper()).first()
        if line_obj is None:
            return json_err(f"产线不存在：{code}")
        qs = qs.filter(line=line_obj)
    else:
        # 车间级：电力取全部真实产线，水汽取哨兵行 —— period_rows 里处理
        qs = qs.exclude(line__line_type=ProductionLine.TYPE_WORKSHOP) | qs.filter(
            line__line_type=ProductionLine.TYPE_WORKSHOP
        )

    limit = min(int(request.GET.get("limit", 40)), 400)
    keys_raw = sorted({v for v in qs.values_list(field, flat=True) if v is not None}, reverse=True)[:limit]
    keys = [str(k) if year_mode else (k.strftime("%Y-%m") if dim == PeriodSummary.DIM_MONTH else k.isoformat()) for k in keys_raw]

    rows = S.period_rows(dim, scope, line_obj, keys)
    line_for_plan = line_obj

    items = []
    for key in keys:
        row = rows[key]
        # 计划产量：汇总表里没有这一列（产量未接入），按额定产能 × 天数 现算，
        # 供界面显示参考；产量接入后应改为读真实计划。
        days = (row.end_date - row.start_date).days + 1
        rated = line_for_plan.rated if line_for_plan is not None else sum(
            l.rated for l in ProductionLine.lines_qs()
        )
        items.append(
            {
                "scope": row.scope,
                "line": row.line.line_code if row.line else None,
                "dim": row.dim,
                "periodKey": row.key,
                "startDate": row.start_date.isoformat(),
                "endDate": row.end_date.isoformat(),
                # ⚠ 不要写 float(x)：这些字段都可空（该周期没有可信数据时为 NULL，
                #   绝不补 0），float(None) 会让整个接口 500（B-509）。
                #   直接把 Decimal / None 交给 `EepJSONEncoder` 即可。
                "output": row.output,
                "kwh": row.kwh,
                "waterT": row.water_t,
                "steamT": row.steam_t,
                "planOutput": int(rated * 24 * 0.88 * days) if rated else 0,
                "unitKwh": row.unit_kwh,
                "coveredHours": row.covered_hours,
                "quality": row.quality,
                "computedAt": "",
            }
        )
    return json_ok({"dim": dim, "scope": scope, "count": len(items), "items": items})


@require_GET
def meter_categories(request: HttpRequest) -> JsonResponse:
    """★ 计量点分类树 —— 后台「电 / 水 / 汽计量」页的三级联动数据源。

    参数：
      kind   可选，elec | water | steam —— 只取该能源类型的点位
             （电计量页传 elec、水计量页传 water、汽计量页传 steam；
               不传则返回全部，供调试与后续「用量查询」页复用）

    两种模式（同一能源互斥，见 `_category_tree`）：
      ① 绑定树模式：该能源只要有一个「设备 + 启用表」，就完全按绑定页维护的
         车间 / 类型 / 设备输出。`workshopCode` 为 `BWS-<绑定车间ID>`，
         `bindingDriven=true`；每个类型带 `bindings`（设备）与 `devices`（被引用的
         物理表，供「单块仪表」查询）。
      ② 原始模式：没有绑定配置时按计量点台账的 usage_type / device_name 分组。

    结构：
      [{ workshop, workshopCode, bindingDriven, types: [
            { id, usageType, energy, bindingDriven, bindings: [...], devices: [...] }
      ]}]

    ⚠ 与「大屏」无关：本接口只为后台的筛选下拉服务，大屏接口一律不动。
    """
    kind = request.GET.get("kind")
    try:
        tree = _category_tree(kind)
    except EnergyType.DoesNotExist:
        return json_err(f"未知能源类型：{kind}（可选 elec / water / steam）")
    return json_ok(
        {
            "tree": tree,
            "count": sum(len(t["devices"]) for w in tree for t in w["types"]),
            "bindingCount": sum(len(t.get("bindings", [])) for w in tree for t in w["types"]),
        }
    )


@require_GET
def usage_range(request: HttpRequest) -> JsonResponse:
    """★ 按时间段查询用量 —— 大屏与后台共用。

    参数：
      date               ★ 单日查询：`YYYY-MM-DD`，等价于 `from=该日 00:00&to=该日 23:00`。
                         与 from/to 二选一；同时给出时 **date 优先**。
                         （后台「电/水/汽计量」选的是「哪一天」，用 date 表达最自然。）
      from / to          **精确到小时**：`YYYY-MM-DD HH`（兼容纯日期，取当日 00:00）
                         缺省为今天；最长 366 天
      granularity        hour | day | month（默认 day）
      scope              workshop | line | all（默认 all：车间 + 各线）
      line               当 scope=line 时指定产线，如 W103
      kind / workshop / usage_type / device / node_code
                         ★ v1.5.2 后台三级筛选（车间 → 用能类型 → 设备）。
                         与「线别」不同：这套维度能表达辅机 / 瓶胚 / 调配这类
                         **不属于任何单条产线**的计量单元（现场接口表里它们的
                         「线别」列写的是设备组合名）。
                         任一项给定即进入「焦点」通道，只返回该范围一条序列。
      binding           ★ v1.7.4 绑定设备 ID：按该设备在绑定页勾选的计量点出数。
      bindingType       ★ v1.7.4 绑定类型 ID：合并该类型下所有设备的计量点
                         （去重）出数，用于第三级选「全部设备」。
      meter             ★ v1.7.4 单表查询：计量点编码，只看这一块表。
                         meter 优先于 binding / bindingType，binding 优先于
                         bindingType；与 kind、workshop 冲突时一律 400，
                         不静默退化成另一个口径。
                         ⚠ 参数名**驼峰与下划线都收**（`usageType` = `usage_type`，
                           `nodeCode` = `node`）—— 前端发驼峰、手敲/脚本习惯下划线，
                           只认一种会让另一种被静默忽略、退化成车间全量口径。

    返回：labels（时间轴）+ series（每条一组，车间/各线/焦点）+ utility（水汽，仅车间）
          + totals（区间合计）+ productionAvailable（产量是否已接入）。

    ⚠ 产量字段在产量侧接入前恒为 0，并带 `productionAvailable=false` 显式标注 ——
      界面据此显示「产量未接入」而不是让人以为「今天真没产量」。
    ⚠ 小时端点只在 `granularity=hour` 时生效；day / month 的桶是整天/整月，
      端点会被规范到所属周期边界（不做「半天」这种桶）。
    ⚠ B-537：`date` 曾是「文档里写了、代码里没读」的参数 —— 传 `date=昨天`
      会被静默忽略并回退成「今天」，界面看着有数、其实是另一天的数。
      非法 date 一律 400，不静默回退（同项目铁律：参数错就要报错）。
    """
    date_raw = request.GET.get("date")
    if date_raw:
        # date 优先于 from/to：单日查询是最常用入口，语义要唯一。
        # `date` 表示**生产日开始日期**，窗口 = 当天 06:00 → 次日 06:00。
        # ⚠ Django 的 parse_date 只对**格式**错误返回 None；月份/日越界
        #   （2026-13-99）会直接抛 ValueError → 未捕获就是 HTTP 500。
        #   两种错都属「参数错」，必须一律 400 并把原因说清楚。
        try:
            day_sel = parse_date(date_raw)
        except ValueError:
            day_sel = None
        if day_sel is None:
            return json_err(f"date 格式必须是 YYYY-MM-DD，收到 {date_raw}")
        start = end = day_sel
        start_at = B.day_start(day_sel)
        end_at = B.day_end(day_sel) - timedelta(seconds=1)
    else:
        now_real = datetime.now()
        try:
            start_at, end_at = ranges.parse_hours(
                request, default_start=B.day_start(B.production_day(now_real))
            )
        except ValueError as exc:
            return json_err(str(exc))
        start = B.production_day(start_at)
        # 结束时刻正好落在 06:00 时，它属于下一个生产日，而区间并不包含它
        end = B.production_day(end_at - timedelta(seconds=1))
        if end < start:
            end = start

    granularity = request.GET.get("granularity", "day")
    scope = request.GET.get("scope", "all")
    if granularity not in ("hour", "day", "month"):
        return json_err(f"granularity 取值必须是 hour / day / month，收到 {granularity}")
    if scope not in ("workshop", "line", "all"):
        return json_err(f"scope 取值必须是 workshop / line / all，收到 {scope}")

    line_code = request.GET.get("line")
    if scope == "line" and not line_code:
        return json_err("scope=line 时必须给 line 参数，如 line=W103")

    # 参考日：给前端标「服务器认为当前是哪个生产日」。date 显式给了就用它。
    now = datetime.now()
    day = day_sel if date_raw else B.production_day(now)

    # ★ v1.5.2 三级筛选参数：**同时接受驼峰与下划线两种写法**。
    #   前端 `getRange()` 把 `usageType` 转成 `usage_type` 发出来，而现场/大屏
    #   调试时习惯直接手敲 `usageType=`。旧代码只读 `usage_type`，于是手敲的
    #   那一份被**静默忽略**、退化成车间全量（31 块表而不是 13 块），
    #   界面看着有数据，其实是另一个口径（B-535 同族：认不出的参数一路静默）。
    def q(*names: str) -> str | None:
        for n in names:
            v = request.GET.get(n)
            if v:
                return v
        return None

    binding_raw = q("binding", "bindingId", "binding_id")
    binding_id: int | None = None
    if binding_raw:
        try:
            binding_id = int(binding_raw)
        except ValueError:
            return json_err(f"binding 必须是绑定设备 ID（数字），收到 {binding_raw}")

    binding_type_raw = q("bindingType", "binding_type", "binding_type_id")
    binding_type_id: int | None = None
    if binding_type_raw:
        try:
            binding_type_id = int(binding_type_raw)
        except ValueError:
            return json_err(
                f"bindingType 必须是绑定类型 ID（数字），收到 {binding_type_raw}"
            )

    try:
        data = ranges.usage_range(
            start,
            end,
            granularity=granularity,
            scope=scope,
            line_code=line_code,
            now=now,
            start_at=start_at,
            end_at=end_at,
            kind=q("kind"),
            workshop=q("workshop"),
            usage_type=q("usage_type", "usageType", "usage"),
            device=q("device", "deviceName"),
            node_code=q("node", "nodeCode", "node_code"),
            binding_id=binding_id,
            binding_type_id=binding_type_id,
            meter_code=q("meter", "meterCode", "meter_code"),
        )
    except ValueError as exc:
        # 绑定 / 单表不存在、跨车间、跨能源 —— 一律明确报错，不静默退化成别的口径
        return json_err(str(exc))
    # v1.13.4/5：单耗图的标准线 —— 按当前口径下发参考值，前端画虚线（同纵轴）。
    #   · 选到具体产线 → 该线「当前产品容量」对应的电标准（standard_for_line）；
    #   · v1.14.0：命中集合全部落在辅机节点 → 按分项下发：全冰水 → 冰水标准、
    #     全高低压 → 高低压标准、冰水+高低压（= 选「辅机用电」或空压冰水节点）→
    #     辅机整体标准；混入瓶胚 / 调配 → 如实 null（瓶胚只计电量、调配没有
    #     标准，画车间 0.56 的虚线只会误导 —— 现场反馈 2026-12-23）；
    #   · 车间合计等其他口径 → 「车间标准单耗」配置（电 kWh/标箱、水/汽 kg/标箱，
    #     v1.13.5 起现场给定 0.56 / 9.86 / 0.22，配置页可改；电未配置时退回各线
    #     平均的旧行为，水 / 汽未配置如实 null）。
    unit_consumption = data.get("unitConsumption") or {}
    energy_code = {"elec": EnergyType.ELECTRIC, "water": EnergyType.WATER, "steam": EnergyType.STEAM}.get(
        (q("kind") or "").lower()
    )
    # 是否带了任何「具体到类型 / 设备 / 单表」的选择参数 ——
    # 只选了绑定车间（workshop=BWS-x，三级下拉第一级）时才会尝试 bw:<id> 行
    focused_binding_param = bool(
        binding_id
        or binding_type_id
        or q("meter", "meterCode", "meter_code")
        or q("device", "deviceName")
        or q("node", "nodeCode", "node_code")
        or q("usage_type", "usageType", "usage")
    )
    if unit_consumption and energy_code:
        if energy_code == EnergyType.ELECTRIC:
            # 电：标准虚线按查询口径逐级匹配（v1.14.0）——
            #   ① 精确口径行：binding=X → `bd:X` → 其类型 `bt:<type>`；
            #      bindingType=X → `bt:X`；只选绑定车间 → `bw:<id>`；
            #   ② 计量语义归类（放宽版）：纯辅机集合 → 预设分项行
            #      （ice_water / air / aux_all）；瓶胚 / 调配无预设 → 如实 null；
            #   ③ 选到具体产线 → 该线标准；
            #   ④ 其余（车间合计 / 多线聚合）→ 车间标准。
            # ⚠ 纯辅机 / 精确口径判定**先于**选线判定：`_production_lines_for`
            #   在「车间只有一条产线」时会把 production.line 置成那条线，
            #   而辅机 / 设备选择从来不属于任何一条产线。
            aux_category, aux_only = _aux_standard_category_for(data.get("focusMeters") or [])
            scope_line = (data.get("production") or {}).get("line")
            ws_param = q("workshop") or ""
            chain: list[str] = []
            if binding_id:
                chain.append(f"bd:{binding_id}")
                dev = MeterBindingDevice.objects.filter(id=binding_id).first()
                if dev is not None:
                    chain.append(f"bt:{dev.type_id}")
            elif binding_type_id:
                chain.append(f"bt:{binding_type_id}")
            elif not focused_binding_param and ws_param.upper().startswith("BWS-"):
                chain.append(f"bw:{ws_param.upper()[4:]}")

            std_val: float | None = None
            for scope in chain:
                hit = STD.category_standard(scope, EnergyType.ELECTRIC)
                if hit is not None:
                    std_val = hit
                    break

            if std_val is not None:
                unit_consumption["standard"] = std_val
            elif aux_only:
                # 冰水 / 高低压 / 辅机整体 → 预设分项标准；
                # 瓶胚 / 调配无预设行 → 如实 null（配置了对应 bt/bd 行则在①命中）
                std_val = STD.category_standard(aux_category, EnergyType.ELECTRIC) if aux_category else None
                unit_consumption["standard"] = float(std_val) if std_val is not None else None
            elif scope_line:
                line_row = ProductionLine.objects.filter(line_code=scope_line).first()
                std_val = STD.standard_for_line(line_row, EnergyType.ELECTRIC) if line_row else None
                unit_consumption["standard"] = float(std_val) if std_val is not None else None
            else:
                std_val = STD.workshop_standard(EnergyType.ELECTRIC)
                unit_consumption["standard"] = float(std_val) if std_val is not None else None
        else:
            # 水 / 汽（kg/标箱）：车间口径，无分线实测，标准只来自车间配置
            std_val = STD.workshop_standard(energy_code)
            unit_consumption["standard"] = float(std_val) if std_val is not None else None
    data["cadence"] = slots.describe()
    data["serverDate"] = day.isoformat()
    data["fromHour"] = start_at.strftime("%Y-%m-%d %H:%M")
    data["toHour"] = end_at.strftime("%Y-%m-%d %H:%M")
    return json_ok(data)


@require_GET
def dashboard(request: HttpRequest) -> JsonResponse:
    """★ 数据中心（后台首页）主数据 —— 按「电 / 水 / 汽」出累计序列 + 单箱变动费用。

    参数：
      from / to      **精确到小时**：`YYYY-MM-DD HH`（也兼容纯日期）
                     缺省为「当前生产日 06:00 → 当前整点」
      granularity    hour | day | month | year（默认 hour；day 按生产日，month/year 按生产月/年累计）
      line           可选，如 W103。给定后水/汽序列一律 null ——
                     车间只有总表，**不存在线别的水/汽**，界面据此禁用勾选，
                     而不是画一条全零线（零会被读成「这条线没用过水」）

    与 `/api/energy/range` 同源同口径；缺算料时相关字段为 null 并在
    `cost.blockers` 里写清原因，界面必须把原因显示出来。
    """
    now = datetime.now()
    try:
        start_at, end_at = ranges.parse_hours(
            request, default_start=B.day_start(B.production_day(now))
        )
    except ValueError as exc:
        return json_err(str(exc))

    granularity = request.GET.get("granularity", "hour")
    if granularity not in ("hour", "day", "month", "year"):
        return json_err(f"granularity 取值必须是 hour / day / month / year，收到 {granularity}")

    line_code = request.GET.get("line")
    if line_code and not ProductionLine.objects.filter(line_code=line_code.upper()).exists():
        return json_err(f"产线不存在：{line_code}", 404)

    data = ranges.dashboard_range(
        start_at, end_at, granularity=granularity, line_code=line_code.upper() if line_code else None, now=now
    )
    data["cadence"] = slots.describe()
    return json_ok(data)


@require_GET
def cost_water(request: HttpRequest) -> JsonResponse:
    """成本水日用量与水利用率（v1.8.8，后台水计量页「成本水利用率」用）。

    参数：
      from / to   `YYYY-MM-DD`，缺省为近 30 个自然日。

    返回：
      rows[]   每个自然日的 总用水量 / 成本水用量 / 水利用率（%）
      latest   最近一个有成本水数据的日期（页面三张卡用）
      factor   水利用率公式系数（0.65）

    ⚠ 只有日粒度；总用水量按**生产日 06:00—次日 06:00** 取本系统水表合计，
      与用量计量口径一致（v1.8.8 起不再用自然日 00:00—24:00）。
    """
    now = datetime.now()
    raw_from = request.GET.get("from")
    raw_to = request.GET.get("to")
    try:
        start = parse_date(raw_from) if raw_from else None
        end = parse_date(raw_to) if raw_to else None
        if raw_from and start is None:
            raise ValueError(raw_from)
        if raw_to and end is None:
            raise ValueError(raw_to)
    except ValueError:
        return json_err("日期格式必须是 YYYY-MM-DD")
    end = end or now.date()
    start = start or (end - timedelta(days=29))
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end - timedelta(days=366)
    return json_ok(CW.daily_series(start, end))


@csrf_exempt
@require_POST
def admin_cost_water_collect(request: HttpRequest) -> JsonResponse:
    """手动补采成本水（v1.8.8）。

    外部接口没有日期参数，永远返回「它当前提供的那一天」（正常是上一自然日）。
    定时任务 11:30 后拉取；若那时接口尚未返回数据，可在后台手动再拉一次。

    ⚠ 不改变定时任务的行为与频率，这里只是一次性的补采入口。
    """
    try:
        obj = CW.fetch_and_store()
    except CW.CostWaterError as exc:
        return json_err(str(exc), status=502, code="COST_WATER_FETCH_FAILED")
    return json_ok(
        {
            "date": obj.stat_date.isoformat(),
            "costWaterT": float(obj.total_water_usage),
            "workshop": obj.workshop,
            "recordCount": obj.record_count,
            "nonZeroCount": obj.non_zero_count,
            "message": obj.meta_msg,
            "fetchedAt": obj.updated_at.isoformat(),
        }
    )


@require_GET
def unit_consumption(request: HttpRequest) -> JsonResponse:
    """水 / 汽单耗（kg/箱，v1.8.8）。

    参数：
      energy       water | steam（默认 water）
      granularity  day | month（默认 day；成本水只有日数据，故不提供小时）
      from / to    `YYYY-MM-DD`，按**生产日**解释；缺省为当月（day）/ 本年（month）

    水单耗 = (总用水量 − 成本水用量) × 1000 ÷ 标箱产量；
    成本水缺失的日期单耗为 null，不用总用水量硬算。
    """
    energy = request.GET.get("energy", "water")
    if energy not in ("water", "steam"):
        return json_err(f"energy 取值必须是 water / steam，收到 {energy}")
    granularity = request.GET.get("granularity", "day")
    if granularity not in ("day", "month"):
        return json_err(f"granularity 取值必须是 day / month，收到 {granularity}")

    now = datetime.now()
    today = B.production_day(now)
    default_start = today.replace(day=1) if granularity == "day" else today.replace(month=1, day=1)
    try:
        start = parse_date(request.GET["from"]) if request.GET.get("from") else default_start
        end = parse_date(request.GET["to"]) if request.GET.get("to") else today
    except (ValueError, TypeError):
        return json_err("日期格式必须是 YYYY-MM-DD")
    if start is None or end is None:
        return json_err("日期格式必须是 YYYY-MM-DD")
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end - timedelta(days=366)
    return json_ok(
        ranges.unit_consumption_range(energy, granularity, start, end, now=now)
    )


def _feishu_config_json(cfg: FeishuConfig) -> dict:
    """配置回显 —— **绝不返回应用密钥明文**，只告诉前端是否已设置。"""
    return {
        "appId": cfg.app_id,
        "appSecret": "",
        "hasSecret": bool(cfg.app_secret),
        "chatId": cfg.chat_id,
        "enabled": cfg.enabled,
        "electricThreshold": float(cfg.electric_threshold or 0),
        "waterThreshold": float(cfg.water_threshold or 0),
        "steamThreshold": float(cfg.steam_threshold or 0),
        "updatedAt": cfg.updated_at,
        "updatedBy": cfg.updated_by,
    }


@csrf_exempt
@require_http_methods(["GET", "PUT"])
def admin_feishu_config(request: HttpRequest) -> JsonResponse:
    """飞书通知配置（v1.9.0，单例）。GET 回显；PUT 保存。"""
    cfg = FS.load_config()
    if request.method == "GET":
        return json_ok(_feishu_config_json(cfg))
    try:
        body = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    if "appId" in body:
        cfg.app_id = str(body.get("appId") or "").strip()[:128]
    secret = str(body.get("appSecret") or "").strip()
    if secret:
        cfg.app_secret = secret[:256]
    if "chatId" in body:
        cfg.chat_id = str(body.get("chatId") or "").strip()[:128]
    if "enabled" in body:
        cfg.enabled = bool(body.get("enabled"))
    for key, field in (
        ("electricThreshold", "electric_threshold"),
        ("waterThreshold", "water_threshold"),
        ("steamThreshold", "steam_threshold"),
    ):
        if key in body:
            try:
                setattr(cfg, field, Decimal(str(body.get(key) or 0)))
            except (InvalidOperation, ValueError):
                return json_err(f"{key} 必须是数字")
    cfg.updated_by = str(body.get("updatedBy") or "admin")[:32]
    cfg.save()
    return json_ok(_feishu_config_json(cfg))


@csrf_exempt
@require_POST
def admin_feishu_test(request: HttpRequest) -> JsonResponse:
    """发送一条飞书测试卡片，验证应用 ID / 密钥 / 群聊 ID 是否可用。"""
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": "飞书通知测试"},
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "能源产效管理平台已成功连接到本群聊。\n异常通知开启后，将在产线无产量但能耗超阈值时提醒。",
                },
            }
        ],
    }
    try:
        message_id = FS.send_card(card)
    except FS.FeishuError as exc:
        return json_err(str(exc), status=502, code="FEISHU_SEND_FAILED")
    return json_ok({"messageId": message_id})


def _energy_user_json(u: EnergyUser) -> dict:
    lines = list(u.lines.all())
    if not lines and u.line_id:
        lines = [u.line]
    codes = [l.line_code for l in lines]
    names = [l.line_name for l in lines]
    return {
        "id": u.id,
        "username": u.username,
        "nickname": u.nickname,
        "feishuOpenId": u.feishu_open_id,
        "lineCodes": codes,
        "lineCode": codes[0] if codes else "",
        "lineName": "、".join(names),
        "roleName": u.role_name,
        "phone": u.phone,
        "email": u.email,
        "status": u.status,
        "updatedAt": u.updated_at,
    }


def _resolve_lines(raw) -> tuple[list[ProductionLine], str | None]:
    """把 lineCodes / lineCode 统一解析成产线列表（去重，保持顺序）。"""
    if raw is None:
        raw = []
    if isinstance(raw, str):
        raw = [raw]
    codes = []
    for item in raw:
        code = str(item or "").strip().upper()
        if code and code not in codes:
            codes.append(code)
    if not codes:
        return [], None
    lines = list(ProductionLine.objects.filter(line_code__in=codes))
    found = {line.line_code for line in lines}
    missing = [code for code in codes if code not in found]
    if missing:
        return [], f"产线不存在：{','.join(missing)}"
    by_code = {line.line_code: line for line in lines}
    return [by_code[code] for code in codes], None


@csrf_exempt
@require_http_methods(["GET", "POST"])
def admin_energy_users(request: HttpRequest) -> JsonResponse:
    """通知联系人（v1.9.0）：谁负责哪条线、飞书 open_id 是多少。"""
    if request.method == "GET":
        qs = EnergyUser.objects.select_related("line").prefetch_related("lines")
        status = str(request.GET.get("status") or "").strip()
        if status:
            qs = qs.filter(status=status)
        rows = [_energy_user_json(u) for u in qs]
        return json_ok(_paged(request, rows))
    try:
        body = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    username = str(body.get("username") or "").strip()[:64]
    if not username:
        return json_err("用户名不能为空")
    if EnergyUser.objects.filter(username=username).exists():
        return json_err(f"用户名已存在：{username}", status=409)
    user = EnergyUser(username=username)
    user.nickname = str(body.get("nickname") or "").strip()[:64]
    user.feishu_open_id = str(body.get("feishuOpenId") or "").strip()[:128]
    user.role_name = str(body.get("roleName") or "产线操作员").strip()[:64]
    user.phone = str(body.get("phone") or "").strip()[:32]
    user.email = str(body.get("email") or "").strip()[:128]
    user.status = (
        EnergyUser.STATUS_DISABLED
        if str(body.get("status") or "") == EnergyUser.STATUS_DISABLED
        else EnergyUser.STATUS_ENABLED
    )
    lines, error = _resolve_lines(
        body.get("lineCodes") if "lineCodes" in body else body.get("lineCode")
    )
    if error:
        return json_err(error)
    user.line = lines[0] if lines else None
    user.save()
    user.lines.set(lines)
    return json_ok({"row": _energy_user_json(user)})


@csrf_exempt
@require_http_methods(["PUT", "DELETE"])
def admin_energy_user_detail(request: HttpRequest, pk: int) -> JsonResponse:
    user = EnergyUser.objects.filter(pk=pk).first()
    if user is None:
        return json_err(f"联系人不存在：{pk}", 404)
    if request.method == "DELETE":
        user.delete()
        return json_ok({"deleted": pk})
    try:
        body = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    if "username" in body:
        username = str(body.get("username") or "").strip()[:64]
        if not username:
            return json_err("用户名不能为空")
        if EnergyUser.objects.exclude(pk=user.pk).filter(username=username).exists():
            return json_err(f"用户名已存在：{username}", status=409)
        user.username = username
    for key, field, limit in (
        ("nickname", "nickname", 64),
        ("feishuOpenId", "feishu_open_id", 128),
        ("roleName", "role_name", 64),
        ("phone", "phone", 32),
        ("email", "email", 128),
    ):
        if key in body:
            setattr(user, field, str(body.get(key) or "").strip()[:limit])
    if "status" in body:
        user.status = (
            EnergyUser.STATUS_DISABLED
            if str(body.get("status")) == EnergyUser.STATUS_DISABLED
            else EnergyUser.STATUS_ENABLED
        )
    if "lineCodes" in body or "lineCode" in body:
        lines, error = _resolve_lines(
            body.get("lineCodes") if "lineCodes" in body else body.get("lineCode")
        )
        if error:
            return json_err(error)
        user.line = lines[0] if lines else None
        user.save()
        user.lines.set(lines)
        return json_ok({"row": _energy_user_json(user)})
    user.save()
    return json_ok({"row": _energy_user_json(user)})


@require_GET
def admin_feishu_alert_logs(request: HttpRequest) -> JsonResponse:
    """飞书通知发送记录（最近 500 条）。"""
    rows = [
        {
            "id": x.id,
            "energy": x.energy,
            "lineCode": x.line.line_code if x.line_id else "",
            "scopeKey": x.scope_key,
            "date": x.stat_date,
            "hour": x.stat_hour,
            "usage": x.usage_value,
            "output": x.output_value,
            "threshold": x.threshold,
            "messageId": x.message_id,
            "sentAt": x.sent_at,
            "note": x.note,
        }
        for x in FeishuAlertLog.objects.select_related("line").order_by("-sent_at")[:500]
    ]
    return json_ok(_paged(request, rows))


@require_GET
def admin_params(request: HttpRequest) -> JsonResponse:
    """系统参数列表（成本单价 / 箱规 / 标准变动费用等）。

    这些参数是成本折算与告警判定的唯一真值来源（ADR-007），由后台「系统参数」页维护，
    不再散落到配置文件 —— 改一次价不该发一次版。
    """
    qs = SystemParam.objects.all()
    group = request.GET.get("group")
    if group:
        qs = qs.filter(group=group)
    else:
        # 能源单价已迁到「能源配置管理」页；系统参数页不再重复展示，
        # 否则同一值有两个入口，现场会以改错的那一处为准。
        qs = qs.exclude(group="能源价格")
    rows = [
        {
            "id": p.id,
            "key": p.key,
            "name": p.name,
            # value 为 NULL = 未标定。这里必须原样给 null：
            # 给 0 会让「每月标准变动费用」画出一条贴在零线上的假基准（B-505 同源）
            "value": p.value,
            "valueText": "未标定" if p.value is None else f"{p.value.normalize():f}",
            "unit": p.unit,
            "group": p.group,
            "remark": p.remark,
            "updatedAt": p.updated_at,
            "updatedBy": p.updated_by,
        }
        for p in qs
    ]
    return json_ok(_paged(request, rows))


@csrf_exempt
@require_http_methods(["PUT", "PATCH"])
def admin_param_detail(request: HttpRequest, pk: int) -> JsonResponse:
    """修改一个系统参数（只允许改值/名称/单位/说明，参数键不可改）。

    ⚠ 参数键是代码里的取值凭据，改键等于把参数删掉 —— 要换键请走 seed_params 命令。
    """
    obj = SystemParam.objects.filter(pk=pk).first()
    if obj is None:
        return json_err(f"参数不存在：{pk}", 404)

    body = _body(request)
    if "value" in body:
        raw = body["value"]
        if raw in (None, "", "null"):
            obj.value = None  # 主动清空 = 未标定（区别于 0）
        else:
            try:
                obj.value = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                return json_err(f"参数值必须是数字或留空，收到 {raw}")
    for field in ("name", "unit", "remark", "group"):
        if field in body:
            setattr(obj, field, str(body[field]))
    obj.updated_by = str(body.get("updatedBy") or "admin")
    obj.save()
    return json_ok({"id": obj.id, "key": obj.key, "value": obj.value, "updatedAt": obj.updated_at})


def _line_option(line: ProductionLine) -> dict:
    parent = line.parent if line.parent_id else None
    workshop = parent if parent is not None and parent.node_type == ProductionLine.NODE_WORKSHOP else None
    return {
        "code": line.line_code,
        "name": line.line_name,
        "workshop": workshop.line_name if workshop is not None else "",
        "workshopCode": workshop.line_code if workshop is not None else "",
        "product": line.product or "",
        "capacity": STD.capacity_from_product(line.product),
    }


def _group_standard_rows(rows, energies: list[EnergyType]) -> list[dict]:
    """把按能源拆开的行拼成「产线 + 瓶型」一行，供配置表直接显示。"""
    groups: dict[tuple[int, str], dict] = {}
    for r in rows:
        key = (r.line_id, r.bottle_capacity or "")
        group = groups.get(key)
        if group is None:
            parent = r.line.parent if r.line.parent_id else None
            workshop = (
                parent
                if parent is not None and parent.node_type == ProductionLine.NODE_WORKSHOP
                else None
            )
            group = {
                "key": f"{r.line.line_code}|{r.bottle_capacity or ''}",
                "line": r.line.line_code,
                "lineName": r.line.line_name,
                "workshop": workshop.line_name if workshop is not None else "",
                "workshopCode": workshop.line_code if workshop is not None else "",
                "bottleCapacity": r.bottle_capacity or "",
                "values": {},
                "remark": "",
                "updatedAt": None,
                "updatedBy": "",
            }
            groups[key] = group
        group["values"][r.energy_type.type_code] = r.value
        if r.remark and not group["remark"]:
            group["remark"] = r.remark
        if r.updated_at is not None and (
            group["updatedAt"] is None or r.updated_at > group["updatedAt"]
        ):
            group["updatedAt"] = r.updated_at
            group["updatedBy"] = r.updated_by

    for group in groups.values():
        for et in energies:
            group["values"].setdefault(et.type_code, None)
    return list(groups.values())


@csrf_exempt
@require_http_methods(["GET", "PUT", "PATCH", "DELETE"])
def admin_standard_units(request: HttpRequest) -> JsonResponse:
    """标准单耗配置（产线 + 瓶型容量，电/水/汽三列）。

    GET    支持 `workshop`（车间编码）/ `line`（产线编码）/ `capacity`（模糊）筛选。
    PUT    单行新增或修改：`{line, bottleCapacity, values:{ELECTRIC,WATER,STEAM}, remark}`；
           空串 / null 表示未标定，0 允许保存但界面显示 `-`。
    DELETE `line` + `capacity`（query 或 JSON body）删除整组三行。
    """
    lines = list(
        ProductionLine.objects.filter(node_type=ProductionLine.NODE_LINE)
        .select_related("parent")
        .order_by("sort", "line_code")
    )
    energies = list(EnergyType.objects.order_by("sort", "id"))
    energy_map = {et.type_code.upper(): et for et in energies}

    if request.method == "GET":
        qs = (
            StandardUnitConsumption.objects.filter(line__node_type=ProductionLine.NODE_LINE)
            .select_related("line", "line__parent", "energy_type")
            .order_by("line__sort", "line__line_code", "bottle_capacity", "energy_type__sort")
        )
        workshop = request.GET.get("workshop")
        if workshop:
            qs = qs.filter(line__parent__line_code=workshop.upper())
        line_code = request.GET.get("line")
        if line_code:
            qs = qs.filter(line__line_code=line_code.upper())
        capacity = str(request.GET.get("capacity") or "").strip()
        if capacity:
            qs = qs.filter(bottle_capacity__icontains=capacity)

        rows = _group_standard_rows(list(qs), energies)
        order = {ln.line_code: (ln.sort, ln.line_code) for ln in lines}
        rows.sort(key=lambda r: (order.get(r["line"], (9999, r["line"])), r["bottleCapacity"]))
        return json_ok(
            {
                "workshops": [
                    {"code": ws.line_code, "name": ws.line_name}
                    for ws in ProductionLine.workshops_qs().order_by("sort", "line_code")
                ],
                "lines": [_line_option(ln) for ln in lines],
                "energies": [
                    {
                        "code": et.type_code,
                        "name": et.type_name,
                        "unit": et.unit,
                        # v1.14.0：现场按标箱口径配置（此前标「/千瓶」，与实际存储值量级不符）
                        "perUnit": {"ELECTRIC": "kWh/标箱"}.get(et.type_code, "kg/标箱"),
                    }
                    for et in energies
                ],
                # v1.13.5：车间标准单耗（车间口径没有瓶型维度，按能源一行）
                "workshopStandards": [
                    {
                        "energy": et.type_code,
                        "name": et.type_name,
                        "unit": {"ELECTRIC": "kWh/标箱"}.get(et.type_code, "kg/标箱"),
                        "value": (lambda r: float(r.value) if r and r.value is not None else None)(
                            WorkshopStandard.objects.filter(
                                energy_type=et, category=WorkshopStandard.CATEGORY_WORKSHOP
                            ).first()
                        ),
                    }
                    for et in energies
                ],
                "rows": rows,
            }
        )

    if request.method == "DELETE":
        # DELETE 的 line/capacity 既可从 query 传，也可从 JSON body 传；
        # 表单编码的 body 不应让删除失败，解析不了就按空对象处理。
        body = {}
        if request.body:
            try:
                body = _body(request)
            except ValueError:
                body = {}
        raw_line = str(body.get("line") or request.GET.get("line") or "").upper()
        capacity = str(
            body.get("bottleCapacity") if body.get("bottleCapacity") is not None
            else request.GET.get("capacity") or ""
        )
        line = next((ln for ln in lines if ln.line_code.upper() == raw_line), None)
        if line is None:
            return json_err(f"产线不存在或不是产线节点：{raw_line}")
        deleted, _ = StandardUnitConsumption.objects.filter(
            line=line, bottle_capacity=capacity
        ).delete()
        return json_ok({"deleted": deleted, "line": line.line_code, "bottleCapacity": capacity})

    try:
        body = _body(request)
    except ValueError as exc:
        return json_err(str(exc))

    raw_line = str(body.get("line") or "").upper()
    line = next((ln for ln in lines if ln.line_code.upper() == raw_line), None)
    if line is None:
        return json_err(f"产线不存在或不是产线节点：{raw_line}")
    capacity = str(body.get("bottleCapacity") or "").strip()[:32]
    raw_values = body.get("values")
    if not isinstance(raw_values, dict):
        return json_err("values 必须是对象（含 ELECTRIC / WATER / STEAM）")
    remark = str(body.get("remark") or "")[:200]
    updated_by = str(body.get("updatedBy") or "admin")[:32]

    pending: list[tuple[EnergyType, Decimal | None]] = []
    for code, et in energy_map.items():
        raw = raw_values.get(code)
        if raw in (None, "", "null"):
            value = None
        else:
            try:
                value = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                return json_err(f"{line.line_code} / {et.type_name} 的标准单耗必须是数字或留空")
            if value < 0:
                return json_err(f"{line.line_code} / {et.type_name} 的标准单耗不能为负数")
        pending.append((et, value))

    with transaction.atomic():
        for et, value in pending:
            StandardUnitConsumption.objects.update_or_create(
                line=line,
                bottle_capacity=capacity,
                energy_type=et,
                defaults={"value": value, "remark": remark, "updated_by": updated_by},
            )
        rows = _group_standard_rows(
            list(
                StandardUnitConsumption.objects.filter(
                    line=line, bottle_capacity=capacity
                ).select_related("line", "line__parent", "energy_type")
            ),
            energies,
        )
    return json_ok({"saved": len(pending), "row": rows[0] if rows else None})


#: v1.14.0：辅机分项标准口径（现场只用 ELECTRIC；瓶胚产量未接入，
#: 只计用电量不算单耗 —— 不提供瓶胚的预设标准；需要时可在「其他口径」里
#: 对绑定类型「瓶胚用电」自行添加）。
_AUX_STANDARD_CATEGORIES = (
    (WorkshopStandard.CATEGORY_ICE_WATER, "辅机-冰水"),
    (WorkshopStandard.CATEGORY_AIR, "辅机-高低压"),
    (WorkshopStandard.CATEGORY_AUX_ALL, "辅机整体(冰水+高低压)"),
)

#: v1.14.0：合法口径键 —— 预设口径 + 计量绑定树对象（bw/bt/bd:<id>）
_SCOPE_RE = re.compile(r"^(workshop|ice_water|air|aux_all|bw:\d+|bt:\d+|bd:\d+)$")


def _scope_label(scope: str) -> str:
    """口径键 → 显示名（绑定树对象实时解析；已删除的节点如实标注）。"""
    if scope == WorkshopStandard.CATEGORY_WORKSHOP:
        return "车间整体"
    for cat, label in _AUX_STANDARD_CATEGORIES:
        if cat == scope:
            return label
    m = re.match(r"^(bw|bt|bd):(\d+)$", scope)
    if not m:
        return scope
    kind, obj_id = m.group(1), int(m.group(2))
    if kind == "bw":
        row = MeterBindingWorkshop.objects.filter(id=obj_id).first()
        return f"{row.name}（车间）" if row else f"车间#{obj_id}（已删除）"
    if kind == "bt":
        row = MeterBindingType.objects.select_related("workshop").filter(id=obj_id).first()
        return f"{row.name}（类型）" if row else f"类型#{obj_id}（已删除）"
    row = MeterBindingDevice.objects.select_related("type").filter(id=obj_id).first()
    return f"{row.type.name}·{row.name}（设备）" if row else f"设备#{obj_id}（已删除）"


def admin_workshop_standards(request: HttpRequest) -> JsonResponse:
    """标准单耗配置（v1.13.5 车间口径；v1.14.0 分项 + 计量绑定树任意口径）。

    GET    items = 全部口径行，元素
           `{scope, energy, label, unit, value}`：
           · scope = `workshop`（车间整体，电/水/汽）| `ice_water` / `air` / `aux_all`
             （辅机分项预设，电）| `bw:<id>` / `bt:<id>` / `bd:<id>`
             （计量绑定树的车间 / 类型 / 设备，电）；
           · label 为显示名（绑定树对象实时解析，已删除节点如实标注）。
           未配置的绑定口径不在 items 里 —— 由前端「添加」后随 PUT 落库。
    PUT    `{values: {<scope>: {ELECTRIC: "0.5"}}, deletes: ["bd:9"]}`：
           values 按口径分组（空串 / null = 未标定，行保留）；deletes 删除整行
           （绑定口径行删除 = 恢复「未配置」）。值即生效。
    消费方：大屏与数据中心「车间目标」、计量页单耗图标准虚线（按查询口径
    匹配 bd/bt/bw 行，逐级回退到预设分项、车间标准）、能源日报辅机分项对比列。
    """
    energies = list(EnergyType.objects.order_by("sort", "id"))
    units = {"ELECTRIC": "kWh/标箱", "WATER": "kg/标箱", "STEAM": "kg/标箱"}

    def _val(r: WorkshopStandard | None) -> float | None:
        return float(r.value) if r is not None and r.value is not None else None

    def _items() -> list[dict]:
        rows = {
            (r.energy_type_id, r.category): r
            for r in WorkshopStandard.objects.select_related("energy_type")
        }
        items: list[dict] = []
        # 预设行：车间整体（电 / 水 / 汽）+ 辅机分项（电），顺序与界面分组一致
        for et in energies:
            items.append(
                {
                    "scope": WorkshopStandard.CATEGORY_WORKSHOP,
                    "energy": et.type_code,
                    "label": "车间整体",
                    "name": et.type_name,
                    "unit": units.get(et.type_code, ""),
                    "value": _val(rows.get((et.id, WorkshopStandard.CATEGORY_WORKSHOP))),
                }
            )
        elec = next((et for et in energies if et.type_code == EnergyType.ELECTRIC), None)
        if elec is not None:
            for cat, label in _AUX_STANDARD_CATEGORIES:
                items.append(
                    {
                        "scope": cat,
                        "energy": EnergyType.ELECTRIC,
                        "label": label,
                        "name": elec.type_name,
                        "unit": units[EnergyType.ELECTRIC],
                        "value": _val(rows.get((elec.id, cat))),
                    }
                )
        # 计量绑定树口径行（bw / bt / bd，电）：配置过才出现，label 实时解析
        binding_scopes = sorted(
            (r.category for r in rows.values() if re.match(r"^b[wdt]:\d+$", r.category)),
            key=lambda s: (s.split(":")[0], int(s.split(":")[1])),
        )
        if elec is not None:
            for scope in binding_scopes:
                items.append(
                    {
                        "scope": scope,
                        "energy": EnergyType.ELECTRIC,
                        "label": _scope_label(scope),
                        "name": elec.type_name,
                        "unit": units[EnergyType.ELECTRIC],
                        "value": _val(rows.get((elec.id, scope))),
                    }
                )
        return items

    if request.method == "GET":
        return json_ok({"items": _items()})

    if request.method != "PUT":
        return json_err("仅支持 GET / PUT", 405)
    body = _body(request)
    raw_values = body.get("values")
    if not isinstance(raw_values, dict):
        return json_err("values 必须是对象（键为口径 scope，值为 {能源: 数值}）")
    deletes = body.get("deletes")
    if deletes is None:
        deletes = []
    if not isinstance(deletes, list):
        return json_err("deletes 必须是口径数组")
    updated_by = str(body.get("updatedBy") or "admin")[:32]
    energy_map = {et.type_code: et for et in energies}

    for scope in deletes:
        if not _SCOPE_RE.match(str(scope)):
            return json_err(f"未知的统计口径：{scope}")

    pending: list[tuple[EnergyType, str, float | None]] = []
    for scope, per_energy in raw_values.items():
        scope = str(scope)
        if not _SCOPE_RE.match(scope):
            return json_err(f"未知的统计口径：{scope}")
        if not isinstance(per_energy, dict):
            return json_err(f"口径 {scope} 的值必须是 {{能源: 数值}} 对象")
        # 绑定树口径：对象必须存在（防手滑造出永远匹配不上的幽灵行）
        if re.match(r"^b[wdt]:\d+$", scope):
            kind, obj_id = scope.split(":")
            exists = {
                "bw": MeterBindingWorkshop.objects.filter(id=int(obj_id)).exists(),
                "bt": MeterBindingType.objects.filter(id=int(obj_id)).exists(),
                "bd": MeterBindingDevice.objects.filter(id=int(obj_id)).exists(),
            }[kind]
            if not exists:
                return json_err(f"口径 {scope} 对应的计量绑定对象不存在")
        for code, raw in per_energy.items():
            et = energy_map.get(str(code))
            if et is None:
                return json_err(f"未知的能源类型：{code}")
            if scope != WorkshopStandard.CATEGORY_WORKSHOP and code != EnergyType.ELECTRIC:
                return json_err("非车间整体口径只支持电（ELECTRIC）")
            if raw in (None, "", "null"):
                value = None
            else:
                try:
                    value = Decimal(str(raw))
                except (InvalidOperation, ValueError):
                    return json_err(f"{scope} / {et.type_name} 的标准单耗必须是数字或留空")
                if value < 0:
                    return json_err(f"{scope} / {et.type_name} 的标准单耗不能为负数")
                value = float(value)
            pending.append((et, scope, value))
    with transaction.atomic():
        for scope in deletes:
            WorkshopStandard.objects.filter(category=str(scope)).delete()
        for et, scope, value in pending:
            WorkshopStandard.objects.update_or_create(
                energy_type=et,
                category=scope,
                defaults={"value": value, "updated_by": updated_by},
            )
    return json_ok({"saved": len(pending), "items": _items()})


def _aux_meter_category(m: EnergyMeter) -> str | None:
    """单块辅机电表的分项归类：preform / ice / air；调配（blend）返回 None。

    现场口径（2026-12-23）：
      · preform  瓶胚（AUX-*PREFORM 节点）—— 只计用电量，不算单耗；
      · ice      冰水（空压冰水节点下 device_name 含「冰水」的电表）；
      · air      高低压（空压，device_name 含「高压 / 低压」的电表）；
      · None     调配（AUX-*BLEND）—— 不进任何分项。

    ⚠ 判定**节点优先、关键词其次**：组合表的 device_name 常带多个关键词
      （如 E-AUX-3-9「3号高压机+5/6号吹瓶冰水机+2台瓶胚低压机电表」，
      现场把它归类为「高压」）—— 若先按名称里的「瓶胚」匹配，会把空压冰水
      节点的组合表误归瓶胚组，瓶胚单耗（不该存在的数）凭空出现。
    """
    node = (m.line.line_code or "").upper() if m.line_id else ""
    text = f"{m.device_name or ''}{m.name or ''}{m.usage_type or ''}"
    if "PREFORM" in node:
        return "preform"
    if "BLEND" in node or "调配" in text:
        return None
    if "高压" in text or "低压" in text:
        return "air"
    # 未识别的辅机电表按「冰水」归类（现场冰水泵 / 主机 / 塔均如此命名），
    # 保证辅机整体恒等于空压冰水节点全部电量。
    return "ice"


def _aux_electric_groups() -> dict[str, list[EnergyMeter]]:
    """辅机电表按现场口径分组（v1.14.0，能源日报辅机分项用）。

    现场口径（2026-12-23）：
      · preform  瓶胚 —— 只计用电量，不算单耗（瓶胚产量未接入），
        但电量仍计入车间用电与辅机小计；
      · ice      冰水；air 高低压；aux_all = 冰水 + 高低压
        （= 空压冰水节点全部电表，不含瓶胚 / 调配）。
    调配不进任何分项：仍只体现在「辅机用电小计」与车间用电里。
    """
    groups: dict[str, list[EnergyMeter]] = {"preform": [], "ice": [], "air": []}
    qs = EnergyMeter.objects.filter(
        energy_type__type_code=EnergyType.ELECTRIC,
        enabled=True,
        line__node_type=ProductionLine.NODE_AUX,
    ).select_related("line")
    for m in qs:
        cat = _aux_meter_category(m)
        if cat is not None:
            groups[cat].append(m)
    return groups


def _standard_meter_category(m: EnergyMeter) -> str:
    """放宽版语义归类 —— 实现在 services.standards（告警扫描共用），此处委托。"""
    return STD.standard_meter_category(m)


def _aux_standard_category_for(codes: list[str]) -> tuple[str | None, bool]:
    """辅机标准口径判定 —— 实现在 services.standards，此处委托。"""
    return STD.aux_standard_category_for(codes)


def _kwh_by_day(
    meters: list[EnergyMeter], from_d: date_cls, to_d: date_cls
) -> dict[date_cls, Decimal]:
    """一组电表按生产日合计电量（宽容口径：只累加 SUMMABLE 行，缺表不否决整天）。

    与日报的线别小计同一口径（B-563：有值的行求和，偏小值好过整列空白）。
    一次查询取完整区间后按「该行归属的生产日」分桶，避免逐日逐组打 92 次聚合。
    ⚠ 分桶必须用 `day_of_hour`（按小时归属生产日），不能用 `hour_index(from_d, …)`
      —— 那只认 from_d 一个生产日，跨天区间里 to_d 当天（及其次日凌晨 0—5 点）
      的行全被当界外丢掉，表现为「日报今天之前的辅机分项有数、当天全是 --」
      （v1.14.0 部署实测修复）。
    """
    out: dict[date_cls, Decimal] = {}
    if not meters or from_d > to_d:
        return out
    rows = EnergyHourly.objects.filter(
        B.hour_q(B.day_start(from_d), B.day_end(to_d)),
        meter__in=[m.id for m in meters],
        quality__in=EnergyHourly.SUMMABLE,
        consumption__isnull=False,
    ).values_list("stat_date", "stat_hour", "consumption")
    for sd, sh, c in rows:
        day = B.day_of_hour(sd, sh)
        if day is None or not (from_d <= day <= to_d):
            continue
        out[day] = out.get(day, Decimal(0)) + Decimal(c)
    return out


def admin_report_daily(request: HttpRequest) -> JsonResponse:
    """能源日报（v1.13.5）—— 按生产日逐日出一张「全厂能源用量表」。

    每日一行，包含：
      · 各产线的用电量 / 产量（标箱）/ 电单耗（kWh/标箱）——
        线别电量含该线绑定瓶胚（吹瓶机）电表，即「线别 + 瓶胚小计」的单线部分；
      · 线别用电小计 / 线别产量小计（六线之和）；
      · 辅机分项（v1.14.0）：瓶胚用电（只计电量，不算单耗 —— 瓶胚产量未接入）、
        冰水 / 高低压用电与实际单耗（= 用量 ÷ 全厂产量，kWh/标箱）、
        辅机整体（冰水+高低压）用电与实际单耗；`auxStandards` 给出配置的
        标准单耗（车间/辅机标准配置页维护），界面以「实际 / 标准」对比展示；
      · 辅机用电小计（辅机 / 瓶胚 / 调配等辅助计量单元节点之和，含调配）；
      · 全厂总用电（= 线别小计 + 辅机小计，`_workshop_scope_lines` 口径）、
        全厂用水量（t）、全厂用汽量（t）、全厂产量（标箱）；
      · 全厂电单耗（kWh/标箱）、水单耗（kg/标箱 = t×1000÷标箱）、汽单耗（kg/标箱）。

    数据源 `S.period_rows`：已结算生产日读日汇总（含估算值），当日 / 未结算周期
    自动现算——与数据中心同口径。`from` / `to` 为生产日开始日期（YYYY-MM-DD），
    默认近 7 个生产日（含今天），单次最多 92 天。

    `granularity`（v1.14.0）：day（默认，逐生产日）/ month（逐自然月）/ year
    （逐年）——月 / 年行由对应的月 / 年汇总表现算，辅机分项与水利用率同口径
    聚合到对应周期，日报 / 周报 / 月报 / 年报共用一张表。
    """
    now = datetime.now()
    today = B.production_day(now)

    def _parse(raw: str | None, default) -> object:
        if not raw:
            return default
        try:
            return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    granularity = (request.GET.get("granularity") or "day").lower()
    if granularity not in ("day", "month", "year"):
        return json_err("granularity 必须是 day / month / year")
    from_d = _parse(request.GET.get("from"), today - timedelta(days=6))
    to_d = _parse(request.GET.get("to"), today)
    if from_d is None or to_d is None:
        return json_err("from / to 必须是 YYYY-MM-DD 格式的生产日开始日期")
    if from_d > to_d:
        return json_err("from 不能晚于 to")
    if (to_d - from_d).days > 92:
        return json_err("单次最多查询 92 天，请缩小范围")

    if granularity == "day":
        periods = [(d.isoformat(), d, d) for d in (from_d + timedelta(days=i) for i in range((to_d - from_d).days + 1))]
        dim = PeriodSummary.DIM_DAY
    elif granularity == "month":
        periods = []
        cursor = from_d.replace(day=1)
        while cursor <= to_d:
            periods.append((cursor.strftime("%Y-%m"), cursor, date_cls(cursor.year, cursor.month, calendar.monthrange(cursor.year, cursor.month)[1])))
            cursor = date_cls(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
        dim = PeriodSummary.DIM_MONTH
        if len(periods) > 60:
            return json_err("月报单次最多 60 个月，请缩小范围")
    else:
        periods = [(str(y), date_cls(y, 1, 1), date_cls(y, 12, 31)) for y in range(from_d.year, to_d.year + 1)]
        dim = PeriodSummary.DIM_YEAR
        if len(periods) > 12:
            return json_err("年报单次最多 12 年，请缩小范围")
    keys = [key for key, _s, _e in periods]

    lines = list(ProductionLine.lines_qs().order_by("sort", "line_code"))
    aux_nodes = list(
        ProductionLine.objects.filter(node_type=ProductionLine.NODE_AUX).order_by("sort", "line_code")
    )

    ws_rows = S.period_rows(dim, PeriodSummary.SCOPE_WORKSHOP, None, keys, now=now)
    line_rows = {
        ln.line_code: S.period_rows(dim, PeriodSummary.SCOPE_LINE, ln, keys, now=now)
        for ln in lines
    }
    aux_rows = {
        aux.line_code: S.period_rows(dim, PeriodSummary.SCOPE_LINE, aux, keys, now=now)
        for aux in aux_nodes
    }
    # 辅机分项（冰水 / 高低压 / 瓶胚）：节点级汇总行拆不出这些组，按小时表分组
    # 合计到「生产日」再聚合到查询周期（月 / 年 = 各生产日之和）
    aux_groups = _aux_electric_groups()
    aux_days = {name: _kwh_by_day(meters, from_d, to_d) for name, meters in aux_groups.items()}
    aux_standards = {
        "ice": STD.category_standard(WorkshopStandard.CATEGORY_ICE_WATER),
        "air": STD.category_standard(WorkshopStandard.CATEGORY_AIR),
        "auxAll": STD.category_standard(WorkshopStandard.CATEGORY_AUX_ALL),
    }

    def _aux_period_total(buckets: dict[date_cls, Decimal], p_start: date_cls, p_end: date_cls) -> Decimal | None:
        vals = [v for d, v in buckets.items() if p_start <= d <= p_end and v is not None]
        return sum(vals, Decimal(0)) if vals else None

    # 水利用率（v1.14.0）：成本水 × 0.65 ÷ 总用水量 × 100%（成本水每日一个数，
    # 月 / 年按期内求和；缺任一项该行如实 --）
    cost_rows = {
        r.stat_date: float(r.total_water_usage)
        for r in CostWaterDaily.objects.filter(stat_date__gte=from_d, stat_date__lte=to_d)
    }

    def _cost_water_in(p_start: date_cls, p_end: date_cls) -> float | None:
        vals = [v for d, v in cost_rows.items() if p_start <= d <= p_end]
        return sum(vals) if vals else None

    def _num(v) -> float | None:
        return float(v) if v is not None else None

    def _div(a, b) -> float | None:
        if a is None or b is None or float(b) <= 0:
            return None
        return round(float(a) / float(b), 3)

    days_out: list[dict] = []
    for key, p_start, p_end in periods:
        cells: dict[str, dict] = {}
        kwh_parts: list[Decimal] = []
        out_parts: list[Decimal] = []
        for ln in lines:
            r = line_rows[ln.line_code][key]
            cells[ln.line_code] = {
                "name": ln.line_name,
                "kwh": _num(r.kwh),
                "output": _num(r.output),
                "unitKwh": _div(r.kwh, r.output),
            }
            # 小计口径：有值的行求和（B-563 同款，偏小值好过整列空白），全空才 None
            if r.kwh is not None:
                kwh_parts.append(r.kwh)
            if r.output is not None:
                out_parts.append(r.output)
        aux_kwh_parts = [aux_rows[a.line_code][key].kwh for a in aux_nodes]
        aux_kwh_parts = [v for v in aux_kwh_parts if v is not None]
        ws = ws_rows[key]
        preform_kwh = _aux_period_total(aux_days["preform"], p_start, p_end)
        ice_kwh = _aux_period_total(aux_days["ice"], p_start, p_end)
        air_kwh = _aux_period_total(aux_days["air"], p_start, p_end)
        aux_all = None
        if ice_kwh is not None or air_kwh is not None:
            aux_all = float(ice_kwh or 0) + float(air_kwh or 0)
        water_t = _num(ws.water_t)
        cost_t = _cost_water_in(p_start, p_end)
        # 水单耗与水计量页同口径（v1.8.8）：(总用水 − 成本水) × 1000 ÷ 标箱；
        # 成本水缺失该行如实 None（不拿总用水量硬算 —— 现场反馈两处不匹配）
        net_water_t = (
            float(ws.water_t) - cost_t
            if ws.water_t is not None and cost_t is not None
            else None
        )
        days_out.append(
            {
                "day": key,
                "lines": cells,
                "lineKwhSubtotal": _num(sum(kwh_parts, Decimal(0))) if kwh_parts else None,
                "lineOutputSubtotal": _num(sum(out_parts, Decimal(0))) if out_parts else None,
                # ── 辅机分项（v1.14.0）：瓶胚只计电量；单耗 = 用量 ÷ 全厂产量 ──
                "aux": {
                    "preformKwh": _num(preform_kwh),
                    "iceKwh": ice_kwh,
                    "iceUnitKwh": _div(ice_kwh, _num(ws.output)),
                    "airKwh": air_kwh,
                    "airUnitKwh": _div(air_kwh, _num(ws.output)),
                    "auxAllKwh": _num(aux_all) if aux_all is not None else None,
                    "auxAllUnitKwh": _div(_num(aux_all) if aux_all is not None else None, _num(ws.output)),
                },
                "auxKwh": _num(sum(aux_kwh_parts, Decimal(0))) if aux_kwh_parts else None,
                "totalKwh": _num(ws.kwh),
                "waterT": water_t,
                "costWaterT": cost_t,
                # 水利用率 = 成本水 × 0.65 ÷ 总用水量 × 100%（与成本水页同公式）
                "waterUtilization": CW._utilization(cost_t, water_t),
                "steamT": _num(ws.steam_t),
                "totalOutput": _num(ws.output),
                "totalUnitKwh": _div(ws.kwh, ws.output),
                "waterUnitKg": (
                    round(net_water_t * 1000 / float(ws.output), 3)
                    if net_water_t is not None
                    and ws.output is not None
                    and float(ws.output) > 0
                    else None
                ),
                "steamUnitKg": (
                    round(float(ws.steam_t) * 1000 / float(ws.output), 3)
                    if ws.steam_t is not None and ws.output is not None and float(ws.output) > 0
                    else None
                ),
                "quality": ws.quality,
            }
        )

    return json_ok(
        {
            "from": from_d.isoformat(),
            "to": to_d.isoformat(),
            "granularity": granularity,
            "lines": [
                {
                    "code": ln.line_code,
                    "name": ln.line_name,
                    # 该线标准单耗（kWh/标箱，按当前产品容量匹配）—— HTML 报告各线节的标准虚线用
                    "standard": STD.standard_for_line(ln, EnergyType.ELECTRIC),
                }
                for ln in lines
            ],
            # 车间整体标准（全厂概览节的电单耗虚线）
            "workshopStandard": STD.workshop_standard(EnergyType.ELECTRIC),
            # 辅机分项的标准单耗（kWh/标箱，配置页维护；null = 未标定显示 --）
            "auxStandards": aux_standards,
            # 车间水 / 汽标准（kg/标箱）—— 报表 HTML 导出里水单耗 / 汽单耗的标准虚线
            "waterStandard": STD.workshop_standard(EnergyType.WATER),
            "steamStandard": STD.workshop_standard(EnergyType.STEAM),
            "days": days_out,
            "note": "生产日 06:00—次日 06:00；单耗口径：电 kWh/标箱、水 / 汽 kg/标箱；"
            "线别电量含该线瓶胚（吹瓶机）电表；辅机分项单耗 = 用量 ÷ 全厂产量，"
            "瓶胚只计电量不算单耗；水单耗 =（总用水 − 成本水）× 1000 ÷ 标箱（与水计量页同口径）；"
            "水利用率 = 成本水 × 0.65 ÷ 总用水量 × 100%；"
            "当日为实时数，06:30 结算后与日汇总一致。",
        }
    )


# ── 能源单价（独立于系统参数页）────────────────────────────────

_PRICE_SPECS = {
    "price.electric": ("电价", "元/kWh"),
    "price.water": ("工业水价", "元/t"),
    "price.steam": ("蒸汽单价", "元/t"),
}


def _price_items() -> list[dict]:
    existing = {p.key: p for p in SystemParam.objects.filter(key__in=_PRICE_SPECS)}
    items: list[dict] = []
    for key, (name, unit) in _PRICE_SPECS.items():
        p = existing.get(key)
        items.append(
            {
                "key": key,
                "name": p.name if p is not None else name,
                "value": p.value if p is not None else None,
                "unit": p.unit if p is not None else unit,
                "group": "能源价格",
                "updatedAt": p.updated_at if p is not None else None,
                "updatedBy": p.updated_by if p is not None else "",
            }
        )
    return items


@csrf_exempt
@require_http_methods(["GET", "PUT", "PATCH"])
def admin_energy_prices(request: HttpRequest) -> JsonResponse:
    """能源单价（电价 / 水价 / 汽价）—— 后台「能源配置管理 → 能源单价」。"""
    if request.method == "GET":
        return json_ok({"items": _price_items()})

    try:
        body = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    items = body.get("items")
    if not isinstance(items, list) or not items:
        return json_err("items 必须是非空数组")
    updated_by = str(body.get("updatedBy") or "admin")[:32]
    pending: list[tuple[str, Decimal | None]] = []
    for item in items:
        if not isinstance(item, dict):
            return json_err("items 的每一项必须是对象")
        key = str(item.get("key") or "")
        if key not in _PRICE_SPECS:
            return json_err(f"不是能源单价参数：{key}")
        raw = item.get("value")
        if raw in (None, "", "null"):
            value = None
        else:
            try:
                value = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                return json_err(f"{_PRICE_SPECS[key][0]}必须是数字或留空")
            if value < 0:
                return json_err(f"{_PRICE_SPECS[key][0]}不能为负数")
        pending.append((key, value))

    with transaction.atomic():
        for key, value in pending:
            name, unit = _PRICE_SPECS[key]
            SystemParam.objects.update_or_create(
                key=key,
                defaults={
                    "name": name,
                    "unit": unit,
                    "group": "能源价格",
                    "value": value,
                    "updated_by": updated_by,
                },
            )
    return json_ok({"saved": len(pending), "items": _price_items()})


@require_GET
def admin_readings(request: HttpRequest) -> JsonResponse:
    """★ 仪表读数查询 —— 按时间 / 网关 / 仪表查 `energy_raw` 的**原始累计读数**。

    参数：
      from / to    精确到小时（`YYYY-MM-DD HH`），缺省为今天
      gateway      网关 id 或编码
      meter        仪表 id 或编码
      line         产线编码（如 W103）
      energy       能源类型编码（ELECTRIC / WATER / STEAM）
      ok           1 只看成功 / 0 只看失败
      page/pageSize 分页（默认 50，上限 500）

    为什么单独开这个接口：`/api/energy/hourly` 给的是**差值后的用量**，
    而现场排查「这块表读到的原始数对不对、倍率有没有错」必须看累计读数本身
    与原始报文 —— 用量表里已经把这两样都加工掉了。
    """
    try:
        start_at, end_at = ranges.parse_hours(request)
    except ValueError as exc:
        return json_err(str(exc))

    qs = EnergyRaw.objects.filter(
        collect_time__gte=start_at, collect_time__lte=end_at
    ).select_related("meter", "line", "energy_type", "meter__gateway")

    gw = request.GET.get("gateway")
    if gw:
        qs = qs.filter(meter__gateway__id=int(gw)) if gw.isdigit() else qs.filter(meter__gateway__code=gw)
    meter = request.GET.get("meter")
    if meter:
        qs = qs.filter(meter__id=int(meter)) if meter.isdigit() else qs.filter(meter__code=meter)
    line = request.GET.get("line")
    if line:
        qs = qs.filter(line__line_code=line.upper())
    energy = request.GET.get("energy")
    if energy:
        qs = qs.filter(energy_type__type_code=energy.upper())
    ok = request.GET.get("ok")
    if ok in ("0", "1"):
        qs = qs.filter(ok=(ok == "1"))

    qs = qs.order_by("-collect_time", "meter__code")
    total = qs.count()
    page = max(1, int(request.GET.get("page", 1) or 1))
    size = max(1, min(int(request.GET.get("pageSize", 50) or 50), 500))
    rows = qs[(page - 1) * size : page * size]

    # 小时差值：一条边界读数 r 是上一个小时的**终点**（end_at），
    # 直接复用 EnergyHourly 的结算结果，不在这里用相邻原始读数现减 ——
    # 现减会把「补采 / 跨槽 / 峰值剔除」等口径重新实现一遍，迟早与小时表分叉。
    # 同页只查一次，按 (meter_id, end_at) 精确认领。
    page_times = {r.collect_time for r in rows if r.collect_time is not None}
    hourly_map = {
        (h.meter_id, h.end_at): h
        for h in EnergyHourly.objects.filter(
            meter_id__in={r.meter_id for r in rows}, end_at__in=page_times
        )
    } if page_times else {}

    def _hour_payload(r: EnergyRaw) -> dict:
        h = hourly_map.get((r.meter_id, r.collect_time))
        if h is not None:
            if h.quality == EnergyHourly.Q_OK:
                status = "ok"
            else:
                status = h.quality
            return {
                "hourUsage": h.consumption,
                "hourQuality": h.quality,
                "hourStatus": status,
                "hourStartAt": h.start_at.strftime("%Y-%m-%d %H:%M:%S") if h.start_at else "",
                "hourEndAt": h.end_at.strftime("%Y-%m-%d %H:%M:%S") if h.end_at else "",
                "hourNote": h.note,
            }
        # 没有匹配的 end_at：最新一条边界读数还没有“下一小时”可结算，
        # 或这是一条不在整点采样窗口内的手工读数。两者含义不同，不能都叫 pending。
        near = r.collect_time is not None and (
            r.collect_time.minute <= 20 or r.collect_time.minute >= 40
        )
        return {
            "hourUsage": None,
            "hourQuality": "",
            "hourStatus": "pending" if near else "not_boundary",
            "hourStartAt": "",
            "hourEndAt": "",
            "hourNote": (
                "该读数尚未成为任何已结算小时的终点"
                if near
                else "读数不在整点采样窗口内（±20 分钟），不参与小时差值"
            ),
        }

    items = [
        {
            "id": r.id,
            "collectTime": r.collect_time,
            "meter": r.meter.code,
            "meterName": r.meter.name,
            "meterId": r.meter_id,
            "gateway": r.meter.gateway.name,
            "gatewayId": r.meter.gateway_id,
            "line": r.line.line_code,
            "lineName": r.line.line_name,
            "energy": r.energy_type.type_code,
            "energyName": r.energy_type.type_name,
            # 读数可空：采集失败时是 NULL（不是 0）—— 0 会被差值当成真实读数（B-502）
            "reading": r.reading,
            "unit": r.meter.unit,
            "ok": r.ok,
            "raw": r.raw,
            "error": r.error,
            **_hour_payload(r),
        }
        for r in rows
    ]
    return json_ok({"list": items, "total": total, "page": page, "pageSize": size,
                    "from": start_at.strftime("%Y-%m-%d %H:%M"), "to": end_at.strftime("%Y-%m-%d %H:%M")})


@require_GET
def production(request: HttpRequest) -> JsonResponse:
    """产量接口。

    ⚠ 产量侧（灌装机计数器 / 装箱机 PLC / MES 班次报工）**尚未改造**，
      因此 `available = false`、`output` 一律为 **null**（v1.2.1 起统一为 null，
      0 会被读成「确实没产出」，与「还没接数据」是两回事）。

    与 v1.2.0 的差别：那时返回 501（接口不存在）。现在表结构已经建好
      （`production_hourly`），接口**如实返回 null** 并用 `available` 明确标注
      「这不是真实产量」，比直接 501 更好用 —— 前端不必为「产量未接入」写特殊分支，
      只要看 `available` 就知道该显示数值还是显示 `--`。
    """
    day = _query_date(request)
    start, end = B.day_start(day), B.day_end(day)
    rows = [
        r
        for r in ProductionHourly.objects.filter(B.hour_q(start, end))
        .select_related("line")
        .order_by("line__line_code", "stat_date", "stat_hour")
        if B.hour_index(day, r.stat_date, r.stat_hour) is not None
    ]
    real = [
        r
        for r in rows
        if r.source not in (ProductionHourly.SOURCE_DEMO, ProductionHourly.SOURCE_NONE)
    ]

    return json_ok(
        {
            "date": day.isoformat(),
            "dayStartHour": B.DAY_START_HOUR,
            "available": bool(real),
            "status": "pending" if not real else "ok",
            "reason": "产量侧取数方式尚未改造（灌装机计数器 / 装箱机 PLC / MES 班报工）",
            "total": int(sum((r.output or 0) for r in real)),
            "count": len(rows),
            "items": [
                {
                    "line": r.line.line_code,
                    "hour": B.hour_index(day, r.stat_date, r.stat_hour),
                    "clock": r.stat_hour,
                    "dayOffset": 1 if r.stat_hour < B.DAY_START_HOUR else 0,
                    "output": float(r.output) if r.output is not None else None,
                    "quality": r.quality,
                    "source": r.source,
                    "note": r.note,
                }
                for r in rows
            ],
            "pending": [
                "灌装机计数器 / 装箱机 PLC 取数方式确认",
                "MES 班次报工对接（含品项、班次、停机原因）",
                "产量与电量的时间口径对齐（整点对齐后方可算单位电耗）",
            ],
        }
    )


# ══════════════════════════════════════════════════════════════
#  后台配置接口
# ══════════════════════════════════════════════════════════════


@require_GET
def admin_overview(request: HttpRequest) -> JsonResponse:
    """后台首页看板。**与 /api/energy/overview 同源**（都读 period_summary + hourly_usage）。"""
    now = datetime.now()
    day = B.production_day(now)
    ws = build_overview(now)["workshop"]
    since = now - timedelta(hours=24)

    usage = _meter_today_usage()
    # v1.14.0：应报点位按「已结束小时」算（completed_hours）—— 当前小时要等
    # 下一个整点才采，把它算进分母会让「数据上报完整率」整天偏低一个点位。
    expect = (
        EnergyMeter.objects.filter(
            enabled=True, energy_type__type_code=EnergyType.ELECTRIC
        ).count()
        * B.completed_hours(day, now)
    )
    received = sum(a.get("hours", 0) for a in usage.values())
    online_ids = _online_gateway_ids(now)

    monthly12 = [
        {"label": p["label"], "output": p["output"], "kwh": p["kwh"] or 0, "unitKwh": p["unitKwh"]}
        for p in ws["monthly12"]
    ]

    return json_ok(
        {
            "kpi": {
                "todayOutput": ws["today"]["output"],
                "todayKwh": ws["today"]["kwh"] or 0,
                "unitKwh": ws["today"]["unitKwh"],
                "activeAlarms": len([a for a in ws["alerts"] if a["level"] == "err"]),
                # 与 /api/admin/gateways 列表页**同一套判定**（心跳超时阈值按采集节奏取）
                "onlineGateways": len(
                    [
                        g
                        for g in EnergyGateway.objects.filter(enabled=True)
                        if g.id in online_ids
                    ]
                ),
                "totalGateways": EnergyGateway.objects.filter(enabled=True).count(),
                "dataQualityRate": round(min(received / expect, 1) * 100, 2) if expect else 0,
            },
            "hourly": [
                {
                    "label": f"{w['clock']:02d}:00",
                    "clock": w["clock"],
                    "dayOffset": w["dayOffset"],
                    # 产量未接入时 output 为 null（不是 0），让后台看板与线显示 --
                    "output": w["output"],
                    "kwh": w["kwh"] or 0,
                    "unitKwh": w["unitKwh"],
                }
                for w in ws["hours"]
            ],
            "daily30": [
                {"label": p["label"], "output": p["output"], "kwh": p["kwh"] or 0, "unitKwh": p["unitKwh"]}
                for p in ws["daily30"]
            ],
            "monthly12": monthly12,
            "targetUnitKwh": ws["targetUnitKwh"],
            "lineUnitKwh": [
                {
                    "lineCode": ln["id"],
                    "lineName": ln["name"],
                    "unitKwh": ln["today"]["unitKwh"],
                    "standardUnitKwh": ln["standardUnitKwh"],
                    "output": ln["today"]["output"],
                }
                for ln in ws["lines"]
            ],
            # 最近 5 条未处理告警 —— 与上面的 activeAlarms 同源（都读 energy_alarm 表）。
            # 以前这里恒返回 []，而 KPI 却有数字，两处口径分叉本身就是个误导。
            "latestAlarms": [
                alarm_json(a)
                for a in EnergyAlarm.objects.filter(
                    status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED)
                )[:5]
            ],
            "dataSource": {
                "productionAvailable": ProductionHourly.objects.filter(
                    B.hour_q(B.day_start(day), B.day_end(day))
                )
                .exclude(source__in=(ProductionHourly.SOURCE_DEMO, ProductionHourly.SOURCE_NONE))
                .exists(),
                "collectRounds24h": EnergyCollectLog.objects.filter(started_at__gte=since).count(),
            },
        }
    )


# ── 告警 ────────────────────────────────────────────────────


def alarm_json(a: EnergyAlarm) -> dict:
    """告警行 —— 字段与 `docs/api-contract.md` §4.4 的 `AlarmRecord` 一一对应。

    ⚠ `level` / `status` 的取值不要自创：前端 `AlarmLevelTag.vue` 的颜色映射、
      告警两页的筛选下拉都是按契约那套枚举（critical/major/minor/info、
      active/acked/resolved）写死的，改一处就要连带改三处。
    """
    fmt = "%Y-%m-%d %H:%M:%S"
    return {
        "id": a.id,
        "code": a.code,
        "level": a.level,
        "category": a.category,
        "categoryLabel": a.get_category_display(),
        "source": a.source,
        "content": a.content,
        "value": a.value,
        "threshold": a.threshold,
        "status": a.status,
        "occurredAt": a.occurred_at.strftime(fmt) if a.occurred_at else "",
        "lastAt": a.last_at.strftime(fmt) if a.last_at else "",
        "repeat": a.repeat,
        "resolvedAt": a.resolved_at.strftime(fmt) if a.resolved_at else "",
        "ackedBy": a.acked_by,
        "ackedAt": a.acked_at.strftime(fmt) if a.acked_at else "",
    }


@require_GET
def admin_alarms(request: HttpRequest) -> JsonResponse:
    """告警列表。

    筛选：`level`（critical/major/minor/info）、`status`（active/acked/resolved）。
    **不传 status 时返回全部** —— 「历史告警」页要看已恢复的条目，
    而「实时告警」页显式传 active；默认只给 active 会让历史页永远空白。
    """
    qs = EnergyAlarm.objects.all()
    level = str(request.GET.get("level", "") or "").strip()
    status = str(request.GET.get("status", "") or "").strip()
    if level:
        qs = qs.filter(level=level)
    if status:
        qs = qs.filter(status=status)
    rows = [alarm_json(a) for a in qs[:2000]]
    return json_ok(_paged(request, rows))


@require_http_methods(["POST"])
def admin_alarm_ack(request: HttpRequest, pk: int) -> JsonResponse:
    """确认一条告警。确认后不再出现在「实时告警」，但同一问题复发会重新打开。

    ⚠ 契约里这条要求「必须写操作审计日志」，而操作日志表尚未建（后台那一页现在
      还是演示数据）。这里如实只落 acked_by / acked_at，**不假装写了审计日志** ——
      等审计表落地时在这一处补上，而不是留一句做不到的注释。
    """
    alarm = EnergyAlarm.objects.filter(pk=pk).first()
    if alarm is None:
        return json_err(f"告警不存在：id={pk}", 404)
    if alarm.status == EnergyAlarm.STATUS_RESOLVED:
        return json_err("该告警已自动恢复，无需确认", 400)

    body: dict = {}
    if request.body:
        try:
            body = json.loads(request.body.decode("utf-8")) or {}
        except (ValueError, UnicodeDecodeError):
            body = {}
    alarm.status = EnergyAlarm.STATUS_ACKED
    alarm.acked_by = str(body.get("by") or "").strip()[:32] or "未署名"
    alarm.acked_at = datetime.now()
    alarm.save(update_fields=["status", "acked_by", "acked_at"])
    return json_ok(alarm_json(alarm))


@require_GET
def admin_lines(request: HttpRequest) -> JsonResponse:
    # v1.7.5：`?nodeType=line` 只看真实产线（产线主数据页）；
    # 不传返回全部组织节点 —— 计量点的「所属产线」下拉仍需要车间 / 辅机节点（B-541）。
    qs = ProductionLine.objects.select_related("parent").order_by("sort", "line_code")
    node_type = str(request.GET.get("nodeType", "") or "").strip()
    if node_type:
        qs = qs.filter(node_type=node_type)
    rows = []
    # select_related("parent")：line_json 要读父节点名称，不预取会对每一行各查一次
    for ln in qs:
        cnt = ln.meters.filter(energy_type__type_code=EnergyType.ELECTRIC, enabled=True).count()
        rows.append(line_json(ln, meter_count=cnt))
    return json_ok(_paged(request, rows))


@require_GET
def admin_quality(request: HttpRequest) -> JsonResponse:
    """数据质量（按产线）：当前生产日的应报 / 实收 / 缺报。

    应报点数按**已结束**的小时算（`completed_hours`，v1.14.0 修正）：采集是
    「整点采上一小时」，10:00 时最多结算到 09:00 那一桶 —— 把正在进行、必然
    还没有数的当前小时算进「应报」，完整率会整天被压低一个点位。
    """
    now = datetime.now()
    day = B.production_day(now)
    expect = B.completed_hours(day, now)
    expect_buckets = [B.hour_bucket(day, i) for i in range(expect)]
    rows = []
    for ln in ProductionLine.active_lines_qs().order_by("sort", "line_code"):
        meters = [m for m in ln.meters.all() if m.energy_type.type_code == EnergyType.ELECTRIC and m.enabled]
        ok_rows = EnergyHourly.objects.filter(
            B.hour_q(B.day_start(day), B.day_end(day)),
            meter__in=meters,
            quality__in=EnergyHourly.SUMMABLE,
        )
        received = ok_rows.values("stat_date", "stat_hour").distinct().count()
        got = set(ok_rows.values_list("stat_date", "stat_hour"))
        missing = sorted(
            h for d, h in expect_buckets if (d, h) not in got
        )
        last = ok_rows.aggregate(last=Max("computed_at"))["last"]
        rows.append(
            {
                "lineCode": ln.line_code,
                "lineName": ln.line_name,
                "expectPoints": expect,
                "receivedPoints": received,
                "missingPoints": max(0, expect - received),
                "rate": round(received / expect * 100, 2) if expect else 0,
                "missingHours": "、".join(f"{h:02d}" for h in missing[:12]) or "—",
                "lastAt": last.strftime("%Y-%m-%d %H:%M:%S") if last else "",
            }
        )
    return json_ok(rows)


@require_GET
def admin_collect_logs(request: HttpRequest) -> JsonResponse:
    rows = [collect_log_json(r) for r in EnergyCollectLog.objects.select_related("gateway").order_by("-started_at")[:500]]
    return json_ok(_paged(request, rows))


# ── 计量绑定（v1.7.4）─────────────────────────────────────────


def binding_meter_json(m: EnergyMeter) -> dict:
    ws = m.workshop
    node = m.line
    return {
        "id": m.id,
        "code": m.code,
        "name": m.name,
        "energy": m.energy_type.frontend_code,
        "energyName": m.energy_type.type_name,
        "unit": m.unit,
        "workshopCode": ws.line_code if ws else "",
        "workshopName": ws.line_name if ws else "",
        "nodeCode": node.line_code if node else "",
        "nodeName": node.line_name if node else "",
        "nodeType": node.node_type if node else "",
        "usageType": m.usage_type,
        "deviceName": m.device_name or m.name,
        "enabled": m.enabled,
    }


def _binding_device_json(device: MeterBindingDevice, btype: MeterBindingType, workshop: MeterBindingWorkshop) -> dict:
    meters = [binding_meter_json(a.meter) for a in device.assignments.all()]
    return {
        "id": device.id,
        "name": device.name,
        "deviceName": device.name,
        "sort": device.sort,
        "typeId": btype.id,
        "typeName": btype.name,
        "workshopId": workshop.id,
        "workshopName": workshop.name,
        "energy": btype.energy_type.frontend_code,
        "energyName": btype.energy_type.type_name,
        "unit": btype.energy_type.unit,
        "meterCodes": [m["code"] for m in meters],
        "meterCount": len(meters),
        "meters": meters,
    }


def _binding_type_json(btype: MeterBindingType, workshop: MeterBindingWorkshop) -> dict:
    devices = [_binding_device_json(d, btype, workshop) for d in btype.devices.all()]
    meter_codes = {
        m["code"]
        for d in devices
        for m in d["meters"]
    }
    return {
        "id": btype.id,
        "name": btype.name,
        "usageType": btype.name,
        "energy": btype.energy_type.frontend_code,
        "energyName": btype.energy_type.type_name,
        "unit": btype.energy_type.unit,
        "sort": btype.sort,
        "devices": devices,
        "meterCount": len(meter_codes),
    }


def _binding_workshop_json(ws: MeterBindingWorkshop) -> dict:
    types = [_binding_type_json(t, ws) for t in ws.types.all()]
    meter_codes = {
        m
        for t in types
        for d in t["devices"]
        for m in d["meterCodes"]
    }
    return {
        "id": ws.id,
        "name": ws.name,
        "sort": ws.sort,
        "types": types,
        "typeCount": len(types),
        "meterCount": len(meter_codes),
    }


def _binding_options() -> dict:
    """绑定页右侧的计量点池 + 左侧新增时的名称建议。"""
    energies = [
        {"code": e.frontend_code, "name": e.type_name, "unit": e.unit}
        for e in EnergyType.objects.filter(enabled=True).order_by("sort", "id")
    ]
    meters = [
        binding_meter_json(m)
        for m in EnergyMeter.objects.select_related("line", "line__parent", "energy_type")
        .order_by("energy_type__sort", "line__sort", "code")
    ]
    return {
        "energies": energies,
        "meters": meters,
        "workshops": [
            {"code": ws.line_code, "name": ws.line_name}
            for ws in ProductionLine.workshops_qs().order_by("sort", "line_code")
        ],
        # 新建类型/设备时的建议词，全部来自现有计量点台账，不写死任何分类
        "usageTypes": sorted({m["usageType"] for m in meters if m["usageType"]}),
        "deviceNames": sorted({m["deviceName"] for m in meters if m["deviceName"]}),
    }


def _binding_assignment_queryset():
    return MeterBindingAssignment.objects.select_related(
        "meter__energy_type", "meter__line", "meter__line__parent"
    ).order_by("sort", "id")


def _binding_tree_queryset():
    return MeterBindingWorkshop.objects.prefetch_related(
        Prefetch(
            "types",
            queryset=MeterBindingType.objects.select_related("energy_type").order_by("sort", "id"),
        ),
        Prefetch(
            "types__devices",
            queryset=MeterBindingDevice.objects.prefetch_related(
                Prefetch("assignments", queryset=_binding_assignment_queryset())
            ).order_by("sort", "id"),
        ),
    ).order_by("sort", "id")


def _binding_device_queryset():
    return MeterBindingDevice.objects.select_related(
        "type__workshop", "type__energy_type"
    ).prefetch_related(
        Prefetch("assignments", queryset=_binding_assignment_queryset())
    )


def _binding_name(body: dict, label: str, fallback: str = "") -> tuple[str, str | None]:
    raw = body.get("name") if "name" in body else fallback
    name = str(raw or "").strip()
    if not name:
        return "", f"{label}不能为空"
    if len(name) > 64:
        return "", f"{label}不能超过 64 个字"
    return name, None


def _binding_sort(body: dict, default: int = 0) -> int:
    try:
        return max(0, min(9999, int(body.get("sort", default) or 0)))
    except (TypeError, ValueError):
        return default


def _binding_body(request: HttpRequest) -> dict | JsonResponse:
    try:
        return _body(request)
    except ValueError as exc:
        return json_err(str(exc))


def _binding_energy(body: dict) -> tuple[EnergyType | None, str | None]:
    try:
        return _resolve_energy_type(body.get("energy")), None
    except EnergyType.DoesNotExist:
        return None, "能源类型必须是 electric / water / steam 之一"


@require_GET
def admin_binding_tree(request: HttpRequest) -> JsonResponse:
    """绑定树（左侧车间/类型/设备 + 右侧计量点池）。

    三层节点都可以先建空壳再绑定表，因此树由三张独立表组成，不是扁平的
    「一条绑定必须至少有一块表」。查询计量页时，只要某能源有「设备 + 启用表」，
    就按这棵树出分类；没有绑定配置的能源仍用原始台账分类兜底。
    """
    return json_ok(
        {
            "workshops": [_binding_workshop_json(ws) for ws in _binding_tree_queryset()],
            "options": _binding_options(),
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
def admin_binding_workshops(request: HttpRequest) -> JsonResponse:
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    name, error = _binding_name(body, "车间名称")
    if error:
        return json_err(error)
    if MeterBindingWorkshop.objects.filter(name=name).exists():
        return json_err(f"车间已存在：{name}", status=409)
    ws = MeterBindingWorkshop.objects.create(name=name, sort=_binding_sort(body))
    return json_ok({"workshop": _binding_workshop_json(ws)})


@csrf_exempt
@require_http_methods(["PUT", "DELETE"])
def admin_binding_workshop_detail(request: HttpRequest, pk: int) -> JsonResponse:
    ws = MeterBindingWorkshop.objects.filter(pk=pk).first()
    if ws is None:
        return json_err(f"绑定车间不存在：{pk}", status=404, code="BINDING_WORKSHOP_NOT_FOUND")
    if request.method == "DELETE":
        ws.delete()
        return json_ok({"deleted": pk})
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    name, error = _binding_name(body, "车间名称", fallback=ws.name)
    if error:
        return json_err(error)
    if MeterBindingWorkshop.objects.filter(name=name).exclude(pk=ws.pk).exists():
        return json_err(f"车间已存在：{name}", status=409)
    ws.name = name
    ws.sort = _binding_sort(body, ws.sort)
    ws.save(update_fields=["name", "sort", "updated_at"])
    return json_ok({"workshop": _binding_workshop_json(ws)})


@csrf_exempt
@require_http_methods(["POST"])
def admin_binding_types(request: HttpRequest) -> JsonResponse:
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    workshop_id = body.get("workshopId") or body.get("workshop_id")
    ws = MeterBindingWorkshop.objects.filter(pk=workshop_id).first()
    if ws is None:
        return json_err("车间不存在，无法新增类型")
    energy, error = _binding_energy(body)
    if error:
        return json_err(error)
    assert energy is not None
    name, error = _binding_name(body, "类型名称")
    if error:
        return json_err(error)
    if MeterBindingType.objects.filter(
        workshop=ws, energy_type=energy, name=name
    ).exists():
        return json_err(f"该车间下已存在类型：{name}", status=409)
    btype = MeterBindingType.objects.create(
        workshop=ws, energy_type=energy, name=name, sort=_binding_sort(body)
    )
    return json_ok({"type": _binding_type_json(btype, ws)})


@csrf_exempt
@require_http_methods(["PUT", "DELETE"])
def admin_binding_type_detail(request: HttpRequest, pk: int) -> JsonResponse:
    btype = MeterBindingType.objects.select_related("workshop", "energy_type").filter(pk=pk).first()
    if btype is None:
        return json_err(f"绑定类型不存在：{pk}", status=404, code="BINDING_TYPE_NOT_FOUND")
    if request.method == "DELETE":
        btype.delete()
        return json_ok({"deleted": pk})
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    raw_energy = body.get("energy")
    if raw_energy not in (None, ""):
        energy, error = _binding_energy(body)
        if error:
            return json_err(error)
        if energy is not None and energy.id != btype.energy_type_id:
            return json_err("类型能源不可修改；如需更换请删除后重建")
    name, error = _binding_name(body, "类型名称", fallback=btype.name)
    if error:
        return json_err(error)
    if MeterBindingType.objects.filter(
        workshop=btype.workshop, energy_type_id=btype.energy_type_id, name=name
    ).exclude(pk=btype.pk).exists():
        return json_err(f"该车间下已存在类型：{name}", status=409)
    btype.name = name
    btype.sort = _binding_sort(body, btype.sort)
    btype.save(update_fields=["name", "sort", "updated_at"])
    return json_ok({"type": _binding_type_json(btype, btype.workshop)})


@csrf_exempt
@require_http_methods(["POST"])
def admin_binding_devices(request: HttpRequest) -> JsonResponse:
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    type_id = body.get("typeId") or body.get("type_id")
    btype = MeterBindingType.objects.select_related("workshop", "energy_type").filter(pk=type_id).first()
    if btype is None:
        return json_err("类型不存在，无法新增设备")
    name, error = _binding_name(body, "设备名称")
    if error:
        return json_err(error)
    if MeterBindingDevice.objects.filter(type=btype, name=name).exists():
        return json_err(f"该类型下已存在设备：{name}", status=409)
    device = MeterBindingDevice.objects.create(
        type=btype, name=name, sort=_binding_sort(body)
    )
    return json_ok({"device": _binding_device_json(device, btype, btype.workshop)})


@csrf_exempt
@require_http_methods(["PUT", "DELETE"])
def admin_binding_device_detail(request: HttpRequest, pk: int) -> JsonResponse:
    device = _binding_device_queryset().filter(pk=pk).first()
    if device is None:
        return json_err(f"绑定设备不存在：{pk}", status=404, code="BINDING_DEVICE_NOT_FOUND")
    if request.method == "DELETE":
        device.delete()
        return json_ok({"deleted": pk})
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    name, error = _binding_name(body, "设备名称", fallback=device.name)
    if error:
        return json_err(error)
    if MeterBindingDevice.objects.filter(type_id=device.type_id, name=name).exclude(pk=device.pk).exists():
        return json_err(f"该类型下已存在设备：{name}", status=409)
    device.name = name
    device.sort = _binding_sort(body, device.sort)
    device.save(update_fields=["name", "sort", "updated_at"])
    return json_ok({"device": _binding_device_json(device, device.type, device.type.workshop)})


@csrf_exempt
@require_http_methods(["PUT"])
def admin_binding_device_meters(request: HttpRequest, pk: int) -> JsonResponse:
    """替换选中设备绑定的计量点（右侧勾选保存）。

    允许空数组 = 解绑全部；允许同一块表出现在多个设备中（共享辅机表现场存在），
    计量页会按设备分别求和，并在绑定页提示「同时绑定于哪些设备」。
    """
    device = _binding_device_queryset().filter(pk=pk).first()
    if device is None:
        return json_err(f"绑定设备不存在：{pk}", status=404, code="BINDING_DEVICE_NOT_FOUND")
    body = _binding_body(request)
    if isinstance(body, JsonResponse):
        return body
    raw = body.get("meterCodes")
    if raw is None:
        raw = body.get("meter_codes")
    if not isinstance(raw, list):
        return json_err("meterCodes 必须是计量点编码数组")
    codes: list[str] = []
    for value in raw:
        code = str(value or "").strip()
        if code and code not in codes:
            codes.append(code)

    meters = list(
        EnergyMeter.objects.select_related("energy_type", "line", "line__parent")
        .filter(code__in=codes)
        .order_by("code")
    )
    found = {m.code for m in meters}
    missing = [c for c in codes if c not in found]
    if missing:
        return json_err("计量点不存在：" + "、".join(missing))
    wrong_energy = [
        m.code for m in meters if m.energy_type_id != device.type.energy_type_id
    ]
    if wrong_energy:
        return json_err(
            f"计量点能源类型与设备类型不一致：{'、'.join(wrong_energy)}"
        )

    with transaction.atomic():
        device.assignments.all().delete()
        MeterBindingAssignment.objects.bulk_create(
            [
                MeterBindingAssignment(device=device, meter=m, sort=idx)
                for idx, m in enumerate(meters)
            ]
        )
    device = _binding_device_queryset().get(pk=pk)
    return json_ok(
        {
            "device": _binding_device_json(device, device.type, device.type.workshop),
            "saved": len(meters),
        }
    )


# ── 网关读写 ──────────────────────────────────────────────────

GATEWAY_FIELDS = ("code", "name", "kind", "host", "port", "base_url", "timeout_ms", "interval_seconds", "enabled", "remark")
#: 前端字段名 → 模型字段名（前端统一 camelCase）
#:
#: ⚠ **漏登记一个别名不会报错，只会静默丢字段。**（v1.5.1 修的 B-535）
#:   前端 `GatewayView.vue` 提交的是 `ip`（因为它展示的那一列就叫「地址 IP」），
#:   而模型字段名是 `host`；`_apply()` 拿 `ip` 在 `GATEWAY_FIELDS` 里找不到，
#:   直接跳过 —— 于是新增网关时 **IP 写不进去、端口却正常**（端口前后端同名）。
#:   现场表现是「IP 那一格永远是空的」，换谁都以为是设备没填对，
#:   实际上是接口把值扔了。改字段名时务必同时改这里，`_assert_alias_covers_frontend()`
#:   会在应用启动时把这类漂移喊出来。
GATEWAY_ALIAS = {
    "ip": "host",
    "baseUrl": "base_url",
    "timeoutMs": "timeout_ms",
    "intervalSeconds": "interval_seconds",
}


def _apply(data: dict, allowed: tuple, alias: dict) -> dict:
    out = {}
    for k, v in data.items():
        field = alias.get(k, k)
        if field in allowed:
            out[field] = v
    return out


#: 前端契约里会往网关 / 计量点提交的全部字段名（camelCase 与同名混用）。
#: 与 `frontend/packages/shared/src/types.ts` 的 Gateway / MeterPoint 对齐。
#: ⚠ 前端加字段时这里也要加 —— 下面的 `assert_alias_covers_frontend()` 靠它兜底。
FRONTEND_GATEWAY_KEYS = (
    "code", "name", "kind", "ip", "port", "baseUrl", "timeoutMs", "intervalSeconds",
    "enabled", "remark",
)
FRONTEND_METER_KEYS = (
    "code", "name", "kind", "scope", "role", "lineCode", "gatewayId",
    "slave", "register", "registers", "funcCode", "dataType", "byteOrder", "wordOrder",
    "urlPath", "params",
    "valuePath", "timePath", "factor", "unit", "maxHourly", "enabled", "remark",
    "assetNo", "installDate",
)


def assert_alias_covers_frontend() -> list[str]:
    """自检：前端会提交的字段，是否都能落到某个模型字段上。

    ⚠ 为什么需要它：`_apply()` 对**认不出来的字段是静默跳过的**，不报错、不告警 ——
      前端写 `ip`、模型叫 `host`，漏登记别名就会把值整个扔进垃圾桶，
      而响应照样 201、端口因为前后端同名反而正常，现场只看到「IP 那格是空的」（B-535）。
      这类「字段名漂移」靠人眼 review 挡不住，因此在这里显式对一遍。

    返回认不出的字段名列表（空列表 = 契约完好）。应用启动时调用一次，把漂移喊进日志。
    """
    missing: list[str] = []
    # 网关：别名 + 同名 都能落到 GATEWAY_FIELDS 才算登记完整
    for key in FRONTEND_GATEWAY_KEYS:
        mapped = GATEWAY_ALIAS.get(key, key)
        if key != "kind" and mapped not in GATEWAY_FIELDS:
            missing.append(f"gateway.{key} → {mapped}")
    # 计量点：同上。scope/role 等由 _save_meter 直接读 data，不走 _apply，故豁免。
    DIRECT_READ = {"kind", "gatewayId", "lineCode"}
    for key in FRONTEND_METER_KEYS:
        if key in DIRECT_READ:
            continue
        mapped = METER_ALIAS.get(key, key)
        if mapped not in METER_FIELDS:
            missing.append(f"meter.{key} → {mapped}")
    return missing


@require_http_methods(["GET", "POST"])
@csrf_exempt
def admin_gateways(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        hb = _gateway_heartbeats()
        fails = _gateway_failures()
        counts = {
            row["gateway_id"]: row["n"]
            for row in EnergyMeter.objects.values("gateway_id").annotate(n=Count("id"))
        }
        rows = [
            gateway_json(
                g,
                point_count=counts.get(g.id, 0),
                last_heartbeat=hb.get(g.id),
                failure_at=fails.get(g.id),
            )
            for g in EnergyGateway.objects.order_by("code")
        ]
        return json_ok(rows)

    try:
        data = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    if not data.get("code") or not data.get("name"):
        return json_err("网关编号与名称为必填项")
    if EnergyGateway.objects.filter(code=data["code"]).exists():
        return json_err(f"网关编号已存在：{data['code']}", 409)

    fields = _apply(data, GATEWAY_FIELDS, GATEWAY_ALIAS)
    fields.setdefault("kind", EnergyGateway.KIND_MODBUS)
    fields["source"] = EnergyGateway.SOURCE_ADMIN
    gw = EnergyGateway.objects.create(**fields)
    return json_ok(gateway_json(gw), status=201)


@require_http_methods(["GET", "PUT", "DELETE"])
@csrf_exempt
def admin_gateway_detail(request: HttpRequest, pk: int) -> JsonResponse:
    gw = EnergyGateway.objects.filter(pk=pk).first()
    if gw is None:
        return json_err("网关不存在", 404)

    if request.method == "GET":
        return json_ok(gateway_json(gw, point_count=gw.meters.count()))

    if request.method == "DELETE":
        if gw.meters.exists():
            return json_err(f"该网关下还有 {gw.meters.count()} 个计量点，请先删除或改挂到其他网关", 409)
        gw.delete()
        return json_ok({"deleted": pk})

    try:
        data = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    for field, value in _apply(data, GATEWAY_FIELDS, GATEWAY_ALIAS).items():
        setattr(gw, field, value)
    gw.source = EnergyGateway.SOURCE_ADMIN  # 后台改过 → 归后台维护，seed_registry 不再覆盖
    gw.save()
    return json_ok(gateway_json(gw, point_count=gw.meters.count()))


@require_http_methods(["POST"])
@csrf_exempt
def admin_gateway_test(request: HttpRequest, pk: int) -> JsonResponse:
    """网关连接测试：对旗下每个计量点试读一次，返回真实读数与错误。

    ★ v1.5.2（B-542）：测试结果要**留证据**，否则状态栏纹丝不动。
      旧实现纯只读，网关状态完全由心跳推导 —— 现场点完「测试连接」看到失败，
      列表里的状态却还是「在线」（要等旧心跳过期，最长约 91 分钟），
      与眼前看到的结果正好相反。现在成功写 `last_ok_at`、失败写 `last_fail_at`，
      在线判定按**最新证据优先**（见 `gateway_is_online`）。

    ⚠ 与 `admin_meter_test`（点位试采）的分工不变：那个写的是**点位** `last_*`，
      本接口写的是**网关** `last_*`；两者都会并进心跳/失败证据。
    """
    gw = EnergyGateway.objects.filter(pk=pk).first()
    if gw is None:
        return json_err("网关不存在", 404)
    ms = [m for m in gw.meters.filter(enabled=True) if m.enabled]
    if not ms:
        # 没有点位 = 无从判断，**不写任何证据**（写了会把「没得测」说成「不通」）
        return json_ok(
            {"gateway": gw.code, "reachable": False, "detail": "该网关下没有启用中的计量点", "items": []}
        )

    def record(reachable: bool) -> None:
        now = datetime.now()
        gw.last_ok_at = now if reachable else gw.last_ok_at
        gw.last_fail_at = None if reachable else now
        gw.save(update_fields=["last_ok_at", "last_fail_at", "updated_at"])

    try:
        result = _try_read(gw, ms)
    except Exception as exc:  # noqa: BLE001
        logger.exception("网关测试失败：%s", gw.code)
        record(False)
        return json_ok(
            {
                "gateway": gw.code,
                "reachable": False,
                "detail": f"{type(exc).__name__}: {exc}",
                "items": [],
            }
        )

    ok = sum(1 for r in result["items"] if r["ok"])
    reachable = ok > 0
    # ⚠ 一个点位都没读通才算「不可达」；只通了部分点位仍算可达（设备是活的），
    #   单个点位参数写错属于点位问题，不该把整台网关判离线。
    record(reachable)
    return json_ok(
        {
            "gateway": gw.code,
            "endpoint": gw.endpoint,
            "reachable": reachable,
            "detail": f"{ok}/{len(result['items'])} 个点位读取成功，耗时 {result['durationMs']}ms",
            **result,
        }
    )


# ── 计量点读写 ────────────────────────────────────────────────

METER_FIELDS = (
    # ⚠ 不含 "kind"：能源类型已改成外键，由 _save_meter 单独解析前端短码
    "code", "name", "scope", "role", "slave", "register", "registers", "func_code",
    "word_order", "url_path", "params", "value_path", "time_path", "scale", "unit",
    "max_hourly", "enabled", "remark", "asset_no", "install_date",
    # v1.5.3 数据类型（水表是 double，不能再按 32 位整数拼）
    "data_type", "byte_order",
)
METER_ALIAS = {
    # ⚠ 前端契约里叫 factor（那一列的表头就是「倍率」），模型字段叫 scale。
    #   漏了这一行，新增 / 编辑点位时**倍率会被静默改成默认值 1**（与 B-535 同源）。
    #   这个比 IP 更隐蔽：界面照常保存成功，只是电表读数从此差一个量级。
    "factor": "scale",
    "funcCode": "func_code",
    # v1.5.3：数据类型与字节序。**漏登记就会静默被丢弃**，
    # 于是现场选了 float64 保存后仍是 uint32，水表继续给出一个荒谬的大整数（B-535 同族）。
    "dataType": "data_type",
    "byteOrder": "byte_order",
    "wordOrder": "word_order",
    "urlPath": "url_path",
    "valuePath": "value_path",
    "timePath": "time_path",
    "maxHourly": "max_hourly",
    "assetNo": "asset_no",
    "installDate": "install_date",
    "lineCode": "line",
    "gatewayId": "gateway",
}


@require_http_methods(["GET", "POST"])
@csrf_exempt
def admin_meters(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        usage = _meter_today_usage()
        rows = []
        for m in EnergyMeter.objects.select_related("line", "gateway").order_by("energy_type__sort", "code"):
            agg = usage.get(m.id) or {}
            rows.append(meter_json(m, today_usage=agg.get("total"), today_hours=agg.get("hours", 0)))
        if request.GET.get("kind"):
            rows = [r for r in rows if r["kind"] == request.GET["kind"]]
        if request.GET.get("category"):
            rows = [r for r in rows if r["category"] == request.GET["category"]]
        if request.GET.get("gateway"):
            rows = [r for r in rows if r["gatewayCode"] == request.GET["gateway"]]
        return json_ok(_paged(request, rows))

    try:
        data = _body(request)
    except ValueError as exc:
        return json_err(str(exc))
    if not data.get("code") or not data.get("name"):
        return json_err("点位编号与名称为必填项")
    if not data.get("gatewayId"):
        return json_err("必须选择所属网关")
    if EnergyMeter.objects.filter(code=data["code"]).exists():
        return json_err(f"点位编号已存在：{data['code']}", 409)

    try:
        m = _save_meter(None, data)
    except ValueError as exc:
        return json_err(str(exc))
    return json_ok(meter_json(m), status=201)


@require_http_methods(["GET", "PUT", "DELETE"])
@csrf_exempt
def admin_meter_detail(request: HttpRequest, pk: int) -> JsonResponse:
    m = EnergyMeter.objects.filter(pk=pk).first()
    if m is None:
        return json_err("计量点不存在", 404)

    if request.method == "GET":
        usage = _meter_today_usage().get(m.id) or {}
        return json_ok(meter_json(m, today_usage=usage.get("total"), today_hours=usage.get("hours", 0)))

    if request.method == "DELETE":
        m.delete()
        return json_ok({"deleted": pk})

    try:
        data = _body(request)
        m = _save_meter(m, data)
    except ValueError as exc:
        return json_err(str(exc))
    return json_ok(meter_json(m))


def _save_meter(m: EnergyMeter | None, data: dict) -> EnergyMeter:
    """新增或更新计量点。字段校验集中在这里，供 POST 与 PUT 共用。"""
    is_new = m is None
    if is_new:
        m = EnergyMeter(code=str(data["code"]).strip(), name=str(data["name"]).strip(), gateway_id=int(data["gatewayId"]))

    if "code" in data:
        m.code = str(data["code"]).strip()
    if "name" in data:
        m.name = str(data["name"]).strip()

    # 能源类型（前端短码 → energy_type 外键）
    if data.get("kind"):
        m.energy_type = _resolve_energy_type(data["kind"])
    elif is_new:
        m.energy_type = _resolve_energy_type(EnergyType.ELECTRIC)

    for field, value in _apply(data, METER_FIELDS, METER_ALIAS).items():
        if field in ("gateway", "line"):
            continue
        setattr(m, field, value)

    if "gatewayId" in data or "gateway" in data:
        gw_id = data.get("gatewayId", data.get("gateway"))
        gw = EnergyGateway.objects.filter(pk=gw_id).first()
        if gw is None:
            raise ValueError(f"网关不存在：{gw_id}")
        m.gateway = gw

    # 产线引用
    if "lineCode" in data:
        code = data["lineCode"]
        if code in ("", "—", None):
            m.line = _workshop_line()
        else:
            ln = ProductionLine.objects.filter(line_code=str(code).upper()).first()
            if ln is None:
                raise ValueError(f"产线不存在：{code}")
            m.line = ln

    # 车间总表挂车间哨兵行（不是留空 —— 汇总表的唯一键需要它）
    if m.scope == EnergyMeter.SCOPE_WORKSHOP:
        m.line = _workshop_line()

    # 校准数值字段：前端可能传字符串
    for f in ("slave", "register", "registers", "func_code"):
        if hasattr(m, f):
            v = getattr(m, f)
            if isinstance(v, str):
                setattr(m, f, int(v) if v.strip() else None)

    # ★ 数据类型（v1.5.3）：改名字/换表的现场入口。校验放在写库前，
    #   因为认不出的类型会让 modbus 采集侧 decode_registers 抛错 ——
    #   点位能存进去却永远读不到数，不如在这里直接 400 说清。
    if not m.data_type:
        m.data_type = EnergyMeter.DATA_TYPE_DEFAULT
    if m.data_type not in dict(EnergyMeter.DATA_TYPE_CHOICES):
        raise ValueError(
            f"数据类型不支持：{m.data_type!r}，可选 "
            + " / ".join(t for t, _ in EnergyMeter.DATA_TYPE_CHOICES)
        )
    if m.byte_order not in dict(EnergyMeter.BYTE_ORDER_CHOICES):
        raise ValueError(
            f"字节序不支持：{m.byte_order!r}，可选 "
            + " / ".join(t for t, _ in EnergyMeter.BYTE_ORDER_CHOICES)
        )
    # registers 是**推导列**：由数据类型决定，不接受手填（手填会与读取长度冲突，
    # 而冲突的后果是「读少了寄存器」——不报错、只给出一个荒谬的读数）。
    m.sync_registers()

    if isinstance(m.scale, str):
        m.scale = _dec(m.scale, Decimal("1"))
    if isinstance(m.max_hourly, str):
        m.max_hourly = _dec(m.max_hourly)

    # 可空日期：表单里没填时给的是空串，而 Django 的 DateField
    # 「什么都接受就是不接受 ""」—— 空串会直接抛 ValidationError（HTTP 500）。
    # 前端新增点位时 `installDate` 默认就是 ""，所以**任何**点位都会撞上，
    # 与 scope/role 无关；现场只看到「加车间总表/辅机报 500」。
    # 空串的语义是「没填」→ 归一为 None（可空字段），而不是一个非法日期。
    if m.install_date is not None and not isinstance(m.install_date, date_cls):
        raw = str(m.install_date).strip()
        m.install_date = parse_date(raw) if raw else None
        if raw and m.install_date is None:
            raise ValueError(f"安装日期格式不对：{raw!r}，应为 YYYY-MM-DD")

    # 采集方式与必填项校验：串口类必须有从站号与寄存器，否则采不了
    if m.gateway.kind == EnergyGateway.KIND_MODBUS:
        if m.slave is None:
            raise ValueError("串口服务器类型的点位必须填从站号")
        if m.register is None:
            raise ValueError("串口服务器类型的点位必须填寄存器起始地址")
    if m.gateway.kind == EnergyGateway.KIND_HTTP and not m.url_path:
        raise ValueError("HTTP API 类型的点位必须填接口路径")

    m.source = EnergyMeter.SOURCE_ADMIN  # 后台改过 → 归后台维护

    # 单位没给时按能源类型推（水=m³ / 汽=t）—— 与 registry._unit_for 同一条规则。
    # ⚠ 判断依据是「**调用方有没有传 unit**」，不能看 `m.unit` 是否为空：
    #   `EnergyMeter.unit` 的 default 是 "kWh"，模型实例一建出来 `m.unit` 就
    #   已经是 "kWh"，`if not m.unit` 永远不成立 —— 水表照样被登记成 kWh。
    #   单位不参与计算，采集/聚合/汇总全都不报错，只有界面把 m³ 标成 kWh
    #   （B-535 同族：静默的默认值比报错更难查）。
    if not str(data.get("unit") or "").strip():
        m.unit = EnergyType.DEFAULT_UNIT.get(m.energy_type.type_code, "kWh")

    try:
        m.save()
    except DjangoValidationError as exc:
        # 模型层校验失败（非法日期 / 超长 / 越界）不能变成 500：
        # 前端把它当网络故障，现场拿不到「到底哪一格填错了」。
        messages = "；".join(f"{k}: {v}" for k, v in _flatten_validation(exc).items())
        raise ValueError(f"字段校验未通过 —— {messages}") from exc
    return m


@require_http_methods(["POST"])
@csrf_exempt
def admin_meter_test(request: HttpRequest, pk: int) -> JsonResponse:
    """试采一次，返回**真实读数**与原始报文。

    现场调参主力：改完从站号 / 寄存器 / 倍率，不用等下一轮采集，点一下就知道对不对。
    """
    m = EnergyMeter.objects.select_related("gateway").filter(pk=pk).first()
    if m is None:
        return json_err("计量点不存在", 404)
    if not m.enabled:
        return json_err("该点位已停用，请先启用再试采", 409)
    try:
        result = _try_read(m.gateway, [m])
    except Exception as exc:  # noqa: BLE001
        logger.exception("试采失败：%s", m.code)
        return json_ok({"ok": False, "detail": f"{type(exc).__name__}: {exc}"})

    item = result["items"][0]
    if item["ok"] and item["value"] is not None:
        # 顺手更新最近读数，让列表页立刻能看到结果（真实采集仍由 collect 负责落 EnergyRaw）
        m.last_value = Decimal(str(item["value"]))
        m.last_at = datetime.now()
        m.last_ok = True
        m.last_error = ""
        m.save(update_fields=["last_value", "last_at", "last_ok", "last_error", "updated_at"])
    else:
        m.last_at = datetime.now()
        m.last_ok = False
        m.last_error = (item.get("error") or "未知错误")[:200]
        m.save(update_fields=["last_at", "last_ok", "last_error", "updated_at"])

    unit = m.unit
    if item["ok"]:
        detail = f"读取成功：{item['value']} {unit}（原始报文 {item['raw']}）"
    else:
        detail = f"读取失败：{item['error']}"
    return json_ok({**item, "durationMs": result["durationMs"], "unit": unit, "detail": detail})


@require_http_methods(["POST"])
@csrf_exempt
def admin_meter_current(request: HttpRequest, pk: int) -> JsonResponse:
    """★ 读取某个计量点的**当前值**（v1.4.4 新增）。

    与「试采」(`/test`) 的区别**只有一条，但很关键**：

    | | `/test` 试采 | `/current` 读取当前值 |
    | :--- | :--- | :--- |
    | 落库 | ✍ 会写 `last_value / last_at / last_ok / last_error` | ❌ **一处都不写** |
    | 停用的点位 | 拒绝（409） | 允许（手动排障更需要读停用表） |
    | 用途 | 调参后确认配置对不对 | 只想看一眼现在的数，不留痕 |

    为什么要有「不落库」这一档：`last_value / last_at / last_ok` 是采集链路的健康信号，
    「仪表读数查询」页的排障完全依赖它。如果随手点一下就把 `last_ok` 刷成 `True`、
    `last_at` 刷成此刻，**断讯表会被人工操作「治好」**，之后谁也说不清是链路恢复了
    还是有人点过按钮。所以这个接口设计成纯读：不出现在 `energy_raw`、不碰 `energy_meter`、
    不写任何日志表，返回体里带 `persisted=false` 明示这一点。

    超时与重试（与采集同一套实现 `_try_read` → `BaseCollector.read_one_with_retry`）：
      · `timeoutMs`  单次读写超时，默认取网关配置（`energy_gateway.timeout_ms`），再退回 1500
      · `retryTimes` 失败后的额外重试次数，默认取 `collect.retry_times`
      · 两个都可以在请求体里覆盖（现场排障要试「是偶发还是必现」），但有上下限裁剪，
        避免一个请求把 Web 工作进程占住：单次超时 200—10000ms、重试 0—5 次。
    超时预算 = `timeoutMs × (1 + retryTimes)`，最坏 10s × 6 = 60s，与采集侧的口径一致。
    """
    m = EnergyMeter.objects.select_related("gateway", "energy_type", "line").filter(pk=pk).first()
    if m is None:
        return json_err("计量点不存在", 404)

    try:
        body = _body(request)
    except ValueError as exc:
        return json_err(str(exc))

    def _clamp(raw, default: int, lo: int, hi: int) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        return max(lo, min(value, hi))

    default_timeout = int(m.gateway.timeout_ms or conf.get("collect.timeout_ms", 1500) or 1500)
    default_retry = int(conf.get("collect.retry_times", 1) or 0)
    timeout_ms = _clamp(body.get("timeoutMs"), default_timeout, 200, 10000)
    retry_times = _clamp(body.get("retryTimes"), default_retry, 0, 5)

    try:
        result = _try_read(m.gateway, [m], timeout_ms=timeout_ms, retry_times=retry_times)
    except Exception as exc:  # noqa: BLE001 —— 排障接口不能把 500 抛给前端
        logger.exception("读取当前值失败：%s", m.code)
        return json_ok(
            {
                "meterId": m.id,
                "meter": m.code,
                "name": m.name,
                "ok": False,
                "value": None,
                "raw": "",
                "error": f"{type(exc).__name__}: {exc}",
                "unit": m.unit,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "durationMs": 0,
                "attempts": 0,
                "timeoutMs": timeout_ms,
                "retryTimes": retry_times,
                "persisted": False,
            }
        )

    item = result["items"][0]
    return json_ok(
        {
            # ── 这个点位是谁、怎么读到的 ──
            "meterId": m.id,
            "meter": m.code,
            "name": m.name,
            "category": m.energy_type.type_name,
            "lineCode": m.line.line_code if m.line else "—",
            "gatewayCode": m.gateway.code,
            "gatewayName": m.gateway.name,
            "protocol": PROTOCOL.get(m.gateway.kind, m.gateway.kind),
            "address": meter_address(m),
            "unit": m.unit,
            "factor": float(m.scale),
            "enabled": m.enabled,
            # ── 这一次读到的结果 ──
            "ok": item["ok"],
            "value": item["value"],
            "raw": item["raw"],
            "error": item["error"],
            "extra": item.get("extra") or {},
            "attempts": item.get("attempts", 0),
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "durationMs": result["durationMs"],
            # ── 超时与重试参数（让界面能如实写出「按什么条件读的」）──
            "timeoutMs": timeout_ms,
            "retryTimes": retry_times,
            # ── 明确声明：本次读取不留痕 ──
            "persisted": False,
            "note": "本次读取只发往现场设备一次，不写数据库、不写任何日志，也不更新点位的最近读数",
        }
    )


def _try_read(
    gateway: EnergyGateway,
    meters: list[EnergyMeter],
    *,
    timeout_ms: int | None = None,
    retry_times: int | None = None,
    retry_backoff: float | None = None,
) -> dict:
    """共用的试读实现：一次连接读多个点位，返回逐点结果。**只读，不落库。**

    超时与重试：
      · `timeout_ms`    单次读写超时；空则用网关自己配的，再空则 1500ms
      · `retry_times`   失败后的**额外**尝试次数（总尝试 = retry_times + 1，
                        由 `BaseCollector._read_with_retry` 统一执行）
      · `retry_backoff` 两次尝试之间的等待秒数

    三者留空时保持历史行为（1500ms / 1 次 / 0.2s），所以既有的「测试连接」「试采」
    调用点不受影响；后台「读取当前值」可以按需覆盖。
    超时预算 = timeout_ms ×（1 + retry_times），调用方给的值要在**单次 HTTP 请求**
    能承受的范围内（见 admin_meter_current 的上下限裁剪）。
    """
    import time

    t0 = time.monotonic()
    collector = build_collector(
        gateway,
        timeout_ms=timeout_ms or gateway.timeout_ms or 1500,
        retry_times=1 if retry_times is None else retry_times,
        retry_backoff=0.2 if retry_backoff is None else retry_backoff,
    )
    items: list[dict] = []
    try:
        err = collector.prepare()
        if err:
            return {
                "durationMs": int((time.monotonic() - t0) * 1000),
                "items": [
                    {
                        "meter": m.code,
                        "name": m.name,
                        "ok": False,
                        "value": None,
                        "raw": "",
                        "error": err,
                    }
                    for m in meters
                ],
            }
        for m in meters:
            # ⚠ 走 read_one_with_retry：直调 read_one 会绕开重试（v1.4.4 前就是这么写的）
            res = collector.read_one_with_retry(m)
            items.append(
                {
                    "meter": m.code,
                    "name": m.name,
                    "ok": bool(res.ok),
                    "value": float(res.value) if res.value is not None else None,
                    "raw": res.raw,
                    "error": res.error,
                    "attempts": res.attempts,
                    "extra": res.extra or {},
                }
            )
    finally:
        collector.close()
    return {"durationMs": int((time.monotonic() - t0) * 1000), "items": items}


# ── 视频监控配置（v1.7.5）─────────────────────────────────────


def _video_channel_json(ch: VideoChannel, *, include_rtsp: bool) -> dict:
    data = {
        "lineCode": ch.line_code,
        "lineName": ch.line_name,
        "channel": ch.channel,
        "stream": ch.stream,
        "resolution": ch.resolution,
        "fps": ch.fps,
        "codec": ch.codec,
        "enabled": ch.enabled,
    }
    if include_rtsp:
        # RTSP 地址可能带摄像头账号密码，只给后台配置页；大屏不需要也不该拿到
        data["rtsp"] = ch.rtsp
    return data


def _video_config_json(cfg: VideoGatewayConfig, *, include_rtsp: bool) -> dict:
    return {
        "enabled": cfg.enabled and bool(cfg.host),
        "gateway": {
            "host": cfg.host,
            "apiPort": cfg.api_port,
            "webrtcPort": cfg.webrtc_port,
            "base": cfg.base,
        },
        "channels": [
            _video_channel_json(ch, include_rtsp=include_rtsp)
            for ch in VideoChannel.objects.all()
        ],
    }


def _video_port(raw, *, label: str, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{label}必须在 1—65535 之间")
    return port


@csrf_exempt
@require_http_methods(["GET", "PUT"])
def admin_video_config(request: HttpRequest) -> JsonResponse:
    """视频监控配置（后台「视频监控」页）。

    GET  返回网关 IP / 端口与全部通道（含 RTSP 源）；
    PUT  保存同样结构，管理员无需改前端源码即可换网关或摄像头。
    """
    cfg = VideoGatewayConfig.get_solo()

    if request.method == "GET":
        return json_ok(_video_config_json(cfg, include_rtsp=True))

    try:
        data = _body(request)
        gateway = data.get("gateway") or {}
        if not isinstance(gateway, dict):
            raise ValueError("gateway 必须是 JSON 对象")
        channels = data.get("channels") or []
        if not isinstance(channels, list):
            raise ValueError("channels 必须是数组")

        with transaction.atomic():
            cfg.host = str(gateway.get("host") or "").strip()
            if len(cfg.host) > 120:
                raise ValueError("网关地址过长（最多 120 个字符）")
            cfg.api_port = _video_port(gateway.get("apiPort"), label="网关端口", default=1984)
            cfg.webrtc_port = _video_port(gateway.get("webrtcPort"), label="WebRTC 端口", default=8555)
            cfg.enabled = bool(gateway.get("enabled", True))
            cfg.updated_by = str(data.get("updatedBy") or "admin")[:32]
            cfg.save()

            for idx, raw in enumerate(channels):
                if not isinstance(raw, dict):
                    raise ValueError(f"第 {idx + 1} 个通道格式不正确")
                line_code = str(raw.get("lineCode") or "").strip().upper()
                if not line_code:
                    raise ValueError(f"第 {idx + 1} 个通道缺少 lineCode")
                rtsp = str(raw.get("rtsp") or "").strip()
                if rtsp and not rtsp.lower().startswith("rtsp://"):
                    raise ValueError(f"{line_code} 的 RTSP 地址必须以 rtsp:// 开头")
                if len(rtsp) > 255:
                    raise ValueError(f"{line_code} 的 RTSP 地址过长（最多 255 个字符）")
                fps_raw = raw.get("fps")
                try:
                    fps = int(fps_raw) if fps_raw not in (None, "") else None
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{line_code} 的帧率必须是整数") from exc
                VideoChannel.objects.update_or_create(
                    line_code=line_code,
                    defaults={
                        "line_name": str(raw.get("lineName") or "")[:32],
                        "channel": str(raw.get("channel") or "")[:16],
                        "stream": str(raw.get("stream") or "")[:64],
                        "rtsp": rtsp,
                        "resolution": str(raw.get("resolution") or "")[:32],
                        "fps": fps,
                        "codec": str(raw.get("codec") or "")[:16],
                        "enabled": bool(raw.get("enabled", False)),
                        "sort": idx,
                    },
                )
    except ValueError as exc:
        return json_err(str(exc))

    return json_ok(_video_config_json(VideoGatewayConfig.get_solo(), include_rtsp=True))


@require_GET
def energy_video_config(request: HttpRequest) -> JsonResponse:
    """大屏启动时读取的视频配置（不含 RTSP 账号信息）。"""
    return json_ok(_video_config_json(VideoGatewayConfig.get_solo(), include_rtsp=False))

@require_GET
def admin_export_dashboard(request: HttpRequest) -> HttpResponse:
    """数据中心 CSV 导出（v1.10.0）—— 与 /api/energy/dashboard 同参数、同口径。

    财务对账用：每个期间一行，含电 / 水 / 汽的期间用量与累计、产量、
    变动费用与单箱费用；空值输出空字符串（绝不补 0，与图表口径一致）。
    放在 /api/admin/ 前缀下是为了吃到中间件的登录鉴权（viewer 也允许读）。
    UTF-8 带 BOM 输出，Excel 直接双击打开不乱码。
    """
    now = datetime.now()
    try:
        start_at, end_at = ranges.parse_hours(
            request, default_start=B.day_start(B.production_day(now))
        )
    except ValueError as exc:
        return json_err(str(exc))
    granularity = request.GET.get("granularity", "day")
    if granularity not in ("hour", "day", "month", "year"):
        return json_err(f"granularity 取值必须是 hour / day / month / year，收到 {granularity}")
    line_code = request.GET.get("line")

    data = ranges.dashboard_range(
        start_at, end_at,
        granularity=granularity, line_code=line_code.upper() if line_code else None, now=now,
    )
    energies = data["energies"]
    cost = data["cost"]
    out_unit = data.get("productionUnit") or "标箱"

    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "期间", "电量(kWh)", "累计电量(kWh)",
        "用水(t)", "累计用水(t)", "用汽(t)", "累计用汽(t)",
        f"产量({out_unit})", "变动费用(元)", "单箱变动费用(元/箱)",
    ])
    for idx, label in enumerate(data["labels"]):
        def cell(seq: list | None) -> str:
            if not seq or idx >= len(seq) or seq[idx] is None:
                return ""
            return seq[idx]
        writer.writerow([
            label,
            cell(energies.get("electric", {}).get("values")),
            cell(energies.get("electric", {}).get("cumulative")),
            cell(energies.get("water", {}).get("values")),
            cell(energies.get("water", {}).get("cumulative")),
            cell(energies.get("steam", {}).get("values")),
            cell(energies.get("steam", {}).get("cumulative")),
            cell(data.get("outputCumulative")),
            cell(cost.get("values")),
            cell(cost.get("perCase")),
        ])

    response = HttpResponse(buf.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
    fname = f"dashboard_{start_at:%Y%m%d%H}_{end_at:%Y%m%d%H}_{granularity}.csv"
    response["Content-Disposition"] = f"attachment; filename=\"{fname}\""
    return response


# ══════════════════════════════════════════════════════════════
#  批量确认 + CSV 导出（v1.11.0）
# ══════════════════════════════════════════════════════════════


@require_POST
def admin_alarm_ack_batch(request: HttpRequest) -> JsonResponse:
    """批量确认告警：{ids: [..], by?: "署名"}。

    只处理存在且**未恢复**的条目（已恢复的跳过并计数），幂等可重放；
    单条失败不回滚整批 —— 确认本身没有顺序依赖。
    """
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return json_err("请求体不是合法 JSON")
    ids = payload.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 500:
        return json_err("ids 必须是 1—500 的告警 id 数组")
    by = str(payload.get("by") or "").strip()[:32] or "未署名"
    acked = skipped_already = missing = 0
    with transaction.atomic():
        for pk in ids:
            alarm = EnergyAlarm.objects.select_for_update().filter(pk=pk).first()
            if alarm is None:
                missing += 1
                continue
            if alarm.status == EnergyAlarm.STATUS_RESOLVED:
                skipped_already += 1
                continue
            if alarm.status == EnergyAlarm.STATUS_ACKED:
                skipped_already += 1
                continue
            alarm.status = EnergyAlarm.STATUS_ACKED
            alarm.acked_by = by
            alarm.acked_at = datetime.now()
            alarm.save(update_fields=["status", "acked_by", "acked_at"])
            acked += 1
    return json_ok({"acked": acked, "skipped": skipped_already, "missing": missing})


def _view_payload(view, request: HttpRequest, **overrides) -> dict:
    """复用既有列表视图的过滤逻辑拿 JSON 数据：临时改写 GET 后调用。

    这是导出端点与页面接口**同口径**的唯一办法 —— 过滤参数写两份
    迟早漂移（本项目反复踩的「同一指标两个答案」）。
    """
    q = request.GET.copy()
    for key, val in overrides.items():
        q[key] = val
    original = request.GET
    request.GET = q
    try:
        res = view(request)
    finally:
        request.GET = original
    return json.loads(res.content)


def _csv_http(filename: str, header: list[str], rows: list[list]) -> HttpResponse:
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    res = HttpResponse(buf.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
    res["Content-Disposition"] = f'attachment; filename="{filename}"'
    return res


@require_GET
def admin_export_usage(request: HttpRequest) -> HttpResponse:
    """用量查询 / 计量页 CSV 导出 —— 与 /api/energy/range 同参数、同口径。

    每个「期间」一行：车间 / 各线 / 焦点序列逐列展开，水 / 汽车间序列
    （utility）有值时一并输出。空值输出空字符串（不补 0，与图表一致）。
    """
    data = _view_payload(usage_range, request)
    labels: list = data.get("labels") or []
    series: list = data.get("series") or []
    utility: dict = data.get("utility") or {}
    header = ["期间"]
    for s in series:
        header.append(f"{s.get('name', '')}({s.get('unit', '')})")
    if utility.get("water") or utility.get("steam"):
        header.extend(["车间用水(t)", "车间用汽(t)"])
    rows = []
    for idx, label in enumerate(labels):
        row: list = [label]
        for s in series:
            vals = s.get("values") or []
            v = vals[idx] if idx < len(vals) else None
            row.append("" if v is None else v)
        if utility.get("water") or utility.get("steam"):
            for key in ("water", "steam"):
                vals = utility.get(key) or []
                v = vals[idx] if idx < len(vals) else None
                row.append("" if v is None else v)
        rows.append(row)
    span = f"{request.GET.get('from', request.GET.get('date', ''))}_{request.GET.get('to', '')}".replace(" ", "").replace(":", "")
    return _csv_http(f"usage_{span}.csv", header, rows)


@require_GET
def admin_export_readings(request: HttpRequest) -> HttpResponse:
    """仪表原始读数 CSV 导出 —— 与 /api/admin/readings 同筛选，上限 10 万行。"""
    data = _view_payload(admin_readings, request, pageSize="100000")
    rows = []
    for r in data.get("list") or []:
        rows.append(
            [
                r.get("collectTime"), r.get("gateway"), r.get("meterName"), r.get("meter"),
                r.get("lineName"), r.get("energyName"), r.get("reading"), r.get("unit"),
                "成功" if r.get("ok") else "失败", r.get("error", ""),
            ]
        )
    return _csv_http(
        "readings.csv",
        ["采集时间", "网关", "计量点", "编码", "产线", "能源", "累计读数", "单位", "状态", "错误"],
        rows,
    )


@require_GET
def admin_export_alarms(request: HttpRequest) -> HttpResponse:
    """告警清单 CSV 导出 —— 与 /api/admin/alarms 同筛选（level/status）。"""
    data = _view_payload(admin_alarms, request, pageSize="2000")
    rows = []
    for a in data.get("list") or []:
        rows.append(
            [
                a.get("code"), a.get("categoryLabel"), a.get("level"), a.get("source"),
                a.get("content"), a.get("value"), a.get("threshold"),
                a.get("occurredAt"), a.get("lastAt"), a.get("repeat"),
                a.get("status"), a.get("ackedBy"), a.get("ackedAt"), a.get("resolvedAt"),
            ]
        )
    status = request.GET.get("status", "all")
    return _csv_http(f"alarms_{status}.csv",
        ["编号", "类别", "级别", "来源", "内容", "触发值", "阈值",
         "首次发生", "最近发生", "次数", "状态", "确认人", "确认时间", "恢复时间"],
        rows,
    )
