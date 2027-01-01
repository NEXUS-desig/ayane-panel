"""Task 4 测试：/api/stats、/api/capabilities 与采样器装配（真实 HTTP + 本机后端）。"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ayane_panel.auth import COOKIE_NAME
from ayane_panel.config import DEFAULTS, hash_password, save_config
from ayane_panel.errors import platform_error_mapper
from ayane_panel.httpd import PanelHTTPServer, build_app
from ayane_panel.platforms.base import Unsupported
from ayane_panel.sampler import HISTORY_KEYS, HISTORY_MAX, Sampler

USERNAME = "admin"
PASSWORD = "correct-horse-8"
PASSWORD_HASH = hash_password(PASSWORD)

TOP_KEYS = {
    "ts",
    "host",
    "cpu",
    "memory",
    "swap",
    "load",
    "uptime",
    "disks",
    "disk_io",
    "network",
    "top_processes",
    "history",
}
HOST_KEYS = {
    "hostname",
    "os",
    "os_label",
    "version",
    "kernel",
    "arch",
    "cpu_model",
    "cpu_count",
    "boot_time",
    "is_admin",
    "user",
}
HISTORY_KEYS = {"ts", "cpu", "mem", "rx", "tx", "disk_r", "disk_w"}
CAPABILITY_KEYS = {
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
}


class StatsApiTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-stats-")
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
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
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

    def request(self, method, path, json_body=None, cookie=None, csrf=None):
        headers = {}
        payload = None
        if json_body is not None:
            payload = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie is not None:
            headers["Cookie"] = f"{COOKIE_NAME}={cookie}"
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, resp.getheaders(), raw
        finally:
            conn.close()

    @staticmethod
    def _json(raw):
        return json.loads(raw.decode("utf-8"))

    def login(self):
        status, headers, raw = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": USERNAME, "password": PASSWORD},
        )
        self.assertEqual(status, 200, raw)
        cookie = None
        for name, value in headers:
            if name.lower() == "set-cookie" and value.startswith(COOKIE_NAME + "="):
                cookie = value.split(";", 1)[0][len(COOKIE_NAME) + 1 :]
                break
        self.assertIsNotNone(cookie)
        data = self._json(raw)["data"]
        return cookie, data["csrf"]

    def get_stats(self, cookie):
        status, _headers, raw = self.request("GET", "/api/stats", cookie=cookie)
        self.assertEqual(status, 200, raw)
        payload = self._json(raw)
        self.assertTrue(payload["ok"], payload)
        return payload["data"]


class StatsAuthTests(StatsApiTestCase):
    def test_stats_requires_auth(self):
        status, _headers, raw = self.request("GET", "/api/stats")
        self.assertEqual(status, 401, raw)
        payload = self._json(raw)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "err.unauthorized")

        status, _headers, raw = self.request("GET", "/api/capabilities")
        self.assertEqual(status, 401, raw)
        self.assertEqual(self._json(raw)["code"], "err.unauthorized")


class StatsStructureTests(StatsApiTestCase):
    def test_stats_structure(self):
        cookie, _csrf = self.login()
        deadline = time.time() + 3.0
        data = None
        while time.time() < deadline:
            data = self.get_stats(cookie)
            if data.get("history", {}).get("cpu") and data.get("memory", {}).get("total"):
                break
            time.sleep(0.1)
        self.assertIsNotNone(data)
        self.assertEqual(set(data.keys()), TOP_KEYS)
        self.assertIsInstance(data["ts"], (int, float))
        self.assertGreater(data["ts"], 1_700_000_000)

        host = data["host"]
        self.assertTrue(HOST_KEYS.issubset(host.keys()), host.keys())
        self.assertIsInstance(host["hostname"], str)
        self.assertTrue(host["hostname"])
        self.assertIn(host["os"], ("linux", "windows"))
        self.assertIsInstance(host["os_label"], str)
        self.assertTrue(host["os_label"])
        self.assertIsInstance(host["cpu_model"], str)
        self.assertGreaterEqual(host["cpu_count"], 1)
        self.assertIsInstance(host["is_admin"], bool)
        self.assertIsInstance(host["user"], str)
        self.assertIsInstance(host["boot_time"], (int, float))
        self.assertGreater(host["boot_time"], 0)

        cpu = data["cpu"]
        self.assertEqual(set(cpu.keys()), {"percent", "per_core", "count", "model"})
        self.assertIsInstance(cpu["percent"], (int, float))
        self.assertGreaterEqual(cpu["percent"], 0.0)
        self.assertLessEqual(cpu["percent"], 100.0)
        self.assertGreaterEqual(cpu["count"], 1)
        self.assertEqual(len(cpu["per_core"]), cpu["count"])
        for value in cpu["per_core"]:
            self.assertIsInstance(value, (int, float))
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 100.0)
        self.assertEqual(cpu["model"], host["cpu_model"])

        mem = data["memory"]
        self.assertEqual(set(mem.keys()), {"total", "used", "available", "percent"})
        self.assertGreater(mem["total"], 0)
        self.assertGreaterEqual(mem["used"], 0)
        self.assertGreaterEqual(mem["available"], 0)
        self.assertIsInstance(mem["percent"], (int, float))
        self.assertGreaterEqual(mem["percent"], 0.0)
        self.assertLessEqual(mem["percent"], 100.0)

        swap = data["swap"]
        self.assertEqual(set(swap.keys()), {"total", "used", "percent"})
        self.assertGreaterEqual(swap["total"], 0)
        self.assertGreaterEqual(swap["used"], 0)
        self.assertIsInstance(swap["percent"], (int, float))
        self.assertGreaterEqual(swap["percent"], 0.0)
        self.assertLessEqual(swap["percent"], 100.0)

        self.assertIsInstance(data["load"], list)
        for value in data["load"]:
            self.assertIsInstance(value, (int, float))
        self.assertIsInstance(data["uptime"], (int, float))
        self.assertGreater(data["uptime"], 0)

        disks = data["disks"]
        self.assertIsInstance(disks, list)
        self.assertGreater(len(disks), 0)
        for disk in disks:
            self.assertEqual(
                set(disk.keys()),
                {"mount", "device", "fstype", "total", "used", "free", "percent"},
            )
            self.assertIsInstance(disk["mount"], str)
            self.assertTrue(disk["mount"])
            self.assertIsInstance(disk["device"], str)
            self.assertIsInstance(disk["fstype"], str)
            self.assertGreater(disk["total"], 0)
            self.assertGreaterEqual(disk["used"], 0)
            self.assertGreaterEqual(disk["free"], 0)
            self.assertGreaterEqual(disk["percent"], 0.0)
            self.assertLessEqual(disk["percent"], 100.0)

        dio = data["disk_io"]
        self.assertEqual(set(dio.keys()), {"read_bps", "write_bps"})
        self.assertIsInstance(dio["read_bps"], (int, float))
        self.assertIsInstance(dio["write_bps"], (int, float))
        self.assertGreaterEqual(dio["read_bps"], 0.0)
        self.assertGreaterEqual(dio["write_bps"], 0.0)

        net = data["network"]
        self.assertEqual(set(net.keys()), {"rx_bps", "tx_bps", "interfaces"})
        self.assertGreaterEqual(net["rx_bps"], 0.0)
        self.assertGreaterEqual(net["tx_bps"], 0.0)
        self.assertIsInstance(net["interfaces"], list)
        for iface in net["interfaces"]:
            self.assertEqual(
                set(iface.keys()), {"name", "rx_bps", "tx_bps", "rx_total", "tx_total"}
            )
            self.assertIsInstance(iface["name"], str)
            self.assertGreaterEqual(iface["rx_bps"], 0.0)
            self.assertGreaterEqual(iface["tx_bps"], 0.0)
            self.assertGreaterEqual(iface["rx_total"], 0)
            self.assertGreaterEqual(iface["tx_total"], 0)

        procs = data["top_processes"]
        self.assertIsInstance(procs, list)
        self.assertLessEqual(len(procs), 5)

        hist = data["history"]
        self.assertEqual(set(hist.keys()), HISTORY_KEYS)
        lengths = {len(hist[key]) for key in HISTORY_KEYS}
        self.assertEqual(len(lengths), 1, lengths)
        count = lengths.pop()
        self.assertGreaterEqual(count, 1)
        self.assertLessEqual(count, 300)
        self.assertAlmostEqual(hist["ts"][-1], data["ts"], places=3)
        self.assertAlmostEqual(hist["cpu"][-1], cpu["percent"], places=3)
        self.assertAlmostEqual(hist["mem"][-1], mem["percent"], places=3)
        self.assertAlmostEqual(hist["rx"][-1], net["rx_bps"], places=3)
        self.assertAlmostEqual(hist["tx"][-1], net["tx_bps"], places=3)
        self.assertAlmostEqual(hist["disk_r"][-1], dio["read_bps"], places=3)
        self.assertAlmostEqual(hist["disk_w"][-1], dio["write_bps"], places=3)

    def test_snapshot_copy_isolation(self):
        first = self.app.sampler.snapshot()
        first["host"]["hostname"] = "mutated"
        first["cpu"]["per_core"].append(999.0)
        first["disks"].clear()
        first["memory"]["total"] = -1
        first["history"]["cpu"].append(123456.0)
        first["history"]["ts"].append(0.0)
        first["network"]["interfaces"].append({"name": "mutated-iface"})
        first["top_processes"].append({"pid": 1})

        second = self.app.sampler.snapshot()
        self.assertNotEqual(second["host"]["hostname"], "mutated")
        self.assertGreater(len(second["disks"]), 0)
        self.assertGreater(second["memory"]["total"], 0)
        self.assertEqual(len(second["cpu"]["per_core"]), second["cpu"]["count"])
        self.assertNotIn(123456.0, second["history"]["cpu"])
        self.assertNotIn(0.0, second["history"]["ts"])
        self.assertEqual(len(second["history"]["cpu"]), len(second["history"]["ts"]))
        self.assertNotIn(
            "mutated-iface", [iface["name"] for iface in second["network"]["interfaces"]]
        )
        self.assertNotIn({"pid": 1}, second["top_processes"])

    def test_me_uses_backend(self):
        cookie, _csrf = self.login()
        status, _headers, raw = self.request("GET", "/api/auth/me", cookie=cookie)
        self.assertEqual(status, 200, raw)
        me = self._json(raw)["data"]
        data = self.get_stats(cookie)
        self.assertEqual(me["os"], data["host"]["os"])
        self.assertEqual(me["hostname"], data["host"]["hostname"])
        self.assertEqual(me["is_admin"], data["host"]["is_admin"])


class CapabilitiesTests(StatsApiTestCase):
    def test_capabilities_keys(self):
        cookie, _csrf = self.login()
        status, _headers, raw = self.request("GET", "/api/capabilities", cookie=cookie)
        self.assertEqual(status, 200, raw)
        payload = self._json(raw)
        self.assertTrue(payload["ok"], payload)
        caps = payload["data"]
        self.assertEqual(set(caps.keys()), CAPABILITY_KEYS)
        for key, value in caps.items():
            self.assertIsInstance(value, dict, key)
            self.assertIn("available", value, key)
            self.assertIsInstance(value["available"], bool, key)
            if "reason" in value:
                self.assertIn(value["reason"], {"needs_admin", "not_installed", "unsupported"}, key)
                self.assertFalse(value["available"], key)
            if "unavailable" in value:
                self.fail(f"unexpected key in capabilities[{key}]")

        always_available = CAPABILITY_KEYS - {"docker", "terminal"}
        for key in always_available:
            self.assertTrue(caps[key]["available"], key)
        if not caps["docker"]["available"]:
            self.assertEqual(caps["docker"].get("reason"), "not_installed")


class SamplerWiringTests(StatsApiTestCase):
    def test_build_app_wires_backend_sampler_and_error_mapper(self):
        self.assertIsNotNone(self.app.backend)
        self.assertIsNotNone(self.app.sampler)
        self.assertIs(self.app.error_mapper, platform_error_mapper)
        cookie, _csrf = self.login()
        status, _headers, raw = self.request("GET", "/api/auth/me", cookie=cookie)
        self.assertEqual(status, 200, raw)
        self.assertEqual(self._json(raw)["data"]["os"], self.app.backend.os_name)
        self.assertTrue(self.app.sampler.running)

    def test_settings_updates_sampler_interval(self):
        cookie, csrf = self.login()
        status, _headers, raw = self.request(
            "POST",
            "/api/settings",
            json_body={"refresh_seconds": 7},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(self._json(raw)["data"]["refresh_seconds"], 7)
        self.assertEqual(self.app.sampler.interval, 7.0)
        # 采样线程仍存活并继续产出快照
        deadline = time.time() + 3.0
        data = None
        while time.time() < deadline:
            data = self.get_stats(cookie)
            if data.get("history", {}).get("cpu"):
                break
            time.sleep(0.1)
        self.assertIsNotNone(data)
        self.assertGreaterEqual(len(data["history"]["cpu"]), 1)


class FakeBackend:
    """确定性假后端：用于验证采样器差值计算、错误降级与历史裁剪。"""

    os_name = "linux"

    def __init__(self):
        self.tick = 0
        self.cpu_seq = [
            {"all": (800, 1000), "cores": [(400, 500), (400, 500)]},
            {"all": (820, 1100), "cores": [(410, 550), (410, 550)]},
        ]
        self.mem_seq = [
            {"total": 4000, "used": 1000, "available": 3000, "swap_total": 1000, "swap_used": 250},
            {"total": 4000, "used": 1500, "available": 2500, "swap_total": 1000, "swap_used": 500},
        ]
        self.net_seq = [
            {"eth0": (1000, 2000)},
            {"eth0": (3000, 3000)},
        ]
        self.disk_io_seq = [{"sda": (0, 0)}, {"sda": (2048, 4096)}]
        self.fail = False

    def _pick(self, seq):
        return seq[min(self.tick, len(seq) - 1)]

    def static_info(self):
        return {
            "hostname": "fake-host",
            "os": "linux",
            "os_label": "Fake Linux",
            "version": "1.0",
            "kernel": "6.0",
            "arch": "x86_64",
            "cpu_model": "Fake CPU",
            "cpu_count": 2,
            "boot_time": 1000.0,
            "is_admin": False,
            "user": "tester",
        }

    def cpu_times(self):
        if self.fail:
            raise RuntimeError("cpu boom")
        value = self._pick(self.cpu_seq)
        return {"all": value["all"], "cores": list(value["cores"])}

    def memory(self):
        if self.fail:
            raise RuntimeError("mem boom")
        return dict(self._pick(self.mem_seq))

    def loadavg(self):
        return [0.5, 0.4, 0.3]

    def uptime(self):
        return 123.4

    def disk_usage(self):
        if self.fail:
            raise OSError("disk boom")
        return [
            {
                "mount": "/",
                "device": "/dev/sda1",
                "fstype": "ext4",
                "total": 10000,
                "used": 2500,
                "free": 7500,
                "percent": 25.0,
            }
        ]

    def disk_io(self):
        return dict(self._pick(self.disk_io_seq))

    def net_io(self):
        return dict(self._pick(self.net_seq))

    def list_processes(self):
        if self.fail:
            raise Unsupported("not implemented")
        return [
            {"pid": pid, "ppid": 1, "name": f"p{pid}", "user": "u", "cpu_percent": float(pid * 10), "mem_percent": 1.0, "mem_rss": 1024, "status": "running", "cmdline": ""}
            for pid in range(1, 7)
        ]


class SamplerUnitTests(unittest.TestCase):
    def test_first_sample_zero_then_deltas(self):
        backend = FakeBackend()
        sampler = Sampler(backend, interval=2.0)
        with mock.patch(
            "ayane_panel.sampler.time.time", side_effect=[1000.0, 1002.0]
        ), mock.patch(
            "ayane_panel.sampler.time.monotonic", side_effect=[100.0, 102.0]
        ):
            sampler._sample_once()
            first = sampler.snapshot()
            backend.tick = 1
            sampler._sample_once()
            second = sampler.snapshot()

        # 首次采样：CPU/速率均为 0
        self.assertEqual(first["cpu"]["percent"], 0.0)
        self.assertEqual(first["cpu"]["per_core"], [0.0, 0.0])
        self.assertEqual(first["cpu"]["count"], 2)
        self.assertEqual(first["disk_io"], {"read_bps": 0.0, "write_bps": 0.0})
        self.assertEqual(first["network"]["rx_bps"], 0.0)
        self.assertEqual(first["network"]["tx_bps"], 0.0)
        self.assertEqual(first["memory"]["percent"], 25.0)
        self.assertEqual(first["swap"]["percent"], 25.0)
        self.assertEqual(first["load"], [0.5, 0.4, 0.3])
        self.assertEqual(first["uptime"], 123.4)
        self.assertEqual(len(first["history"]["cpu"]), 1)

        # 第二次采样（Δmono = 2s）：
        # 总体 CPU：(Δtotal=100, Δidle=20) → 80.0%
        self.assertEqual(second["cpu"]["percent"], 80.0)
        self.assertEqual(second["cpu"]["per_core"], [80.0, 80.0])
        self.assertEqual(second["memory"]["percent"], 37.5)
        self.assertEqual(second["swap"]["percent"], 50.0)
        # 网络：eth0 rx Δ=2000/2=1000、tx Δ=1000/2=500（lo 由平台后端过滤）
        self.assertEqual(second["network"]["rx_bps"], 1000.0)
        self.assertEqual(second["network"]["tx_bps"], 500.0)
        self.assertEqual(
            second["network"]["interfaces"],
            [{"name": "eth0", "rx_bps": 1000.0, "tx_bps": 500.0, "rx_total": 3000, "tx_total": 3000}],
        )
        # 磁盘 IO：Δread=2048/2=1024、Δwrite=4096/2=2048
        self.assertEqual(second["disk_io"], {"read_bps": 1024.0, "write_bps": 2048.0})

        # Top 进程：按 cpu_percent 降序取前 5（pid 6..2）
        self.assertEqual([p["pid"] for p in second["top_processes"]], [6, 5, 4, 3, 2])
        # 历史与快照一致
        hist = second["history"]
        self.assertEqual(hist["ts"], [1000.0, 1002.0])
        self.assertEqual(hist["cpu"], [0.0, 80.0])
        self.assertEqual(hist["mem"], [25.0, 37.5])
        self.assertEqual(hist["rx"], [0.0, 1000.0])
        self.assertEqual(hist["tx"], [0.0, 500.0])
        self.assertEqual(hist["disk_r"], [0.0, 1024.0])
        self.assertEqual(hist["disk_w"], [0.0, 2048.0])

    def test_backend_errors_degrade_without_crashing(self):
        backend = FakeBackend()
        backend.fail = True
        sampler = Sampler(backend, interval=2.0)
        sampler._sample_once()
        snap = sampler.snapshot()
        self.assertEqual(set(snap.keys()), TOP_KEYS)
        self.assertEqual(snap["cpu"]["percent"], 0.0)
        self.assertEqual(snap["cpu"]["count"], 2)
        self.assertEqual(len(snap["cpu"]["per_core"]), 2)
        self.assertEqual(snap["memory"], {"total": 0, "used": 0, "available": 0, "percent": 0.0})
        self.assertEqual(snap["swap"], {"total": 0, "used": 0, "percent": 0.0})
        self.assertEqual(snap["disks"], [])
        self.assertEqual(snap["top_processes"], [])
        self.assertEqual(len(snap["history"]["cpu"]), 1)

    def test_history_capped_at_300(self):
        backend = FakeBackend()
        sampler = Sampler(backend, interval=2.0)
        count = HISTORY_MAX + 5
        times = [1000.0 + i for i in range(count)]
        monos = [100.0 + i for i in range(count)]
        with mock.patch(
            "ayane_panel.sampler.time.time", side_effect=times
        ), mock.patch(
            "ayane_panel.sampler.time.monotonic", side_effect=monos
        ):
            for index in range(count):
                backend.tick = index
                sampler._sample_once()
        snap = sampler.snapshot()
        for key in HISTORY_KEYS:
            self.assertEqual(len(snap["history"][key]), HISTORY_MAX, key)
        self.assertEqual(snap["history"]["ts"][0], 1000.0 + 5)
        self.assertEqual(snap["history"]["ts"][-1], 1000.0 + count - 1)
        self.assertAlmostEqual(snap["history"]["ts"][-1], snap["ts"], places=3)

    def test_set_interval_validation(self):
        sampler = Sampler(FakeBackend(), interval=2.0)
        self.assertEqual(sampler.interval, 2.0)
        self.assertEqual(sampler.set_interval(7), 7.0)
        self.assertEqual(sampler.interval, 7.0)
        self.assertEqual(sampler.set_interval(0.01), 0.2)  # 下限保护
        self.assertEqual(sampler.interval, 0.2)
        sampler.set_interval(3)
        for bad in (0, -1, "abc", None, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                sampler.set_interval(bad)
        self.assertEqual(sampler.interval, 3.0)

    def test_interval_defaults_on_invalid_ctor_value(self):
        self.assertEqual(Sampler(FakeBackend(), interval="oops").interval, 2.0)
        self.assertEqual(Sampler(FakeBackend(), interval=0).interval, 2.0)
        self.assertEqual(Sampler(FakeBackend(), interval=1.5).interval, 1.5)

    def test_snapshot_before_start_is_valid_and_writable(self):
        sampler = Sampler(FakeBackend(), interval=2.0)
        snap = sampler.snapshot()
        self.assertEqual(set(snap.keys()), TOP_KEYS)
        self.assertEqual(snap["history"]["cpu"], [])
        snap["history"]["cpu"].append(1.0)
        self.assertEqual(sampler.snapshot()["history"]["cpu"], [])


if __name__ == "__main__":
    unittest.main()
