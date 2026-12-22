from django.db import migrations, models
import django.db.models.deletion


def seed_workshop_standards(apps, schema_editor):
    """现场给定（2026-12-22）：电 0.56 / 水 9.86 / 汽 0.22；幂等，已有行不覆盖。"""
    EnergyType = apps.get_model("energy", "EnergyType")
    WorkshopStandard = apps.get_model("energy", "WorkshopStandard")
    defaults = {"ELECTRIC": "0.56", "WATER": "9.86", "STEAM": "0.22"}
    for code, value in defaults.items():
        et = EnergyType.objects.filter(type_code=code).first()
        if et is None:
            continue
        WorkshopStandard.objects.get_or_create(
            energy_type=et, defaults={"value": value, "updated_by": "seed"}
        )


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0043_admin_audit_logs"),
    ]

    operations = [
        migrations.CreateModel(
            name="WorkshopStandard",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("value", models.DecimalField(blank=True, decimal_places=4, help_text="电 kWh/标箱，水 / 汽 kg/标箱；NULL / 0 = 未标定", max_digits=14, null=True, verbose_name="车间标准单耗")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                ("updated_by", models.CharField(blank=True, default="", max_length=32, verbose_name="更新人")),
                ("energy_type", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="workshop_standard", to="energy.energytype", verbose_name="能源类型")),
            ],
            options={
                "verbose_name": "车间标准单耗",
                "verbose_name_plural": "车间标准单耗",
                "db_table": "energy_workshop_standard",
                "ordering": ["energy_type__sort"],
            },
        ),
        migrations.RunPython(seed_workshop_standards, migrations.RunPython.noop),
    ]
