"""Windows 平台后端（ctypes 系统指标 + PowerShell 进程/服务/日志）。

指标来源（全部为 ctypes 调用 ``kernel32`` / ``ntdll`` / ``iphlpapi`` / ``shell32``，
不启动子进程）：
- CPU：``GetSystemTimes``（总体）；``NtQuerySystemInformation(8)`` 取每核
  （失败时回退为按 CPU 数量复制总体值）
- 内存/交换：``GlobalMemoryStatusEx``（交换区采用 Windows 提交限制口径：
  ``swap_total = ullTotalPageFile``，``swap_used = ullTotalPageFile - ullAvailPageFile``）
- 运行时长：``GetTickCount64``
- 磁盘用量：``GetLogicalDrives`` + ``GetDriveTypeW`` + ``GetDiskFreeSpaceExW``
  + ``GetVolumeInformationW``
- 网络：``iphlpapi.GetIfTable2``（``MIB_IF_TABLE2`` 第 8 字节起为 1352 字节的
  ``MIB_IF_ROW2`` 数组）；失败时返回 ``{}``，不抛异常
- 磁盘 IO：暂不实现（返回 ``{}``，速率为 0）
- 静态信息：``winreg`` 读系统版本/CPU 型号、``platform``、``GetUserNameW``、
  ``IsUserAnAdmin``

进程 / 服务 / 日志（Task 5，PowerShell 子进程，``shell=False``，参数经
``_ps_quote`` 安全引用：普通字符串单引号转义，含 PowerShell 智能引号
U+2018–U+201F 时改用 UTF-8 Base64 表达式）：
- 进程：``Get-CimInstance Win32_Process``（单次调用，进程列表缓存
  ``PROCESS_CACHE_TTL`` 秒并加锁；CPU% 由两次采样的 kernel+user 100ns
  差值 / 1e7 / Δt / 核数 * 100 计算，首次 0；mem% 用 WorkingSetSize /
  物理内存总量）；
- 服务：``Get-Service`` 合并 ``Win32_Service`` 描述；
- 日志：``Get-WinEvent`` 读取 System / Application / Security 通道
  （Security 无权限时抛 :class:`NeedsAdmin`）。
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import getpass
import json
import os
import platform
import string
import struct
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import parsers
from .base import Backend, InvalidArg, NeedsAdmin, NotFound, OpsError
from .docker_cli import DockerMixin

# ---------------------------------------------------------------------------
# 延迟加载的 Win32 API 与结构体（非 Windows 环境 import 本模块不会报错）
# ---------------------------------------------------------------------------

_kernel32: Any = None
_advapi32: Any = None
_shell32: Any = None
_iphlpapi: Any = None
_ntdll: Any = None
_apis_ready = False
_apis_lock = threading.Lock()


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


# ctypes 按 MSVC x64 对齐规则排布：sizeof(_MIB_IF_ROW2) == 1352，
# 与 GetIfTable2 返回的 MIB_IF_ROW2 布局一致（Alias@28、Type@1128、
# OperStatus@1156、InOctets@1208、OutOctets@1280）。
class _MIB_IF_ROW2(ctypes.Structure):
    _fields_ = [
        ("InterfaceLuid", ctypes.c_uint64),
        ("InterfaceIndex", wt.ULONG),
        ("InterfaceGuid", _GUID),
        ("Alias", wt.WCHAR * 257),
        ("Description", wt.WCHAR * 257),
        ("PhysicalAddressLength", wt.ULONG),
        ("PhysicalAddress", ctypes.c_ubyte * 32),
        ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
        ("Mtu", wt.ULONG),
        ("Type", wt.ULONG),
        ("TunnelType", wt.ULONG),
        ("MediaType", wt.ULONG),
        ("PhysicalMediumType", wt.ULONG),
        ("AccessType", wt.ULONG),
        ("DirectionType", wt.ULONG),
        ("InterfaceAndOperStatusFlags", ctypes.c_ubyte * 4),
        ("OperStatus", wt.ULONG),
        ("AdminStatus", wt.ULONG),
        ("MediaConnectState", wt.ULONG),
        ("NetworkGuid", _GUID),
        ("ConnectionType", wt.ULONG),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("InOctets", ctypes.c_uint64),
        ("InUcastPkts", ctypes.c_uint64),
        ("InNUcastPkts", ctypes.c_uint64),
        ("InDiscards", ctypes.c_uint64),
        ("InErrors", ctypes.c_uint64),
        ("InUnknownProtos", ctypes.c_uint64),
        ("InUcastOctets", ctypes.c_uint64),
        ("InMulticastOctets", ctypes.c_uint64),
        ("InBroadcastOctets", ctypes.c_uint64),
        ("OutOctets", ctypes.c_uint64),
        ("OutUcastPkts", ctypes.c_uint64),
        ("OutNUcastPkts", ctypes.c_uint64),
        ("OutDiscards", ctypes.c_uint64),
        ("OutErrors", ctypes.c_uint64),
        ("OutUcastOctets", ctypes.c_uint64),
        ("OutMulticastOctets", ctypes.c_uint64),
        ("OutBroadcastOctets", ctypes.c_uint64),
        ("OutQLen", ctypes.c_uint64),
    ]


class _MIB_IF_TABLE2(ctypes.Structure):
    _fields_ = [("NumEntries", wt.ULONG), ("Table", _MIB_IF_ROW2 * 1)]


def _init_apis() -> bool:
    """配置 Win32 函数签名（幂等、线程安全）；kernel32 不可用时返回 False。"""
    global _kernel32, _advapi32, _shell32, _iphlpapi, _ntdll, _apis_ready
    with _apis_lock:
        if _apis_ready:
            return _kernel32 is not None
        _apis_ready = True
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetSystemTimes.argtypes = [ctypes.POINTER(_FILETIME)] * 3
            k32.GetSystemTimes.restype = wt.BOOL
            k32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
            k32.GlobalMemoryStatusEx.restype = wt.BOOL
            k32.GetTickCount64.argtypes = []
            k32.GetTickCount64.restype = ctypes.c_uint64
            k32.GetLogicalDrives.argtypes = []
            k32.GetLogicalDrives.restype = wt.DWORD
            k32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
            k32.GetDriveTypeW.restype = wt.UINT
            k32.GetDiskFreeSpaceExW.argtypes = [
                wt.LPCWSTR,
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.POINTER(ctypes.c_uint64),
            ]
            k32.GetDiskFreeSpaceExW.restype = wt.BOOL
            k32.GetVolumeInformationW.argtypes = [
                wt.LPCWSTR,
                wt.LPWSTR,
                wt.DWORD,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                wt.LPWSTR,
                wt.DWORD,
            ]
            k32.GetVolumeInformationW.restype = wt.BOOL
            _kernel32 = k32
        except Exception:  # noqa: BLE001
            _kernel32 = None
            return False
        try:
            adv = ctypes.WinDLL("advapi32", use_last_error=True)
            adv.GetUserNameW.argtypes = [wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
            adv.GetUserNameW.restype = wt.BOOL
            _advapi32 = adv
        except Exception:  # noqa: BLE001
            _advapi32 = None
        try:
            sh = ctypes.WinDLL("shell32", use_last_error=True)
            sh.IsUserAnAdmin.argtypes = []
            sh.IsUserAnAdmin.restype = wt.BOOL
            _shell32 = sh
        except Exception:  # noqa: BLE001
            _shell32 = None
        try:
            iph = ctypes.WinDLL("iphlpapi", use_last_error=True)
            iph.GetIfTable2.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            iph.GetIfTable2.restype = wt.DWORD
            iph.FreeMibTable.argtypes = [ctypes.c_void_p]
            iph.FreeMibTable.restype = None
            _iphlpapi = iph
        except Exception:  # noqa: BLE001
            _iphlpapi = None
        try:
            nt = ctypes.WinDLL("ntdll", use_last_error=True)
            nt.NtQuerySystemInformation.argtypes = [
                wt.ULONG,
                ctypes.c_void_p,
                wt.ULONG,
                ctypes.POINTER(wt.ULONG),
            ]
            nt.NtQuerySystemInformation.restype = ctypes.c_long
            _ntdll = nt
        except Exception:  # noqa: BLE001
            _ntdll = None
        return True


def _ft_to_int(value: _FILETIME) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


# 虚拟 / 过滤驱动适配器（与物理网卡重复计数）的别名特征。
_VIRTUAL_ALIAS_MARKERS = (
    "-0000",
    "Filter Driver",
    "WFP ",
    "QoS Packet Scheduler",
    "Hyper-V Virtual Switch Extension",
    "Kernel Debugger",
)
_IF_TYPE_LOOPBACK = 24
_IF_TYPE_TUNNEL = 131
_IF_OPER_STATUS_UP = 1

# ---------------------------------------------------------------------------
# PowerShell 辅助（进程/服务/日志）
# ---------------------------------------------------------------------------

#: 进程列表原始 CIM 结果缓存时间（秒）：采样器每 2s 调用一次 list_processes，
#: 1.5s 内复用可避免采样 tick 与 API 请求各自启动 PowerShell。
PROCESS_CACHE_TTL = 1.5
#: PowerShell 默认超时（秒）。
PS_TIMEOUT = 20.0
#: 禁止结束的固定 PID：1（init/System 占位）、4（Windows System 进程）。
_FORBIDDEN_KILL_PIDS = (1, 4)
#: 服务操作白名单。
SERVICE_ACTIONS: Tuple[str, ...] = ("start", "stop", "restart", "enable", "disable")

_PS_PREFIX = (
    "$ProgressPreference='SilentlyContinue'; "
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
)

_PS_PROCESSES = (
    "Get-CimInstance Win32_Process -Property "
    "ProcessId,ParentProcessId,Name,CommandLine,WorkingSetSize,KernelModeTime,UserModeTime "
    "| Select-Object "
    "ProcessId,ParentProcessId,Name,CommandLine,WorkingSetSize,KernelModeTime,UserModeTime "
    "| ConvertTo-Json -Compress"
)

_PS_SERVICES = (
    "$desc = @{}; "
    "try { Get-CimInstance Win32_Service -Property Name,Description "
    "| ForEach-Object { $desc[$_.Name] = $_.Description } } catch {}; "
    "Get-Service | ForEach-Object { [pscustomobject]@{ "
    "Name = $_.Name; DisplayName = $_.DisplayName; "
    "Status = [string]$_.Status; StartType = [string]$_.StartType; "
    "Description = [string]$desc[$_.Name] } } | ConvertTo-Json -Compress"
)

_PS_SERVICE_TEMPLATES: Dict[str, str] = {
    "start": "Start-Service -Name {name}",
    "stop": "Stop-Service -Name {name}",
    "restart": "Restart-Service -Name {name}",
    "enable": "Set-Service -Name {name} -StartupType Automatic",
    "disable": "Set-Service -Name {name} -StartupType Manual",
}

#: 防火墙规则返回上限（超出时 ``truncated=true``，``total`` 为真实总数）。
FIREWALL_RULE_LIMIT = 500
#: netstat 解析结果缓存时间（秒）：API 同时取监听端口与连接时只跑一次 netstat。
NETSTAT_CACHE_TTL = 2.0
#: 进程名映射（``Get-Process``）缓存时间（秒）。
PROCNAME_CACHE_TTL = 5.0

#: 网络概览查询：Get-NetAdapter + Get-NetIPAddress + Get-NetRoute + Get-DnsClientServerAddress。
#: 相比 Get-NetIPConfiguration（实测 7–13s）单次约 3s，返回同等信息。
_PS_NETWORK = (
    "$ErrorActionPreference='SilentlyContinue'; "
    "$adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue | "
    "Select-Object Name,MacAddress,Status,InterfaceIndex); "
    "$addrs = @(Get-NetIPAddress -ErrorAction SilentlyContinue | "
    "Select-Object InterfaceAlias,InterfaceIndex,AddressFamily,IPAddress,PrefixLength); "
    "$routes = @(Get-NetRoute -DestinationPrefix '0.0.0.0/0','::/0' -ErrorAction SilentlyContinue | "
    "Select-Object NextHop,InterfaceAlias,RouteMetric,DestinationPrefix); "
    "$dns = @(Get-DnsClientServerAddress -ErrorAction SilentlyContinue | "
    "Select-Object InterfaceAlias,ServerAddresses); "
    "[pscustomobject]@{ adapters=@($adapters); addrs=@($addrs); "
    "routes=@($routes); dns=@($dns) } | ConvertTo-Json -Depth 5 -Compress"
)

#: PID → 进程名（netstat 不提供进程名，缓存 5s）。
_PS_PROCESS_NAMES = (
    "Get-Process | Select-Object Id,ProcessName | ConvertTo-Json -Compress"
)

#: 日志源 id → Windows 事件通道名（id 与顺序固定）。
_WIN_LOG_CHANNELS: Tuple[Tuple[str, str, str], ...] = (
    ("win:System", "System", "Windows \u7cfb\u7edf\u65e5\u5fd7"),
    ("win:Application", "Application", "Windows \u5e94\u7528\u7a0b\u5e8f\u65e5\u5fd7"),
    ("win:Security", "Security", "Windows \u5b89\u5168\u65e5\u5fd7"),
)
_WIN_LOG_NAMES: Dict[str, str] = {
    source_id: channel for source_id, channel, _label in _WIN_LOG_CHANNELS
}

_ACCESS_DENIED_TOKENS: Tuple[str, ...] = (
    "unauthorizedaccess",
    "accessdenied",
    "0x80070005",
    "access is denied",
    "access denied",
    "permission denied",
    "denied",
    "\u62d2\u7edd\u8bbf\u95ee",
    "\u672a\u7ecf\u6388\u6743",
    "\u30a2\u30af\u30bb\u30b9\u304c\u62d2\u5426",
)

_SERVICE_NOT_FOUND_TOKENS: Tuple[str, ...] = (
    "cannot find any service",
    "no service was found",
    "was not found",
    "does not exist",
    "not found",
    "\u627e\u4e0d\u5230",
    "\u4e0d\u5b58\u5728",
    "\u898b\u3064\u304b\u308a\u307e\u305b\u3093",
)


#: PowerShell 词法分析器视为引号分隔符的 Unicode「智能引号」：
#: U+2018–U+201B 等价单引号、U+201C–U+201F 等价双引号。它们无法用 ASCII
#: ``''`` 转义——直接出现在单引号字面量中会提前闭合字符串（语法错误），
#: 甚至把后续内容当新语句执行（注入）。
_PS_SMART_QUOTES = frozenset("\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f")


def _ps_quote(value: Any) -> str:
    """把值打包为可安全嵌入 PowerShell 脚本的字符串表达式。

    - 普通字符串（不含智能引号）：单引号字面量，``'`` → ``''``（既有行为）；
    - 含 U+2018–U+201F 智能引号：PowerShell 把 ``\u2018-\u201b`` 当作单引号、
      ``\u201c-\u201f`` 当作双引号分隔符，而单引号字面量只能转义 ASCII ``'``，
      原始智能引号会闭合字面量造成解析失败或语句注入。此时改为
      ``([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('<b64>')))``
      （UTF-8 → Base64 仅含 ASCII ``A-Za-z0-9+/=``），输出中不含任何原始
      智能引号；该括号表达式在参数位（``-Name (...)``、``-DisplayName (...)``）、
      哈希表值、变量赋值与 ``ConvertTo-SecureString (...)`` 等所有调用点均为
      合法 PowerShell 表达式。
    """
    text = str(value)
    if not any(ch in _PS_SMART_QUOTES for ch in text):
        return "'" + text.replace("'", "''") + "'"
    payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return (
        "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
        + payload
        + "')))"
    )


def _run_powershell(script: str, timeout: float = PS_TIMEOUT) -> Tuple[int, str, str]:
    """运行 Windows PowerShell 脚本，返回 ``(returncode, stdout, stderr)``。

    统一参数：``-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command``，
    前缀禁用进度条并把控制台输出编码设为 UTF-8（``shell=False``）。超时/启动
    失败抛 :class:`OpsError`。
    """
    command = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        _PS_PREFIX + script,
    ]
    try:
        proc = subprocess.run(command, capture_output=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"PowerShell timed out after {timeout:g}s") from exc
    except FileNotFoundError as exc:
        raise OpsError("PowerShell (powershell.exe) is not available") from exc
    except OSError as exc:
        raise OpsError(f"failed to run PowerShell: {exc}") from exc
    stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    return int(proc.returncode), stdout, stderr


def _format_ps_error(stderr: str, stdout: str, code: int) -> str:
    """把 PowerShell stderr 归一为简洁错误消息。

    脚本约定用 ``ERR|<异常类型>|<FullyQualifiedErrorId>|<消息>`` 输出结构化
    错误（异常类型名与错误 ID 与系统语言无关，便于上层识别权限/未找到）；
    此时转为 ``"<消息> (<短类型名>[/<错误 ID>])"``，去掉内部标记。其它情况取
    stderr / stdout 摘要。
    """
    for line in (stderr or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("ERR|"):
            continue
        parts = stripped.split("|", 3)
        if len(parts) != 4:
            continue
        type_name = parts[1].strip().rsplit(".", 1)[-1]
        fqid = parts[2].strip().split(",", 1)[0].strip()
        detail = parts[3].strip() or fqid
        if not detail:
            detail = "PowerShell command failed"
        labels = [label for label in (type_name, fqid) if label]
        label = "/".join(labels)
        if label and label.lower() not in detail.lower():
            return f"{detail} ({label})"
        return detail
    message = (stderr or stdout or "").strip()
    if len(message) > 500:
        message = message[:500] + "..."
    return message or f"PowerShell failed (exit {code})"


def _ps_json(script: str, timeout: float = PS_TIMEOUT) -> Any:
    """运行 PowerShell 并把 stdout 解析为 JSON。

    stdout 为空返回 ``None``；退出码非 0 抛 :class:`OpsError`（消息经
    ``_format_ps_error`` 归一）；非 JSON 输出抛 :class:`OpsError`。
    """
    code, stdout, stderr = _run_powershell(script, timeout=timeout)
    if code != 0:
        raise OpsError(_format_ps_error(stderr, stdout, code))
    text = stdout.lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise OpsError(f"invalid JSON from PowerShell: {text[:200]!r}") from exc


def _to_int(value: Any, default: int = 0) -> int:
    """宽松地把 JSON 数值/字符串转为 int；失败返回 ``default``。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _is_access_denied(message: str) -> bool:
    lower = (message or "").lower()
    return any(token in lower for token in _ACCESS_DENIED_TOKENS)


def _validate_service_args(name: Any, action: Any) -> Tuple[str, str]:
    """校验服务名与动作白名单；非法抛 :class:`InvalidArg`。"""
    if not isinstance(action, str) or action not in SERVICE_ACTIONS:
        raise InvalidArg(
            f"invalid service action: {action!r} "
            f"(expected one of: {', '.join(SERVICE_ACTIONS)})"
        )
    if not isinstance(name, str) or not name.strip():
        raise InvalidArg("service name is required")
    cleaned = name.strip()
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise InvalidArg("invalid service name")
    if cleaned.startswith("-"):
        raise InvalidArg("invalid service name")
    return cleaned, action


#: PowerShell catch 块中统一的结构化错误输出：把异常类型名、错误 ID 与消息
#: （含 InnerException、折叠空白）写到 stderr 并以退出码 1 结束；类型名/ID
#: 与系统语言无关，供 Python 侧识别权限/未找到等错误。
_PS_WRITE_ERR = (
    "$msg = [string]$_.Exception.Message; "
    "if ($_.Exception.InnerException) { $msg += ' ' + [string]$_.Exception.InnerException.Message }; "
    "$msg = $msg -replace '\\s+', ' '; "
    "[Console]::Error.WriteLine('ERR|' + $_.Exception.GetType().FullName + '|' "
    "+ [string]$_.FullyQualifiedErrorId + '|' + $msg); exit 1"
)

#: 防火墙状态：配置文件 + 规则 + 端口过滤器（单次 PowerShell，约 3–4s）。
_PS_FIREWALL_STATUS = (
    "$ErrorActionPreference='Stop'; try { "
    "$profiles = @(Get-NetFirewallProfile | "
    "Select-Object Name,Enabled,DefaultInboundAction,DefaultOutboundAction); "
    "$rules = @(Get-NetFirewallRule | "
    "Select-Object Name,DisplayName,Direction,Action,Enabled,Profile); "
    "$ports = @(Get-NetFirewallPortFilter | "
    "Select-Object InstanceID,Protocol,LocalPort); "
    "[pscustomobject]@{ profiles=@($profiles); rules=@($rules); "
    "ports=@($ports) } | ConvertTo-Json -Depth 5 -Compress "
    "} catch { " + _PS_WRITE_ERR + " }"
)


def _run_netstat(proto: str) -> Tuple[int, str, str]:
    """运行 ``netstat -ano -p <proto>``（``shell=False``）→ ``(code, out, err)``。

    输出用 :func:`_decode_console` 解码（系统代码页）。超时/启动失败抛
    :class:`OpsError`。
    """
    args = ["netstat", "-ano", "-p", proto]
    try:
        proc = subprocess.run(args, capture_output=True, timeout=15.0, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"netstat timed out ({proto})") from exc
    except FileNotFoundError as exc:
        raise OpsError("netstat is not available") from exc
    except OSError as exc:
        raise OpsError(f"failed to run netstat: {exc}") from exc
    return int(proc.returncode), _decode_console(proc.stdout), _decode_console(proc.stderr)


def _ps_exec(script: str, timeout: float = 30.0) -> str:
    """运行写操作 PowerShell 脚本（非 0 退出抛 :class:`OpsError`），返回 stdout.strip()。"""
    code, stdout, stderr = _run_powershell(script, timeout=timeout)
    if code != 0:
        raise OpsError(_format_ps_error(stderr, stdout, code))
    return stdout.strip()


def _win_event_script(channel: str, max_events: int, level: str = "") -> str:
    """构造 Get-WinEvent 脚本。

    指定 ``level``（error/warning/info）时用服务端数值级别过滤
    ``-FilterHashtable @{LogName=...; Level=1,2|3|4}``（与系统语言无关）；
    否则按 ``-LogName`` 取最新 ``max_events`` 条。无匹配事件输出 ``[]``，
    访问被拒等错误经 ``_PS_WRITE_ERR`` 写 stderr 并 exit 1。输出包含数值
    ``Level`` 字段供 Python 端二次校验。
    """
    numbers = parsers.WIN_LEVEL_NUMBERS.get(level)
    if numbers:
        level_list = ",".join(str(num) for num in numbers)
        fetch = (
            "Get-WinEvent -FilterHashtable @{LogName="
            + _ps_quote(channel)
            + "; Level="
            + level_list
            + "} -MaxEvents "
            + str(int(max_events))
            + " -ErrorAction Stop"
        )
    else:
        fetch = (
            "Get-WinEvent -LogName "
            + _ps_quote(channel)
            + " -MaxEvents "
            + str(int(max_events))
            + " -ErrorAction Stop"
        )
    return (
        "try { $ev = "
        + fetch
        + " } catch { "
        "$fqid = [string]$_.FullyQualifiedErrorId; "
        "if ($fqid -like '*NoMatchingEventsFound*') { '[]'; exit 0 }; "
        + _PS_WRITE_ERR
        + " }; "
        "if ($null -eq $ev) { '[]' } else { "
        "$ev | Select-Object TimeCreated,Level,LevelDisplayName,ProviderName,Message | ConvertTo-Json -Compress }"
    )


def _event_fetch_limit(limit: int, has_query: bool) -> int:
    """仅关键字（``query``）过滤时扩大抓取窗口（200–500 条）。

    事件级别过滤走服务端 ``-FilterHashtable Level``，无需扩大窗口，``limit``
    直接作为 ``-MaxEvents`` 生效。关键字匹配只能在 Python 端对最近窗口做，
    ``Get-WinEvent`` 耗时随事件数增长明显（实测本机 System 通道 200 条约
    0.6s、500 条约 1.6s、2000 条 >8s），故窗口上限固定为 500 条；此时 API
    响应带 ``truncated: true`` 提示只扫描了最近窗口。
    """
    if not has_query:
        return limit
    return min(max(limit * 2, 200), 500)


# ---------------------------------------------------------------------------
# 计划任务 / 启动项 / 用户与组辅助（Task 8）
# ---------------------------------------------------------------------------

#: 统一的外部命令封装（schtasks 等）默认超时（秒）。
RUN_TIMEOUT = 20.0
#: ``Get-LocalGroup`` + ``Get-LocalGroupMember`` 结果缓存时间（秒）。
#: 该查询按组逐个取成员，是用户/组页面最慢的 PowerShell 调用；``list_users``
#: 与 ``list_groups`` 共享缓存，避免同一页面加载重复执行。
GROUPS_CACHE_TTL = 4.0
_NO_CACHE = object()
_LOCAL_GROUPS_LOCK = threading.Lock()

_PS_TASKS = (
    "$ErrorActionPreference='Stop'; try { ConvertTo-Json -Compress -Depth 4 -InputObject @("
    "Get-ScheduledTask | Where-Object { $_.TaskPath -eq '\\' } | ForEach-Object { "
    "[pscustomobject]@{ "
    "Name = $_.TaskName; State = [string]$_.State; "
    "Command = (($_.Actions | ForEach-Object { ($_.Execute + ' ' + $_.Arguments).Trim() }) -join '; '); "
    "Trigger = (($_.Triggers | ForEach-Object { if ($_.CimClassName) { $_.CimClassName } else { $_.CimClass.CimClassName } }) -join ',') } }) } catch { "
    + _PS_WRITE_ERR
    + " }"
)

_PS_LOCAL_USERS = (
    "$ErrorActionPreference='Stop'; try { ConvertTo-Json -Compress -Depth 4 -InputObject @("
    "Get-LocalUser | Select-Object Name,Enabled,Description) } catch { "
    + _PS_WRITE_ERR
    + " }"
)

_PS_LOCAL_GROUPS = (
    "$ErrorActionPreference='Stop'; try { ConvertTo-Json -Compress -Depth 4 -InputObject @("
    "Get-LocalGroup | ForEach-Object { $g=$_; "
    "$m=(Get-LocalGroupMember -Group $g.Name -ErrorAction SilentlyContinue | ForEach-Object {$_.Name}); "
    "[pscustomobject]@{Name=$g.Name;Members=@($m)} }) } catch { "
    + _PS_WRITE_ERR
    + " }"
)

#: 注册表 Run 键：``(根键名, 子键, source, id 前缀, 删除是否需要管理员)``。
_RUN_HKCU_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_WOW_SUBKEY = r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"
_WIN_RUN_KEYS: Tuple[Tuple[str, str, str, str, bool], ...] = (
    ("HKCU", _RUN_HKCU_SUBKEY, "hkcu", "run:hkcu:", False),
    ("HKLM", _RUN_HKCU_SUBKEY, "hklm", "run:hklm:", True),
    ("HKLM", _RUN_WOW_SUBKEY, "hklm-wow", "run:hklm-wow:", True),
)

_TASK_NOT_FOUND_TOKENS: Tuple[str, ...] = (
    "cannot find",
    "not found",
    "does not exist",
    "no such",
    "找不到",
    "不存在",
    "見つかりません",
)
_TASK_EXISTS_TOKENS: Tuple[str, ...] = ("already exists", "已存在", "既に存在")
_TASK_INVALID_TOKENS: Tuple[str, ...] = (
    "invalid",
    "无效",
    "無効",
    "正しくありません",
)

_USER_EXISTS_TOKENS: Tuple[str, ...] = (
    "already exists",
    "alreadyexist",
    "userexists",
    "已存在",
    "既に存在",
)
_USER_NOT_FOUND_TOKENS: Tuple[str, ...] = (
    "not found",
    "could not be found",
    "does not exist",
    "no such user",
    "no such group",
    "usernotfound",
    "groupnotfound",
    "principalnotfound",
    "找不到",
    "不存在",
    "見つかりません",
)
_USER_INVALID_TOKENS: Tuple[str, ...] = (
    "does not meet",
    "password policy",
    "complexity",
    "invalid password",
    "invalid username",
    "invalid user name",
    "invalid group",
    "invalid parameter",
    "built-in",
    "builtin",
    "内置",
    "密码不满足",
    "密码不符合",
    "密码策略",
    "パスワード",
    "無効",
    "正しくありません",
)


def _run(args: List[str], timeout: float = RUN_TIMEOUT) -> Tuple[int, str, str]:
    """运行外部命令（``shell=False``）并返回 ``(returncode, stdout, stderr)``。

    输出先按 UTF-8 解码，失败回退系统 ANSI/OEM 代码页（schtasks 中文输出）。
    超时/命令缺失/OS 错误抛 :class:`OpsError`。单测可 mock 本函数捕获 argv。
    """
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"command timed out after {timeout:g}s: {args[0]}") from exc
    except FileNotFoundError as exc:
        raise OpsError(f"command not found: {args[0]}") from exc
    except OSError as exc:
        raise OpsError(f"failed to run {args[0]}: {exc}") from exc
    return (
        int(proc.returncode),
        _decode_console(proc.stdout),
        _decode_console(proc.stderr),
    )


def _parse_startup_id(item_id: Any) -> Optional[Tuple[str, str, str, str]]:
    """解析可删除的 Run 注册表启动项 id。

    ``run:hkcu:<name>`` / ``run:hklm:<name>`` / ``run:hklm-wow:<name>`` →
    ``(根键名, 子键, source, value_name)``；其它 id（启动文件夹、systemd 等）
    返回 None。注意先匹配更长的 ``run:hklm-wow:`` 前缀。
    """
    if not isinstance(item_id, str):
        return None
    for prefix, root_name, subkey, source in (
        ("run:hkcu:", "HKCU", _RUN_HKCU_SUBKEY, "hkcu"),
        ("run:hklm-wow:", "HKLM", _RUN_WOW_SUBKEY, "hklm-wow"),
        ("run:hklm:", "HKLM", _RUN_HKCU_SUBKEY, "hklm"),
    ):
        if item_id.startswith(prefix):
            value_name = item_id[len(prefix) :]
            if not value_name or "\x00" in value_name:
                return None
            return root_name, subkey, source, value_name
    return None


def _windows_startup_folders() -> List[Tuple[str, str, str]]:
    """启动文件夹列表：``(目录, source, id 前缀)``（用户级 + 公共）。

    用户级 ``id="startup:<file>"``；公共启动文件夹 ``id="startup:common:<file>"``
    以避免同名冲突（单测可 patch）。
    """
    folders: List[Tuple[str, str, str]] = []
    appdata = os.environ.get("APPDATA", "")
    programdata = os.environ.get("ProgramData", r"C:\ProgramData")
    if appdata:
        folders.append(
            (
                os.path.join(
                    appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"
                ),
                "startup",
                "startup:",
            )
        )
    if programdata:
        folders.append(
            (
                os.path.join(
                    programdata,
                    "Microsoft",
                    "Windows",
                    "Start Menu",
                    "Programs",
                    "Startup",
                ),
                "startup-common",
                "startup:common:",
            )
        )
    return folders


def _win_create_user_script(
    username: str, password: str, admin: bool, description: str
) -> str:
    """构造 ``New-LocalUser``（+ 可选 ``Add-LocalGroupMember``）脚本。

    所有用户输入经 :func:`_ps_quote` 单引号转义；加组失败时尽力回滚
    ``Remove-LocalUser`` 再抛出原错误。
    """
    create = (
        "New-LocalUser -Name "
        + _ps_quote(username)
        + " -Password (ConvertTo-SecureString "
        + _ps_quote(password)
        + " -AsPlainText -Force)"
    )
    if description:
        create += " -Description " + _ps_quote(description)
    create += " -ErrorAction Stop | Out-Null; "
    parts = ["$ErrorActionPreference='Stop'; try { ", create]
    if admin:
        parts.append(
            "try { Add-LocalGroupMember -Group 'Administrators' -Member "
            + _ps_quote(username)
            + " -ErrorAction Stop } catch { Remove-LocalUser -Name "
            + _ps_quote(username)
            + " -ErrorAction SilentlyContinue; throw } "
        )
    parts.append("} catch { " + _PS_WRITE_ERR + " }")
    return "".join(parts)


class WindowsBackend(DockerMixin, Backend):
    """Windows 后端实现（ctypes 指标 + winreg 静态信息 + Docker 混入）。"""

    os_name = "windows"

    def __init__(self, terminal_shell: str = "") -> None:
        # 终端 shell 覆盖（配置 terminal_shell，如 "cmd.exe"；空串 = ConPTY 默认
        # powershell.exe -NoLogo）。由 api.terminal_api.register 从配置注入。
        self.terminal_shell: str = str(terminal_shell or "")
        self._version_info = self._read_version_info()
        self.os_label = self._version_info.get("label") or "Windows"
        # 进程列表缓存（实例级，加锁）：采样器与 API 共享同一次 CIM 调用。
        self._proc_lock = threading.Lock()
        self._proc_cache: Optional[List[Dict[str, Any]]] = None
        self._proc_cache_ts = 0.0
        self._proc_prev: Dict[int, Tuple[int, float]] = {}
        # 绑定原始 monotonic 引用，避免被测试/外部对 time.monotonic 的 patch 影响；
        # 单测可替换为假时钟。
        self._clock = time.monotonic
        self._mem_total_cache = 0

    # -- 内部辅助 -------------------------------------------------------

    @staticmethod
    def _read_version_info() -> Dict[str, str]:
        product = ""
        display = ""
        build = ""
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
            ) as key:

                def read(name: str) -> str:
                    try:
                        value, _kind = winreg.QueryValueEx(key, name)
                    except OSError:
                        return ""
                    return "" if value is None else str(value)

                product = read("ProductName")
                display = read("DisplayVersion") or read("ReleaseId")
                build = read("CurrentBuildNumber")
        except Exception:  # noqa: BLE001 - 注册表读取失败退回 platform
            product = display = build = ""
        try:
            build_number = int(build)
        except ValueError:
            build_number = 0
        # Windows 11 的注册表 ProductName 仍写作 "Windows 10 ..."。
        if product.startswith("Windows 10") and build_number >= 22000:
            product = "Windows 11" + product[len("Windows 10") :]
        label = product or ("Windows " + platform.release()).strip()
        return {
            "label": label.strip(),
            "display": display or platform.release(),
            "build": build,
        }

    @staticmethod
    def _is_virtual_alias(alias: str) -> bool:
        if "*" in alias:
            return True
        if alias.startswith("vSwitch ("):
            return True
        return any(marker in alias for marker in _VIRTUAL_ALIAS_MARKERS)

    # -- 身份与静态信息 -------------------------------------------------

    def version(self) -> str:
        return self._version_info.get("display") or platform.release()

    def kernel(self) -> str:
        return platform.version()

    def cpu_model(self) -> str:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                value, _kind = winreg.QueryValueEx(key, "ProcessorNameString")
                text = str(value or "").strip()
                if text:
                    return text
        except Exception:  # noqa: BLE001
            pass
        return platform.processor() or ""

    def is_admin(self) -> bool:
        if not _init_apis() or _shell32 is None:
            return False
        try:
            return bool(_shell32.IsUserAnAdmin())
        except Exception:  # noqa: BLE001
            return False

    def current_user(self) -> str:
        if _init_apis() and _advapi32 is not None:
            try:
                size = wt.DWORD(257)
                buf = ctypes.create_unicode_buffer(257)
                if _advapi32.GetUserNameW(buf, ctypes.byref(size)) and buf.value:
                    return buf.value
            except Exception:  # noqa: BLE001
                pass
        try:
            return getpass.getuser()
        except Exception:  # noqa: BLE001
            return os.environ.get("USERNAME", "") or ""

    # -- 系统指标 -------------------------------------------------------

    def uptime(self) -> float:
        if not _init_apis() or _kernel32 is None:
            raise OpsError("kernel32 unavailable")
        try:
            return float(_kernel32.GetTickCount64()) / 1000.0
        except Exception as exc:  # noqa: BLE001
            raise OpsError(f"GetTickCount64 failed: {exc}") from exc

    def boot_time(self) -> float:
        return time.time() - self.uptime()

    def _per_core_times(self) -> Optional[List[Tuple[int, int]]]:
        """``NtQuerySystemInformation(8)`` 每核累计时间 → ``[(idle, total)]``。"""
        if _ntdll is None:
            return None
        try:
            count = self.cpu_count()
            size = 48 * count
            buf = ctypes.create_string_buffer(size)
            returned = wt.ULONG(0)
            status = _ntdll.NtQuerySystemInformation(
                8, buf, size, ctypes.byref(returned)
            )
            if status != 0 or returned.value < 48:
                return None
            entries = min(count, int(returned.value) // 48)
            raw = buf.raw[: int(returned.value)]
            cores: List[Tuple[int, int]] = []
            for index in range(entries):
                idle_t, kernel_t, user_t = struct.unpack_from("<3q", raw, index * 48)
                cores.append((int(idle_t), int(kernel_t + user_t)))
            return cores or None
        except Exception:  # noqa: BLE001
            return None

    def cpu_times(self) -> Dict[str, Any]:
        if not _init_apis() or _kernel32 is None:
            raise OpsError("kernel32 unavailable")
        idle = _FILETIME()
        kernel = _FILETIME()
        user = _FILETIME()
        ok = _kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
        if not ok:
            raise OpsError("GetSystemTimes failed")
        idle_v = _ft_to_int(idle)
        # Windows 的 kernel time 已包含 idle time。
        total_v = _ft_to_int(kernel) + _ft_to_int(user)
        all_pair = (idle_v, total_v)
        cores = self._per_core_times()
        if not cores:
            cores = [all_pair] * max(1, self.cpu_count())
        return {"all": all_pair, "cores": cores}

    def memory(self) -> Dict[str, int]:
        if not _init_apis() or _kernel32 is None:
            raise OpsError("kernel32 unavailable")
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OpsError("GlobalMemoryStatusEx failed")
        total = int(status.ullTotalPhys)
        available = int(status.ullAvailPhys)
        used = max(total - available, 0)
        page_total = int(status.ullTotalPageFile)
        page_avail = int(status.ullAvailPageFile)
        # 采用 Windows 提交限制口径（与 psutil 的 swap_memory 一致）：
        # ullTotalPageFile 包含物理内存 + 页面文件。
        swap_total = max(page_total, 0)
        swap_used = max(page_total - page_avail, 0)
        if swap_total:
            swap_used = min(swap_used, swap_total)
        return {
            "total": total,
            "used": used,
            "available": available,
            "swap_total": swap_total,
            "swap_used": swap_used,
        }

    def loadavg(self) -> Optional[List[float]]:
        return None

    def disk_usage(self) -> List[Dict[str, Any]]:
        if not _init_apis() or _kernel32 is None:
            raise OpsError("kernel32 unavailable")
        result: List[Dict[str, Any]] = []
        mask = int(_kernel32.GetLogicalDrives())
        for index, letter in enumerate(string.ascii_uppercase):
            if not (mask & (1 << index)):
                continue
            root = f"{letter}:\\"
            drive_type = int(_kernel32.GetDriveTypeW(root))
            # 2=可移动, 3=固定, 4=网络, 6=内存盘；跳过 5=光驱 与 1=无根目录。
            if drive_type not in (2, 3, 4, 6):
                continue
            available = ctypes.c_uint64(0)
            total = ctypes.c_uint64(0)
            total_free = ctypes.c_uint64(0)
            ok = _kernel32.GetDiskFreeSpaceExW(
                root,
                ctypes.byref(available),
                ctypes.byref(total),
                ctypes.byref(total_free),
            )
            if not ok or total.value <= 0:
                continue
            total_bytes = int(total.value)
            free_bytes = int(available.value)
            free_bytes = max(0, min(free_bytes, total_bytes))
            used_bytes = total_bytes - free_bytes
            fstype = ""
            try:
                fs_buf = ctypes.create_unicode_buffer(261)
                if _kernel32.GetVolumeInformationW(
                    root, None, 0, None, None, None, fs_buf, 261
                ):
                    fstype = fs_buf.value
            except Exception:  # noqa: BLE001
                fstype = ""
            percent = round(used_bytes / total_bytes * 100.0, 2)
            result.append(
                {
                    "mount": root,
                    "device": f"{letter}:",
                    "fstype": fstype,
                    "total": total_bytes,
                    "used": used_bytes,
                    "free": free_bytes,
                    "percent": percent,
                }
            )
        return result

    def disk_io(self) -> Dict[str, Tuple[int, int]]:
        # Task 4 不采集 Windows 磁盘 IO（速率为 0）；后续如有需要可再扩展。
        return {}

    def net_io(self) -> Dict[str, Tuple[int, int]]:
        """活动网卡累计字节数 ``{Alias: (rx, tx)}``；任何失败都返回 ``{}``。"""
        if not _init_apis() or _iphlpapi is None:
            return {}
        try:
            ptr = ctypes.c_void_p()
            rc = int(_iphlpapi.GetIfTable2(ctypes.byref(ptr)))
            if rc != 0 or not ptr.value:
                return {}
            try:
                table = ctypes.cast(ptr, ctypes.POINTER(_MIB_IF_TABLE2)).contents
                count = int(table.NumEntries)
                base = ctypes.addressof(table) + _MIB_IF_TABLE2.Table.offset
                row_size = ctypes.sizeof(_MIB_IF_ROW2)
                result: Dict[str, Tuple[int, int]] = {}
                for index in range(count):
                    row = ctypes.cast(
                        base + index * row_size, ctypes.POINTER(_MIB_IF_ROW2)
                    ).contents
                    if int(row.OperStatus) != _IF_OPER_STATUS_UP:
                        continue
                    if int(row.Type) in (_IF_TYPE_LOOPBACK, _IF_TYPE_TUNNEL):
                        continue
                    alias = str(row.Alias or "").strip()
                    if not alias or self._is_virtual_alias(alias):
                        continue
                    result[alias] = (int(row.InOctets), int(row.OutOctets))
                return result
            finally:
                _iphlpapi.FreeMibTable(ptr)
        except Exception:  # noqa: BLE001 - 网络计数缺失时降级为 0 速率
            return {}

    # -- 进程 -----------------------------------------------------------

    def _total_memory_bytes(self) -> int:
        """物理内存总量（字节；经 ctypes 读取并缓存，失败返回 0）。"""
        if self._mem_total_cache <= 0:
            try:
                self._mem_total_cache = int(self.memory().get("total") or 0)
            except Exception:  # noqa: BLE001 - 内存总量不可得时 mem% 记为 0
                self._mem_total_cache = 0
        return self._mem_total_cache

    def _build_process_list(
        self, items: List[Any], now: float
    ) -> List[Dict[str, Any]]:
        """把 Win32_Process 原始条目转为统一 process 结构并更新 CPU 差值状态。

        CPU% = Δ(KernelModeTime + UserModeTime)（100ns 单位）/ 1e7 / Δt / 核数
        * 100，首次采样或 PID 缺失时为 0，限制在 0–100；内存占用百分比以
        物理内存总量为分母。``user`` 留空串（读取其它用户进程属主需额外调用），
        ``status`` 固定 ``"running"``。

        跳过 PID 0（``System Idle Process`` 伪进程：不可结束，且其 CPU 时间
        是「空闲」而非真实占用，若保留会长期占据 top_processes 首位）。
        """
        ncpu = max(1, self.cpu_count())
        mem_total = self._total_memory_bytes()
        prev = self._proc_prev
        cur: Dict[int, Tuple[int, float]] = {}
        result: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            pid = _to_int(item.get("ProcessId"), -1)
            if pid <= 0:
                continue
            total_ticks = _to_int(item.get("KernelModeTime")) + _to_int(
                item.get("UserModeTime")
            )
            cur[pid] = (total_ticks, now)
            cpu_percent = 0.0
            old = prev.get(pid)
            if old is not None:
                dt = now - old[1]
                delta = total_ticks - old[0]
                if dt > 0 and delta > 0:
                    cpu_percent = delta / 1e7 / dt * 100.0 / ncpu
                    cpu_percent = max(0.0, min(100.0, round(cpu_percent, 2)))
            rss = max(0, _to_int(item.get("WorkingSetSize")))
            mem_percent = (
                max(0.0, min(100.0, round(rss / mem_total * 100.0, 2)))
                if mem_total > 0
                else 0.0
            )
            result.append(
                {
                    "pid": pid,
                    "ppid": max(0, _to_int(item.get("ParentProcessId"))),
                    "name": str(item.get("Name") or ""),
                    "user": "",
                    "cpu_percent": cpu_percent,
                    "mem_percent": mem_percent,
                    "mem_rss": rss,
                    "status": "running",
                    "cmdline": str(item.get("CommandLine") or ""),
                }
            )
        self._proc_prev = cur
        result.sort(key=lambda proc: proc["pid"])
        return result

    def list_processes(self) -> List[Dict[str, Any]]:
        """进程列表（CIM 单次调用；结果缓存 ``PROCESS_CACHE_TTL`` 秒）。

        返回副本，调用方修改不会污染缓存；缓存过期后重新采集并用
        kernel+user 时间差计算 CPU%。
        """
        with self._proc_lock:
            now = self._clock()
            if (
                self._proc_cache is not None
                and (now - self._proc_cache_ts) < PROCESS_CACHE_TTL
            ):
                return [dict(proc) for proc in self._proc_cache]
            raw = _ps_json(_PS_PROCESSES, timeout=PS_TIMEOUT)
            fetched = self._clock()
            if isinstance(raw, dict):
                items: List[Any] = [raw]
            elif isinstance(raw, list):
                items = raw
            else:
                items = []
            result = self._build_process_list(items, fetched)
            self._proc_cache = result
            self._proc_cache_ts = fetched
            return [dict(proc) for proc in result]

    def kill_process(self, pid: int, force: bool = False) -> None:
        """用 ``taskkill /PID <pid> [/F]`` 结束进程。

        PID 必须为正整数且不能是 1、4（System）或面板自身 PID；其它非法值抛
        :class:`InvalidArg`。权限不足 → :class:`NeedsAdmin`；进程不存在 →
        :class:`NotFound`；其它失败 → :class:`OpsError`。
        """
        if isinstance(pid, bool) or not isinstance(pid, int):
            raise InvalidArg("pid must be an integer")
        if pid <= 0:
            raise InvalidArg("pid must be a positive integer")
        if pid in _FORBIDDEN_KILL_PIDS:
            raise InvalidArg(f"refusing to signal pid {pid}")
        if pid == os.getpid():
            raise InvalidArg("refusing to signal the panel process itself")
        args = ["taskkill", "/PID", str(pid)]
        if force:
            args.append("/F")
        try:
            proc = subprocess.run(args, capture_output=True, timeout=15.0, shell=False)
        except subprocess.TimeoutExpired as exc:
            raise OpsError(f"taskkill timed out for pid {pid}") from exc
        except FileNotFoundError as exc:
            raise OpsError("taskkill is not available") from exc
        except OSError as exc:
            raise OpsError(f"failed to run taskkill: {exc}") from exc
        if int(proc.returncode) == 0:
            return
        text = (_decode_console(proc.stdout) + " " + _decode_console(proc.stderr)).strip()
        lower = text.lower()
        if _is_access_denied(text):
            raise NeedsAdmin(text or f"access denied killing pid {pid}")
        if any(
            token in lower
            for token in (
                "not found",
                "no running instance",
                "\u6ca1\u6709\u627e\u5230",
                "\u627e\u4e0d\u5230",
                "\u898b\u3064\u304b\u308a\u307e\u305b\u3093",
            )
        ):
            raise NotFound(text or f"process not found: {pid}")
        raise OpsError(text or f"taskkill failed (exit {proc.returncode})")

    # -- 服务 -----------------------------------------------------------

    def list_services(self) -> List[Dict[str, Any]]:
        """服务列表（``Get-Service`` + ``Win32_Service`` 描述，单次 PowerShell）。"""
        raw = _ps_json(_PS_SERVICES, timeout=PS_TIMEOUT)
        return parsers.normalize_windows_services(raw)

    def service_action(self, name: str, action: str) -> None:
        """服务操作：``start|stop|restart|enable|disable``。

        先校验白名单与名称（:class:`InvalidArg`），非管理员抛
        :class:`NeedsAdmin`；通过 ``Start-Service`` / ``Stop-Service`` /
        ``Restart-Service`` / ``Set-Service -StartupType Automatic|Manual``
        执行（服务名经单引号转义）。
        """
        cleaned, action = _validate_service_args(name, action)
        if not self.is_admin():
            raise NeedsAdmin("administrator privileges are required to manage services")
        template = _PS_SERVICE_TEMPLATES[action]
        script = (
            "$ErrorActionPreference='Stop'; try { "
            + template.format(name=_ps_quote(cleaned))
            + " } catch { "
            + _PS_WRITE_ERR
            + " }"
        )
        try:
            _ps_json(script, timeout=30.0)
        except OpsError as exc:
            message = str(exc)
            lower = message.lower()
            if _is_access_denied(message):
                raise NeedsAdmin(message) from exc
            if any(token in lower for token in _SERVICE_NOT_FOUND_TOKENS):
                raise NotFound(message) from exc
            raise

    # -- 日志 -----------------------------------------------------------

    def log_sources(self) -> List[Dict[str, Any]]:
        """Windows 事件日志源：System / Application / Security。"""
        return [
            {"id": source_id, "name": label}
            for source_id, _channel, label in _WIN_LOG_CHANNELS
        ]

    def read_log(
        self,
        source: str,
        limit: int = 200,
        query: str = "",
        level: str = "",
    ) -> List[str]:
        """通过 ``Get-WinEvent`` 读取 Windows 事件日志（按时间正序返回）。

        - ``source`` 必须为 ``win:System|win:Application|win:Security``，否则
          :class:`NotFound`；Security 通道无权限时抛 :class:`NeedsAdmin`；
        - ``level`` 为 ``error|warning|info``（其它值不过滤）：服务端用数值
          级别 ``-FilterHashtable @{Level=1,2|3|4}`` 过滤（1 Critical、2 Error
          → error；3 Warning → warning；4 Information → info），与系统语言
          无关；Python 端按数值 ``Level`` 二次校验，缺少数值 ``Level`` 时
          回退 ``LevelDisplayName`` 英/中/日文案；
        - 仅 ``level`` 或无过滤时 ``-MaxEvents`` 直接取 ``limit``（按需返回
          最多 ``limit`` 条匹配事件）；
        - ``query`` 为大小写不敏感子串，匹配格式化后的整行；带 ``query`` 时
          只在最近 200–500 条事件窗口内搜索（上限 500，避免 Get-WinEvent
          2000 条耗时 >8s），API 响应会带 ``truncated: true`` 提示；
        - 取最近 ``limit`` 条匹配项后按时间正序（旧 → 新）返回；无匹配/空
          通道返回 ``[]``。
        """
        channel = _WIN_LOG_NAMES.get(source)
        if channel is None:
            raise NotFound(f"log source not found: {source}")
        try:
            max_items = int(limit)
        except (TypeError, ValueError):
            max_items = 200
        if max_items <= 0:
            return []
        query_text = str(query or "").strip()
        level_text = str(level or "").strip().lower()
        if level_text not in ("error", "warning", "info"):
            level_text = ""
        fetch = _event_fetch_limit(max_items, bool(query_text))
        script = _win_event_script(channel, fetch, level_text)
        try:
            raw = _ps_json(script, timeout=30.0)
        except OpsError as exc:
            message = str(exc)
            if _is_access_denied(message):
                raise NeedsAdmin(
                    f"access denied reading the {channel} event log; "
                    "administrator privileges are required"
                ) from exc
            raise
        return parsers.format_windows_events(
            raw, limit=max_items, query=query_text, level=level_text
        )

    # -- 终端 -----------------------------------------------------------

    def spawn_terminal(self, cols: int = 80, rows: int = 24) -> Any:
        """启动交互式终端会话：优先 ConPTY，任何初始化失败回退 PowerShell 管道。

        返回 ``pty_windows.ConPtySession``（``mode="conpty"``）或
        ``pty_windows.PipeTerminal``（``mode="pipe"``）；``terminal_shell`` 为
        可选的 shell 覆盖（默认 ``powershell.exe -NoLogo``）。
        """
        from . import pty_windows

        shell = str(getattr(self, "terminal_shell", "") or "")
        try:
            return pty_windows.ConPtySession(cols, rows, shell=shell)
        except Exception:  # noqa: BLE001 - ConPTY 不可用/初始化失败 → 管道回退
            return pty_windows.PipeTerminal(cols, rows, shell=shell)

    # -- 能力 -----------------------------------------------------------

    def capabilities(self) -> Dict[str, Dict[str, Any]]:
        """能力矩阵：进程/服务/日志在 Windows 上均可用（写操作另需管理员）。"""
        caps = super().capabilities()
        for name in ("processes", "services", "logs"):
            caps[name] = {"available": True}
        caps["docker"] = self.docker_capability()
        return caps

    # -- 计划任务（Task 8） ---------------------------------------------

    def list_tasks(self) -> List[Dict[str, Any]]:
        """根路径计划任务列表（PowerShell ``Get-ScheduledTask``，只读）。

        每项 ``{id, name, schedule, command, enabled, next_run, can_action, source}``：
        ``id="win:<TaskName>"``、``schedule`` 为触发器类型摘要（如 ``daily,once``）、
        ``enabled = State != "Disabled"``、``can_action=True``、``source="windows"``。
        """
        try:
            raw = _ps_json(_PS_TASKS, timeout=PS_TIMEOUT)
        except OpsError as exc:
            if _is_access_denied(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise
        return parsers.normalize_windows_tasks(raw)

    @staticmethod
    def _raise_schtasks_error(text: str, code: int) -> None:
        """把 schtasks 失败输出映射为平台异常（权限/未找到/已存在/参数非法/其它）。"""
        message = (text or "").strip()
        lower = message.lower()
        if _is_access_denied(message):
            raise NeedsAdmin(message or "administrator privileges are required")
        if any(token in lower for token in _TASK_NOT_FOUND_TOKENS):
            raise NotFound(message or "scheduled task not found")
        if any(token in lower for token in _TASK_EXISTS_TOKENS):
            raise InvalidArg(message or "scheduled task already exists", code="err.exists")
        if any(token in lower for token in _TASK_INVALID_TOKENS):
            raise InvalidArg(message or "invalid scheduled task argument")
        raise OpsError(message or f"schtasks failed (exit {code})")

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """创建计划任务（``schtasks /Create``，argv 列表，``shell=False``）。

        - ``/TN <name> /TR <command> /F`` 后接：
          ``once`` → ``/SC ONCE /SD MM/DD/YYYY /ST HH:MM``；
          ``daily`` → ``/SC DAILY /ST HH:MM``；
          ``weekly`` → ``/SC WEEKLY /D MON,WED,... /ST HH:MM``（Monday=0→MON）；
          ``boot`` → ``/SC ONSTART``；``logon`` → ``/SC ONLOGON``；
        - 名称/命令作为独立 argv 项传递，空格/单双引号/中文原样保留；
        - ``once`` 若因区域日期格式被拒（zh-CN/ja-JP 要求 ``YYYY/MM/DD``），
          自动以 ``YYYY/MM/DD`` 重试一次；
        - 非管理员 → :class:`NeedsAdmin`；权限错误 → :class:`NeedsAdmin`。
        """
        task = parsers.validate_task_data(data)
        if not self.is_admin():
            raise NeedsAdmin(
                "administrator privileges are required to create scheduled tasks"
            )
        name = task["name"]
        command = task["command"]
        task_type = task["type"]
        argv = ["schtasks", "/Create", "/TN", name, "/TR", command, "/F"]
        once_date = ""
        if task_type == "once":
            once_date = task["date"]
            year, month, day = once_date.split("-")
            argv += ["/SC", "ONCE", "/SD", f"{month}/{day}/{year}", "/ST", task["time"]]
        elif task_type == "daily":
            argv += ["/SC", "DAILY", "/ST", task["time"]]
        elif task_type == "weekly":
            argv += [
                "/SC",
                "WEEKLY",
                "/D",
                parsers.schtasks_weekdays(task["weekdays"] or []),
                "/ST",
                task["time"],
            ]
        elif task_type == "boot":
            argv += ["/SC", "ONSTART"]
        else:  # logon
            argv += ["/SC", "ONLOGON"]
        code, out, err = _run(argv, timeout=30.0)
        if task_type == "once" and code != 0 and not _is_access_denied(err or out):
            # 某些区域设置（zh-CN / ja-JP）的 schtasks 要求 /SD 为 YYYY/MM/DD。
            fallback = list(argv)
            fallback[fallback.index("/SD") + 1] = once_date.replace("-", "/")
            code, out, err = _run(fallback, timeout=30.0)
        if code != 0:
            self._raise_schtasks_error(err or out, code)
        return {
            "id": f"win:{name}",
            "name": name,
            "schedule": task_type,
            "command": command,
            "enabled": True,
            "next_run": None,
            "can_action": True,
            "source": "windows",
        }

    def task_action(self, task_id: str, action: str) -> None:
        """操作根路径计划任务：``enable|disable|run|delete``。

        - 校验动作白名单与 ``win:<name>`` id（非空、无控制字符、不以 ``/`` 开头）→
          :class:`InvalidArg`；非管理员 → :class:`NeedsAdmin`；
        - enable → ``/Change /TN x /ENABLE``、disable → ``/DISABLE``、
          run → ``/Run /TN x``、delete → ``/Delete /TN x /F``；
        - 错误：拒绝访问 → :class:`NeedsAdmin`；找不到任务 → :class:`NotFound`。
        """
        action = parsers.validate_task_action(action)
        if not isinstance(task_id, str):
            raise InvalidArg("task id is required")
        tid = task_id.strip()
        if not tid.startswith("win:"):
            raise InvalidArg(f"only Windows scheduled tasks can be acted on: {tid}")
        name = tid[len("win:") :]
        if (
            not name
            or name.startswith("/")
            or any(ch in name for ch in ("\x00", "\r", "\n"))
        ):
            raise InvalidArg(f"invalid task id: {tid}")
        if not self.is_admin():
            raise NeedsAdmin(
                "administrator privileges are required to manage scheduled tasks"
            )
        if action == "enable":
            argv = ["schtasks", "/Change", "/TN", name, "/ENABLE"]
        elif action == "disable":
            argv = ["schtasks", "/Change", "/TN", name, "/DISABLE"]
        elif action == "run":
            argv = ["schtasks", "/Run", "/TN", name]
        else:  # delete
            argv = ["schtasks", "/Delete", "/TN", name, "/F"]
        code, out, err = _run(argv, timeout=30.0)
        if code != 0:
            self._raise_schtasks_error(err or out, code)

    # -- 启动项（Task 8） -----------------------------------------------

    def list_startup(self) -> List[Dict[str, Any]]:
        """启动项列表：HKCU/HKLM（含 WOW6432Node）Run 值 + 启动文件夹。

        - 注册表：``id="run:hkcu:<name>"`` / ``run:hklm:<name>`` /
          ``run:hklm-wow:<name>``；``can_toggle`` 表示可删除——HKCU 恒可删，
          HKLM 两处仅管理员可删；``enable=true`` 不支持（删除用 ``enable=false``）；
        - 启动文件夹：用户级 ``id="startup:<file>"``、公共 ``id="startup:common:<file>"``，
          只读（``can_toggle=False``）；跳过 ``desktop.ini`` 与隐藏文件。
        """
        items: List[Dict[str, Any]] = []
        admin = self.is_admin()
        for root_name, subkey, source, prefix, needs_admin in _WIN_RUN_KEYS:
            items.extend(
                self._read_run_values(
                    root_name, subkey, source, prefix, admin or not needs_admin
                )
            )
        items.extend(self._startup_folder_items())
        return items

    def _read_run_values(
        self,
        root_name: str,
        subkey: str,
        source: str,
        prefix: str,
        can_toggle: bool,
    ) -> List[Dict[str, Any]]:
        """读取一个 Run 注册表键下的值（只读；键不存在/无权限返回空列表）。"""
        import winreg

        root = (
            winreg.HKEY_CURRENT_USER if root_name == "HKCU" else winreg.HKEY_LOCAL_MACHINE
        )
        result: List[Dict[str, Any]] = []
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
                index = 0
                while True:
                    try:
                        name, value, _value_type = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if not isinstance(name, str) or not name.strip():
                        continue
                    if isinstance(value, bytes):
                        command = value.decode("utf-8", errors="replace")
                    else:
                        command = "" if value is None else str(value)
                    result.append(
                        {
                            "id": f"{prefix}{name}",
                            "name": name,
                            "command": command.strip(),
                            "source": source,
                            "enabled": True,
                            "can_toggle": bool(can_toggle),
                        }
                    )
        except OSError:
            return []
        result.sort(key=lambda item: (item["name"].lower(), item["name"]))
        return result

    def _startup_folder_items(self) -> List[Dict[str, Any]]:
        """列出启动文件夹中的文件（只读；跳过 desktop.ini 与点文件）。"""
        items: List[Dict[str, Any]] = []
        for directory, source, prefix in _windows_startup_folders():
            try:
                names = sorted(os.listdir(directory))
            except OSError:
                continue
            for filename in names:
                if filename.lower() == "desktop.ini" or filename.startswith("."):
                    continue
                path = os.path.join(directory, filename)
                if not os.path.isfile(path):
                    continue
                items.append(
                    {
                        "id": f"{prefix}{filename}",
                        "name": filename,
                        "command": path,
                        "source": source,
                        "enabled": True,
                        "can_toggle": False,
                    }
                )
        return items

    def startup_toggle(self, item_id: str, enable: bool) -> None:
        """删除 Run 注册表启动项（Windows 无“停用”概念，仅支持移除）。

        - ``enable`` 必须为布尔值；``enable=True`` → :class:`InvalidArg`；
        - 仅 ``run:hkcu:<name>`` / ``run:hklm:<name>`` / ``run:hklm-wow:<name>``
          可操作，启动文件夹等只读来源 → :class:`InvalidArg`；
        - ``enable=False`` 删除注册表值：HKCU 无需管理员，HKLM 两处非管理员 →
          :class:`NeedsAdmin`；值不存在 → :class:`NotFound`。
        """
        if not isinstance(enable, bool):
            raise InvalidArg("enable must be a boolean")
        parsed = _parse_startup_id(item_id)
        if parsed is None:
            raise InvalidArg(
                f"startup item is not removable: {item_id!r}"
                if item_id
                else "startup item id is required"
            )
        root_name, subkey, source, value_name = parsed
        if enable:
            raise InvalidArg(
                "enabling startup items is not supported on Windows; "
                "only removal (enable=false) is available"
            )
        if source != "hkcu" and not self.is_admin():
            raise NeedsAdmin(
                "administrator privileges are required to remove machine-wide startup items"
            )
        self._delete_run_value(root_name, subkey, value_name)

    def _delete_run_value(self, root_name: str, subkey: str, value_name: str) -> None:
        """删除 Run 注册表键下的指定值（单测 mock，避免触碰真实注册表）。"""
        import winreg

        root = (
            winreg.HKEY_CURRENT_USER if root_name == "HKCU" else winreg.HKEY_LOCAL_MACHINE
        )
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, value_name)
        except FileNotFoundError as exc:
            raise NotFound(f"startup item not found: {value_name}") from exc
        except PermissionError as exc:
            raise NeedsAdmin(
                "administrator privileges are required to modify this startup item"
            ) from exc
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror == 5:
                raise NeedsAdmin(
                    "administrator privileges are required to modify this startup item"
                ) from exc
            if winerror == 2:
                raise NotFound(f"startup item not found: {value_name}") from exc
            raise OpsError(f"failed to remove startup item: {exc}") from exc

    # -- 用户与组（Task 8） ---------------------------------------------

    def _computer_name(self) -> str:
        """本机计算机名（用于去除组员 ``COMPUTER\\user`` 前缀）。"""
        return os.environ.get("COMPUTERNAME", "") or platform.node() or ""

    def _current_user_key(self) -> str:
        """当前账号的短名（小写，无域前缀；用于保护自身账号）。"""
        return self.current_user().strip().lower().rsplit("\\", 1)[-1]

    @staticmethod
    def _raise_user_ps_error(exc: OpsError) -> None:
        """把用户管理 PowerShell 错误映射为平台异常。"""
        message = str(exc)
        lower = message.lower()
        if _is_access_denied(message):
            raise NeedsAdmin(message) from exc
        if any(token in lower for token in _USER_EXISTS_TOKENS):
            raise InvalidArg(message, code="err.exists") from exc
        if any(token in lower for token in _USER_NOT_FOUND_TOKENS):
            raise NotFound(message) from exc
        if any(token in lower for token in _USER_INVALID_TOKENS):
            raise InvalidArg(message) from exc
        raise exc

    def _local_groups_raw(self) -> Any:
        """``Get-LocalGroup`` + ``Get-LocalGroupMember`` 原始 JSON（带 TTL 缓存）。

        结果缓存 ``GROUPS_CACHE_TTL`` 秒，``list_users`` 与 ``list_groups`` 共享
        （实例属性懒初始化，不修改 ``__init__``）；失败不写缓存。单测可注入
        ``self._groups_clock``（返回秒数的可调用对象）以控制时间。
        """
        clock = getattr(self, "_groups_clock", time.monotonic)
        now = clock()
        cached = getattr(self, "_groups_cache", _NO_CACHE)
        ts = getattr(self, "_groups_cache_ts", 0.0)
        if cached is not _NO_CACHE and (now - ts) < GROUPS_CACHE_TTL:
            return cached
        with _LOCAL_GROUPS_LOCK:
            cached = getattr(self, "_groups_cache", _NO_CACHE)
            ts = getattr(self, "_groups_cache_ts", 0.0)
            if cached is not _NO_CACHE and (now - ts) < GROUPS_CACHE_TTL:
                return cached
            raw = _ps_json(_PS_LOCAL_GROUPS, timeout=60.0)
            self._groups_cache = raw
            self._groups_cache_ts = now
            return raw

    def list_users(self) -> List[Dict[str, Any]]:
        """本地用户列表（``Get-LocalUser`` + ``Get-LocalGroupMember``，只读）。

        每项 ``{username, uid: None, groups, home: "", shell: "", description,
        disabled, admin}``：``admin`` = 属于 Administrators；``groups`` 为包含该
        用户的组名（升序）；``disabled = not Enabled``。组/成员查询带
        ``GROUPS_CACHE_TTL`` 秒缓存，与 :meth:`list_groups` 共享。
        """
        try:
            users_raw = _ps_json(_PS_LOCAL_USERS, timeout=30.0)
            groups_raw = self._local_groups_raw()
        except OpsError as exc:
            if _is_access_denied(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise
        return parsers.normalize_windows_local_users(
            users_raw, groups_raw, self._computer_name()
        )

    def list_groups(self) -> List[Dict[str, Any]]:
        """本地组列表（``Get-LocalGroup`` + ``Get-LocalGroupMember``，只读）。

        组/成员查询带 ``GROUPS_CACHE_TTL`` 秒缓存，与 :meth:`list_users` 共享。
        """
        try:
            groups_raw = self._local_groups_raw()
        except OpsError as exc:
            if _is_access_denied(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise
        return parsers.normalize_windows_local_groups(
            groups_raw, self._computer_name()
        )

    def create_user(
        self,
        username: str,
        password: str,
        admin: bool = False,
        description: str = "",
    ) -> Dict[str, Any]:
        """新建本地用户（``New-LocalUser``；``admin`` 时加入 Administrators）。

        参数校验（Windows 用户名规则、密码 ≥ 8、admin 为布尔、说明 ≤ 256）→
        :class:`InvalidArg`；已存在 → ``err.exists``（409）；密码策略不满足 →
        :class:`InvalidArg`；非管理员 → :class:`NeedsAdmin`。加组失败时脚本内
        尽力回滚删除新用户。返回新用户 dict。
        """
        username = parsers.validate_username(username)
        password = parsers.validate_password(password)
        if not isinstance(admin, bool):
            raise InvalidArg("admin must be a boolean")
        desc = parsers.validate_description(description)
        if not self.is_admin():
            raise NeedsAdmin("administrator privileges are required to manage local users")
        script = _win_create_user_script(username, password, admin, desc)
        try:
            _ps_json(script, timeout=60.0)
        except OpsError as exc:
            self._raise_user_ps_error(exc)
        return {
            "username": username,
            "uid": None,
            "groups": ["Administrators"] if admin else [],
            "home": "",
            "shell": "",
            "description": desc,
            "disabled": False,
            "admin": bool(admin),
        }

    def delete_user(self, username: str) -> None:
        """删除本地用户（``Remove-LocalUser``）。

        拒绝删除当前运行账号 → :class:`InvalidArg`（保护先于权限检查；内置账号
        由系统拒绝并映射为 :class:`InvalidArg`）；非管理员 → :class:`NeedsAdmin`；
        用户不存在 → :class:`NotFound`。
        """
        username = parsers.validate_username(username)
        if username.lower() == self._current_user_key():
            raise InvalidArg("refusing to delete the current account")
        if not self.is_admin():
            raise NeedsAdmin("administrator privileges are required to manage local users")
        script = (
            "$ErrorActionPreference='Stop'; try { Remove-LocalUser -Name "
            + _ps_quote(username)
            + " -ErrorAction Stop } catch { "
            + _PS_WRITE_ERR
            + " }"
        )
        try:
            _ps_json(script, timeout=30.0)
        except OpsError as exc:
            self._raise_user_ps_error(exc)

    def user_action(self, username: str, action: str, value: Any = None) -> None:
        """用户操作：``lock|unlock|set_password|add_group|remove_group``。

        - 参数校验（动作白名单、Windows 用户名/组名、密码 ≥ 8）→ :class:`InvalidArg`；
        - 锁定当前运行账号 → :class:`InvalidArg`（保护先于权限检查）；
        - 非管理员 → :class:`NeedsAdmin`；用户/组不存在 → :class:`NotFound`；
          密码策略不满足 → :class:`InvalidArg`；
        - 命令：``Disable-LocalUser`` / ``Enable-LocalUser`` / ``Set-LocalUser``
          （``ConvertTo-SecureString``）/ ``Add-LocalGroupMember`` /
          ``Remove-LocalGroupMember``，用户输入均经 :func:`_ps_quote` 转义。
        """
        action = parsers.validate_user_action(action)
        username = parsers.validate_username(username)
        secret = ""
        if action == "set_password":
            secret = parsers.validate_password(value)
        elif action in ("add_group", "remove_group"):
            value = parsers.validate_group_name(value)
        else:
            value = None
        if action == "lock" and username.lower() == self._current_user_key():
            raise InvalidArg("refusing to lock the current account")
        if not self.is_admin():
            raise NeedsAdmin("administrator privileges are required to manage local users")
        if action == "lock":
            body = "Disable-LocalUser -Name " + _ps_quote(username)
        elif action == "unlock":
            body = "Enable-LocalUser -Name " + _ps_quote(username)
        elif action == "set_password":
            body = (
                "Set-LocalUser -Name "
                + _ps_quote(username)
                + " -Password (ConvertTo-SecureString "
                + _ps_quote(secret)
                + " -AsPlainText -Force)"
            )
        elif action == "add_group":
            body = (
                "Add-LocalGroupMember -Group "
                + _ps_quote(value)
                + " -Member "
                + _ps_quote(username)
            )
        else:  # remove_group
            body = (
                "Remove-LocalGroupMember -Group "
                + _ps_quote(value)
                + " -Member "
                + _ps_quote(username)
            )
        script = (
            "$ErrorActionPreference='Stop'; try { "
            + body
            + " -ErrorAction Stop } catch { "
            + _PS_WRITE_ERR
            + " }"
        )
        try:
            _ps_json(script, timeout=30.0)
        except OpsError as exc:
            self._raise_user_ps_error(exc)

    # -- 容器（Docker；Task 9，委托 platforms/docker_cli.py） ----------------

    # Docker 方法（docker_status/docker_containers/docker_images/docker_action/
    # docker_logs）由 DockerMixin 提供；命令名取 docker_bin 配置。

    # -- 网络（Task 9） ---------------------------------------------------

    #: netstat 结果缓存（实例级）：``(monotonic_ts, rows)``。
    _netstat_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
    #: 进程名映射缓存（实例级）：``(monotonic_ts, {pid: name})``。
    _procname_cache: Optional[Tuple[float, Dict[int, str]]] = None
    #: 防火墙规则返回上限（超出时 ``truncated=true``）。
    _FW_RULE_LIMIT = FIREWALL_RULE_LIMIT

    def network_info(self) -> Dict[str, Any]:
        """网络概览：``{interfaces, gateways, dns}``。

        单次 PowerShell 查询 Get-NetAdapter（名称/MAC/状态）、Get-NetIPAddress
        （IP/前缀）、Get-NetRoute（默认路由）与 Get-DnsClientServerAddress
        （DNS），由 :func:`parsers.normalize_windows_net_config` 归一。
        """
        raw = _ps_json(_PS_NETWORK, timeout=30.0)
        return parsers.normalize_windows_net_config(raw)

    def _process_names(self) -> Dict[int, str]:
        """PID → 进程名映射（``Get-Process``，缓存 5s；失败时返回空映射）。"""
        now = self._clock()
        cache = self._procname_cache
        if cache is not None and (now - cache[0]) < PROCNAME_CACHE_TTL:
            return cache[1]
        try:
            raw = _ps_json(_PS_PROCESS_NAMES, timeout=10.0)
        except Exception:  # noqa: BLE001 - 进程名缺失不影响端口/连接展示
            raw = None
        mapping = parsers.parse_windows_process_names(raw)
        self._procname_cache = (now, mapping)
        return mapping

    def _netstat_rows(self) -> List[Dict[str, Any]]:
        """合并 ``netstat -ano -p TCP`` 与 ``-p TCPv6`` 的解析行（缓存 2s）。

        TCPv6 调用失败但 TCP 成功时仅使用 TCP 结果；全部失败抛 :class:`OpsError`。
        """
        now = self._clock()
        cache = self._netstat_cache
        if cache is not None and (now - cache[0]) < NETSTAT_CACHE_TTL:
            return cache[1]
        texts: List[str] = []
        last_error = ""
        for proto in ("TCP", "TCPv6"):
            try:
                code, out, err = _run_netstat(proto)
            except OpsError as exc:
                last_error = str(exc)
                continue
            if code == 0:
                texts.append(out)
            else:
                last_error = (err or out or "").strip() or f"netstat {proto} failed (exit {code})"
        if not texts:
            raise OpsError(last_error or "netstat failed")
        rows = parsers.parse_netstat_windows("\n".join(texts))
        self._netstat_cache = (now, rows)
        return rows

    def listening_ports(self) -> List[Dict[str, Any]]:
        """TCP 监听端口（netstat LISTENING + 进程名映射，按端口升序）。"""
        rows = self._netstat_rows()
        names = self._process_names()
        return parsers.listening_ports_from_netstat(rows, names)

    def list_connections(self, limit: int = 200) -> List[Dict[str, Any]]:
        """TCP 已建立连接（netstat ESTABLISHED，限 ``limit`` 条，默认 200）。"""
        rows = self._netstat_rows()
        names = self._process_names()
        return parsers.connections_from_netstat(rows, names, limit)

    # -- 防火墙（Task 9） -------------------------------------------------

    def _fw_require_admin(self) -> None:
        if not self.is_admin():
            raise NeedsAdmin(
                "administrator privileges are required to manage the firewall"
            )

    def firewall_status(self) -> Dict[str, Any]:
        """Windows 防火墙状态与规则（单次 PowerShell 查询 + 归一化）。

        返回 ``{backend:"windows", enabled, default_in, default_out,
        can_toggle:True, can_add:True, can_delete:True, rules, total,
        truncated, profiles}``：``enabled`` 为任一配置文件启用；``rules``
        截取前 500 条，``total`` 为总数，``truncated = total > 500``；
        ``profiles`` 为各配置文件状态；规则动作 ``allow|block``。
        """
        try:
            raw = _ps_json(_PS_FIREWALL_STATUS, timeout=40.0)
        except OpsError as exc:
            if _is_access_denied(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise
        if isinstance(raw, dict):
            profiles_raw = raw.get("profiles") or []
            rules_raw = raw.get("rules") or []
            ports_raw = raw.get("ports") or []
            if isinstance(profiles_raw, dict):
                profiles_raw = [profiles_raw]
            if isinstance(rules_raw, dict):
                rules_raw = [rules_raw]
            if isinstance(ports_raw, dict):
                ports_raw = [ports_raw]
        else:
            profiles_raw, rules_raw, ports_raw = [], [], []
        normalized = parsers.normalize_win_firewall(
            {"rules": rules_raw, "ports": ports_raw}, profiles_raw
        )
        all_rules = normalized["rules"]
        total = len(all_rules)
        limit = self._FW_RULE_LIMIT
        return {
            "backend": "windows",
            "enabled": bool(normalized["enabled"]),
            "default_in": normalized["default_in"],
            "default_out": normalized["default_out"],
            "can_toggle": True,
            "can_add": True,
            "can_delete": True,
            "rules": all_rules[:limit],
            "total": total,
            "truncated": total > limit,
            "profiles": normalized["profiles"],
        }

    def firewall_set_enabled(self, enabled: bool) -> None:
        """启用/停用全部配置文件（Domain,Public,Private）；非管理员 → NeedsAdmin。"""
        if not isinstance(enabled, bool):
            raise InvalidArg("enabled must be a boolean")
        self._fw_require_admin()
        state = "True" if enabled else "False"
        script = (
            "$ErrorActionPreference='Stop'; try { "
            "Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled "
            + state
            + " } catch { "
            + _PS_WRITE_ERR
            + " }"
        )
        try:
            _ps_exec(script, timeout=30.0)
        except OpsError as exc:
            if _is_access_denied(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise

    def firewall_add(self, rule: Dict[str, Any]) -> Optional[str]:
        """新增规则：``New-NetFirewallRule``（返回系统分配的规则 Name 或 None）。

        规则经 :func:`parsers.normalize_firewall_rule` 校验（Windows 不支持
        端口范围）；``direction`` in/out → Inbound/Outbound；``action``
        allow/block → Allow/Block；``protocol`` tcp/udp 时传
        ``-Protocol -LocalPort``，``any`` 时省略（适用于全部协议/端口）。
        非管理员 → NeedsAdmin。
        """
        try:
            norm = parsers.normalize_firewall_rule(rule, allow_range=False)
        except ValueError as exc:
            raise InvalidArg(str(exc)) from exc
        self._fw_require_admin()
        parts = [
            "New-NetFirewallRule",
            "-DisplayName",
            _ps_quote(norm["name"]),
            "-Direction",
            "Inbound" if norm["direction"] == "in" else "Outbound",
            "-Action",
            "Allow" if norm["action"] == "allow" else "Block",
        ]
        if norm["protocol"] in ("tcp", "udp"):
            parts += [
                "-Protocol",
                norm["protocol"].upper(),
                "-LocalPort",
                str(norm["port"]),
            ]
        script = (
            "$ErrorActionPreference='Stop'; try { $r = "
            + " ".join(parts)
            + "; if ($r) { $r.Name } } catch { "
            + _PS_WRITE_ERR
            + " }"
        )
        try:
            out = _ps_exec(script, timeout=30.0)
        except OpsError as exc:
            if _is_access_denied(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise
        return out or None

    def firewall_delete(self, rule_id: str) -> None:
        """删除规则：``Remove-NetFirewallRule -Name <rule Name>``。

        ``rule_id`` 为 ``GET /api/firewall`` 返回的规则 ``id``（即系统规则
        Name，可含空格、反斜杠、冒号、非 ASCII 与智能引号，长度 ≤256）。经
        共享校验器 :func:`parsers.validate_firewall_rule_id` 拒绝控制字符与
        PowerShell 通配符（``* ? [ ]``），再以 ``_ps_quote`` 传入 PowerShell
        （含 U+2018–U+201F 时自动使用 Base64 表达式，防止智能引号闭合字面量）。
        非管理员 → NeedsAdmin；规则不存在 → NotFound。
        """
        try:
            rid = parsers.validate_firewall_rule_id(rule_id)
        except ValueError as exc:
            raise InvalidArg(str(exc)) from exc
        self._fw_require_admin()
        script = (
            "$ErrorActionPreference='Stop'; try { Remove-NetFirewallRule -Name "
            + _ps_quote(rid)
            + " } catch { "
            + _PS_WRITE_ERR
            + " }"
        )
        try:
            _ps_exec(script, timeout=30.0)
        except OpsError as exc:
            message = str(exc)
            lower = message.lower()
            if _is_access_denied(message):
                raise NeedsAdmin(message) from exc
            if any(
                token in lower
                for token in (
                    "no msft_netfirewallrule",
                    "not found",
                    "does not exist",
                    "cannot find",
                    "\u627e\u4e0d\u5230",
                    "\u4e0d\u5b58\u5728",
                    "\u898b\u3064\u304b\u308a\u307e\u305b\u3093",
                )
            ):
                raise NotFound(message) from exc
            raise


def _decode_console(data: Optional[bytes]) -> str:
    """解码控制台命令输出（优先 UTF-8，失败回退系统 ANSI 代码页）。"""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for encoding in ("mbcs", "gbk", "cp1252"):
        try:
            return data.decode(encoding, errors="replace")
        except LookupError:
            continue
    return data.decode("utf-8", errors="replace")


__all__ = [
    "GROUPS_CACHE_TTL",
    "PROCESS_CACHE_TTL",
    "PS_TIMEOUT",
    "RUN_TIMEOUT",
    "SERVICE_ACTIONS",
    "WindowsBackend",
    "_parse_startup_id",
    "_ps_json",
    "_ps_quote",
    "_run",
    "_run_powershell",
    "_windows_startup_folders",
    "_win_create_user_script",
]
