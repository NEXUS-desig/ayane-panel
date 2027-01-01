"""设置 API：读取/更新默认语言、主题与刷新间隔。

路由（均需登录；POST 另需 CSRF）：
- ``GET  /api/settings`` → ``{default_lang, default_theme, refresh_seconds,
  host, port, username, allow_basic_auth}``
- ``POST /api/settings`` → 仅允许修改 ``default_lang`` (zh|en|ja)、
  ``default_theme`` (light|dark|auto)、``refresh_seconds`` (1–30)，写回
  config.json 并审计 ``settings.update``；其余字段一律忽略。
- ``GET  /api/audit?limit=200`` → 最近审计记录（新 → 旧，最多 ``limit`` 条）。
  ``limit`` 默认为 200，非法值回退默认，越界夹取到 1..1000；只读不审计。
"""

from __future__ import annotations

from typing import Any, Dict

from ..config import ConfigError, save_config
from ..errors import ApiError
from ..httpd import Ctx, Response, Router

SUPPORTED_LANGS = ("zh", "en", "ja")
SUPPORTED_THEMES = ("light", "dark", "auto")
MIN_REFRESH_SECONDS = 1
MAX_REFRESH_SECONDS = 30
DEFAULT_AUDIT_LIMIT = 200
MIN_AUDIT_LIMIT = 1
MAX_AUDIT_LIMIT = 1000


def settings_dict(config: Dict[str, Any]) -> Dict[str, Any]:
    """从配置字典提取对前端可见的设置字段。"""
    return {
        "default_lang": config.get("default_lang", "zh"),
        "default_theme": config.get("default_theme", "auto"),
        "refresh_seconds": config.get("refresh_seconds", 2),
        "host": config.get("host", "0.0.0.0"),
        "port": config.get("port", 8098),
        "username": config.get("username", "admin"),
        "allow_basic_auth": bool(config.get("allow_basic_auth", False)),
    }


def get_settings(ctx: Ctx) -> Response:
    return Response.ok(settings_dict(ctx.app.config))


def _audit(
    ctx: Ctx, action: str, target: str = "", ok: bool = True, detail: str = ""
) -> None:
    """尽力写入审计（审计文件失败不应让设置保存变成 500）。"""
    audit = getattr(ctx.app, "audit", None)
    if audit is None:
        return
    try:
        audit.log(
            action,
            target=target,
            ok=ok,
            detail=detail,
            user=ctx.user or "",
            ip=ctx.ip,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def update_settings(ctx: Ctx) -> Response:
    app = ctx.app
    data = ctx.json
    changes: Dict[str, Any] = {}

    if "default_lang" in data:
        value = data["default_lang"]
        if not isinstance(value, str) or value not in SUPPORTED_LANGS:
            raise ApiError(
                "err.invalid_arg", 400, "default_lang must be one of: zh, en, ja"
            )
        changes["default_lang"] = value

    if "default_theme" in data:
        value = data["default_theme"]
        if not isinstance(value, str) or value not in SUPPORTED_THEMES:
            raise ApiError(
                "err.invalid_arg",
                400,
                "default_theme must be one of: light, dark, auto",
            )
        changes["default_theme"] = value

    if "refresh_seconds" in data:
        value = data["refresh_seconds"]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not (MIN_REFRESH_SECONDS <= value <= MAX_REFRESH_SECONDS)
        ):
            raise ApiError(
                "err.invalid_arg",
                400,
                f"refresh_seconds must be an integer between "
                f"{MIN_REFRESH_SECONDS} and {MAX_REFRESH_SECONDS}",
            )
        changes["refresh_seconds"] = value

    if changes:
        # 与改密等其它配置写入共享 app.config_lock，保证读-改-写串行化：
        # 快照、落盘、内存更新在同一临界区内完成，避免并发覆盖。
        with app.config_lock:
            new_config = dict(app.config)
            new_config.update(changes)
            try:
                save_config(app.config_path, new_config)
            except ConfigError as exc:
                raise ApiError(
                    "err.internal", 500, "failed to save configuration"
                ) from exc
            app.config.update(changes)
            # Task 4 接入采样器后同步刷新间隔（Task 3 中 sampler 为 None）。
            sampler = getattr(app, "sampler", None)
            if sampler is not None and "refresh_seconds" in changes:
                try:
                    sampler.set_interval(changes["refresh_seconds"])
                except Exception:  # noqa: BLE001 - 采样器失败不应让设置保存失败
                    pass

    detail = ",".join(f"{key}={changes[key]}" for key in sorted(changes))
    _audit(
        ctx,
        "settings.update",
        target=",".join(sorted(changes)),
        ok=True,
        detail=detail,
    )
    return Response.ok(settings_dict(app.config))


def _audit_limit(raw: Any) -> int:
    """解析 ``limit`` 查询参数：缺失/非法回退默认，越界夹取到 1..1000。"""
    if raw is None or raw == "":
        return DEFAULT_AUDIT_LIMIT
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_AUDIT_LIMIT
    return max(MIN_AUDIT_LIMIT, min(MAX_AUDIT_LIMIT, value))


def get_audit(ctx: Ctx) -> Response:
    """最近审计记录（新 → 旧）；只读，不产生审计条目。"""
    limit = _audit_limit(ctx.query.get("limit"))
    entries = ctx.app.audit.tail(limit)
    return Response.ok(entries if isinstance(entries, list) else [])


def register(router: Router, app: Any) -> None:
    del app
    router.add("GET", "/api/settings", get_settings)
    router.add("POST", "/api/settings", update_settings)
    router.add("GET", "/api/audit", get_audit)


__all__ = [
    "DEFAULT_AUDIT_LIMIT",
    "MAX_AUDIT_LIMIT",
    "MAX_REFRESH_SECONDS",
    "MIN_AUDIT_LIMIT",
    "MIN_REFRESH_SECONDS",
    "SUPPORTED_LANGS",
    "SUPPORTED_THEMES",
    "get_audit",
    "get_settings",
    "register",
    "settings_dict",
    "update_settings",
]
