"""Task 5 测试：进程、服务、日志（解析器、双平台后端与 API）。

- 纯解析器测试：/proc/<pid>/stat、systemctl JSON/文本、Windows 服务/事件归一化。
- 后端单元测试：mock PowerShell / 子进程 / 假 /proc 目录与假时钟，不触碰真实系统。
- API 集成测试：真实 HTTP；mock 后端方法验证排序/过滤/校验/审计；
  Windows 实机只读断言进程、服务、日志源。
- 不停止/启动真实系统服务，不结束真实进程。
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from ayane_panel.auth import COOKIE_NAME
from ayane_panel.config import DEFAULTS, hash_password, save_config
from ayane_panel.httpd import PanelHTTPServer, build_app
from ayane_panel.platforms import linux as linux_mod
from ayane_panel.platforms import parsers
from ayane_panel.platforms import windows as windows_mod
from ayane_panel.platforms.base import (
    CAPABILITY_MODULES,
    InvalidArg,
    NeedsAdmin,
    NotFound,
    OpsError,
    Unsupported,
)
from ayane_panel.platforms.linux import LinuxBackend
from ayane_panel.platforms.windows import WindowsBackend
from ayane_panel.sampler import Sampler

USERNAME = "admin"
PASSWORD = "correct-horse-8"
# 模块级只哈希一次，避免每个用例重复 PBKDF2。
PASSWORD_HASH = hash_password(PASSWORD)

PROCESS_KEYS = {
    "pid",
    "ppid",
    "name",
    "user",
    "cpu_percent",
    "mem_percent",
    "mem_rss",
    "status",
    "cmdline",
}
SERVICE_KEYS = {"name", "display_name", "status", "start_type", "description"}
SERVICE_STATUSES = {"running", "stopped", "other"}


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


class FakeClock:
    """按顺序吐出的假单调时钟（记录每次调用）。"""

    def __init__(self, *values: float) -> None:
        self.values = list(values)

    def __call__(self) -> float:
        if not self.values:
            raise AssertionError("FakeClock exhausted")
        return self.values.pop(0)


def make_proc_stat(
    pid: int,
    comm: str,
    state: str = "S",
    ppid: int = 1,
    utime: int = 0,
    stime: int = 0,
    starttime: int = 100,
    rss_pages: int = 0,
) -> str:
    """构造一行 ``/proc/<pid>/stat``（字段布局与内核一致）。"""
    # comm 后的字段：state, ppid, pgrp..cmajflt(9 个 0), utime, stime,
    # cutime..itrealvalue(6 个 0), starttime, vsize, rss, 其余填充。
    fields = (
        [state, str(ppid)]
        + ["0"] * 9
        + [str(utime), str(stime)]
        + ["0"] * 6
        + [str(starttime), "4194304", str(rss_pages)]
        + ["0"] * 10
    )
    return f"{pid} ({comm}) " + " ".join(fields) + "\n"


def write_fake_proc(
    root: Path,
    pid: int,
    *,
    comm: str = "proc",
    state: str = "S",
    ppid: int = 1,
    utime: int = 0,
    stime: int = 0,
    starttime: int = 100,
    rss_pages: int = 0,
    uid: int = 1000,
    cmdline: bytes = b"",
    write_stat: bool = True,
    write_status: bool = True,
    stat_text: str | None = None,
) -> None:
    directory = root / str(pid)
    directory.mkdir(parents=True, exist_ok=True)
    if write_stat:
        text = stat_text if stat_text is not None else make_proc_stat(
            pid, comm, state=state, ppid=ppid, utime=utime, stime=stime,
            starttime=starttime, rss_pages=rss_pages,
        )
        (directory / "stat").write_text(text, encoding="utf-8")
    if write_status:
        (directory / "status").write_text(
            f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n", encoding="utf-8"
        )
    (directory / "cmdline").write_bytes(cmdline)


def fake_cim_process(
    pid: int,
    ppid: int,
    name: str,
    kernel_time: int,
    user_time: int,
    working_set: int,
    command_line: str | None = None,
) -> dict:
    return {
        "ProcessId": pid,
        "ParentProcessId": ppid,
        "Name": name,
        "CommandLine": command_line,
        "WorkingSetSize": working_set,
        "KernelModeTime": kernel_time,
        "UserModeTime": user_time,
    }


# ---------------------------------------------------------------------------
# 纯解析器
# ---------------------------------------------------------------------------


class ParserTests(unittest.TestCase):
    def test_parse_proc_pid_stat_basic(self):
        text = make_proc_stat(
            4321, "python3", state="R", ppid=77, utime=120, stime=30,
            starttime=5555, rss_pages=321,
        )
        parsed = parsers.parse_proc_pid_stat(text)
        self.assertEqual(parsed["pid"], 4321)
        self.assertEqual(parsed["comm"], "python3")
        self.assertEqual(parsed["state"], "R")
        self.assertEqual(parsed["ppid"], 77)
        self.assertEqual(parsed["utime"], 120)
        self.assertEqual(parsed["stime"], 30)
        self.assertEqual(parsed["starttime"], 5555)
        self.assertEqual(parsed["rss_pages"], 321)

    def test_parse_proc_pid_stat_comm_with_spaces_and_parens(self):
        text = make_proc_stat(88, "worker (pool) 1", state="S", ppid=2)
        parsed = parsers.parse_proc_pid_stat(text)
        self.assertEqual(parsed["pid"], 88)
        self.assertEqual(parsed["comm"], "worker (pool) 1")
        self.assertEqual(parsed["ppid"], 2)

    def test_parse_proc_pid_stat_invalid(self):
        self.assertIsNone(parsers.parse_proc_pid_stat(""))
        self.assertIsNone(parsers.parse_proc_pid_stat("not a stat line"))
        self.assertIsNone(parsers.parse_proc_pid_stat("12 (short) S 1 2 3"))

    def test_parse_proc_status_uid(self):
        text = "Name:\tpython3\nUmask:\t0022\nUid:\t1000\t1001\t1000\t1000\nGid:\t1000\n"
        self.assertEqual(parsers.parse_proc_status_uid(text), 1000)
        self.assertIsNone(parsers.parse_proc_status_uid("Name:\tx\n"))
        self.assertIsNone(parsers.parse_proc_status_uid("Uid:\tabc\n"))

    def test_parse_systemctl_units_json(self):
        text = json.dumps(
            [
                {
                    "unit": "ssh.service",
                    "load": "loaded",
                    "active": "active",
                    "sub": "running",
                    "description": "OpenBSD Secure Shell server",
                },
                {"unit": "cron.service", "load": "loaded", "active": "inactive", "sub": "dead"},
            ]
        )
        units = parsers.parse_systemctl_units_json(text)
        self.assertEqual(len(units), 2)
        self.assertEqual(units[0]["unit"], "ssh.service")
        self.assertEqual(units[0]["active"], "active")
        self.assertEqual(units[0]["description"], "OpenBSD Secure Shell server")

    def test_parse_systemctl_units_json_single_dict_and_garbage(self):
        single = parsers.parse_systemctl_units_json(
            json.dumps({"unit": "a.service", "active": "failed"})
        )
        self.assertEqual([u["unit"] for u in single], ["a.service"])
        self.assertEqual(parsers.parse_systemctl_units_json(""), [])
        self.assertEqual(parsers.parse_systemctl_units_json("not json"), [])
        self.assertEqual(parsers.parse_systemctl_units_json('{"x": 1}'), [])

    def test_parse_systemctl_unit_files_json(self):
        text = json.dumps(
            [
                {"unit_file": "ssh.service", "state": "enabled", "preset": "enabled"},
                {"unit_file": "cron.service", "state": "disabled"},
                {"unit": "legacy.service", "state": "static"},
            ]
        )
        files = parsers.parse_systemctl_unit_files_json(text)
        self.assertEqual(files[0], {"unit": "ssh.service", "state": "enabled"})
        self.assertEqual(files[1]["state"], "disabled")
        self.assertEqual(files[2]["unit"], "legacy.service")

    def test_parse_systemctl_units_text(self):
        text = (
            "  UNIT LOAD ACTIVE SUB DESCRIPTION\n"
            "  ssh.service loaded active running OpenBSD Secure Shell server\n"
            "\u25cf bad.service loaded failed failed Broken service\n"
            "  cron.service loaded inactive dead Regular daemon\n"
        )
        units = parsers.parse_systemctl_units_text(text)
        self.assertEqual([u["unit"] for u in units], ["ssh.service", "bad.service", "cron.service"])
        self.assertEqual(units[0]["active"], "active")
        self.assertEqual(units[0]["description"], "OpenBSD Secure Shell server")
        self.assertEqual(units[1]["active"], "failed")
        self.assertEqual(units[2]["active"], "inactive")

    def test_parse_systemctl_unit_files_text(self):
        text = (
            "UNIT FILE               STATE    PRESET\n"
            "ssh.service             enabled  enabled\n"
            "cron.service            disabled enabled\n"
            "x.service               static   -\n"
        )
        files = parsers.parse_systemctl_unit_files_text(text)
        self.assertEqual(
            files,
            [
                {"unit": "ssh.service", "state": "enabled"},
                {"unit": "cron.service", "state": "disabled"},
                {"unit": "x.service", "state": "static"},
            ],
        )

    def test_merge_systemctl_services(self):
        units = [
            {"unit": "ssh.service", "active": "active", "description": "SSH"},
            {"unit": "cron.service", "active": "inactive", "description": "Cron"},
            {"unit": "bad.service", "active": "failed", "description": "Broken"},
            {"unit": "weird.service", "active": "activating", "description": "Starting"},
        ]
        files = [
            {"unit": "ssh.service", "state": "enabled"},
            {"unit": "cron.service", "state": "disabled"},
            {"unit": "bad.service", "state": "masked"},
            {"unit": "static.service", "state": "static"},
        ]
        merged = parsers.merge_systemctl_services(units, files)
        by_name = {s["name"]: s for s in merged}
        self.assertEqual(
            set(by_name),
            {"bad.service", "cron.service", "ssh.service", "static.service", "weird.service"},
        )
        self.assertEqual(by_name["ssh.service"]["status"], "running")
        self.assertEqual(by_name["ssh.service"]["start_type"], "enabled")
        self.assertEqual(by_name["ssh.service"]["display_name"], "SSH")
        self.assertEqual(by_name["ssh.service"]["description"], "SSH")
        self.assertEqual(by_name["cron.service"]["status"], "stopped")
        self.assertEqual(by_name["cron.service"]["start_type"], "disabled")
        self.assertEqual(by_name["bad.service"]["status"], "stopped")
        self.assertEqual(by_name["bad.service"]["start_type"], "masked")
        self.assertEqual(by_name["weird.service"]["status"], "other")
        self.assertEqual(by_name["weird.service"]["start_type"], "")
        self.assertEqual(by_name["static.service"]["status"], "stopped")
        self.assertEqual(by_name["static.service"]["start_type"], "static")
        self.assertEqual([s["name"] for s in merged], sorted(by_name))
        for svc in merged:
            self.assertEqual(set(svc.keys()), SERVICE_KEYS)
            self.assertIn(svc["status"], SERVICE_STATUSES)

    def test_normalize_windows_services(self):
        data = [
            {
                "Name": "Spooler",
                "DisplayName": "Print Spooler",
                "Status": "Running",
                "StartType": "Automatic",
                "Description": "Prints things",
            },
            {"Name": "X", "DisplayName": "", "Status": "Stopped", "StartType": "Manual", "Description": ""},
            {"Name": "Y", "Status": "Paused", "StartType": "Boot"},
            # 枚举数值（未转字符串时的 .NET 枚举）也兼容
            {"Name": "Z", "DisplayName": "Zed", "Status": 4, "StartType": 4},
        ]
        result = parsers.normalize_windows_services(data)
        by_name = {s["name"]: s for s in result}
        self.assertEqual(
            by_name["Spooler"],
            {
                "name": "Spooler",
                "display_name": "Print Spooler",
                "status": "running",
                "start_type": "automatic",
                "description": "Prints things",
            },
        )
        self.assertEqual(by_name["X"]["display_name"], "X")
        self.assertEqual(by_name["X"]["status"], "stopped")
        self.assertEqual(by_name["X"]["start_type"], "manual")
        self.assertEqual(by_name["Y"]["status"], "other")
        self.assertEqual(by_name["Y"]["start_type"], "boot")
        self.assertEqual(by_name["Z"]["status"], "running")
        self.assertEqual(by_name["Z"]["start_type"], "disabled")
        self.assertEqual(by_name["Z"]["description"], "")
        for svc in result:
            self.assertEqual(set(svc.keys()), SERVICE_KEYS)

    def test_normalize_windows_services_single_and_empty(self):
        single = parsers.normalize_windows_services(
            {"Name": "One", "DisplayName": "One", "Status": "Stopped", "StartType": "Disabled"}
        )
        self.assertEqual([s["name"] for s in single], ["One"])
        self.assertEqual(parsers.normalize_windows_services(None), [])
        self.assertEqual(parsers.normalize_windows_services([]), [])

    def test_parse_win_event_time(self):
        expected = (
            datetime.fromtimestamp(1767225600.0, tz=timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds")
        )
        self.assertEqual(parsers.parse_win_event_time("/Date(1767225600000)/"), expected)
        self.assertEqual(
            parsers.parse_win_event_time("\\/Date(1767225600000)\\/"), expected
        )
        iso = "2027-01-01T00:00:00+08:00"
        self.assertEqual(parsers.parse_win_event_time(iso), iso)
        self.assertEqual(parsers.parse_win_event_time(None), "")
        self.assertEqual(parsers.parse_win_event_time(""), "")

    def test_format_windows_events_filter_order_and_shape(self):
        events = [
            {
                "TimeCreated": "/Date(1767225600000)/",
                "LevelDisplayName": "错误",
                "ProviderName": "App",
                "Message": "boom\nsecond line",
            },
            {
                "TimeCreated": "/Date(1767225500000)/",
                "LevelDisplayName": "信息",
                "ProviderName": "App",
                "Message": "ok",
            },
            {
                "TimeCreated": "/Date(1767225400000)/",
                "LevelDisplayName": "警告",
                "ProviderName": "Svc",
                "Message": "careful",
            },
        ]
        lines = parsers.format_windows_events(events, limit=10)
        # 输出按时间正序（旧 → 新）
        self.assertEqual(len(lines), 3)
        self.assertIn("[警告] Svc: careful", lines[0])
        self.assertIn("[信息] App: ok", lines[1])
        self.assertIn("[错误] App: boom", lines[2])
        self.assertNotIn("second line", lines[2])
        # 每行以本地时区 ISO 时间开头
        self.assertRegex(lines[0], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2} ")

        errors = parsers.format_windows_events(events, limit=10, level="error")
        self.assertEqual(len(errors), 1)
        self.assertIn("boom", errors[0])
        warnings = parsers.format_windows_events(events, limit=10, level="warning")
        self.assertEqual(len(warnings), 1)
        self.assertIn("careful", warnings[0])
        infos = parsers.format_windows_events(events, limit=10, level="info")
        self.assertEqual(len(infos), 1)
        self.assertIn("ok", infos[0])
        # 未知 level / 非字符串 → 视为全部
        self.assertEqual(len(parsers.format_windows_events(events, limit=10, level="debug")), 3)

        by_query = parsers.format_windows_events(events, limit=10, query="BOOM")
        self.assertEqual(len(by_query), 1)
        self.assertIn("boom", by_query[0])
        # limit 取最近的匹配项
        self.assertEqual(len(parsers.format_windows_events(events, limit=1)), 1)
        self.assertIn("boom", parsers.format_windows_events(events, limit=1)[0])
        self.assertIn(
            "ok", parsers.format_windows_events(events, limit=1, query="ok")[0]
        )
        # 单个对象 / 空值
        self.assertEqual(len(parsers.format_windows_events(events[0], limit=5)), 1)
        self.assertEqual(parsers.format_windows_events(None), [])
        self.assertEqual(parsers.format_windows_events(events, limit=0), [])

    def test_format_windows_events_english_levels(self):
        events = [
            {"TimeCreated": "", "LevelDisplayName": "Critical", "ProviderName": "P", "Message": "crit"},
            {"TimeCreated": "", "LevelDisplayName": "Warning", "ProviderName": "P", "Message": "warn"},
            {"TimeCreated": "", "LevelDisplayName": "Information", "ProviderName": "P", "Message": "info"},
            {"TimeCreated": "", "LevelDisplayName": "Verbose", "ProviderName": "P", "Message": "verbose"},
        ]
        self.assertEqual(len(parsers.format_windows_events(events, level="error")), 1)
        self.assertEqual(len(parsers.format_windows_events(events, level="warning")), 1)
        self.assertEqual(len(parsers.format_windows_events(events, level="info")), 1)

    def test_format_windows_events_numeric_level_and_locale_fallback(self):
        # 按新 → 旧输入；Level 数值与系统语言无关（德/法文案），缺少 Level 时
        # 回退 LevelDisplayName 英/中/日文案。
        events = [
            {"TimeCreated": "", "Level": 2, "LevelDisplayName": "Fehler", "ProviderName": "P", "Message": "de error"},
            {"TimeCreated": "", "Level": 3, "LevelDisplayName": "Warnung", "ProviderName": "P", "Message": "de warn"},
            {"TimeCreated": "", "Level": 1, "LevelDisplayName": "Critique", "ProviderName": "P", "Message": "fr critical"},
            {"TimeCreated": "", "Level": 4, "LevelDisplayName": "Error (mock)", "ProviderName": "P", "Message": "numeric wins info"},
            {"TimeCreated": "", "LevelDisplayName": "错误", "ProviderName": "P", "Message": "fallback error"},
            {"TimeCreated": "", "Level": "3", "LevelDisplayName": "Warning", "ProviderName": "P", "Message": "string level warn"},
            {"TimeCreated": "", "LevelDisplayName": "Erreur", "ProviderName": "P", "Message": "unknown locale no level"},
        ]
        self.assertEqual(len(parsers.format_windows_events(events, level="error")), 3)
        errors = parsers.format_windows_events(events, level="error")
        # 时间正序（旧 → 新）：仅回退项（index 4）比两条数值项更旧
        self.assertIn("fallback error", errors[0])
        self.assertIn("fr critical", errors[1])
        self.assertIn("de error", errors[2])
        self.assertFalse(any("unknown locale" in line for line in errors))

        warnings = parsers.format_windows_events(events, level="warning")
        self.assertEqual(len(warnings), 2)
        self.assertIn("string level warn", warnings[0])
        self.assertIn("de warn", warnings[1])

        infos = parsers.format_windows_events(events, level="info")
        self.assertEqual(len(infos), 1)
        self.assertIn("numeric wins info", infos[0])

        # 未过滤时全部返回（含无 Level 的未知语言事件）
        all_lines = parsers.format_windows_events(events)
        self.assertEqual(len(all_lines), 7)
        self.assertTrue(any("unknown locale" in line for line in all_lines))
        # limit 在过滤后截取最新匹配项
        latest_error = parsers.format_windows_events(events, limit=1, level="error")
        self.assertEqual(len(latest_error), 1)
        self.assertIn("de error", latest_error[0])


# ---------------------------------------------------------------------------
# Windows PowerShell 辅助
# ---------------------------------------------------------------------------


class WindowsHelperTests(unittest.TestCase):
    def test_ps_quote_escapes_single_quotes(self):
        self.assertEqual(windows_mod._ps_quote("a'b"), "'a''b'")
        self.assertEqual(windows_mod._ps_quote("plain"), "'plain'")
        self.assertEqual(windows_mod._ps_quote("a''b"), "'a''''b'")
        self.assertEqual(windows_mod._ps_quote('say "hi"'), "'say \"hi\"'")
        self.assertEqual(windows_mod._ps_quote(""), "''")

    def test_ps_json_builds_command_and_parses(self):
        completed = subprocess.CompletedProcess(
            ["powershell"], 0, stdout=b'[{"a":1}]', stderr=b""
        )
        with mock.patch.object(windows_mod.subprocess, "run", return_value=completed) as run:
            data = windows_mod._ps_json("Get-Date")
        self.assertEqual(data, [{"a": 1}])
        args = run.call_args.args[0]
        self.assertEqual(args[0], "powershell")
        for flag in ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command"):
            self.assertIn(flag, args)
        self.assertFalse(run.call_args.kwargs.get("shell", False))
        command = args[-1]
        self.assertIn("$ProgressPreference='SilentlyContinue'", command)
        self.assertIn("[Console]::OutputEncoding=[Text.Encoding]::UTF8", command)
        self.assertTrue(command.endswith("Get-Date"))

    def test_ps_json_empty_output_returns_none(self):
        completed = subprocess.CompletedProcess(["powershell"], 0, stdout=b"  \r\n", stderr=b"")
        with mock.patch.object(windows_mod.subprocess, "run", return_value=completed):
            self.assertIsNone(windows_mod._ps_json("Start-Service -Name 'x'"))

    def test_ps_json_nonzero_exit_raises_ops_error(self):
        completed = subprocess.CompletedProcess(["powershell"], 1, stdout=b"", stderr=b"boom happened")
        with mock.patch.object(windows_mod.subprocess, "run", return_value=completed):
            with self.assertRaises(OpsError) as ctx:
                windows_mod._ps_json("fail")
        self.assertIn("boom happened", str(ctx.exception))

    def test_ps_json_error_marker_is_normalized(self):
        completed = subprocess.CompletedProcess(
            ["powershell"],
            1,
            stdout=b"",
            stderr=(
                b"ERR|Microsoft.PowerShell.Commands.ServiceCommandException|"
                b"NoServiceFoundForGivenName|Cannot find any service with service name 'x'.\r\n"
            ),
        )
        with mock.patch.object(windows_mod.subprocess, "run", return_value=completed):
            with self.assertRaises(OpsError) as ctx:
                windows_mod._ps_json("Start-Service -Name 'x'")
        message = str(ctx.exception)
        self.assertEqual(
            message,
            "Cannot find any service with service name 'x'. "
            "(ServiceCommandException/NoServiceFoundForGivenName)",
        )
        self.assertNotIn("ERR|", message)
        # 归一后的消息仍能被未找到/权限识别逻辑识别
        self.assertTrue(
            any(token in message.lower() for token in windows_mod._SERVICE_NOT_FOUND_TOKENS)
        )

    def test_ps_json_invalid_json_raises_ops_error(self):
        completed = subprocess.CompletedProcess(["powershell"], 0, stdout=b"not-json{", stderr=b"")
        with mock.patch.object(windows_mod.subprocess, "run", return_value=completed):
            with self.assertRaises(OpsError):
                windows_mod._ps_json("bad")

    def test_ps_json_timeout_raises_ops_error(self):
        with mock.patch.object(
            windows_mod.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("powershell", 3),
        ):
            with self.assertRaises(OpsError) as ctx:
                windows_mod._ps_json("slow", timeout=3)
        self.assertIn("timed out", str(ctx.exception).lower())


# ---------------------------------------------------------------------------
# Windows 进程 / 服务 / 日志
# ---------------------------------------------------------------------------


class WindowsProcessTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()
        self.backend.cpu_count = lambda: 4

    def test_list_processes_cached_cpu_delta_and_memory(self):
        raw1 = [
            fake_cim_process(100, 1, "python.exe", 10_000_000, 5_000_000, 2500, "/usr/bin/python app.py"),
            fake_cim_process(200, 100, "svc.exe", 0, 0, 500, None),
        ]
        raw2 = [
            fake_cim_process(100, 1, "python.exe", 60_000_000, 20_000_000, 2500, "/usr/bin/python app.py"),
            fake_cim_process(300, 1, "new.exe", 0, 0, 1000, "new.exe --flag"),
        ]
        self.backend._clock = FakeClock(1000.0, 1000.5, 1001.0, 1001.2, 1002.0, 1002.5)
        self.backend._mem_total_cache = 20000
        with mock.patch.object(windows_mod, "_ps_json", side_effect=[raw1, raw2]) as ps:
            first = self.backend.list_processes()
            self.assertEqual(ps.call_count, 1)
            self.assertEqual(len(first), 2)
            by_pid = {p["pid"]: p for p in first}
            self.assertEqual(set(by_pid), {100, 200})
            python = by_pid[100]
            self.assertEqual(set(python.keys()), PROCESS_KEYS)
            self.assertEqual(python["ppid"], 1)
            self.assertEqual(python["name"], "python.exe")
            self.assertEqual(python["user"], "")
            self.assertEqual(python["status"], "running")
            self.assertEqual(python["cmdline"], "/usr/bin/python app.py")
            # 首次采样 CPU 为 0
            self.assertEqual(python["cpu_percent"], 0.0)
            self.assertEqual(by_pid[200]["cpu_percent"], 0.0)
            self.assertEqual(python["mem_rss"], 2500)
            self.assertEqual(python["mem_percent"], 12.5)
            self.assertEqual(by_pid[200]["mem_percent"], 2.5)
            self.assertEqual(by_pid[200]["cmdline"], "")

            # 1.5s 内再次调用：命中缓存，不再启动 PowerShell
            cached = self.backend.list_processes()
            self.assertEqual(ps.call_count, 1)
            self.assertEqual([p["pid"] for p in cached], [100, 200])
            # 修改返回值不影响缓存
            cached[0]["name"] = "mutated"
            cached[0]["pid"] = -1
            cached2 = self.backend.list_processes()
            self.assertEqual(ps.call_count, 1)
            self.assertEqual(cached2[0]["name"], "python.exe")
            self.assertEqual(cached2[0]["pid"], 100)

            # 超过 TTL 后重新采集并计算 CPU 差值
            second = self.backend.list_processes()
            self.assertEqual(ps.call_count, 2)
            by_pid2 = {p["pid"]: p for p in second}
            self.assertEqual(set(by_pid2), {100, 300})
            # Δ(100ns) = 65_000_000 → 6.5s CPU / 2.0s wall / 4 核 * 100 = 81.25%
            self.assertEqual(by_pid2[100]["cpu_percent"], 81.25)
            self.assertEqual(by_pid2[300]["cpu_percent"], 0.0)
            self.assertEqual(by_pid2[300]["cmdline"], "new.exe --flag")
            self.assertEqual(by_pid2[300]["mem_percent"], 5.0)
            self.assertEqual(by_pid2[100]["mem_percent"], 12.5)

    def test_list_processes_excludes_idle_pid_zero(self):
        raw1 = [
            fake_cim_process(0, 0, "System Idle Process", 1_000_000_000, 0, 8192, None),
            fake_cim_process(100, 1, "python.exe", 10_000_000, 0, 2500, "python"),
        ]
        raw2 = [
            fake_cim_process(0, 0, "System Idle Process", 9_000_000_000, 0, 8192, None),
            fake_cim_process(100, 1, "python.exe", 60_000_000, 0, 2500, "python"),
        ]
        self.backend._clock = FakeClock(1000.0, 1000.5, 1002.0, 1002.5)
        self.backend._mem_total_cache = 20000
        with mock.patch.object(windows_mod, "_ps_json", side_effect=[raw1, raw2]):
            first = self.backend.list_processes()
            second = self.backend.list_processes()
        self.assertEqual([p["pid"] for p in first], [100])
        self.assertEqual([p["pid"] for p in second], [100])
        # 空闲进程不参与 CPU 统计，top_processes 也不会出现 PID 0
        self.assertGreater(second[0]["cpu_percent"], 0.0)
        top = Sampler._compute_top_processes(second)
        self.assertNotIn(0, [p["pid"] for p in top])

    def test_list_processes_handles_single_object_and_empty(self):
        self.backend._clock = FakeClock(1000.0, 1000.5, 1002.0, 1002.5)
        self.backend._mem_total_cache = 1000
        single = fake_cim_process(42, 1, "one.exe", 5, 5, 100, "one.exe")
        with mock.patch.object(windows_mod, "_ps_json", side_effect=[single, None]):
            first = self.backend.list_processes()
            self.assertEqual([p["pid"] for p in first], [42])
            self.assertEqual(first[0]["mem_percent"], 10.0)
            # 超过 TTL 后再取，返回空（_ps_json 为 None）
            self.assertEqual(self.backend.list_processes(), [])

    def test_list_processes_clamps_cpu_percent(self):
        raw1 = [fake_cim_process(7, 1, "hot.exe", 0, 0, 0)]
        raw2 = [fake_cim_process(7, 1, "hot.exe", 5_000_000_000, 5_000_000_000, 0)]
        self.backend._clock = FakeClock(10.0, 10.1, 12.0, 12.1)
        self.backend._mem_total_cache = 1000
        with mock.patch.object(windows_mod, "_ps_json", side_effect=[raw1, raw2]):
            self.backend.list_processes()
            second = self.backend.list_processes()
        self.assertLessEqual(second[0]["cpu_percent"], 100.0)
        self.assertGreaterEqual(second[0]["cpu_percent"], 0.0)

    def test_kill_rejects_invalid_pid(self):
        with mock.patch.object(windows_mod.subprocess, "run") as run:
            for pid in (0, -1, -99, os.getpid(), 1, 4, True, "123", 1.5, None):
                with self.assertRaises(InvalidArg, msg=repr(pid)):
                    self.backend.kill_process(pid)
            run.assert_not_called()

    def test_kill_runs_taskkill(self):
        ok = subprocess.CompletedProcess(["taskkill"], 0, stdout=b"SUCCESS", stderr=b"")
        with mock.patch.object(windows_mod.subprocess, "run", return_value=ok) as run:
            self.backend.kill_process(4321)
            self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "4321"])
            self.assertFalse(run.call_args.kwargs.get("shell", False))
            self.backend.kill_process(4321, force=True)
            self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "4321", "/F"])

    def test_kill_error_mapping(self):
        not_found = subprocess.CompletedProcess(
            ["taskkill"], 128, stdout=b'ERROR: The process "4321" not found.', stderr=b""
        )
        with mock.patch.object(windows_mod.subprocess, "run", return_value=not_found):
            with self.assertRaises(NotFound):
                self.backend.kill_process(4321)

        denied = subprocess.CompletedProcess(
            ["taskkill"],
            1,
            stdout=b"",
            stderr=b"ERROR: The process with PID 4321 could not be terminated. Reason: Access is denied.",
        )
        with mock.patch.object(windows_mod.subprocess, "run", return_value=denied):
            with self.assertRaises(NeedsAdmin):
                self.backend.kill_process(4321)

        other = subprocess.CompletedProcess(["taskkill"], 1, stdout=b"", stderr=b"weird failure")
        with mock.patch.object(windows_mod.subprocess, "run", return_value=other):
            with self.assertRaises(OpsError):
                self.backend.kill_process(4321)

        with mock.patch.object(
            windows_mod.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("taskkill", 10),
        ):
            with self.assertRaises(OpsError):
                self.backend.kill_process(4321)


class WindowsServiceTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()

    def test_list_services_normalizes(self):
        raw = [
            {"Name": "Spooler", "DisplayName": "Print Spooler", "Status": "Running", "StartType": "Automatic", "Description": "Prints"},
            {"Name": "X", "DisplayName": "", "Status": "Stopped", "StartType": "Manual", "Description": ""},
            {"Name": "Y", "Status": "Paused", "StartType": "Boot"},
        ]
        with mock.patch.object(windows_mod, "_ps_json", return_value=raw) as ps:
            services = self.backend.list_services()
        self.assertTrue(ps.called)
        self.assertEqual([s["name"] for s in services], ["Spooler", "X", "Y"])
        self.assertEqual(services[0]["status"], "running")
        self.assertEqual(services[0]["display_name"], "Print Spooler")
        self.assertEqual(services[0]["description"], "Prints")
        self.assertEqual(services[1]["status"], "stopped")
        self.assertEqual(services[1]["display_name"], "X")
        self.assertEqual(services[2]["status"], "other")
        self.assertEqual(services[2]["description"], "")
        for svc in services:
            self.assertEqual(set(svc.keys()), SERVICE_KEYS)
            self.assertIn(svc["status"], SERVICE_STATUSES)

    def test_list_services_single_object_and_empty(self):
        single = {"Name": "One", "DisplayName": "One", "Status": "Running", "StartType": "Automatic", "Description": ""}
        with mock.patch.object(windows_mod, "_ps_json", return_value=single):
            self.assertEqual([s["name"] for s in self.backend.list_services()], ["One"])
        with mock.patch.object(windows_mod, "_ps_json", return_value=None):
            self.assertEqual(self.backend.list_services(), [])

    def test_service_action_whitelist(self):
        self.backend.is_admin = lambda: True
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            for action in ("", "reload", "START", "status", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(action)):
                    self.backend.service_action("Spooler", action)
            for name in ("", "   ", None, "-Spooler", "a\nb", "a\rb"):
                with self.assertRaises(InvalidArg, msg=repr(name)):
                    self.backend.service_action(name, "start")
            ps.assert_not_called()

    def test_service_action_scripts(self):
        self.backend.is_admin = lambda: True
        expectations = {
            "start": "Start-Service -Name 'Spooler'",
            "stop": "Stop-Service -Name 'Spooler'",
            "restart": "Restart-Service -Name 'Spooler'",
            "enable": "Set-Service -Name 'Spooler' -StartupType Automatic",
            "disable": "Set-Service -Name 'Spooler' -StartupType Manual",
        }
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            for action, expected in expectations.items():
                self.backend.service_action("Spooler", action)
                script = ps.call_args.args[0]
                self.assertIn(expected, script, action)
                self.assertIn("$ErrorActionPreference='Stop'", script)
            # 单引号转义
            self.backend.service_action("a'b c", "restart")
            self.assertIn("Restart-Service -Name 'a''b c'", ps.call_args.args[0])
            self.assertEqual(ps.call_count, 6)

    def test_non_admin_raises_needs_admin(self):
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            with self.assertRaises(NeedsAdmin):
                self.backend.service_action("Spooler", "start")
            ps.assert_not_called()

    def test_service_action_error_mapping(self):
        self.backend.is_admin = lambda: True
        not_found = OpsError("ERR|ServiceCommandException|StartServiceCommand|Cannot find any service with service name 'x'.")
        with mock.patch.object(windows_mod, "_ps_json", side_effect=not_found):
            with self.assertRaises(NotFound):
                self.backend.service_action("x", "start")
        denied = OpsError("ERR|UnauthorizedAccessException|x|Access is denied")
        with mock.patch.object(windows_mod, "_ps_json", side_effect=denied):
            with self.assertRaises(NeedsAdmin):
                self.backend.service_action("x", "stop")
        with mock.patch.object(windows_mod, "_ps_json", side_effect=OpsError("other failure")):
            with self.assertRaises(OpsError):
                self.backend.service_action("x", "restart")


class WindowsLogTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()

    def test_log_sources(self):
        sources = self.backend.log_sources()
        self.assertEqual(
            [s["id"] for s in sources], ["win:System", "win:Application", "win:Security"]
        )
        for source in sources:
            self.assertEqual(set(source.keys()), {"id", "name"})
            self.assertTrue(source["name"])

    def test_read_log_unknown_source(self):
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            with self.assertRaises(NotFound):
                self.backend.read_log("win:Bogus", limit=5)
            with self.assertRaises(NotFound):
                self.backend.read_log("journal:all", limit=5)
            ps.assert_not_called()

    def test_read_log_events_filter_and_format(self):
        events = [
            {
                "TimeCreated": "/Date(1767225600000)/",
                "LevelDisplayName": "错误",
                "ProviderName": "App",
                "Message": "boom happened\nstack line",
            },
            {
                "TimeCreated": "/Date(1767225500000)/",
                "LevelDisplayName": "信息",
                "ProviderName": "App",
                "Message": "all good",
            },
        ]
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            lines = self.backend.read_log("win:System", limit=5)
        self.assertEqual(len(lines), 2)
        self.assertIn("[信息] App: all good", lines[0])
        self.assertIn("[错误] App: boom happened", lines[1])
        self.assertNotIn("stack line", lines[1])
        script = ps.call_args.args[0]
        self.assertIn("-LogName 'System'", script)
        self.assertIn("-MaxEvents 5", script)

        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            only_errors = self.backend.read_log("win:System", limit=5, level="error")
        self.assertEqual(len(only_errors), 1)
        self.assertIn("boom happened", only_errors[0])
        # level-only：服务端数值级别过滤，-MaxEvents 直接取 limit
        level_script = ps.call_args.args[0]
        self.assertIn("-FilterHashtable @{LogName='System'; Level=1,2}", level_script)
        self.assertIn("-MaxEvents 5", level_script)
        self.assertIn(
            "Select-Object TimeCreated,Level,LevelDisplayName,ProviderName,Message",
            level_script,
        )

        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            only_query = self.backend.read_log("win:Application", limit=20, query="GOOD")
        self.assertEqual(len(only_query), 1)
        self.assertIn("all good", only_query[0])
        self.assertIn("-LogName 'Application'", ps.call_args.args[0])
        self.assertIn("-MaxEvents 200", ps.call_args.args[0])

        # 仅 level（无 query）时 honor limit（大 limit 直接传 -MaxEvents）
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            self.backend.read_log("win:System", limit=2000, level="warning")
        self.assertIn("-FilterHashtable @{LogName='System'; Level=3}", ps.call_args.args[0])
        self.assertIn("-MaxEvents 2000", ps.call_args.args[0])
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            self.backend.read_log("win:System", limit=50, level="info")
        self.assertIn("-FilterHashtable @{LogName='System'; Level=4}", ps.call_args.args[0])
        self.assertIn("-MaxEvents 50", ps.call_args.args[0])

        # query + limit=2000：自由文本搜索窗口仍被限制在 500 条
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            self.backend.read_log("win:System", limit=2000, query="boom")
        self.assertIn("-LogName 'System'", ps.call_args.args[0])
        self.assertIn("-MaxEvents 500", ps.call_args.args[0])
        # query + level：服务端按级别过滤，窗口同样受限
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            self.backend.read_log("win:System", limit=200, level="error", query="boom")
        ql_script = ps.call_args.args[0]
        self.assertIn("-FilterHashtable @{LogName='System'; Level=1,2}", ql_script)
        self.assertIn("-MaxEvents 400", ql_script)

    def test_read_log_level_numeric_mapping_and_locale(self):
        events = [
            {"TimeCreated": "/Date(1767225600000)/", "Level": 2, "LevelDisplayName": "Fehler", "ProviderName": "P", "Message": "de error"},
            {"TimeCreated": "/Date(1767225590000)/", "Level": 3, "LevelDisplayName": "Warnung", "ProviderName": "P", "Message": "de warn"},
            {"TimeCreated": "/Date(1767225580000)/", "Level": 1, "LevelDisplayName": "Critique", "ProviderName": "P", "Message": "fr critical"},
            {"TimeCreated": "/Date(1767225570000)/", "Level": 4, "LevelDisplayName": "Error (mock)", "ProviderName": "P", "Message": "numeric info"},
            {"TimeCreated": "/Date(1767225560000)/", "LevelDisplayName": "错误", "ProviderName": "P", "Message": "fallback error"},
        ]
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            errors = self.backend.read_log("win:System", limit=200, level="error")
        self.assertEqual(len(errors), 3)
        self.assertIn("fallback error", errors[0])
        self.assertIn("fr critical", errors[1])
        self.assertIn("de error", errors[2])
        self.assertIn("-MaxEvents 200", ps.call_args.args[0])
        self.assertIn("-FilterHashtable @{LogName='System'; Level=1,2}", ps.call_args.args[0])

        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            warnings = self.backend.read_log("win:System", limit=200, level="warning")
        self.assertEqual(len(warnings), 1)
        self.assertIn("de warn", warnings[0])
        self.assertIn("-FilterHashtable @{LogName='System'; Level=3}", ps.call_args.args[0])

        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            infos = self.backend.read_log("win:System", limit=200, level="info")
        self.assertEqual(len(infos), 1)
        self.assertIn("numeric info", infos[0])
        self.assertIn("-FilterHashtable @{LogName='System'; Level=4}", ps.call_args.args[0])

    def test_read_log_handles_empty_single_and_limits(self):
        with mock.patch.object(windows_mod, "_ps_json", return_value=None):
            self.assertEqual(self.backend.read_log("win:System", limit=5), [])
        single = {
            "TimeCreated": "/Date(1767225600000)/",
            "LevelDisplayName": "Warning",
            "ProviderName": "P",
            "Message": "w",
        }
        with mock.patch.object(windows_mod, "_ps_json", return_value=single):
            self.assertEqual(len(self.backend.read_log("win:System", limit=5)), 1)
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            self.assertEqual(self.backend.read_log("win:System", limit=0), [])
            self.assertEqual(self.backend.read_log("win:System", limit=-3), [])
            ps.assert_not_called()

    def test_read_log_access_denied_raises_needs_admin(self):
        denied = OpsError(
            "ERR|System.UnauthorizedAccessException|GetWinEventCommand|Attempted to perform an unauthorized operation."
        )
        with mock.patch.object(windows_mod, "_ps_json", side_effect=denied):
            with self.assertRaises(NeedsAdmin):
                self.backend.read_log("win:Security", limit=5)
        with mock.patch.object(windows_mod, "_ps_json", side_effect=OpsError("some other error")):
            with self.assertRaises(OpsError):
                self.backend.read_log("win:Security", limit=5)

    def test_unknown_level_treated_as_all(self):
        events = [
            {"TimeCreated": "", "LevelDisplayName": "信息", "ProviderName": "P", "Message": "m"},
        ]
        with mock.patch.object(windows_mod, "_ps_json", return_value=events) as ps:
            lines = self.backend.read_log("win:System", limit=5, level="debug")
        self.assertEqual(len(lines), 1)
        self.assertIn("-MaxEvents 5", ps.call_args.args[0])


# ---------------------------------------------------------------------------
# Linux 后端（mock 文件系统与子进程）
# ---------------------------------------------------------------------------


class LinuxProcessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-proc-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "meminfo").write_text(
            "MemTotal:       1000 kB\nMemFree: 500 kB\n", encoding="utf-8"
        )
        for patcher in (
            mock.patch.object(linux_mod, "PROC_ROOT", str(self.root)),
            mock.patch.object(
                linux_mod,
                "resolve_user",
                side_effect=lambda uid: {0: "root", 1000: "alice"}.get(uid, str(uid)),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend = LinuxBackend()

    def _page(self) -> int:
        return linux_mod._page_size()

    def test_list_processes_fields_and_cpu_delta(self):
        write_fake_proc(
            self.root, 100, comm="python3", state="S", ppid=1, utime=10, stime=5,
            starttime=100, rss_pages=100, uid=1000,
            cmdline=b"/usr/bin/python3\x00app.py\x00",
        )
        write_fake_proc(
            self.root, 101, comm="kworker (x)", state="R", ppid=2, utime=0, stime=0,
            starttime=200, rss_pages=50, uid=0, cmdline=b"",
        )
        # 已退出（缺 stat）与坏 stat 文件应被跳过
        (self.root / "102").mkdir()
        write_fake_proc(self.root, 103, stat_text="garbage\n")
        (self.root / "notapid").mkdir()

        self.backend._clock = FakeClock(1000.0, 1002.0)
        procs = self.backend.list_processes()
        self.assertEqual([p["pid"] for p in procs], [100, 101])
        by_pid = {p["pid"]: p for p in procs}
        python = by_pid[100]
        self.assertEqual(set(python.keys()), PROCESS_KEYS)
        self.assertEqual(python["ppid"], 1)
        self.assertEqual(python["name"], "python3")
        self.assertEqual(python["user"], "alice")
        self.assertEqual(python["status"], "sleeping")
        self.assertEqual(python["cmdline"], "/usr/bin/python3 app.py")
        self.assertEqual(python["cpu_percent"], 0.0)
        expected_rss = 100 * self._page()
        self.assertEqual(python["mem_rss"], expected_rss)
        self.assertEqual(
            python["mem_percent"], round(expected_rss / (1000 * 1024) * 100.0, 2)
        )
        worker = by_pid[101]
        self.assertEqual(worker["name"], "kworker (x)")
        self.assertEqual(worker["user"], "root")
        self.assertEqual(worker["status"], "running")
        self.assertEqual(worker["cmdline"], "")
        self.assertEqual(worker["cpu_percent"], 0.0)

        # 更新 100 的 utime/stime：15 → 70 ticks，Δ=55 ticks / 100 Hz / 2s * 100
        write_fake_proc(
            self.root, 100, comm="python3", state="S", ppid=1, utime=60, stime=10,
            starttime=100, rss_pages=100, uid=1000,
            cmdline=b"/usr/bin/python3\x00app.py\x00",
        )
        second = self.backend.list_processes()
        by_pid2 = {p["pid"]: p for p in second}
        expected_cpu = round(55 / linux_mod._clock_ticks() / 2.0 * 100.0, 2)
        self.assertEqual(by_pid2[100]["cpu_percent"], expected_cpu)
        self.assertEqual(by_pid2[101]["cpu_percent"], 0.0)

    def test_list_processes_pid_reuse_resets_cpu(self):
        write_fake_proc(
            self.root, 200, comm="old", utime=10, stime=0, starttime=111, rss_pages=1
        )
        self.backend._clock = FakeClock(1000.0, 1001.0)
        self.backend.list_processes()
        # 同一 pid 但 starttime 变了 = 新进程，不应用差值
        write_fake_proc(
            self.root, 200, comm="new", utime=5000, stime=0, starttime=222, rss_pages=1
        )
        second = self.backend.list_processes()
        self.assertEqual(second[0]["name"], "new")
        self.assertEqual(second[0]["cpu_percent"], 0.0)

    def test_process_status_mapping(self):
        expected = {
            "R": "running",
            "S": "sleeping",
            "D": "sleeping",
            "T": "stopped",
            "t": "stopped",
            "Z": "zombie",
            "I": "other",
            "X": "other",
        }
        for index, state in enumerate(expected):
            write_fake_proc(self.root, 300 + index, comm=f"p{index}", state=state)
        self.backend._clock = FakeClock(1000.0)
        procs = {p["pid"]: p for p in self.backend.list_processes()}
        for index, state in enumerate(expected):
            self.assertEqual(
                procs[300 + index]["status"], expected[state], state
            )

    def test_kill_rejects_invalid_pid(self):
        with mock.patch.object(linux_mod.os, "kill") as kill:
            for pid in (0, -1, -99, os.getpid(), 1, True, "123", 1.5, None):
                with self.assertRaises(InvalidArg, msg=repr(pid)):
                    self.backend.kill_process(pid)
            kill.assert_not_called()

    def test_kill_signals(self):
        with mock.patch.object(linux_mod.os, "kill") as kill:
            self.backend.kill_process(4321)
            kill.assert_called_once_with(4321, signal.SIGTERM)
            kill.reset_mock()
            self.backend.kill_process(4321, force=True)
            kill.assert_called_once_with(
                4321, getattr(signal, "SIGKILL", signal.SIGTERM)
            )

    def test_kill_error_mapping(self):
        with mock.patch.object(linux_mod.os, "kill", side_effect=ProcessLookupError()):
            with self.assertRaises(NotFound):
                self.backend.kill_process(4321)
        with mock.patch.object(linux_mod.os, "kill", side_effect=PermissionError()):
            with self.assertRaises(NeedsAdmin):
                self.backend.kill_process(4321)
        with mock.patch.object(linux_mod.os, "kill", side_effect=OSError("weird")):
            with self.assertRaises(OpsError):
                self.backend.kill_process(4321)


class LinuxServiceTests(unittest.TestCase):
    def setUp(self):
        self.backend = LinuxBackend()
        for target, value in (
            ("systemctl_binary", "/usr/bin/systemctl"),
            ("systemd_running", True),
        ):
            patcher = mock.patch.object(linux_mod, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _units_json() -> str:
        return json.dumps(
            [
                {"unit": "ssh.service", "load": "loaded", "active": "active", "sub": "running", "description": "OpenSSH server"},
                {"unit": "cron.service", "load": "loaded", "active": "inactive", "sub": "dead", "description": "Cron daemon"},
                {"unit": "bad.service", "load": "loaded", "active": "failed", "sub": "failed", "description": "Broken"},
                {"unit": "weird.service", "load": "loaded", "active": "activating", "sub": "start", "description": "Starting"},
            ]
        )

    @staticmethod
    def _unit_files_json() -> str:
        return json.dumps(
            [
                {"unit_file": "ssh.service", "state": "enabled"},
                {"unit_file": "cron.service", "state": "disabled"},
                {"unit_file": "bad.service", "state": "masked"},
                {"unit_file": "static.service", "state": "static"},
            ]
        )

    def test_list_services_json_merge(self):
        with mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, self._units_json(), ""), (0, self._unit_files_json(), "")],
        ) as run:
            services = self.backend.list_services()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["/usr/bin/systemctl", "list-units", "--all", "--type=service", "--output=json", "--no-pager"],
        )
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["/usr/bin/systemctl", "list-unit-files", "--type=service", "--output=json", "--no-pager"],
        )
        by_name = {s["name"]: s for s in services}
        self.assertEqual(by_name["ssh.service"]["status"], "running")
        self.assertEqual(by_name["ssh.service"]["start_type"], "enabled")
        self.assertEqual(by_name["cron.service"]["status"], "stopped")
        self.assertEqual(by_name["cron.service"]["start_type"], "disabled")
        self.assertEqual(by_name["bad.service"]["status"], "stopped")
        self.assertEqual(by_name["bad.service"]["start_type"], "masked")
        self.assertEqual(by_name["weird.service"]["status"], "other")
        self.assertEqual(by_name["static.service"]["status"], "stopped")
        self.assertEqual(by_name["static.service"]["start_type"], "static")
        for svc in services:
            self.assertEqual(set(svc.keys()), SERVICE_KEYS)
            self.assertIn(svc["status"], SERVICE_STATUSES)

    def test_list_services_text_fallback(self):
        units_text = (
            "  ssh.service loaded active running OpenBSD Secure Shell server\n"
            "\u25cf bad.service loaded failed failed Broken service\n"
        )
        files_text = (
            "UNIT FILE    STATE    PRESET\n"
            "ssh.service  enabled  enabled\n"
            "bad.service  masked   enabled\n"
        )
        side_effect = [
            (1, "", "unknown option --output"),
            (0, units_text, ""),
            (1, "", "unknown option --output"),
            (0, files_text, ""),
        ]
        with mock.patch.object(linux_mod, "_run_command", side_effect=side_effect) as run:
            services = self.backend.list_services()
        self.assertEqual(run.call_count, 4)
        self.assertIn("--no-legend", run.call_args_list[1].args[0])
        self.assertIn("--no-legend", run.call_args_list[3].args[0])
        by_name = {s["name"]: s for s in services}
        self.assertEqual(set(by_name), {"ssh.service", "bad.service"})
        self.assertEqual(by_name["ssh.service"]["status"], "running")
        self.assertEqual(by_name["ssh.service"]["start_type"], "enabled")
        self.assertEqual(by_name["bad.service"]["status"], "stopped")
        self.assertEqual(by_name["bad.service"]["start_type"], "masked")

    def test_list_services_unsupported(self):
        with mock.patch.object(linux_mod, "systemctl_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.list_services()
        with mock.patch.object(linux_mod, "systemd_running", return_value=False):
            with self.assertRaises(Unsupported):
                self.backend.list_services()

    def test_service_action_whitelist(self):
        self.backend.is_admin = lambda: True
        with mock.patch.object(linux_mod, "_run_command") as run:
            for action in ("", "reload", "START", "status", None, 3):
                with self.assertRaises(InvalidArg, msg=repr(action)):
                    self.backend.service_action("nginx", action)
            for name in ("", "   ", None, "-nginx", "a\nb", "a\rb"):
                with self.assertRaises(InvalidArg, msg=repr(name)):
                    self.backend.service_action(name, "start")
            run.assert_not_called()

    def test_service_action_runs_systemctl(self):
        self.backend.is_admin = lambda: True
        with mock.patch.object(linux_mod, "_run_command", return_value=(0, "", "")) as run:
            for action in ("start", "stop", "restart", "enable", "disable"):
                self.backend.service_action("nginx.service", action)
                self.assertEqual(
                    run.call_args.args[0],
                    ["/usr/bin/systemctl", action, "nginx.service"],
                )
            self.assertEqual(run.call_count, 5)
            self.assertEqual(run.call_args.kwargs.get("timeout", 15.0) >= 15.0, True)

    def test_non_admin_raises_needs_admin(self):
        self.backend.is_admin = lambda: False
        with mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.service_action("nginx", "restart")
            run.assert_not_called()

    def test_service_action_error_mapping(self):
        self.backend.is_admin = lambda: True
        cases = [
            ((1, "", "Failed to restart nginx.service: Unit nginx.service could not be found."), NotFound),
            ((1, "", "Failed to start nginx.service: Interactive authentication required."), NeedsAdmin),
            ((1, "", "Job for nginx.service failed."), OpsError),
        ]
        for result, exc_type in cases:
            with mock.patch.object(linux_mod, "_run_command", return_value=result):
                with self.assertRaises(exc_type):
                    self.backend.service_action("nginx", "restart")

    def test_service_action_unsupported_without_systemd(self):
        self.backend.is_admin = lambda: True
        with mock.patch.object(linux_mod, "systemctl_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.service_action("nginx", "start")


class LinuxLogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-log-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.logfile = self.root / "syslog"
        self.logfile.write_text(
            "line1 info\nline2 ERROR boom\nline3 warning\nline4 error two\n中文日志\n",
            encoding="utf-8",
        )
        self.missing = self.root / "missing.log"
        self.backend = LinuxBackend()
        for patcher in (
            mock.patch.object(linux_mod, "LINUX_LOG_FILES", (str(self.logfile), str(self.missing))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_log_sources_files_and_journal(self):
        with mock.patch.object(linux_mod, "journalctl_binary", return_value=None):
            sources = self.backend.log_sources()
        self.assertEqual(
            sources, [{"id": f"file:{self.logfile}", "name": str(self.logfile)}]
        )
        with mock.patch.object(linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"):
            sources = self.backend.log_sources()
        self.assertEqual([s["id"] for s in sources], ["journal:all", f"file:{self.logfile}"])
        for source in sources:
            self.assertEqual(set(source.keys()), {"id", "name"})

    def test_read_file_log_tail_and_query(self):
        with mock.patch.object(linux_mod, "journalctl_binary", return_value=None):
            lines = self.backend.read_log(f"file:{self.logfile}", limit=4)
            self.assertEqual(
                lines,
                ["line2 ERROR boom", "line3 warning", "line4 error two", "中文日志"],
            )
            # 在 256KB 尾部窗口内过滤后取最近 limit 条
            matched = self.backend.read_log(f"file:{self.logfile}", limit=1, query="error")
            self.assertEqual(matched, ["line4 error two"])
            matched_all = self.backend.read_log(f"file:{self.logfile}", limit=10, query="ERROR")
            self.assertEqual(matched_all, ["line2 ERROR boom", "line4 error two"])
            cjk = self.backend.read_log(f"file:{self.logfile}", limit=10, query="中文日志")
            self.assertEqual(cjk, ["中文日志"])

    def test_read_file_log_respects_tail_bytes(self):
        content = "0123456789\n" * 10  # 110 bytes
        self.logfile.write_text(content, encoding="utf-8")
        with mock.patch.object(linux_mod, "journalctl_binary", return_value=None), mock.patch.object(
            linux_mod, "LOG_TAIL_BYTES", 25
        ):
            lines = self.backend.read_log(f"file:{self.logfile}", limit=100)
        # 尾部 25 字节从第 8 行中间开始，丢弃不完整首行 → 只剩最后 2 整行
        self.assertEqual(lines, ["0123456789", "0123456789"])

    def test_read_journal_limits_level_and_query(self):
        journal_out = (
            "2027-01-01T10:00:00+0800 host app[1]: first\n"
            "2027-01-01T10:00:01+0800 host app[1]: second ERROR\n"
        )
        with mock.patch.object(
            linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"
        ), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, journal_out, "")
        ) as run:
            lines = self.backend.read_log("journal:all", limit=5)
            self.assertEqual(
                run.call_args.args[0],
                ["/usr/bin/journalctl", "--no-pager", "-n", "5", "-o", "short-iso"],
            )
            self.assertEqual(len(lines), 2)

            self.backend.read_log("journal:all", limit=5, level="error")
            self.assertEqual(
                run.call_args.args[0],
                ["/usr/bin/journalctl", "--no-pager", "-n", "5", "-o", "short-iso", "-p", "3"],
            )
            self.backend.read_log("journal:all", limit=5, level="warning")
            self.assertIn("-p", run.call_args.args[0])
            self.assertEqual(run.call_args.args[0][-1], "4")
            self.backend.read_log("journal:all", limit=5, level="info")
            self.assertEqual(run.call_args.args[0][-1], "6")
            # 未知级别视为全部（不加 -p）
            self.backend.read_log("journal:all", limit=5, level="debug")
            self.assertNotIn("-p", run.call_args.args[0])

            # 关键字过滤：扩大抓取窗口（limit=5 → 1000），Python 端过滤
            matched = self.backend.read_log("journal:all", limit=5, query="error")
            self.assertEqual(run.call_args.args[0][:4], ["/usr/bin/journalctl", "--no-pager", "-n", "1000"])
            self.assertEqual(matched, ["2027-01-01T10:00:01+0800 host app[1]: second ERROR"])
            # 客户端侧没有按级别过滤（-p 由 journalctl 完成）
            self.assertTrue(all("ERROR" in line for line in matched))

    def test_read_journal_error_raises_ops_error(self):
        with mock.patch.object(
            linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"
        ), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "journalctl failed")
        ):
            with self.assertRaises(OpsError):
                self.backend.read_log("journal:all", limit=5)
        denied = (
            1,
            "",
            "Hint: You are currently not seeing messages from other users and the system.\n"
            "No journal files were opened due to insufficient permissions.",
        )
        with mock.patch.object(
            linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"
        ), mock.patch.object(linux_mod, "_run_command", return_value=denied):
            with self.assertRaises(NeedsAdmin):
                self.backend.read_log("journal:all", limit=5)
        empty = (1, "", "No journal files were found.")
        with mock.patch.object(
            linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"
        ), mock.patch.object(linux_mod, "_run_command", return_value=empty):
            self.assertEqual(self.backend.read_log("journal:all", limit=5), [])

    def test_read_log_unknown_source_and_missing_journal(self):
        with mock.patch.object(linux_mod, "journalctl_binary", return_value=None):
            with self.assertRaises(NotFound):
                self.backend.read_log("journal:all", limit=5)
            with self.assertRaises(NotFound):
                self.backend.read_log("file:/etc/passwd", limit=5)
        with mock.patch.object(linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"):
            with mock.patch.object(linux_mod, "_run_command") as run:
                with self.assertRaises(NotFound):
                    self.backend.read_log("file:/etc/passwd", limit=5)
                run.assert_not_called()

    def test_read_file_log_missing_raises_not_found(self):
        with mock.patch.object(linux_mod, "journalctl_binary", return_value=None):
            self.logfile.unlink()
            # 文件已不在 log_sources 中
            with self.assertRaises(NotFound):
                self.backend.read_log(f"file:{self.logfile}", limit=5)


class CapabilitiesTests(unittest.TestCase):
    def test_capabilities_linux(self):
        backend = LinuxBackend()
        with mock.patch.object(linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl"), mock.patch.object(
            linux_mod, "systemd_running", return_value=True
        ), mock.patch.object(linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"):
            caps = backend.capabilities()
        self.assertEqual(set(caps.keys()), set(CAPABILITY_MODULES))
        self.assertTrue(caps["processes"]["available"])
        self.assertTrue(caps["services"]["available"])
        self.assertTrue(caps["logs"]["available"])

        with mock.patch.object(linux_mod, "systemctl_binary", return_value=None), mock.patch.object(
            linux_mod, "systemd_running", return_value=True
        ), mock.patch.object(linux_mod, "journalctl_binary", return_value=None), mock.patch.object(
            linux_mod, "LINUX_LOG_FILES", ()
        ):
            caps = backend.capabilities()
        self.assertEqual(caps["services"], {"available": False, "reason": "not_installed"})
        self.assertEqual(caps["logs"], {"available": False, "reason": "not_installed"})
        self.assertTrue(caps["processes"]["available"])

        with mock.patch.object(linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl"), mock.patch.object(
            linux_mod, "systemd_running", return_value=False
        ), mock.patch.object(linux_mod, "journalctl_binary", return_value="/usr/bin/journalctl"):
            caps = backend.capabilities()
        self.assertEqual(caps["services"], {"available": False, "reason": "unsupported"})

    def test_capabilities_windows(self):
        backend = WindowsBackend()
        caps = backend.capabilities()
        self.assertEqual(set(caps.keys()), set(CAPABILITY_MODULES))
        self.assertTrue(caps["processes"]["available"])
        self.assertTrue(caps["services"]["available"])
        self.assertTrue(caps["logs"]["available"])


# ---------------------------------------------------------------------------
# HTTP 测试辅助
# ---------------------------------------------------------------------------


def http_request(port, method, path, json_body=None, cookie=None, csrf=None):
    headers = {}
    payload = None
    if json_body is not None:
        payload = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cookie is not None:
        headers["Cookie"] = f"{COOKIE_NAME}={cookie}"
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, resp.getheaders(), raw
    finally:
        conn.close()


def http_login(port):
    status, headers, raw = http_request(
        port, "POST", "/api/auth/login", json_body={"username": USERNAME, "password": PASSWORD}
    )
    if status != 200:
        raise AssertionError(f"login failed: {status} {raw!r}")
    cookie = None
    for name, value in headers:
        if name.lower() == "set-cookie" and value.startswith(COOKIE_NAME + "="):
            cookie = value.split(";", 1)[0][len(COOKIE_NAME) + 1 :]
            break
    if cookie is None:
        raise AssertionError("login cookie missing")
    data = json.loads(raw.decode("utf-8"))["data"]
    return cookie, data["csrf"]


def json_payload(raw):
    return json.loads(raw.decode("utf-8"))


class LivePlatformApiTests(unittest.TestCase):
    """实机只读 API 断言（当前平台后端 + 真实 HTTP）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-psl-live-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.config_path = self.tmp / "config.json"
        cfg = dict(DEFAULTS)
        cfg.update(
            {
                "username": USERNAME,
                "password_hash": PASSWORD_HASH,
                "host": "127.0.0.1",
                "port": 0,
                "data_dir": "data",
                "refresh_seconds": 2,
            }
        )
        save_config(self.config_path, cfg)
        self.app = build_app(self.config_path)
        self.server = PanelHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    def tearDown(self):
        try:
            self.app.sampler.stop()
        finally:
            try:
                self.server.shutdown()
            finally:
                self.server.server_close()
                self.thread.join(timeout=5)

    def test_processes_api_shape_live(self):
        cookie, _csrf = http_login(self.port)
        status, _headers, raw = http_request(self.port, "GET", "/api/processes?limit=20", cookie=cookie)
        self.assertEqual(status, 200, raw)
        payload = json_payload(raw)
        self.assertTrue(payload["ok"], payload)
        procs = payload["data"]
        self.assertIsInstance(procs, list)
        self.assertGreaterEqual(len(procs), 1)
        self.assertLessEqual(len(procs), 20)
        for proc in procs:
            self.assertEqual(set(proc.keys()), PROCESS_KEYS)
            self.assertIsInstance(proc["pid"], int)
            self.assertIsInstance(proc["ppid"], int)
            self.assertIsInstance(proc["name"], str)
            self.assertIsInstance(proc["user"], str)
            self.assertIsInstance(proc["cpu_percent"], (int, float))
            self.assertGreaterEqual(proc["cpu_percent"], 0)
            self.assertIsInstance(proc["mem_percent"], (int, float))
            self.assertGreaterEqual(proc["mem_percent"], 0)
            self.assertLessEqual(proc["mem_percent"], 100)
            self.assertIsInstance(proc["mem_rss"], int)
            self.assertGreaterEqual(proc["mem_rss"], 0)
            self.assertIsInstance(proc["status"], str)
            self.assertTrue(proc["status"])
            self.assertIsInstance(proc["cmdline"], str)
        # 默认按 CPU 降序
        cpus = [float(p["cpu_percent"]) for p in procs]
        self.assertEqual(cpus, sorted(cpus, reverse=True))
        # PID 0（Windows System Idle Process 伪进程）不得出现在列表或 top_processes
        self.assertNotIn(0, [p["pid"] for p in procs])
        status, _headers, raw = http_request(
            self.port, "GET", "/api/processes?limit=1000", cookie=cookie
        )
        self.assertEqual(status, 200, raw)
        all_procs = json_payload(raw)["data"]
        self.assertGreaterEqual(len(all_procs), 1)
        self.assertNotIn(0, [p["pid"] for p in all_procs])
        status, _headers, raw = http_request(self.port, "GET", "/api/stats", cookie=cookie)
        self.assertEqual(status, 200, raw)
        top = json_payload(raw)["data"]["top_processes"]
        self.assertIsInstance(top, list)
        self.assertNotIn(0, [p["pid"] for p in top])
        # 当前测试解释器（python）必须在进程列表中
        found_python = False
        for proc in procs:
            if "python" in proc["name"].lower() or "python" in proc["cmdline"].lower():
                found_python = True
                break
        if not found_python:
            status, _headers, raw = http_request(
                self.port, "GET", "/api/processes?query=python&limit=200", cookie=cookie
            )
            self.assertEqual(status, 200, raw)
            filtered = json_payload(raw)["data"]
            self.assertTrue(
                any(
                    "python" in p["name"].lower() or "python" in p["cmdline"].lower()
                    for p in filtered
                ),
                "python process should be listed",
            )

        # query 过滤（name/cmdline 包含，大小写不敏感）
        status, _headers, raw = http_request(
            self.port, "GET", "/api/processes?query=PYTHON&limit=50", cookie=cookie
        )
        self.assertEqual(status, 200, raw)
        filtered = json_payload(raw)["data"]
        self.assertGreaterEqual(len(filtered), 1)
        for proc in filtered:
            self.assertTrue(
                "python" in proc["name"].lower() or "python" in proc["cmdline"].lower(),
                proc,
            )

        # limit=1 与 sort=pid 升序
        status, _headers, raw = http_request(
            self.port, "GET", "/api/processes?limit=1&sort=pid", cookie=cookie
        )
        self.assertEqual(status, 200, raw)
        one = json_payload(raw)["data"]
        self.assertEqual(len(one), 1)

    def test_services_api_shape_live(self):
        cookie, _csrf = http_login(self.port)
        status, _headers, raw = http_request(self.port, "GET", "/api/services", cookie=cookie)
        self.assertEqual(status, 200, raw)
        payload = json_payload(raw)
        self.assertTrue(payload["ok"], payload)
        services = payload["data"]
        self.assertIsInstance(services, list)
        self.assertGreaterEqual(len(services), 1)
        for svc in services:
            self.assertEqual(set(svc.keys()), SERVICE_KEYS)
            self.assertIsInstance(svc["name"], str)
            self.assertTrue(svc["name"])
            self.assertIsInstance(svc["display_name"], str)
            self.assertIsInstance(svc["status"], str)
            self.assertIn(svc["status"], SERVICE_STATUSES)
            self.assertIsInstance(svc["start_type"], str)
            self.assertIsInstance(svc["description"], str)
        # 搜索过滤（name / display_name 包含）
        needle = services[0]["name"][:6]
        q = urllib.parse.quote(needle)
        status, _headers, raw = http_request(
            self.port, "GET", f"/api/services?query={q}", cookie=cookie
        )
        self.assertEqual(status, 200, raw)
        filtered = json_payload(raw)["data"]
        self.assertGreaterEqual(len(filtered), 1)
        for svc in filtered:
            self.assertTrue(
                needle.lower() in svc["name"].lower()
                or needle.lower() in svc["display_name"].lower(),
                svc,
            )

    def test_logs_sources_and_read_live(self):
        cookie, _csrf = http_login(self.port)
        status, _headers, raw = http_request(self.port, "GET", "/api/logs/sources", cookie=cookie)
        self.assertEqual(status, 200, raw)
        sources = json_payload(raw)["data"]
        self.assertIsInstance(sources, list)
        self.assertGreaterEqual(len(sources), 1)
        for source in sources:
            self.assertEqual(set(source.keys()), {"id", "name"})
            self.assertIsInstance(source["id"], str)
            self.assertTrue(source["id"])
        first_id = sources[0]["id"]
        quoted = urllib.parse.quote(first_id, safe="")
        status, _headers, raw = http_request(
            self.port, "GET", f"/api/logs/read?source={quoted}&limit=5", cookie=cookie
        )
        self.assertEqual(status, 200, raw)
        data = json_payload(raw)["data"]
        self.assertEqual(data["source"], first_id)
        self.assertIn("truncated", data)
        self.assertIsInstance(data["truncated"], bool)
        self.assertFalse(data["truncated"])
        lines = data["lines"]
        self.assertIsInstance(lines, list)
        self.assertLessEqual(len(lines), 5)
        for line in lines:
            self.assertIsInstance(line, str)
            self.assertTrue(line)
        # 带 query 的关键字读取：只扫描最近有界窗口 → truncated=True
        if lines:
            term = lines[-1][:12]
            q = urllib.parse.quote(term, safe="")
            status, _headers, raw = http_request(
                self.port,
                "GET",
                f"/api/logs/read?source={quoted}&limit=5&query={q}",
                cookie=cookie,
            )
            self.assertEqual(status, 200, raw)
            qdata = json_payload(raw)["data"]
            self.assertTrue(qdata["truncated"])
            self.assertIsInstance(qdata["lines"], list)
            self.assertGreaterEqual(len(qdata["lines"]), 1)

        # 未知日志源 → 404
        status, _headers, raw = http_request(
            self.port, "GET", "/api/logs/read?source=win%3ABogus&limit=5", cookie=cookie
        )
        self.assertEqual(status, 404, raw)
        self.assertEqual(json_payload(raw)["code"], "err.not_found")

    def test_kill_validation_and_audit_live(self):
        cookie, csrf = http_login(self.port)
        invalid_pids = [0, -1, os.getpid(), 1, "abc", None, True]
        if self.app.backend.os_name == "windows":
            invalid_pids.append(4)
        for pid in invalid_pids:
            status, _headers, raw = http_request(
                self.port,
                "POST",
                "/api/processes/kill",
                json_body={"pid": pid},
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(status, 400, (pid, raw))
            payload = json_payload(raw)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "err.invalid_arg")
            entry = self.app.audit.tail(limit=1)[0]
            self.assertEqual(entry["action"], "process.kill")
            self.assertFalse(entry["ok"])
            self.assertEqual(entry["target"], "" if pid is None else str(pid))
        # 无效 JSON 体 → 400 err.bad_request
        status, _headers, raw = http_request(
            self.port, "POST", "/api/processes/kill", cookie=cookie, csrf=csrf
        )
        self.assertEqual(status, 400, raw)
        self.assertEqual(json_payload(raw)["code"], "err.bad_request")

    def test_capabilities_and_auth_live(self):
        for method, path, body in (
            ("GET", "/api/processes", None),
            ("POST", "/api/processes/kill", {"pid": 1}),
            ("GET", "/api/services", None),
            ("POST", "/api/services/action", {"name": "x", "action": "start"}),
            ("GET", "/api/logs/sources", None),
            ("GET", "/api/logs/read?source=win%3ASystem", None),
        ):
            status, _headers, raw = http_request(self.port, method, path, json_body=body)
            self.assertEqual(status, 401, (method, path, raw))
            self.assertEqual(json_payload(raw)["code"], "err.unauthorized")

        cookie, _csrf = http_login(self.port)
        status, _headers, raw = http_request(self.port, "GET", "/api/capabilities", cookie=cookie)
        self.assertEqual(status, 200, raw)
        caps = json_payload(raw)["data"]
        for key in ("processes", "services", "logs"):
            self.assertTrue(caps[key]["available"], (key, caps[key]))


class MockedApiTests(unittest.TestCase):
    """API 行为测试：共享一个 app/服务器，按需 mock 后端方法，避免重复启动 PowerShell。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ayane-psl-api-")
        tmp = Path(cls._tmp.name)
        config_path = tmp / "config.json"
        cfg = dict(DEFAULTS)
        cfg.update(
            {
                "username": USERNAME,
                "password_hash": PASSWORD_HASH,
                "host": "127.0.0.1",
                "port": 0,
                "data_dir": "data",
                "refresh_seconds": 30,
            }
        )
        save_config(config_path, cfg)
        cls.app = build_app(config_path)
        cls.server = PanelHTTPServer(("127.0.0.1", 0), cls.app)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        cls.thread.start()
        cls.cookie, cls.csrf = http_login(cls.port)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.app.sampler.stop()
        finally:
            try:
                cls.server.shutdown()
            finally:
                cls.server.server_close()
                cls.thread.join(timeout=5)
                cls._tmp.cleanup()

    def get(self, path):
        status, _headers, raw = http_request(self.port, "GET", path, cookie=self.cookie)
        return status, json_payload(raw)

    def post(self, path, body):
        status, _headers, raw = http_request(
            self.port, "POST", path, json_body=body, cookie=self.cookie, csrf=self.csrf
        )
        return status, json_payload(raw)

    def last_audit(self):
        return self.app.audit.tail(limit=1)[0]

    @staticmethod
    def _sample_processes():
        return [
            {"pid": 10, "ppid": 1, "name": "zeta", "user": "root", "cpu_percent": 1.5, "mem_percent": 2.0, "mem_rss": 100, "status": "sleeping", "cmdline": "zeta --serve"},
            {"pid": 20, "ppid": 1, "name": "alpha", "user": "root", "cpu_percent": 5.0, "mem_percent": 1.0, "mem_rss": 50, "status": "running", "cmdline": "alpha"},
            {"pid": 30, "ppid": 1, "name": "Beta", "user": "", "cpu_percent": 5.0, "mem_percent": 9.0, "mem_rss": 400, "status": "running", "cmdline": "BETA --x"},
            {"pid": 5, "ppid": 1, "name": "tiny", "user": "", "cpu_percent": 0.0, "mem_percent": 0.5, "mem_rss": 10, "status": "sleeping", "cmdline": ""},
        ]

    def test_processes_sort_query_and_limit(self):
        with mock.patch.object(
            self.app.backend, "list_processes", return_value=self._sample_processes()
        ):
            status, payload = self.get("/api/processes")
            self.assertEqual(status, 200, payload)
            self.assertEqual([p["pid"] for p in payload["data"]], [30, 20, 10, 5])

            status, payload = self.get("/api/processes?sort=mem")
            self.assertEqual([p["pid"] for p in payload["data"]], [30, 10, 20, 5])
            status, payload = self.get("/api/processes?sort=pid")
            self.assertEqual([p["pid"] for p in payload["data"]], [5, 10, 20, 30])
            status, payload = self.get("/api/processes?sort=name")
            self.assertEqual([p["pid"] for p in payload["data"]], [20, 30, 5, 10])
            # 未知 sort 回退为 cpu
            status, payload = self.get("/api/processes?sort=bogus")
            self.assertEqual([p["pid"] for p in payload["data"]], [30, 20, 10, 5])

            status, payload = self.get("/api/processes?query=SERVE")
            self.assertEqual([p["pid"] for p in payload["data"]], [10])
            status, payload = self.get("/api/processes?query=beta")
            self.assertEqual([p["pid"] for p in payload["data"]], [30])
            status, payload = self.get("/api/processes?query=ALPHA")
            self.assertEqual([p["pid"] for p in payload["data"]], [20])
            status, payload = self.get("/api/processes?query=nomatch-xyz")
            self.assertEqual(payload["data"], [])

            status, payload = self.get("/api/processes?limit=2")
            self.assertEqual([p["pid"] for p in payload["data"]], [30, 20])
            status, payload = self.get("/api/processes?limit=0")
            self.assertEqual(len(payload["data"]), 1)
            status, payload = self.get("/api/processes?limit=abc")
            self.assertEqual(len(payload["data"]), 4)
            status, payload = self.get("/api/processes?limit=99999")
            self.assertEqual(len(payload["data"]), 4)

    def test_kill_api_success_failure_and_validation(self):
        with mock.patch.object(self.app.backend, "kill_process") as kill:
            status, payload = self.post("/api/processes/kill", {"pid": 4321})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {})
            kill.assert_called_once_with(4321, False)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "process.kill")
            self.assertEqual(entry["target"], "4321")
            self.assertTrue(entry["ok"])

            kill.reset_mock()
            status, payload = self.post("/api/processes/kill", {"pid": 4321, "force": True})
            self.assertEqual(status, 200, payload)
            kill.assert_called_once_with(4321, True)

            kill.reset_mock()
            kill.side_effect = NeedsAdmin("admin required")
            status, payload = self.post("/api/processes/kill", {"pid": 999})
            self.assertEqual(status, 403, payload)
            self.assertEqual(payload["code"], "err.needs_admin")
            entry = self.last_audit()
            self.assertEqual(entry["action"], "process.kill")
            self.assertEqual(entry["target"], "999")
            self.assertFalse(entry["ok"])

            kill.reset_mock()
            kill.side_effect = InvalidArg("refusing to signal pid 1")
            status, payload = self.post("/api/processes/kill", {"pid": 1})
            self.assertEqual(status, 400, payload)
            self.assertEqual(payload["code"], "err.invalid_arg")
            self.assertFalse(self.last_audit()["ok"])

            kill.reset_mock()
            kill.side_effect = None
            for body in ({"pid": 0}, {"pid": -2}, {"pid": "abc"}, {"pid": True}, {}):
                status, payload = self.post("/api/processes/kill", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                self.assertFalse(self.last_audit()["ok"])
                self.assertEqual(self.last_audit()["action"], "process.kill")
            kill.assert_not_called()

    def test_services_api_filter_and_action(self):
        services = [
            {"name": "nginx", "display_name": "Nginx Server", "status": "running", "start_type": "enabled", "description": ""},
            {"name": "mysql", "display_name": "MySQL Database", "status": "stopped", "start_type": "disabled", "description": ""},
        ]
        with mock.patch.object(self.app.backend, "list_services", return_value=services):
            status, payload = self.get("/api/services")
            self.assertEqual(status, 200, payload)
            self.assertEqual([s["name"] for s in payload["data"]], ["mysql", "nginx"])
            status, payload = self.get("/api/services?query=NGINX")
            self.assertEqual([s["name"] for s in payload["data"]], ["nginx"])
            status, payload = self.get("/api/services?query=sql")
            self.assertEqual([s["name"] for s in payload["data"]], ["mysql"])
            status, payload = self.get("/api/services?query=nope")
            self.assertEqual(payload["data"], [])

        with mock.patch.object(self.app.backend, "service_action") as action:
            status, payload = self.post(
                "/api/services/action", {"name": "nginx", "action": "start"}
            )
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {})
            action.assert_called_once_with("nginx", "start")
            entry = self.last_audit()
            self.assertEqual(entry["action"], "service.start")
            self.assertEqual(entry["target"], "nginx")
            self.assertTrue(entry["ok"])

            action.reset_mock()
            for body in (
                {"name": "nginx", "action": "bogus"},
                {"name": "nginx", "action": "START"},
                {"name": "nginx"},
                {"name": "", "action": "stop"},
                {"action": "stop"},
            ):
                status, payload = self.post("/api/services/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertFalse(entry["ok"])
                self.assertTrue(entry["action"].startswith("service."))
            action.assert_not_called()

        # 非管理员（真实后端 is_admin=False，不会执行服务动作）→ 403 + 失败审计
        backend = self.app.backend
        patches = [mock.patch.object(backend, "is_admin", return_value=False)]
        if backend.os_name == "linux":
            patches.append(
                mock.patch.object(linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl")
            )
            patches.append(mock.patch.object(linux_mod, "systemd_running", return_value=True))
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            status, payload = self.post(
                "/api/services/action", {"name": "ayane-nonexistent-svc", "action": "start"}
            )
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual(entry["action"], "service.start")
        self.assertEqual(entry["target"], "ayane-nonexistent-svc")
        self.assertFalse(entry["ok"])

        with mock.patch.object(
            self.app.backend, "service_action", side_effect=NeedsAdmin("admin required")
        ):
            status, payload = self.post(
                "/api/services/action", {"name": "nginx", "action": "stop"}
            )
            self.assertEqual(status, 403, payload)
            self.assertEqual(payload["code"], "err.needs_admin")
            self.assertEqual(self.last_audit()["action"], "service.stop")
            self.assertFalse(self.last_audit()["ok"])

        with mock.patch.object(
            self.app.backend, "service_action", side_effect=Unsupported("not supported")
        ):
            status, payload = self.post(
                "/api/services/action", {"name": "nginx", "action": "restart"}
            )
            self.assertEqual(status, 501, payload)
            self.assertEqual(payload["code"], "err.unsupported")

    def test_logs_api_sources_read_and_limits(self):
        sources = [
            {"id": "journal:all", "name": "systemd journal"},
            {"id": "win:System", "name": "Windows 系统日志"},
        ]
        with mock.patch.object(self.app.backend, "log_sources", return_value=sources):
            status, payload = self.get("/api/logs/sources")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], sources)

            with mock.patch.object(
                self.app.backend, "read_log", return_value=["l1", "l2"]
            ) as read:
                status, payload = self.get(
                    "/api/logs/read?source=journal%3Aall&limit=3&query=err&level=warning"
                )
                self.assertEqual(status, 200, payload)
                # 带 query：truncated=True（只在最近有界窗口内搜索）
                self.assertEqual(
                    payload["data"],
                    {
                        "source": "journal:all",
                        "lines": ["l1", "l2"],
                        "truncated": True,
                    },
                )
                read.assert_called_once_with(
                    "journal:all", limit=3, query="err", level="warning"
                )

                # limit 夹取、未知 level 视为全部、query 空格解码
                status, payload = self.get("/api/logs/read?source=journal:all&limit=99999")
                self.assertEqual(status, 200, payload)
                self.assertEqual(read.call_args.kwargs["limit"], 2000)
                self.assertFalse(payload["data"]["truncated"])

                status, payload = self.get("/api/logs/read?source=journal:all&limit=-5")
                self.assertEqual(status, 200, payload)
                self.assertEqual(read.call_args.kwargs["limit"], 1)
                self.assertFalse(payload["data"]["truncated"])

                status, payload = self.get("/api/logs/read?source=journal:all&limit=abc")
                self.assertEqual(status, 200, payload)
                self.assertEqual(read.call_args.kwargs["limit"], 200)
                self.assertFalse(payload["data"]["truncated"])

                status, payload = self.get(
                    "/api/logs/read?source=journal:all&level=debug&query=hello+world"
                )
                self.assertEqual(status, 200, payload)
                self.assertEqual(read.call_args.kwargs["level"], "")
                self.assertEqual(read.call_args.kwargs["query"], "hello world")
                self.assertTrue(payload["data"]["truncated"])

                status, payload = self.get(
                    "/api/logs/read?source=journal:all&level=ERROR"
                )
                self.assertEqual(status, 200, payload)
                self.assertEqual(read.call_args.kwargs["level"], "error")
                self.assertFalse(payload["data"]["truncated"])

                read.reset_mock()
                status, payload = self.get("/api/logs/read?source=win%3ABogus&limit=5")
                self.assertEqual(status, 404, payload)
                self.assertEqual(payload["code"], "err.not_found")
                status, payload = self.get("/api/logs/read?limit=5")
                self.assertEqual(status, 404, payload)
                read.assert_not_called()

                read.reset_mock()
                read.side_effect = NeedsAdmin("access denied")
                status, payload = self.get("/api/logs/read?source=win%3ASystem&limit=5")
                self.assertEqual(status, 403, payload)
                self.assertEqual(payload["code"], "err.needs_admin")


if __name__ == "__main__":
    unittest.main()
