"""Linux 平台后端（系统指标 + 进程/服务/日志）。

指标来源：
- CPU：``/proc/stat``（``parse_proc_stat``）
- 内存/交换：``/proc/meminfo``（``parse_proc_meminfo``）
- 负载/运行时长：``/proc/loadavg``、``/proc/uptime``
- 磁盘用量：``/proc/mounts`` + ``os.statvfs``（过滤伪文件系统）
- 磁盘 IO：``/proc/diskstats``（过滤分区与 loop/ram 等虚拟设备）
- 网络：``/proc/net/dev``（不含 lo）
- 静态信息：``/etc/os-release``、``/proc/cpuinfo``、``platform``

进程 / 服务 / 日志（Task 5）：
- 进程：读取 ``/proc/<pid>/stat,status,cmdline``；CPU% 用内部上次
  ``{pid: (ticks, ts, starttime)}`` 差值（``Δticks / CLK_TCK / Δt * 100``，
  per-core 口径与 ``top`` 一致；首次 0；PID 复用按 starttime 识别），
  内存 ``mem_rss = rss_pages * PAGE_SIZE``、``mem_percent = rss / MemTotal * 100``；
- 服务：``systemctl list-units --output=json`` + ``list-unit-files --output=json``
  合并（旧版 systemd 无 JSON 输出时回退 ``--no-legend`` 文本解析）；
  ``service_action`` 白名单动作调 ``systemctl <action> -- <name>``，非 root 抛
  :class:`NeedsAdmin`；
- 日志：``journal:all``（``journalctl --no-pager -n N -o short-iso``，可选
  ``-p 3/4/6`` 对应 error/warning/info）与存在的
  ``/var/log/{syslog,messages,auth.log,nginx/access.log,nginx/error.log}``
  （``file:<path>`` 读取尾部 256KB）。
"""

from __future__ import annotations

import contextlib
import getpass
import os
import platform
import re
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from . import parsers
from .base import Backend, InvalidArg, NeedsAdmin, NotFound, OpsError, Unsupported
from .docker_cli import DockerMixin

# ``/proc/mounts`` 中不参与磁盘用量展示的伪文件系统。
PSEUDO_FILESYSTEMS: Set[str] = {
    "autofs",
    "binfmt_misc",
    "bpf",
    "cgroup",
    "cgroup2",
    "configfs",
    "debugfs",
    "devpts",
    "devtmpfs",
    "efivarfs",
    "fusectl",
    "hugetlbfs",
    "mqueue",
    "nsfs",
    "proc",
    "pstore",
    "ramfs",
    "rpc_pipefs",
    "securityfs",
    "selinuxfs",
    "squashfs",
    "sysfs",
    "tmpfs",
    "tracefs",
}

# 分区设备名（与整盘重复计数，disk IO 只统计整盘）。
_PARTITION_RE = re.compile(
    r"^(?:sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+)\d+$"
    r"|^(?:nvme\d+n\d+|mmcblk\d+|md\d+)p?\d+$"
    r"|^md\d+p\d+$"
)
# loop / ram / 软驱 / 光驱等虚拟或只读设备不参与磁盘 IO 速率。
_IGNORED_DISK_PREFIXES = ("loop", "ram", "zram", "fd", "sr")

_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")


def _unescape_mount(value: str) -> str:
    """解码 ``/proc/mounts`` 中的八进制转义（如 ``\\040`` → 空格）。"""
    return _OCTAL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), value)


def _is_partition(name: str) -> bool:
    return bool(_PARTITION_RE.match(name))


# ---------------------------------------------------------------------------
# 进程 / 服务 / 日志辅助（Task 5）
# ---------------------------------------------------------------------------

#: procfs 根目录（单测可 patch 为假目录）。
PROC_ROOT = "/proc"
#: 服务操作白名单。
SERVICE_ACTIONS: Tuple[str, ...] = ("start", "stop", "restart", "enable", "disable")
#: 禁止结束的固定 PID（1 = init/systemd）。
_FORBIDDEN_KILL_PIDS = (1,)
#: /proc/<pid>/stat 状态字符 → 归一状态。
_PROC_STATE_MAP: Dict[str, str] = {
    "R": "running",
    "S": "sleeping",
    "D": "sleeping",
    "T": "stopped",
    "t": "stopped",
    "Z": "zombie",
}
#: journalctl 级别映射（syslog 优先级阈值：≤3 error、≤4 warning、≤6 info）。
JOURNAL_LEVEL_MAP: Dict[str, str] = {"error": "3", "warning": "4", "info": "6"}
#: 可作为日志源的文件（仅列出的现有文件可读）。
LINUX_LOG_FILES: Tuple[str, ...] = (
    "/var/log/syslog",
    "/var/log/messages",
    "/var/log/auth.log",
    "/var/log/nginx/access.log",
    "/var/log/nginx/error.log",
)
#: 文件日志只读取尾部 256KB。
LOG_TAIL_BYTES = 256 * 1024


def _clock_ticks() -> int:
    """``SC_CLK_TCK``（/proc stat 时钟滴答频率）；不可用时退回 100。"""
    try:
        value = int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, OSError, ValueError):
        return 100
    return value if value > 0 else 100


def _page_size() -> int:
    """内存页大小（字节）；不可用时退回 4096。"""
    try:
        value = int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, OSError, ValueError):
        return 4096
    return value if value > 0 else 4096


def systemctl_binary() -> Optional[str]:
    """``systemctl`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("systemctl")


def systemd_running() -> bool:
    """systemd 是否为当前 init（``/run/systemd/system`` 存在）。"""
    return os.path.isdir("/run/systemd/system")


def journalctl_binary() -> Optional[str]:
    """``journalctl`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("journalctl")


def resolve_user(uid: int) -> str:
    """UID → 用户名（``pwd`` 不可用/无此 UID 时退回 ``str(uid)``）。"""
    try:
        import pwd

        return pwd.getpwuid(int(uid)).pw_name
    except Exception:  # noqa: BLE001 - 非 POSIX 或未知 UID
        return str(uid)


def _run_command(args: List[str], timeout: float = 15.0) -> Tuple[int, str, str]:
    """运行外部命令（``shell=False``）并返回 ``(returncode, stdout, stderr)``。

    stdout/stderr 以 UTF-8（``errors="replace"``）解码；超时/命令缺失/OS 错误
    抛 :class:`OpsError`。
    """
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"command timed out after {timeout:g}s: {args[0]}") from exc
    except FileNotFoundError as exc:
        raise OpsError(f"command not found: {args[0]}") from exc
    except OSError as exc:
        raise OpsError(f"failed to run {args[0]}: {exc}") from exc
    stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    return int(proc.returncode), stdout, stderr


def _require_systemctl() -> str:
    """确认 systemctl 与运行中的 systemd 可用，否则抛 :class:`Unsupported`。"""
    binary = systemctl_binary()
    if not binary:
        raise Unsupported("systemctl is not available")
    if not systemd_running():
        raise Unsupported("systemd is not running")
    return binary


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


# ---------------------------------------------------------------------------
# 计划任务 / 启动项 / 用户与组辅助（Task 8）
# ---------------------------------------------------------------------------

#: 用户级 autostart 目录（``~`` 展开；单测可 patch）。
AUTOSTART_DIR = "~/.config/autostart"
#: ``/etc/rc.local`` 路径（单测可 patch）。
RC_LOCAL_PATH = "/etc/rc.local"
#: 视为管理员的组名（root uid 0 另行判定）。
#: 只含 sudo / wheel；Debian/Ubuntu 的 ``adm`` 组仅授予日志读取权限，不算管理员。
ADMIN_GROUPS: Tuple[str, ...] = ("sudo", "wheel")
#: 新建用户的默认登录 shell。
DEFAULT_LOGIN_SHELL = "/bin/bash"
#: 新建管理员用户时加入的组（Debian/Ubuntu 惯例；不存在时 useradd 报错）。
DEFAULT_ADMIN_GROUP = "sudo"
#: 视为禁用账号的 shell 后缀。
_DISABLED_SHELL_SUFFIXES: Tuple[str, ...] = ("nologin", "false")

_CMD_DENIED_TOKENS: Tuple[str, ...] = (
    "access denied",
    "permission denied",
    "operation not permitted",
    "not permitted",
    "拒绝访问",
    "権限がありません",
    "アクセスが拒否",
)

_CMD_NOT_FOUND_TOKENS: Tuple[str, ...] = (
    "does not exist",
    "doesn't exist",
    "no such user",
    "no such group",
    "unknown user",
    "unknown group",
    "not found",
    "not exist",
    "找不到",
    "不存在",
    "見つかりません",
)

_CMD_EXISTS_TOKENS: Tuple[str, ...] = (
    "already exists",
    "already exist",
    "已存在",
    "既に存在",
)

_CMD_INVALID_TOKENS: Tuple[str, ...] = (
    "invalid user name",
    "invalid username",
    "invalid group",
    "is not a valid",
    "无效",
    "無効",
    "正しくありません",
)


def crontab_binary() -> Optional[str]:
    """``crontab`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("crontab")


def _run_command_input(
    args: List[str], data: str, timeout: float = 15.0
) -> Tuple[int, str, str]:
    """运行外部命令并把 ``data``（UTF-8）写入 stdin，返回 ``(rc, stdout, stderr)``。

    ``shell=False``；stdout/stderr 以 UTF-8（``errors="replace"``）解码；
    超时/命令缺失/OS 错误抛 :class:`OpsError`。
    """
    try:
        proc = subprocess.run(
            args,
            input=data.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"command timed out after {timeout:g}s: {args[0]}") from exc
    except FileNotFoundError as exc:
        raise OpsError(f"command not found: {args[0]}") from exc
    except OSError as exc:
        raise OpsError(f"failed to run {args[0]}: {exc}") from exc
    stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    return int(proc.returncode), stdout, stderr


def _crontab_read() -> str:
    """读取当前用户的 crontab 文本；``no crontab for <user>`` 视为空串。

    crontab 不可用 → :class:`Unsupported`；其它失败 → :class:`OpsError`。
    """
    binary = crontab_binary()
    if not binary:
        raise Unsupported("crontab is not available")
    code, out, err = _run_command([binary, "-l"], timeout=15.0)
    if code == 0:
        return out
    if "no crontab" in (err or out or "").lower():
        return ""
    raise OpsError((err or out or "crontab -l failed").strip())


def _crontab_write(text: str) -> None:
    """以 ``crontab -``（stdin，UTF-8）整体写入当前用户 crontab。"""
    binary = crontab_binary()
    if not binary:
        raise Unsupported("crontab is not available")
    payload = text if (not text or text.endswith("\n")) else text + "\n"
    code, out, err = _run_command_input([binary, "-"], payload, timeout=15.0)
    if code != 0:
        raise OpsError((err or out or "crontab write failed").strip())


def _raise_user_cmd_error(text: str, code: int) -> None:
    """把 useradd/usermod/userdel/gpasswd/chpasswd 的失败输出映射为平台异常。"""
    message = (text or "").strip()
    lower = message.lower()
    if any(token in lower for token in _CMD_DENIED_TOKENS):
        raise NeedsAdmin(message or "root privileges are required")
    if any(token in lower for token in _CMD_EXISTS_TOKENS):
        raise InvalidArg(message or "already exists", code="err.exists")
    if any(token in lower for token in _CMD_NOT_FOUND_TOKENS):
        raise NotFound(message)
    if any(token in lower for token in _CMD_INVALID_TOKENS):
        raise InvalidArg(message)
    raise OpsError(message or f"command failed (exit {code})")


def _is_disabled_shell(shell: str) -> bool:
    """shell 以 ``nologin`` / ``false`` 结尾视为禁用账号。"""
    value = (shell or "").strip().lower()
    return any(value.endswith(suffix) for suffix in _DISABLED_SHELL_SUFFIXES)


def _list_pwd_entries() -> List[Dict[str, Any]]:
    """读取本地用户条目（``pwd.getpwall()``；非 POSIX 平台抛 :class:`Unsupported`）。

    返回 ``[{username, uid, gid, description, home, shell}]``（单测可 mock）。
    """
    try:
        import pwd
    except ImportError as exc:
        raise Unsupported("local users are not supported on this platform") from exc
    entries: List[Dict[str, Any]] = []
    try:
        raw = pwd.getpwall()
    except Exception as exc:  # noqa: BLE001
        raise OpsError(f"failed to list local users: {exc}") from exc
    for entry in raw:
        entries.append(
            {
                "username": entry.pw_name,
                "uid": int(entry.pw_uid),
                "gid": int(entry.pw_gid),
                "description": entry.pw_gecos or "",
                "home": entry.pw_dir or "",
                "shell": entry.pw_shell or "",
            }
        )
    return entries


def _list_grp_entries() -> List[Dict[str, Any]]:
    """读取本地组条目（``grp.getgrall()``；非 POSIX 平台抛 :class:`Unsupported`）。

    返回 ``[{name, gid, members}]``（单测可 mock）。
    """
    try:
        import grp
    except ImportError as exc:
        raise Unsupported("local groups are not supported on this platform") from exc
    entries: List[Dict[str, Any]] = []
    try:
        raw = grp.getgrall()
    except Exception as exc:  # noqa: BLE001
        raise OpsError(f"failed to list local groups: {exc}") from exc
    for entry in raw:
        entries.append(
            {
                "name": entry.gr_name,
                "gid": int(entry.gr_gid),
                "members": list(entry.gr_mem),
            }
        )
    return entries


def _find_pwd_entry(username: str) -> Optional[Dict[str, Any]]:
    """按用户名查找用户条目；不存在返回 None。"""
    for entry in _list_pwd_entries():
        if entry.get("username") == username:
            return entry
    return None


def _build_linux_user(
    entry: Dict[str, Any], grp_entries: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """把 pwd 条目 + 组条目归一化为 user 结构。

    ``groups`` = 主组（按 gid）+ 以用户名为成员的附加组（去重升序）；
    ``admin`` = uid 0 或属于 sudo/wheel 组（含主组；``adm`` 仅授予日志读取，不算管理员）；
    ``disabled`` = shell 以 nologin/false 结尾。
    """
    username = entry["username"]
    gid = entry.get("gid")
    group_names: Set[str] = set()
    for group in grp_entries:
        if gid is not None and group.get("gid") == gid:
            group_names.add(group["name"])
        if username in group.get("members", []):
            group_names.add(group["name"])
    admin = int(entry.get("uid", -1)) == 0 or bool(
        group_names & set(ADMIN_GROUPS)
    )
    return {
        "username": username,
        "uid": int(entry.get("uid", 0)),
        "groups": sorted(group_names),
        "home": entry.get("home", ""),
        "shell": entry.get("shell", ""),
        "description": entry.get("description", ""),
        "disabled": _is_disabled_shell(entry.get("shell", "")),
        "admin": bool(admin),
    }


class LinuxBackend(DockerMixin, Backend):
    """Linux 后端实现（基于 ``/proc`` 与标准库；Docker 见 ``docker_cli``）。"""

    os_name = "linux"

    def __init__(self) -> None:
        self._os_release = self._read_os_release()
        pretty = (
            self._os_release.get("PRETTY_NAME")
            or self._os_release.get("NAME")
            or ""
        ).strip()
        self.os_label = pretty or "Linux"
        self._proc_lock = threading.Lock()
        self._proc_prev: Dict[int, Tuple[int, float, int]] = {}
        # 绑定原始 monotonic 引用，避免被外部/测试对 time.monotonic 的 patch 影响。
        self._clock = time.monotonic

    # -- 内部读取辅助 ---------------------------------------------------

    @staticmethod
    def _read_text(path: str) -> str:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError as exc:
            raise OpsError(f"failed to read {path}: {exc}") from exc

    @staticmethod
    def _read_os_release() -> Dict[str, str]:
        for path in ("/etc/os-release", "/usr/lib/os-release"):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            info: Dict[str, str] = {}
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                    value = value[1:-1]
                info[key.strip()] = value
            if info:
                return info
        return {}

    # -- 身份与静态信息 -------------------------------------------------

    def is_admin(self) -> bool:
        try:
            return os.geteuid() == 0
        except Exception:  # noqa: BLE001
            return False

    def current_user(self) -> str:
        try:
            import pwd

            return pwd.getpwuid(os.geteuid()).pw_name
        except Exception:  # noqa: BLE001
            try:
                return getpass.getuser()
            except Exception:  # noqa: BLE001
                return os.environ.get("USER", "") or ""

    def version(self) -> str:
        return (
            self._os_release.get("VERSION_ID")
            or self._os_release.get("VERSION")
            or platform.release()
        )

    def kernel(self) -> str:
        return platform.release()

    def cpu_model(self) -> str:
        try:
            text = self._read_text("/proc/cpuinfo")
        except OpsError:
            text = ""
        for line in text.splitlines():
            key, sep, value = line.partition(":")
            if not sep:
                continue
            key_l = key.strip().lower()
            if key_l in ("model name", "hardware", "model", "cpu model"):
                value = value.strip()
                if value:
                    return value
        return platform.processor() or ""

    # -- 系统指标 -------------------------------------------------------

    def uptime(self) -> float:
        text = self._read_text("/proc/uptime")
        parts = text.split()
        if not parts:
            raise OpsError("empty /proc/uptime")
        try:
            return float(parts[0])
        except ValueError as exc:
            raise OpsError(f"invalid /proc/uptime: {text!r}") from exc

    def boot_time(self) -> float:
        return time.time() - self.uptime()

    def cpu_times(self) -> Dict[str, Any]:
        parsed = parsers.parse_proc_stat(self._read_text("/proc/stat"))
        if "all" not in parsed:
            raise OpsError("no cpu line in /proc/stat")
        return {"all": parsed["all"], "cores": parsed["cores"]}

    def memory(self) -> Dict[str, int]:
        mem = parsers.parse_proc_meminfo(self._read_text("/proc/meminfo"))
        return {
            "total": int(mem["total"]),
            "used": int(mem["used"]),
            "available": int(mem["available"]),
            "swap_total": int(mem["swap_total"]),
            "swap_used": int(mem["swap_used"]),
        }

    def loadavg(self) -> Optional[List[float]]:
        try:
            text = self._read_text("/proc/loadavg")
        except OpsError:
            return None
        parts = text.split()
        if len(parts) < 3:
            return None
        try:
            return [float(parts[0]), float(parts[1]), float(parts[2])]
        except ValueError:
            return None

    def disk_usage(self) -> List[Dict[str, Any]]:
        text = self._read_text("/proc/mounts")
        result: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            device = _unescape_mount(parts[0])
            mount = _unescape_mount(parts[1])
            fstype = parts[2]
            if fstype in PSEUDO_FILESYSTEMS:
                continue
            key = device if device.startswith("/dev/") else mount
            if key in seen:
                continue
            try:
                st = os.statvfs(mount)
            except OSError:
                continue
            frsize = st.f_frsize or st.f_bsize
            total = int(st.f_blocks * frsize)
            if total <= 0:
                continue
            used = int((st.f_blocks - st.f_bfree) * frsize)
            free = int(st.f_bavail * frsize)
            denom = used + free
            percent = round(used / denom * 100.0, 2) if denom > 0 else 0.0
            seen.add(key)
            result.append(
                {
                    "mount": mount,
                    "device": device,
                    "fstype": fstype,
                    "total": total,
                    "used": used,
                    "free": free,
                    "percent": percent,
                }
            )
        return result

    def disk_io(self) -> Dict[str, Tuple[int, int]]:
        parsed = parsers.parse_proc_diskstats(self._read_text("/proc/diskstats"))
        result: Dict[str, Tuple[int, int]] = {}
        for name, pair in parsed.items():
            if name.startswith(_IGNORED_DISK_PREFIXES) or _is_partition(name):
                continue
            result[name] = pair
        return result

    def net_io(self) -> Dict[str, Tuple[int, int]]:
        parsed = parsers.parse_proc_net_dev(self._read_text("/proc/net/dev"))
        return {name: pair for name, pair in parsed.items() if name != "lo"}

    # -- 进程 -----------------------------------------------------------

    def list_processes(self) -> List[Dict[str, Any]]:
        """扫描 ``/proc`` 读取进程列表（pid 升序）。

        CPU% = Δ(utime + stime) / CLK_TCK / Δt * 100（per-core 口径，可能
        超过 100，与 ``top`` 一致；首次采样 0；PID 复用按 starttime 识别，
        不复用旧差值）。内存 ``mem_rss = rss_pages * PAGE_SIZE``、
        ``mem_percent = rss / MemTotal * 100``。进程消失/无权限时跳过。
        """
        with self._proc_lock:
            now = self._clock()
            clk = _clock_ticks()
            page = _page_size()
            mem_total = 0
            try:
                meminfo = self._read_text(os.path.join(PROC_ROOT, "meminfo"))
                mem_total = int(parsers.parse_proc_meminfo(meminfo).get("total") or 0)
            except (OpsError, TypeError, ValueError):
                mem_total = 0
            try:
                entries = os.listdir(PROC_ROOT)
            except OSError as exc:
                raise OpsError(f"failed to list {PROC_ROOT}: {exc}") from exc
            prev = self._proc_prev
            cur: Dict[int, Tuple[int, float, int]] = {}
            result: List[Dict[str, Any]] = []
            for entry in entries:
                if not entry.isdigit():
                    continue
                pid = int(entry)
                base = os.path.join(PROC_ROOT, entry)
                try:
                    with open(
                        base + "/stat", "r", encoding="utf-8", errors="replace"
                    ) as fh:
                        stat_text = fh.read()
                except OSError:
                    continue
                stat = parsers.parse_proc_pid_stat(stat_text)
                if stat is None:
                    continue
                uid: Optional[int] = None
                try:
                    with open(
                        base + "/status", "r", encoding="utf-8", errors="replace"
                    ) as fh:
                        uid = parsers.parse_proc_status_uid(fh.read())
                except OSError:
                    uid = None
                user = resolve_user(uid) if uid is not None else ""
                cmdline = ""
                try:
                    with open(base + "/cmdline", "rb") as fh:
                        raw_cmd = fh.read()
                    parts = [part for part in raw_cmd.split(b"\x00") if part]
                    cmdline = " ".join(
                        part.decode("utf-8", errors="replace") for part in parts
                    )
                except OSError:
                    cmdline = ""
                ticks = stat["utime"] + stat["stime"]
                starttime = stat["starttime"]
                cur[pid] = (ticks, now, starttime)
                cpu_percent = 0.0
                old = prev.get(pid)
                if old is not None and old[2] == starttime:
                    dt = now - old[1]
                    delta = ticks - old[0]
                    if dt > 0 and delta > 0:
                        cpu_percent = round(max(0.0, delta / clk / dt * 100.0), 2)
                rss = max(0, stat["rss_pages"]) * page
                mem_percent = (
                    max(0.0, min(100.0, round(rss / mem_total * 100.0, 2)))
                    if mem_total > 0
                    else 0.0
                )
                result.append(
                    {
                        "pid": pid,
                        "ppid": stat["ppid"],
                        "name": stat["comm"],
                        "user": user,
                        "cpu_percent": cpu_percent,
                        "mem_percent": mem_percent,
                        "mem_rss": rss,
                        "status": _PROC_STATE_MAP.get(stat["state"], "other"),
                        "cmdline": cmdline,
                    }
                )
            self._proc_prev = cur
            result.sort(key=lambda proc: proc["pid"])
            return result

    def kill_process(self, pid: int, force: bool = False) -> None:
        """发送 SIGTERM（``force=True`` 时 SIGKILL）。

        PID 必须为正整数且不能是 1（init）或面板自身 PID；其它非法值抛
        :class:`InvalidArg`。进程不存在 → :class:`NotFound`；权限不足 →
        :class:`NeedsAdmin`；其它失败 → :class:`OpsError`。
        """
        if isinstance(pid, bool) or not isinstance(pid, int):
            raise InvalidArg("pid must be an integer")
        if pid <= 0:
            raise InvalidArg("pid must be a positive integer")
        if pid in _FORBIDDEN_KILL_PIDS:
            raise InvalidArg(f"refusing to signal pid {pid}")
        if pid == os.getpid():
            raise InvalidArg("refusing to signal the panel process itself")
        # Windows 的 signal 模块没有 SIGKILL（仅单测会在 Windows 上执行到这里），
        # 生产 Linux 环境始终使用真正的 SIGKILL。
        sig = (
            getattr(signal, "SIGKILL", signal.SIGTERM)
            if force
            else signal.SIGTERM
        )
        try:
            os.kill(pid, sig)
        except ProcessLookupError as exc:
            raise NotFound(f"process not found: {pid}") from exc
        except PermissionError as exc:
            raise NeedsAdmin(f"permission denied signalling pid {pid}") from exc
        except OSError as exc:
            raise OpsError(f"failed to signal pid {pid}: {exc}") from exc

    # -- 服务 -----------------------------------------------------------

    def list_services(self) -> List[Dict[str, Any]]:
        """systemd 服务列表（units + unit-files 合并，name 升序）。

        ``systemctl list-units`` 与服务文件列表均优先使用 ``--output=json``；
        旧版 systemd 不支持时回退 ``--no-legend`` 文本解析。
        """
        binary = _require_systemctl()
        code, out, err = _run_command(
            [binary, "list-units", "--all", "--type=service", "--output=json", "--no-pager"],
            timeout=15.0,
        )
        if code == 0:
            units = parsers.parse_systemctl_units_json(out)
        else:
            code2, out2, err2 = _run_command(
                [binary, "list-units", "--all", "--type=service", "--no-pager", "--no-legend"],
                timeout=15.0,
            )
            if code2 != 0:
                raise OpsError((err or err2 or "systemctl list-units failed").strip())
            units = parsers.parse_systemctl_units_text(out2)
        code, out, _err = _run_command(
            [binary, "list-unit-files", "--type=service", "--output=json", "--no-pager"],
            timeout=15.0,
        )
        if code == 0:
            unit_files = parsers.parse_systemctl_unit_files_json(out)
        else:
            code2, out2, _err2 = _run_command(
                [binary, "list-unit-files", "--type=service", "--no-pager", "--no-legend"],
                timeout=15.0,
            )
            unit_files = (
                parsers.parse_systemctl_unit_files_text(out2) if code2 == 0 else []
            )
        return parsers.merge_systemctl_services(units, unit_files)

    def service_action(self, name: str, action: str) -> None:
        """执行 ``systemctl <action> <name>``（action ∈ start/stop/restart/enable/disable）。

        名称校验拒绝空串、控制字符与 ``-`` 开头（防止被 systemctl 解析为
        选项），随后以 argv 列表调用（``shell=False``）。先校验白名单/名称
        （:class:`InvalidArg`），无 systemd 抛 :class:`Unsupported`，非 root
        抛 :class:`NeedsAdmin`；systemd 报单元不存在 → :class:`NotFound`，
        权限错误 → :class:`NeedsAdmin`。
        """
        cleaned, action = _validate_service_args(name, action)
        binary = _require_systemctl()
        if not self.is_admin():
            raise NeedsAdmin("root privileges are required to manage services")
        code, out, err = _run_command([binary, action, cleaned], timeout=30.0)
        if code == 0:
            return
        text = (err or out or "").strip()
        lower = text.lower()
        if any(
            token in lower
            for token in (
                "access denied",
                "interactive authentication required",
                "permission denied",
                "拒绝访问",
                "認証が必要",
                "アクセスが拒否",
            )
        ):
            raise NeedsAdmin(text or "root privileges are required")
        if any(
            token in lower
            for token in (
                "could not be found",
                "not found",
                "not loaded",
                "does not exist",
                "找不到",
                "見つかりません",
            )
        ):
            raise NotFound(text or f"service not found: {cleaned}")
        raise OpsError(text or f"systemctl {action} failed (exit {code})")

    # -- 日志 -----------------------------------------------------------

    def log_sources(self) -> List[Dict[str, Any]]:
        """可用日志源：``journal:all``（journalctl 存在时）+ 存在的常见日志文件。"""
        sources: List[Dict[str, Any]] = []
        if journalctl_binary():
            sources.append({"id": "journal:all", "name": "systemd journal"})
        for path in LINUX_LOG_FILES:
            if os.path.isfile(path):
                sources.append({"id": f"file:{path}", "name": path})
        return sources

    def _read_tail_lines(self, path: str, max_bytes: int) -> List[str]:
        """读取文件末尾至多 ``max_bytes`` 字节的完整行（UTF-8，替换坏字节）。"""
        try:
            size = os.path.getsize(path)
        except FileNotFoundError as exc:
            raise NotFound(f"log file not found: {path}") from exc
        except OSError as exc:
            raise OpsError(f"failed to stat {path}: {exc}") from exc
        if size <= 0:
            return []
        start = max(0, size - max_bytes)
        try:
            with open(path, "rb") as fh:
                if start:
                    fh.seek(start)
                data = fh.read()
        except FileNotFoundError as exc:
            raise NotFound(f"log file not found: {path}") from exc
        except OSError as exc:
            raise OpsError(f"failed to read {path}: {exc}") from exc
        if start and data:
            newline = data.find(b"\n")
            data = data[newline + 1 :] if newline != -1 else b""
        return data.decode("utf-8", errors="replace").splitlines()

    def read_log(
        self,
        source: str,
        limit: int = 200,
        query: str = "",
        level: str = "",
    ) -> List[str]:
        """读取日志尾部（**按时间正序：旧 → 新**返回）。

        - ``source`` 必须在 :meth:`log_sources` 中（``journal:all`` 或
          ``file:<path>``），否则 :class:`NotFound`；
        - ``journal:all``：``journalctl --no-pager -n <N> -o short-iso``；
          ``level`` 为 ``error|warning|info`` 时追加 ``-p 3|4|6``（阈值语义：
          warning 含更严重级别；未知级别视为全部）；
        - ``file:<path>``：读取尾部至多 256KB（丢弃不完整首行）；
        - ``query``：大小写不敏感子串，在同一次抓取结果内过滤（journal 带
          query 时抓取窗口扩大为 ``min(max(limit*10, 1000), 5000)`` 条；文件
          日志只在尾部 256KB 内搜索）；过滤后取最近 ``limit`` 条，按时间正序
          返回。带 ``query`` 时 API 响应带 ``truncated=true``（更早记录未扫描）。
        """
        try:
            max_items = int(limit)
        except (TypeError, ValueError):
            max_items = 200
        if max_items <= 0:
            return []
        available = {item["id"] for item in self.log_sources()}
        if source not in available:
            raise NotFound(f"log source not found: {source}")
        query_text = str(query or "").strip()
        query_l = query_text.lower()
        level_text = str(level or "").strip().lower()
        if source == "journal:all":
            binary = journalctl_binary()
            if not binary:
                raise NotFound(f"log source not found: {source}")
            fetch = max_items
            if query_text:
                fetch = min(max(max_items * 10, 1000), 5000)
            args = [binary, "--no-pager", "-n", str(fetch), "-o", "short-iso"]
            priority = JOURNAL_LEVEL_MAP.get(level_text)
            if priority:
                args += ["-p", priority]
            code, out, err = _run_command(args, timeout=15.0)
            if code != 0:
                text = (err or out or "").strip()
                lower = text.lower()
                if any(
                    token in lower
                    for token in (
                        "insufficient permissions",
                        "not seeing messages from other users",
                        "permission denied",
                        "access denied",
                        "拒绝访问",
                        "アクセスが拒否",
                    )
                ):
                    raise NeedsAdmin(text or "insufficient permissions to read the journal")
                if "no journal files were found" in lower:
                    return []
                raise OpsError(text or f"journalctl failed (exit {code})")
            lines = out.splitlines()
            if query_l:
                lines = [line for line in lines if query_l in line.lower()]
            return lines[-max_items:]
        if source.startswith("file:"):
            path = source[len("file:") :]
            lines = self._read_tail_lines(path, LOG_TAIL_BYTES)
            if query_l:
                lines = [line for line in lines if query_l in line.lower()]
            return lines[-max_items:]
        raise NotFound(f"log source not found: {source}")

    # -- 终端 -----------------------------------------------------------

    def spawn_terminal(self, cols: int = 80, rows: int = 24) -> Any:
        """启动交互式 PTY 会话（``$SHELL`` 或 ``/bin/bash``，``mode="pty"``）。"""
        from . import pty_linux

        return pty_linux.LinuxPtySession(cols, rows)

    # -- 能力 -----------------------------------------------------------

    def capabilities(self) -> Dict[str, Dict[str, Any]]:
        """能力矩阵：进程恒可用；服务依赖 systemctl+systemd；日志依赖可用源。"""
        caps = super().capabilities()
        caps["processes"] = {"available": True}
        if systemctl_binary() is None:
            caps["services"] = {"available": False, "reason": "not_installed"}
        elif not systemd_running():
            caps["services"] = {"available": False, "reason": "unsupported"}
        else:
            caps["services"] = {"available": True}
        try:
            has_logs = bool(self.log_sources())
        except Exception:  # noqa: BLE001 - 探测失败时按可用处理
            has_logs = True
        caps["logs"] = (
            {"available": True}
            if has_logs
            else {"available": False, "reason": "not_installed"}
        )
        caps["docker"] = self.docker_capability()
        return caps

    # -- 计划任务（Task 8） ---------------------------------------------

    def list_tasks(self) -> List[Dict[str, Any]]:
        """计划任务列表：当前用户 crontab 的 ayane 块 + 普通 cron 行 + systemd timers。

        - ayane 块：``id="cron:<name>"``、``can_action=True``、``source="cron"``；
        - 其它普通 cron 行：``id="cron:line:<n>"``（``n`` 为 crontab 1 起始行号）、
          ``can_action=False``；停用/注释行不列出；
        - systemd timers：``id="timer:<unit>"``、``can_action=False``、
          ``source="systemd-timer"``（只读；systemctl 不可用/失败时跳过该来源）；
        - 顺序：crontab 行序，随后 timers。
        """
        tasks: List[Dict[str, Any]] = []
        if crontab_binary() is not None:
            text = _crontab_read()
            entries: List[Tuple[int, int, Dict[str, Any]]] = []
            for block in parsers.parse_cron_blocks(text):
                entries.append(
                    (
                        int(block.get("line", 0)),
                        0,
                        {
                            "id": f"cron:{block['name']}",
                            "name": block["name"],
                            "schedule": block["schedule"],
                            "command": block["command"],
                            "enabled": bool(block["enabled"]),
                            "next_run": (
                                parsers.next_cron_run(block["schedule"])
                                if block["enabled"]
                                else None
                            ),
                            "can_action": True,
                            "source": "cron",
                        },
                    )
                )
            for plain in parsers.parse_plain_cron_lines(text):
                entries.append(
                    (
                        int(plain["line"]),
                        1,
                        {
                            "id": f"cron:line:{plain['line']}",
                            "name": f"crontab line {plain['line']}",
                            "schedule": plain["schedule"],
                            "command": plain["command"],
                            "enabled": True,
                            "next_run": parsers.next_cron_run(plain["schedule"]),
                            "can_action": False,
                            "source": "cron",
                        },
                    )
                )
            entries.sort(key=lambda item: (item[0], item[1]))
            tasks.extend(item[2] for item in entries)
        tasks.extend(self._list_systemd_timers())
        return tasks

    def _list_systemd_timers(self) -> List[Dict[str, Any]]:
        """只读列出 systemd timer 单元（``systemctl list-unit-files --type=timer``）。"""
        binary = systemctl_binary()
        if not binary or not systemd_running():
            return []
        try:
            code, out, _err = _run_command(
                [
                    binary,
                    "list-unit-files",
                    "--type=timer",
                    "--no-pager",
                    "--no-legend",
                ],
                timeout=15.0,
            )
        except OpsError:
            return []
        if code != 0:
            return []
        result: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for entry in parsers.parse_systemctl_unit_files_text(out):
            unit = entry["unit"]
            if not unit.endswith(".timer") or unit in seen:
                continue
            seen.add(unit)
            state = entry["state"]
            result.append(
                {
                    "id": f"timer:{unit}",
                    "name": unit,
                    "schedule": f"systemd timer ({state})",
                    "command": "",
                    "enabled": state in ("enabled", "enabled-runtime", "static"),
                    "next_run": None,
                    "can_action": False,
                    "source": "systemd-timer",
                }
            )
        return result

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """创建（或同名覆盖）当前用户 crontab 中的 ``# ayane:<name>`` 块。

        ``logon`` 在 Linux 不支持 → :class:`InvalidArg`；crontab 不可用 →
        :class:`Unsupported`；读取/写入失败 → :class:`OpsError`。非 root 也可写
        自己的 crontab。命令中的 ``%`` 写入 crontab 前转义为 ``\\%``（crontab(5)
        语义，避免被当作换行/标准输入）。返回创建后的任务 dict（``schedule``
        为 cron 表达式，``command`` 为原始未转义命令）。
        """
        task = parsers.validate_task_data(data)
        schedule = parsers.cron_schedule_for_task(task)
        if crontab_binary() is None:
            raise Unsupported("crontab is not available")
        existing = _crontab_read()
        updated = parsers.upsert_cron_block(
            existing, task["name"], [parsers.cron_line_for_task(task)]
        )
        _crontab_write(updated)
        return {
            "id": f"cron:{task['name']}",
            "name": task["name"],
            "schedule": schedule,
            "command": task["command"],
            "enabled": True,
            "next_run": parsers.next_cron_run(schedule),
            "can_action": True,
            "source": "cron",
        }

    def task_action(self, task_id: str, action: str) -> None:
        """操作 ayane 管理的 crontab 任务：``enable|disable|run|delete``。

        - 仅 ``cron:<name>`` 可操作；``cron:line:*`` / ``timer:*`` 为只读 →
          :class:`InvalidArg`；不存在的 ayane 任务 → :class:`NotFound`；
        - enable/disable：重写块体行，停用时加 ``#OFF# `` 前缀（原位替换）；
          命令中的 ``%`` 重新转义为 ``\\%``；
        - run：通过 ``/bin/sh -c <command>`` + ``subprocess.Popen(shell=False,
          start_new_session=True)`` 非阻塞运行，与 cron 的 shell 语义一致（支持
          重定向 / 管道 / ``&&`` / 变量展开，不等待退出）；命令中的 ``\\%`` 先
          还原为 ``%``；空命令 → :class:`InvalidArg`，启动失败 → :class:`OpsError`；
        - delete：移除整个块；crontab 不可用 → :class:`Unsupported`。
        """
        action = parsers.validate_task_action(action)
        if not isinstance(task_id, str):
            raise InvalidArg("task id is required")
        tid = task_id.strip()
        if tid.startswith("cron:line:") or tid.startswith("timer:"):
            raise InvalidArg(f"task is read-only and cannot be modified: {tid}")
        if not tid.startswith("cron:"):
            raise InvalidArg(f"unknown task id: {tid}")
        name = tid[len("cron:") :]
        if not name:
            raise InvalidArg("task id is required")
        if crontab_binary() is None:
            raise Unsupported("crontab is not available")
        text = _crontab_read()
        blocks = {block["name"]: block for block in parsers.parse_cron_blocks(text)}
        block = blocks.get(name)
        if action == "run":
            if block is None:
                raise NotFound(f"task not found: {tid}")
            command = block.get("command", "")
            if not command:
                raise InvalidArg("task has no command")
            # 与 cron 一致：经 /bin/sh 解释重定向、管道、&&、变量等 shell 语法；
            # argv 列表 + shell=False，不把命令拼进外层 shell 字符串。
            try:
                subprocess.Popen(
                    ["/bin/sh", "-c", command],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                raise OpsError(f"failed to start task: {exc}") from exc
            return
        if block is None:
            raise NotFound(f"task not found: {tid}")
        if action == "delete":
            _crontab_write(parsers.remove_cron_block(text, name))
            return
        want_enabled = action == "enable"
        if bool(block["enabled"]) == want_enabled:
            return
        schedule = block.get("schedule", "")
        command = block.get("command", "")
        if not schedule or not command:
            raise OpsError(f"task entry is malformed: {tid}")
        # block["command"] 已在 parse_cron_blocks 中还原为原始命令，重建 crontab
        # 行时需重新转义 %。
        line = f"{schedule} {parsers.escape_cron_command(command)}"
        body_line = line if want_enabled else parsers.CRON_DISABLED_PREFIX + line
        _crontab_write(parsers.upsert_cron_block(text, name, [body_line]))

    # -- 启动项（Task 8） -----------------------------------------------

    def list_startup(self) -> List[Dict[str, Any]]:
        """启动项列表：systemd 已启用服务 + autostart .desktop + /etc/rc.local。

        - systemd：``systemctl list-unit-files --type=service --state=enabled``
          （``id="systemd:<unit>"``、``source="systemd"``、``can_toggle=True``）；
          systemctl 不可用或失败时跳过该来源；
        - autostart：``AUTOSTART_DIR`` 下 ``*.desktop``（``id="autostart:<file>"``、
          ``source="autostart"``、``can_toggle=False``；``Hidden=true`` 视为停用）；
        - rc.local：``RC_LOCAL_PATH`` 可执行行合并为一条（``id="rc.local"``、
          ``source="rc.local"``、``can_toggle=False``）。
        """
        items: List[Dict[str, Any]] = []
        items.extend(self._list_startup_systemd())
        items.extend(self._list_startup_autostart())
        rc_item = self._rc_local_item()
        if rc_item is not None:
            items.append(rc_item)
        return items

    def _list_startup_systemd(self) -> List[Dict[str, Any]]:
        binary = systemctl_binary()
        if not binary or not systemd_running():
            return []
        try:
            code, out, _err = _run_command(
                [
                    binary,
                    "list-unit-files",
                    "--type=service",
                    "--state=enabled",
                    "--no-pager",
                    "--no-legend",
                ],
                timeout=15.0,
            )
        except OpsError:
            return []
        if code != 0:
            return []
        items: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for entry in parsers.parse_systemctl_unit_files_text(out):
            unit = entry["unit"]
            if not unit or unit in seen:
                continue
            seen.add(unit)
            items.append(
                {
                    "id": f"systemd:{unit}",
                    "name": unit,
                    "command": "",
                    "source": "systemd",
                    "enabled": True,
                    "can_toggle": True,
                }
            )
        return items

    def _list_startup_autostart(self) -> List[Dict[str, Any]]:
        directory = os.path.expanduser(AUTOSTART_DIR)
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return []
        items: List[Dict[str, Any]] = []
        for filename in names:
            if not filename.endswith(".desktop"):
                continue
            path = os.path.join(directory, filename)
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    parsed = parsers.parse_desktop_file(fh.read())
            except OSError:
                continue
            items.append(
                {
                    "id": f"autostart:{filename}",
                    "name": parsed.get("name")
                    or filename[: -len(".desktop")]
                    or filename,
                    "command": parsed.get("exec") or "",
                    "source": "autostart",
                    "enabled": not bool(parsed.get("hidden")),
                    "can_toggle": False,
                }
            )
        return items

    def _rc_local_item(self) -> Optional[Dict[str, Any]]:
        try:
            with open(RC_LOCAL_PATH, "r", encoding="utf-8", errors="replace") as fh:
                lines = parsers.parse_rc_local(fh.read())
        except OSError:
            return None
        if not lines:
            return None
        return {
            "id": "rc.local",
            "name": "/etc/rc.local",
            "command": "; ".join(lines),
            "source": "rc.local",
            "enabled": True,
            "can_toggle": False,
        }

    def startup_toggle(self, item_id: str, enable: bool) -> None:
        """启用/禁用 systemd 服务启动项（``id="systemd:<unit>"``）。

        仅支持 ``systemd:`` 前缀且以 ``.service`` 结尾的单元（其它来源只读 →
        :class:`InvalidArg`）；``enable`` 必须为布尔值；非 root →
        :class:`NeedsAdmin`；systemd 不可用 → :class:`Unsupported`；复用
        :meth:`service_action` 执行 ``systemctl enable|disable``。
        """
        if not isinstance(enable, bool):
            raise InvalidArg("enable must be a boolean")
        if not isinstance(item_id, str):
            raise InvalidArg("startup item id is required")
        iid = item_id.strip()
        if not iid.startswith("systemd:"):
            raise InvalidArg(
                f"startup item is not managed by systemctl: {iid}"
                if iid
                else "startup item id is required"
            )
        unit = iid[len("systemd:") :]
        if (
            not unit
            or not unit.endswith(".service")
            or unit.startswith("-")
            or any(ch in unit for ch in ("\x00", "\r", "\n"))
        ):
            raise InvalidArg(f"invalid systemd unit: {unit}")
        self.service_action(unit, "enable" if enable else "disable")

    # -- 用户与组（Task 8） ---------------------------------------------

    def list_users(self) -> List[Dict[str, Any]]:
        """本地用户列表（``pwd`` + ``grp``；按 uid、用户名升序）。

        每项 ``{username, uid, groups, home, shell, description, disabled, admin}``：
        - ``groups``：主组（按 gid）+ 以该用户为成员的附加组（去重升序）；
        - ``admin``：uid 0，或属于 sudo / wheel 组（含主组）；``adm`` 只授予日志读取，
          不视为管理员；
        - ``disabled``：shell 以 ``nologin`` 或 ``false`` 结尾；
        - ``description`` 为 GECOS 字段。
        """
        pwd_entries = _list_pwd_entries()
        grp_entries = _list_grp_entries()
        result = [_build_linux_user(entry, grp_entries) for entry in pwd_entries]
        result.sort(key=lambda user: (user["uid"], user["username"]))
        return result

    def list_groups(self) -> List[Dict[str, Any]]:
        """本地组列表 ``[{name, gid, members}]``（按名称升序，成员去重升序）。"""
        entries = _list_grp_entries()
        result = [
            {
                "name": entry["name"],
                "gid": int(entry.get("gid", 0)),
                "members": sorted(set(entry.get("members", []))),
            }
            for entry in entries
        ]
        result.sort(key=lambda group: (group["name"].lower(), group["name"]))
        return result

    def create_user(
        self,
        username: str,
        password: str,
        admin: bool = False,
        description: str = "",
    ) -> Dict[str, Any]:
        """新建本地用户：``useradd -m -s /bin/bash [-G sudo] [-c 说明]`` + ``chpasswd``。

        参数校验（用户名 ``^[a-z_][a-z0-9_-]{0,31}$``、密码 ≥ 8、admin 为布尔、
        说明 ≤ 256 无控制字符/冒号）→ :class:`InvalidArg`；已存在 →
        ``err.exists``（409）；非 root → :class:`NeedsAdmin`。``chpasswd`` 失败时
        尽力 ``userdel`` 回滚后抛 :class:`OpsError`。返回新用户 dict。
        """
        username = parsers.validate_linux_username(username)
        password = parsers.validate_password(password)
        if not isinstance(admin, bool):
            raise InvalidArg("admin must be a boolean")
        desc = parsers.validate_description(description)
        if ":" in desc:
            raise InvalidArg("description must not contain ':'")
        if not self.is_admin():
            raise NeedsAdmin("root privileges are required to manage local users")
        if _find_pwd_entry(username) is not None:
            raise InvalidArg(f"user already exists: {username}", code="err.exists")
        argv = ["useradd", "-m", "-s", DEFAULT_LOGIN_SHELL]
        if admin:
            argv += ["-G", DEFAULT_ADMIN_GROUP]
        if desc:
            argv += ["-c", desc]
        argv.append(username)
        code, out, err = _run_command(argv, timeout=30.0)
        if code != 0:
            _raise_user_cmd_error(err or out, code)
        code, out, err = _run_command_input(
            ["chpasswd"], f"{username}:{password}\n", timeout=30.0
        )
        if code != 0:
            # 尽力回滚：避免留下无密码的半成品账号。
            with contextlib.suppress(Exception):
                _run_command(["userdel", username], timeout=15.0)
            _raise_user_cmd_error(err or out, code)
        entry = _find_pwd_entry(username)
        if entry is not None:
            user = _build_linux_user(entry, _list_grp_entries())
            user["admin"] = bool(admin) or user["admin"]
            user["description"] = desc or user.get("description") or ""
            return user
        return {
            "username": username,
            "uid": None,
            "groups": [DEFAULT_ADMIN_GROUP] if admin else [],
            "home": f"/home/{username}",
            "shell": DEFAULT_LOGIN_SHELL,
            "description": desc,
            "disabled": False,
            "admin": bool(admin),
        }

    def delete_user(self, username: str) -> None:
        """删除本地用户（``userdel -r``）。

        拒绝删除 ``root``、任意 uid 0 用户与当前运行账号 → :class:`InvalidArg`
        （保护检查先于权限检查）；不存在的用户 → :class:`NotFound`；非 root →
        :class:`NeedsAdmin`。
        """
        username = parsers.validate_linux_username(username)
        if username == "root" or username == self.current_user():
            raise InvalidArg(f"refusing to delete protected user: {username}")
        entries = _list_pwd_entries()
        entry = next(
            (item for item in entries if item.get("username") == username), None
        )
        if entry is not None and int(entry.get("uid", -1)) == 0:
            raise InvalidArg(f"refusing to delete uid 0 user: {username}")
        if not self.is_admin():
            raise NeedsAdmin("root privileges are required to manage local users")
        if entry is None:
            raise NotFound(f"user not found: {username}")
        code, out, err = _run_command(["userdel", "-r", username], timeout=30.0)
        if code != 0:
            _raise_user_cmd_error(err or out, code)

    def user_action(self, username: str, action: str, value: Any = None) -> None:
        """用户操作：``lock|unlock|set_password|add_group|remove_group``。

        - 参数校验（动作白名单、Linux 用户名/组名、密码 ≥ 8）→ :class:`InvalidArg`；
        - 锁定 ``root`` / uid 0 / 当前账号 → :class:`InvalidArg`（保护先于权限）；
        - 非 root → :class:`NeedsAdmin`；用户不存在 → :class:`NotFound`；
        - 命令：``usermod -L|-U``、``chpasswd``（stdin ``name:pass\\n``）、
          ``usermod -aG <group> <user>``、``gpasswd -d <user> <group>``。
        """
        action = parsers.validate_user_action(action)
        username = parsers.validate_linux_username(username)
        password = ""
        group = ""
        if action == "set_password":
            password = parsers.validate_password(value)
        elif action in ("add_group", "remove_group"):
            group = parsers.validate_linux_group(value)
        if action == "lock":
            if username == "root" or username == self.current_user():
                raise InvalidArg(f"refusing to lock protected user: {username}")
            entry = _find_pwd_entry(username)
            if entry is not None and int(entry.get("uid", -1)) == 0:
                raise InvalidArg(f"refusing to lock uid 0 user: {username}")
        if not self.is_admin():
            raise NeedsAdmin("root privileges are required to manage local users")
        if _find_pwd_entry(username) is None:
            raise NotFound(f"user not found: {username}")
        if action == "set_password":
            code, out, err = _run_command_input(
                ["chpasswd"], f"{username}:{password}\n", timeout=30.0
            )
            if code != 0:
                _raise_user_cmd_error(err or out, code)
            return
        if action == "lock":
            argv = ["usermod", "-L", username]
        elif action == "unlock":
            argv = ["usermod", "-U", username]
        elif action == "add_group":
            argv = ["usermod", "-aG", group, username]
        else:  # remove_group
            argv = ["gpasswd", "-d", username, group]
        code, out, err = _run_command(argv, timeout=30.0)
        if code != 0:
            _raise_user_cmd_error(err or out, code)



    # -- 容器（Docker；Task 9，委托 platforms/docker_cli.py） ----------------

    # Docker 方法（docker_status/docker_containers/docker_images/docker_action/
    # docker_logs）由 DockerMixin 提供；命令名取 docker_bin 配置。

    # -- 网络（Task 9） ---------------------------------------------------

    def network_info(self) -> Dict[str, Any]:
        """网络概览：``{interfaces, gateways, dns}``。

        - 接口：``ip -j addr show``（旧版 iproute2 失败时回退 ``ip addr show``
          文本解析）；
        - 默认网关：``ip -j route show default``（回退文本解析）；
        - DNS：``/etc/resolv.conf`` 的 ``nameserver`` 行（缺失 → ``[]``）。
        ``ip`` 不可用抛 :class:`Unsupported`。
        """
        ip = ip_binary()
        if not ip:
            raise Unsupported("ip command is not available")
        code, out, err = _run_command([ip, "-j", "addr", "show"], timeout=10.0)
        if code == 0:
            if out.lstrip().startswith("["):
                interfaces = parsers.parse_ip_addr_json(out)
            else:
                interfaces = parsers.parse_ip_addr_text(out)
        else:
            code2, out2, err2 = _run_command([ip, "addr", "show"], timeout=10.0)
            if code2 != 0:
                raise OpsError(
                    (err2 or err or "").strip() or "ip addr show failed"
                )
            interfaces = parsers.parse_ip_addr_text(out2)

        code, out, err = _run_command(
            [ip, "-j", "route", "show", "default"], timeout=10.0
        )
        if code == 0:
            if out.lstrip().startswith("["):
                gateways = parsers.parse_ip_route_json(out)
            else:
                gateways = parsers.parse_ip_route_text(out)
        else:
            code2, out2, err2 = _run_command(
                [ip, "route", "show", "default"], timeout=10.0
            )
            if code2 != 0:
                raise OpsError(
                    (err2 or err or "").strip() or "ip route show default failed"
                )
            gateways = parsers.parse_ip_route_text(out2)

        dns: List[str] = []
        try:
            with open(RESOLV_CONF, "r", encoding="utf-8", errors="replace") as fh:
                dns = parsers.parse_resolv_conf(fh.read())
        except OSError:
            dns = []
        return {"interfaces": interfaces, "gateways": gateways, "dns": dns}

    def listening_ports(self) -> List[Dict[str, Any]]:
        """监听端口列表（``ss -tulpnH`` → :func:`parsers.parse_ss_listen`）。"""
        ss = ss_binary()
        if not ss:
            raise Unsupported("ss command is not available")
        code, out, err = _run_command([ss, "-tulpnH"], timeout=10.0)
        if code != 0:
            raise OpsError((err or out or "").strip() or "ss -tulpnH failed")
        return parsers.parse_ss_listen(out)

    def list_connections(self, limit: int = 200) -> List[Dict[str, Any]]:
        """已建立连接（``ss -tunpH state established``，限 ``limit`` 条）。"""
        ss = ss_binary()
        if not ss:
            raise Unsupported("ss command is not available")
        code, out, err = _run_command(
            [ss, "-tunpH", "state", "established"], timeout=10.0
        )
        if code != 0:
            raise OpsError(
                (err or out or "").strip() or "ss established failed"
            )
        return parsers.parse_ss_connections(out, limit=limit)

    # -- 防火墙（Task 9） -------------------------------------------------

    #: 探测结果缓存（实例级）：``(monotonic_ts, backend_name)``。
    _fw_cache: Optional[Tuple[float, str]] = None

    def _detect_firewall(self) -> str:
        """探测防火墙后端：ufw → firewalld（运行中）→ nft → none。"""
        if ufw_binary():
            return "ufw"
        fwcmd = firewall_cmd_binary()
        if fwcmd:
            try:
                code, out, _err = _run_command([fwcmd, "--state"], timeout=5.0)
            except OpsError:
                code, out = 1, ""
            if code == 0 and "running" in (out or "").lower():
                return "firewalld"
        if nft_binary():
            return "nft"
        return "none"

    def _firewall_backend(self) -> str:
        """带 30s 缓存的防火墙后端探测。"""
        now = self._clock()
        cache = self._fw_cache
        if cache is not None and (now - cache[0]) < FIREWALL_CACHE_TTL:
            return cache[1]
        backend = self._detect_firewall()
        self._fw_cache = (now, backend)
        return backend

    def _fw_require_admin(self) -> None:
        if not self.is_admin():
            raise NeedsAdmin("root privileges are required to manage the firewall")

    def firewall_status(self) -> Dict[str, Any]:
        """防火墙状态与规则（ufw 可写；firewalld / nft 只读；无后端 → none）。

        - ufw：``ufw status verbose`` 提供 enabled/默认策略；规则与
          ``id``（ufw 权威编号）来自 ``ufw status numbered``（含 IPv4/IPv6
          重复条目与 ``ALLOW FWD`` 路由规则）；若 ``ufw status numbered``
          失败则返回空规则并置 ``can_delete=False``（不合成编号）；非 root
          失败 → :class:`NeedsAdmin`；
        - firewalld：``firewall-cmd --list-all`` 的 ports/services 只读列表；
        - nft：``nft -j list ruleset`` 只读摘要（非 root → :class:`NeedsAdmin`）；
        - none：``{backend:"none", enabled:None, rules:[], can_*:False}``。
        """
        backend = self._firewall_backend()
        if backend == "ufw":
            ufw = ufw_binary()
            if not ufw:
                raise Unsupported("ufw is not available")
            code, out, err = _run_command([ufw, "status", "verbose"], timeout=10.0)
            if code != 0:
                text = (err or out or "").strip()
                if _is_permission_text(text):
                    raise NeedsAdmin(
                        text or "root privileges are required to read ufw status"
                    )
                raise OpsError(text or f"ufw status failed (exit {code})")
            # verbose 只提供 enabled/default 策略；规则来自 ``ufw status numbered``
            # 的权威编号（含 IPv4/IPv6 重复项与 ALLOW FWD 路由规则），避免合成
            # 编号在存在路由规则时漂移导致删错规则。
            parsed = parsers.parse_ufw_status(out)
            can_delete = False
            rules: List[Dict[str, Any]] = []
            num_code, num_out, num_err = _run_command(
                [ufw, "status", "numbered"], timeout=10.0
            )
            if num_code == 0:
                rules = parsers.parse_ufw_numbered(num_out)
                can_delete = True
            else:
                text = (num_err or num_out or "").strip()
                if _is_permission_text(text):
                    raise NeedsAdmin(
                        text or "root privileges are required to list ufw rules"
                    )
                # 拿不到权威编号：如实返回空规则并禁用删除（绝不合成编号）。
                rules = []
                can_delete = False
            return {
                "backend": "ufw",
                "enabled": bool(parsed["enabled"]),
                "default_in": parsed["default_in"],
                "default_out": parsed["default_out"],
                "can_toggle": True,
                "can_add": True,
                "can_delete": can_delete,
                "rules": rules,
            }
        if backend == "firewalld":
            return self._firewalld_status()
        if backend == "nft":
            return self._nft_status()
        return {
            "backend": "none",
            "enabled": None,
            "default_in": "",
            "default_out": "",
            "can_toggle": False,
            "can_add": False,
            "can_delete": False,
            "rules": [],
        }

    def _firewalld_status(self) -> Dict[str, Any]:
        fwcmd = firewall_cmd_binary()
        if not fwcmd:
            raise Unsupported("firewall-cmd is not available")
        code, out, err = _run_command([fwcmd, "--list-all"], timeout=10.0)
        if code != 0:
            text = (err or out or "").strip()
            if _is_permission_text(text):
                raise NeedsAdmin(text or "root privileges are required")
            raise OpsError(text or f"firewall-cmd --list-all failed (exit {code})")
        parsed = parsers.parse_firewalld_list_all(out)
        target = str(parsed.get("target") or "").strip().lower()
        default_in = {
            "accept": "allow",
            "drop": "block",
            "reject": "block",
        }.get(target, "block" if target else "")
        rules: List[Dict[str, Any]] = []
        for service in parsed.get("services") or []:
            rules.append(
                {
                    "id": f"service:{service}",
                    "name": service,
                    "direction": "in",
                    "action": "allow",
                    "protocol": "any",
                    "port": "",
                    "enabled": True,
                }
            )
        for spec in parsed.get("ports") or []:
            port, sep, proto = str(spec).rpartition("/")
            if not sep:
                port, proto = str(spec), "any"
            proto = proto.strip().lower()
            if proto not in ("tcp", "udp"):
                proto = "any"
            rules.append(
                {
                    "id": f"port:{spec}",
                    "name": str(spec),
                    "direction": "in",
                    "action": "allow",
                    "protocol": proto,
                    "port": port.strip(),
                    "enabled": True,
                }
            )
        return {
            "backend": "firewalld",
            "enabled": bool(parsed.get("active", True)),
            "default_in": default_in,
            "default_out": "",
            "can_toggle": False,
            "can_add": False,
            "can_delete": False,
            "rules": rules,
        }

    def _nft_status(self) -> Dict[str, Any]:
        nft = nft_binary()
        if not nft:
            raise Unsupported("nft is not available")
        code, out, err = _run_command(
            [nft, "-j", "list", "ruleset"], timeout=10.0
        )
        if code != 0:
            text = (err or out or "").strip()
            if _is_permission_text(text):
                raise NeedsAdmin(
                    text or "root privileges are required to read the nft ruleset"
                )
            raise OpsError(text or f"nft list ruleset failed (exit {code})")
        parsed = parsers.parse_nft_ruleset_json(out)
        return {
            "backend": "nft",
            "enabled": True,
            "default_in": parsed.get("default_in", ""),
            "default_out": "",
            "can_toggle": False,
            "can_add": False,
            "can_delete": False,
            "rules": parsed.get("rules", []),
        }

    def _fw_run_ufw(self, args: List[str], timeout: float = 20.0) -> Tuple[int, str, str]:
        try:
            return _run_command(args, timeout=timeout)
        except OpsError as exc:
            # 超时/命令缺失等统一上抛；权限类错误在调用方按文本映射。
            if _is_permission_text(str(exc)):
                raise NeedsAdmin(str(exc)) from exc
            raise

    def firewall_set_enabled(self, enabled: bool) -> None:
        """启用/停用防火墙（仅 ufw：``ufw --force enable|disable``）。"""
        if not isinstance(enabled, bool):
            raise InvalidArg("enabled must be a boolean")
        backend = self._firewall_backend()
        if backend != "ufw":
            raise Unsupported(
                f"firewall backend {backend!r} does not support toggling"
            )
        self._fw_require_admin()
        ufw = ufw_binary()
        if not ufw:
            raise Unsupported("ufw is not available")
        code, out, err = self._fw_run_ufw(
            [ufw, "--force", "enable" if enabled else "disable"]
        )
        if code != 0:
            text = (err or out or "").strip()
            if _is_permission_text(text):
                raise NeedsAdmin(text or "root privileges are required")
            raise OpsError(text or f"ufw failed (exit {code})")

    def firewall_add(self, rule: Dict[str, Any]) -> None:
        """新增 ufw 规则：``ufw [allow|deny] [out] <port>[/<proto>]``。

        ``direction=out`` 时插入 ``out``；协议 ``any`` 时省略 ``/<proto>``；
        支持 ``p1:p2`` 端口范围。名称仅校验（不在 ufw 命令中使用）。
        """
        try:
            norm = parsers.normalize_firewall_rule(rule, allow_range=True)
        except ValueError as exc:
            raise InvalidArg(str(exc)) from exc
        backend = self._firewall_backend()
        if backend != "ufw":
            raise Unsupported(
                f"firewall backend {backend!r} does not support adding rules"
            )
        self._fw_require_admin()
        ufw = ufw_binary()
        if not ufw:
            raise Unsupported("ufw is not available")
        args = _ufw_add_args(ufw, norm)
        code, out, err = self._fw_run_ufw(args)
        if code != 0:
            text = (err or out or "").strip()
            if _is_permission_text(text):
                raise NeedsAdmin(text or "root privileges are required")
            raise OpsError(text or f"ufw failed (exit {code})")
        return None

    def firewall_delete(self, rule_id: str) -> None:
        """删除 ufw 规则：``ufw --force delete <num>``。

        ``rule_id`` 必须是 ``ufw status numbered`` 返回的权威编号（正整数）。
        """
        backend = self._firewall_backend()
        if backend != "ufw":
            raise Unsupported(
                f"firewall backend {backend!r} does not support deleting rules"
            )
        try:
            validated = parsers.validate_firewall_rule_id(rule_id)
        except ValueError as exc:
            raise InvalidArg(str(exc)) from exc
        text_id = validated.strip()
        if not text_id.isdigit() or int(text_id) <= 0:
            raise InvalidArg("invalid ufw rule id (expected a rule number)")
        self._fw_require_admin()
        ufw = ufw_binary()
        if not ufw:
            raise Unsupported("ufw is not available")
        num = str(int(text_id))
        code, out, err = self._fw_run_ufw([ufw, "--force", "delete", num])
        if code != 0:
            text = (err or out or "").strip()
            lower = text.lower()
            if _is_permission_text(text):
                raise NeedsAdmin(text or "root privileges are required")
            if any(
                token in lower
                for token in (
                    "could not delete",
                    "doesn't exist",
                    "does not exist",
                    "not found",
                    "invalid",
                    "\u627e\u4e0d\u5230",
                    "\u898b\u3064\u304b\u308a\u307e\u305b\u3093",
                )
            ):
                raise NotFound(text or f"ufw rule not found: {num}")
            raise OpsError(text or f"ufw delete failed (exit {code})")


# ---------------------------------------------------------------------------
# 网络 / 防火墙辅助（Task 9）

# ---------------------------------------------------------------------------

#: ``/etc/resolv.conf`` 路径（单测可 patch 为临时文件）。
RESOLV_CONF = "/etc/resolv.conf"
#: 防火墙后端探测结果缓存时间（秒）。
FIREWALL_CACHE_TTL = 30.0
#: 权限类错误文本（ufw / firewalld / nft 非 root 报错 → NeedsAdmin）。
_PERMISSION_TOKENS: Tuple[str, ...] = (
    "you need to be root",
    "must be root",
    "permission denied",
    "access denied",
    "access is denied",
    "operation not permitted",
    "not authorized",
    "requires root",
    "\u9700\u8981 root",
    "\u6a29\u9650",
    "\u6743\u9650",
)


def _is_permission_text(text: str) -> bool:
    lower = (text or "").lower()
    return any(token in lower for token in _PERMISSION_TOKENS)


def ip_binary() -> Optional[str]:
    """``ip`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("ip")


def ss_binary() -> Optional[str]:
    """``ss`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("ss")


def ufw_binary() -> Optional[str]:
    """``ufw`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("ufw")


def firewall_cmd_binary() -> Optional[str]:
    """``firewall-cmd`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("firewall-cmd")


def nft_binary() -> Optional[str]:
    """``nft`` 可执行文件路径；未安装返回 None。"""
    return shutil.which("nft")


def _ufw_add_args(ufw: str, rule: Dict[str, Any]) -> List[str]:
    """由归一化规则构造 ufw 新增命令 argv（纯函数，便于单测）。

    ``ufw [allow|deny] [out] <port>[/<proto>]``；协议 ``any`` 时省略
    ``/<proto>``；``p1:p2`` 范围原样传递。
    """
    action = "allow" if rule.get("action") == "allow" else "deny"
    protocol = str(rule.get("protocol") or "any")
    port = str(rule.get("port"))
    spec = f"{port}/{protocol}" if protocol in ("tcp", "udp") else port
    args = [ufw, action]
    if rule.get("direction") == "out":
        args.append("out")
    args.append(spec)
    return args


__all__ = [
    "ADMIN_GROUPS",
    "AUTOSTART_DIR",
    "DEFAULT_ADMIN_GROUP",
    "DEFAULT_LOGIN_SHELL",
    "FIREWALL_CACHE_TTL",
    "JOURNAL_LEVEL_MAP",
    "LINUX_LOG_FILES",
    "LOG_TAIL_BYTES",
    "LinuxBackend",
    "PROC_ROOT",
    "PSEUDO_FILESYSTEMS",
    "RC_LOCAL_PATH",
    "RESOLV_CONF",
    "SERVICE_ACTIONS",
    "_build_linux_user",
    "_clock_ticks",
    "_crontab_read",
    "_crontab_write",
    "_find_pwd_entry",
    "_is_disabled_shell",
    "_is_permission_text",
    "_list_grp_entries",
    "_list_pwd_entries",
    "_page_size",
    "_run_command",
    "_run_command_input",
    "_ufw_add_args",
    "crontab_binary",
    "firewall_cmd_binary",
    "ip_binary",
    "journalctl_binary",
    "nft_binary",
    "resolve_user",
    "ss_binary",
    "systemctl_binary",
    "systemd_running",
    "ufw_binary",
]
