"""采集成本水每日用量（v1.8.8）。

外部接口每天 11:00 更新**上一自然日**的数据，本命令在 11:30 之后拉取：

    python manage.py collect_cost_water --if-due      # 容器每 5 分钟调用，幂等
    python manage.py collect_cost_water               # 立即拉取一次（补采 / 排障）
    python manage.py collect_cost_water --url http://...   # 临时换地址

⚠ 接口没有日期参数，永远返回「它当前给的那一天」；落到 `cost_water_daily`
  的是响应里的 `data.date`，不是本机日期。对方数据滞后时，下一轮会继续重试。
"""

from __future__ import annotations

from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from ...services import cost_water as CW


class Command(BaseCommand):
    help = "拉取外部接口的成本水日用量（11:30 后拉取上一自然日）"

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true", help="仅在 11:30 后且昨日未采集时执行")
        parser.add_argument("--url", help="覆盖接口地址（默认取 EEP_COST_WATER_URL 或内置地址）")
        parser.add_argument("--timeout", type=float, default=10.0, help="请求超时秒数（默认 10）")

    def handle(self, *args, **opts):
        now = datetime.now()
        if opts["if_due"] and not CW.if_due(now):
            self.stdout.write("成本水：未到 11:30 或昨日已采集，跳过")
            return
        try:
            obj = CW.fetch_and_store(url=opts.get("url"), timeout=opts["timeout"])
        except CW.CostWaterError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            self.style.SUCCESS(
                f"成本水 {obj.stat_date} = {obj.total_water_usage} t"
                f"（车间 {obj.workshop or '--'}，记录 {obj.record_count} 条）"
            )
        )
