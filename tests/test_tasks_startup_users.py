"""Task 8 测试：计划任务、启动项、用户与组（解析器、双平台后端与 API）。

- 纯函数：cron 行生成（once/daily/weekly/boot/logon）、crontab 块增删查往返、
  任务/用户/动作参数校验、Windows 计划任务与本地用户/组归一化、下一次运行时间。
- 后端单元测试：mock 子进程 / PowerShell / winreg，不触碰真实系统；Linux 用户和组
  通过 mock ``_list_pwd_entries`` / ``_list_grp_entries`` 覆盖（本机非 POSIX）。
- API 集成测试：真实 HTTP；mock 后端方法验证校验 / 审计 / 权限映射。
- Windows 实机只读断言：``/api/tasks``、``/api/startup``、``/api/users`` 与
  HKCU 启动项读取。**所有写路径（计划任务创建、注册表删除、用户增删改、
  启动项切换）只用 mock，绝不修改本机真实任务 / 注册表 / 用户。**
"""

from __future__ import annotations

import contextlib
import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from ayane_panel.auth import COOKIE_NAME
from ayane_panel.config import DEFAULTS, hash_password, save_config
from ayane_panel.httpd import PanelHTTPServer, build_app
from ayane_panel.platforms import linux as linux_mod
from ayane_panel.platforms import parsers
from ayane_panel.platforms import windows as windows_mod
from ayane_panel.platforms.base import (
    InvalidArg,
    NeedsAdmin,
    NotFound,
    OpsError,
    Unsupported,
)
from ayane_panel.platforms.linux import LinuxBackend
from ayane_panel.platforms.parsers import (
    LINUX_GROUP_RE,
    LINUX_USERNAME_RE,
    cron_line_for_task,
    cron_schedule_for_task,
    cron_weekdays_to_cron,
    escape_cron_command,
    next_cron_run,
    parse_cron_blocks,
    parse_plain_cron_lines,
    remove_cron_block,
    unescape_cron_command,
    upsert_cron_block,
    validate_task_data,
)
from ayane_panel.platforms.windows import WindowsBackend
from tests.test_httpd import HttpTestCase

USERNAME = "admin"
PASSWORD = "correct-horse-8"
PASSWORD_HASH = hash_password(PASSWORD)

TASK_KEYS = {
    "id",
    "name",
    "schedule",
    "command",
    "enabled",
    "next_run",
    "can_action",
    "source",
}
STARTUP_KEYS = {"id", "name", "command", "source", "enabled", "can_toggle"}
USER_KEYS = {
    "username",
    "uid",
    "groups",
    "home",
    "shell",
    "description",
    "disabled",
    "admin",
}
GROUP_KEYS = {"name", "gid", "members"}

IS_WINDOWS = sys.platform.startswith("win")

# Linux 用户/组的伪条目（本机非 POSIX 时用于 mock）。
PWD_ENTRIES = [
    {"username": "root", "uid": 0, "gid": 0, "description": "root", "home": "/root", "shell": "/bin/bash"},
    {"username": "daemon", "uid": 1, "gid": 1, "description": "daemon", "home": "/usr/sbin", "shell": "/usr/sbin/nologin"},
    {"username": "toor", "uid": 0, "gid": 0, "description": "alt root", "home": "/root", "shell": "/bin/bash"},
    {"username": "alice", "uid": 1000, "gid": 1000, "description": "Alice", "home": "/home/alice", "shell": "/bin/bash"},
    {"username": "bob", "uid": 1001, "gid": 1000, "description": "", "home": "/home/bob", "shell": "/bin/false"},
    {"username": "carol", "uid": 1002, "gid": 1002, "description": "Carol", "home": "/home/carol", "shell": "/bin/bash"},
    {"username": "erin", "uid": 1003, "gid": 1003, "description": "Erin", "home": "/home/erin", "shell": "/bin/bash"},
]
GRP_ENTRIES = [
    {"name": "root", "gid": 0, "members": []},
    {"name": "sudo", "gid": 27, "members": ["alice"]},
    {"name": "adm", "gid": 4, "members": ["carol"]},
    {"name": "wheel", "gid": 10, "members": ["erin"]},
    {"name": "alice", "gid": 1000, "members": ["alice", "bob"]},
    {"name": "carol", "gid": 1002, "members": []},
    {"name": "erin", "gid": 1003, "members": []},
]


# ---------------------------------------------------------------------------
# 纯函数：cron 行生成 / crontab 块 / 校验 / 下一次运行
# ---------------------------------------------------------------------------


class TaskRulesTests(unittest.TestCase):
    def test_cron_line_generation(self):
        # once：M H D M *（日期拆月日）
        once = validate_task_data(
            {
                "name": "backup",
                "type": "once",
                "date": "2027-03-05",
                "time": "07:05",
                "command": "/usr/bin/backup.sh",
            }
        )
        self.assertEqual(cron_schedule_for_task(once), "5 7 5 3 *")
        self.assertEqual(cron_line_for_task(once), "5 7 5 3 * /usr/bin/backup.sh")

        # daily：M H * * *
        daily = validate_task_data(
            {"name": "daily job", "type": "daily", "time": "10:30", "command": "echo hello"}
        )
        self.assertEqual(cron_schedule_for_task(daily), "30 10 * * *")
        self.assertEqual(cron_line_for_task(daily), "30 10 * * * echo hello")

        # weekly：Monday=0 → cron 1；[0, 2] → "1,3"
        weekly = validate_task_data(
            {
                "name": "weekday job",
                "type": "weekly",
                "time": "08:00",
                "weekdays": [2, 0],
                "command": "/usr/bin/job",
            }
        )
        self.assertEqual(cron_schedule_for_task(weekly), "0 8 * * 1,3")
        self.assertEqual(cron_line_for_task(weekly), "0 8 * * 1,3 /usr/bin/job")

        # 仅周日：Sunday=6 → cron 0
        sunday = validate_task_data(
            {
                "name": "sunday",
                "type": "weekly",
                "time": "00:00",
                "weekdays": [6],
                "command": "cmd",
            }
        )
        self.assertEqual(cron_schedule_for_task(sunday), "0 0 * * 0")
        self.assertEqual(cron_line_for_task(sunday), "0 0 * * 0 cmd")

        # 周日 + 周一：cron 数字升序 → "0,1"
        both = validate_task_data(
            {
                "name": "sun-mon",
                "type": "weekly",
                "time": "09:15",
                "weekdays": [6, 0],
                "command": "x",
            }
        )
        self.assertEqual(cron_schedule_for_task(both), "15 9 * * 0,1")

        # boot：@reboot（忽略 time）
        boot = validate_task_data(
            {
                "name": "boot job",
                "type": "boot",
                "time": "10:30",
                "command": "/usr/local/bin/start.sh",
            }
        )
        self.assertIsNone(boot["time"])
        self.assertEqual(cron_schedule_for_task(boot), "@reboot")
        self.assertEqual(cron_line_for_task(boot), "@reboot /usr/local/bin/start.sh")

        # 星期映射函数
        self.assertEqual(cron_weekdays_to_cron([0]), "1")
        self.assertEqual(cron_weekdays_to_cron([6]), "0")
        self.assertEqual(cron_weekdays_to_cron([4, 0, 2]), "1,3,5")
        self.assertEqual(cron_weekdays_to_cron([6, 0]), "0,1")

        # logon 为 Windows 专有：Linux cron 行生成抛 InvalidArg
        logon = validate_task_data(
            {"name": "logon job", "type": "logon", "command": "logon.exe"}
        )
        self.assertEqual(logon["type"], "logon")
        with self.assertRaises(InvalidArg):
            cron_schedule_for_task(logon)
        with self.assertRaises(InvalidArg):
            cron_line_for_task(logon)

    def test_cron_percent_escape_roundtrip(self):
        # crontab(5)：未转义的 % 会被当作换行（其后内容送入 stdin），
        # 写入 crontab 时 % → \%，解析 ayane 块时 \% → % 还原。
        data = validate_task_data(
            {
                "name": "date job",
                "type": "daily",
                "time": "03:00",
                "command": "date +%Y-%m-%d > /tmp/d.txt && echo 100%",
            }
        )
        self.assertEqual(
            data["command"], "date +%Y-%m-%d > /tmp/d.txt && echo 100%"
        )
        line = cron_line_for_task(data)
        self.assertEqual(
            line,
            "0 3 * * * date +\\%Y-\\%m-\\%d > /tmp/d.txt && echo 100\\%",
        )
        text = upsert_cron_block("", "date job", [line])
        self.assertEqual(
            text,
            "# ayane:date job\n"
            "0 3 * * * date +\\%Y-\\%m-\\%d > /tmp/d.txt && echo 100\\%\n",
        )
        blocks = parse_cron_blocks(text)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["schedule"], "0 3 * * *")
        self.assertEqual(blocks[0]["command"], data["command"])

        # 转义/还原辅助函数
        self.assertEqual(escape_cron_command("a % b%"), "a \\% b\\%")
        self.assertEqual(unescape_cron_command("a \\% b\\%"), "a % b%")
        self.assertEqual(escape_cron_command("plain"), "plain")
        self.assertEqual(unescape_cron_command("plain"), "plain")

    def test_cron_crontab_edit_roundtrip(self):
        original = "SHELL=/bin/bash\n# comment\n*/5 * * * * /usr/bin/poll\n"
        self.assertEqual(parse_cron_blocks(original), [])

        updated = upsert_cron_block(original, "backup", ["0 2 * * * /usr/bin/backup.sh"])
        self.assertEqual(
            updated,
            original + "# ayane:backup\n0 2 * * * /usr/bin/backup.sh\n",
        )
        self.assertEqual(
            parse_cron_blocks(updated),
            [
                {
                    "name": "backup",
                    "enabled": True,
                    "schedule": "0 2 * * *",
                    "command": "/usr/bin/backup.sh",
                    "line": 4,
                }
            ],
        )

        # 追加第二个块保留原内容与顺序
        added = upsert_cron_block(updated, "nightly", ["30 4 * * * /usr/bin/nightly.sh"])
        self.assertEqual(
            added,
            original
            + "# ayane:backup\n0 2 * * * /usr/bin/backup.sh\n"
            + "# ayane:nightly\n30 4 * * * /usr/bin/nightly.sh\n",
        )
        blocks = parse_cron_blocks(added)
        self.assertEqual([b["name"] for b in blocks], ["backup", "nightly"])
        self.assertEqual([b["line"] for b in blocks], [4, 6])

        # 同名替换：位置不变（仍位于 nightly 之前）
        replaced = upsert_cron_block(added, "backup", ["5 3 * * * /usr/bin/new.sh"])
        self.assertEqual(
            replaced,
            original
            + "# ayane:backup\n5 3 * * * /usr/bin/new.sh\n"
            + "# ayane:nightly\n30 4 * * * /usr/bin/nightly.sh\n",
        )

        # 停用前缀 #OFF# 往返解析
        disabled = upsert_cron_block(replaced, "backup", ["#OFF# 5 3 * * * /usr/bin/new.sh"])
        by_name = {b["name"]: b for b in parse_cron_blocks(disabled)}
        self.assertFalse(by_name["backup"]["enabled"])
        self.assertEqual(by_name["backup"]["schedule"], "5 3 * * *")
        self.assertEqual(by_name["backup"]["command"], "/usr/bin/new.sh")
        self.assertTrue(by_name["nightly"]["enabled"])

        # 删除块并回到原始文本
        removed = remove_cron_block(disabled, "nightly")
        removed = remove_cron_block(removed, "backup")
        self.assertEqual(removed, original)
        # 删除不存在的块：文本不变
        self.assertEqual(remove_cron_block(original, "nope"), original)
        self.assertEqual(parse_cron_blocks(""), [])

        # 从空文本开始
        fresh = upsert_cron_block("", "first", ["@reboot /bin/true"])
        self.assertEqual(fresh, "# ayane:first\n@reboot /bin/true\n")
        self.assertEqual(remove_cron_block(fresh, "first"), "")

        # 普通 cron 行：跳过 ayane 块、注释、环境变量与空行，行号为 1 起
        mixed = (
            "SHELL=/bin/bash\n"
            "# ayane:backup\n"
            "0 2 * * * /usr/bin/backup.sh\n"
            "15 3 * * * /usr/bin/plain --x\n"
            "\n"
            "@reboot /usr/local/bin/boot.sh\n"
            "# 0 9 * * * /usr/bin/commented\n"
            "#OFF# 0 8 * * * /usr/bin/off.sh\n"
        )
        self.assertEqual(
            parse_plain_cron_lines(mixed),
            [
                {"line": 4, "schedule": "15 3 * * *", "command": "/usr/bin/plain --x"},
                {"line": 6, "schedule": "@reboot", "command": "/usr/local/bin/boot.sh"},
            ],
        )

    def test_validate_task_data(self):
        # 合法输入与归一化结果
        once = validate_task_data(
            {
                "name": "  备份 任务.v1-test_2  ",
                "type": "once",
                "date": "2028-02-29",
                "time": "23:59",
                "weekdays": [0],  # once 忽略 weekdays
                "command": "  echo 'a b' \"中文\"  ",
            }
        )
        self.assertEqual(
            once,
            {
                "name": "备份 任务.v1-test_2",
                "type": "once",
                "time": "23:59",
                "date": "2028-02-29",
                "weekdays": None,
                "command": "echo 'a b' \"中文\"",
            },
        )
        daily = validate_task_data(
            {"name": "a" * 64, "type": "daily", "time": "00:00", "command": "x" * 1024}
        )
        self.assertEqual(daily["name"], "a" * 64)
        self.assertEqual(len(daily["command"]), 1024)
        self.assertIsNone(daily["date"])
        self.assertIsNone(daily["weekdays"])
        weekly = validate_task_data(
            {"name": "w", "type": "weekly", "time": "09:00", "weekdays": [6, 0, 2], "command": "c"}
        )
        self.assertEqual(weekly["weekdays"], [0, 2, 6])
        self.assertEqual(weekly["time"], "09:00")
        boot = validate_task_data({"name": "b", "type": "boot", "time": "10:30", "command": "c"})
        self.assertEqual(
            boot,
            {"name": "b", "type": "boot", "time": None, "date": None, "weekdays": None, "command": "c"},
        )
        logon = validate_task_data({"name": "l", "type": "logon", "command": "c"})
        self.assertEqual(logon["type"], "logon")
        # 7 个不同星期全部合法
        all_days = validate_task_data(
            {"name": "all", "type": "weekly", "time": "12:00", "weekdays": [0, 1, 2, 3, 4, 5, 6], "command": "c"}
        )
        self.assertEqual(all_days["weekdays"], [0, 1, 2, 3, 4, 5, 6])

        invalid_payloads = [
            ("not a dict", None),
            ("list", []),
            ("string", "x"),
            ("missing name", {"type": "boot", "command": "c"}),
            ("name None", {"name": None, "type": "boot", "command": "c"}),
            ("name int", {"name": 123, "type": "boot", "command": "c"}),
            ("name empty", {"name": "", "type": "boot", "command": "c"}),
            ("name spaces", {"name": "   ", "type": "boot", "command": "c"}),
            ("name 65", {"name": "a" * 65, "type": "boot", "command": "c"}),
            ("name slash", {"name": "bad/name", "type": "boot", "command": "c"}),
            ("name colon", {"name": "bad:name", "type": "boot", "command": "c"}),
            ("name newline", {"name": "bad\nname", "type": "boot", "command": "c"}),
            ("name trailing newline", {"name": "good\n", "type": "boot", "command": "c"}),
            ("name nul", {"name": "bad\x00name", "type": "boot", "command": "c"}),
            ("name pipe", {"name": "bad|name", "type": "boot", "command": "c"}),
            ("name apostrophe", {"name": "it's", "type": "boot", "command": "c"}),
            ("missing type", {"name": "x", "command": "c"}),
            ("type None", {"name": "x", "type": None, "command": "c"}),
            ("type int", {"name": "x", "type": 1, "command": "c"}),
            ("type unknown", {"name": "x", "type": "monthly", "command": "c"}),
            ("type uppercase", {"name": "x", "type": "DAILY", "time": "10:00", "command": "c"}),
            ("type newline", {"name": "x", "type": "daily\n", "time": "10:00", "command": "c"}),
            ("missing command", {"name": "x", "type": "boot"}),
            ("command None", {"name": "x", "type": "boot", "command": None}),
            ("command int", {"name": "x", "type": "boot", "command": 123}),
            ("command empty", {"name": "x", "type": "boot", "command": ""}),
            ("command spaces", {"name": "x", "type": "boot", "command": "   "}),
            ("command 1025", {"name": "x", "type": "boot", "command": "a" * 1025}),
            ("command newline", {"name": "x", "type": "boot", "command": "echo hi\necho evil"}),
            ("command trailing newline", {"name": "x", "type": "boot", "command": "echo hi\n"}),
            ("command cr", {"name": "x", "type": "boot", "command": "echo hi\r"}),
            ("command nul", {"name": "x", "type": "boot", "command": "echo\x00"}),
            # once 需要 date + time
            ("once missing date", {"name": "x", "type": "once", "time": "10:00", "command": "c"}),
            ("once missing time", {"name": "x", "type": "once", "date": "2027-01-02", "command": "c"}),
            ("once bad date feb30", {"name": "x", "type": "once", "date": "2027-02-30", "time": "10:00", "command": "c"}),
            ("once bad date month13", {"name": "x", "type": "once", "date": "2027-13-01", "time": "10:00", "command": "c"}),
            ("once bad date month00", {"name": "x", "type": "once", "date": "2027-00-10", "time": "10:00", "command": "c"}),
            ("once bad date day32", {"name": "x", "type": "once", "date": "2027-01-32", "time": "10:00", "command": "c"}),
            ("once bad date nonleap", {"name": "x", "type": "once", "date": "2027-02-29", "time": "10:00", "command": "c"}),
            ("once date short year", {"name": "x", "type": "once", "date": "27-01-02", "time": "10:00", "command": "c"}),
            ("once date slashes", {"name": "x", "type": "once", "date": "2027/01/02", "time": "10:00", "command": "c"}),
            ("once date unpadded", {"name": "x", "type": "once", "date": "2027-1-2", "time": "10:00", "command": "c"}),
            ("once date int", {"name": "x", "type": "once", "date": 20270102, "time": "10:00", "command": "c"}),
            ("once date empty", {"name": "x", "type": "once", "date": "", "time": "10:00", "command": "c"}),
            # daily 需要 time
            ("daily missing time", {"name": "x", "type": "daily", "command": "c"}),
            ("daily time None", {"name": "x", "type": "daily", "time": None, "command": "c"}),
            ("daily time 24:00", {"name": "x", "type": "daily", "time": "24:00", "command": "c"}),
            ("daily time 23:60", {"name": "x", "type": "daily", "time": "23:60", "command": "c"}),
            ("daily time 9:00", {"name": "x", "type": "daily", "time": "9:00", "command": "c"}),
            ("daily time 09:60", {"name": "x", "type": "daily", "time": "09:60", "command": "c"}),
            ("daily time seconds", {"name": "x", "type": "daily", "time": "10:30:00", "command": "c"}),
            ("daily time int", {"name": "x", "type": "daily", "time": 1030, "command": "c"}),
            ("daily time junk", {"name": "x", "type": "daily", "time": "ab:cd", "command": "c"}),
            ("daily time empty", {"name": "x", "type": "daily", "time": "", "command": "c"}),
            ("daily time newline", {"name": "x", "type": "daily", "time": "10:00\n", "command": "c"}),
            # weekly 需要 time + weekdays
            ("weekly missing time", {"name": "x", "type": "weekly", "weekdays": [0], "command": "c"}),
            ("weekly missing weekdays", {"name": "x", "type": "weekly", "time": "10:00", "command": "c"}),
            ("weekly weekdays None", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": None, "command": "c"}),
            ("weekly weekdays empty", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [], "command": "c"}),
            ("weekly weekday 7", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [7], "command": "c"}),
            ("weekly weekday -1", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [-1], "command": "c"}),
            ("weekly weekday dup", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [0, 0], "command": "c"}),
            ("weekly weekday bool", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [True], "command": "c"}),
            ("weekly weekday float", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [1.5], "command": "c"}),
            ("weekly weekday str", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": ["0"], "command": "c"}),
            ("weekly weekdays str", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": "0,1", "command": "c"}),
            ("weekly weekdays int", {"name": "x", "type": "weekly", "time": "10:00", "weekdays": 0, "command": "c"}),
        ]
        for label, payload in invalid_payloads:
            with self.assertRaises(InvalidArg, msg=label):
                validate_task_data(payload)

        # tasks_api 重新导出同一校验函数
        from ayane_panel.api import tasks_api

        self.assertIs(tasks_api.validate_task_data, validate_task_data)

    def test_linux_name_validators_reject_trailing_newline_and_controls(self):
        from ayane_panel.platforms.parsers import (
            validate_group_name,
            validate_linux_group,
            validate_linux_username,
            validate_username,
        )

        self.assertEqual(validate_linux_username("bob"), "bob")
        self.assertEqual(validate_linux_username("_svc-1"), "_svc-1")
        self.assertEqual(validate_linux_group("sudo"), "sudo")
        # 尾部换行 / 内部换行 / 回车 / NUL / 制表符 → 一律 InvalidArg
        for bad in ("bob\n", "a\nb", "bob\r", "bob\r\n", "bob\x00", "bob\t", "bob "):
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                validate_linux_username(bad)
        for bad in ("sudo\n", "a\nb", "sudo\r", "sudo\x00", "sudo\t", "sudo "):
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                validate_linux_group(bad)
        # 正则本身也应拒绝尾部换行（\Z / fullmatch）
        self.assertIsNone(LINUX_USERNAME_RE.match("bob\n"))
        self.assertIsNone(LINUX_GROUP_RE.match("sudo\n"))
        self.assertIsNone(LINUX_USERNAME_RE.fullmatch("bob\n"))
        self.assertIsNone(LINUX_GROUP_RE.fullmatch("sudo\n"))
        # 通用（Windows）校验同样拒绝控制字符与尾部换行
        for bad in ("bob\n", "a\nb", "bob\x00", "bob."):
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                validate_username(bad)
        for bad in ("sudo\n", "a\nb", "sudo\x00"):
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                validate_group_name(bad)

    def test_next_cron_run(self):
        # 2027-01-01 为周五（本地时间，naive）
        now = datetime(2027, 1, 1, 10, 29, 0)
        self.assertEqual(
            next_cron_run("30 10 * * *", now),
            "2027-01-01T10:30:00",
        )
        # 恰好 10:30:00 时下一次是明天
        self.assertEqual(
            next_cron_run("30 10 * * *", datetime(2027, 1, 1, 10, 30, 0)),
            "2027-01-02T10:30:00",
        )
        # 周一 08:00（2027-01-04 是周一）
        self.assertEqual(
            next_cron_run("0 8 * * 1", now),
            "2027-01-04T08:00:00",
        )
        # once 风格（M H D M *）
        self.assertEqual(
            next_cron_run("5 7 5 3 *", now),
            "2027-03-05T07:05:00",
        )
        # 周日 0（2027-01-03 是周日）
        self.assertEqual(
            next_cron_run("0 0 * * 0", now),
            "2027-01-03T00:00:00",
        )
        # @reboot 与不支持的表达式
        self.assertIsNone(next_cron_run("@reboot", now))
        self.assertIsNone(next_cron_run("*/5 * * * *", now))
        self.assertIsNone(next_cron_run("not a cron", now))
        self.assertIsNone(next_cron_run("", now))
        self.assertIsNone(next_cron_run("0 0 31 2 *", now))


# ---------------------------------------------------------------------------
# Windows 计划任务
# ---------------------------------------------------------------------------


class WindowsTaskTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()
        self.backend.is_admin = lambda: True
        self.ok = (0, "SUCCESS: The scheduled task has been created.", "")

    def test_windows_create_task_argv(self):
        with mock.patch.object(windows_mod, "_run", return_value=self.ok) as run:
            task = self.backend.create_task(
                {"name": "名 字", "type": "daily", "time": "10:30", "command": "echo a b"}
            )
        self.assertEqual(run.call_count, 1)
        argv = run.call_args.args[0]
        # 每个参数独立成项：/SC DAILY、/ST 10:30、/TN 名 字、/TR "echo a b"（中文与空格保留）
        self.assertEqual(
            argv,
            [
                "schtasks",
                "/Create",
                "/TN",
                "名 字",
                "/TR",
                "echo a b",
                "/F",
                "/SC",
                "DAILY",
                "/ST",
                "10:30",
            ],
        )
        for token in ("/SC", "DAILY", "/ST", "10:30", "/TN", "名 字", "/TR", "echo a b"):
            self.assertIn(token, argv)
        self.assertEqual(
            task,
            {
                "id": "win:名 字",
                "name": "名 字",
                "schedule": "daily",
                "command": "echo a b",
                "enabled": True,
                "next_run": None,
                "can_action": True,
                "source": "windows",
            },
        )

        # 单引号 / 双引号 / 中文命令完整保留为独立参数
        with mock.patch.object(windows_mod, "_run", return_value=self.ok) as run:
            self.backend.create_task(
                {
                    "name": "任务 A.B_c-d",
                    "type": "daily",
                    "time": "06:05",
                    "command": "echo 'a b' \"c\" 中文",
                }
            )
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("/TN") + 1], "任务 A.B_c-d")
        self.assertEqual(argv[argv.index("/TR") + 1], "echo 'a b' \"c\" 中文")
        self.assertEqual(argv[argv.index("/ST") + 1], "06:05")
        self.assertNotIn("shell", run.call_args.kwargs)

        # once：/SC ONCE /SD MM/DD/YYYY /ST HH:MM
        with mock.patch.object(windows_mod, "_run", return_value=self.ok) as run:
            self.backend.create_task(
                {
                    "name": "one",
                    "type": "once",
                    "date": "2027-12-31",
                    "time": "08:05",
                    "command": "cmd /c echo hi",
                }
            )
        self.assertEqual(
            run.call_args.args[0],
            [
                "schtasks",
                "/Create",
                "/TN",
                "one",
                "/TR",
                "cmd /c echo hi",
                "/F",
                "/SC",
                "ONCE",
                "/SD",
                "12/31/2027",
                "/ST",
                "08:05",
            ],
        )

        # weekly：Monday=0 → MON，Wednesday=2 → WED，Sunday=6 → SUN
        with mock.patch.object(windows_mod, "_run", return_value=self.ok) as run:
            self.backend.create_task(
                {
                    "name": "wk",
                    "type": "weekly",
                    "time": "09:00",
                    "weekdays": [0, 2, 6],
                    "command": "job.exe",
                }
            )
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("/SC") + 1], "WEEKLY")
        self.assertEqual(argv[argv.index("/D") + 1], "MON,WED,SUN")
        self.assertEqual(argv[argv.index("/ST") + 1], "09:00")

        # boot 忽略 time（无 /ST）；logon
        with mock.patch.object(windows_mod, "_run", return_value=self.ok) as run:
            boot_task = self.backend.create_task(
                {"name": "b", "type": "boot", "time": "10:30", "command": "startup.exe"}
            )
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("/SC") + 1], "ONSTART")
        self.assertNotIn("/ST", argv)
        self.assertEqual(boot_task["schedule"], "boot")

        with mock.patch.object(windows_mod, "_run", return_value=self.ok) as run:
            logon_task = self.backend.create_task(
                {"name": "l", "type": "logon", "command": "logon.exe"}
            )
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("/SC") + 1], "ONLOGON")
        self.assertEqual(logon_task["schedule"], "logon")

        # 非管理员 → NeedsAdmin，且不调用 schtasks
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_run") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.create_task(
                    {"name": "x", "type": "daily", "time": "10:00", "command": "cmd"}
                )
            run.assert_not_called()
        # 校验先于权限检查
        with mock.patch.object(windows_mod, "_run") as run:
            with self.assertRaises(InvalidArg):
                self.backend.create_task({"name": "x", "type": "daily", "command": "cmd"})
            run.assert_not_called()

    def test_windows_create_task_once_locale_retry(self):
        """once：主用 /SD MM/DD/YYYY；若系统日期格式（如 zh-CN/ja-JP 需 YYYY/MM/DD）
        拒绝该日期，则用 YYYY/MM/DD 重试一次。"""
        rejected = (1, "", "错误: 参数值无效: 12/31/2027。")
        accepted = (0, "成功: 成功创建计划任务。", "")
        with mock.patch.object(windows_mod, "_run", side_effect=[rejected, accepted]) as run:
            task = self.backend.create_task(
                {
                    "name": "one",
                    "type": "once",
                    "date": "2027-12-31",
                    "time": "08:05",
                    "command": "cmd /c rem",
                }
            )
        self.assertEqual(run.call_count, 2)
        first = run.call_args_list[0].args[0]
        second = run.call_args_list[1].args[0]
        self.assertEqual(first[first.index("/SD") + 1], "12/31/2027")
        self.assertEqual(second[second.index("/SD") + 1], "2027/12/31")
        self.assertEqual(second[second.index("/ST") + 1], "08:05")
        self.assertEqual(task["id"], "win:one")

        # 权限错误不重试
        denied = (1, "", "ERROR: Access is denied.")
        with mock.patch.object(windows_mod, "_run", return_value=denied) as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.create_task(
                    {
                        "name": "one",
                        "type": "once",
                        "date": "2027-12-31",
                        "time": "08:05",
                        "command": "cmd",
                    }
                )
        self.assertEqual(run.call_count, 1)

        # 非 once 失败不重试
        with mock.patch.object(windows_mod, "_run", return_value=(1, "", "ERROR: invalid argument")) as run:
            with self.assertRaises(InvalidArg):
                self.backend.create_task(
                    {"name": "d", "type": "daily", "time": "10:00", "command": "x"}
                )
        self.assertEqual(run.call_count, 1)

    def test_list_tasks_normalizes(self):
        raw = [
            {
                "Name": "Alpha",
                "State": "Ready",
                "Command": "C:\\a.exe --x",
                "Trigger": "MSFT_TaskBootTrigger",
            },
            {
                "Name": "Beta",
                "State": "Disabled",
                "Command": "b.exe",
                "Trigger": "MSFT_TaskDailyTrigger,MSFT_TaskTimeTrigger",
            },
            {"Name": "With,Comma", "State": "Running", "Command": "", "Trigger": ","},
            {"Name": "", "State": "Ready", "Command": "skip", "Trigger": ""},
        ]
        with mock.patch.object(windows_mod, "_ps_json", return_value=raw) as ps:
            tasks = self.backend.list_tasks()
        self.assertEqual(ps.call_count, 1)
        script = ps.call_args.args[0]
        self.assertIn("Get-ScheduledTask", script)
        self.assertIn("$_.TaskPath -eq '\\'", script)
        self.assertIn("ConvertTo-Json -Compress", script)
        self.assertIn("$ErrorActionPreference", script)  # 通过 _PS_WRITE_ERR 统一错误输出
        self.assertEqual([t["id"] for t in tasks], ["win:Alpha", "win:Beta", "win:With,Comma"])
        by_id = {t["id"]: t for t in tasks}
        for task in tasks:
            self.assertEqual(set(task.keys()), TASK_KEYS)
            self.assertEqual(task["source"], "windows")
            self.assertIsNone(task["next_run"])
            self.assertTrue(task["can_action"])
            self.assertIsInstance(task["enabled"], bool)
        self.assertEqual(by_id["win:Alpha"]["schedule"], "boot")
        self.assertTrue(by_id["win:Alpha"]["enabled"])
        self.assertEqual(by_id["win:Alpha"]["command"], "C:\\a.exe --x")
        self.assertFalse(by_id["win:Beta"]["enabled"])
        self.assertEqual(by_id["win:Beta"]["schedule"], "daily,once")
        self.assertEqual(by_id["win:With,Comma"]["schedule"], "")
        self.assertEqual(by_id["win:With,Comma"]["enabled"], True)

        # 单对象 / 空值
        with mock.patch.object(windows_mod, "_ps_json", return_value=raw[0]):
            self.assertEqual([t["id"] for t in self.backend.list_tasks()], ["win:Alpha"])
        with mock.patch.object(windows_mod, "_ps_json", return_value=None):
            self.assertEqual(self.backend.list_tasks(), [])

    def test_task_action_argv_validation_and_errors(self):
        ok = (0, "SUCCESS", "")
        cases = {
            "enable": ["schtasks", "/Change", "/TN", "Alpha", "/ENABLE"],
            "disable": ["schtasks", "/Change", "/TN", "Alpha", "/DISABLE"],
            "run": ["schtasks", "/Run", "/TN", "Alpha"],
            "delete": ["schtasks", "/Delete", "/TN", "Alpha", "/F"],
        }
        for action, expected in cases.items():
            with mock.patch.object(windows_mod, "_run", return_value=ok) as run:
                self.backend.task_action("win:Alpha", action)
            self.assertEqual(run.call_args.args[0], expected, action)

        with mock.patch.object(windows_mod, "_run", return_value=ok) as run:
            self.backend.task_action("win:名 字 (x)", "run")
        self.assertEqual(run.call_args.args[0], ["schtasks", "/Run", "/TN", "名 字 (x)"])

        # 校验：非法动作 / 非 Windows 任务 id / 空名称
        with mock.patch.object(windows_mod, "_run") as run:
            for action in ("", "start", "RUN", "enable ", None, 1, ["run"]):
                with self.assertRaises(InvalidArg, msg=repr(action)):
                    self.backend.task_action("win:Alpha", action)
            for task_id in (
                "",
                "   ",
                "cron:backup",
                "cron:line:3",
                "timer:x.timer",
                "win:",
                "startup:x.lnk",
                "win:a\rb",
                "win:a\nb",
                "win:/Alpha",
                None,
                123,
            ):
                with self.assertRaises(InvalidArg, msg=repr(task_id)):
                    self.backend.task_action(task_id, "run")
            run.assert_not_called()

        # 错误映射
        with mock.patch.object(
            windows_mod, "_run", return_value=(1, "", "ERROR: Access is denied.")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.task_action("win:Alpha", "run")
        with mock.patch.object(
            windows_mod,
            "_run",
            return_value=(1, "", "ERROR: The system cannot find the file specified."),
        ):
            with self.assertRaises(NotFound):
                self.backend.task_action("win:Alpha", "delete")
        with mock.patch.object(
            windows_mod, "_run", return_value=(1, "", "ERROR: something weird happened")
        ):
            with self.assertRaises(OpsError):
                self.backend.task_action("win:Alpha", "run")

        # 非管理员
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_run") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.task_action("win:Alpha", "run")
            run.assert_not_called()


# ---------------------------------------------------------------------------
# Linux 计划任务
# ---------------------------------------------------------------------------


class LinuxTaskTests(unittest.TestCase):
    def setUp(self):
        self.backend = LinuxBackend()

    def test_list_tasks_parses_blocks_plain_and_timers(self):
        crontab = (
            "SHELL=/bin/bash\n"  # 1
            "# ayane:backup\n"  # 2
            "0 2 * * * /usr/bin/backup.sh\n"  # 3
            "# ayane:paused\n"  # 4
            "#OFF# 30 4 * * * /usr/bin/paused.sh\n"  # 5
            "15 3 * * * /usr/bin/plain --x\n"  # 6
            "@reboot /usr/local/bin/boot.sh\n"  # 7
        )
        timer_out = "UNIT FILE STATE PRESET\nfoo.timer enabled enabled\nbar.timer disabled disabled\n"
        side_effect = [(0, crontab, ""), (0, timer_out, "")]
        with mock.patch.object(linux_mod, "crontab_binary", return_value="/usr/bin/crontab"), mock.patch.object(
            linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl"
        ), mock.patch.object(linux_mod, "systemd_running", return_value=True), mock.patch.object(
            linux_mod, "_run_command", side_effect=side_effect
        ) as run:
            tasks = self.backend.list_tasks()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/crontab", "-l"])
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["/usr/bin/systemctl", "list-unit-files", "--type=timer", "--no-pager", "--no-legend"],
        )
        self.assertEqual(
            [t["id"] for t in tasks],
            [
                "cron:backup",
                "cron:paused",
                "cron:line:6",
                "cron:line:7",
                "timer:foo.timer",
                "timer:bar.timer",
            ],
        )
        by_id = {t["id"]: t for t in tasks}
        for task in tasks:
            self.assertEqual(set(task.keys()), TASK_KEYS)
            self.assertIsInstance(task["enabled"], bool)
            self.assertIsInstance(task["can_action"], bool)
        backup = by_id["cron:backup"]
        self.assertEqual(backup["name"], "backup")
        self.assertEqual(backup["schedule"], "0 2 * * *")
        self.assertEqual(backup["command"], "/usr/bin/backup.sh")
        self.assertTrue(backup["enabled"])
        self.assertTrue(backup["can_action"])
        self.assertEqual(backup["source"], "cron")
        self.assertIsInstance(backup["next_run"], str)
        paused = by_id["cron:paused"]
        self.assertFalse(paused["enabled"])
        self.assertIsNone(paused["next_run"])
        self.assertEqual(paused["command"], "/usr/bin/paused.sh")
        self.assertTrue(paused["can_action"])
        plain = by_id["cron:line:6"]
        self.assertEqual(plain["schedule"], "15 3 * * *")
        self.assertEqual(plain["command"], "/usr/bin/plain --x")
        self.assertFalse(plain["can_action"])
        self.assertTrue(plain["enabled"])
        self.assertEqual(plain["source"], "cron")
        boot = by_id["cron:line:7"]
        self.assertEqual(boot["schedule"], "@reboot")
        self.assertIsNone(boot["next_run"])
        self.assertFalse(boot["can_action"])
        timer = by_id["timer:foo.timer"]
        self.assertEqual(timer["name"], "foo.timer")
        self.assertTrue(timer["enabled"])
        self.assertFalse(timer["can_action"])
        self.assertEqual(timer["source"], "systemd-timer")
        self.assertFalse(by_id["timer:bar.timer"]["enabled"])

    def test_list_tasks_without_crontab_or_systemd(self):
        with mock.patch.object(linux_mod, "crontab_binary", return_value=None), mock.patch.object(
            linux_mod, "systemctl_binary", return_value=None
        ):
            self.assertEqual(self.backend.list_tasks(), [])
        # 无 crontab 命令但 systemd 可用：仍列出 timers
        timer_out = "foo.timer enabled\n"
        with mock.patch.object(linux_mod, "crontab_binary", return_value=None), mock.patch.object(
            linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl"
        ), mock.patch.object(linux_mod, "systemd_running", return_value=True), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, timer_out, "")
        ):
            tasks = self.backend.list_tasks()
        self.assertEqual([t["id"] for t in tasks], ["timer:foo.timer"])
        # systemctl 失败：忽略 timers，不抛异常
        with mock.patch.object(linux_mod, "crontab_binary", return_value=None), mock.patch.object(
            linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl"
        ), mock.patch.object(linux_mod, "systemd_running", return_value=True), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "systemd not running")
        ):
            self.assertEqual(self.backend.list_tasks(), [])

    def test_create_task_writes_crontab(self):
        existing = "SHELL=/bin/bash\n0 1 * * * /usr/bin/other\n"

        def fake_run(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout=existing.encode("utf-8"), stderr=b"")

        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess, "run", side_effect=fake_run
        ) as run:
            task = self.backend.create_task(
                {"name": "备份 任务", "type": "daily", "time": "10:30", "command": "echo a b"}
            )
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["crontab", "-l"])
        write_args = run.call_args_list[1].args[0]
        self.assertEqual(write_args, ["crontab", "-"])
        write_kwargs = run.call_args_list[1].kwargs
        self.assertFalse(write_kwargs.get("shell", False))
        self.assertEqual(
            write_kwargs["input"].decode("utf-8"),
            existing + "# ayane:备份 任务\n30 10 * * * echo a b\n",
        )
        self.assertEqual(
            task,
            {
                "id": "cron:备份 任务",
                "name": "备份 任务",
                "schedule": "30 10 * * *",
                "command": "echo a b",
                "enabled": True,
                "next_run": task["next_run"],
                "can_action": True,
                "source": "cron",
            },
        )
        self.assertIsInstance(task["next_run"], str)

        # 无 crontab（no crontab for <user>）→ 视为空文本
        def fake_empty(args, **kwargs):
            if args == ["crontab", "-l"]:
                return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"no crontab for admin\n")
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess, "run", side_effect=fake_empty
        ) as run:
            weekly_task = self.backend.create_task(
                {
                    "name": "weekly job",
                    "type": "weekly",
                    "time": "08:00",
                    "weekdays": [0, 2],
                    "command": "/usr/bin/job",
                }
            )
        self.assertEqual(
            run.call_args_list[1].kwargs["input"].decode("utf-8"),
            "# ayane:weekly job\n0 8 * * 1,3 /usr/bin/job\n",
        )
        self.assertEqual(weekly_task["schedule"], "0 8 * * 1,3")

        # 命令中的 % 写入 crontab 前转义为 \%；返回的 command 仍为原始字符串
        def fake_percent(args, **kwargs):
            if args == ["crontab", "-l"]:
                return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess, "run", side_effect=fake_percent
        ) as run:
            percent_task = self.backend.create_task(
                {
                    "name": "date job",
                    "type": "daily",
                    "time": "03:00",
                    "command": "date +%F >> /var/log/x",
                }
            )
        self.assertEqual(
            run.call_args_list[1].kwargs["input"].decode("utf-8"),
            "# ayane:date job\n0 3 * * * date +\\%F >> /var/log/x\n",
        )
        self.assertEqual(percent_task["command"], "date +%F >> /var/log/x")

        # logon 在 Linux 不支持 → InvalidArg，且不触碰 crontab
        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess, "run"
        ) as run:
            with self.assertRaises(InvalidArg):
                self.backend.create_task(
                    {"name": "logon job", "type": "logon", "command": "x"}
                )
            run.assert_not_called()

        # 校验失败 → InvalidArg
        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess, "run"
        ) as run:
            with self.assertRaises(InvalidArg):
                self.backend.create_task(
                    {"name": "x", "type": "daily", "time": "25:00", "command": "c"}
                )
            run.assert_not_called()

        # crontab 不可用 → Unsupported
        with mock.patch.object(linux_mod, "crontab_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.create_task(
                    {"name": "x", "type": "daily", "time": "10:00", "command": "c"}
                )

        # crontab -l 失败（非 no crontab）→ OpsError
        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["crontab"], 1, stdout=b"", stderr=b"permission denied"),
        ):
            with self.assertRaises(OpsError):
                self.backend.create_task(
                    {"name": "x", "type": "daily", "time": "10:00", "command": "c"}
                )

        # 写入失败 → OpsError
        def fake_write_fail(args, **kwargs):
            if args == ["crontab", "-l"]:
                return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"crontab: write failed")

        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod.subprocess, "run", side_effect=fake_write_fail
        ):
            with self.assertRaises(OpsError):
                self.backend.create_task(
                    {"name": "x", "type": "daily", "time": "10:00", "command": "c"}
                )

    def test_task_action_enable_disable_delete_run(self):
        crontab = (
            "# ayane:backup\n"
            "0 2 * * * /usr/bin/backup.sh\n"
            "# ayane:paused\n"
            "#OFF# 30 4 * * * /usr/bin/p.sh\n"
            "15 3 * * * /usr/bin/plain\n"
        )

        def patch_env():
            stack = contextlib.ExitStack()
            stack.enter_context(mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"))
            stack.enter_context(mock.patch.object(linux_mod, "_run_command", return_value=(0, crontab, "")))
            stack.enter_context(mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", "")))
            return stack

        # disable backup → 加 #OFF# 前缀
        with patch_env() as stack:
            write = stack.enter_context(
                mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", ""))
            )
            self.backend.task_action("cron:backup", "disable")
        self.assertEqual(
            write.call_args.args,
            (["crontab", "-"], "# ayane:backup\n#OFF# 0 2 * * * /usr/bin/backup.sh\n# ayane:paused\n#OFF# 30 4 * * * /usr/bin/p.sh\n15 3 * * * /usr/bin/plain\n"),
        )

        # enable paused → 去掉 #OFF# 前缀
        with patch_env() as stack:
            write = stack.enter_context(
                mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", ""))
            )
            self.backend.task_action("cron:paused", "enable")
        self.assertEqual(
            write.call_args.args,
            (["crontab", "-"], "# ayane:backup\n0 2 * * * /usr/bin/backup.sh\n# ayane:paused\n30 4 * * * /usr/bin/p.sh\n15 3 * * * /usr/bin/plain\n"),
        )

        # delete backup → 整个块移除
        with patch_env() as stack:
            write = stack.enter_context(
                mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", ""))
            )
            self.backend.task_action("cron:backup", "delete")
        self.assertEqual(
            write.call_args.args,
            (["crontab", "-"], "# ayane:paused\n#OFF# 30 4 * * * /usr/bin/p.sh\n15 3 * * * /usr/bin/plain\n"),
        )

        # run：/bin/sh -c <command> + Popen（shell=False，非阻塞，与 cron 的 shell 语义一致）
        with patch_env() as stack:
            popen = stack.enter_context(mock.patch.object(linux_mod.subprocess, "Popen"))
            self.backend.task_action("cron:backup", "run")
        self.assertEqual(popen.call_args.args[0], ["/bin/sh", "-c", "/usr/bin/backup.sh"])
        run_kwargs = popen.call_args.kwargs
        self.assertIs(run_kwargs.get("shell"), False)
        self.assertIs(run_kwargs.get("start_new_session"), True)
        self.assertIs(run_kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertIs(run_kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertIs(run_kwargs.get("stderr"), subprocess.DEVNULL)

        # 已停用的任务也可手动运行
        with patch_env() as stack:
            popen = stack.enter_context(mock.patch.object(linux_mod.subprocess, "Popen"))
            self.backend.task_action("cron:paused", "run")
        self.assertEqual(popen.call_args.args[0], ["/bin/sh", "-c", "/usr/bin/p.sh"])

        # shell 语法（重定向 / && / 管道 / 未闭合引号）原样交给 /bin/sh -c，不预先 shlex 拆分
        shell_cron = "# ayane:shell\n0 2 * * * echo hi > /tmp/x && echo \"unclosed | cat\n"
        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, shell_cron, "")
        ), mock.patch.object(linux_mod.subprocess, "Popen") as popen:
            self.backend.task_action("cron:shell", "run")
        self.assertEqual(
            popen.call_args.args[0],
            ["/bin/sh", "-c", 'echo hi > /tmp/x && echo "unclosed | cat'],
        )

        # crontab 中以 \% 转义的 % 在 run 前还原（与 cron 执行时一致）
        percent_cron = "# ayane:date job\n0 3 * * * date +\\%F > /tmp/d.txt\n"
        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, percent_cron, "")
        ), mock.patch.object(linux_mod.subprocess, "Popen") as popen:
            self.backend.task_action("cron:date job", "run")
        self.assertEqual(
            popen.call_args.args[0],
            ["/bin/sh", "-c", "date +%F > /tmp/d.txt"],
        )

        # enable/disable 重写块体时保留 % 转义
        percent_disabled = "# ayane:pct\n#OFF# 0 3 * * * date +\\%F\n"
        with mock.patch.object(linux_mod, "crontab_binary", return_value="crontab"), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, percent_disabled, "")
        ), mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", "")) as write:
            self.backend.task_action("cron:pct", "enable")
        self.assertEqual(
            write.call_args.args,
            (["crontab", "-"], "# ayane:pct\n0 3 * * * date +\\%F\n"),
        )

        # Popen 启动失败 → OpsError
        with patch_env() as stack:
            stack.enter_context(
                mock.patch.object(linux_mod.subprocess, "Popen", side_effect=FileNotFoundError("nope"))
            )
            with self.assertRaises(OpsError):
                self.backend.task_action("cron:backup", "run")

        # 缺失的 ayane 任务 → NotFound
        with patch_env() as stack:
            stack.enter_context(
                mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", ""))
            )
            for action in ("enable", "disable", "delete", "run"):
                with self.assertRaises(NotFound, msg=action):
                    self.backend.task_action("cron:ghost", action)

        # 不可操作 / 未知 id 与非法动作 → InvalidArg（不写 crontab）
        with patch_env() as stack:
            write = stack.enter_context(
                mock.patch.object(linux_mod, "_run_command_input", return_value=(0, "", ""))
            )
            for action in ("", "start", "RUN", None, 1):
                with self.assertRaises(InvalidArg, msg=repr(action)):
                    self.backend.task_action("cron:backup", action)
            for task_id in ("cron:line:5", "timer:x.timer", "win:Alpha", "bogus", "cron:", "", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(task_id)):
                    self.backend.task_action(task_id, "delete")
            write.assert_not_called()

        # crontab 不可用 → Unsupported
        with mock.patch.object(linux_mod, "crontab_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.task_action("cron:backup", "delete")


# ---------------------------------------------------------------------------
# Linux 启动项
# ---------------------------------------------------------------------------


class LinuxStartupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-startup-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.autostart = self.root / "autostart"
        self.autostart.mkdir()
        (self.autostart / "notes.desktop").write_text(
            "[Desktop Entry]\nType=Application\nName=便签\nExec=/usr/bin/note --hidden\n",
            encoding="utf-8",
        )
        (self.autostart / "hidden.desktop").write_text(
            "[Desktop Entry]\nName=Hidden\nExec=/bin/true\nHidden=true\n",
            encoding="utf-8",
        )
        (self.autostart / "notdesktop.txt").write_text("x", encoding="utf-8")
        self.rc_local = self.root / "rc.local"
        self.rc_local.write_text(
            "#!/bin/sh -e\n# comment\n/usr/local/bin/rc1 --flag\nexit 0\n",
            encoding="utf-8",
        )
        self.backend = LinuxBackend()
        for patcher in (
            mock.patch.object(linux_mod, "AUTOSTART_DIR", str(self.autostart)),
            mock.patch.object(linux_mod, "RC_LOCAL_PATH", str(self.rc_local)),
            mock.patch.object(linux_mod, "systemctl_binary", return_value="/usr/bin/systemctl"),
            mock.patch.object(linux_mod, "systemd_running", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_list_startup_aggregates_sources(self):
        unit_out = "UNIT FILE STATE PRESET\nnginx.service enabled enabled\nssh.service enabled enabled\n"
        with mock.patch.object(linux_mod, "_run_command", return_value=(0, unit_out, "")) as run:
            items = self.backend.list_startup()
        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/systemctl",
                "list-unit-files",
                "--type=service",
                "--state=enabled",
                "--no-pager",
                "--no-legend",
            ],
        )
        by_id = {item["id"]: item for item in items}
        self.assertEqual(len(by_id), len(items))
        for item in items:
            self.assertEqual(set(item.keys()), STARTUP_KEYS)
            self.assertIsInstance(item["enabled"], bool)
            self.assertIsInstance(item["can_toggle"], bool)
        self.assertEqual(
            by_id["systemd:nginx.service"],
            {
                "id": "systemd:nginx.service",
                "name": "nginx.service",
                "command": "",
                "source": "systemd",
                "enabled": True,
                "can_toggle": True,
            },
        )
        notes = by_id["autostart:notes.desktop"]
        self.assertEqual(notes["name"], "便签")
        self.assertEqual(notes["command"], "/usr/bin/note --hidden")
        self.assertEqual(notes["source"], "autostart")
        self.assertTrue(notes["enabled"])
        self.assertFalse(notes["can_toggle"])
        hidden = by_id["autostart:hidden.desktop"]
        self.assertFalse(hidden["enabled"])
        self.assertFalse(hidden["can_toggle"])
        self.assertNotIn("autostart:notdesktop.txt", by_id)
        rc = by_id["rc.local"]
        self.assertEqual(rc["source"], "rc.local")
        self.assertIn("/usr/local/bin/rc1 --flag", rc["command"])
        self.assertNotIn("exit 0", rc["command"])
        self.assertNotIn("# comment", rc["command"])
        self.assertFalse(rc["can_toggle"])
        self.assertTrue(rc["enabled"])

        # systemctl 缺失：仍返回 autostart + rc.local
        with mock.patch.object(linux_mod, "systemctl_binary", return_value=None):
            items2 = self.backend.list_startup()
        ids2 = {item["id"] for item in items2}
        self.assertNotIn("systemd:nginx.service", ids2)
        self.assertIn("autostart:notes.desktop", ids2)
        self.assertIn("rc.local", ids2)

        # systemctl 失败：跳过 systemd 部分，不抛异常
        with mock.patch.object(linux_mod, "_run_command", return_value=(1, "", "failed")):
            ids3 = {item["id"] for item in self.backend.list_startup()}
        self.assertNotIn("systemd:nginx.service", ids3)
        self.assertIn("rc.local", ids3)

        # 目录/文件缺失：对应来源为空
        with mock.patch.object(linux_mod, "AUTOSTART_DIR", str(self.root / "missing-dir")), mock.patch.object(
            linux_mod, "RC_LOCAL_PATH", str(self.root / "missing-rc")
        ), mock.patch.object(linux_mod, "systemctl_binary", return_value=None):
            self.assertEqual(self.backend.list_startup(), [])

    def test_startup_toggle_systemd(self):
        self.backend.is_admin = lambda: True
        with mock.patch.object(linux_mod, "_run_command", return_value=(0, "", "")) as run:
            self.backend.startup_toggle("systemd:nginx.service", False)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/systemctl", "disable", "nginx.service"])
            self.backend.startup_toggle("systemd:nginx.service", True)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/systemctl", "enable", "nginx.service"])

        # 非 root → NeedsAdmin，不执行 systemctl
        self.backend.is_admin = lambda: False
        with mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.startup_toggle("systemd:nginx.service", False)
            run.assert_not_called()

        # 非法 id / 非 bool enable → InvalidArg，不执行
        with mock.patch.object(linux_mod, "_run_command") as run:
            for item_id in (
                "autostart:notes.desktop",
                "rc.local",
                "systemd:",
                "systemd:-x",
                "systemd:a\nb",
                "systemd:not-a-service",
                "run:hkcu:OneDrive",
                "startup:foo.lnk",
                "",
                None,
                123,
            ):
                with self.assertRaises(InvalidArg, msg=repr(item_id)):
                    self.backend.startup_toggle(item_id, False)
            for enable in ("false", 0, 1, None, []):
                with self.assertRaises(InvalidArg, msg=repr(enable)):
                    self.backend.startup_toggle("systemd:nginx.service", enable)
            run.assert_not_called()

        # systemd 不可用 → Unsupported
        self.backend.is_admin = lambda: True
        with mock.patch.object(linux_mod, "systemctl_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.startup_toggle("systemd:nginx.service", False)


# ---------------------------------------------------------------------------
# Linux 用户与组
# ---------------------------------------------------------------------------


class LinuxUserTests(unittest.TestCase):
    def setUp(self):
        self.backend = LinuxBackend()
        self.backend.current_user = lambda: "alice"
        self.backend.is_admin = lambda: True

    def _patches(self, pwd_entries=None, grp_entries=None):
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch.object(
                linux_mod, "_list_pwd_entries", return_value=PWD_ENTRIES if pwd_entries is None else pwd_entries
            )
        )
        stack.enter_context(
            mock.patch.object(
                linux_mod, "_list_grp_entries", return_value=GRP_ENTRIES if grp_entries is None else grp_entries
            )
        )
        return stack

    def test_list_users_and_groups(self):
        with self._patches():
            users = self.backend.list_users()
            groups = self.backend.list_groups()
        by_name = {u["username"]: u for u in users}
        self.assertEqual(
            [u["username"] for u in users],
            ["root", "toor", "daemon", "alice", "bob", "carol", "erin"],
        )
        for user in users:
            self.assertEqual(set(user.keys()), USER_KEYS)
            self.assertIsInstance(user["uid"], int)
            self.assertIsInstance(user["groups"], list)
            self.assertIsInstance(user["disabled"], bool)
            self.assertIsInstance(user["admin"], bool)
        # root：uid 0 → admin，未禁用
        self.assertTrue(by_name["root"]["admin"])
        self.assertFalse(by_name["root"]["disabled"])
        self.assertEqual(by_name["root"]["groups"], ["root"])
        self.assertEqual(by_name["root"]["home"], "/root")
        self.assertEqual(by_name["root"]["shell"], "/bin/bash")
        self.assertEqual(by_name["root"]["description"], "root")
        # daemon：nologin → disabled；无对应组记录 → groups 为空
        self.assertTrue(by_name["daemon"]["disabled"])
        self.assertFalse(by_name["daemon"]["admin"])
        self.assertEqual(by_name["daemon"]["groups"], [])
        # alice：sudo 成员 → admin；组含主组 alice + sudo
        self.assertTrue(by_name["alice"]["admin"])
        self.assertFalse(by_name["alice"]["disabled"])
        self.assertEqual(by_name["alice"]["groups"], ["alice", "sudo"])
        self.assertEqual(by_name["alice"]["uid"], 1000)
        # bob：/bin/false → disabled；主组 gid 1000 → alice
        self.assertTrue(by_name["bob"]["disabled"])
        self.assertFalse(by_name["bob"]["admin"])
        self.assertEqual(by_name["bob"]["groups"], ["alice"])
        self.assertEqual(by_name["bob"]["description"], "")
        # carol：仅 adm 成员（adm 只授予日志读取）→ 不是管理员
        self.assertFalse(by_name["carol"]["admin"])
        self.assertEqual(by_name["carol"]["groups"], ["adm", "carol"])
        # erin：wheel 成员 → admin
        self.assertTrue(by_name["erin"]["admin"])
        self.assertFalse(by_name["erin"]["disabled"])
        self.assertEqual(by_name["erin"]["groups"], ["erin", "wheel"])
        self.assertEqual(by_name["erin"]["uid"], 1003)

        # 组列表
        self.assertEqual(
            [g["name"] for g in groups],
            ["adm", "alice", "carol", "erin", "root", "sudo", "wheel"],
        )
        for group in groups:
            self.assertEqual(set(group.keys()), GROUP_KEYS)
            self.assertIsInstance(group["gid"], int)
            self.assertIsInstance(group["members"], list)
        by_group = {g["name"]: g for g in groups}
        self.assertEqual(by_group["sudo"], {"name": "sudo", "gid": 27, "members": ["alice"]})
        self.assertEqual(by_group["alice"]["members"], ["alice", "bob"])
        self.assertEqual(by_group["root"]["members"], [])
        self.assertEqual(by_group["wheel"], {"name": "wheel", "gid": 10, "members": ["erin"]})

    def test_delete_refuses_system_users(self):
        # Linux：拒绝删除 root / 任意 uid 0 / 当前用户（即使管理员）
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, "", "")
        ) as run:
            for username in ("root", "toor", "alice"):
                with self.assertRaises(InvalidArg, msg=username):
                    self.backend.delete_user(username)
            run.assert_not_called()
            self.backend.delete_user("bob")
            self.assertEqual(run.call_args.args[0], ["userdel", "-r", "bob"])
            run.reset_mock()
            with self.assertRaises(NotFound):
                self.backend.delete_user("ghost")
            run.assert_not_called()

        # 非法用户名 → InvalidArg
        with mock.patch.object(linux_mod, "_run_command") as run:
            for username in ("", "  ", "Bad", "bad name", "a/b", "a\nb", "bob\n", "bob\r", "bob\x00", "a" * 33, None, 123):
                with self.assertRaises(InvalidArg, msg=repr(username)):
                    self.backend.delete_user(username)
            run.assert_not_called()

        # 非 root → NeedsAdmin（普通用户）
        self.backend.is_admin = lambda: False
        with self._patches(), mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.delete_user("bob")
            run.assert_not_called()
        # 保护检查先于权限检查：非 root 删 root/自己仍为 InvalidArg
        with self._patches(), mock.patch.object(linux_mod, "_run_command") as run:
            for username in ("root", "alice"):
                with self.assertRaises(InvalidArg, msg=username):
                    self.backend.delete_user(username)
            run.assert_not_called()

        # 错误映射
        self.backend.is_admin = lambda: True
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "userdel: user bob is currently used by process 1")
        ):
            with self.assertRaises(OpsError):
                self.backend.delete_user("bob")
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "userdel: Permission denied.")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.delete_user("bob")

        # 锁 root / uid 0 / 自己 → InvalidArg
        with self._patches(), mock.patch.object(linux_mod, "_run_command") as run:
            for username in ("root", "toor", "alice"):
                with self.assertRaises(InvalidArg, msg=username):
                    self.backend.user_action(username, "lock")
            run.assert_not_called()

    def test_user_action_validation_and_commands(self):
        with self._patches(), mock.patch.object(linux_mod, "_run_command", return_value=(0, "", "")) as run, mock.patch.object(
            linux_mod, "_run_command_input", return_value=(0, "", "")
        ) as run_in:
            # 非法动作
            for action in ("", "promote", "LOCK", "delete", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(action)):
                    self.backend.user_action("bob", action)
            # 非法用户名
            for username in ("", "Bad", "bad name", "a/b", "a\nb", "bob\n", "bob\r", "bob\x00", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(username)):
                    self.backend.user_action(username, "lock")
            # 短密码 / 非法密码
            for password in (
                "short",
                "1234567",
                "",
                None,
                12345678,
                "1234567\n",
                "secret\npass",
                "secret-pass\x00",
                "a" * 1025,
            ):
                with self.assertRaises(InvalidArg, msg=repr(password)):
                    self.backend.user_action("bob", "set_password", password)
            # 非法组名（含尾部换行 / 内部换行等控制字符）
            for action in ("add_group", "remove_group"):
                for value in (None, "", "   ", "Bad Group", "UPPER", "1abc", "a;b", "sudo\n", "a\nb", "sudo\r", "sudo\x00", "a" * 33, 123):
                    with self.assertRaises(InvalidArg, msg=(action, repr(value))):
                        self.backend.user_action("bob", action, value)
            run.assert_not_called()
            run_in.assert_not_called()

            # 合法动作
            self.backend.user_action("bob", "lock")
            self.assertEqual(run.call_args.args[0], ["usermod", "-L", "bob"])
            run.reset_mock()
            self.backend.user_action("bob", "unlock")
            self.assertEqual(run.call_args.args[0], ["usermod", "-U", "bob"])
            run.reset_mock()
            self.backend.user_action("bob", "add_group", "sudo")
            self.assertEqual(run.call_args.args[0], ["usermod", "-aG", "sudo", "bob"])
            run.reset_mock()
            self.backend.user_action("bob", "remove_group", "sudo")
            self.assertEqual(run.call_args.args[0], ["gpasswd", "-d", "bob", "sudo"])
            run.reset_mock()
            # 恰好 8 位密码合法；经 chpasswd stdin 传递
            self.backend.user_action("bob", "set_password", "12345678")
            self.assertEqual(run_in.call_args.args, (["chpasswd"], "bob:12345678\n"))
            run.assert_not_called()

            # 不存在的用户 → NotFound
            with self.assertRaises(NotFound):
                self.backend.user_action("ghost", "lock")

        # 非 root → NeedsAdmin（合法参数）
        self.backend.is_admin = lambda: False
        with self._patches(), mock.patch.object(linux_mod, "_run_command") as run, mock.patch.object(
            linux_mod, "_run_command_input"
        ) as run_in:
            for action, value in (
                ("lock", None),
                ("unlock", None),
                ("set_password", "secret-pass-1"),
                ("add_group", "sudo"),
                ("remove_group", "sudo"),
            ):
                with self.assertRaises(NeedsAdmin, msg=action):
                    self.backend.user_action("bob", action, value)
            run.assert_not_called()
            run_in.assert_not_called()

        # 错误映射
        self.backend.is_admin = lambda: True
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "usermod: user 'ghost' does not exist")
        ):
            with self.assertRaises(NotFound):
                self.backend.user_action("bob", "lock")
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "usermod: Permission denied.")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.user_action("bob", "unlock")
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "some unexpected failure")
        ):
            with self.assertRaises(OpsError):
                self.backend.user_action("bob", "lock")
        with self._patches(), mock.patch.object(
            linux_mod, "_run_command_input", return_value=(1, "", "chpasswd: line 1: invalid password")
        ):
            with self.assertRaises(OpsError):
                self.backend.user_action("bob", "set_password", "secret-pass-1")

    def test_create_user_linux(self):
        created_pwd = {
            "username": "dave",
            "uid": 1004,
            "gid": 1004,
            "description": "Dave 说明",
            "home": "/home/dave",
            "shell": "/bin/bash",
        }
        pwd_after = PWD_ENTRIES + [created_pwd]
        grp_after = GRP_ENTRIES + [{"name": "dave", "gid": 1004, "members": []}]

        def fake_pwd():
            return pwd_after if fake_pwd.created else PWD_ENTRIES

        fake_pwd.created = False

        def fake_run(args, **kwargs):
            if args[0] == "useradd":
                fake_pwd.created = True
            return (0, "", "")

        # 普通用户
        with mock.patch.object(linux_mod, "_list_pwd_entries", side_effect=fake_pwd), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=grp_after
        ), mock.patch.object(linux_mod, "_run_command", side_effect=fake_run) as run, mock.patch.object(
            linux_mod, "_run_command_input", return_value=(0, "", "")
        ) as run_in:
            user = self.backend.create_user("dave", "secret-pass-1", admin=False, description=" Dave 说明 ")
        self.assertEqual(run.call_args.args[0], ["useradd", "-m", "-s", "/bin/bash", "-c", "Dave 说明", "dave"])
        self.assertEqual(run_in.call_args.args, (["chpasswd"], "dave:secret-pass-1\n"))
        self.assertEqual(user["username"], "dave")
        self.assertEqual(set(user.keys()), USER_KEYS)
        self.assertEqual(user["uid"], 1004)
        self.assertFalse(user["admin"])
        self.assertFalse(user["disabled"])
        self.assertEqual(user["groups"], ["dave"])
        self.assertEqual(user["description"], "Dave 说明")

        # 管理员：-G sudo；不带 description 时不传 -c
        fake_pwd.created = False
        with mock.patch.object(linux_mod, "_list_pwd_entries", side_effect=fake_pwd), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=grp_after
        ), mock.patch.object(linux_mod, "_run_command", side_effect=fake_run) as run, mock.patch.object(
            linux_mod, "_run_command_input", return_value=(0, "", "")
        ):
            user2 = self.backend.create_user("dave", "secret-pass-1", admin=True)
        self.assertEqual(run.call_args.args[0], ["useradd", "-m", "-s", "/bin/bash", "-G", "sudo", "dave"])
        self.assertTrue(user2["admin"])

        # 已存在用户 → err.exists（409）
        with mock.patch.object(linux_mod, "_list_pwd_entries", return_value=pwd_after), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=grp_after
        ), mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(InvalidArg) as ctx:
                self.backend.create_user("alice", "secret-pass-1")
            self.assertEqual(ctx.exception.code, "err.exists")
            run.assert_not_called()

        # 校验
        with mock.patch.object(linux_mod, "_list_pwd_entries", return_value=PWD_ENTRIES), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=GRP_ENTRIES
        ), mock.patch.object(linux_mod, "_run_command") as run:
            for username, password, admin, desc in (
                ("Bad", "secret-pass-1", False, ""),
                ("a" * 33, "secret-pass-1", False, ""),
                ("dave", "short", False, ""),
                ("dave", "secret-pass-1", "yes", ""),
                ("dave", "secret-pass-1", 1, ""),
                ("dave", "secret-pass-1", False, 123),
                ("dave", "secret-pass-1", False, "a:b"),
                ("dave", "secret-pass-1", False, "a\nb"),
                ("dave", "secret-pass-1", False, "x" * 257),
            ):
                with self.assertRaises(InvalidArg, msg=repr((username, password, admin, desc))):
                    self.backend.create_user(username, password, admin=admin, description=desc)
            run.assert_not_called()

        # 非 root → NeedsAdmin
        self.backend.is_admin = lambda: False
        with mock.patch.object(linux_mod, "_list_pwd_entries", return_value=PWD_ENTRIES), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=GRP_ENTRIES
        ), mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.create_user("dave", "secret-pass-1")
            run.assert_not_called()
        self.backend.is_admin = lambda: True

        # useradd 失败（已存在/权限/其他）
        with mock.patch.object(linux_mod, "_list_pwd_entries", return_value=PWD_ENTRIES), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=GRP_ENTRIES
        ), mock.patch.object(
            linux_mod, "_run_command", return_value=(9, "", "useradd: user 'dave' already exists")
        ):
            with self.assertRaises(InvalidArg) as ctx:
                self.backend.create_user("dave", "secret-pass-1")
            self.assertEqual(ctx.exception.code, "err.exists")
        with mock.patch.object(linux_mod, "_list_pwd_entries", return_value=PWD_ENTRIES), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=GRP_ENTRIES
        ), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "useradd: Permission denied.")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.create_user("dave", "secret-pass-1")
        with mock.patch.object(linux_mod, "_list_pwd_entries", return_value=PWD_ENTRIES), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=GRP_ENTRIES
        ), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "useradd: something broke")
        ):
            with self.assertRaises(OpsError):
                self.backend.create_user("dave", "secret-pass-1")

        # chpasswd 失败：回滚 userdel 并抛 OpsError
        fake_pwd.created = False
        with mock.patch.object(linux_mod, "_list_pwd_entries", side_effect=fake_pwd), mock.patch.object(
            linux_mod, "_list_grp_entries", return_value=grp_after
        ), mock.patch.object(linux_mod, "_run_command", side_effect=fake_run) as run, mock.patch.object(
            linux_mod, "_run_command_input", return_value=(1, "", "chpasswd: authentication token manipulation error")
        ):
            with self.assertRaises(OpsError):
                self.backend.create_user("dave", "secret-pass-1")
        self.assertEqual(run.call_args_list[-1].args[0], ["userdel", "dave"])


# ---------------------------------------------------------------------------
# Windows 用户与组
# ---------------------------------------------------------------------------


class WindowsUserTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()
        self.backend.is_admin = lambda: True
        self.backend.current_user = lambda: "alice"
        self.backend._computer_name = lambda: "HOST"

    def test_list_users_and_groups_normalize(self):
        users_raw = [
            {"Name": "alice", "Enabled": True, "Description": "Admin"},
            {"Name": "Guest", "Enabled": False, "Description": "来宾"},
            {"Name": "bob", "Enabled": True, "Description": ""},
        ]
        groups_raw = [
            {"Name": "Users", "Members": ["HOST\\alice", "HOST\\Guest", "HOST\\bob", "NT AUTHORITY\\Authenticated Users"]},
            {"Name": "Administrators", "Members": ["HOST\\alice", "NT AUTHORITY\\SYSTEM"]},
            {"Name": "Empty Group", "Members": []},
        ]
        with mock.patch.object(windows_mod, "_ps_json", side_effect=[users_raw, groups_raw]) as ps:
            users = self.backend.list_users()
        self.assertEqual(ps.call_count, 2)
        self.assertIn("Get-LocalUser", ps.call_args_list[0].args[0])
        self.assertIn("Get-LocalGroup", ps.call_args_list[1].args[0])
        self.assertIn("Get-LocalGroupMember", ps.call_args_list[1].args[0])
        by_name = {u["username"]: u for u in users}
        self.assertEqual([u["username"] for u in users], ["alice", "bob", "Guest"])
        for user in users:
            self.assertEqual(set(user.keys()), USER_KEYS)
            self.assertIsNone(user["uid"])
            self.assertEqual(user["home"], "")
            self.assertEqual(user["shell"], "")
            self.assertIsInstance(user["groups"], list)
            self.assertIsInstance(user["disabled"], bool)
            self.assertIsInstance(user["admin"], bool)
        alice = by_name["alice"]
        self.assertTrue(alice["admin"])
        self.assertFalse(alice["disabled"])
        self.assertEqual(alice["groups"], ["Administrators", "Users"])
        self.assertEqual(alice["description"], "Admin")
        self.assertTrue(by_name["Guest"]["disabled"])
        self.assertFalse(by_name["Guest"]["admin"])
        self.assertEqual(by_name["Guest"]["groups"], ["Users"])
        # 大小写不敏感匹配成员
        self.assertFalse(by_name["bob"]["admin"])
        self.assertEqual(by_name["bob"]["groups"], ["Users"])

        # 单独组列表：复用 list_users 刚取得的组缓存（不再执行 PowerShell）；
        # 成员中的本机域前缀被去掉，非本机主体保持原样。
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            groups = self.backend.list_groups()
        ps.assert_not_called()
        self.assertEqual(
            [g["name"] for g in groups],
            ["Administrators", "Empty Group", "Users"],
        )
        by_group = {g["name"]: g for g in groups}
        for group in groups:
            self.assertEqual(set(group.keys()), GROUP_KEYS)
            self.assertIsNone(group["gid"])
            self.assertIsInstance(group["members"], list)
        self.assertEqual(by_group["Administrators"]["members"], ["alice", "NT AUTHORITY\\SYSTEM"])
        self.assertEqual(by_group["Empty Group"]["members"], [])
        self.assertEqual(
            by_group["Users"]["members"],
            ["alice", "Guest", "bob", "NT AUTHORITY\\Authenticated Users"],
        )

        # 单个对象与空值（新实例避免命中上面已填充的 groups 缓存）
        single = WindowsBackend()
        single._computer_name = lambda: "HOST"
        with mock.patch.object(windows_mod, "_ps_json", side_effect=[users_raw[0], groups_raw]):
            self.assertEqual([u["username"] for u in single.list_users()], ["alice"])
        empty = WindowsBackend()
        empty._computer_name = lambda: "HOST"
        with mock.patch.object(windows_mod, "_ps_json", return_value=None):
            self.assertEqual(empty.list_users(), [])
            self.assertEqual(empty.list_groups(), [])

        # 访问被拒 → NeedsAdmin
        fresh = WindowsBackend()
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|UnauthorizedAccessException|x|Access is denied")
        ):
            with self.assertRaises(NeedsAdmin):
                fresh.list_users()

    def test_local_groups_cache_shared_between_list_users_and_list_groups(self):
        """list_users() + list_groups() 在 TTL 内只执行一次组/成员 PowerShell 查询。"""
        backend = WindowsBackend()
        backend._computer_name = lambda: "HOST"
        now = [100.0]
        backend._groups_clock = lambda: now[0]
        users_raw = [{"Name": "alice", "Enabled": True, "Description": ""}]
        groups_raw = [{"Name": "Administrators", "Members": ["HOST\\alice"]}]
        with mock.patch.object(
            windows_mod,
            "_ps_json",
            side_effect=[users_raw, groups_raw, groups_raw, users_raw],
        ) as ps:
            users = backend.list_users()
            self.assertEqual(ps.call_count, 2)
            self.assertEqual(ps.call_args_list[0].args[0], windows_mod._PS_LOCAL_USERS)
            self.assertEqual(ps.call_args_list[1].args[0], windows_mod._PS_LOCAL_GROUPS)
            self.assertTrue(users[0]["admin"])
            # 紧随其后的 list_groups 命中缓存：不再启动 PowerShell
            groups = backend.list_groups()
            self.assertEqual(ps.call_count, 2)
            self.assertEqual(groups[0]["name"], "Administrators")
            self.assertEqual(groups[0]["members"], ["alice"])
            # TTL 内（3s < 4s）仍命中缓存
            now[0] = 103.0
            backend.list_groups()
            self.assertEqual(ps.call_count, 2)
            # 超过 TTL（4.5s ≥ 4s）后重新执行组查询
            now[0] = 104.5
            backend.list_groups()
            self.assertEqual(ps.call_count, 3)
            self.assertEqual(ps.call_args.args[0], windows_mod._PS_LOCAL_GROUPS)
            # 再次 list_users：用户脚本重查，组查询命中刚刷新的缓存
            backend.list_users()
            self.assertEqual(ps.call_count, 4)
            self.assertEqual(ps.call_args.args[0], windows_mod._PS_LOCAL_USERS)

    def test_create_user_script_and_validation(self):
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            user = self.backend.create_user(
                "bob", "secret-pass-1", admin=True, description="测试 'user'"
            )
        self.assertEqual(ps.call_count, 1)
        script = ps.call_args.args[0]
        self.assertIn("$ErrorActionPreference='Stop'", script)
        self.assertIn(
            "New-LocalUser -Name 'bob' -Password (ConvertTo-SecureString 'secret-pass-1' -AsPlainText -Force)",
            script,
        )
        self.assertIn("-Description '测试 ''user'''", script)
        self.assertIn("Add-LocalGroupMember -Group 'Administrators' -Member 'bob'", script)
        self.assertIn("Remove-LocalUser -Name 'bob' -ErrorAction SilentlyContinue", script)
        self.assertEqual(
            user,
            {
                "username": "bob",
                "uid": None,
                "groups": ["Administrators"],
                "home": "",
                "shell": "",
                "description": "测试 'user'",
                "disabled": False,
                "admin": True,
            },
        )

        # 普通用户：无 Add-LocalGroupMember、无 Description
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            user2 = self.backend.create_user("carol", "secret-pass-2")
        script2 = ps.call_args.args[0]
        self.assertIn(
            "New-LocalUser -Name 'carol' -Password (ConvertTo-SecureString 'secret-pass-2' -AsPlainText -Force)",
            script2,
        )
        self.assertNotIn("Add-LocalGroupMember", script2)
        self.assertNotIn("-Description", script2)
        self.assertEqual(user2["admin"], False)
        self.assertEqual(user2["groups"], [])
        self.assertEqual(user2["description"], "")

        # 单引号转义
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            self.backend.create_user("dave", "pa'ss-word-1")
        self.assertIn("ConvertTo-SecureString 'pa''ss-word-1' -AsPlainText -Force", ps.call_args.args[0])

        # 校验失败不调用 PowerShell
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            for username, password, admin, desc in (
                ("", "secret-pass-1", False, ""),
                ("bad/name", "secret-pass-1", False, ""),
                ("bad\\name", "secret-pass-1", False, ""),
                ("bad:name", "secret-pass-1", False, ""),
                ("bad*name", "secret-pass-1", False, ""),
                ("bad?name", "secret-pass-1", False, ""),
                ('bad"name', "secret-pass-1", False, ""),
                ("bad<name", "secret-pass-1", False, ""),
                ("bad>name", "secret-pass-1", False, ""),
                ("bad|name", "secret-pass-1", False, ""),
                ("bob.", "secret-pass-1", False, ""),
                ("x" * 33, "secret-pass-1", False, ""),
                ("bob\n", "secret-pass-1", False, ""),
                (123, "secret-pass-1", False, ""),
                ("bob", "short", False, ""),
                ("bob", None, False, ""),
                ("bob", "secret-pass-1", "yes", ""),
                ("bob", "secret-pass-1", 1, ""),
                ("bob", "secret-pass-1", False, 123),
                ("bob", "secret-pass-1", False, "a\nb"),
                ("bob", "secret-pass-1", False, "x" * 257),
            ):
                with self.assertRaises(InvalidArg, msg=repr((username, password, admin, desc))):
                    self.backend.create_user(username, password, admin=admin, description=desc)
            ps.assert_not_called()

        # 非管理员 → NeedsAdmin
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            with self.assertRaises(NeedsAdmin):
                self.backend.create_user("bob", "secret-pass-1")
            ps.assert_not_called()

    def test_create_user_error_mapping(self):
        self.backend.is_admin = lambda: True
        cases = [
            ("ERR|UnauthorizedAccessException|x|Access is denied", NeedsAdmin, None),
            (
                "ERR|Microsoft.PowerShell.Commands.UserExistsException|UserExists|A local user named bob already exists.",
                InvalidArg,
                "err.exists",
            ),
            (
                "ERR|Microsoft.PowerShell.Commands.InvalidPasswordException|InvalidPassword|The password does not meet the password policy requirements.",
                InvalidArg,
                "err.invalid_arg",
            ),
            ("ERR|System.Exception|Unknown|something broke", OpsError, None),
        ]
        for message, exc_type, code in cases:
            with mock.patch.object(windows_mod, "_ps_json", side_effect=OpsError(message)):
                with self.assertRaises(exc_type, msg=message) as ctx:
                    self.backend.create_user("bob", "secret-pass-1")
            if code:
                self.assertEqual(ctx.exception.code, code, message)
        # 中文错误文案同样识别
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|Exception|x|本地用户 bob 已存在。")
        ):
            with self.assertRaises(InvalidArg) as ctx:
                self.backend.create_user("bob", "secret-pass-1")
            self.assertEqual(ctx.exception.code, "err.exists")
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|Exception|x|密码不满足密码策略的要求。")
        ):
            with self.assertRaises(InvalidArg):
                self.backend.create_user("bob", "secret-pass-1")

    def test_delete_user_windows(self):
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            self.backend.delete_user("bob")
        script = ps.call_args.args[0]
        self.assertIn("Remove-LocalUser -Name 'bob' -ErrorAction Stop", script)
        self.assertIn("$ErrorActionPreference='Stop'", script)

        # 删除自己 / 空 / 非法用户名 → InvalidArg，不执行
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            for username in ("alice", "ALICE", "", "   ", "bad/name", "bad\\name", "bad:name", "bob.", "x" * 33, "bob\n", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(username)):
                    self.backend.delete_user(username)
            ps.assert_not_called()

        # 非管理员 → NeedsAdmin；但删除自己仍先报 InvalidArg
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            with self.assertRaises(NeedsAdmin):
                self.backend.delete_user("bob")
            with self.assertRaises(InvalidArg):
                self.backend.delete_user("alice")
            ps.assert_not_called()
        self.backend.is_admin = lambda: True

        # 错误映射
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|UnauthorizedAccessException|x|Access is denied")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.delete_user("bob")
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|Exception|UserNotFound|User bob was not found.")
        ):
            with self.assertRaises(NotFound):
                self.backend.delete_user("bob")
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|Exception|x|Cannot remove the built-in account Administrator.")
        ):
            with self.assertRaises(InvalidArg):
                self.backend.delete_user("Administrator")

    def test_user_action_validation_and_scripts(self):
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            for action in ("", "promote", "LOCK", "delete", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(action)):
                    self.backend.user_action("bob", action)
            for password in ("short", "1234567", "", None, 12345678, "1234567\n", "secret\npass", "secret\x00", "a" * 1025):
                with self.assertRaises(InvalidArg, msg=repr(password)):
                    self.backend.user_action("bob", "set_password", password)
            for action in ("add_group", "remove_group"):
                for value in (None, "", "   ", "bad/group", "bad\\group", "bad:group", "a\x00b", "x" * 257, 123):
                    with self.assertRaises(InvalidArg, msg=(action, repr(value))):
                        self.backend.user_action("bob", action, value)
            # 锁定自己 → InvalidArg（大小写不敏感）
            for username in ("alice", "ALICE"):
                with self.assertRaises(InvalidArg):
                    self.backend.user_action(username, "lock")
            ps.assert_not_called()

            self.backend.user_action("bob", "lock")
            self.assertIn("Disable-LocalUser -Name 'bob' -ErrorAction Stop", ps.call_args.args[0])
            self.backend.user_action("bob", "unlock")
            self.assertIn("Enable-LocalUser -Name 'bob' -ErrorAction Stop", ps.call_args.args[0])
            self.backend.user_action("bob", "set_password", "secret-pass-1")
            self.assertIn(
                "Set-LocalUser -Name 'bob' -Password (ConvertTo-SecureString 'secret-pass-1' -AsPlainText -Force) -ErrorAction Stop",
                ps.call_args.args[0],
            )
            self.backend.user_action("bob", "add_group", "Remote Desktop Users")
            self.assertIn(
                "Add-LocalGroupMember -Group 'Remote Desktop Users' -Member 'bob' -ErrorAction Stop",
                ps.call_args.args[0],
            )
            self.backend.user_action("bob", "remove_group", "Users")
            self.assertIn(
                "Remove-LocalGroupMember -Group 'Users' -Member 'bob' -ErrorAction Stop",
                ps.call_args.args[0],
            )
            self.assertIn("$ErrorActionPreference='Stop'", ps.call_args.args[0])

        # 非管理员 → NeedsAdmin
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_ps_json") as ps:
            with self.assertRaises(NeedsAdmin):
                self.backend.user_action("bob", "lock")
            ps.assert_not_called()
        self.backend.is_admin = lambda: True

        # 错误映射
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|Exception|UserNotFound|User bob was not found.")
        ):
            with self.assertRaises(NotFound):
                self.backend.user_action("bob", "lock")
        with mock.patch.object(
            windows_mod, "_ps_json", side_effect=OpsError("ERR|UnauthorizedAccessException|x|Access is denied.")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.user_action("bob", "lock")
        with mock.patch.object(
            windows_mod,
            "_ps_json",
            side_effect=OpsError("ERR|Exception|InvalidPassword|The password does not meet the password policy requirements."),
        ):
            with self.assertRaises(InvalidArg):
                self.backend.user_action("bob", "set_password", "secret-pass-1")
        with mock.patch.object(windows_mod, "_ps_json", side_effect=OpsError("ERR|Exception|x|weird error")):
            with self.assertRaises(OpsError):
                self.backend.user_action("bob", "lock")


# ---------------------------------------------------------------------------
# Windows 启动项
# ---------------------------------------------------------------------------


class WindowsStartupTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()

    def test_parse_startup_id_and_toggle(self):
        self.assertEqual(
            windows_mod._parse_startup_id("run:hkcu:OneDrive"),
            ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "hkcu", "OneDrive"),
        )
        self.assertEqual(
            windows_mod._parse_startup_id("run:hklm-wow:QQ"),
            ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "hklm-wow", "QQ"),
        )
        self.assertEqual(
            windows_mod._parse_startup_id("run:hklm:QQ"),
            ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run", "hklm", "QQ"),
        )
        self.assertEqual(
            windows_mod._parse_startup_id("run:hkcu:汽水音乐"),
            ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "hkcu", "汽水音乐"),
        )
        for bad in ("run:hkcu:", "startup:x.lnk", "run:hkcu:a\x00b", "cron:x", "systemd:nginx.service", "", None):
            self.assertIsNone(windows_mod._parse_startup_id(bad), repr(bad))

        self.backend.is_admin = lambda: False
        with mock.patch.object(self.backend, "_delete_run_value") as delete:
            # enable=True 不支持（Windows 启动项无停用概念，只能删除）
            with self.assertRaises(InvalidArg):
                self.backend.startup_toggle("run:hkcu:OneDrive", True)
            # 只读来源
            for item_id in ("startup:x.lnk", "startup:common:y.lnk", "systemd:nginx.service", "", None, 123):
                with self.assertRaises(InvalidArg, msg=repr(item_id)):
                    self.backend.startup_toggle(item_id, False)
            # enable 必须是布尔值
            for enable in ("false", "true", 0, 1, None, []):
                with self.assertRaises(InvalidArg, msg=repr(enable)):
                    self.backend.startup_toggle("run:hkcu:OneDrive", enable)
            # HKLM 删除需要管理员
            with self.assertRaises(NeedsAdmin):
                self.backend.startup_toggle("run:hklm:QQ", False)
            with self.assertRaises(NeedsAdmin):
                self.backend.startup_toggle("run:hklm-wow:QQ", False)
            delete.assert_not_called()
            # HKCU 删除无需管理员
            self.backend.startup_toggle("run:hkcu:OneDrive", False)
            delete.assert_called_once_with(
                "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "OneDrive"
            )
            delete.reset_mock()
            # 管理员可删除 HKLM / WOW6432Node
            self.backend.is_admin = lambda: True
            self.backend.startup_toggle("run:hklm:QQ", False)
            delete.assert_called_once_with(
                "HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run", "QQ"
            )
            delete.reset_mock()
            self.backend.startup_toggle("run:hklm-wow:QQ", False)
            delete.assert_called_once_with(
                "HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "QQ"
            )

        # _delete_run_value 错误映射（mock winreg，不触碰真实注册表）
        if IS_WINDOWS:
            with mock.patch("winreg.OpenKey", side_effect=PermissionError("Access is denied")):
                with self.assertRaises(NeedsAdmin):
                    self.backend._delete_run_value(
                        "HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run", "X"
                    )
            with mock.patch("winreg.OpenKey", side_effect=FileNotFoundError("missing")):
                with self.assertRaises(NotFound):
                    self.backend._delete_run_value(
                        "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "X"
                    )
            with mock.patch("winreg.OpenKey", side_effect=OSError("boom")):
                with self.assertRaises(OpsError):
                    self.backend._delete_run_value(
                        "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "X"
                    )

    def test_list_startup_aggregates_registry_and_folders(self):
        user_dir = Path(tempfile.mkdtemp(prefix="ayane-user-startup-"))
        common_dir = Path(tempfile.mkdtemp(prefix="ayane-common-startup-"))
        self.addCleanup(lambda: [p.unlink(missing_ok=True) for p in user_dir.iterdir()] and user_dir.rmdir())
        self.addCleanup(lambda: [p.unlink(missing_ok=True) for p in common_dir.iterdir()] and common_dir.rmdir())
        (user_dir / "便签.lnk").write_bytes(b"fake")
        (user_dir / "desktop.ini").write_text("x", encoding="utf-8")
        (common_dir / "Tray.lnk").write_bytes(b"fake")

        registry_items = {
            "run:hkcu:OneDrive": {
                "id": "run:hkcu:OneDrive",
                "name": "OneDrive",
                "command": "C:\\OneDrive.exe /background",
                "source": "hkcu",
                "enabled": True,
                "can_toggle": True,
            },
            "run:hklm:QQ": {
                "id": "run:hklm:QQ",
                "name": "QQ",
                "command": "C:\\QQ.exe",
                "source": "hklm",
                "enabled": True,
                "can_toggle": False,
            },
        }
        self.backend.is_admin = lambda: False

        def fake_read_run_values(root_name, subkey, source, prefix, can_toggle):
            if source == "hkcu":
                item = dict(registry_items["run:hkcu:OneDrive"])
            elif source == "hklm":
                item = dict(registry_items["run:hklm:QQ"])
            else:
                return []
            item["can_toggle"] = can_toggle
            return [item]

        with mock.patch.object(
            self.backend, "_read_run_values", side_effect=fake_read_run_values
        ) as read_run, mock.patch.object(
            windows_mod,
            "_windows_startup_folders",
            return_value=[
                (str(user_dir), "startup", "startup:"),
                (str(common_dir), "startup-common", "startup:common:"),
            ],
        ):
            items = self.backend.list_startup()
        self.assertEqual(read_run.call_count, 3)
        self.assertEqual(
            read_run.call_args_list[0].args,
            ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "hkcu", "run:hkcu:", True),
        )
        self.assertEqual(
            read_run.call_args_list[1].args,
            ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run", "hklm", "run:hklm:", False),
        )
        self.assertEqual(
            read_run.call_args_list[2].args,
            ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "hklm-wow", "run:hklm-wow:", False),
        )
        by_id = {i["id"]: i for i in items}
        for item in items:
            self.assertEqual(set(item.keys()), STARTUP_KEYS)
            self.assertIsInstance(item["enabled"], bool)
            self.assertIsInstance(item["can_toggle"], bool)
        self.assertEqual(by_id["run:hkcu:OneDrive"]["can_toggle"], True)
        self.assertEqual(by_id["run:hkcu:OneDrive"]["source"], "hkcu")
        self.assertFalse(by_id["run:hklm:QQ"]["can_toggle"])
        # 启动文件夹：只读；跳过 desktop.ini
        self.assertEqual(
            by_id["startup:便签.lnk"],
            {
                "id": "startup:便签.lnk",
                "name": "便签.lnk",
                "command": str(user_dir / "便签.lnk"),
                "source": "startup",
                "enabled": True,
                "can_toggle": False,
            },
        )
        self.assertEqual(by_id["startup:common:Tray.lnk"]["source"], "startup-common")
        self.assertEqual(by_id["startup:common:Tray.lnk"]["command"], str(common_dir / "Tray.lnk"))
        self.assertFalse(by_id["startup:common:Tray.lnk"]["can_toggle"])
        self.assertNotIn("startup:desktop.ini", by_id)
        self.assertNotIn("startup:common:desktop.ini", by_id)

    @unittest.skipUnless(IS_WINDOWS, "Windows live read-only test")
    def test_windows_startup_read_hkcu(self):
        """实机只读：list_startup() 返回规范条目；不包含测试残留 AyanePanelTest-*。"""
        backend = WindowsBackend()
        admin = backend.is_admin()
        items = backend.list_startup()
        self.assertIsInstance(items, list)
        ids = [item["id"] for item in items]
        self.assertEqual(len(ids), len(set(ids)))
        for item in items:
            self.assertEqual(set(item.keys()), STARTUP_KEYS, item)
            self.assertIsInstance(item["id"], str)
            self.assertTrue(item["id"])
            self.assertIsInstance(item["name"], str)
            self.assertTrue(item["name"])
            self.assertIsInstance(item["command"], str)
            self.assertIsInstance(item["source"], str)
            self.assertIn(item["source"], ("hkcu", "hklm", "hklm-wow", "startup", "startup-common"))
            self.assertIsInstance(item["enabled"], bool)
            self.assertIsInstance(item["can_toggle"], bool)
            self.assertNotIn("AyanePanelTest-", item["id"])
            self.assertFalse(item["name"].startswith("AyanePanelTest-"))
            if item["source"] == "hkcu":
                self.assertTrue(item["id"].startswith("run:hkcu:"))
                self.assertTrue(item["can_toggle"])
                self.assertTrue(item["enabled"])
            elif item["source"] in ("hklm", "hklm-wow"):
                prefix = "run:hklm-wow:" if item["source"] == "hklm-wow" else "run:hklm:"
                self.assertTrue(item["id"].startswith(prefix))
                self.assertEqual(item["can_toggle"], admin)
            else:
                self.assertFalse(item["can_toggle"])
                self.assertTrue(item["enabled"])
                self.assertTrue(item["command"])
        # 本机 HKCU Run 存在值时应能列出（若无则跳过该断言）
        if IS_WINDOWS:
            try:
                import winreg

                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run"
                ) as key:
                    names = []
                    index = 0
                    while True:
                        try:
                            name, _value, _type = winreg.EnumValue(key, index)
                        except OSError:
                            break
                        index += 1
                        names.append(name)
            except OSError:
                names = []
            hkcu_ids = {i["id"] for i in items if i["source"] == "hkcu"}
            for name in names:
                self.assertIn(f"run:hkcu:{name}", hkcu_ids)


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
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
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


def make_app_class(tmp):
    config_path = Path(tmp) / "config.json"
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
    app = build_app(config_path)
    server = PanelHTTPServer(("127.0.0.1", 0), app)
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    return app, server, port, thread


def stop_app(app, server, thread):
    try:
        app.sampler.stop()
    finally:
        try:
            server.shutdown()
        finally:
            server.server_close()
            thread.join(timeout=5)


# ---------------------------------------------------------------------------
# API：认证 / CSRF
# ---------------------------------------------------------------------------


class TasksApiBase(HttpTestCase):
    def setUp(self):
        super().setUp()
        with contextlib.suppress(Exception):
            self.app.sampler.set_interval(30)


class TasksApiAuthTests(TasksApiBase):
    ROUTES = (
        ("GET", "/api/tasks", None),
        ("POST", "/api/tasks", {"name": "x", "type": "boot", "command": "c"}),
        ("POST", "/api/tasks/action", {"id": "cron:x", "action": "run"}),
        ("GET", "/api/startup", None),
        ("POST", "/api/startup/toggle", {"id": "systemd:x.service", "enable": False}),
        ("GET", "/api/users", None),
        ("POST", "/api/users", {"username": "bob", "password": "secret-pass-1"}),
        ("POST", "/api/users/action", {"username": "bob", "action": "lock"}),
    )

    def test_requires_auth(self):
        for method, path, body in self.ROUTES:
            resp = self.request(method, path, json_body=body)
            self.assertEqual(resp.status, 401, (method, path, resp.text))
            payload = resp.json()
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "err.unauthorized")

    def test_csrf_required_for_post(self):
        cookie, _csrf, _ = self.login()
        for method, path, body in self.ROUTES:
            if method != "POST":
                continue
            resp = self.request("POST", path, json_body=body, cookie=cookie)
            self.assertEqual(resp.status, 403, (path, resp.text))
            self.assertEqual(resp.json()["code"], "err.csrf")
            resp = self.request("POST", path, json_body=body, cookie=cookie, csrf="wrong-token")
            self.assertEqual(resp.status, 403, (path, resp.text))
            self.assertEqual(resp.json()["code"], "err.csrf")

    def test_get_routes_return_lists_with_mocked_backend(self):
        cookie, _csrf, _ = self.login()
        with mock.patch.object(self.app.backend, "list_tasks", return_value=[]), mock.patch.object(
            self.app.backend, "list_startup", return_value=[]
        ), mock.patch.object(self.app.backend, "list_users", return_value=[]), mock.patch.object(
            self.app.backend, "list_groups", return_value=[]
        ):
            for path, expected in (
                ("/api/tasks", []),
                ("/api/startup", []),
                ("/api/users", {"users": [], "groups": []}),
            ):
                resp = self.request("GET", path, cookie=cookie)
                self.assertEqual(resp.status, 200, (path, resp.text))
                self.assertEqual(resp.json()["data"], expected, path)


# ---------------------------------------------------------------------------
# API：mock 后端写操作 / 校验 / 审计 / 权限映射
# ---------------------------------------------------------------------------


class MockedTasksApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ayane-tsu-api-")
        cls.app, cls.server, cls.port, cls.thread = make_app_class(cls._tmp.name)
        cls.cookie, cls.csrf = http_login(cls.port)

    @classmethod
    def tearDownClass(cls):
        stop_app(cls.app, cls.server, cls.thread)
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

    def test_tasks_get_and_create_roundtrip(self):
        sample = [
            {
                "id": "cron:backup",
                "name": "backup",
                "schedule": "0 2 * * *",
                "command": "/usr/bin/backup.sh",
                "enabled": True,
                "next_run": "2027-01-02T02:00:00",
                "can_action": True,
                "source": "cron",
            }
        ]
        with mock.patch.object(self.app.backend, "list_tasks", return_value=sample) as lt:
            status, payload = self.get("/api/tasks")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], sample)
        self.assertEqual(lt.call_count, 1)

        created = {
            "id": "cron:新任务",
            "name": "新任务",
            "schedule": "30 10 * * *",
            "command": "echo hi",
            "enabled": True,
            "next_run": None,
            "can_action": True,
            "source": "cron",
        }
        with mock.patch.object(self.app.backend, "create_task", return_value=created) as ct:
            status, payload = self.post(
                "/api/tasks",
                {"name": " 新任务 ", "type": "daily", "time": "10:30", "command": " echo hi "},
            )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], created)
        ct.assert_called_once_with(
            {
                "name": "新任务",
                "type": "daily",
                "time": "10:30",
                "date": None,
                "weekdays": None,
                "command": "echo hi",
            }
        )
        entry = self.last_audit()
        self.assertEqual(entry["action"], "task.create")
        self.assertEqual(entry["target"], "新任务")
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["detail"], "type=daily")

        # 校验失败：400 err.invalid_arg + 失败审计；后端不被调用
        with mock.patch.object(self.app.backend, "create_task") as ct:
            for body in (
                {"name": "x", "type": "daily", "command": "c"},
                {"name": "x", "type": "weekly", "time": "10:00", "weekdays": [7], "command": "c"},
                {"name": "bad/name", "type": "boot", "command": "c"},
                {"name": "x", "type": "boot", "command": ""},
                {"name": "x", "type": "once", "date": "2027-02-30", "time": "10:00", "command": "c"},
                {"name": "x", "type": "monthly", "command": "c"},
                {"name": "x", "type": "boot", "command": "echo a\necho b"},
                {},
            ):
                status, payload = self.post("/api/tasks", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "task.create")
                self.assertFalse(entry["ok"])
            ct.assert_not_called()

        # 无效 JSON 体 → 400 err.bad_request（不进入后端）
        status, _headers, raw = http_request(
            self.port, "POST", "/api/tasks", cookie=self.cookie, csrf=self.csrf
        )
        self.assertEqual(status, 400, raw)
        self.assertEqual(json_payload(raw)["code"], "err.bad_request")

        # 后端错误映射：NeedsAdmin → 403；OpsError → 500；均审计 ok=False
        with mock.patch.object(self.app.backend, "create_task", side_effect=NeedsAdmin("admin required")):
            status, payload = self.post("/api/tasks", {"name": "x", "type": "boot", "command": "c"})
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("task.create", "x", False))

        with mock.patch.object(self.app.backend, "create_task", side_effect=OpsError("boom")):
            status, payload = self.post("/api/tasks", {"name": "x", "type": "boot", "command": "c"})
        self.assertEqual(status, 500, payload)
        self.assertEqual(payload["code"], "err.op_failed")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("task.create", "x", False))
        self.assertIn("boom", entry["detail"])

        with mock.patch.object(self.app.backend, "create_task", side_effect=Unsupported("not supported")):
            status, payload = self.post("/api/tasks", {"name": "x", "type": "boot", "command": "c"})
        self.assertEqual(status, 501, payload)
        self.assertEqual(payload["code"], "err.unsupported")

    def test_tasks_action_and_validation(self):
        with mock.patch.object(self.app.backend, "task_action") as act:
            for action in ("enable", "disable", "run", "delete"):
                status, payload = self.post(
                    "/api/tasks/action", {"id": "cron:backup", "action": action}
                )
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["data"], {})
                act.assert_called_with("cron:backup", action)
                entry = self.last_audit()
                self.assertEqual(entry["action"], f"task.{action}")
                self.assertEqual(entry["target"], "cron:backup")
                self.assertTrue(entry["ok"])
            act.reset_mock()
            for body in (
                {"id": "cron:backup", "action": "bogus"},
                {"id": "cron:backup"},
                {"action": "run"},
                {"id": "", "action": "run"},
                {"id": "   ", "action": "run"},
                {"id": 123, "action": "run"},
                {"id": "cron:backup", "action": 1},
            ):
                status, payload = self.post("/api/tasks/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertFalse(entry["ok"])
                self.assertTrue(entry["action"].startswith("task."))
            act.assert_not_called()

        with mock.patch.object(self.app.backend, "task_action", side_effect=NeedsAdmin("admin required")):
            status, payload = self.post("/api/tasks/action", {"id": "win:Alpha", "action": "run"})
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("task.run", "win:Alpha", False))

        with mock.patch.object(self.app.backend, "task_action", side_effect=NotFound("gone")):
            status, payload = self.post("/api/tasks/action", {"id": "win:Gone", "action": "delete"})
        self.assertEqual(status, 404, payload)
        self.assertEqual(payload["code"], "err.not_found")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("task.delete", "win:Gone", False))

    def test_startup_api(self):
        items = [
            {
                "id": "systemd:nginx.service",
                "name": "nginx.service",
                "command": "",
                "source": "systemd",
                "enabled": True,
                "can_toggle": True,
            }
        ]
        with mock.patch.object(self.app.backend, "list_startup", return_value=items) as ls:
            status, payload = self.get("/api/startup")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], items)
        self.assertEqual(ls.call_count, 1)

        with mock.patch.object(self.app.backend, "startup_toggle") as tog:
            status, payload = self.post(
                "/api/startup/toggle", {"id": "systemd:nginx.service", "enable": False}
            )
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {})
            tog.assert_called_once_with("systemd:nginx.service", False)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "startup.toggle")
            self.assertEqual(entry["target"], "systemd:nginx.service")
            self.assertTrue(entry["ok"])
            self.assertEqual(entry["detail"], "disable")

            status, payload = self.post(
                "/api/startup/toggle", {"id": "run:hkcu:OneDrive", "enable": True}
            )
            self.assertEqual(status, 200, payload)
            tog.assert_called_with("run:hkcu:OneDrive", True)
            self.assertEqual(self.last_audit()["detail"], "enable")

            tog.reset_mock()
            for body in (
                {"id": "x"},
                {"id": "x", "enable": "false"},
                {"id": "x", "enable": 0},
                {"id": "x", "enable": 1},
                {"id": "x", "enable": None},
                {"enable": False},
                {"id": "", "enable": False},
                {"id": "   ", "enable": False},
                {"id": 123, "enable": False},
            ):
                status, payload = self.post("/api/startup/toggle", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "startup.toggle")
                self.assertFalse(entry["ok"])
            tog.assert_not_called()

        with mock.patch.object(self.app.backend, "startup_toggle", side_effect=NeedsAdmin("root required")):
            status, payload = self.post(
                "/api/startup/toggle", {"id": "systemd:nginx.service", "enable": False}
            )
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("startup.toggle", "systemd:nginx.service", False))

        with mock.patch.object(self.app.backend, "startup_toggle", side_effect=InvalidArg("read-only item")):
            status, payload = self.post("/api/startup/toggle", {"id": "rc.local", "enable": False})
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "err.invalid_arg")

    def test_users_list_and_create(self):
        users = [
            {
                "username": "admin",
                "uid": 1000,
                "groups": ["sudo"],
                "home": "/home/admin",
                "shell": "/bin/bash",
                "description": "",
                "disabled": False,
                "admin": True,
            }
        ]
        groups = [{"name": "sudo", "gid": 27, "members": ["admin"]}]
        with mock.patch.object(self.app.backend, "list_users", return_value=users), mock.patch.object(
            self.app.backend, "list_groups", return_value=groups
        ):
            status, payload = self.get("/api/users")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], {"users": users, "groups": groups})

        created = {
            "username": "bob",
            "uid": 1001,
            "groups": ["sudo"],
            "home": "/home/bob",
            "shell": "/bin/bash",
            "description": "测试 用户",
            "disabled": False,
            "admin": True,
        }
        with mock.patch.object(self.app.backend, "create_user", return_value=created) as create:
            status, payload = self.post(
                "/api/users",
                {
                    "username": "bob",
                    "password": "secret-pass-1",
                    "admin": True,
                    "description": " 测试 用户 ",
                },
            )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], created)
        create.assert_called_once_with(
            "bob", "secret-pass-1", admin=True, description="测试 用户"
        )
        entry = self.last_audit()
        self.assertEqual(entry["action"], "user.create")
        self.assertEqual(entry["target"], "bob")
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["detail"], "admin=true")
        self.assertNotIn("secret-pass-1", json.dumps(entry, ensure_ascii=False))

        # 默认 admin=false、description=""
        with mock.patch.object(self.app.backend, "create_user", return_value=created) as create:
            status, payload = self.post(
                "/api/users", {"username": "carol", "password": "secret-pass-2"}
            )
        self.assertEqual(status, 200, payload)
        create.assert_called_once_with("carol", "secret-pass-2", admin=False, description="")
        entry = self.last_audit()
        self.assertEqual(entry["detail"], "admin=false")
        self.assertNotIn("secret-pass-2", json.dumps(entry, ensure_ascii=False))

        # 校验失败：400 err.invalid_arg + 失败审计；密码绝不出现在审计中
        with mock.patch.object(self.app.backend, "create_user") as create:
            bad_bodies = [
                {"password": "secret-pass-1"},
                {"username": "bob"},
                {"username": "bob", "password": "short"},
                {"username": "bob", "password": "1234567"},
                {"username": "bob", "password": 12345678},
                {"username": "bob", "password": None},
                {"username": "bob", "password": "secret-pass-1", "admin": "yes"},
                {"username": "bob", "password": "secret-pass-1", "admin": 1},
                {"username": "bob", "password": "secret-pass-1", "admin": None},
                {"username": "bob", "password": "secret-pass-1", "description": 123},
                {"username": "bob", "password": "secret-pass-1", "description": "a\nb"},
                {"username": "bob", "password": "secret-pass-1", "description": "x" * 257},
                {"username": "bad/name", "password": "secret-pass-1"},
                {"username": "bad\\name", "password": "secret-pass-1"},
                {"username": "bad:name", "password": "secret-pass-1"},
                {"username": "bad*name", "password": "secret-pass-1"},
                {"username": "bad?name", "password": "secret-pass-1"},
                {"username": 'bad"name', "password": "secret-pass-1"},
                {"username": "bad<name", "password": "secret-pass-1"},
                {"username": "bad>name", "password": "secret-pass-1"},
                {"username": "bad|name", "password": "secret-pass-1"},
                {"username": "bob.", "password": "secret-pass-1"},
                {"username": "x" * 33, "password": "secret-pass-1"},
                {"username": "", "password": "secret-pass-1"},
                {"username": "   ", "password": "secret-pass-1"},
                {"username": "bob\n", "password": "secret-pass-1"},
                {"username": 123, "password": "secret-pass-1"},
            ]
            for body in bad_bodies:
                status, payload = self.post("/api/users", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg", body)
                entry = self.last_audit()
                self.assertEqual(entry["action"], "user.create")
                self.assertFalse(entry["ok"])
                self.assertNotIn("secret-pass-1", json.dumps(entry, ensure_ascii=False))
            create.assert_not_called()

        # Linux 后端规则（os_name=="linux"）：POSIX 用户名 + 拒绝尾部换行等控制字符
        with mock.patch.object(self.app.backend, "os_name", "linux"), mock.patch.object(
            self.app.backend, "create_user"
        ) as linux_create:
            for body in (
                {"username": "bob\n", "password": "secret-pass-1"},
                {"username": "a\nb", "password": "secret-pass-1"},
                {"username": "bob\r", "password": "secret-pass-1"},
                {"username": "bob\x00", "password": "secret-pass-1"},
                {"username": "Bob", "password": "secret-pass-1"},
                {"username": "1bob", "password": "secret-pass-1"},
            ):
                status, payload = self.post("/api/users", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "user.create")
                self.assertFalse(entry["ok"])
                self.assertNotIn("secret-pass-1", json.dumps(entry, ensure_ascii=False))
            linux_create.assert_not_called()

        # 后端错误：NeedsAdmin → 403；OpsError 消息里即使回显密码也必须脱敏
        with mock.patch.object(self.app.backend, "create_user", side_effect=NeedsAdmin("admin required")):
            status, payload = self.post(
                "/api/users", {"username": "bob", "password": "secret-pass-9"}
            )
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("user.create", "bob", False))
        self.assertNotIn("secret-pass-9", json.dumps(entry, ensure_ascii=False))

        with mock.patch.object(
            self.app.backend, "create_user", side_effect=OpsError("failed with password secret-pass-9")
        ):
            status, payload = self.post(
                "/api/users", {"username": "bob", "password": "secret-pass-9"}
            )
        self.assertEqual(status, 500, payload)
        entry = self.last_audit()
        self.assertEqual(entry["action"], "user.create")
        self.assertFalse(entry["ok"])
        self.assertNotIn("secret-pass-9", entry["detail"])
        self.assertIn("***", entry["detail"])

        # 含单引号密码：原样与 PowerShell 转义形式（''）都不得出现在审计 detail 中
        quoted = "pa'ss-word-8"
        escaped = "pa''ss-word-8"
        with mock.patch.object(
            self.app.backend,
            "create_user",
            side_effect=OpsError(f"failed for {quoted} / {escaped}"),
        ):
            status, payload = self.post(
                "/api/users", {"username": "bob", "password": quoted}
            )
        self.assertEqual(status, 500, payload)
        entry = self.last_audit()
        dumped = json.dumps(entry, ensure_ascii=False)
        self.assertNotIn(quoted, dumped)
        self.assertNotIn(escaped, dumped)
        self.assertEqual(entry["detail"], "failed for *** / ***")

    def test_users_action_and_validation(self):
        with mock.patch.object(self.app.backend, "user_action") as act:
            status, payload = self.post("/api/users/action", {"username": "bob", "action": "lock"})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {})
            act.assert_called_once_with("bob", "lock", None)
            entry = self.last_audit()
            self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("user.lock", "bob", True))

            status, payload = self.post("/api/users/action", {"username": "bob", "action": "unlock"})
            self.assertEqual(status, 200, payload)
            act.assert_called_with("bob", "unlock", None)
            self.assertEqual(self.last_audit()["action"], "user.unlock")

            status, payload = self.post(
                "/api/users/action",
                {"username": "bob", "action": "set_password", "value": "new-secret-9"},
            )
            self.assertEqual(status, 200, payload)
            act.assert_called_with("bob", "set_password", "new-secret-9")
            entry = self.last_audit()
            self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("user.set_password", "bob", True))
            self.assertEqual(entry["detail"], "")
            self.assertNotIn("new-secret-9", json.dumps(entry, ensure_ascii=False))

            status, payload = self.post(
                "/api/users/action", {"username": "bob", "action": "add_group", "value": "sudo"}
            )
            self.assertEqual(status, 200, payload)
            act.assert_called_with("bob", "add_group", "sudo")
            entry = self.last_audit()
            self.assertEqual((entry["action"], entry["detail"]), ("user.add_group", "group=sudo"))
            self.assertNotIn("new-secret-9", json.dumps(entry, ensure_ascii=False))

            status, payload = self.post(
                "/api/users/action", {"username": "bob", "action": "remove_group", "value": "sudo"}
            )
            self.assertEqual(status, 200, payload)
            act.assert_called_with("bob", "remove_group", "sudo")
            self.assertEqual(self.last_audit()["action"], "user.remove_group")

            act.reset_mock()
            for body in (
                {"username": "bob", "action": "promote"},
                {"username": "bob"},
                {"action": "lock"},
                {"username": "", "action": "lock"},
                {"username": "bad/name", "action": "lock"},
                {"username": "bob", "action": "set_password"},
                {"username": "bob", "action": "set_password", "value": "short"},
                {"username": "bob", "action": "set_password", "value": "1234567"},
                {"username": "bob", "action": "set_password", "value": 12345678},
                {"username": "bob", "action": "set_password", "value": "bad\npass"},
                {"username": "bob", "action": "add_group"},
                {"username": "bob", "action": "add_group", "value": ""},
                {"username": "bob", "action": "add_group", "value": 123},
                {"username": "bob", "action": "add_group", "value": "bad/group"},
                {"username": "bob", "action": "add_group", "value": "x" * 257},
                {"username": "bob", "action": "remove_group", "value": None},
                {"username": "bob", "action": "remove_group", "value": "a\x00b"},
                {"username": 123, "action": "lock"},
                {"username": "bob", "action": 123},
                {"username": "bad/name", "action": "delete"},
                {"username": "", "action": "delete"},
            ):
                status, payload = self.post("/api/users/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertFalse(entry["ok"])
                self.assertTrue(entry["action"].startswith("user."))
                self.assertNotIn("new-secret-9", json.dumps(entry, ensure_ascii=False))
            act.assert_not_called()

        # delete 动作：委托 Backend.delete_user，审计 user.delete
        with mock.patch.object(self.app.backend, "delete_user") as delete:
            status, payload = self.post(
                "/api/users/action", {"username": "bob", "action": "delete"}
            )
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {})
            delete.assert_called_once_with("bob")
            entry = self.last_audit()
            self.assertEqual(
                (entry["action"], entry["target"], entry["ok"]),
                ("user.delete", "bob", True),
            )
            # 后端拒绝（如 root / 当前账号）→ 400 + 失败审计
            delete.side_effect = InvalidArg("refusing to delete protected user: root")
            status, payload = self.post(
                "/api/users/action", {"username": "root", "action": "delete"}
            )
            self.assertEqual(status, 400, payload)
            self.assertEqual(payload["code"], "err.invalid_arg")
            entry = self.last_audit()
            self.assertEqual(
                (entry["action"], entry["target"], entry["ok"]),
                ("user.delete", "root", False),
            )
        # 真实后端：删除当前账号被拒绝（InvalidArg），不会调用 PowerShell / 改动系统
        backend = self.app.backend
        current = backend.current_user()
        with mock.patch.object(backend, "is_admin", return_value=True):
            status, payload = self.post(
                "/api/users/action", {"username": current, "action": "delete"}
            )
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "err.invalid_arg")
        entry = self.last_audit()
        self.assertEqual(
            (entry["action"], entry["target"], entry["ok"]),
            ("user.delete", current, False),
        )

        # 后端错误：NeedsAdmin → 403；密码脱敏
        with mock.patch.object(self.app.backend, "user_action", side_effect=NeedsAdmin("root required")):
            status, payload = self.post("/api/users/action", {"username": "bob", "action": "lock"})
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("user.lock", "bob", False))

        with mock.patch.object(
            self.app.backend, "user_action", side_effect=OpsError("rejected password new-secret-9")
        ):
            status, payload = self.post(
                "/api/users/action",
                {"username": "bob", "action": "set_password", "value": "new-secret-9"},
            )
        self.assertEqual(status, 500, payload)
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"], entry["ok"]), ("user.set_password", "bob", False))
        self.assertNotIn("new-secret-9", json.dumps(entry, ensure_ascii=False))
        self.assertIn("***", entry["detail"])

        # 含单引号密码：原样与 PowerShell 转义形式（''）都不得出现在审计 detail 中
        quoted = "pa'ss-word-9"
        escaped = "pa''ss-word-9"
        with mock.patch.object(
            self.app.backend,
            "user_action",
            side_effect=OpsError(f"rejected {quoted} / {escaped}"),
        ):
            status, payload = self.post(
                "/api/users/action",
                {"username": "bob", "action": "set_password", "value": quoted},
            )
        self.assertEqual(status, 500, payload)
        entry = self.last_audit()
        dumped = json.dumps(entry, ensure_ascii=False)
        self.assertNotIn(quoted, dumped)
        self.assertNotIn(escaped, dumped)
        self.assertEqual(entry["detail"], "rejected *** / ***")

        # Linux 后端规则：尾部换行的用户名 / 组名 → 400 invalid_arg（不进入后端）
        with mock.patch.object(self.app.backend, "os_name", "linux"), mock.patch.object(
            self.app.backend, "user_action"
        ) as linux_act:
            for body in (
                {"username": "bob\n", "action": "lock"},
                {"username": "a\nb", "action": "lock"},
                {"username": "bob", "action": "add_group", "value": "sudo\n"},
                {"username": "bob", "action": "remove_group", "value": "a\nb"},
                {"username": "Bob", "action": "lock"},
            ):
                status, payload = self.post("/api/users/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertFalse(entry["ok"])
                self.assertTrue(entry["action"].startswith("user."))
            linux_act.assert_not_called()

        # 非管理员（真实后端 + mock is_admin=False）→ 403 + 失败审计
        backend = self.app.backend
        with mock.patch.object(backend, "is_admin", return_value=False):
            status, payload = self.post("/api/users/action", {"username": "bob", "action": "lock"})
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual(entry["action"], "user.lock")
        self.assertFalse(entry["ok"])

        with mock.patch.object(backend, "is_admin", return_value=False):
            status, payload = self.post(
                "/api/users/action", {"username": "ayane-nonexistent", "action": "delete"}
            )
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual((entry["action"], entry["target"]), ("user.delete", "ayane-nonexistent"))
        self.assertFalse(entry["ok"])


# ---------------------------------------------------------------------------
# Windows 实机只读 API 断言
# ---------------------------------------------------------------------------


@unittest.skipUnless(IS_WINDOWS, "Windows live read-only test")
class LiveTasksUsersApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ayane-tsu-live-")
        cls.app, cls.server, cls.port, cls.thread = make_app_class(cls._tmp.name)
        cls.cookie, _csrf = http_login(cls.port)

    @classmethod
    def tearDownClass(cls):
        stop_app(cls.app, cls.server, cls.thread)
        cls._tmp.cleanup()

    def get(self, path):
        status, _headers, raw = http_request(self.port, "GET", path, cookie=self.cookie)
        return status, json_payload(raw)

    def test_windows_tasks_and_users_readonly_live(self):
        # GET /api/tasks：真实 Get-ScheduledTask（只读）
        status, payload = self.get("/api/tasks")
        self.assertEqual(status, 200, payload)
        tasks = payload["data"]
        self.assertIsInstance(tasks, list)
        for task in tasks:
            self.assertEqual(set(task.keys()), TASK_KEYS, task)
            self.assertTrue(task["id"].startswith("win:"), task)
            self.assertTrue(task["name"])
            self.assertIsInstance(task["schedule"], str)
            self.assertIsInstance(task["command"], str)
            self.assertIsInstance(task["enabled"], bool)
            self.assertIsNone(task["next_run"])
            self.assertTrue(task["can_action"])
            self.assertEqual(task["source"], "windows")
        names = [t["name"].lower() for t in tasks]
        self.assertEqual(names, sorted(names))

        # GET /api/startup：真实注册表读取（只读）
        status, payload = self.get("/api/startup")
        self.assertEqual(status, 200, payload)
        startups = payload["data"]
        self.assertIsInstance(startups, list)
        ids = [s["id"] for s in startups]
        self.assertEqual(len(ids), len(set(ids)))
        for item in startups:
            self.assertEqual(set(item.keys()), STARTUP_KEYS, item)
            self.assertIsInstance(item["enabled"], bool)
            self.assertIsInstance(item["can_toggle"], bool)
            self.assertNotIn("AyanePanelTest-", item["id"])

        # GET /api/users：真实 Get-LocalUser / Get-LocalGroup（只读）
        status, payload = self.get("/api/users")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(set(data.keys()), {"users", "groups"})
        users = data["users"]
        groups = data["groups"]
        self.assertIsInstance(users, list)
        self.assertIsInstance(groups, list)
        self.assertGreaterEqual(len(users), 1)
        self.assertGreaterEqual(len(groups), 1)
        for user in users:
            self.assertEqual(set(user.keys()), USER_KEYS, user)
            self.assertIsInstance(user["username"], str)
            self.assertTrue(user["username"])
            self.assertIsNone(user["uid"])
            self.assertIsInstance(user["groups"], list)
            for name in user["groups"]:
                self.assertIsInstance(name, str)
            self.assertIsInstance(user["home"], str)
            self.assertIsInstance(user["shell"], str)
            self.assertIsInstance(user["description"], str)
            self.assertIsInstance(user["disabled"], bool)
            self.assertIsInstance(user["admin"], bool)
        for group in groups:
            self.assertEqual(set(group.keys()), GROUP_KEYS, group)
            self.assertIsInstance(group["name"], str)
            self.assertTrue(group["name"])
            self.assertIsNone(group["gid"])
            self.assertIsInstance(group["members"], list)
            for member in group["members"]:
                self.assertIsInstance(member, str)
        # 当前用户必须在用户列表里且属于至少一个组
        current = self.app.backend.current_user()
        current_l = current.lower().rsplit("\\", 1)[-1]
        matches = [u for u in users if u["username"].lower() == current_l]
        self.assertEqual(len(matches), 1, f"current user {current!r} not found in {[u['username'] for u in users]}")
        me = matches[0]
        self.assertTrue(me["groups"], "current user should belong to at least one local group")
        group_names = {g["name"] for g in groups}
        for name in me["groups"]:
            self.assertIn(name, group_names)
        # 属于 Administrators 的用户标记 admin=True，其他为 False
        admin_members = set()
        for group in groups:
            if group["name"].lower() in ("administrators", "管理员"):
                admin_members = {m.rsplit("\\", 1)[-1].lower() for m in group["members"]}
                break
        for user in users:
            self.assertEqual(
                user["admin"],
                user["username"].lower() in admin_members,
                user,
            )


if __name__ == "__main__":
    unittest.main()
