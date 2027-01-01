"""Docker CLI 封装（Linux / Windows 共用，仅标准库 + ``docker`` 可执行文件）。

两个平台后端通过 :class:`DockerMixin` 复用同一组方法：

- 命令名：``config["docker_bin"] or "docker"``（后端属性 ``docker_bin``，
  由 API 注册时从配置同步；也可直接设置）。
- 所有命令以 argv 列表调用（``shell=False``），输出 UTF-8 解码
  （``errors="replace"``）。
- ``docker_status`` 永不抛异常：未安装 → ``installed=False``；已安装但守护
  进程不可用/超时 → ``installed=True, running=False``。
- 其它能力在未安装时抛 :class:`Unsupported`（API 501，前端显示不可用）；
  容器不存在 → :class:`NotFound`；权限不足 → :class:`NeedsAdmin`；其它失败
  → :class:`OpsError`。

数据结构见 ``platforms/base.py``：container ``{id, name, image, state, status,
ports, created}``；image ``{id, repository, tag, size, created}``。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from . import parsers
from .base import InvalidArg, NeedsAdmin, NotFound, OpsError, Unsupported

#: 容器操作白名单。
DOCKER_ACTIONS: Tuple[str, ...] = ("start", "stop", "restart", "rm")
#: 容器 id / 名称：首字符字母数字，其余允许字母数字、``_``、``.``、``-``（≤128）。
CONTAINER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}\Z")
#: 日志尾部条数：默认 200，夹取 1..2000。
DEFAULT_LOG_TAIL = 200
MAX_LOG_TAIL = 2000
#: ``docker version`` 探测超时（秒）：Docker Desktop 未启动时可能阻塞。
STATUS_TIMEOUT = 6.0
#: 列表类命令超时（秒）。
LIST_TIMEOUT = 20.0
#: 写操作超时（秒）。
ACTION_TIMEOUT = 30.0
#: 日志读取超时（秒）。
LOG_TIMEOUT = 20.0
_MAX_ERROR_CHARS = 500

_PERMISSION_TOKENS: Tuple[str, ...] = (
    "permission denied",
    "access is denied",
    "access denied",
    "operation not permitted",
    "got permission denied",
    "not authorized",
)
_NOT_FOUND_TOKENS: Tuple[str, ...] = (
    "no such container",
    "no such object",
    "no such image",
    "no such network",
    "not found",
    "does not exist",
)


# ---------------------------------------------------------------------------
# 参数校验与命令构造（纯函数）
# ---------------------------------------------------------------------------


def resolve_bin(value: Any) -> str:
    """把配置值/参数归一为 docker 可执行文件名（空 → ``"docker"``）。"""
    text = str(value or "").strip()
    return text or "docker"


def validate_container_id(container_id: Any) -> str:
    """校验容器 id / 名称；非法（含 ``;``、空格、斜杠、控制字符等）抛 :class:`InvalidArg`。"""
    if not isinstance(container_id, str) or not CONTAINER_ID_RE.match(container_id):
        raise InvalidArg(f"invalid container id or name: {container_id!r}")
    return container_id


def validate_action(action: Any) -> str:
    """校验容器动作白名单 ``start|stop|restart|rm``；非法抛 :class:`InvalidArg`。"""
    if not isinstance(action, str) or action not in DOCKER_ACTIONS:
        raise InvalidArg(
            f"invalid docker action: {action!r} (expected one of: {', '.join(DOCKER_ACTIONS)})"
        )
    return action


def clamp_tail(tail: Any) -> int:
    """把日志 ``tail`` 夹取到 1..2000；非法值回退默认 200。"""
    if isinstance(tail, bool):
        return DEFAULT_LOG_TAIL
    try:
        value = int(tail)
    except (TypeError, ValueError):
        return DEFAULT_LOG_TAIL
    return max(1, min(MAX_LOG_TAIL, value))


def build_action_args(binary: Any, container_id: Any, action: Any) -> List[str]:
    """构造容器操作 argv：``start|stop|restart <id>``；``rm`` 加 ``-f``。

    先校验 id 与动作（:class:`InvalidArg`），再构造 argv。
    """
    cid = validate_container_id(container_id)
    act = validate_action(action)
    args = [resolve_bin(binary), act]
    if act == "rm":
        args.append("-f")
    args.append(cid)
    return args


def build_logs_args(binary: Any, container_id: Any, tail: Any = DEFAULT_LOG_TAIL) -> List[str]:
    """构造日志 argv：``docker logs --tail <N> <id>``（N 夹取 1..2000）。"""
    cid = validate_container_id(container_id)
    return [resolve_bin(binary), "logs", "--tail", str(clamp_tail(tail)), cid]


# ---------------------------------------------------------------------------
# 子进程执行
# ---------------------------------------------------------------------------


def is_installed(binary: Any) -> bool:
    """docker 可执行文件是否存在于 PATH（或为可执行绝对路径）。"""
    return shutil.which(resolve_bin(binary)) is not None


def _decode(data: Optional[bytes]) -> str:
    return (data or b"").decode("utf-8", errors="replace")


def _shorten(text: str) -> str:
    text = (text or "").strip()
    if len(text) > _MAX_ERROR_CHARS:
        text = text[: _MAX_ERROR_CHARS] + "..."
    return text


def _run(
    args: List[str], timeout: float, merge_stderr: bool = False
) -> Tuple[int, str, str]:
    """运行 docker 命令（``shell=False``）→ ``(returncode, stdout, stderr)``。

    ``merge_stderr=True`` 时把 stderr 合并进 stdout（``docker logs`` 的容器
    输出可能在 stderr，需要保留顺序）。超时/启动失败抛 :class:`OpsError`；
    可执行文件缺失抛 :class:`Unsupported`。
    """
    try:
        if merge_stderr:
            proc = subprocess.run(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                shell=False,
            )
            return int(proc.returncode), _decode(proc.stdout), ""
        proc = subprocess.run(args, capture_output=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"docker command timed out after {timeout:g}s: {args[1] if len(args) > 1 else args[0]}") from exc
    except FileNotFoundError as exc:
        raise Unsupported(f"docker is not installed: {args[0]}") from exc
    except OSError as exc:
        raise OpsError(f"failed to run docker: {exc}") from exc
    return int(proc.returncode), _decode(proc.stdout), _decode(proc.stderr)


def _ensure_installed(binary: Any) -> str:
    name = resolve_bin(binary)
    if not is_installed(name):
        raise Unsupported(f"docker is not installed ({name})")
    return name


def _error_text(stderr: str, stdout: str, code: int) -> str:
    text = _shorten(stderr or stdout)
    return text or f"docker command failed (exit {code})"


def _raise_command_error(text: str, code: int) -> None:
    """按错误文本映射 docker 失败：权限 → NeedsAdmin，不存在 → NotFound，其它 OpsError。"""
    lower = (text or "").lower()
    if any(token in lower for token in _PERMISSION_TOKENS):
        raise NeedsAdmin(text or "permission denied running docker command")
    if any(token in lower for token in _NOT_FOUND_TOKENS):
        raise NotFound(text or "docker object not found")
    raise OpsError(text or f"docker command failed (exit {code})")


# ---------------------------------------------------------------------------
# 业务操作
# ---------------------------------------------------------------------------


def status(binary: Any = "docker") -> Dict[str, Any]:
    """Docker 状态：``{installed, version, running}``（永不抛异常）。

    ``installed`` 由 ``shutil.which`` 判定；``docker version --format
    '{{.Server.Version}}'`` 成功 → ``running=True`` 且 ``version`` 为服务端
    版本；失败/超时 → ``installed=True, running=False, version=""``。
    """
    name = resolve_bin(binary)
    if not is_installed(name):
        return {"installed": False, "version": "", "running": False}
    try:
        code, stdout, _stderr = _run(
            [name, "version", "--format", "{{.Server.Version}}"], STATUS_TIMEOUT
        )
    except (OpsError, Unsupported):
        return {"installed": True, "version": "", "running": False}
    if code != 0:
        return {"installed": True, "version": "", "running": False}
    version = ""
    for line in stdout.splitlines():
        line = line.strip()
        if line:
            version = line
            break
    return {"installed": True, "version": version, "running": True}


def containers(binary: Any = "docker") -> List[Dict[str, Any]]:
    """容器列表（``docker ps -a --format '{{json .}}'`` 逐行 JSON）。"""
    name = _ensure_installed(binary)
    code, stdout, stderr = _run(
        [name, "ps", "-a", "--format", "{{json .}}"], LIST_TIMEOUT
    )
    if code != 0:
        _raise_command_error(_error_text(stderr, stdout, code), code)
    return parsers.parse_docker_ps_json(stdout)


def images(binary: Any = "docker") -> List[Dict[str, Any]]:
    """镜像列表（``docker images --format '{{json .}}'`` 逐行 JSON）。"""
    name = _ensure_installed(binary)
    code, stdout, stderr = _run(
        [name, "images", "--format", "{{json .}}"], LIST_TIMEOUT
    )
    if code != 0:
        _raise_command_error(_error_text(stderr, stdout, code), code)
    return parsers.parse_docker_images_json(stdout)


def action_cmd(binary: Any, container_id: Any, action: Any) -> None:
    """启动/停止/重启/删除容器（``rm`` 自动加 ``-f``）。

    先校验参数（:class:`InvalidArg`），未安装抛 :class:`Unsupported`，
    失败按错误文本映射（NotFound / NeedsAdmin / OpsError）。
    """
    args = build_action_args(binary, container_id, action)
    name = _ensure_installed(binary)
    args[0] = name
    code, stdout, stderr = _run(args, ACTION_TIMEOUT)
    if code != 0:
        _raise_command_error(_error_text(stderr, stdout, code), code)


def logs(binary: Any, container_id: Any, tail: Any = DEFAULT_LOG_TAIL) -> List[str]:
    """读取容器日志尾部 → 行列表（stdout/stderr 合并；每行不含换行符）。

    ``tail`` 夹取 1..2000；UTF-8 解码（``errors="replace"``）。未安装 →
    :class:`Unsupported`；容器不存在 → :class:`NotFound`。
    """
    args = build_logs_args(binary, container_id, tail)
    name = _ensure_installed(binary)
    args[0] = name
    code, stdout, _stderr = _run(args, LOG_TIMEOUT, merge_stderr=True)
    if code != 0:
        _raise_command_error(_error_text("", stdout, code), code)
    return stdout.splitlines()


# ---------------------------------------------------------------------------
# 后端混入
# ---------------------------------------------------------------------------


class DockerMixin:
    """为平台后端提供 Docker 能力（与 ``base.Backend`` 契约一致）。

    子类可设置实例/类属性 ``docker_bin``（配置值，空串表示 ``"docker"``）。
    """

    docker_bin: str = ""

    def _docker_command(self) -> str:
        """当前配置解析出的 docker 可执行名（``docker_bin`` 或 ``"docker"``）。"""
        return resolve_bin(getattr(self, "docker_bin", ""))

    def docker_status(self) -> Dict[str, Any]:
        """Docker 状态：``{installed, running, version}``（不抛异常）。"""
        return status(self._docker_command())

    def docker_containers(self) -> List[Dict[str, Any]]:
        """容器列表；未安装抛 :class:`Unsupported`。"""
        return containers(self._docker_command())

    def docker_images(self) -> List[Dict[str, Any]]:
        """镜像列表；未安装抛 :class:`Unsupported`。"""
        return images(self._docker_command())

    def docker_action(self, container_id: str, action: str) -> None:
        """容器操作；``action`` ∈ start/stop/restart/rm（rm 加 ``-f``）。"""
        action_cmd(self._docker_command(), container_id, action)

    def docker_logs(self, container_id: str, tail: int = DEFAULT_LOG_TAIL) -> List[str]:
        """容器日志尾部（行列表）；``tail`` 夹取 1..2000。"""
        return logs(self._docker_command(), container_id, tail)

    def docker_capability(self) -> Dict[str, Any]:
        """能力矩阵中的 docker 项（反映配置的 ``docker_bin``）。"""
        if not is_installed(self._docker_command()):
            return {"available": False, "reason": "not_installed"}
        return {"available": True}


__all__ = [
    "ACTION_TIMEOUT",
    "CONTAINER_ID_RE",
    "DEFAULT_LOG_TAIL",
    "DOCKER_ACTIONS",
    "DockerMixin",
    "LIST_TIMEOUT",
    "LOG_TIMEOUT",
    "MAX_LOG_TAIL",
    "STATUS_TIMEOUT",
    "action_cmd",
    "build_action_args",
    "build_logs_args",
    "clamp_tail",
    "containers",
    "images",
    "is_installed",
    "logs",
    "resolve_bin",
    "status",
    "validate_action",
    "validate_container_id",
]
