"""v1.14.0：种子「单耗超标通知阈值」系统参数（alert.standard_over_percent）。

车间 / 类型 / 设备的小时电单耗超过其标准单耗的 x% 时推送飞书群
（与无产量超阈值通知同一渠道与去重）。NULL = 关闭；现场在
「系统参数」页填入正数（如 10 = 超 10% 提醒）后启用。
"""

from django.db import migrations


def seed_param(apps, schema_editor):
    SystemParam = apps.get_model("energy", "SystemParam")
    SystemParam.objects.get_or_create(
        key="alert.standard_over_percent",
        defaults={
            "name": "单耗超标通知阈值",
            "unit": "%",
            "group": "飞书通知",
            "value": None,
            "remark": "各车间 / 类型 / 设备的小时电单耗超过其标准单耗的 x% 时推送飞书群；"
            "留空或 0 = 关闭。标准单耗取「标准单耗配置」中该口径的值（本口径行 → "
            "所属类型行 → 辅机分项 → 车间整体）。",
        },
    )


def unseed_param(apps, schema_editor):
    SystemParam = apps.get_model("energy", "SystemParam")
    SystemParam.objects.filter(key="alert.standard_over_percent").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("energy", "0047_v1140_standard_scope_constraint"),
    ]

    operations = [
        migrations.RunPython(seed_param, unseed_param),
    ]
