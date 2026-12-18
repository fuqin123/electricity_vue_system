"""登记品相 / 容量 / 入数编码默认映射（v1.9.1，幂等）。

只补缺失编码，不覆盖后台已改过的名称 / 容量 / 入数；
容量「标准入数」默认 15，现场可在「生产管理 → 编码映射」按实际瓶型修改。

    python manage.py seed_product_codes
    python manage.py seed_product_codes --show
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from ...models import CapacityCode, InCountCode, VarietyCode

VARIETY = [
    (0, "百事"), (1, "百事无糖"), (2, "七喜"), (3, "美橙"), (4, "清柠"),
    (5, "苹果"), (6, "葡萄"), (7, "西瓜"), (8, "荔枝"), (9, "香蕉"), (10, "无糖青柠"),
]
CAPACITY = [
    (0, 300, 15), (1, 330, 15), (2, 500, 15), (3, 600, 15),
    (4, 680, 15), (5, 1000, 15), (6, 1500, 15), (7, 2000, 15),
]
IN_COUNT = [(0, 24), (1, 12), (2, 8)]


class Command(BaseCommand):
    help = "登记品相 / 容量 / 入数编码映射（容量默认标准入数 15）"

    def add_arguments(self, parser):
        parser.add_argument("--show", action="store_true", help="打印当前全部映射")

    def handle(self, *args, **opts):
        created = 0
        # v1.13.1 起三张编码表有「线别」维度（lines 多对多），同一 code 可以
        # 按线别存多行 —— get_or_create 里的 .get() 会撞 MultipleObjectsReturned
        # （生产实机 2026-12-18 重启时暴露：同码已绑 3 个线别，entrypoint seed
        # 当场崩掉，backend 起不来）。种子的语义是「只补缺失编码」：
        # 任一同码行存在就跳过，不再创建全局行。
        for sort, (code, name) in enumerate(VARIETY):
            if VarietyCode.objects.filter(code=code).exists():
                continue
            VarietyCode.objects.create(code=code, name=name, sort=sort)
            created += 1
        for sort, (code, ml, standard_in) in enumerate(CAPACITY):
            if CapacityCode.objects.filter(code=code).exists():
                continue
            CapacityCode.objects.create(
                code=code, capacity_ml=ml, standard_in_count=standard_in, sort=sort
            )
            created += 1
        for sort, (code, value) in enumerate(IN_COUNT):
            if InCountCode.objects.filter(code=code).exists():
                continue
            InCountCode.objects.create(code=code, in_count=value, sort=sort)
            created += 1

        self.stdout.write(self.style.SUCCESS(f"编码映射：新增 {created} 条（已存在跳过）"))
        if opts["show"]:
            self.stdout.write("\n品相：")
            for v in VarietyCode.objects.all():
                self.stdout.write(f"  {v.code} → {v.name}")
            self.stdout.write("\n容量：")
            for c in CapacityCode.objects.all():
                std = "未配置" if c.standard_in_count is None else c.standard_in_count
                self.stdout.write(f"  {c.code} → {c.capacity_ml}ml，标准入数 {std}")
            self.stdout.write("\n入数：")
            for i in InCountCode.objects.all():
                self.stdout.write(f"  {i.code} → {i.in_count}")
