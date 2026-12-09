from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0027_costwaterdaily"),
    ]

    operations = [
        migrations.CreateModel(
            name="FeishuConfig",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(blank=True, default="", max_length=128, verbose_name="应用 ID")),
                ("app_secret", models.CharField(blank=True, default="", max_length=256, verbose_name="应用密钥")),
                ("chat_id", models.CharField(blank=True, default="", max_length=128, verbose_name="群聊 ID")),
                ("enabled", models.BooleanField(default=False, verbose_name="开启异常通知")),
                ("electric_threshold", models.DecimalField(decimal_places=3, default=0, max_digits=14, verbose_name="产线无产量用电阈值(kWh)")),
                ("water_threshold", models.DecimalField(decimal_places=3, default=0, max_digits=14, verbose_name="无产量用水阈值(t)")),
                ("steam_threshold", models.DecimalField(decimal_places=3, default=0, max_digits=14, verbose_name="无产量用汽阈值(t)")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                ("updated_by", models.CharField(blank=True, default="", max_length=32, verbose_name="更新人")),
            ],
            options={
                "verbose_name": "飞书通知配置",
                "verbose_name_plural": "飞书通知配置",
                "db_table": "feishu_config",
            },
        ),
        migrations.CreateModel(
            name="EnergyUser",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("username", models.CharField(max_length=64, unique=True, verbose_name="用户名")),
                ("nickname", models.CharField(blank=True, default="", max_length=64, verbose_name="姓名")),
                ("feishu_open_id", models.CharField(blank=True, default="", max_length=128, verbose_name="飞书 open_id")),
                ("role_name", models.CharField(blank=True, default="产线操作员", max_length=64, verbose_name="角色")),
                ("phone", models.CharField(blank=True, default="", max_length=32, verbose_name="手机号")),
                ("email", models.CharField(blank=True, default="", max_length=128, verbose_name="邮箱")),
                ("status", models.CharField(choices=[("enabled", "启用"), ("disabled", "停用")], default="enabled", max_length=16, verbose_name="状态")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="创建时间")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新时间")),
                ("line", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="energy_users", to="energy.productionline", verbose_name="绑定产线")),
            ],
            options={
                "verbose_name": "通知联系人",
                "verbose_name_plural": "通知联系人",
                "db_table": "energy_user",
                "ordering": ["line_id", "username"],
            },
        ),
        migrations.CreateModel(
            name="FeishuAlertLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("energy", models.CharField(choices=[("electric", "电"), ("water", "水"), ("steam", "汽")], max_length=16, verbose_name="能源")),
                ("scope_key", models.CharField(blank=True, default="", max_length=32, verbose_name="范围键")),
                ("stat_date", models.DateField(verbose_name="日期")),
                ("stat_hour", models.PositiveSmallIntegerField(verbose_name="小时")),
                ("usage_value", models.DecimalField(blank=True, decimal_places=3, max_digits=18, null=True, verbose_name="用量")),
                ("output_value", models.DecimalField(blank=True, decimal_places=3, max_digits=18, null=True, verbose_name="产量")),
                ("threshold", models.DecimalField(blank=True, decimal_places=3, max_digits=18, null=True, verbose_name="阈值")),
                ("message_id", models.CharField(blank=True, default="", max_length=128, verbose_name="飞书消息 ID")),
                ("note", models.CharField(blank=True, default="", max_length=200, verbose_name="说明")),
                ("sent_at", models.DateTimeField(auto_now_add=True, verbose_name="发送时间")),
                ("line", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="feishu_alert_logs", to="energy.productionline", verbose_name="产线")),
            ],
            options={
                "verbose_name": "飞书通知记录",
                "verbose_name_plural": "飞书通知记录",
                "db_table": "feishu_alert_log",
                "ordering": ["-sent_at"],
            },
        ),
        migrations.AddConstraint(
            model_name="feishualertlog",
            constraint=models.UniqueConstraint(fields=("energy", "scope_key", "stat_date", "stat_hour"), name="uk_feishu_alert_scope_hour"),
        ),
    ]
