"""面板维护 API：软件更新（检查 / 一键更新 / 状态）与自检修复。

路由（均需登录；POST 另需 CSRF）：
- ``GET  /api/panel/update/check``  → ``{current, latest, update_available, ...}``
- ``POST /api/panel/update``        → ``{task_id: "panel"}``（后台下载/覆盖代码后自动重启）
- ``GET  /api/panel/update/status`` → ``{state, log, error, target_version, ...}``
- ``GET  /api/panel/selfcheck``     → ``{ok, version, checked_at, items: [...]}``
- ``POST /api/panel/repair``        → ``{fixed, items, ok, version}``；审计 ``panel.repair``
"""

from __future__ import annotations

from typing import Any

from ..httpd import Ctx, Response, Router
from ..selfcheck import repair, run_selfcheck
from ..updater import Updater, check_for_update


def _audit(
    ctx: Ctx, action: str, target: str = "", ok: bool = True, detail: str = ""
) -> None:
    """尽力写审计（审计失败不影响主流程）。"""
    audit = getattr(ctx.app, "audit", None)
    if audit is None:
        return
    try:
        audit.log(
            action,
            target=target,
            ok=ok,
            detail=str(detail)[:300],
            user=ctx.user or "",
            ip=ctx.ip,
        )
    except Exception:  # noqa: BLE001
        pass


def get_update_check(ctx: Ctx) -> Response:
    return Response.ok(check_for_update())


def post_update(ctx: Ctx) -> Response:
    updater = ctx.app.updater
    try:
        result = updater.start_update()
    except Exception as exc:
        _audit(ctx, "panel.update", target="panel", ok=False, detail=str(exc)[:200])
        raise
    _audit(ctx, "panel.update", target="panel", ok=True, detail="started")
    return Response.ok(result)


def get_update_status(ctx: Ctx) -> Response:
    return Response.ok(ctx.app.updater.status())


def get_selfcheck(ctx: Ctx) -> Response:
    return Response.ok(run_selfcheck(ctx.app))


def post_repair(ctx: Ctx) -> Response:
    res = repair(ctx.app)
    fixed = res.get("fixed") or []
    detail = "; ".join("%s:%s" % (f.get("id"), f.get("action")) for f in fixed)[:300] or "nothing to fix"
    _audit(ctx, "panel.repair", target="panel", ok=bool(res.get("ok")), detail=detail)
    return Response.ok(res)


def register(router: Router, app: Any) -> None:
    if getattr(app, "updater", None) is None:
        app.updater = Updater(app)
    router.add("GET", "/api/panel/update/check", get_update_check)
    router.add("POST", "/api/panel/update", post_update)
    router.add("GET", "/api/panel/update/status", get_update_status)
    router.add("GET", "/api/panel/selfcheck", get_selfcheck)
    router.add("POST", "/api/panel/repair", post_repair)
