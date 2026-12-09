from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0029_energyuser_lines"),
    ]

    operations = [
        migrations.DeleteModel(
            name="StandardCaseRule",
        ),
        migrations.CreateModel(
            name="VarietyCode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.PositiveSmallIntegerField(unique=True, verbose_name="编码")),
                ("name", models.CharField(max_length=64, verbose_name="品相名称")),
                ("sort", models.PositiveSmallIntegerField(default=0, verbose_name="排序")),
                ("enabled", models.BooleanField(default=True, verbose_name="启用")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
            ],
            options={
                "verbose_name": "品相编码",
                "verbose_name_plural": "品相编码",
                "db_table": "product_variety_code",
                "ordering": ["sort", "code"],
            },
        ),
        migrations.CreateModel(
            name="CapacityCode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.PositiveSmallIntegerField(unique=True, verbose_name="编码")),
                ("capacity_ml", models.PositiveIntegerField(verbose_name="容量 ml")),
                ("standard_in_count", models.PositiveSmallIntegerField(blank=True, help_text="标箱换算分母；为空时该容量暂不计算标箱，由前端维护", null=True, verbose_name="标准入数")),
                ("sort", models.PositiveSmallIntegerField(default=0, verbose_name="排序")),
                ("enabled", models.BooleanField(default=True, verbose_name="启用")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
            ],
            options={
                "verbose_name": "容量编码",
                "verbose_name_plural": "容量编码",
                "db_table": "product_capacity_code",
                "ordering": ["sort", "code"],
            },
        ),
        migrations.CreateModel(
            name="InCountCode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.PositiveSmallIntegerField(unique=True, verbose_name="编码")),
                ("in_count", models.PositiveSmallIntegerField(verbose_name="入数（瓶/箱）")),
                ("sort", models.PositiveSmallIntegerField(default=0, verbose_name="排序")),
                ("enabled", models.BooleanField(default=True, verbose_name="启用")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
            ],
            options={
                "verbose_name": "入数编码",
                "verbose_name_plural": "入数编码",
                "db_table": "product_in_count_code",
                "ordering": ["sort", "code"],
            },
        ),
        migrations.RemoveField(
            model_name="productioncounterhourly",
            name="bottles",
        ),
        migrations.AddField(
            model_name="productioncounterhourly",
            name="variety_code",
            field=models.PositiveSmallIntegerField(blank=True, null=True, verbose_name="品相编码"),
        ),
        migrations.AddField(
            model_name="productioncounterhourly",
            name="variety_name",
            field=models.CharField(blank=True, default="", max_length=64, verbose_name="品相"),
        ),
        migrations.AddField(
            model_name="productioncounterhourly",
            name="capacity_code",
            field=models.PositiveSmallIntegerField(blank=True, null=True, verbose_name="容量编码"),
        ),
        migrations.AddField(
            model_name="productioncounterhourly",
            name="in_count_code",
            field=models.PositiveSmallIntegerField(blank=True, null=True, verbose_name="入数编码"),
        ),
        migrations.AddField(
            model_name="productioncasehourly",
            name="variety_name",
            field=models.CharField(blank=True, default="", max_length=64, verbose_name="品相"),
        ),
        migrations.AlterField(
            model_name="plcpoint",
            name="role",
            field=models.CharField(
                choices=[
                    ("case", "02 电眼 · 箱数"),
                    ("variety", "品相采集"),
                    ("capacity", "容量采集"),
                    ("in_count", "入数采集"),
                ],
                default="case",
                help_text="02 箱数 / 品相 / 容量 / 入数；箱数为累计计数，其余为当前选择的编码（瞬时）",
                max_length=12,
                verbose_name="点位用途",
            ),
        ),
    ]
