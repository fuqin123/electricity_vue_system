"""v1.14.0：统一 (energy_type, category) 唯一性的表达形式。

0045 手写时用了 `AlterUniqueTogether`，而模型 Meta 声明的是命名
`UniqueConstraint` —— autodetector 视为状态不一致（makemigrations 会一直
生成同样的 diff）。本迁移把 unique_together 换成命名约束，语义不变
（都是 (energy_type, category) 唯一），已在 0045 的库上同样适用。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0046_v1140_standard_scope_key"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="workshopstandard",
            options={
                "ordering": ["energy_type__sort", "category"],
                "verbose_name": "车间/辅机标准单耗",
                "verbose_name_plural": "车间/辅机标准单耗",
            },
        ),
        migrations.AlterUniqueTogether(
            name="workshopstandard",
            unique_together=set(),
        ),
        migrations.AddConstraint(
            model_name="workshopstandard",
            constraint=models.UniqueConstraint(
                fields=("energy_type", "category"),
                name="uniq_workshop_standard_energy_category",
            ),
        ),
    ]
