"""面板更新：检查 GitHub 最新版本 + 一键自更新（下载 → 校验 → 覆盖 → 重启）。

- ``check_for_update()``：读取远端 ``ayane_panel/__init__.py`` 中的 ``VERSION``，与本地比较。
- ``Updater``：后台线程下载最新源码 tarball，做安全解压与路径校验后覆盖代码目录
  （**不会触碰** config.json / data/ / .git 等），然后触发重启：

  1. Linux systemd：若当前进程是该服务单元的主进程且单元 ``Restart=always``，
     直接退出，由 systemd 自动拉起新版本；否则用 ``systemd-run``（如可用）调度
     ``systemctl restart``，再回退为后台 ``systemctl restart``。
  2. 其他环境（Windows / 无 systemd 手动运行）：写出独立的重启助手脚本，
     等待旧进程退出后以相同 Python 与参数拉起新进程；当前进程随后 ``os._exit(0)``。

只依赖 Python 标准库。远端地址可用环境变量覆盖：
``AYANE_UPDATE_VERSION_URL``、``AYANE_UPDATE_TARBALL``。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import VERSION
from .errors import ApiError


class UpdateError(Exception):
    """更新流程内部错误（下载/解压/复制失败等）。"""

DEFAULT_VERSION_URL = (
    "https://raw.githubusercontent.com/NEXUS-desig/ayane-panel/main/ayane_panel/__init__.py"
)
DEFAULT_TARBALL_URL = (
    "https://github.com/NEXUS-desig/ayane-panel/archive/refs/heads/main.tar.gz"
)
UPDATE_LOG_MAX = 200
DOWNLOAD_MAX_BYTES = 100 * 1024 * 1024
DOWNLOAD_TIMEOUT = 120.0
CHECK_TIMEOUT = 8.0

_VERSION_RE = re.compile(r"""VERSION\s*=\s*["']([^"']+)["']""")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SKIP_DIR_NAMES = frozenset({".git", ".superpowers", "__pycache__"})
_SKIP_TOP_DIRS = frozenset({"data"})
_SKIP_TOP_FILES = frozenset({"config.json"})


def version_url() -> str:
    return os.environ.get("AYANE_UPDATE_VERSION_URL") or DEFAULT_VERSION_URL


def tarball_url() -> str:
    return os.environ.get("AYANE_UPDATE_TARBALL") or DEFAULT_TARBALL_URL


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_version(text: Any) -> Optional[Tuple[int, ...]]:
    """``"1.2.3"`` → ``(1, 2, 3)``；非法返回 None。"""
    if not isinstance(text, str):
        return None
    raw = text.strip().lstrip("vV")
    if not raw:
        return None
    parts = raw.split(".")
    out: List[int] = []
    for part in parts:
        if not part.isdigit():
            return None
        out.append(int(part))
    return tuple(out) or None


def is_newer(latest: Optional[str], current: Optional[str]) -> bool:
    """latest 是否比 current 新（语义化数字比较；任一方非法 → False）。"""
    a = parse_version(latest)
    b = parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def _http_get(url: str, timeout: float, max_bytes: int = 65536) -> bytes:
    req = urllib.request.Request(
        url, headers={"User-Agent": "AyanePanel/%s" % VERSION}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read(max_bytes + 1)[:max_bytes]


def fetch_latest_version(timeout: float = CHECK_TIMEOUT) -> str:
    """从远端 ``__init__.py`` 解析 VERSION。失败抛 UpdateError。"""
    try:
        raw = _http_get(version_url(), timeout)
    except Exception as exc:  # noqa: BLE001 - 网络错误统一转为 UpdateError
        raise UpdateError("failed to fetch latest version: %s" % exc) from exc
    text = raw.decode("utf-8", errors="replace")
    m = _VERSION_RE.search(text)
    if not m or parse_version(m.group(1)) is None:
        raise UpdateError("invalid version response from update server")
    return m.group(1).strip()


def check_for_update(
    current: Optional[str] = None,
    fetcher: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """检查是否有新版本；网络失败不抛异常，而是返回 error 字段。"""
    cur = current or VERSION
    latest: Optional[str] = None
    error: Optional[str] = None
    try:
        latest = (fetcher or fetch_latest_version)()
    except Exception as exc:  # noqa: BLE001 - 检查失败以数据返回给前端
        error = (str(exc) or exc.__class__.__name__)[:300]
    return {
        "current": cur,
        "latest": latest,
        "update_available": bool(is_newer(latest, cur)),
        "version_url": version_url(),
        "tarball_url": tarball_url(),
        "checked_at": _iso_now(),
        "error": error,
    }


def safe_extract_tar(tar_path: str, dest: str) -> None:
    """安全解压 tar（拒绝绝对路径、``..``、符号链接/硬链接、设备文件）。"""
    dest_real = os.path.realpath(dest)
    os.makedirs(dest_real, exist_ok=True)
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            name = member.name.replace("\\", "/")
            if (
                not name
                or name.startswith("/")
                or _DRIVE_RE.match(name)
                or ".." in [p for p in name.split("/") if p]
            ):
                raise UpdateError("unsafe path in archive: %r" % member.name)
            if member.issym() or member.islnk():
                raise UpdateError("links are not allowed in archive: %r" % member.name)
            if not (member.isfile() or member.isdir()):
                continue
            target = os.path.realpath(os.path.join(dest_real, name))
            if os.path.commonpath([dest_real, target]) != dest_real:
                raise UpdateError("unsafe path in archive: %r" % member.name)
            tf.extract(member, dest_real)


def find_source_root(extracted_dir: str) -> Optional[str]:
    """在解压目录中查找包含 ``panel.py`` 与 ``ayane_panel/`` 的根目录。"""
    candidates = [extracted_dir]
    try:
        for entry in os.listdir(extracted_dir):
            p = os.path.join(extracted_dir, entry)
            if os.path.isdir(p):
                candidates.append(p)
    except OSError:
        return None
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "panel.py")) and os.path.isdir(
            os.path.join(cand, "ayane_panel")
        ):
            return cand
    return None


def read_version_from_tree(root: str) -> Optional[str]:
    """读取源码树里 ``ayane_panel/__init__.py`` 的 VERSION（无则 None）。"""
    path = os.path.join(root, "ayane_panel", "__init__.py")
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _VERSION_RE.search(text)
    return m.group(1).strip() if m else None


def copy_code_tree(src_root: Path, code_dir: Path) -> int:
    """把源码树覆盖复制到代码目录（跳过 data/、config.json、.git、__pycache__ 等）。

    返回复制的文件数。若目标写入失败会抛 UpdateError。
    """
    count = 0
    src_root = Path(src_root)
    code_dir = Path(code_dir)
    try:
        code_dir.mkdir(parents=True, exist_ok=True)
        for cur_root, dirs, files in os.walk(src_root):
            rel = os.path.relpath(cur_root, src_root)
            rel_norm = "" if rel == "." else rel.replace("\\", "/")
            top_level = rel_norm == ""
            # 剪枝：跳过 .git / .superpowers / __pycache__；顶层另外跳过 data/
            dirs[:] = [
                d
                for d in dirs
                if d not in _SKIP_DIR_NAMES and not (top_level and d in _SKIP_TOP_DIRS)
            ]
            dest_dir = code_dir if top_level else code_dir / rel_norm
            dest_dir.mkdir(parents=True, exist_ok=True)
            for fname in files:
                if fname.endswith(".pyc"):
                    continue
                if top_level and fname in _SKIP_TOP_FILES:
                    continue
                src_file = os.path.join(cur_root, fname)
                if os.path.islink(src_file):
                    continue
                shutil.copy2(src_file, dest_dir / fname)
                count += 1
    except OSError as exc:
        raise UpdateError("failed to copy updated files: %s" % exc) from exc
    return count


# ---------------------------------------------------------------------------
# Restart helper (manual mode: Windows / no systemd)
# ---------------------------------------------------------------------------
HELPER_SCRIPT = '''\
import ctypes, os, subprocess, sys, time


def alive(pid):
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k = ctypes.windll.kernel32
        h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        with open("/proc/%d/stat" % int(pid), "r") as fh:
            data = fh.read()
        rp = data.rfind(")")
        if rp != -1 and rp + 2 < len(data) and data[rp + 2] == "Z":
            return False  # 僵尸进程视为已退出（避免等待未回收的子进程）
    except OSError:
        pass
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def main():
    old_pid = int(sys.argv[1])
    python = sys.argv[2]
    panel = sys.argv[3]
    config = sys.argv[4]
    cwd = sys.argv[5]
    for _ in range(150):
        if not alive(old_pid):
            break
        time.sleep(0.2)
    kw = dict(cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([python, panel, "--config", config], **kw)
    try:
        os.unlink(__file__)
    except OSError:
        pass


if __name__ == "__main__":
    main()
'''


def systemd_unit_for_self() -> Optional[str]:
    """Linux：当前进程若是 systemd 服务单元的主进程，返回单元名（如 ``ayane-panel.service``）。"""
    if os.name == "nt" or not os.path.isdir("/run/systemd/system"):
        return None
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    unit: Optional[str] = None
    for line in cgroup.splitlines():
        path = line.rsplit(":", 1)[-1].strip()
        for part in reversed(path.split("/")):
            if part.endswith(".service"):
                unit = part
                break
        if unit:
            break
    if not unit or not shutil.which("systemctl"):
        return None
    try:
        out = subprocess.run(
            ["systemctl", "show", "-p", "MainPID", "--value", unit],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            shell=False,
        )
        text = out.stdout.decode("utf-8", errors="replace").strip()
        if text == str(os.getpid()):
            return unit
    except Exception:  # noqa: BLE001
        return None
    return None


def _systemd_restart_policy(unit: str) -> str:
    try:
        out = subprocess.run(
            ["systemctl", "show", "-p", "Restart", "--value", unit],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            shell=False,
        )
        return out.stdout.decode("utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        return ""


class Updater:
    """面板自更新管理器（每个应用一个实例，挂在 ``app.updater``）。"""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._lock = threading.RLock()
        self._state: Dict[str, Any] = self._fresh_state()
        self.code_dir: Path = Path(__file__).resolve().parent.parent
        #: 测试可替换（例如替换为不真正退出的重启用钩子）
        self._exit_hook: Optional[Callable[[int], None]] = None

    @staticmethod
    def _fresh_state() -> Dict[str, Any]:
        return {
            "state": "idle",  # idle | updating | restarting | error
            "log": [],
            "error": None,
            "target_version": None,
            "started_at": None,
            "finished_at": None,
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            st = dict(self._state)
            st["log"] = list(self._state["log"])
            return st

    def _set(self, **kw: Any) -> None:
        with self._lock:
            self._state.update(kw)

    def _log(self, msg: str) -> None:
        text = str(msg).strip()
        if not text:
            return
        lines = text.splitlines()
        with self._lock:
            log: List[str] = self._state["log"]
            for line in lines:
                log.append(line[:1000])
            if len(log) > UPDATE_LOG_MAX:
                del log[: len(log) - UPDATE_LOG_MAX]

    def _audit(self, action: str, ok: bool = True, detail: str = "") -> None:
        audit = getattr(self.app, "audit", None)
        if audit is None:
            return
        try:
            audit.log(action, target="panel", ok=ok, detail=detail[:300], user="system", ip="")
        except Exception:  # noqa: BLE001 - 审计失败不影响更新
            pass

    def start_update(self) -> Dict[str, Any]:
        """开始后台更新；若已在更新/重启中 → ApiError(err.exists, 409)。"""
        with self._lock:
            if self._state["state"] in ("updating", "restarting"):
                raise ApiError("err.exists", 409, "an update is already in progress")
            self._state = self._fresh_state()
            self._state["state"] = "updating"
            self._state["started_at"] = _iso_now()
        thread = threading.Thread(target=self._run_update, name="ayane-updater", daemon=True)
        thread.start()
        return {"task_id": "panel"}

    def _download(self, url: str, dest_path: str, timeout: float = DOWNLOAD_TIMEOUT) -> int:
        req = urllib.request.Request(
            url, headers={"User-Agent": "AyanePanel/%s" % VERSION}
        )
        total = 0
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest_path, "wb") as fh:  # noqa: S310
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > DOWNLOAD_MAX_BYTES:
                    raise UpdateError("download too large")
                fh.write(chunk)
        return total

    def _run_update(self) -> None:
        target_version: Optional[str] = None
        tmpdir: Optional[str] = None
        try:
            url = tarball_url()
            self._log("开始更新（当前版本 %s）" % VERSION)
            self._log("下载源码: %s" % url)
            tmpdir = tempfile.mkdtemp(prefix="ayane-update-")
            tar_path = os.path.join(tmpdir, "src.tar.gz")
            size = self._download(url, tar_path)
            self._log("下载完成: %.1f KB" % (size / 1024.0))
            extract_dir = os.path.join(tmpdir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            safe_extract_tar(tar_path, extract_dir)
            self._log("解压完成")
            root = find_source_root(extract_dir)
            if not root:
                raise UpdateError("downloaded archive does not contain panel.py / ayane_panel/")
            target_version = read_version_from_tree(root)
            if target_version:
                self._set(target_version=target_version)
                self._log("目标版本: %s" % target_version)
            self._log("写入代码目录: %s" % self.code_dir)
            copied = copy_code_tree(Path(root), self.code_dir)
            self._log("代码已更新（%d 个文件）" % copied)
            shutil.rmtree(tmpdir, ignore_errors=True)
            tmpdir = None
            self._set(state="restarting", target_version=target_version)
            self._log("准备重启面板…")
            self._audit("panel.update", ok=True, detail="updated to %s" % (target_version or "?"))
            self._trigger_restart()
            time.sleep(0.6)
            self._exit_process(0)
        except Exception as exc:  # noqa: BLE001 - 任何失败都记录到状态里
            msg = (str(exc) or exc.__class__.__name__)[:300]
            self._set(state="error", error=msg, finished_at=_iso_now())
            self._log("更新失败: %s" % msg)
            self._audit("panel.update", ok=False, detail=msg)
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    def _exit_process(self, code: int) -> None:
        if self._exit_hook is not None:
            self._exit_hook(code)
            return
        os._exit(code)

    def _trigger_restart(self) -> None:
        unit = systemd_unit_for_self()
        if unit:
            policy = _systemd_restart_policy(unit)
            if policy == "always":
                self._log("systemd 单元 %s 为 Restart=always，退出后自动拉起新版本" % unit)
                return
            if shutil.which("systemd-run"):
                subprocess.Popen(
                    [
                        "systemd-run",
                        "--quiet",
                        "--collect",
                        "--on-active=1",
                        "--unit=ayane-panel-restart-%d" % os.getpid(),
                        "/bin/systemctl",
                        "restart",
                        unit,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._log("已调度 systemd 重启（systemd-run）")
                return
            subprocess.Popen(
                ["systemctl", "restart", unit],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._log("已调用 systemctl restart %s" % unit)
            return
        # 手动模式（Windows / 非 systemd）：写出重启助手并启动
        helper_path = os.path.join(
            tempfile.gettempdir(), "ayane-panel-restart-%d.py" % os.getpid()
        )
        with open(helper_path, "w", encoding="utf-8") as fh:
            fh.write(HELPER_SCRIPT)
        panel_py = str(self.code_dir / "panel.py")
        config_path = str(getattr(self.app, "config_path", "") or "")
        argv = [
            sys.executable,
            helper_path,
            str(os.getpid()),
            sys.executable,
            panel_py,
            config_path,
            str(self.code_dir),
        ]
        kwargs: Dict[str, Any] = dict(
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(argv, **kwargs)
        self._log("已启动重启助手，旧进程退出后自动拉起新版本")
