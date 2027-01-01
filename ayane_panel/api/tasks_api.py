"""计划任务、启动项、用户与组 API。

路由（均需登录；POST 另需 CSRF）：
- ``GET  /api/tasks`` → task 列表（结构见 ``platforms/base.py``，另含
  ``can_action`` 与 ``source``；``id`` 形如 ``cron:<name>`` / ``cron:line:<n>``
  / ``timer:<unit>`` / ``win:<TaskName>``）。
- ``POST /api/tasks {name, type, time?, date?, weekdays?, command}`` → 创建后的
  task dict；校验规则见 ``platforms.parsers.validate_task_data``，失败 →
  400 ``err.invalid_arg``；审计 ``task.create``（target=name，
  detail=``type=<type>``）。Linux 上 ``type=logon`` 由后端拒绝为 400。
- ``POST /api/tasks/action {id, action}`` → ``{}``；action ∈
  ``enable|disable|run|delete``；审计 ``task.<action>``（target=id；非法动作
  记为 ``task.action``）。
- ``GET  /api/startup`` → startup 列表（``{id, name, command, source, enabled,
  can_toggle}``）。
- ``POST /api/startup/toggle {id, enable}`` → ``{}``；``enable`` 必须为 JSON
  布尔值（Windows 上 ``enable=false`` 表示删除 Run 注册表值，``enable=true``
  由后端返回 400）；审计 ``startup.toggle``（target=id）。
- ``GET  /api/users`` → ``{users, groups}``（user/group 结构见
  ``platforms/base.py``）。
- ``POST /api/users {username, password, admin?, description?}`` → 新用户 dict；
  用户名（Windows 规则；Linux 另要求 ``^[a-z_][a-z0-9_-]{0,31}$``）、密码
  （≥ 8 字符）、admin（布尔）、description（≤ 256）校验失败 → 400；
  审计 ``user.create``（target=username；detail 仅 ``admin=true|false``，**不含
  密码**）。
- ``POST /api/users/action {username, action, value?}`` → ``{}``；action ∈
  ``lock|unlock|set_password|add_group|remove_group|delete``；前五者调用
  ``Backend.user_action``，``delete`` 调用 ``Backend.delete_user``；审计
  ``user.<action>``（``delete`` → ``user.delete``；target=username；密码绝不
  写入 detail）；非法动作记为 ``user.action``。

平台异常（``InvalidArg``/``NeedsAdmin``/``NotFound``/``Unsupported``/
``OpsError``）原样抛出，由 ``platform_error_mapper`` 转为统一错误信封
（400/403/404/501/500）。失败写入在重新抛出前尽力记审计 ``ok=false``（审计
文件失败不影响主流程）；错误消息进入审计前会把密码替换为 ``***``。
"""

from __future__ import annotations

from typing import Any

from ..errors import ApiError
from ..httpd import Ctx, Response, Router
from ..platforms import parsers
from ..platforms.base import InvalidArg
from ..platforms.parsers import (
    TASK_ACTIONS,
    USER_ACTIONS,
    validate_description,
    validate_password,
    validate_task_data,
)

AUDIT_DETAIL_MAX = 300
#: API 层接受的全部用户动作（``delete`` 走 ``Backend.delete_user``，
#: 其余走 ``Backend.user_action``；平台后端 ``user_action`` 仅接受前五个）。
USER_API_ACTIONS = USER_ACTIONS + ("delete",)


def _backend(ctx: Ctx) -> Any:
    backend = getattr(ctx.app, "backend", None)
    if backend is None:
        raise ApiError("err.internal", 500, "backend is not initialized")
    return backend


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
            target=target,
            ok=ok,
            detail=detail,
            user=ctx.user or "",
            ip=ctx.ip,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响主流程
        pass


def _detail(exc: Any, secret: str = "") -> str:
    """把异常转为可写入审计的短说明；``secret`` 及其 PowerShell 转义形式替换为 ``***``。

    PowerShell 单引号字面量会把 ``'`` 写成 ``''``，错误消息可能回显转义后的
    密码，因此两种形式都要脱敏。
    """
    text = str(exc or "").strip()
    if secret:
        for variant in dict.fromkeys((secret, secret.replace("'", "''"))):
            if variant:
                text = text.replace(variant, "***")
    if len(text) > AUDIT_DETAIL_MAX:
        text = text[:AUDIT_DETAIL_MAX]
    return text


def _validate_username_for(backend: Any, value: Any) -> str:
    """按平台规则校验用户名（Linux 用更严格的 POSIX 规则，其它用 Windows 规则）。"""
    if getattr(backend, "os_name", "") == "linux":
        return parsers.validate_linux_username(value)
    return parsers.validate_username(value)


def _validate_group_for(backend: Any, value: Any) -> str:
    """按平台规则校验组名（Linux POSIX 规则 / Windows 组名规则）。"""
    if getattr(backend, "os_name", "") == "linux":
        return parsers.validate_linux_group(value)
    return parsers.validate_group_name(value)


def list_tasks(ctx: Ctx) -> Response:
    """计划任务列表。"""
    backend = _backend(ctx)
    raw = backend.list_tasks()
    items = [task for task in raw if isinstance(task, dict)] if isinstance(raw, list) else []
    return Response.ok(items)


def create_task(ctx: Ctx) -> Response:
    """创建计划任务（校验 → 后端创建 → 审计 ``task.create``）。"""
    backend = _backend(ctx)
    body = ctx.json
    raw_name = body.get("name") if isinstance(body, dict) else None
    target = raw_name.strip() if isinstance(raw_name, str) else ""
    try:
        data = validate_task_data(body)
    except Exception as exc:
        _audit(ctx, "task.create", target=target, ok=False, detail=_detail(exc))
        raise
    try:
        created = backend.create_task(data)
    except Exception as exc:
        _audit(ctx, "task.create", target=data["name"], ok=False, detail=_detail(exc))
        raise
    _audit(
        ctx,
        "task.create",
        target=data["name"],
        ok=True,
        detail=f"type={data['type']}",
    )
    return Response.ok(created if isinstance(created, dict) else {})


def task_action(ctx: Ctx) -> Response:
    """计划任务操作（enable/disable/run/delete），审计 ``task.<action>``。"""
    backend = _backend(ctx)
    data = ctx.json
    raw_id = data.get("id")
    raw_action = data.get("action")
    task_id = raw_id.strip() if isinstance(raw_id, str) else ""
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    target = task_id or ("" if raw_id is None else str(raw_id))
    action_valid = action in TASK_ACTIONS
    audit_action = f"task.{action}" if action_valid else "task.action"
    if not task_id:
        _audit(ctx, audit_action, target=target, ok=False, detail="invalid task id")
        raise ApiError("err.invalid_arg", 400, "task id is required")
    if not action_valid:
        _audit(
            ctx, audit_action, target=target, ok=False, detail="invalid task action"
        )
        raise ApiError(
            "err.invalid_arg",
            400,
            "action must be one of: enable, disable, run, delete",
        )
    try:
        backend.task_action(task_id, action)
    except Exception as exc:
        _audit(ctx, f"task.{action}", target=target, ok=False, detail=_detail(exc))
        raise
    _audit(ctx, f"task.{action}", target=target, ok=True)
    return Response.ok({})


def list_startup(ctx: Ctx) -> Response:
    """启动项列表。"""
    backend = _backend(ctx)
    raw = backend.list_startup()
    items = (
        [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    )
    return Response.ok(items)


def startup_toggle(ctx: Ctx) -> Response:
    """启用/停用（或移除）启动项，审计 ``startup.toggle``。"""
    backend = _backend(ctx)
    data = ctx.json
    raw_id = data.get("id")
    enable = data.get("enable")
    item_id = raw_id.strip() if isinstance(raw_id, str) else ""
    target = item_id or ("" if raw_id is None else str(raw_id))
    if not item_id:
        _audit(
            ctx,
            "startup.toggle",
            target=target,
            ok=False,
            detail="invalid startup item id",
        )
        raise ApiError("err.invalid_arg", 400, "startup item id is required")
    if not isinstance(enable, bool):
        _audit(
            ctx,
            "startup.toggle",
            target=target,
            ok=False,
            detail="enable must be a boolean",
        )
        raise ApiError("err.invalid_arg", 400, "enable must be a boolean")
    try:
        backend.startup_toggle(item_id, enable)
    except Exception as exc:
        _audit(ctx, "startup.toggle", target=target, ok=False, detail=_detail(exc))
        raise
    _audit(
        ctx,
        "startup.toggle",
        target=target,
        ok=True,
        detail="enable" if enable else "disable",
    )
    return Response.ok({})


def list_users(ctx: Ctx) -> Response:
    """本地用户与组 ``{users, groups}``。"""
    backend = _backend(ctx)
    raw_users = backend.list_users()
    raw_groups = backend.list_groups()
    users = (
        [user for user in raw_users if isinstance(user, dict)]
        if isinstance(raw_users, list)
        else []
    )
    groups = (
        [group for group in raw_groups if isinstance(group, dict)]
        if isinstance(raw_groups, list)
        else []
    )
    return Response.ok({"users": users, "groups": groups})


def create_user(ctx: Ctx) -> Response:
    """新建本地用户（校验 → 后端创建 → 审计 ``user.create``，不含密码）。"""
    backend = _backend(ctx)
    body = ctx.json
    raw_username = body.get("username")
    target = raw_username.strip() if isinstance(raw_username, str) else ""
    try:
        username = _validate_username_for(backend, raw_username)
        password = validate_password(body.get("password"))
        admin = body.get("admin", False)
        if not isinstance(admin, bool):
            raise InvalidArg("admin must be a boolean")
        description = validate_description(body.get("description", ""))
    except Exception as exc:
        _audit(ctx, "user.create", target=target, ok=False, detail=_detail(exc))
        raise
    try:
        created = backend.create_user(
            username, password, admin=admin, description=description
        )
    except Exception as exc:
        _audit(
            ctx,
            "user.create",
            target=username,
            ok=False,
            detail=_detail(exc, secret=password),
        )
        raise
    _audit(
        ctx,
        "user.create",
        target=username,
        ok=True,
        detail="admin=true" if admin else "admin=false",
    )
    return Response.ok(created if isinstance(created, dict) else {})


def user_action(ctx: Ctx) -> Response:
    """用户操作（lock/unlock/set_password/add_group/remove_group），密码不入审计。"""
    backend = _backend(ctx)
    data = ctx.json
    raw_username = data.get("username")
    raw_action = data.get("action")
    username = raw_username.strip() if isinstance(raw_username, str) else ""
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    target = username or ("" if raw_username is None else str(raw_username))
    action_valid = action in USER_API_ACTIONS
    audit_action = f"user.{action}" if action_valid else "user.action"
    secret = ""
    try:
        username = _validate_username_for(backend, raw_username)
        if not action_valid:
            raise InvalidArg(
                "action must be one of: lock, unlock, set_password, add_group, remove_group, delete"
            )
        value: Any = None
        if action == "set_password":
            value = validate_password(data.get("value"))
            secret = value
        elif action in ("add_group", "remove_group"):
            value = _validate_group_for(backend, data.get("value"))
    except Exception as exc:
        _audit(ctx, audit_action, target=target, ok=False, detail=_detail(exc, secret))
        raise
    if action == "delete":
        # 删除走 Backend.delete_user（root/uid 0/当前账号保护与权限检查由后端负责）
        try:
            backend.delete_user(username)
        except Exception as exc:
            _audit(
                ctx, "user.delete", target=username, ok=False, detail=_detail(exc, secret)
            )
            raise
        _audit(ctx, "user.delete", target=username, ok=True)
        return Response.ok({})
    try:
        backend.user_action(username, action, value)
    except Exception as exc:
        _audit(
            ctx,
            f"user.{action}",
            target=username,
            ok=False,
            detail=_detail(exc, secret),
        )
        raise
    detail = f"group={value}" if action in ("add_group", "remove_group") else ""
    _audit(ctx, f"user.{action}", target=username, ok=True, detail=detail)
    return Response.ok({})


def register(router: Router, app: Any) -> None:
    del app
    router.add("GET", "/api/tasks", list_tasks)
    router.add("POST", "/api/tasks", create_task)
    router.add("POST", "/api/tasks/action", task_action)
    router.add("GET", "/api/startup", list_startup)
    router.add("POST", "/api/startup/toggle", startup_toggle)
    router.add("GET", "/api/users", list_users)
    router.add("POST", "/api/users", create_user)
    router.add("POST", "/api/users/action", user_action)


__all__ = [
    "AUDIT_DETAIL_MAX",
    "TASK_ACTIONS",
    "USER_ACTIONS",
    "USER_API_ACTIONS",
    "create_task",
    "create_user",
    "list_startup",
    "list_tasks",
    "list_users",
    "register",
    "startup_toggle",
    "task_action",
    "user_action",
    "validate_description",
    "validate_password",
    "validate_task_data",
]
