"""v1.9.1 补登记默认编码映射与标准入数。

`0030` 只建了品相 / 容量 / 入数三张映射表，默认数据依赖容器启动时的
`seed_product_codes`。如果现场只执行了 `migrate`（手工部署、旧入口脚本、
或 `EEP_AUTO_SEED=false`），三张表会是空的：PLC 读到的编码（如 2/2/2）
找不到对应行，标箱产量会被写成 0，产线「当前产品」也不会更新。

本迁移做两件事：
1. 补齐 `seed_product_codes` 中的默认编码（只补缺失，不覆盖现场改过的行）；
2. 把容量映射里仍为空的「标准入数」补为 15（现场标箱换算的分母），
   保证升级后不配置也能算出标箱；现场可在「生产管理 → 编码映射」继续修改。
"""

from __future__ import annotations

from django.db import migrations

VARIETY = [
    (0, "百事"), (1, "百事无糖"), (2, "七喜"), (3, "美橙"), (4, "清柠"),
    (5, "苹果"), (6, "葡萄"), (7, "西瓜"), (8, "荔枝"), (9, "香蕉"), (10, "无糖青柠"),
]
CAPACITY = [
    (0, 300), (1, 330), (2, 500), (3, 600),
    (4, 680), (5, 1000), (6, 1500), (7, 2000),
]
IN_COUNT = [(0, 24), (1, 12), (2, 8)]

#: 默认标箱换算分母（现场标准箱为 15 瓶）
DEFAULT_STANDARD_IN_COUNT = 15


def forwards(apps, schema_editor):
    VarietyCode = apps.get_model("energy", "VarietyCode")
    CapacityCode = apps.get_model("energy", "CapacityCode")
    InCountCode = apps.get_model("energy", "InCountCode")

    for sort, (code, name) in enumerate(VARIETY):
        VarietyCode.objects.get_or_create(
            code=code, defaults={"name": name, "sort": sort}
        )

    for sort, (code, ml) in enumerate(CAPACITY):
        row, _ = CapacityCode.objects.get_or_create(
            code=code,
            defaults={
                "capacity_ml": ml,
                "standard_in_count": DEFAULT_STANDARD_IN_COUNT,
                "sort": sort,
            },
        )
        # 只补空值，保留现场已经维护过的标准入数
        if row.standard_in_count in (None, 0):
            row.standard_in_count = DEFAULT_STANDARD_IN_COUNT
            row.save(update_fields=["standard_in_count"])

    for sort, (code, value) in enumerate(IN_COUNT):
        InCountCode.objects.get_or_create(
            code=code, defaults={"in_count": value, "sort": sort}
        )


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0032_v191_plc_byte_v_area"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
