"""平台输出纯函数解析器（不读真实 /proc、不执行子进程，便于单测）。

各函数接受命令/文件文本，返回普通 dict/list，字段约定见各函数说明与
``platforms/base.py`` 的数据结构文档。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from .base import InvalidArg

# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _split_addr_port(token: str) -> Tuple[str, int]:
    """把 ``0.0.0.0:22`` / ``[::]:80`` / ``*:*`` 拆为 ``(address, port)``。

    IPv6 地址去掉方括号；端口为 ``*`` 或非数字时返回 0。
    """
    token = (token or "").strip()
    if not token:
        return "", 0
    if token.startswith("["):
        end = token.find("]")
        if end > 0:
            address = token[1:end]
            rest = token[end + 1 :]
            port_str = rest[1:] if rest.startswith(":") else ""
            return address, _to_port(port_str)
    if ":" not in token:
        return token, 0
    address, port_str = token.rsplit(":", 1)
    return address, _to_port(port_str)


def _to_port(value: str) -> int:
    value = (value or "").strip()
    return int(value) if value.isdigit() else 0


# ---------------------------------------------------------------------------
# Linux /proc 解析
# ---------------------------------------------------------------------------


def parse_proc_stat(text: str) -> Dict[str, Any]:
    """解析 ``/proc/stat`` 的 ``cpu`` / ``cpuN`` 行。

    语义：``idle = idle + iowait``；
    ``total = user + nice + system + idle + iowait + irq + softirq + steal``
    （``guest``/``guest_nice`` 已计入 ``user``/``nice``，不重复累加）。

    返回 ``{"all": (idle, total), "cores": [(idle, total), ...]}``；
    缺少有效 ``cpu`` 行时结果不含 ``"all"``。
    """
    result: Dict[str, Any] = {"cores": []}
    for raw in (text or "").splitlines():
        parts = raw.split()
        if not parts:
            continue
        name = parts[0]
        if name == "cpu":
            pair = _cpu_pair(parts[1:])
            if pair is not None:
                result["all"] = pair
        elif name.startswith("cpu") and name[3:].isdigit():
            pair = _cpu_pair(parts[1:])
            if pair is not None:
                result["cores"].append(pair)
    return result


def _cpu_pair(fields: List[str]) -> Optional[Tuple[int, int]]:
    """把 cpu 行后续字段转为 ``(idle, total)``；不足 4 个数值时返回 None。"""
    values: List[int] = []
    for item in fields[:8]:
        try:
            values.append(int(item))
        except ValueError:
            return None
    if len(values) < 4:
        return None
    while len(values) < 8:
        values.append(0)
    user, nice, system, idle, iowait, irq, softirq, steal = values
    return (idle + iowait, user + nice + system + idle + iowait + irq + softirq + steal)


def parse_proc_meminfo(text: str) -> Dict[str, Any]:
    """解析 ``/proc/meminfo``（kB 转字节）。

    ``available`` 优先取 ``MemAvailable``，缺失时退回
    ``MemFree + Buffers + Cached``；同时计算 ``used`` 与 ``percent``。

    返回 ``{total, free, available, buffers, cached, swap_total, swap_free,
    swap_used, used, percent}``（字节；``percent`` 为 0–100 浮点）。
    """
    raw: Dict[str, int] = {}
    for line in (text or "").splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        tokens = rest.split()
        if not tokens:
            continue
        try:
            value = int(tokens[0])
        except ValueError:
            continue
        unit = tokens[1].lower() if len(tokens) > 1 else ""
        if unit == "kb":
            value *= 1024
        elif unit == "mb":
            value *= 1024 * 1024
        elif unit == "gb":
            value *= 1024 * 1024 * 1024
        raw[key.strip()] = value

    total = raw.get("MemTotal", 0)
    free = raw.get("MemFree", 0)
    buffers = raw.get("Buffers", 0)
    cached = raw.get("Cached", 0)
    if "MemAvailable" in raw:
        available = raw["MemAvailable"]
    else:
        available = free + buffers + cached
    if total > 0:
        available = max(0, min(available, total))
    else:
        available = max(0, available)
    used = max(total - available, 0)
    percent = round(used / total * 100.0, 2) if total > 0 else 0.0
    swap_total = raw.get("SwapTotal", 0)
    swap_free = raw.get("SwapFree", 0)
    swap_used = max(swap_total - swap_free, 0)
    return {
        "total": total,
        "free": free,
        "available": available,
        "buffers": buffers,
        "cached": cached,
        "swap_total": swap_total,
        "swap_free": swap_free,
        "swap_used": swap_used,
        "used": used,
        "percent": percent,
    }


def parse_proc_net_dev(text: str) -> Dict[str, Tuple[int, int]]:
    """解析 ``/proc/net/dev`` → ``{iface: (rx_bytes, tx_bytes)}``（含 lo）。"""
    result: Dict[str, Tuple[int, int]] = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        iface, _, rest = line.partition(":")
        iface = iface.strip()
        if not iface or "|" in iface or iface.lower() == "face":
            continue
        tokens = rest.split()
        if len(tokens) < 9:
            continue
        try:
            rx = int(tokens[0])
            tx = int(tokens[8])
        except ValueError:
            continue
        result[iface] = (rx, tx)
    return result


def parse_proc_diskstats(text: str) -> Dict[str, Tuple[int, int]]:
    """解析 ``/proc/diskstats`` → ``{device: (read_bytes, write_bytes)}``。

    第 6 列为已读扇区数、第 10 列为已写扇区数，均乘以 512 得到字节；
    返回包含分区在内的全部设备条目（由调用方决定是否过滤分区）。
    """
    result: Dict[str, Tuple[int, int]] = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 10:
            continue
        try:
            read_sectors = int(parts[5])
            write_sectors = int(parts[9])
        except ValueError:
            continue
        name = parts[2]
        if not name:
            continue
        result[name] = (read_sectors * 512, write_sectors * 512)
    return result


def parse_proc_pid_stat(text: str) -> Optional[Dict[str, Any]]:
    """解析单个 ``/proc/<pid>/stat``。

    ``comm`` 位于第一对圆括号内，允许包含空格与括号（取最后一个 ``)``）。
    返回 ``{pid, comm, state, ppid, utime, stime, starttime, rss_pages}``；
    字段不足或格式错误返回 ``None``。``state`` 为单字符状态（R/S/D/T/Z/...），
    ``rss_pages`` 为页数（第 24 字段）。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    left = raw.find("(")
    right = raw.rfind(")")
    if left <= 0 or right < left:
        return None
    try:
        pid = int(raw[:left].strip())
    except ValueError:
        return None
    comm = raw[left + 1 : right]
    rest = raw[right + 1 :].split()
    if len(rest) < 22:
        return None
    try:
        ppid = int(rest[1])
        utime = int(rest[11])
        stime = int(rest[12])
        starttime = int(rest[19])
        rss_pages = int(rest[21])
    except ValueError:
        return None
    return {
        "pid": pid,
        "comm": comm,
        "state": rest[0][:1],
        "ppid": ppid,
        "utime": utime,
        "stime": stime,
        "starttime": starttime,
        "rss_pages": rss_pages,
    }


def parse_proc_status_uid(text: str) -> Optional[int]:
    """从 ``/proc/<pid>/status`` 的 ``Uid:`` 行提取真实 UID；缺失/坏行返回 None。"""
    for raw in (text or "").splitlines():
        if not raw.startswith("Uid:"):
            continue
        tokens = raw[4:].split()
        if not tokens:
            return None
        try:
            return int(tokens[0])
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# ss / ufw
# ---------------------------------------------------------------------------

_SS_USERS_RE = re.compile(r'\("([^"]*)",pid=(\d+)')


def parse_ss_listen(text: str) -> List[Dict[str, Any]]:
    """解析 ``ss -tulpn`` / ``ss -tulpnH`` 输出中的监听端口。

    - TCP 仅保留 ``LISTEN``；UDP 保留 ``UNCONN``（已绑定端口，ss 对 UDP
      不显示 LISTEN）。
    - 返回 ``{proto, address, port, pid, process}``；IPv6 地址去掉方括号
      （``[::]:80`` → ``address="::"``）；无进程信息时 ``pid=None, process=""``；
      多个进程时取第一个。
    """
    result: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        netid = parts[0].lower()
        if netid in ("netid", "state"):
            continue
        proto = netid[:-1] if netid.endswith("6") and netid[:-1] in ("tcp", "udp") else netid
        if proto not in ("tcp", "udp"):
            continue
        state = parts[1].upper()
        if state != "LISTEN" and not (proto == "udp" and state == "UNCONN"):
            continue
        address, port = _split_addr_port(parts[4])
        if not address:
            continue
        pid: Optional[int] = None
        process = ""
        match = _SS_USERS_RE.search(line)
        if match:
            process = match.group(1)
            try:
                pid = int(match.group(2))
            except ValueError:
                pid = None
        result.append(
            {
                "proto": proto,
                "address": address,
                "port": port,
                "pid": pid,
                "process": process,
            }
        )
    return result


_UFW_DEFAULT_RE = re.compile(
    r"^Default:\s*(\w+)\s*\(incoming\)\s*,\s*(\w+)\s*\(outgoing\)", re.IGNORECASE
)
_UFW_NUMBER_RE = re.compile(r"^\[\s*(\d+)\]\s+(.*)$")
_UFW_RULE_RE = re.compile(
    r"^(?P<to>.+?)\s+(?P<action>ALLOW|DENY|REJECT|LIMIT)"
    r"(?:\s+(?P<dir>IN|OUT|FWD))?\s+(?P<from>.+)$",
    re.IGNORECASE,
)
_UFW_DIRECTION_MAP: Dict[str, str] = {"in": "in", "out": "out", "fwd": "fwd"}


def _ufw_port_proto(to_text: str) -> Tuple[str, str]:
    """从 ufw 规则的 ``To`` 列提取 ``(protocol, port)``（不改变规则 name）。

    - 去掉尾部 ``(v6)``、应用配置注释（``80/tcp (Nginx Full)``）与接口限定
      （``22/tcp on eth0`` 或 ``Anywhere on eth0``）；
    - ``<ports>/<proto>``：proto 为 tcp/udp 时直接采用；非标准协议名且端口
      部分仅由数字/逗号/冒号组成时保留原行为；否则视为网络地址
      （如路由规则的 ``10.0.0.0/24``）→ ``("any", "")``；
    - 无 ``/`` 的服务名（``OpenSSH``）→ ``("any", "")``。
    """
    base = re.sub(r"\s*\(v6\)\s*$", "", to_text).strip()
    base = re.sub(r"\s*\([^()]*\)\s*$", "", base).strip()
    base = re.sub(r"\s+on\s+\S+.*$", "", base, flags=re.IGNORECASE).strip()
    if "/" not in base:
        return "any", ""
    port_part, proto_part = base.rsplit("/", 1)
    port_candidate = port_part.strip()
    candidate = proto_part.strip().lower()
    if candidate in ("tcp", "udp"):
        return candidate, port_candidate
    if (
        port_candidate
        and candidate
        and all(ch.isdigit() or ch in ",:" for ch in port_candidate)
    ):
        return candidate, port_candidate
    return "any", ""


def _parse_ufw_rule_body(body: str, rule_id: str) -> Optional[Dict[str, Any]]:
    """把单条 ufw 规则行主体解析为 firewall rule 结构；不匹配返回 None。"""
    match = _UFW_RULE_RE.match(body)
    if not match:
        return None
    to_text = " ".join(match.group("to").split())
    direction = _UFW_DIRECTION_MAP.get((match.group("dir") or "").lower(), "")
    action = match.group("action").lower()
    protocol, port = _ufw_port_proto(to_text)
    return {
        "id": rule_id,
        "name": to_text,
        "direction": direction,
        "action": action,
        "protocol": protocol,
        "port": port,
        "enabled": True,
    }


def parse_ufw_status(text: str) -> Dict[str, Any]:
    """解析 ``ufw status`` / ``ufw status verbose`` 输出。

    返回 ``{enabled, default_in, default_out, rules}``；规则项为
    ``{id, name, direction, action, protocol, port, enabled}``：
    ``id`` 取 ``[ N]`` 编号（无编号时按 1 起顺序编号），``direction`` 为
    ``in|out|fwd``（``ALLOW FWD`` 路由规则为 ``fwd``），``action`` 为
    ``allow|deny|reject|limit``，``protocol`` 为 ``tcp|udp|any``，``port``
    为端口串（``80,443``）或 ``""``。

    注意：``ufw status verbose`` 不含 ufw 的权威规则编号；需要删除规则时应
    使用 :func:`parse_ufw_numbered`（来自 ``ufw status numbered``）的 id。
    """
    enabled = False
    default_in = ""
    default_out = ""
    rules: List[Dict[str, Any]] = []
    counter = 0
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("status:"):
            status_value = lower.split(":", 1)[1].strip()
            enabled = status_value.startswith("active")
            continue
        match = _UFW_DEFAULT_RE.match(line)
        if match:
            default_in = match.group(1).lower()
            default_out = match.group(2).lower()
            continue
        explicit_id = None
        numbered = _UFW_NUMBER_RE.match(line)
        body = line
        if numbered:
            explicit_id = numbered.group(1)
            body = numbered.group(2).strip()
        record = _parse_ufw_rule_body(body, explicit_id or "")
        if record is None:
            continue
        counter += 1
        record["id"] = explicit_id if explicit_id is not None else str(counter)
        rules.append(record)
    return {
        "enabled": enabled,
        "default_in": default_in,
        "default_out": default_out,
        "rules": rules,
    }


def parse_ufw_numbered(text: str) -> List[Dict[str, Any]]:
    """解析 ``ufw status numbered`` 的规则行（**权威编号**，仅 ``[ N]`` 条目）。

    - 每条带 ``[ N]`` 的规则行 → firewall rule 结构，``id`` 即 ufw 编号
      （IPv4/IPv6 重复条目各占独立编号，与 ``ufw delete <num>`` 一致）；
    - ``ALLOW FWD`` 路由规则 direction 为 ``fwd``；
    - 非编号行（表头、Default/Logging 等）忽略；**不合成编号**，避免编号
      漂移导致删除错误规则。
    """
    result: List[Dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        numbered = _UFW_NUMBER_RE.match(line)
        if not numbered:
            continue
        rule_id = numbered.group(1)
        record = _parse_ufw_rule_body(numbered.group(2).strip(), rule_id)
        if record is not None:
            result.append(record)
    return result


# ---------------------------------------------------------------------------
# crontab / passwd / group
# ---------------------------------------------------------------------------

_CRON_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=")


def parse_crontab(text: str) -> List[Dict[str, str]]:
    """解析 crontab 文本 → ``[{schedule, command}]``。

    跳过空行、``#`` 注释行与环境变量赋值行（``NAME=value``）。
    ``@reboot cmd`` → ``schedule="@reboot"``；标准 5 段计划折叠为单空格。
    """
    result: List[Dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@"):
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            schedule = parts[0]
            command = parts[1].strip()
        else:
            if _CRON_ENV_RE.match(line):
                continue
            parts = line.split(None, 5)
            if len(parts) < 6:
                continue
            schedule = " ".join(parts[:5])
            command = parts[5].strip()
        if not command:
            continue
        result.append({"schedule": schedule, "command": command})
    return result


def parse_passwd(text: str) -> List[Dict[str, Any]]:
    """解析 ``/etc/passwd`` → ``[{username, uid, gid, description, home, shell}]``。

    ``description`` 为 GECOS 字段（原样保留）；跳过注释与不足 7 段的坏行。
    """
    result: List[Dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":", 6)
        if len(parts) < 7:
            continue
        username = parts[0].strip()
        if not username:
            continue
        try:
            uid = int(parts[2])
            gid = int(parts[3])
        except ValueError:
            continue
        result.append(
            {
                "username": username,
                "uid": uid,
                "gid": gid,
                "description": parts[4],
                "home": parts[5],
                "shell": parts[6],
            }
        )
    return result


def parse_group(text: str) -> List[Dict[str, Any]]:
    """解析 ``/etc/group`` → ``[{name, gid, members}]``。"""
    result: List[Dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":", 3)
        if len(parts) < 4:
            continue
        name = parts[0].strip()
        if not name:
            continue
        try:
            gid = int(parts[2])
        except ValueError:
            continue
        members = [m.strip() for m in parts[3].split(",") if m.strip()]
        result.append({"name": name, "gid": gid, "members": members})
    return result


# ---------------------------------------------------------------------------
# systemd（systemctl）服务
# ---------------------------------------------------------------------------

_UNIT_FILE_STATES: Dict[str, str] = {
    "enabled": "enabled",
    "enabled-runtime": "enabled",
    "disabled": "disabled",
    "disabled-runtime": "disabled",
    "static": "static",
    "masked": "masked",
    "masked-runtime": "masked",
    "indirect": "indirect",
    "generated": "generated",
    "alias": "alias",
    "linked": "linked",
    "linked-runtime": "linked",
    "transient": "transient",
    "bad": "bad",
}


def _normalize_unit_file_state(state: str) -> str:
    value = (state or "").strip().lower()
    return _UNIT_FILE_STATES.get(value, value)


def parse_systemctl_units_json(text: Any) -> List[Dict[str, str]]:
    """解析 ``systemctl list-units --output=json``（兼容单对象/数组/坏 JSON）。

    返回 ``[{unit, load, active, sub, description}]``；``active`` 小写。
    """
    data = _load_json_maybe(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    result: List[Dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        unit = str(item.get("unit") or item.get("UNIT") or "").strip()
        if not unit:
            continue
        result.append(
            {
                "unit": unit,
                "load": str(item.get("load") or item.get("LOAD") or ""),
                "active": str(item.get("active") or item.get("ACTIVE") or "").strip().lower(),
                "sub": str(item.get("sub") or item.get("SUB") or ""),
                "description": str(
                    item.get("description") or item.get("DESCRIPTION") or ""
                ).strip(),
            }
        )
    return result


def parse_systemctl_unit_files_json(text: Any) -> List[Dict[str, str]]:
    """解析 ``systemctl list-unit-files --output=json`` → ``[{unit, state}]``。"""
    data = _load_json_maybe(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    result: List[Dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        unit = str(
            item.get("unit_file")
            or item.get("unit")
            or item.get("UNIT FILE")
            or item.get("UNIT")
            or ""
        ).strip()
        if not unit:
            continue
        state = str(item.get("state") or item.get("STATE") or "").strip().lower()
        result.append({"unit": unit, "state": state})
    return result


def parse_systemctl_units_text(text: str) -> List[Dict[str, str]]:
    """解析 ``systemctl list-units --no-legend`` 文本（旧版 systemd 回退）。"""
    result: List[Dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        tokens = line.replace("\u25cf", " ").replace("\u00d7", " ").split()
        if len(tokens) < 4:
            continue
        if tokens[0].lower() == "unit":
            continue
        result.append(
            {
                "unit": tokens[0],
                "load": tokens[1],
                "active": tokens[2].lower(),
                "sub": tokens[3],
                "description": " ".join(tokens[4:]),
            }
        )
    return result


def parse_systemctl_unit_files_text(text: str) -> List[Dict[str, str]]:
    """解析 ``systemctl list-unit-files --no-legend`` 文本（旧版 systemd 回退）。"""
    result: List[Dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        tokens = line.split()
        if len(tokens) < 2:
            continue
        if tokens[0].upper() == "UNIT":
            continue
        result.append({"unit": tokens[0], "state": tokens[1].lower()})
    return result


def merge_systemctl_services(
    units: List[Dict[str, Any]], unit_files: List[Dict[str, Any]]
) -> List[Dict[str, str]]:
    """合并 systemd 单元与单元文件状态为统一 service 结构。

    - 状态：``active`` → ``running``；``inactive``/``failed`` → ``stopped``；
      其它（``activating``/``deactivating``/...）→ ``other``；
    - ``start_type``：来自 unit-file state（``enabled``/``disabled``/``static``/
      ``masked``/...，``enabled-runtime``→``enabled`` 等）；未列出时为空串；
    - ``display_name`` 取 description（缺失时退回 unit 名）；
    - 仅存在于 unit-files 的单元（未加载）以 ``stopped`` 补充。
    结果按 name 不区分大小写升序。
    """
    states: Dict[str, str] = {}
    for item in unit_files or []:
        if not isinstance(item, dict):
            continue
        unit = str(item.get("unit") or item.get("unit_file") or "").strip()
        if not unit:
            continue
        states[unit] = str(item.get("state") or "").strip().lower()

    result: List[Dict[str, str]] = []
    seen = set()
    for item in units or []:
        if not isinstance(item, dict):
            continue
        unit = str(item.get("unit") or item.get("name") or "").strip()
        if not unit or unit in seen:
            continue
        seen.add(unit)
        active = str(item.get("active") or "").strip().lower()
        if active == "active":
            status = "running"
        elif active in ("inactive", "failed"):
            status = "stopped"
        else:
            status = "other"
        description = str(item.get("description") or "").strip()
        result.append(
            {
                "name": unit,
                "display_name": description or unit,
                "status": status,
                "start_type": _normalize_unit_file_state(states.get(unit, "")),
                "description": description,
            }
        )
    for unit in sorted(states):
        if unit in seen:
            continue
        seen.add(unit)
        result.append(
            {
                "name": unit,
                "display_name": unit,
                "status": "stopped",
                "start_type": _normalize_unit_file_state(states[unit]),
                "description": "",
            }
        )
    result.sort(key=lambda svc: (svc["name"].lower(), svc["name"]))
    return result


# ---------------------------------------------------------------------------
# Windows netstat / 防火墙
# ---------------------------------------------------------------------------


def parse_netstat_windows(text: str) -> List[Dict[str, Any]]:
    """解析 Windows ``netstat -ano`` 输出。

    返回 ``[{proto, address, port, remote_address, remote_port, state, pid}]``：
    - ``proto`` 为 ``tcp|udp``；``state`` 为原样大写状态（UDP 为 ``""``）；
    - IPv6 地址去掉方括号；``*:*`` → ``("*", 0)``；UDP 行无状态列。
    跳过表头 / 本地化标题行与无法解析的行。
    """
    result: List[Dict[str, Any]] = []
    for raw in (text or "").splitlines():
        parts = raw.split()
        if len(parts) < 4:
            continue
        proto = parts[0].lower()
        if proto not in ("tcp", "udp"):
            continue
        local, remote = parts[1], parts[2]
        if ":" not in local or ":" not in remote:
            continue
        if proto == "tcp":
            if len(parts) < 5:
                continue
            state = parts[3].upper()
            pid_str = parts[4]
        else:
            state = ""
            pid_str = parts[3]
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        address, port = _split_addr_port(local)
        remote_address, remote_port = _split_addr_port(remote)
        result.append(
            {
                "proto": proto,
                "address": address,
                "port": port,
                "remote_address": remote_address,
                "remote_port": remote_port,
                "state": state,
                "pid": pid,
            }
        )
    return result


def _load_json_maybe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        try:
            return json.loads(text.lstrip("\ufeff"))
        except Exception:  # noqa: BLE001 - 非 JSON 文本
            return None


def _norm_direction(value: Any) -> str:
    """Direction（Inbound/Outbound 或枚举 1/2）→ ``in|out``。"""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return {1: "in", 2: "out"}.get(int(value), "")
    text = str(value or "").strip().lower()
    if text in ("inbound", "in", "1"):
        return "in"
    if text in ("outbound", "out", "2"):
        return "out"
    return ""


def _norm_action(value: Any) -> str:
    """Action（Allow/Block 或枚举 2/4）→ ``allow|block|""``。"""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return {0: "", 2: "allow", 4: "block"}.get(int(value), "")
    text = str(value or "").strip().lower()
    if text in ("allow", "allowed", "2"):
        return "allow"
    if text in ("block", "deny", "denied", "4"):
        return "block"
    if text in ("", "notconfigured", "not configured", "0"):
        return ""
    return text


def _norm_rule_enabled(value: Any) -> bool:
    """规则 Enabled（True/False、1/2、"True"/"False"）→ bool。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    text = str(value or "").strip().lower()
    if text in ("true", "1", "yes", "enabled"):
        return True
    if text in ("false", "2", "no", "disabled", "0"):
        return False
    return False


def _norm_profile_enabled(value: Any) -> bool:
    """防火墙配置文件 Enabled（GpoBoolean：0=False,1=True,2=NotConfigured）→ bool。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    text = str(value or "").strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off", "notconfigured", "2"):
        return False
    return False


def _parse_profiles(profile_text: Any) -> List[Dict[str, Any]]:
    """解析防火墙配置文件信息（PowerShell JSON 或 ``Domain True Block Allow`` 文本）。"""
    profiles: List[Dict[str, Any]] = []
    data = _load_json_maybe(profile_text)
    if isinstance(data, dict):
        data = [data]
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("Name") or item.get("name") or "").strip()
            if not name:
                continue
            profiles.append(
                {
                    "name": name,
                    "enabled": _norm_profile_enabled(item.get("Enabled", item.get("enabled"))),
                    "default_in": _norm_action(
                        item.get("DefaultInboundAction", item.get("default_in"))
                    ),
                    "default_out": _norm_action(
                        item.get("DefaultOutboundAction", item.get("default_out"))
                    ),
                }
            )
        return profiles
    if not isinstance(profile_text, str):
        return profiles
    canonical = {"domain": "Domain", "private": "Private", "public": "Public"}
    for raw in profile_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.replace(",", " ").replace(":", " ").replace("\t", " ").split()
        if len(parts) < 4:
            continue
        key = parts[0].lower()
        if key not in canonical:
            continue
        profiles.append(
            {
                "name": canonical[key],
                "enabled": _norm_profile_enabled(parts[1]),
                "default_in": _norm_action(parts[2]),
                "default_out": _norm_action(parts[3]),
            }
        )
    return profiles


def normalize_win_firewall(json_text: Any, profile_text: Any = "") -> Dict[str, Any]:
    """把 Windows 防火墙 PowerShell 输出归一化为统一结构。

    ``json_text`` 支持：
    - 规则 JSON 数组（或单个规则对象），规则可自带 ``Protocol``/``LocalPort``
      或嵌套 ``PortFilter``；
    - ``{"rules": [...], "ports": [...]}`` 形式（``ports`` 为
      ``Get-NetFirewallPortFilter`` 输出，按 ``InstanceID`` 合并）。

    ``profile_text`` 支持 ``Get-NetFirewallProfile`` 的 JSON，或每行
    ``Domain True Block Allow``（名称 启用 默认入站 默认出站）文本。

    返回 ``{enabled, default_in, default_out, profiles, rules}``；规则项为
    ``{id, name, direction, action, protocol, port, enabled}``。
    数字枚举映射：Direction 1=Inbound/2=Outbound；Action 0=NotConfigured,
    2=Allow, 4=Block；规则 Enabled 1=True/2=False；配置文件 Enabled
    GpoBoolean 0=False/1=True/2=NotConfigured。
    """
    data = _load_json_maybe(json_text)
    raw_rules: List[Any] = []
    port_by_id: Dict[str, Dict[str, Any]] = {}
    if isinstance(data, list):
        raw_rules = data
    elif isinstance(data, dict):
        nested_rules = data.get("rules")
        nested_ports = data.get("ports") or data.get("portFilters")
        if isinstance(nested_rules, list):
            raw_rules = nested_rules
            if isinstance(nested_ports, list):
                for item in nested_ports:
                    if isinstance(item, dict):
                        key = item.get("InstanceID") or item.get("InstanceId")
                        if key:
                            port_by_id[str(key)] = item
        else:
            raw_rules = [data]

    rules: List[Dict[str, Any]] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        display = str(item.get("DisplayName") or item.get("display_name") or "").strip()
        direction_raw = item.get("Direction", item.get("direction"))
        action_raw = item.get("Action", item.get("action"))
        if not name and not display and direction_raw is None and action_raw is None:
            # 单独的端口过滤器条目：按 InstanceID 记录，稍后合并到规则。
            key = item.get("InstanceID") or item.get("InstanceId")
            if key:
                port_by_id[str(key)] = item
            continue
        key = str(item.get("InstanceID") or item.get("InstanceId") or name)
        port_filter = item.get("PortFilter")
        if not isinstance(port_filter, dict):
            port_filter = port_by_id.get(key)
        protocol_raw = item.get("Protocol", item.get("protocol"))
        port_raw = item.get("LocalPort", item.get("local_port"))
        if protocol_raw is None and port_filter:
            protocol_raw = port_filter.get("Protocol", port_filter.get("protocol"))
        if port_raw is None and port_filter:
            port_raw = port_filter.get("LocalPort", port_filter.get("local_port"))
        protocol = str(protocol_raw or "").strip().lower()
        if protocol in ("", "any", "*"):
            protocol = "any"
        port = str(port_raw if port_raw is not None else "").strip()
        if port.lower() in ("", "any", "*"):
            port = ""
        enabled_raw = item.get("Enabled", item.get("enabled", True))
        rules.append(
            {
                "id": name or display,
                "name": display or name,
                "direction": _norm_direction(direction_raw),
                "action": _norm_action(action_raw),
                "protocol": protocol,
                "port": port,
                "enabled": _norm_rule_enabled(enabled_raw),
            }
        )

    profiles = _parse_profiles(profile_text)
    enabled = any(p["enabled"] for p in profiles)
    default_in = profiles[0]["default_in"] if profiles else ""
    default_out = profiles[0]["default_out"] if profiles else ""
    return {
        "enabled": enabled,
        "default_in": default_in,
        "default_out": default_out,
        "profiles": profiles,
        "rules": rules,
    }


# ---------------------------------------------------------------------------
# Windows 服务 / 事件日志
# ---------------------------------------------------------------------------

_WIN_SERVICE_STATUS: Dict[str, str] = {
    "running": "running",
    "stopped": "stopped",
}
_WIN_SERVICE_STATUS_ENUM: Dict[int, str] = {4: "running", 1: "stopped"}
_WIN_SERVICE_START_TYPE: Dict[str, str] = {
    "automatic": "automatic",
    "manual": "manual",
    "disabled": "disabled",
    "boot": "boot",
    "system": "system",
}
_WIN_SERVICE_START_TYPE_ENUM: Dict[int, str] = {
    0: "boot",
    1: "system",
    2: "automatic",
    3: "manual",
    4: "disabled",
}


def _norm_win_service_status(value: Any) -> str:
    if isinstance(value, bool):
        return "other"
    if isinstance(value, (int, float)):
        return _WIN_SERVICE_STATUS_ENUM.get(int(value), "other")
    text = str(value or "").strip().lower()
    return _WIN_SERVICE_STATUS.get(text, "other")


def _norm_win_service_start_type(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return _WIN_SERVICE_START_TYPE_ENUM.get(int(value), "")
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return _WIN_SERVICE_START_TYPE.get(text, text)


def normalize_windows_services(data: Any) -> List[Dict[str, str]]:
    """把 ``Get-Service``（含 Description 合并）JSON 归一化为 service 结构。

    输入可为列表、单个对象或 None；字段兼容 ``Name``/``DisplayName``/
    ``Status``/``StartType``/``Description``（或小写）。``Status`` 归一为
    ``running|stopped|other``（兼容 .NET 枚举数值 4=Running/1=Stopped）；
    ``StartType`` 归一为 ``automatic|manual|disabled|boot|system``（小写；
    兼容枚举数值 2=Automatic/3=Manual/4=Disabled/0=Boot/1=System）。
    """
    items: List[Any]
    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        items = []
    result: List[Dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        if not name:
            continue
        display_name = str(
            item.get("DisplayName") or item.get("display_name") or ""
        ).strip()
        raw_status = item.get("Status", item.get("status"))
        raw_start = item.get("StartType", item.get("start_type"))
        description = str(
            item.get("Description") or item.get("description") or ""
        ).strip()
        result.append(
            {
                "name": name,
                "display_name": display_name or name,
                "status": _norm_win_service_status(raw_status),
                "start_type": _norm_win_service_start_type(raw_start),
                "description": description,
            }
        )
    return result


_WIN_DATE_MS_RE = re.compile(r"^\\?/Date\((-?\d+)\)\\?/$")
#: Windows 事件数值级别（``Level`` 字段）→ 平台归一级别：
#: 1=Critical、2=Error → error；3=Warning → warning；4=Information → info。
WIN_LEVEL_NUMBERS: Dict[str, Tuple[int, ...]] = {
    "error": (1, 2),
    "warning": (3,),
    "info": (4,),
}
#: 缺失数值 ``Level`` 时回退的 ``LevelDisplayName`` 文案（英/中/日）。
_WIN_LEVEL_TOKENS: Dict[str, Tuple[str, ...]] = {
    "error": (
        "error",
        "critical",
        "错误",
        "錯誤",
        "严重",
        "嚴重",
        "致命",
        "エラー",
        "重大",
        "クリティカル",
    ),
    "warning": ("warning", "警告"),
    "info": ("information", "informational", "info", "信息", "資訊", "情報"),
}
_WIN_EVENT_MESSAGE_MAX = 1000


def parse_win_event_time(value: Any) -> str:
    """把 ``Get-WinEvent`` 的 TimeCreated 转为本地时区 ISO 8601 字符串。

    Windows PowerShell 5.1 的 ``ConvertTo-Json`` 输出 ``/Date(ms)/``（或转义
    形式 ``\\/Date(ms)\\/``），转换为带本地时区偏移的 ISO 字符串；已是字符串
    的（PS 7 的 ISO 格式）原样返回；空值/非法值返回空串。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        ms = float(value)
    else:
        text = str(value).strip()
        if not text:
            return ""
        match = _WIN_DATE_MS_RE.match(text)
        if not match:
            return text
        try:
            ms = float(match.group(1))
        except ValueError:
            return text
    try:
        dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.isoformat(timespec="seconds")


def _win_event_level_number(event: Dict[str, Any]) -> Optional[int]:
    """提取事件数值 ``Level``（兼容 int / 数字字符串）；缺失/非法返回 None。"""
    value = event.get("Level", event.get("level"))
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _win_event_level_matches(
    level_num: Optional[int], level_text: str, level: str
) -> bool:
    """级别过滤匹配。

    优先使用与系统语言无关的数值 ``Level``（1 Critical/2 Error → error，
    3 Warning → warning，4 Information → info）；事件缺少数值 ``Level`` 时
    回退到 ``LevelDisplayName`` 的英/中/日文案匹配。
    """
    if not level:
        return True
    numbers = WIN_LEVEL_NUMBERS.get(level)
    if not numbers:
        return True
    if level_num is not None:
        return level_num in numbers
    tokens = _WIN_LEVEL_TOKENS.get(level, ())
    haystack = (level_text or "").strip().lower()
    if not haystack:
        return False
    return any(token in haystack for token in tokens)


def format_windows_event(event: Dict[str, Any]) -> Dict[str, str]:
    """把单条 ``Get-WinEvent`` 事件格式化为一行日志与结构化字段。

    行格式：``"<ISO 时间> [<LevelDisplayName>] <ProviderName>: <Message 首行>"``；
    Message 只取首个非空行，超长截断（1000 字符 + ``…``）。
    """
    ts = parse_win_event_time(event.get("TimeCreated", event.get("time_created")))
    level_name = str(
        event.get("LevelDisplayName") or event.get("level_display_name") or ""
    ).strip()
    provider = str(
        event.get("ProviderName") or event.get("provider_name") or ""
    ).strip()
    message = str(event.get("Message") or event.get("message") or "")
    first_line = ""
    for line in message.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    if len(first_line) > _WIN_EVENT_MESSAGE_MAX:
        first_line = first_line[:_WIN_EVENT_MESSAGE_MAX] + "\u2026"
    return {
        "ts": ts,
        "level": level_name,
        "provider": provider,
        "message": first_line,
        "line": f"{ts} [{level_name}] {provider}: {first_line}",
    }


def format_windows_events(
    data: Any, limit: int = 200, query: str = "", level: str = ""
) -> List[str]:
    """过滤并格式化 ``Get-WinEvent`` JSON 输出（事件按新 → 旧输入）。

    - ``level``：``error|warning|info``（不区分大小写；其它值视为不过滤），
      优先按数值 ``Level`` 匹配（1/2→error、3→warning、4→info，与系统语言
      无关）；事件缺少数值 ``Level`` 时回退到 ``LevelDisplayName`` 英/中/日
      文案（Error/Critical、Warning、Information 等）；
    - ``query``：大小写不敏感子串，匹配格式化后的整行；
    - 取最新（输入顺序靠前）的至多 ``limit`` 条匹配项，**按时间正序
      （旧 → 新）返回**，与文件/日志尾部顺序一致。
    """
    if isinstance(data, dict):
        items: List[Any] = [data]
    elif isinstance(data, list):
        items = data
    else:
        items = []
    query_l = (query or "").strip().lower()
    level_norm = (level or "").strip().lower()
    if level_norm not in _WIN_LEVEL_TOKENS:
        level_norm = ""
    try:
        max_items = int(limit)
    except (TypeError, ValueError):
        max_items = 200
    if max_items <= 0:
        return []
    matched: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        info = format_windows_event(item)
        if not _win_event_level_matches(
            _win_event_level_number(item), info["level"], level_norm
        ):
            continue
        if query_l and query_l not in info["line"].lower():
            continue
        matched.append(info["line"])
        if len(matched) >= max_items:
            break
    matched.reverse()
    return matched


# ---------------------------------------------------------------------------
# 计划任务（Task 8）：结构化任务校验、cron 行/块、Windows 计划任务归一化
# ---------------------------------------------------------------------------

#: Ayane 管理的 crontab 块标记前缀（标记行后紧跟 cron 行；停用行以 ``#OFF# `` 开头）。
CRON_BLOCK_PREFIX = "# ayane:"
CRON_DISABLED_PREFIX = "#OFF# "

#: 任务类型：once（一次）/ daily / weekly / boot（开机）/ logon（登录，仅 Windows）。
TASK_TYPES: Tuple[str, ...] = ("once", "daily", "weekly", "boot", "logon")
#: 任务动作白名单。
TASK_ACTIONS: Tuple[str, ...] = ("enable", "disable", "run", "delete")
#: 任务名称：字母数字/下划线/中文/空格/点/连字符，1–64 字符。
TASK_NAME_RE = re.compile(r"^[\w\u4e00-\u9fff .\-]{1,64}$")
#: 命令最大长度。
TASK_COMMAND_MAX = 1024
#: 结构化星期索引（Monday=0 … Sunday=6）→ cron 星期字段（0=Sunday、1=Monday … 6=Saturday）。
WEEKDAY_TO_CRON: Tuple[int, ...] = (1, 2, 3, 4, 5, 6, 0)
#: 结构化星期索引（Monday=0 … Sunday=6）→ schtasks ``/D`` 代码。
SCHTASKS_WEEKDAYS: Tuple[str, ...] = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 任务/用户/组/密码校验常量。
USER_ACTIONS: Tuple[str, ...] = (
    "lock",
    "unlock",
    "set_password",
    "add_group",
    "remove_group",
)
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024
MAX_DESCRIPTION_LENGTH = 256
LINUX_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
LINUX_GROUP_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
_WINDOWS_BAD_NAME_CHARS = set('\\/:*?"<>|')


def _has_control_chars(value: str) -> bool:
    """字符串是否含 ASCII 控制字符（0x00–0x1F、0x7F，含换行/制表/CR/NUL）。"""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_task_time(value: Any) -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise InvalidArg("time is required in HH:MM format")
    text = value.strip()
    if not _TIME_RE.match(text):
        raise InvalidArg("time must be HH:MM (00:00-23:59)")
    return text


def _validate_task_date(value: Any) -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise InvalidArg("date is required in YYYY-MM-DD format")
    text = value.strip()
    if not _DATE_RE.match(text):
        raise InvalidArg("date must be YYYY-MM-DD")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise InvalidArg("invalid calendar date") from exc
    return text


def _validate_task_weekdays(value: Any) -> List[int]:
    if not isinstance(value, list):
        raise InvalidArg("weekdays must be a list of integers 0-6 (Monday=0)")
    if not (1 <= len(value) <= 7):
        raise InvalidArg("weekdays must contain 1-7 entries")
    days: List[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or not (0 <= item <= 6):
            raise InvalidArg("weekdays must be integers 0-6 (Monday=0)")
        if item in days:
            raise InvalidArg("weekdays must not contain duplicates")
        days.append(item)
    return sorted(days)


def validate_task_data(data: Any) -> Dict[str, Any]:
    """校验并归一化任务创建数据（非法抛 :class:`InvalidArg`）。

    输入 ``{name, type, time?, date?, weekdays?, command}``；返回同键 dict，
    与类型无关的字段归一为 ``None``（``boot``/``logon`` 忽略 time/date/weekdays）。
    - ``once`` 需要 ``date``（YYYY-MM-DD 合法日历日期）+ ``time``（HH:MM 24h）；
    - ``daily`` 需要 ``time``；``weekly`` 需要 ``time`` + ``weekdays``
      （1–7 个互不相同的 0–6 整数，Monday=0；返回升序）；
    - ``boot`` 只需 ``command``；``logon`` 只需 ``command``（Linux 后端另外拒绝）；
    - ``name`` 去首尾空白后匹配 ``^[\\w\\u4e00-\\u9fff .\\-]{1,64}$``；
    - ``command`` 去首尾空白后非空且 ≤ 1024 字符；
    - 所有字符串字段均拒绝控制字符（含换行，防止 crontab 行注入）。
    """
    if not isinstance(data, dict):
        raise InvalidArg("task data must be an object")
    raw_name = data.get("name")
    if not isinstance(raw_name, str) or _has_control_chars(raw_name):
        raise InvalidArg("task name is required and must not contain control characters")
    name = raw_name.strip()
    if not name or not TASK_NAME_RE.match(name):
        raise InvalidArg(
            "invalid task name: 1-64 chars of letters, digits, CJK, space, dot, underscore or hyphen"
        )
    raw_type = data.get("type")
    if not isinstance(raw_type, str) or _has_control_chars(raw_type):
        raise InvalidArg("task type is required")
    task_type = raw_type.strip()
    if task_type not in TASK_TYPES:
        raise InvalidArg("task type must be one of: " + ", ".join(TASK_TYPES))
    raw_command = data.get("command")
    if not isinstance(raw_command, str) or _has_control_chars(raw_command):
        raise InvalidArg("task command is required and must not contain control characters")
    command = raw_command.strip()
    if not command:
        raise InvalidArg("task command is required")
    if len(command) > TASK_COMMAND_MAX:
        raise InvalidArg(
            f"task command is too long (max {TASK_COMMAND_MAX} characters)"
        )
    time_value: Optional[str] = None
    date_value: Optional[str] = None
    weekdays_value: Optional[List[int]] = None
    if task_type in ("once", "daily", "weekly"):
        time_value = _validate_task_time(data.get("time"))
    if task_type == "once":
        date_value = _validate_task_date(data.get("date"))
    if task_type == "weekly":
        weekdays_value = _validate_task_weekdays(data.get("weekdays"))
    return {
        "name": name,
        "type": task_type,
        "time": time_value,
        "date": date_value,
        "weekdays": weekdays_value,
        "command": command,
    }


def cron_weekdays_to_cron(weekdays: List[int]) -> str:
    """结构化星期列表（Monday=0 … Sunday=6）→ cron 星期字段（升序、逗号连接）。

    Monday=0 → 1、Tuesday=1 → 2 … Saturday=5 → 6、Sunday=6 → 0；
    例如 ``[0, 2]`` → ``"1,3"``，``[6]`` → ``"0"``，``[6, 0]`` → ``"0,1"``。
    """
    numbers = sorted(WEEKDAY_TO_CRON[int(day)] for day in weekdays)
    return ",".join(str(num) for num in numbers)


def schtasks_weekdays(weekdays: List[int]) -> str:
    """结构化星期列表（Monday=0 … Sunday=6）→ schtasks ``/D`` 值（``MON,WED``）。"""
    return ",".join(SCHTASKS_WEEKDAYS[int(day)] for day in weekdays)


def escape_cron_command(command: str) -> str:
    """把命令中的 ``%`` 转义为 ``\\%``（crontab(5) 语义）。

    crontab 中第一个未转义的 ``%`` 会被当作换行：其后的内容作为命令的标准
    输入，而不是命令行的一部分。因此 ``date +%F > /tmp/x`` 必须写入为
    ``date +\\%F > /tmp/x``。只转义 ``%``，其它字符原样保留。
    """
    return str(command).replace("%", "\\%")


def unescape_cron_command(command: str) -> str:
    """把 crontab 命令中的 ``\\%`` 还原为 ``%``（:func:`escape_cron_command` 的逆操作）。"""
    return str(command).replace("\\%", "%")


def cron_schedule_for_task(task: Any) -> str:
    """把已校验任务转为 cron 计划表达式（不含命令）。

    - ``once`` → ``M H D M *``（从 ``date`` 拆月/日，``time`` 拆时/分）；
    - ``daily`` → ``M H * * *``；
    - ``weekly`` → ``M H * * <cron 星期>``（Monday=0 → 1，Sunday=6 → 0）；
    - ``boot`` → ``@reboot``；
    - ``logon`` → Linux 不支持，抛 :class:`InvalidArg`。
    字段为十进制无前导零（如 07:05 → ``5 7``）。
    """
    data = validate_task_data(task)
    task_type = data["type"]
    if task_type == "logon":
        raise InvalidArg("logon tasks are not supported on Linux")
    if task_type == "boot":
        return "@reboot"
    hour, minute = (int(part) for part in data["time"].split(":"))
    if task_type == "daily":
        return f"{minute} {hour} * * *"
    if task_type == "weekly":
        days = cron_weekdays_to_cron(data["weekdays"] or [])
        return f"{minute} {hour} * * {days}"
    # once：date = YYYY-MM-DD → M H D M *（只取月/日，cron 按年循环）
    _year, month, day = (int(part) for part in data["date"].split("-"))
    return f"{minute} {hour} {day} {month} *"


def cron_line_for_task(task: Any) -> str:
    """任务 → 完整 crontab 行（``<cron 表达式> <command>``，命令中的 ``%`` 已转义）。"""
    data = validate_task_data(task)
    return f"{cron_schedule_for_task(data)} {escape_cron_command(data['command'])}"


def _parse_cron_entry(line: str) -> Optional[Tuple[str, str]]:
    """解析单条 cron 行 → ``(schedule, command)``；注释/环境变量/坏行返回 None。"""
    stripped = (line or "").strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("@"):
        parts = stripped.split(None, 1)
        if len(parts) != 2 or not parts[1].strip():
            return None
        return parts[0], parts[1].strip()
    if _CRON_ENV_RE.match(stripped):
        return None
    parts = stripped.split(None, 5)
    if len(parts) < 6 or not parts[5].strip():
        return None
    return " ".join(parts[:5]), parts[5].strip()


def _cron_block_marker(name: str) -> str:
    return CRON_BLOCK_PREFIX + name


def _is_cron_body_line(line: str) -> bool:
    """该行是否属于 ``# ayane:<name>`` 块体（普通 cron 行或 ``#OFF# `` 停用行）。"""
    stripped = (line or "").strip()
    if not stripped:
        return False
    if stripped.startswith(CRON_BLOCK_PREFIX):
        return False
    if stripped.startswith(CRON_DISABLED_PREFIX):
        body = stripped[len(CRON_DISABLED_PREFIX) :].strip()
        if not body or body.startswith("#") or body.startswith(CRON_BLOCK_PREFIX):
            return False
        return _parse_cron_entry(body) is not None
    if stripped.startswith("#"):
        return False
    return _parse_cron_entry(stripped) is not None


def _locate_cron_blocks(lines: List[str], name: str) -> List[Tuple[int, int]]:
    """定位 ``# ayane:<name>`` 块（``[start, end)`` 行范围）。

    块固定为「标记行 + 至多一行块体」（块体为普通 cron 行或 ``#OFF# `` 停用行）；
    紧跟其后的普通 cron 行不属于该块（避免吞掉用户自己的相邻任务）。
    """
    marker = _cron_block_marker(name)
    blocks: List[Tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if lines[index].strip() == marker:
            end = index + 1
            if end < len(lines) and _is_cron_body_line(lines[end]):
                end += 1
            blocks.append((index, end))
            index = end
        else:
            index += 1
    return blocks


def upsert_cron_block(text: str, name: str, lines: List[str]) -> str:
    """在 crontab 文本中插入或替换 ``# ayane:<name>`` 块（纯函数）。

    块固定两行：标记行 ``# ayane:<name>`` + 一条块体行（``lines`` 必须恰好
    包含一条非空行，可带 ``#OFF# `` 停用前缀）。同名块存在时原位替换（首个块
    的位置），重复的同名块被合并；不存在时追加到末尾。其它内容（环境变量、
    注释、普通 cron 行、空行）原样保留；非空结果以换行结尾。
    """
    cleaned_name = str(name or "").strip()
    if not cleaned_name:
        raise ValueError("cron block name is required")
    body = [str(line).strip() for line in (lines or []) if str(line).strip()]
    if len(body) != 1:
        raise ValueError("cron block requires exactly one cron line")
    text_lines = (text or "").splitlines()
    blocks = _locate_cron_blocks(text_lines, cleaned_name)
    insert_at = blocks[0][0] if blocks else len(text_lines)
    for start, end in reversed(blocks):
        del text_lines[start:end]
    text_lines[insert_at:insert_at] = [_cron_block_marker(cleaned_name)] + body
    return "\n".join(text_lines) + ("\n" if text_lines else "")


def remove_cron_block(text: str, name: str) -> str:
    """移除所有 ``# ayane:<name>`` 块（标记行 + 块体行）；不存在时原样返回文本。"""
    cleaned_name = str(name or "").strip()
    if not cleaned_name:
        raise ValueError("cron block name is required")
    text_lines = (text or "").splitlines()
    blocks = _locate_cron_blocks(text_lines, cleaned_name)
    if not blocks:
        return text or ""
    for start, end in reversed(blocks):
        del text_lines[start:end]
    if not text_lines:
        return ""
    return "\n".join(text_lines) + "\n"


def parse_cron_blocks(text: str) -> List[Dict[str, Any]]:
    """解析 crontab 文本中的 ``# ayane:<name>`` 块。

    返回 ``[{name, enabled, schedule, command, line}]``（``line`` 为标记行的
    1 起始行号）；块体行以 ``#OFF# `` 开头时 ``enabled=False``；同名块只保留
    首次出现；没有可解析块体行的块被忽略。
    """
    lines = (text or "").splitlines()
    result: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith(CRON_BLOCK_PREFIX) and len(stripped) > len(CRON_BLOCK_PREFIX):
            marker_line = index + 1
            name = stripped[len(CRON_BLOCK_PREFIX) :].strip()
            end = index + 1
            if end < len(lines) and _is_cron_body_line(lines[end]):
                end += 1
            body = [line.strip() for line in lines[index + 1 : end]]
            index = end
            if not name or name in seen:
                continue
            enabled = True
            schedule = ""
            command = ""
            for raw_line in body:
                line = raw_line
                if line.startswith(CRON_DISABLED_PREFIX):
                    enabled = False
                    line = line[len(CRON_DISABLED_PREFIX) :].strip()
                parsed = _parse_cron_entry(line)
                if parsed is None:
                    continue
                schedule, command = parsed
                command = unescape_cron_command(command)
                break
            if not schedule and not command:
                continue
            seen.add(name)
            result.append(
                {
                    "name": name,
                    "enabled": enabled,
                    "schedule": schedule,
                    "command": command,
                    "line": marker_line,
                }
            )
        else:
            index += 1
    return result


def parse_plain_cron_lines(text: str) -> List[Dict[str, Any]]:
    """解析不属于任何 ``# ayane:<name>`` 块的普通 cron 行。

    返回 ``[{line, schedule, command}]``（``line`` 为 1 起始行号）；跳过
    ayane 块（标记行 + 块体行）、注释、环境变量、空行与坏行。
    """
    lines = (text or "").splitlines()
    skipped: Set[int] = set()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith(CRON_BLOCK_PREFIX) and len(stripped) > len(CRON_BLOCK_PREFIX):
            end = index + 1
            if end < len(lines) and _is_cron_body_line(lines[end]):
                end += 1
            skipped.update(range(index, end))
            index = end
        else:
            index += 1
    result: List[Dict[str, Any]] = []
    for idx, raw in enumerate(lines):
        if idx in skipped:
            continue
        parsed = _parse_cron_entry(raw)
        if parsed is None:
            continue
        result.append({"line": idx + 1, "schedule": parsed[0], "command": parsed[1]})
    return result


def _cron_field_set(field: str, lo: int, hi: int) -> Optional[Set[int]]:
    """解析简单 cron 字段（``*``、``5``、``1,3``）→ 整数集合；不支持返回 None。"""
    text = (field or "").strip()
    if not text:
        return None
    if text == "*":
        return set(range(lo, hi + 1))
    values: Set[int] = set()
    for part in text.split(","):
        token = part.strip()
        if not token.isdigit():
            return None
        value = int(token)
        if value < lo or value > hi:
            return None
        values.add(value)
    return values or None


def next_cron_run(schedule: str, now: Optional[datetime] = None) -> Optional[str]:
    """估算简单 cron 表达式的下一次运行时间（本地时区 ISO 8601，秒精度）。

    仅支持 5 段数值/逗号/``*`` 写法（不支持 ``*/5``、范围、月份/星期名与
    ``@reboot`` 等，返回 None）。``now`` 省略时取当前本地时间；结果严格晚于
    ``now`` 所在分钟（同分钟已触发的计划顺延到下一次）。最多向后搜索 366 天。
    """
    text = (schedule or "").strip()
    if not text or text.startswith("@"):
        return None
    parts = text.split()
    if len(parts) != 5:
        return None
    minute = _cron_field_set(parts[0], 0, 59)
    hour = _cron_field_set(parts[1], 0, 23)
    dom = _cron_field_set(parts[2], 1, 31)
    month = _cron_field_set(parts[3], 1, 12)
    dow_raw = _cron_field_set(parts[4], 0, 7)
    if minute is None or hour is None or dom is None or month is None or dow_raw is None:
        return None
    # cron 中 7 也代表周日，统一为 0。
    dow = {0 if day == 7 else day for day in dow_raw}
    dom_any = parts[2].strip() == "*"
    dow_any = parts[4].strip() == "*"
    current = now if isinstance(now, datetime) else datetime.now()
    start = current.replace(second=0, microsecond=0) + timedelta(minutes=1)
    times = sorted((h, m) for h in hour for m in minute)
    day_index = start.date()
    for offset in range(0, 367):
        day = day_index + timedelta(days=offset)
        if day.month not in month:
            continue
        dom_match = day.day in dom
        cron_dow = (day.weekday() + 1) % 7  # Monday(0) → 1 … Sunday(6) → 0
        dow_match = cron_dow in dow
        if dom_any and dow_any:
            day_match = True
        elif dom_any:
            day_match = dow_match
        elif dow_any:
            day_match = dom_match
        else:
            day_match = dom_match or dow_match
        if not day_match:
            continue
        for h, m in times:
            candidate = datetime(
                day.year, day.month, day.day, h, m, 0, tzinfo=current.tzinfo
            )
            if candidate >= start:
                return candidate.isoformat(timespec="seconds")
    return None


# ---------------------------------------------------------------------------
# Windows 计划任务 / 本地用户与组 / Linux 启动项文件解析（Task 8）
# ---------------------------------------------------------------------------

_WIN_TRIGGER_SUMMARY: Dict[str, str] = {
    "time": "once",
    "boot": "boot",
    "logon": "logon",
    "daily": "daily",
    "weekly": "weekly",
    "monthly": "monthly",
    "monthlydow": "monthly",
    "idle": "idle",
    "event": "event",
    "registration": "registration",
    "sessionstatechange": "session",
}

#: Windows 内置 Administrators 组的各语言名称（小写），用于标记 ``admin``。
WIN_ADMIN_GROUP_NAMES: Set[str] = {
    "administrators",
    "管理员",
    "管理員",
    "管理者",
    "administratoren",
    "administrateurs",
    "administradores",
    "administratori",
    "администраторы",
}


def normalize_win_trigger_summary(trigger: Any) -> str:
    """把触发器 CIM 类名列表（``MSFT_TaskBootTrigger,MSFT_TaskDailyTrigger``）
    归一为逗号连接的简短类型（``boot,daily``）；忽略空项与重复项。"""
    labels: List[str] = []
    for raw in str(trigger or "").split(","):
        token = raw.strip()
        if not token:
            continue
        name = token
        if name.startswith("MSFT_Task"):
            name = name[len("MSFT_Task") :]
        elif name.startswith("MSFT_"):
            name = name[len("MSFT_") :]
        if name.endswith("Trigger"):
            name = name[: -len("Trigger")]
        key = name.strip().lower()
        if not key:
            continue
        label = _WIN_TRIGGER_SUMMARY.get(key, key)
        if label not in labels:
            labels.append(label)
    return ",".join(labels)


def normalize_windows_tasks(data: Any) -> List[Dict[str, Any]]:
    """把 ``Get-ScheduledTask`` 根路径任务 JSON 归一化为 task 结构。

    输入可为列表、单个对象或 None；``id = "win:<TaskName>"``、``schedule`` 为
    触发器类型摘要（逗号连接）、``enabled = State != "Disabled"``、
    ``next_run=None``、``can_action=True``、``source="windows"``；按名称
    （不区分大小写）升序，重复名称只保留首条。
    """
    items: List[Any]
    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        items = []
    result: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        state = str(item.get("State") or item.get("state") or "").strip()
        command = str(item.get("Command") or item.get("command") or "").strip()
        trigger = item.get("Trigger", item.get("trigger", ""))
        result.append(
            {
                "id": f"win:{name}",
                "name": name,
                "schedule": normalize_win_trigger_summary(trigger),
                "command": command,
                "enabled": state.lower() != "disabled",
                "next_run": None,
                "can_action": True,
                "source": "windows",
            }
        )
    result.sort(key=lambda task: (task["name"].lower(), task["name"]))
    return result


def _win_member_basename(member: str) -> str:
    """``DOMAIN\\user`` / ``HOST\\user`` → ``user``（用于成员匹配）。"""
    return member.rsplit("\\", 1)[-1]


def _win_member_display(member: str, computer_name: str) -> str:
    """本机域前缀（``COMPUTER\\user``）去掉前缀；其它主体（NT AUTHORITY\\…、SID）原样。"""
    text = member.strip()
    if "\\" in text:
        domain, _, short = text.rpartition("\\")
        if computer_name and domain.strip().lower() == computer_name.strip().lower():
            return short
    return text


def _win_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value or "").strip().lower()
    return text in ("true", "1", "yes")


def normalize_windows_local_groups(
    data: Any, computer_name: str = ""
) -> List[Dict[str, Any]]:
    """把 ``Get-LocalGroup`` + ``Get-LocalGroupMember`` JSON 归一化为 group 结构。

    返回 ``[{name, gid: None, members}]``：本机成员 ``COMPUTER\\user`` 去掉
    计算机名前缀，其它主体保留原样；批量 ``Members`` 可为单字符串/列表/空；
    按名称（不区分大小写）升序。
    """
    items: List[Any]
    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        items = []
    result: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        raw_members = item.get("Members", item.get("members"))
        if isinstance(raw_members, str):
            raw_members = [raw_members]
        if not isinstance(raw_members, list):
            raw_members = []
        members: List[str] = []
        for member in raw_members:
            if not isinstance(member, str):
                continue
            display = _win_member_display(member, computer_name)
            if display and display not in members:
                members.append(display)
        result.append({"name": name, "gid": None, "members": members})
    result.sort(key=lambda group: (group["name"].lower(), group["name"]))
    return result


def normalize_windows_local_users(
    users: Any, groups: Any, computer_name: str = ""
) -> List[Dict[str, Any]]:
    """把 ``Get-LocalUser`` + 组 JSON 归一化为 user 结构。

    ``admin`` = 属于 Administrators（含本地化组名）；``groups`` = 包含该用户
    的组名列表（按成员短名大小写不敏感匹配，升序）；``disabled = not Enabled``；
    ``uid=None``、``home=""``、``shell=""``；按用户名（不区分大小写）升序。
    """
    norm_groups = normalize_windows_local_groups(groups, computer_name)
    membership: Dict[str, List[str]] = {}
    admin_members: Set[str] = set()
    for group in norm_groups:
        is_admin_group = group["name"].lower() in WIN_ADMIN_GROUP_NAMES
        for member in group["members"]:
            key = _win_member_basename(member).lower()
            membership.setdefault(key, []).append(group["name"])
            if is_admin_group:
                admin_members.add(key)
    items: List[Any]
    if isinstance(users, dict):
        items = [users]
    elif isinstance(users, list):
        items = users
    else:
        items = []
    result: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        username = str(item.get("Name") or item.get("name") or "").strip()
        if not username or username in seen:
            continue
        seen.add(username)
        key = username.lower()
        user_groups = sorted(set(membership.get(key, [])))
        result.append(
            {
                "username": username,
                "uid": None,
                "groups": user_groups,
                "home": "",
                "shell": "",
                "description": str(
                    item.get("Description") or item.get("description") or ""
                ).strip(),
                "disabled": not _win_truthy(item.get("Enabled", item.get("enabled", True))),
                "admin": key in admin_members,
            }
        )
    result.sort(key=lambda user: (user["username"].lower(), user["username"]))
    return result


def parse_desktop_file(text: str) -> Dict[str, Any]:
    """解析 ``~/.config/autostart/*.desktop`` 的 ``[Desktop Entry]``。

    返回 ``{name, exec, hidden}``：只取 ``[Desktop Entry]`` 段的 ``Name`` /
    ``Exec`` / ``Hidden``（首个值生效）；``Hidden=true`` 时 ``hidden=True``。
    """
    name = ""
    exec_cmd = ""
    hidden = False
    in_entry = True
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key == "Name" and not name:
            name = value
        elif key == "Exec" and not exec_cmd:
            exec_cmd = value
        elif key == "Hidden" and value.lower() == "true":
            hidden = True
    return {"name": name, "exec": exec_cmd, "hidden": hidden}


def parse_rc_local(text: str) -> List[str]:
    """提取 ``/etc/rc.local`` 中的可执行内容行（去掉注释、shebang、空行与 ``exit 0``）。"""
    result: List[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("exit 0", "exit 0;", ":"):
            continue
        result.append(line)
    return result


# ---------------------------------------------------------------------------
# 用户/组/密码/动作参数校验（Task 8，API 与双平台后端共用）
# ---------------------------------------------------------------------------


def validate_username(value: Any) -> str:
    """校验 Windows 通用用户名：1–32 字符、无控制字符、不含 ``\\ / : * ? " < > |``、
    不以 ``.`` 结尾；返回去首尾空白后的名称（错误消息不回显输入）。"""
    if not isinstance(value, str):
        raise InvalidArg("username is required")
    if _has_control_chars(value):
        raise InvalidArg("invalid username")
    name = value.strip()
    if not (1 <= len(name) <= 32):
        raise InvalidArg("username must be 1-32 characters")
    if any(ch in _WINDOWS_BAD_NAME_CHARS for ch in name):
        raise InvalidArg('username must not contain any of \\ / : * ? " < > |')
    if name.endswith("."):
        raise InvalidArg("username must not end with a dot")
    return name


def validate_linux_username(value: Any) -> str:
    """校验 Linux 用户名：``^[a-z_][a-z0-9_-]{0,31}$``（严格 ``\\Z`` 结尾，拒绝控制字符）。"""
    if (
        not isinstance(value, str)
        or _has_control_chars(value)
        or not LINUX_USERNAME_RE.fullmatch(value)
    ):
        raise InvalidArg(
            "invalid Linux username: must match ^[a-z_][a-z0-9_-]{0,31}$"
        )
    return value


def validate_group_name(value: Any) -> str:
    """校验 Windows 组名：1–256 字符、无控制字符、不含 ``\\ / : * ? " < > |``、不以 ``.`` 结尾。"""
    if not isinstance(value, str):
        raise InvalidArg("group name is required")
    if _has_control_chars(value):
        raise InvalidArg("invalid group name")
    name = value.strip()
    if not (1 <= len(name) <= 256):
        raise InvalidArg("group name must be 1-256 characters")
    if any(ch in _WINDOWS_BAD_NAME_CHARS for ch in name):
        raise InvalidArg('group name must not contain any of \\ / : * ? " < > |')
    if name.endswith("."):
        raise InvalidArg("group name must not end with a dot")
    return name


def validate_linux_group(value: Any) -> str:
    """校验 Linux 组名：``^[a-z_][a-z0-9_-]{0,31}$``（严格 ``\\Z`` 结尾，拒绝控制字符）。"""
    if (
        not isinstance(value, str)
        or _has_control_chars(value)
        or not LINUX_GROUP_RE.fullmatch(value)
    ):
        raise InvalidArg("invalid Linux group name: must match ^[a-z_][a-z0-9_-]{0,31}$")
    return value


def validate_password(value: Any) -> str:
    """校验密码：字符串、≥ 8 字符、≤ 1024 字符、不含控制字符（含换行/NUL）。

    错误消息不回显密码内容。
    """
    if not isinstance(value, str):
        raise InvalidArg("password is required")
    if len(value) < MIN_PASSWORD_LENGTH:
        raise InvalidArg(
            f"password must be at least {MIN_PASSWORD_LENGTH} characters"
        )
    if len(value) > MAX_PASSWORD_LENGTH:
        raise InvalidArg(
            f"password is too long (max {MAX_PASSWORD_LENGTH} characters)"
        )
    if _has_control_chars(value):
        raise InvalidArg("password must not contain control characters")
    return value


def validate_description(value: Any, max_length: int = MAX_DESCRIPTION_LENGTH) -> str:
    """校验用户说明：None → ``""``；字符串、无控制字符、去首尾空白后 ≤ max_length。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidArg("description must be a string")
    if _has_control_chars(value):
        raise InvalidArg("description must not contain control characters")
    text = value.strip()
    if len(text) > max_length:
        raise InvalidArg(f"description is too long (max {max_length} characters)")
    return text


def validate_user_action(action: Any) -> str:
    """用户操作白名单：``lock|unlock|set_password|add_group|remove_group``。"""
    if not isinstance(action, str) or action not in USER_ACTIONS:
        raise InvalidArg(
            "invalid user action: "
            + repr(action)
            + " (expected one of: "
            + ", ".join(USER_ACTIONS)
            + ")"
        )
    return action


def validate_task_action(action: Any) -> str:
    """计划任务操作白名单：``enable|disable|run|delete``。"""
    if not isinstance(action, str) or action not in TASK_ACTIONS:
        raise InvalidArg(
            "invalid task action: "
            + repr(action)
            + " (expected one of: "
            + ", ".join(TASK_ACTIONS)
            + ")"
        )
    return action




# 网络：ip / resolv.conf / ss 连接 / Windows netstat·网络配置（Task 9）
# ---------------------------------------------------------------------------


def _text_value(value: Any) -> str:
    """None → 空串；其它值转字符串并去首尾空白。"""
    if value is None:
        return ""
    return str(value).strip()


def _iter_json_lines(text: Any) -> List[Dict[str, Any]]:
    """把逐行 JSON 文本（``--format '{{json .}}'``）解析为 dict 列表。

    空行、坏 JSON 行与非对象行被跳过；首行 BOM 被忽略。
    """
    if text is None:
        return []
    if isinstance(text, (list, dict)):
        return [item for item in (text if isinstance(text, list) else [text]) if isinstance(item, dict)]
    raw = str(text).lstrip("\ufeff")
    result: List[Dict[str, Any]] = []
    for index, line in enumerate(raw.splitlines()):
        candidate = line.strip()
        if index == 0:
            candidate = candidate.lstrip("\ufeff")
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            result.append(obj)
    return result


def _clamp_limit(limit: Any, default: int = 200, maximum: int = 1000) -> int:
    """宽松解析并夹取 1..maximum 的条目上限；非法值返回 default。"""
    if isinstance(limit, bool):
        return default
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(maximum, value))


_IP_FAMILY_MAP: Dict[str, str] = {
    "inet": "ipv4",
    "ipv4": "ipv4",
    "4": "ipv4",
    "2": "ipv4",
    "inet6": "ipv6",
    "ipv6": "ipv6",
    "6": "ipv6",
    "23": "ipv6",
}


def _normalize_ip_family(value: Any, address: str = "") -> str:
    """地址族（``inet``/``inet6``、``IPv4``/``IPv6``、枚举 2/23）→ ``ipv4|ipv6``。"""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return _IP_FAMILY_MAP.get(str(int(value)), "")
    text = str(value or "").strip().lower()
    if text in _IP_FAMILY_MAP:
        return _IP_FAMILY_MAP[text]
    if ":" in (address or ""):
        return "ipv6"
    if address:
        return "ipv4"
    return ""


def _normalize_mac(value: Any) -> str:
    """MAC 归一为小写冒号分隔（Windows ``AA-BB-..`` → ``aa:bb:..``）；空串保留。"""
    text = str(value or "").strip().lower().replace("-", ":")
    return text


def parse_ip_addr_json(text: Any) -> List[Dict[str, Any]]:
    """解析 ``ip -j addr show`` JSON → interface 列表。

    返回 ``[{name, mac, addresses: [{family, address, prefix}], up}]``；
    ``family`` 归一为 ``ipv4|ipv6``；``mac`` 小写；``up`` 为
    ``operstate == "up"`` 或 flags 含 ``UP``（loopback 的 UNKNOWN + UP 视为 up）。
    """
    data = _load_json_maybe(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    result: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = _text_value(item.get("ifname") or item.get("name"))
        if not name:
            continue
        mac = _normalize_mac(item.get("address") or item.get("mac"))
        operstate = _text_value(item.get("operstate")).lower()
        flags = item.get("flags") if isinstance(item.get("flags"), list) else []
        up = operstate == "up" or any(_text_value(flag).upper() == "UP" for flag in flags)
        addresses: List[Dict[str, Any]] = []
        addr_info = item.get("addr_info")
        for info in addr_info if isinstance(addr_info, list) else []:
            if not isinstance(info, dict):
                continue
            local = _text_value(info.get("local") or info.get("address"))
            if not local:
                continue
            family = _normalize_ip_family(info.get("family"), local) or "ipv4"
            try:
                prefix = int(info.get("prefixlen", info.get("prefix", 0)) or 0)
            except (TypeError, ValueError):
                prefix = 0
            addresses.append({"family": family, "address": local, "prefix": prefix})
        result.append({"name": name, "mac": mac, "addresses": addresses, "up": bool(up)})
    return result


_IP_IFACE_TEXT_RE = re.compile(r"^\d+:\s+([^\s:@]+)(?:@[^\s:]+)?:\s+<([^>]*)>")
_IP_STATE_TEXT_RE = re.compile(r"\bstate\s+(\S+)")
_IP_LINK_TEXT_RE = re.compile(r"^\s+link/\S+\s+([0-9a-fA-F:]{17})\b")
_IP_INET_TEXT_RE = re.compile(r"^\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})/(\d+)")
_IP_INET6_TEXT_RE = re.compile(r"^\s+inet6\s+([^\s/]+)/(\d+)")


def parse_ip_addr_text(text: str) -> List[Dict[str, Any]]:
    """解析 ``ip addr show`` 文本（旧版 iproute2 无 ``-j`` 时的回退）。"""
    result: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for raw in (text or "").splitlines():
        if raw and not raw[0].isspace():
            match = _IP_IFACE_TEXT_RE.match(raw)
            if match:
                name = match.group(1).strip()
                flags = {part.strip().upper() for part in match.group(2).split(",") if part.strip()}
                state_match = _IP_STATE_TEXT_RE.search(raw)
                state = state_match.group(1).lower() if state_match else ""
                current = {
                    "name": name,
                    "mac": "",
                    "addresses": [],
                    "up": state == "up" or "UP" in flags,
                }
                result.append(current)
            else:
                current = None
            continue
        if current is None:
            continue
        link = _IP_LINK_TEXT_RE.match(raw)
        if link:
            current["mac"] = _normalize_mac(link.group(1))
            continue
        v4 = _IP_INET_TEXT_RE.match(raw)
        if v4:
            current["addresses"].append(
                {"family": "ipv4", "address": v4.group(1), "prefix": int(v4.group(2))}
            )
            continue
        v6 = _IP_INET6_TEXT_RE.match(raw)
        if v6:
            current["addresses"].append(
                {"family": "ipv6", "address": v6.group(1), "prefix": int(v6.group(2))}
            )
    return [item for item in result if item["name"]]


def _route_metric(value: Any) -> int:
    if isinstance(value, list):
        value = value[0] if value else 0
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def parse_ip_route_json(text: Any) -> List[Dict[str, Any]]:
    """解析 ``ip -j route show default`` JSON → 默认网关列表。

    返回 ``[{address, device, metric}]``（无 gateway 的 link 路由忽略；支持
    multipath ``nexthops``）。
    """
    data = _load_json_maybe(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    result: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        base_dev = _text_value(item.get("dev") or item.get("device"))
        base_metric = _route_metric(item.get("metric"))
        nexthops = item.get("nexthops")
        if isinstance(nexthops, list) and nexthops:
            for hop in nexthops:
                if not isinstance(hop, dict):
                    continue
                address = _text_value(hop.get("gateway") or hop.get("via"))
                if not address:
                    continue
                result.append(
                    {
                        "address": address,
                        "device": _text_value(hop.get("dev") or hop.get("device")) or base_dev,
                        "metric": _route_metric(hop.get("metric", base_metric)),
                    }
                )
            continue
        address = _text_value(item.get("gateway") or item.get("via"))
        if not address:
            continue
        result.append(
            {"address": address, "device": base_dev, "metric": base_metric}
        )
    return result


def parse_ip_route_text(text: str) -> List[Dict[str, Any]]:
    """解析 ``ip route show default`` 文本 → 默认网关列表（回退）。"""
    result: List[Dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line.startswith("default"):
            continue
        via = re.search(r"\bvia\s+(\S+)", line)
        if not via:
            continue
        dev = re.search(r"\bdev\s+(\S+)", line)
        metric = re.search(r"\bmetric\s+(\d+)", line)
        result.append(
            {
                "address": via.group(1),
                "device": dev.group(1) if dev else "",
                "metric": int(metric.group(1)) if metric else 0,
            }
        )
    return result


def parse_resolv_conf(text: str) -> List[str]:
    """解析 ``/etc/resolv.conf`` 的 ``nameserver`` 行（保序去重）。"""
    result: List[str] = []
    seen = set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        parts = line.split()
        if len(parts) < 2 or parts[0].lower() != "nameserver":
            continue
        server = parts[1].strip()
        if server and server not in seen:
            seen.add(server)
            result.append(server)
    return result


def format_endpoint(address: str, port: int) -> str:
    """把 ``(address, port)`` 格式化为可读端点串（IPv6 加方括号，``*:*`` 保留）。"""
    addr = _text_value(address)
    if not addr:
        return ""
    port_num = _to_port(str(port)) if not isinstance(port, bool) else 0
    if addr == "*":
        return f"*:{port_num if port_num else '*'}"
    if ":" in addr and not (addr.startswith("[") and addr.endswith("]")):
        return f"[{addr}]:{port_num}"
    return f"{addr}:{port_num}"


def parse_ss_connections(text: str, limit: int = 200) -> List[Dict[str, Any]]:
    """解析 ``ss -tunpH state established`` → 已建立连接列表。

    返回 ``[{proto, local, remote, state, pid, process}]``；``state`` 固定
    ``"established"``；端点格式见 :func:`format_endpoint`；仅保留 tcp/udp；
    结果最多 ``limit``（1..1000）条。
    """
    max_items = _clamp_limit(limit, 200, 1000)
    result: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        netid = parts[0].lower()
        if netid in ("netid", "state"):
            continue
        proto = netid[:-1] if netid.endswith("6") and netid[:-1] in ("tcp", "udp") else netid
        if proto not in ("tcp", "udp"):
            continue
        state = parts[1].strip().lower()
        if state not in ("estab", "established"):
            continue
        local_addr, local_port = _split_addr_port(parts[4])
        remote_addr, remote_port = _split_addr_port(parts[5])
        if not local_addr:
            continue
        pid: Optional[int] = None
        process = ""
        match = _SS_USERS_RE.search(line)
        if match:
            process = match.group(1)
            try:
                pid = int(match.group(2))
            except ValueError:
                pid = None
        result.append(
            {
                "proto": proto,
                "local": format_endpoint(local_addr, local_port),
                "remote": format_endpoint(remote_addr, remote_port),
                "state": "established",
                "pid": pid,
                "process": process,
            }
        )
        if len(result) >= max_items:
            break
    return result


def listening_ports_from_netstat(
    rows: List[Dict[str, Any]], process_map: Optional[Dict[int, str]] = None
) -> List[Dict[str, Any]]:
    """把 ``parse_netstat_windows`` 行中的 LISTENING 项转为 port 结构（按端口排序）。"""
    proc = process_map or {}
    result: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if _text_value(row.get("state")).upper() != "LISTENING":
            continue
        raw_pid = row.get("pid")
        pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        result.append(
            {
                "proto": _text_value(row.get("proto")).lower(),
                "address": _text_value(row.get("address")),
                "port": _to_port(str(row.get("port", 0))),
                "pid": pid,
                "process": _text_value(proc.get(pid)) if pid is not None else "",
            }
        )
    result.sort(key=lambda item: (item["port"], item["proto"], item["address"]))
    return result


def netstat_listening_ports(
    text: str, process_map: Optional[Dict[int, str]] = None
) -> List[Dict[str, Any]]:
    """解析 ``netstat -ano`` 文本中的监听端口（TCP LISTENING）。"""
    return listening_ports_from_netstat(parse_netstat_windows(text), process_map)


def connections_from_netstat(
    rows: List[Dict[str, Any]],
    process_map: Optional[Dict[int, str]] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """把 ``parse_netstat_windows`` 行中的 ESTABLISHED 项转为连接列表。"""
    max_items = _clamp_limit(limit, 200, 1000)
    proc = process_map or {}
    result: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if _text_value(row.get("state")).upper() != "ESTABLISHED":
            continue
        raw_pid = row.get("pid")
        pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        result.append(
            {
                "proto": _text_value(row.get("proto")).lower(),
                "local": format_endpoint(
                    _text_value(row.get("address")), _to_port(str(row.get("port", 0)))
                ),
                "remote": format_endpoint(
                    _text_value(row.get("remote_address")),
                    _to_port(str(row.get("remote_port", 0))),
                ),
                "state": "established",
                "pid": pid,
                "process": _text_value(proc.get(pid)) if pid is not None else "",
            }
        )
        if len(result) >= max_items:
            break
    return result


def netstat_connections(
    text: str,
    process_map: Optional[Dict[int, str]] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """解析 ``netstat -ano`` 文本中的已建立连接（ESTABLISHED，限 ``limit``）。"""
    return connections_from_netstat(parse_netstat_windows(text), process_map, limit)


def parse_windows_process_names(data: Any) -> Dict[int, str]:
    """把 ``Get-Process | Select Id,ProcessName`` JSON 转为 ``{pid: name}``。"""
    items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    result: Dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("Id", item.get("id", item.get("ProcessId")))
        if isinstance(raw_id, bool):
            continue
        try:
            pid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if pid < 0:
            continue
        name = _text_value(item.get("ProcessName") or item.get("process_name") or item.get("Name"))
        if name:
            result[pid] = name
    return result


def normalize_windows_net_config(data: Any) -> Dict[str, Any]:
    """把 Windows 网络 PowerShell 原始数据归一为 ``{interfaces, gateways, dns}``。

    输入 ``{adapters, addrs, routes, dns}``（各字段可为单对象或数组）：
    - ``adapters``（Get-NetAdapter）：``Name/MacAddress/Status`` → interface 与 up；
    - ``addrs``（Get-NetIPAddress）：``InterfaceAlias/AddressFamily/IPAddress/PrefixLength``；
    - ``routes``（Get-NetRoute）：``NextHop/InterfaceAlias/RouteMetric`` → gateways；
    - ``dns``（Get-DnsClientServerAddress）：``InterfaceAlias/ServerAddresses`` → 去重 dns 列表。
    """
    empty: Dict[str, Any] = {"interfaces": [], "gateways": [], "dns": []}
    if not isinstance(data, dict):
        return empty
    interfaces: List[Dict[str, Any]] = []
    by_name: Dict[str, Dict[str, Any]] = {}
    for adapter in _as_dict_list(data.get("adapters")):
        name = _text_value(adapter.get("Name") or adapter.get("name"))
        if not name or name in by_name:
            continue
        status = _text_value(adapter.get("Status") or adapter.get("status")).lower()
        entry = {
            "name": name,
            "mac": _normalize_mac(adapter.get("MacAddress") or adapter.get("mac")),
            "addresses": [],
            "up": status == "up",
        }
        by_name[name] = entry
        interfaces.append(entry)
    seen_addrs: Dict[str, set] = {}
    for addr in _as_dict_list(data.get("addrs") or data.get("addresses")):
        alias = _text_value(addr.get("InterfaceAlias") or addr.get("interface_alias"))
        ip = _text_value(addr.get("IPAddress") or addr.get("ip_address") or addr.get("Address"))
        if not alias or not ip:
            continue
        entry = by_name.get(alias)
        if entry is None:
            entry = {"name": alias, "mac": "", "addresses": [], "up": True}
            by_name[alias] = entry
            interfaces.append(entry)
        family = _normalize_ip_family(addr.get("AddressFamily", addr.get("family")), ip)
        if family not in ("ipv4", "ipv6"):
            continue
        try:
            prefix = int(addr.get("PrefixLength", addr.get("prefix", 0)) or 0)
        except (TypeError, ValueError):
            prefix = 0
        key = (family, ip, prefix)
        if key in seen_addrs.setdefault(alias, set()):
            continue
        seen_addrs[alias].add(key)
        entry["addresses"].append({"family": family, "address": ip, "prefix": prefix})

    gateways: List[Dict[str, Any]] = []
    seen_gw = set()
    for route in _as_dict_list(data.get("routes") or data.get("gateways")):
        address = _text_value(route.get("NextHop") or route.get("address") or route.get("gateway"))
        if not address or address in ("0.0.0.0", "::"):
            continue
        device = _text_value(route.get("InterfaceAlias") or route.get("device"))
        metric = _route_metric(route.get("RouteMetric", route.get("metric")))
        key = (address, device)
        if key in seen_gw:
            continue
        seen_gw.add(key)
        gateways.append({"address": address, "device": device, "metric": metric})

    dns: List[str] = []
    seen_dns = set()
    for item in _as_dict_list(data.get("dns")):
        if isinstance(item, str):
            servers: List[Any] = [item]
        else:
            servers = item.get("ServerAddresses")
            if servers is None:
                servers = item.get("server_addresses", item.get("servers", []))
            if isinstance(servers, str):
                servers = [servers]
            if not isinstance(servers, list):
                servers = []
        for server in servers:
            text = _text_value(server)
            if text and text not in seen_dns:
                seen_dns.add(text)
                dns.append(text)

    return {"interfaces": interfaces, "gateways": gateways, "dns": dns}


def _as_dict_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


# ---------------------------------------------------------------------------
# Docker CLI 输出（逐行 JSON）
# ---------------------------------------------------------------------------


def parse_docker_ps_json(text: Any) -> List[Dict[str, Any]]:
    """解析 ``docker ps -a --format '{{json .}}'`` 逐行 JSON → container 列表。

    返回 ``[{id, name, image, state, status, ports, created}]``；空行/坏行跳过。
    """
    result: List[Dict[str, Any]] = []
    for obj in _iter_json_lines(text):
        cid = _text_value(obj.get("ID") or obj.get("Id") or obj.get("id"))
        name = _text_value(obj.get("Names") or obj.get("Name") or obj.get("name"))
        if not cid and not name:
            continue
        result.append(
            {
                "id": cid,
                "name": name,
                "image": _text_value(obj.get("Image") or obj.get("image")),
                "state": _text_value(obj.get("State") or obj.get("state")),
                "status": _text_value(obj.get("Status") or obj.get("status")),
                "ports": _text_value(obj.get("Ports") or obj.get("ports")),
                "created": _text_value(
                    obj.get("CreatedAt") or obj.get("Created") or obj.get("created")
                ),
            }
        )
    return result


def parse_docker_images_json(text: Any) -> List[Dict[str, Any]]:
    """解析 ``docker images --format '{{json .}}'`` 逐行 JSON → image 列表。

    返回 ``[{id, repository, tag, size, created}]``（``created`` 取 CreatedSince
    或 CreatedAt）。
    """
    result: List[Dict[str, Any]] = []
    for obj in _iter_json_lines(text):
        iid = _text_value(obj.get("ID") or obj.get("Id") or obj.get("id"))
        repository = _text_value(obj.get("Repository") or obj.get("repository"))
        if not iid and not repository:
            continue
        result.append(
            {
                "id": iid,
                "repository": repository,
                "tag": _text_value(obj.get("Tag") or obj.get("tag")),
                "size": _text_value(obj.get("Size") or obj.get("size")),
                "created": _text_value(
                    obj.get("CreatedSince")
                    or obj.get("CreatedAt")
                    or obj.get("created")
                ),
            }
        )
    return result


# ---------------------------------------------------------------------------
# 防火墙：规则校验 / firewalld / nft
# ---------------------------------------------------------------------------

FIREWALL_DIRECTIONS: Dict[str, str] = {
    "in": "in",
    "inbound": "in",
    "out": "out",
    "outbound": "out",
}
FIREWALL_ACTIONS: Dict[str, str] = {
    "allow": "allow",
    "block": "block",
    "deny": "block",
    "drop": "block",
}
FIREWALL_PROTOCOLS = ("tcp", "udp", "any")
_FW_PORT_RANGE_RE = re.compile(r"^(\d{1,5}):(\d{1,5})\Z")
#: 删除类防火墙规则 id / Name 的最大长度。
FIREWALL_RULE_ID_MAX = 256
#: PowerShell ``-Name`` 通配符字符（Remove-NetFirewallRule 会按通配符匹配）。
_FW_RULE_ID_WILDCARDS = frozenset("*?[]")


def validate_firewall_rule_id(value: Any, max_length: int = FIREWALL_RULE_ID_MAX) -> str:
    """校验删除防火墙规则用的 id / Name（非法抛 ``ValueError``）。

    接受 ``GET /api/firewall`` 可能返回的任意真实规则 Name（含空格、反斜杠、
    冒号、非 ASCII；Windows 自动生成的提示规则名最长 133 字符），仅拒绝：
    - 非字符串 / 空串 / 纯空白；
    - 长度 > ``max_length``（默认 256）；
    - 控制字符（``\\x00-\\x1f`` 与 ``\\x7f``）；
    - PowerShell 通配符字符 ``* ? [ ]``（``-Name`` 会按通配符匹配，可能误删）。

    值本身只经 ``_ps_quote`` 安全传入 PowerShell（普通字符串单引号转义；
    含 U+2018–U+201F 智能引号时改用 UTF-8 Base64 表达式，避免 PowerShell
    将智能引号当作引号分隔符而闭合字面量），不做 shell 拼接；返回值保持
    原样（不去空白，确保与规则 Name 精确匹配）。
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("rule id is required")
    if len(value) > max_length:
        raise ValueError(f"rule id must be at most {max_length} characters")
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127:
            raise ValueError("rule id must not contain control characters")
        if ch in _FW_RULE_ID_WILDCARDS:
            raise ValueError("rule id must not contain wildcard characters (* ? [ ])")
    return value


def _validate_fw_port(value: Any, allow_range: bool) -> Any:
    """校验防火墙端口：单端口 1..65535（int 或数字字符串）→ int；
    ``allow_range=True`` 时额外接受 ``a:b`` 范围（1<=a<=b<=65535）并返回字符串。
    """
    if isinstance(value, bool):
        raise ValueError("port must be an integer between 1 and 65535")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("port is required")
        if allow_range:
            match = _FW_PORT_RANGE_RE.match(text)
            if match:
                start, end = int(match.group(1)), int(match.group(2))
                if not (1 <= start <= end <= 65535):
                    raise ValueError("port range must satisfy 1 <= start <= end <= 65535")
                return f"{start}:{end}"
        if not text.isdigit():
            raise ValueError("port must be an integer between 1 and 65535")
        port = int(text)
    else:
        raise ValueError("port must be an integer between 1 and 65535")
    if not (1 <= port <= 65535):
        raise ValueError("port must be between 1 and 65535")
    return port


def normalize_firewall_rule(rule: Any, allow_range: bool = False) -> Dict[str, Any]:
    """校验并归一化新增防火墙规则（非法抛 ``ValueError``）。

    输入 ``{name, direction, action, protocol, port}``：
    - ``name`` 必须为非空字符串，去首尾空白后 ≤ 128 字符且不含控制字符；
    - ``direction``：``in|inbound|out|outbound`` → ``in|out``；
    - ``action``：``allow|block|deny|drop`` → ``allow|block``；
    - ``protocol``：``tcp|udp|any``（小写）；
    - ``port``：1..65535 的整数（或数字字符串）→ int；``allow_range=True``
      时额外接受 ``a:b`` 范围 → ``"a:b"``（范围必须配合 ``tcp|udp``，
      ``protocol=any`` + 范围 → 非法）。
    """
    if not isinstance(rule, dict):
        raise ValueError("firewall rule must be a JSON object")
    raw_name = rule.get("name")
    if not isinstance(raw_name, str):
        raise ValueError("rule name is required")
    name = raw_name.strip()
    if not name:
        raise ValueError("rule name is required")
    if len(name) > 128:
        raise ValueError("rule name must be at most 128 characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("rule name must not contain control characters")

    raw_direction = rule.get("direction")
    direction = (
        FIREWALL_DIRECTIONS.get(raw_direction.strip().lower())
        if isinstance(raw_direction, str)
        else None
    )
    if direction is None:
        raise ValueError("direction must be one of: in, out (or inbound, outbound)")

    raw_action = rule.get("action")
    action = (
        FIREWALL_ACTIONS.get(raw_action.strip().lower())
        if isinstance(raw_action, str)
        else None
    )
    if action is None:
        raise ValueError("action must be one of: allow, block (or deny)")

    raw_protocol = rule.get("protocol")
    protocol = raw_protocol.strip().lower() if isinstance(raw_protocol, str) else ""
    if protocol not in FIREWALL_PROTOCOLS:
        raise ValueError("protocol must be one of: tcp, udp, any")

    port = _validate_fw_port(rule.get("port"), bool(allow_range))
    if isinstance(port, str) and ":" in port and protocol == "any":
        raise ValueError("port range requires protocol tcp or udp")
    return {
        "name": name,
        "direction": direction,
        "action": action,
        "protocol": protocol,
        "port": port,
    }


def parse_firewalld_list_all(text: str) -> Dict[str, Any]:
    """解析 ``firewall-cmd --list-all`` 输出。

    返回 ``{zone, active, target, services: [str], ports: [str]}``；首行
    ``<zone> (active)`` 解析 zone/active，``services:/ports:`` 拆为列表。
    """
    info: Dict[str, Any] = {
        "zone": "",
        "active": False,
        "target": "",
        "services": [],
        "ports": [],
    }
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if not info["zone"] and ":" not in line:
            match = re.match(r"^(\S+)(?:\s+\((active|inactive)\))?$", line)
            if match:
                info["zone"] = match.group(1)
                info["active"] = (match.group(2) or "").lower() == "active"
                continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key_l = key.strip().lower()
        value = value.strip()
        if key_l == "target":
            info["target"] = value
        elif key_l in ("services", "ports"):
            items = [token for token in value.split() if token and token.lower() != "none"]
            info[key_l] = items
    return info


def _nft_rule_public(info: Dict[str, Any], index: int) -> Dict[str, Any]:
    """把单条 nft 规则对象（``{"rule": {...}}`` 内层）转为 firewall rule 结构。"""
    family = _text_value(info.get("family"))
    table = _text_value(info.get("table"))
    chain = _text_value(info.get("chain"))
    expr = info.get("expr")
    port = ""
    protocol = ""
    action = ""
    for item in expr if isinstance(expr, list) else []:
        if not isinstance(item, dict):
            continue
        match = item.get("match")
        if isinstance(match, dict):
            left = match.get("left") if isinstance(match.get("left"), dict) else {}
            payload = left.get("payload") if isinstance(left.get("payload"), dict) else {}
            field = _text_value(payload.get("field")).lower()
            proto = _text_value(payload.get("protocol")).lower()
            if field == "dport":
                right = match.get("right")
                if isinstance(right, (int, float)) and not isinstance(right, bool):
                    port = str(int(right))
                elif isinstance(right, str):
                    port = right.strip()
                if proto in ("tcp", "udp"):
                    protocol = proto
        if "accept" in item:
            action = "allow"
        elif "drop" in item or "reject" in item:
            action = "block"
    chain_l = chain.lower()
    if chain_l in ("input", "prerouting", "forward"):
        direction = "in"
    elif chain_l in ("output", "postrouting"):
        direction = "out"
    else:
        direction = ""
    if protocol not in ("tcp", "udp"):
        protocol = "any"
    name_parts = [part for part in (chain, protocol if protocol in ("tcp", "udp") else "", f"port {port}" if port else "") if part]
    name = " ".join(name_parts) or f"rule {index}"
    return {
        "id": f"{family}:{table}:{chain}:{index}",
        "name": name,
        "direction": direction,
        "action": action,
        "protocol": protocol,
        "port": port,
        "enabled": True,
    }


_NFT_POLICY_MAP: Dict[str, str] = {"accept": "allow", "drop": "block", "reject": "block"}


def parse_nft_ruleset_json(text: Any) -> Dict[str, Any]:
    """解析 ``nft -j list ruleset`` JSON 为只读摘要。

    返回 ``{tables, chains: [{family, table, name, policy}], rules, default_in}``；
    ``rules`` 为 firewall rule 结构（``id = family:table:chain:序号``，
    direction 由链名推断，action 由 accept/drop/reject 推断，dport/proto 从
    payload match 提取）；``default_in`` 取 input 链 policy（accept→allow，
    drop/reject→block）。
    """
    data = _load_json_maybe(text)
    entries: Any = None
    if isinstance(data, dict):
        entries = data.get("nftables")
    elif isinstance(data, list):
        entries = data
    result: Dict[str, Any] = {
        "tables": 0,
        "chains": [],
        "rules": [],
        "default_in": "",
    }
    if not isinstance(entries, list):
        return result
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        table = entry.get("table")
        if isinstance(table, dict):
            result["tables"] += 1
            continue
        chain = entry.get("chain")
        if isinstance(chain, dict):
            name = _text_value(chain.get("name"))
            policy = _text_value(chain.get("policy")).lower()
            record = {
                "family": _text_value(chain.get("family")),
                "table": _text_value(chain.get("table")),
                "name": name,
                "policy": policy,
            }
            result["chains"].append(record)
            if name.lower() == "input" and policy in _NFT_POLICY_MAP and not result["default_in"]:
                result["default_in"] = _NFT_POLICY_MAP[policy]
            continue
        rule = entry.get("rule")
        if isinstance(rule, dict):
            index = len(result["rules"]) + 1
            result["rules"].append(_nft_rule_public(rule, index))
    return result


__all__ = [
    "FIREWALL_ACTIONS",
    "FIREWALL_DIRECTIONS",
    "FIREWALL_PROTOCOLS",
    "FIREWALL_RULE_ID_MAX",
    "WIN_LEVEL_NUMBERS",
    "connections_from_netstat",
    "format_endpoint",
    "format_windows_event",
    "format_windows_events",
    "listening_ports_from_netstat",
    "merge_systemctl_services",
    "netstat_connections",
    "netstat_listening_ports",
    "normalize_firewall_rule",
    "normalize_win_firewall",
    "normalize_windows_net_config",
    "normalize_windows_services",
    "parse_crontab",
    "parse_docker_images_json",
    "parse_docker_ps_json",
    "parse_firewalld_list_all",
    "parse_group",
    "parse_ip_addr_json",
    "parse_ip_addr_text",
    "parse_ip_route_json",
    "parse_ip_route_text",
    "parse_netstat_windows",
    "parse_nft_ruleset_json",
    "parse_passwd",
    "parse_proc_diskstats",
    "parse_proc_meminfo",
    "parse_proc_net_dev",
    "parse_proc_pid_stat",
    "parse_proc_stat",
    "parse_proc_status_uid",
    "parse_resolv_conf",
    "parse_ss_connections",
    "parse_ss_listen",
    "parse_systemctl_unit_files_json",
    "parse_systemctl_unit_files_text",
    "parse_systemctl_units_json",
    "parse_systemctl_units_text",
    "parse_ufw_numbered",
    "parse_ufw_status",
    "parse_win_event_time",
    "# Task 8",
    "CRON_BLOCK_PREFIX",
    "CRON_DISABLED_PREFIX",
    "LINUX_GROUP_RE",
    "LINUX_USERNAME_RE",
    "MAX_DESCRIPTION_LENGTH",
    "MAX_PASSWORD_LENGTH",
    "MIN_PASSWORD_LENGTH",
    "SCHTASKS_WEEKDAYS",
    "TASK_ACTIONS",
    "TASK_COMMAND_MAX",
    "TASK_NAME_RE",
    "TASK_TYPES",
    "USER_ACTIONS",
    "WEEKDAY_TO_CRON",
    "WIN_ADMIN_GROUP_NAMES",
    "cron_line_for_task",
    "cron_schedule_for_task",
    "cron_weekdays_to_cron",
    "escape_cron_command",
    "next_cron_run",
    "normalize_win_trigger_summary",
    "normalize_windows_local_groups",
    "normalize_windows_local_users",
    "normalize_windows_tasks",
    "parse_cron_blocks",
    "parse_desktop_file",
    "parse_plain_cron_lines",
    "parse_rc_local",
    "parse_windows_process_names",
    "remove_cron_block",
    "schtasks_weekdays",
    "unescape_cron_command",
    "upsert_cron_block",
    "validate_description",
    "validate_firewall_rule_id",
    "validate_group_name",
    "validate_linux_group",
    "validate_linux_username",
    "validate_password",
    "validate_task_action",
    "validate_task_data",
    "validate_user_action",
    "validate_username",
]
