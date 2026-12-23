"""v1.14.0：标准单耗的 `category` 泛化为任意口径键（scope key）。

现场要求（2026-12-23）：标准单耗不只是固定的「车间整体 + 辅机分项」三行，
还要能对**计量绑定树**的任意车间 / 类型 / 设备（如调配用电、某个设备组）
添加标准 —— category 键扩展为 `bw:<id>` / `bt:<id>` / `bd:<id>`。

预设键（workshop / ice_water / air / aux_all）语义不变，既有行不动；
choices 约束移除（键格式由 API 层校验），唯一键 (energy_type, category) 已支持。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0045_v1140_workshop_standard_category"),
    ]

    operations = [
        migrations.AlterField(
            model_name="workshopstandard",
            name="category",
            field=models.CharField(
                default="workshop",
                help_text="workshop 车间整体；ice_water / air / aux_all 辅机分项；"
                "bw:<id> / bt:<id> / bd:<id> = 计量绑定树的车间 / 类型 / 设备",
                max_length=20,
                verbose_name="统计口径",
            ),
        ),
    ]
