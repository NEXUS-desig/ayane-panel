"""应用商店 API（/api/apps/*）。

路由（全部需登录；POST 另需 CSRF）：
- ``GET  /api/apps/catalog`` → ``{docker, native, custom, apps_root,
  docker_status, native_available, native_reason}``
- ``GET  /api/apps/installed`` → ``{apps: [...]}``（含实时状态
  ``running|stopped|unknown``）
- ``POST /api/apps/install {id, params?}`` → ``{task_id}``（异步开始）；
  审计 ``app.install``（受理 ok=true；任务失败在线程结束时追加 ok=false；
  受理失败/参数非法记 ok=false）
- ``GET  /api/apps/task?id=`` → ``{id, state, log, error}``
- ``POST /api/apps/uninstall {id, remove_data?, purge?}`` → ``{}``；审计
  ``app.uninstall``
- ``POST /api/apps/action {id, action}`` → ``{}``；action ∈
  ``start|stop|restart``；审计 ``app.action``（target=id，detail=action）
- ``GET  /api/apps/logs?id=&tail=`` → ``{id, lines}``；tail 夹取 1..2000
  默认 200（非整数回退默认）
- ``POST /api/apps/custom {name, image, ports, volumes, env}`` →
  ``{"template": <template>}``；审计 ``app.custom.create``（target=模板 id）
- ``POST /api/apps/custom/delete {id}`` → ``{}``；审计 ``app.custom.delete``

错误：参数非法 ``err.invalid_arg``（400）、不存在 ``err.not_found``（404）、
重复/冲突 ``err.exists``（409）、环境不支持 ``err.unsupported``（501）、
非管理员 ``err.needs_admin``（403）、命令失败 ``err.op_failed``（500）。
平台异常由 ``app.error_mapper = platform_error_mapper`` 统一映射；审计写入
均 best-effort（异常吞掉，不影响请求结果）。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from .. import appstore
from ..appstore import DEFAULT_LOG_TAIL, DOCKER_ACTIONS, MAX_LOG_TAIL, MIN_LOG_TAIL
from ..errors import ApiError
from ..httpd import Ctx, Response, Router
from ..platforms.base import OpsError

DETAIL_MAX = 300


def _shorten(text: Any, limit: int = DETAIL_MAX) -> str:
    value = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if len(value) > limit:
        value = value[:limit]
    return value


def _manager(ctx: Ctx) -> appstore.AppManager:
    manager = getattr(ctx.app, "apps_manager", None)
    if manager is None:
        raise ApiError("err.internal", 500, "app manager is not initialized")
    return manager


def _audit(
    ctx: Ctx, action: str, target: str = "", ok: bool = True, detail: str = ""
) -> None:
    """尽力写入审计（审计文件失败不应掩盖真实结果/错误）。"""
    audit = getattr(ctx.app, "audit", None)
    if audit is None:
        return
    try:
        audit.log(
            action,
            target=_shorten(target),
            ok=ok,
            detail=_shorten(detail),
            user=ctx.user or "",
            ip=ctx.ip,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def _make_finish_audit(
    app: Any, user: str, ip: str, fallback_id: str
) -> Callable[[str, Dict[str, Any]], None]:
    """构造安装任务结束回调：仅任务失败时追加 ``app.install ok=false`` 审计。"""

    def on_finish(task_id: str, snapshot: Dict[str, Any]) -> None:
        try:
            if not isinstance(snapshot, dict) or snapshot.get("state") != "error":
                return
            audit = getattr(app, "audit", None)
            if audit is None:
                return
            detail = _shorten(snapshot.get("error") or "install failed")
            audit.log(
                "app.install",
                target=str(task_id or fallback_id),
                ok=False,
                detail=detail,
                user=user or "",
                ip=ip or "",
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响任务
            pass

    return on_finish


def _target(raw: Any) -> str:
    """请求中的 id/名称：仅接受字符串（非字符串视为缺失，交给调用方报 400）。"""
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _parse_tail(raw: Any) -> int:
    """解析 ``tail`` 查询参数：缺失/非法回退默认 200，越界夹取 1..2000。"""
    if raw is None or raw == "":
        return DEFAULT_LOG_TAIL
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_LOG_TAIL
    return max(MIN_LOG_TAIL, min(MAX_LOG_TAIL, value))


# ---------------------------------------------------------------------------
# 路由处理
# ---------------------------------------------------------------------------


def catalog(ctx: Ctx) -> Response:
    """应用目录（内置 Docker/原生 + 自定义 + 能力状态）。"""
    return Response.ok(_manager(ctx).catalog())


def installed(ctx: Ctx) -> Response:
    """已安装应用列表（含实时状态探测）。"""
    return Response.ok(_manager(ctx).installed())


def install(ctx: Ctx) -> Response:
    """发起异步安装；受理后审计 ``app.install ok=true``，任务失败追加 ok=false。"""
    manager = _manager(ctx)
    data = ctx.json
    raw_id = data.get("id")
    tpl_id = _target(raw_id)
    if not tpl_id:
        _audit(ctx, "app.install", target=tpl_id, ok=False, detail="invalid app id")
        raise ApiError("err.invalid_arg", 400, "id is required")
    params = data.get("params")
    on_finish = _make_finish_audit(ctx.app, ctx.user or "", ctx.ip or "", tpl_id)
    try:
        result = manager.install(tpl_id, params, on_finish=on_finish)
    except Exception as exc:
        _audit(ctx, "app.install", target=tpl_id, ok=False, detail=str(exc))
        raise
    if not isinstance(result, dict):
        result = {"task_id": tpl_id}
    task_id = result.get("task_id")
    audit_target = str(task_id) if isinstance(task_id, str) and task_id else tpl_id
    _audit(ctx, "app.install", target=audit_target, ok=True, detail="accepted")
    return Response.ok(result)


def get_task(ctx: Ctx) -> Response:
    """查询安装任务状态 ``{id, state, log, error}``。"""
    manager = _manager(ctx)
    tpl_id = _target(ctx.query.get("id"))
    if not tpl_id:
        raise ApiError("err.invalid_arg", 400, "id is required")
    return Response.ok(manager.task(tpl_id))


def uninstall(ctx: Ctx) -> Response:
    """卸载应用；审计 ``app.uninstall``。"""
    manager = _manager(ctx)
    data = ctx.json
    raw_id = data.get("id")
    tpl_id = _target(raw_id)
    if not tpl_id:
        _audit(ctx, "app.uninstall", target=tpl_id, ok=False, detail="invalid app id")
        raise ApiError("err.invalid_arg", 400, "id is required")
    remove_data = data.get("remove_data", False)
    if not isinstance(remove_data, bool):
        _audit(ctx, "app.uninstall", target=tpl_id, ok=False, detail="remove_data must be a boolean")
        raise ApiError("err.invalid_arg", 400, "remove_data must be a boolean")
    purge = data.get("purge", False)
    if not isinstance(purge, bool):
        _audit(ctx, "app.uninstall", target=tpl_id, ok=False, detail="purge must be a boolean")
        raise ApiError("err.invalid_arg", 400, "purge must be a boolean")
    try:
        manager.uninstall(tpl_id, remove_data=remove_data, purge=purge)
    except Exception as exc:
        _audit(ctx, "app.uninstall", target=tpl_id, ok=False, detail=str(exc))
        raise
    _audit(
        ctx,
        "app.uninstall",
        target=tpl_id,
        ok=True,
        detail=f"remove_data={str(remove_data).lower()} purge={str(purge).lower()}",
    )
    return Response.ok({})


def app_action(ctx: Ctx) -> Response:
    """启动 / 停止 / 重启应用；审计 ``app.action``（detail=action）。"""
    manager = _manager(ctx)
    data = ctx.json
    raw_id = data.get("id")
    tpl_id = _target(raw_id)
    raw_action = data.get("action")
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    if not tpl_id:
        _audit(
            ctx,
            "app.action",
            target=tpl_id,
            ok=False,
            detail=action or "invalid app id",
        )
        raise ApiError("err.invalid_arg", 400, "id is required")
    if action not in DOCKER_ACTIONS:
        _audit(
            ctx,
            "app.action",
            target=tpl_id,
            ok=False,
            detail="invalid action",
        )
        raise ApiError(
            "err.invalid_arg",
            400,
            f"action must be one of: {', '.join(DOCKER_ACTIONS)}",
        )
    try:
        manager.action(tpl_id, action)
    except Exception as exc:
        _audit(ctx, "app.action", target=tpl_id, ok=False, detail=action)
        raise
    _audit(ctx, "app.action", target=tpl_id, ok=True, detail=action)
    return Response.ok({})


def logs(ctx: Ctx) -> Response:
    """读取应用日志尾部 ``{id, lines}``；``tail`` 夹取 1..2000 默认 200。"""
    manager = _manager(ctx)
    tpl_id = _target(ctx.query.get("id"))
    if not tpl_id:
        raise ApiError("err.invalid_arg", 400, "id is required")
    tail = _parse_tail(ctx.query.get("tail"))
    result = manager.logs(tpl_id, tail)
    if not isinstance(result, dict):
        result = {"id": tpl_id, "lines": []}
    lines = result.get("lines")
    if not isinstance(lines, list):
        lines = []
    return Response.ok(
        {
            "id": result.get("id") if isinstance(result.get("id"), str) else tpl_id,
            "lines": [line if isinstance(line, str) else str(line) for line in lines],
        }
    )


def create_custom(ctx: Ctx) -> Response:
    """创建自定义 Docker 模板；审计 ``app.custom.create``（target=模板 id）。"""
    manager = _manager(ctx)
    data = ctx.json
    raw_name = data.get("name")
    target = raw_name.strip() if isinstance(raw_name, str) else _target(raw_name)
    try:
        template = manager.create_custom(data)
    except Exception as exc:
        _audit(ctx, "app.custom.create", target=target, ok=False, detail=str(exc))
        raise
    if not isinstance(template, dict):
        _audit(ctx, "app.custom.create", target=target, ok=False, detail="invalid template result")
        raise OpsError("failed to create custom template")
    tpl_id = template.get("id")
    audit_target = tpl_id if isinstance(tpl_id, str) and tpl_id else target
    _audit(ctx, "app.custom.create", target=audit_target, ok=True)
    return Response.ok({"template": template})


def delete_custom(ctx: Ctx) -> Response:
    """删除自定义模板；审计 ``app.custom.delete``。"""
    manager = _manager(ctx)
    data = ctx.json
    raw_id = data.get("id")
    tpl_id = _target(raw_id)
    if not tpl_id:
        _audit(ctx, "app.custom.delete", target=tpl_id, ok=False, detail="invalid template id")
        raise ApiError("err.invalid_arg", 400, "id is required")
    try:
        manager.delete_custom(tpl_id)
    except Exception as exc:
        _audit(ctx, "app.custom.delete", target=tpl_id, ok=False, detail=str(exc))
        raise
    _audit(ctx, "app.custom.delete", target=tpl_id, ok=True)
    return Response.ok({})


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------


def register(router: Router, app: Any) -> None:
    """挂载 AppManager（已存在则复用）并注册 /api/apps/* 路由。"""
    manager = getattr(app, "apps_manager", None)
    if manager is None:
        manager = appstore.AppManager(
            app.data_dir, getattr(app, "backend", None), getattr(app, "config", None)
        )
        app.apps_manager = manager
    router.add("GET", "/api/apps/catalog", catalog)
    router.add("GET", "/api/apps/installed", installed)
    router.add("POST", "/api/apps/install", install)
    router.add("GET", "/api/apps/task", get_task)
    router.add("POST", "/api/apps/uninstall", uninstall)
    router.add("POST", "/api/apps/action", app_action)
    router.add("GET", "/api/apps/logs", logs)
    router.add("POST", "/api/apps/custom", create_custom)
    router.add("POST", "/api/apps/custom/delete", delete_custom)


__all__ = [
    "DETAIL_MAX",
    "app_action",
    "catalog",
    "create_custom",
    "delete_custom",
    "get_task",
    "install",
    "installed",
    "logs",
    "register",
    "uninstall",
]
