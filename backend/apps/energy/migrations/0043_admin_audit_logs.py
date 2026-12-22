from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0042_v1131_code_map_multi_lines"),
    ]

    operations = [
        migrations.CreateModel(
            name="AdminLoginLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("username", models.CharField(blank=True, max_length=64, verbose_name="用户名")),
                ("result", models.CharField(choices=[("success", "成功"), ("failed", "失败")], max_length=10, verbose_name="结果")),
                ("message", models.CharField(blank=True, max_length=200, verbose_name="说明")),
                ("ip", models.GenericIPAddressField(blank=True, null=True, verbose_name="来源 IP")),
                ("ua", models.CharField(blank=True, max_length=255, verbose_name="User-Agent")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="时间")),
            ],
            options={
                "verbose_name": "后台登录日志",
                "verbose_name_plural": "后台登录日志",
                "db_table": "admin_login_log",
                "ordering": ["-id"],
            },
        ),
        migrations.CreateModel(
            name="AdminOperationLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("username", models.CharField(blank=True, max_length=64, verbose_name="操作人")),
                ("method", models.CharField(max_length=10, verbose_name="HTTP 方法")),
                ("path", models.CharField(max_length=200, verbose_name="请求路径")),
                ("module", models.CharField(blank=True, max_length=32, verbose_name="所属模块")),
                ("action", models.CharField(blank=True, max_length=20, verbose_name="操作类型")),
                ("target", models.CharField(blank=True, max_length=200, verbose_name="操作对象")),
                ("detail", models.TextField(blank=True, verbose_name="请求体摘要")),
                ("status_code", models.PositiveSmallIntegerField(default=0, verbose_name="响应码")),
                ("result", models.CharField(choices=[("success", "成功"), ("failed", "失败")], max_length=10, verbose_name="结果")),
                ("ip", models.GenericIPAddressField(blank=True, null=True, verbose_name="来源 IP")),
                ("ua", models.CharField(blank=True, max_length=255, verbose_name="User-Agent")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="时间")),
            ],
            options={
                "verbose_name": "后台操作审计日志",
                "verbose_name_plural": "后台操作审计日志",
                "db_table": "admin_operation_log",
                "ordering": ["-id"],
            },
        ),
    ]
