"""本地跑测试用的一次性 MySQL 覆盖（docker: eep-test-mysql @3307）。

用法：DJANGO_SETTINGS_MODULE=eep.settings_test_mysql .venv/bin/python manage.py test
只换数据库连接，其余全部继承 eep.settings。迁移 0006 有 MySQL 专有 SQL
（information_schema），因此测试必须跑在 MySQL 上，不能用 SQLite。
"""
from .settings import *  # noqa: F401,F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": "eep_energy",
        "USER": "root",
        "PASSWORD": "eep-test",
        "HOST": "127.0.0.1",
        "PORT": "3307",
        "OPTIONS": {"charset": "utf8mb4"},
    }
}
