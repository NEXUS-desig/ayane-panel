"""Task 4 测试：platforms/parsers.py 纯函数解析器（构造样例文本，不读取真实 /proc）。

覆盖：
- /proc/stat、/proc/meminfo、/proc/net/dev、/proc/diskstats
- ss -tulpn（LISTEN / UDP UNCONN / IPv6 / 无进程信息 / 多进程）
- ufw status（active/inactive、编号与非编号规则行、默认策略、IPv6、LIMIT）
- crontab（注释、空行、环境变量、@reboot、*/5、命令内空格）
- /etc/passwd、/etc/group
- Windows netstat -ano（IPv4/IPv6、TCP LISTENING/ESTABLISHED、UDP、中英文表头）
- normalize_win_firewall（2 条规则 JSON + profile 纯文本；rules/ports 合并 + profile JSON）
"""

from __future__ import annotations

import json
import unittest

from ayane_panel.platforms.parsers import (
    normalize_win_firewall,
    parse_crontab,
    parse_group,
    parse_netstat_windows,
    parse_passwd,
    parse_proc_diskstats,
    parse_proc_meminfo,
    parse_proc_net_dev,
    parse_proc_stat,
    parse_ss_listen,
    parse_ufw_status,
)

KIB = 1024
MIB = 1024 * 1024


class ProcStatTests(unittest.TestCase):
    def test_parse_proc_stat(self):
        text = (
            "cpu  100 0 50 800 20 0 10 0 0 0\n"
            "cpu0 50 0 25 400 10 0 5 0 0 0\n"
            "cpu1 50 0 25 400 10 0 5 0 0 0\n"
        )
        res = parse_proc_stat(text)
        # idle = idle + iowait = 800 + 20
        # total = user + nice + system + idle + iowait + irq + softirq + steal
        #       = 100 + 0 + 50 + 800 + 20 + 0 + 10 + 0 = 980
        self.assertEqual(res["all"], (820, 980))
        # cpu0/cpu1：idle = 400 + 10 = 410，total = 50+0+25+400+10+0+5+0 = 490
        self.assertEqual(res["cores"], [(410, 490), (410, 490)])

    def test_guest_and_guest_nice_are_excluded_from_total(self):
        # guest / guest_nice 已计入 user / nice，不能重复累加。
        text = "cpu 1 2 3 4 5 6 7 8 100 200\n"
        res = parse_proc_stat(text)
        idle = 4 + 5
        total = 1 + 2 + 3 + 4 + 5 + 6 + 7 + 8
        self.assertEqual(res["all"], (idle, total))
        self.assertEqual(res["cores"], [])

    def test_malformed_lines_are_skipped(self):
        text = "intr 1 2 3\ncpu\ncpu0 a b c\ncpu1 10 0 10 80 0 0 0 0 0 0\n"
        res = parse_proc_stat(text)
        self.assertEqual(res["cores"], [(80, 100)])
        self.assertNotIn("all", res)


class ProcMeminfoTests(unittest.TestCase):
    FULL = (
        "MemTotal:       16384000 kB\n"
        "MemFree:         2048000 kB\n"
        "MemAvailable:    8192000 kB\n"
        "Buffers:          512000 kB\n"
        "Cached:          4096000 kB\n"
        "SwapCached:            0 kB\n"
        "SwapTotal:       2097152 kB\n"
        "SwapFree:        1048576 kB\n"
    )

    def test_meminfo_prefers_memavailable(self):
        res = parse_proc_meminfo(self.FULL)
        self.assertEqual(res["total"], 16384000 * KIB)
        self.assertEqual(res["free"], 2048000 * KIB)
        self.assertEqual(res["available"], 8192000 * KIB)
        self.assertEqual(res["buffers"], 512000 * KIB)
        self.assertEqual(res["cached"], 4096000 * KIB)
        self.assertEqual(res["swap_total"], 2097152 * KIB)
        self.assertEqual(res["swap_free"], 1048576 * KIB)
        self.assertEqual(res["swap_used"], (2097152 - 1048576) * KIB)
        self.assertEqual(res["used"], (16384000 - 8192000) * KIB)
        self.assertAlmostEqual(res["percent"], 50.0, places=6)

    def test_meminfo_without_memavailable_uses_free_buffers_cached(self):
        text = (
            "MemTotal:       1000 kB\n"
            "MemFree:         100 kB\n"
            "Buffers:          50 kB\n"
            "Cached:          150 kB\n"
        )
        res = parse_proc_meminfo(text)
        self.assertEqual(res["available"], (100 + 50 + 150) * KIB)
        self.assertEqual(res["used"], (1000 - 300) * KIB)
        self.assertAlmostEqual(res["percent"], 70.0, places=6)
        self.assertEqual(res["swap_total"], 0)
        self.assertEqual(res["swap_used"], 0)

    def test_meminfo_empty_input(self):
        res = parse_proc_meminfo("")
        self.assertEqual(res["total"], 0)
        self.assertEqual(res["available"], 0)
        self.assertEqual(res["percent"], 0.0)


class ProcNetDevTests(unittest.TestCase):
    def test_parse_proc_net_dev(self):
        text = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|"
            "bytes    packets errs drop fifo colls carrier compressed\n"
            "    lo:    1000      10    0    0    0     0          0         0"
            "     1000      10    0    0    0     0       0          0\n"
            "  eth0: 1234567    4321    0    0    0     0          0         0"
            "  7654321    1234    0    0    0     0       0          0\n"
        )
        res = parse_proc_net_dev(text)
        self.assertEqual(res, {"lo": (1000, 1000), "eth0": (1234567, 7654321)})

    def test_ignores_garbage(self):
        res = parse_proc_net_dev("garbage\n  bad: not numbers\n  eth0: 1 2 3 4 5 6 7 8 9 10\n")
        self.assertEqual(res, {"eth0": (1, 9)})


class ProcDiskstatsTests(unittest.TestCase):
    def test_parse_proc_diskstats_sectors_to_bytes(self):
        text = (
            "   8       0 sda 100 0 2000 50 200 0 4000 60 0 70 110\n"
            "   8       1 sda1 10 0 500 5 20 0 1000 6 0 7 11\n"
            " 259       0 nvme0n1 1 2 3 4 5 6 7 8 9 10 11\n"
        )
        res = parse_proc_diskstats(text)
        self.assertEqual(
            res,
            {
                "sda": (2000 * 512, 4000 * 512),
                "sda1": (500 * 512, 1000 * 512),
                "nvme0n1": (3 * 512, 7 * 512),
            },
        )

    def test_skips_short_lines(self):
        res = parse_proc_diskstats("8 0 sda 1 2 3\n\n")
        self.assertEqual(res, {})


class SsListenTests(unittest.TestCase):
    TEXT = (
        "Netid State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
        'tcp   LISTEN 0      128    0.0.0.0:22         0.0.0.0:*         '
        'users:(("sshd",pid=123,fd=3))\n'
        'tcp   LISTEN 0      128    [::]:80            [::]:*            '
        'users:(("nginx",pid=456,fd=6))\n'
        'tcp   LISTEN 0      128    127.0.0.1:6379     0.0.0.0:*         '
        'users:(("redis-server",pid=789,fd=6))\n'
        'tcp   ESTABLISHED 0   0    10.0.0.5:22        10.0.0.9:51234    '
        'users:(("sshd",pid=1000,fd=4))\n'
        "tcp   LISTEN 0      128    0.0.0.0:8080       0.0.0.0:*\n"
        'udp   UNCONN 0      0      0.0.0.0:53         0.0.0.0:*         '
        'users:(("dnsmasq",pid=321,fd=4))\n'
        'udp   UNCONN 0      0      [::]:53            [::]:*            '
        'users:(("dnsmasq",pid=321,fd=5))\n'
    )

    def test_parse_ss_listen(self):
        res = parse_ss_listen(self.TEXT)
        self.assertEqual(
            res,
            [
                {"proto": "tcp", "address": "0.0.0.0", "port": 22, "pid": 123, "process": "sshd"},
                {"proto": "tcp", "address": "::", "port": 80, "pid": 456, "process": "nginx"},
                {"proto": "tcp", "address": "127.0.0.1", "port": 6379, "pid": 789, "process": "redis-server"},
                {"proto": "tcp", "address": "0.0.0.0", "port": 8080, "pid": None, "process": ""},
                {"proto": "udp", "address": "0.0.0.0", "port": 53, "pid": 321, "process": "dnsmasq"},
                {"proto": "udp", "address": "::", "port": 53, "pid": 321, "process": "dnsmasq"},
            ],
        )

    def test_multiple_processes_takes_first(self):
        text = (
            'tcp LISTEN 0 511 0.0.0.0:80 0.0.0.0:* '
            'users:(("nginx",pid=11,fd=6),("nginx",pid=12,fd=7))\n'
        )
        res = parse_ss_listen(text)
        self.assertEqual(
            res, [{"proto": "tcp", "address": "0.0.0.0", "port": 80, "pid": 11, "process": "nginx"}]
        )

    def test_ipv6_mapped_and_empty(self):
        text = 'tcp LISTEN 0 128 [::ffff:127.0.0.1]:9000 [::]:* users:(("py",pid=5,fd=3))\n'
        res = parse_ss_listen(text)
        self.assertEqual(res[0]["address"], "::ffff:127.0.0.1")
        self.assertEqual(res[0]["port"], 9000)
        self.assertEqual(parse_ss_listen(""), [])


class UfwStatusTests(unittest.TestCase):
    ACTIVE = (
        "Status: active\n"
        "Logging: on (low)\n"
        "Default: deny (incoming), allow (outgoing), disabled (routed)\n"
        "New profiles: skip\n"
        "\n"
        "To                         Action      From\n"
        "--                         ------      ----\n"
        "22/tcp                     ALLOW IN    Anywhere\n"
        "80,443/tcp                 ALLOW IN    Anywhere\n"
        "53/udp                     DENY IN     192.168.0.0/24\n"
        "8080/tcp                   ALLOW OUT   Anywhere\n"
        "22/tcp (v6)                ALLOW IN    Anywhere (v6)\n"
    )

    def test_ufw_active_rules(self):
        res = parse_ufw_status(self.ACTIVE)
        self.assertTrue(res["enabled"])
        self.assertEqual(res["default_in"], "deny")
        self.assertEqual(res["default_out"], "allow")
        self.assertEqual(
            res["rules"],
            [
                {"id": "1", "name": "22/tcp", "direction": "in", "action": "allow", "protocol": "tcp", "port": "22", "enabled": True},
                {"id": "2", "name": "80,443/tcp", "direction": "in", "action": "allow", "protocol": "tcp", "port": "80,443", "enabled": True},
                {"id": "3", "name": "53/udp", "direction": "in", "action": "deny", "protocol": "udp", "port": "53", "enabled": True},
                {"id": "4", "name": "8080/tcp", "direction": "out", "action": "allow", "protocol": "tcp", "port": "8080", "enabled": True},
                {"id": "5", "name": "22/tcp (v6)", "direction": "in", "action": "allow", "protocol": "tcp", "port": "22", "enabled": True},
            ],
        )

    def test_ufw_numbered_output_and_limit(self):
        text = (
            "Status: active\n"
            "Default: allow (incoming), deny (outgoing), disabled (routed)\n"
            "\n"
            "To                         Action      From\n"
            "--                         ------      ----\n"
            "[ 1] 22/tcp                ALLOW IN    Anywhere\n"
            "[ 2] 80/tcp                DENY IN     10.0.0.0/8\n"
            "[ 3] 443/tcp               LIMIT IN    Anywhere\n"
        )
        res = parse_ufw_status(text)
        self.assertEqual(res["default_in"], "allow")
        self.assertEqual(res["default_out"], "deny")
        self.assertEqual([r["id"] for r in res["rules"]], ["1", "2", "3"])
        self.assertEqual(res["rules"][0]["port"], "22")
        self.assertEqual(res["rules"][1]["action"], "deny")
        self.assertEqual(res["rules"][1]["port"], "80")
        self.assertEqual(res["rules"][2]["action"], "limit")
        self.assertEqual(res["rules"][2]["port"], "443")

    def test_ufw_inactive(self):
        res = parse_ufw_status("Status: inactive\n")
        self.assertFalse(res["enabled"])
        self.assertEqual(res["rules"], [])
        self.assertEqual(res["default_in"], "")
        self.assertEqual(res["default_out"], "")

    def test_ufw_empty(self):
        res = parse_ufw_status("")
        self.assertFalse(res["enabled"])
        self.assertEqual(res["rules"], [])


class CrontabTests(unittest.TestCase):
    def test_parse_crontab(self):
        text = (
            "# m h dom mon dow command\n"
            "SHELL=/bin/bash\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            "*/5 * * * * /usr/bin/backup.sh --full\n"
            "@reboot /usr/local/bin/start-agent\n"
            "  0   2 * * 0   /usr/bin/weekly.sh arg1 arg2   \n"
            "\n"
            "# disabled\n"
            "# 0 3 * * * /usr/bin/never.sh\n"
        )
        res = parse_crontab(text)
        self.assertEqual(
            res,
            [
                {"schedule": "*/5 * * * *", "command": "/usr/bin/backup.sh --full"},
                {"schedule": "@reboot", "command": "/usr/local/bin/start-agent"},
                {"schedule": "0 2 * * 0", "command": "/usr/bin/weekly.sh arg1 arg2"},
            ],
        )

    def test_parse_crontab_empty(self):
        self.assertEqual(parse_crontab(""), [])
        self.assertEqual(parse_crontab("# only comment\n\n"), [])


class PasswdGroupTests(unittest.TestCase):
    def test_parse_passwd(self):
        text = (
            "root:x:0:0:root:/root:/bin/bash\n"
            "daemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n"
            "alice:x:1000:1000:Alice Smith,,,:/home/alice:/bin/bash\n"
            "# comment line\n"
            "malformed:x:1\n"
            "\n"
        )
        res = parse_passwd(text)
        self.assertEqual(
            res,
            [
                {"username": "root", "uid": 0, "gid": 0, "description": "root", "home": "/root", "shell": "/bin/bash"},
                {"username": "daemon", "uid": 1, "gid": 1, "description": "daemon", "home": "/usr/sbin", "shell": "/usr/sbin/nologin"},
                {"username": "alice", "uid": 1000, "gid": 1000, "description": "Alice Smith,,,", "home": "/home/alice", "shell": "/bin/bash"},
            ],
        )

    def test_parse_passwd_empty(self):
        self.assertEqual(parse_passwd(""), [])

    def test_parse_group(self):
        text = (
            "root:x:0:\n"
            "sudo:x:27:alice,bob\n"
            "adm:x:4:syslog,alice\n"
            "# comment\n"
            "badgroup:x:1\n"
            "\n"
        )
        res = parse_group(text)
        self.assertEqual(
            res,
            [
                {"name": "root", "gid": 0, "members": []},
                {"name": "sudo", "gid": 27, "members": ["alice", "bob"]},
                {"name": "adm", "gid": 4, "members": ["syslog", "alice"]},
            ],
        )

    def test_parse_group_empty(self):
        self.assertEqual(parse_group(""), [])


class NetstatWindowsTests(unittest.TestCase):
    TEXT = (
        "活动连接\n"
        "\n"
        "  协议  本地地址          外部地址        状态           PID\n"
        "  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1480\n"
        "  TCP    127.0.0.1:49712        127.0.0.1:6379         ESTABLISHED     1234\n"
        "  TCP    [::]:445               [::]:0                 LISTENING       4\n"
        "  TCP    [fe80::1%12]:1900      [fe80::2%12]:1901      ESTABLISHED     555\n"
        "  UDP    0.0.0.0:5353           *:*                                    9999\n"
        "  UDP    [::]:5353              *:*                                    9999\n"
        "Active Connections\n"
        "\n"
        "  Proto  Local Address          Foreign Address        State           PID\n"
        "  TCP    0.0.0.0:22             0.0.0.0:0              LISTENING       321\n"
    )

    def test_parse_netstat_windows(self):
        res = parse_netstat_windows(self.TEXT)
        self.assertEqual(
            res,
            [
                {"proto": "tcp", "address": "0.0.0.0", "port": 135, "remote_address": "0.0.0.0", "remote_port": 0, "state": "LISTENING", "pid": 1480},
                {"proto": "tcp", "address": "127.0.0.1", "port": 49712, "remote_address": "127.0.0.1", "remote_port": 6379, "state": "ESTABLISHED", "pid": 1234},
                {"proto": "tcp", "address": "::", "port": 445, "remote_address": "::", "remote_port": 0, "state": "LISTENING", "pid": 4},
                {"proto": "tcp", "address": "fe80::1%12", "port": 1900, "remote_address": "fe80::2%12", "remote_port": 1901, "state": "ESTABLISHED", "pid": 555},
                {"proto": "udp", "address": "0.0.0.0", "port": 5353, "remote_address": "*", "remote_port": 0, "state": "", "pid": 9999},
                {"proto": "udp", "address": "::", "port": 5353, "remote_address": "*", "remote_port": 0, "state": "", "pid": 9999},
                {"proto": "tcp", "address": "0.0.0.0", "port": 22, "remote_address": "0.0.0.0", "remote_port": 0, "state": "LISTENING", "pid": 321},
            ],
        )

    def test_parse_netstat_windows_empty(self):
        self.assertEqual(parse_netstat_windows(""), [])
        self.assertEqual(parse_netstat_windows("Active Connections\n  Proto Local Foreign State PID\n"), [])


class WinFirewallTests(unittest.TestCase):
    def test_two_rules_json_and_profile_text(self):
        rules = json.dumps(
            [
                {
                    "Name": "Test-In-TCP-80",
                    "DisplayName": "Web 80",
                    "Direction": 1,
                    "Action": 2,
                    "Enabled": 1,
                    "Profile": 4,
                    "Protocol": "TCP",
                    "LocalPort": "80",
                },
                {
                    "Name": "Test-Out-UDP-53",
                    "DisplayName": "DNS Out",
                    "Direction": 2,
                    "Action": 4,
                    "Enabled": 2,
                    "Profile": 4,
                    "Protocol": "UDP",
                    "LocalPort": "53",
                },
            ],
            ensure_ascii=False,
        )
        profile_text = (
            "Domain True Block Allow\n"
            "Private False Block Allow\n"
            "Public True Block Allow\n"
        )
        res = normalize_win_firewall(rules, profile_text)
        self.assertTrue(res["enabled"])
        self.assertEqual(res["default_in"], "block")
        self.assertEqual(res["default_out"], "allow")
        self.assertEqual(
            res["profiles"],
            [
                {"name": "Domain", "enabled": True, "default_in": "block", "default_out": "allow"},
                {"name": "Private", "enabled": False, "default_in": "block", "default_out": "allow"},
                {"name": "Public", "enabled": True, "default_in": "block", "default_out": "allow"},
            ],
        )
        self.assertEqual(
            res["rules"],
            [
                {"id": "Test-In-TCP-80", "name": "Web 80", "direction": "in", "action": "allow", "protocol": "tcp", "port": "80", "enabled": True},
                {"id": "Test-Out-UDP-53", "name": "DNS Out", "direction": "out", "action": "block", "protocol": "udp", "port": "53", "enabled": False},
            ],
        )

    def test_rules_and_ports_merge_with_profile_json(self):
        payload = {
            "rules": [
                {"Name": "R1", "DisplayName": "Rule One", "Direction": "Inbound", "Action": "Allow", "Enabled": "True", "InstanceID": "R1"},
                {"Name": "R2", "DisplayName": "", "Direction": "Outbound", "Action": "Block", "Enabled": False, "InstanceID": "R2"},
            ],
            "ports": [
                {"InstanceID": "R1", "Protocol": "TCP", "LocalPort": "8080,8443"},
                {"InstanceID": "R2", "Protocol": "Any", "LocalPort": "Any"},
            ],
        }
        profile_json = json.dumps(
            [
                {"Name": "Domain", "Enabled": 1, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
                {"Name": "Private", "Enabled": 0, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
                {"Name": "Public", "Enabled": 0, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
            ]
        )
        res = normalize_win_firewall(json.dumps(payload), profile_json)
        self.assertTrue(res["enabled"])
        self.assertEqual(res["default_in"], "block")
        self.assertEqual(res["default_out"], "allow")
        self.assertEqual(
            res["profiles"],
            [
                {"name": "Domain", "enabled": True, "default_in": "block", "default_out": "allow"},
                {"name": "Private", "enabled": False, "default_in": "block", "default_out": "allow"},
                {"name": "Public", "enabled": False, "default_in": "block", "default_out": "allow"},
            ],
        )
        self.assertEqual(
            res["rules"],
            [
                {"id": "R1", "name": "Rule One", "direction": "in", "action": "allow", "protocol": "tcp", "port": "8080,8443", "enabled": True},
                {"id": "R2", "name": "R2", "direction": "out", "action": "block", "protocol": "any", "port": "", "enabled": False},
            ],
        )

    def test_single_rule_object_and_empty_profile(self):
        rule = json.dumps({"Name": "Solo", "DisplayName": "Solo Rule", "Direction": 1, "Action": 2, "Enabled": 1})
        res = normalize_win_firewall(rule, "")
        self.assertFalse(res["enabled"])
        self.assertEqual(res["default_in"], "")
        self.assertEqual(res["default_out"], "")
        self.assertEqual(res["profiles"], [])
        self.assertEqual(
            res["rules"],
            [{"id": "Solo", "name": "Solo Rule", "direction": "in", "action": "allow", "protocol": "any", "port": "", "enabled": True}],
        )

    def test_empty_inputs(self):
        res = normalize_win_firewall("")
        self.assertEqual(
            res,
            {"enabled": False, "default_in": "", "default_out": "", "profiles": [], "rules": []},
        )


if __name__ == "__main__":
    unittest.main()
