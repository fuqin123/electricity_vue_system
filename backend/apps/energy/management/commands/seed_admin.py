"""后台登录账号初始化（v1.10.0）。

用法：
    python manage.py seed_admin                          # 无任何账号时建默认 admin/admin123
    python manage.py seed_admin --username ops --password S3cret --role viewer
    python manage.py seed_admin --username admin --reset-password NewS3cret
    python manage.py seed_admin --list                   # 只列出账号

容器入口（entrypoint.backend.sh）每次启动都会调用无参形式：幂等 ——
已有账号时什么都不做，绝不覆盖已改过的密码。

⚠ 默认密码 admin123 只为首次开箱；部署后**必须**用 --reset-password 改掉，
  或直接在首次登录后由管理员告知各账号密码（本系统暂无改密界面，走本命令）。
"""

from __future__ import annotations

import os

from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError

from ...models import AdminUser

DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "admin123"


class Command(BaseCommand):
    help = "初始化后台登录账号（幂等；默认 admin/admin123，仅库里没有任何账号时创建）"

    def add_arguments(self, parser):
        parser.add_argument("--username", help="账号名（默认 admin）")
        parser.add_argument("--password", help="密码；缺省读环境变量 EEP_ADMIN_PASSWORD")
        parser.add_argument(
            "--role",
            default=AdminUser.ROLE_SUPER_ADMIN,
            choices=[c for c, _ in AdminUser.ROLE_CHOICES],
            help="角色：super_admin / energy_admin 可写，viewer 只读",
        )
        parser.add_argument("--nickname", default="", help="姓名")
        parser.add_argument(
            "--reset-password",
            dest="reset_password",
            help="重置指定账号的密码（账号必须已存在）",
        )
        parser.add_argument("--disable", action="store_true", help="停用指定账号")
        parser.add_argument("--list", action="store_true", help="只列出账号，不做任何改动")

    def handle(self, *args, **opts):
        # 角色可见菜单兜底（v1.11.0）：某角色一行都没有时才补内置默认，
        # 角色管理页保存过的配置绝不覆盖
        from ...auth import ROLE_MENU_DEFAULTS
        from ...models import AdminRoleMenu

        for role, defaults in ROLE_MENU_DEFAULTS.items():
            if role == AdminUser.ROLE_SUPER_ADMIN:
                continue  # 超管不限制，无需配置
            if not AdminRoleMenu.objects.filter(role=role).exists():
                AdminRoleMenu.objects.bulk_create(
                    [AdminRoleMenu(role=role, menu_path=x) for x in defaults]
                )
                self.stdout.write(f"已补角色默认菜单：{role}（{len(defaults)} 条）")

        if opts["list"]:
            for u in AdminUser.objects.order_by("username"):
                self.stdout.write(
                    f"{u.username}｜{u.get_role_display()}｜{u.get_status_display()}｜"
                    f"最近登录 {u.last_login_at or '-'}"
                )
            return

        username = str(opts["username"] or DEFAULT_USERNAME).strip()

        if opts["disable"]:
            updated = AdminUser.objects.filter(username__iexact=username).update(
                status=AdminUser.STATUS_DISABLED
            )
            self.stdout.write(
                self.style.SUCCESS(f"已停用 {username}") if updated
                else self.style.ERROR(f"账号不存在：{username}")
            )
            return

        if opts["reset_password"]:
            user = AdminUser.objects.filter(username__iexact=username).first()
            if user is None:
                raise CommandError(f"账号不存在：{username}")
            password = opts["reset_password"] or os.environ.get("EEP_ADMIN_PASSWORD") or ""
            if len(password) < 6:
                raise CommandError("密码长度至少 6 位（可用 --reset-password 或环境变量 EEP_ADMIN_PASSWORD 传入）")
            user.password_hash = make_password(password)
            user.save(update_fields=["password_hash", "updated_at"])
            self.stdout.write(self.style.SUCCESS(f"已重置 {username} 的密码"))
            return

        # 常规创建：显式指定 username，或库内没有任何账号时的默认开箱账号
        explicit = bool(opts["username"])
        if not explicit and AdminUser.objects.exists():
            self.stdout.write("已存在后台账号，跳过默认账号创建（--list 查看；重置密码用 --reset-password）")
            return
        if AdminUser.objects.filter(username__iexact=username).exists():
            self.stdout.write(f"账号已存在：{username}（不覆盖密码；重置用 --reset-password）")
            return

        password = opts["password"] or os.environ.get("EEP_ADMIN_PASSWORD") or DEFAULT_PASSWORD
        if len(password) < 6:
            raise CommandError("密码长度至少 6 位")
        AdminUser.objects.create(
            username=username,
            nickname=opts["nickname"] or ("超级管理员" if username == DEFAULT_USERNAME else username),
            password_hash=make_password(password),
            role=opts["role"],
        )
        self.stdout.write(self.style.SUCCESS(f"已创建账号 {username}（角色 {opts['role']}）"))
        if password == DEFAULT_PASSWORD:
            self.stdout.write(self.style.WARNING("⚠ 使用的是默认密码 admin123，请尽快 --reset-password 修改"))
