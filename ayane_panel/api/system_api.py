"""系统 API：能力矩阵、实时指标、进程、服务与日志。

路由（均需登录；POST 另需 CSRF）：
- ``GET  /api/capabilities`` → ``{module: {available: bool, reason?: str}}``
- ``GET  /api/stats`` → 采样器快照（结构见 ``ayane_panel/sampler.py``）
- ``GET  /api/processes?query=&sort=cpu|mem|pid|name&limit=200``
  → process 列表（结构见 ``platforms/base.py``）；默认按 CPU 降序（cpu 相同
  按内存降序，再按 pid 升序）；``query`` 匹配 name/cmdline（大小写不敏感）；
  ``sort`` 非法回退 ``cpu``；``limit`` 取 1–1000（默认 200，越界夹取）。
- ``POST /api/processes/kill {pid, force?}`` → ``{}``；审计 ``process.kill``
  （``target=str(pid)``，失败也记录 ``ok=false``）。
- ``GET  /api/services?query=`` → service 列表（按 name 不区分大小写升序）；
  ``query`` 匹配 name/display_name。
- ``POST /api/services/action {name, action}`` → ``{}``；action 白名单
  ``start|stop|restart|enable|disable``；审计 ``service.<action>``
  （``target=name``；非法请求记为 ``service.action``）。
- ``GET  /api/logs/sources`` → ``[{id, name}]``
- ``GET  /api/logs/read?source=&limit=200&query=&level=``
  → ``{source, lines: [str], truncated: bool}``；lines 按时间正序（旧 → 新）；
  source 必须在 ``log_sources()`` 中（否则 404 ``err.not_found``）；``limit``
  取 1–2000（默认 200）；``level`` 归一为 ``error|warning|info``（其它值 →
  不按级别过滤，传给后端为空串）。``truncated`` 为 True 表示带了自由文本
  ``query`` 关键字过滤：搜索只覆盖最近的有界窗口（Windows 事件最近 200–500
  条；Linux journal 最近 1000–5000 行；文件日志尾部 256KB），更早的记录未
  被扫描；无 ``query`` 时（含仅 level 过滤与未过滤读取）为 False，此时
  ``limit`` 生效。

平台异常（``InvalidArg``/``NeedsAdmin``/``NotFound``/``Unsupported``/
``OpsError``）原样抛出，由 ``platform_error_mapper`` 转为统一错误信封
（400/403/404/501/500）。
"""

from __future__ import annotations

from typing import Any, Dict

from ..errors import ApiError
from ..httpd import Ctx, Response, Router
from ..platforms.base import NotFound

PROCESS_SORTS = ("cpu", "mem", "pid", "name")
SERVICE_ACTIONS = ("start", "stop", "restart", "enable", "disable")
LOG_LEVELS = ("error", "warning", "info")
DEFAULT_PROCESS_LIMIT = 200
MIN_PROCESS_LIMIT = 1
MAX_PROCESS_LIMIT = 1000
DEFAULT_LOG_LIMIT = 200
MIN_LOG_LIMIT = 1
MAX_LOG_LIMIT = 2000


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
    except OSError:
        pass


def _parse_limit(raw: Any, default: int, minimum: int, maximum: int) -> int:
    """解析并夹取 limit 查询参数；缺失/非法时返回默认值。"""
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _process_sort_key(proc: Dict[str, Any], sort: str) -> Any:
    pid = _num(proc.get("pid"), 0.0)
    if sort == "pid":
        return (pid,)
    if sort == "name":
        return (str(proc.get("name", "")).lower(), pid)
    if sort == "mem":
        return (-_num(proc.get("mem_percent"), 0.0), pid)
    # 默认 cpu：cpu 降序，cpu 相同按 mem 降序，再按 pid 升序
    return (
        -_num(proc.get("cpu_percent"), 0.0),
        -_num(proc.get("mem_percent"), 0.0),
        pid,
    )


def get_capabilities(ctx: Ctx) -> Response:
    """返回静态能力矩阵（委托给 ``app.sampler`` / ``app.backend``）。"""
    app = ctx.app
    sampler = getattr(app, "sampler", None)
    provider = getattr(sampler, "capabilities", None)
    if callable(provider):
        caps = provider()
    else:
        backend = getattr(app, "backend", None)
        backend_provider = getattr(backend, "capabilities", None)
        caps = backend_provider() if callable(backend_provider) else {}
    return Response.ok(caps)


def get_stats(ctx: Ctx) -> Response:
    """返回最近一次采样快照（只读锁内拷贝，不触发采样）。"""
    sampler = getattr(ctx.app, "sampler", None)
    snapshot = getattr(sampler, "snapshot", None)
    if not callable(snapshot):
        raise ApiError("err.internal", 500, "sampler is not initialized")
    return Response.ok(snapshot())


def list_processes(ctx: Ctx) -> Response:
    """进程列表：过滤（name/cmdline）、排序、limit 夹取。"""
    backend = _backend(ctx)
    raw = backend.list_processes()
    items = [proc for proc in raw if isinstance(proc, dict)] if isinstance(raw, list) else []
    query = (ctx.query.get("query") or "").strip().lower()
    sort = (ctx.query.get("sort") or "cpu").strip().lower()
    if sort not in PROCESS_SORTS:
        sort = "cpu"
    limit = _parse_limit(
        ctx.query.get("limit"),
        DEFAULT_PROCESS_LIMIT,
        MIN_PROCESS_LIMIT,
        MAX_PROCESS_LIMIT,
    )
    if query:
        items = [
            proc
            for proc in items
            if query in str(proc.get("name", "")).lower()
            or query in str(proc.get("cmdline", "")).lower()
        ]
    items.sort(key=lambda proc: _process_sort_key(proc, sort))
    return Response.ok(items[:limit])


def kill_process(ctx: Ctx) -> Response:
    """结束进程（越权/非法 PID 由后端抛 ``InvalidArg``/``NeedsAdmin`` 等）。"""
    backend = _backend(ctx)
    data = ctx.json
    raw_pid = data.get("pid")
    force = bool(data.get("force", False))
    target = "" if raw_pid is None else str(raw_pid)
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
        _audit(ctx, "process.kill", target=target, ok=False, detail="invalid pid")
        raise ApiError("err.invalid_arg", 400, "pid must be a positive integer")
    try:
        backend.kill_process(raw_pid, force)
    except Exception as exc:
        _audit(ctx, "process.kill", target=target, ok=False, detail=str(exc))
        raise
    _audit(ctx, "process.kill", target=target, ok=True, detail="force" if force else "")
    return Response.ok({})


def list_services(ctx: Ctx) -> Response:
    """服务列表：按 name/display_name 过滤，按 name 升序。"""
    backend = _backend(ctx)
    raw = backend.list_services()
    items = [svc for svc in raw if isinstance(svc, dict)] if isinstance(raw, list) else []
    query = (ctx.query.get("query") or "").strip().lower()
    if query:
        items = [
            svc
            for svc in items
            if query in str(svc.get("name", "")).lower()
            or query in str(svc.get("display_name", "")).lower()
        ]
    items.sort(key=lambda svc: (str(svc.get("name", "")).lower(), str(svc.get("name", ""))))
    return Response.ok(items)


def service_action(ctx: Ctx) -> Response:
    """服务操作（start/stop/restart/enable/disable），审计 ``service.<action>``。"""
    backend = _backend(ctx)
    data = ctx.json
    raw_name = data.get("name")
    raw_action = data.get("action")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    target = name or ("" if raw_name is None else str(raw_name))
    action_valid = action in SERVICE_ACTIONS
    audit_action = f"service.{action}" if action_valid else "service.action"
    if not name:
        _audit(ctx, audit_action, target=target, ok=False, detail="invalid service name")
        raise ApiError("err.invalid_arg", 400, "service name is required")
    if not action_valid:
        _audit(ctx, audit_action, target=target, ok=False, detail="invalid service action")
        raise ApiError(
            "err.invalid_arg",
            400,
            "action must be one of: start, stop, restart, enable, disable",
        )
    try:
        backend.service_action(name, action)
    except Exception as exc:
        _audit(ctx, f"service.{action}", target=target, ok=False, detail=str(exc))
        raise
    _audit(ctx, f"service.{action}", target=target, ok=True)
    return Response.ok({})


def log_sources(ctx: Ctx) -> Response:
    """可用日志源列表 ``[{id, name}]``。"""
    backend = _backend(ctx)
    sources = backend.log_sources()
    return Response.ok(sources if isinstance(sources, list) else [])


def read_log(ctx: Ctx) -> Response:
    """读取日志尾部：``{source, lines, truncated}``（lines 按时间正序，旧 → 新）。

    ``truncated=True`` 表示带 ``query`` 关键字：过滤只在最近有界窗口内进行
    （更早记录未扫描）；无 ``query`` 时 ``limit`` 直接生效且 ``truncated=False``。
    """
    backend = _backend(ctx)
    source = (ctx.query.get("source") or "").strip()
    raw_sources = backend.log_sources()
    source_ids = (
        {str(item.get("id")) for item in raw_sources if isinstance(item, dict)}
        if isinstance(raw_sources, list)
        else set()
    )
    if not source or source not in source_ids:
        raise NotFound(f"log source not found: {source}")
    limit = _parse_limit(
        ctx.query.get("limit"), DEFAULT_LOG_LIMIT, MIN_LOG_LIMIT, MAX_LOG_LIMIT
    )
    query = (ctx.query.get("query") or "").strip()
    level = (ctx.query.get("level") or "").strip().lower()
    if level not in LOG_LEVELS:
        level = ""
    lines = backend.read_log(source, limit=limit, query=query, level=level)
    if not isinstance(lines, list):
        lines = []
    return Response.ok(
        {
            "source": source,
            "lines": [line if isinstance(line, str) else str(line) for line in lines],
            "truncated": bool(query),
        }
    )


def register(router: Router, app: Any) -> None:
    del app
    router.add("GET", "/api/capabilities", get_capabilities)
    router.add("GET", "/api/stats", get_stats)
    router.add("GET", "/api/processes", list_processes)
    router.add("POST", "/api/processes/kill", kill_process)
    router.add("GET", "/api/services", list_services)
    router.add("POST", "/api/services/action", service_action)
    router.add("GET", "/api/logs/sources", log_sources)
    router.add("GET", "/api/logs/read", read_log)


__all__ = [
    "DEFAULT_LOG_LIMIT",
    "DEFAULT_PROCESS_LIMIT",
    "LOG_LEVELS",
    "MAX_LOG_LIMIT",
    "MAX_PROCESS_LIMIT",
    "MIN_LOG_LIMIT",
    "MIN_PROCESS_LIMIT",
    "PROCESS_SORTS",
    "SERVICE_ACTIONS",
    "get_capabilities",
    "get_stats",
    "kill_process",
    "list_processes",
    "list_services",
    "log_sources",
    "read_log",
    "register",
    "service_action",
]
