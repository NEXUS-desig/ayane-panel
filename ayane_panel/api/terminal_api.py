"""终端 API：一次性 WebSocket 令牌与 WebSocket 路径注册。

路由 / 钩子：
- ``POST /api/terminal/token``（需登录 + CSRF）→ ``{token, expires_in: 60}``；
  令牌绑定当前登录用户名、单次使用、60 秒过期（``app.terminal_tokens``）。
- ``WS   /api/terminal/ws``：不经 ``Router``，由 ``httpd.Handler`` 的升级分支
  在 ``app.ws_handlers["/api/terminal/ws"]`` 查找到 :func:`terminal.serve_terminal`
  后调用；query 参数 ``token``（必填）、``cols``/``rows``（默认 80×24，夹取
  2..500）。令牌无效/过期/重复/绑定不匹配在握手前返回 HTTP 401 JSON。
"""

from __future__ import annotations

from typing import Any

from ..httpd import Ctx, Response, Router
from ..terminal import TokenStore, serve_terminal

WS_PATH = "/api/terminal/ws"


def _store(app: Any) -> TokenStore:
    """取得（必要时初始化）``app.terminal_tokens``（鸭子类型，允许测试替换）。"""
    store = getattr(app, "terminal_tokens", None)
    if store is None or not callable(getattr(store, "issue", None)) or not callable(
        getattr(store, "consume", None)
    ):
        store = TokenStore()
        app.terminal_tokens = store
    return store


def token(ctx: Ctx) -> Response:
    """签发一次性终端令牌（需登录 + CSRF，由路由默认认证强制）。"""
    store = _store(ctx.app)
    value = store.issue(ctx.user or "")
    return Response.ok({"token": value, "expires_in": int(store.ttl)})


def register(router: Router, app: Any) -> None:
    """注册令牌路由与 WebSocket 路径处理器；注入 ``terminal_shell`` 配置。"""
    existing = getattr(app, "terminal_tokens", None)
    if existing is None or not callable(getattr(existing, "issue", None)):
        app.terminal_tokens = TokenStore()
    if getattr(app, "ws_handlers", None) is None:
        app.ws_handlers = {}
    app.ws_handlers[WS_PATH] = serve_terminal

    # 可选配置 terminal_shell（如 "cmd.exe"）注入后端（Windows 的 ConPTY/管道
    # 会话使用；Linux 固定 $SHELL）。缺省/空串时沿用平台默认 shell。
    backend = getattr(app, "backend", None)
    if backend is not None and hasattr(backend, "terminal_shell"):
        config = getattr(app, "config", None)
        if isinstance(config, dict):
            backend.terminal_shell = str(config.get("terminal_shell") or "")

    router.add("POST", "/api/terminal/token", token)


__all__ = ["WS_PATH", "register", "token"]
