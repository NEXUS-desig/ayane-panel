"""平台探测：按 ``sys.platform`` 选择 ``linux`` / ``windows`` 后端。

``sys.platform`` 分支仅允许出现在 ``ayane_panel/platforms/`` 包内。
"""

from __future__ import annotations

import sys

from .base import Backend, Unsupported


def get_backend() -> Backend:
    """返回当前平台的 :class:`Backend` 实现。

    - Linux → :class:`ayane_panel.platforms.linux.LinuxBackend`
    - Windows（含 cygwin）→ :class:`ayane_panel.platforms.windows.WindowsBackend`
    - 其它平台 → :class:`Unsupported`
    """
    if sys.platform.startswith("linux"):
        from .linux import LinuxBackend

        return LinuxBackend()
    if sys.platform.startswith("win") or sys.platform == "cygwin":
        from .windows import WindowsBackend

        return WindowsBackend()
    raise Unsupported(f"unsupported platform: {sys.platform}")


__all__ = ["get_backend"]
