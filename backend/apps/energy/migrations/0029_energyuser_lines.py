from django.db import migrations, models


def copy_line_to_lines(apps, schema_editor):
    EnergyUser = apps.get_model("energy", "EnergyUser")
    for user in EnergyUser.objects.exclude(line_id=None):
        user.lines.add(user.line_id)


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0028_v190_feishu"),
    ]

    operations = [
        migrations.AddField(
            model_name="energyuser",
            name="lines",
            field=models.ManyToManyField(
                blank=True,
                related_name="energy_user_bindings",
                to="energy.productionline",
                verbose_name="绑定产线（多条）",
            ),
        ),
        migrations.RunPython(copy_line_to_lines, migrations.RunPython.noop),
    ]
