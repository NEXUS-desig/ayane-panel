"""Windows 终端会话：ConPTY（ctypes）优先，失败回退 PowerShell 管道。

会话接口（与 ``pty_linux.LinuxPtySession`` 一致）：
``read(timeout=0.1) -> bytes|None``（None 暂无数据；``b""`` 会话结束）、
``write(bytes)``、``resize(cols, rows)``、``close()``、``exit_code -> int|None``、
``mode -> str``。列/行夹取到 2..500。

ConPTY（``ConPtySession``，``mode="conpty"``，Win10 1809+）
---------------------------------------------------------
1. ``CreatePipe`` ×2（默认不可继承）：输入管道（子进程读 ``in_read``，我们写
   ``in_write``）、输出管道（子进程写 ``out_write``，我们读 ``out_read``）；
2. ``CreatePseudoConsole(size, in_read, out_write, 0, &hpc)``；成功后
   ``in_read``/``out_write`` 已被伪控制台复制，立即关闭；
3. ``STARTUPINFOEXW`` + ``PROC_THREAD_ATTRIBUTE_PSEUDO_CONSOLE`` 属性，
   ``CreateProcessW`` 启动 ``powershell.exe -NoLogo``（或配置 ``terminal_shell``，
   如 ``cmd.exe``），``EXTENDED_STARTUPINFO_PRESENT``；
4. 读线程循环 ``ReadFile(out_read)`` → ``queue.Queue``（``read(timeout)`` 取队列；
   读完/管道断开后放入 EOF 哨兵，返回 ``b""``）；
5. ``resize`` 调 ``ResizePseudoConsole``；
6. ``close``：关闭输入写端 → 若子进程仍在运行则 ``TerminateProcess`` 并等待 →
   ``ClosePseudoConsole``（关闭输出管道写端，读线程随之收到 EOF）→ join 读线程
   → 关闭剩余句柄。所有句柄以 ``ctypes.c_void_p``（64 位安全）表示，避免泄漏。

任何 ctypes / ConPTY 初始化失败（旧系统没有 ``CreatePseudoConsole`` 等）都会在
``__init__`` 中清理已创建的资源并抛出异常，由 ``WindowsBackend.spawn_terminal``
回退到 :class:`PipeTerminal`。

管道回退（``PipeTerminal``，``mode="pipe"``）
-------------------------------------------
``subprocess.Popen(["powershell.exe","-NoLogo","-NoProfile","-Command","-"],
stdin=PIPE, stdout=PIPE, stderr=STDOUT)``：读线程把 stdout 分块放进队列，逐行写
stdin；仅适合逐行命令，不支持全屏交互程序/VT 控制序列（前端据 ``mode`` 提示）。
"""

from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import threading
from typing import Any, List, Optional, Tuple

from .base import OpsError

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MIN_DIM = 2
MAX_DIM = 500
DEFAULT_COLS = 80
DEFAULT_ROWS = 24

#: ConPTY 默认启动命令（可用配置 ``terminal_shell`` 覆盖，如 ``cmd.exe``）。
CONPTY_DEFAULT_SHELL = "powershell.exe -NoLogo"
#: 管道回退默认命令（PowerShell 从标准输入逐行读取脚本）。
PIPE_DEFAULT_ARGV: Tuple[str, ...] = (
    "powershell.exe",
    "-NoLogo",
    "-NoProfile",
    "-Command",
    "-",
)

READ_CHUNK = 8192
QUEUE_MAX = 4096
_EOF = object()

PROC_THREAD_ATTRIBUTE_PSEUDO_CONSOLE = 0x00020016
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
#: 不设置 STARTF_USESTDHANDLES 时子进程会继承父进程的标准句柄（面板服务的
#: stdout / 日志文件等），输出不会进入 ConPTY 输出管道；置位且句柄为 NULL 时
#: 由伪控制台为子进程接上 ConPTY 的标准输入/输出。
STARTF_USESTDHANDLES = 0x00000100
WAIT_OBJECT_0 = 0x00000000

# 句柄值为 64 位指针，统一使用 c_void_p 传参/存储（int 互转）。
_HANDLE = ctypes.c_void_p
_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int
_HRESULT = ctypes.c_long
_SIZE_T = ctypes.c_size_t


def _last_error() -> int:
    getter = getattr(ctypes, "get_last_error", None)
    try:
        return int(getter()) if callable(getter) else 0
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------------------
# 尺寸夹取
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# ctypes 结构体与 API 加载
# ---------------------------------------------------------------------------


class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", _DWORD),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", _DWORD),
        ("dwY", _DWORD),
        ("dwXSize", _DWORD),
        ("dwYSize", _DWORD),
        ("dwXCountChars", _DWORD),
        ("dwYCountChars", _DWORD),
        ("dwFillAttribute", _DWORD),
        ("dwFlags", _DWORD),
        ("wShowWindow", ctypes.c_uint16),
        ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", _DWORD),
        ("dwThreadId", _DWORD),
    ]


class _ConPtyUnavailable(Exception):
    """当前系统/环境不支持所需 ConPTY API。"""


class _WinApis:
    """已配置签名（argtypes/restype）的 kernel32 函数集合。"""

    def __init__(self, kernel32: Any) -> None:
        self.k32 = kernel32


_apis: Optional[_WinApis] = None
_apis_lock = threading.Lock()


def _load_apis() -> _WinApis:
    """加载并配置 kernel32 ConPTY/进程 API（幂等、线程安全）。"""
    global _apis
    with _apis_lock:
        if _apis is not None:
            return _apis
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            raise _ConPtyUnavailable("ctypes.WinDLL is not available on this platform")
        try:
            k32 = win_dll("kernel32", use_last_error=True)
        except Exception as exc:  # noqa: BLE001
            raise _ConPtyUnavailable(f"failed to load kernel32: {exc}") from exc
        required = (
            "CreatePipe",
            "CreatePseudoConsole",
            "ResizePseudoConsole",
            "ClosePseudoConsole",
            "InitializeProcThreadAttributeList",
            "UpdateProcThreadAttribute",
            "DeleteProcThreadAttributeList",
            "CreateProcessW",
            "ReadFile",
            "WriteFile",
            "CloseHandle",
            "TerminateProcess",
            "WaitForSingleObject",
            "GetExitCodeProcess",
        )
        missing = [name for name in required if not hasattr(k32, name)]
        if missing:
            raise _ConPtyUnavailable(
                "required kernel32 APIs are not available: " + ", ".join(missing)
            )
        try:
            k32.CreatePipe.argtypes = [
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_void_p,
                _DWORD,
            ]
            k32.CreatePipe.restype = _BOOL
            k32.CreatePseudoConsole.argtypes = [
                _COORD,
                ctypes.c_void_p,
                ctypes.c_void_p,
                _DWORD,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            k32.CreatePseudoConsole.restype = _HRESULT
            k32.ResizePseudoConsole.argtypes = [ctypes.c_void_p, _COORD]
            k32.ResizePseudoConsole.restype = _HRESULT
            k32.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
            k32.ClosePseudoConsole.restype = None
            k32.InitializeProcThreadAttributeList.argtypes = [
                ctypes.c_void_p,
                _DWORD,
                _DWORD,
                ctypes.POINTER(_SIZE_T),
            ]
            k32.InitializeProcThreadAttributeList.restype = _BOOL
            k32.UpdateProcThreadAttribute.argtypes = [
                ctypes.c_void_p,
                _DWORD,
                _SIZE_T,
                ctypes.c_void_p,
                _SIZE_T,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            k32.UpdateProcThreadAttribute.restype = _BOOL
            k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
            k32.DeleteProcThreadAttributeList.restype = None
            k32.CreateProcessW.argtypes = [
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                _BOOL,
                _DWORD,
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_void_p,
                ctypes.POINTER(_PROCESS_INFORMATION),
            ]
            k32.CreateProcessW.restype = _BOOL
            k32.ReadFile.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                _DWORD,
                ctypes.POINTER(_DWORD),
                ctypes.c_void_p,
            ]
            k32.ReadFile.restype = _BOOL
            k32.WriteFile.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                _DWORD,
                ctypes.POINTER(_DWORD),
                ctypes.c_void_p,
            ]
            k32.WriteFile.restype = _BOOL
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = _BOOL
            k32.TerminateProcess.argtypes = [ctypes.c_void_p, _DWORD]
            k32.TerminateProcess.restype = _BOOL
            k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, _DWORD]
            k32.WaitForSingleObject.restype = _DWORD
            k32.GetExitCodeProcess.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_DWORD),
            ]
            k32.GetExitCodeProcess.restype = _BOOL
        except Exception as exc:  # noqa: BLE001
            raise _ConPtyUnavailable(f"failed to configure kernel32 APIs: {exc}") from exc
        _apis = _WinApis(k32)
        return _apis


def _queue_put(q: "queue.Queue[Any]", item: Any) -> None:
    """向有界队列写入；队列满时丢弃最旧元素腾出空间（防止输出洪泛 OOM）。"""
    try:
        q.put_nowait(item)
        return
    except queue.Full:
        pass
    try:
        q.get_nowait()
    except queue.Empty:
        pass
    try:
        q.put_nowait(item)
    except queue.Full:
        pass


def _queue_put_eof(q: "queue.Queue[Any]") -> None:
    for _ in range(10):
        try:
            q.put(_EOF, timeout=0.2)
            return
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass


# ---------------------------------------------------------------------------
# ConPTY 会话
# ---------------------------------------------------------------------------


class ConPtySession:
    """Windows ConPTY 终端会话（``mode="conpty"``）。"""

    mode = "conpty"

    def __init__(self, cols: int = DEFAULT_COLS, rows: int = DEFAULT_ROWS, shell: str = "") -> None:
        cols, rows = clamp_size(cols, rows)
        self._cols, self._rows = cols, rows
        self._shell = str(shell or "").strip() or CONPTY_DEFAULT_SHELL
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=QUEUE_MAX)
        self._eof = False
        self._closed = False
        self._exit_code: Optional[int] = None
        self._hpc: Optional[int] = None
        self._in_write: Optional[int] = None
        self._out_read: Optional[int] = None
        self._hprocess: Optional[int] = None
        self._reader: Optional[threading.Thread] = None
        self._close_lock = threading.Lock()
        # 伪控制台句柄锁：串行化 ResizePseudoConsole 与 ClosePseudoConsole，
        # 避免 resize 线程在 close 关闭 HPCON 的同时使用已关闭句柄。
        self._pseudo_lock = threading.Lock()
        # 写端句柄延迟关闭状态：写线程阻塞在 WriteFile 时，close() 不在
        # CloseHandle 上等待（可能达 ~1s），由写线程返回后自行关闭输入写端。
        self._state_lock = threading.Lock()
        self._active_writes = 0
        self._deferred_in_write: Optional[int] = None
        self._apis = _load_apis()
        try:
            self._start(cols, rows)
        except Exception:
            self._cleanup_partial()
            raise

    # -- 启动 -----------------------------------------------------------

    def _start(self, cols: int, rows: int) -> None:
        k32 = self._apis.k32
        in_read = ctypes.c_void_p()
        in_write = ctypes.c_void_p()
        out_read = ctypes.c_void_p()
        out_write = ctypes.c_void_p()
        if not k32.CreatePipe(
            ctypes.byref(in_read), ctypes.byref(in_write), None, 0
        ):
            raise OSError(f"CreatePipe(input) failed (winerror {_last_error()})")
        if not k32.CreatePipe(
            ctypes.byref(out_read), ctypes.byref(out_write), None, 0
        ):
            for handle in (in_read.value, in_write.value):
                if handle:
                    k32.CloseHandle(handle)
            raise OSError(f"CreatePipe(output) failed (winerror {_last_error()})")
        in_read_v = in_read.value
        in_write_v = in_write.value
        out_read_v = out_read.value
        out_write_v = out_write.value
        if not (in_read_v and in_write_v and out_read_v and out_write_v):
            for handle in (in_read_v, in_write_v, out_read_v, out_write_v):
                if handle:
                    k32.CloseHandle(handle)
            raise OSError("CreatePipe returned an invalid handle")

        hpc = ctypes.c_void_p()
        hr = int(
            k32.CreatePseudoConsole(
                _COORD(cols, rows), in_read_v, out_write_v, 0, ctypes.byref(hpc)
            )
        )
        # 伪控制台已复制输入读端 / 输出写端，无论成败都立即关闭这两个端。
        k32.CloseHandle(in_read_v)
        k32.CloseHandle(out_write_v)
        if hr != 0 or not hpc.value:
            k32.CloseHandle(in_write_v)
            k32.CloseHandle(out_read_v)
            raise OSError(
                f"CreatePseudoConsole failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})"
            )
        self._hpc = int(hpc.value)
        self._in_write = int(in_write_v)
        self._out_read = int(out_read_v)

        # STARTUPINFOEXW + 伪控制台属性
        attr_size = _SIZE_T(0)
        k32.InitializeProcThreadAttributeList(
            None, 1, 0, ctypes.byref(attr_size)
        )
        if attr_size.value <= 0:
            raise OSError(
                f"InitializeProcThreadAttributeList(size) failed "
                f"(winerror {_last_error()})"
            )
        attr_buf = ctypes.create_string_buffer(int(attr_size.value))
        if not k32.InitializeProcThreadAttributeList(
            attr_buf, 1, 0, ctypes.byref(attr_size)
        ):
            raise OSError(
                f"InitializeProcThreadAttributeList failed "
                f"(winerror {_last_error()})"
            )
        try:
            # 注意：PROC_THREAD_ATTRIBUTE_PSEUDO_CONSOLE 的 lpValue 就是 HPCON
            # 句柄值本身（Windows Terminal / 官方示例传 hPC 而非 &hPC）。
            if not k32.UpdateProcThreadAttribute(
                attr_buf,
                0,
                PROC_THREAD_ATTRIBUTE_PSEUDO_CONSOLE,
                ctypes.c_void_p(self._hpc),
                ctypes.sizeof(ctypes.c_void_p),
                None,
                None,
            ):
                raise OSError(
                    f"UpdateProcThreadAttribute failed (winerror {_last_error()})"
                )
            si_ex = _STARTUPINFOEXW()
            si_ex.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
            si_ex.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si_ex.StartupInfo.hStdInput = None
            si_ex.StartupInfo.hStdOutput = None
            si_ex.StartupInfo.hStdError = None
            si_ex.lpAttributeList = ctypes.addressof(attr_buf)
            pi = _PROCESS_INFORMATION()
            cmdline = self._shell
            cmd_buf = ctypes.create_unicode_buffer(cmdline)
            ok = k32.CreateProcessW(
                None,
                cmd_buf,
                None,
                None,
                False,  # 不继承父进程句柄；标准句柄由伪控制台提供
                EXTENDED_STARTUPINFO_PRESENT,
                None,
                None,
                ctypes.byref(si_ex),
                ctypes.byref(pi),
            )
            if not ok or not pi.hProcess:
                raise OSError(
                    f"CreateProcessW failed for {cmdline!r} "
                    f"(winerror {_last_error()})"
                )
            self._hprocess = int(pi.hProcess)
            if pi.hThread:
                k32.CloseHandle(pi.hThread)
        finally:
            k32.DeleteProcThreadAttributeList(attr_buf)

        self._reader = threading.Thread(
            target=self._reader_loop, name="ayane-conpty-reader", daemon=True
        )
        self._reader.start()

    def _cleanup_partial(self) -> None:
        """初始化失败时清理已创建的句柄/伪控制台/子进程（幂等）。"""
        apis = getattr(self, "_apis", None)
        if apis is None:
            return
        k32 = apis.k32
        hproc = self._hprocess
        self._hprocess = None
        if hproc:
            try:
                if k32.WaitForSingleObject(hproc, 0) != WAIT_OBJECT_0:
                    k32.TerminateProcess(hproc, 1)
                    k32.WaitForSingleObject(hproc, 500)
                k32.CloseHandle(hproc)
            except Exception:  # noqa: BLE001
                pass
        hpc = self._hpc
        self._hpc = None
        if hpc:
            try:
                k32.ClosePseudoConsole(hpc)
            except Exception:  # noqa: BLE001
                pass
        for attr in ("_in_write", "_out_read"):
            handle = getattr(self, attr)
            setattr(self, attr, None)
            if handle:
                try:
                    k32.CloseHandle(handle)
                except Exception:  # noqa: BLE001
                    pass
        self._eof = True
        self._closed = True

    # -- 输出读线程 -----------------------------------------------------

    def _reader_loop(self) -> None:
        k32 = self._apis.k32
        out_read = self._out_read
        buf = ctypes.create_string_buffer(READ_CHUNK)
        nread = _DWORD(0)
        try:
            while True:
                ok = k32.ReadFile(
                    out_read, buf, READ_CHUNK, ctypes.byref(nread), None
                )
                if not ok:
                    break
                count = int(nread.value)
                if count <= 0:
                    break
                _queue_put(self._queue, bytes(buf.raw[:count]))
        except Exception:  # noqa: BLE001 - 读线程任何异常都视为 EOF
            pass
        finally:
            self._eof = True
            _queue_put_eof(self._queue)
            # 输出读端句柄由读线程负责关闭：close() 不必等 ReadFile 返回
            # （ClosePseudoConsole 后 conhost 退出可能滞后 ~1s）即可返回。
            out_read = None
            with self._state_lock:
                out_read = self._out_read
                self._out_read = None
            if out_read:
                try:
                    k32.CloseHandle(out_read)
                except Exception:  # noqa: BLE001
                    pass

    # -- 会话接口 -------------------------------------------------------

    def _release_pseudoconsole(self) -> None:
        """关闭伪控制台（幂等；与 resize 串行化）。

        ConPTY 在子进程退出后不会自动关闭输出写端：``ReadFile`` 会一直阻塞，
        读线程收不到 EOF。因此子进程一退出（或 ``close()``）就关闭伪控制台，
        让输出管道产生 EOF；已写入管道的缓冲数据仍会被读线程按序读完。
        """
        with self._pseudo_lock:
            hpc = self._hpc
            self._hpc = None
            if hpc:
                try:
                    self._apis.k32.ClosePseudoConsole(hpc)
                except Exception:  # noqa: BLE001
                    pass

    def read(self, timeout: float = 0.1) -> Optional[bytes]:
        """从输出队列读取一块数据；None=暂无数据，``b""``=会话结束。"""
        try:
            wait = max(0.0, float(timeout))
        except (TypeError, ValueError):
            wait = 0.1
        if self._exit_code is None and self._hprocess:
            self._poll_exit()
        if self._exit_code is not None and self._hpc is not None:
            # 子进程已退出：结束伪控制台，使输出管道在剩余数据读完后给出 EOF。
            self._release_pseudoconsole()
        if self._eof and self._queue.empty():
            return b""
        try:
            if wait <= 0:
                item = self._queue.get_nowait()
            else:
                item = self._queue.get(timeout=wait)
        except queue.Empty:
            return b"" if self._eof else None
        if item is _EOF:
            self._eof = True
            return b""
        return item

    def write(self, data: bytes) -> None:
        """把输入写入伪控制台输入管道（阻塞直到写完或管道断开）。

        线程安全（``_active_writes`` 计数）：``close()`` 若发现写仍在进行，
        会把输入写端句柄延迟到写线程返回后由此处关闭（见 :meth:`close`）。
        """
        payload = bytes(data)
        if not payload:
            return
        with self._state_lock:
            handle = self._in_write
            if self._closed or not handle:
                raise OSError("terminal session is closed")
            self._active_writes += 1
        k32 = self._apis.k32
        try:
            offset = 0
            while offset < len(payload):
                chunk = payload[offset:]
                buf = (ctypes.c_char * len(chunk)).from_buffer_copy(chunk)
                written = _DWORD(0)
                ok = k32.WriteFile(
                    handle, buf, len(chunk), ctypes.byref(written), None
                )
                if not ok:
                    raise OSError(f"WriteFile failed (winerror {_last_error()})")
                count = int(written.value)
                if count <= 0:
                    raise OSError("WriteFile wrote 0 bytes")
                offset += count
        finally:
            deferred = None
            with self._state_lock:
                self._active_writes -= 1
                if self._active_writes == 0 and self._deferred_in_write is not None:
                    deferred = self._deferred_in_write
                    self._deferred_in_write = None
            if deferred:
                try:
                    k32.CloseHandle(deferred)
                except Exception:  # noqa: BLE001
                    pass

    def resize(self, cols: int, rows: int) -> None:
        if self._closed:
            return
        cols, rows = clamp_size(cols, rows)
        with self._pseudo_lock:
            hpc = self._hpc
            if self._closed or not hpc:
                return
            hr = int(
                self._apis.k32.ResizePseudoConsole(hpc, _COORD(cols, rows))
            )
        if hr < 0:
            raise OSError(
                f"ResizePseudoConsole failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})"
            )
        self._cols, self._rows = cols, rows

    def _poll_exit(self) -> None:
        if self._exit_code is not None or not self._hprocess:
            return
        try:
            k32 = self._apis.k32
            if k32.WaitForSingleObject(self._hprocess, 0) == WAIT_OBJECT_0:
                code = _DWORD(0)
                if k32.GetExitCodeProcess(self._hprocess, ctypes.byref(code)):
                    self._exit_code = int(code.value)
        except Exception:  # noqa: BLE001
            pass

    @property
    def exit_code(self) -> Optional[int]:
        self._poll_exit()
        return self._exit_code

    def close(self) -> None:
        """结束子进程、关闭伪控制台与所有句柄（幂等，及时返回不挂起）。

        顺序要点：**先终止子进程并关闭伪控制台，再关闭输入写端**。这样即使
        异步写线程正阻塞在 ``WriteFile(in_write)``（前台程序不读输入），也会
        因子进程/伪控制台结束而立即失败返回，不会让 ``close()`` 或写线程卡住。
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            apis = self._apis
            k32 = apis.k32
        except Exception:  # noqa: BLE001
            return
        # 1) 若子进程仍在运行：终止并等待（最多 1s），先释放其控制台输入读端
        hproc = self._hprocess
        if hproc:
            try:
                if k32.WaitForSingleObject(hproc, 0) != WAIT_OBJECT_0:
                    k32.TerminateProcess(hproc, 1)
                    k32.WaitForSingleObject(hproc, 1000)
                code = _DWORD(0)
                if k32.GetExitCodeProcess(hproc, ctypes.byref(code)):
                    self._exit_code = int(code.value)
            except Exception:  # noqa: BLE001
                pass
        # 2) 关闭伪控制台：结束 conhost，输出管道写端与输入读端随之关闭
        #    （阻塞中的 ReadFile 收到 EOF；阻塞中的 WriteFile 收到管道断开）。
        self._release_pseudoconsole()
        # 3) 关闭输入写端。若有写线程正阻塞在 WriteFile，不在此 CloseHandle
        #    （Windows 上会等待待决写结束，实测可达 ~1.4s）；改为延迟关闭，
        #    由写线程在 WriteFile 失败返回后自行关闭句柄，close() 立即返回。
        close_now = None
        with self._state_lock:
            in_write = self._in_write
            self._in_write = None
            if in_write:
                if self._active_writes > 0:
                    self._deferred_in_write = in_write
                else:
                    close_now = in_write
        if close_now:
            try:
                k32.CloseHandle(close_now)
            except Exception:  # noqa: BLE001
                pass
        # 4) 输出读端句柄由读线程在 ReadFile 返回后自行关闭（见 _reader_loop）：
        #    若读线程已结束，_out_read 已由它置 None 并关闭；若仍在收尾，不在此
        #    等待（ClosePseudoConsole 后 conhost 退出可能滞后 ~1s），close() 立即返回。
        #    仅在读线程未启动（不会发生，除初始化失败走 _cleanup_partial）时兜底。
        out_read = None
        with self._state_lock:
            if self._reader is None and self._out_read is not None:
                out_read = self._out_read
                self._out_read = None
        if out_read:
            try:
                k32.CloseHandle(out_read)
            except Exception:  # noqa: BLE001
                pass
        # 5) 关闭进程句柄（读线程不使用句柄）
        if hproc:
            try:
                k32.CloseHandle(hproc)
            except Exception:  # noqa: BLE001
                pass
            self._hprocess = None
        self._eof = True


# ---------------------------------------------------------------------------
# 管道回退会话
# ---------------------------------------------------------------------------


def _pipe_argv(shell: str) -> List[str]:
    """把配置的 ``terminal_shell`` 转为管道模式的 argv（默认 PowerShell）。"""
    text = str(shell or "").strip()
    if not text:
        return list(PIPE_DEFAULT_ARGV)
    if os.path.isfile(text):
        parts = [text]
    else:
        parts = text.split()
    if not parts:
        return list(PIPE_DEFAULT_ARGV)
    name = os.path.basename(parts[0]).lower()
    if name in ("powershell", "powershell.exe", "pwsh", "pwsh.exe") and len(parts) == 1:
        return [parts[0], "-NoLogo", "-NoProfile", "-Command", "-"]
    return parts


class PipeTerminal:
    """ConPTY 不可用时的降级会话：PowerShell 管道（``mode="pipe"``）。

    仅逐行执行命令，无 PTY 语义、无回显、无全屏交互程序支持；前端可根据
    ``ready.mode == "pipe"`` 显示降级提示。
    """

    mode = "pipe"

    def __init__(
        self, cols: int = DEFAULT_COLS, rows: int = DEFAULT_ROWS, shell: str = ""
    ) -> None:
        cols, rows = clamp_size(cols, rows)
        self._cols, self._rows = cols, rows
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=QUEUE_MAX)
        self._eof = False
        self._closed = False
        self._lock = threading.Lock()
        self._argv = _pipe_argv(shell)
        try:
            self._proc = subprocess.Popen(
                self._argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                shell=False,
                bufsize=0,
            )
        except FileNotFoundError as exc:
            raise OpsError(
                f"terminal shell not found: {self._argv[0]!r}"
            ) from exc
        except OSError as exc:
            raise OpsError(
                f"failed to start terminal shell {self._argv[0]!r}: {exc}"
            ) from exc
        self._reader: Optional[threading.Thread] = threading.Thread(
            target=self._reader_loop, name="ayane-pipe-reader", daemon=True
        )
        self._reader.start()

    def _reader_loop(self) -> None:
        stdout = self._proc.stdout
        fd = stdout.fileno() if stdout is not None else -1
        try:
            while fd >= 0:
                try:
                    data = os.read(fd, READ_CHUNK)
                except (OSError, ValueError):
                    break
                if not data:
                    break
                _queue_put(self._queue, data)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._eof = True
            _queue_put_eof(self._queue)

    def read(self, timeout: float = 0.1) -> Optional[bytes]:
        try:
            wait = max(0.0, float(timeout))
        except (TypeError, ValueError):
            wait = 0.1
        if self._eof and self._queue.empty():
            return b""
        try:
            if wait <= 0:
                item = self._queue.get_nowait()
            else:
                item = self._queue.get(timeout=wait)
        except queue.Empty:
            return b"" if self._eof else None
        if item is _EOF:
            self._eof = True
            return b""
        return item

    def write(self, data: bytes) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            raise OSError("terminal session is closed")
        payload = bytes(data)
        if not payload:
            return
        try:
            view = memoryview(payload)
            offset = 0
            while offset < len(payload):
                written = self._proc.stdin.write(view[offset:])
                if written is None:
                    # 有缓冲写入器：整块已接收
                    break
                if written <= 0:
                    raise OSError("terminal write made no progress")
                offset += written
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise OSError(f"failed to write to terminal: {exc}") from exc

    def resize(self, cols: int, rows: int) -> None:
        # 管道模式没有终端尺寸概念，只记录（不报错）。
        cols, rows = clamp_size(cols, rows)
        self._cols, self._rows = cols, rows

    @property
    def exit_code(self) -> Optional[int]:
        proc = self._proc
        if proc is None:
            return None
        try:
            rc = proc.poll()
        except Exception:  # noqa: BLE001
            return None
        return None if rc is None else int(rc)

    def close(self) -> None:
        """结束子进程并关闭句柄（幂等，及时返回不挂起）。

        顺序要点：**先终止子进程再关闭 stdin**。若异步写线程正阻塞在管道写
        （子进程不读 stdin，如在前台 sleep），终止子进程使管道读端关闭，
        阻塞写立即以 BrokenPipe 失败返回；随后关闭 stdin/stdout 不会卡住。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
        proc = self._proc
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        pass
                except OSError:
                    pass
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
        reader = self._reader
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2.0)
        stdout = proc.stdout if proc is not None else None
        if stdout is not None and not (reader is not None and reader.is_alive()):
            try:
                stdout.close()
            except (OSError, ValueError):
                pass
        self._eof = True


__all__ = [
    "CONPTY_DEFAULT_SHELL",
    "PIPE_DEFAULT_ARGV",
    "ConPtySession",
    "PipeTerminal",
    "clamp_size",
]
