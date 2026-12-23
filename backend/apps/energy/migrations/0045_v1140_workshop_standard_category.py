"""v1.14.0：车间标准单耗表增加 `category` 统计口径。

现场口径（2026-12-23）：冰水 / 高低压 / 辅机整体（冰水+高低压）也要配标准单耗
（kWh/标箱，与车间口径同单位），能源日报按「用量 ÷ 全厂产量」对比实际与标准；
瓶胚产量未接入，只计用电量、不算单耗，因此**不建**瓶胚的 category 行。

改动：
  · 新增 `category`（默认 workshop —— 已有的电/水/汽三行天然归车间口径）；
  · `energy_type` 由 OneToOne 放宽为 ForeignKey，唯一性改为 (energy_type, category)。
"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0044_workshop_standard"),
    ]

    operations = [
        migrations.AddField(
            model_name="workshopstandard",
            name="category",
            field=models.CharField(
                choices=[
                    ("workshop", "车间整体"),
                    ("ice_water", "辅机-冰水"),
                    ("air", "辅机-高低压"),
                    ("aux_all", "辅机整体(冰水+高低压)"),
                ],
                default="workshop",
                help_text="workshop 车间整体；ice_water / air / aux_all 为辅机分项（现场只用 ELECTRIC）",
                max_length=20,
                verbose_name="统计口径",
            ),
        ),
        migrations.AlterField(
            model_name="workshopstandard",
            name="energy_type",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="workshop_standards",
                to="energy.energytype",
                verbose_name="能源类型",
            ),
        ),
        migrations.AlterField(
            model_name="workshopstandard",
            name="value",
            field=models.DecimalField(
                blank=True,
                decimal_places=4,
                help_text="电 kWh/标箱，水 / 汽 kg/标箱；NULL / 0 = 未标定",
                max_digits=14,
                null=True,
                verbose_name="标准单耗",
            ),
        ),
        migrations.AlterUniqueTogether(
            name="workshopstandard",
            unique_together={("energy_type", "category")},
        ),
        migrations.AlterField(
            model_name="standardunitconsumption",
            name="value",
            field=models.DecimalField(
                blank=True,
                decimal_places=4,
                help_text="电 kWh/标箱，水 / 汽 kg/标箱；NULL=未标定，0 在界面显示为 -",
                max_digits=14,
                null=True,
                verbose_name="标准单耗",
            ),
        ),
    ]
