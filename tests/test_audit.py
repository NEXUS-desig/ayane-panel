"""Task 2 测试：审计日志 JSONL 追加写入、尾部倒序读取与坏行容错。"""

import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

from ayane_panel.audit import AuditLog

FIELDS = {"ts", "user", "ip", "action", "target", "ok", "detail"}


class AuditLogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.audit = AuditLog(self.data_dir)
        self.path = self.data_dir / "audit.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def test_creates_data_dir_and_empty_tail(self):
        self.assertTrue(self.data_dir.is_dir())
        self.assertEqual(self.audit.tail(), [])
        # 新目录、尚无日志文件时 tail 返回空列表而非报错
        fresh = AuditLog(self.root / "nested" / "other")
        self.assertTrue((self.root / "nested" / "other").is_dir())
        self.assertEqual(fresh.tail(), [])

    def test_log_and_tail_order(self):
        self.audit.log(
            "auth.login",
            target="admin",
            ok=True,
            detail="登录成功",
            user="admin",
            ip="192.168.0.5",
        )
        self.audit.log(
            "settings.update",
            target="refresh_seconds",
            ok=False,
            detail="bad value",
            user="admin",
            ip="192.168.0.5",
        )
        self.audit.log(
            "process.kill", target="1234", ok=True, user="admin", ip="10.0.0.1"
        )

        items = self.audit.tail()
        self.assertEqual(len(items), 3)
        # 新 → 旧
        self.assertEqual(
            [i["action"] for i in items],
            ["process.kill", "settings.update", "auth.login"],
        )
        for item in items:
            self.assertEqual(set(item), FIELDS)
            self.assertIsInstance(item["ok"], bool)

        newest, mid, oldest = items
        self.assertEqual(newest["target"], "1234")
        self.assertEqual(newest["user"], "admin")
        self.assertEqual(newest["ip"], "10.0.0.1")
        self.assertEqual(newest["detail"], "")
        self.assertTrue(newest["ok"])
        self.assertFalse(mid["ok"])
        self.assertEqual(mid["detail"], "bad value")
        self.assertEqual(mid["target"], "refresh_seconds")
        self.assertEqual(oldest["detail"], "登录成功")
        self.assertEqual(oldest["ip"], "192.168.0.5")

        # ts 为 UTC ISO 8601（Z 或 +00:00），可被解析
        for item in items:
            self.assertTrue(
                item["ts"].endswith("Z") or item["ts"].endswith("+00:00"),
                item["ts"],
            )
            dt = datetime.fromisoformat(item["ts"].replace("Z", "+00:00"))
            self.assertIsNotNone(dt.tzinfo)
            self.assertEqual(dt.utcoffset().total_seconds(), 0)

        # 文件本身：每行一个 JSON，UTF-8 原文（CJK 不被转义），以换行结尾
        raw = self.path.read_text(encoding="utf-8")
        self.assertIn("登录成功", raw)
        self.assertNotIn("\\u767b", raw)
        self.assertTrue(raw.endswith("\n"))
        lines = raw.splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertIsInstance(json.loads(line), dict)

    def test_log_defaults(self):
        self.audit.log("simple")
        items = self.audit.tail(1)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(set(item), FIELDS)
        self.assertEqual(item["action"], "simple")
        self.assertEqual(item["target"], "")
        self.assertEqual(item["user"], "")
        self.assertEqual(item["ip"], "")
        self.assertEqual(item["detail"], "")
        self.assertIs(item["ok"], True)

        self.audit.log("failed", ok=False)
        self.assertIs(self.audit.tail(1)[0]["ok"], False)

    def test_tail_limit(self):
        for i in range(5):
            self.audit.log("op", target=str(i))
        self.assertEqual(
            [i["target"] for i in self.audit.tail(limit=2)], ["4", "3"]
        )
        self.assertEqual([i["target"] for i in self.audit.tail(limit=1)], ["4"])
        self.assertEqual(len(self.audit.tail(limit=10)), 5)
        self.assertEqual(len(self.audit.tail(limit=5)), 5)
        self.assertEqual(self.audit.tail(limit=0), [])

        # until：从新→旧序列的下标开始（分页）
        self.assertEqual(
            [i["target"] for i in self.audit.tail(limit=2, until=2)], ["2", "1"]
        )
        self.assertEqual(
            [i["target"] for i in self.audit.tail(limit=2, until=4)], ["0"]
        )
        self.assertEqual(self.audit.tail(limit=2, until=5), [])
        self.assertEqual(self.audit.tail(limit=2, until=10), [])
        self.assertEqual(
            [i["target"] for i in self.audit.tail(limit=2, until=0)], ["4", "3"]
        )
        self.assertEqual(
            [i["target"] for i in self.audit.tail(limit=2, until=None)], ["4", "3"]
        )

    def test_default_limit_is_200(self):
        for i in range(230):
            self.audit.log("op", target=str(i))
        items = self.audit.tail()
        self.assertEqual(len(items), 200)
        self.assertEqual(items[0]["target"], "229")
        self.assertEqual(items[-1]["target"], "30")

    def test_survives_corrupt_line(self):
        self.audit.log("first")
        with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("not json at all\n")
            fh.write('{"action": "truncated"\n')
            fh.write("\n")
            fh.write("   \n")
            fh.write("123\n")
            fh.write('["a","list"]\n')
            fh.write('"just a string"\n')
            fh.write("null\n")
        with open(self.path, "ab") as fh:
            fh.write(b"\xff\xfe not utf8\n")
        self.audit.log("last", target="t")

        items = self.audit.tail()
        self.assertEqual([i["action"] for i in items], ["last", "first"])

        # 全部都是坏行时返回空列表，不抛异常
        fresh_dir = self.root / "all-corrupt"
        fresh_dir.mkdir(parents=True)
        (fresh_dir / "audit.jsonl").write_text("garbage\n{\"broken\": \n", encoding="utf-8")
        self.assertEqual(AuditLog(fresh_dir).tail(), [])

    def test_concurrent_writes_are_ordered_and_valid(self):
        def worker(worker_id):
            for i in range(25):
                self.audit.log(
                    "concurrent",
                    target=f"{worker_id}-{i}",
                    user="管理员",
                    ip="127.0.0.1",
                    detail="并发写入",
                )

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        items = self.audit.tail(limit=1000)
        self.assertEqual(len(items), 100)
        self.assertEqual(len({i["target"] for i in items}), 100)
        self.assertEqual({i["user"] for i in items}, {"管理员"})
        raw_lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw_lines), 100)
        for line in raw_lines:
            self.assertIsInstance(json.loads(line), dict)


if __name__ == "__main__":
    unittest.main()
