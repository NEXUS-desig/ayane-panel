"""系统指标采样线程与历史环形缓冲。

``Sampler`` 在后台 daemon 线程中按 ``interval`` 秒调用 :class:`Backend`
采集 CPU / 内存 / 磁盘 / 网络 / Top 进程，维护最近 ``HISTORY_MAX``（300）
个历史点，并保存最近一次完整快照。``snapshot()`` 只在锁内拷贝数据，不触发
采样，供 ``GET /api/stats`` 毫秒级返回。

计算口径：
- CPU%：两次 ``cpu_times()`` 差值 ``(Δtotal - Δidle) / Δtotal * 100``，首次 0；
- 内存%：``used / total * 100``；
- 速率（网络/磁盘 IO）：累计字节差 ``Δbytes / Δt``，首次 0，计数回退视为 0；
- ``top_processes``：按 ``cpu_percent`` 降序取前 5（后端未实现进程列表时为空）。
"""

from __future__ import annotations

import copy
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .platforms.base import CAPABILITY_MODULES

HISTORY_MAX = 300
HISTORY_KEYS: Tuple[str, ...] = ("ts", "cpu", "mem", "rx", "tx", "disk_r", "disk_w")
DEFAULT_INTERVAL = 2.0
MIN_INTERVAL = 0.2
TOP_PROCESSES = 5


def _to_pair(value: Any) -> Optional[Tuple[float, float]]:
    """把 ``(a, b)`` 转为两个非负浮点数；格式不符返回 ``None``。"""
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        first = float(value[0])
        second = float(value[1])
    except (TypeError, ValueError):
        return None
    return first, second


def _cpu_delta(old: Any, new: Any) -> float:
    old_pair = _to_pair(old)
    new_pair = _to_pair(new)
    if old_pair is None or new_pair is None:
        return 0.0
    delta_total = new_pair[1] - old_pair[1]
    delta_idle = new_pair[0] - old_pair[0]
    if delta_total <= 0:
        return 0.0
    percent = (delta_total - delta_idle) / delta_total * 100.0
    if percent < 0.0:
        percent = 0.0
    elif percent > 100.0:
        percent = 100.0
    return round(percent, 2)


def _sum_pairs(raw: Any) -> Optional[Tuple[int, int]]:
    """汇总 ``{name: (a, b)}`` 为 ``(sum_a, sum_b)``；``raw`` 非 dict 时返回 None。"""
    if not isinstance(raw, dict):
        return None
    total_a = 0
    total_b = 0
    for pair in raw.values():
        parsed = _to_pair(pair)
        if parsed is None:
            continue
        total_a += int(parsed[0])
        total_b += int(parsed[1])
    return total_a, total_b


def _copy_pairs(raw: Any) -> Dict[str, Tuple[int, int]]:
    result: Dict[str, Tuple[int, int]] = {}
    if not isinstance(raw, dict):
        return result
    for name, pair in raw.items():
        parsed = _to_pair(pair)
        if parsed is None:
            continue
        result[str(name)] = (int(parsed[0]), int(parsed[1]))
    return result


class Sampler:
    """后台指标采样器（线程安全）。

    ``Sampler(backend, interval=2.0)``；``start()`` 会先同步采样一次再启动
    线程，保证 ``build_app`` 返回后立即有快照与至少 1 个历史点。
    """

    def __init__(self, backend: Any, interval: float = DEFAULT_INTERVAL) -> None:
        self.backend = backend
        self._interval = self._coerce_interval(interval, DEFAULT_INTERVAL)
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._prev: Optional[Dict[str, Any]] = None
        self._history: Dict[str, List[float]] = {key: [] for key in HISTORY_KEYS}
        self._host = self._collect_host()
        count = max(1, int(self._host.get("cpu_count") or 1))
        self._snapshot: Dict[str, Any] = {
            "ts": time.time(),
            "host": dict(self._host),
            "cpu": {
                "percent": 0.0,
                "per_core": [0.0] * count,
                "count": count,
                "model": str(self._host.get("cpu_model", "")),
            },
            "memory": {"total": 0, "used": 0, "available": 0, "percent": 0.0},
            "swap": {"total": 0, "used": 0, "percent": 0.0},
            "load": [],
            "uptime": 0.0,
            "disks": [],
            "disk_io": {"read_bps": 0.0, "write_bps": 0.0},
            "network": {"rx_bps": 0.0, "tx_bps": 0.0, "interfaces": []},
            "top_processes": [],
        }

    # -- 生命周期 -------------------------------------------------------

    @property
    def interval(self) -> float:
        return self._interval

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    @staticmethod
    def _coerce_interval(value: Any, fallback: float = DEFAULT_INTERVAL) -> float:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return fallback
        if not math.isfinite(seconds) or seconds <= 0:
            return fallback
        return max(MIN_INTERVAL, seconds)

    def set_interval(self, seconds: Any) -> float:
        """修改采样间隔（秒，最小 ``MIN_INTERVAL``）并立即唤醒等待中的线程。

        非法值（非数值 / 非正 / NaN）抛 ``ValueError``；``settings_api`` 已做
        1–30 校验并捕获异常，不会让设置保存失败。
        """
        try:
            value = float(seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid interval: {seconds!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"invalid interval: {seconds!r}")
        self._interval = max(MIN_INTERVAL, value)
        self._wake_event.set()
        return self._interval

    def start(self) -> "Sampler":
        """启动采样线程（幂等）；先同步采样一次，失败也继续启动线程。"""
        if self.running:
            return self
        self._stop_event.clear()
        self._wake_event.clear()
        try:
            self._sample_once()
        except Exception:  # noqa: BLE001 - 首次采样失败不应阻止服务启动
            pass
        thread = threading.Thread(target=self._run, name="ayane-sampler", daemon=True)
        self._thread = thread
        thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        """请求停止采样线程并等待其退出（幂等）。"""
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        self._thread = None
        with self._lock:
            self._prev = None

    def _run(self) -> None:
        # 首次采样已在 start() 中同步完成；线程先等待一个间隔再采样，
        # 避免启动瞬间出现两次几乎同时的采样（差值噪声）。
        while not self._stop_event.is_set():
            if self._wake_event.wait(self._interval):
                self._wake_event.clear()
                if self._stop_event.is_set():
                    break
                # 被 set_interval() 唤醒：按新间隔重新等待后再采样。
                continue
            if self._stop_event.is_set():
                break
            try:
                self._sample_once()
            except Exception:  # noqa: BLE001 - 采样异常绝不终止线程
                pass

    # -- 对外读取 -------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        """返回最近一次快照的深拷贝（列表/嵌套 dict 均复制，可安全修改）。"""
        with self._lock:
            snap = self._snapshot
            return {
                "ts": snap["ts"],
                "host": dict(snap["host"]),
                "cpu": {
                    "percent": snap["cpu"]["percent"],
                    "per_core": list(snap["cpu"]["per_core"]),
                    "count": snap["cpu"]["count"],
                    "model": snap["cpu"]["model"],
                },
                "memory": dict(snap["memory"]),
                "swap": dict(snap["swap"]),
                "load": list(snap["load"]),
                "uptime": snap["uptime"],
                "disks": [dict(disk) for disk in snap["disks"]],
                "disk_io": dict(snap["disk_io"]),
                "network": {
                    "rx_bps": snap["network"]["rx_bps"],
                    "tx_bps": snap["network"]["tx_bps"],
                    "interfaces": [dict(iface) for iface in snap["network"]["interfaces"]],
                },
                "top_processes": [copy.deepcopy(proc) for proc in snap["top_processes"]],
                "history": {key: list(values) for key, values in self._history.items()},
            }

    def capabilities(self) -> Dict[str, Dict[str, Any]]:
        """静态能力矩阵 ``{module: {available, reason?}}``（委托给后端）。"""
        caps: Dict[str, Dict[str, Any]] = {
            name: {"available": True} for name in CAPABILITY_MODULES
        }
        provider = getattr(self.backend, "capabilities", None)
        if callable(provider):
            try:
                raw = provider()
            except Exception:  # noqa: BLE001 - 能力探测失败时退回全可用
                raw = None
            if isinstance(raw, dict):
                for name in CAPABILITY_MODULES:
                    entry = raw.get(name)
                    if not isinstance(entry, dict):
                        continue
                    item: Dict[str, Any] = {"available": bool(entry.get("available", True))}
                    reason = entry.get("reason")
                    if isinstance(reason, str) and reason:
                        item["reason"] = reason
                    caps[name] = item
        return caps

    # -- 采集 -----------------------------------------------------------

    def _collect_host(self) -> Dict[str, Any]:
        host: Dict[str, Any] = {
            "hostname": "",
            "os": "",
            "os_label": "",
            "version": "",
            "kernel": "",
            "arch": "",
            "cpu_model": "",
            "cpu_count": 1,
            "boot_time": 0.0,
            "is_admin": False,
            "user": "",
        }
        static_fn = getattr(self.backend, "static_info", None)
        if callable(static_fn):
            try:
                raw = static_fn()
            except Exception:  # noqa: BLE001
                raw = None
            if isinstance(raw, dict):
                for key in list(host.keys()):
                    if key in raw and raw[key] is not None:
                        host[key] = raw[key]
        try:
            host["cpu_count"] = max(1, int(host.get("cpu_count") or 1))
        except (TypeError, ValueError):
            host["cpu_count"] = 1
        try:
            host["boot_time"] = float(host.get("boot_time") or 0.0)
        except (TypeError, ValueError):
            host["boot_time"] = 0.0
        host["is_admin"] = bool(host.get("is_admin"))
        for key in (
            "hostname",
            "os",
            "os_label",
            "version",
            "kernel",
            "arch",
            "cpu_model",
            "user",
        ):
            value = host.get(key)
            host[key] = "" if value is None else str(value)
        return host

    def _safe_call(self, name: str, default: Any) -> Any:
        func: Optional[Callable[..., Any]] = getattr(self.backend, name, None)
        if not callable(func):
            return default
        try:
            return func()
        except Exception:  # noqa: BLE001 - 单项指标失败降级为默认值
            return default

    def _sample_once(self) -> None:
        ts = time.time()
        mono = time.monotonic()

        cpu_raw = self._safe_call("cpu_times", None)
        mem_raw = self._safe_call("memory", None)
        load_raw = self._safe_call("loadavg", None)
        uptime_raw = self._safe_call("uptime", None)
        disks_raw = self._safe_call("disk_usage", None)
        disk_io_raw = self._safe_call("disk_io", None)
        net_io_raw = self._safe_call("net_io", None)
        procs_raw = self._safe_call("list_processes", None)

        prev = self._prev
        dt = (mono - float(prev["mono"])) if prev is not None else 0.0
        if dt <= 0:
            dt = 0.0

        cpu = self._compute_cpu(cpu_raw, prev, dt)
        memory, swap = self._compute_memory(mem_raw)
        disks = self._compute_disks(disks_raw)
        disk_io = self._compute_disk_io(disk_io_raw, prev, dt)
        network = self._compute_network(net_io_raw, prev, dt)
        top = self._compute_top_processes(procs_raw)

        host = dict(self._host)
        load: List[float] = []
        if isinstance(load_raw, (list, tuple)):
            for value in load_raw[:3]:
                try:
                    load.append(round(float(value), 2))
                except (TypeError, ValueError):
                    continue
        try:
            uptime = max(0.0, float(uptime_raw)) if uptime_raw is not None else 0.0
        except (TypeError, ValueError):
            uptime = 0.0

        snapshot: Dict[str, Any] = {
            "ts": ts,
            "host": host,
            "cpu": cpu,
            "memory": memory,
            "swap": swap,
            "load": load,
            "uptime": uptime,
            "disks": disks,
            "disk_io": disk_io,
            "network": network,
            "top_processes": top,
        }
        new_prev = {
            "mono": mono,
            "cpu_all": cpu_raw.get("all") if isinstance(cpu_raw, dict) else None,
            "cpu_cores": list(cpu_raw.get("cores") or [])
            if isinstance(cpu_raw, dict) and isinstance(cpu_raw.get("cores"), (list, tuple))
            else [],
            "disk": _sum_pairs(disk_io_raw),
            "net": _copy_pairs(net_io_raw),
        }
        with self._lock:
            self._prev = new_prev
            self._append_history_locked(ts, snapshot)
            self._snapshot = snapshot

    def _append_history_locked(self, ts: float, snapshot: Dict[str, Any]) -> None:
        history = self._history
        history["ts"].append(ts)
        history["cpu"].append(snapshot["cpu"]["percent"])
        history["mem"].append(snapshot["memory"]["percent"])
        history["rx"].append(snapshot["network"]["rx_bps"])
        history["tx"].append(snapshot["network"]["tx_bps"])
        history["disk_r"].append(snapshot["disk_io"]["read_bps"])
        history["disk_w"].append(snapshot["disk_io"]["write_bps"])
        overflow = len(history["ts"]) - HISTORY_MAX
        if overflow > 0:
            for key in HISTORY_KEYS:
                del history[key][:overflow]

    def _compute_cpu(self, cpu_raw: Any, prev: Optional[Dict[str, Any]], dt: float) -> Dict[str, Any]:
        all_raw: Any = None
        cores_raw: List[Any] = []
        if isinstance(cpu_raw, dict):
            all_raw = cpu_raw.get("all")
            cores = cpu_raw.get("cores")
            if isinstance(cores, (list, tuple)):
                cores_raw = list(cores)
        if cores_raw:
            count = len(cores_raw)
        else:
            count = max(1, int(self._host.get("cpu_count") or 1))
        per_core: List[float] = [0.0] * count
        percent = 0.0
        if prev is not None and dt > 0:
            percent = _cpu_delta(prev.get("cpu_all"), all_raw)
            prev_cores = prev.get("cpu_cores") or []
            for index in range(min(count, len(cores_raw), len(prev_cores))):
                per_core[index] = _cpu_delta(prev_cores[index], cores_raw[index])
        return {
            "percent": percent,
            "per_core": per_core,
            "count": count,
            "model": str(self._host.get("cpu_model", "")),
        }

    @staticmethod
    def _compute_memory(mem_raw: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        total = used = available = swap_total = swap_used = 0
        if isinstance(mem_raw, dict):
            try:
                total = max(0, int(mem_raw.get("total", 0) or 0))
                used = max(0, int(mem_raw.get("used", 0) or 0))
                available = max(0, int(mem_raw.get("available", 0) or 0))
                swap_total = max(0, int(mem_raw.get("swap_total", 0) or 0))
                swap_used = max(0, int(mem_raw.get("swap_used", 0) or 0))
            except (TypeError, ValueError):
                total = used = available = swap_total = swap_used = 0
        if total > 0:
            used = min(used, total)
            percent = round(used / total * 100.0, 2)
        else:
            percent = 0.0
        if swap_total > 0:
            swap_used = min(swap_used, swap_total)
            swap_percent = round(swap_used / swap_total * 100.0, 2)
        else:
            swap_percent = 0.0
        memory = {
            "total": total,
            "used": used,
            "available": available,
            "percent": percent,
        }
        swap = {"total": swap_total, "used": swap_used, "percent": swap_percent}
        return memory, swap

    @staticmethod
    def _compute_disks(disks_raw: Any) -> List[Dict[str, Any]]:
        disks: List[Dict[str, Any]] = []
        if not isinstance(disks_raw, list):
            return disks
        for item in disks_raw:
            if not isinstance(item, dict):
                continue
            try:
                total = max(0, int(item.get("total", 0) or 0))
                used = max(0, int(item.get("used", 0) or 0))
                free = max(0, int(item.get("free", 0) or 0))
                percent = float(item.get("percent", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            percent = max(0.0, min(100.0, round(percent, 2)))
            disks.append(
                {
                    "mount": str(item.get("mount", "")),
                    "device": str(item.get("device", "")),
                    "fstype": str(item.get("fstype", "")),
                    "total": total,
                    "used": used,
                    "free": free,
                    "percent": percent,
                }
            )
        return disks

    @staticmethod
    def _compute_disk_io(
        disk_io_raw: Any, prev: Optional[Dict[str, Any]], dt: float
    ) -> Dict[str, float]:
        read_bps = 0.0
        write_bps = 0.0
        if prev is not None and dt > 0:
            current = _sum_pairs(disk_io_raw)
            previous = prev.get("disk")
            if current is not None and previous is not None:
                delta_read = current[0] - previous[0]
                delta_write = current[1] - previous[1]
                if delta_read > 0:
                    read_bps = round(delta_read / dt, 1)
                if delta_write > 0:
                    write_bps = round(delta_write / dt, 1)
        return {"read_bps": read_bps, "write_bps": write_bps}

    @staticmethod
    def _compute_network(
        net_io_raw: Any, prev: Optional[Dict[str, Any]], dt: float
    ) -> Dict[str, Any]:
        current = _copy_pairs(net_io_raw)
        previous = prev.get("net", {}) if prev is not None else {}
        interfaces: List[Dict[str, Any]] = []
        total_rx = 0.0
        total_tx = 0.0
        for name in sorted(current.keys()):
            rx_total, tx_total = current[name]
            rx_bps = 0.0
            tx_bps = 0.0
            if prev is not None and dt > 0 and name in previous:
                prev_rx, prev_tx = previous[name]
                delta_rx = rx_total - prev_rx
                delta_tx = tx_total - prev_tx
                if delta_rx > 0:
                    rx_bps = round(delta_rx / dt, 1)
                if delta_tx > 0:
                    tx_bps = round(delta_tx / dt, 1)
            total_rx += rx_bps
            total_tx += tx_bps
            interfaces.append(
                {
                    "name": name,
                    "rx_bps": rx_bps,
                    "tx_bps": tx_bps,
                    "rx_total": rx_total,
                    "tx_total": tx_total,
                }
            )
        return {
            "rx_bps": round(total_rx, 1),
            "tx_bps": round(total_tx, 1),
            "interfaces": interfaces,
        }

    @staticmethod
    def _compute_top_processes(procs_raw: Any) -> List[Dict[str, Any]]:
        if not isinstance(procs_raw, list):
            return []
        candidates: List[Tuple[float, Dict[str, Any]]] = []
        for item in procs_raw:
            if not isinstance(item, dict):
                continue
            try:
                cpu = float(item.get("cpu_percent", 0.0) or 0.0)
            except (TypeError, ValueError):
                cpu = 0.0
            candidates.append((cpu, item))
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return [copy.deepcopy(item) for _cpu, item in candidates[:TOP_PROCESSES]]


__all__ = [
    "DEFAULT_INTERVAL",
    "HISTORY_KEYS",
    "HISTORY_MAX",
    "MIN_INTERVAL",
    "Sampler",
    "TOP_PROCESSES",
]
