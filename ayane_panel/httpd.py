"""Ayane Panel HTTP 核心：ThreadingHTTPServer、路由、JSON 信封、静态文件、gzip。

仅使用标准库。主要组成：

- ``Response`` / ``Request`` / ``Ctx``：请求处理三件套；
- ``Router``：按注册顺序匹配 ``/api/...`` 路径，支持 ``{name}`` 段与尾部 ``*``；
- ``PanelApp`` / ``build_app``：应用装配（认证、审计、路由表）；
- ``PanelHTTPServer`` / ``Handler`` / ``serve``：HTTP 服务与分发；
- 静态文件：``/``、``/index.html`` → ``static/index.html``；``/static/<path>``
  → ``static/`` 下文件（realpath 必须位于 static 根内）；
- gzip：非流式 bytes 响应且 >1024 字节、类型可压缩、客户端接受 gzip 时压缩；
  可迭代 body 以 ``Connection: close`` 流式发送，不压缩、不自动添加 Content-Length。

认证流程（路由 ``auth=True``）：优先使用会话 Cookie（``Auth.verify_cookie``）；
无有效会话时，若配置允许 Basic Auth 则接受 ``Authorization: Basic``（此时没有
会话 CSRF token）。``csrf=True`` 的非 GET 路由要求有效会话且
``X-CSRF-Token`` 与之一致，因此仅 Basic Auth 的写请求会被 403 拒绝。
"""

from __future__ import annotations

import gzip
import ipaddress
import json
import os
import secrets
import sys
import threading
import traceback
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

from . import VERSION
from .audit import AuditLog
from .auth import COOKIE_NAME, Auth
from .config import ConfigError, load_config
from .errors import ApiError, platform_error_mapper
from .terminal import TokenStore

PathLike = Union[str, os.PathLike]

MAX_BODY_BYTES = 128 * 1024 * 1024  # 128 MB
# 提前拒绝请求（如 413 请求体过大 / 401 未读请求体）时，最多丢弃读取这么多
# 请求体字节，避免关闭套接字时内核接收缓冲区仍有未读数据而触发 TCP RST
# （客户端会丢弃已写出的错误响应，Windows 上表现为 WinError 10053）。
DRAIN_BODY_LIMIT = 256 * 1024
DRAIN_BODY_TIMEOUT = 0.3
GZIP_MIN_BYTES = 1024
JSON_CONTENT_TYPE = "application/json; charset=utf-8"
TEXT_CONTENT_TYPE = "text/plain; charset=utf-8"
HTML_CONTENT_TYPE = "text/html; charset=utf-8"
SESSION_SECRET_FILENAME = "session_secret"
SESSION_SECRET_BYTES = 32

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_ROOT = PROJECT_ROOT / "static"

_UNSET = object()

# 扩展名 → Content-Type（小写扩展名）。测试可直接调用 ``mime_type()``。
MIME_TYPES: Dict[str, str] = {
    ".html": HTML_CONTENT_TYPE,
    ".htm": HTML_CONTENT_TYPE,
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": JSON_CONTENT_TYPE,
    ".map": JSON_CONTENT_TYPE,
    ".txt": TEXT_CONTENT_TYPE,
    ".xml": "application/xml; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
}


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def mime_type(path: Union[str, Path]) -> str:
    """按扩展名返回静态文件 Content-Type（未知扩展名 → application/octet-stream）。"""
    suffix = Path(str(path)).suffix.lower()
    return MIME_TYPES.get(suffix, "application/octet-stream")


def accepts_gzip(header: Any) -> bool:
    """解析 ``Accept-Encoding`` 头，判断客户端是否接受 gzip（尊重 q=0）。"""
    if not header or not isinstance(header, str):
        return False
    explicit: Optional[bool] = None
    star: Optional[bool] = None
    for part in header.split(","):
        bits = part.split(";")
        coding = bits[0].strip().lower()
        if coding not in ("gzip", "*"):
            continue
        quality = 1.0
        for param in bits[1:]:
            key, _, value = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 1.0
        allowed = quality > 0
        if coding == "gzip":
            explicit = allowed
        else:
            star = allowed
    if explicit is not None:
        return explicit
    return bool(star)


def is_compressible(content_type: Any) -> bool:
    """判断 Content-Type 是否适合 gzip（JSON / 文本 / XML / SVG）。"""
    if not content_type or not isinstance(content_type, str):
        return False
    ct = content_type.split(";", 1)[0].strip().lower()
    if not ct:
        return False
    if ct.startswith("text/"):
        return True
    if ct in (
        "application/json",
        "application/javascript",
        "application/xml",
        "application/xhtml+xml",
        "image/svg+xml",
    ):
        return True
    if ct.endswith("+json") or ct.endswith("+xml"):
        return True
    return False


def parse_query(query_string: str) -> Dict[str, str]:
    """解析查询串为 ``dict[str, str]``；同名键保留最后一个值。"""
    if not query_string:
        return {}
    pairs = urllib.parse.parse_qs(query_string, keep_blank_values=True)
    return {key: (values[-1] if values else "") for key, values in pairs.items()}


def split_target(target: str) -> Tuple[str, str]:
    """把请求目标（可能是 path?query 或绝对 URL）拆为 (path, query)。"""
    raw = target or "/"
    if raw.startswith(("http://", "https://")):
        parts = urllib.parse.urlsplit(raw)
        return parts.path or "/", parts.query
    path_part, _, query_part = raw.partition("?")
    if not path_part:
        path_part = "/"
    return path_part, query_part


# ---------------------------------------------------------------------------
# Response / Request / Ctx
# ---------------------------------------------------------------------------


class Response:
    """一次 HTTP 响应。

    ``body`` 可以是 ``bytes`` / ``str`` / 可迭代的 bytes 块（流式，见模块文档）。
    """

    def __init__(
        self,
        status: int = 200,
        body: Any = b"",
        headers: Optional[Dict[str, str]] = None,
        content_type: Optional[str] = JSON_CONTENT_TYPE,
    ) -> None:
        self.status = int(status)
        self.body = b"" if body is None else body
        self.headers: Dict[str, str] = dict(headers or {})
        self.content_type = content_type

    # -- 构造辅助 ------------------------------------------------------

    @classmethod
    def json(
        cls,
        data: Any,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ) -> "Response":
        body = json.dumps(
            data, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return cls(
            status=status, body=body, headers=headers, content_type=JSON_CONTENT_TYPE
        )

    @classmethod
    def ok(
        cls,
        data: Any = None,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
    ) -> "Response":
        """成功信封：``{"ok": true, "data": ...}``。"""
        return cls.json({"ok": True, "data": data}, status=status, headers=headers)

    @classmethod
    def error(
        cls,
        code: str,
        status: int = 400,
        message: str = "",
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> "Response":
        """失败信封：``{"ok": false, "code": "...", "message": "..."}``。"""
        payload: Dict[str, Any] = {
            "ok": False,
            "code": code,
            "message": "" if message is None else str(message),
        }
        if data is not None:
            payload["data"] = data
        return cls.json(payload, status=status, headers=headers)

    @classmethod
    def redirect(cls, location: str, status: int = 302) -> "Response":
        return cls(
            status=status,
            body=b"",
            headers={"Location": str(location)},
            content_type=None,
        )

    @classmethod
    def text(
        cls,
        text: str,
        status: int = 200,
        content_type: str = TEXT_CONTENT_TYPE,
        headers: Optional[Dict[str, str]] = None,
    ) -> "Response":
        body = text.encode("utf-8") if isinstance(text, str) else bytes(text)
        return cls(status=status, body=body, headers=headers, content_type=content_type)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Response {self.status} {self.content_type!r}>"


class Headers:
    """只读、大小写不敏感的请求头映射（值为 str）。"""

    def __init__(self, items: Any = None) -> None:
        self._map: Dict[str, str] = {}
        pairs: List[Tuple[Any, Any]] = []
        if items is None:
            pairs = []
        elif isinstance(items, Headers):
            pairs = list(items.items())
        elif hasattr(items, "items"):
            pairs = list(items.items())
        else:
            pairs = list(items)
        for name, value in pairs:
            key = str(name).strip().lower()
            if not key:
                continue
            val = "" if value is None else str(value)
            if key in self._map:
                sep = "; " if key == "cookie" else ", "
                self._map[key] = self._map[key] + sep + val
            else:
                self._map[key] = val

    def get(self, name: Any, default: Any = None) -> Any:
        if name is None:
            return default
        return self._map.get(str(name).lower(), default)

    def __getitem__(self, name: Any) -> str:
        return self._map[str(name).lower()]

    def __contains__(self, name: Any) -> bool:
        return str(name).lower() in self._map

    def __iter__(self):
        return iter(self._map)

    def __len__(self) -> int:
        return len(self._map)

    def keys(self):
        return self._map.keys()

    def items(self):
        return self._map.items()

    def to_dict(self) -> Dict[str, str]:
        return dict(self._map)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Headers {self._map!r}>"


class Request:
    """解析后的 HTTP 请求（与 ``BaseHTTPRequestHandler`` 解耦，便于单元测试）。"""

    def __init__(
        self,
        method: str,
        path: str,
        query: Optional[Dict[str, str]] = None,
        headers: Any = None,
        body: Any = b"",
        client_ip: str = "",
    ) -> None:
        self.method = str(method).upper()
        self.path = path or "/"
        self.query: Dict[str, str] = dict(query or {})
        self.headers = headers if isinstance(headers, Headers) else Headers(headers)
        if body is None:
            body = b""
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.body: bytes = bytes(body)
        self.client_ip = client_ip or ""

    def json(self) -> Dict[str, Any]:
        """把请求体解析为 JSON 对象；失败或非对象抛 ``ApiError('err.bad_request')``。"""
        if not self.body or not self.body.strip():
            raise ApiError("err.bad_request", 400, "invalid JSON body")
        try:
            data = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError("err.bad_request", 400, "invalid JSON body") from exc
        if not isinstance(data, dict):
            raise ApiError("err.bad_request", 400, "JSON body must be an object")
        return data


class Ctx:
    """路由处理函数上下文。

    认证后 ``user`` 为用户名；Cookie 会话时 ``session`` 为签名 payload、
    ``csrf`` 为会话 CSRF token；仅 Basic Auth 时两者分别为 ``None``。
    """

    def __init__(
        self,
        app: Any,
        req: Request,
        params: Optional[Dict[str, str]] = None,
    ) -> None:
        self.app = app
        self.req = req
        self.query: Dict[str, str] = req.query
        self.params: Dict[str, str] = dict(params or {})
        self.user: str = ""
        self.ip: str = req.client_ip
        self.session: Optional[Dict[str, Any]] = None
        self.csrf: Optional[str] = None
        self._json: Any = _UNSET

    @property
    def json(self) -> Dict[str, Any]:
        """缓存的 JSON 请求体；无效时抛 ``ApiError('err.bad_request', 400)``。"""
        if self._json is _UNSET:
            self._json = self.req.json()
        return self._json


def error_response(exc: ApiError) -> Response:
    """把 ``ApiError`` 转为 JSON 错误信封响应。"""
    return Response.json(exc.to_dict(), status=exc.status)


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


def _split_path(path: Any) -> List[str]:
    if not isinstance(path, str):
        return []
    return [seg for seg in path.split("/") if seg]


def _compile_pattern(pattern: str) -> Tuple[List[Tuple[str, str]], bool]:
    if not isinstance(pattern, str) or not pattern.startswith("/"):
        raise ValueError(f"route pattern must start with '/': {pattern!r}")
    raw = _split_path(pattern)
    rest = False
    if raw and raw[-1] == "*":
        rest = True
        raw = raw[:-1]
    segments: List[Tuple[str, str]] = []
    for seg in raw:
        if seg == "*":
            raise ValueError(
                f"'*' is only allowed as the trailing segment: {pattern!r}"
            )
        if seg.startswith("{") and seg.endswith("}") and len(seg) > 2:
            name = seg[1:-1]
            if not name.isidentifier():
                raise ValueError(
                    f"invalid parameter name {name!r} in route pattern: {pattern!r}"
                )
            segments.append(("param", name))
        elif "{" in seg or "}" in seg:
            raise ValueError(
                f"invalid route pattern segment {seg!r} in {pattern!r}"
            )
        else:
            segments.append(("lit", seg))
    return segments, rest


def _match_segments(
    segments: List[Tuple[str, str]], rest: bool, path_segments: List[str]
) -> Optional[Dict[str, str]]:
    if rest:
        if len(path_segments) < len(segments):
            return None
    elif len(path_segments) != len(segments):
        return None
    params: Dict[str, str] = {}
    for (kind, value), seg in zip(segments, path_segments):
        if kind == "lit":
            if seg != value:
                return None
        else:
            if not seg:
                return None
            params[value] = seg
    if rest:
        params["*"] = "/".join(path_segments[len(segments):])
    return params


class Route:
    """一条已编译的路由：方法 + 路径模式 + 处理函数 + 认证/CSRF 标志。"""

    def __init__(
        self,
        method: str,
        pattern: str,
        fn: Callable[[Ctx], Response],
        auth: bool = True,
        csrf: bool = True,
    ) -> None:
        if not isinstance(method, str) or not method.strip():
            raise ValueError("route method must be a non-empty string")
        if not callable(fn):
            raise TypeError("route handler must be callable")
        self.method = method.strip().upper()
        self.pattern = pattern
        self.fn = fn
        self.auth = bool(auth)
        self.csrf = bool(csrf)
        self._segments, self._rest = _compile_pattern(pattern)

    def match_path(self, path: str) -> Optional[Dict[str, str]]:
        return _match_segments(self._segments, self._rest, _split_path(path))

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<Route {self.method} {self.pattern}>"


class Router:
    """按注册顺序匹配路由。

    - ``pattern`` 以 ``/`` 开头；``{name}`` 匹配单个非空路径段并写入
      ``ctx.params[name]``；末尾 ``*`` 匹配剩余路径（含空），写入
      ``ctx.params["*"]``（以 ``/`` 连接）。
    - 路径命中但方法不符时抛 ``ApiError('err.bad_request', 405)`；
      完全未命中返回 ``(None, None)``。
    """

    def __init__(self) -> None:
        self.routes: List[Route] = []

    def add(
        self,
        method: str,
        pattern: str,
        fn: Callable[[Ctx], Response],
        auth: bool = True,
        csrf: bool = True,
    ) -> Route:
        route = Route(method, pattern, fn, auth=auth, csrf=csrf)
        self.routes.append(route)
        return route

    def match(
        self, method: str, path: str
    ) -> Tuple[Optional[Route], Optional[Dict[str, str]]]:
        wanted = str(method).upper()
        path_matched = False
        for route in self.routes:
            params = route.match_path(path)
            if params is None:
                continue
            path_matched = True
            if route.method == wanted:
                return route, params
        if path_matched:
            raise ApiError("err.bad_request", 405, "method not allowed")
        return None, None

    def __len__(self) -> int:
        return len(self.routes)


# ---------------------------------------------------------------------------
# 应用装配
# ---------------------------------------------------------------------------


class PanelApp:
    """应用状态容器：配置、认证、审计、路由与后续任务挂载点。"""

    def __init__(
        self,
        config: Dict[str, Any],
        config_path: PathLike,
        data_dir: PathLike,
        auth: Auth,
        audit: AuditLog,
        backend: Any = None,
        sampler: Any = None,
        router: Optional[Router] = None,
    ) -> None:
        self.config: Dict[str, Any] = config
        self.config_path = Path(config_path)
        self.data_dir = Path(data_dir)
        self.backend = backend
        self.sampler = sampler
        self.auth = auth
        self.audit = audit
        self.router = router if router is not None else Router()
        # 串行化 config.json 的读-改-写（设置更新、改密等），避免并发请求
        # 互相覆盖落盘内容或造成内存与磁盘不一致。可重入，便于嵌套使用。
        self.config_lock = threading.RLock()
        # Task 7：终端一次性令牌（TokenStore）与 WebSocket 路径处理器
        # （``{path: callable(handler)}``，由 api.terminal_api.register 注册）。
        self.terminal_tokens: Any = TokenStore()
        self.ws_handlers: Dict[str, Callable[[Any], Any]] = {}
        # 后续任务可设置为 callable(exc) -> ApiError | None（如 platform_error_mapper）。
        self.error_mapper: Optional[Callable[[BaseException], Optional[ApiError]]] = None
        self.static_root: Path = STATIC_ROOT


def resolve_data_dir(config: Dict[str, Any], config_path: PathLike) -> Path:
    """解析数据目录：绝对路径原样使用，相对路径相对 config.json 所在目录。"""
    base = Path(config_path).expanduser().parent
    raw = config.get("data_dir") if isinstance(config, dict) else None
    if not raw:
        raw = "data"
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def load_or_create_secret(data_dir: PathLike) -> bytes:
    """读取 ``<data_dir>/session_secret``；不存在/为空时生成 32 字节随机密钥。

    POSIX 下权限 600。目录不可写时退回进程内临时密钥（不会抛出）。
    """
    data_path = Path(data_dir)
    secret_path = data_path / SESSION_SECRET_FILENAME
    try:
        existing = secret_path.read_bytes()
        if existing:
            return existing
    except OSError:
        pass
    secret = secrets.token_bytes(SESSION_SECRET_BYTES)
    try:
        data_path.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(secret_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(secret)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if os.name != "nt":
            try:
                os.chmod(str(secret_path), 0o600)
            except OSError:
                pass
    except OSError:
        return secret
    return secret


def build_app(
    config_path: PathLike,
    config: Optional[Dict[str, Any]] = None,
    data_dir: Optional[PathLike] = None,
) -> PanelApp:
    """读取配置并装配 ``PanelApp``（含平台后端与指标采样器）。

    - ``config`` 省略时调用 ``load_config(config_path)``（首次启动生成密码并打印）；
    - ``data_dir`` 参数（来自 CLI ``--data-dir``）仅覆盖运行时数据目录，
      不改写 config.json 中的 ``data_dir``；
    - 会话密钥持久化在 ``<data_dir>/session_secret``；
    - 按当前平台创建 ``backend``（``platforms.detect.get_backend()``）与
      ``Sampler(backend, interval=refresh_seconds)`` 并启动后台 daemon 线程；
    - 设置 ``app.error_mapper = platform_error_mapper``，使平台层异常映射为
      统一错误信封。
    """
    path = Path(config_path)
    if config is None:
        config = load_config(path)

    if data_dir is not None:
        override = Path(str(data_dir)).expanduser()
        if not override.is_absolute():
            override = Path.cwd() / override
        resolved_data_dir = override
    else:
        resolved_data_dir = resolve_data_dir(config, path)

    try:
        resolved_data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(
            f"无法创建数据目录 {resolved_data_dir}: {exc}"
        ) from exc

    secret = load_or_create_secret(resolved_data_dir)
    try:
        session_hours = int(config.get("session_hours", 12))
    except (TypeError, ValueError):
        session_hours = 12

    auth = Auth(
        secret=secret,
        username=str(config.get("username", "admin") or "admin"),
        password_hash=str(config.get("password_hash", "") or ""),
        session_hours=session_hours,
        allow_basic=bool(config.get("allow_basic_auth", False)),
    )
    audit = AuditLog(resolved_data_dir)

    # 平台层与采样器：延迟导入，避免模块加载期副作用与循环导入。
    from . import sampler as sampler_module
    from .platforms import detect as platforms_detect

    backend = platforms_detect.get_backend()
    sampler = sampler_module.Sampler(
        backend, interval=config.get("refresh_seconds", 2)
    )
    sampler.start()

    app = PanelApp(
        config=config,
        config_path=path,
        data_dir=resolved_data_dir,
        auth=auth,
        audit=audit,
        backend=backend,
        sampler=sampler,
    )
    app.error_mapper = platform_error_mapper
    # 延迟导入：api 模块依赖 httpd 的 Response/Ctx，避免循环导入。
    from .api import register_all

    register_all(app.router, app)
    return app


# ---------------------------------------------------------------------------
# 静态文件
# ---------------------------------------------------------------------------


def resolve_static_path(app: Any, rel_path: str) -> Optional[Path]:
    """把 ``/static/<rel_path>`` 解析为 static 根内真实存在的文件路径。

    realpath 必须仍位于 static 根内（防目录穿越/绝对路径/盘符路径），
    否则返回 ``None``。
    """
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        return None
    root = Path(getattr(app, "static_root", STATIC_ROOT))
    try:
        root_real = os.path.realpath(str(root))
    except (OSError, ValueError):
        return None
    if rel_path.startswith(("/", "\\")):
        return None
    try:
        candidate = os.path.realpath(os.path.join(root_real, rel_path))
        common = os.path.commonpath([root_real, candidate])
    except (OSError, ValueError):
        return None
    if common != root_real or candidate == root_real:
        return None
    return Path(candidate)


def static_response(app: Any, rel_path: str) -> Response:
    """读取 static 根内的文件并返回带 ``Cache-Control: no-cache`` 的响应。"""
    target = resolve_static_path(app, rel_path)
    if target is None:
        return Response.text("not found", status=404)
    try:
        data = target.read_bytes()
    except (OSError, ValueError):
        return Response.text("not found", status=404)
    return Response(
        status=200,
        body=data,
        headers={"Cache-Control": "no-cache"},
        content_type=mime_type(target),
    )


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------


def is_websocket_upgrade(req: Request) -> bool:
    """请求是否为 WebSocket 升级请求。

    RFC6455：要求 ``Upgrade`` 头（大小写不敏感）等于 ``websocket``，且
    ``Connection`` 头按逗号分隔的 token 中包含 ``upgrade``（大小写不敏感，
    如 ``Connection: keep-alive, Upgrade``）。仅带 ``Upgrade`` 缺少
    ``Connection: upgrade`` token 的请求按普通 HTTP 请求处理。
    """
    upgrade = req.headers.get("upgrade")
    if not isinstance(upgrade, str) or upgrade.strip().lower() != "websocket":
        return False
    connection = req.headers.get("connection")
    if not isinstance(connection, str):
        return False
    return any(
        token.strip().lower() == "upgrade" for token in connection.split(",")
    )


class Handler(BaseHTTPRequestHandler):
    """单个 HTTP 连接的处理：解析 → 路由/静态 → 响应写出。"""

    protocol_version = "HTTP/1.1"
    server_version = f"AyanePanel/{VERSION}"
    sys_version = ""

    # 访问日志保持安静（错误通过 traceback 输出到 stderr）。
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def version_string(self) -> str:
        return self.server_version

    # -- HTTP 方法入口 --------------------------------------------------

    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_PATCH(self) -> None:
        self._handle("PATCH")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    # -- 请求解析 -------------------------------------------------------

    def _build_request(self, method: str) -> Request:
        raw_path, raw_query = split_target(self.path)
        path = urllib.parse.unquote(raw_path) or "/"
        query = parse_query(raw_query)
        headers = Headers(self.headers.items())
        body = self._read_body()
        peer_ip = str(self.client_address[0]) if self.client_address else ""
        client_ip = peer_ip
        # 本地反向代理（nginx 等）转发的请求：仅当直连对端是本机回环地址时才信任
        # X-Real-IP，用于审计日志与登录限速记录真实客户端 IP。
        if peer_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            candidate = str(headers.get("X-Real-IP") or "").strip()
            if candidate:
                try:
                    client_ip = str(ipaddress.ip_address(candidate))
                except ValueError:
                    pass
        return Request(
            method,
            path,
            query=query,
            headers=headers,
            body=body,
            client_ip=client_ip,
        )

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._body_consumed = True
            return b""
        try:
            length = int(str(raw_length).strip())
        except (TypeError, ValueError) as exc:
            raise ApiError("err.bad_request", 400, "invalid Content-Length") from exc
        if length < 0:
            raise ApiError("err.bad_request", 400, "invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise ApiError("err.bad_request", 413, "request body too large")
        if length == 0:
            self._body_consumed = True
            return b""
        data = self.rfile.read(length)
        if data is None:
            data = b""
        if len(data) != length:
            raise ApiError("err.bad_request", 400, "incomplete request body")
        self._body_consumed = True
        return data

    def _drain_unread_body(self) -> None:
        """读掉尚未消费的请求体（有界 + 短超时），避免关闭连接时发送 RST。

        只在提前返回错误响应（413 请求体过大、未认证 POST 等）时调用：
        若内核接收缓冲区仍有未读数据，直接 ``close`` 会触发 TCP RST，客户端
        可能丢弃已写出的错误响应。最多丢弃 ``DRAIN_BODY_LIMIT`` 字节，且单个
        连接最多阻塞 ``DRAIN_BODY_TIMEOUT`` 秒。
        """
        if getattr(self, "_body_consumed", False):
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return
        try:
            length = int(str(raw_length).strip())
        except (TypeError, ValueError):
            return
        if length <= 0:
            return
        remaining = min(length, DRAIN_BODY_LIMIT)
        try:
            self.connection.settimeout(DRAIN_BODY_TIMEOUT)
        except OSError:
            return
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass

    # -- 分发 -----------------------------------------------------------

    def _handle(self, method: str) -> None:
        app: PanelApp = self.server.app
        self._body_consumed = False
        try:
            try:
                req = self._build_request(method)
            except ApiError as exc:
                self._drain_unread_body()
                self._write_response(error_response(exc), close=True)
                return
            except Exception as exc:  # noqa: BLE001
                self._drain_unread_body()
                traceback.print_exception(
                    type(exc), exc, exc.__traceback__, file=sys.stderr
                )
                self._write_response(
                    Response.error("err.internal", 500, "internal server error"),
                    close=True,
                )
                return

            if req.method == "GET" and is_websocket_upgrade(req):
                self._handle_websocket(app, req)
                return

            try:
                resp = self._dispatch(app, req)
            except ApiError as exc:
                self._drain_unread_body()
                resp = error_response(exc)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
                return
            except Exception as exc:  # noqa: BLE001
                self._drain_unread_body()
                resp = self._map_exception(app, exc)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            return

        try:
            self._write_response(resp)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _dispatch(self, app: PanelApp, req: Request) -> Response:
        method = req.method
        path = req.path

        # 静态资源（无需认证）
        if method in ("GET", "HEAD"):
            if path in ("/", "/index.html"):
                return static_response(app, "index.html")
            if path.startswith("/static/"):
                return static_response(app, path[len("/static/"):])

        # API 路由
        if path == "/api" or path.startswith("/api/"):
            match_method = "GET" if method == "HEAD" else method
            route, params = app.router.match(match_method, path)
            if route is None:
                raise ApiError("err.not_found", 404, "not found")
            return self._call_route(app, route, params or {}, req)

        # 未知非 API 路径 → 纯文本 404（无前端 hash 路由回退）
        return Response.text("not found", status=404)

    def _call_route(
        self,
        app: PanelApp,
        route: Route,
        params: Dict[str, str],
        req: Request,
    ) -> Response:
        ctx = Ctx(app, req, params)
        if route.auth:
            session = self._session_from_cookie(app, req)
            if session is not None:
                ctx.session = session
                ctx.user = str(session.get("u", ""))
                ctx.csrf = session.get("csrf")
            else:
                basic_user = app.auth.verify_basic(req.headers.get("authorization"))
                if basic_user:
                    # 仅 Basic Auth：无会话，因此没有 CSRF token。
                    ctx.user = basic_user
                    ctx.session = None
                    ctx.csrf = None
                else:
                    raise ApiError("err.unauthorized", 401, "authentication required")

        if route.csrf and req.method not in ("GET", "HEAD", "OPTIONS"):
            header = req.headers.get("x-csrf-token")
            if not app.auth.verify_csrf(ctx.session, header):
                raise ApiError("err.csrf", 403, "invalid or missing CSRF token")

        result = route.fn(ctx)
        if not isinstance(result, Response):
            raise TypeError(
                "route handler must return Response: "
                f"{route.method} {route.pattern}"
            )
        return result

    def _session_from_cookie(
        self, app: PanelApp, req: Request
    ) -> Optional[Dict[str, Any]]:
        raw_cookie = req.headers.get("cookie")
        if not raw_cookie:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:  # noqa: BLE001 - 畸形 Cookie 视为未登录
            return None
        morsel = jar.get(COOKIE_NAME)
        if morsel is None:
            return None
        return app.auth.verify_cookie(morsel.value)

    def _map_exception(self, app: PanelApp, exc: BaseException) -> Response:
        mapper = getattr(app, "error_mapper", None)
        if callable(mapper):
            try:
                mapped = mapper(exc)
            except Exception:  # noqa: BLE001 - mapper 自身异常不应掩盖原错误
                traceback.print_exc(file=sys.stderr)
                mapped = None
            if isinstance(mapped, ApiError):
                return error_response(mapped)
        traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
        return Response.error("err.internal", 500, "internal server error")

    def _handle_websocket(self, app: PanelApp, req: Request) -> None:
        # 升级连接在处理器返回后一律关闭（不再复用为 HTTP keep-alive）。
        self.close_connection = True
        handlers = getattr(app, "ws_handlers", None) or {}
        ws_fn = handlers.get(req.path)
        if ws_fn is None:
            # 未注册的 WS 路径：握手前返回 404 JSON 并关闭连接。
            self._write_response(
                error_response(ApiError("err.not_found", 404, "not found")),
                close=True,
            )
            return
        try:
            ws_fn(self)
        except ApiError as exc:
            try:
                self._write_response(error_response(exc), close=True)
            except Exception:  # noqa: BLE001
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            traceback.print_exception(
                type(exc), exc, exc.__traceback__, file=sys.stderr
            )
            self.close_connection = True

    # -- 响应写出 -------------------------------------------------------

    def _write_response(self, resp: Response, close: bool = False) -> None:
        body = resp.body
        if body is None:
            body = b""
        if isinstance(body, str):
            body = body.encode("utf-8")
        streaming = not isinstance(body, (bytes, bytearray, memoryview))
        if not streaming:
            body = bytes(body)

        self.send_response(resp.status)
        headers: Dict[str, str] = {
            str(k): ("" if v is None else str(v))
            for k, v in dict(resp.headers or {}).items()
        }
        lower = {k.lower(): k for k in headers}

        if resp.content_type is not None and "content-type" not in lower:
            self.send_header("Content-Type", str(resp.content_type))
        for key, value in headers.items():
            self.send_header(key, value)

        if streaming:
            # 流式：EOF 分帧；不自动加 Content-Length、不 gzip。
            if "connection" not in lower:
                self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            if self.command == "HEAD":
                closer = getattr(body, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        pass
                return
            self._write_streaming_body(body)
            return

        effective_ct = (
            headers[lower["content-type"]]
            if "content-type" in lower
            else resp.content_type
        )
        if (
            "content-encoding" not in lower
            and "content-length" not in lower
            and len(body) > GZIP_MIN_BYTES
            and is_compressible(effective_ct)
            and accepts_gzip(self.headers.get("Accept-Encoding", ""))
        ):
            body = gzip.compress(body, mtime=0)
            self.send_header("Content-Encoding", "gzip")
            if "vary" not in lower:
                self.send_header("Vary", "Accept-Encoding")

        if "content-length" not in lower:
            self.send_header("Content-Length", str(len(body)))
        if close:
            if "connection" not in lower:
                self.send_header("Connection", "close")
            self.close_connection = True

        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _write_streaming_body(self, body: Iterable[bytes]) -> None:
        try:
            for chunk in body:
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                elif isinstance(chunk, (bytearray, memoryview)):
                    chunk = bytes(chunk)
                elif not isinstance(chunk, bytes):
                    raise TypeError("streaming response chunks must be bytes or str")
                if chunk:
                    self.wfile.write(chunk)
            try:
                self.wfile.flush()
            except (OSError, ValueError):
                pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:  # noqa: BLE001 - 响应头已发出，只能记录并断开
            traceback.print_exc(file=sys.stderr)
        finally:
            closer = getattr(body, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass
            self.close_connection = True


class PanelHTTPServer(ThreadingHTTPServer):
    """多线程 HTTP 服务器；``app`` 为 ``PanelApp`` 实例。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], app: PanelApp) -> None:
        self.app = app
        super().__init__(server_address, Handler)

    def server_close(self) -> None:
        """关闭监听套接字，并停止 ``app.sampler`` 后台采样线程（幂等）。"""
        try:
            super().server_close()
        finally:
            sampler = getattr(getattr(self, "app", None), "sampler", None)
            stop = getattr(sampler, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # noqa: BLE001 - 采样器停止失败不应影响关闭
                    pass


def serve(
    app: PanelApp,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> PanelHTTPServer:
    """启动 HTTP 服务并阻塞直到 Ctrl+C；返回已关闭的服务器实例。"""
    bind_host = host if host is not None else str(app.config.get("host") or "0.0.0.0")
    bind_port = int(port if port is not None else app.config.get("port", 8098))
    server = PanelHTTPServer((bind_host, bind_port), app)
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host
    print(
        f"Ayane Panel {VERSION} 已启动: http://{display_host}:{actual_port} "
        f"(监听 {bind_host}:{actual_port})",
        flush=True,
    )
    print("按 Ctrl+C 停止服务。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止 Ayane Panel…", flush=True)
    finally:
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    return server


__all__ = [
    "ApiError",
    "Ctx",
    "GZIP_MIN_BYTES",
    "Handler",
    "Headers",
    "MAX_BODY_BYTES",
    "MIME_TYPES",
    "PanelApp",
    "PanelHTTPServer",
    "Request",
    "Response",
    "Route",
    "Router",
    "STATIC_ROOT",
    "accepts_gzip",
    "build_app",
    "error_response",
    "is_compressible",
    "is_websocket_upgrade",
    "load_or_create_secret",
    "mime_type",
    "parse_query",
    "resolve_data_dir",
    "resolve_static_path",
    "serve",
    "split_target",
    "static_response",
]
