"""容器、网络与防火墙 API（Task 9）。

路由（均需登录；POST 另需 CSRF）：
- ``GET  /api/docker/status`` → ``{installed: bool, version: str, running: bool}``
- ``GET  /api/docker/containers`` → container 列表
  （``{id, name, image, state, status, ports, created}``）
- ``GET  /api/docker/images`` → image 列表（``{id, repository, tag, size, created}``）
- ``POST /api/docker/action {id, action}`` → ``{}``；action 白名单
  ``start|stop|restart|rm``；``id`` 必须匹配 ``^[A-Za-z0-9][A-Za-z0-9_.\\-]{0,127}$``；
  审计 ``docker.<action>``（``target=id``；非法动作记为 ``docker.action``；
  失败也记录 ``ok=false``）。
- ``GET  /api/docker/logs?id=&tail=`` → ``{id, lines: [str]}``；``tail`` 夹取
  1–2000（默认 200）；``id`` 非法 → 400。
- ``GET  /api/network`` → ``{interfaces, gateways, dns, ports, connections}``
  （interfaces ``{name, mac, addresses:[{family, address, prefix}], up}``；
  gateways ``{address, device, metric}``；ports ``{proto, address, port, pid,
  process}``；connections ``{proto, local, remote, state, pid, process}``）。
- ``GET  /api/firewall`` → firewall status（结构见 ``platforms/base.py``；
  Windows 额外带 ``profiles``/``total``/``truncated``）。
- ``POST /api/firewall/action`` 请求体（按 ``action`` 区分操作）：
  - ``{"action":"toggle","enabled":bool}``：``enabled`` 必须为 JSON 布尔；
    审计 ``firewall.toggle``（``target="true"|"false"``）；
  - 新增规则（**规范写法**，Task 10 前端请只使用此形式）：
    ``{"action":"add","rule":{"name","direction","action","protocol","port"}}``。
    兼容别名（历史原因，因 ``action`` 同时被「操作类型」与「规则动作」使用）：
    1) 嵌套 ``rule`` 对象（规范）：``{"action":"add","rule":{...}}``；
    2) 扁平 + ``rule_action``：``{"action":"add","name","direction",
       "rule_action":"allow|block|deny","protocol","port"}``（别名 ``policy``/``verdict``）；
    3) 扁平字面量（JSON 重复键取最后值）：``{"action":"allow|block|deny|drop",
       "name":...,"direction":...,"protocol":...,"port":...}`` —— 仅在带
       ``name`` 时按新增处理；``{"action":"allow"}`` 等缺少规则字段的请求视为
       未知操作（400）。
    规则校验：``name`` 非空 ≤128 无控制字符；``direction`` in/inbound/out/outbound
    → ``in|out``；动作 allow/block/deny/drop → ``allow|block``；``protocol``
    tcp/udp/any；``port`` 1..65535（Linux 额外接受 ``a:b`` 范围且必须配合
    tcp/udp；Windows 后端会以 InvalidArg 拒绝范围）。审计 ``firewall.add``
    （``target=name``）；
  - ``{"action":"delete","id":str}``：id 为 ``GET /api/firewall`` 返回的规则
    ``id``（原样传递，不去空白）；经共享校验器
    ``parsers.validate_firewall_rule_id``（非空、≤256、无控制字符、无
    PowerShell 通配符 ``* ? [ ]``）；具体格式由后端校验（ufw 权威数字编号 /
    Windows 规则 Name（可为含空格/反斜杠/冒号/非 ASCII 的真实名称）/ nft
    规则 id）；审计 ``firewall.delete``（``target=id``）。
  以上写操作成功返回更新后的 firewall status dict（刷新失败时返回 ``{}``）；
  非法请求 → 400 ``err.invalid_arg``。
- 平台异常（``InvalidArg``/``NeedsAdmin``/``NotFound``/``Unsupported``/
  ``OpsError``）原样抛出，由 ``platform_error_mapper`` 转为统一错误信封。
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

from ..errors import ApiError
from ..httpd import Ctx, Response, Router
from ..platforms import docker_cli
from ..platforms.base import InvalidArg as PlatformInvalidArg
from ..platforms.parsers import (
    FIREWALL_RULE_ID_MAX,
    normalize_firewall_rule,
    validate_firewall_rule_id,
)

DOCKER_ACTIONS = docker_cli.DOCKER_ACTIONS
DEFAULT_LOG_TAIL = docker_cli.DEFAULT_LOG_TAIL
MIN_LOG_TAIL = 1
MAX_LOG_TAIL = docker_cli.MAX_LOG_TAIL
FIREWALL_ACTIONS = ("toggle", "add", "delete")
_MAX_RULE_ID_LEN = FIREWALL_RULE_ID_MAX
_RULE_ACTION_TOKENS = ("allow", "block", "deny", "drop")


def _backend(ctx: Ctx) -> Any:
    backend = getattr(ctx.app, "backend", None)
    if backend is None:
        raise ApiError("err.internal", 500, "backend is not initialized")
    # 把配置中的 docker_bin 同步到后端（空串表示默认 "docker"）。
    if hasattr(backend, "docker_bin"):
        config = getattr(ctx.app, "config", None)
        if isinstance(config, dict):
            backend.docker_bin = str(config.get("docker_bin") or "").strip()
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
    except Exception:  # noqa: BLE001 - 审计失败不影响请求处理
        pass


def _parse_limit(raw: Any, default: int, minimum: int, maximum: int) -> int:
    """解析并夹取查询参数；缺失/非法时返回默认值。"""
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _target_str(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _firewall_after(ctx: Ctx, backend: Any) -> Response:
    """写操作成功后返回更新后的防火墙状态（刷新失败时返回 ``{}``）。"""
    try:
        status = backend.firewall_status()
    except Exception:  # noqa: BLE001 - 写操作已成功，状态刷新失败不覆盖结果
        return Response.ok({})
    return Response.ok(status if isinstance(status, dict) else {})


# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------


def docker_status(ctx: Ctx) -> Response:
    """Docker 状态 ``{installed, version, running}``（永不报错）。"""
    backend = _backend(ctx)
    status = backend.docker_status()
    return Response.ok(status if isinstance(status, dict) else {})


def docker_containers(ctx: Ctx) -> Response:
    """容器列表（未安装由后端抛 Unsupported → 501）。"""
    backend = _backend(ctx)
    items = backend.docker_containers()
    return Response.ok(items if isinstance(items, list) else [])


def docker_images(ctx: Ctx) -> Response:
    """镜像列表（未安装由后端抛 Unsupported → 501）。"""
    backend = _backend(ctx)
    items = backend.docker_images()
    return Response.ok(items if isinstance(items, list) else [])


def docker_action(ctx: Ctx) -> Response:
    """容器操作（start/stop/restart/rm），审计 ``docker.<action>``。"""
    backend = _backend(ctx)
    data = ctx.json
    raw_id = data.get("id")
    raw_action = data.get("action")
    target = _target_str(raw_id)
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    action_valid = action in DOCKER_ACTIONS
    audit_action = f"docker.{action}" if action_valid else "docker.action"
    if not action_valid:
        _audit(ctx, audit_action, target=target, ok=False, detail="invalid docker action")
        raise ApiError(
            "err.invalid_arg",
            400,
            f"action must be one of: {', '.join(DOCKER_ACTIONS)}",
        )
    try:
        container_id = docker_cli.validate_container_id(raw_id)
    except PlatformInvalidArg as exc:
        _audit(ctx, audit_action, target=target, ok=False, detail=str(exc))
        raise ApiError("err.invalid_arg", 400, str(exc)) from exc
    try:
        backend.docker_action(container_id, action)
    except Exception as exc:
        _audit(ctx, audit_action, target=target, ok=False, detail=str(exc))
        raise
    _audit(ctx, f"docker.{action}", target=target, ok=True)
    return Response.ok({})


def docker_logs(ctx: Ctx) -> Response:
    """容器日志尾部 ``{id, lines}``；``tail`` 夹取 1..2000（默认 200）。"""
    backend = _backend(ctx)
    raw_id = (ctx.query.get("id") or "").strip()
    try:
        container_id = docker_cli.validate_container_id(raw_id)
    except PlatformInvalidArg as exc:
        raise ApiError("err.invalid_arg", 400, str(exc)) from exc
    tail = _parse_limit(ctx.query.get("tail"), DEFAULT_LOG_TAIL, MIN_LOG_TAIL, MAX_LOG_TAIL)
    lines = backend.docker_logs(container_id, tail=tail)
    if not isinstance(lines, list):
        lines = []
    return Response.ok(
        {
            "id": container_id,
            "lines": [line if isinstance(line, str) else str(line) for line in lines],
        }
    )


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------


def get_network(ctx: Ctx) -> Response:
    """网络概览：``{interfaces, gateways, dns, ports, connections}``。"""
    backend = _backend(ctx)
    info = backend.network_info()
    if not isinstance(info, dict):
        info = {}
    ports = backend.listening_ports()
    connections = backend.list_connections()
    return Response.ok(
        {
            "interfaces": info.get("interfaces") if isinstance(info.get("interfaces"), list) else [],
            "gateways": info.get("gateways") if isinstance(info.get("gateways"), list) else [],
            "dns": info.get("dns") if isinstance(info.get("dns"), list) else [],
            "ports": ports if isinstance(ports, list) else [],
            "connections": connections if isinstance(connections, list) else [],
        }
    )


# ---------------------------------------------------------------------------
# 防火墙
# ---------------------------------------------------------------------------


def get_firewall(ctx: Ctx) -> Response:
    """防火墙状态与规则列表。"""
    backend = _backend(ctx)
    status = backend.firewall_status()
    return Response.ok(status if isinstance(status, dict) else {})


def _extract_add_rule(data: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """从 add 请求体提取规则字段与审计 target（兼容三种写法，见模块文档）。

    返回 ``(raw_rule, target)``；``raw_rule`` 仍为未归一化的
    ``{name, direction, action, protocol, port}``，交给
    :func:`parsers.normalize_firewall_rule` 校验。
    """
    op = data.get("action")
    source: Dict[str, Any] = data
    nested = data.get("rule")
    if isinstance(nested, dict):
        source = nested
    if isinstance(op, str) and op.strip().lower() in _RULE_ACTION_TOKENS:
        rule_action: Any = op
    elif source is not data and isinstance(source.get("action"), str):
        # 嵌套 rule 对象：规则动作直接取 rule.action
        rule_action = source.get("action")
    else:
        rule_action = source.get("rule_action")
        if rule_action is None:
            rule_action = source.get("policy", source.get("verdict"))
    raw_name = source.get("name")
    target = raw_name.strip() if isinstance(raw_name, str) else _target_str(raw_name)
    raw_rule = {
        "name": raw_name,
        "direction": source.get("direction"),
        "action": rule_action,
        "protocol": source.get("protocol"),
        "port": source.get("port"),
    }
    return raw_rule, target


def _firewall_toggle(ctx: Ctx, backend: Any, data: Dict[str, Any]) -> Response:
    raw = data.get("enabled")
    if not isinstance(raw, bool):
        _audit(
            ctx,
            "firewall.toggle",
            target=_target_str(raw),
            ok=False,
            detail="enabled must be a boolean",
        )
        raise ApiError("err.invalid_arg", 400, "enabled must be a boolean")
    target = "true" if raw else "false"
    try:
        backend.firewall_set_enabled(raw)
    except Exception as exc:
        _audit(ctx, "firewall.toggle", target=target, ok=False, detail=str(exc))
        raise
    _audit(ctx, "firewall.toggle", target=target, ok=True)
    return _firewall_after(ctx, backend)


def _firewall_add(ctx: Ctx, backend: Any, data: Dict[str, Any]) -> Response:
    raw_rule, target = _extract_add_rule(data)
    try:
        rule = normalize_firewall_rule(raw_rule, allow_range=True)
    except ValueError as exc:
        _audit(ctx, "firewall.add", target=target, ok=False, detail=str(exc))
        raise ApiError("err.invalid_arg", 400, str(exc)) from exc
    target = rule["name"]
    try:
        backend.firewall_add(rule)
    except Exception as exc:
        _audit(ctx, "firewall.add", target=target, ok=False, detail=str(exc))
        raise
    _audit(ctx, "firewall.add", target=target, ok=True)
    return _firewall_after(ctx, backend)


def _firewall_delete(ctx: Ctx, backend: Any, data: Dict[str, Any]) -> Response:
    raw_id = data.get("id")
    target = _target_str(raw_id)
    try:
        rid = validate_firewall_rule_id(raw_id, max_length=_MAX_RULE_ID_LEN)
    except ValueError as exc:
        _audit(ctx, "firewall.delete", target=target, ok=False, detail=str(exc))
        raise ApiError("err.invalid_arg", 400, str(exc)) from exc
    try:
        backend.firewall_delete(rid)
    except Exception as exc:
        _audit(ctx, "firewall.delete", target=rid, ok=False, detail=str(exc))
        raise
    _audit(ctx, "firewall.delete", target=rid, ok=True)
    return _firewall_after(ctx, backend)


def _is_add_request(data: Dict[str, Any]) -> bool:
    """判断请求是否应走 ``add`` 分支（兼容 action 字段冲突写法）。

    - ``action == "add"`` → 新增；
    - ``action`` 为 allow/block/deny/drop 的扁平字面量：**必须带规则名**
      （顶层 ``name`` 或嵌套 ``rule.name``）才视为新增，避免
      ``{"action":"allow"}`` 之类的错误请求被静默当作新增处理。
    """
    op = data.get("action")
    if not isinstance(op, str):
        return False
    token = op.strip().lower()
    if token == "add":
        return True
    if token in _RULE_ACTION_TOKENS:
        if isinstance(data.get("name"), str):
            return True
        nested = data.get("rule")
        return isinstance(nested, dict) and isinstance(nested.get("name"), str)
    return False


def firewall_action(ctx: Ctx) -> Response:
    """防火墙操作：toggle / add / delete（审计并返回更新后的状态）。"""
    backend = _backend(ctx)
    data = ctx.json
    op = data.get("action")
    token = op.strip().lower() if isinstance(op, str) else ""
    if token == "toggle":
        return _firewall_toggle(ctx, backend, data)
    if token == "delete":
        return _firewall_delete(ctx, backend, data)
    if _is_add_request(data):
        return _firewall_add(ctx, backend, data)
    _audit(ctx, "firewall.action", target="", ok=False, detail="invalid firewall action")
    raise ApiError(
        "err.invalid_arg",
        400,
        f"action must be one of: {', '.join(FIREWALL_ACTIONS)}",
    )


def register(router: Router, app: Any) -> None:
    """注册容器 / 网络 / 防火墙路由，并把配置中的 ``docker_bin`` 同步到后端。"""
    backend = getattr(app, "backend", None)
    config = getattr(app, "config", None)
    if backend is not None and hasattr(backend, "docker_bin") and isinstance(config, dict):
        try:
            backend.docker_bin = str(config.get("docker_bin") or "").strip()
        except Exception:  # noqa: BLE001 - 配置同步失败不影响路由注册
            pass
    router.add("GET", "/api/docker/status", docker_status)
    router.add("GET", "/api/docker/containers", docker_containers)
    router.add("GET", "/api/docker/images", docker_images)
    router.add("POST", "/api/docker/action", docker_action)
    router.add("GET", "/api/docker/logs", docker_logs)
    router.add("GET", "/api/network", get_network)
    router.add("GET", "/api/firewall", get_firewall)
    router.add("POST", "/api/firewall/action", firewall_action)


__all__ = [
    "DOCKER_ACTIONS",
    "DEFAULT_LOG_TAIL",
    "FIREWALL_ACTIONS",
    "MAX_LOG_TAIL",
    "MIN_LOG_TAIL",
    "docker_action",
    "docker_containers",
    "docker_images",
    "docker_logs",
    "docker_status",
    "firewall_action",
    "get_firewall",
    "get_network",
    "register",
]
