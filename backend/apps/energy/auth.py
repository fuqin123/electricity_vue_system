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
from django.utils import timezone

from eep import conf

from .models import AdminUser, AdminToken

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
    return JsonResponse({"token": raw, "user": _user_payload(user)})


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
    return JsonResponse({"user": _user_payload(user)})
