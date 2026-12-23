"""扫描并发送飞书异常通知（v1.9.0）。

    python manage.py check_feishu_alerts           # 扫描上一个整点小时
    python manage.py check_feishu_alerts --now "2026-12-09 10:05"   # 指定时刻（排障）

由采集容器每 5 分钟调用一次；同一小时只会发送一次（FeishuAlertLog 唯一键）。
"""

from __future__ import annotations

from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from ...services import feishu_alerts as FA


class Command(BaseCommand):
    help = "扫描无产量但能耗超阈值的时段，并发送飞书异常通知"

    def add_arguments(self, parser):
        parser.add_argument("--now", help="指定当前时刻 YYYY-MM-DD HH:MM（默认现在）")

    def handle(self, *args, **opts):
        now = datetime.now()
        if opts.get("now"):
            try:
                now = datetime.strptime(opts["now"], "%Y-%m-%d %H:%M")
            except ValueError as exc:
                raise CommandError("--now 格式必须是 YYYY-MM-DD HH:MM") from exc
        result = FA.scan(now=now)
        if not result["enabled"]:
            self.stdout.write("飞书通知未开启，跳过")
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"飞书异常扫描：检查 {result['checked']} 项，发送 {result['sent']} 条，"
                f"已存在跳过 {result['skipped']} 条"
            )
        )
        for err in result["errors"]:
            self.stderr.write(f"飞书通知失败：{err}")

        # v1.14.0：车间 / 类型 / 设备 单耗超标准 x% 通知（系统参数
        # alert.standard_over_percent，NULL / 0 = 关闭）
        over = FA.scan_standard_over(now=now)
        if over["enabled"]:
            self.stdout.write(
                self.style.SUCCESS(
                    f"单耗超标扫描：检查 {over['checked']} 项，发送 {over['sent']} 条，"
                    f"已存在跳过 {over['skipped']} 条"
                )
            )
            for err in over["errors"]:
                self.stderr.write(f"单耗超标通知失败：{err}")
