"""认证相关 API：健康检查、登录、登出、当前用户与改密。

路由：
- ``GET  /api/health``         （公开）→ ``{status:"ok", version}``
- ``POST /api/auth/login``     （公开）→ 设置会话 Cookie，返回 ``{user, csrf}``
- ``POST /api/auth/logout``    （需登录 + CSRF）→ 清除 Cookie
- ``GET  /api/auth/me``        （需登录）→ ``{user, csrf, is_admin, hostname, os, version}``
- ``POST /api/auth/password``  （需登录 + CSRF）→ 校验旧密码后更新并落盘
"""

from __future__ import annotations

import os
import platform
import sys
from typing import Any, Dict

from .. import VERSION
from ..auth import COOKIE_NAME
from ..config import ConfigError, save_config
from ..errors import ApiError
from ..httpd import Ctx, Response, Router

MIN_PASSWORD_LENGTH = 8


# ---------------------------------------------------------------------------
# 主机信息（Task 4 接入 backend 后自动优先走 backend）
# ---------------------------------------------------------------------------


def _fallback_os() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform.startswith("win") or sys.platform == "cygwin":
        return "windows"
    return sys.platform


def _fallback_is_admin() -> bool:
    try:
        if os.name == "nt":
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        geteuid = getattr(os, "geteuid", None)
        return bool(geteuid is not None and geteuid() == 0)
    except Exception:  # noqa: BLE001 - 权限探测失败一律视为非管理员
        return False


def host_info(app: Any) -> Dict[str, Any]:
    """返回 ``{"is_admin", "hostname", "os"}``。

    ``app.backend`` 存在时优先使用 backend（``is_admin()``、``hostname()``/
    ``static_info()["hostname"]``、``os_name``/``static_info()["os"]``）；
    否则退回标准库实现（供 Task 4 之前的阶段与降级场景使用）。
    """
    backend = getattr(app, "backend", None)
    if backend is not None:
        static: Dict[str, Any] = {}
        static_fn = getattr(backend, "static_info", None)
        if callable(static_fn):
            try:
                raw = static_fn()
                if isinstance(raw, dict):
                    static = raw
            except Exception:  # noqa: BLE001
                static = {}

        def backend_value(name: str) -> str:
            value = getattr(backend, name, None)
            if callable(value):
                try:
                    value = value()
                except Exception:  # noqa: BLE001
                    return ""
            if value is None:
                return ""
            return str(value)

        hostname = (
            backend_value("hostname")
            or str(static.get("hostname") or "")
            or platform.node()
            or ""
        )
        os_name = (
            backend_value("os_name")
            or str(static.get("os_name") or static.get("os") or "")
            or _fallback_os()
        )
        try:
            is_admin = bool(backend.is_admin())
        except Exception:  # noqa: BLE001
            is_admin = bool(static.get("is_admin", False))
        return {"is_admin": is_admin, "hostname": hostname, "os": os_name}

    return {
        "is_admin": _fallback_is_admin(),
        "hostname": platform.node() or "",
        "os": _fallback_os(),
    }


# ---------------------------------------------------------------------------
# Cookie 辅助
# ---------------------------------------------------------------------------


def session_cookie(value: str, max_age: int) -> str:
    """构造 ``Set-Cookie`` 值：HttpOnly + SameSite=Lax + Path=/ + Max-Age。"""
    return (
        f"{COOKIE_NAME}={value}; HttpOnly; SameSite=Lax; Path=/; "
        f"Max-Age={int(max_age)}"
    )


def _session_max_age(app: Any) -> int:
    try:
        return int(float(app.auth.session_hours) * 3600)
    except (TypeError, ValueError):
        return 12 * 3600


def _audit(
    ctx: Ctx,
    action: str,
    *,
    target: str = "",
    ok: bool = True,
    detail: str = "",
    user: str = "",
) -> None:
    """尽力写入审计（审计文件失败不应让登录/登出/改密变成 500）。"""
    audit = getattr(ctx.app, "audit", None)
    if audit is None:
        return
    try:
        audit.log(
            action,
            target=target,
            ok=ok,
            detail=detail,
            user=user or (ctx.user or ""),
            ip=ctx.ip,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


# ---------------------------------------------------------------------------
# 处理函数
# ---------------------------------------------------------------------------


def health(ctx: Ctx) -> Response:
    return Response.ok({"status": "ok", "version": VERSION})


def login(ctx: Ctx) -> Response:
    app = ctx.app
    ip = ctx.ip
    # 限速检查先于认证与请求体解析。
    if not app.auth.check_rate(ip):
        raise ApiError(
            "err.rate_limited", 429, "too many failed login attempts, try again later"
        )

    data = ctx.json
    username = data.get("username")
    password = data.get("password")
    ok = (
        isinstance(username, str)
        and isinstance(password, str)
        and app.auth.authenticate(username, password)
    )
    if not ok:
        app.auth.record_failure(ip)
        audit_user = username if isinstance(username, str) else ""
        _audit(
            ctx,
            "auth.login",
            target=audit_user,
            ok=False,
            detail="invalid credentials",
            user=audit_user,
        )
        raise ApiError("err.login_failed", 401, "invalid username or password")

    app.auth.record_success(ip)
    user = app.auth.username
    session = app.auth.make_session(user)
    _audit(ctx, "auth.login", target=user, ok=True, user=user)
    resp = Response.ok({"user": user, "csrf": session["csrf"]})
    resp.headers["Set-Cookie"] = session_cookie(
        session["cookie"], _session_max_age(app)
    )
    return resp


def logout(ctx: Ctx) -> Response:
    app = ctx.app
    _audit(ctx, "auth.logout", target=ctx.user or "", ok=True)
    resp = Response.ok({})
    resp.headers["Set-Cookie"] = session_cookie("", 0)
    return resp


def me(ctx: Ctx) -> Response:
    info = host_info(ctx.app)
    return Response.ok(
        {
            "user": ctx.user,
            "csrf": ctx.csrf,
            "is_admin": info["is_admin"],
            "hostname": info["hostname"],
            "os": info["os"],
            "version": VERSION,
        }
    )


def change_password(ctx: Ctx) -> Response:
    app = ctx.app
    data = ctx.json
    current = data.get("current")
    new = data.get("new")

    if not isinstance(current, str) or not app.auth.authenticate(ctx.user, current):
        _audit(
            ctx,
            "auth.password",
            target=ctx.user or "",
            ok=False,
            detail="current password incorrect",
        )
        raise ApiError("err.password_wrong", 400, "current password is incorrect")
    if not isinstance(new, str) or len(new) < MIN_PASSWORD_LENGTH:
        raise ApiError(
            "err.invalid_arg",
            400,
            f"new password must be a string of at least {MIN_PASSWORD_LENGTH} characters",
        )

    # 与设置更新等其它配置写入共享 app.config_lock：密码哈希的内存更新、
    # 落盘与失败回滚在同一个临界区内完成，避免并发保存覆盖新哈希。
    with app.config_lock:
        old_hash = app.auth.password_hash
        app.auth.set_password(new)
        app.config["password_hash"] = app.auth.password_hash
        try:
            save_config(app.config_path, app.config)
        except ConfigError as exc:
            # 落盘失败：回滚内存中的密码，避免重启前后不一致。
            app.auth.password_hash = old_hash
            app.config["password_hash"] = old_hash
            raise ApiError("err.internal", 500, "failed to save configuration") from exc

    _audit(ctx, "auth.password", target=ctx.user or "", ok=True)
    return Response.ok({})


def register(router: Router, app: Any) -> None:
    """注册认证相关路由（``app`` 预留给后续扩展；处理函数通过 ``ctx.app`` 访问）。"""
    del app
    router.add("GET", "/api/health", health, auth=False, csrf=False)
    router.add("POST", "/api/auth/login", login, auth=False, csrf=False)
    router.add("POST", "/api/auth/logout", logout)
    router.add("GET", "/api/auth/me", me)
    router.add("POST", "/api/auth/password", change_password)


__all__ = [
    "change_password",
    "health",
    "host_info",
    "login",
    "logout",
    "me",
    "register",
    "session_cookie",
]
