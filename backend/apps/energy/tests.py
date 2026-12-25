"""采集与聚合的单元测试。

重点覆盖**小时差值的每一条异常分支** —— 这几条决定了库里数字可不可信：
缺数绝不补 0、累计值回退判换表、超阈值判尖峰、端点偏离整点判 partial。
跑法：python manage.py test apps.energy
"""

from __future__ import annotations

import json
import struct
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from apps.energy.collectors.base import BaseCollector, CollectResult, get_path
from apps.energy.collectors.modbus_rtu import ModbusRtuOverTcpCollector, decode_registers
from apps.energy.management.commands import collect
from apps.energy.management.commands import collect_production
from apps.energy.management.commands import collect_production_realtime
from apps.energy.management.commands.ingest_production import write_production
from apps.energy import api
from apps.energy import auth as auth_service
from apps.energy.models import (
    AdminLoginLog,
    WorkshopStandard,
    AdminOperationLog,
    AdminUser,
    CostWaterDaily,
    EnergyAlarm,
    EnergyGateway,
    EnergyCollectLog,
    EnergyHourly,
    EnergyMeter,
    EnergyDaily,
    EnergyRaw,
    MeterBindingAssignment,
    MeterBindingDevice,
    MeterBindingType,
    MeterBindingWorkshop,
    EnergyReviewLog,
    EnergyType,
    EnergyUser,
    FeishuAlertLog,
    FeishuConfig,
    PeriodSummary,
    ProductionHourly,
    ProductionLine,
    PlcDevice,
    PlcPoint,
    PlcReading,
    ProductionBindingAssignment,
    ProductionBindingDevice,
    ProductionBindingType,
    ProductionBindingWorkshop,
    ProductionCaseHourly,
    ProductionCounterHourly,
    ProductionRealtime,
    VarietyCode,
    CapacityCode,
    InCountCode,
    StandardUnitConsumption,
    SystemParam,
    VideoChannel,
    VideoGatewayConfig,
)
from apps.energy.services import alerts
from apps.energy.services import business_day as B
from apps.energy.services import cost_water as cost_water_service
from apps.energy.services import feishu as feishu_service
from apps.energy.services import feishu_alerts as feishu_alerts_service
from apps.energy.services import plc as plc_service
from apps.energy.services import ranges, registry, slots
from apps.energy.services import summary as S
from apps.energy.services import standards as STD
from apps.energy.services.aggregate import aggregate_hour, compute_hour, current_hour_usage
from apps.energy.services.snapshot import build_line, build_overview
from eep import conf

DAY = datetime(2026, 9, 22).date()


def etype(code: str = EnergyType.ELECTRIC) -> EnergyType:
    """取能源类型实例（v1.3.0 起它是一张表，迁移里已灌好三种）。"""
    return EnergyType.objects.get(type_code=code)


class CollectorCloseTests(TestCase):
    """v1.7.2：采集连接在成功 / 失败 / 连接异常路径上都必须 close。

    现场症状：水表连续几小时 No response，服务端可能积累半开 TCP 连接。
    根因不是重试次数不够，而是 prepare 失败时 read_all 直接 return、没有 close。
    """

    class _Fake(BaseCollector):
        def __init__(self, *, prepare_error=None, prepare_raise=False, read_ok=False):
            super().__init__(mock.Mock(code="GW-FAKE"), retry_times=1, retry_backoff=0)
            self.prepare_error = prepare_error
            self.prepare_raise = prepare_raise
            self.read_ok = read_ok
            self.closed = 0
            self.prepared = 0

        def prepare(self):
            self.prepared += 1
            if self.prepare_raise:
                raise RuntimeError("connect exploded")
            return self.prepare_error or ""

        def read_one(self, meter):
            return CollectResult(ok=self.read_ok, value=None, error="" if self.read_ok else "no response")

        def close(self):
            self.closed += 1

    class _Meter:
        def __init__(self, code="E-T-01"):
            self.code = code

    def test连接成功且读取失败后关闭(self):
        c = self._Fake(prepare_error="", read_ok=False)
        c.read_all([self._Meter()])
        self.assertEqual(c.prepared, 1)
        self.assertEqual(c.closed, 1, "失败重试结束后必须关闭")

    def test连接成功且读取成功后关闭(self):
        c = self._Fake(prepare_error="", read_ok=True)
        out = c.read_all([self._Meter()])
        self.assertTrue(out["E-T-01"].ok)
        self.assertEqual(c.closed, 1)

    def testprepare返回失败也关闭(self):
        c = self._Fake(prepare_error="无法连接", read_ok=False)
        out = c.read_all([self._Meter()])
        self.assertFalse(out["E-T-01"].ok)
        self.assertEqual(c.closed, 1, "prepare 失败提前 return 的路径必须 close")

    def testprepare抛异常也关闭(self):
        c = self._Fake(prepare_raise=True, read_ok=False)
        out = c.read_all([self._Meter()])
        self.assertFalse(out["E-T-01"].ok)
        self.assertEqual(c.closed, 1, "prepare 异常也必须走 finally close")

    def test_modbus连接失败时关闭半开client(self):
        gw = mock.Mock()
        gw.host = "127.0.0.1"
        gw.port = 502
        gw.code = "GW-T"
        with mock.patch("apps.energy.collectors.modbus_rtu.ModbusTcpClient") as factory:
            client = factory.return_value
            client.connect.return_value = False
            collector = ModbusRtuOverTcpCollector(gw, timeout_ms=100)
            err = collector.prepare()
        self.assertTrue(err)
        client.close.assert_called_once()
        self.assertIsNone(collector.client)


class AggregationTests(TestCase):
    """小时差值的口径测试。

    这几条用例验证的是「整点 ± 偏移」的差值口径，固定按 offset=60 跑；
    现场/测试环境的 `settings.local.yaml` 可能改成 600 做错峰，不能让它影响断言。
    """

    def setUp(self):
        original = conf.get
        patcher = mock.patch.object(
            conf,
            "get",
            side_effect=lambda key, default=None: 60
            if key == "collect.hourly_offset_seconds"
            else original(key, default),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线")
        cls.gw = EnergyGateway.objects.create(code="GW-T", name="测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1)

    def make_meter(self, code: str = "E-T-01", **kw) -> EnergyMeter:
        return EnergyMeter.objects.create(
            code=code,
            name=f"测试表 {code}",
            energy_type=etype(kw.pop("kind", EnergyType.ELECTRIC)),
            scope=kw.pop("scope", EnergyMeter.SCOPE_LINE),
            line=kw.pop("line", self.line),
            gateway=self.gw,
            unit="kWh",
            **kw,
        )

    def read(self, meter: EnergyMeter, at: datetime, value: str) -> EnergyRaw:
        return EnergyRaw.objects.create(
            meter=meter,
            line=meter.line,
            energy_type=meter.energy_type,
            collect_time=at,
            reading=Decimal(value),
            ok=True,
            raw="test",
        )

    def test_正常整点差值(self):
        """13:59 与 14:59 两条读数 → 14 点用量 = 30。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 13, 59, 50), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 50), "130")

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_OK)
        self.assertEqual(res["usage"], Decimal("30.000"))

    def test_端点取最接近整点的那条读数(self):
        """14 点的终点应取 15:00:00 那条，而不是 14:59:00 那条。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 14, 0, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 0), "120")
        self.read(meter, datetime(2026, 9, 22, 15, 0, 0), "125")  # 更贴近整点

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["usage"], Decimal("25.000"))
        self.assertEqual(res["quality"], EnergyHourly.Q_OK)

    def test_缺读数时置空而不是零(self):
        """14:00 前没有任何读数 → 该小时 missing，usage 必须是 None（绝不能是 0）。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 14, 30, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 0), "110")

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_MISSING)
        self.assertIsNone(res["usage"])
        self.assertNotEqual(res["usage"], 0)

    def test_累计值回退按换表处理(self):
        """读数从 100 掉到 50（换表/归零）→ 判 reset，差值丢弃。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 13, 59, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 0), "50")

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_RESET)
        self.assertIsNone(res["usage"])
        self.assertIn("疑似换表", res["note"])

    def test_超阈值判尖峰(self):
        """差值超过 max_hourly → 标 spike；v1.9.3 起数值一律丢弃（不写库），只留在 note 里备查。"""
        meter = self.make_meter(max_hourly=Decimal("10"))
        self.read(meter, datetime(2026, 9, 22, 13, 59, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 0), "400")

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_SPIKE)
        self.assertIsNone(res["usage"])
        self.assertIn("300.000", res["note"], "异常差值保留在 note 里，便于现场追查")
        self.assertIn("异常尖峰", res["note"])

    def test_尖峰小时的异常数值不入库(self):
        """★ B-565 回归 —— spike 小时写进 energy_hourly 的 consumption 必须是 null。

        旧口径「数值保留、只是不进合计」挡住了汇总，却挡不住导出、临时报表和
        人工查表：表里躺着一个超过小时上限的「用量」，谁看了都会当真。
        """
        meter = self.make_meter(max_hourly=Decimal("10"))
        self.read(meter, datetime(2026, 9, 22, 13, 59, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 0), "400")

        aggregate_hour(DAY, 14, meters=[meter])
        row = EnergyHourly.objects.get(meter=meter, stat_date=DAY, stat_hour=14)
        self.assertEqual(row.quality, EnergyHourly.Q_SPIKE)
        self.assertIsNone(row.consumption)
        self.assertIn("300.000", row.note)

    def test_容差外不配对_判缺数而不是凑一个数(self):
        """★ B-503 回归测试 —— 这是最危险的一类错，必须锁死。

        场景：本小时**根本没采到样**，场上只有一小时前（13:00）和本小时末（14:59:50）两条读数。

        老实现的端点取法是「at <= 整点 的最后一条」，只设上界不设下界，
        于是它会把 13:00 和 14:59:50 配成一对，算出一个覆盖近 2 小时的「14 点用量」，
        而且只标 partial、数值照给。

        更糟的是另一种常见形态：两条陈旧读数相减正好得 **0**。
        界面上一看就是「这一小时一点电都没用」—— 量级正常、没有报错、没有告警，
        现场根本无从察觉。所以现在超出容差直接判缺数。
        """
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 13, 0, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 50), "130")

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_MISSING)
        self.assertIsNone(res["usage"])
        self.assertIn("采样槽", res["note"])

    def test_两条陈旧读数不会被配对成零(self):
        """两条隔了一天的读数不能被配成一对（会得到 0）。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 21, 14, 0, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 0, 0), "100")  # 值相同 → 差值会是 0

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_MISSING)
        self.assertIsNone(res["usage"])
        self.assertNotEqual(res["usage"], 0)

    def test_槽内补采不拉长差值区间(self):
        """同一采样槽内的补采读数不能把区间拉长。

        场景：10:01 正常采到，10:30 因失败重试又采到一条。
        若端点取「整点前最后一条」，区间会变成 09:01→10:30（89 分钟），
        09 点被多算、10 点被少算，而且两条都会因为偏离 1 小时被判 partial 而不进合计
        —— 现场只会看到「这几小时没数据」，完全想不到是补采造成的。
        取「距整点最近」时，10:01 永远胜出。
        """
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 9, 1, 5), "100")
        self.read(meter, datetime(2026, 9, 22, 10, 1, 3), "130")  # 正常采样（离 10:00 最近）
        self.read(meter, datetime(2026, 9, 22, 10, 30, 20), "160")  # 补采，必须被忽略

        res = compute_hour(meter, DAY, 9)
        self.assertEqual(res["quality"], EnergyHourly.Q_OK)
        self.assertEqual(res["usage"], Decimal("30.000"))
        self.assertEqual(res["end_at"], datetime(2026, 9, 22, 10, 1, 3))
        self.assertEqual(res["end_reading"], Decimal("130"))

    def test_整点采样节奏下区间正好一小时(self):
        """整点 + 60 秒采样的两条读数 → 区间严格 1 小时，不累积偏差。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 14, 1, 2), "100")
        self.read(meter, datetime(2026, 9, 22, 15, 1, 2), "142")

        res = compute_hour(meter, DAY, 14)
        self.assertEqual(res["quality"], EnergyHourly.Q_OK)
        self.assertEqual(res["usage"], Decimal("42.000"))
        self.assertEqual((res["end_at"] - res["start_at"]).total_seconds(), 3600)

    def test_端点未按期采到判partial(self):
        """★ 相位判定：两个端点都偏离采样时刻时，即便区间约等于 1 小时，也不能算「干净」。

        真实形态（09-22 的历史数据）：读数落在 14:49:37 与 15:50:23，
        区间 60.8 分钟，看着完全正常，但两个点各自偏了约 11 分钟，
        这一小时的窗口整体平移了 10 分钟。数值不算错，但不该标成 ok。
        """
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 14, 49, 37), "100")
        self.read(meter, datetime(2026, 9, 22, 15, 50, 23), "130")

        res = compute_hour(meter, DAY, 15)
        self.assertEqual(res["quality"], EnergyHourly.Q_PARTIAL)
        self.assertIn("未按期采到", res["note"])

    def test_写入小时表可重复执行(self):
        """聚合是幂等的：跑两遍结果一致，不会产生重复行。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 13, 59, 50), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 59, 50), "130")

        aggregate_hour(DAY, 14, meters=[meter])
        aggregate_hour(DAY, 14, meters=[meter])

        rows = EnergyHourly.objects.filter(meter=meter, stat_date=DAY, stat_hour=14)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().consumption, Decimal("30.000"))

    def test_当前小时给参考值(self):
        """进行中的小时：用「本小时内首末两条读数」给参考值，并带上覆盖占比。"""
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 14, 0, 30), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 30, 0), "112")

        res = current_hour_usage(meter, now=datetime(2026, 9, 22, 14, 30, 0))
        self.assertIsNotNone(res)
        self.assertEqual(res["usage"], Decimal("12.000"))
        self.assertAlmostEqual(res["progress"], 0.4917, places=2)

    def test_当前小时参考值超上限判尖峰丢弃(self):
        """★ v1.13.2（B-572）回归 —— 进行中小时的参考值同样要过 max_hourly 上限。

        生产实测 2026-12-18 14:36：市政水表 14:00→14:15 漂移 +295.65 万（上限 500）。
        13 时同一个尖峰已被整点结算（compute_hour）判 spike 丢弃，14 时（进行中）
        走参考值路径却没有上限判定，295 万吨被原样画到大屏水/汽图上，瞬时流量
        冲到 1193 万 t/h，本生产日累计跟着虚高。参考值只是进行中小时的部分用量，
        必然不超过整小时上限，超限一律丢弃（与整点结算的 spike 同一判定）。
        """
        meter = self.make_meter(max_hourly=Decimal("10"))
        self.read(meter, datetime(2026, 9, 22, 14, 0, 30), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 30, 0), "400")  # 漂移 +300 > 10

        res = current_hour_usage(meter, now=datetime(2026, 9, 22, 14, 30, 0))
        self.assertIsNotNone(res)
        self.assertIsNone(res["usage"], "超上限的参考值必须丢弃，不能当真")
        self.assertTrue(res["spike"])

    def test_当前小时参考值在上限内照常给出(self):
        """上限内的小时参考值不受影响（partial 参考值是设计内行为）。"""
        meter = self.make_meter(max_hourly=Decimal("10"))
        self.read(meter, datetime(2026, 9, 22, 14, 0, 30), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 30, 0), "105")

        res = current_hour_usage(meter, now=datetime(2026, 9, 22, 14, 30, 0))
        self.assertEqual(res["usage"], Decimal("5.000"))
        self.assertFalse(res["spike"])

    def test_当前小时只有一条读数时不给参考值(self):
        """★ 每小时采样节奏下，本小时只有一条读数（就是整点边界读数）时不能给参考值。

        那条读数已经代表**上一个小时**用完了。若照旧把它和「上小时末读数」相减，
        得到的是上一小时的完整用量，当成「本小时已用量」显示会整整错一个小时 ——
        而且量级完全正常，看不出任何异常。
        """
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 13, 1, 0), "100")
        self.read(meter, datetime(2026, 9, 22, 14, 1, 0), "145")  # 本小时唯一一条

        res = current_hour_usage(meter, now=datetime(2026, 9, 22, 14, 30, 0))
        self.assertIsNone(res)

    def test_当前小时无读数时返回空(self):
        meter = self.make_meter()
        self.read(meter, datetime(2026, 9, 22, 13, 1, 0), "100")
        self.assertIsNone(current_hour_usage(meter, now=datetime(2026, 9, 22, 14, 30, 0)))

    def test_车间总表挂哨兵行且不进产线合计(self):
        """水汽总表 scope=workshop —— 挂「车间哨兵行」，且不计入任何产线合计。

        v1.3.0 起改为挂哨兵行而不是留空：日/月/年汇总表以 (line, energy_type, 周期)
        建唯一键，而 MySQL 把多个 NULL 视为互不相同，留空会让唯一约束失效。
        v1.5.2：哨兵行从 1 条变 N 条（每车间一条），编码由 WORKSHOP 改为 WS-CARB，
        所以这里改用 `default_workshop()` 取当前唯一在跑的车间节点。
        """
        ws = ProductionLine.default_workshop()
        self.assertIsNotNone(ws, "测试库缺少车间节点 —— 检查迁移 0009 是否执行")
        meter = self.make_meter(code="S-T-01", kind=EnergyType.STEAM,
                                scope=EnergyMeter.SCOPE_WORKSHOP, line=ws)
        self.assertTrue(meter.line.is_workshop)
        self.assertEqual(self.line.meters.count(), 0)


class SlotTests(TestCase):
    """采样时刻（slots）—— 差值区间由它决定，错了会整体偏一个小时。

    用例固定按 offset=60 验证；环境配置可能为错峰改成 600，不能依赖外部文件。
    """

    def setUp(self):
        original = conf.get
        patcher = mock.patch.object(
            conf,
            "get",
            side_effect=lambda key, default=None: 60
            if key == "collect.hourly_offset_seconds"
            else original(key, default),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_整点采样槽的采样时刻(self):
        from apps.energy.services import slots

        b = datetime(2026, 9, 22, 15, 0, 0)
        self.assertEqual(slots.slot_ready_at(b), b + timedelta(seconds=slots.hourly_offset_seconds()))

    def test_整点偏移内补上一槽_偏移后才切本槽(self):
        from apps.energy.services import slots

        # 偏移 60 秒：15:00:30 还没到 15 点槽的采样时刻，但 14 点槽仍可补采
        self.assertEqual(
            slots.due_slot(datetime(2026, 9, 22, 15, 0, 30)), datetime(2026, 9, 22, 14, 0, 0)
        )
        # 15:01:00 起才切到 15 点槽
        self.assertEqual(
            slots.due_slot(datetime(2026, 9, 22, 15, 1, 0)), datetime(2026, 9, 22, 15, 0, 0)
        )

    def test_补采窗口到下一槽采样时刻为止(self):
        from apps.energy.services import slots

        # 15 点槽一直开放到 16:01（下一槽采样时刻），16:00:30 仍补 15 点
        self.assertEqual(
            slots.due_slot(datetime(2026, 9, 22, 16, 0, 30)), datetime(2026, 9, 22, 15, 0, 0)
        )
        self.assertEqual(
            slots.slot_deadline(datetime(2026, 9, 22, 15, 0, 0)), datetime(2026, 9, 22, 16, 1, 0)
        )
        self.assertEqual(
            slots.due_slot(datetime(2026, 9, 22, 16, 1, 0)), datetime(2026, 9, 22, 16, 0, 0)
        )

    def test_手工采集只能归属到已经开始采样的槽(self):
        from apps.energy.services import slots

        # 15:29：15:00 槽已开始（默认 offset 60 秒）→ 15:00
        self.assertEqual(
            slots.nearest_slot(datetime(2026, 9, 22, 15, 29, 0)), datetime(2026, 9, 22, 15, 0, 0)
        )
        # 15:31 仍在 15:00 槽，不能提前占用 16:00 槽（B-561）
        self.assertEqual(
            slots.nearest_slot(datetime(2026, 9, 22, 15, 31, 0)), datetime(2026, 9, 22, 15, 0, 0)
        )
        # 15:00:30 还没到 15:00 槽的采样时刻 → 上一槽
        self.assertEqual(
            slots.nearest_slot(datetime(2026, 9, 22, 15, 0, 30)), datetime(2026, 9, 22, 14, 0, 0)
        )

    def test_下一次运行时刻(self):
        from apps.energy.services import slots

        nxt = slots.next_run_at(datetime(2026, 9, 22, 15, 30, 0))
        self.assertEqual(nxt, datetime(2026, 9, 22, 16, 0, 0) + timedelta(seconds=slots.hourly_offset_seconds()))


class IfDueGuardTests(TestCase):
    """`collect --if-due` 的幂等守卫 —— 决定「这一轮到底采哪些点位」。

    现场最常见的两个疑问，都在这里锁死：
      · 10 点采到了，10:05 / 10:10 … 还会再采吗？ → 不会，直到 11 点。
      · 11:01 有一路失败，11:06 会再试吗？        → 会，但**只重试失败的那一路**，
        已经成功的点位不会被反复读取（v1.7.3）。
    """

    def setUp(self):
        # 补采窗口边界按 offset=60 验证；测试环境配置可能是错峰的 600，不能依赖外部文件。
        original = conf.get
        patcher = mock.patch.object(
            conf,
            "get",
            side_effect=lambda key, default=None: 60
            if key == "collect.hourly_offset_seconds"
            else original(key, default),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A2", line_name="二线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-DUE", name="守卫测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=2
        )
        cls.meters = [
            EnergyMeter.objects.create(
                code=f"E-DUE-{i:02d}",
                name=f"守卫测试表 {i}",
                energy_type=etype(),
                scope=EnergyMeter.SCOPE_LINE,
                line=cls.line,
                gateway=cls.gw,
                unit="kWh",
            )
            for i in (1, 2)
        ]

    def _due(self, moment: datetime) -> bool:
        """在指定时刻问一次「该采吗」——把命令内部的 datetime.now() 冻结住。"""
        with mock.patch("apps.energy.management.commands.collect.datetime") as frozen:
            frozen.now.return_value = moment
            return collect.Command()._is_due(None)

    def _read(
        self, meter: EnergyMeter, at: datetime, ok: bool = True, slot: datetime | None = None
    ) -> EnergyRaw:
        return EnergyRaw.objects.create(
            meter=meter,
            line=meter.line,
            energy_type=meter.energy_type,
            collect_time=at,
            slot_boundary=slot or slots.hour_start(at),
            reading=Decimal("100"),
            ok=ok,
            raw="test",
        )

    def test_整点偏移内只补上一槽不提前采本槽(self):
        """11:00:59 仍属于 10 点槽（补采窗口到 11:01）；11:01 才切到 11 点槽。

        这一步就是 offset 配置真正生效的地方：计划任务若在 11:00:00 整触发，
        补的是 10 点槽，不会绕过避让窗口在整点瞬间读 11 点的表。
        """
        b = datetime(2026, 9, 23, 11, 0, 0)
        prev = b - timedelta(hours=1)
        for meter in self.meters:
            self._read(meter, slots.slot_ready_at(prev), slot=prev)

        self.assertFalse(self._due(datetime(2026, 9, 23, 11, 0, 59)))
        self.assertTrue(self._due(datetime(2026, 9, 23, 11, 1, 0)))

    def test_本小时采全后跳过(self):
        """10 点那一轮采全了 → 之后每 5 分钟都跳过，直到 11 点。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        for meter in self.meters:
            self._read(meter, slots.slot_ready_at(b))
        self.assertFalse(self._due(slots.slot_ready_at(b) + timedelta(minutes=4)))

    def test_有点位没采到就重试(self):
        """11:01 只成功一路 → 11:06 必须再跑（这是重试机制本身）。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        self._read(self.meters[0], slots.slot_ready_at(b))
        self.assertTrue(self._due(slots.slot_ready_at(b) + timedelta(minutes=5)))

    def test_失败读数不算采到(self):
        """`ok=False` 的读数不算完成 —— 否则一次超时会被当成「已采过」，整个小时就废了。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        for meter in self.meters:
            self._read(meter, slots.slot_ready_at(b), ok=False)
        self.assertTrue(self._due(slots.slot_ready_at(b) + timedelta(minutes=5)))

    def test_上一小时的读数顶不了本小时(self):
        """11 点该采时，10:59 的读数不算数（守卫只看当前采样槽）。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        for meter in self.meters:
            self._read(meter, b - timedelta(minutes=1))
        self.assertTrue(self._due(slots.slot_ready_at(b) + timedelta(minutes=4)))

    def test_只补缺失点位(self):
        """★ v1.7.3：一个点位失败，不能把同网关已成功的点位再读一遍。"""
        from apps.energy.services.collect import missing_meters

        b = datetime(2026, 9, 23, 11, 0, 0)
        self._read(self.meters[0], slots.slot_ready_at(b), slot=b)
        missing = missing_meters(b)
        self.assertEqual([m.id for m in missing], [self.meters[1].id])

    def test_补采窗口跨整点延续到下一槽采样前(self):
        """11:00:30 仍补 10 点槽；11:01 切到 11 点槽 —— 不是「整点一到就丢弃上一槽」。"""
        from apps.energy.services.collect import missing_meters

        b = datetime(2026, 9, 23, 11, 0, 0)
        prev = b - timedelta(hours=1)
        self._read(self.meters[0], slots.slot_ready_at(prev), slot=prev)

        self.assertTrue(self._due(datetime(2026, 9, 23, 11, 0, 30)))
        self.assertEqual([m.id for m in missing_meters(b)], [self.meters[0].id, self.meters[1].id])
        self.assertEqual(
            [m.id for m in missing_meters(prev)], [self.meters[1].id]
        )

    def test_升级前的读数按旧窗口视为已完成(self):
        """没有 slot_boundary 的旧行不能因为升级被整轮重采一次。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        for meter in self.meters:
            EnergyRaw.objects.create(
                meter=meter,
                line=meter.line,
                energy_type=meter.energy_type,
                collect_time=slots.slot_ready_at(b),
                reading=Decimal("100"),
                ok=True,
                raw="legacy",
            )
        self.assertFalse(self._due(slots.slot_ready_at(b) + timedelta(minutes=4)))

    def test_禁用网关的点位不参与守卫(self):
        """停用网关下的点位永远不会被采集，不能让它把守卫卡成每 5 分钟都该采。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        for meter in self.meters:
            self._read(meter, slots.slot_ready_at(b), slot=b)
        off_gw = EnergyGateway.objects.create(
            code="GW-OFF",
            name="停用网关",
            kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1",
            port=9,
            enabled=False,
        )
        EnergyMeter.objects.create(
            code="E-OFF-01",
            name="停用网关表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=self.line,
            gateway=off_gw,
            unit="kWh",
        )
        self.assertFalse(self._due(slots.slot_ready_at(b) + timedelta(minutes=4)))

    def test_命令只把缺失点位传给采集服务(self):
        """锁住命令层接线：--if-due 必须把 missing 的 id 列表和槽传给 collect_round。"""
        b = datetime(2026, 9, 23, 11, 0, 0)
        self._read(self.meters[0], slots.slot_ready_at(b), slot=b)
        summary = {
            "gateways": [],
            "total": 1,
            "ok": 1,
            "fail": 0,
            "readings": 1,
            "dry_run": False,
            "slot": f"{b:%Y-%m-%d %H:%M}",
        }
        with (
            mock.patch("apps.energy.management.commands.collect.datetime") as frozen,
            mock.patch.object(collect, "collect_round", return_value=summary) as round_mock,
            mock.patch.object(collect, "aggregate_recent", return_value=0),
            mock.patch.object(collect.S, "refresh_just_closed_day"),
            mock.patch.object(
                collect.alerts, "evaluate", return_value={"created": 0, "resolved": 0, "active": 0}
            ),
        ):
            frozen.now.return_value = b + timedelta(minutes=5)
            collect.Command().handle(
                gateway=None,
                dry_run=False,
                aggregate=False,
                json=True,
                summarize=False,
                if_due=True,
            )

        kwargs = round_mock.call_args.kwargs
        self.assertEqual(kwargs["meter_ids"], [self.meters[1].id])
        self.assertEqual(kwargs["slot"], b)


class SlotAttributionTests(TestCase):
    """v1.7.3：端点按采样槽归属，不再只按「距整点最近」抢读数（B-555）。"""

    def setUp(self):
        original = conf.get
        patcher = mock.patch.object(
            conf,
            "get",
            side_effect=lambda key, default=None: 60
            if key == "collect.hourly_offset_seconds"
            else original(key, default),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A3", line_name="三线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-SLOT", name="槽测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=3
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-SLOT-01",
            name="槽测试表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=cls.line,
            gateway=cls.gw,
            unit="kWh",
        )

    def read(self, at: datetime, value: str, slot: datetime | None) -> EnergyRaw:
        return EnergyRaw.objects.create(
            meter=self.meter,
            line=self.line,
            energy_type=self.meter.energy_type,
            collect_time=at,
            slot_boundary=slot,
            reading=Decimal(value),
            ok=True,
            raw="test",
        )

    def test_上一槽补采不会串到下一槽(self):
        """★ 14:55:01 的 14 点槽补采离 15:00 更近，但 15 点端点必须取 15:00 槽的 15:05。"""
        self.read(datetime(2026, 9, 22, 14, 5, 0), "100", datetime(2026, 9, 22, 14, 0))
        self.read(datetime(2026, 9, 22, 14, 55, 1), "120", datetime(2026, 9, 22, 14, 0))
        self.read(datetime(2026, 9, 22, 15, 5, 0), "130", datetime(2026, 9, 22, 15, 0))

        res = compute_hour(self.meter, DAY, 14)
        self.assertEqual(res["usage"], Decimal("30.000"))
        self.assertEqual(res["start_at"], datetime(2026, 9, 22, 14, 5, 0))
        self.assertEqual(res["end_at"], datetime(2026, 9, 22, 15, 5, 0))
        self.assertEqual(res["quality"], EnergyHourly.Q_OK)

    def test_晚到的成功读数计入本槽并判partial(self):
        """11:20 才补到的成功读数仍是本槽数据，不能因为超出端点容差就判 missing。"""
        self.read(datetime(2026, 9, 22, 14, 5, 0), "100", datetime(2026, 9, 22, 14, 0))
        self.read(datetime(2026, 9, 22, 15, 20, 0), "130", datetime(2026, 9, 22, 15, 0))

        res = compute_hour(self.meter, DAY, 14)
        self.assertEqual(res["usage"], Decimal("30.000"))
        self.assertEqual(res["quality"], EnergyHourly.Q_PARTIAL)
        self.assertIn("区间长度", res["note"])

    def test_旧数据没有槽标记仍按时间回退(self):
        """v1.7.3 之前的原始读数没有 slot_boundary，历史重算必须保持原口径。"""
        self.read(datetime(2026, 9, 22, 14, 5, 0), "100", None)
        self.read(datetime(2026, 9, 22, 15, 5, 0), "130", None)

        res = compute_hour(self.meter, DAY, 14)
        self.assertEqual(res["usage"], Decimal("30.000"))
        self.assertEqual(res["quality"], EnergyHourly.Q_OK)


class CollectRoundFilterTests(TestCase):
    """v1.7.3：collect_round 只读缺失点位，并按采样槽写原始读数与日志。"""

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A4", line_name="四线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-RETRY", name="补采测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=4
        )
        cls.m0 = EnergyMeter.objects.create(
            code="E-RETRY-01", name="补采表 1", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )
        cls.m1 = EnergyMeter.objects.create(
            code="E-RETRY-02", name="补采表 2", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    class _FakeCollector:
        def __init__(self, results):
            self.results = results
            self.codes: list[str] = []

        def read_all(self, meters):
            self.codes = [m.code for m in meters]
            return {m.code: self.results[m.code] for m in meters}

    def _factory(self, results, captured):
        def factory(gateway, **kwargs):  # noqa: ANN001, ARG001
            fake = self._FakeCollector(results)
            captured.append(fake)
            return fake

        return factory

    def _seed_slot_success(self, at: datetime, slot: datetime) -> None:
        EnergyRaw.objects.create(
            meter=self.m0,
            line=self.line,
            energy_type=self.m0.energy_type,
            collect_time=at,
            slot_boundary=slot,
            reading=Decimal("100"),
            ok=True,
            raw="test",
        )

    def test_只读缺失点位且日志按整网关统计(self):
        from apps.energy.services.collect import collect_round

        b = datetime(2026, 9, 22, 15, 0)
        self._seed_slot_success(datetime(2026, 9, 22, 15, 5), b)
        results = {self.m1.code: CollectResult(ok=True, value=Decimal("200"))}
        captured: list[CollectRoundFilterTests._FakeCollector] = []
        with mock.patch(
            "apps.energy.services.collect.build_collector",
            side_effect=self._factory(results, captured),
        ):
            summary = collect_round(meter_ids=[self.m1.id], slot=b)

        self.assertEqual(captured[0].codes, [self.m1.code])
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["ok"], 1)
        self.assertEqual(
            EnergyRaw.objects.filter(meter=self.m1, slot_boundary=b).get().reading,
            Decimal("200"),
        )
        log = EnergyCollectLog.objects.get(gateway=self.gw)
        self.assertEqual((log.total, log.ok_count, log.fail_count), (2, 2, 0))
        self.assertIn("补采缺失点位 1/2", log.message)

    def test_补采失败不会把整网关判成全失败(self):
        from apps.energy.services.collect import collect_round

        b = datetime(2026, 9, 22, 15, 0)
        self._seed_slot_success(datetime(2026, 9, 22, 15, 5), b)
        results = {self.m1.code: CollectResult(ok=False, error="No response")}
        captured: list[CollectRoundFilterTests._FakeCollector] = []
        with mock.patch(
            "apps.energy.services.collect.build_collector",
            side_effect=self._factory(results, captured),
        ):
            summary = collect_round(meter_ids=[self.m1.id], slot=b)

        self.assertEqual(summary["fail"], 1)
        log = EnergyCollectLog.objects.get(gateway=self.gw)
        self.assertEqual((log.total, log.ok_count, log.fail_count), (2, 1, 1))
        self.assertGreater(log.ok_count, 0, "同网关其他点位已成功，不能构成整网关全失败证据")


class LineStatusTests(TestCase):
    """产线状态判定 —— 用电负荷必须取「最近一个已知的小时」（B-510）。

    现场现象：整点后的整整一个小时里，六条产线在大屏上全是「停线」，
    但现场明明在用电。根因是状态取了**当前小时**的用电量，
    而每小时采样节奏下当前小时的值要等下一个整点采样做差才算得出来 —— 恒为 0。
    """

    NOW = datetime(2026, 9, 23, 13, 30)  # 13:30：当前小时（13 点）必然还没有值
    DAY = NOW.date()

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A9", line_name="九线", rated=30000)
        cls.gw = EnergyGateway.objects.create(
            code="GW-ST", name="状态测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-A9-01",
            name="九线产线电表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=cls.line,
            gateway=cls.gw,
            unit="kWh",
        )

    def _usage(self, hour: int, value: str, quality: str = EnergyHourly.Q_OK) -> None:
        EnergyHourly.objects.create(
            meter=self.meter,
            line=self.meter.line,
            energy_type=self.meter.energy_type,
            stat_date=self.DAY,
            stat_hour=hour,
            consumption=Decimal(value),
            unit="kWh",
            quality=quality,
        )

    def _status(self) -> str:
        return build_line(self.line, self.NOW)["status"]

    def test_当前小时没值时按最近已知小时判定(self):
        """12 点用了 30 kWh/h ≥ 基础负荷 60%（12）→ 运行中，不能因为 13 点还没值就报停线。"""
        self._usage(12, "30")
        self.assertEqual(self._status(), "running")

    def test_低于基础负荷六成判低负荷(self):
        self._usage(12, "5")
        self.assertEqual(self._status(), "slow")

    def test_用电为零判停线(self):
        self._usage(12, "0")
        self.assertEqual(self._status(), "stopped")

    def test_一条数据都没有判停线(self):
        self.assertEqual(self._status(), "stopped")


class ApiSerializationTests(TestCase):
    """接口层序列化 —— 可空字段必须是 JSON null，不能让整个接口 500（B-509）。

    `eep_period_summary` 的数值字段是可空的（该周期无可信数据时写 NULL，
    绝不补 0）。序列化时若直接 `float(r.kwh)`，遇到 NULL 会抛 TypeError，
    接口 500 —— 而「没数据」恰恰是最常见的正常情况。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线")
        # 车间节点由迁移 0009 建好（编码 WS-CARB），这里取用即可
        cls.ws = ProductionLine.default_workshop()
        assert cls.ws is not None, "测试库缺少车间节点 —— 检查迁移 0009"
        # ① 产线电力：正常有值
        EnergyDaily.objects.create(
            line=cls.line,
            energy_type=etype(),
            stat_date=DAY,
            consumption=Decimal("123.456"),
            unit="kWh",
            covered_count=1,
            expected_count=24,
            quality=PeriodSummary.Q_OK,
        )
        # ② 车间水表：该周期一条可信数据都没有 → consumption 为 NULL（不是 0）
        EnergyDaily.objects.create(
            line=cls.ws,
            energy_type=etype(EnergyType.WATER),
            stat_date=DAY,
            consumption=None,
            unit="m³",
            covered_count=0,
            expected_count=24,
            quality=PeriodSummary.Q_MISSING,
        )

    def test_周期总计接口遇空值行仍返回200(self):
        """B-509 回归：汇总行有 NULL 值时，接口必须返回 200 + JSON null，而不是 500。

        同时锁住两条口径：
          · 车间**电力** = 各产线之和（车间没有独立电力总表）；
          · 水/汽取车间哨兵行的总表，该周期没有可信数据时给 null（不是 0）。
        """
        r = Client().get("/api/energy/period-summary", {"dim": "day", "scope": "workshop"})
        self.assertEqual(r.status_code, 200)
        item = r.json()["items"][0]
        self.assertEqual(item["kwh"], 123.456)   # 车间电力 = 产线之和
        self.assertIsNone(item["waterT"])        # 空值 → JSON null（绝不补 0）
        self.assertIsNone(item["steamT"])
        self.assertIsNone(item["output"])        # 产量未接入 → null
        self.assertIsNone(item["unitKwh"])       # 分母缺失 → 算不出，给 null

    def test_周期总计接口有值行返回数字(self):
        r = Client().get(
            "/api/energy/period-summary", {"dim": "day", "scope": "line", "line": "A1"}
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["items"][0]["kwh"], 123.456)

    def test_总览接口可用(self):
        self.assertEqual(Client().get("/api/energy/overview").status_code, 200)

    def test_小时明细接口可用(self):
        r = Client().get("/api/energy/hourly", {"date": DAY.isoformat()})
        self.assertEqual(r.status_code, 200)


class CollectHealthAlertTests(TestCase):
    """采集停摆必须在界面上看得见（B-511）。

    没有这条告警时，采集整体停掉的现象是「界面一切正常，只是数字不动了」——
    因为每个点位的 `last_ok` 还停在上次成功时的 True。
    """

    NOW = datetime(2026, 9, 23, 13, 30)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A8", line_name="八线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-H", name="健康测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=8
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-A8-01",
            name="八线产线电表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=cls.line,
            gateway=cls.gw,
            unit="kWh",
        )

    def _texts(self):
        return [a["text"] for a in build_overview(self.NOW)["workshop"]["alerts"]]

    def test_读数按时更新时不告警(self):
        EnergyRaw.objects.create(
            meter=self.meter,
            line=self.meter.line,
            energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 9, 23, 12, 4),
            reading=Decimal("1"),
            ok=True,
        )
        self.assertFalse(any("采集疑似中断" in t for t in self._texts()))

    def test_读数停在两小时前时告警(self):
        EnergyRaw.objects.create(
            meter=self.meter,
            line=self.meter.line,
            energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 9, 23, 10, 4),
            reading=Decimal("1"),
            ok=True,
        )
        self.assertTrue(any("采集疑似中断" in t for t in self._texts()))

    def test_从未采到数据时告警(self):
        self.assertTrue(any("尚无任何采集数据" in t for t in self._texts()))


class CollectorUtilTests(TestCase):
    """采集器里几处纯函数（最容易写错、也最值得锁住的）。"""

    def test_寄存器字序(self):
        regs = [0x03C3, 0x3B79]  # 现场一线路电表的报文：raw = 0x03C33B79
        self.assertEqual(ModbusRtuOverTcpCollector._combine(regs, "big"), 0x03C33B79)
        self.assertEqual(ModbusRtuOverTcpCollector._combine(regs, "little"), 0x3B7903C3)
        self.assertEqual(ModbusRtuOverTcpCollector._combine([0x1234], "big"), 0x1234)

    def test_现场报文换算(self):
        """现场实测：08 03 04 03 c3 3b 79 41 99 → 63126393 × 0.1 = 6,312,639.3 kWh"""
        raw = ModbusRtuOverTcpCollector._combine([0x03C3, 0x3B79], "big")
        self.assertEqual(raw, 63126393)
        self.assertEqual(Decimal(raw) * Decimal("0.1"), Decimal("6312639.3"))

    def test_json路径取值(self):
        payload = {"code": 1, "data": [{"device_data": {"collect_time": "2026-09-22 14:25:00", "var1": 60915.18}}]}
        self.assertEqual(get_path(payload, "data.0.device_data.var1"), 60915.18)
        self.assertEqual(get_path(payload, "data.0.device_data.collect_time"), "2026-09-22 14:25:00")
        self.assertIsNone(get_path(payload, "data.5.device_data.var1"))
        self.assertIsNone(get_path(payload, "data.0.nope.var1"))
        self.assertIsNone(get_path(payload, ""))


class TrendSeriesOrderTests(TestCase):
    """趋势序列的时间方向与空值口径（B-512 / B-513）。

    X 轴是「从左向右读时间」，所以 daily30 / monthly12 / yearly5 必须**正序**
    （末项 = 本期）。原来是倒序：今天落在最左边，看的人要把图反过来读；
    前端还按「末项 = 本期」取去年值（总览的 yearly5[-2]），倒序时取到的是三年前。

    同时锁住空值口径：某个周期没有任何可信小时差值时 `kwh` 必须是 null。
    接口给 0，图上就是一根「这个周期没用电」的零高度柱（铁律禁止的补 0）；
    前端类型声明成非空后，`x.kwh.toFixed()` 还会直接抛异常把整张趋势图带走。
    """

    #: 刻意选在跨月 + 跨年的位置，顺序写反时断言一定会失败
    NOW = datetime(2026, 3, 5, 14, 30)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线", status=ProductionLine.STATUS_ON)

    def test_近N日正序且末项是今天(self):
        days = S.recent_days(30, self.NOW)
        self.assertEqual(len(days), 30)
        self.assertEqual(days[0], self.NOW.date() - timedelta(days=29))
        self.assertEqual(days[-1], self.NOW.date())
        self.assertEqual(days, sorted(days))

    def test_近N月正序且跨年不回绕(self):
        months = S.recent_months(12, self.NOW)
        self.assertEqual([d.strftime("%Y-%m") for d in months][:2], ["2025-04", "2025-05"])
        self.assertEqual(months[-1].strftime("%Y-%m"), "2026-03")
        self.assertEqual(months, sorted(months))

    def test_近N年正序(self):
        self.assertEqual([d.year for d in S.recent_years(5, self.NOW)], [2022, 2023, 2024, 2025, 2026])

    def test_日序列正序且缺数是None不是0(self):
        EnergyDaily.objects.create(
            line=self.line,
            energy_type=etype(),
            stat_date=self.NOW.date(),
            consumption=Decimal("23.000"),
            unit="kWh",
            covered_count=3,
            expected_count=24,
            quality=PeriodSummary.Q_OK,
        )
        series = build_line(self.line, now=self.NOW)["daily30"]
        self.assertEqual([p["label"] for p in series][0], "02-04")
        self.assertEqual([p["label"] for p in series][-1], "03-05")
        self.assertEqual(series[-1]["kwh"], 23.0)
        self.assertTrue(all(p["kwh"] is None for p in series[:-1]), "没有可信数据的周期必须是 null")

    def test_月序列正序末项是当月(self):
        months = build_line(self.line, now=self.NOW)["monthly12"]
        self.assertEqual([p["label"] for p in months][0], "2025-04")
        self.assertEqual([p["label"] for p in months][-1], "2026-03")

    def test_车间序列同样正序(self):
        ws = build_overview(self.NOW)["workshop"]
        self.assertEqual(ws["yearly5"][0]["label"], "2022年")
        self.assertEqual(ws["yearly5"][-1]["label"], "2026年")
        self.assertEqual(ws["monthly12"][-1]["label"], "2026-03")

    def test_接口返回的日序列与日期升序一致(self):
        """端到端锁住契约：接口出来的顺序就是前端 X 轴的顺序。"""
        today = datetime.now().date()
        want = [(today - timedelta(days=29 - i)).strftime("%m-%d") for i in range(30)]
        got = [p["label"] for p in Client().get("/api/energy/line/A1").json()["daily30"]]
        self.assertEqual(got, want)


class HourRangeTests(TestCase):
    """v1.4.0：起止时间精确到小时（数据中心 / 用量查询 / 仪表读数三处共用）。

    以前只有 `YYYY-MM-DD`，现场反馈「现在的方式无法准确知晓」覆盖到哪一小时；
    端点统一规范到整点，因为本项目最小的时间桶就是 1 小时。
    """

    @staticmethod
    def req(**params):
        return RequestFactory().get("/api/energy/range", params)

    def test_小时端点规范到整点(self):
        s, e = ranges.parse_hours(self.req(**{"from": "2026-09-24 08:37", "to": "2026-09-24 14:12"}))
        self.assertEqual((s.hour, s.minute), (8, 0))
        self.assertEqual((e.hour, e.minute), (14, 0))

    def test_纯日期取当日零点(self):
        s, e = ranges.parse_hours(self.req(**{"from": "2026-09-24", "to": "2026-09-24 05"}))
        self.assertEqual(s, datetime(2026, 9, 24, 0, 0))
        self.assertEqual(e, datetime(2026, 9, 24, 5, 0))

    def test_T_写法与带秒写法都能解析(self):
        s, _ = ranges.parse_hours(self.req(**{"from": "2026-09-24T08:15:30", "to": "2026-09-24 09"}))
        self.assertEqual(s, datetime(2026, 9, 24, 8, 0))

    def test_起止乱序自动交换(self):
        s, e = ranges.parse_hours(self.req(**{"from": "2026-09-24 14", "to": "2026-09-24 08"}))
        self.assertLess(s, e)

    def test_非法格式抛错而不是静默取默认(self):
        """静默回退到「今天」会让用户以为筛选生效了，实际查的是另一段时间。"""
        with self.assertRaises(ValueError):
            ranges.parse_hours(self.req(**{"from": "24/09/2026"}))

    def test_小时桶只取端点闭区间(self):
        """查 08→10 就该是 3 个桶：多一桶少一桶都会让区间的合计对不上。"""
        buckets = ranges._hour_labels(
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24, 20, 0),
            start_at=datetime(2026, 9, 24, 8),
            end_at=datetime(2026, 9, 24, 10),
        )
        self.assertEqual([h for _d, h in buckets], [8, 9, 10])

    def test_不给端点时仍是整日行为(self):
        """大屏与既有调用方没传小时端点，行为必须一字不变。"""
        buckets = ranges._hour_labels(
            datetime(2026, 9, 24).date(), datetime(2026, 9, 24).date(), datetime(2026, 9, 24, 3, 0)
        )
        self.assertEqual([h for _d, h in buckets], [0, 1, 2, 3])

    # ── v1.4.4：进行中的当前小时不入桶 ────────────────────────

    def test_进行中的当前小时不入桶(self):
        """15 点时最大可查时段是 14 点。

        小时用量 = 下个整点读数 − 本整点读数，当前小时要到下个整点才算得出。
        若把它放进桶里，得到的必然是一个恒空时段，用量查询页会把它读成
        「共 16 个时段，其中 1 个时段缺数」—— 现场据此以为采集漏了一小时。
        """
        buckets = ranges._hour_labels(
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24, 15, 20),
            start_at=datetime(2026, 9, 24, 0),
            end_at=datetime(2026, 9, 24, 15),
            closed_only=True,
        )
        hours = [h for _d, h in buckets]
        self.assertEqual(hours[-1], 14)
        self.assertNotIn(15, hours)
        self.assertEqual(len(hours), 15)

    def test_未开closed_only时行为不变(self):
        """默认仍含当前小时 —— 数据中心那条「本小时起」的口径不能被动到。"""
        buckets = ranges._hour_labels(
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24, 15, 20),
            start_at=datetime(2026, 9, 24, 0),
            end_at=datetime(2026, 9, 24, 15),
        )
        self.assertEqual([h for _d, h in buckets][-1], 15)

    def test_零点刚过当天没有已结算小时(self):
        """00:xx 时当天一个已结束的小时都没有，桶必须是空的而不是硬塞一个 0 点。"""
        buckets = ranges._hour_labels(
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24).date(),
            datetime(2026, 9, 24, 0, 30),
            start_at=datetime(2026, 9, 24, 0),
            end_at=datetime(2026, 9, 24, 0),
            closed_only=True,
        )
        self.assertEqual(buckets, [])

    def test_已过完的日子不受closed_only影响(self):
        buckets = ranges._hour_labels(
            datetime(2026, 9, 23).date(),
            datetime(2026, 9, 23).date(),
            datetime(2026, 9, 24, 15, 20),
            closed_only=True,
        )
        self.assertEqual(len(buckets), 24)

    def test_用量区间接口不再带出当前小时(self):
        """端到端：查「今天 00:00 → 现在（15:20）」，最后一个时段必须是 14 点。"""
        day = datetime(2026, 9, 24).date()
        res = ranges.usage_range(
            day,
            day,
            granularity="hour",
            scope="workshop",
            now=datetime(2026, 9, 24, 15, 20),
            start_at=datetime(2026, 9, 24, 0),
            end_at=datetime(2026, 9, 24, 15),
        )
        self.assertEqual(res["bucketCount"], 15)
        self.assertEqual(res["labels"][-1], "09-24 14")
        # 没有可信数据时质量是 partial/missing（不是 ok），但**不能**出现 future/缺一个多出来的空桶
        self.assertEqual(len(res["quality"]), 15)


class DashboardCumulativeTests(TestCase):
    """v1.4.0 数据中心：累计序列与单箱变动费用的缺数口径。

    核心要防的还是那一类错：**缺数被当成 0 参与累计**，或者费用少算一项单价
    却给出一个看起来正常的偏小数。
    """

    DAY = datetime(2026, 9, 24).date()
    NOW = datetime(2026, 9, 24, 10, 30)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线")
        # v1.3.0 起 line_id 全表非空：车间总表挂「车间哨兵行」，这样唯一键处处有效
        # v1.5.2：多车间树 —— node_type 才是分类字段，line_type 只是兼容镜像。
        # 只写 line_type 会让 is_workshop / workshops_qs() 落空（node_type 默认 line）。
        cls.workshop = ProductionLine.objects.create(
            line_code="WS", line_name="车间",
            node_type=ProductionLine.NODE_WORKSHOP, line_type=ProductionLine.TYPE_WORKSHOP,
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-T", name="测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )

    def meter(self, code: str, kind: str, scope: str = EnergyMeter.SCOPE_LINE) -> EnergyMeter:
        owner = self.line if scope == EnergyMeter.SCOPE_LINE else self.workshop
        return EnergyMeter.objects.create(
            code=code,
            name=f"测试表 {code}",
            energy_type=etype(kind),
            scope=scope,
            line=owner,
            gateway=self.gw,
            unit="kWh" if kind == EnergyType.ELECTRIC else "t",
        )

    def usage(self, meter: EnergyMeter, hour: int, value: str, quality: str = EnergyHourly.Q_OK) -> None:
        EnergyHourly.objects.create(
            meter=meter,
            line=meter.line,
            energy_type=meter.energy_type,
            stat_date=self.DAY,
            stat_hour=hour,
            consumption=Decimal(value) if value else None,
            unit=meter.unit,
            quality=quality,
        )

    def test_累计跳过缺数格并如实给出覆盖度(self):
        """09 点整块没采到：累计值仍是真实部分和，但 covered 必须停在 1 → 2 而不是 3。"""
        m = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(m, 8, "10")
        self.usage(m, 10, "40")

        d = ranges.dashboard_range(datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 10), now=self.NOW)
        e = d["energies"]["electric"]
        self.assertEqual(d["bucketCount"], 3)
        self.assertEqual(e["values"], [10.0, None, 40.0])
        self.assertEqual(e["cumulative"], [10.0, 10.0, 50.0])
        self.assertEqual(e["cumulativeCovered"], [1, 1, 2])
        self.assertEqual(d["totals"]["kwh"], 50.0)

    def test_日产量按生产日06到次日06汇总(self):
        """v1.8.7：生产日 09-24 = 09-24 06:00 → 09-25 06:00，不是自然日 00:00—24:00。

        PLC 的 stat_date/stat_hour 是时钟时间；旧实现按 stat_date 直接 SUM，
        导致少算次日 0—5 点、多算当天 0—5 点，与能源口径对不上。
        """
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=self.DAY, stat_hour=8, standard_cases=Decimal("100")
        )
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=self.DAY + timedelta(days=1), stat_hour=2,
            standard_cases=Decimal("30"),
        )
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=self.DAY, stat_hour=2, standard_cases=Decimal("999")
        )
        vals, unit = ranges._production_day_series([self.line], [self.DAY])
        self.assertEqual(unit, "标箱")
        self.assertEqual(vals, [130.0], "应含次日 0—5 点，不含当天 0—5 点")

        # 月末跨月：10-01 02:00 属于 09-30 生产日，应计入 9 月
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=datetime(2026, 9, 30).date(), stat_hour=8,
            standard_cases=Decimal("50"),
        )
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=datetime(2026, 10, 1).date(), stat_hour=2,
            standard_cases=Decimal("7"),
        )
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=datetime(2026, 10, 1).date(), stat_hour=8,
            standard_cases=Decimal("11"),
        )
        mvals, munit = ranges._production_month_series([self.line], ["2026-09"])
        self.assertEqual(munit, "标箱")
        self.assertEqual(mvals, [1186.0], "9 月应含 10-01 0—5 点，不含 10-01 06 点后")

    def test_月与年粒度按周期累计而不是365天(self):
        """v1.8.7：数据中心选「月 / 年」时按生产月 / 生产年出桶，不再拉 365 根日柱。"""
        m = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(m, 8, "10")

        month = ranges.dashboard_range(
            datetime(2026, 9, 1, 6), datetime(2026, 9, 24, 10),
            granularity="month", now=self.NOW,
        )
        self.assertEqual(month["granularity"], "month")
        self.assertEqual(month["labels"], ["2026-09"])
        self.assertEqual(month["energies"]["electric"]["values"], [10.0])
        self.assertEqual(month["bucketCount"], 1)

        year = ranges.dashboard_range(
            datetime(2026, 1, 1, 6), datetime(2026, 9, 24, 10),
            granularity="year", now=self.NOW,
        )
        self.assertEqual(year["granularity"], "year")
        self.assertEqual(year["labels"], ["2026"])
        self.assertEqual(year["energies"]["electric"]["values"], [10.0])
        self.assertEqual(year["bucketCount"], 1)

    def test_产量未接入时单耗与费用一律为null(self):
        m = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(m, 8, "10")
        d = ranges.dashboard_range(datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), now=self.NOW)
        self.assertFalse(d["productionAvailable"])
        self.assertTrue(all(v is None for v in d["energies"]["electric"]["outputCumulative"]))
        self.assertTrue(all(v is None for v in d["energies"]["electric"]["unitCumulative"]))
        self.assertIsNone(d["totals"]["output"])
        self.assertIn("产量数据源未接入", " ".join(d["cost"]["blockers"]))

    def test_电累计单耗按箱而不是千箱(self):
        """★ B-566 回归 —— 100 kWh ÷ 1000 标箱 = 0.1 kWh/箱。

        旧口径给的是 kWh/千箱（100），与计量页单耗（kWh/箱）差一千倍，
        同一页水/汽单耗又都是 kg/箱，现场核对时数字对不上。
        """
        elec = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(elec, 8, "100")
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=self.DAY, stat_hour=8, standard_cases=Decimal("1000")
        )

        d = ranges.dashboard_range(datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), now=self.NOW)
        self.assertEqual(d["productionUnit"], "标箱")
        self.assertEqual(d["energies"]["electric"]["unitCumulative"], [0.1])

    def test_单价未标定不产出偏小费用(self):
        """库里一个参数都没有 → 费用必须是 None，而不是「按 0 价算出来的 0 元」。"""
        m = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(m, 8, "10")
        d = ranges.dashboard_range(datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), now=self.NOW)
        self.assertFalse(d["cost"]["available"])
        self.assertTrue(all(v is None for v in d["cost"]["values"]))
        self.assertIn("成本参数未标定", " ".join(d["cost"]["blockers"]))

    def test_算料齐全时单箱变动费用按财务口径算(self):
        """电 100kWh×0.65 + 水 2t×4.5 + 汽 1t×260 = 334 元；24000 瓶 ÷ 24 = 1000 箱 → 0.334 元/箱"""
        elec = self.meter("E-A1-01", EnergyType.ELECTRIC)
        water = self.meter("E-W-01", EnergyType.WATER, EnergyMeter.SCOPE_WORKSHOP)
        steam = self.meter("E-S-01", EnergyType.STEAM, EnergyMeter.SCOPE_WORKSHOP)
        self.usage(elec, 8, "100")
        self.usage(water, 8, "2")
        self.usage(steam, 8, "1")
        ProductionHourly.objects.create(
            line=self.line,
            stat_date=self.DAY,
            stat_hour=8,
            output=Decimal("24000"),
            quality=ProductionHourly.Q_OK,
            source=ProductionHourly.SOURCE_MES,
        )
        for key, val, unit in (
            ("price.electric", "0.65", "元/kWh"),
            ("price.water", "4.5", "元/t"),
            ("price.steam", "260", "元/t"),
            ("package.bottles_per_case", "24", "瓶/箱"),
        ):
            SystemParam.objects.create(key=key, name=key, value=Decimal(val), unit=unit)

        d = ranges.dashboard_range(datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), now=self.NOW)
        self.assertTrue(d["cost"]["available"])
        self.assertEqual(d["cost"]["values"][0], 334.0)
        self.assertEqual(d["cost"]["perCase"][0], 0.334)
        # 标准值未标定 → 不画基准线，且不能是 0
        self.assertIsNone(d["cost"]["standardPerCase"])

    def test_产量已是标箱时不再除以箱规(self):
        """v1.8.4：1000 标箱、费用 334 元 → 0.334 元/箱。

        以前把标箱当瓶又除以箱规，会得到 0.03 或 4.01 这类差十几倍的假费用。
        """
        elec = self.meter("E-A1-02", EnergyType.ELECTRIC)
        water = self.meter("E-W-02", EnergyType.WATER, EnergyMeter.SCOPE_WORKSHOP)
        steam = self.meter("E-S-02", EnergyType.STEAM, EnergyMeter.SCOPE_WORKSHOP)
        self.usage(elec, 8, "100")
        self.usage(water, 8, "2")
        self.usage(steam, 8, "1")
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=self.DAY, stat_hour=8, standard_cases=Decimal("1000")
        )
        for key, val in (("price.electric", "0.65"), ("price.water", "4.5"), ("price.steam", "260")):
            SystemParam.objects.create(key=key, name=key, value=Decimal(val), unit="")

        d = ranges.dashboard_range(
            datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), now=self.NOW
        )
        self.assertEqual(d["productionUnit"], "标箱")
        self.assertEqual(d["cost"]["values"][0], 334.0)
        self.assertEqual(d["cost"]["perCase"][0], 0.334)
        # 产量是标箱时，箱规未标定不影响费用计算
        self.assertNotIn("箱规", " ".join(d["cost"]["blockers"]))

    def test_少一项单价时整段费用为null而不是偏小值(self):
        """只标定电价时，按「水汽 0 元」算出来的费用会偏小且看起来完全正常 —— 必须拒绝。"""
        elec = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(elec, 8, "100")
        SystemParam.objects.create(key="price.electric", name="电价", value=Decimal("0.65"), unit="元/kWh")
        SystemParam.objects.create(key="package.bottles_per_case", name="箱规", value=Decimal("24"), unit="瓶/箱")
        d = ranges.dashboard_range(datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), now=self.NOW)
        self.assertFalse(d["cost"]["available"])
        self.assertTrue(all(v is None for v in d["cost"]["values"]))

    def test_按线查询时水汽无数据但不报错(self):
        """水/汽只有车间总表：选单线时它们的序列是 null，界面据此禁用勾选。"""
        elec = self.meter("E-A1-01", EnergyType.ELECTRIC)
        self.usage(elec, 8, "10")
        d = ranges.dashboard_range(
            datetime(2026, 9, 24, 8), datetime(2026, 9, 24, 8), line_code="A1", now=self.NOW
        )
        self.assertEqual(d["line"], "A1")
        self.assertTrue(all(v is None for v in d["energies"]["water"]["values"]))
        self.assertFalse(d["energies"]["steam"]["perLineAvailable"])


class ClosedDaySnapshotTests(TestCase):
    """v1.4.1（B-522）：查**已经过完的一天**时，大屏不能留一个「进行中」的小时。

    起因：`_now_for(历史日)` 把 as-of 造成那天的 23:59:59，于是 `day == now.date()` 恒真，
    第 23 小时被当成还没结束，改走实时窗口；而实时窗口当时只写了下界，
    就把「那天 23:04 之后直到此刻」的全部读数减成一个数。
    实测 09-27 一线 23 点显示 85 kWh（真值 8.1）、三线 3285 kWh（真值 343.1），
    日累计跟着一起虚高 —— 大屏与后台于是既「对不上」又「23 点特别离谱」。
    """

    DAY = datetime(2026, 9, 27).date()  # 生产日：09-27 06:00 → 09-28 06:00
    AS_OF = B.day_end(DAY) - timedelta(seconds=1)  # 查历史生产日时接口构造的「现在」
    REAL_NOW = datetime(2026, 9, 28, 9, 17)  # 真实的此刻（已是下一个生产日）
    STEP = Decimal("10")

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线")
        # v1.5.2：多车间树 —— node_type 才是分类字段，line_type 只是兼容镜像。
        # 只写 line_type 会让 is_workshop / workshops_qs() 落空（node_type 默认 line）。
        cls.workshop = ProductionLine.objects.create(
            line_code="WS", line_name="车间",
            node_type=ProductionLine.NODE_WORKSHOP, line_type=ProductionLine.TYPE_WORKSHOP,
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-T", name="测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )

    def meter(self, code: str = "E-A1-01", kind: str = EnergyType.ELECTRIC) -> EnergyMeter:
        return EnergyMeter.objects.create(
            code=code,
            name=f"测试表 {code}",
            energy_type=etype(kind),
            scope=EnergyMeter.SCOPE_LINE,
            line=self.line,
            gateway=self.gw,
            unit="kWh",
        )

    def seed_hourly_readings(self, meter: EnergyMeter, first: datetime, count: int) -> None:
        """按现场节奏（每小时 :04 一条）灌读数，每小时恰好用量 = STEP。"""
        for i in range(count):
            EnergyRaw.objects.create(
                meter=meter,
                line=meter.line,
                energy_type=meter.energy_type,
                collect_time=first + timedelta(hours=i),
                reading=Decimal("1000") + self.STEP * i,
                ok=True,
                raw="test",
            )

    def aggregate_day_27(self, meter: EnergyMeter) -> None:
        for d, h in B.day_hours(self.DAY):
            aggregate_hour(d, h, meters=[meter])

    def test_实时窗口不跨过小时边界(self):
        """进行中的参考值只能在本小时内取数，不许一路读到明天。"""
        m = self.meter()
        # 09-28 09:04 / 09:34 两条 → 本小时已用 5；10:04 那条必须被排除
        for i, (minute, value) in enumerate([(4, "1000"), (34, "1005"), (64, "1010")]):
            EnergyRaw.objects.create(
                meter=m,
                line=m.line,
                energy_type=m.energy_type,
                collect_time=datetime(2026, 9, 28, 9, 0) + timedelta(minutes=minute),
                reading=Decimal(value),
                ok=True,
                raw="test",
            )
        res = current_hour_usage(m, now=datetime(2026, 9, 28, 9, 40))
        self.assertIsNotNone(res)
        self.assertEqual(res["usage"], Decimal("5.000"))

    def test_历史日不足两条读数时不给参考值(self):
        """as-of=09-27 23:59:59 时本小时只有 23:04 一条 → None（旧实现会减到今天）。"""
        m = self.meter()
        self.seed_hourly_readings(m, datetime(2026, 9, 26, 22, 4), 36)
        self.assertIsNone(current_hour_usage(m, now=self.AS_OF))

    def test_历史日23点走聚合表(self):
        m = self.meter()
        self.seed_hourly_readings(m, datetime(2026, 9, 27, 6, 4), 25)
        self.aggregate_day_27(m)

        data = build_line(m.line, self.AS_OF, closed=True)
        h23 = data["hours"][23]
        self.assertEqual(h23["kwh"], 10.0)
        self.assertEqual(h23["quality"], EnergyHourly.Q_OK)
        self.assertFalse(h23.get("partial"))
        # 24 小时全部计入，日累计 = 24 × 10
        self.assertEqual(data["today"]["kwh"], 240.0)
        self.assertEqual(data["today"]["kwhCoveredHours"], 24)

    def test_快照显式声明没有进行中的小时(self):
        m = self.meter()
        snap = build_overview(self.AS_OF, closed=True)
        self.assertIsNone(snap["workshop"]["ongoingHour"])
        self.assertTrue(snap["workshop"]["dayClosed"])
        # 锚点仍留在 23：界面按它排序、写「已完成 24 点」
        self.assertEqual(snap["workshop"]["currentHour"], 23)

    def test_实时快照的进行中小时就是当前小时(self):
        m = self.meter()
        snap = build_overview(self.REAL_NOW)
        self.assertEqual(
            snap["workshop"]["ongoingHour"],
            B.hour_index_at(B.production_day(self.REAL_NOW), self.REAL_NOW),
        )
        self.assertIsNone(snap["workshop"].get("dayClosed"))

    def test_大屏与后台逐格相等(self):
        """同源同口径的硬保证：大屏每小时数字 == /api/energy/range 的线别序列。"""
        m = self.meter()
        self.seed_hourly_readings(m, datetime(2026, 9, 27, 6, 4), 25)
        self.aggregate_day_27(m)

        big = [h["kwh"] for h in build_line(m.line, self.AS_OF, closed=True)["hours"]]
        rng = ranges.usage_range(
            self.DAY,
            self.DAY,
            granularity="hour",
            scope="all",
            now=self.REAL_NOW,
            start_at=B.day_start(self.DAY),
            end_at=B.day_end(self.DAY) - timedelta(seconds=1),
        )
        admin = next(s["values"] for s in rng["series"] if s["key"] == "A1")
        self.assertEqual(len(admin), 24)
        self.assertEqual(big, admin)
        self.assertEqual(rng["totals"]["kwh"], 240.0)


class YesterdayRollupTests(TestCase):
    """v1.4.1（B-523）：日总计必须包含生产日的最后一个小时。

    生产日到次日 06:00 才结束，05—06 点的差值要等**次日 06:04** 采到跨日边界
    读数才算得出来 —— 只刷当前生产日的汇总，每一天就永远少最后一个小时，
    而月 / 年是按日行累加的，三个尺度一起偏小。
    """

    YESTERDAY = datetime(2026, 9, 27).date()  # 生产日：09-27 06:00 → 09-28 06:00
    NOW = datetime(2026, 9, 28, 6, 34)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-T", name="测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )

    def test_刷新滚动窗口会把上一生产日的最后一小时算进日总计(self):
        meter = EnergyMeter.objects.create(
            code="E-A1-01",
            name="一线电表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=self.line,
            gateway=self.gw,
            unit="kWh",
        )
        # 09-27 06:04 … 09-28 06:04 共 25 条，每小时恰好 10 kWh
        for i in range(25):
            EnergyRaw.objects.create(
                meter=meter,
                line=meter.line,
                energy_type=meter.energy_type,
                collect_time=datetime(2026, 9, 27, 6, 4) + timedelta(hours=i),
                reading=Decimal("1000") + Decimal("10") * i,
                ok=True,
                raw="test",
            )
        for d, h in B.day_hours(self.YESTERDAY):
            aggregate_hour(d, h, meters=[meter])

        S.refresh_rollups(self.NOW)

        row = EnergyDaily.objects.get(stat_date=self.YESTERDAY, line=self.line, energy_type=etype())
        self.assertEqual(row.consumption, Decimal("240.000"))
        self.assertEqual(row.covered_count, 24)
        self.assertEqual(row.quality, PeriodSummary.Q_OK)


class OpenPeriodRollupTests(TestCase):
    """v1.4.2：周期汇总改成每天结算一次之后的取数规则。

    一句话：**已结束的周期读汇总表，进行中的周期（当前生产日 / 本月 / 本年）
    从小时表现算**。两头都要锁 —— 少第一条，06:30 的结算就白做；少第二条，
    大屏与后台的「今日 / 本月」会整天不动（汇总表在当天早上就定格了），
    值班人员以为系统卡死。
    """

    PER = Decimal("10")

    @classmethod
    def setUpTestData(cls):
        # 固定到当前生产日的 14:00，避免测试恰好在 06:00 整点跑时没有已完成小时
        cls.now = B.day_start(B.production_day(datetime.now())) + timedelta(hours=8)
        cls.today = B.production_day(cls.now)
        cls.yesterday = cls.today - timedelta(days=1)
        cls.line = ProductionLine.objects.create(line_code="A1", line_name="一线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-T", name="测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-A1-01",
            name="一线电表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=cls.line,
            gateway=cls.gw,
            unit="kWh",
        )

    def hourly(self, day: object, indices: range) -> None:
        """按**生产日序号**造小时行（0 = 06:00）。"""
        for i in indices:
            stat_date, stat_hour = B.hour_bucket(day, i)
            EnergyHourly.objects.create(
                meter=self.meter,
                line=self.line,
                energy_type=etype(),
                stat_date=stat_date,
                stat_hour=stat_hour,
                consumption=self.PER,
                unit="kWh",
                quality=EnergyHourly.Q_OK,
            )

    def daily_row(self, day: object, value: str, covered: int = 24) -> None:
        EnergyDaily.objects.create(
            line=self.line,
            energy_type=etype(),
            stat_date=day,
            consumption=Decimal(value),
            unit="kWh",
            covered_count=covered,
            expected_count=24,
            quality=PeriodSummary.Q_OK,
        )

    def test_当期不读汇总表_汇总行再旧也不影响(self):
        """当前生产日的日行故意写成 999（模拟 06:30 结算后一整天没再刷）→ 必须给小时表的值。"""
        done = range(B.hour_index_at(self.today, self.now))  # 已完成的小时序号
        self.hourly(self.today, done)
        self.daily_row(self.today, "999")

        key = S.make_key(S.DIM_DAY, self.today)
        row = S.period_rows(S.DIM_DAY, S.SCOPE_LINE, self.line, [key], self.now)[key]
        self.assertEqual(row.kwh, self.PER * len(done))
        self.assertNotEqual(row.kwh, Decimal("999"))
        # 进行中的那一小时还没有小时行 → 覆盖度如实小于应有
        self.assertLess(row.covered_hours, row.expected_hours)

    def test_已结束的周期读汇总表(self):
        """上一个生产日的行是给定的结算值 —— 现算会得到不同结果，用它证明「读的是表」。"""
        self.hourly(self.yesterday, range(24))  # 240
        self.daily_row(self.yesterday, "777")

        key = S.make_key(S.DIM_DAY, self.yesterday)
        row = S.period_rows(S.DIM_DAY, S.SCOPE_LINE, self.line, [key], self.now)[key]
        self.assertEqual(row.kwh, Decimal("777"))

    def test_上一生产日的行没结算完整时退回现算(self):
        """06:00—06:30 的窗口：上一生产日的日行还是前一天写的残缺值 → 必须现算。"""
        before_settle = B.day_start(self.today) + timedelta(minutes=12)
        y = self.today - timedelta(days=1)
        self.hourly(y, range(24))  # 240
        self.daily_row(y, "100", covered=10)  # 前一天 06:30 那次结算的残缺值

        key = S.make_key(S.DIM_DAY, y)
        row = S.period_rows(S.DIM_DAY, S.SCOPE_LINE, self.line, [key], before_settle)[key]
        self.assertEqual(row.kwh, self.PER * 24)
        self.assertNotEqual(row.kwh, Decimal("100"))

    def test_更早的周期即使残缺也不回退(self):
        """回退只对当前 / 上一个生产日开放 —— 更早的行按结算值交付，避免长序列反复扫小时表。"""
        long_ago = self.today - timedelta(days=3)
        self.hourly(long_ago, range(24))  # 240
        self.daily_row(long_ago, "777", covered=10)

        key = S.make_key(S.DIM_DAY, long_ago)
        row = S.period_rows(S.DIM_DAY, S.SCOPE_LINE, self.line, [key], self.now)[key]
        self.assertEqual(row.kwh, Decimal("777"))

    def test_大屏与后台在当期同样相等(self):
        """当期现算之后，大屏的「当前生产日那一根」必须仍等于后台日粒度序列的同一格。"""
        self.hourly(self.today, range(B.hour_index_at(self.today, self.now)))
        self.daily_row(self.today, "999")  # 谁读汇总表谁就错

        big = build_line(self.line, self.now)["daily30"][-1]
        rng = ranges.usage_range(
            self.today, self.today, granularity="day", scope="all", now=self.now
        )
        admin = next(s["values"] for s in rng["series"] if s["key"] == "A1")[-1]
        self.assertEqual(big["label"], f"{self.today:%m-%d}")
        self.assertEqual(big["kwh"], admin)

    def test_采集命令默认不再刷汇总(self):
        """每天 06:30 的 `summarize --rollup` 才是结算入口；采集命令只出小时数。"""
        opts = collect.Command().create_parser("x", "y").parse_args([])
        self.assertFalse(opts.summarize)
        self.assertFalse(hasattr(opts, "no_summary"))

    def test_每日结算入口存在(self):
        from apps.energy.management.commands import summarize as summarize_cmd

        opts = summarize_cmd.Command().create_parser("x", "y").parse_args(["--rollup"])
        self.assertTrue(opts.rollup)


class GatewayHeartbeatTests(TestCase):
    """v1.4.4：网关「离线」判定必须跟着采集节奏走。

    现场事故：采集节奏是每小时一次（整点后 offset 秒采），心跳间隔天然就是 60 分钟，
    而判定写死 5 分钟 —— 于是网关列表在约 92% 的时间里显示「离线」，
    同一时刻计量点位却全部「在线」（点位判的是 `last_ok`，与心跳无关）。
    更糟的是数据中心那张卡用另一套口径（有过任意一条采集日志即在线），
    同一个「在线网关」两处给出不同答案。
    """

    def setUp(self):
        self.gw = EnergyGateway.objects.create(
            code="GW-HB",
            name="心跳测试网关",
            kind=EnergyGateway.KIND_MODBUS,
            host="10.0.0.1",
            port=8891,
            enabled=True,
            interval_seconds=60,
        )

    def test_阈值按hourly节奏自适应(self):
        """未配置时：hourly → (整点偏移 + 60 分钟) × 1.5，保底 90 分钟。

        v1.5.1 起真实一跳按 offset 算：平均 60 分钟、最坏 61 分钟（3660s），
        阈值必须**大于**最坏一跳，否则正经跑着的网关会周期性闪「离线」。
        """
        def fake_get(key, default=None):
            return 60 if key == "collect.hourly_offset_seconds" else default

        with mock.patch.object(conf, "get", side_effect=fake_get):
            limit = api.gateway_offline_after()
        # (60s 偏移 + 3600s) / 60 = 61 分钟 → ×1.5 = 91.5 分钟（int 截断后 91 分钟）
        self.assertEqual(limit, timedelta(minutes=91))
        self.assertGreater(limit.total_seconds(), 3600 + 60, "阈值必须大于最坏一跳")

    def test_偏移变大时阈值跟着放宽(self):
        """offset 调大 → 一跳变长 → 阈值也要跟着放宽，不然又会误判离线。"""
        def fake_get(key, default=None):
            return 600 if key == "collect.hourly_offset_seconds" else default

        with mock.patch.object(conf, "get", side_effect=fake_get):
            limit = api.gateway_offline_after()
        self.assertGreater(limit.total_seconds(), 3600 + 600)

    def test_阈值可被配置覆盖(self):
        def fake_get(key, default=None):
            return 45 if key == "collect.gateway_offline_minutes" else default

        with mock.patch.object(conf, "get", side_effect=fake_get):
            self.assertEqual(api.gateway_offline_after(), timedelta(minutes=45))

    def test_心跳在一个采集周期内算在线(self):
        """最后心跳 15:04、现在 15:20（差 16 分钟）→ 在线。

        这正是现场那次误判：5 分钟阈值把它判成离线，而链路其实是好的。
        """
        with mock.patch.object(api, "datetime") as dt:
            dt.now.return_value = datetime(2026, 10, 9, 15, 20)
            obj = api.gateway_json(self.gw, last_heartbeat=datetime(2026, 10, 9, 15, 4))
        self.assertEqual(obj["status"], "online")
        self.assertEqual(obj["lastHeartbeat"], "2026-10-09 15:04:00")

    def test_心跳超过阈值算离线(self):
        with mock.patch.object(api, "datetime") as dt:
            dt.now.return_value = datetime(2026, 10, 9, 17, 30)
            obj = api.gateway_json(self.gw, last_heartbeat=datetime(2026, 10, 9, 15, 4))
        self.assertEqual(obj["status"], "offline")

    def test_从没有过心跳算离线(self):
        obj = api.gateway_json(self.gw, last_heartbeat=None)
        self.assertEqual(obj["status"], "offline")
        self.assertEqual(obj["lastHeartbeat"], "")

    def test_数据中心与网关列表用同一个在线集合(self):
        """同一指标只能有一个来源：避免「卡片说 5/5、列表全离线」这类自相矛盾。"""
        EnergyCollectLog.objects.create(
            gateway=self.gw,
            started_at=datetime.now() - timedelta(minutes=16),
            total=1,
            ok_count=1,
            fail_count=0,
        )
        self.assertIn(self.gw.id, api._online_gateway_ids())

        EnergyCollectLog.objects.all().delete()
        EnergyCollectLog.objects.create(
            gateway=self.gw,
            started_at=datetime.now() - timedelta(hours=5),
            total=1,
            ok_count=1,
            fail_count=0,
        )
        self.assertNotIn(self.gw.id, api._online_gateway_ids())


class NewGatewayOnlineTests(TestCase):
    """v1.5.1（B-537）：刚配好的网关「测试连接成功」却一直显示离线。

    现场现象：新增「一期弱电房274-D」（`GW-LORA-1`），点「测试连接」逐点读取成功，
    但网关列表的状态仍是「离线」、最后心跳空白，最长要等约一小时才变过来 ——
    现场自然会反复怀疑设备 / 配置。

    根因：网关在线只看**采集日志**（`EnergyCollectLog`），而那是**整轮**采集才写的，
    节奏是 hourly。新网关在下一轮整点采集之前没有任何日志 → 判离线。
    可这一时刻点位试采分明是成功的（报文都收回来了），网关**确实**是通的。

    修复：把「点位读取成功」也当成网关级心跳，两个信号取并集。

    ⚠ 但**不能**拿 `last_at` 当心跳 —— 试采**失败**也会写它
      （`admin_meter_test` 的失败分支），那等于「一次失败反而证明网关在线」。
      所以只认 `last_ok=True` 的 `last_at`。下面 `test_试采失败不证明在线` 锁住这条。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A9", line_name="九线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-NEW-ONLINE",
            name="新装网关",
            kind=EnergyGateway.KIND_MODBUS,
            host="10.0.0.9",
            port=8888,
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-NEW-01",
            name="新装表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=cls.line,
            gateway=cls.gw,
            slave=11,
            register=0,
            enabled=True,
        )

    def _status(self):
        hb = api._gateway_heartbeats().get(self.gw.id)
        return api.gateway_json(self.gw, point_count=1, last_heartbeat=hb)["status"]

    def _mark_ok(self, at=None):
        self.meter.last_at = at or datetime.now()
        self.meter.last_ok = True
        self.meter.last_error = ""
        self.meter.save(update_fields=["last_at", "last_ok", "last_error"])

    # ── 核心：新网关的在线判定 ─────────────────────────────
    def test_新网关无任何信号时算离线(self):
        """刚建好、还没试采过 → 没有证据说它通，只能显示离线。"""
        self.assertEqual(self._status(), "offline")

    def test_试采成功后立即可见在线而不必等整轮采集(self):
        """这条就是现场反馈的场景：没有任何采集日志，但点位试采成功。"""
        self.assertEqual(EnergyCollectLog.objects.filter(gateway=self.gw).count(), 0)
        self._mark_ok()
        self.assertEqual(self._status(), "online")

    def test_在线集合也包含这类新网关(self):
        """数据中心那张「在线网关」卡片必须与列表页一致（不能一个在线一个离线）。"""
        self._mark_ok()
        self.assertIn(self.gw.id, api._online_gateway_ids())

    def test_试采失败不证明在线(self):
        """试采失败也会写 `last_at`，不能因此判在线 —— 那是把「读不到」当成「通」。

        正是这条区分了「点位级心跳必须带 `last_ok` 条件」，而不是直接取 `Max(last_at)`。
        """
        self.meter.last_at = datetime.now()
        self.meter.last_ok = False
        self.meter.last_error = "无响应"
        self.meter.save(update_fields=["last_at", "last_ok", "last_error"])
        self.assertEqual(self._status(), "offline")
        self.assertNotIn(self.gw.id, api._online_gateway_ids())

    def test_停用点位不算数(self):
        """停用点位不参与采集，它的历史成功不该长期把网关「撑」成在线。"""
        self._mark_ok()
        self.assertEqual(self._status(), "online")
        self.meter.enabled = False
        self.meter.save(update_fields=["enabled"])
        self.assertEqual(self._status(), "offline")

    def test_上次成功超过阈值仍算离线(self):
        """并集只解决「谁更新」，不放松时限：太久没成功照样离线。"""
        self._mark_ok(at=datetime.now() - timedelta(hours=3))
        self.assertEqual(self._status(), "offline")

    def test_采集日志比点位更新时取采集日志(self):
        """两个信号取较新者，任一方新鲜都算在线。"""
        self._mark_ok(at=datetime.now() - timedelta(hours=3))  # 点位陈旧
        EnergyCollectLog.objects.create(
            gateway=self.gw,
            started_at=datetime.now() - timedelta(minutes=5),  # 采集日志新鲜
            total=1,
            ok_count=1,
            fail_count=0,
        )
        self.assertEqual(self._status(), "online")

    def test_网关列表接口直接反映在线(self):
        """走真实接口：这是现场点开页面看到的那条数据。"""
        self._mark_ok()
        res = Client().get("/api/admin/gateways")
        self.assertEqual(res.status_code, 200)
        row = next(r for r in res.json() if r["code"] == "GW-NEW-ONLINE")
        self.assertEqual(row["status"], "online")
        self.assertTrue(row["lastHeartbeat"], "心跳不该是空白")



class ScriptedCollector(BaseCollector):
    """脚本化采集器：按预设序列返回成功 / 失败，用来验证重试**真的发生了**。

    故意继承 `BaseCollector` 而不是 mock 掉整条读流程，是为了让
    `_read_with_retry` 那段真实逻辑参与测试 —— 之前 `_try_read` 直接调 `read_one`，
    把 `retry_times` 静默吞掉（参数传了、重试没发生），mock 掉反而看不出来。
    """

    def __init__(self, gateway, script, **kwargs):
        super().__init__(gateway, **kwargs)
        self.script = list(script) or [True]
        self.calls = 0

    def prepare(self) -> str:
        return ""

    def read_one(self, meter) -> CollectResult:
        ok = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if ok:
            return CollectResult(ok=True, value=Decimal("123.4"), raw="slave=8 addr=1000 regs=04d2")
        return CollectResult(ok=False, error="脚本指定失败")


def scripted_factory(script, captured: dict):
    """造一个替换 `api.build_collector` 的工厂，顺手记下传进来的超时/重试参数。"""

    def factory(gateway, *, timeout_ms=3000, retry_times=2, retry_backoff=0.5):
        captured.update(timeout_ms=timeout_ms, retry_times=retry_times, retry_backoff=retry_backoff)
        return ScriptedCollector(
            gateway, script, timeout_ms=timeout_ms, retry_times=retry_times, retry_backoff=retry_backoff
        )

    return factory


class MeterCurrentTests(TestCase):
    """v1.4.4 新增：读取当前值 `POST /api/admin/meters/{id}/current`。

    这个接口存在的唯一理由是**不落库**。`last_value / last_at / last_ok` 是采集链路的
    健康信号，「仪表读数查询」页排障完全依赖它；随手看一眼当前读数不能把它刷成
    「刚刚成功」—— 否则断讯的表在列表里显示在线，之后谁也说不清是链路恢复了
    还是有人点过按钮。所以下面的断言里，**「什么都没写」和「读数正确」一样重要**。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A7", line_name="七线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-CUR",
            name="读取测试网关",
            kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1",
            port=7,
            timeout_ms=1200,
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-CUR-01",
            name="读取测试表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=cls.line,
            gateway=cls.gw,
            slave=8,
            register=1000,
            registers=2,
            unit="kWh",
        )

    def setUp(self):
        self.captured: dict = {}

    def post(self, payload=None, pk=None):
        body = json.dumps({} if payload is None else payload)
        return Client().post(
            f"/api/admin/meters/{self.meter.id if pk is None else pk}/current",
            data=body,
            content_type="application/json",
        )

    # ── 读数本身 ───────────────────────────────────────────
    def test_返回当前读数与原始报文(self):
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([True], self.captured)):
            res = self.post()
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["value"], 123.4)
        self.assertEqual(body["raw"], "slave=8 addr=1000 regs=04d2")
        self.assertEqual(body["unit"], "kWh")
        self.assertEqual(body["meter"], "E-CUR-01")
        self.assertEqual(body["gatewayCode"], "GW-CUR")
        self.assertIn("从站 8", body["address"])
        self.assertGreaterEqual(body["durationMs"], 0)

    def test_失败时如实给错误而不是500(self):
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([False], self.captured)):
            res = self.post()
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["ok"])
        self.assertIsNone(body["value"])
        self.assertEqual(body["error"], "脚本指定失败")

    def test_采集器抛异常也返回200并写清原因(self):
        boom = mock.Mock(side_effect=RuntimeError("设备爆炸了"))
        with mock.patch.object(api, "build_collector", boom):
            res = self.post()
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["ok"])
        self.assertIn("RuntimeError", body["error"])
        self.assertIn("设备爆炸了", body["error"])

    # ── 不落库（本接口的核心承诺）──────────────────────────
    def test_读取当前值不写任何表字段(self):
        self.meter.last_value = Decimal("100.0")
        self.meter.last_at = datetime(2026, 10, 9, 15, 4, 0)
        self.meter.last_ok = True
        self.meter.last_error = ""
        self.meter.save(update_fields=["last_value", "last_at", "last_ok", "last_error"])
        before = EnergyMeter.objects.get(pk=self.meter.pk)
        snapshot = (before.last_value, before.last_at, before.last_ok, before.last_error, before.updated_at)
        raw_before = EnergyRaw.objects.count()
        logs_before = EnergyCollectLog.objects.count()

        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([True], self.captured)):
            res = self.post()

        self.assertTrue(res.json()["ok"])
        self.assertFalse(res.json()["persisted"])

        after = EnergyMeter.objects.get(pk=self.meter.pk)
        self.assertEqual(
            (after.last_value, after.last_at, after.last_ok, after.last_error, after.updated_at),
            snapshot,
            "读取当前值不得更新点位的最近读数 / 最近状态",
        )
        self.assertEqual(EnergyRaw.objects.count(), raw_before, "读取当前值不得写入 energy_raw")
        self.assertEqual(EnergyCollectLog.objects.count(), logs_before, "读取当前值不得写采集日志")

    def test_读取失败同样不落库(self):
        """失败也不能把 last_ok 改成 False / last_error 写上 —— 那同样是留痕。"""
        self.meter.last_ok = True
        self.meter.last_error = ""
        self.meter.save(update_fields=["last_ok", "last_error"])

        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([False], self.captured)):
            self.post()

        after = EnergyMeter.objects.get(pk=self.meter.pk)
        self.assertTrue(after.last_ok)
        self.assertEqual(after.last_error, "")

    # ── 超时与重试 ─────────────────────────────────────────
    def test_失败会按retryTimes重试并最终成功(self):
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([False, True], self.captured)):
            res = self.post({"retryTimes": 1})
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["attempts"], 2, "第一次失败后应重试一次再成功")

    def test_重试用尽才报失败(self):
        factory_calls: list[ScriptedCollector] = []

        def factory(gateway, *, timeout_ms=3000, retry_times=2, retry_backoff=0.5):
            inst = ScriptedCollector(
                gateway, [False], timeout_ms=timeout_ms, retry_times=retry_times, retry_backoff=retry_backoff
            )
            factory_calls.append(inst)
            return inst

        with mock.patch.object(api, "build_collector", side_effect=factory):
            res = self.post({"retryTimes": 2})

        body = res.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["attempts"], 3, "retryTimes=2 → 总共尝试 3 次")
        self.assertEqual(factory_calls[0].calls, 3)

    def test_未指定时用网关超时与配置重试次数(self):
        with mock.patch.object(conf, "get", side_effect=lambda k, d=None: 3 if k == "collect.retry_times" else d):
            with mock.patch.object(api, "build_collector", side_effect=scripted_factory([True], self.captured)):
                res = self.post()
        # 网关自己配了 1200ms，优先于全局默认
        self.assertEqual(self.captured["timeout_ms"], 1200)
        self.assertEqual(self.captured["retry_times"], 3)
        self.assertEqual(res.json()["timeoutMs"], 1200)
        self.assertEqual(res.json()["retryTimes"], 3)

    def test_请求给的值会被裁剪到安全区间(self):
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([True], self.captured)):
            res = self.post({"timeoutMs": 99999, "retryTimes": 99})
        body = res.json()
        # 最坏耗时 = 超时 ×(1+重试) 必须留在一次 HTTP 请求能承受的范围内
        self.assertEqual(body["timeoutMs"], 10000)
        self.assertEqual(body["retryTimes"], 5)
        self.assertEqual(self.captured["timeout_ms"], 10000)
        self.assertEqual(self.captured["retry_times"], 5)

    def test_非法数值退回默认而不是500(self):
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([True], self.captured)):
            res = self.post({"timeoutMs": "abc", "retryTimes": None})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.captured["timeout_ms"], 1200)

    # ── 其它 ───────────────────────────────────────────────
    def test_停用的点位也允许读取(self):
        """停用表往往正是要排障的那块，读一眼不该被拦住（不落库所以没有副作用）。"""
        meter = EnergyMeter.objects.create(
            code="E-CUR-OFF",
            name="停用测试表",
            energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE,
            line=self.line,
            gateway=self.gw,
            slave=9,
            register=1000,
            unit="kWh",
            enabled=False,
        )
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([True], self.captured)):
            res = self.post(pk=meter.id)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["enabled"])
        self.assertTrue(res.json()["ok"])

    def test_计量点不存在返回404(self):
        res = self.post(pk=999999)
        self.assertEqual(res.status_code, 404)

    def test_试采路径同样走了重试(self):
        """`_try_read` 曾经直接调 `read_one`，把重试静默吞掉（v1.4.4 修）。

        这里锁住「测试连接 / 试采」共用的那条路径：传了 retry_times 就必须真的重试。
        """
        with mock.patch.object(api, "build_collector", side_effect=scripted_factory([False, True], self.captured)):
            result = api._try_read(self.gw, [self.meter], timeout_ms=900, retry_times=1)
        self.assertTrue(result["items"][0]["ok"])
        self.assertEqual(result["items"][0]["attempts"], 2)
        self.assertEqual(self.captured["timeout_ms"], 900)


class GatewayFieldContractTests(TestCase):
    """v1.5.1（B-535）：网关字段名前后端不一致，IP 被**静默丢弃**。

    现场现象：后台新增串口服务器网关，**端口写进去了、IP 那一格永远是空的**。
    根因是前端提交 `ip`（那一列就叫「IP 地址」），而模型字段叫 `host`，
    别名表 `GATEWAY_ALIAS` 漏了 `ip → host`；`_apply()` 对认不出的字段
    **不报错、不告警，直接跳过** —— 接口照样返回 201，所以现场只会以为
    「是不是我 IP 填错了」，而实际上值在接口层就被扔了。

    这组测试锁住两件事：
      ① `ip` 必须能落进 `host`（写入路径）；
      ② 前端能提交的每个字段都必须有去处（防止下一次字段名漂移再静默丢）。
    """

    def setUp(self):
        self.client = Client()

    def post(self, payload):
        return self.client.post(
            "/api/admin/gateways", data=json.dumps(payload), content_type="application/json"
        )

    def base_payload(self, **over):
        payload = {
            "code": "GW-CONTRACT",
            "name": "契约测试网关",
            "kind": EnergyGateway.KIND_MODBUS,
            "ip": "10.9.9.9",
            "port": 8899,
            "baseUrl": "",
            "timeoutMs": 1500,
            "intervalSeconds": 60,
            "enabled": True,
            "remark": "",
        }
        payload.update(over)
        return payload

    # ── 写入路径 ───────────────────────────────────────────
    def test_新增网关的ip能落库(self):
        """这条断言直接对应现场现象：曾经 ip 进库后是空串。"""
        res = self.post(self.base_payload())
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["ip"], "10.9.9.9")
        self.assertEqual(EnergyGateway.objects.get(code="GW-CONTRACT").host, "10.9.9.9")

    def test_新增网关的endpoint由ip与端口拼出(self):
        """端点是日志与「测试连接」用的地址，IP 丢了它就成了「:8899」。"""
        res = self.post(self.base_payload())
        self.assertEqual(res.json()["endpoint"], "10.9.9.9:8899")

    def test_修改网关时ip同样生效(self):
        gw = EnergyGateway.objects.create(
            code="GW-CONTRACT", name="契约测试网关", kind=EnergyGateway.KIND_MODBUS,
            host="1.1.1.1", port=1,
        )
        res = self.client.put(
            f"/api/admin/gateways/{gw.id}",
            data=json.dumps(self.base_payload(ip="2.2.2.2", port=2222)),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        gw.refresh_from_db()
        self.assertEqual(gw.host, "2.2.2.2")
        self.assertEqual(gw.port, 2222)

    def test_HTTP类型网关的接口根地址不受影响(self):
        """顺带确认 baseUrl 这条别名没被 ip 的修复带坏。"""
        res = self.post(
            self.base_payload(
                kind=EnergyGateway.KIND_HTTP, ip="", baseUrl="http://47.111.74.100:8980"
            )
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["baseUrl"], "http://47.111.74.100:8980")

    # ── 契约自检 ───────────────────────────────────────────
    def test_前端字段都有去处(self):
        """前端能提交的字段，必须每一个都能落到模型字段上（空列表 = 契约完好）。"""
        self.assertEqual(api.assert_alias_covers_frontend(), [])

    def test_自检能抓出漏登记的别名(self):
        """自检本身要有效：故意摘掉 ip 的映射，必须能报出来。

        没有这条，「自检永远返回空列表」和「契约真的完好」看起来一模一样。
        """
        broken = {k: v for k, v in api.GATEWAY_ALIAS.items() if k != "ip"}
        with mock.patch.object(api, "GATEWAY_ALIAS", broken):
            missing = api.assert_alias_covers_frontend()
        self.assertIn("gateway.ip → ip", missing)


class MeterSaveValidationTests(TestCase):
    """v1.5.1（B-536）：新增计量点带空 `installDate` 直接 HTTP 500。

    现场现象：新增「车间总表」「辅机」报 500。看起来像是这两类点位的问题，
    其实是**所有**点位 —— 前端表单的 `installDate` 默认就是空串 `""`，
    而 `_save_meter()` 把它原样塞给 `DateField`，Django 对空串抛 ValidationError
    （它只认 `None` 或不带这个键），未被捕获 → 500。

    与 scope / role 完全无关：只要表单带着 `installDate` 来就必炸，
    所以现场会觉得「加车间总表就报错」，而加电表时可能没细看表单。
    """

    def setUp(self):
        self.client = Client()
        self.line = ProductionLine.objects.create(line_code="A8", line_name="八线")
        self.gw = EnergyGateway.objects.create(
            code="GW-VAL", name="校验测试网关", kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1", port=1,
        )

    def post(self, payload):
        return self.client.post(
            "/api/admin/meters", data=json.dumps(payload), content_type="application/json"
        )

    def base_payload(self, **over):
        payload = {
            "code": "M-VAL-01",
            "name": "校验测试点位",
            "kind": EnergyType.ELECTRIC.lower() if False else "elec",
            "scope": "line",
            "role": "line",
            "lineCode": "A8",
            "gatewayId": self.gw.id,
            "slave": 1,
            "register": 1000,
            "registers": 2,
            "factor": 0.1,
            "unit": "kWh",
            "installDate": "",
        }
        payload.update(over)
        return payload

    # ── 现场两条报错路径 ────────────────────────────────────
    def test_车间总表带空安装日期能新增(self):
        """现场报错场景①：车间总表（scope=workshop, role=total）。"""
        res = self.post(
            self.base_payload(code="W-VAL-01", name="校验车间总表", kind="water",
                              scope="workshop", role="total", lineCode="", unit="t")
        )
        self.assertEqual(res.status_code, 201, res.content.decode("utf-8", "replace")[:300])
        meter = EnergyMeter.objects.get(code="W-VAL-01")
        self.assertIsNone(meter.install_date)
        self.assertEqual(meter.scope, EnergyMeter.SCOPE_WORKSHOP)
        # 车间总表挂车间节点（v1.5.2 起每车间一条，编码 WS-CARB），不是留空
        self.assertIsNotNone(meter.line)
        self.assertTrue(meter.line.is_workshop)

    def test_辅机带空安装日期能新增(self):
        """现场报错场景②：辅机（role=aux）。"""
        res = self.post(self.base_payload(code="E-VAL-AUX", name="校验辅机", role="aux"))
        self.assertEqual(res.status_code, 201, res.content.decode("utf-8", "replace")[:300])
        self.assertIsNone(EnergyMeter.objects.get(code="E-VAL-AUX").install_date)

    def test_空串与不带该键等价(self):
        """「没填」的两种表达（空串 / 不传）必须落成同一个结果：NULL。"""
        no_key = self.base_payload(code="M-VAL-A", name="不传日期")
        no_key.pop("installDate")
        self.assertEqual(self.post(no_key).status_code, 201)

        empty = self.base_payload(code="M-VAL-B", name="空串日期", installDate="")
        self.assertEqual(self.post(empty).status_code, 201)

        self.assertEqual(
            EnergyMeter.objects.get(code="M-VAL-A").install_date,
            EnergyMeter.objects.get(code="M-VAL-B").install_date,
        )

    def test_合法安装日期正常落库(self):
        res = self.post(self.base_payload(code="M-VAL-C", installDate="2026-03-15"))
        self.assertEqual(res.status_code, 201)
        self.assertEqual(str(EnergyMeter.objects.get(code="M-VAL-C").install_date), "2026-03-15")

    # ── 错误必须是 400 带原因，不能是 500 ──────────────────
    def test_非法安装日期返回400而不是500(self):
        res = self.post(self.base_payload(code="M-VAL-D", installDate="2026/13/45"))
        self.assertEqual(res.status_code, 400)
        self.assertIn("安装日期", res.json()["detail"])

    def test_更新时也接受空安装日期(self):
        meter = EnergyMeter.objects.create(
            code="M-VAL-E", name="更新测试", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=self.gw,
            slave=2, register=1000, install_date=datetime(2026, 1, 1).date(),
        )
        res = self.client.put(
            f"/api/admin/meters/{meter.id}",
            data=json.dumps(self.base_payload(code="M-VAL-E", name="更新测试", installDate="")),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content.decode("utf-8", "replace")[:300])
        meter.refresh_from_db()
        self.assertIsNone(meter.install_date)

    def test_模型校验失败转成400而不是500(self):
        """`_save_meter` 里 Django 的 ValidationError 必须被接住转成 400。

        触发方式：`_save_meter` 只归一无日期的**字符串**，若调用方直接塞一个
        非法类型的日期对象（这里用 `datetime` 冒充），`DateField.to_python()`
        就会抛 ValidationError。这条走的是与「安装日期格式不对」不同的分支 ——
        它在 `m.save()` 里抛出，正是原先漏成 500 的那条路。
        """
        from django.core.exceptions import ValidationError as DjangoValidationError

        meter = EnergyMeter.objects.create(
            code="M-VAL-F", name="模型校验", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=self.gw,
            slave=5, register=1000,
        )
        err = DjangoValidationError({"install_date": ["日期不合法"]})
        with mock.patch.object(EnergyMeter, "save", side_effect=err):
            with self.assertRaises(ValueError) as ctx:
                api._save_meter(meter, {"name": "模型校验"})
        self.assertIn("字段校验未通过", str(ctx.exception))
        self.assertIn("install_date", str(ctx.exception))

    def test_倍率写入正确而不是被默认值顶掉(self):
        """v1.5.1（B-535 同源）：前端叫 `factor`、模型叫 `scale`，别名漏登记时
        倍率会被**静默改成默认 1** —— 界面照样保存成功，读数却差一个量级。"""
        res = self.post(self.base_payload(code="M-VAL-G", factor=0.5))
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["factor"], 0.5)
        self.assertEqual(EnergyMeter.objects.get(code="M-VAL-G").scale, Decimal("0.5"))


class WorkshopHierarchyTests(TestCase):
    """v1.5.2：车间→用能类型→设备 三级筛选 + 多车间树。

    这一族修的坑都属同一类：**两份数字各用一条规则，于是对不上**。
    现场核对时第一个结论必然是「系统算错了」，真正的病因反被淹掉。
    """

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        assert cls.ws is not None, "测试库缺少车间节点 —— 检查迁移 0009"
        cls.line = ProductionLine.objects.create(
            line_code="A1", line_name="一线", node_type=ProductionLine.NODE_LINE,
            line_type=ProductionLine.TYPE_LINE, parent=cls.ws,
        )
        cls.aux = ProductionLine.objects.create(
            line_code="AUX-AIR", line_name="辅机单元", node_type=ProductionLine.NODE_AUX,
            line_type=ProductionLine.TYPE_LINE, parent=cls.ws,
        )

    def test_多车间树_节点分类与过滤(self):
        """workshop / line / aux 三类必须各归其位：靠 node_type 而不是 line_type。"""
        self.assertTrue(self.ws.is_workshop)
        self.assertTrue(self.line.is_line)
        self.assertTrue(self.aux.is_aux)
        # 产线查询不能把车间行或辅机行混进来
        self.assertIn(self.line, list(ProductionLine.lines_qs()))
        self.assertNotIn(self.ws, list(ProductionLine.lines_qs()))
        self.assertNotIn(self.aux, list(ProductionLine.lines_qs()))

    def test_车间电力口径含产线与辅机(self):
        """车间电合计 = 本车间产线电表 + 本车间辅机类电表（v1.5.2 口径变更）。"""
        gw = EnergyGateway.objects.create(
            code="GW-H", name="层级测试", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        EnergyMeter.objects.create(
            code="E-H-LINE", name="一线表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        EnergyMeter.objects.create(
            code="E-H-AUX", name="辅机表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.aux, gateway=gw,
            slave=2, register=1000, usage_type="辅机用电", device_name="高压机",
        )
        codes = [m.code for m in ranges._workshop_meters()]
        # 辅机节点下的表也要进来（旧实现只认产线表，会把辅机漏掉）
        self.assertIn("E-H-LINE", codes)
        self.assertIn("E-H-AUX", codes)

    def test_三级筛选按维度取点(self):
        """workshop / usage_type / node_code 逐级收窄，任一级不传即不限。"""
        gw = EnergyGateway.objects.create(
            code="GW-H2", name="维度测试", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        EnergyMeter.objects.create(
            code="E-H2-LINE", name="一线表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        EnergyMeter.objects.create(
            code="E-H2-AUX", name="辅机表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.aux, gateway=gw,
            slave=2, register=1000, usage_type="辅机用电", device_name="高压机",
        )
        # 车间级：两块都取到
        self.assertEqual(len(ranges.meters_of(workshop="WS-CARB")), 2)
        # 按用能类型收窄
        self.assertEqual(
            [m.code for m in ranges.meters_of(usage_type="辅机用电")], ["E-H2-AUX"]
        )
        # 按节点收窄
        self.assertEqual([m.code for m in ranges.meters_of(node_code="A1")], ["E-H2-LINE"])

    def test_已接入的表缺采时合计为空而不是偏小值(self):
        """★ 核心不变量（加了未接入豁免后**依然成立**）：接入过的表缺采 → 合计必须为空。

        修这个函数前，totals 用 `Sum(consumption)`（有几块算几块），而序列用
        `_hour_matrix`（全表可信才算）—— 于是出现「图表全空、合计 16000 kWh」，
        用户只能得出「系统算错了」。

        ⚠ m2 在前一天出过可信值 = 已接入，本区间却缺采 → 这是真故障，必须继续
          否决整格。「豁免未接入的表」绝不能顺手把缺采也放过去，否则又回到偏小
          的部分和 —— 这条测试存在的意义就是卡住这个边界。
        """
        gw = EnergyGateway.objects.create(
            code="GW-I", name="一致性", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        m1 = EnergyMeter.objects.create(
            code="E-I-1", name="表1", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电",
        )
        m2 = EnergyMeter.objects.create(
            code="E-I-2", name="表2", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=2, register=1000, usage_type="生产线用电",
        )
        day = datetime(2026, 9, 20).date()
        # m2 前一天正常出过数 —— 它是「已接入」的表，因此有否决权
        EnergyHourly.objects.create(
            meter=m2, line=self.line, energy_type=m2.energy_type,
            stat_date=datetime(2026, 9, 19).date(), stat_hour=8,
            consumption=Decimal("7.0"), quality=EnergyHourly.Q_OK,
        )
        # 只给 m1 数据、m2 整天空缺 → 严格口径下合计必须为空
        # ⚠ energy_hourly 的 line / energy_type 是必填外键（不是从 meter 反推的），
        #   漏传会直接 IntegrityError: Column 'line_id' cannot be null
        for h in range(0, 5):
            EnergyHourly.objects.create(
                meter=m1, line=self.line, energy_type=m1.energy_type,
                stat_date=day, stat_hour=h,
                consumption=Decimal("10.0"), quality=EnergyHourly.Q_OK,
            )
        data = ranges.usage_range(
            day, day, granularity="hour", scope="workshop", kind="elec",
            workshop="WS-CARB", node_code="A1",
        )
        vals = [v for v in data["series"][0]["values"] if v is not None]
        self.assertIsNone(
            data["totals"]["kwh"], "已接入的表缺采时合计必须是 None，不能是偏小的部分和"
        )
        self.assertEqual(vals, [], "缺采时序列也应全空（口径一致）")
        cov = data["coverage"]
        self.assertEqual(cov["missing"], ["E-I-2"], "缺采的表要报进 missing")
        self.assertEqual(cov["unconnected"], [], "它已接入，不该被归成未接入")

    def test_从未接入的表不否决同组其它表(self):
        """★ 新增不变量：登记了但从未出过可信值的表没有否决权。

        现场真实形态：车间进水总表登记了却还没接线 / 还没给 token，
        aggregate 每小时给它写一行 missing。旧口径下这块表让所在组永久全 None ——
        水没有数，一旦与电混进同一组（三级筛选未带 kind）电和汽也一起没有。

        新口径把它排除出参采集合，如实记进 coverage.unconnected，
        由告警引擎单独报「未接入」，而不是让它污染数字。
        """
        gw = EnergyGateway.objects.create(
            code="GW-K", name="未接入", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        m1 = EnergyMeter.objects.create(
            code="E-K-1", name="在跑的表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电",
        )
        EnergyMeter.objects.create(
            code="E-K-2", name="还没接线的表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=2, register=1000, usage_type="生产线用电",
        )
        day = datetime(2026, 9, 20).date()
        # 喂满整天 24 格：hour 粒度会生成 24 个桶，只喂几小时的话剩下的格子
        # 按严格口径就是「已接入却缺采」→ 合计必须 None（那是正确行为，
        # 会让本测试在验证一件根本没发生的事）
        for h in range(24):
            EnergyHourly.objects.create(
                meter=m1, line=self.line, energy_type=m1.energy_type,
                stat_date=day, stat_hour=h,
                consumption=Decimal("10.0"), quality=EnergyHourly.Q_OK,
            )
        data = ranges.usage_range(
            day, day, granularity="hour", scope="workshop", kind="elec",
            workshop="WS-CARB", node_code="A1",
        )
        vals = data["series"][0]["values"]
        self.assertEqual(
            [v for v in vals if v is not None], [10.0] * 24,
            "未接入的表不该否决在跑的表",
        )
        self.assertEqual(data["totals"]["kwh"], 240.0, "合计 = 已接入表的和")
        cov = data["coverage"]
        self.assertEqual(cov["unconnected"], ["E-K-2"], "未接入要能单独报出来")
        self.assertEqual(cov["missing"], [])
        self.assertEqual(cov["connected"], 1)

    def test_中途接入的表不倒退否决历史(self):
        """只从「首次出可信值」那一格起参与合计。

        否则新装一块表会让上周的图表整体倒退成空值 —— 现场一定会当成
        「系统把历史数据弄丢了」。
        """
        gw = EnergyGateway.objects.create(
            code="GW-N", name="中途接入", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        m1 = EnergyMeter.objects.create(
            code="E-N-1", name="老表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电",
        )
        m2 = EnergyMeter.objects.create(
            code="E-N-2", name="新装表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=2, register=1000, usage_type="生产线用电",
        )
        day = datetime(2026, 9, 20).date()
        for h in range(24):
            EnergyHourly.objects.create(
                meter=m1, line=self.line, energy_type=m1.energy_type,
                stat_date=day, stat_hour=h,
                consumption=Decimal("10.0"), quality=EnergyHourly.Q_OK,
            )
        # m2 从第 3 小时起才接入（其余格子没有它的行）
        for h in range(3, 24):
            EnergyHourly.objects.create(
                meter=m2, line=self.line, energy_type=m2.energy_type,
                stat_date=day, stat_hour=h,
                consumption=Decimal("5.0"), quality=EnergyHourly.Q_OK,
            )
        data = ranges.usage_range(
            day, day, granularity="hour", scope="workshop", kind="elec",
            workshop="WS-CARB", node_code="A1",
        )
        vals = data["series"][0]["values"]
        self.assertEqual(vals[:3], [10.0] * 3, "m2 接入前的格子不该被它否决")
        self.assertEqual(vals[3:], [15.0] * 21, "接入后两块表一起算")
        self.assertEqual(data["totals"]["kwh"], 30.0 + 15.0 * 21, "合计含两段")

    def test_水未接入不连坐电与汽(self):
        """★ 跨能源类型必须互不否决：三级筛选未带 kind 时最易爆发。

        `meters_of` 不传 kind 时是「不限类型」的，旧实现把电表 + 水表 + 汽表
        丢进同一个「全员可信才算数」的矩阵 —— 一块没接的水表能让电也整段变 None，
        而且序列单位还跟着 `focus_meters[0].unit` 串成 m³。
        """
        gw = EnergyGateway.objects.create(
            code="GW-M", name="混组", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        em = EnergyMeter.objects.create(
            code="E-M-1", name="电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        EnergyMeter.objects.create(
            code="W-M-1", name="水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=self.ws, gateway=gw,
            slave=2, register=1000, unit="m\u00b3", usage_type="车间进水", device_name="生产线",
        )
        day = datetime(2026, 9, 20).date()
        for h in range(24):
            EnergyHourly.objects.create(
                meter=em, line=self.line, energy_type=em.energy_type,
                stat_date=day, stat_hour=h,
                consumption=Decimal("10.0"), quality=EnergyHourly.Q_OK,
            )
        # 只按设备筛、不带 kind → 电与水会同时进焦点集合
        data = ranges.usage_range(
            day, day, granularity="hour", scope="all", device="生产线"
        )
        by_unit = {s["unit"]: s for s in data["series"]}
        self.assertIn("kWh", by_unit, "电表应单独成一条序列")
        self.assertEqual(
            [v for v in by_unit["kWh"]["values"] if v is not None], [10.0] * 24,
            "水未接入不该把电抹空",
        )
        self.assertEqual(data["totals"]["kwh"], 240.0)
        self.assertIn("m\u00b3", by_unit, "水也要有自己的序列，而不是混进电的组")
        self.assertTrue(
            all(v is None for v in by_unit["m\u00b3"]["values"]), "水仍未接入 → 一律 None"
        )
        self.assertEqual(data["totals"]["waterT"], None)

    def test_电量统一三位小数_与大屏同源(self):
        """B-524 同族 + v1.8.5：电量统一 3 位小数，大屏与后台一致。"""
        self.assertEqual(ranges.round_kwh(Decimal("24.8123")), 24.812)
        self.assertEqual(ranges.round_kwh(Decimal("1234.5678")), 1234.568)
        self.assertIsNone(ranges.round_kwh(None))

    def test_水汽不给kwh字段_避免量纲错误(self):
        """水/汽焦点通道不能把 m³ / t 塞进 kwh 字段（量纲会错）。"""
        gw = EnergyGateway.objects.create(
            code="GW-J", name="水汽", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        wtype = etype(EnergyType.WATER)
        EnergyMeter.objects.create(
            code="W-J-1", name="水表", energy_type=wtype,
            scope=EnergyMeter.SCOPE_WORKSHOP, line=self.ws, gateway=gw,
            slave=1, register=68, unit="m\u00b3",
            usage_type="车间进水", device_name="进水总表",
        )
        day = datetime(2026, 9, 20).date()
        data = ranges.usage_range(
            day, day, granularity="hour", scope="all", kind="water", workshop="WS-CARB"
        )
        self.assertIsNone(data["totals"]["kwh"], "水表没有 kWh 概念，不能填进 kwh")
        self.assertEqual(data["series"][0]["unit"], "m\u00b3")

    def test_合计与序列逐格对齐(self):
        """`_range_total_kwh` 必须用与图表同一批桶，否则会多带一格。"""
        gw = EnergyGateway.objects.create(
            code="GW-K", name="桶对齐", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        m = EnergyMeter.objects.create(
            code="E-K-1", name="表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电",
        )
        day = datetime(2026, 9, 20).date()
        for h in range(24):
            EnergyHourly.objects.create(
                meter=m, line=self.line, energy_type=m.energy_type,
                stat_date=day, stat_hour=h,
                consumption=Decimal("100.0"), quality=EnergyHourly.Q_OK,
            )
        data = ranges.usage_range(
            day, day, granularity="hour", scope="workshop", kind="elec",
            workshop="WS-CARB", node_code="A1",
        )
        vals = [v for v in data["series"][0]["values"] if v is not None]
        self.assertEqual(len(vals), data["bucketCount"], "序列与桶数必须一致")
        self.assertAlmostEqual(sum(vals), data["totals"]["kwh"], places=1)
    def test_漏写单位的点位按能源类型推导(self):
        """★ B-538：`unit` 漏写时**按能源类型推**，绝不静默兜成 kWh。

        这是 B-535 同族的坑：单位不参与任何计算，采集 / 聚合 / 汇总一路跑通、
        不报一个错，只有界面把 380 吨水标成 380 kWh —— 现场核对时的表现是
        「数字对不上」，而不是「配置写错了」，排查方向一开始就是歪的。
        """
        self.assertEqual(registry._unit_for(etype(EnergyType.WATER), None), "m\u00b3")
        self.assertEqual(registry._unit_for(etype(EnergyType.STEAM), None), "t")
        self.assertEqual(registry._unit_for(etype(EnergyType.ELECTRIC), None), "kWh")
        # 配置里明确写了就以配置为准（现场可能用 m3 / 吨 等写法）
        self.assertEqual(registry._unit_for(etype(EnergyType.WATER), "m3"), "m3")
        self.assertEqual(registry._unit_for(etype(EnergyType.WATER), "  "), "m\u00b3")

    def test_后台新增水表不填单位也不给kwh(self):
        """同一坑的第二条路径：后台表单没填单位 → 走 `_save_meter` 的兜底。"""
        gw = EnergyGateway.objects.create(
            code="GW-U", name="单位兜底", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        m = api._save_meter(None, {
            "code": "W-U-1", "name": "水表", "kind": "water",
            "gatewayId": gw.id, "slave": 1, "register": 1000,
            "lineCode": self.ws.line_code,
        })
        self.assertEqual(m.unit, "m\u00b3", "水表没填单位时必须推成 m³，不能是默认的 kWh")
    def test_三级筛选参数驼峰下划线都认(self):
        """★ B-539：`usageType` 与 `usage_type` 必须等价，认不出的参数不许静默忽略。

        前端发驼峰、脚本/手敲习惯下划线。旧代码只读下划线，于是手敲的那份
        被**静默丢掉**、整条链路退化成「车间全量」——界面照样出数，
        只是口径从 13 块表变成 31 块表，比报错更难发现。
        """
        from django.test import Client
        gw = EnergyGateway.objects.create(
            code="GW-P", name="参数", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=1
        )
        EnergyMeter.objects.create(
            code="E-P-1", name="一线表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=gw,
            slave=1, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        c = Client()
        day = "2026-09-20"
        camel = c.get("/api/energy/range", {
            "kind": "elec", "workshop": "WS-CARB", "usageType": "生产线用电",
            "granularity": "hour", "date": day,
        }).json()
        snake = c.get("/api/energy/range", {
            "kind": "elec", "workshop": "WS-CARB", "usage_type": "生产线用电",
            "granularity": "hour", "date": day,
        }).json()
        self.assertEqual(camel["meterCount"], 1, "usageType 被忽略时会退化成车间全量")
        self.assertEqual(snake["meterCount"], 1)
        self.assertEqual(camel["series"][0]["name"], snake["series"][0]["name"])

    def test_非法日期返回400而不是500(self):
        """★ B-540：`parse_date` 对**越界**日期抛 ValueError，不能漏成 500。

        Django 的 parse_date 只在格式错（"abc"）时返回 None；`2026-13-99`
        这种「格式对、数值越界」直接抛 ValueError。旧代码只判 None，
        越界日期未捕获 → HTTP 500，界面只看到「服务器错误」，
        拿不到「到底哪一格填错了」。
        """
        from django.test import Client
        c = Client()
        res = c.get("/api/energy/range", {"kind": "elec", "date": "2026-13-99"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("date", res.json()["detail"])

class MeterNodeOptionTests(TestCase):
    """v1.5.2（B-541）：计量点「所属节点」下拉必须覆盖产线与辅助计量单元。

    现场现象：新增辅机 / 调配点位时，「所属产线」下拉**只有 A1—A6 六条产线**，
    选不到归属 —— 因为那三类电表挂在 aux 节点（辅机 / 调配 / 瓶胚）上，不挂产线。

    根因：前端把选项**写死**成 ['A1'...'A6']，而不是读组织节点。
    修复后前端改为读 `admin/lines`，因此该接口必须如实返回：
      · `nodeType`   —— 前端靠它把节点分成「产线」与「辅助计量单元」两组；
      · `parentCode` —— 节点归属哪个车间。
    另外 `workshop` 原本写死 "灌装车间"，多车间下是错的标注，一并锁住。
    """

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="A9", line_name="九线",
            node_type=ProductionLine.NODE_LINE, line_type=ProductionLine.TYPE_LINE,
            parent=cls.ws,
        )
        cls.aux = ProductionLine.objects.create(
            line_code="AUX-A9", line_name="九线辅机",
            node_type=ProductionLine.NODE_AUX, line_type=ProductionLine.TYPE_LINE,
            parent=cls.ws,
        )

    def _rows(self):
        res = Client().get("/api/admin/lines", {"pageSize": 200})
        self.assertEqual(res.status_code, 200)
        return {r["code"]: r for r in res.json()["list"]}

    def test_接口返回节点类型与父车间(self):
        rows = self._rows()
        self.assertEqual(rows["A9"]["nodeType"], ProductionLine.NODE_LINE)
        self.assertEqual(rows["A9"]["parentCode"], self.ws.line_code)
        self.assertEqual(rows["AUX-A9"]["nodeType"], ProductionLine.NODE_AUX)
        self.assertEqual(rows["AUX-A9"]["parentCode"], self.ws.line_code)
        # 车间节点自身：nodeType=workshop 且没有父节点
        self.assertEqual(rows[self.ws.line_code]["nodeType"], ProductionLine.NODE_WORKSHOP)
        self.assertIsNone(rows[self.ws.line_code]["parentCode"])

    def test_辅机节点必须出现在列表里(self):
        """接口若把 aux 过滤掉，前端下拉里就永远选不到辅机归属。"""
        codes = self._rows().keys()
        self.assertIn("AUX-A9", codes)
        self.assertIn("A9", codes)

    def test_所属车间按父节点实测而不是写死灌装车间(self):
        """多车间下把 workshop 写死成「灌装车间」是**错误标注**（旧代码如此）。"""
        rows = self._rows()
        self.assertEqual(rows["A9"]["workshop"], self.ws.line_name)
        self.assertNotEqual(rows["A9"]["workshop"], "灌装车间")


class GatewayTestEvidenceTests(TestCase):
    """v1.5.2（B-542）：网关「测试连接」的结果必须落成证据，失败要判离线。

    现场现象：点「测试连接」失败后，列表里的状态**仍是「在线」**，
    与眼前看到的结果正好相反，最长拖到旧心跳过期（约 91 分钟）。

    根因两层：
      ① `admin_gateway_test` 是**纯只读**，测试结果不落库，状态只由心跳推导；
         而心跳只能证明「这一刻通」，无法证明「不通」。
      ② `_gateway_last_heartbeat` 取「任意一条日志」的时间 ——
         整轮**全失败**的采集同样刷新心跳，彻底连不上的网关永远显示在线。

    修复：成功写 `last_ok_at`、失败写 `last_fail_at`；判定改为**最新证据优先**，
    并且只有 `ok_count > 0` 的采集日志才算心跳。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A8", line_name="八线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-EV", name="证据测试网关",
            kind=EnergyGateway.KIND_MODBUS, host="10.0.0.8", port=8888,
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-EV-01", name="八线表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw,
            slave=1, register=1000, enabled=True,
        )

    # ── 工具 ───────────────────────────────────────────────
    def _fresh_heartbeat(self, minutes_ago=1):
        """造一个「刚成功过」的点位信号（网关此刻确实通）。"""
        self.meter.last_at = datetime.now() - timedelta(minutes=minutes_ago)
        self.meter.last_ok = True
        self.meter.last_error = ""
        self.meter.save(update_fields=["last_at", "last_ok", "last_error"])

    def _status(self):
        self.gw.refresh_from_db()
        hb = api._gateway_heartbeats().get(self.gw.id)
        fails = api._gateway_failures().get(self.gw.id)
        return api.gateway_json(self.gw, last_heartbeat=hb, failure_at=fails)["status"]

    def _test(self, ok: bool):
        """走真实接口并替掉底层试读，只关心结果怎么落库。"""
        items = [
            {
                "meter": self.meter.code, "name": self.meter.name, "ok": ok,
                "value": 100.0 if ok else None, "raw": "0103" if ok else "",
                "error": "" if ok else "Modbus 无响应",
            }
        ]
        with mock.patch.object(api, "_try_read", return_value={"durationMs": 7, "items": items}):
            res = Client().post(f"/api/admin/gateways/{self.gw.id}/test")
        self.assertEqual(res.status_code, 200)
        return res.json()

    # ── ① 失败要判离线 ─────────────────────────────────────
    def test_测试失败写入失败证据并判离线(self):
        """★ 现场反馈的场景：心跳还新鲜（1 分钟前刚读到过），但此刻测试失败。"""
        self._fresh_heartbeat()
        self.assertEqual(self._status(), "online", "前提：测试前确实是在线")

        body = self._test(ok=False)
        self.assertFalse(body["reachable"])

        self.gw.refresh_from_db()
        self.assertIsNotNone(self.gw.last_fail_at, "失败必须留下证据")
        self.assertEqual(self._status(), "offline", "更新的失败证据必须推翻旧的成功")

    def test_失败后网关列表也显示离线(self):
        self._fresh_heartbeat()
        self._test(ok=False)
        row = next(
            r for r in Client().get("/api/admin/gateways").json() if r["code"] == "GW-EV"
        )
        self.assertEqual(row["status"], "offline")
        self.assertTrue(row["lastFailure"], "界面据此解释为什么有心跳却判离线")

    # ── ② 成功要判在线（不能只修失败那一半）───────────────
    def test_测试成功写入成功证据无需等待采集(self):
        """对称的一条：修了「失败→离线」却漏了「成功→在线」，现场照样会反复怀疑。"""
        self.assertEqual(EnergyCollectLog.objects.filter(gateway=self.gw).count(), 0)
        body = self._test(ok=True)
        self.assertTrue(body["reachable"])
        self.gw.refresh_from_db()
        self.assertIsNotNone(self.gw.last_ok_at)
        self.assertIsNone(self.gw.last_fail_at, "成功要清掉旧的失败证据")
        self.assertEqual(self._status(), "online")

    # ── ③ 采集日志的 ok_count 语义 ────────────────────────
    def test_整轮采集全失败不算心跳(self):
        """旧实现取「任意一条日志」，于是彻底连不上的网关永远显示在线。"""
        EnergyCollectLog.objects.create(
            gateway=self.gw, started_at=datetime.now() - timedelta(minutes=5),
            total=3, ok_count=0, fail_count=3,
        )
        self.assertNotIn(self.gw.id, api._online_gateway_ids())
        self.assertEqual(self._status(), "offline")

    def test_整轮采集全失败构成失败证据(self):
        """有心跳（刚成功过）+ 整轮采集全失败 → 失败的证据更新 → 离线。"""
        self._fresh_heartbeat(minutes_ago=5)
        self.assertEqual(self._status(), "online")
        EnergyCollectLog.objects.create(
            gateway=self.gw, started_at=datetime.now() - timedelta(minutes=1),
            total=3, ok_count=0, fail_count=3,
        )
        self.assertEqual(self._status(), "offline")

    def test_整轮采集成功仍算心跳(self):
        """越严格越好，但不能把正常采集判掉 —— 这条防止 'ok_count > 0' 过滤写反。"""
        EnergyCollectLog.objects.create(
            gateway=self.gw, started_at=datetime.now() - timedelta(minutes=5),
            total=3, ok_count=3, fail_count=0,
        )
        self.assertEqual(self._status(), "online")
        self.assertIn(self.gw.id, api._online_gateway_ids())

    def test_没有点位的网关不写证据(self):
        """无从判断 ≠ 不通：一个点位都没有时不能判离线、也不该留失败证据。"""
        self.meter.enabled = False
        self.meter.save(update_fields=["enabled"])
        body = self._test(ok=False)
        self.assertFalse(body["reachable"])
        self.gw.refresh_from_db()
        self.assertIsNone(self.gw.last_fail_at, "「没得测」不能当成「测出不通」")

    def test_更新的失败推翻更早的成功_反之不成立(self):
        """最新证据优先：只有**更新**的失败才推翻旧成功，旧的失败不推翻新的成功。"""

        def decide():
            """每次都从库里重读两条证据。

            ⚠ 不能先把心跳取出来复用：`datetime.now() - timedelta(...)` 在两次
              调用中会得到不同的绝对时刻，复用旧心跳会让「失败」凭空变新，
              测出的是测试写法的问题而不是规则的问题（这条踩过）。
            """
            hb = api._gateway_test_heartbeat().get(self.gw.id)
            fails = api._gateway_failures().get(self.gw.id)
            return api.gateway_is_online(self.gw, hb, fails)

        # 场景 A：成功在前（-10 分）、失败在后（-2 分）→ 失败的证据更新 → 离线
        self.gw.last_ok_at = datetime.now() - timedelta(minutes=10)
        self.gw.last_fail_at = datetime.now() - timedelta(minutes=2)
        self.gw.save(update_fields=["last_ok_at", "last_fail_at"])
        self.assertFalse(decide(), "更新的失败必须推翻更早的成功")

        # 场景 B：失败在前（-10 分）、成功在后（-1 分）→ 成功的证据更新 → 在线
        self.gw.last_fail_at = datetime.now() - timedelta(minutes=10)
        self.gw.last_ok_at = datetime.now() - timedelta(minutes=1)
        self.gw.save(update_fields=["last_ok_at", "last_fail_at"])
        self.assertTrue(decide(), "更早的失败不该推翻更新的成功")


class AlarmEngineTests(TestCase):
    """告警引擎：去重、自愈、确认，以及「读路径兜底」。

    这一族测试盯的是同一类风险 —— 告警系统很容易变成两种没用的东西：
      · 每 5 分钟为同一件事新增一条 → 变成噪音源，没人再看；
      · 只在采集正常时才工作 → 采集停了就静默，变成新的盲区。
    """

    NOW = datetime(2026, 9, 23, 13, 30)

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(
            line_code="A9", line_name="九线", node_type=ProductionLine.NODE_LINE
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-ALM", name="告警测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-A9-01", name="九线电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def setUp(self):
        self.client = Client()

    def test_未接入的表生成未接入告警(self):
        """表被排除出合计口径的同时必须被报出来，否则就成了隐式行为。"""
        alerts.evaluate()
        row = EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_METER_UNCONNECTED).first()
        self.assertIsNotNone(row, "登记了却从未出数的表已被排除出合计，不报出来就是隐式行为")
        self.assertEqual(row.meter_id, self.meter.id)
        self.assertIn("E-A9-01", row.content)

    def test_重复评估只累加次数不新增行(self):
        """同一件事反复检测到只能更新一条 —— 否则告警页会被刷爆。"""
        alerts.evaluate()
        alerts.evaluate()
        code = f"METER-UNCONNECTED:{self.meter.code}"
        self.assertEqual(EnergyAlarm.objects.filter(code=code).count(), 1, "同一件事不该新增第二行")
        self.assertEqual(EnergyAlarm.objects.get(code=code).repeat, 2, "应当以 repeat 累加")

    def test_表开始出数后未接入告警自动恢复(self):
        alerts.evaluate()
        code = f"METER-UNCONNECTED:{self.meter.code}"
        EnergyHourly.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            stat_date=self.NOW.date(), stat_hour=8,
            consumption=Decimal("10.0"), quality=EnergyHourly.Q_OK,
        )
        alerts.evaluate()
        row = EnergyAlarm.objects.get(code=code)
        self.assertEqual(row.status, EnergyAlarm.STATUS_RESOLVED, "接入后该条必须自动关闭")
        self.assertIsNotNone(row.resolved_at)

    def test_确认后同一问题不重新打开(self):
        """否则「确认」等于只静音一轮，值班人员会开始忽略整个告警页。"""
        alerts.evaluate()
        row = EnergyAlarm.objects.get(code=f"METER-UNCONNECTED:{self.meter.code}")
        row.status = EnergyAlarm.STATUS_ACKED
        row.acked_by = "张三"
        row.save(update_fields=["status", "acked_by"])
        alerts.evaluate()
        row.refresh_from_db()
        self.assertEqual(row.status, EnergyAlarm.STATUS_ACKED, "确认后不该被下一轮评估改回未处理")
        self.assertEqual(row.acked_by, "张三")

    def test_刚重启还没有完整小时不该被误判为未接入(self):
        """判据必须是「设备读得到数」，不是「算得出完整小时差值」。

        停机几天再拉起时，本小时还没有上一秒的端点读数，小时行一律是 missing。
        若按「有过 ok 的小时差值」判接入，这一刻会把所有正常在采的表全部误判成
        未接入 —— 既踢出合计，又刷出几十条假告警，告警系统本身变成噪音源。
        """
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=self.NOW, reading=Decimal("1234.5"), ok=True,
        )
        EnergyHourly.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            stat_date=self.NOW.date(), stat_hour=13,
            consumption=None, quality=EnergyHourly.Q_MISSING,
        )
        alerts.evaluate()
        self.assertFalse(
            EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_METER_UNCONNECTED).exists(),
            "读得到数就是已接入，跟能不能算出整点差值无关",
        )

    def test_读路径兜底会生成停摆告警(self):
        """采集进程死了就没人评估告警 —— 而「采集停了」恰是最该看见的一条。

        所以大屏读路径必须能自己把这一条兜出来（规则实现仍只有 alerts 里那一份）。
        """
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 9, 23, 10, 4), reading=Decimal("1"), ok=True,
        )
        self.assertEqual(EnergyAlarm.objects.count(), 0, "前置：还没评估过")
        build_overview(self.NOW)  # 13:30 看大屏，最新读数停在 10:04 → 超 2 小时阈值
        self.assertTrue(
            EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_COLLECT_STALE).exists(),
            "只打开大屏就要能报出停摆，不能依赖采集进程还活着",
        )

    def test_读路径兜底不污染重复次数(self):
        alerts.evaluate()
        code = "COLLECT-STALE:ALL"
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 9, 23, 10, 4), reading=Decimal("1"), ok=True,
        )
        before = EnergyAlarm.objects.get(code=code).repeat
        build_overview(self.NOW)
        build_overview(self.NOW)
        self.assertEqual(
            EnergyAlarm.objects.get(code=code).repeat, before,
            "大屏每 30 秒刷新一次，不该把 repeat 刷成「被查询次数」",
        )

    def test_告警接口按状态与级别筛选(self):
        alerts.evaluate()
        body = json.loads(self.client.get("/api/admin/alarms", {"status": "active"}).content)
        self.assertTrue(body["list"], "未处理列表应有内容")
        self.assertTrue(all(r["status"] == "active" for r in body["list"]))
        body = json.loads(self.client.get("/api/admin/alarms", {"level": "major"}).content)
        self.assertTrue(all(r["level"] == "major" for r in body["list"]))

    def test_确认接口写入确认人与时间(self):
        alerts.evaluate()
        alarm = EnergyAlarm.objects.get(code=f"METER-UNCONNECTED:{self.meter.code}")
        res = self.client.post(
            f"/api/admin/alarms/{alarm.id}/ack",
            data=json.dumps({"by": "李四"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        alarm.refresh_from_db()
        self.assertEqual(alarm.status, EnergyAlarm.STATUS_ACKED)
        self.assertEqual(alarm.acked_by, "李四")
        self.assertIsNotNone(alarm.acked_at)

    def test_确认不存在的告警给404(self):
        self.assertEqual(self.client.post("/api/admin/alarms/999999/ack").status_code, 404)

    def test_大屏告警与接口同源(self):
        """大屏的告警条与 /api/admin/alarms 必须来自同一张表。

        否则「大屏说没事、告警页挂着 3 条」这种分歧又要现场自己去对。
        """
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 9, 23, 10, 4), reading=Decimal("1"), ok=True,
        )
        texts = [a["text"] for a in build_overview(self.NOW)["workshop"]["alerts"]]
        rows = EnergyAlarm.objects.filter(
            status__in=(EnergyAlarm.STATUS_ACTIVE, EnergyAlarm.STATUS_ACKED)
        )
        for t in texts:
            if "产量数据源未接入" in t:
                continue  # 数据源状态说明，按设计不落告警表
            self.assertTrue(
                any(t == r.content for r in rows),
                f"大屏出现了一条告警表里没有的文案：{t}",
            )


class CoverageAlarmTests(TestCase):
    """覆盖率告警只能基于「日终结算后重算过」的日汇总行（B-553）。

    日结算是每天 06:30 写的，而那只是「到此刻」的快照；次日 06:25 之前的
    采集评估如果直接读它，就会把所有计量数据误报成「上一生产日仅结算 0/24」。
    另一面：真实缺数的告警不能因为换了一个生产日就自动变成「已恢复」。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(
            line_code="A9", line_name="九线", node_type=ProductionLine.NODE_LINE
        )
        cls.etype = etype()

    def _daily(self, day, covered, computed_at):
        """造一条日汇总行，并把 auto_now 的 computed_at 改成指定时刻。"""
        row = EnergyDaily.objects.create(
            line=self.line,
            energy_type=self.etype,
            stat_date=day,
            consumption=None,
            unit="kWh",
            covered_count=covered,
            expected_count=24,
            quality=(
                EnergyDaily.Q_OK
                if covered >= 24
                else (EnergyDaily.Q_MISSING if covered == 0 else EnergyDaily.Q_PARTIAL)
            ),
        )
        EnergyDaily.objects.filter(pk=row.pk).update(computed_at=computed_at)
        return row

    def _evaluate(self, now):
        return alerts.evaluate(now=now, categories={EnergyAlarm.CAT_COVERAGE})

    def _alarm(self):
        return EnergyAlarm.objects.get(
            code=f"COVERAGE:2026-09-22:{self.line.id}:{self.etype.id}"
        )

    def test_结算前读到当天快照不产生覆盖率告警(self):
        """09-22 06:30 写的当天快照（0/24）在下一个生产日还不是结论。"""
        self._daily(datetime(2026, 9, 22).date(), 0, datetime(2026, 9, 22, 6, 30))
        self._evaluate(datetime(2026, 9, 23, 6, 1))
        self.assertFalse(
            EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_COVERAGE).exists(),
            "日终结算前写下的日行只是当天快照，不能据此报「上一生产日少算了 24 小时」",
        )

    def test_零点后结算时刻前重算的快照也不报(self):
        """rollup 容器在 06:10 重启会立刻补跑一次，但边界读数可能还没到。

        此时日行已经是「新生产日写的」，只按日期会误以为它是对完整一天的结论；
        门槛必须落在 06:25（06:30 结算前留抖动余量）。
        """
        self._daily(datetime(2026, 9, 22).date(), 23, datetime(2026, 9, 23, 6, 10))
        self._evaluate(datetime(2026, 9, 23, 6, 11))
        self.assertFalse(
            EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_COVERAGE).exists(),
            "06:25 前重启触发的结算仍可能缺最后一小时，不能当成日终结论",
        )

    def test_日终后重算仍缺数才产生覆盖率告警(self):
        self._daily(datetime(2026, 9, 22).date(), 18, datetime(2026, 9, 23, 6, 30))
        self._evaluate(datetime(2026, 9, 23, 6, 31))
        alarm = self._alarm()
        self.assertEqual(alarm.value, "18/24")
        self.assertEqual(alarm.threshold, "24/24")
        self.assertIn("少 6 个小时", alarm.content)
        self.assertIn("生产日 2026-09-22", alarm.content)

    def test_真实缺数告警不会被换日误恢复(self):
        """数据没补回来，告警不能因为规则改看新的生产日就自愈。"""
        self._daily(datetime(2026, 9, 22).date(), 18, datetime(2026, 9, 23, 6, 30))
        self._evaluate(datetime(2026, 9, 23, 6, 31))
        self._evaluate(datetime(2026, 9, 24, 6, 1))
        self.assertEqual(self._alarm().status, EnergyAlarm.STATUS_ACTIVE)

    def test_缺数补齐后才会自动恢复(self):
        row = self._daily(datetime(2026, 9, 22).date(), 18, datetime(2026, 9, 23, 6, 30))
        self._evaluate(datetime(2026, 9, 23, 6, 31))
        EnergyDaily.objects.filter(pk=row.pk).update(
            covered_count=24, quality=EnergyDaily.Q_OK, computed_at=datetime(2026, 9, 23, 12, 0)
        )
        self._evaluate(datetime(2026, 9, 24, 6, 1))
        self.assertEqual(self._alarm().status, EnergyAlarm.STATUS_RESOLVED)


class ProductionDayTests(TestCase):
    """v1.6.0：日 / 月 / 年按生产日 06:00—次日 06:00。"""

    DAY = datetime(2026, 10, 22).date()

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(
            line_code="W103", line_name="一线", node_type=ProductionLine.NODE_LINE
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-PD", name="生产日测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-PD-01", name="生产日测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def test_生产日以六点为界(self):
        self.assertEqual(B.production_day(datetime(2026, 10, 23, 5, 59)), self.DAY)
        self.assertEqual(B.production_day(datetime(2026, 10, 23, 6, 0)), datetime(2026, 10, 23).date())
        self.assertEqual(B.production_day(self.DAY), self.DAY, "纯日期原样表示生产日开始日")

    def test_生产日二十四格顺序(self):
        buckets = B.day_hours(self.DAY)
        self.assertEqual(len(buckets), 24)
        self.assertEqual(buckets[0], (self.DAY, 6))
        self.assertEqual(buckets[17], (self.DAY, 23))
        self.assertEqual(buckets[18], (datetime(2026, 10, 23).date(), 0))
        self.assertEqual(buckets[-1], (datetime(2026, 10, 23).date(), 5))
        self.assertEqual(B.hour_index(self.DAY, *buckets[18]), 18)
        self.assertEqual(B.hour_index(self.DAY, self.DAY, 5), None, "05 点属于上一生产日")

    def test_月和年的窗口也从六点开始(self):
        start, end = B.period_window("month", "2026-10")
        self.assertEqual(start, datetime(2026, 10, 1, 6))
        self.assertEqual(end, datetime(2026, 11, 1, 6))
        start, end = B.period_window("year", "2026")
        self.assertEqual(start, datetime(2026, 1, 1, 6))
        self.assertEqual(end, datetime(2027, 1, 1, 6))

    def test_日汇总只取本生产日的二十四小时(self):
        for d, h in B.day_hours(self.DAY):
            EnergyHourly.objects.create(
                meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
                stat_date=d, stat_hour=h, consumption=Decimal("1"), unit="kWh", quality=EnergyHourly.Q_OK,
            )
        # 干扰项：开始日 00—05 属于上一个生产日；次日 06—23 属于下一个生产日
        for d, h in [(self.DAY, h) for h in range(6)] + [
            (datetime(2026, 10, 23).date(), h) for h in range(6, 24)
        ]:
            EnergyHourly.objects.create(
                meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
                stat_date=d, stat_hour=h, consumption=Decimal("100"), unit="kWh", quality=EnergyHourly.Q_OK,
            )

        S.summarize_days(self.DAY)
        row = EnergyDaily.objects.get(line=self.line, energy_type=etype(), stat_date=self.DAY)
        self.assertEqual(row.consumption, Decimal("24.000"))
        self.assertEqual(row.covered_count, 24)
        self.assertEqual(row.quality, PeriodSummary.Q_OK)

    def test_大屏小时序号与时钟小时分开(self):
        for d, h in B.day_hours(self.DAY):
            EnergyHourly.objects.create(
                meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
                stat_date=d, stat_hour=h, consumption=Decimal("1"), unit="kWh", quality=EnergyHourly.Q_OK,
            )
        data = build_line(self.line, datetime(2026, 10, 22, 10, 30))
        self.assertEqual(data["hours"][0]["clock"], 6)
        self.assertEqual(data["hours"][4]["clock"], 10)
        self.assertEqual(data["hours"][18]["clock"], 0)
        self.assertEqual(data["hours"][18]["dayOffset"], 1)
        snap = build_overview(datetime(2026, 10, 22, 10, 30))
        self.assertEqual(snap["workshop"]["ongoingHour"], 4, "10:30 是生产日第 5 格（序号 4）")
        self.assertFalse(data["today"]["kwh"] is None)

    def test_已结束生产日的格子全部按聚合表(self):
        snap = build_overview(datetime(2026, 10, 23, 7, 0), closed=True)
        self.assertEqual(snap["workshop"]["currentHour"], 23)
        self.assertIsNone(snap["workshop"]["ongoingHour"])


class StandardUnitTests(TestCase):
    """v1.7.0：标准单耗按「产线 + 瓶型容量」CRUD，电/水/汽三列一组。"""

    @classmethod
    def setUpTestData(cls):
        cls.workshop = ProductionLine.objects.create(
            line_code="WS-SU", line_name="碳水车间",
            node_type=ProductionLine.NODE_WORKSHOP, line_type=ProductionLine.TYPE_WORKSHOP,
        )
        cls.line = ProductionLine.objects.create(
            line_code="W903", line_name="一线", node_type=ProductionLine.NODE_LINE,
            parent=cls.workshop, product="冰红茶 500ml",
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-SU", name="标准测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-SU-01", name="标准测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def setUp(self):
        self.client = Client()

    def _put(self, capacity="500ml", electric="8.5", water="2.1", steam="0.15"):
        payload = {
            "line": "W903",
            "bottleCapacity": capacity,
            "values": {"ELECTRIC": electric, "WATER": water, "STEAM": steam},
            "remark": "考核值",
        }
        return self.client.put(
            "/api/admin/standard-units", data=json.dumps(payload), content_type="application/json"
        )

    def test_空表也能返回筛选选项(self):
        body = json.loads(self.client.get("/api/admin/standard-units").content)
        self.assertEqual(len(body["lines"]), 1)
        self.assertEqual(body["lines"][0]["capacity"], "500ml")
        self.assertEqual(body["lines"][0]["workshop"], "碳水车间")
        self.assertEqual(len(body["energies"]), 3)
        self.assertEqual(body["rows"], [])

    def test_新增一组后按行返回三列(self):
        res = self._put()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(
            StandardUnitConsumption.objects.filter(line=self.line, bottle_capacity="500ml").count(), 3
        )
        body = json.loads(self.client.get("/api/admin/standard-units").content)
        self.assertEqual(len(body["rows"]), 1)
        row = body["rows"][0]
        self.assertEqual(row["workshop"], "碳水车间")
        self.assertEqual(row["bottleCapacity"], "500ml")
        self.assertEqual(row["values"]["ELECTRIC"], 8.5)
        self.assertEqual(row["values"]["WATER"], 2.1)
        self.assertEqual(row["values"]["STEAM"], 0.15)

    def test_筛选车间产线与容量(self):
        self._put("500ml", "8.5")
        self._put("550ml", "9.0")
        body = json.loads(
            self.client.get(
                "/api/admin/standard-units",
                {"workshop": "WS-SU", "line": "W903", "capacity": "550"},
            ).content
        )
        self.assertEqual(len(body["rows"]), 1)
        self.assertEqual(body["rows"][0]["bottleCapacity"], "550ml")

    def test_修改与删除整组(self):
        self._put("500ml", "8.5")
        self._put("500ml", "7.8")
        self.assertEqual(
            StandardUnitConsumption.objects.filter(line=self.line, bottle_capacity="500ml").count(), 3
        )
        res = self.client.delete(
            "/api/admin/standard-units?line=W903&capacity=500ml"
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(
            StandardUnitConsumption.objects.filter(line=self.line, bottle_capacity="500ml").exists()
        )

    def test_零值保存但不参与目标(self):
        # v1.13.5 起车间标准有迁移种子，本用例验证的是「线平均兜底」路径——先清配置
        WorkshopStandard.objects.update(value=None)
        res = self._put("500ml", "0", "", "")
        self.assertEqual(res.status_code, 200)
        body = json.loads(self.client.get("/api/admin/standard-units").content)
        self.assertEqual(body["rows"][0]["values"]["ELECTRIC"], 0)
        self.assertIsNone(body["rows"][0]["values"]["WATER"])
        data = build_line(self.line, datetime(2026, 10, 22, 10, 30))
        self.assertIsNone(data["standardUnitKwh"], "0 视为未配置，不能画 0 目标线")
        snap = build_overview(datetime(2026, 10, 22, 10, 30))
        self.assertIsNone(snap["workshop"]["targetUnitKwh"])

    def test_负数拒绝且不落库(self):
        res = self._put("500ml", "8.5", "-1", "")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(StandardUnitConsumption.objects.exists())

    def test_按产线当前瓶型选择标准(self):
        self._put("500ml", "8.5")
        self._put("550ml", "9.0")
        data = build_line(self.line, datetime(2026, 10, 22, 10, 30))
        self.assertEqual(data["standardUnitKwh"], 8.5, "line.product 是 500ml，应选 500ml 那组")
        self.line.product = "绿茶 550ml"
        self.line.save(update_fields=["product"])
        data = build_line(self.line, datetime(2026, 10, 22, 10, 30))
        self.assertEqual(data["standardUnitKwh"], 9.0)

    def test_当前产品三段式能解析出瓶型容量(self):
        """v1.13.3：「品相/容量/入数」三段式（百事/500/24）要能解析出 500ml。

        标准单耗按瓶型匹配依赖 capacity_from_product；产品格式改三段式后
        解析必须跟上——容量段不带单位时补 ml（容量编码本身就是 ml 值），
        与「冰红茶 500ml」旧格式并存。
        """
        cases = {
            "百事/500/24": "500ml",
            "百事/500ml/24": "500ml",
            "百事/500": "500ml",
            "冰红茶 500ml": "500ml",  # 更早的旧格式，保持兼容
            "百事 500": "",  # v1.9.1 的两段式无单位信息，与旧口径一致返回空
            "": "",
            "百事/可乐": "",
        }
        for product, expected in cases.items():
            self.assertEqual(STD.capacity_from_product(product), expected, f"product={product!r}")

        # 端到端：三段式产品 + 550ml 标准 → 按瓶型匹配（而不是退回第一条）
        self._put("500ml", "8.5")
        self._put("550ml", "9.0")
        self.line.product = "百事/550/24"
        self.line.save(update_fields=["product"])
        data = build_line(self.line, datetime(2026, 10, 22, 10, 30))
        self.assertEqual(data["standardUnitKwh"], 9.0, "三段式产品应能按容量段匹配标准")


class EnergyPriceTests(TestCase):
    """v1.7.0：能源单价独立成一页，并从系统参数页移出。"""

    def setUp(self):
        call_command("seed_params", stdout=StringIO())
        self.client = Client()

    def test_能源单价页返回三项(self):
        body = json.loads(self.client.get("/api/admin/energy-prices").content)
        self.assertEqual(len(body["items"]), 3)
        self.assertEqual(
            {i["key"] for i in body["items"]},
            {"price.electric", "price.water", "price.steam"},
        )
        self.assertTrue(all(i["group"] == "能源价格" for i in body["items"]))

    def test_保存能源单价(self):
        payload = {
            "items": [
                {"key": "price.electric", "value": "0.72"},
                {"key": "price.water", "value": ""},
            ]
        }
        res = self.client.put(
            "/api/admin/energy-prices", data=json.dumps(payload), content_type="application/json"
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(SystemParam.objects.get(key="price.electric").value, Decimal("0.72"))
        self.assertIsNone(SystemParam.objects.get(key="price.water").value)

    def test_系统参数页不再重复显示能源单价(self):
        body = json.loads(self.client.get("/api/admin/params").content)
        keys = {r["key"] for r in body["list"]}
        self.assertFalse(any(k.startswith("price.") for k in keys))
        self.assertIn("package.bottles_per_case", keys)
        body = json.loads(self.client.get("/api/admin/params", {"group": "能源价格"}).content)
        self.assertEqual(len(body["list"]), 3)

    def test_非能源键和负数拒绝(self):
        res = self.client.put(
            "/api/admin/energy-prices",
            data=json.dumps({"items": [{"key": "price.electric", "value": "-1"}]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.put(
            "/api/admin/energy-prices",
            data=json.dumps({"items": [{"key": "package.bottles_per_case", "value": "24"}]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)


class ReadingHourUsageTests(TestCase):
    """v1.6.0：仪表历史读数增加「该读数结算的上一小时差值」。"""

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(
            line_code="W103", line_name="一线", node_type=ProductionLine.NODE_LINE
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-RD", name="读数测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-RD-01", name="读数测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def test_读数作为终点时带出上一小时差值(self):
        day = datetime(2026, 10, 22).date()
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 10, 22, 14, 4), reading=Decimal("100"), ok=True,
        )
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 10, 22, 15, 4), reading=Decimal("130"), ok=True,
        )
        aggregate_hour(day, 14, meters=[self.meter])
        body = json.loads(
            self.client.get(
                "/api/admin/readings",
                {"from": "2026-10-22 14:00", "to": "2026-10-22 16:00", "meter": self.meter.code},
            ).content
        )
        start_row = next(r for r in body["list"] if r["collectTime"] == "2026-10-22 14:04:00")
        end_row = next(r for r in body["list"] if r["collectTime"] == "2026-10-22 15:04:00")
        self.assertIsNone(start_row["hourUsage"])
        self.assertEqual(start_row["hourStatus"], "pending")
        self.assertEqual(end_row["hourUsage"], 30.0)
        self.assertEqual(end_row["hourQuality"], EnergyHourly.Q_OK)
        self.assertEqual(end_row["hourStatus"], "ok")


class RebuildSummariesTests(TestCase):
    """v1.6.0：口径切换后可按生产日重建汇总，源小时数据不受影响。"""

    def test_重建后日汇总等于生产日小时之和(self):
        day = datetime(2026, 10, 22).date()
        line = ProductionLine.objects.create(
            line_code="W103", line_name="一线", node_type=ProductionLine.NODE_LINE
        )
        gw = EnergyGateway.objects.create(
            code="GW-RB", name="重建测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        meter = EnergyMeter.objects.create(
            code="E-RB-01", name="重建测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=line, gateway=gw, unit="kWh",
        )
        for d, h in B.day_hours(day):
            EnergyHourly.objects.create(
                meter=meter, line=line, energy_type=etype(),
                stat_date=d, stat_hour=h, consumption=Decimal("2"), unit="kWh",
                quality=EnergyHourly.Q_OK,
            )
        call_command(
            "rebuild_summaries", from_date="2026-10-22", to_date="2026-10-22", stdout=StringIO()
        )
        row = EnergyDaily.objects.get(line=line, energy_type=etype(), stat_date=day)
        self.assertEqual(row.consumption, Decimal("48.000"))
        self.assertEqual(row.covered_count, 24)
        self.assertEqual(EnergyHourly.objects.count(), 24, "源小时表不能被清理")


class DataQualityTests(TestCase):
    """v1.7.1：可配置偏差、partial 入账、11:00 人工复核告警。"""

    DAY = datetime(2026, 10, 22).date()  # 生产日 10-22 06:00 → 10-23 06:00

    @classmethod
    def setUpTestData(cls):
        cls.workshop = ProductionLine.objects.create(
            line_code="WS-DQ", line_name="数据质量车间",
            node_type=ProductionLine.NODE_WORKSHOP, line_type=ProductionLine.TYPE_WORKSHOP,
        )
        cls.line = ProductionLine.objects.create(
            line_code="W905", line_name="质量线", node_type=ProductionLine.NODE_LINE,
            parent=cls.workshop, product="冰红茶 500ml",
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-DQ", name="质量测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-DQ-01", name="质量测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def setUp(self):
        # 偏差/相位断言按 60 秒采样偏移验证，避免测试环境为错峰改成 600 后干扰用例
        original = conf.get
        patcher = mock.patch.object(
            conf,
            "get",
            side_effect=lambda key, default=None: 60
            if key == "collect.hourly_offset_seconds"
            else original(key, default),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _set_param(self, key, value, unit="", group="数据质量"):
        SystemParam.objects.update_or_create(
            key=key,
            defaults={"name": key, "value": Decimal(str(value)), "unit": unit, "group": group},
        )

    def _partial_hour(self, hour=10, consumption="30", quality=None):
        start = datetime.combine(self.DAY, datetime.min.time()) + timedelta(hours=hour)
        return EnergyHourly.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            stat_date=self.DAY, stat_hour=hour, consumption=Decimal(consumption), unit="kWh",
            quality=quality or EnergyHourly.Q_PARTIAL,
            start_at=start + timedelta(minutes=10),
            end_at=start + timedelta(hours=1, minutes=10),
        )

    def test_偏差内正常_偏差外partial(self):
        self._set_param("data_quality.deviation_minutes", 10, "分钟")
        # 端点偏 10 分钟：允许
        self.read_ok = EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 10, 22, 9, 10), reading=Decimal("100"), ok=True,
        )
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 10, 22, 10, 10), reading=Decimal("130"), ok=True,
        )
        res = compute_hour(self.meter, self.DAY, 9)
        self.assertEqual(res["quality"], EnergyHourly.Q_OK, "10 分钟偏差在配置范围内应视为正常")
        # 端点偏 11 分钟（相对 9:01/10:01 采样槽）：partial
        self._set_param("data_quality.deviation_minutes", 10, "分钟")
        EnergyRaw.objects.filter(meter=self.meter).delete()
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 10, 22, 9, 12), reading=Decimal("100"), ok=True,
        )
        EnergyRaw.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            collect_time=datetime(2026, 10, 22, 10, 12), reading=Decimal("130"), ok=True,
        )
        res = compute_hour(self.meter, self.DAY, 9)
        self.assertEqual(res["quality"], EnergyHourly.Q_PARTIAL)

    def test_partial计入日汇总但仍标partial(self):
        for h in range(24):
            stat_date, stat_hour = B.hour_bucket(self.DAY, h)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("2"), unit="kWh", quality=EnergyHourly.Q_PARTIAL,
                start_at=datetime.combine(stat_date, datetime.min.time()) + timedelta(hours=stat_hour, minutes=10),
                end_at=datetime.combine(stat_date, datetime.min.time()) + timedelta(hours=stat_hour + 1, minutes=10),
            )
        S.summarize_days(self.DAY)
        row = EnergyDaily.objects.get(line=self.line, energy_type=etype(), stat_date=self.DAY)
        self.assertEqual(row.consumption, Decimal("48.000"), "partial 有值，不能丢")
        self.assertEqual(row.covered_count, 24)
        self.assertEqual(row.quality, PeriodSummary.Q_PARTIAL, "有偏差小时，汇总仍标 partial")
        data = build_line(self.line, B.day_end(self.DAY) - timedelta(seconds=1), closed=True)
        self.assertEqual(data["today"]["kwh"], 48.0)

    def test_复核时刻前不生成_到点生成一次且不自动恢复(self):
        self._set_param("data_quality.review_hour", "11", "时")
        self._set_param("data_quality.deviation_minutes", 10, "分钟")
        self._partial_hour()
        before = datetime(2026, 10, 23, 10, 59)
        alerts.evaluate(now=before, categories={EnergyAlarm.CAT_HOUR_DEVIATION})
        self.assertFalse(EnergyReviewLog.objects.exists())
        self.assertFalse(EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_HOUR_DEVIATION).exists())

        now = datetime(2026, 10, 23, 11, 0)
        alerts.evaluate(now=now, categories={EnergyAlarm.CAT_HOUR_DEVIATION})
        alarm = EnergyAlarm.objects.get(category=EnergyAlarm.CAT_HOUR_DEVIATION)
        self.assertIn("30.000", alarm.value)
        self.assertIn("10:10", alarm.threshold)
        log = EnergyReviewLog.objects.get(review_date=now.date())
        self.assertEqual(log.target_day, self.DAY)
        self.assertEqual(log.abnormal_hours, 1)

        alerts.evaluate(now=datetime(2026, 10, 23, 11, 5), categories={EnergyAlarm.CAT_HOUR_DEVIATION})
        alarm.refresh_from_db()
        self.assertEqual(alarm.status, EnergyAlarm.STATUS_ACTIVE, "复核告警不能被自动恢复")
        self.assertEqual(alarm.repeat, 1)
        self.assertEqual(EnergyReviewLog.objects.count(), 1)

    def test_复核时间可配置(self):
        self._set_param("data_quality.review_hour", "11.5", "时")
        self._partial_hour()
        alerts.evaluate(now=datetime(2026, 10, 23, 11, 15), categories={EnergyAlarm.CAT_HOUR_DEVIATION})
        self.assertFalse(EnergyReviewLog.objects.exists())
        alerts.evaluate(now=datetime(2026, 10, 23, 11, 30), categories={EnergyAlarm.CAT_HOUR_DEVIATION})
        self.assertTrue(EnergyReviewLog.objects.exists())


class ProductionIngestTests(TestCase):
    """产量入库命令的字段名回归测试。

    `ingest_production` 此前把 `stat_hour` 写成 `hour`，而模型上没有 `hour` 字段 ——
    也就是说正式写入与 --demo-null 两条路径**从来没跑通过**，产量表实际是空的。
    没有任何测试覆盖它，所以这个 bug 一直活着。这里补上，防止接口「看起来有、
    实际不能用」地被带到产量改造那天。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(
            line_code="A1", line_name="一线", node_type=ProductionLine.NODE_LINE
        )

    def test_写入某线某小时产量(self):
        call_command(
            "ingest_production",
            line="A1", date="2026-09-22", hour=10, output="26800",
            stdout=StringIO(),
        )
        row = ProductionHourly.objects.get(line=self.line, stat_date=DAY, stat_hour=10)
        self.assertEqual(row.output, Decimal("26800"))
        self.assertEqual(row.quality, ProductionHourly.Q_OK)

    def test_演示占位写null而不是0(self):
        """0 会被读成「确实没产出」，null 才是「还没接数据」。"""
        call_command("ingest_production", demo_null=True, days=1, stdout=StringIO())
        rows = ProductionHourly.objects.all()
        self.assertTrue(rows.exists(), "--demo-null 必须能跑通")
        self.assertTrue(all(r.output is None for r in rows))
        self.assertTrue(all(r.source == ProductionHourly.SOURCE_DEMO for r in rows))
        self.assertTrue(all(r.quality == ProductionHourly.Q_NODATA for r in rows))

    def test_重复写入是更新而不是新增(self):
        write_production("A1", DAY, 3, Decimal("100"))
        write_production("A1", DAY, 3, Decimal("180"))
        self.assertEqual(ProductionHourly.objects.filter(stat_date=DAY, stat_hour=3).count(), 1)
        self.assertEqual(
            ProductionHourly.objects.get(line=self.line, stat_date=DAY, stat_hour=3).output,
            Decimal("180"),
        )

class _FakeRegisters:
    """替身：只实现 read_one 用到的那两个接口。"""

    def __init__(self, regs, error=False):
        self.registers = list(regs)
        self._error = error

    def isError(self):
        return self._error


class _FakeModbusClient:
    def __init__(self, regs, error=False):
        self._all = list(regs)
        self._error = error
        self.calls: list[dict] = []

    def read_holding_registers(self, address=None, count=None, **kw):
        self.calls.append({"address": address, "count": count, **kw})
        return _FakeRegisters(self._all[:count], self._error)

    def close(self):
        pass


def _swap16(x: int) -> int:
    """16 位字节对调。"""
    return int.from_bytes(x.to_bytes(2, "big"), "little")


class MeterDataTypeTests(TestCase):
    """v1.5.3：计量点的寄存器**数据类型**（现场水表是 double，不是 32 位整数）。

    背景：碳水市政水表 `W-CARB-CITY-1`（`GW-WATER-CTY` 10.114.1.71:10123、
    从站 5、起始地址 68）是 **4 个寄存器、IEEE754 双精度**。此前所有点位都按
    「32 位无符号整数」拼，于是水表读出来是一个完全无关的大整数 ——
    采集不报错、小时差值照算，只有数字荒谬，现场表现为「水表读数不对」。

    现场用试读脚本确认：**ABCD（字序高字在前 + 寄存器内大端）** 解析的才是准确值。
    注意 ABCD 与 13 块电表的字节/字序**相同**，区别只在数据类型，
    所以本组测试重点锁「类型驱动的解码」与「寄存器个数由类型推导」。
    """

    @classmethod
    def setUpTestData(cls):
        cls.line = ProductionLine.objects.create(line_code="A7", line_name="七线")
        cls.gw = EnergyGateway.objects.create(
            code="GW-DT", name="类型测试网关",
            kind=EnergyGateway.KIND_MODBUS, host="10.0.0.7", port=8888,
        )

    # ── ① 解码：四种排布都要能解回原值 ──────────────────────
    def test_double四种排布各自解回原值(self):
        """按某种排布发出来的寄存器，必须能被对应配置解回原值。

        四种排布＝字节序（寄存器内）× 字序（寄存器之间）：
        ABCD / CDAB / BADC / DCBA。
        """
        value = 1234.5678
        words = list(struct.unpack(">4H", struct.pack(">d", value)))
        cases = {
            "ABCD": (words, "big", "big"),
            "CDAB": (list(reversed(words)), "big", "little"),
            "BADC": ([_swap16(w) for w in words], "little", "big"),
            "DCBA": ([_swap16(w) for w in reversed(words)], "little", "little"),
        }
        for name, (regs, byte_order, word_order) in cases.items():
            with self.subTest(layout=name):
                got = decode_registers(
                    regs, data_type=EnergyMeter.DT_FLOAT64,
                    byte_order=byte_order, word_order=word_order,
                )
                self.assertAlmostEqual(got, value, places=9)

    def test_float32两种排布(self):
        value = 234.5
        words = list(struct.unpack(">2H", struct.pack(">f", value)))
        self.assertAlmostEqual(
            decode_registers(words, data_type=EnergyMeter.DT_FLOAT32), value, places=4
        )
        self.assertAlmostEqual(
            decode_registers(
                [_swap16(w) for w in words],
                data_type=EnergyMeter.DT_FLOAT32, byte_order="little",
            ),
            value, places=4,
        )

    def test_现场脚本组合1与本实现逐位一致(self):
        """现场试读脚本的组合 1（byteorder=big + wordorder=big）＝ ABCD。

        这条是本次改动的**验收锚点**：脚本里的组合 1 打印出来的是准确值，
        本实现必须给出完全相同的数。

        ⚠ 脚本的组合 3/4 不要拿来对齐：它们在 byteorder='little' 时既对调寄存器内
          字节、又用 `'<d'` 整体按小端解释，等于把字节序用了两次，
          打印出来的并不是标准 BADC/DCBA（脚本里那两行只是探索用）。
        """
        def parse_double_combo1(regs):
            data = b"".join(r.to_bytes(2, "big") for r in regs)
            return struct.unpack(">d", data)[0]

        for value in (0.0, 1.0, 1234.5678, 987654.321, -5.25):
            regs = list(struct.unpack(">4H", struct.pack(">d", value)))
            with self.subTest(value=value):
                self.assertEqual(
                    decode_registers(
                        regs, data_type=EnergyMeter.DT_FLOAT64,
                        byte_order="big", word_order="big",
                    ),
                    parse_double_combo1(regs),
                )

    def test_整数类型与旧口径逐位一致(self):
        """回归保护：13 块电表（32 位无符号）的解码结果必须一位都不变。"""
        for regs in ([0x03C3, 0x3B79], [0x0000, 0x0001], [0xFFFF, 0xFFFF]):
            for word_order in ("big", "little"):
                with self.subTest(regs=regs, word_order=word_order):
                    self.assertEqual(
                        decode_registers(
                            regs, data_type=EnergyMeter.DT_UINT32,
                            byte_order="big", word_order=word_order,
                        ),
                        ModbusRtuOverTcpCollector._combine(regs, word_order),
                    )

    def test_有符号与16位类型(self):
        self.assertEqual(decode_registers([0xFFFF, 0xFFFF], data_type=EnergyMeter.DT_INT32), -1)
        self.assertEqual(decode_registers([0xFFFF, 0xFFFF], data_type=EnergyMeter.DT_UINT32), 0xFFFFFFFF)
        self.assertEqual(decode_registers([0x1234], data_type=EnergyMeter.DT_UINT16), 0x1234)
        self.assertEqual(decode_registers([0xFFFE], data_type=EnergyMeter.DT_INT16), -2)

    def test_寄存器不够时解码报错而不是猜(self):
        """给少了必须报错：猜出来的数不会报错，只会是一个数值离谱的读数。"""
        with self.assertRaises(ValueError):
            decode_registers([0x4093, 0x4A45], data_type=EnergyMeter.DT_FLOAT64)
        with self.assertRaises(ValueError):
            decode_registers([0x4093], data_type=EnergyMeter.DT_UINT32)
        with self.assertRaises(ValueError):
            decode_registers([1, 2], data_type="uint8")

    # ── ② 类型驱动读取长度 ────────────────────────────────
    def test_寄存器个数由数据类型推导(self):
        m = EnergyMeter(
            code="X-1", name="x", energy_type=etype(), gateway=self.gw, line=self.line,
            data_type=EnergyMeter.DT_FLOAT64, registers=2,
        )
        self.assertEqual(m.expected_registers, 4)
        self.assertTrue(m.sync_registers(), "推导值与镜像列不一致时应被纠正")
        self.assertEqual(m.registers, 4)

    def test_采集按数据类型决定读几个寄存器(self):
        """float64 必须真的去读 4 个寄存器 —— 读 2 个只会得到半个 double。"""
        m = EnergyMeter.objects.create(
            code="W-DT-1", name="水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=ProductionLine.default_workshop(),
            gateway=self.gw, slave=5, register=68,
            data_type=EnergyMeter.DT_FLOAT64, byte_order="big", word_order="big",
            scale=Decimal("1"), unit="m\u00b3",
        )
        m.sync_registers()
        m.save(update_fields=["registers"])
        regs = list(struct.unpack(">4H", struct.pack(">d", 1234.5678)))

        collector = ModbusRtuOverTcpCollector(self.gw, timeout_ms=1000, retry_times=0)
        collector.client = _FakeModbusClient(regs)
        res = collector.read_one(m)

        self.assertTrue(res.ok, res.error)
        self.assertEqual(collector.client.calls[0]["count"], 4, "必须按类型读 4 个寄存器")
        self.assertEqual(res.value, Decimal("1234.5678"))
        self.assertIn("float64", res.raw, "报文留档要写清按什么类型读的")

    def test_float64解码不引入二进制尾巴(self):
        """Decimal(str(float)) 而非 Decimal(float)：否则 1234.5678 会变成
        1234.5678000000000346... 一路带进小时差值。"""
        regs = list(struct.unpack(">4H", struct.pack(">d", 1234.5678)))
        m = EnergyMeter.objects.create(
            code="W-DT-2", name="水表2", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=ProductionLine.default_workshop(),
            gateway=self.gw, slave=5, register=68,
            data_type=EnergyMeter.DT_FLOAT64, scale=Decimal("1"), unit="m\u00b3",
        )
        m.sync_registers()
        m.save(update_fields=["registers"])
        collector = ModbusRtuOverTcpCollector(self.gw, timeout_ms=1000, retry_times=0)
        collector.client = _FakeModbusClient(regs)
        self.assertEqual(collector.read_one(m).value, Decimal("1234.5678"))

    def test_浮点NaN判为采集失败而不是入库(self):
        """表故障或字节序配错时常读到 NaN/Inf。
        Decimal('nan') 能构造出来但会在比较与入库时到处炸，且差值毫无意义 ——
        必须判失败并说清原因，不把一个「数字形状的错误」放进库里。"""
        nan_regs = list(struct.unpack(">4H", struct.pack(">d", float("nan"))))
        m = EnergyMeter.objects.create(
            code="W-DT-3", name="水表3", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=ProductionLine.default_workshop(),
            gateway=self.gw, slave=5, register=68,
            data_type=EnergyMeter.DT_FLOAT64, scale=Decimal("1"), unit="m\u00b3",
        )
        m.sync_registers()
        m.save(update_fields=["registers"])
        collector = ModbusRtuOverTcpCollector(self.gw, timeout_ms=1000, retry_times=0)
        collector.client = _FakeModbusClient(nan_regs)
        res = collector.read_one(m)
        self.assertFalse(res.ok)
        self.assertIn("浮点读数非法", res.error)

    # ── ③ 接口与契约 ──────────────────────────────────────
    def test_接口返回数据类型与字节序(self):
        EnergyMeter.objects.create(
            code="W-DT-4", name="水表4", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=ProductionLine.default_workshop(),
            gateway=self.gw, slave=5, register=68,
            data_type=EnergyMeter.DT_FLOAT64, byte_order="big", unit="m\u00b3",
        )
        res = Client().get("/api/admin/meters", {"pageSize": 200})
        self.assertEqual(res.status_code, 200)
        row = next(r for r in res.json()["list"] if r["code"] == "W-DT-4")
        self.assertEqual(row["dataType"], "float64")
        self.assertEqual(row["byteOrder"], "big")
        self.assertEqual(row["registers"], 4, "镜像列应等于按类型推导的个数")

    def test_新增点位时寄存器个数被推导而不是照抄前端(self):
        """前端只提交 dataType；registers 由后端推导 —— 否则「配的 double、读的 2 个寄存器」。"""
        res = Client().post(
            "/api/admin/meters",
            data=json.dumps({
                "code": "W-DT-5", "name": "水表5", "kind": "water",
                "scope": "workshop", "gatewayId": self.gw.id,
                "slave": 5, "register": 68,
                "dataType": "float64", "byteOrder": "big",
                "unit": "m\u00b3", "factor": 1,
                "registers": 2,          # 前端若误传，后端必须无视
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        m = EnergyMeter.objects.get(code="W-DT-5")
        self.assertEqual(m.data_type, "float64")
        self.assertEqual(m.registers, 4)

    def test_未知数据类型返回400而不是静默存下(self):
        res = Client().post(
            "/api/admin/meters",
            data=json.dumps({
                "code": "W-DT-6", "name": "水表6", "kind": "water",
                "scope": "workshop", "gatewayId": self.gw.id,
                "slave": 5, "register": 68, "dataType": "uint8",
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("数据类型", res.json()["detail"])
        self.assertFalse(EnergyMeter.objects.filter(code="W-DT-6").exists())

    def test_前端契约自检覆盖数据类型字段(self):
        """漏登记别名 = 字段被静默丢弃（B-535 同族）：
        现场选了 float64 保存后仍是 uint32，水表继续给出荒谬的大整数。"""
        self.assertIn("dataType", api.FRONTEND_METER_KEYS)
        self.assertIn("byteOrder", api.FRONTEND_METER_KEYS)
        self.assertEqual(api.assert_alias_covers_frontend(), [])

    def test_登记表同步按数据类型推导寄存器个数(self):
        """seed_registry 也要走同一条规则，否则配置写 float64、库里仍读 2 个寄存器。"""
        self.assertEqual(registry._data_type_for(None), EnergyMeter.DATA_TYPE_DEFAULT)
        self.assertEqual(registry._data_type_for("float64"), "float64")
        with self.assertRaises(ValueError):
            registry._data_type_for("float128")


class MeterBindingTests(TestCase):
    """v1.7.4：绑定树（车间 → 类型 → 设备 → 计量点）。

    绑定页现在是「左侧结构 + 右侧分配」：
      · 三层节点都可先建空壳，再给设备勾选计量点；
      · 车间/类型/设备可改名、删除，删除只删绑定关系；
      · 计量页在某个能源有绑定设备后，完全按绑定树出分类。
    """

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        assert cls.ws is not None, "测试库缺少车间节点 —— 检查迁移 0009"
        cls.line = ProductionLine.objects.create(
            line_code="TB-L1", line_name="测试一线", node_type=ProductionLine.NODE_LINE,
            line_type=ProductionLine.TYPE_LINE, parent=cls.ws,
        )
        cls.aux = ProductionLine.objects.create(
            line_code="TB-AUX", line_name="测试辅机", node_type=ProductionLine.NODE_AUX,
            line_type=ProductionLine.TYPE_LINE, parent=cls.ws,
        )
        cls.other_ws = ProductionLine.objects.create(
            line_code="TB-WS2", line_name="测试二车间", node_type=ProductionLine.NODE_WORKSHOP,
            line_type=ProductionLine.TYPE_WORKSHOP,
        )
        cls.other_line = ProductionLine.objects.create(
            line_code="TB-L2", line_name="测试二线", node_type=ProductionLine.NODE_LINE,
            line_type=ProductionLine.TYPE_LINE, parent=cls.other_ws,
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-TB", name="绑定测试网关", kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1", port=1,
        )
        cls.m1 = EnergyMeter.objects.create(
            code="TB-E1", name="一线生产线电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw,
            slave=1, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        cls.m2 = EnergyMeter.objects.create(
            code="TB-E2", name="一线吹瓶机电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw,
            slave=2, register=1000, usage_type="生产线用电", device_name="吹瓶机",
        )
        cls.m_aux = EnergyMeter.objects.create(
            code="TB-AUX-E1", name="辅机冰水电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw,
            slave=3, register=1000, usage_type="辅机用电", device_name="冰水",
        )
        cls.m_water = EnergyMeter.objects.create(
            code="TB-W1", name="车间水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw,
            slave=4, register=1000, usage_type="车间进水", device_name="进水总表",
        )
        cls.m_other = EnergyMeter.objects.create(
            code="TB-OTHER", name="二车间电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.other_line, gateway=cls.gw,
            slave=5, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        cls.day = datetime(2026, 9, 22).date()
        # 24 个生产日小时（06:00—次日 05:00）都有值，让区间合计能成立
        for h in range(24):
            stat_date = cls.day if h >= B.DAY_START_HOUR else cls.day + timedelta(days=1)
            for meter, value in ((cls.m1, "10.0"), (cls.m2, "20.0"), (cls.m_aux, "5.0")):
                EnergyHourly.objects.create(
                    meter=meter, line=meter.line, energy_type=meter.energy_type,
                    stat_date=stat_date, stat_hour=h,
                    consumption=Decimal(value), quality=EnergyHourly.Q_OK,
                )

    def _api(self, method: str, url: str, payload: dict | None = None):
        client = Client()
        if method == "get":
            return client.get(url, payload or {})
        if method == "delete":
            return client.delete(url)
        return getattr(client, method)(
            url, data=json.dumps(payload or {}), content_type="application/json"
        )

    def _tree_fixture(self, *, ws_name="绑定碳水", type_name="生产用电", device_name="一线"):
        ws = self._api("post", "/api/admin/meter-binding-workshops", {"name": ws_name})
        self.assertEqual(ws.status_code, 200, ws.content)
        ws_id = ws.json()["workshop"]["id"]
        btype = self._api(
            "post",
            "/api/admin/meter-binding-types",
            {"workshopId": ws_id, "energy": "elec", "name": type_name},
        )
        self.assertEqual(btype.status_code, 200, btype.content)
        type_id = btype.json()["type"]["id"]
        device = self._api(
            "post",
            "/api/admin/meter-binding-devices",
            {"typeId": type_id, "name": device_name},
        )
        self.assertEqual(device.status_code, 200, device.content)
        return ws_id, type_id, device.json()["device"]["id"]

    def test_三层节点可先建空壳再给设备分配计量点(self):
        ws_id, type_id, device_id = self._tree_fixture()
        tree = self._api("get", "/api/admin/meter-bindings/tree")
        self.assertEqual(tree.status_code, 200)
        data = tree.json()
        self.assertEqual(len(data["workshops"]), 1)
        ws = data["workshops"][0]
        self.assertEqual(ws["name"], "绑定碳水")
        self.assertEqual(ws["types"][0]["name"], "生产用电")
        self.assertEqual(ws["types"][0]["devices"][0]["meterCount"], 0)

        saved = self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device_id}/meters",
            {"meterCodes": [self.m1.code, self.m2.code]},
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["saved"], 2)
        self.assertEqual(saved.json()["device"]["meterCodes"], ["TB-E1", "TB-E2"])

        tree2 = self._api("get", "/api/admin/meter-bindings/tree").json()
        device = tree2["workshops"][0]["types"][0]["devices"][0]
        self.assertEqual(device["meterCount"], 2)
        self.assertEqual(device["meters"][0]["code"], "TB-E1")

        # 空数组 = 解绑全部；节点本身保留
        cleared = self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device_id}/meters",
            {"meterCodes": []},
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["device"]["meterCount"], 0)

    def test_只选绑定车间时合计取该车间全部已绑定电表(self):
        """v1.7.6：只选车间、不选类型/设备时，不能把 BWS-<id> 当产线编码查。

        现场现象：车间已在「计量绑定」里绑好电表，但电计量页只选车间时
        显示「命中 0 个计量点」，区间合计为空。根因是 `_workshop_meters()`
        把虚拟车间编码 `BWS-1` 直接拿去匹配 `production_line.line_code`。
        """
        ws_id, _type_id, device1 = self._tree_fixture(device_name="一线")
        self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device1}/meters",
            {"meterCodes": [self.m1.code, self.m2.code]},
        )
        device2 = self._api(
            "post",
            "/api/admin/meter-binding-devices",
            {"typeId": _type_id, "name": "辅机"},
        ).json()["device"]["id"]
        self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device2}/meters",
            {"meterCodes": [self.m_aux.code]},
        )

        res = self._api(
            "get",
            "/api/energy/range",
            {
                "date": self.day.isoformat(),
                "granularity": "hour",
                "scope": "workshop",
                "kind": "elec",
                "workshop": f"BWS-{ws_id}",
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["meterCount"], 3)
        self.assertEqual(body["series"][0]["key"], "workshop")
        self.assertEqual(body["series"][0]["values"][8], 35.0)
        self.assertEqual(body["totals"]["kwh"], 840.0)

        # 直接调 ranges 的唯一取数入口，锁住 workshop 级筛选也能命中绑定表
        codes = sorted(
            m.code for m in ranges.meters_of(kind="elec", workshop=f"BWS-{ws_id}")
        )
        self.assertEqual(codes, ["TB-AUX-E1", "TB-E1", "TB-E2"])

    def test_日粒度合计与曲线同口径_缺一小时也不显示0(self):
        """v1.8.7：日/月合计必须与曲线同口径（partial 累加），不能因缺一个小时整段 None。

        现场表现：切到「日 / 月」后曲线有数，但「区间用电」「区间折合电量」显示 0
        —— 合计走了严格 `_range_total_kwh`（区间每小时全表可信才出数），
        前端再把 None 兜成 0。
        """
        # 当日汇总行是 partial（缺 1 小时）：曲线读它出 777，
        # 合计也必须给 777，而不是因为小时表缺一格就判 None。
        EnergyDaily.objects.create(
            line=self.line, energy_type=etype(), stat_date=self.day,
            consumption=Decimal("777"), unit="kWh",
            covered_count=23, expected_count=24, quality=PeriodSummary.Q_PARTIAL,
        )
        EnergyHourly.objects.filter(stat_date=self.day, stat_hour=8).delete()
        now = datetime(2026, 9, 23, 12, 0)
        rng = ranges.usage_range(
            self.day, self.day, granularity="day", scope="line",
            line_code="TB-L1", now=now,
        )
        vals = rng["series"][0]["values"]
        self.assertEqual(vals[0], 777.0)
        self.assertEqual(rng["totals"]["kwh"], 777.0, "合计不能是 None（界面会显示 0）")

    def test_按设备按类型按单表查询用量(self):
        ws_id, type_id, device1 = self._tree_fixture(device_name="一线")
        self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device1}/meters",
            {"meterCodes": [self.m1.code, self.m2.code]},
        )
        device2 = self._api(
            "post",
            "/api/admin/meter-binding-devices",
            {"typeId": type_id, "name": "辅机"},
        ).json()["device"]["id"]
        self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device2}/meters",
            {"meterCodes": [self.m_aux.code]},
        )

        base = {
            "date": self.day.isoformat(),
            "granularity": "hour",
            "kind": "elec",
            "workshop": f"BWS-{ws_id}",
        }
        device_res = self._api("get", "/api/energy/range", {**base, "binding": device1})
        self.assertEqual(device_res.status_code, 200, device_res.content)
        body = device_res.json()
        self.assertEqual(body["binding"], device1)
        self.assertEqual(body["series"][0]["name"], "绑定碳水 · 生产用电 · 一线")
        self.assertEqual(body["series"][0]["values"][8], 30.0)
        self.assertEqual(body["totals"]["kwh"], 720.0)

        type_res = self._api("get", "/api/energy/range", {**base, "bindingType": type_id})
        self.assertEqual(type_res.status_code, 200, type_res.content)
        tbody = type_res.json()
        self.assertEqual(tbody["bindingType"], type_id)
        self.assertEqual(tbody["meterCount"], 3)
        self.assertEqual(tbody["series"][0]["name"], "绑定碳水 · 生产用电")
        self.assertEqual(tbody["series"][0]["values"][8], 35.0)

        meter_res = self._api(
            "get", "/api/energy/range", {**base, "binding": device1, "meter": self.m1.code}
        )
        self.assertEqual(meter_res.status_code, 200, meter_res.content)
        mbody = meter_res.json()
        self.assertEqual(mbody["meter"], self.m1.code)
        self.assertEqual(mbody["series"][0]["values"][8], 10.0)
        self.assertEqual(mbody["totals"]["kwh"], 240.0)

    def test_设备类型能源与计量点必须一致(self):
        _, _, device_id = self._tree_fixture()
        res = self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device_id}/meters",
            {"meterCodes": [self.m1.code, self.m_water.code]},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("能源类型", res.json()["detail"])

    def test_同一块表可分配给多个设备且删除设备不删表(self):
        _, type_id, device1 = self._tree_fixture(device_name="一线")
        device2 = self._api(
            "post",
            "/api/admin/meter-binding-devices",
            {"typeId": type_id, "name": "二线"},
        ).json()["device"]["id"]
        for device_id in (device1, device2):
            res = self._api(
                "put",
                f"/api/admin/meter-binding-devices/{device_id}/meters",
                {"meterCodes": [self.m1.code]},
            )
            self.assertEqual(res.status_code, 200, res.content)

        self.assertEqual(MeterBindingAssignment.objects.filter(meter=self.m1).count(), 2)
        self._api("delete", f"/api/admin/meter-binding-devices/{device1}")
        self.assertTrue(EnergyMeter.objects.filter(code=self.m1.code).exists())
        self.assertEqual(
            MeterBindingAssignment.objects.filter(device_id=device2, meter=self.m1).count(), 1
        )

    def test_删除车间级联删除类型设备关系但保留计量点(self):
        ws_id, type_id, device_id = self._tree_fixture()
        self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device_id}/meters",
            {"meterCodes": [self.m1.code, self.m2.code]},
        )
        res = self._api("delete", f"/api/admin/meter-binding-workshops/{ws_id}")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(MeterBindingWorkshop.objects.filter(pk=ws_id).exists())
        self.assertFalse(MeterBindingType.objects.filter(pk=type_id).exists())
        self.assertFalse(MeterBindingDevice.objects.filter(pk=device_id).exists())
        self.assertEqual(MeterBindingAssignment.objects.count(), 0)
        self.assertTrue(EnergyMeter.objects.filter(code=self.m1.code).exists())

    def test_重名与类型能源修改校验(self):
        ws_id, type_id, _ = self._tree_fixture()
        self.assertEqual(
            self._api("post", "/api/admin/meter-binding-workshops", {"name": "绑定碳水"}).status_code,
            409,
        )
        self.assertEqual(
            self._api(
                "post",
                "/api/admin/meter-binding-types",
                {"workshopId": ws_id, "energy": "elec", "name": "生产用电"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self._api(
                "post",
                "/api/admin/meter-binding-devices",
                {"typeId": type_id, "name": "一线"},
            ).status_code,
            409,
        )
        res = self._api(
            "put", f"/api/admin/meter-binding-types/{type_id}", {"energy": "water"}
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("能源不可修改", res.json()["detail"])

    def test_配置绑定后分类树只返回绑定树(self):
        ws_id, type_id, device_id = self._tree_fixture()
        self._api(
            "put",
            f"/api/admin/meter-binding-devices/{device_id}/meters",
            {"meterCodes": [self.m1.code, self.m2.code]},
        )
        res = self._api("get", "/api/energy/meter-categories", {"kind": "elec"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data["tree"]), 1, "绑定模式不应再混入原始台账分类")
        ws = data["tree"][0]
        self.assertEqual(ws["workshop"], "绑定碳水")
        self.assertEqual(ws["workshopCode"], f"BWS-{ws_id}")
        self.assertTrue(ws["bindingDriven"])
        types = ws["types"]
        self.assertEqual(len(types), 1)
        self.assertEqual(types[0]["usageType"], "生产用电")
        self.assertTrue(types[0]["bindingDriven"])
        self.assertEqual(len(types[0]["bindings"]), 1)
        self.assertEqual(types[0]["bindings"][0]["name"], "一线")
        self.assertEqual(types[0]["bindings"][0]["meterCount"], 2)
        # 单块仪表用被引用的物理表，不含该类型的其它原始表
        self.assertEqual(
            sorted(d["code"] for d in types[0]["devices"]), ["TB-E1", "TB-E2"]
        )
        self.assertEqual(data["bindingCount"], 1)

    def test_没有绑定配置时分类树仍用原始台账(self):
        res = self._api("get", "/api/energy/meter-categories", {"kind": "elec"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        ws = next(w for w in data["tree"] if w["workshopCode"] == "WS-CARB")
        self.assertFalse(ws["bindingDriven"])
        types = {t["usageType"]: t for t in ws["types"]}
        self.assertIn("生产线用电", types)
        self.assertFalse(types["生产线用电"]["bindingDriven"])
        self.assertIn("TB-E1", [d["code"] for d in types["生产线用电"]["devices"]])
        self.assertEqual(data["bindingCount"], 0)


class VideoConfigTests(TestCase):
    """v1.7.5：视频监控网关 / RTSP 源由后台维护。

    现场必须能在前端直接改网关 IP、端口和每路摄像头的 RTSP 地址；
    大屏读取的公开接口**不能**把带账号密码的 RTSP 地址下发出去。
    """

    def _put(self, payload):
        return Client().put(
            "/api/admin/video-config",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_升级后自带默认通道(self):
        """迁移 0022 必须按旧静态配置回填，避免升级后大屏突然没画面。"""
        res = Client().get("/api/admin/video-config")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["gateway"]["host"], "10.113.1.61")
        self.assertEqual(data["gateway"]["apiPort"], 1984)
        self.assertEqual(data["gateway"]["base"], "http://10.113.1.61:1984")
        self.assertEqual(len(data["channels"]), 6)
        self.assertTrue(next(c for c in data["channels"] if c["lineCode"] == "W103")["enabled"])

    def test_保存网关与RTSP源并且大屏接口隐藏RTSP(self):
        res = self._put(
            {
                "gateway": {"host": "10.9.9.9", "apiPort": 1888, "webrtcPort": 8666, "enabled": True},
                "channels": [
                    {
                        "lineCode": "W103",
                        "lineName": "一线",
                        "channel": "CH01",
                        "stream": "line1",
                        "rtsp": "rtsp://admin:pwd@10.1.1.1:554/Streaming/Channels/102",
                        "resolution": "1920×1080",
                        "fps": 25,
                        "codec": "H.264",
                        "enabled": True,
                    }
                ],
            }
        )
        self.assertEqual(res.status_code, 200)
        cfg = VideoGatewayConfig.get_solo()
        self.assertEqual(cfg.host, "10.9.9.9")
        self.assertEqual(cfg.api_port, 1888)
        self.assertEqual(cfg.webrtc_port, 8666)
        ch = VideoChannel.objects.get(line_code="W103")
        self.assertEqual(ch.stream, "line1")
        self.assertIn("admin:pwd", ch.rtsp)

        public = Client().get("/api/energy/video-config")
        self.assertEqual(public.status_code, 200)
        body = public.json()
        w103 = next(c for c in body["channels"] if c["lineCode"] == "W103")
        self.assertNotIn("rtsp", w103)
        self.assertEqual(body["gateway"]["base"], "http://10.9.9.9:1888")

    def test_端口越界与非法RTSP返回400(self):
        bad_port = self._put({"gateway": {"host": "1.2.3.4", "apiPort": 70000}})
        self.assertEqual(bad_port.status_code, 400)
        bad_rtsp = self._put(
            {"gateway": {"host": "1.2.3.4"}, "channels": [{"lineCode": "W103", "rtsp": "http://x"}]}
        )
        self.assertEqual(bad_rtsp.status_code, 400)
        self.assertIn("rtsp://", bad_rtsp.json()["detail"])

    def test_产线主数据按nodeType只返回真实产线(self):
        """产线主数据页只展示有产量的 1—6 线；辅机节点仍留给计量点归属下拉。"""
        ws = ProductionLine.default_workshop()
        ProductionLine.objects.create(
            line_code="LINE-T1", line_name="测试产线", node_type=ProductionLine.NODE_LINE, parent=ws
        )
        ProductionLine.objects.create(
            line_code="AUX-T1", line_name="测试辅机", node_type=ProductionLine.NODE_AUX, parent=ws
        )
        res = Client().get("/api/admin/lines", {"nodeType": "line", "pageSize": 200})
        self.assertEqual(res.status_code, 200)
        rows = res.json()["list"]
        self.assertEqual([r["code"] for r in rows], ["LINE-T1"])
        self.assertTrue(all(r["nodeType"] == ProductionLine.NODE_LINE for r in rows))
        self.assertNotIn("AUX-T1", [r["code"] for r in rows])

        all_nodes = Client().get("/api/admin/lines", {"pageSize": 200}).json()["list"]
        self.assertIn("AUX-T1", [r["code"] for r in all_nodes])


class WaterDailyFallbackTests(TestCase):
    """v1.7.7：水表链路不稳时，用生产日 06:00 → 次日 06:00 的读数补日用量。

    口径：
      · 24 小时齐全 → 仍按小时之和（与电/汽一致，不改变既有数字）；
      · 小时不齐（含 0 小时）但两端 06:00 读数都在 → 用间隔 24 小时的直接读数相减；
      · 端点缺失或差值为负（换表/归零）→ 不补算，保留原来的 partial / missing。
    """

    DAY = datetime(2026, 10, 22).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.gw = EnergyGateway.objects.create(
            code="GW-WFB", name="水表补算网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="W-FB-01", name="车间进水总表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )

    def setUp(self):
        EnergyRaw.objects.filter(meter=self.meter).delete()
        EnergyHourly.objects.filter(meter=self.meter).delete()
        EnergyDaily.objects.filter(line=self.ws, energy_type=self.meter.energy_type).delete()
        # 上限用例会临时改 max_hourly，这里先归位，避免用例间互相污染
        EnergyMeter.objects.filter(pk=self.meter.pk).update(max_hourly=None)

    def _reading(self, when, value):
        EnergyRaw.objects.create(
            meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
            collect_time=when, reading=Decimal(value), ok=True,
        )

    def _hourly(self, count: int, value: str = "1"):
        for idx in range(count):
            stat_date, stat_hour = B.hour_bucket(self.DAY, idx)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal(value), quality=EnergyHourly.Q_OK,
            )

    def _daily_row(self):
        return EnergyDaily.objects.get(
            line=self.ws, energy_type=self.meter.energy_type, stat_date=self.DAY
        )

    def test_小时不齐时按日边界读数补算(self):
        self._hourly(10, "1")  # 只有 10 个小时
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "1120")

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.consumption, Decimal("120.000"))
        self.assertEqual(row.covered_count, 24, "边界补算成立时，日用量是完整的")
        self.assertEqual(row.quality, PeriodSummary.Q_PARTIAL, "逐小时不完整，仍标 partial")

        key = self.DAY.strftime("%Y-%m-%d")
        prow = S.period_rows(
            PeriodSummary.DIM_DAY, PeriodSummary.SCOPE_WORKSHOP, None,
            [key], now=B.day_end(self.DAY) + timedelta(days=1),
        )[key]
        self.assertEqual(prow.water_t, Decimal("120.000"))

    def test_24小时齐全时仍按小时之和(self):
        self._hourly(24, "1")  # 24 小时合计 24
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "1120")  # 边界差 120，不应覆盖小时值

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.consumption, Decimal("24.000"))
        self.assertEqual(row.covered_count, 24)
        self.assertEqual(row.quality, PeriodSummary.Q_OK)

    def test_缺少结束端点时不补算(self):
        self._hourly(10, "1")
        self._reading(B.day_start(self.DAY), "1000")  # 只有起点

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.consumption, Decimal("10.000"))
        self.assertEqual(row.covered_count, 10)
        self.assertEqual(row.quality, PeriodSummary.Q_PARTIAL)

    def test_边界差值为负时不补算(self):
        self._hourly(10, "1")
        self._reading(B.day_start(self.DAY), "1200")
        self._reading(B.day_end(self.DAY), "1100")  # 换表 / 归零

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.consumption, Decimal("10.000"), "负差值不能进合计")
        self.assertEqual(row.covered_count, 10)

    def test_边界差值超上限时告警并按估算补齐(self):
        """★ B-569 —— 超上限（> 24×max_hourly）的日值拒绝写入，写告警后按
        本月平均 ± 随机估算补齐，行标 estimated。上限拒绝（v1.9.3）保留。"""
        EnergyMeter.objects.filter(pk=self.meter.pk).update(max_hourly=Decimal("500"))
        self._hourly(10, "1")
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "13100")  # 差值 12100 > 24×500，判异常
        # 本月先有两个真实日值（120 / 100）→ 估算依据 = 平均 110
        EnergyDaily.objects.create(
            line=self.ws, energy_type=self.meter.energy_type,
            stat_date=self.DAY - timedelta(days=10), consumption=Decimal("120"),
            unit="t", quality=PeriodSummary.Q_PARTIAL,
        )
        EnergyDaily.objects.create(
            line=self.ws, energy_type=self.meter.energy_type,
            stat_date=self.DAY - timedelta(days=11), consumption=Decimal("100"),
            unit="t", quality=PeriodSummary.Q_PARTIAL,
        )

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.quality, PeriodSummary.Q_ESTIMATED, "异常日转估算，行标 estimated")
        self.assertGreaterEqual(row.consumption, Decimal("-80"))
        self.assertLessEqual(row.consumption, Decimal("310"))
        self.assertNotEqual(row.consumption, Decimal("12100"), "异常大数绝不能写进日汇总")
        # 告警：该日被拒绝的事实必须留痕
        alarm = EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_WATER_DAILY).first()
        self.assertIsNotNone(alarm, "超上限日值必须写告警")
        self.assertIn("超上限", alarm.content)
        # 确定性：同一天重算两次结果一致（重跑汇总不能让估算漂移）
        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=2))
        self.assertEqual(self._daily_row().consumption, row.consumption)

    def test_边界差值在上限内时照常补算(self):
        """上限只拦异常：贴近 24×max_hourly 但没超的合法日用量照常补算。"""
        EnergyMeter.objects.filter(pk=self.meter.pk).update(max_hourly=Decimal("500"))
        self._hourly(10, "1")
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "11999")  # 差值 10999 < 12000

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.consumption, Decimal("10999.000"))
        self.assertEqual(row.covered_count, 24)

    def test_计量点诊断命令输出全链路(self):
        """v1.9.4：meter_diagnose 一条命令输出采集→小时→日汇总→补算五段排查数据。"""
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "1120")
        self._hourly(10, "1")
        EnergyMeter.objects.filter(pk=self.meter.pk).update(max_hourly=Decimal("500"))

        out = StringIO()
        call_command(
            "meter_diagnose", "--meter", "W-FB-01", "--since", self.DAY.isoformat(),
            stdout=out,
        )
        text = out.getvalue()
        self.assertIn("① 计量点概况", text)
        self.assertIn("② 原始读数", text)
        # --since 起只看 7 天，两条边界读数分属 10-22 / 10-23 各 1 条
        self.assertEqual(text.count("成功    1 条"), 2)
        self.assertIn("③ 小时差值质量", text)
        self.assertIn("④ 日汇总行", text)
        self.assertIn("⑤ 日边界补算现状", text)
        self.assertIn("补算上限 = max_hourly×24 = 12000.000", text)
        self.assertIn("补算值 120.000", text, "日边界差值 120 应能正常补算出来")

    def test_大屏昨日用水也走同一补算口径(self):
        """`_utility_metric` 的昨日合计是另一条直接读小时表的路径，必须同口径。"""
        self._hourly(8, "1")
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "1120")

        # 现在 = 生产日 D+1 的 08:00（D 已结束、D+1 不在本用例关心的范围）
        now = B.day_start(self.DAY + timedelta(days=1)) + timedelta(hours=2)
        data = build_overview(now=now, closed=False)
        self.assertEqual(data["workshop"]["yesterday"]["waterT"], 120.0)

    def test_大屏进行中小时的水尖峰同样丢弃(self):
        """★ v1.13.2（B-572）回归 —— 大屏水/汽图「进行中」一格也要过异常上限。

        生产实测（2026-12-18 14:36，还没到 15 点）：14 时格子已经画着 2956519.5 t
        —— 市政水表 14:00→14:15 漂移 +295.65 万（上限 500），13 时同一个尖峰
        已被整点结算丢弃，14 时（进行中）的参考值却没判定。修复后该格必须
        如实缺数（None），瞬时流量与本生产日累计不得被它抬高。
        """
        EnergyMeter.objects.filter(pk=self.meter.pk).update(max_hourly=Decimal("500"))
        # 现在 = 生产日 DAY 次日 08:30，进行中的是第 2 格（08 时）
        now = datetime(2026, 10, 23, 8, 30)
        self._reading(datetime(2026, 10, 23, 8, 0, 11), "1575342")
        self._reading(datetime(2026, 10, 23, 8, 15, 3), "4531861.5")  # Δ = +2956519.5

        data = build_overview(now=now, closed=False)
        water = data["workshop"]["utility"]["water"]
        self.assertIsNone(water["trend"][2], "进行中小时的尖峰参考值必须丢弃，如实缺数")
        self.assertIsNone(water["rateNow"], "尖峰格不应再给瞬时流量")
        self.assertIsNone(water["today"], "没有任何可信小时时，本生产日累计不应被尖峰撑起来")


class PlcProductionTests(TestCase):
    """v1.8.0：S7-200 SMART 产量采集（模拟模式）与产量计量绑定。"""

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W801", line_name="产量一线", node_type=ProductionLine.NODE_LINE,
            parent=cls.ws, rated=24000, product="测试产品 500ml",
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-PLC-T", name="PLC 测试网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.device = PlcDevice.objects.create(
            code="PLC-T1", name="测试 PLC", mode=PlcDevice.MODE_SIMULATED, host="127.0.0.1",
        )
        cls.point = PlcPoint.objects.create(
            code="P-T1", name="02 箱数", device=cls.device, area=PlcPoint.AREA_DB,
            db_number=1, start_offset=0, data_type=PlcPoint.DT_UINT32,
            role=PlcPoint.ROLE_CASE,
            counter_mode=PlcPoint.MODE_CUMULATIVE, unit="箱",
            sim_base=Decimal("1000"), sim_rate=Decimal("100"),
        )
        # v1.9.1：品相 / 容量 / 入数编码点（瞬时值）+ 默认映射
        cls.p_variety = PlcPoint.objects.create(
            code="P-VARIETY", name="品相", device=cls.device, role=PlcPoint.ROLE_VARIETY,
            counter_mode=PlcPoint.MODE_INSTANT, sim_base=0, sim_rate=0, unit="",
        )
        cls.p_capacity = PlcPoint.objects.create(
            code="P-CAPACITY", name="容量", device=cls.device, role=PlcPoint.ROLE_CAPACITY,
            counter_mode=PlcPoint.MODE_INSTANT, sim_base=0, sim_rate=0, unit="",
        )
        cls.p_in_count = PlcPoint.objects.create(
            code="P-INCOUNT", name="入数", device=cls.device, role=PlcPoint.ROLE_IN_COUNT,
            counter_mode=PlcPoint.MODE_INSTANT, sim_base=0, sim_rate=0, unit="",
        )
        cls.code_points = [cls.p_variety, cls.p_capacity, cls.p_in_count]
        # 0033 迁移会预置默认编码；测试用 update_or_create 固定成本用例需要的值
        VarietyCode.objects.update_or_create(code=0, defaults={"name": "百事"})
        CapacityCode.objects.update_or_create(
            code=0, defaults={"capacity_ml": 300, "standard_in_count": 24}
        )
        InCountCode.objects.update_or_create(code=0, defaults={"in_count": 24})
        cls.b_ws = ProductionBindingWorkshop.objects.create(name="产量测试车间")
        cls.b_type = ProductionBindingType.objects.create(workshop=cls.b_ws, name="灌装产量")
        cls.b_device = ProductionBindingDevice.objects.create(
            type=cls.b_type, name="一线灌装", line=cls.line, counts_output=True,
        )
        for p in (cls.point, *cls.code_points):
            ProductionBindingAssignment.objects.create(device=cls.b_device, point=p)

    def setUp(self):
        ProductionHourly.objects.filter(line=self.line).delete()
        ProductionRealtime.objects.filter(line=self.line).delete()
        PlcReading.objects.all().delete()
        for point in (self.point, *self.code_points):
            point.refresh_from_db()
            point.last_value = None
            point.last_at = None
            point.last_ok = None
            point.last_error = ""
            point.realtime_last_value = None
            point.realtime_last_at = None
            point.max_hourly = None
            point.save()
        self.device.refresh_from_db()
        self.device.last_realtime_at = None
        self.device.save(update_fields=["last_realtime_at"])

    def _api(self, method: str, url: str, payload: dict | None = None):
        client = Client()
        if method == "get":
            return client.get(url, payload or {})
        if method == "delete":
            return client.delete(url)
        return getattr(client, method)(
            url, data=json.dumps(payload or {}), content_type="application/json"
        )

    def test_模拟累计值按两次读数差写入小时产量(self):
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        first = plc_service.collect_device(self.device, now=t1, force_simulated=True)
        self.assertTrue(first["ok"])
        self.assertEqual(first["written"], 0, "首次采集只建立基准，不应写产量")
        self.assertFalse(ProductionHourly.objects.filter(line=self.line).exists())

        t2 = datetime(2026, 11, 20, 11, 0, 0)
        second = plc_service.collect_device(self.device, now=t2, force_simulated=True)
        self.assertTrue(second["ok"])
        self.assertEqual(second["written"], 1)
        row = ProductionHourly.objects.get(line=self.line, stat_date=t2.date(), stat_hour=10)
        self.assertEqual(row.output, Decimal("100.000"))
        self.assertEqual(row.source, ProductionHourly.SOURCE_PLC)

    def test_if_due每小时只采集一次(self):
        """v1.8.4：与能源一致，整点后第一轮采完，本小时剩余轮次跳过。"""
        cmd = collect_production.Command()
        t = datetime(2026, 11, 20, 10, 5)
        self.assertEqual(cmd._due_devices([self.device], now=t), [self.device])
        plc_service.collect_device(self.device, now=t, force_simulated=True)
        self.assertEqual(
            cmd._due_devices([self.device], now=datetime(2026, 11, 20, 10, 10)),
            [],
            "本小时已采集成功的设备不应重复读取",
        )
        self.assertEqual(
            cmd._due_devices([self.device], now=datetime(2026, 11, 20, 11, 5)),
            [self.device],
            "下一个整点应重新采集",
        )

    def test_车间小时产量为六线之和_0照常显示(self):
        """v1.8.5：已接入的线都有值（含 0）才给合计；任一线缺数则整小时留空。"""
        line2 = ProductionLine.objects.create(
            line_code="W803", line_name="产量三线", node_type=ProductionLine.NODE_LINE,
            parent=self.ws, rated=24000, product="测试产品 500ml",
        )
        day = datetime(2026, 11, 20).date()
        idx = B.hour_index(day, day, 10)
        # 第二条线只有 9 点的数据 → 说明它「已接入」，但 10 点缺数
        ProductionHourly.objects.create(
            line=line2, stat_date=day, stat_hour=9, output=Decimal("50"),
            quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
        )
        ProductionHourly.objects.create(
            line=self.line, stat_date=day, stat_hour=10, output=Decimal("100"),
            quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
        )
        data = build_overview(datetime(2026, 11, 20, 10, 30))["workshop"]
        self.assertIsNone(data["hours"][idx]["output"], "任一线缺数时不能用部分线求和冒充车间")

        # 第二条线 10 点确实为 0：0 是有效产量，必须照常求和
        ProductionHourly.objects.create(
            line=line2, stat_date=day, stat_hour=10, output=Decimal("0"),
            quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
        )
        data2 = build_overview(datetime(2026, 11, 20, 10, 30))["workshop"]
        self.assertEqual(data2["hours"][idx]["output"], 100, "0 也是有效产量，不能当成缺数")

    def test_清空采集数据保留主数据(self):
        """clear_measurements 只删采集/统计结果，产线与点位主数据保留。"""
        self.point.last_value = Decimal("123")
        self.point.save(update_fields=["last_value"])
        PlcReading.objects.create(
            point=self.point, collect_time=datetime(2026, 11, 20, 10, 5), value=Decimal("123")
        )
        ProductionHourly.objects.create(
            line=self.line, stat_date=datetime(2026, 11, 20).date(), stat_hour=10,
            output=Decimal("100"), quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
        )
        call_command("clear_measurements", "--yes", stdout=StringIO())
        self.assertFalse(PlcReading.objects.exists())
        self.assertFalse(ProductionHourly.objects.exists())
        self.assertTrue(PlcPoint.objects.filter(pk=self.point.pk).exists())
        self.point.refresh_from_db()
        self.assertIsNone(self.point.last_value)

    def test_箱数乘入数除标准入数换算标箱(self):
        """v1.9.1：标箱 = 箱数 × 实际入数 ÷ 容量对应的标准入数。"""
        CapacityCode.objects.filter(code=0).update(standard_in_count=15)
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        t2 = t1 + timedelta(hours=1)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t2, force_simulated=True)

        counter = ProductionCounterHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertEqual(counter.cases, Decimal("100.0"))
        self.assertEqual(counter.in_count, 24)
        self.assertEqual(counter.ml, 300)
        self.assertEqual(counter.factor, Decimal("15"))
        self.assertEqual(counter.variety_name, "百事")

        case_row = ProductionCaseHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        # 100 箱 × 24 ÷ 15 = 160 标箱
        self.assertEqual(case_row.standard_cases, Decimal("160"))
        self.assertTrue(case_row.rule_matched)
        self.assertEqual(
            ProductionHourly.objects.get(line=self.line, stat_date=t1.date(), stat_hour=10).output,
            Decimal("160"),
            "页面显示产量取标箱数",
        )
        self.line.refresh_from_db()
        self.assertEqual(self.line.product, "百事/300/24", "产线当前产品 = 品相/容量/实际入数 三段式")

    def test_编码2映射七喜500入数8时按标准入数15换算标箱(self):
        """现场口径：品相 2=七喜、容量 2=500ml、入数 2=8，296 箱 → 296×8÷15=158 标箱。"""
        VarietyCode.objects.update_or_create(code=2, defaults={"name": "七喜"})
        CapacityCode.objects.update_or_create(
            code=2, defaults={"capacity_ml": 500, "standard_in_count": 15}
        )
        InCountCode.objects.update_or_create(code=2, defaults={"in_count": 8})
        for point in self.code_points:
            point.sim_base = Decimal("2")
            point.sim_rate = Decimal("0")
            point.save(update_fields=["sim_base", "sim_rate"])
        self.point.sim_base = Decimal("1000")
        self.point.sim_rate = Decimal("296")
        self.point.save(update_fields=["sim_base", "sim_rate"])

        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)

        counter = ProductionCounterHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertEqual(counter.cases, Decimal("296.0"))
        self.assertEqual(counter.variety_code, 2)
        self.assertEqual(counter.capacity_code, 2)
        self.assertEqual(counter.in_count_code, 2)
        self.assertEqual(counter.in_count, 8)
        self.assertEqual(counter.ml, 500)
        self.assertEqual(counter.factor, Decimal("15"))

        case_row = ProductionCaseHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertEqual(case_row.standard_cases, Decimal("158"))
        self.assertTrue(case_row.rule_matched)
        self.assertEqual(
            ProductionHourly.objects.get(line=self.line, stat_date=t1.date(), stat_hour=10).output,
            Decimal("158"),
        )
        self.line.refresh_from_db()
        self.assertEqual(self.line.product, "七喜/500/8", "产线当前产品 = 品相/容量/实际入数 三段式")

    def test_10分钟实时采集独立基准并回写VD200与VD204(self):
        """实时采集不碰小时基准，写实时表；VD200 写滚动 1 小时差值、VD204 写 10 分钟差值。"""
        VarietyCode.objects.update_or_create(code=2, defaults={"name": "七喜"})
        CapacityCode.objects.update_or_create(
            code=2, defaults={"capacity_ml": 500, "standard_in_count": 15}
        )
        InCountCode.objects.update_or_create(code=2, defaults={"in_count": 8})
        for point in self.code_points:
            point.sim_base = Decimal("2")
            point.sim_rate = Decimal("0")
            point.save(update_fields=["sim_base", "sim_rate"])

        self.device.mode = PlcDevice.MODE_SNAP7
        self.device.host = "127.0.0.1"
        self.device.save(update_fields=["mode", "host"])
        # 小时基准保持一个明显的旧值，实时采集不能改它
        self.point.last_value = Decimal("5000")
        self.point.last_at = datetime(2026, 11, 20, 9, 0, 0)
        self.point.save(update_fields=["last_value", "last_at"])

        def results(case_value: str):
            return [
                {"point": self.point, "value": Decimal(case_value), "error": ""},
                *[
                    {"point": p, "value": Decimal("2"), "error": ""}
                    for p in self.code_points
                ],
            ]

        times = [
            datetime(2026, 11, 20, 10, 0, 0),
            datetime(2026, 11, 20, 10, 10, 0),
            datetime(2026, 11, 20, 11, 0, 0),
            datetime(2026, 11, 20, 11, 10, 0),
        ]
        with mock.patch.object(
            plc_service,
            "read_points",
            side_effect=[results("1000"), results("1296"), results("1300"), results("1302")],
        ), mock.patch.object(plc_service, "_write_realtime_cases") as write:
            for moment in times:
                plc_service.collect_device_realtime(self.device, now=moment)

        self.point.refresh_from_db()
        self.assertEqual(self.point.last_value, Decimal("5000"), "实时采集不能改小时基准")
        self.assertEqual(self.point.realtime_last_value, Decimal("1302.000"))

        rows = list(ProductionRealtime.objects.order_by("stat_time"))
        self.assertEqual([r.stat_hour for r in rows], [10, 10, 11])
        self.assertEqual([r.cases for r in rows], [Decimal("296.000"), Decimal("4.000"), Decimal("2.000")])
        self.assertEqual(
            [r.hour_cases for r in rows],
            [Decimal("296.000"), Decimal("300.000"), Decimal("2.000")],
            "跨整点后本小时累计应重新从 0 开始",
        )
        self.assertEqual(
            [c.args for c in write.call_args_list],
            [
                (self.device, Decimal("296.000"), Decimal("296.000")),
                (self.device, Decimal("300.000"), Decimal("4.000")),
                # v1.9.4：11:10 的 VD200 = 最近 1 小时差值 = 槽 [10:20, 11:10] 之和
                # = 4 + 2 = 6，正好等于读数 11:10 − 10:10 = 1302 − 1296（telescoping）
                (self.device, Decimal("6.000"), Decimal("2.000")),
            ],
        )
        # 实时采集不写小时产量/标箱表
        self.assertFalse(ProductionCounterHourly.objects.exists())
        self.assertFalse(ProductionCaseHourly.objects.exists())
        self.assertFalse(ProductionHourly.objects.exists())
        self.assertEqual(
            plc_service._hourly_cases_payload(Decimal("296")),
            bytearray(struct.pack(">i", 296)),
        )

    def test_实时回写同时写VD200滚动一小时差值与VD204十分钟差值(self):
        """v1.9.4：VD200 = 最近 1 小时产量差值（滚动窗口），不再是小时累计。"""
        class FakeClient:
            def __init__(self):
                self.store = {}

            def db_write(self, db_number, start, data):
                self.store[(db_number, start)] = bytes(data)

            def disconnect(self):
                pass

        fake = FakeClient()
        with mock.patch.object(plc_service, "_connect_client", return_value=fake):
            plc_service._write_realtime_cases(
                self.device, Decimal("300"), Decimal("4")
            )

        self.assertEqual(
            fake.store[(plc_service.HOURLY_CASES_DB, plc_service.HOURLY_CASES_OFFSET)],
            struct.pack(">i", 300),
        )
        self.assertEqual(
            fake.store[(plc_service.HOURLY_CASES_DB, plc_service.REALTIME_CASES_OFFSET)],
            struct.pack(">i", 4),
        )

    def test_VD200滚动差值在缺槽时按现有槽求和(self):
        """缺槽（某次读取失败）时滚动差值宁可偏小也不伪造。

        8:20 成功、8:30 失败、8:40 成功（差值跨了 20 分钟）、8:50 成功；
        8:50 的 VD200 = 窗口 [8:00, 8:50] 内现有槽之和（10+30+10=50），
        缺的那一槽不补、不猜。
        """
        self.device.mode = PlcDevice.MODE_SNAP7
        self.device.host = "127.0.0.1"
        self.device.save(update_fields=["mode", "host"])

        def ok(value: str):
            return [{"point": self.point, "value": Decimal(value), "error": ""}]

        fail = [{"point": self.point, "value": None, "error": "read timeout"}]

        with mock.patch.object(
            plc_service,
            "read_points",
            side_effect=[ok("1000"), ok("1010"), fail, ok("1030"), ok("1040")],
        ), mock.patch.object(plc_service, "_write_realtime_cases") as write:
            for minute in (10, 20, 30, 40, 50):
                plc_service.collect_device_realtime(
                    self.device, now=datetime(2026, 11, 20, 8, minute, 0)
                )

        rows = list(ProductionRealtime.objects.order_by("stat_time"))
        # 8:20 槽 = 10；8:30 失败无行；8:40 槽 = 20（跨缺口的差值 1030−1010）；8:50 槽 = 10
        self.assertEqual(
            [(r.stat_time.minute, r.cases) for r in rows],
            [(20, Decimal("10.000")), (40, Decimal("20.000")), (50, Decimal("10.000"))],
        )
        # 最后一次回写：窗口 [8:00, 8:50] 现有槽之和 = 40；VD204 = 本次 10 分钟差值 10
        self.assertEqual(write.call_args_list[-1].args[1:], (Decimal("40.000"), Decimal("10.000")))

    def test_实时采集按10分钟槽位对齐整分判断是否到期(self):
        """v1.9.5：--if-due 按「本 10 分钟槽」判定，回写落在 :00/:10/:20… 整分上。

        旧口径「距上次 ≥600 秒」会让节拍随循环相位漂移到 :07/:17/:27；
        槽位判定下：同槽内的下一个刻度不再重复采，跨槽的第一个刻度触发。
        """
        cmd = collect_production_realtime.Command()
        wrote = datetime(2026, 11, 20, 10, 10, 0)
        self.device.last_realtime_at = wrote
        self.device.save(update_fields=["last_realtime_at"])

        # 同槽（10:10 槽）内，无论过了几分钟都不重复采
        self.assertEqual(cmd._due_devices([self.device], now=datetime(2026, 11, 20, 10, 11, 0)), [])
        self.assertEqual(cmd._due_devices([self.device], now=datetime(2026, 11, 20, 10, 19, 59)), [])
        # 跨槽后的第一个刻度（10:20 整分）触发
        self.assertEqual(
            cmd._due_devices([self.device], now=datetime(2026, 11, 20, 10, 20, 0)),
            [self.device],
        )
        # 容器 10:07 才首采、10:10 起新槽 → 10:10 触发（旧口径要等到 10:17，这正是漂移的根源）
        self.device.last_realtime_at = datetime(2026, 11, 20, 10, 7, 0)
        self.device.save(update_fields=["last_realtime_at"])
        self.assertEqual(
            cmd._due_devices([self.device], now=datetime(2026, 11, 20, 10, 10, 0)),
            [self.device],
        )
        # 从没采过的设备任何时候都到期
        self.device.last_realtime_at = None
        self.device.save(update_fields=["last_realtime_at"])
        self.assertEqual(cmd._due_devices([self.device], now=wrote), [self.device])

    def test_种子命令为容量补齐默认标准入数15(self):
        call_command("seed_product_codes", stdout=StringIO())
        self.assertEqual(CapacityCode.objects.get(code=2).standard_in_count, 15)

    def test_种子命令兼容同编码绑定多线别(self):
        """★ B-573 回归 —— 同一 code 已按线别存多行时，seed 不得崩、不得重复建行。

        生产实测 2026-12-18：现场用 v1.13.1 的多线别绑定把同一编码挂到 3 个线别，
        容器重启时 entrypoint 的 seed_product_codes 用 get_or_create(code=…)
        撞 MultipleObjectsReturned 当场退出，backend 反复重启起不来。
        种子的语义是「只补缺失编码」：任一同码行存在就跳过。
        """
        call_command("seed_product_codes", stdout=StringIO())  # 先铺默认行
        line_a = ProductionLine.objects.create(line_code="B7", line_name="七线")
        line_b = ProductionLine.objects.create(line_code="B8", line_name="八线")
        # 现场操作：同一编码 0 按线别各建一行，与默认全局行并存 → 同码 3 行
        for ln in (line_a, line_b):
            row = VarietyCode.objects.create(code=0, name=f"百事-{ln.line_code}", sort=0)
            row.lines.add(ln)

        call_command("seed_product_codes", stdout=StringIO())  # 旧实现在这里抛 MultipleObjectsReturned
        self.assertEqual(VarietyCode.objects.filter(code=0).count(), 3, "不新增重复行")
        call_command("seed_product_codes", stdout=StringIO())  # 幂等再跑一遍也不崩

    def test_低于统计下限的小时箱数按0入库(self):
        """v1.8.8：低于系统参数下限的小时箱数直接写 0，避免电眼误触污染统计。"""
        SystemParam.objects.update_or_create(
            key="data_quality.min_hourly_cases",
            defaults={
                "name": "小时单箱统计下限",
                "value": Decimal("5"),
                "unit": "标箱",
                "group": "数据质量",
            },
        )
        # 箱数点位每小时 2 箱（映射后同为 2 标箱），低于下限 5
        self.point.sim_base = Decimal("0")
        self.point.sim_rate = Decimal("2")
        self.point.save(update_fields=["sim_base", "sim_rate"])

        t1 = datetime(2026, 11, 20, 10, 0, 0)
        t2 = t1 + timedelta(hours=1)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t2, force_simulated=True)

        row = ProductionCaseHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertEqual(row.standard_cases, Decimal("0"), "2 箱 < 下限 5，按 0 入库")
        self.assertEqual(
            ProductionHourly.objects.get(line=self.line, stat_date=t1.date(), stat_hour=10).output,
            Decimal("0"),
            "页面显示产量同样为 0",
        )

    def test_PLC历史读数返回原始值与本小时差值(self):
        # v1.8.4：小时差值 = 本小时最后一条 − 上一小时最后一条成功读数
        PlcReading.objects.create(point=self.point, collect_time=datetime(2026, 11, 20, 9, 55), value=Decimal("880"))
        PlcReading.objects.create(point=self.point, collect_time=datetime(2026, 11, 20, 10, 5), value=Decimal("1000"))
        PlcReading.objects.create(point=self.point, collect_time=datetime(2026, 11, 20, 10, 55), value=Decimal("1120"))
        PlcReading.objects.create(
            point=self.point, collect_time=datetime(2026, 11, 20, 10, 30),
            value=None, ok=False, error="timeout",
        )
        res = self._api(
            "get", "/api/admin/plc-readings",
            {"from": "2026-11-20 10", "to": "2026-11-20 11", "device": self.device.id},
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["total"], 3)
        first = body["list"][0]
        self.assertEqual(first["point"], self.point.code)
        self.assertEqual(first["value"], 1120.0)
        self.assertEqual(first["hourDelta"], 240.0)
        self.assertEqual(first["hourStatus"], "ok")

    def test_部分产线无产量时数据中心不抛500(self):
        """v1.8.3：车间产量求和对 None 直接 int() 会让首页/大屏 500。"""
        ProductionLine.objects.create(
            line_code="W802", line_name="产量二线", node_type=ProductionLine.NODE_LINE,
            parent=self.ws, rated=24000, product="测试产品 500ml",
        )
        ProductionHourly.objects.create(
            line=self.line, stat_date=datetime(2026, 11, 20).date(), stat_hour=10,
            output=Decimal("100"), quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
        )
        data = build_overview(datetime(2026, 11, 20, 10, 30))["workshop"]
        self.assertEqual(data["today"]["output"], 100)

    def test_编码点按瞬时值采集不计算差值(self):
        """v1.9.1：品相 / 容量 / 入数是当前选择的无符号编码，不参与累计差值。"""
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)

        for point in self.code_points:
            values = list(
                PlcReading.objects.filter(point=point).values_list("value", flat=True)
            )
            self.assertEqual(values, [Decimal("0"), Decimal("0")], f"{point.code} 应原样采集瞬时值")

        counter = ProductionCounterHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertEqual(counter.variety_code, 0)
        self.assertEqual(counter.capacity_code, 0)
        self.assertEqual(counter.in_count_code, 0)

    def test_未配置标准入数时标箱为0且标记映射不完整(self):
        """v1.9.1：容量未配置标准入数时不兜底，标箱写 0 并标记映射不完整。"""
        CapacityCode.objects.filter(code=0).update(standard_in_count=None)
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)

        case_row = ProductionCaseHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertEqual(case_row.standard_cases, Decimal("0"))
        self.assertFalse(case_row.rule_matched)
        self.assertIn("编码映射不完整", case_row.note)
        self.assertEqual(
            ProductionHourly.objects.get(line=self.line, stat_date=t1.date(), stat_hour=10).output,
            Decimal("0"),
        )
        self.line.refresh_from_db()
        self.assertEqual(self.line.product, "百事/300/24", "标准入数缺失时当前产品仍应更新（入数段照常显示）")

    def test_入数映射缺失时当前产品入数段以减号占位(self):
        """v1.13.3：三段式「品相/容量/入数」在入数映射缺失时用「-」占位。

        现场要求品相 / 容量 / 入数三段都要显示；入数编码映射没配时不能
        悄悄退回两段式（缺哪一段要一眼可见），品相 + 容量有值就照常更新。
        """
        InCountCode.objects.filter(code=0).update(enabled=False)
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)

        self.line.refresh_from_db()
        self.assertEqual(self.line.product, "百事/300/-", "入数映射缺失时第三段以「-」占位")
        case_row = ProductionCaseHourly.objects.get(
            line=self.line, stat_date=t1.date(), stat_hour=10
        )
        self.assertIn("入数", case_row.note, "映射不完整的说明仍要指出缺的是入数")

    def test_编码映射接口CRUD(self):
        created = self._api(
            "post", "/api/admin/product-codes/create",
            {"kind": "capacity", "code": 9, "capacityMl": 600, "standardInCount": 15},
        )
        self.assertEqual(created.status_code, 200, created.content)
        row = created.json()["row"]
        self.assertEqual(row["standardInCount"], 15)

        rows = self._api("get", "/api/admin/product-codes")
        self.assertEqual(rows.status_code, 200)
        body = rows.json()
        self.assertEqual(body["capacities"][0]["capacityMl"], 300)
        self.assertTrue(any(r["code"] == 9 for r in body["capacities"]))

        updated = self._api(
            "put", f"/api/admin/product-codes/capacity/{row['id']}",
            {"standardInCount": 16},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["row"]["standardInCount"], 16)

        deleted = self._api("delete", f"/api/admin/product-codes/capacity/{row['id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(CapacityCode.objects.filter(code=9).exists())

    def test_用量区间返回产量与单耗序列(self):
        case_row, _ = ProductionCaseHourly.objects.get_or_create(
            line=self.line, stat_date=datetime(2026, 11, 20).date(), stat_hour=8,
            defaults={"standard_cases": Decimal("10"), "in_count": 12, "ml": 330, "factor": Decimal("1.25")},
        )
        # 同小时放一条电表用量，验证单耗 = 用量 ÷ 标箱
        meter = EnergyMeter.objects.create(
            code="E-CASE-UT", name="标箱单耗测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=self.gw,
            slave=20, register=1000,
        )
        EnergyHourly.objects.create(
            meter=meter, line=self.line, energy_type=meter.energy_type,
            stat_date=datetime(2026, 11, 20).date(), stat_hour=8,
            consumption=Decimal("25"), quality=EnergyHourly.Q_OK,
        )
        res = self._api(
            "get", "/api/energy/range",
            {
                "date": "2026-11-20", "granularity": "hour", "scope": "line",
                "line": self.line.line_code, "kind": "elec", "workshop": f"BWS-{self.b_ws.id}",
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["production"]["unit"], "标箱")
        self.assertIn(10.0, [v for v in body["production"]["values"] if v is not None])
        self.assertTrue(body["unitConsumption"]["unit"].endswith("/标箱"))

    def test_单耗图标准线按口径下发(self):
        """v1.13.4/5：/api/energy/range 的 unitConsumption.standard —— 单耗图虚线数据源。

        口径：选到具体产线 → 该线当前产品容量（测试产品 500ml → 500ml）对应的电标准；
        车间合计等其他口径 → 「车间标准单耗」配置（迁移种子电=0.56；v1.13.4 时车间
        尚无配置曾不下发，v1.13.5 配置可设后恢复下发）。未标定 → None，前端不画线。
        """
        StandardUnitConsumption.objects.create(
            line=self.line, energy_type=etype(), bottle_capacity="500ml", value=Decimal("8.5")
        )
        base = {"date": "2026-11-20", "granularity": "hour", "kind": "elec", "workshop": f"BWS-{self.b_ws.id}"}

        res_line = self._api(
            "get", "/api/energy/range", {**base, "scope": "line", "line": self.line.line_code}
        )
        self.assertEqual(res_line.status_code, 200, res_line.content)
        self.assertEqual(
            res_line.json()["unitConsumption"]["standard"],
            8.5,
            "选线 → 该线当前容量的电标准",
        )

        res_all = self._api("get", "/api/energy/range", base)
        self.assertEqual(res_all.status_code, 200, res_all.content)
        # v1.13.5 起车间标准可配置（迁移种子电=0.56），车间口径下发车间标准值
        self.assertEqual(
            res_all.json()["unitConsumption"].get("standard"),
            0.56,
            "车间合计口径 → 车间标准单耗配置（种子 0.56）",
        )

        # 未标定的线 → None（前端不画线）；三段式产品同样按容量段解析
        self.line.product = "百事/550/24"
        self.line.save(update_fields=["product"])
        StandardUnitConsumption.objects.create(
            line=self.line, energy_type=etype(), bottle_capacity="550ml", value=Decimal("9.1")
        )
        res_alt = self._api(
            "get", "/api/energy/range", {**base, "scope": "line", "line": self.line.line_code}
        )
        self.assertEqual(
            res_alt.json()["unitConsumption"]["standard"],
            9.1,
            "三段式产品的容量段（550）应能匹配到 550ml 标准",
        )

    def test_小时单箱低于参数下限时该小时单耗不统计(self):
        """v1.8.8：停产时电眼误触发的小产量不让单耗出现异常尖峰。"""
        SystemParam.objects.update_or_create(
            key="data_quality.min_hourly_cases",
            defaults={
                "name": "小时单箱统计下限",
                "value": Decimal("5"),
                "unit": "标箱",
                "group": "数据质量",
            },
        )
        day = datetime(2026, 11, 20).date()
        meter = EnergyMeter.objects.create(
            code="E-THRESH", name="阈值测试表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=self.gw,
            slave=21, register=1000,
        )
        # 08 点正常（10 箱 / 25 kWh）；09 点电眼误触发（1 箱）；10 点正常停产（均为 0）
        for hour, cases, kwh in ((8, "10", "25"), (9, "1", "25"), (10, "0", "0")):
            ProductionCaseHourly.objects.create(
                line=self.line, stat_date=day, stat_hour=hour,
                standard_cases=Decimal(cases),
            )
            EnergyHourly.objects.create(
                meter=meter, line=self.line, energy_type=meter.energy_type,
                stat_date=day, stat_hour=hour,
                consumption=Decimal(kwh), quality=EnergyHourly.Q_OK,
            )
        res = self._api(
            "get", "/api/energy/range",
            {
                "date": "2026-11-20", "granularity": "hour", "scope": "line",
                "line": self.line.line_code, "kind": "elec", "workshop": f"BWS-{self.b_ws.id}",
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        # 生产日窗口是 06:00 → 次日 05:59，08 / 09 / 10 点分别落在索引 2 / 3 / 4
        units = body["unitConsumption"]["values"]
        self.assertEqual(units[2], 2.5)
        self.assertIsNone(units[3], "1 箱低于下限 5，该小时不参与单耗统计")
        self.assertEqual(units[4], 0.0, "成功采到的 0 要显示 0，不是 --")

    def test_日粒度选产线时低于下限的产量不参与单耗(self):
        """v1.8.8：日粒度 + 单条产线，产量低于下限时同样不计算单耗。"""
        SystemParam.objects.update_or_create(
            key="data_quality.min_hourly_cases",
            defaults={
                "name": "小时单箱统计下限",
                "value": Decimal("100"),
                "unit": "标箱",
                "group": "数据质量",
            },
        )
        day = datetime(2026, 11, 20).date()
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=day, stat_hour=8,
            standard_cases=Decimal("11"),
        )
        meter = EnergyMeter.objects.create(
            code="E-DAY-THRESH", name="日粒度阈值表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=self.line, gateway=self.gw,
            slave=22, register=1000,
        )
        EnergyHourly.objects.create(
            meter=meter, line=self.line, energy_type=meter.energy_type,
            stat_date=day, stat_hour=8, consumption=Decimal("25"),
            quality=EnergyHourly.Q_OK,
        )
        res = self._api(
            "get", "/api/energy/range",
            {
                "date": "2026-11-20", "granularity": "day", "scope": "line",
                "line": self.line.line_code, "kind": "elec", "workshop": f"BWS-{self.b_ws.id}",
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["production"]["values"], [11.0])
        self.assertEqual(
            body["unitConsumption"]["values"], [None],
            "11 箱 < 下限 100，日粒度也不应计算单耗",
        )

    def test_同一点位被同产线多个设备勾选只计一次(self):
        device2 = ProductionBindingDevice.objects.create(
            type=self.b_type, name="一线灌装备份", line=self.line, counts_output=True
        )
        ProductionBindingAssignment.objects.create(device=device2, point=self.point)
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)
        row = ProductionHourly.objects.get(line=self.line, stat_date=t1.date(), stat_hour=10)
        self.assertEqual(row.output, Decimal("100.000"), "共享计数器只能计一次")

    def test_未绑定或不计产的设备不写产量(self):
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        self.b_device.counts_output = False
        self.b_device.save(update_fields=["counts_output"])
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)
        self.assertFalse(ProductionHourly.objects.filter(line=self.line).exists())

        self.b_device.counts_output = True
        self.b_device.line = None
        self.b_device.save(update_fields=["counts_output", "line"])
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=2), force_simulated=True)
        self.assertFalse(ProductionHourly.objects.filter(line=self.line).exists())

    def test_累计值回退只重置基准(self):
        now = datetime(2026, 11, 20, 10, 0, 0)
        current = plc_service.simulated_value(self.point, now)
        self.point.last_value = current + Decimal("1000")
        self.point.save(update_fields=["last_value"])
        plc_service.collect_device(self.device, now=now, force_simulated=True)
        self.assertFalse(ProductionHourly.objects.filter(line=self.line).exists())
        self.point.refresh_from_db()
        self.assertEqual(self.point.last_value, current, "回退时只把基准重置为本次读数")

    def test_超过单次上限的增量被过滤(self):
        self.point.max_hourly = Decimal("50")
        self.point.save(update_fields=["max_hourly"])
        t1 = datetime(2026, 11, 20, 10, 0, 0)
        plc_service.collect_device(self.device, now=t1, force_simulated=True)
        plc_service.collect_device(self.device, now=t1 + timedelta(hours=1), force_simulated=True)
        self.assertFalse(ProductionHourly.objects.filter(line=self.line).exists())

    def test_V区字节点位按DB1读取并解码(self):
        """v1.9.1：S7-200 SMART 的 VBx 在协议上就是 DB1.DBBx。"""
        from snap7.type import Area

        point = PlcPoint(
            code="P-VB-U", name="VB 字节", device=self.device,
            area=PlcPoint.AREA_V, start_offset=302, data_type=PlcPoint.DT_BYTE,
        )
        self.assertEqual(point.address, "VB302")
        self.assertEqual(point.size, 1)
        self.assertEqual(plc_service.decode_value(bytes([1]), point), Decimal("1.000"))

        client = mock.Mock()
        client.read_area.return_value = bytearray([1])
        raw = plc_service._read_raw(client, point)
        client.read_area.assert_called_once_with(Area.DB, 1, 302, 1)
        self.assertEqual(raw, bytes([1]))

    def test_PLC设备与点位接口CRUD与试读(self):
        created = self._api(
            "post",
            "/api/admin/plc-devices/create",
            {"code": "PLC-API", "name": "接口 PLC", "mode": "simulated", "host": "127.0.0.1"},
        )
        self.assertEqual(created.status_code, 200, created.content)
        device_id = created.json()["device"]["id"]

        point = self._api(
            "post",
            "/api/admin/plc-points/create",
            {
                "deviceId": device_id, "code": "P-API", "name": "接口点位",
                "area": "DB", "dbNumber": 1, "startOffset": 0, "dataType": "uint32",
                "simBase": 500, "simRate": 10,
            },
        )
        self.assertEqual(point.status_code, 200, point.content)
        self.assertEqual(point.json()["point"]["address"], "DB1.0")

        # v1.9.1：字节类型 + V 变量区（VBx 按 DB1.DBBx 读取）
        vb_point = self._api(
            "post",
            "/api/admin/plc-points/create",
            {
                "deviceId": device_id, "code": "P-VB", "name": "VB 字节点位",
                "area": "V", "startOffset": 12, "dataType": "byte",
            },
        )
        self.assertEqual(vb_point.status_code, 200, vb_point.content)
        self.assertEqual(vb_point.json()["point"]["address"], "VB12")
        self.assertEqual(vb_point.json()["point"]["dataTypeLabel"], "字节（1 字节无符号，0—255）")

        rows = self._api("get", "/api/admin/plc-points", {"device": device_id})
        self.assertEqual(rows.status_code, 200)
        self.assertEqual(len(rows.json()), 2)

        tested = self._api("post", f"/api/admin/plc-devices/{device_id}/test", {"simulate": True})
        self.assertEqual(tested.status_code, 200, tested.content)
        body = tested.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["items"][0]["point"], "P-API")
        self.assertIsNotNone(body["items"][0]["value"])

        deleted = self._api("delete", f"/api/admin/plc-devices/{device_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(PlcPoint.objects.filter(code="P-API").exists())

    def test_产量绑定树与点位勾选(self):
        ws = self._api("post", "/api/admin/production-binding-workshops", {"name": "接口车间"})
        self.assertEqual(ws.status_code, 200, ws.content)
        ws_id = ws.json()["workshop"]["id"]
        btype = self._api(
            "post", "/api/admin/production-binding-types", {"workshopId": ws_id, "name": "接口类型"}
        )
        self.assertEqual(btype.status_code, 200, btype.content)
        type_id = btype.json()["type"]["id"]
        device = self._api(
            "post",
            "/api/admin/production-binding-devices",
            {"typeId": type_id, "name": "接口设备", "lineCode": self.line.line_code, "countsOutput": True},
        )
        self.assertEqual(device.status_code, 200, device.content)
        device_id = device.json()["device"]["id"]

        saved = self._api(
            "put", f"/api/admin/production-binding-devices/{device_id}/points",
            {"pointCodes": [self.point.code]},
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["saved"], 1)

        tree = self._api("get", "/api/admin/production-bindings/tree")
        self.assertEqual(tree.status_code, 200)
        data = tree.json()
        node = next(w for w in data["workshops"] if w["name"] == "接口车间")
        dev = node["types"][0]["devices"][0]
        self.assertEqual(dev["lineCode"], self.line.line_code)
        self.assertEqual(dev["pointCodes"], [self.point.code])
        option = next(p for p in data["options"]["points"] if p["code"] == self.point.code)
        self.assertIn(option["role"], ("bottle", "case", "spec"))
        self.assertTrue(option["roleLabel"])


class CostWaterTests(TestCase):
    """v1.8.8：成本水每日采集 + 水利用率口径。"""

    DAY = datetime(2026, 12, 1).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        assert cls.ws is not None
        cls.gw = EnergyGateway.objects.create(
            code="GW-CW", name="成本水测试网关", kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1", port=1,
        )
        cls.prod_line = ProductionLine.objects.create(line_code="CW-L1", line_name="成本水测试线")
        cls.meter = EnergyMeter.objects.create(
            code="TB-W-CW", name="车间总水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )
        # 自然日 00—23 点各 100 t → 总用水量 2400 t
        for h in range(24):
            EnergyHourly.objects.create(
                meter=cls.meter, line=cls.ws, energy_type=cls.meter.energy_type,
                stat_date=cls.DAY, stat_hour=h,
                consumption=Decimal("100"), quality=EnergyHourly.Q_OK,
            )
        # 生产日还要包含次日 0—5 点（06:00—次日 06:00），否则单耗页只有 18 小时
        for h in range(6):
            EnergyHourly.objects.create(
                meter=cls.meter, line=cls.ws, energy_type=cls.meter.energy_type,
                stat_date=cls.DAY + timedelta(days=1), stat_hour=h,
                consumption=Decimal("100"), quality=EnergyHourly.Q_OK,
            )

    @staticmethod
    def _payload() -> dict:
        return {
            "meta": {"status": 200, "msg": "碳水车间 2026-12-01 总用量 2956.394（9 条）"},
            "data": {
                "date": "2026-12-01", "workshop": "碳水车间",
                "total_water_usage": 2956.394, "record_count": 9, "non_zero_count": 5,
            },
        }

    def test_成本水入库与利用率按生产日计算(self):
        obj = cost_water_service.store_payload(self._payload())
        self.assertEqual(obj.stat_date, self.DAY)
        self.assertEqual(obj.total_water_usage, Decimal("2956.394"))

        data = cost_water_service.daily_series(self.DAY, self.DAY)
        self.assertEqual(len(data["rows"]), 1)
        row = data["rows"][0]
        self.assertEqual(row["totalWaterT"], 2400.0)
        self.assertEqual(row["costWaterT"], 2956.394)
        self.assertAlmostEqual(
            row["utilization"], round(2956.394 * 0.65 / 2400 * 100, 3), places=3
        )
        self.assertEqual(data["latest"]["date"], "2026-12-01")

        client = Client()
        res = client.get(
            "/api/energy/cost-water", {"from": "2026-12-01", "to": "2026-12-01"}
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["factor"], 0.65)
        self.assertEqual(body["rows"][0]["costWaterT"], 2956.394)

    def test_成本水总用水量按生产日6点到次日6点计算(self):
        """v1.8.8：成本水页的总用水量与用量计量一致，按生产日 06:00—次日 06:00。"""
        EnergyHourly.objects.filter(meter=self.meter).delete()
        for h in range(6):
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=self.DAY, stat_hour=h,
                consumption=Decimal("10"), quality=EnergyHourly.Q_OK,
            )
        for h in range(6, 24):
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=self.DAY, stat_hour=h,
                consumption=Decimal("1"), quality=EnergyHourly.Q_OK,
            )
        for h in range(6):
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=self.DAY + timedelta(days=1), stat_hour=h,
                consumption=Decimal("100"), quality=EnergyHourly.Q_OK,
            )
        cost_water_service.store_payload(self._payload())
        data = cost_water_service.daily_series(self.DAY, self.DAY)
        # 06:00—次日 06:00 = 18 小时 × 1 + 6 小时 × 100 = 618；
        # 若仍按自然日 00:00—24:00 会得到 6×10 + 18×1 = 78。
        self.assertEqual(data["rows"][0]["totalWaterT"], 618.0)

    def test_总用水量优先读日汇总含估算值(self):
        """v1.12.0：已结算生产日优先读日汇总（估算值也计入），小时合计只作回退。

        水表传输不稳后，小时表缺数 / 偏小，而日汇总有 v1.12.0 的边界相减值
        与估算值 —— 成本水页的总用水量必须跟上，否则停在最后一次稳定采集。
        """
        # 小时表只有 15（会误导的旧口径值；桶避开类夹具的 0—23 点），日汇总 238（估算值）
        for h in (6, 7, 8):
            # 桶用生产日次日（12-02 的 12—17 时钟点），避开类夹具占满的 12-01 全天
            stat_date, stat_hour = B.hour_bucket(self.DAY + timedelta(days=1), h)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("5"), quality=EnergyHourly.Q_OK,
            )
        EnergyDaily.objects.create(
            line=self.ws, energy_type=self.meter.energy_type, stat_date=self.DAY,
            consumption=Decimal("238"), unit="t", quality=PeriodSummary.Q_ESTIMATED,
        )
        data = cost_water_service.daily_series(self.DAY, self.DAY)
        self.assertEqual(data["rows"][0]["totalWaterT"], 238.0, "已结算日优先读日汇总")

    def test_当前生产日优先小时合计保持新鲜(self):
        """当前生产日的日行只是 06:30 的残缺快照，优先用小时合计。"""
        now = datetime(2026, 12, 2, 12, 0)
        today = cost_water_service and __import__(
            "apps.energy.services.business_day", fromlist=["production_day"]
        ).production_day(now)
        for h in range(6, 12):
            stat_date, stat_hour = B.hour_bucket(today, h)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("2"), quality=EnergyHourly.Q_OK,
            )
        EnergyDaily.objects.create(
            line=self.ws, energy_type=self.meter.energy_type, stat_date=today,
            consumption=Decimal("999"), unit="t", quality=PeriodSummary.Q_PARTIAL,
        )
        totals = cost_water_service._total_water_map(today, today, now=now)
        self.assertEqual(totals.get(today), 12.0, "进行中的生产日优先小时合计（12）而非日行快照（999）")

    def test_11点30后才拉取且昨日已采则跳过(self):
        before = datetime(2026, 12, 2, 11, 29)
        due = datetime(2026, 12, 2, 11, 30)
        self.assertFalse(cost_water_service.if_due(before))
        self.assertTrue(cost_water_service.if_due(due))
        CostWaterDaily.objects.create(
            stat_date=datetime(2026, 12, 1).date(), total_water_usage=Decimal("2956.394")
        )
        self.assertFalse(cost_water_service.if_due(due))

    def test_手动补采接口重新拉取并入库(self):
        """v1.8.8：11:30 接口还没数据时，后台可手动补采（不改定时任务）。"""
        with mock.patch.object(
            cost_water_service, "fetch_payload", return_value=self._payload()
        ) as fetch:
            res = Client().post("/api/admin/cost-water/collect")
        self.assertEqual(res.status_code, 200, res.content)
        fetch.assert_called_once()
        body = res.json()
        self.assertEqual(body["date"], "2026-12-01")
        self.assertEqual(body["costWaterT"], 2956.394)
        self.assertTrue(CostWaterDaily.objects.filter(stat_date=self.DAY).exists())

    def test_手动补采失败返回可读错误(self):
        with mock.patch.object(
            cost_water_service,
            "fetch_payload",
            side_effect=cost_water_service.CostWaterError("接口暂无数据"),
        ):
            res = Client().post("/api/admin/cost-water/collect")
        self.assertEqual(res.status_code, 502)
        self.assertIn("接口暂无数据", res.content.decode())

    def test_水单耗扣成本水并按kg每箱计算(self):
        """v1.8.8：水单耗 = (总用水量 − 成本水) × 1000 ÷ 标箱。"""
        ProductionCaseHourly.objects.create(
            line=self.prod_line, stat_date=self.DAY, stat_hour=8, standard_cases=Decimal("1000")
        )
        payload = self._payload()
        payload["data"]["total_water_usage"] = 400
        cost_water_service.store_payload(payload)

        data = ranges.unit_consumption_range(EnergyType.WATER, "day", self.DAY, self.DAY)
        self.assertEqual(data["usageT"], [2400.0])
        self.assertEqual(data["costWaterT"], [400.0])
        self.assertEqual(data["outputCases"], [1000.0])
        self.assertEqual(data["unitKg"], [2000.0])
        self.assertEqual(data["totalUnitKg"], 2000.0)

        client = Client()
        res = client.get(
            "/api/energy/unit-consumption",
            {"energy": "water", "granularity": "day", "from": "2026-12-01", "to": "2026-12-01"},
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["unitKg"], [2000.0])
        self.assertEqual(body["unit"], "kg/箱")

    def test_成本水缺失时水单耗为null(self):
        ProductionCaseHourly.objects.create(
            line=self.prod_line, stat_date=self.DAY, stat_hour=8, standard_cases=Decimal("1000")
        )
        data = ranges.unit_consumption_range(EnergyType.WATER, "day", self.DAY, self.DAY)
        self.assertEqual(data["usageT"], [2400.0])
        self.assertIsNone(data["costWaterT"][0])
        self.assertIsNone(data["unitKg"][0], "成本水没采到不能拿总用水量硬算")
        self.assertIsNone(data["totalUnitKg"])

    def test_总用水为0时利用率为null不补0(self):
        EnergyHourly.objects.filter(meter=self.meter).delete()
        cost_water_service.store_payload(self._payload())
        data = cost_water_service.daily_series(self.DAY, self.DAY)
        row = data["rows"][0]
        self.assertIsNone(row["totalWaterT"])
        self.assertIsNone(row["utilization"])


class FeishuTests(TestCase):
    """v1.9.0：飞书通知配置、联系人线别绑定与异常扫描。"""

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="V190-L1", line_name="通知测试线",
            node_type=ProductionLine.NODE_LINE, parent=cls.ws,
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-FS", name="飞书测试网关", kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1", port=1,
        )
        cls.meter = EnergyMeter.objects.create(
            code="FS-E1", name="通知测试电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def _config(self, **kwargs):
        defaults = dict(
            enabled=True, app_id="cli_test", app_secret="secret",
            chat_id="oc_test", electric_threshold=Decimal("10"),
        )
        defaults.update(kwargs)
        return FeishuConfig.objects.create(**defaults)

    def test_配置接口不返回密钥明文(self):
        self._config()
        res = Client().get("/api/admin/feishu-config")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["appId"], "cli_test")
        self.assertEqual(body["appSecret"], "")
        self.assertTrue(body["hasSecret"])
        self.assertTrue(body["enabled"])

    def test_保存配置空密钥保持原值(self):
        self._config()
        res = Client().put(
            "/api/admin/feishu-config",
            data=json.dumps({"appId": "cli_new", "appSecret": "", "chatId": "oc_new", "enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        cfg = FeishuConfig.objects.first()
        self.assertEqual(cfg.app_id, "cli_new")
        self.assertEqual(cfg.app_secret, "secret", "空密钥不应覆盖已保存的值")
        self.assertFalse(cfg.enabled)

    def test_联系人线别绑定CRUD(self):
        client = Client()
        created = client.post(
            "/api/admin/energy-users",
            data=json.dumps({
                "username": "zhangsan", "nickname": "张三",
                "feishuOpenId": "ou_test", "lineCodes": [self.line.line_code],
            }),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 200, created.content)
        pk = created.json()["row"]["id"]
        self.assertEqual(created.json()["row"]["lineCodes"], [self.line.line_code])
        self.assertEqual(created.json()["row"]["lineName"], self.line.line_name)

        rows = client.get("/api/admin/energy-users").json()
        self.assertEqual(rows["total"], 1)
        self.assertEqual(rows["list"][0]["feishuOpenId"], "ou_test")

        second = ProductionLine.objects.create(
            line_code="V190-L2", line_name="通知测试二线",
            node_type=ProductionLine.NODE_LINE, parent=self.ws,
        )
        updated = client.put(
            f"/api/admin/energy-users/{pk}",
            data=json.dumps({
                "nickname": "张三丰", "status": "disabled",
                "lineCodes": [self.line.line_code, second.line_code],
            }),
            content_type="application/json",
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["row"]["nickname"], "张三丰")
        self.assertEqual(
            updated.json()["row"]["lineCodes"], [self.line.line_code, second.line_code]
        )

        deleted = client.delete(f"/api/admin/energy-users/{pk}")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(EnergyUser.objects.exists())

    def test_无产量超阈值发送飞书卡片并at负责人(self):
        self._config()
        EnergyUser.objects.create(
            username="owner", nickname="线长",
            feishu_open_id="ou_owner", line=self.line,
        )
        # 2026-12-09 09:00 小时：用电 50 kWh，无产量
        EnergyHourly.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            stat_date=datetime(2026, 12, 9).date(), stat_hour=9,
            consumption=Decimal("50"), quality=EnergyHourly.Q_OK,
        )
        with mock.patch.object(feishu_service, "send_card", return_value="om_test") as send:
            result = feishu_alerts_service.scan(now=datetime(2026, 12, 9, 10, 5))
        self.assertEqual(result["sent"], 1, result)
        self.assertTrue(
            FeishuAlertLog.objects.filter(
                energy="electric", scope_key=self.line.line_code,
                stat_date=datetime(2026, 12, 9).date(), stat_hour=9,
            ).exists()
        )
        card_text = json.dumps(send.call_args.args[0], ensure_ascii=False)
        self.assertIn("<at id=ou_owner></at>", card_text)
        self.assertIn("50.000", card_text)

    def test_有产量或未开启时不发送(self):
        self._config()
        ProductionCaseHourly.objects.create(
            line=self.line, stat_date=datetime(2026, 12, 9).date(),
            stat_hour=9, standard_cases=Decimal("10"),
        )
        EnergyHourly.objects.create(
            meter=self.meter, line=self.line, energy_type=self.meter.energy_type,
            stat_date=datetime(2026, 12, 9).date(), stat_hour=9,
            consumption=Decimal("50"), quality=EnergyHourly.Q_OK,
        )
        with mock.patch.object(feishu_service, "send_card") as send:
            result = feishu_alerts_service.scan(now=datetime(2026, 12, 9, 10, 5))
        self.assertEqual(result["sent"], 0)
        send.assert_not_called()

        ProductionCaseHourly.objects.all().delete()
        FeishuConfig.objects.update(enabled=False)
        with mock.patch.object(feishu_service, "send_card") as send2:
            result2 = feishu_alerts_service.scan(now=datetime(2026, 12, 9, 10, 5))
        self.assertEqual(result2["sent"], 0)
        send2.assert_not_called()


class AuxFocusedProductionTests(TestCase):
    """v1.9.0 补充：辅机 / 冰水机等非产线口径也要带出对应生产日的产量。"""

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="AUX-L1", line_name="辅机测试一线",
            node_type=ProductionLine.NODE_LINE, parent=cls.ws,
        )
        cls.aux = ProductionLine.objects.create(
            line_code="AUX-N1", line_name="辅机单元",
            node_type=ProductionLine.NODE_AUX, parent=cls.ws,
        )
        cls.line2 = ProductionLine.objects.create(
            line_code="AUX-L2", line_name="辅机测试二线",
            node_type=ProductionLine.NODE_LINE, parent=cls.ws,
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-AUX", name="辅机测试网关", kind=EnergyGateway.KIND_MODBUS,
            host="127.0.0.1", port=1,
        )
        cls.meter = EnergyMeter.objects.create(
            code="AUX-E1", name="辅机冰水电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw,
            slave=1, register=1000, usage_type="辅机用电", device_name="冰水",
        )
        cls.line_meter = EnergyMeter.objects.create(
            code="AUX-E2", name="一线生产线电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw,
            slave=2, register=1000, usage_type="生产线用电", device_name="生产线",
        )
        # 现场可能存在「辅机冰水机电表台账挂在了产线节点」的情况；
        # 只要用能类型是辅机用电，产量仍必须按整个车间，不能锁到这条线。
        cls.aux_on_line = EnergyMeter.objects.create(
            code="AUX-E3", name="辅机冰水电表（挂线）", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw,
            slave=3, register=1000, usage_type="辅机用电", device_name="冰水",
        )
        cls.day = datetime(2026, 12, 9).date()
        EnergyHourly.objects.create(
            meter=cls.meter, line=cls.aux, energy_type=cls.meter.energy_type,
            stat_date=cls.day, stat_hour=8, consumption=Decimal("5"),
            quality=EnergyHourly.Q_OK,
        )
        EnergyHourly.objects.create(
            meter=cls.line_meter, line=cls.line, energy_type=cls.line_meter.energy_type,
            stat_date=cls.day, stat_hour=8, consumption=Decimal("7"),
            quality=EnergyHourly.Q_OK,
        )
        EnergyHourly.objects.create(
            meter=cls.aux_on_line, line=cls.line, energy_type=cls.aux_on_line.energy_type,
            stat_date=cls.day, stat_hour=8, consumption=Decimal("6"),
            quality=EnergyHourly.Q_OK,
        )
        ProductionCaseHourly.objects.create(
            line=cls.line, stat_date=cls.day, stat_hour=8,
            standard_cases=Decimal("100"),
        )
        ProductionCaseHourly.objects.create(
            line=cls.line2, stat_date=cls.day, stat_hour=8,
            standard_cases=Decimal("200"),
        )

    def test_辅机设备按日查询带出车间产量(self):
        res = Client().get(
            "/api/energy/range",
            {
                "date": "2026-12-09", "granularity": "day", "scope": "all",
                "kind": "elec", "workshop": self.ws.line_code,
                "usageType": "辅机用电", "device": "冰水",
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["production"]["values"], [300.0], "辅机口径应为整个车间产量")

    def test_生产线设备按日查询带出本线产量(self):
        res = Client().get(
            "/api/energy/range",
            {
                "date": "2026-12-09", "granularity": "day", "scope": "all",
                "kind": "elec", "workshop": self.ws.line_code,
                "usageType": "生产线用电", "device": "生产线",
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["production"]["values"], [100.0], "生产线口径只取本线产量")


@override_settings(EEP_AUTH_ENABLED=True)
class AdminAuthTests(TestCase):
    """v1.10.0：后台接口鉴权与角色写保护。

    口径：
      · /api/admin/* 必须带有效 Bearer 令牌，否则 401；
      · viewer 角色可以 GET，写操作一律 403（防止误改采集相关配置）；
      · 可写角色（super_admin / energy_admin）不受限；
      · /api/energy/* 与 /healthz 保持无鉴权（大屏是车间固定屏，有意放开）；
      · /api/auth/login 不需要令牌，logout 吊销令牌。
    """

    ADMIN = {"username": "root", "password": "S3cret-pw", "role": "super_admin"}
    VIEWER = {"username": "watcher", "password": "View-pw-1", "role": "viewer"}

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.hashers import make_password

        cls.admin = AdminUser.objects.create(
            username=cls.ADMIN["username"],
            password_hash=make_password(cls.ADMIN["password"]),
            role=cls.ADMIN["role"],
        )
        cls.viewer = AdminUser.objects.create(
            username=cls.VIEWER["username"],
            password_hash=make_password(cls.VIEWER["password"]),
            role=cls.VIEWER["role"],
        )

    def _login(self, account: dict) -> str:
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": account["username"], "password": account["password"]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["token"]

    def test_登录成功返回令牌与角色(self):
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": self.ADMIN["username"], "password": self.ADMIN["password"]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["token"])
        self.assertEqual(body["user"]["role"], "super_admin")
        self.assertEqual(body["user"]["roleName"], "超级管理员")
        self.assertIn("avatarText", body["user"], "响应形状与前端 LoginResult 对齐")

    def test_密码错误与停用账号统一返回401(self):
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": self.ADMIN["username"], "password": "wrong-pw"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 401)
        self.assertIn("detail", res.json())

        self.admin.status = AdminUser.STATUS_DISABLED
        self.admin.save(update_fields=["status", "updated_at"])
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": self.ADMIN["username"], "password": self.ADMIN["password"]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 401, "停用账号即使密码正确也拒绝")

    def test_后台接口无令牌返回401(self):
        res = Client().get("/api/admin/gateways")
        self.assertEqual(res.status_code, 401)
        # 兼容旧前缀同样受保护
        self.assertEqual(Client().get("/api/energy/admin/gateways").status_code, 401)
        # 健康检查不鉴权；路径穿越绕不过前缀判断（中间件先 normpath 再比对）
        self.assertEqual(Client().get("/healthz").status_code, 200)
        self.assertEqual(Client().get("/healthz/../api/admin/gateways").status_code, 401)

    def test_viewer可读但写操作一律403(self):
        token = self._login(self.VIEWER)
        c = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(c.get("/api/admin/gateways").status_code, 200, "viewer 可以读")
        res = c.post(
            "/api/admin/energy-users",
            data=json.dumps({"username": "x", "nickname": "x"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 403, "viewer 写操作被中间件拦截")
        self.assertIn("只读", res.json()["detail"])

    def test_admin可写(self):
        token = self._login(self.ADMIN)
        c = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
        res = c.post(
            "/api/admin/energy-users",
            data=json.dumps({"username": "x", "nickname": "x"}),
            content_type="application/json",
        )
        self.assertNotEqual(res.status_code, 403, "管理员写操作放行（其余校验由视图负责）")

    def test_logout吊销令牌(self):
        token = self._login(self.ADMIN)
        c = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(c.get("/api/admin/gateways").status_code, 200)
        self.assertEqual(c.post("/api/auth/logout").status_code, 200)
        self.assertEqual(
            c.get("/api/admin/gateways").status_code, 401, "吊销后的令牌必须立刻失效"
        )

    def test_过期令牌返回401(self):
        raw = auth_service.issue_token(self.admin, now=timezone.now() - timedelta(hours=169))
        c = Client(HTTP_AUTHORIZATION=f"Bearer {raw}")
        self.assertEqual(c.get("/api/admin/gateways").status_code, 401)


class ConsistencyAlarmTests(TestCase):
    """v1.10.0：日汇总对账告警 —— rollup 停摆时日行缺失 / 电汽数值偏离要能报出来。

    口径（与 `_rule_consistency` 一致）：
      · 只查已完整结算的生产日（D−2、D−3）；
      · 小时表有可信数据而日行缺失 → 报「缺失」；
      · 电 / 汽：偏差 > max(1, 1%) → 报「偏离」；
      · 水：只查缺失（日边界补算的补算值本来就不等于小时之和）。
    """

    @classmethod
    def setUpTestData(cls):
        cls.now = datetime(2026, 12, 13, 10, 0, 0)
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W811", line_name="对账一线", node_type=ProductionLine.NODE_LINE, parent=cls.ws
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-CONS", name="对账网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.elec = EnergyMeter.objects.create(
            code="E-CONS-01", name="对账电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )
        cls.water = EnergyMeter.objects.create(
            code="W-CONS-01", name="对账水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )

    def _hourly(self, meter, day, hours, value="10"):
        for h in hours:
            stat_date, stat_hour = B.hour_bucket(day, h)
            EnergyHourly.objects.create(
                meter=meter, line=meter.line, energy_type=meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal(value), quality=EnergyHourly.Q_OK,
            )

    def _target_day(self):
        return B.production_day(self.now) - timedelta(days=2)

    def test_日行缺失而小时有数据时报缺失(self):
        day = self._target_day()
        self._hourly(self.elec, day, [10, 11])
        EnergyAlarm.objects.all().delete()

        alerts.evaluate(now=self.now, categories={EnergyAlarm.CAT_CONSISTENCY})
        alarm = EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_CONSISTENCY).first()
        self.assertIsNotNone(alarm, "日行缺失应触发对账告警")
        self.assertIn("日汇总缺失", alarm.content)

    def test_电汽数值偏离超阈值时报警(self):
        day = self._target_day()
        self._hourly(self.elec, day, [10, 11], "50")  # 小时合计 100
        EnergyDaily.objects.create(
            line=self.line, energy_type=self.elec.energy_type, stat_date=day,
            consumption=Decimal("150"), unit="kWh",
        )

        alerts.evaluate(now=self.now, categories={EnergyAlarm.CAT_CONSISTENCY})
        alarm = EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_CONSISTENCY).first()
        self.assertIsNotNone(alarm)
        self.assertIn("偏离", alarm.content)

    def test_水的补算差值不按偏离报警(self):
        day = self._target_day()
        self._hourly(self.water, day, [10, 11], "5")  # 小时合计 10
        EnergyDaily.objects.create(
            line=self.ws, energy_type=self.water.energy_type, stat_date=day,
            consumption=Decimal("120"), unit="t",  # 日边界补算值，设计内偏离
        )

        alerts.evaluate(now=self.now, categories={EnergyAlarm.CAT_CONSISTENCY})
        self.assertFalse(
            EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_CONSISTENCY).exists(),
            "水的补算差值是设计内行为，不能报偏离",
        )

    def test_一致时不报警且旧告警自愈(self):
        day = self._target_day()
        self._hourly(self.elec, day, [10, 11], "50")
        EnergyDaily.objects.create(
            line=self.line, energy_type=self.elec.energy_type, stat_date=day,
            consumption=Decimal("100"), unit="kWh",
        )
        EnergyAlarm.objects.create(
            code=f"CONSISTENCY:{day:%Y-%m-%d}:{self.line.id}:{self.elec.energy_type_id}",
            category=EnergyAlarm.CAT_CONSISTENCY, level=EnergyAlarm.LEVEL_MAJOR,
            source="旧告警", content="历史遗留", status=EnergyAlarm.STATUS_ACTIVE,
            occurred_at=self.now, last_at=self.now,
        )

        alerts.evaluate(now=self.now, categories={EnergyAlarm.CAT_CONSISTENCY})
        self.assertFalse(
            EnergyAlarm.objects.filter(
                category=EnergyAlarm.CAT_CONSISTENCY, status=EnergyAlarm.STATUS_ACTIVE
            ).exists(),
            "数据一致后旧告警应自动恢复",
        )


@override_settings(EEP_AUTH_ENABLED=True)
class DashboardExportTests(TestCase):
    """v1.10.0：数据中心 CSV 导出 —— 同参数、同口径，登录即可导（viewer 也行）。

    本类显式开启鉴权（EEP_AUTH_ENABLED）：要验证「未登录 401 / viewer 可读」。
    """

    DAY = datetime(2026, 10, 22).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W812", line_name="导出一线", node_type=ProductionLine.NODE_LINE, parent=cls.ws
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-EXP", name="导出网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-EXP-01", name="导出电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )
        EnergyHourly.objects.create(
            meter=cls.meter, line=cls.line, energy_type=cls.meter.energy_type,
            stat_date=cls.DAY, stat_hour=10, consumption=Decimal("42"), quality=EnergyHourly.Q_OK,
        )
        from django.contrib.auth.hashers import make_password

        cls.admin = AdminUser.objects.create(
            username="exp-admin", password_hash=make_password("Export-pw"), role=AdminUser.ROLE_SUPER_ADMIN
        )
        cls.viewer = AdminUser.objects.create(
            username="exp-view", password_hash=make_password("Export-pw"), role=AdminUser.ROLE_VIEWER
        )

    def _login(self, user: AdminUser) -> str:
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": user.username, "password": "Export-pw"}),
            content_type="application/json",
        )
        return res.json()["token"]

    def test_导出内容与图表同口径(self):
        token = self._login(self.admin)
        res = Client().get(
            f"/api/admin/export/dashboard.csv?from={self.DAY} 10&to={self.DAY} 10&granularity=hour",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/csv", res["Content-Type"])
        text = res.content.decode("utf-8-sig")
        self.assertIn("期间,电量(kWh)", text, "表头与列序固定")
        self.assertIn("10-22 10:00,42", text, "小时电量与 _hour_matrix 同源")

    def test_未登录401且viewer可导出(self):
        self.assertEqual(
            Client().get("/api/admin/export/dashboard.csv?granularity=day").status_code, 401
        )
        token = self._login(self.viewer)
        res = Client().get(
            f"/api/admin/export/dashboard.csv?from={self.DAY}&to={self.DAY}&granularity=day",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(res.status_code, 200, "导出是读操作，viewer 放行")


class SeedAdminTests(TestCase):
    """v1.10.0：seed_admin 幂等口径 + handle 签名（B-568）。

    ⚠ handle 必须 `**opts`：Django 会把 verbosity 等框架参数一并传入，
      少一个 `*` 就是 TypeError —— 容器 entrypoint 里 `set -e` 会当场退出，
      backend 起不来、采集容器跟着「dependency failed to start」。
      本用例用 call_command（同样会传 verbosity）锁死这个签名。
    """

    def test_无账号时创建默认管理员(self):
        out = StringIO()
        call_command("seed_admin", stdout=out)
        user = AdminUser.objects.get(username="admin")
        self.assertEqual(user.role, AdminUser.ROLE_SUPER_ADMIN)
        self.assertIn("admin123", out.getvalue(), "默认密码要在输出里提示修改")

    def test_已有账号时不覆盖(self):
        from django.contrib.auth.hashers import make_password

        AdminUser.objects.create(
            username="admin", nickname="已改密", password_hash=make_password("real-pw-1")
        )
        out = StringIO()
        call_command("seed_admin", stdout=out)
        user = AdminUser.objects.get(username="admin")
        self.assertEqual(user.nickname, "已改密", "已存在的账号绝不能被默认数据覆盖")
        self.assertIn("跳过", out.getvalue())

    def test_创建viewer与重置密码(self):
        call_command("seed_admin", "--username", "watcher", "--password", "View-pw-1", "--role", "viewer")
        user = AdminUser.objects.get(username="watcher")
        self.assertEqual(user.role, AdminUser.ROLE_VIEWER)

        call_command("seed_admin", "--username", "watcher", "--reset-password", "New-pw-99")
        user.refresh_from_db()
        self.assertTrue(user.password_hash.startswith("pbkdf2_"), "密码应已重新哈希")

    def test_登录接口可用种子账号进入(self):
        call_command("seed_admin")
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": "admin", "password": "admin123"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["user"]["role"], AdminUser.ROLE_SUPER_ADMIN)


@override_settings(EEP_AUTH_ENABLED=True)
class AdminAccountAndRoleMenuTests(TestCase):
    """v1.11.0：账号管理 / 角色菜单权限 API（仅超级管理员）与登录下发 menus。"""

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.hashers import make_password

        cls.super = AdminUser.objects.create(
            username="root", password_hash=make_password("Root-pw-1"), role=AdminUser.ROLE_SUPER_ADMIN
        )
        cls.energy = AdminUser.objects.create(
            username="energy", password_hash=make_password("Energy-pw"), role=AdminUser.ROLE_ENERGY_ADMIN
        )
        cls.ws = ProductionLine.default_workshop()
        cls.gw = EnergyGateway.objects.create(
            code="GW-ADM", name="账号网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-ADM-01", name="账号电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.ws, gateway=cls.gw, unit="kWh",
        )

    def _login(self, user: AdminUser) -> str:
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": user.username, "password": "Root-pw-1" if user is self.super else "Energy-pw"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["token"]

    def test_账号管理仅超级管理员(self):
        super_token = self._login(self.super)
        energy_token = self._login(self.energy)
        c = Client()
        self.assertEqual(c.get("/api/admin/auth/accounts", HTTP_AUTHORIZATION=f"Bearer {super_token}").status_code, 200)
        res = c.get("/api/admin/auth/accounts", HTTP_AUTHORIZATION=f"Bearer {energy_token}")
        self.assertEqual(res.status_code, 403, "能源管理员无权管理账号")
        res = c.get("/api/admin/auth/accounts")
        self.assertEqual(res.status_code, 401)

    def test_创建停用账号与令牌清理(self):
        super_token = self._login(self.super)
        c = Client(HTTP_AUTHORIZATION=f"Bearer {super_token}")
        res = c.post(
            "/api/admin/auth/accounts/create",
            data=json.dumps({"username": "watcher", "password": "View-pw-1", "role": "viewer", "nickname": "查看"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        # 新账号能登录
        login_res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": "watcher", "password": "View-pw-1"}),
            content_type="application/json",
        )
        self.assertEqual(login_res.status_code, 200)
        watcher_token = login_res.json()["token"]
        watcher_c = Client(HTTP_AUTHORIZATION=f"Bearer {watcher_token}")
        self.assertEqual(watcher_c.get("/api/admin/gateways").status_code, 200)
        # 停用后令牌立刻失效
        uid = res.json()["id"]
        res = c.patch(
            f"/api/admin/auth/accounts/{uid}",
            data=json.dumps({"status": "disabled"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(watcher_c.get("/api/admin/gateways").status_code, 401, "停用后旧令牌必须失效")

    def test_角色菜单保存与登录下发(self):
        super_token = self._login(self.super)
        c = Client(HTTP_AUTHORIZATION=f"Bearer {super_token}")
        paths = ["/dashboard", "/energy", "/energy/usage", "/alarm", "/alarm/realtime"]
        res = c.put(
            "/api/admin/auth/role-menus/viewer",
            data=json.dumps({"paths": paths}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        # 登录响应下发保存过的菜单
        login_res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": "energy", "password": "Energy-pw"}),
            content_type="application/json",
        )
        self.assertIn("menus", login_res.json()["user"], "登录响应必须下发 menus")
        # viewer 登录拿到的菜单就是保存的清单
        call_command("seed_admin")  # 先建 viewer 种子账号? viewer 由上一用例建过但用例隔离——此处重建
        res = Client().post(
            "/api/admin/auth/accounts/create",
            data=json.dumps({"username": "v2", "password": "View-pw-1", "role": "viewer"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {super_token}",
        )
        login_res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": "v2", "password": "View-pw-1"}),
            content_type="application/json",
        )
        self.assertEqual(sorted(login_res.json()["user"]["menus"]), sorted(paths))
        # 超管角色不可编辑
        res = c.put(
            "/api/admin/auth/role-menus/super_admin",
            data=json.dumps({"paths": ["/dashboard"]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        # 能源管理员无权改角色菜单
        energy_token = self._login(self.energy)
        res = Client().put(
            "/api/admin/auth/role-menus/viewer",
            data=json.dumps({"paths": ["/dashboard"]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {energy_token}",
        )
        self.assertEqual(res.status_code, 403)


@override_settings(EEP_AUTH_ENABLED=True)
class BatchAckAndExportTests(TestCase):
    """v1.11.0：告警批量确认 + 用量 / 读数 / 告警 CSV 导出。"""

    DAY = datetime(2026, 10, 22).date()

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.hashers import make_password

        cls.admin = AdminUser.objects.create(
            username="ba-admin", password_hash=make_password("Ba-pw-123"), role=AdminUser.ROLE_SUPER_ADMIN
        )
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W813", line_name="批量一线", node_type=ProductionLine.NODE_LINE, parent=cls.ws
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-BA", name="批量网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        # ⚠ 电表必须挂在产线节点上：车间口径 = 产线 + 辅机节点电表之和
        cls.meter = EnergyMeter.objects.create(
            code="E-BA-01", name="批量电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )
        EnergyHourly.objects.create(
            meter=cls.meter, line=cls.line, energy_type=cls.meter.energy_type,
            stat_date=cls.DAY, stat_hour=10, consumption=Decimal("66"), quality=EnergyHourly.Q_OK,
        )
        # 日粒度车间序列读日汇总（已结算日不现算），补一条日行使导出有值
        EnergyDaily.objects.create(
            line=cls.line, energy_type=cls.meter.energy_type, stat_date=cls.DAY,
            consumption=Decimal("66"), unit="kWh",
        )
        EnergyRaw.objects.create(
            meter=cls.meter, line=cls.ws, energy_type=cls.meter.energy_type,
            collect_time=datetime.combine(cls.DAY, time(10, 0, 0)), reading=Decimal("1000"), ok=True,
        )
        cls.alarm = EnergyAlarm.objects.create(
            code="CONSISTENCY:test", category=EnergyAlarm.CAT_CONSISTENCY,
            level=EnergyAlarm.LEVEL_MAJOR, source="批量测试", content="批量确认用告警",
            status=EnergyAlarm.STATUS_ACTIVE, occurred_at=datetime(2026, 12, 15, 8, 0, 0),
            last_at=datetime(2026, 12, 15, 8, 0, 0),
        )

    def _client(self) -> Client:
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": "ba-admin", "password": "Ba-pw-123"}),
            content_type="application/json",
        )
        return Client(HTTP_AUTHORIZATION=f"Bearer {res.json()['token']}")

    def test_批量确认与幂等重放(self):
        c = self._client()
        res = c.post(
            "/api/admin/alarms/ack-batch",
            data=json.dumps({"ids": [self.alarm.id, 99999], "by": "值班员"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["acked"], 1)
        self.assertEqual(body["missing"], 1)
        self.alarm.refresh_from_db()
        self.assertEqual(self.alarm.status, EnergyAlarm.STATUS_ACKED)
        self.assertEqual(self.alarm.acked_by, "值班员")
        # 重放：已确认的跳过，不报错
        res = c.post(
            "/api/admin/alarms/ack-batch",
            data=json.dumps({"ids": [self.alarm.id]}),
            content_type="application/json",
        )
        self.assertEqual(res.json()["skipped"], 1)

    def test_用量与读数与告警导出(self):
        c = self._client()
        res = c.get(f"/api/admin/export/usage.csv?date={self.DAY}&granularity=day")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/csv", res["Content-Type"])
        self.assertIn("66", res.content.decode("utf-8-sig"), "小时用量应出现在导出里")

        res = c.get(
            f"/api/admin/export/readings.csv?from={self.DAY} 00&to={self.DAY} 23"
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("1000", res.content.decode("utf-8-sig"), "原始读数应出现在导出里")

        res = c.get("/api/admin/export/alarms.csv?status=active")
        self.assertEqual(res.status_code, 200)
        self.assertIn("批量确认用告警", res.content.decode("utf-8-sig"))


class WaterDailyEstimateTests(TestCase):
    """v1.12.0（B-569）：水日计量的估算兜底与告警自愈。

    口径（现场决定，等更换稳定仪表期间的过渡方案）：
      · 逐小时不足 24 小时 → 前后两天 06:00 读数都在就**直接相减**
        （超 24×max_hourly 的拒绝 + 告警，v1.9.3 逻辑保留）；
      · 差值超上限 / 为负 → 写 WATER-DAILY-ABNORMAL 告警，该日按
        「本月平均真实日值 ± 随机(0—200)」估算补齐，行标 estimated；
      · 06:00 读数缺失 → 静默估算（不告警）；本月无真实日值 → 缺数（不编）；
      · 小时计量口径完全不动。
    """

    DAY = datetime(2026, 12, 12).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.gw = EnergyGateway.objects.create(
            code="GW-WEST", name="水估算网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="W-EST-01", name="估算测试水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )

    def setUp(self):
        EnergyRaw.objects.filter(meter=self.meter).delete()
        EnergyHourly.objects.filter(meter=self.meter).delete()
        EnergyDaily.objects.filter(line=self.ws, energy_type=self.meter.energy_type).delete()
        EnergyAlarm.objects.all().delete()
        EnergyMeter.objects.filter(pk=self.meter.pk).update(max_hourly=Decimal("500"))
        # 本月先前两个真实日值 120 / 100 → 平均 110（估算依据）

    def _seed_month_real(self):
        for offset, value in ((10, "120"), (11, "100")):
            EnergyDaily.objects.create(
                line=self.ws, energy_type=self.meter.energy_type,
                stat_date=self.DAY - timedelta(days=offset), consumption=Decimal(value),
                unit="t", quality=PeriodSummary.Q_PARTIAL,
            )

    def _daily_row(self):
        return EnergyDaily.objects.get(
            line=self.ws, energy_type=self.meter.energy_type, stat_date=self.DAY
        )

    def _reading(self, when, value):
        EnergyRaw.objects.create(
            meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
            collect_time=when, reading=Decimal(value), ok=True,
        )

    def test_缺端点时按本月平均估算补齐(self):
        """6 点边界读数缺失 + 小时不足 → 估算 = 平均 110 ± (0—200)，标 estimated，不告警。"""
        self._seed_month_real()
        for h in (10, 11, 12):
            stat_date, stat_hour = B.hour_bucket(self.DAY, h)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("5"), quality=EnergyHourly.Q_OK,
            )

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.quality, PeriodSummary.Q_ESTIMATED)
        self.assertGreaterEqual(row.consumption, Decimal("-90"))
        self.assertLessEqual(row.consumption, Decimal("310"))
        self.assertFalse(
            EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_WATER_DAILY).exists(),
            "缺端点属静默估算，不写告警",
        )

    def test_估算确定性_重算不漂移(self):
        self._seed_month_real()
        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        first = self._daily_row().consumption
        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=2))
        self.assertEqual(self._daily_row().consumption, first, "确定性种子：重算不能让估算漂移")

    def test_负差值也走告警加估算(self):
        self._seed_month_real()
        self._reading(B.day_start(self.DAY), "1200")
        self._reading(B.day_end(self.DAY), "1100")  # 负差值：疑似换表 / 归零

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.quality, PeriodSummary.Q_ESTIMATED)
        alarm = EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_WATER_DAILY).first()
        self.assertIsNotNone(alarm)
        self.assertIn("为负", alarm.content)

    def test_本月无真实日值时不估算(self):
        """本月没有任何真实日值做依据 → 不编数字，保持缺失。"""
        self._hourly = None  # 占位防误用
        for h in (10, 11):
            stat_date, stat_hour = B.hour_bucket(self.DAY, h)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("5"), quality=EnergyHourly.Q_OK,
            )

        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        row = self._daily_row()
        self.assertEqual(row.quality, PeriodSummary.Q_PARTIAL)
        self.assertEqual(row.consumption, Decimal("10.000"), "没有依据就不估算，如实给小时合计")

    def test_数据恢复后异常告警自愈(self):
        self._seed_month_real()
        # 先制造异常：超上限边界差值
        self._reading(B.day_start(self.DAY), "1000")
        self._reading(B.day_end(self.DAY), "13100")
        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=1))
        self.assertTrue(EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_WATER_DAILY).exists())

        # 采集恢复：晚到的正确边界读数覆盖之前那条漂移值（同一时刻唯一键），
        # 重算 → 24 小时齐全走小时之和，告警自愈
        EnergyRaw.objects.filter(
            meter=self.meter, collect_time=B.day_end(self.DAY)
        ).update(reading=Decimal("1110"))
        for h in range(24):
            stat_date, stat_hour = B.hour_bucket(self.DAY, h)
            EnergyHourly.objects.create(
                meter=self.meter, line=self.ws, energy_type=self.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("5"), quality=EnergyHourly.Q_OK,
            )
        S.summarize_days(self.DAY, now=B.day_end(self.DAY) + timedelta(hours=2))
        row = self._daily_row()
        self.assertEqual(row.quality, PeriodSummary.Q_OK, "24 小时齐全恢复 ok")
        self.assertFalse(
            EnergyAlarm.objects.filter(
                category=EnergyAlarm.CAT_WATER_DAILY, status=EnergyAlarm.STATUS_ACTIVE
            ).exists(),
            "数据恢复后异常告警应自动关闭",
        )


class WaterAlarmSuppressionTests(TestCase):
    """v1.12.0：水表相关告警按配置抑制（等更换稳定仪表），电表告警不受影响。

    范围：计量点级（未接入 / 采集失败 / 小时质量）与覆盖率；网关离线 /
    采集停摆是基础设施告警，不受抑制。例外：WATER-DAILY-ABNORMAL 不抑制
    （现场明确要求保留的「该日是估算值」的留痕）。
    """

    DAY = datetime(2026, 12, 12).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W814", line_name="抑制一线", node_type=ProductionLine.NODE_LINE, parent=cls.ws
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-SUP", name="抑制网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.water = EnergyMeter.objects.create(
            code="W-SUP-01", name="抑制水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
            last_ok=False, last_at=datetime(2026, 12, 12, 8, 0, 0), last_error="read timeout",
        )
        cls.elec = EnergyMeter.objects.create(
            code="E-SUP-01", name="抑制电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
            last_ok=False, last_at=datetime(2026, 12, 12, 8, 0, 0), last_error="read timeout",
        )

    def test_水表采集失败被抑制而电表照报(self):
        alerts.evaluate(
            now=datetime(2026, 12, 12, 9, 0, 0),
            categories={EnergyAlarm.CAT_METER_FAIL, EnergyAlarm.CAT_METER_UNCONNECTED},
        )
        codes = list(EnergyAlarm.objects.values_list("code", flat=True))
        self.assertNotIn("METER-FAIL:W-SUP-01", codes, "水表告警应被抑制")
        self.assertNotIn("METER-UNCONNECTED:W-SUP-01", codes)
        self.assertIn("METER-FAIL:E-SUP-01", codes, "电表告警不受抑制影响")

    def test_覆盖率水行被抑制电行照报(self):
        """水日行覆盖不足被抑制；电日行覆盖不足照常报。"""
        # 水日行：结算完成但覆盖不足（stat_date = now 的上一个生产日 12-12）
        EnergyDaily.objects.create(
            line=self.ws, energy_type=self.water.energy_type, stat_date=self.DAY,
            consumption=Decimal("10"), unit="t", covered_count=8, expected_count=24,
            computed_at=datetime(2026, 12, 13, 6, 40, 0),
        )
        # 电日行：同样覆盖不足
        EnergyDaily.objects.create(
            line=self.line, energy_type=self.elec.energy_type, stat_date=self.DAY,
            consumption=Decimal("10"), unit="kWh", covered_count=8, expected_count=24,
            computed_at=datetime(2026, 12, 13, 6, 40, 0),
        )
        alerts.evaluate(
            now=datetime(2026, 12, 13, 7, 0, 0),
            categories={EnergyAlarm.CAT_COVERAGE},
        )
        cov = EnergyAlarm.objects.filter(category=EnergyAlarm.CAT_COVERAGE)
        self.assertEqual(cov.count(), 1, "只有电的覆盖率告警应存在")
        self.assertEqual(cov.first().line_id, self.line.id, "留下的必须是电那条")


class WaterPageDailySeriesTests(TestCase):
    """v1.12.0（B-567 页面侧根因）：水计量页的日 / 月值必须与日汇总同口径。

    现象：日汇总（energy_daily）自估算补齐后 12-10 起天天有值，但水计量页
    「用量计量」的每日数据停在了 9 号 —— 页面走焦点通道的严格小时合计
    （24 小时全可信才算），传输不稳后每天都是 None，两张皮。
    修复：水 / 汽的日 / 月值（聚焦组 = 该类全部启用车间表时）改读日汇总；
    单表查询（meter=）与电表保持严格口径不变。
    """

    DAY = datetime(2026, 12, 12).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.gw = EnergyGateway.objects.create(
            code="GW-WPAGE", name="水页面网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="W-PAGE-01", name="水页面测试表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )
        # 日汇总有值（估算补齐），但小时表不可信（当天只有 2 个可信小时）
        EnergyDaily.objects.create(
            line=cls.ws, energy_type=cls.meter.energy_type, stat_date=cls.DAY,
            consumption=Decimal("238"), unit="t", quality=PeriodSummary.Q_ESTIMATED,
            covered_count=0, expected_count=24,
        )
        for h in (10, 11):
            stat_date, stat_hour = B.hour_bucket(cls.DAY, h)
            EnergyHourly.objects.create(
                meter=cls.meter, line=cls.ws, energy_type=cls.meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("5"), quality=EnergyHourly.Q_OK,
            )

    def test_水页日值读日汇总而不是严格小时合计(self):
        data = ranges.usage_range(
            self.DAY, self.DAY, granularity="day", kind="water", workshop=None, now=datetime(2026, 12, 13, 8)
        )
        series = data["series"][0]
        self.assertEqual(series["values"], [238.0], "日值应取日汇总的估算值，而不是 None")
        self.assertEqual(data["totals"]["waterT"], 238.0)

    def test_小时口径保持严格不受影响(self):
        data = ranges.usage_range(
            self.DAY, self.DAY, granularity="hour", kind="water", now=datetime(2026, 12, 13, 12)
        )
        series = data["series"][0]
        # 两个可信小时各 5 → 10 点、11 点各 5，其余 None（小时口径不动）
        vals = series["values"]
        self.assertEqual([v for v in vals if v is not None], [5.0, 5.0])

    def test_单表查询保持严格口径(self):
        data = ranges.usage_range(
            self.DAY, self.DAY, granularity="day", kind="water", meter_code="W-PAGE-01",
            now=datetime(2026, 12, 13, 8),
        )
        series = data["series"][0]
        self.assertIsNone(
            series["values"][0], "单表查询不走日汇总口径（严格小时合计，保持不变）"
        )


class CodeMapLineTests(TestCase):
    """v1.13.1：编码映射的多线别绑定（一行可绑多条产线）。

    · 绑定了某线的行优先于全线通用行（未绑定任何线的行）；
    · 判重按「线别 × 编码」：新行绑定的任一线别已挂在同码其他行上 → 409；
      两个全线通用行同样重复；不同线别的同码可并存；
    · ⚠ 编码用 92：迁移 0033 会给每个新测试库种子化容量编码 0—7（全线通用）。
    """

    def setUp(self):
        self.ws = ProductionLine.default_workshop()
        self.l1 = ProductionLine.objects.create(
            line_code="W821", line_name="映射一线", node_type=ProductionLine.NODE_LINE, parent=self.ws
        )
        self.l2 = ProductionLine.objects.create(
            line_code="W822", line_name="映射二线", node_type=ProductionLine.NODE_LINE, parent=self.ws
        )
        self.global_row = CapacityCode.objects.create(
            code=92, capacity_ml=500, standard_in_count=15
        )
        self.global_row.lines.set([])  # 全线通用

    def test_解析绑定多线的行优先于通用行(self):
        from apps.energy.services.plc import _code_for_line

        multi = CapacityCode.objects.create(code=92, capacity_ml=500, standard_in_count=24)
        multi.lines.set([self.l1, self.l2])
        # 一线 / 二线：命中绑定了两线的行
        self.assertEqual(_code_for_line(CapacityCode, 92, self.l1.id).pk, multi.pk)
        self.assertEqual(_code_for_line(CapacityCode, 92, self.l2.id).pk, multi.pk)
        # 三线（未绑定）→ 回退全线通用行
        self.assertEqual(_code_for_line(CapacityCode, 92, None).pk, self.global_row.pk)
        # 未绑定产线的点位 → 通用行
        self.assertEqual(_code_for_line(CapacityCode, 92, None).pk, self.global_row.pk)

    def test_同线别重叠判重而不同线别可并存(self):
        c = Client()
        payload = lambda ids: json.dumps(
            {"kind": "capacity", "code": 92, "capacityMl": 500, "standardInCount": 15, "lineIds": ids}
        )
        # 全局行已在 setUp；新建绑定一线 + 二线的行 → 与全局行（无线别）不重叠 → 可并存
        res = c.post(
            "/api/admin/product-codes/create",
            data=payload([self.l1.id, self.l2.id]),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        # 再建只绑一线的行 → 与 [l1, l2] 行在线别上重叠 → 409
        res = c.post(
            "/api/admin/product-codes/create",
            data=payload([self.l1.id]),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 409)
        # 再建全局行 → 与 setUp 的全局行重复 → 409
        res = c.post("/api/admin/product-codes/create", data=payload([]), content_type="application/json")
        self.assertEqual(res.status_code, 409)
        # 编辑既有行：把绑定改成只挂二线 → 一线行消失后新建一线行可并存
        row = CapacityCode.objects.exclude(pk=self.global_row.pk).first()
        res = c.put(
            f"/api/admin/product-codes/capacity/{row.pk}",
            data=json.dumps({"lineIds": [self.l2.id]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)


@override_settings(EEP_AUTH_ENABLED=True)
class AuditLogTests(TestCase):
    """v1.13.4：操作审计日志与登录日志 —— 日志管理两页接真实数据的后端。

    口径：
      · 登录 / 登出（含失败尝试）由 auth.login / auth.logout 写 admin_login_log；
      · /api/admin/* 的写方法全量留 admin_operation_log（由 AdminAuthMiddleware
        在响应后写），401 匿名尝试与 403 viewer 越权尝试同样留失败审计；
      · 审计只追加：没有修改 / 删除接口，查询接口仅要求有效令牌。
    """

    ADMIN = {"username": "root", "password": "S3cret-pw", "role": "super_admin"}
    VIEWER = {"username": "watcher", "password": "View-pw-1", "role": "viewer"}

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.hashers import make_password

        cls.admin = AdminUser.objects.create(
            username=cls.ADMIN["username"],
            password_hash=make_password(cls.ADMIN["password"]),
            role=cls.ADMIN["role"],
        )
        cls.viewer = AdminUser.objects.create(
            username=cls.VIEWER["username"],
            password_hash=make_password(cls.VIEWER["password"]),
            role=cls.VIEWER["role"],
        )
        cls.param = SystemParam.objects.create(
            key="audit.test", name="审计测试参数", value=Decimal("1"), group="测试"
        )

    def _login(self, account: dict) -> str:
        res = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": account["username"], "password": account["password"]}),
            content_type="application/json",
            HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0) Chrome/120.0",
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["token"]

    def test_登录成功失败登出都留登录日志(self):
        c = Client()
        # 成功
        c.post(
            "/api/auth/login",
            data=json.dumps({"username": self.ADMIN["username"], "password": self.ADMIN["password"]}),
            content_type="application/json",
            HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0) Chrome/120.0 Safari/536",
        )
        # 失败（密码错）
        c.post(
            "/api/auth/login",
            data=json.dumps({"username": "ghost", "password": "whatever"}),
            content_type="application/json",
        )
        # 登出（带令牌，能记到用户名）。令牌用 issue_token 直发，
        # 不再走一次登录接口 —— 否则这里会多出一条成功登录日志。
        token, _expires = auth_service.issue_token(self.admin)
        c.post("/api/auth/logout", HTTP_AUTHORIZATION=f"Bearer {token}")

        rows = list(AdminLoginLog.objects.order_by("id"))
        self.assertEqual([r.result for r in rows], ["success", "failed", "success"])
        self.assertEqual(rows[0].message, "登录成功")
        self.assertEqual(rows[1].username, "ghost")
        self.assertEqual(rows[1].message, "用户名或密码错误，或账号已停用")
        self.assertEqual(rows[2].username, self.ADMIN["username"])
        self.assertEqual(rows[2].message, "退出登录")

        # 查询接口：UA 解析（浏览器 / 操作系统）与内网位置。
        # ⚠ 上面的登出已把 token 吊销，查询要用新令牌
        qtoken, _exp = auth_service.issue_token(self.admin)
        res = Client().get("/api/admin/logs/login", {"result": "failed"}, HTTP_AUTHORIZATION=f"Bearer {qtoken}")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["total"], 1, "result=failed 只剩密码错那一条")
        row = body["list"][0]
        self.assertEqual(row["username"], "ghost")
        self.assertEqual(row["browser"], "其他", "失败的请求没带 UA，如实标「其他」")
        self.assertEqual(row["location"], "内网", "测试客户端 127.0.0.1 属内网")

        # 列表新→旧，最新一条是无 UA 的登出；按关键字命中「登录成功」那条验 UA 解析
        res2 = Client().get(
            "/api/admin/logs/login", {"keyword": "登录成功"}, HTTP_AUTHORIZATION=f"Bearer {qtoken}"
        )
        first = res2.json()["list"][0]
        self.assertEqual((first["browser"], first["os"]), ("Chrome", "Windows"))

    def test_写操作全量留审计且查询接口可筛选(self):
        token = self._login(self.ADMIN)
        c = Client()
        res = c.put(
            f"/api/admin/params/{self.param.pk}",
            data=json.dumps({"value": "2.5", "updatedBy": "root"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(res.status_code, 200, res.content)

        rows = AdminOperationLog.objects.all()
        self.assertEqual(rows.count(), 1)
        r = rows.first()
        self.assertEqual(r.username, "root")
        self.assertEqual(r.method, "PUT")
        self.assertEqual(r.module, "系统参数")
        self.assertEqual(r.action, "修改")
        self.assertIn(str(self.param.pk), r.target)
        self.assertEqual(r.result, "success")
        self.assertEqual(r.status_code, 200)

        # 查询接口：module / result / keyword 筛选
        res_q = Client().get(
            "/api/admin/logs/operation",
            {"module": "系统参数", "result": "success", "keyword": "params"},
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        body = res_q.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["list"][0]["username"], "root")
        res_miss = Client().get(
            "/api/admin/logs/operation", {"module": "告警管理"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(res_miss.json()["total"], 0, "模块筛选不命中返回空列表")

    def test_匿名与只读角色的写尝试留失败审计(self):
        c = Client()
        # 401：无令牌的写尝试（审计恰恰最需要「谁在越权尝试」）
        res_anon = c.post("/api/admin/params", data="{}", content_type="application/json")
        self.assertEqual(res_anon.status_code, 401)
        # 403：viewer 的写尝试
        vtoken = self._login(self.VIEWER)
        res_v = c.put(
            f"/api/admin/params/{self.param.pk}",
            data=json.dumps({"value": "9"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {vtoken}",
        )
        self.assertEqual(res_v.status_code, 403)

        rows = list(AdminOperationLog.objects.order_by("id"))
        self.assertEqual(len(rows), 2)
        self.assertEqual([r.result for r in rows], ["failed", "failed"])
        self.assertEqual([r.status_code for r in rows], [401, 403])
        self.assertEqual(rows[0].username, "", "匿名尝试无用户名")
        self.assertEqual(rows[1].username, self.VIEWER["username"])

        # 查询接口里匿名显示「-」（页面列不允许空白看着像脏数据）
        qtoken2, _exp = auth_service.issue_token(self.admin)
        res_q = Client().get("/api/admin/logs/operation", HTTP_AUTHORIZATION=f"Bearer {qtoken2}")
        self.assertEqual(
            [r["username"] for r in res_q.json()["list"]],
            [self.VIEWER["username"], "-"],
            "列表新→旧：viewer 的 403 后发生，排在匿名 401 前面",
        )

    def test_审计详情脱敏且审计失败不影响业务(self):
        """password / token 字段写审计前必须脱敏；审计异常不拖垮业务响应。"""
        token = self._login(self.ADMIN)
        res = Client().post(
            "/api/admin/product-codes/create",
            data=json.dumps({"kind": "variety", "code": 99, "name": "测试品相", "password": "top-secret"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(res.status_code, 200, res.content)
        r = AdminOperationLog.objects.latest("id")
        self.assertIn("******", r.detail)
        self.assertNotIn("top-secret", r.detail, "明文密码不得进入审计库")
        self.assertEqual(r.module, "编码映射")
        self.assertEqual(r.action, "新增")


class WorkshopStandardTests(TestCase):
    """v1.13.5：车间标准单耗 —— 车间口径没有瓶型维度，按能源一行，可配置。

    口径：
      · 优先读配置（电 kWh/标箱 0.56，水 / 汽 kg/标箱 9.86 / 0.22，迁移种子）；
      · 电未配置退回旧行为 = 各线按当前瓶型标准的算术平均；水 / 汽未配置如实 None；
      · range 接口车间口径下发配置值（虚线），选线口径仍是该线的电标准。
    """

    DAY = datetime(2026, 11, 20).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W901", line_name="标准一线", node_type=ProductionLine.NODE_LINE, parent=cls.ws,
            product="冰红茶 500ml",
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-WSTD", name="车间标准网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.meter = EnergyMeter.objects.create(
            code="E-WSTD-01", name="车间标准电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
        )

    def test_种子值已灌入且可改(self):
        """迁移 0044 种子：电 0.56 / 水 9.86 / 汽 0.22（现场给定 2026-12-22）。"""
        m = {r.energy_type.type_code: r.value for r in WorkshopStandard.objects.select_related("energy_type")}
        self.assertEqual(float(m["ELECTRIC"]), 0.56)
        self.assertEqual(float(m["WATER"]), 9.86)
        self.assertEqual(float(m["STEAM"]), 0.22)

    def test_workshop_standard_优先配置_电未配置退回线平均(self):
        # 电：先造线标准 → 未配置车间标准时退回各线平均
        StandardUnitConsumption.objects.create(
            line=self.line, energy_type=etype(EnergyType.ELECTRIC), bottle_capacity="500ml",
            value=Decimal("8.5"),
        )
        WorkshopStandard.objects.filter(energy_type__type_code=EnergyType.ELECTRIC).update(value=None)
        self.assertEqual(STD.workshop_standard(EnergyType.ELECTRIC), 8.5, "电未配置 → 各线标准平均")
        # 配置后优先配置值
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), defaults={"value": Decimal("0.56")}
        )
        self.assertEqual(STD.workshop_standard(EnergyType.ELECTRIC), 0.56)
        # 水 / 汽：配置值直接用；未配置如实 None（先清掉迁移种子再断言）
        WorkshopStandard.objects.filter(energy_type__type_code=EnergyType.WATER).update(value=None)
        self.assertIsNone(STD.workshop_standard(EnergyType.WATER))
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.WATER), defaults={"value": Decimal("9.86")}
        )
        self.assertEqual(STD.workshop_standard(EnergyType.WATER), 9.86)

    def test_range车间口径下发车间标准_含水电汽(self):
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), defaults={"value": Decimal("0.56")}
        )
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.WATER), defaults={"value": Decimal("9.86")}
        )
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.STEAM), defaults={"value": Decimal("0.22")}
        )
        client = Client()
        base = {"date": self.DAY.isoformat(), "granularity": "hour", "workshop": "WS-CARB"}

        for kind, expected in (("elec", 0.56), ("water", 9.86), ("steam", 0.22)):
            res = client.get("/api/energy/range", {**base, "kind": kind})
            self.assertEqual(res.status_code, 200, res.content)
            uc = res.json()["unitConsumption"]
            self.assertEqual(
                uc.get("standard"), expected, f"{kind} 车间口径下发配置值"
            )

        # 选线口径仍是该线的电标准（按当前产品容量匹配），不受车间标准影响
        StandardUnitConsumption.objects.create(
            line=self.line, energy_type=etype(EnergyType.ELECTRIC), bottle_capacity="500ml",
            value=Decimal("0.52"),
        )
        res = client.get(
            "/api/energy/range",
            {**base, "kind": "elec", "scope": "line", "line": self.line.line_code},
        )
        self.assertEqual(res.json()["unitConsumption"]["standard"], 0.52, "选线 → 线标准（500ml 配置 0.52）")

    def test_range辅机口径按分项下发标准(self):
        """v1.14.0：选辅机用电 / 冰水 / 高低压时，标准虚线用分项标准而非车间 0.56。

        现场反馈：配置分项标准后，电计量页选「辅机用电 / 冰水 / 高低压」
        曲线上的标准虚线仍是车间标准 0.560 —— range 接口此前只认
        「选线 / 其他」两种口径。现按命中计量点归类：
          · 全部冰水 → ice_water；全部高低压 → air；
          · 冰水 + 高低压（= 选「辅机用电」或空压冰水节点）→ aux_all；
          · 瓶胚 / 调配 → None（只计电量 / 没有标准，不拿车间标准顶）；
          · 生产线用电（多线聚合）→ 车间标准（既有行为）。
        """
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), defaults={"value": Decimal("0.56")}
        )
        for cat, value in (
            (WorkshopStandard.CATEGORY_ICE_WATER, "0.10"),
            (WorkshopStandard.CATEGORY_AIR, "0.15"),
            (WorkshopStandard.CATEGORY_AUX_ALL, "0.30"),
        ):
            WorkshopStandard.objects.update_or_create(
                energy_type=etype(EnergyType.ELECTRIC), category=cat,
                defaults={"value": Decimal(value)},
            )
        aux_node = ProductionLine.objects.create(
            line_code="W-AUX-STD", line_name="辅机单元", node_type=ProductionLine.NODE_AUX, parent=self.ws
        )
        preform_node = ProductionLine.objects.create(
            line_code="W-AUX-STD-PREFORM", line_name="瓶胚单元", node_type=ProductionLine.NODE_AUX, parent=self.ws
        )
        gw = self.gw
        mi = EnergyMeter.objects.create(
            code="E-WSICE", name="标准冰水电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=aux_node, gateway=gw, unit="kWh",
            usage_type="辅机用电", device_name="冰水",
        )
        ma = EnergyMeter.objects.create(
            code="E-WSAIR", name="标准高压电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=aux_node, gateway=gw, unit="kWh",
            usage_type="辅机用电", device_name="高压",
        )
        mp = EnergyMeter.objects.create(
            code="E-WSPF", name="标准瓶胚电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=preform_node, gateway=gw, unit="kWh",
            usage_type="瓶胚用电", device_name="瓶胚机",
        )
        client = Client()
        base = {"date": self.DAY.isoformat(), "granularity": "hour", "kind": "elec", "workshop": "WS-CARB"}

        def std_of(**extra):
            res = client.get("/api/energy/range", {**base, **extra})
            self.assertEqual(res.status_code, 200, res.content)
            return res.json()["unitConsumption"].get("standard")

        self.assertEqual(std_of(usage_type="辅机用电"), 0.3, "辅机用电 = 冰水+高低压 → aux_all")
        self.assertEqual(std_of(usage_type="辅机用电", device="冰水"), 0.1, "冰水设备组 → ice_water")
        self.assertEqual(std_of(usage_type="辅机用电", device="高压"), 0.15, "高低压设备组 → air")
        self.assertEqual(std_of(node="W-AUX-STD"), 0.3, "空压冰水节点 → aux_all")
        self.assertEqual(std_of(meter=mi.code), 0.1, "单块冰水表 → ice_water")
        self.assertIsNone(std_of(usage_type="瓶胚用电"), "瓶胚只计电量，不画标准虚线")
        self.assertIsNone(std_of(meter=mp.code), "瓶胚单表同样不画")
        # 多线聚合（生产线用电）：再造第二条线 + 两块「生产线用电」表 → 车间标准
        line2 = ProductionLine.objects.create(
            line_code="W902", line_name="标准二线", node_type=ProductionLine.NODE_LINE, parent=self.ws
        )
        for code, ln in (("E-WSD1", self.line), ("E-WSD2", line2)):
            EnergyMeter.objects.create(
                code=code, name=f"标准产线电表{code}", energy_type=etype(EnergyType.ELECTRIC),
                scope=EnergyMeter.SCOPE_LINE, line=ln, gateway=self.gw, unit="kWh",
                usage_type="生产线用电", device_name="生产线",
            )
        self.assertEqual(
            std_of(usage_type="生产线用电"), 0.56,
            "多线聚合（生产线用电）保持既有行为：车间标准",
        )
        # 产线单表 → 该线标准（与 scope=line 同口径；本线未配置 → None，不拿车间标准顶）
        self.assertIsNone(std_of(meter=self.meter.code), "产线单表 → 线标准（未配置为 None）")

    def test_range绑定树冰水设备组含产线冰水表也给冰水标准(self):
        """B-577 返修：绑定树「冰水机」设备绑了产线节点的冰水机表（生产实测）。

        生产绑定树 TYPE 3「辅机用电」的「冰水机」设备 = 5 台空压冰水节点冰水表
        + E-A5-03（五线冰水机电表，挂 W104、usage_type=生产线用电）。选「冰水机」
        或「辅机用电 · 全部设备」时，现场要的就是冰水 / 辅机整体口径，标准虚线
        不能因为混入这块产线表就退回车间标准 —— 放宽版归类按设备语义关键词
        （E-A5-03 名称含「冰水」）把它算进冰水分项。
        """
        from apps.energy.models import (
            MeterBindingAssignment,
            MeterBindingDevice,
            MeterBindingType,
            MeterBindingWorkshop,
        )

        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), defaults={"value": Decimal("0.56")}
        )
        for cat, value in (
            (WorkshopStandard.CATEGORY_ICE_WATER, "0.10"),
            (WorkshopStandard.CATEGORY_AIR, "0.15"),
            (WorkshopStandard.CATEGORY_AUX_ALL, "0.30"),
        ):
            WorkshopStandard.objects.update_or_create(
                energy_type=etype(EnergyType.ELECTRIC), category=cat,
                defaults={"value": Decimal(value)},
            )
        aux_node = ProductionLine.objects.create(
            line_code="W-AUX-STD", line_name="辅机单元", node_type=ProductionLine.NODE_AUX, parent=self.ws
        )
        mi = EnergyMeter.objects.create(
            code="E-WSICE", name="标准冰水电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=aux_node, gateway=self.gw, unit="kWh",
            usage_type="辅机用电", device_name="冰水机",
        )
        ma = EnergyMeter.objects.create(
            code="E-WSAIR", name="标准高压电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=aux_node, gateway=self.gw, unit="kWh",
            usage_type="辅机用电", device_name="高压机",
        )
        # 产线节点上的冰水机表（生产实测 E-A5-03 同款：挂线、usage_type=生产线用电）
        line2 = ProductionLine.objects.create(
            line_code="W902", line_name="标准二线", node_type=ProductionLine.NODE_LINE, parent=self.ws
        )
        mi_line = EnergyMeter.objects.create(
            code="E-WSICE2", name="二线冰水机电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=line2, gateway=self.gw, unit="kWh",
            usage_type="生产线用电", device_name="冰水机",
        )
        bws = MeterBindingWorkshop.objects.create(name="标准绑定车间")
        btype = MeterBindingType.objects.create(workshop=bws, energy_type=etype(EnergyType.ELECTRIC), name="辅机用电")
        dev_ice = MeterBindingDevice.objects.create(type=btype, name="冰水机")
        dev_air = MeterBindingDevice.objects.create(type=btype, name="高压_低压机")
        for dev, m in ((dev_ice, mi), (dev_ice, mi_line), (dev_air, ma)):
            MeterBindingAssignment.objects.create(device=dev, meter=m)
        client = Client()
        base = {"date": self.DAY.isoformat(), "granularity": "hour", "kind": "elec"}

        def std_of(**extra):
            res = client.get("/api/energy/range", {**base, **extra})
            self.assertEqual(res.status_code, 200, res.content)
            return res.json()["unitConsumption"].get("standard")

        self.assertEqual(
            std_of(binding=dev_ice.id), 0.1,
            "绑定树「冰水机」设备（含产线冰水表）→ 冰水标准，不退车间 0.56",
        )
        self.assertEqual(
            std_of(bindingType=btype.id), 0.3,
            "辅机用电全部设备（冰水+高压+产线冰水表）→ 辅机整体标准",
        )
        self.assertEqual(std_of(binding=dev_air.id), 0.15, "高压设备组 → 高低压标准")
        self.assertEqual(
            std_of(meter=mi_line.code), 0.1,
            "产线节点的冰水机单表 → 按语义给冰水标准",
        )
        # 配置了精确口径行后，bd / bt 行优先于预设分项（设备行 > 类型行 > 预设）
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), category=f"bd:{dev_ice.id}",
            defaults={"value": Decimal("0.05")},
        )
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), category=f"bt:{btype.id}",
            defaults={"value": Decimal("0.25")},
        )
        self.assertEqual(std_of(binding=dev_ice.id), 0.05, "设备行 bd:<id> 优先于预设分项")
        self.assertEqual(std_of(bindingType=btype.id), 0.25, "类型行 bt:<id> 优先于预设分项")
        self.assertEqual(std_of(usage_type="辅机用电"), 0.3, "无绑定参数的旧口径仍走预设分项")


class DailyEnergyReportTests(TestCase):
    """v1.13.5：能源日报 —— 各线每日用电/产量/电单耗 + 线别小计（含瓶胚）
    + 辅机小计 + 全厂总用电/水/汽/产量与电/水/汽单耗。

    数据源 = `S.period_rows`（已结算日读日汇总），本用例用真实链路造数：
    先灌 `energy_hourly`（24 桶），跑 `summarize_days` 生成日汇总行
    （产线电力 + 辅机电力 + 车间水/汽），再灌 `production_hourly` 产量，
    最后核对日报的每一个数。
    """

    DAY = datetime(2026, 11, 20).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line1 = ProductionLine.objects.create(
            line_code="W951", line_name="日报一线", node_type=ProductionLine.NODE_LINE, parent=cls.ws
        )
        cls.line2 = ProductionLine.objects.create(
            line_code="W952", line_name="日报二线", node_type=ProductionLine.NODE_LINE, parent=cls.ws
        )
        cls.aux = ProductionLine.objects.create(
            line_code="W-AUX1", line_name="辅机单元", node_type=ProductionLine.NODE_AUX, parent=cls.ws
        )
        cls.preform = ProductionLine.objects.create(
            line_code="W-AUX-PREFORM", line_name="瓶胚单元", node_type=ProductionLine.NODE_AUX, parent=cls.ws
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-REP", name="日报网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.m1 = EnergyMeter.objects.create(
            code="E-REP-1", name="日报一线电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line1, gateway=cls.gw, unit="kWh",
        )
        cls.m2 = EnergyMeter.objects.create(
            code="E-REP-2", name="日报二线电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line2, gateway=cls.gw, unit="kWh",
        )
        cls.ma = EnergyMeter.objects.create(
            code="E-REP-A", name="日报辅机电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw, unit="kWh",
            usage_type="调配用电", device_name="溶糖CIP",
        )
        # v1.14.0：辅机分项 —— 冰水 / 高低压（空压冰水节点）与瓶胚
        cls.mi = EnergyMeter.objects.create(
            code="E-REP-I", name="日报冰水电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw, unit="kWh",
            usage_type="辅机用电", device_name="冰水泵1",
        )
        cls.mr = EnergyMeter.objects.create(
            code="E-REP-R", name="日报高压机电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw, unit="kWh",
            usage_type="辅机用电", device_name="1号高压机",
        )
        cls.mp = EnergyMeter.objects.create(
            code="E-REP-P", name="日报瓶胚电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.preform, gateway=cls.gw, unit="kWh",
            usage_type="瓶胚用电", device_name="瓶胚机1",
        )
        cls.mw = EnergyMeter.objects.create(
            code="W-REP-1", name="日报水表", energy_type=etype(EnergyType.WATER),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )
        cls.ms = EnergyMeter.objects.create(
            code="S-REP-1", name="日报汽表", energy_type=etype(EnergyType.STEAM),
            scope=EnergyMeter.SCOPE_WORKSHOP, line=cls.ws, gateway=cls.gw, unit="t",
        )

    @staticmethod
    def _hourly(meter, day, per_bucket):
        for i in range(24):
            stat_date, stat_hour = B.hour_bucket(day, i)
            EnergyHourly.objects.create(
                meter=meter, line=meter.line, energy_type=meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal(str(per_bucket)), quality=EnergyHourly.Q_OK,
            )

    def test_日报数字全链路核对(self):
        # 24 桶小时数据：一线 10/桶、二线 5/桶、调配 2/桶、冰水 1/桶、高压 0.5/桶、
        # 瓶胚 3/桶、水 1/桶、汽 0.5/桶
        self._hourly(self.m1, self.DAY, 10)
        self._hourly(self.m2, self.DAY, 5)
        self._hourly(self.ma, self.DAY, 2)
        self._hourly(self.mi, self.DAY, 1)
        self._hourly(self.mr, self.DAY, Decimal("0.5"))
        self._hourly(self.mp, self.DAY, 3)
        self._hourly(self.mw, self.DAY, 1)
        self._hourly(self.ms, self.DAY, Decimal("0.5"))
        S.summarize_days(self.DAY)  # 生成日汇总（产线电力 / 辅机电力 / 车间水汽）
        # 产量：一线前 6 桶各 20 标箱、二线前 6 桶各 10 标箱
        for i in range(6):
            stat_date, stat_hour = B.hour_bucket(self.DAY, i)
            ProductionHourly.objects.create(
                line=self.line1, stat_date=stat_date, stat_hour=stat_hour,
                output=Decimal("20"), quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
            )
            ProductionHourly.objects.create(
                line=self.line2, stat_date=stat_date, stat_hour=stat_hour,
                output=Decimal("10"), quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
            )

        res = Client().get(
            "/api/admin/report/daily-energy",
            {"from": self.DAY.isoformat(), "to": self.DAY.isoformat()},
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(len(body["days"]), 1)
        row = body["days"][0]
        self.assertEqual(row["lines"]["W951"]["kwh"], 240.0)
        self.assertEqual(row["lines"]["W951"]["output"], 120.0)
        self.assertEqual(row["lines"]["W951"]["unitKwh"], 2.0, "240kWh ÷ 120标箱 = 2.0")
        self.assertEqual(row["lines"]["W952"]["kwh"], 120.0)
        self.assertEqual(row["lineKwhSubtotal"], 360.0, "线别小计 = 六线之和（含各线瓶胚电表）")
        self.assertEqual(row["lineOutputSubtotal"], 180.0)
        # ── 辅机分项（v1.14.0）：瓶胚 3×24=72、冰水 1×24=24、高压 0.5×24=12 ──
        aux = row["aux"]
        self.assertEqual(aux["preformKwh"], 72.0, "瓶胚只计电量（不算单耗）")
        self.assertNotIn("preformUnitKwh", aux, "瓶胚没有单耗 —— 产量未接入，现场明确不算")
        self.assertEqual(aux["iceKwh"], 24.0)
        self.assertEqual(aux["airKwh"], 12.0)
        self.assertEqual(aux["auxAllKwh"], 36.0, "辅机整体 = 冰水 + 高低压（不含瓶胚 / 调配）")
        self.assertEqual(aux["iceUnitKwh"], 0.133, "24 ÷ 180 全厂产量")
        self.assertEqual(aux["airUnitKwh"], 0.067, "12 ÷ 180")
        self.assertEqual(aux["auxAllUnitKwh"], 0.2, "36 ÷ 180")
        # 标准未配置 → 如实 null（界面显示 --，不拿车间标准冒充分项标准）
        self.assertEqual(body["auxStandards"], {"ice": None, "air": None, "auxAll": None})
        self.assertEqual(row["auxKwh"], 156.0, "辅机小计 = 全部辅机节点（调配48+冰水24+高压12+瓶胚72）")
        self.assertEqual(row["totalKwh"], 516.0, "全厂总用电 = 线别小计 + 辅机小计")
        self.assertEqual(row["waterT"], 24.0)
        self.assertEqual(row["steamT"], 12.0)
        self.assertEqual(row["totalOutput"], 180.0)
        self.assertEqual(row["totalUnitKwh"], 2.867, "516 ÷ 180")
        # 水单耗：本用例未造成本水行 → 如实 None（与水计量页同口径，不拿总用水硬算）
        self.assertIsNone(row["waterUnitKg"], "成本水缺失 → 水单耗 --")
        self.assertEqual(row["steamUnitKg"], 66.667, "12t×1000 ÷ 180标箱")

    def test_日报辅机分项标准对比值随配置下发(self):
        """配置了冰水 / 高低压 / 辅机整体标准后，auxStandards 原值下发（kWh/标箱）。"""
        self._hourly(self.mi, self.DAY, 1)
        S.summarize_days(self.DAY)
        for cat, value in (
            (WorkshopStandard.CATEGORY_ICE_WATER, "0.10"),
            (WorkshopStandard.CATEGORY_AIR, "0.15"),
            (WorkshopStandard.CATEGORY_AUX_ALL, "0.30"),
        ):
            WorkshopStandard.objects.create(
                energy_type=etype(EnergyType.ELECTRIC), category=cat, value=Decimal(value)
            )
        res = Client().get(
            "/api/admin/report/daily-energy",
            {"from": self.DAY.isoformat(), "to": self.DAY.isoformat()},
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["auxStandards"], {"ice": 0.1, "air": 0.15, "auxAll": 0.3})

    def test_辅机分组节点优先_组合表名称不串组(self):
        """组合表 device_name 带多关键词时按节点归类（生产实测 E-AUX-3-9）。

        「3号高压机+5/6号吹瓶冰水机+2台瓶胚低压机电表」挂在空压冰水节点、
        现场归类「高压」—— 名称里的「瓶胚」不能把它抢进瓶胚组，否则
        瓶胚会出现本不该有的「标准 / 单耗」（瓶胚只计电量）。
        """
        combo = EnergyMeter.objects.create(
            code="E-REP-COMBO", name="3号高压机+吹瓶冰水机+瓶胚低压机电表",
            energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=self.aux, gateway=self.gw, unit="kWh",
            usage_type="辅机用电", device_name="高压",
        )
        groups = api._aux_electric_groups()
        self.assertIn(combo, groups["air"], "空压冰水节点 + 高压关键词 → 高低压组")
        self.assertNotIn(combo, groups["preform"])
        self.assertIn(self.mp, groups["preform"], "PREFORM 节点 → 瓶胚组（节点优先）")
        self.assertNotIn(self.mp, groups["air"], "瓶胚节点电表不进高低压组")

    def test_日报跨天区间辅机分项按生产日分桶(self):
        """跨天区间（部署实测暴露）：to_d 当天的辅机分项不能因为分桶越界变 null。

        `_kwh_by_day` 此前用 `hour_index(from_d, …)` 分桶，它只认 from_d 一个
        生产日 —— 查 12-22~12-23 两天时，12-23 当天（stat_date=12-23 时 ≥6 与
        12-24 凌晨 0—5）的行全被丢掉，日报「今天」的辅机分项整列 --。
        """
        # 12-21：冰水 2/桶 ×24 = 48；12-22：冰水 1/桶 ×24 = 24
        self._hourly(self.mi, self.DAY, 2)  # DAY = 2026-11-20（测试锚定日）
        day2 = self.DAY + timedelta(days=2)
        self._hourly(self.mi, day2, 1)
        res = Client().get(
            "/api/admin/report/daily-energy",
            {"from": self.DAY.isoformat(), "to": day2.isoformat()},
        )
        self.assertEqual(res.status_code, 200, res.content)
        rows = {r["day"]: r for r in res.json()["days"]}
        self.assertEqual(rows[self.DAY.isoformat()]["aux"]["iceKwh"], 48.0)
        # DAY+1 完全没数 → None（不补 0）；DAY+2 有数 → 24
        self.assertIsNone(rows[(self.DAY + timedelta(days=1)).isoformat()]["aux"]["iceKwh"])
        self.assertEqual(rows[day2.isoformat()]["aux"]["iceKwh"], 24.0, "to_d 当天必须按 day_of_hour 归桶")

    def test_月报粒度与水利用率(self):
        """v1.14.0：granularity=month 行 = 自然月；水利用率 = 成本水×0.65÷水×100%。"""
        from apps.energy.models import CostWaterDaily

        self._hourly(self.m1, self.DAY, 10)
        self._hourly(self.mw, self.DAY, 1)
        S.summarize_days(self.DAY)
        # 月行读 energy_monthly（生产由 rollup 每日维护），测试里现跑一次月汇总
        S.summarize_periods(S.DIM_MONTH, S.recent_months(1, datetime(self.DAY.year, self.DAY.month, 15)), datetime(self.DAY.year, self.DAY.month, 15, 12))
        for i in range(6):
            stat_date, stat_hour = B.hour_bucket(self.DAY, i)
            ProductionHourly.objects.create(
                line=self.line1, stat_date=stat_date, stat_hour=stat_hour,
                output=Decimal("20"), quality=ProductionHourly.Q_OK, source=ProductionHourly.SOURCE_PLC,
            )
        # 成本水：生产日当天一行 6t → 利用率 = 6×0.65÷24t×100 = 16.25%
        CostWaterDaily.objects.create(stat_date=self.DAY, total_water_usage=Decimal("6"))

        res = Client().get(
            "/api/admin/report/daily-energy",
            {"from": self.DAY.isoformat(), "to": self.DAY.isoformat(), "granularity": "month"},
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["granularity"], "month")
        self.assertEqual(len(body["days"]), 1)
        row = body["days"][0]
        self.assertEqual(row["day"], self.DAY.strftime("%Y-%m"))
        self.assertEqual(row["totalKwh"], 240.0, "月行电量 = 该月各生产日之和")
        self.assertEqual(row["totalOutput"], 120.0)
        self.assertEqual(row["waterT"], 24.0)
        self.assertEqual(row["costWaterT"], 6.0)
        self.assertEqual(row["waterUtilization"], 16.25, "6×0.65÷24×100")
        # 水单耗与水计量页同口径：(总用水 − 成本水) × 1000 ÷ 标箱 = (24−6)×1000÷120
        self.assertEqual(row["waterUnitKg"], 150.0)
        # 日粒度同样带水利用率与同口径水单耗
        res2 = Client().get(
            "/api/admin/report/daily-energy",
            {"from": self.DAY.isoformat(), "to": self.DAY.isoformat()},
        )
        self.assertEqual(res2.json()["days"][0]["waterUtilization"], 16.25)
        self.assertEqual(res2.json()["days"][0]["waterUnitKg"], 150.0)

    def test_日报参数校验(self):
        c = Client()
        res = c.get("/api/admin/report/daily-energy", {"from": "2026-11-20", "to": "2026-11-19"})
        self.assertEqual(res.status_code, 400)
        res = c.get("/api/admin/report/daily-energy", {"from": "2026-01-01", "to": "2026-12-31"})
        self.assertEqual(res.status_code, 400, "单次最多 92 天")


class CompletedHoursTests(TestCase):
    """v1.14.0：数据上报完整率口径 —— 应报点数按「已结束小时」算（`completed_hours`）。

    现场（2026-12-23）：采集是整点采上一小时，10:00 最多结算到 09:00 那一桶。
    旧口径按 `started_hours` 算，把正在进行、必然还没有数的当前小时当成
    「应报未报」，完整率整天被压低一个点位。
    """

    DAY = datetime(2026, 12, 23).date()  # 生产日 06:00 → 次日 06:00

    def test_completed_hours_整点只算已结束的桶(self):
        # 10:00：已开始 5 桶（06—10），已结束 4 桶（06—09）
        now = datetime(2026, 12, 23, 10, 0, 30)
        self.assertEqual(B.started_hours(self.DAY, now), 5)
        self.assertEqual(B.completed_hours(self.DAY, now), 4)
        # 10:59 仍是 4（10 点那桶还没走完）
        self.assertEqual(B.completed_hours(self.DAY, datetime(2026, 12, 23, 10, 59)), 4)
        # 11:00 整点：09—10 桶结算 → 5
        self.assertEqual(B.completed_hours(self.DAY, datetime(2026, 12, 23, 11, 0)), 5)
        # 06:30：第一桶还在走 → 0
        self.assertEqual(B.completed_hours(self.DAY, datetime(2026, 12, 23, 6, 30)), 0)
        # 生产日开始前（05:59）→ 0；生产日结束后（次日 06:01）→ 24
        self.assertEqual(B.completed_hours(self.DAY, datetime(2026, 12, 23, 5, 59)), 0)
        self.assertEqual(B.completed_hours(self.DAY, datetime(2026, 12, 24, 6, 1)), 24)

    def test_admin_quality_应报点数不含正在进行的当前小时(self):
        """现场口径：10 点最多上传到 9 点的数据，不应把 10 点算进应报标准。"""
        workshop = ProductionLine.default_workshop()
        line = ProductionLine.objects.create(
            line_code="W961", line_name="完整率线", node_type=ProductionLine.NODE_LINE, parent=workshop
        )
        gw = EnergyGateway.objects.create(
            code="GW-CH", name="完整率网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        meter = EnergyMeter.objects.create(
            code="E-CH-01", name="完整率电表", energy_type=etype(),
            scope=EnergyMeter.SCOPE_LINE, line=line, gateway=gw, unit="kWh",
        )
        # 已结束的 4 桶（06—09）都有数；正在走的 10 点桶没有行
        for i in range(4):
            stat_date, stat_hour = B.hour_bucket(self.DAY, i)
            EnergyHourly.objects.create(
                meter=meter, line=line, energy_type=meter.energy_type,
                stat_date=stat_date, stat_hour=stat_hour,
                consumption=Decimal("10"), quality=EnergyHourly.Q_OK,
            )
        with mock.patch.object(api, "datetime") as dt:
            dt.now.return_value = datetime(2026, 12, 23, 10, 0, 30)
            res = Client().get("/api/admin/quality")
        self.assertEqual(res.status_code, 200, res.content)
        row = res.json()[0]
        self.assertEqual(row["expectPoints"], 4, "10 点只应报 06—09 四个已结束的整点")
        self.assertEqual(row["receivedPoints"], 4)
        self.assertEqual(row["rate"], 100.0)


class AuxStandardConfigTests(TestCase):
    """v1.14.0：车间 / 辅机标准单耗配置接口 —— 口径分组（workshop + 冰水/高低压/辅机整体）。

    现场口径：辅机分项只配电（kWh/标箱，用量 ÷ 全厂产量对比）；
    瓶胚产量未接入只计电量，**不提供**瓶胚标准。
    """

    def test_get返回车间与辅机分项两组(self):
        res = Client().get("/api/admin/standard-units/workshop")
        self.assertEqual(res.status_code, 200, res.content)
        items = res.json()["items"]
        workshop = [i for i in items if i["scope"] == "workshop"]
        aux = [i for i in items if i["scope"] in ("ice_water", "air", "aux_all")]
        binding = [i for i in items if i["scope"].startswith(("bw:", "bt:", "bd:"))]
        self.assertEqual(len(workshop), 3, "车间口径：电 / 水 / 汽三行")
        self.assertEqual({i["energy"] for i in workshop}, {"ELECTRIC", "WATER", "STEAM"})
        self.assertEqual(
            [i["scope"] for i in aux],
            ["ice_water", "air", "aux_all"],
            "辅机分项：冰水 / 高低压 / 辅机整体，各一行电；无瓶胚预设",
        )
        self.assertTrue(all(i["energy"] == "ELECTRIC" for i in aux))
        self.assertTrue(all(i["unit"] == "kWh/标箱" for i in aux))
        self.assertEqual(binding, [], "未配置绑定口径时 items 不含 bw/bt/bd 行")

    def test_put按口径分组保存(self):
        payload = {
            "values": {
                "workshop": {"ELECTRIC": "0.60"},
                "ice_water": {"ELECTRIC": "0.10"},
                "air": {"ELECTRIC": "0.15"},
                "aux_all": {"ELECTRIC": "0.30"},
            }
        }
        res = Client().put(
            "/api/admin/standard-units/workshop",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["saved"], 4)
        values = {(i["scope"], i["energy"]): i["value"] for i in body["items"]}
        self.assertEqual(values[("workshop", "ELECTRIC")], 0.6)
        self.assertEqual(values[("ice_water", "ELECTRIC")], 0.1)
        self.assertEqual(values[("air", "ELECTRIC")], 0.15)
        self.assertEqual(values[("aux_all", "ELECTRIC")], 0.3)
        # services 层读取：workshop_standard 不受分项影响，category_standard 各自取值
        self.assertEqual(STD.workshop_standard(EnergyType.ELECTRIC), 0.6)
        self.assertEqual(STD.category_standard(WorkshopStandard.CATEGORY_ICE_WATER), 0.1)
        self.assertEqual(STD.category_standard(WorkshopStandard.CATEGORY_AIR), 0.15)
        self.assertEqual(STD.category_standard(WorkshopStandard.CATEGORY_AUX_ALL), 0.3)
        self.assertIsNone(STD.category_standard(WorkshopStandard.CATEGORY_ICE_WATER, EnergyType.WATER))

    def test_put拒绝未知口径与辅机非电(self):
        c = Client()
        res = c.put(
            "/api/admin/standard-units/workshop",
            data=json.dumps({"values": {"preform": {"ELECTRIC": "1"}}}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400, "瓶胚不提供标准配置（产量未接入，只计电量）")
        res = c.put(
            "/api/admin/standard-units/workshop",
            data=json.dumps({"values": {"ice_water": {"WATER": "1"}}}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400, "辅机分项只支持电")

    def test_绑定树口径可添加与删除(self):
        """v1.14.0：标准可对计量绑定树的任意车间 / 类型 / 设备添加（如调配用电）。"""
        from apps.energy.models import (
            MeterBindingAssignment,
            MeterBindingDevice,
            MeterBindingType,
            MeterBindingWorkshop,
        )

        ws = ProductionLine.default_workshop()
        gw = EnergyGateway.objects.create(
            code="GW-SC", name="口径网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        line = ProductionLine.objects.create(
            line_code="W971", line_name="口径线", node_type=ProductionLine.NODE_LINE, parent=ws
        )
        meter = EnergyMeter.objects.create(
            code="E-SC-01", name="口径电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=line, gateway=gw, unit="kWh",
        )
        bws = MeterBindingWorkshop.objects.create(name="碳水绑定车间")
        bt = MeterBindingType.objects.create(workshop=bws, energy_type=etype(EnergyType.ELECTRIC), name="调配用电")
        bd = MeterBindingDevice.objects.create(type=bt, name="溶糖CIP")
        MeterBindingAssignment.objects.create(device=bd, meter=meter)
        c = Client()

        # 添加设备行 + 类型行
        payload = {"values": {"bd:%d" % bd.id: {"ELECTRIC": "0.08"}, "bt:%d" % bt.id: {"ELECTRIC": "0.12"}}}
        res = c.put(
            "/api/admin/standard-units/workshop",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        items = {i["scope"]: i for i in res.json()["items"]}
        self.assertIn("bd:%d" % bd.id, items, "配置过的绑定口径出现在 items 里")
        self.assertEqual(items["bd:%d" % bd.id]["value"], 0.08)
        self.assertEqual(items["bt:%d" % bt.id]["label"], "调配用电（类型）")
        self.assertIn("溶糖CIP", items["bd:%d" % bd.id]["label"], "设备行 label 带类型与设备名")
        self.assertEqual(STD.category_standard("bd:%d" % bd.id), 0.08)

        # 不存在的绑定对象 → 400（防幽灵行）
        res = c.put(
            "/api/admin/standard-units/workshop",
            data=json.dumps({"values": {"bd:99999": {"ELECTRIC": "1"}}}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)

        # deletes 删除整行
        res = c.put(
            "/api/admin/standard-units/workshop",
            data=json.dumps({"values": {}, "deletes": ["bd:%d" % bd.id]}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        items = {i["scope"] for i in res.json()["items"]}
        self.assertNotIn("bd:%d" % bd.id, items, "删除后的口径行不再出现在 items 里")
        self.assertIsNone(STD.category_standard("bd:%d" % bd.id))
        # bt 行未删，仍在
        self.assertIn("bt:%d" % bt.id, items)


class StandardOverAlertTests(TestCase):
    """v1.14.0：单耗超标通知 —— 车间 / 类型 / 设备单耗超标准 x% 推飞书。

    阈值在「系统参数」页（alert.standard_over_percent，NULL / 0 = 关闭）；
    标准单耗解析与电计量页虚线同源：本口径行 → 语义归类预设分项
    （ice_water / air / aux_all）→ 单线行标准 → 车间标准；纯瓶胚 / 调配
    未配置标准则不评判。同一「口径 + 小时」只发一次（FeishuAlertLog）。
    """

    DAY = datetime(2026, 11, 20).date()

    @classmethod
    def setUpTestData(cls):
        cls.ws = ProductionLine.default_workshop()
        cls.line = ProductionLine.objects.create(
            line_code="W981", line_name="超标线", node_type=ProductionLine.NODE_LINE,
            parent=cls.ws, product="冰红茶 500ml",
        )
        cls.aux = ProductionLine.objects.create(
            line_code="W-AUX-SO", line_name="超标辅机", node_type=ProductionLine.NODE_AUX, parent=cls.ws
        )
        cls.gw = EnergyGateway.objects.create(
            code="GW-SO", name="超标网关", kind=EnergyGateway.KIND_MODBUS, host="127.0.0.1", port=9
        )
        cls.m1 = EnergyMeter.objects.create(
            code="E-SO-1", name="超标线电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.line, gateway=cls.gw, unit="kWh",
            usage_type="生产线用电", device_name="生产线",
        )
        cls.mi = EnergyMeter.objects.create(
            code="E-SO-I", name="超标冰水电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw, unit="kWh",
            usage_type="辅机用电", device_name="冰水机",
        )
        cls.mb = EnergyMeter.objects.create(
            code="E-SO-B", name="超标调配电表", energy_type=etype(EnergyType.ELECTRIC),
            scope=EnergyMeter.SCOPE_LINE, line=cls.aux, gateway=cls.gw, unit="kWh",
            usage_type="调配用电", device_name="溶糖CIP",
        )
        # 绑定树：车间 → 生产线用电 / 辅机用电 / 调配用电
        cls.bws = MeterBindingWorkshop.objects.create(name="超标绑定车间")
        cls.bt_line = MeterBindingType.objects.create(
            workshop=cls.bws, energy_type=etype(EnergyType.ELECTRIC), name="生产线用电"
        )
        cls.bt_aux = MeterBindingType.objects.create(
            workshop=cls.bws, energy_type=etype(EnergyType.ELECTRIC), name="辅机用电"
        )
        cls.bt_blend = MeterBindingType.objects.create(
            workshop=cls.bws, energy_type=etype(EnergyType.ELECTRIC), name="调配用电"
        )
        cls.dev_line = MeterBindingDevice.objects.create(type=cls.bt_line, name="一线")
        cls.dev_ice = MeterBindingDevice.objects.create(type=cls.bt_aux, name="冰水机")
        cls.dev_blend = MeterBindingDevice.objects.create(type=cls.bt_blend, name="调配")
        for dev, m in ((cls.dev_line, cls.m1), (cls.dev_ice, cls.mi), (cls.dev_blend, cls.mb)):
            MeterBindingAssignment.objects.create(device=dev, meter=m)
        # 预设辅机分项：冰水 0.10（车间 0.56 由迁移种子给出）
        WorkshopStandard.objects.update_or_create(
            energy_type=etype(EnergyType.ELECTRIC), category=WorkshopStandard.CATEGORY_ICE_WATER,
            defaults={"value": Decimal("0.10")},
        )
        # 阈值 10%
        SystemParam.objects.update_or_create(
            key="alert.standard_over_percent",
            defaults={"name": "单耗超标通知阈值", "value": Decimal("10"), "unit": "%", "group": "飞书通知"},
        )

    @staticmethod
    def _hourly(meter, day, hour, value):
        # hour = **时钟小时**：扫描按「上一个已结束小时」的时钟桶查
        # （11:05 扫 10:00—11:00 那桶），不能用生产日序号（hour_bucket）
        EnergyHourly.objects.create(
            meter=meter, line=meter.line, energy_type=meter.energy_type,
            stat_date=day, stat_hour=hour,
            consumption=Decimal(str(value)), quality=EnergyHourly.Q_OK,
        )

    @staticmethod
    def _output(line, day, hour, value):
        ProductionCaseHourly.objects.create(
            line=line, stat_date=day, stat_hour=hour,
            standard_cases=Decimal(str(value)),
        )

    @staticmethod
    def _patched_scan(now):
        """拦截飞书发送（不发真网络），返回 (scan结果, 已发送卡片列表)。"""
        from types import SimpleNamespace
        sent_cards = []

        def fake_send(card, chat_id=None, cfg=None):
            sent_cards.append(card)
            return "mid-test"

        cfg = SimpleNamespace(
            enabled=True, app_id="a", app_secret="s", chat_id="c",
            electric_threshold=0, water_threshold=0, steam_threshold=0,
        )
        with mock.patch.object(feishu_alerts_service.FS, "load_config", return_value=cfg), \
             mock.patch.object(feishu_alerts_service.FS, "send_card", side_effect=fake_send):
            res = feishu_alerts_service.scan_standard_over(now=now)
        return res, sent_cards

    def test_超标准单元推送且同小时只发一次(self):
        # 10 点：线表 100kWh / 产量 100 标箱 → 单耗 1.0；车间标准 0.56 → 超 78.6%
        # 冰水表 20kWh / 全厂产量 100 → 0.2；预设冰水 0.10 → 超 100%
        # 调配表无标准 → 不评判
        self._hourly(self.m1, self.DAY, 10, 100)
        self._hourly(self.mi, self.DAY, 10, 20)
        self._hourly(self.mb, self.DAY, 10, 30)
        self._output(self.line, self.DAY, 10, 100)

        now = datetime(2026, 11, 20, 11, 5)
        res, cards = self._patched_scan(now)
        self.assertTrue(res["enabled"])
        self.assertGreaterEqual(res["sent"], 3, "线设备/线类型/冰水设备/冰水类型/车间 多单元命中")
        self.assertEqual(res["errors"], [])
        # 卡片包含现场要求的信息要素
        head = cards[0]["elements"][0]["text"]["content"]
        for key in ("所属车间", "用电量", "标箱产量", "实际单耗", "标准单耗", "超出幅度"):
            self.assertIn(key, head)
        # 同一小时重跑 → 全部去重跳过
        res2, cards2 = self._patched_scan(now)
        self.assertEqual(res2["sent"], 0)
        self.assertEqual(res2["skipped"], res["sent"])
        self.assertEqual(cards2, [])

    def test_阈值为0或未配置则不检查(self):
        self._hourly(self.m1, self.DAY, 10, 100)
        self._output(self.line, self.DAY, 10, 100)
        SystemParam.objects.update_or_create(
            key="alert.standard_over_percent", defaults={"value": None}
        )
        res, cards = self._patched_scan(datetime(2026, 11, 20, 11, 5))
        self.assertEqual(res["checked"], 0)
        self.assertEqual(res["sent"], 0)
        self.assertEqual(cards, [])

    def test_未超标准不推送(self):
        # 单耗 0.55 < 0.56 × 1.1 = 0.616
        self._hourly(self.m1, self.DAY, 10, 55)
        self._output(self.line, self.DAY, 10, 100)
        res, cards = self._patched_scan(datetime(2026, 11, 20, 11, 5))
        self.assertEqual(res["sent"], 0)
        self.assertEqual(cards, [])
