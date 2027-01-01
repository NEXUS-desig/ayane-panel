"""Ayane Panel HTTP API 路由注册。

``register_all(router, app)`` 由 ``httpd.build_app`` 调用；各任务在此追加
自己的 API 模块（Task 4+ 修改本文件）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from ..httpd import PanelApp, Router


def register_all(router: "Router", app: "PanelApp") -> None:
    """注册全部 API 路由（按模块顺序）。"""
    from . import auth_api, files_api, net_api, panel_api, settings_api, system_api, terminal_api

    auth_api.register(router, app)
    settings_api.register(router, app)
    system_api.register(router, app)
    files_api.register(router, app)
    net_api.register(router, app)
    terminal_api.register(router, app)
    panel_api.register(router, app)

    from . import apps_api, tasks_api

    apps_api.register(router, app)
    tasks_api.register(router, app)


__all__ = ["register_all"]
