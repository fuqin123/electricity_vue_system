"""飞书开放平台对接（v1.9.0）。

只做三件事：
  1. 用应用 ID / 密钥换 `tenant_access_token`（带缓存）；
  2. 发送群聊交互卡片；
  3. 组装异常通知卡片（含 @ 产线负责人、具体小时用量/产量/阈值）。

长连接（接收卡片回传）在 `management/commands/feishu_ws.py`，本模块只负责
「发出去」与「收到回传后重新组装卡片」。

⚠ 所有外部调用都走标准库 urllib，不额外引入 requests；失败抛 `FeishuError`，
  由调用方决定是否重试 / 记录日志。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from decimal import Decimal

from ..models import FeishuConfig

BASE = "https://open.feishu.cn/open-apis"
#: token 提前 2 分钟过期，避免临界点请求失败
TOKEN_SAFETY_SECONDS = 120

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


class FeishuError(Exception):
    """飞书接口异常（带可读原因）。"""


def load_config() -> FeishuConfig:
    cfg = FeishuConfig.load()
    if cfg is None:
        cfg = FeishuConfig.objects.create()
    return cfg


def _request_json(url: str, payload: dict, token: str | None = None, timeout: float = 10.0) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise FeishuError(f"飞书接口 HTTP {exc.code}：{detail}") from exc
    except urllib.error.URLError as exc:
        raise FeishuError(f"飞书接口网络错误：{exc.reason}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise FeishuError(f"飞书响应不是合法 JSON：{exc}") from exc


def tenant_access_token(cfg: FeishuConfig | None = None) -> str:
    cfg = cfg or load_config()
    if not cfg.app_id or not cfg.app_secret:
        raise FeishuError("未配置飞书应用 ID / 应用密钥")
    cached = _TOKEN_CACHE.get(cfg.app_id)
    if cached and cached[1] > time.time():
        return cached[0]
    resp = _request_json(
        f"{BASE}/auth/v3/tenant_access_token/internal",
        {"app_id": cfg.app_id, "app_secret": cfg.app_secret},
    )
    if resp.get("code") != 0:
        raise FeishuError(f"获取飞书 token 失败：{resp.get('msg') or resp}")
    token = str(resp.get("tenant_access_token") or "")
    expire = int(resp.get("expire") or 0)
    if not token:
        raise FeishuError("飞书 token 响应缺少 tenant_access_token")
    _TOKEN_CACHE[cfg.app_id] = (token, time.time() + max(60, expire - TOKEN_SAFETY_SECONDS))
    return token


def send_card(card: dict, chat_id: str | None = None, cfg: FeishuConfig | None = None) -> str:
    """发送交互卡片，返回 message_id。"""
    cfg = cfg or load_config()
    target = chat_id or cfg.chat_id
    if not target:
        raise FeishuError("未配置飞书群聊 ID")
    token = tenant_access_token(cfg)
    resp = _request_json(
        f"{BASE}/im/v1/messages?receive_id_type=chat_id",
        {
            "receive_id": target,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        },
        token=token,
    )
    if resp.get("code") != 0:
        raise FeishuError(f"飞书消息发送失败：{resp.get('msg') or resp}")
    return str((resp.get("data") or {}).get("message_id") or "")


def _fmt(v: float | Decimal | None) -> str:
    if v is None:
        return "--"
    return f"{float(v):.3f}"


def _mentions(users: list[dict]) -> str:
    """@ 人员：lark_md 里用 `<at id=ou_xxx></at>`。"""
    parts = []
    for u in users:
        open_id = str(u.get("open_id") or "").strip()
        if not open_id:
            continue
        parts.append(f"<at id={open_id}></at>")
    return " ".join(parts)


def build_alert_card(
    *,
    energy_label: str,
    scope_label: str,
    date_text: str,
    hour_text: str,
    usage: float | None,
    output: float | None,
    threshold: float | None,
    unit: str,
    users: list[dict],
    detail_value: dict,
) -> dict:
    at_text = _mentions(users)
    lines = [
        f"**范围**：{scope_label}",
        f"**时间**：{date_text} {hour_text}",
        f"**{energy_label}用量**：{_fmt(usage)} {unit}",
        f"**标箱产量**：{_fmt(output)} 标箱",
        f"**预警阈值**：{_fmt(threshold)} {unit}",
    ]
    if at_text:
        lines.append(f"**负责人**：{at_text}")
    lines.append("> 该时段没有产量，但能耗超过设定值；请检查设备是否空转或电眼误触发。")
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": f"{energy_label}异常提醒 · {scope_label}"},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "查看详情"},
                        "type": "primary",
                        "value": detail_value,
                    }
                ],
            },
        ],
    }


def build_detail_card(
    *,
    energy_label: str,
    scope_label: str,
    date_text: str,
    hour_text: str,
    usage: float | None,
    output: float | None,
    threshold: float | None,
    unit: str,
    users: list[dict],
) -> dict:
    at_text = _mentions(users)
    lines = [
        f"**范围**：{scope_label}",
        f"**异常时段**：{date_text} {hour_text}",
        f"**{energy_label}用量**：{_fmt(usage)} {unit}",
        f"**标箱产量**：{_fmt(output)} 标箱",
        f"**预警阈值**：{_fmt(threshold)} {unit}",
    ]
    if at_text:
        lines.append(f"**负责人**：{at_text}")
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "orange",
            "title": {"tag": "plain_text", "content": f"{energy_label}异常详情 · {scope_label}"},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "数据来源：能源产效管理平台 · 按生产日小时数据"}]},
        ],
    }


def build_standard_over_card(
    *,
    scope_label: str,
    workshop_label: str,
    date_text: str,
    hour_text: str,
    usage: float | None,
    output: float | None,
    actual: float | None,
    standard: float | None,
    over_pct: float | None,
    threshold_pct: float,
    users: list[dict],
) -> dict:
    """单耗超标提醒卡片（v1.14.0 现场新增）。

    内容按现场要求：车间相关信息（所属车间 + 范围）、用电量、产量、
    实际单耗、标准单耗、超出幅度与阈值。
    """
    at_text = _mentions(users)
    lines = [
        f"**所属车间**：{workshop_label}",
        f"**范围**：{scope_label}",
        f"**时间**：{date_text} {hour_text}",
        f"**用电量**：{_fmt(usage)} kWh",
        f"**标箱产量**：{_fmt(output)} 标箱",
        f"**实际单耗**：{_fmt(actual)} kWh/标箱",
        f"**标准单耗**：{_fmt(standard)} kWh/标箱",
        f"**超出幅度**：+{_fmt(over_pct)}%（通知阈值：超标准 {threshold_pct:g}%）",
    ]
    if at_text:
        lines.append(f"**负责人**：{at_text}")
    lines.append("> 该时段单位电耗超过标准单耗设定幅度，请关注设备运行与负荷情况。")
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": f"单耗超标提醒 · {scope_label}"},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "数据来源：能源产效管理平台 · 上一已结束小时（生产日口径）"}]},
        ],
    }
