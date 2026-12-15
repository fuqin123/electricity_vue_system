"""URL 总表。

三组业务前缀（v1.2.1 起拆分，见 apps/energy/urls.py 的说明）：
  · /api/energy/* —— 大屏只读（无鉴权，有意保留，见 apps/energy/auth.py）；
  · /api/admin/*  —— 后台配置（v1.10.0 起必须携带登录令牌，viewer 只读）；
  · /api/auth/*   —— 登录 / 登出 / 当前账号（login 不需要令牌）。
"""

from django.http import JsonResponse
from django.urls import include, path

from apps.energy import auth
from apps.energy.urls import admin_urlpatterns, energy_urlpatterns


def healthz(_request):
    """健康探测：部署脚本与巡检脚本都打这个口。"""
    return JsonResponse({"ok": True, "service": "eep-backend", "version": "1.10.0"})


urlpatterns = [
    path("healthz", healthz),
    path("api/energy/", include((energy_urlpatterns, "energy"))),
    path("api/admin/", include((admin_urlpatterns, "energy_admin"))),
    path("api/auth/login", auth.login, name="auth-login"),
    path("api/auth/logout", auth.logout, name="auth-logout"),
    path("api/auth/me", auth.me, name="auth-me"),
]
