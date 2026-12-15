"""后台认证与权限（v1.10.0）。

三条硬口径：

1. **后端才是权限的执行者。** 前端菜单按角色隐藏只是「少展示」，真正的防线
   在 `AdminAuthMiddleware`：`/api/admin/*` 全组必须带有效令牌，viewer 角色
   的写操作（POST/PUT/PATCH/DELETE）一律 403 —— 绕过前端直接调接口也进不来。
2. **令牌只存哈希。** `admin_token` 表只有 SHA-256，明文只在登录响应里出现
   一次；表被拖走也换不回有效令牌。
3. **`/api/energy/*` 保持无鉴权。** 大屏是车间固定屏，没有交互登录；
   这组是只读接口且部署在内网 —— 放开是有意的，别「顺手统一」把大屏弄挂。

角色与菜单的对应关系见 admin 前端 `router/menu.ts`（前端只管「少展示」）。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta
from posixpath import normpath

from django.conf import settings as dj_settings
from django.http import HttpRequest, JsonResponse
from django.db import transaction
from django.utils import timezone

from eep import conf

from .models import AdminRoleMenu, AdminToken, AdminUser

#: 鉴权覆盖的路径前缀：后台正式组 + v1.2.1 之前的兼容旧前缀
PROTECTED_PREFIXES = ("/api/admin/", "/api/energy/admin/")
#: 需要管理员（非 viewer）角色的方法
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")

#: 登录令牌有效期（小时）
TOKEN_TTL_HOURS = int(conf.get("auth.token_ttl_hours", 168))


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_token(user: AdminUser, now: datetime | None = None) -> tuple[str, datetime]:
    """签发一个新令牌：明文只返回一次，库里落 SHA-256；顺手清本人过期令牌。"""
    now = now or timezone.now()
    raw = secrets.token_hex(32)
    expires_at = now + timedelta(hours=TOKEN_TTL_HOURS)
    AdminToken.objects.filter(user=user, expires_at__lt=now).delete()
    AdminToken.objects.create(user=user, token_hash=_hash_token(raw), expires_at=expires_at)
    return raw, expires_at


def resolve_token(raw: str | None) -> AdminUser | None:
    """令牌 → 启用中的账号；无效 / 过期 / 停用都返回 None（不区分原因，防探测）。"""
    if not raw:
        return None
    row = (
        AdminToken.objects.select_related("user")
        .filter(token_hash=_hash_token(raw), expires_at__gt=timezone.now())
        .first()
    )
    if row is None or row.user.status != AdminUser.STATUS_ENABLED:
        return None
    return row.user


def token_from_request(request: HttpRequest) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[len("Bearer ") :].strip()
    return request.headers.get("X-Auth-Token") or None


class AdminAuthMiddleware:
    """`/api/admin/*` 统一鉴权 + 角色写保护。

    · 无效 / 缺失令牌 → 401 `{"detail": ...}`（前端 request() 会把 detail
      原样抛给界面，并清掉本地过期 token 回登录页）；
    · viewer 的写操作 → 403 —— 「避免修改采集相关功能」的真正防线在这里，
      前端隐藏菜单只是展示层。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        # 测试进程整体停用（EEP_AUTH_ENABLED=False，见 settings.py）；
        # 按请求读取 settings，测试里可用 override_settings 单独启用
        if not getattr(dj_settings, "EEP_AUTH_ENABLED", True):
            return self.get_response(request)
        # ⚠ 先归一化再做前缀判断：`/api/admin/../healthz` 这类穿越写法
        #   否则会绕过 startsWith 检查（测试用例锁死这条）
        path = normpath(request.path)
        if any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES):
            user = resolve_token(token_from_request(request))
            if user is None:
                return JsonResponse(
                    {"detail": "未登录或登录已过期，请重新登录"}, status=401
                )
            request.admin_user = user
            if (
                request.method in WRITE_METHODS
                and not user.writable
            ):
                return JsonResponse(
                    {"detail": "当前账号为只读角色，无权执行修改操作"}, status=403
                )
        return self.get_response(request)


# ══════════════════════════════════════════════════════════════
#  登录 / 登出 / 当前账号（挂 /api/auth/*，不走中间件）
# ══════════════════════════════════════════════════════════════


def _user_payload(user: AdminUser) -> dict:
    return {
        "username": user.username,
        "nickname": user.nickname or user.username,
        "role": user.role,
        "roleName": user.get_role_display(),
        "avatarText": (user.nickname or user.username)[:1].upper(),
    }


def login(request: HttpRequest) -> JsonResponse:
    """POST {username, password} → {token, user}。响应形状与前端 `LoginResult` 对齐。"""
    if request.method != "POST":
        return JsonResponse({"detail": "仅支持 POST"}, status=405)
    import json as _json

    from django.contrib.auth.hashers import check_password

    try:
        payload = _json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"detail": "请求体不是合法 JSON"}, status=400)
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        return JsonResponse({"detail": "请输入用户名与密码"}, status=400)

    user = AdminUser.objects.filter(username__iexact=username).first()
    if user is None or user.status != AdminUser.STATUS_ENABLED or not check_password(password, user.password_hash):
        # 统一一句话：不区分「无此账号 / 密码错 / 已停用」，不给探测留口子
        return JsonResponse({"detail": "用户名或密码错误，或账号已停用"}, status=401)

    raw, _expires = issue_token(user)
    user.last_login_at = timezone.now()
    user.save(update_fields=["last_login_at", "updated_at"])
    payload = _user_payload(user)
    payload["menus"] = menus_for_role(user.role)
    return JsonResponse({"token": raw, "user": payload})


def logout(request: HttpRequest) -> JsonResponse:
    """POST：吊销当前令牌。没有令牌也返回成功（幂等，前端清理后直接跳登录页）。"""
    if request.method != "POST":
        return JsonResponse({"detail": "仅支持 POST"}, status=405)
    raw = token_from_request(request)
    if raw:
        AdminToken.objects.filter(token_hash=_hash_token(raw)).delete()
    return JsonResponse({"ok": True})


def me(request: HttpRequest) -> JsonResponse:
    """GET：当前令牌对应的账号信息（前端刷新后可用它恢复会话状态）。"""
    user = resolve_token(token_from_request(request))
    if user is None:
        return JsonResponse({"detail": "未登录或登录已过期，请重新登录"}, status=401)
    payload = _user_payload(user)
    payload["menus"] = menus_for_role(user.role)
    return JsonResponse({"user": payload})


# ══════════════════════════════════════════════════════════════
#  角色菜单权限（v1.11.0）—— 角色管理页「权限分配」的后端
# ══════════════════════════════════════════════════════════════

#: 各角色的内置默认可见路径（角色管理页保存前 / 库里没配置时的兜底）。
#: 路径与 admin 前端 router/menu.ts 的 menuTree 一一对应。
ROLE_MENU_DEFAULTS: dict[str, list[str]] = {
    AdminUser.ROLE_SUPER_ADMIN: ["*"],
    AdminUser.ROLE_ENERGY_ADMIN: [
        "/dashboard",
        "/production", "/production/line", "/production/product", "/production/code-map",
        "/energy", "/energy/usage", "/energy/electric", "/energy/water", "/energy/steam", "/energy/report",
        "/energy-config", "/energy-config/standard-unit", "/energy-config/price",
        "/energy-config/meter-binding", "/energy-config/production-binding",
        "/alarm", "/alarm/realtime", "/alarm/history", "/alarm/rule",
        "/device", "/device/meter", "/device/gateway", "/device/plc",
        "/device/readings", "/device/plc-readings", "/device/quality",
        "/video",
        "/log", "/log/collect", "/log/operation", "/log/login",
        "/system", "/system/param", "/system/feishu", "/system/dict",
    ],
    AdminUser.ROLE_VIEWER: [
        "/dashboard",
        "/energy", "/energy/usage", "/energy/electric", "/energy/water", "/energy/steam", "/energy/report",
        "/alarm", "/alarm/realtime", "/alarm/history",
        "/device", "/device/readings", "/device/plc-readings", "/device/quality",
        "/video",
        "/log", "/log/collect",
    ],
}


def menus_for_role(role: str) -> list[str]:
    """角色的可见路径；库里没配置时回内置默认，super_admin 恒为 ['*']。"""
    if role == AdminUser.ROLE_SUPER_ADMIN:
        return ["*"]
    rows = list(
        AdminRoleMenu.objects.filter(role=role).order_by("menu_path").values_list("menu_path", flat=True)
    )
    return rows if rows else list(ROLE_MENU_DEFAULTS.get(role, []))


def _require_super_admin(request: HttpRequest) -> JsonResponse | None:
    """账号 / 角色权限管理只允许超级管理员操作（能源管理员也不行）。"""
    user = getattr(request, "admin_user", None)
    if user is None or user.role != AdminUser.ROLE_SUPER_ADMIN:
        return JsonResponse({"detail": "账号与权限管理仅超级管理员可操作"}, status=403)
    return None


def admin_role_menus(request: HttpRequest) -> JsonResponse:
    """GET：全部角色当前的可见路径（角色管理页渲染用）。仅超级管理员。"""
    forbidden = _require_super_admin(request)
    if forbidden is not None:
        return forbidden
    return JsonResponse(
        {role: menus_for_role(role) for role, _label in AdminUser.ROLE_CHOICES}
    )


def admin_role_menus_save(request: HttpRequest, role: str) -> JsonResponse:
    """PUT {paths: [...]}：整体替换某角色的可见路径。仅超级管理员。"""
    if request.method != "PUT":
        return JsonResponse({"detail": "仅支持 PUT"}, status=405)
    forbidden = _require_super_admin(request)
    if forbidden is not None:
        return forbidden
    if role not in dict(AdminUser.ROLE_CHOICES):
        return JsonResponse({"detail": f"未知角色：{role}"}, status=400)
    if role == AdminUser.ROLE_SUPER_ADMIN:
        return JsonResponse({"detail": "超级管理员不限制菜单，无需配置"}, status=400)
    import json as _json

    try:
        payload = _json.loads(request.body.decode("utf-8") or "{}")
    except ValueError:
        return JsonResponse({"detail": "请求体不是合法 JSON"}, status=400)
    paths = payload.get("paths")
    if not isinstance(paths, list) or any(not isinstance(x, str) or not x for x in paths):
        return JsonResponse({"detail": "paths 必须是非空字符串数组"}, status=400)
    cleaned = sorted({x.strip()[:64] for x in paths if x.strip()})
    with transaction.atomic():
        AdminRoleMenu.objects.filter(role=role).delete()
        AdminRoleMenu.objects.bulk_create(
            [AdminRoleMenu(role=role, menu_path=x) for x in cleaned]
        )
    return JsonResponse({"role": role, "paths": cleaned})


def admin_accounts(request: HttpRequest) -> JsonResponse:
    """GET：后台账号列表（不含密码哈希）。仅超级管理员。"""
    forbidden = _require_super_admin(request)
    if forbidden is not None:
        return forbidden
    rows = [
        {
            "id": u.id,
            "username": u.username,
            "nickname": u.nickname,
            "role": u.role,
            "roleName": u.get_role_display(),
            "status": u.status,
            "lastLoginAt": u.last_login_at.strftime("%Y-%m-%d %H:%M:%S") if u.last_login_at else "",
        }
        for u in AdminUser.objects.order_by("username")
    ]
    return JsonResponse(rows, safe=False)


def admin_account_create(request: HttpRequest) -> JsonResponse:
    """POST {username, password, nickname?, role}：创建账号。仅超级管理员。"""
    if request.method != "POST":
        return JsonResponse({"detail": "仅支持 POST"}, status=405)
    forbidden = _require_super_admin(request)
    if forbidden is not None:
        return forbidden
    import json as _json

    from django.contrib.auth.hashers import make_password

    try:
        payload = _json.loads(request.body.decode("utf-8") or "{}")
    except ValueError:
        return JsonResponse({"detail": "请求体不是合法 JSON"}, status=400)
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    role = str(payload.get("role") or AdminUser.ROLE_VIEWER)
    if not username or len(password) < 6:
        return JsonResponse({"detail": "用户名必填，密码长度至少 6 位"}, status=400)
    if role not in dict(AdminUser.ROLE_CHOICES):
        return JsonResponse({"detail": f"未知角色：{role}"}, status=400)
    if AdminUser.objects.filter(username__iexact=username).exists():
        return JsonResponse({"detail": f"账号已存在：{username}"}, status=409)
    user = AdminUser.objects.create(
        username=username,
        nickname=str(payload.get("nickname") or "")[:64],
        password_hash=make_password(password),
        role=role,
    )
    return JsonResponse({"id": user.id, "username": user.username, "role": user.role}, status=201)


def admin_account_update(request: HttpRequest, pk: int) -> JsonResponse:
    """PATCH {nickname?, role?, status?, password?}：编辑账号（用户名不可改）。

    ⚠ 不能把自己降级 / 停用 —— 否则最后一个超级管理员会把自己锁在门外。
    """
    if request.method != "PATCH":
        return JsonResponse({"detail": "仅支持 PATCH"}, status=405)
    forbidden = _require_super_admin(request)
    if forbidden is not None:
        return forbidden
    import json as _json

    from django.contrib.auth.hashers import make_password

    user = AdminUser.objects.filter(pk=pk).first()
    if user is None:
        return JsonResponse({"detail": f"账号不存在：id={pk}"}, status=404)
    try:
        payload = _json.loads(request.body.decode("utf-8") or "{}")
    except ValueError:
        return JsonResponse({"detail": "请求体不是合法 JSON"}, status=400)

    me = getattr(request, "admin_user", None)
    if me is not None and me.id == user.id:
        if payload.get("role") not in (None, user.role) or payload.get("status") not in (
            None,
            AdminUser.STATUS_ENABLED,
        ):
            return JsonResponse({"detail": "不能修改自己的角色或停用自己"}, status=400)

    if "nickname" in payload:
        user.nickname = str(payload.get("nickname") or "")[:64]
    if "role" in payload:
        role = str(payload.get("role") or "")
        if role not in dict(AdminUser.ROLE_CHOICES):
            return JsonResponse({"detail": f"未知角色：{role}"}, status=400)
        user.role = role
    if "status" in payload:
        status = str(payload.get("status") or "")
        if status not in (AdminUser.STATUS_ENABLED, AdminUser.STATUS_DISABLED):
            return JsonResponse({"detail": f"未知状态：{status}"}, status=400)
        user.status = status
        if status == AdminUser.STATUS_DISABLED:
            # 停用即踢下线：清掉全部令牌
            user.tokens.all().delete()
    if payload.get("password"):
        password = str(payload["password"])
        if len(password) < 6:
            return JsonResponse({"detail": "密码长度至少 6 位"}, status=400)
        user.password_hash = make_password(password)
        user.tokens.all().delete()  # 改密后旧令牌全部失效
    user.save()
    return JsonResponse({"id": user.id, "role": user.role, "status": user.status})
