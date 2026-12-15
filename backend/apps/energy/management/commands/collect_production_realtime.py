"""10 分钟产量实时采集命令（v1.9.2）。

用法：
    python manage.py collect_production_realtime                # 按设备 mode 采集
    python manage.py collect_production_realtime --if-due       # 本 10 分钟槽已采过跳过（对齐整分）
    python manage.py collect_production_realtime --simulate     # 强制模拟，无 PLC 联调
    python manage.py collect_production_realtime --device PLC-01
    python manage.py collect_production_realtime --status

与小时采集 `collect_production` 完全独立：
  · 使用点位自己的 `realtime_last_value`，不影响小时差值；
  · 写 `production_realtime`；
  · 每 10 分钟把「最近 1 小时产量差值」（滚动窗口，如 9:10 写 9:10−8:10 的差值，
    v1.9.4 起不再写小时差值/小时累计）写 VD200、最近 10 分钟箱数差值写 VD204。
"""

from __future__ import annotations

from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from ...models import PlcDevice, ProductionRealtime
from ...services import plc


class Command(BaseCommand):
    help = "每 10 分钟读取产量点位，写实时产量表，并把滚动 1 小时差值/10 分钟差值回写 PLC VD200/VD204"

    def add_arguments(self, parser):
        parser.add_argument("--device", help="只采集指定设备编号")
        parser.add_argument("--simulate", action="store_true", help="强制使用模拟值（无 PLC 时联调）")
        parser.add_argument("--status", action="store_true", help="只打印 PLC 与最近实时产量情况")
        parser.add_argument(
            "--if-due",
            action="store_true",
            help="本 10 分钟槽（对齐 :00/:10/:20… 整分）已采集过的设备跳过",
        )

    def handle(self, *args, **opts):
        if opts["status"]:
            self._print_status()
            return

        qs = PlcDevice.objects.order_by("code")
        if opts.get("device"):
            code = str(opts["device"]).strip().upper()
            qs = qs.filter(code__iexact=code)
            if not qs.exists():
                raise CommandError(f"PLC 设备不存在：{opts['device']}")
        devices = list(qs.filter(enabled=True))
        if not devices:
            self.stdout.write("没有启用的 PLC 设备（可在「设备与采集 → PLC 设备」新增）")
            return
        if opts.get("if_due"):
            devices = self._due_devices(devices)
            if not devices:
                self.stdout.write("10 分钟实时产量已采集，跳过")
                return

        total_points = total_failed = total_written = 0
        for device in devices:
            result = plc.collect_device_realtime(device, force_simulated=opts["simulate"])
            total_points += result["points"]
            total_failed += result["failed"]
            total_written += result["written"]
            flag = "OK" if result["ok"] else "FAIL"
            extra = f"，{result['error']}" if result["error"] else ""
            self.stdout.write(
                f"[{flag}] {device.code} {device.name}：读取 {result['points']} 点，"
                f"失败 {result['failed']}，写实时 {result['written']} 行{extra}"
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"完成：{len(devices)} 台 PLC，点位 {total_points}，失败 {total_failed}，"
                f"写实时 {total_written} 行"
            )
        )

    def _due_devices(self, devices: list[PlcDevice], now: datetime | None = None) -> list[PlcDevice]:
        """本 10 分钟槽（对齐整分）还没采过的设备才采（v1.9.5）。

        旧口径「距上次 ≥600 秒」会让节拍随容器启动相位漂移：采集循环每 5 分钟
        一轮（:00/:05/:10…），600 秒间隔下写回实际落在 :07、:17、:27… 上，
        VD200 的整分回写要求（:10、:20、:30…）就落空了。

        新口径按**槽位**判定：floor(now, 10 分) 这一槽还没写过（
        `last_realtime_at < 槽起点`）就采，写完即跳过 —— 循环节拍本身已对齐
        5 分钟刻度，于是每槽的第一个刻度（正好是整分）触发回写。
        错过整槽（容器重启等）也不会永久跳过：下一槽照常触发，缺的那段
        差值并入下一槽（telescoping 保证总量不丢）。
        """
        now = now or datetime.now()
        slot = now.replace(minute=(now.minute // 10) * 10, second=0, microsecond=0)
        due: list[PlcDevice] = []
        for device in devices:
            if not device.points.filter(enabled=True).exists():
                continue
            if device.last_realtime_at is None or device.last_realtime_at < slot:
                due.append(device)
        return due

    def _print_status(self):
        devices = list(PlcDevice.objects.order_by("code"))
        if not devices:
            self.stdout.write("没有 PLC 设备")
        for device in devices:
            self.stdout.write(
                f"{device.code} {device.name} mode={device.mode} {device.endpoint} "
                f"点位={device.points.count()} 最近实时={device.last_realtime_at or '-'}"
            )
        latest = ProductionRealtime.objects.select_related("line").order_by("-stat_time")[:10]
        if latest:
            self.stdout.write("最近 10 分钟实时产量：")
            for row in latest:
                self.stdout.write(
                    f"  {row.line.line_code} {row.stat_time:%Y-%m-%d %H:%M} "
                    f"10分钟={row.cases}箱 本小时={row.hour_cases}箱"
                )
