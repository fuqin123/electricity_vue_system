from django.db import migrations, models


def copy_line_to_lines(apps, schema_editor):
    """v1.13.0 单线别 → 多线别的数据搬运：line FK 的既有绑定复制进 lines M2M。"""
    for model_name in ("varietycode", "capacitycode", "incountcode"):
        Model = apps.get_model("energy", model_name)
        for row in Model.objects.filter(line__isnull=False).iterator():
            row.lines.add(row.line_id)


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0041_v1130_code_map_lines"),
    ]

    operations = [
        # 先加多对多字段 → 搬运既有绑定 → 再移除单值外键（顺序不能换，否则丢数据）
        migrations.AddField(
            model_name="varietycode",
            name="lines",
            field=models.ManyToManyField(blank=True, related_name="+", to="energy.productionline", verbose_name="绑定线别（空 = 全线通用）"),
        ),
        migrations.AddField(
            model_name="capacitycode",
            name="lines",
            field=models.ManyToManyField(blank=True, related_name="+", to="energy.productionline", verbose_name="绑定线别（空 = 全线通用）"),
        ),
        migrations.AddField(
            model_name="incountcode",
            name="lines",
            field=models.ManyToManyField(blank=True, related_name="+", to="energy.productionline", verbose_name="绑定线别（空 = 全线通用）"),
        ),
        migrations.RunPython(copy_line_to_lines, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="varietycode",
            name="code",
            field=models.PositiveSmallIntegerField(db_index=True, verbose_name="编码"),
        ),
        migrations.AlterField(
            model_name="capacitycode",
            name="code",
            field=models.PositiveSmallIntegerField(db_index=True, verbose_name="编码"),
        ),
        migrations.AlterField(
            model_name="incountcode",
            name="code",
            field=models.PositiveSmallIntegerField(db_index=True, verbose_name="编码"),
        ),
        # ⚠ 先删约束再删字段：删约束时 MySQL 后端要按历史 state 解析约束里的字段
        migrations.RemoveConstraint(
            model_name="varietycode",
            name="uniq_variety_line_code",
        ),
        migrations.RemoveConstraint(
            model_name="capacitycode",
            name="uniq_capacity_line_code",
        ),
        migrations.RemoveConstraint(
            model_name="incountcode",
            name="uniq_incount_line_code",
        ),
        migrations.RemoveField(
            model_name="varietycode",
            name="line",
        ),
        migrations.RemoveField(
            model_name="capacitycode",
            name="line",
        ),
        migrations.RemoveField(
            model_name="incountcode",
            name="line",
        ),
    ]
