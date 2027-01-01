"""Task 9 测试：Docker、网络、防火墙（解析器、双平台后端与 API）。

- 纯解析器测试：ip -j / ip 文本 / ip route / resolv.conf、docker ps/images JSON 行、
  ss 连接、Windows netstat / 网络配置 / 防火墙归一化、firewalld / nft、ufw 注释规则、
  防火墙规则校验（normalize_firewall_rule）。
- 后端单元测试：mock 子进程 / PowerShell，不触碰真实系统；Linux ufw/firewalld/nft
  探测与写命令 argv；Windows 防火墙 / netstat / 进程名缓存。
- API 集成测试：真实 HTTP；mock 后端方法验证参数归一、审计、错误映射；
  Windows 实机只读断言（网络、防火墙、docker status）。
- 不修改真实防火墙、不执行真实 docker 动作、不启停容器。
"""

from __future__ import annotations

import base64
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from ayane_panel.auth import COOKIE_NAME
from ayane_panel.config import DEFAULTS, hash_password, save_config
from ayane_panel.httpd import PanelHTTPServer, build_app
from ayane_panel.platforms import docker_cli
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
from ayane_panel.platforms.detect import get_backend
from ayane_panel.platforms.linux import LinuxBackend
from ayane_panel.platforms.windows import WindowsBackend

USERNAME = "admin"
PASSWORD = "correct-horse-8"
PASSWORD_HASH = hash_password(PASSWORD)

CONTAINER_KEYS = {"id", "name", "image", "state", "status", "ports", "created"}
IMAGE_KEYS = {"id", "repository", "tag", "size", "created"}
PORT_KEYS = {"proto", "address", "port", "pid", "process"}
CONN_KEYS = {"proto", "local", "remote", "state", "pid", "process"}
IFACE_KEYS = {"name", "mac", "addresses", "up"}
FW_KEYS = {
    "backend",
    "enabled",
    "default_in",
    "default_out",
    "can_toggle",
    "can_add",
    "can_delete",
    "rules",
}
FW_RULE_KEYS = {"id", "name", "direction", "action", "protocol", "port", "enabled"}

# ---------------------------------------------------------------------------
# 固定样例
# ---------------------------------------------------------------------------

IP_ADDR_JSON = json.dumps(
    [
        {
            "ifindex": 1,
            "ifname": "lo",
            "flags": ["LOOPBACK", "UP", "LOWER_UP"],
            "mtu": 65536,
            "operstate": "UNKNOWN",
            "address": "00:00:00:00:00:00",
            "addr_info": [
                {"family": "inet", "local": "127.0.0.1", "prefixlen": 8, "scope": "host"},
                {"family": "inet6", "local": "::1", "prefixlen": 128, "scope": "host"},
            ],
        },
        {
            "ifindex": 2,
            "ifname": "eth0",
            "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
            "mtu": 1500,
            "operstate": "UP",
            "address": "00:11:22:33:44:55",
            "addr_info": [
                {"family": "inet", "local": "192.168.1.10", "prefixlen": 24, "scope": "global"},
                {
                    "family": "inet6",
                    "local": "fe80::211:22ff:fe33:4455",
                    "prefixlen": 64,
                    "scope": "link",
                },
            ],
        },
        {
            "ifindex": 3,
            "ifname": "eth1",
            "flags": ["BROADCAST", "MULTICAST"],
            "mtu": 1500,
            "operstate": "DOWN",
            "address": "AA:BB:CC:DD:EE:FF",
            "addr_info": [],
        },
    ]
)

IP_ADDR_TEXT = (
    "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN group default qlen 1000\n"
    "    link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00\n"
    "    inet 127.0.0.1/8 scope host lo\n"
    "       valid_lft forever preferred_lft forever\n"
    "    inet6 ::1/128 scope host\n"
    "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc fq_codel state UP group default qlen 1000\n"
    "    link/ether 00:11:22:33:44:55 brd ff:ff:ff:ff:ff:ff\n"
    "    inet 192.168.1.10/24 brd 192.168.1.255 scope global dynamic eth0\n"
    "    inet6 fe80::211:22ff:fe33:4455/64 scope link\n"
    "3: eth1: <BROADCAST,MULTICAST> mtu 1500 qdisc noop state DOWN group default qlen 1000\n"
    "    link/ether aa:bb:cc:dd:ee:ff brd ff:ff:ff:ff:ff:ff\n"
    "4: veth0@if5: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP group default\n"
    "    link/ether 02:42:ac:11:00:02 brd ff:ff:ff:ff:ff:ff\n"
    "    inet 172.17.0.2/16 scope global veth0\n"
)

IP_ROUTE_JSON = json.dumps(
    [
        {"dst": "default", "gateway": "192.168.1.1", "dev": "eth0", "protocol": "dhcp", "metric": 100},
        {"dst": "default", "gateway": "fe80::1", "dev": "eth0", "metric": 1024},
        {"dst": "default", "dev": "wg0", "scope": "link"},
    ]
)

IP_ROUTE_TEXT = (
    "default via 192.168.1.1 dev eth0 proto dhcp src 192.168.1.10 metric 100\n"
    "default via 10.0.0.1 dev wg0 metric 600\n"
    "default dev ppp0 scope link\n"
)

DOCKER_PS_LINES = "\n".join(
    [
        json.dumps(
            {
                "ID": "abc123def456",
                "Names": "web",
                "Image": "nginx:latest",
                "State": "running",
                "Status": "Up 2 hours",
                "Ports": "0.0.0.0:80->80/tcp, :::80->80/tcp",
                "CreatedAt": "2026-12-30 10:00:00 +0800 CST",
            }
        ),
        "",
        "not-json-garbage",
        json.dumps(
            {
                "ID": "def789",
                "Names": "db",
                "Image": "postgres:16",
                "State": "exited",
                "Status": "Exited (0) 5 minutes ago",
                "Ports": "",
                "CreatedAt": "2026-12-29 09:00:00 +0800 CST",
            }
        ),
    ]
)

DOCKER_IMAGES_LINES = "\n".join(
    [
        json.dumps(
            {
                "ID": "sha256:1111",
                "Repository": "nginx",
                "Tag": "latest",
                "Size": "187MB",
                "CreatedSince": "2 weeks ago",
            }
        ),
        json.dumps(
            {
                "ID": "sha256:2222",
                "Repository": "postgres",
                "Tag": "16",
                "Size": "432MB",
                "CreatedSince": "1 month ago",
            }
        ),
    ]
)

NETSTAT_TEXT = (
    "活动连接\n"
    "\n"
    "  协议  本地地址          外部地址        状态           PID\n"
    "  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1480\n"
    "  TCP    0.0.0.0:22             0.0.0.0:0              LISTENING       321\n"
    "  TCP    127.0.0.1:49712        127.0.0.1:6379         ESTABLISHED     1234\n"
    "  TCP    [::]:445               [::]:0                 LISTENING       4\n"
    "  TCP    [fe80::1%12]:1900      [fe80::2%12]:1901      ESTABLISHED     555\n"
    "  TCP    10.0.0.5:50000         10.0.0.9:443           TIME_WAIT       777\n"
    "  UDP    0.0.0.0:5353           *:*                                    9999\n"
    "Active Connections\n"
    "\n"
    "  Proto  Local Address          Foreign Address        State           PID\n"
    "  TCP    0.0.0.0:8080           0.0.0.0:0              LISTENING       888\n"
    "  TCP    192.168.1.5:50001      1.1.1.1:443            ESTABLISHED     4321\n"
)

SS_LISTEN_TEXT = (
    'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=123,fd=3))\n'
    'tcp LISTEN 0 511 [::]:80 [::]:* users:(("nginx",pid=456,fd=6))\n'
    "udp UNCONN 0 0 0.0.0.0:53 0.0.0.0:*\n"
)

SS_CONN_TEXT = (
    'tcp ESTAB 0 0 127.0.0.1:443 127.0.0.1:54321 users:(("nginx",pid=400,fd=9))\n'
    'tcp ESTAB 0 0 [::1]:8080 [::1]:50000 users:(("app",pid=500,fd=4))\n'
    "tcp TIME-WAIT 0 0 10.0.0.1:80 10.0.0.2:12345\n"
)

NETCFG_RAW = {
    "adapters": [
        {"Name": "WLAN", "MacAddress": "90-78-41-05-17-10", "Status": "Up", "InterfaceIndex": 19},
        {"Name": "Ethernet", "MacAddress": "00-15-5D-D2-3E-F7", "Status": "Disconnected", "InterfaceIndex": 7},
        {"Name": "Loopback", "MacAddress": "", "Status": "Up", "InterfaceIndex": 1},
    ],
    "addrs": [
        {"InterfaceAlias": "WLAN", "InterfaceIndex": 19, "AddressFamily": 2, "IPAddress": "192.168.0.42", "PrefixLength": 24},
        {"InterfaceAlias": "WLAN", "InterfaceIndex": 19, "AddressFamily": 23, "IPAddress": "fe80::fb6c:3909:f014:a2a2%19", "PrefixLength": 64},
        {"InterfaceAlias": "Loopback", "InterfaceIndex": 1, "AddressFamily": 2, "IPAddress": "127.0.0.1", "PrefixLength": 8},
    ],
    "routes": [
        {"NextHop": "192.168.0.1", "InterfaceAlias": "WLAN", "RouteMetric": 0, "DestinationPrefix": "0.0.0.0/0"},
        {"NextHop": "fe80::4a5f:8ff:fed3:3bf7", "InterfaceAlias": "WLAN", "RouteMetric": 256, "DestinationPrefix": "::/0"},
        {"NextHop": "", "InterfaceAlias": "WLAN", "RouteMetric": 0, "DestinationPrefix": "0.0.0.0/0"},
    ],
    "dns": [
        {"InterfaceAlias": "WLAN", "ServerAddresses": ["192.168.0.1", "8.8.8.8"]},
        {"InterfaceAlias": "WLAN", "ServerAddresses": ["192.168.0.1", "1.1.1.1"]},
        {"InterfaceAlias": "Ethernet", "ServerAddresses": []},
    ],
}

UFW_VERBOSE = (
    "Status: active\n"
    "Logging: on (low)\n"
    "Default: deny (incoming), allow (outgoing), disabled (routed)\n"
    "New profiles: skip\n"
    "\n"
    "To                         Action      From\n"
    "--                         ------      ----\n"
    "22/tcp                     ALLOW IN    Anywhere\n"
    "80,443/tcp (Nginx Full)    ALLOW IN    Anywhere\n"
    "53/udp                     DENY IN     192.168.0.0/24\n"
    "8080/tcp                   ALLOW OUT   Anywhere\n"
    "22/tcp (v6)                ALLOW IN    Anywhere (v6)\n"
)

#: ``ufw status numbered``：权威规则编号（IPv4/IPv6 重复条目各占独立编号，
#: 路由规则为 ``ALLOW FWD``）。
UFW_NUMBERED = (
    "\n"
    "     To                         Action      From\n"
    "     --                         ------      ----\n"
    "[ 1] 22/tcp                     ALLOW IN    Anywhere\n"
    "[ 2] 80,443/tcp (Nginx Full)    ALLOW IN    Anywhere\n"
    "[ 3] 53/udp                     DENY IN     192.168.0.0/24\n"
    "[ 4] 8080/tcp                   ALLOW OUT   Anywhere\n"
    "[ 5] 22/tcp (v6)                ALLOW IN    Anywhere (v6)\n"
    "[ 6] 80,443/tcp (v6)            ALLOW IN    Anywhere (v6)\n"
    "[ 7] 10.0.0.0/24 on eth0        ALLOW FWD   192.168.0.0/24\n"
    "[ 8] OpenSSH                    ALLOW IN    Anywhere\n"
)

#: 报告中 Windows 实机真实存在的规则 Name 样例（旧正则误拒）。
WIN_RULE_NAME_PROMPT = (
    r"TCP Query User{F9B08415-6A9D-4F0C-9A52-F7B202FB12D8}C:\123盘\123pan\123pan.exe"
)
WIN_RULE_NAME_LONG = (
    "HNS Container Networking - ICS DNS (TCP-In) - "
    "C08CB7B8-1111-2222-3333-444455556666 - " + "0" * 48
)
#: 含 Unicode 智能引号 U+2019 的真实风格规则名（NTFS 文件名合法）。
WIN_RULE_NAME_SMART = "TCP Query User{GUID}C:\\Bob\u2019s Tools\\app.exe"
#: PowerShell 智能引号注入载荷：旧 ``'...'`` 引用会把它拆成第二条语句。
WIN_RULE_NAME_INJECT = "a\u2019 ; Write-Output INJECTED ; #"
PS_SMART_QUOTES = "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f"
_PS_B64_RE = re.compile(
    r"^\(\[Text\.Encoding\]::UTF8\.GetString\(\[Convert\]::FromBase64String\('([A-Za-z0-9+/=]+)'\)\)\)\Z"
)

FIREWALLD_LIST_ALL = (
    "public (active)\n"
    "  target: default\n"
    "  icmp-block-inversion: no\n"
    "  interfaces: eth0\n"
    "  sources:\n"
    "  services: dhcpv6-client ssh\n"
    "  ports: 80/tcp 443/tcp 53/udp\n"
    "  protocols:\n"
    "  forward: yes\n"
    "  masquerade: no\n"
    "  rich rules:\n"
)

NFT_JSON = json.dumps(
    {
        "nftables": [
            {"metainfo": {"version": "1.0.2", "release_name": "Lester Gooch"}},
            {"table": {"family": "inet", "name": "filter"}},
            {
                "chain": {
                    "family": "inet",
                    "table": "filter",
                    "name": "input",
                    "type": "filter",
                    "hook": "input",
                    "prio": 0,
                    "policy": "drop",
                }
            },
            {
                "chain": {
                    "family": "inet",
                    "table": "filter",
                    "name": "output",
                    "type": "filter",
                    "hook": "output",
                    "prio": 100,
                    "policy": "accept",
                }
            },
            {
                "rule": {
                    "family": "inet",
                    "table": "filter",
                    "chain": "input",
                    "expr": [
                        {
                            "match": {
                                "op": "==",
                                "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                                "right": 80,
                            }
                        },
                        {"accept": None},
                    ],
                }
            },
            {
                "rule": {
                    "family": "inet",
                    "table": "filter",
                    "chain": "input",
                    "expr": [
                        {
                            "match": {
                                "op": "==",
                                "left": {"payload": {"protocol": "udp", "field": "dport"}},
                                "right": 53,
                            }
                        },
                        {"drop": None},
                    ],
                }
            },
            {
                "rule": {
                    "family": "inet",
                    "table": "filter",
                    "chain": "output",
                    "expr": [{"accept": None}],
                }
            },
        ]
    }
)


# ---------------------------------------------------------------------------
# 纯解析器
# ---------------------------------------------------------------------------


class ParserTests(unittest.TestCase):
    def test_parse_ip_json_interfaces(self):
        result = parsers.parse_ip_addr_json(IP_ADDR_JSON)
        self.assertEqual(len(result), 3)
        for iface in result:
            self.assertEqual(set(iface.keys()), IFACE_KEYS)
        lo, eth0, eth1 = result
        self.assertEqual(lo["name"], "lo")
        self.assertEqual(lo["mac"], "00:00:00:00:00:00")
        self.assertTrue(lo["up"])
        self.assertEqual(
            lo["addresses"],
            [
                {"family": "ipv4", "address": "127.0.0.1", "prefix": 8},
                {"family": "ipv6", "address": "::1", "prefix": 128},
            ],
        )
        self.assertEqual(eth0["name"], "eth0")
        self.assertEqual(eth0["mac"], "00:11:22:33:44:55")
        self.assertTrue(eth0["up"])
        self.assertEqual(eth0["addresses"][0], {"family": "ipv4", "address": "192.168.1.10", "prefix": 24})
        self.assertEqual(eth0["addresses"][1]["family"], "ipv6")
        self.assertEqual(eth0["addresses"][1]["prefix"], 64)
        # 大小写 MAC 归一为小写
        self.assertEqual(eth1["mac"], "aa:bb:cc:dd:ee:ff")
        self.assertFalse(eth1["up"])
        self.assertEqual(eth1["addresses"], [])
        self.assertEqual(parsers.parse_ip_addr_json(""), [])
        self.assertEqual(parsers.parse_ip_addr_json("not json"), [])
        self.assertEqual(parsers.parse_ip_addr_json("{}"), [])

    def test_parse_ip_addr_text_fallback(self):
        result = parsers.parse_ip_addr_text(IP_ADDR_TEXT)
        by_name = {item["name"]: item for item in result}
        self.assertEqual(set(by_name), {"lo", "eth0", "eth1", "veth0"})
        self.assertTrue(by_name["lo"]["up"])
        self.assertEqual(by_name["lo"]["mac"], "00:00:00:00:00:00")
        self.assertEqual(by_name["eth0"]["mac"], "00:11:22:33:44:55")
        self.assertTrue(by_name["eth0"]["up"])
        self.assertEqual(
            by_name["eth0"]["addresses"],
            [
                {"family": "ipv4", "address": "192.168.1.10", "prefix": 24},
                {"family": "ipv6", "address": "fe80::211:22ff:fe33:4455", "prefix": 64},
            ],
        )
        self.assertFalse(by_name["eth1"]["up"])
        self.assertEqual(by_name["eth1"]["addresses"], [])
        # @ifN 形式接口名
        self.assertEqual(by_name["veth0"]["addresses"][0]["address"], "172.17.0.2")
        self.assertTrue(by_name["veth0"]["up"])
        self.assertEqual(parsers.parse_ip_addr_text(""), [])

    def test_parse_ip_route_json_and_text(self):
        routes = parsers.parse_ip_route_json(IP_ROUTE_JSON)
        self.assertEqual(
            routes,
            [
                {"address": "192.168.1.1", "device": "eth0", "metric": 100},
                {"address": "fe80::1", "device": "eth0", "metric": 1024},
            ],
        )
        self.assertEqual(parsers.parse_ip_route_json("[]"), [])
        self.assertEqual(parsers.parse_ip_route_json("bad"), [])
        text_routes = parsers.parse_ip_route_text(IP_ROUTE_TEXT)
        self.assertEqual(
            text_routes,
            [
                {"address": "192.168.1.1", "device": "eth0", "metric": 100},
                {"address": "10.0.0.1", "device": "wg0", "metric": 600},
            ],
        )
        self.assertEqual(parsers.parse_ip_route_text(""), [])

    def test_parse_resolv_conf(self):
        text = (
            "# generated\n"
            "search example.com\n"
            "nameserver 192.168.1.1\n"
            "nameserver 8.8.8.8\n"
            "nameserver 1.1.1.1\n"
            "nameserver 8.8.8.8\n"
            "options edns0\n"
            "nameserver\n"
        )
        self.assertEqual(
            parsers.parse_resolv_conf(text),
            ["192.168.1.1", "8.8.8.8", "1.1.1.1"],
        )
        self.assertEqual(parsers.parse_resolv_conf(""), [])

    def test_docker_ps_json_lines(self):
        containers = parsers.parse_docker_ps_json(DOCKER_PS_LINES)
        self.assertEqual(len(containers), 2)
        for container in containers:
            self.assertEqual(set(container.keys()), CONTAINER_KEYS)
        self.assertEqual(
            containers[0],
            {
                "id": "abc123def456",
                "name": "web",
                "image": "nginx:latest",
                "state": "running",
                "status": "Up 2 hours",
                "ports": "0.0.0.0:80->80/tcp, :::80->80/tcp",
                "created": "2026-12-30 10:00:00 +0800 CST",
            },
        )
        self.assertEqual(containers[1]["name"], "db")
        self.assertEqual(containers[1]["state"], "exited")
        self.assertEqual(containers[1]["ports"], "")
        self.assertEqual(parsers.parse_docker_ps_json(""), [])
        self.assertEqual(parsers.parse_docker_ps_json(None), [])
        self.assertEqual(parsers.parse_docker_ps_json("garbage\n{}"), [])

    def test_docker_images_json_lines(self):
        images = parsers.parse_docker_images_json(DOCKER_IMAGES_LINES)
        self.assertEqual(len(images), 2)
        for image in images:
            self.assertEqual(set(image.keys()), IMAGE_KEYS)
        self.assertEqual(
            images[0],
            {
                "id": "sha256:1111",
                "repository": "nginx",
                "tag": "latest",
                "size": "187MB",
                "created": "2 weeks ago",
            },
        )
        self.assertEqual(images[1]["repository"], "postgres")
        self.assertEqual(parsers.parse_docker_images_json(""), [])
        self.assertEqual(parsers.parse_docker_images_json("[]"), [])

    def test_netstat_parse_listening_established(self):
        rows = parsers.parse_netstat_windows(NETSTAT_TEXT)
        self.assertGreaterEqual(len(rows), 9)
        proc_map = {1480: "svchost", 321: "sshd", 1234: "redis", 888: "httpd", 4321: "chrome"}
        listening = parsers.netstat_listening_ports(NETSTAT_TEXT, proc_map)
        self.assertEqual(
            [(p["port"], p["proto"], p["address"]) for p in listening],
            [(22, "tcp", "0.0.0.0"), (135, "tcp", "0.0.0.0"), (445, "tcp", "::"), (8080, "tcp", "0.0.0.0")],
        )
        for port in listening:
            self.assertEqual(set(port.keys()), PORT_KEYS)
            self.assertIsInstance(port["port"], int)
            self.assertIsInstance(port["pid"], int)
            self.assertIsInstance(port["process"], str)
        by_port = {p["port"]: p for p in listening}
        self.assertEqual(by_port[22]["pid"], 321)
        self.assertEqual(by_port[22]["process"], "sshd")
        self.assertEqual(by_port[135]["process"], "svchost")
        self.assertEqual(by_port[445]["process"], "")  # 无映射
        self.assertEqual(by_port[8080]["process"], "httpd")

        conns = parsers.netstat_connections(NETSTAT_TEXT, proc_map)
        self.assertEqual(len(conns), 3)
        for conn in conns:
            self.assertEqual(set(conn.keys()), CONN_KEYS)
            self.assertEqual(conn["state"], "established")
            self.assertIsInstance(conn["local"], str)
            self.assertIsInstance(conn["remote"], str)
        self.assertEqual(
            conns[0],
            {
                "proto": "tcp",
                "local": "127.0.0.1:49712",
                "remote": "127.0.0.1:6379",
                "state": "established",
                "pid": 1234,
                "process": "redis",
            },
        )
        self.assertEqual(conns[1]["local"], "[fe80::1%12]:1900")
        self.assertEqual(conns[1]["remote"], "[fe80::2%12]:1901")
        self.assertEqual(conns[2]["pid"], 4321)
        self.assertEqual(conns[2]["process"], "chrome")
        # limit 截断
        limited = parsers.netstat_connections(NETSTAT_TEXT, proc_map, limit=2)
        self.assertEqual(len(limited), 2)
        self.assertEqual(limited[0]["pid"], 1234)
        # 无进程映射时 process 为空串
        self.assertEqual(parsers.netstat_listening_ports(NETSTAT_TEXT)[0]["process"], "")
        self.assertEqual(parsers.netstat_connections("", {}), [])
        self.assertEqual(parsers.netstat_listening_ports(""), [])

    def test_parse_ss_connections_and_endpoint(self):
        conns = parsers.parse_ss_connections(SS_CONN_TEXT)
        self.assertEqual(len(conns), 2)
        self.assertEqual(
            conns[0],
            {
                "proto": "tcp",
                "local": "127.0.0.1:443",
                "remote": "127.0.0.1:54321",
                "state": "established",
                "pid": 400,
                "process": "nginx",
            },
        )
        self.assertEqual(conns[1]["local"], "[::1]:8080")
        self.assertEqual(conns[1]["remote"], "[::1]:50000")
        self.assertEqual(conns[1]["pid"], 500)
        self.assertEqual(len(parsers.parse_ss_connections(SS_CONN_TEXT, limit=1)), 1)
        self.assertEqual(parsers.parse_ss_connections("", limit=5), [])
        self.assertEqual(parsers.parse_ss_connections(
            "tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:((\"sshd\",pid=1,fd=3))\n"
        ), [])
        self.assertEqual(parsers.format_endpoint("0.0.0.0", 80), "0.0.0.0:80")
        self.assertEqual(parsers.format_endpoint("::", 443), "[::]:443")
        self.assertEqual(parsers.format_endpoint("*", 0), "*:*")
        self.assertEqual(parsers.format_endpoint("*", 6379), "*:6379")
        self.assertEqual(parsers.format_endpoint("", 80), "")

    def test_normalize_windows_net_config(self):
        info = parsers.normalize_windows_net_config(NETCFG_RAW)
        self.assertEqual(set(info.keys()), {"interfaces", "gateways", "dns"})
        by_name = {item["name"]: item for item in info["interfaces"]}
        self.assertEqual(set(by_name), {"WLAN", "Ethernet", "Loopback"})
        wlan = by_name["WLAN"]
        self.assertEqual(set(wlan.keys()), IFACE_KEYS)
        self.assertEqual(wlan["mac"], "90:78:41:05:17:10")
        self.assertTrue(wlan["up"])
        self.assertEqual(
            wlan["addresses"],
            [
                {"family": "ipv4", "address": "192.168.0.42", "prefix": 24},
                {"family": "ipv6", "address": "fe80::fb6c:3909:f014:a2a2%19", "prefix": 64},
            ],
        )
        self.assertFalse(by_name["Ethernet"]["up"])
        self.assertEqual(by_name["Ethernet"]["addresses"], [])
        self.assertEqual(by_name["Loopback"]["addresses"][0]["address"], "127.0.0.1")
        self.assertEqual(by_name["Loopback"]["mac"], "")
        self.assertEqual(
            info["gateways"],
            [
                {"address": "192.168.0.1", "device": "WLAN", "metric": 0},
                {"address": "fe80::4a5f:8ff:fed3:3bf7", "device": "WLAN", "metric": 256},
            ],
        )
        self.assertEqual(info["dns"], ["192.168.0.1", "8.8.8.8", "1.1.1.1"])
        # 单对象 / 空 / 坏数据
        empty = parsers.normalize_windows_net_config(None)
        self.assertEqual(empty, {"interfaces": [], "gateways": [], "dns": []})
        single = parsers.normalize_windows_net_config(
            {
                "adapters": {"Name": "WLAN", "MacAddress": "AA-BB", "Status": "Up"},
                "addrs": {"InterfaceAlias": "WLAN", "AddressFamily": 2, "IPAddress": "10.0.0.2", "PrefixLength": 8},
                "routes": {"NextHop": "10.0.0.1", "InterfaceAlias": "WLAN", "RouteMetric": 5},
                "dns": {"InterfaceAlias": "WLAN", "ServerAddresses": ["10.0.0.1"]},
            }
        )
        self.assertEqual(len(single["interfaces"]), 1)
        self.assertEqual(single["interfaces"][0]["mac"], "aa:bb")
        self.assertEqual(single["gateways"], [{"address": "10.0.0.1", "device": "WLAN", "metric": 5}])
        self.assertEqual(single["dns"], ["10.0.0.1"])

    def test_parse_windows_process_names(self):
        mapping = parsers.parse_windows_process_names(
            [{"Id": 4, "ProcessName": "System"}, {"Id": 321, "ProcessName": "sshd"}, {"Id": "bad"}]
        )
        self.assertEqual(mapping, {4: "System", 321: "sshd"})
        self.assertEqual(
            parsers.parse_windows_process_names({"Id": 100, "ProcessName": "app"}), {100: "app"}
        )
        self.assertEqual(parsers.parse_windows_process_names(None), {})
        self.assertEqual(parsers.parse_windows_process_names([]), {})

    def test_ufw_annotated_and_interface_rules(self):
        text = (
            "Status: active\n"
            "Default: deny (incoming), allow (outgoing), disabled (routed)\n"
            "\n"
            "To                         Action      From\n"
            "--                         ------      ----\n"
            "[ 1] 80,443/tcp (Nginx Full) ALLOW IN    Anywhere\n"
            "[ 2] 22/tcp (OpenSSH)         ALLOW IN    Anywhere\n"
            "[ 3] 22/tcp on eth0           ALLOW IN    Anywhere\n"
            "[ 4] 8000:9000/tcp            ALLOW OUT   Anywhere\n"
            "[ 5] OpenSSH                  ALLOW IN    Anywhere\n"
            "[ 6] 10.0.0.0/24 on eth0      ALLOW FWD   192.168.0.0/24\n"
        )
        res = parsers.parse_ufw_status(text)
        self.assertTrue(res["enabled"])
        self.assertEqual(res["default_in"], "deny")
        self.assertEqual(res["default_out"], "allow")
        rules = {r["id"]: r for r in res["rules"]}
        self.assertEqual(set(rules), {"1", "2", "3", "4", "5", "6"})
        self.assertEqual((rules["1"]["port"], rules["1"]["protocol"]), ("80,443", "tcp"))
        self.assertEqual(rules["1"]["name"], "80,443/tcp (Nginx Full)")
        self.assertEqual((rules["2"]["port"], rules["2"]["protocol"]), ("22", "tcp"))
        self.assertEqual((rules["3"]["port"], rules["3"]["protocol"]), ("22", "tcp"))
        self.assertEqual(rules["3"]["name"], "22/tcp on eth0")
        self.assertEqual((rules["4"]["port"], rules["4"]["protocol"], rules["4"]["direction"]), ("8000:9000", "tcp", "out"))
        self.assertEqual((rules["5"]["port"], rules["5"]["protocol"]), ("", "any"))
        # ALLOW FWD 路由规则：direction=fwd，To 为网络地址而不是端口
        self.assertEqual(
            (rules["6"]["direction"], rules["6"]["action"], rules["6"]["port"], rules["6"]["protocol"]),
            ("fwd", "allow", "", "any"),
        )
        self.assertEqual(rules["6"]["name"], "10.0.0.0/24 on eth0")
        for rule in res["rules"]:
            self.assertEqual(set(rule.keys()), FW_RULE_KEYS)

        # 权威编号解析：仅 [ N] 行；非编号规则行忽略；v6 重复条目与 FWD 行保留真实编号
        numbered_text = (
            "Status: active\n"
            "     To                         Action      From\n"
            "     --                         ------      ----\n"
            "80/tcp                         ALLOW IN    Anywhere\n"
            "[ 1] 22/tcp                     ALLOW IN    Anywhere\n"
            "[ 2] 22/tcp (v6)                ALLOW IN    Anywhere (v6)\n"
            "[ 3] 10.0.0.0/24 on eth0        ALLOW FWD   192.168.0.0/24\n"
            "[ 7] 8080/tcp                   ALLOW OUT   Anywhere\n"
        )
        numbered = parsers.parse_ufw_numbered(numbered_text)
        self.assertEqual([r["id"] for r in numbered], ["1", "2", "3", "7"])
        by_id = {r["id"]: r for r in numbered}
        self.assertEqual((by_id["1"]["port"], by_id["1"]["protocol"], by_id["1"]["direction"]), ("22", "tcp", "in"))
        self.assertEqual((by_id["2"]["port"], by_id["2"]["name"]), ("22", "22/tcp (v6)"))
        self.assertEqual((by_id["3"]["direction"], by_id["3"]["port"], by_id["3"]["protocol"]), ("fwd", "", "any"))
        self.assertEqual((by_id["7"]["direction"], by_id["7"]["action"], by_id["7"]["port"]), ("out", "allow", "8080"))
        self.assertEqual(parsers.parse_ufw_numbered(""), [])
        self.assertEqual(parsers.parse_ufw_numbered("Status: inactive\n"), [])

    def test_firewalld_and_nft_parsers(self):
        fd = parsers.parse_firewalld_list_all(FIREWALLD_LIST_ALL)
        self.assertEqual(fd["zone"], "public")
        self.assertTrue(fd["active"])
        self.assertEqual(fd["target"], "default")
        self.assertEqual(fd["services"], ["dhcpv6-client", "ssh"])
        self.assertEqual(fd["ports"], ["80/tcp", "443/tcp", "53/udp"])
        self.assertEqual(parsers.parse_firewalld_list_all("")["zone"], "")
        self.assertEqual(parsers.parse_firewalld_list_all("")["ports"], [])

        nft = parsers.parse_nft_ruleset_json(NFT_JSON)
        self.assertEqual(nft["tables"], 1)
        self.assertEqual(len(nft["chains"]), 2)
        self.assertEqual(nft["default_in"], "block")
        self.assertEqual(len(nft["rules"]), 3)
        for rule in nft["rules"]:
            self.assertEqual(set(rule.keys()), FW_RULE_KEYS)
        r0, r1, r2 = nft["rules"]
        self.assertEqual(r0["port"], "80")
        self.assertEqual(r0["protocol"], "tcp")
        self.assertEqual(r0["action"], "allow")
        self.assertEqual(r0["direction"], "in")
        self.assertEqual(r0["id"], "inet:filter:input:1")
        self.assertIn("80", r0["name"])
        self.assertEqual((r1["port"], r1["protocol"], r1["action"]), ("53", "udp", "block"))
        self.assertEqual((r2["direction"], r2["action"], r2["protocol"]), ("out", "allow", "any"))
        self.assertEqual(parsers.parse_nft_ruleset_json("bad")["rules"], [])
        self.assertEqual(parsers.parse_nft_ruleset_json("")["default_in"], "")


# ---------------------------------------------------------------------------
# Docker CLI 封装
# ---------------------------------------------------------------------------


class DockerTests(unittest.TestCase):
    def test_docker_action_validation(self):
        # 非法容器 id / 动作：一律 InvalidArg，且不启动子进程
        invalid_ids = [
            "x; rm -rf /",
            "",
            " ",
            "a b",
            "-abc",
            "abc/def",
            "../etc",
            "abc;id",
            "abc|id",
            "abc$(id)",
            "abc\n",
            "abc\r",
            "a" * 129,
            "名字",
            None,
            123,
            True,
        ]
        for bad in invalid_ids:
            with self.assertRaises(InvalidArg, msg=repr(bad)):
                docker_cli.validate_container_id(bad)
        for good in ("a", "abc123def456", "my_container-1.2", "A" * 128, "web"):
            self.assertEqual(docker_cli.validate_container_id(good), good)
        for bad_action in ("", "kill", "START", "exec", None, 3):
            with self.assertRaises(InvalidArg, msg=repr(bad_action)):
                docker_cli.validate_action(bad_action)
        for good_action in ("start", "stop", "restart", "rm"):
            self.assertEqual(docker_cli.validate_action(good_action), good_action)

        self.assertEqual(
            docker_cli.build_action_args("docker", "abc123", "start"), ["docker", "start", "abc123"]
        )
        self.assertEqual(
            docker_cli.build_action_args("docker", "abc123", "stop"), ["docker", "stop", "abc123"]
        )
        self.assertEqual(
            docker_cli.build_action_args("docker", "abc123", "restart"),
            ["docker", "restart", "abc123"],
        )
        self.assertEqual(
            docker_cli.build_action_args("docker", "web", "rm"), ["docker", "rm", "-f", "web"]
        )
        self.assertEqual(
            docker_cli.build_logs_args("/usr/bin/docker", "abc", 50),
            ["/usr/bin/docker", "logs", "--tail", "50", "abc"],
        )
        # clamp tail 1..2000
        self.assertEqual(docker_cli.clamp_tail(0), 1)
        self.assertEqual(docker_cli.clamp_tail(-9), 1)
        self.assertEqual(docker_cli.clamp_tail(99999), 2000)
        self.assertEqual(docker_cli.clamp_tail("75"), 75)
        self.assertEqual(docker_cli.clamp_tail("abc"), 200)
        self.assertEqual(docker_cli.clamp_tail(None), 200)
        self.assertEqual(docker_cli.clamp_tail(True), 200)

        backend = get_backend()
        with mock.patch.object(docker_cli.subprocess, "run") as run, mock.patch.object(
            docker_cli, "is_installed", return_value=True
        ):
            with self.assertRaises(InvalidArg):
                backend.docker_action("x; rm -rf /", "start")
            with self.assertRaises(InvalidArg):
                backend.docker_action("abc", "kill")
            run.assert_not_called()

    def test_docker_status_live_and_install_detection(self):
        backend = get_backend()
        status = backend.docker_status()
        self.assertIsInstance(status, dict)
        self.assertEqual(set(status.keys()), {"installed", "version", "running"})
        self.assertIsInstance(status["installed"], bool)
        self.assertIsInstance(status["version"], str)
        self.assertIsInstance(status["running"], bool)
        if shutil.which("docker") is None:
            self.assertFalse(status["installed"])
            self.assertFalse(status["running"])
            self.assertEqual(status["version"], "")
        else:
            self.assertTrue(status["installed"])
            if status["running"]:
                self.assertTrue(status["version"])

    def test_docker_status_mocked(self):
        ok = subprocess.CompletedProcess(["docker"], 0, stdout=b"27.1.1\r\n", stderr=b"")
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=ok
        ) as run:
            status = docker_cli.status("docker")
        self.assertEqual(status, {"installed": True, "version": "27.1.1", "running": True})
        args = run.call_args.args[0]
        self.assertEqual(args, ["docker", "version", "--format", "{{.Server.Version}}"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

        # 已安装但守护进程未运行
        down = subprocess.CompletedProcess(
            ["docker"], 1, stdout=b"", stderr=b"Cannot connect to the Docker daemon"
        )
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=down
        ):
            self.assertEqual(
                docker_cli.status("docker"),
                {"installed": True, "version": "", "running": False},
            )
        # 超时视为未运行
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("docker", 5),
        ):
            self.assertEqual(
                docker_cli.status("docker"),
                {"installed": True, "version": "", "running": False},
            )
        # 未安装：不执行子进程
        with mock.patch.object(docker_cli, "is_installed", return_value=False), mock.patch.object(
            docker_cli.subprocess, "run"
        ) as run:
            self.assertEqual(
                docker_cli.status("docker"),
                {"installed": False, "version": "", "running": False},
            )
            run.assert_not_called()

    def test_docker_containers_images_mocked(self):
        ps = subprocess.CompletedProcess(
            ["docker"], 0, stdout=(DOCKER_PS_LINES + "\n").encode("utf-8"), stderr=b""
        )
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=ps
        ) as run:
            containers = docker_cli.containers("docker")
        self.assertEqual(len(containers), 2)
        self.assertEqual(set(containers[0].keys()), CONTAINER_KEYS)
        self.assertEqual(containers[0]["name"], "web")
        self.assertEqual(run.call_args.args[0], ["docker", "ps", "-a", "--format", "{{json .}}"])

        imgs = subprocess.CompletedProcess(
            ["docker"], 0, stdout=DOCKER_IMAGES_LINES.encode("utf-8"), stderr=b""
        )
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=imgs
        ) as run:
            images = docker_cli.images("docker")
        self.assertEqual(len(images), 2)
        self.assertEqual(set(images[0].keys()), IMAGE_KEYS)
        self.assertEqual(run.call_args.args[0], ["docker", "images", "--format", "{{json .}}"])

        # 未安装 → Unsupported
        with mock.patch.object(docker_cli, "is_installed", return_value=False), mock.patch.object(
            docker_cli.subprocess, "run"
        ) as run:
            with self.assertRaises(Unsupported):
                docker_cli.containers("docker")
            with self.assertRaises(Unsupported):
                docker_cli.images("docker")
            run.assert_not_called()

    def test_docker_action_argv_and_error_mapping(self):
        ok = subprocess.CompletedProcess(["docker"], 0, stdout=b"", stderr=b"")
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=ok
        ) as run:
            docker_cli.action_cmd("docker", "abc123", "rm")
        self.assertEqual(run.call_args.args[0], ["docker", "rm", "-f", "abc123"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

        # 容器不存在 → NotFound
        missing = subprocess.CompletedProcess(
            ["docker"], 1, stdout=b"", stderr=b"Error response from daemon: No such container: abc"
        )
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=missing
        ):
            with self.assertRaises(NotFound):
                docker_cli.action_cmd("docker", "abc", "start")
        # 权限不足 → NeedsAdmin
        denied = subprocess.CompletedProcess(
            ["docker"], 1, stdout=b"", stderr=b"permission denied while trying to connect to the Docker daemon socket"
        )
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=denied
        ):
            with self.assertRaises(NeedsAdmin):
                docker_cli.action_cmd("docker", "abc", "stop")
        # 其它失败 → OpsError
        other = subprocess.CompletedProcess(["docker"], 1, stdout=b"", stderr=b"boom")
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=other
        ):
            with self.assertRaises(OpsError):
                docker_cli.action_cmd("docker", "abc", "restart")
        # 未安装 → Unsupported（校验通过后）
        with mock.patch.object(docker_cli, "is_installed", return_value=False), mock.patch.object(
            docker_cli.subprocess, "run"
        ) as run:
            with self.assertRaises(Unsupported):
                docker_cli.action_cmd("docker", "abc", "start")
            run.assert_not_called()

    def test_docker_logs_mocked(self):
        out = subprocess.CompletedProcess(["docker"], 0, stdout=b"line1\nline2\n\xff\n", stderr=b"")
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=out
        ) as run:
            lines = docker_cli.logs("docker", "abc123", tail=99999)
        args = run.call_args.args[0]
        self.assertEqual(args, ["docker", "logs", "--tail", "2000", "abc123"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))
        # 容器 stdout 与 stderr 合并读取（stderr=STDOUT），保留退出码
        self.assertEqual(run.call_args.kwargs.get("stderr"), subprocess.STDOUT)
        self.assertEqual(lines, ["line1", "line2", "\ufffd"])

        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=out
        ) as run:
            docker_cli.logs("docker", "abc123", tail=-5)
        self.assertEqual(run.call_args.args[0][:4], ["docker", "logs", "--tail", "1"])

        missing = subprocess.CompletedProcess(
            ["docker"], 1, stdout=b"Error response from daemon: No such container: abc\n", stderr=b""
        )
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run", return_value=missing
        ):
            with self.assertRaises(NotFound):
                docker_cli.logs("docker", "abc")
        with mock.patch.object(docker_cli, "is_installed", return_value=False), mock.patch.object(
            docker_cli.subprocess, "run"
        ) as run:
            with self.assertRaises(Unsupported):
                docker_cli.logs("docker", "abc")
            run.assert_not_called()
        # 非法 id → InvalidArg
        with mock.patch.object(docker_cli, "is_installed", return_value=True), mock.patch.object(
            docker_cli.subprocess, "run"
        ) as run:
            with self.assertRaises(InvalidArg):
                docker_cli.logs("docker", "bad id")
            run.assert_not_called()

    def test_docker_mixin_custom_bin_and_capabilities(self):
        backend = get_backend()
        original = getattr(backend, "docker_bin", "")
        self.addCleanup(setattr, backend, "docker_bin", original)
        backend.docker_bin = "custom-docker"
        ok = subprocess.CompletedProcess(["custom-docker"], 0, stdout=b"26.0.0\n", stderr=b"")
        with mock.patch.object(docker_cli, "is_installed", return_value=True) as inst, mock.patch.object(
            docker_cli.subprocess, "run", return_value=ok
        ) as run:
            status = backend.docker_status()
        self.assertEqual(status, {"installed": True, "version": "26.0.0", "running": True})
        inst.assert_called_once_with("custom-docker")
        self.assertEqual(run.call_args.args[0][0], "custom-docker")

        # capabilities 反映 docker_bin 配置
        def fake_which(name):
            return "/usr/bin/docker" if name == "docker" else None

        with mock.patch("shutil.which", side_effect=fake_which):
            caps = backend.capabilities()
        self.assertEqual(caps["docker"], {"available": False, "reason": "not_installed"})
        backend.docker_bin = ""
        with mock.patch("shutil.which", side_effect=fake_which):
            caps = backend.capabilities()
        self.assertEqual(caps["docker"], {"available": True})


# ---------------------------------------------------------------------------
# Linux 网络
# ---------------------------------------------------------------------------


class LinuxNetworkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-net-")
        self.addCleanup(self._tmp.cleanup)
        self.resolv = Path(self._tmp.name) / "resolv.conf"
        self.resolv.write_text(
            "# test\nnameserver 192.168.1.1\nnameserver 8.8.8.8\n", encoding="utf-8"
        )
        patcher = mock.patch.object(linux_mod, "RESOLV_CONF", str(self.resolv))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.backend = LinuxBackend()

    def test_network_info_json(self):
        with mock.patch.object(linux_mod, "ip_binary", return_value="/usr/sbin/ip"), mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, IP_ADDR_JSON, ""), (0, IP_ROUTE_JSON, "")],
        ) as run:
            info = self.backend.network_info()
        self.assertEqual(
            run.call_args_list[0].args[0], ["/usr/sbin/ip", "-j", "addr", "show"]
        )
        self.assertEqual(
            run.call_args_list[1].args[0], ["/usr/sbin/ip", "-j", "route", "show", "default"]
        )
        self.assertEqual(set(info.keys()), {"interfaces", "gateways", "dns"})
        self.assertEqual(len(info["interfaces"]), 3)
        self.assertEqual(info["interfaces"][1]["name"], "eth0")
        self.assertEqual(info["interfaces"][1]["addresses"][0]["address"], "192.168.1.10")
        self.assertEqual(
            info["gateways"],
            [
                {"address": "192.168.1.1", "device": "eth0", "metric": 100},
                {"address": "fe80::1", "device": "eth0", "metric": 1024},
            ],
        )
        self.assertEqual(info["dns"], ["192.168.1.1", "8.8.8.8"])

    def test_network_info_text_fallback(self):
        side_effect = [
            (1, "", "Option \"-j\" is unknown"),
            (0, IP_ADDR_TEXT, ""),
            (1, "", "Option \"-j\" is unknown"),
            (0, IP_ROUTE_TEXT, ""),
        ]
        with mock.patch.object(linux_mod, "ip_binary", return_value="/usr/sbin/ip"), mock.patch.object(
            linux_mod, "_run_command", side_effect=side_effect
        ) as run:
            info = self.backend.network_info()
        self.assertEqual(run.call_args_list[1].args[0], ["/usr/sbin/ip", "addr", "show"])
        self.assertEqual(run.call_args_list[3].args[0], ["/usr/sbin/ip", "route", "show", "default"])
        self.assertEqual([i["name"] for i in info["interfaces"]], ["lo", "eth0", "eth1", "veth0"])
        self.assertTrue(info["interfaces"][1]["up"])
        self.assertEqual(info["gateways"][0]["address"], "192.168.1.1")

    def test_network_info_errors(self):
        with mock.patch.object(linux_mod, "ip_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.network_info()
        with mock.patch.object(linux_mod, "ip_binary", return_value="/usr/sbin/ip"), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "ip failed")
        ):
            with self.assertRaises(OpsError):
                self.backend.network_info()
        # resolv.conf 缺失 → dns 空列表
        self.resolv.unlink()
        with mock.patch.object(linux_mod, "ip_binary", return_value="/usr/sbin/ip"), mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, IP_ADDR_JSON, ""), (0, IP_ROUTE_JSON, "")],
        ):
            info = self.backend.network_info()
        self.assertEqual(info["dns"], [])

    def test_listening_ports_and_connections(self):
        with mock.patch.object(linux_mod, "ss_binary", return_value="/usr/bin/ss"), mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, SS_LISTEN_TEXT, ""), (0, SS_CONN_TEXT, "")],
        ) as run:
            ports = self.backend.listening_ports()
            conns = self.backend.list_connections()
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/ss", "-tulpnH"])
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["/usr/bin/ss", "-tunpH", "state", "established"],
        )
        self.assertEqual(len(ports), 3)
        for port in ports:
            self.assertEqual(set(port.keys()), PORT_KEYS)
        self.assertEqual(ports[0]["pid"], 123)
        self.assertEqual(ports[0]["process"], "sshd")
        self.assertEqual(len(conns), 2)
        for conn in conns:
            self.assertEqual(set(conn.keys()), CONN_KEYS)
        self.assertEqual(conns[0]["local"], "127.0.0.1:443")
        self.assertEqual(conns[1]["local"], "[::1]:8080")
        # limit 参数
        with mock.patch.object(linux_mod, "ss_binary", return_value="/usr/bin/ss"), mock.patch.object(
            linux_mod, "_run_command", return_value=(0, SS_CONN_TEXT, "")
        ):
            self.assertEqual(len(self.backend.list_connections(limit=1)), 1)
        # 缺少 ss → Unsupported
        with mock.patch.object(linux_mod, "ss_binary", return_value=None):
            with self.assertRaises(Unsupported):
                self.backend.listening_ports()
            with self.assertRaises(Unsupported):
                self.backend.list_connections()
        # 命令失败 → OpsError
        with mock.patch.object(linux_mod, "ss_binary", return_value="/usr/bin/ss"), mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "ss failed")
        ):
            with self.assertRaises(OpsError):
                self.backend.listening_ports()


# ---------------------------------------------------------------------------
# Linux 防火墙
# ---------------------------------------------------------------------------


class LinuxFirewallTests(unittest.TestCase):
    def setUp(self):
        self.backend = LinuxBackend()
        self.now = [1000.0]
        self.backend._clock = lambda: self.now[0]
        self.ufw = mock.patch.object(linux_mod, "ufw_binary", return_value="/usr/bin/ufw")
        self.fwcmd = mock.patch.object(linux_mod, "firewall_cmd_binary", return_value=None)
        self.nft = mock.patch.object(linux_mod, "nft_binary", return_value=None)
        self.ufw.start()
        self.fwcmd.start()
        self.nft.start()
        self.addCleanup(self.ufw.stop)
        self.addCleanup(self.fwcmd.stop)
        self.addCleanup(self.nft.stop)

    def test_ufw_status_and_detection_cache(self):
        def fake_run(args, timeout=15.0):
            if args[-1] == "verbose":
                return (0, UFW_VERBOSE, "")
            if args[-1] == "numbered":
                return (0, UFW_NUMBERED, "")
            return (0, "", "")

        with mock.patch.object(linux_mod, "_run_command", side_effect=fake_run) as run:
            status = self.backend.firewall_status()
            self.assertEqual(run.call_count, 2)
            self.assertEqual(
                run.call_args_list[0].args[0], ["/usr/bin/ufw", "status", "verbose"]
            )
            self.assertEqual(
                run.call_args_list[1].args[0], ["/usr/bin/ufw", "status", "numbered"]
            )
            self.assertEqual(set(status.keys()), FW_KEYS)
            self.assertEqual(status["backend"], "ufw")
            self.assertTrue(status["enabled"])
            self.assertEqual(status["default_in"], "deny")
            self.assertEqual(status["default_out"], "allow")
            self.assertTrue(status["can_toggle"])
            self.assertTrue(status["can_add"])
            self.assertTrue(status["can_delete"])
            # 规则来自 ufw status numbered（权威编号，含 v6 重复与 FWD 行）
            self.assertEqual(len(status["rules"]), 8)
            self.assertEqual([r["id"] for r in status["rules"]], [str(i) for i in range(1, 9)])
            for rule in status["rules"]:
                self.assertEqual(set(rule.keys()), FW_RULE_KEYS)
            by_id = {r["id"]: r for r in status["rules"]}
            self.assertEqual(by_id["1"]["port"], "22")
            self.assertEqual(by_id["2"]["port"], "80,443")
            self.assertEqual(by_id["4"]["direction"], "out")
            self.assertEqual((by_id["5"]["port"], by_id["5"]["name"]), ("22", "22/tcp (v6)"))
            self.assertEqual(by_id["6"]["port"], "80,443")
            self.assertEqual((by_id["7"]["direction"], by_id["7"]["port"]), ("fwd", ""))
            self.assertEqual(by_id["8"]["protocol"], "any")
            # 30s 内复用探测结果：第 2 次调用只查询状态、不重新探测后端
            # （第 1 次：探测 1 次 + 取可执行路径 1 次 = 2；第 2 次仅取路径 = 3）
            self.assertEqual(linux_mod.ufw_binary.call_count, 2)
            self.backend.firewall_status()
            self.assertEqual(linux_mod.ufw_binary.call_count, 3)
            self.assertEqual(run.call_count, 4)
            # 过期后重新探测（探测 + 取路径 = 5）
            self.now[0] += 31.0
            self.backend.firewall_status()
            self.assertEqual(linux_mod.ufw_binary.call_count, 5)
            self.assertEqual(run.call_count, 6)

    def test_ufw_status_permission_and_failure(self):
        with mock.patch.object(
            linux_mod,
            "_run_command",
            return_value=(1, "", "ERROR: You need to be root to run this script"),
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_status()
        with mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "weird failure")
        ):
            with self.assertRaises(OpsError):
                self.backend.firewall_status()

    def test_ufw_numbered_unavailable_or_fails(self):
        # verbose 成功，但 ``ufw status numbered`` 失败（非权限错误）：
        # 不合成编号 → 规则为空且 can_delete=False，仍可 toggle/add
        with mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, UFW_VERBOSE, ""), (1, "", "unknown command numbered")],
        ) as run:
            status = self.backend.firewall_status()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(status["backend"], "ufw")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["rules"], [])
        self.assertTrue(status["can_toggle"])
        self.assertTrue(status["can_add"])
        self.assertFalse(status["can_delete"])
        # numbered 权限错误 → NeedsAdmin
        with mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[
                (0, UFW_VERBOSE, ""),
                (1, "", "ERROR: You need to be root to run this script"),
            ],
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_status()
        # numbered 成功但无规则（权威空列表）→ can_delete=True
        with mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, UFW_VERBOSE, ""), (0, "Status: active\n", "")],
        ):
            status = self.backend.firewall_status()
        self.assertEqual(status["rules"], [])
        self.assertTrue(status["can_delete"])

    def test_ufw_writes_argv(self):
        self.backend.is_admin = lambda: True
        with mock.patch.object(linux_mod, "_run_command", return_value=(0, "", "")) as run:
            self.backend.firewall_set_enabled(True)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "--force", "enable"])
            self.backend.firewall_set_enabled(False)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "--force", "disable"])

            self.assertIsNone(
                self.backend.firewall_add(
                    {"name": "Web 80", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                )
            )
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "allow", "80/tcp"])

            self.backend.firewall_add(
                {"name": "DNS out", "direction": "outbound", "action": "deny", "protocol": "udp", "port": "53"}
            )
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "deny", "out", "53/udp"])

            self.backend.firewall_add(
                {"name": "Any proto", "direction": "in", "action": "allow", "protocol": "any", "port": 8080}
            )
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "allow", "8080"])

            self.backend.firewall_add(
                {"name": "Range", "direction": "in", "action": "allow", "protocol": "tcp", "port": "8000:9000"}
            )
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "allow", "8000:9000/tcp"])

            self.backend.firewall_delete("3")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/ufw", "--force", "delete", "3"])

        # 校验失败不调用命令
        with mock.patch.object(linux_mod, "_run_command") as run:
            for bad in ("", "abc", "0", "-1", "3;id", None, 3, True):
                with self.assertRaises(InvalidArg, msg=repr(bad)):
                    self.backend.firewall_delete(bad)
            for bad_rule in (
                {"name": "", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
                {"name": "x", "direction": "sideways", "action": "allow", "protocol": "tcp", "port": 80},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "icmp", "port": 80},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": 70000},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": "90:80"},
            ):
                with self.assertRaises(InvalidArg, msg=repr(bad_rule)):
                    self.backend.firewall_add(bad_rule)
            for bad_enabled in ("true", 1, 0, None, []):
                with self.assertRaises(InvalidArg, msg=repr(bad_enabled)):
                    self.backend.firewall_set_enabled(bad_enabled)
            run.assert_not_called()

    def test_ufw_writes_require_root_and_map_errors(self):
        self.backend.is_admin = lambda: False
        with mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_set_enabled(True)
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_add(
                    {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                )
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_delete("1")
            run.assert_not_called()

        self.backend.is_admin = lambda: True
        with mock.patch.object(
            linux_mod,
            "_run_command",
            return_value=(1, "", "ERROR: You need to be root to run this script"),
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_set_enabled(True)
        with mock.patch.object(
            linux_mod,
            "_run_command",
            return_value=(1, "", "ERROR: Could not delete rule number 99"),
        ):
            with self.assertRaises(NotFound):
                self.backend.firewall_delete("99")
        with mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "something broke")
        ):
            with self.assertRaises(OpsError):
                self.backend.firewall_add(
                    {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                )

    def test_detect_firewalld_readonly(self):
        linux_mod.ufw_binary.return_value = None
        linux_mod.firewall_cmd_binary.return_value = "/usr/bin/firewall-cmd"
        linux_mod.nft_binary.return_value = "/usr/bin/nft"
        with mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(0, "running\n", ""), (0, FIREWALLD_LIST_ALL, "")],
        ) as run:
            status = self.backend.firewall_status()
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/firewall-cmd", "--state"])
        self.assertEqual(run.call_args_list[1].args[0], ["/usr/bin/firewall-cmd", "--list-all"])
        self.assertEqual(status["backend"], "firewalld")
        self.assertTrue(status["enabled"])
        self.assertFalse(status["can_toggle"])
        self.assertFalse(status["can_add"])
        self.assertFalse(status["can_delete"])
        self.assertEqual(status["default_in"], "block")
        ids = [r["id"] for r in status["rules"]]
        self.assertIn("service:ssh", ids)
        self.assertIn("port:80/tcp", ids)
        self.assertIn("port:53/udp", ids)
        by_id = {r["id"]: r for r in status["rules"]}
        self.assertEqual(by_id["port:80/tcp"]["port"], "80")
        self.assertEqual(by_id["port:80/tcp"]["protocol"], "tcp")
        self.assertEqual(by_id["service:ssh"]["port"], "")
        self.assertEqual(by_id["service:ssh"]["protocol"], "any")
        for rule in status["rules"]:
            self.assertEqual(set(rule.keys()), FW_RULE_KEYS)
        # 只读后端写操作 → Unsupported
        with mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(Unsupported):
                self.backend.firewall_set_enabled(True)
            with self.assertRaises(Unsupported):
                self.backend.firewall_add(
                    {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                )
            with self.assertRaises(Unsupported):
                self.backend.firewall_delete("service:ssh")
            run.assert_not_called()

    def test_detect_nft_and_none(self):
        linux_mod.ufw_binary.return_value = None
        linux_mod.firewall_cmd_binary.return_value = None
        linux_mod.nft_binary.return_value = "/usr/bin/nft"
        with mock.patch.object(
            linux_mod, "_run_command", return_value=(0, NFT_JSON, "")
        ) as run:
            status = self.backend.firewall_status()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/nft", "-j", "list", "ruleset"])
        self.assertEqual(status["backend"], "nft")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["default_in"], "block")
        self.assertFalse(status["can_toggle"])
        self.assertEqual(len(status["rules"]), 3)
        self.assertEqual(status["rules"][0]["port"], "80")
        with mock.patch.object(linux_mod, "_run_command") as run:
            for call in (
                lambda: self.backend.firewall_set_enabled(False),
                lambda: self.backend.firewall_add(
                    {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                ),
                lambda: self.backend.firewall_delete("inet:filter:input:1"),
            ):
                with self.assertRaises(Unsupported):
                    call()
            run.assert_not_called()
        # nft 非 root → NeedsAdmin
        with mock.patch.object(
            linux_mod, "_run_command", return_value=(1, "", "Operation not permitted")
        ):
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_status()

        # 全部缺失 → backend none（清除探测缓存）
        linux_mod.nft_binary.return_value = None
        self.backend._fw_cache = None
        status = self.backend.firewall_status()
        self.assertEqual(
            status,
            {
                "backend": "none",
                "enabled": None,
                "default_in": "",
                "default_out": "",
                "can_toggle": False,
                "can_add": False,
                "can_delete": False,
                "rules": [],
            },
        )
        with mock.patch.object(linux_mod, "_run_command") as run:
            with self.assertRaises(Unsupported):
                self.backend.firewall_set_enabled(True)
            with self.assertRaises(Unsupported):
                self.backend.firewall_add(
                    {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                )
            with self.assertRaises(Unsupported):
                self.backend.firewall_delete("1")
            run.assert_not_called()

    def test_firewalld_stopped_falls_through_to_nft(self):
        linux_mod.ufw_binary.return_value = None
        linux_mod.firewall_cmd_binary.return_value = "/usr/bin/firewall-cmd"
        linux_mod.nft_binary.return_value = "/usr/bin/nft"
        with mock.patch.object(
            linux_mod,
            "_run_command",
            side_effect=[(252, "not running\n", ""), (0, NFT_JSON, "")],
        ) as run:
            status = self.backend.firewall_status()
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/firewall-cmd", "--state"])
        self.assertEqual(run.call_args_list[1].args[0], ["/usr/bin/nft", "-j", "list", "ruleset"])
        self.assertEqual(status["backend"], "nft")


# ---------------------------------------------------------------------------
# Windows 网络 / 防火墙（mock）
# ---------------------------------------------------------------------------


class WindowsNetworkTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()
        self.backend._clock = lambda: 1000.0
        self.backend._netstat_cache = None
        self.backend._procname_cache = None

    def test_network_info_mocked(self):
        with mock.patch.object(windows_mod, "_ps_json", return_value=NETCFG_RAW) as ps:
            info = self.backend.network_info()
        script = ps.call_args.args[0]
        for cmdlet in ("Get-NetAdapter", "Get-NetIPAddress", "Get-NetRoute", "Get-DnsClientServerAddress"):
            self.assertIn(cmdlet, script)
        self.assertEqual(len(info["interfaces"]), 3)
        self.assertEqual(info["interfaces"][0]["name"], "WLAN")
        self.assertEqual(info["interfaces"][0]["mac"], "90:78:41:05:17:10")
        self.assertTrue(info["interfaces"][0]["up"])
        self.assertEqual(info["dns"], ["192.168.0.1", "8.8.8.8", "1.1.1.1"])
        self.assertEqual(info["gateways"][0]["address"], "192.168.0.1")
        with mock.patch.object(windows_mod, "_ps_json", return_value=None):
            empty = self.backend.network_info()
        self.assertEqual(empty, {"interfaces": [], "gateways": [], "dns": []})

    def test_listening_and_connections_mocked(self):
        tcp = subprocess.CompletedProcess(
            ["netstat"], 0, stdout=NETSTAT_TEXT.encode("utf-8"), stderr=b""
        )
        tcpv6 = subprocess.CompletedProcess(
            ["netstat"], 0, stdout=b"", stderr=b""
        )
        names = [{"Id": 321, "ProcessName": "sshd"}, {"Id": 1234, "ProcessName": "redis"}]
        with mock.patch.object(
            windows_mod.subprocess, "run", side_effect=[tcp, tcpv6]
        ) as run, mock.patch.object(windows_mod, "_ps_json", return_value=names) as ps:
            ports = self.backend.listening_ports()
            conns = self.backend.list_connections()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["netstat", "-ano", "-p", "TCP"])
        self.assertEqual(run.call_args_list[1].args[0], ["netstat", "-ano", "-p", "TCPv6"])
        self.assertFalse(run.call_args_list[0].kwargs.get("shell", False))
        # 进程名映射只查一次（缓存）
        self.assertEqual(ps.call_count, 1)
        self.assertEqual(len(ports), 4)
        self.assertEqual({p["port"] for p in ports}, {22, 135, 445, 8080})
        by_port = {p["port"]: p for p in ports}
        self.assertEqual(by_port[22]["process"], "sshd")
        self.assertEqual(by_port[135]["process"], "")
        self.assertEqual([c["pid"] for c in conns], [1234, 555, 4321])
        self.assertEqual(conns[0]["process"], "redis")
        self.assertEqual(conns[1]["local"], "[fe80::1%12]:1900")
        for conn in conns:
            self.assertEqual(set(conn.keys()), CONN_KEYS)
            self.assertEqual(conn["state"], "established")
        # limit
        with mock.patch.object(windows_mod.subprocess, "run", side_effect=[tcp, tcpv6]), mock.patch.object(
            windows_mod, "_ps_json", return_value=names
        ):
            self.backend._netstat_cache = None
            self.assertEqual(len(self.backend.list_connections(limit=1)), 1)
        # TCPv6 失败但 TCP 成功仍可用
        self.backend._netstat_cache = None
        with mock.patch.object(
            windows_mod.subprocess,
            "run",
            side_effect=[tcp, subprocess.CompletedProcess(["netstat"], 1, stdout=b"", stderr=b"nope")],
        ), mock.patch.object(windows_mod, "_ps_json", return_value=names):
            self.assertGreaterEqual(len(self.backend.listening_ports()), 1)
        # 全部失败 → OpsError
        self.backend._netstat_cache = None
        with mock.patch.object(
            windows_mod.subprocess,
            "run",
            side_effect=[subprocess.CompletedProcess(["netstat"], 1, stdout=b"", stderr=b"err")] * 2,
        ):
            with self.assertRaises(OpsError):
                self.backend.listening_ports()
        # netstat 不存在 → OpsError
        self.backend._netstat_cache = None
        with mock.patch.object(windows_mod.subprocess, "run", side_effect=FileNotFoundError()):
            with self.assertRaises(OpsError):
                self.backend.listening_ports()


class WindowsFirewallTests(unittest.TestCase):
    def setUp(self):
        self.backend = WindowsBackend()
        self.backend.is_admin = lambda: True

    def test_status_normalizes_and_truncates(self):
        rules = [
            {"Name": f"r{i}", "DisplayName": f"Rule {i}", "Direction": 1, "Action": 2, "Enabled": 1, "Profile": 4}
            for i in range(505)
        ]
        data = {
            "profiles": [
                {"Name": "Domain", "Enabled": 1, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
                {"Name": "Private", "Enabled": 0, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
                {"Name": "Public", "Enabled": 1, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
            ],
            "rules": rules,
            "ports": [
                {"InstanceID": "r0", "Protocol": "TCP", "LocalPort": "80"},
                {"InstanceID": "r1", "Protocol": "Any", "LocalPort": "Any"},
            ],
        }
        with mock.patch.object(windows_mod, "_ps_json", return_value=data) as ps:
            status = self.backend.firewall_status()
        script = ps.call_args.args[0]
        for cmdlet in ("Get-NetFirewallProfile", "Get-NetFirewallRule", "Get-NetFirewallPortFilter"):
            self.assertIn(cmdlet, script)
        self.assertEqual(status["backend"], "windows")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["default_in"], "block")
        self.assertEqual(status["default_out"], "allow")
        self.assertTrue(status["can_toggle"])
        self.assertTrue(status["can_add"])
        self.assertTrue(status["can_delete"])
        self.assertEqual(len(status["rules"]), 500)
        self.assertEqual(status["total"], 505)
        self.assertTrue(status["truncated"])
        self.assertEqual(len(status["profiles"]), 3)
        self.assertEqual(status["profiles"][1], {"name": "Private", "enabled": False, "default_in": "block", "default_out": "allow"})
        first = status["rules"][0]
        self.assertEqual(set(first.keys()), FW_RULE_KEYS)
        self.assertEqual(first["id"], "r0")
        self.assertEqual(first["name"], "Rule 0")
        self.assertEqual(first["direction"], "in")
        self.assertEqual(first["action"], "allow")
        self.assertEqual(first["protocol"], "tcp")
        self.assertEqual(first["port"], "80")
        self.assertTrue(first["enabled"])
        self.assertEqual(status["rules"][1]["protocol"], "any")
        self.assertEqual(status["rules"][1]["port"], "")

    def test_status_empty_and_single(self):
        with mock.patch.object(windows_mod, "_ps_json", return_value=None):
            status = self.backend.firewall_status()
        self.assertEqual(status["backend"], "windows")
        self.assertFalse(status["enabled"])
        self.assertEqual(status["rules"], [])
        self.assertEqual(status["total"], 0)
        self.assertFalse(status["truncated"])
        self.assertEqual(status["profiles"], [])

    def test_status_access_denied_maps_needs_admin(self):
        denied = OpsError(
            "ERR|System.UnauthorizedAccessException|GetNetFirewallRule|Access is denied"
        )
        with mock.patch.object(windows_mod, "_ps_json", side_effect=denied):
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_status()
        with mock.patch.object(windows_mod, "_ps_json", side_effect=OpsError("other failure")):
            with self.assertRaises(OpsError):
                self.backend.firewall_status()
        # 单对象返回也归一为列表
        single = {
            "profiles": {"Name": "Domain", "Enabled": 1, "DefaultInboundAction": 4, "DefaultOutboundAction": 2},
            "rules": {"Name": "OnlyRule", "DisplayName": "Only Rule", "Direction": 1, "Action": 2, "Enabled": 1, "Profile": 4},
            "ports": {"InstanceID": "OnlyRule", "Protocol": "TCP", "LocalPort": "443"},
        }
        with mock.patch.object(windows_mod, "_ps_json", return_value=single):
            status = self.backend.firewall_status()
        self.assertEqual(len(status["rules"]), 1)
        self.assertEqual(status["rules"][0]["id"], "OnlyRule")
        self.assertEqual(status["rules"][0]["port"], "443")
        self.assertEqual(len(status["profiles"]), 1)
        self.assertTrue(status["enabled"])

    def test_toggle_script_and_admin(self):
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_run_powershell") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_set_enabled(True)
            run.assert_not_called()
        with mock.patch.object(windows_mod, "_run_powershell") as run:
            for bad in ("true", 1, 0, None, []):
                with self.assertRaises(InvalidArg, msg=repr(bad)):
                    self.backend.firewall_set_enabled(bad)
            run.assert_not_called()

        self.backend.is_admin = lambda: True
        with mock.patch.object(
            windows_mod, "_run_powershell", return_value=(0, "", "")
        ) as run:
            self.backend.firewall_set_enabled(True)
            script = run.call_args.args[0]
            self.assertIn("Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled True", script)
            self.assertIn("$ErrorActionPreference='Stop'", script)
            self.backend.firewall_set_enabled(False)
            script = run.call_args.args[0]
            self.assertIn("Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled False", script)

    def test_add_scripts_and_validation(self):
        with mock.patch.object(
            windows_mod, "_run_powershell", return_value=(0, "{RULE-GUID}\n", "")
        ) as run:
            rid = self.backend.firewall_add(
                {"name": "Web 80", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
            )
        self.assertEqual(rid, "{RULE-GUID}")
        script = run.call_args.args[0]
        self.assertIn(
            "New-NetFirewallRule -DisplayName 'Web 80' -Direction Inbound -Action Allow "
            "-Protocol TCP -LocalPort 80",
            script,
        )
        self.assertNotIn("Remove-NetFirewallRule", script)

        with mock.patch.object(
            windows_mod, "_run_powershell", return_value=(0, "", "")
        ) as run:
            rid = self.backend.firewall_add(
                {"name": "Bob's rule", "direction": "outbound", "action": "deny", "protocol": "UDP", "port": "53"}
            )
        self.assertIsNone(rid)
        script = run.call_args.args[0]
        self.assertIn(
            "New-NetFirewallRule -DisplayName 'Bob''s rule' -Direction Outbound -Action Block "
            "-Protocol UDP -LocalPort 53",
            script,
        )

        # protocol any：不传 -Protocol / -LocalPort（全部协议与端口）
        with mock.patch.object(
            windows_mod, "_run_powershell", return_value=(0, "", "")
        ) as run:
            self.backend.firewall_add(
                {"name": "All", "direction": "in", "action": "allow", "protocol": "any", "port": 8080}
            )
        script = run.call_args.args[0]
        self.assertIn("New-NetFirewallRule -DisplayName 'All' -Direction Inbound -Action Allow", script)
        self.assertNotIn("-Protocol", script)
        self.assertNotIn("-LocalPort", script)

        # 非法输入 → InvalidArg，不执行 PowerShell
        with mock.patch.object(windows_mod, "_run_powershell") as run:
            invalid_rules = [
                {"name": "", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
                {"name": "a" * 129, "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
                {"name": "bad\nname", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
                {"name": "x", "direction": "sideways", "action": "allow", "protocol": "tcp", "port": 80},
                {"name": "x", "direction": "in", "action": "permit", "protocol": "tcp", "port": 80},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "icmp", "port": 80},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": "abc"},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": 0},
                {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": 65536},
                # Windows 不支持端口范围
                {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": "8000:9000"},
                None,
                "not-a-dict",
            ]
            for rule in invalid_rules:
                with self.assertRaises(InvalidArg, msg=repr(rule)):
                    self.backend.firewall_add(rule)
            run.assert_not_called()
        # 非管理员 → NeedsAdmin（校验通过后）
        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_run_powershell") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_add(
                    {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
                )
            run.assert_not_called()

    def test_delete_script_validation_and_errors(self):
        self.assertEqual(len(WIN_RULE_NAME_LONG), 133)
        valid_names = [
            "{ABC-123_xyz.}",
            # 真实 Windows 自动生成规则名（空格、反斜杠、冒号、CJK）
            WIN_RULE_NAME_PROMPT,
            # 133 字符的 HNS 规则名（旧 128 上限会误拒）
            WIN_RULE_NAME_LONG,
            "HNS Container Networking - ICS DNS (TCP-In) - C08CB7B8-1111-2222-3333-444455556666 - 0",
            "我的 规则 (TCP-In)",
            "Bob's Rule (TCP-In)",
            "a" * 256,
        ]
        for name in valid_names:
            with mock.patch.object(
                windows_mod, "_run_powershell", return_value=(0, "", "")
            ) as run:
                self.backend.firewall_delete(name)
            script = run.call_args.args[0]
            self.assertIn(
                "Remove-NetFirewallRule -Name " + windows_mod._ps_quote(name), script
            )
            self.assertIn("$ErrorActionPreference='Stop'", script)
            if name == "Bob's Rule (TCP-In)":
                # 单引号转义仍生效
                self.assertIn("Remove-NetFirewallRule -Name 'Bob''s Rule (TCP-In)'", script)

        with mock.patch.object(windows_mod, "_run_powershell") as run:
            invalid_names = [
                "",
                "   ",
                None,
                5,
                True,
                "a*b",
                "*.exe",
                "a?b",
                "a[0]",
                "[x]",
                "a]b",
                "x\ny",
                "x\ry",
                "x\x00y",
                "x\x1fy",
                "x\x7fy",
                "a" * 257,
            ]
            for bad in invalid_names:
                with self.assertRaises(InvalidArg, msg=repr(bad)):
                    self.backend.firewall_delete(bad)
            run.assert_not_called()

        self.backend.is_admin = lambda: False
        with mock.patch.object(windows_mod, "_run_powershell") as run:
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_delete("{ABC}")
            run.assert_not_called()

        self.backend.is_admin = lambda: True
        missing = subprocess.CompletedProcess(
            ["powershell"],
            1,
            stdout=b"",
            stderr=(
                b"ERR|Microsoft.Management.Infrastructure.CimException|CimException|"
                b"No MSFT_NetFirewallRule objects found with property 'Name' equal to 'x'.\r\n"
            ),
        )
        with mock.patch.object(windows_mod, "_run_powershell", return_value=(1, "", missing.stderr.decode())):
            with self.assertRaises(NotFound):
                self.backend.firewall_delete("{MISSING}")
        denied = subprocess.CompletedProcess(
            ["powershell"],
            1,
            stdout=b"",
            stderr=b"ERR|System.UnauthorizedAccessException|Remove|Access is denied",
        )
        with mock.patch.object(windows_mod, "_run_powershell", return_value=(1, "", denied.stderr.decode())):
            with self.assertRaises(NeedsAdmin):
                self.backend.firewall_delete(WIN_RULE_NAME_PROMPT)
        with mock.patch.object(windows_mod, "_run_powershell", return_value=(1, "", "boom")):
            with self.assertRaises(OpsError):
                self.backend.firewall_delete("{OTHER}")

    def test_smart_quote_names_delete_add_and_service_safe(self):
        # _ps_quote 对含 U+2018–U+201F 的名称改用 UTF-8 Base64 表达式
        self._assert_b64_quoted(windows_mod._ps_quote(WIN_RULE_NAME_SMART), WIN_RULE_NAME_SMART)

        # delete：脚本使用 Base64 表达式，不含任何原始智能引号；payload 解码还原原名
        with mock.patch.object(windows_mod, "_run_powershell", return_value=(0, "", "")) as run:
            self.backend.firewall_delete(WIN_RULE_NAME_SMART)
        script = run.call_args.args[0]
        for sq in PS_SMART_QUOTES:
            self.assertNotIn(sq, script)
        self.assertIn(
            "Remove-NetFirewallRule -Name ([Text.Encoding]::UTF8.GetString("
            "[Convert]::FromBase64String('",
            script,
        )
        self._assert_script_contains_b64(script, WIN_RULE_NAME_SMART)

        # 注入载荷：脚本中无原始智能引号、无裸注入语句（Base64 内不可见）
        with mock.patch.object(windows_mod, "_run_powershell", return_value=(0, "", "")) as run:
            self.backend.firewall_delete(WIN_RULE_NAME_INJECT)
        script = run.call_args.args[0]
        for sq in PS_SMART_QUOTES:
            self.assertNotIn(sq, script)
        self.assertNotIn("Write-Output INJECTED", script)
        self._assert_script_contains_b64(script, WIN_RULE_NAME_INJECT)

        # add（-DisplayName）同样走 Base64 路径
        with mock.patch.object(
            windows_mod, "_run_powershell", return_value=(0, "{NEW-GUID}\n", "")
        ) as run:
            rid = self.backend.firewall_add(
                {
                    "name": "Bob\u2019s Rule",
                    "direction": "in",
                    "action": "allow",
                    "protocol": "tcp",
                    "port": 80,
                }
            )
        self.assertEqual(rid, "{NEW-GUID}")
        script = run.call_args.args[0]
        for sq in PS_SMART_QUOTES:
            self.assertNotIn(sq, script)
        self.assertIn(
            "New-NetFirewallRule -DisplayName ([Text.Encoding]::UTF8.GetString("
            "[Convert]::FromBase64String('",
            script,
        )
        self.assertIn("-Direction Inbound -Action Allow -Protocol TCP -LocalPort 80", script)
        self._assert_script_contains_b64(script, "Bob\u2019s Rule")

        # 服务操作（Start-Service -Name 调用点）同样安全
        with mock.patch.object(windows_mod, "_ps_json", return_value=None) as ps:
            self.backend.service_action("svc\u2019x", "start")
        script = ps.call_args.args[0]
        for sq in PS_SMART_QUOTES:
            self.assertNotIn(sq, script)
        self.assertIn(
            "Start-Service -Name ([Text.Encoding]::UTF8.GetString("
            "[Convert]::FromBase64String('",
            script,
        )
        self._assert_script_contains_b64(script, "svc\u2019x")

    def _assert_b64_quoted(self, quoted, original):
        for sq in PS_SMART_QUOTES:
            self.assertNotIn(sq, quoted)
        match = _PS_B64_RE.match(quoted)
        self.assertIsNotNone(match, quoted)
        self.assertEqual(base64.b64decode(match.group(1)).decode("utf-8"), original)

    def _assert_script_contains_b64(self, script, original):
        payload = base64.b64encode(original.encode("utf-8")).decode("ascii")
        self.assertIn(
            "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
            + payload
            + "')))",
            script,
        )


class WindowsSmartQuoteTests(unittest.TestCase):
    def test_ps_quote_neutralizes_smart_quotes(self):
        # 普通字符串（含 ASCII 单/双引号、中文）保持既有单引号字面量行为
        self.assertEqual(windows_mod._ps_quote("plain"), "'plain'")
        self.assertEqual(windows_mod._ps_quote("a'b"), "'a''b'")
        self.assertEqual(windows_mod._ps_quote("a''b"), "'a''''b'")
        self.assertEqual(windows_mod._ps_quote('say "hi"'), "'say \"hi\"'")
        self.assertEqual(windows_mod._ps_quote(""), "''")
        self.assertEqual(windows_mod._ps_quote("我的 规则"), "'我的 规则'")
        # 每一个 PowerShell 智能引号都被中和：输出无原始智能引号，
        # 为 Base64 括号表达式且解码还原原文（包括 ASCII 单引号与中文混排）
        for ch in PS_SMART_QUOTES:
            original = f"pre{ch}mid'quote{ch}end"
            quoted = windows_mod._ps_quote(original)
            for sq in PS_SMART_QUOTES:
                self.assertNotIn(sq, quoted, hex(ord(ch)))
            match = _PS_B64_RE.match(quoted)
            self.assertIsNotNone(match, quoted)
            self.assertEqual(base64.b64decode(match.group(1)).decode("utf-8"), original)
        original = "Bob\u2019s \u201cRule\u201d 'x' 规则\u201b"
        quoted = windows_mod._ps_quote(original)
        for sq in PS_SMART_QUOTES:
            self.assertNotIn(sq, quoted)
        match = _PS_B64_RE.match(quoted)
        self.assertIsNotNone(match, quoted)
        self.assertEqual(base64.b64decode(match.group(1)).decode("utf-8"), original)

    def test_ps_quote_call_site_expressions_are_parenthesized(self):
        # 所有调用点把 _ps_quote 结果放在参数位；含智能引号时返回括号表达式。
        quoted = windows_mod._ps_quote(WIN_RULE_NAME_SMART)
        self.assertTrue(quoted.startswith("(") and quoted.endswith(")"))
        self.assertNotIn("\u2019", quoted)

    @unittest.skipUnless(sys.platform.startswith("win"), "Windows PowerShell round-trip")
    def test_ps_quote_powershell_roundtrip_with_smart_quotes(self):
        # 只读：Write-Output 回显；验证真实 PowerShell 词法分析器把智能引号名称
        # 还原为原字符串，且注入载荷不会被拆成第二条语句。
        cases = [
            WIN_RULE_NAME_SMART,
            "Bob\u2019s \u201cRule\u201d",
            "普通\u2018引号\u2019",
            "a\u2018b\u201ac\u201bd\u201ce\u201df\u201eg\u201fh",
            WIN_RULE_NAME_INJECT,
        ]
        for original in cases:
            script = (
                "$ProgressPreference='SilentlyContinue'; "
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                "Write-Output " + windows_mod._ps_quote(original)
            )
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    script,
                ],
                capture_output=True,
                timeout=30,
                shell=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            stdout = proc.stdout.decode("utf-8", "replace")
            self.assertEqual(stdout.rstrip("\r\n"), original)
            # 若载荷注入成功会多出 INJECTED 行
            non_empty = [line for line in stdout.splitlines() if line.strip()]
            self.assertEqual(len(non_empty), 1, (original, stdout))


# ---------------------------------------------------------------------------
# 防火墙规则校验
# ---------------------------------------------------------------------------


class FirewallValidationTests(unittest.TestCase):
    def test_normalize_firewall_rule_valid(self):
        rule = parsers.normalize_firewall_rule(
            {"name": " Web 80 ", "direction": "INBOUND", "action": "ALLOW", "protocol": "TCP", "port": "80"}
        )
        self.assertEqual(
            rule,
            {"name": "Web 80", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
        )
        self.assertEqual(
            parsers.normalize_firewall_rule(
                {"name": "Out DNS", "direction": "outbound", "action": "deny", "protocol": "udp", "port": 53}
            ),
            {"name": "Out DNS", "direction": "out", "action": "block", "protocol": "udp", "port": 53},
        )
        self.assertEqual(
            parsers.normalize_firewall_rule(
                {"name": "Block", "direction": "out", "action": "block", "protocol": "any", "port": 8080}
            ),
            {"name": "Block", "direction": "out", "action": "block", "protocol": "any", "port": 8080},
        )
        self.assertEqual(
            parsers.normalize_firewall_rule(
                {"name": "Range", "direction": "in", "action": "allow", "protocol": "tcp", "port": "8000:9000"},
                allow_range=True,
            )["port"],
            "8000:9000",
        )
        self.assertEqual(
            parsers.normalize_firewall_rule(
                {"name": "Name", "direction": "in", "action": "allow", "protocol": "tcp", "port": 1}
            )["port"],
            1,
        )
        self.assertEqual(
            parsers.normalize_firewall_rule(
                {"name": "Name", "direction": "in", "action": "allow", "protocol": "tcp", "port": 65535}
            )["port"],
            65535,
        )

    def test_normalize_firewall_rule_invalid(self):
        base = {"name": "Web", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80}
        bad_ports = [
            "abc",
            "",
            "80abc",
            "80.0",
            0,
            -1,
            65536,
            99999,
            True,
            False,
            1.5,
            None,
            "0",
            "65536",
            "80-90",
            [80],
        ]
        for port in bad_ports:
            rule = dict(base, port=port)
            with self.assertRaises(ValueError, msg=repr(port)):
                parsers.normalize_firewall_rule(rule)
        # 范围：默认不允许；允许时需 1<=a<=b<=65535
        for port in ("8000:9000", "90:80", "1:65536", "0:10", "a:b", "80:"):
            with self.assertRaises(ValueError, msg=repr(port)):
                parsers.normalize_firewall_rule(dict(base, port=port))
        with self.assertRaises(ValueError):
            parsers.normalize_firewall_rule(dict(base, port="90:80"), allow_range=True)
        with self.assertRaises(ValueError):
            parsers.normalize_firewall_rule(dict(base, port="1:65536"), allow_range=True)
        # 端口范围必须配合 tcp/udp（protocol=any + 范围 → 校验失败而非后端 500）
        with self.assertRaises(ValueError):
            parsers.normalize_firewall_rule(
                dict(base, protocol="any", port="8000:9000"), allow_range=True
            )

        for direction in ("sideways", "", "inboundx", "in out", 1, None, "IN "):
            if direction == "IN ":
                # 允许首尾空白；仅测试真正非法值
                continue
            with self.assertRaises(ValueError, msg=repr(direction)):
                parsers.normalize_firewall_rule(dict(base, direction=direction))
        for action in ("permit", "reject", "limit", "", "allow deny", None, 2):
            with self.assertRaises(ValueError, msg=repr(action)):
                parsers.normalize_firewall_rule(dict(base, action=action))
        for protocol in ("icmp", "sctp", "", "tcp udp", "all", None, 6):
            with self.assertRaises(ValueError, msg=repr(protocol)):
                parsers.normalize_firewall_rule(dict(base, protocol=protocol))
        bad_names = [
            "",
            "   ",
            "a" * 129,
            "x\ny",
            "x\ry",
            "x\tz",
            "x\x00y",
            "x\x7fy",
            123,
            None,
            ["name"],
        ]
        for name in bad_names:
            with self.assertRaises(ValueError, msg=repr(name)):
                parsers.normalize_firewall_rule(dict(base, name=name))
        with self.assertRaises(ValueError):
            parsers.normalize_firewall_rule(None)
        with self.assertRaises(ValueError):
            parsers.normalize_firewall_rule("not-a-dict")
        with self.assertRaises(ValueError):
            parsers.normalize_firewall_rule({"name": "x"})

    def test_validate_firewall_rule_id(self):
        self.assertEqual(len(WIN_RULE_NAME_LONG), 133)
        valid = [
            "{ABC-123_xyz.}",
            WIN_RULE_NAME_PROMPT,
            WIN_RULE_NAME_LONG,
            "HNS Container Networking - ICS DNS (TCP-In) - C08CB7B8-1111-2222-3333-444455556666 - 0",
            "我的 规则 (TCP-In)",
            "Bob's Rule (TCP-In)",
            # 智能引号 U+2019 是合法规则名；由 _ps_quote 的 Base64 路径安全传递
            WIN_RULE_NAME_SMART,
            "Bob\u2019s Rule (TCP-In)",
            "C:\\Program Files\\App\\app.exe",
            "a" * 256,
            "3",
        ]
        for name in valid:
            self.assertEqual(parsers.validate_firewall_rule_id(name), name, repr(name))
        invalid = [
            "",
            "   ",
            None,
            5,
            3.5,
            True,
            False,
            [],
            "a*b",
            "*.exe",
            "a?b",
            "a[0]",
            "[x]",
            "a]b",
            "x\ny",
            "x\ry",
            "x\x00y",
            "x\x1fy",
            "x\x7fy",
            "a" * 257,
        ]
        for bad in invalid:
            with self.assertRaises(ValueError, msg=repr(bad)):
                parsers.validate_firewall_rule_id(bad)

    def test_firewall_add_validation_backend(self):
        backend = get_backend()
        invalid_rules = [
            {"name": "", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
            {"name": "x", "direction": "sideways", "action": "allow", "protocol": "tcp", "port": 80},
            {"name": "x", "direction": "in", "action": "permit", "protocol": "tcp", "port": 80},
            {"name": "x", "direction": "in", "action": "allow", "protocol": "icmp", "port": 80},
            {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": "abc"},
            {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": 0},
            {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": 65536},
            {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": "90:80"},
        ]
        with mock.patch.object(linux_mod, "_run_command") as linux_run, mock.patch.object(
            windows_mod, "_run_powershell"
        ) as win_run, mock.patch.object(windows_mod, "_ps_json") as win_json:
            for rule in invalid_rules:
                with self.assertRaises(InvalidArg, msg=repr(rule)):
                    backend.firewall_add(rule)
            # Windows 不允许端口范围；Linux 允许（此处只验证 Windows）
            if backend.os_name == "windows":
                with self.assertRaises(InvalidArg):
                    backend.firewall_add(
                        {"name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": "8000:9000"}
                    )
            linux_run.assert_not_called()
            win_run.assert_not_called()
            win_json.assert_not_called()


# ---------------------------------------------------------------------------
# HTTP 测试辅助
# ---------------------------------------------------------------------------


def http_request(port, method, path, json_body=None, body=None, cookie=None, csrf=None):
    headers = {}
    payload = body
    if json_body is not None:
        payload = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if body is not None:
        if isinstance(body, str):
            payload = body.encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    if cookie is not None:
        headers["Cookie"] = f"{COOKIE_NAME}={cookie}"
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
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


class ApiBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-dnf-api-")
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
                "refresh_seconds": 30,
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
        self.cookie, self.csrf = http_login(self.port)

    def tearDown(self):
        try:
            self.app.sampler.stop()
        finally:
            try:
                self.server.shutdown()
            finally:
                self.server.server_close()
                self.thread.join(timeout=5)

    def get(self, path, cookie=None):
        status, _headers, raw = http_request(
            self.port, "GET", path, cookie=self.cookie if cookie is None else cookie
        )
        return status, json_payload(raw)

    def post(self, path, body, cookie=None, csrf=None, raw_body=None):
        status, _headers, raw = http_request(
            self.port,
            "POST",
            path,
            json_body=body,
            body=raw_body,
            cookie=self.cookie if cookie is None else cookie,
            csrf=self.csrf if csrf is None else csrf,
        )
        return status, json_payload(raw)

    def last_audit(self):
        return self.app.audit.tail(limit=1)[0]


# ---------------------------------------------------------------------------
# API：认证 / CSRF
# ---------------------------------------------------------------------------


class NetApiAuthTests(ApiBase):
    def test_auth_required_for_all_routes(self):
        for method, path, body in (
            ("GET", "/api/docker/status", None),
            ("GET", "/api/docker/containers", None),
            ("GET", "/api/docker/images", None),
            ("GET", "/api/docker/logs?id=abc123", None),
            ("POST", "/api/docker/action", {"id": "abc123", "action": "start"}),
            ("GET", "/api/network", None),
            ("GET", "/api/firewall", None),
            ("POST", "/api/firewall/action", {"action": "toggle", "enabled": True}),
        ):
            status, _headers, raw = http_request(self.port, method, path, json_body=body)
            self.assertEqual(status, 401, (method, path, raw))
            payload = json_payload(raw)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "err.unauthorized")

    def test_csrf_required_for_posts(self):
        cases = (
            ("/api/docker/action", {"id": "abc123", "action": "start"}),
            ("/api/firewall/action", {"action": "toggle", "enabled": True}),
            ("/api/firewall/action", {"action": "delete", "id": "1"}),
            (
                "/api/firewall/action",
                {"action": "add", "name": "x", "direction": "in", "action": "allow", "protocol": "tcp", "port": 80},
            ),
        )
        with mock.patch.object(self.app.backend, "docker_action") as docker_act, mock.patch.object(
            self.app.backend, "firewall_set_enabled"
        ) as fw_toggle, mock.patch.object(
            self.app.backend, "firewall_delete"
        ) as fw_del, mock.patch.object(
            self.app.backend, "firewall_add"
        ) as fw_add:
            for path, body in cases:
                # 无 CSRF
                status, _headers, raw = http_request(
                    self.port, "POST", path, json_body=body, cookie=self.cookie
                )
                self.assertEqual(status, 403, (path, body, raw))
                self.assertEqual(json_payload(raw)["code"], "err.csrf")
                # 错误 CSRF
                status, _headers, raw = http_request(
                    self.port, "POST", path, json_body=body, cookie=self.cookie, csrf="wrong-token"
                )
                self.assertEqual(status, 403, (path, body, raw))
                self.assertEqual(json_payload(raw)["code"], "err.csrf")
            docker_act.assert_not_called()
            fw_toggle.assert_not_called()
            fw_del.assert_not_called()
            fw_add.assert_not_called()
        actions = [e["action"] for e in self.app.audit.tail(limit=50)]
        for action in ("docker.start", "firewall.toggle", "firewall.add", "firewall.delete"):
            self.assertNotIn(action, actions)


# ---------------------------------------------------------------------------
# API：mock 后端
# ---------------------------------------------------------------------------


class MockedNetApiTests(ApiBase):
    def test_docker_read_endpoints_and_bin_config(self):
        status_obj = {"installed": True, "version": "27.1.1", "running": True}
        containers = [
            {
                "id": "abc123def456",
                "name": "web",
                "image": "nginx:latest",
                "state": "running",
                "status": "Up 2 hours",
                "ports": "0.0.0.0:80->80/tcp",
                "created": "2026-12-30 10:00:00 +0800 CST",
            }
        ]
        images = [
            {
                "id": "sha256:1111",
                "repository": "nginx",
                "tag": "latest",
                "size": "187MB",
                "created": "2 weeks ago",
            }
        ]
        with mock.patch.object(
            self.app.backend, "docker_status", return_value=status_obj
        ) as st, mock.patch.object(
            self.app.backend, "docker_containers", return_value=containers
        ), mock.patch.object(
            self.app.backend, "docker_images", return_value=images
        ):
            status, payload = self.get("/api/docker/status")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], status_obj)
            self.assertTrue(st.called)
            status, payload = self.get("/api/docker/containers")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], containers)
            status, payload = self.get("/api/docker/images")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], images)

        # 配置 docker_bin 在请求时同步到后端
        self.app.config["docker_bin"] = "custom-docker"
        self.addCleanup(self.app.config.__setitem__, "docker_bin", "")
        seen = {}

        def fake_status():
            seen["bin"] = getattr(self.app.backend, "docker_bin", None)
            return status_obj

        with mock.patch.object(self.app.backend, "docker_status", side_effect=fake_status):
            status, payload = self.get("/api/docker/status")
        self.assertEqual(status, 200, payload)
        self.assertEqual(seen["bin"], "custom-docker")

    def test_docker_action_api_success_validation_and_errors(self):
        with mock.patch.object(self.app.backend, "docker_action") as act:
            status, payload = self.post("/api/docker/action", {"id": "abc123", "action": "start"})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {})
            act.assert_called_once_with("abc123", "start")
            entry = self.last_audit()
            self.assertEqual(entry["action"], "docker.start")
            self.assertEqual(entry["target"], "abc123")
            self.assertTrue(entry["ok"])

            act.reset_mock()
            status, payload = self.post("/api/docker/action", {"id": "web", "action": "rm"})
            self.assertEqual(status, 200, payload)
            act.assert_called_once_with("web", "rm")
            self.assertEqual(self.last_audit()["action"], "docker.rm")
            self.assertTrue(self.last_audit()["ok"])

            act.reset_mock()
            invalid_bodies = [
                {"id": "x; rm -rf /", "action": "start"},
                {"id": "", "action": "start"},
                {"id": "a b", "action": "stop"},
                {"id": 123, "action": "start"},
                {"id": None, "action": "start"},
                {"action": "start"},
                {"id": "abc", "action": "kill"},
                {"id": "abc", "action": "START"},
                {"id": "abc"},
                {"action": "start"},
                {},
            ]
            for body in invalid_bodies:
                status, payload = self.post("/api/docker/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertFalse(entry["ok"])
                self.assertTrue(entry["action"].startswith("docker."), entry)
            act.assert_not_called()
            # 非法 id + 合法动作 → 审计动作名带动作
            self.post("/api/docker/action", {"id": "x; rm -rf /", "action": "start"})
            entry = self.last_audit()
            self.assertEqual(entry["action"], "docker.start")
            self.assertFalse(entry["ok"])
            # 非法动作 → docker.action
            self.post("/api/docker/action", {"id": "abc", "action": "kill"})
            entry = self.last_audit()
            self.assertEqual(entry["action"], "docker.action")
            self.assertFalse(entry["ok"])

        for exc, code, http_status in (
            (NotFound("No such container: abc"), "err.not_found", 404),
            (NeedsAdmin("docker socket permission denied"), "err.needs_admin", 403),
            (Unsupported("docker is not installed"), "err.unsupported", 501),
            (OpsError("daemon error"), "err.op_failed", 500),
        ):
            with mock.patch.object(self.app.backend, "docker_action", side_effect=exc):
                status, payload = self.post("/api/docker/action", {"id": "abc", "action": "restart"})
            self.assertEqual(status, http_status, (exc, payload))
            self.assertEqual(payload["code"], code)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "docker.restart")
            self.assertEqual(entry["target"], "abc")
            self.assertFalse(entry["ok"])

    def test_docker_logs_api(self):
        with mock.patch.object(self.app.backend, "docker_logs", return_value=["l1", "l2"]) as logs:
            status, payload = self.get("/api/docker/logs?id=abc123&tail=50")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], {"id": "abc123", "lines": ["l1", "l2"]})
            logs.assert_called_once_with("abc123", tail=50)

            status, payload = self.get("/api/docker/logs?id=abc123&tail=99999")
            self.assertEqual(status, 200, payload)
            self.assertEqual(logs.call_args.kwargs["tail"], 2000)
            status, payload = self.get("/api/docker/logs?id=abc123&tail=0")
            self.assertEqual(logs.call_args.kwargs["tail"], 1)
            status, payload = self.get("/api/docker/logs?id=abc123&tail=-7")
            self.assertEqual(logs.call_args.kwargs["tail"], 1)
            status, payload = self.get("/api/docker/logs?id=abc123&tail=abc")
            self.assertEqual(logs.call_args.kwargs["tail"], 200)
            status, payload = self.get("/api/docker/logs?id=abc123")
            self.assertEqual(logs.call_args.kwargs["tail"], 200)

            logs.reset_mock()
            for path in (
                "/api/docker/logs",
                "/api/docker/logs?id=",
                "/api/docker/logs?id=x%3B%20rm%20-rf%20%2F",
                "/api/docker/logs?id=a%20b",
            ):
                status, payload = self.get(path)
                self.assertEqual(status, 400, (path, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
            logs.assert_not_called()

        with mock.patch.object(
            self.app.backend, "docker_logs", side_effect=Unsupported("docker is not installed")
        ):
            status, payload = self.get("/api/docker/logs?id=abc123")
        self.assertEqual(status, 501, payload)
        self.assertEqual(payload["code"], "err.unsupported")

    def test_network_api_merges_sections(self):
        ifaces = [
            {
                "name": "eth0",
                "mac": "00:11:22:33:44:55",
                "addresses": [{"family": "ipv4", "address": "192.168.1.10", "prefix": 24}],
                "up": True,
            }
        ]
        gateways = [{"address": "192.168.1.1", "device": "eth0", "metric": 100}]
        dns = ["192.168.1.1", "8.8.8.8"]
        ports = [{"proto": "tcp", "address": "0.0.0.0", "port": 22, "pid": 123, "process": "sshd"}]
        conns = [
            {
                "proto": "tcp",
                "local": "127.0.0.1:443",
                "remote": "127.0.0.1:54321",
                "state": "established",
                "pid": 400,
                "process": "nginx",
            }
        ]
        with mock.patch.object(
            self.app.backend,
            "network_info",
            return_value={"interfaces": ifaces, "gateways": gateways, "dns": dns},
        ), mock.patch.object(
            self.app.backend, "listening_ports", return_value=ports
        ), mock.patch.object(
            self.app.backend, "list_connections", return_value=conns
        ) as lc:
            status, payload = self.get("/api/network")
        self.assertEqual(status, 200, payload)
        self.assertEqual(
            payload["data"],
            {
                "interfaces": ifaces,
                "gateways": gateways,
                "dns": dns,
                "ports": ports,
                "connections": conns,
            },
        )
        lc.assert_called_once_with()

    def test_firewall_get_and_toggle(self):
        status_obj = {
            "backend": "windows",
            "enabled": True,
            "default_in": "block",
            "default_out": "allow",
            "can_toggle": True,
            "can_add": True,
            "can_delete": True,
            "rules": [],
            "total": 0,
            "truncated": False,
            "profiles": [],
        }
        with mock.patch.object(self.app.backend, "firewall_status", return_value=status_obj):
            status, payload = self.get("/api/firewall")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], status_obj)

        with mock.patch.object(
            self.app.backend, "firewall_set_enabled"
        ) as set_enabled, mock.patch.object(
            self.app.backend, "firewall_status", return_value=status_obj
        ):
            status, payload = self.post("/api/firewall/action", {"action": "toggle", "enabled": True})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], status_obj)
            set_enabled.assert_called_once_with(True)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.toggle")
            self.assertEqual(entry["target"], "true")
            self.assertTrue(entry["ok"])

            set_enabled.reset_mock()
            status, payload = self.post("/api/firewall/action", {"action": "toggle", "enabled": False})
            self.assertEqual(status, 200, payload)
            set_enabled.assert_called_once_with(False)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.toggle")
            self.assertEqual(entry["target"], "false")
            self.assertTrue(entry["ok"])

            set_enabled.reset_mock()
            for bad in ("true", "false", 1, 0, None, [], {}):
                status, payload = self.post("/api/firewall/action", {"action": "toggle", "enabled": bad})
                self.assertEqual(status, 400, (bad, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "firewall.toggle")
                self.assertFalse(entry["ok"])
            status, payload = self.post("/api/firewall/action", {"action": "toggle"})
            self.assertEqual(status, 400, payload)
            self.assertEqual(self.last_audit()["action"], "firewall.toggle")
            set_enabled.assert_not_called()

        with mock.patch.object(
            self.app.backend, "firewall_set_enabled", side_effect=NeedsAdmin("admin required")
        ):
            status, payload = self.post("/api/firewall/action", {"action": "toggle", "enabled": True})
        self.assertEqual(status, 403, payload)
        self.assertEqual(payload["code"], "err.needs_admin")
        entry = self.last_audit()
        self.assertEqual(entry["action"], "firewall.toggle")
        self.assertEqual(entry["target"], "true")
        self.assertFalse(entry["ok"])

        with mock.patch.object(
            self.app.backend, "firewall_set_enabled", side_effect=Unsupported("read-only backend")
        ):
            status, payload = self.post("/api/firewall/action", {"action": "toggle", "enabled": True})
        self.assertEqual(status, 501, payload)
        self.assertEqual(payload["code"], "err.unsupported")
        self.assertFalse(self.last_audit()["ok"])

        # 写入成功但刷新状态失败 → 返回 {} 且审计成功
        with mock.patch.object(self.app.backend, "firewall_set_enabled"), mock.patch.object(
            self.app.backend, "firewall_status", side_effect=OpsError("refresh failed")
        ):
            status, payload = self.post("/api/firewall/action", {"action": "toggle", "enabled": True})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], {})
        self.assertTrue(self.last_audit()["ok"])

    def test_firewall_add_api_forms_validation_and_errors(self):
        status_obj = {
            "backend": "windows",
            "enabled": True,
            "default_in": "block",
            "default_out": "allow",
            "can_toggle": True,
            "can_add": True,
            "can_delete": True,
            "rules": [],
            "total": 0,
            "truncated": False,
            "profiles": [],
        }
        expected_rule = {
            "name": "Web 80",
            "direction": "in",
            "action": "allow",
            "protocol": "tcp",
            "port": 80,
        }
        with mock.patch.object(self.app.backend, "firewall_add") as add, mock.patch.object(
            self.app.backend, "firewall_status", return_value=status_obj
        ):
            # 形式 1（按控制器原样）：顶层 action="add"，规则动作字段名冲突导致 JSON 解析后
            # action 取最后一个值 "allow" —— 由请求字段推断为 add 操作。
            status, payload = self.post(
                "/api/firewall/action",
                None,
                raw_body=(
                    '{"action":"add","name":"Web 80","direction":"in",'
                    '"action":"allow","protocol":"tcp","port":80}'
                ),
            )
            self.assertEqual(status, 200, (payload,))
            self.assertEqual(payload["data"], status_obj)
            add.assert_called_once_with(expected_rule)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.add")
            self.assertEqual(entry["target"], "Web 80")
            self.assertTrue(entry["ok"])

            # 形式 2：action="add" + rule_action
            add.reset_mock()
            status, payload = self.post(
                "/api/firewall/action",
                {
                    "action": "add",
                    "name": "Out DNS",
                    "direction": "outbound",
                    "rule_action": "deny",
                    "protocol": "UDP",
                    "port": "53",
                },
            )
            self.assertEqual(status, 200, payload)
            add.assert_called_once_with(
                {
                    "name": "Out DNS",
                    "direction": "out",
                    "action": "block",
                    "protocol": "udp",
                    "port": 53,
                }
            )
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.add")
            self.assertEqual(entry["target"], "Out DNS")
            self.assertTrue(entry["ok"])

            # 形式 3（规范写法，Task 10 前端使用）：{"action":"add","rule":{...}}
            add.reset_mock()
            status, payload = self.post(
                "/api/firewall/action",
                {
                    "action": "add",
                    "rule": {
                        "name": "Canonical DNS",
                        "direction": "outbound",
                        "action": "block",
                        "protocol": "udp",
                        "port": 53,
                    },
                },
            )
            self.assertEqual(status, 200, payload)
            add.assert_called_once_with(
                {
                    "name": "Canonical DNS",
                    "direction": "out",
                    "action": "block",
                    "protocol": "udp",
                    "port": 53,
                }
            )
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.add")
            self.assertEqual(entry["target"], "Canonical DNS")
            self.assertTrue(entry["ok"])

            # 形式 2 的端口范围（Linux 语法；Windows 后端会拒绝）
            add.reset_mock()
            status, payload = self.post(
                "/api/firewall/action",
                {
                    "action": "add",
                    "name": "Range",
                    "direction": "in",
                    "rule_action": "allow",
                    "protocol": "tcp",
                    "port": "8000:9000",
                },
            )
            self.assertEqual(status, 200, payload)
            add.assert_called_once_with(
                {
                    "name": "Range",
                    "direction": "in",
                    "action": "allow",
                    "protocol": "tcp",
                    "port": "8000:9000",
                }
            )

            # 扁平字面量（带 name 才按新增处理）：action 即规则动作
            add.reset_mock()
            status, payload = self.post(
                "/api/firewall/action",
                {
                    "action": "block",
                    "name": "Flat Block",
                    "direction": "in",
                    "protocol": "tcp",
                    "port": 8080,
                },
            )
            self.assertEqual(status, 200, payload)
            add.assert_called_once_with(
                {
                    "name": "Flat Block",
                    "direction": "in",
                    "action": "block",
                    "protocol": "tcp",
                    "port": 8080,
                }
            )
            self.assertEqual(self.last_audit()["action"], "firewall.add")
            self.assertEqual(self.last_audit()["target"], "Flat Block")

        # 校验失败（在调用后端前）
        with mock.patch.object(self.app.backend, "firewall_add") as add, mock.patch.object(
            self.app.backend, "firewall_status", return_value=status_obj
        ):
            invalid_bodies = [
                {"action": "add", "name": "", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": 80},
                {"action": "add", "name": "a" * 129, "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": 80},
                {"action": "add", "name": "x\ny", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": 80},
                {"action": "add", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": 80},
                {"action": "add", "name": "x", "direction": "sideways", "rule_action": "allow", "protocol": "tcp", "port": 80},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "permit", "protocol": "tcp", "port": 80},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "icmp", "port": 80},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": "abc"},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": 0},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": 65536},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "tcp", "port": "90:80"},
                # 端口范围 + protocol any → 400（不是 500）
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "any", "port": "8000:9000"},
                {"action": "add", "name": "x", "direction": "in", "protocol": "tcp", "port": 80},
                {"action": "add", "name": "x", "direction": "in", "rule_action": "allow", "protocol": "tcp"},
                {"action": "add", "name": "x"},
                {"action": "add"},
            ]
            for body in invalid_bodies:
                status, payload = self.post("/api/firewall/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "firewall.add", body)
                self.assertFalse(entry["ok"], body)
            add.assert_not_called()

        # 后端异常映射
        for exc, code, http_status in (
            (InvalidArg("platform rejected"), "err.invalid_arg", 400),
            (NeedsAdmin("admin required"), "err.needs_admin", 403),
            (Unsupported("read-only backend"), "err.unsupported", 501),
            (OpsError("rule add failed"), "err.op_failed", 500),
        ):
            with mock.patch.object(
                self.app.backend, "firewall_add", side_effect=exc
            ), mock.patch.object(self.app.backend, "firewall_status", return_value=status_obj):
                status, payload = self.post(
                    "/api/firewall/action",
                    {
                        "action": "add",
                        "name": "Web",
                        "direction": "in",
                        "rule_action": "allow",
                        "protocol": "tcp",
                        "port": 80,
                    },
                )
            self.assertEqual(status, http_status, (exc, payload))
            self.assertEqual(payload["code"], code)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.add")
            self.assertEqual(entry["target"], "Web")
            self.assertFalse(entry["ok"])

    def test_firewall_delete_and_unknown_action(self):
        status_obj = {"backend": "windows", "enabled": True, "rules": []}
        with mock.patch.object(self.app.backend, "firewall_delete") as delete, mock.patch.object(
            self.app.backend, "firewall_status", return_value=status_obj
        ):
            status, payload = self.post("/api/firewall/action", {"action": "delete", "id": "3"})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"], status_obj)
            delete.assert_called_once_with("3")
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.delete")
            self.assertEqual(entry["target"], "3")
            self.assertTrue(entry["ok"])

            # 真实规则名（空格/反斜杠/冒号/CJK/133 字符）原样传给后端，不 strip
            delete.reset_mock()
            for complex_id in (
                WIN_RULE_NAME_PROMPT,
                WIN_RULE_NAME_LONG,
                WIN_RULE_NAME_SMART,
                "HNS Container Networking - ICS DNS (TCP-In) - C08CB7B8-1111-2222-3333-444455556666 - 0",
                "我的 规则 (TCP-In)",
                "{ABC-123_xyz.}",
            ):
                status, payload = self.post("/api/firewall/action", {"action": "delete", "id": complex_id})
                self.assertEqual(status, 200, (complex_id, payload))
                delete.assert_called_with(complex_id)
                entry = self.last_audit()
                self.assertEqual(entry["action"], "firewall.delete")
                self.assertEqual(entry["target"], complex_id)
                self.assertTrue(entry["ok"])

            delete.reset_mock()
            for body in (
                {"action": "delete"},
                {"action": "delete", "id": ""},
                {"action": "delete", "id": "   "},
                {"action": "delete", "id": 123},
                {"action": "delete", "id": None},
                {"action": "delete", "id": "a\nb"},
                {"action": "delete", "id": "x" * 257},
                # PowerShell 通配符会误删多条规则 → 拒绝
                {"action": "delete", "id": "*"},
                {"action": "delete", "id": "Web*"},
                {"action": "delete", "id": "Web?"},
                {"action": "delete", "id": "Web[0-9]"},
            ):
                status, payload = self.post("/api/firewall/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "firewall.delete")
                self.assertFalse(entry["ok"])
            delete.assert_not_called()

        for exc, code, http_status in (
            (InvalidArg("bad rule id"), "err.invalid_arg", 400),
            (NotFound("rule not found"), "err.not_found", 404),
            (NeedsAdmin("admin required"), "err.needs_admin", 403),
            (Unsupported("read-only backend"), "err.unsupported", 501),
            (OpsError("delete failed"), "err.op_failed", 500),
        ):
            with mock.patch.object(
                self.app.backend, "firewall_delete", side_effect=exc
            ), mock.patch.object(self.app.backend, "firewall_status", return_value=status_obj):
                status, payload = self.post("/api/firewall/action", {"action": "delete", "id": "3"})
            self.assertEqual(status, http_status, (exc, payload))
            self.assertEqual(payload["code"], code)
            entry = self.last_audit()
            self.assertEqual(entry["action"], "firewall.delete")
            self.assertEqual(entry["target"], "3")
            self.assertFalse(entry["ok"])

        hdrs_ok = {
            "rule_action": "allow",
            "name": "Web 80",
            "direction": "in",
            "protocol": "tcp",
            "port": 80,
        }
        with mock.patch.object(self.app.backend, "firewall_status"):
            for body in (
                {"action": "purge"},
                {"action": "addx", **hdrs_ok},
                {},
                {"name": "Web", "direction": "in", "protocol": "tcp", "port": 80},
                {"action": 7, "name": "Web", "direction": "in", "protocol": "tcp", "port": 80},
                # 扁平字面量必须带规则 name 才视为新增；否则是未知操作
                {"action": "allow"},
                {"action": "deny"},
                {"action": "block", "direction": "in", "protocol": "tcp", "port": 80},
                {"action": "drop", "rule_action": "allow"},
            ):
                status, payload = self.post("/api/firewall/action", body)
                self.assertEqual(status, 400, (body, payload))
                self.assertEqual(payload["code"], "err.invalid_arg")
                entry = self.last_audit()
                self.assertEqual(entry["action"], "firewall.action")
                self.assertFalse(entry["ok"])


# ---------------------------------------------------------------------------
# Windows 实机只读断言
# ---------------------------------------------------------------------------


@unittest.skipUnless(sys.platform.startswith("win"), "Windows live tests")
class WindowsLiveNetTests(ApiBase):
    def test_windows_network_live(self):
        status, payload = self.get("/api/network")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"], payload)
        data = payload["data"]
        self.assertEqual(set(data.keys()), {"interfaces", "gateways", "dns", "ports", "connections"})
        interfaces = data["interfaces"]
        self.assertIsInstance(interfaces, list)
        self.assertGreaterEqual(len(interfaces), 1)
        for iface in interfaces:
            self.assertEqual(set(iface.keys()), IFACE_KEYS, iface)
            self.assertIsInstance(iface["name"], str)
            self.assertTrue(iface["name"])
            self.assertIsInstance(iface["mac"], str)
            self.assertIsInstance(iface["up"], bool)
            self.assertIsInstance(iface["addresses"], list)
            for addr in iface["addresses"]:
                self.assertEqual(set(addr.keys()), {"family", "address", "prefix"}, addr)
                self.assertIn(addr["family"], ("ipv4", "ipv6"))
                self.assertIsInstance(addr["address"], str)
                self.assertTrue(addr["address"])
                self.assertIsInstance(addr["prefix"], int)
                self.assertGreaterEqual(addr["prefix"], 0)
                self.assertLessEqual(addr["prefix"], 128)
        self.assertIsInstance(data["gateways"], list)
        for gw in data["gateways"]:
            self.assertEqual(set(gw.keys()), {"address", "device", "metric"}, gw)
            self.assertIsInstance(gw["address"], str)
            self.assertTrue(gw["address"])
            self.assertIsInstance(gw["device"], str)
            self.assertIsInstance(gw["metric"], int)
        self.assertIsInstance(data["dns"], list)
        for server in data["dns"]:
            self.assertIsInstance(server, str)
            self.assertTrue(server)

        ports = data["ports"]
        self.assertIsInstance(ports, list)
        self.assertGreaterEqual(len(ports), 1, "expected at least one listening port")
        for port in ports:
            self.assertEqual(set(port.keys()), PORT_KEYS, port)
            self.assertIn(port["proto"], ("tcp", "udp"))
            self.assertIsInstance(port["address"], str)
            self.assertIsInstance(port["port"], int)
            self.assertGreaterEqual(port["port"], 0)
            self.assertLessEqual(port["port"], 65535)
            self.assertTrue(port["pid"] is None or isinstance(port["pid"], int))
            self.assertIsInstance(port["process"], str)
        ports_sorted = [(p["port"], p["proto"], p["address"]) for p in ports]
        self.assertEqual(ports_sorted, sorted(ports_sorted))

        conns = data["connections"]
        self.assertIsInstance(conns, list)
        self.assertLessEqual(len(conns), 200)
        for conn in conns:
            self.assertEqual(set(conn.keys()), CONN_KEYS, conn)
            self.assertIn(conn["proto"], ("tcp", "udp"))
            self.assertEqual(conn["state"], "established")
            self.assertIsInstance(conn["local"], str)
            self.assertIsInstance(conn["remote"], str)
            self.assertIn(":", conn["local"])
            self.assertIn(":", conn["remote"])
            self.assertTrue(conn["pid"] is None or isinstance(conn["pid"], int))
            self.assertIsInstance(conn["process"], str)

    def test_windows_firewall_live_readonly(self):
        status, payload = self.get("/api/firewall")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["backend"], "windows")
        self.assertIsInstance(data["enabled"], bool)
        self.assertIsInstance(data["can_toggle"], bool)
        self.assertTrue(data["can_toggle"])
        self.assertTrue(data["can_add"])
        self.assertTrue(data["can_delete"])
        rules = data["rules"]
        self.assertIsInstance(rules, list)
        self.assertGreaterEqual(len(rules), 1)
        self.assertLessEqual(len(rules), 500)
        self.assertIsInstance(data["total"], int)
        self.assertGreaterEqual(data["total"], len(rules))
        self.assertIsInstance(data["truncated"], bool)
        self.assertEqual(data["truncated"], data["total"] > 500)
        self.assertIsInstance(data["profiles"], list)
        self.assertGreaterEqual(len(data["profiles"]), 1)
        profile_names = {p["name"] for p in data["profiles"]}
        self.assertTrue({"Domain", "Private", "Public"} & profile_names, profile_names)
        for rule in rules[:50]:
            self.assertEqual(set(rule.keys()), FW_RULE_KEYS, rule)
            self.assertIsInstance(rule["id"], str)
            self.assertTrue(rule["id"])
            self.assertIsInstance(rule["name"], str)
            self.assertIn(rule["direction"], ("in", "out", ""), rule)
            self.assertIsInstance(rule["action"], str)
            self.assertIsInstance(rule["protocol"], str)
            self.assertIsInstance(rule["port"], str)
            self.assertIsInstance(rule["enabled"], bool)
        # 删除校验必须接受 GET 返回的全部规则 id（真实 Windows 规则名可含空格、
        # 反斜杠、冒号、CJK，长度可达 133 字符）；只校验，不实际删除。
        for rule in rules:
            try:
                validated = parsers.validate_firewall_rule_id(rule["id"])
            except ValueError as exc:  # pragma: no cover - 失败时给出具体规则名
                self.fail(f"live rule id rejected by delete validation: {rule['id']!r}: {exc}")
            self.assertEqual(validated, rule["id"])
            self.assertLessEqual(len(rule["id"]), parsers.FIREWALL_RULE_ID_MAX)
        # 只读：不调用任何写操作

    def test_windows_docker_status_live(self):
        status, payload = self.get("/api/docker/status")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(set(data.keys()), {"installed", "version", "running"})
        self.assertIsInstance(data["installed"], bool)
        self.assertIsInstance(data["version"], str)
        self.assertIsInstance(data["running"], bool)
        if not data["installed"]:
            # 未安装 → 列表接口返回 501 Unsupported
            status, payload = self.get("/api/docker/containers")
            self.assertEqual(status, 501, payload)
            self.assertEqual(payload["code"], "err.unsupported")
            status, payload = self.get("/api/docker/images")
            self.assertEqual(status, 501, payload)
        elif data["running"]:
            status, payload = self.get("/api/docker/containers")
            self.assertEqual(status, 200, payload)
            self.assertIsInstance(payload["data"], list)
            for container in payload["data"]:
                self.assertEqual(set(container.keys()), CONTAINER_KEYS)
            status, payload = self.get("/api/docker/images")
            self.assertEqual(status, 200, payload)
            self.assertIsInstance(payload["data"], list)
            for image in payload["data"]:
                self.assertEqual(set(image.keys()), IMAGE_KEYS)
        else:
            # 已安装但守护进程未运行 → 列表接口返回 500 OpsError
            status, payload = self.get("/api/docker/containers")
            self.assertEqual(status, 500, payload)
            self.assertEqual(payload["code"], "err.op_failed")


if __name__ == "__main__":
    unittest.main()
