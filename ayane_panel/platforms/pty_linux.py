"""Linux 终端会话：``os.forkpty()`` + 交互式 shell（PTY）。

会话接口（与 ``pty_windows`` 一致）：
``read(timeout=0.1) -> bytes|None``（None 暂无数据；``b""`` 会话结束）、
``write(bytes)``、``resize(cols, rows)``、``close()``、``exit_code -> int|None``、
``mode -> str``。列/行夹取到 2..500。

实现要点
--------
- ``os.forkpty()`` 创建伪终端并 fork；子进程立即 ``execve`` 用户 ``$SHELL``
  （缺省/不可执行时回退 ``/bin/bash``、``/bin/sh``），环境设
  ``TERM=xterm-256color``、``LANG=C.UTF-8``；
- 父进程拿到 master fd 后立即设非阻塞并用 ``TIOCSWINSZ`` 同步初始列/行
  （``struct.pack("HHHH", rows, cols, 0, 0)``）；``resize`` 同样 ioctl（内核会
  向前台进程组发 SIGWINCH）；
- ``read`` 用 ``select`` 等可读 + ``os.read``，``timeout=0`` 时立即返回；
- ``close``：关闭 master fd（内核向控制终端前台进程组发 SIGHUP），再依次
  SIGHUP → SIGTERM → SIGKILL 确保 shell 退出并 ``waitpid`` 回收，避免僵尸进程。

本模块仅在 Linux 上由 ``LinuxBackend.spawn_terminal`` 导入（依赖 fcntl/termios）。
"""

from __future__ import annotations

import fcntl
import os
import select
import signal
import struct
import termios
import threading
import time
import warnings
from typing import Any, List, Optional, Tuple

from .base import OpsError, Unsupported

MIN_DIM = 2
MAX_DIM = 500
DEFAULT_COLS = 80
DEFAULT_ROWS = 24

READ_CHUNK = 65536


def _to_dim(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        dim = value
    elif isinstance(value, float) and value.is_integer():
        dim = int(value)
    elif isinstance(value, str):
        try:
            dim = int(value.strip())
        except ValueError:
            return default
    else:
        return default
    if dim < MIN_DIM:
        return MIN_DIM
    if dim > MAX_DIM:
        return MAX_DIM
    return dim


def clamp_size(
    cols: Any = DEFAULT_COLS,
    rows: Any = DEFAULT_ROWS,
    default_cols: int = DEFAULT_COLS,
    default_rows: int = DEFAULT_ROWS,
) -> Tuple[int, int]:
    """把列/行夹取到 ``MIN_DIM..MAX_DIM``；非法值回退默认值。"""
    return _to_dim(cols, default_cols), _to_dim(rows, default_rows)


def _resolve_shell() -> str:
    """选择交互式 shell：``$SHELL``（绝对路径且可执行）→ /bin/bash → /bin/sh。"""
    candidates: List[str] = []
    env_shell = (os.environ.get("SHELL") or "").strip()
    if env_shell:
        candidates.append(env_shell)
    candidates.extend(["/bin/bash", "/bin/sh"])
    for path in candidates:
        if (
            path
            and os.path.isabs(path)
            and os.path.isfile(path)
            and os.access(path, os.X_OK)
        ):
            return path
    raise Unsupported("no interactive shell found ($SHELL, /bin/bash, /bin/sh)")


class LinuxPtySession:
    """Linux PTY 终端会话（``mode="pty"``）。"""

    mode = "pty"

    def __init__(
        self, cols: int = DEFAULT_COLS, rows: int = DEFAULT_ROWS
    ) -> None:
        cols, rows = clamp_size(cols, rows)
        self._cols, self._rows = cols, rows
        self._fd: int = -1
        self._pid: Optional[int] = None
        self._exit_code: Optional[int] = None
        self._eof = False
        self._closed = False
        self._lock = threading.Lock()

        shell_path = _resolve_shell()
        if not hasattr(os, "forkpty"):
            raise Unsupported("os.forkpty is not available on this platform")

        # 在 fork 之前准备好 argv/env，子进程只做 execve（多线程环境下最安全）。
        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        env["LANG"] = "C.UTF-8"
        # 覆盖继承的 LC_ALL/LC_CTYPE，避免用户会话的 locale 设置盖过 LANG
        # 导致终端输出非 UTF-8。
        env["LC_ALL"] = "C.UTF-8"
        env["LC_CTYPE"] = "C.UTF-8"
        argv = [shell_path]

        try:
            # 面板是多线程服务；Python 3.12+ 会对多线程下 fork/forkpty 发出
            # DeprecationWarning。子进程仅立即 execve（不触碰 Python 锁），
            # 这是终端服务的标准用法，屏蔽该提示避免刷日志。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid, fd = os.forkpty()
        except OSError as exc:
            raise OpsError(f"forkpty failed: {exc}") from exc
        if pid == 0:
            # 子进程：exec 交互式 shell（不返回）。失败则以 127 退出。
            try:
                os.execve(shell_path, argv, env)
            except BaseException:  # noqa: BLE001
                os._exit(127)
        if pid < 0 or fd < 0:
            raise OpsError("forkpty failed")
        self._pid = int(pid)
        self._fd = int(fd)
        try:
            os.set_blocking(self._fd, False)
            self._set_winsize(cols, rows)
        except OSError as exc:
            self.close()
            raise OpsError(f"failed to initialize pty: {exc}") from exc

    # -- 内部辅助 -------------------------------------------------------

    def _set_winsize(self, cols: int, rows: int) -> None:
        if self._fd < 0:
            return
        # struct winsize { ws_row, ws_col, ws_xpixel, ws_ypixel }
        fcntl.ioctl(
            self._fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)
        )

    def _store_status(self, status: int) -> None:
        if os.WIFEXITED(status):
            self._exit_code = int(os.WEXITSTATUS(status))
        elif os.WIFSIGNALED(status):
            self._exit_code = -int(os.WTERMSIG(status))
        else:
            self._exit_code = -1

    def _reap_nowait(self) -> Optional[int]:
        """非阻塞回收子进程；返回退出码（未退出返回 None）。"""
        pid = self._pid
        if pid is None:
            return self._exit_code
        try:
            wpid, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            self._pid = None
            return self._exit_code
        except OSError:
            return None
        if wpid == pid:
            self._pid = None
            self._store_status(status)
            return self._exit_code
        return None

    def _wait_pid(self, pid: int, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                wpid, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                self._pid = None
                return True
            except OSError:
                return False
            if wpid == pid:
                self._pid = None
                self._store_status(status)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    # -- 会话接口 -------------------------------------------------------

    def read(self, timeout: float = 0.1) -> Optional[bytes]:
        """读取 PTY 输出；None=暂无数据，``b""``=会话结束（EOF）。"""
        try:
            wait = max(0.0, float(timeout))
        except (TypeError, ValueError):
            wait = 0.1
        if self._eof or self._fd < 0:
            return b""
        deadline = time.monotonic() + wait
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                ready, _, _ = select.select([self._fd], [], [], remaining)
            except (OSError, ValueError):
                self._eof = True
                self._reap_nowait()
                return b""
            if not ready:
                return None
            try:
                data = os.read(self._fd, READ_CHUNK)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return None
                continue
            except OSError:
                # Linux 上从端关闭后 master 读返回 EIO：视为 EOF
                data = b""
            if not data:
                self._eof = True
                self._reap_nowait()
                return b""
            return data

    def write(self, data: bytes) -> None:
        if self._closed or self._fd < 0:
            raise OSError("terminal session is closed")
        payload = bytes(data)
        if not payload:
            return
        view = memoryview(payload)
        offset = 0
        deadline = time.monotonic() + 5.0
        while offset < len(payload):
            try:
                written = os.write(self._fd, view[offset:])
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OSError("terminal write timed out")
                try:
                    select.select([], [self._fd], [], 0.2)
                except (OSError, ValueError) as exc:
                    raise OSError("terminal session is closed") from exc
                continue
            except OSError as exc:
                raise OSError(f"terminal write failed: {exc}") from exc
            if written <= 0:
                raise OSError("terminal write failed")
            offset += written

    def resize(self, cols: int, rows: int) -> None:
        if self._closed or self._fd < 0:
            return
        cols, rows = clamp_size(cols, rows)
        try:
            self._set_winsize(cols, rows)
        except OSError as exc:
            raise OSError(f"failed to resize terminal: {exc}") from exc
        self._cols, self._rows = cols, rows

    @property
    def exit_code(self) -> Optional[int]:
        if self._exit_code is None:
            self._reap_nowait()
        return self._exit_code

    def close(self) -> None:
        """关闭 master fd 并确保子进程退出、被回收（幂等）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._eof = True
        fd = self._fd
        self._fd = -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        pid = self._pid
        if pid is None:
            return
        # 关闭 master 后内核向控制终端前台进程组发 SIGHUP；再显式终止 shell。
        try:
            os.kill(pid, signal.SIGHUP)
        except OSError:
            pass
        if self._wait_pid(pid, 0.3):
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        if self._wait_pid(pid, 0.5):
            return
        sig_kill = getattr(signal, "SIGKILL", signal.SIGTERM)
        try:
            os.kill(pid, sig_kill)
        except OSError:
            pass
        self._wait_pid(pid, 1.0)


__all__ = [
    "DEFAULT_COLS",
    "DEFAULT_ROWS",
    "MAX_DIM",
    "MIN_DIM",
    "LinuxPtySession",
    "clamp_size",
]
