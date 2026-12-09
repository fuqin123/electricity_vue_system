"""飞书长连接（v1.9.0）。

用官方 `lark-oapi` 的 WebSocket 客户端建立长连接，接收卡片按钮回传：
用户点「查看详情」后，实时重新生成一张带 24 小时趋势图与具体小时数据的卡片。

    python manage.py feishu_ws

由独立的 `feishu` 容器常驻运行；应用 ID / 密钥从后台「系统管理 → 飞书通知」读取。
⚠ 修改配置后需要重启该容器（长连接不会热更新应用凭据）。
"""

from __future__ import annotations

import json
import logging

from django.core.management.base import BaseCommand, CommandError

from ...services import feishu as FS
from ...services import feishu_alerts as FA

logger = logging.getLogger(__name__)


def _response_with_card(lark, card: dict):
    """兼容不同 lark-oapi 版本：优先返回 SDK 响应对象，否则返回原始 dict。"""
    try:
        v1 = getattr(getattr(lark, "im", None), "v1", None)
        cls = getattr(v1, "P2CardActionTriggerResponse", None)
        if cls is not None:
            return cls.builder().card(card).build()
    except Exception:  # noqa: BLE001 - SDK 版本差异，退回 dict
        logger.debug("构造 P2CardActionTriggerResponse 失败，改用 dict", exc_info=True)
    return {"card": card}


class Command(BaseCommand):
    help = "启动飞书长连接，接收卡片回传并返回详情卡片"

    def handle(self, *args, **opts):
        try:
            import lark_oapi as lark
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可执行提示
            raise CommandError(
                "未安装 lark-oapi，请执行 pip install -r requirements.txt 后重建后端镜像"
            ) from exc

        cfg = FS.load_config()
        if not cfg.app_id or not cfg.app_secret:
            raise CommandError("未配置飞书应用 ID / 应用密钥，请先在后台「飞书通知」页填写")

        def on_card_action(data):  # noqa: ANN001 - SDK 事件对象
            try:
                event = getattr(data, "event", None)
                action = getattr(event, "action", None)
                value = getattr(action, "value", None) or {}
                if isinstance(value, str):
                    value = json.loads(value)
                if not isinstance(value, dict):
                    value = {}
                card = FA.detail_card_from_value(value)
                return _response_with_card(lark, card)
            except Exception as exc:  # noqa: BLE001 - 回传失败不能把长连接打挂
                logger.exception("飞书卡片回传处理失败")
                return _response_with_card(
                    lark,
                    {
                        "config": {"wide_screen_mode": True},
                        "header": {"template": "red", "title": {"tag": "plain_text", "content": "详情加载失败"}},
                        "elements": [
                            {"tag": "div", "text": {"tag": "plain_text", "content": str(exc)[:300]}}
                        ],
                    },
                )

        builder = lark.EventDispatcherHandler.builder("", "")
        register = getattr(builder, "register_p2_card_action_trigger", None)
        if register is None:
            register = getattr(builder, "register_card_action_trigger", None)
        if register is None:
            raise CommandError("当前 lark-oapi 版本不支持卡片回传事件，请升级依赖")
        handler = register(on_card_action).build()

        client = lark.ws.Client(
            cfg.app_id,
            cfg.app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.INFO,
        )
        self.stdout.write(self.style.SUCCESS("飞书长连接已启动，等待卡片回传…"))
        client.start()
