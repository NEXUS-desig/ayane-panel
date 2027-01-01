"""平台适配层基础：异常、统一 ``Backend`` 契约与静态能力探测。

``linux.py`` / ``windows.py`` 各自实现本文件声明的同一组方法；业务层
（``sampler.py``、``api/*``）只调用 ``Backend`` 接口，不写平台分支。

异常约定
--------
``Unsupported`` / ``NeedsAdmin`` / ``NotFound`` / ``InvalidArg`` / ``OpsError``
均继承 :class:`PlatformError` 并带 ``.code`` 属性（``err.unsupported`` /
``err.needs_admin`` / ``err.not_found`` / ``err.invalid_arg`` / ``err.op_failed``），
``ayane_panel.errors.platform_error_mapper`` 据此映射为统一错误信封。
可在构造时用 ``code=`` 覆盖（例如 ``InvalidArg("...", code="err.not_text")``）。

通用数据结构（返回值均为普通 dict/list，可直接 JSON 序列化）
------------------------------------------------------------
- process   ``{pid, ppid, name, user, cpu_percent, mem_percent, mem_rss, status, cmdline}``
- service   ``{name, display_name, status, start_type, description}``
  （``status`` 归一为 ``running|stopped|other``）
- task      ``{id, name, schedule, command, enabled, next_run}``
- startup   ``{id, name, command, source, enabled, can_toggle}``
- user      ``{username, uid, groups, home, shell, description, disabled, admin}``
- group     ``{name, gid, members}``
- container ``{id, name, image, state, status, ports, created}``
- interface ``{name, mac, addresses: [{family, address, prefix}], up}``
- port      ``{proto, address, port, pid, process}``
- firewall  ``{backend, enabled, default_in, can_toggle, can_add, can_delete,
  rules: [{id, name, direction, action, protocol, port, enabled}]}``
"""

from __future__ import annotations

import os
import platform
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

# ``GET /api/capabilities`` 返回的模块键（顺序固定）。
CAPABILITY_MODULES: Tuple[str, ...] = (
    "processes",
    "services",
    "logs",
    "tasks",
    "startup",
    "users",
    "docker",
    "network",
    "firewall",
    "terminal",
    "files",
    "metrics",
)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class PlatformError(Exception):
    """平台层异常基类。

    ``code`` 为 ``err.*`` 错误码；``data`` 为可选结构化附加信息。
    """

    code: str = "err.op_failed"

    def __init__(
        self,
        message: str = "",
        code: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        if isinstance(code, str) and code:
            self.code = code
        self.data: Optional[Dict[str, Any]] = data if isinstance(data, dict) else None
        super().__init__(message or self.code)


class Unsupported(PlatformError):
    """当前平台/后端不支持该能力（501）。"""

    code = "err.unsupported"


class NeedsAdmin(PlatformError):
    """该操作需要管理员 / root 权限（403）。"""

    code = "err.needs_admin"


class NotFound(PlatformError):
    """目标对象不存在（404）。"""

    code = "err.not_found"


class InvalidArg(PlatformError):
    """参数不合法（400）；可用 ``code=`` 指定更具体的错误码。"""

    code = "err.invalid_arg"


class OpsError(PlatformError):
    """平台操作失败（500）；可用 ``code=`` 指定更具体的错误码。"""

    code = "err.op_failed"


# ---------------------------------------------------------------------------
# Backend 基类
# ---------------------------------------------------------------------------


class Backend:
    """跨平台运维后端接口。

    未实现的方法默认抛出 :class:`Unsupported`；``linux.py`` / ``windows.py``
    按能力逐步覆盖。静态信息辅助方法（``hostname``/``version``/``kernel``/
    ``arch``/``cpu_model``/``cpu_count``）提供基于标准库的默认实现。
    """

    #: 平台标识：``"linux"`` / ``"windows"``
    os_name: str = ""
    #: 人类可读系统名称（如 ``"Ubuntu 24.04.1 LTS"`` / ``"Windows 11 Pro"``）
    os_label: str = ""

    # -- 身份与静态信息 -------------------------------------------------

    def hostname(self) -> str:
        """主机名。"""
        return platform.node() or ""

    def is_admin(self) -> bool:
        """当前进程是否具备管理员 / root 权限。"""
        raise Unsupported("is_admin is not implemented")

    def current_user(self) -> str:
        """当前运行账号用户名。"""
        raise Unsupported("current_user is not implemented")

    def version(self) -> str:
        """系统版本（Linux 为 VERSION_ID，Windows 为 DisplayVersion）。"""
        return platform.release()

    def kernel(self) -> str:
        """内核 / 系统构建版本（``platform.version()`` / ``uname -r``）。"""
        return platform.version()

    def arch(self) -> str:
        """CPU 架构（如 ``x86_64`` / ``AMD64``）。"""
        return platform.machine()

    def cpu_model(self) -> str:
        """CPU 型号字符串。"""
        return platform.processor() or ""

    def cpu_count(self) -> int:
        """逻辑 CPU 数量（至少 1）。"""
        try:
            count = os.cpu_count()
        except Exception:  # noqa: BLE001
            count = None
        return int(count) if count else 1

    def boot_time(self) -> float:
        """系统启动时间（Unix epoch 秒）。"""
        return time.time() - float(self.uptime())

    def static_info(self) -> Dict[str, Any]:
        """主机静态信息（与 ``/api/stats`` 的 ``host`` 结构一致）。

        返回 ``{hostname, os, os_label, version, kernel, arch, cpu_model,
        cpu_count, boot_time, is_admin, user}``；单项失败时退回安全默认值。
        """

        def safe(func: Any, default: Any) -> Any:
            try:
                return func()
            except Exception:  # noqa: BLE001
                return default

        return {
            "hostname": str(safe(self.hostname, "") or ""),
            "os": self.os_name,
            "os_label": self.os_label or self.os_name,
            "version": str(safe(self.version, "") or ""),
            "kernel": str(safe(self.kernel, "") or ""),
            "arch": str(safe(self.arch, "") or ""),
            "cpu_model": str(safe(self.cpu_model, "") or ""),
            "cpu_count": int(safe(self.cpu_count, 1) or 1),
            "boot_time": float(safe(self.boot_time, 0.0) or 0.0),
            "is_admin": bool(safe(self.is_admin, False)),
            "user": str(safe(self.current_user, "") or ""),
        }

    # -- 系统指标 -------------------------------------------------------

    def cpu_times(self) -> Dict[str, Any]:
        """累计 CPU 时间（单位由后端自定，仅用于两次采样求差）。

        返回 ``{"all": (idle, total), "cores": [(idle, total), ...]}``；
        ``idle`` 为累计空闲时间，``total`` 为累计总时间（含 ``idle``）。
        """
        raise Unsupported("cpu_times is not implemented")

    def memory(self) -> Dict[str, int]:
        """内存与交换区用量（字节）。

        返回 ``{"total", "used", "available", "swap_total", "swap_used"}``。
        """
        raise Unsupported("memory is not implemented")

    def loadavg(self) -> Optional[List[float]]:
        """1/5/15 分钟平均负载；无该概念的平台（Windows）返回 ``None``。"""
        raise Unsupported("loadavg is not implemented")

    def disk_usage(self) -> List[Dict[str, Any]]:
        """磁盘/卷用量列表。

        每项 ``{mount, device, fstype, total, used, free, percent}``。
        """
        raise Unsupported("disk_usage is not implemented")

    def disk_io(self) -> Dict[str, Tuple[int, int]]:
        """累计磁盘 IO 字节数：``{device: (read_bytes, write_bytes)}``。"""
        raise Unsupported("disk_io is not implemented")

    def net_io(self) -> Dict[str, Tuple[int, int]]:
        """累计网卡流量字节数：``{iface: (rx_bytes, tx_bytes)}``。"""
        raise Unsupported("net_io is not implemented")

    def uptime(self) -> float:
        """系统运行时长（秒）。"""
        raise Unsupported("uptime is not implemented")

    # -- 进程 -----------------------------------------------------------

    def list_processes(self) -> List[Dict[str, Any]]:
        """进程列表（process 结构见模块文档）。"""
        raise Unsupported("list_processes is not implemented")

    def kill_process(self, pid: int, force: bool = False) -> None:
        """结束进程；``force=True`` 时强杀。非法 PID 抛 :class:`InvalidArg`。"""
        raise Unsupported("kill_process is not implemented")

    # -- 服务 -----------------------------------------------------------

    def list_services(self) -> List[Dict[str, Any]]:
        """服务列表（service 结构见模块文档）。"""
        raise Unsupported("list_services is not implemented")

    def service_action(self, name: str, action: str) -> None:
        """服务操作；``action`` 为 ``start|stop|restart|enable|disable``。"""
        raise Unsupported("service_action is not implemented")

    # -- 日志 -----------------------------------------------------------

    def log_sources(self) -> List[Dict[str, Any]]:
        """可用日志源列表（每项含 ``id`` / ``name`` 等）。"""
        raise Unsupported("log_sources is not implemented")

    def read_log(
        self,
        source: str,
        limit: int = 200,
        query: str = "",
        level: str = "",
    ) -> List[str]:
        """读取日志尾部（新→旧或旧→新由实现约定，返回文本行列表）。"""
        raise Unsupported("read_log is not implemented")

    # -- 计划任务 -------------------------------------------------------

    def list_tasks(self) -> List[Dict[str, Any]]:
        """计划任务列表（task 结构见模块文档）。"""
        raise Unsupported("list_tasks is not implemented")

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """创建计划任务；``data`` 为校验后的任务描述。"""
        raise Unsupported("create_task is not implemented")

    def task_action(self, task_id: str, action: str) -> None:
        """任务操作；``action`` 为 ``enable|disable|run|delete``。"""
        raise Unsupported("task_action is not implemented")

    # -- 启动项 ---------------------------------------------------------

    def list_startup(self) -> List[Dict[str, Any]]:
        """启动项列表（startup 结构见模块文档）。"""
        raise Unsupported("list_startup is not implemented")

    def startup_toggle(self, item_id: str, enable: bool) -> None:
        """启用/停用（或删除）启动项。"""
        raise Unsupported("startup_toggle is not implemented")

    # -- 用户与组 -------------------------------------------------------

    def list_users(self) -> List[Dict[str, Any]]:
        """本地用户列表（user 结构见模块文档）。"""
        raise Unsupported("list_users is not implemented")

    def list_groups(self) -> List[Dict[str, Any]]:
        """本地组列表（group 结构见模块文档）。"""
        raise Unsupported("list_groups is not implemented")

    def create_user(
        self,
        username: str,
        password: str,
        admin: bool = False,
        description: str = "",
    ) -> Dict[str, Any]:
        """新建本地用户。"""
        raise Unsupported("create_user is not implemented")

    def delete_user(self, username: str) -> None:
        """删除本地用户。"""
        raise Unsupported("delete_user is not implemented")

    def user_action(self, username: str, action: str, value: Any = None) -> None:
        """用户操作；``action`` 为 ``lock|unlock|set_password|add_group|remove_group``。"""
        raise Unsupported("user_action is not implemented")

    # -- 容器（Docker） -------------------------------------------------

    def docker_status(self) -> Dict[str, Any]:
        """Docker 状态：``{installed, running, version}``。"""
        raise Unsupported("docker_status is not implemented")

    def docker_containers(self) -> List[Dict[str, Any]]:
        """容器列表（container 结构见模块文档）。"""
        raise Unsupported("docker_containers is not implemented")

    def docker_images(self) -> List[Dict[str, Any]]:
        """镜像列表。"""
        raise Unsupported("docker_images is not implemented")

    def docker_action(self, container_id: str, action: str) -> None:
        """容器操作；``action`` 为 ``start|stop|restart|rm``。"""
        raise Unsupported("docker_action is not implemented")

    def docker_logs(self, container_id: str, tail: int = 200) -> List[str]:
        """容器日志尾部。"""
        raise Unsupported("docker_logs is not implemented")

    # -- 网络 -----------------------------------------------------------

    def network_info(self) -> Dict[str, Any]:
        """网络概览：``{interfaces, gateways, dns}``。"""
        raise Unsupported("network_info is not implemented")

    def listening_ports(self) -> List[Dict[str, Any]]:
        """监听端口列表（port 结构见模块文档）。"""
        raise Unsupported("listening_ports is not implemented")

    def list_connections(self) -> List[Dict[str, Any]]:
        """已建立连接列表。"""
        raise Unsupported("list_connections is not implemented")

    # -- 防火墙 ---------------------------------------------------------

    def firewall_status(self) -> Dict[str, Any]:
        """防火墙状态与规则（firewall 结构见模块文档）。"""
        raise Unsupported("firewall_status is not implemented")

    def firewall_set_enabled(self, enabled: bool) -> None:
        """启用/停用防火墙总开关。"""
        raise Unsupported("firewall_set_enabled is not implemented")

    def firewall_add(self, rule: Dict[str, Any]) -> Any:
        """新增防火墙规则；返回规则 id（或 ``None``）。"""
        raise Unsupported("firewall_add is not implemented")

    def firewall_delete(self, rule_id: str) -> None:
        """删除/停用防火墙规则。"""
        raise Unsupported("firewall_delete is not implemented")

    # -- 终端 -----------------------------------------------------------

    def spawn_terminal(self, cols: int = 80, rows: int = 24) -> Any:
        """启动交互式终端会话（返回平台句柄，由 ``terminal.py`` 驱动）。"""
        raise Unsupported("spawn_terminal is not implemented")

    # -- 能力 -----------------------------------------------------------

    def capabilities(self) -> Dict[str, Dict[str, Any]]:
        """静态能力矩阵：``{module: {available: bool, reason?: str}}``。

        所有平台共有的模块默认 ``available: True``；需要提权的模块在非
        管理员下仍可用（只读），仅写操作抛 :class:`NeedsAdmin`。真正可能
        缺失的能力（如 Docker CLI 未安装）标记 ``available: False`` 并给出
        ``reason``（``needs_admin|not_installed|unsupported``）。
        """
        caps: Dict[str, Dict[str, Any]] = {
            name: {"available": True} for name in CAPABILITY_MODULES
        }
        if shutil.which("docker") is None:
            caps["docker"] = {"available": False, "reason": "not_installed"}
        return caps


__all__ = [
    "Backend",
    "CAPABILITY_MODULES",
    "InvalidArg",
    "NeedsAdmin",
    "NotFound",
    "OpsError",
    "PlatformError",
    "Unsupported",
]
