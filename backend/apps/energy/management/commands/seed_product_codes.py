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
        for sort, (code, name) in enumerate(VARIETY):
            _, made = VarietyCode.objects.get_or_create(
                code=code, defaults={"name": name, "sort": sort}
            )
            created += 1 if made else 0
        for sort, (code, ml, standard_in) in enumerate(CAPACITY):
            _, made = CapacityCode.objects.get_or_create(
                code=code,
                defaults={
                    "capacity_ml": ml,
                    "standard_in_count": standard_in,
                    "sort": sort,
                },
            )
            created += 1 if made else 0
        for sort, (code, value) in enumerate(IN_COUNT):
            _, made = InCountCode.objects.get_or_create(
                code=code, defaults={"in_count": value, "sort": sort}
            )
            created += 1 if made else 0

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
