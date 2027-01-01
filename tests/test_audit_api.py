"""Task 13b 测试：审计日志读取接口 ``GET /api/audit``。"""

from __future__ import annotations

import unittest

from tests.test_httpd import HttpTestCase, USERNAME

AUDIT_FIELDS = {"ts", "user", "ip", "action", "target", "ok", "detail"}


class AuditApiTests(HttpTestCase):
    def get_audit(self, cookie, query=""):
        return self.request("GET", f"/api/audit{query}", cookie=cookie)

    def audit_data(self, cookie, query=""):
        resp = self.get_audit(cookie, query)
        self.assertEqual(resp.status, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertIsInstance(body["data"], list)
        return body["data"]

    def test_requires_auth(self):
        for query in ("", "?limit=10"):
            resp = self.request("GET", f"/api/audit{query}")
            self.assertEqual(resp.status, 401, query)
            body = resp.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "err.unauthorized")
            self.assertIsInstance(body["message"], str)
        # 未登录读取不会写入审计
        self.assertEqual(self.app.audit.tail(50), [])

    def test_returns_newest_first_entries_with_expected_fields(self):
        cookie, csrf, _ = self.login()
        entries = self.audit_data(cookie)
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual(set(entry), AUDIT_FIELDS)
            self.assertIsInstance(entry["ts"], str)
            self.assertIsInstance(entry["user"], str)
            self.assertIsInstance(entry["ip"], str)
            self.assertIsInstance(entry["action"], str)
            self.assertIsInstance(entry["target"], str)
            self.assertIsInstance(entry["ok"], bool)
            self.assertIsInstance(entry["detail"], str)

        first = entries[0]
        self.assertEqual(first["action"], "auth.login")
        self.assertEqual(first["user"], USERNAME)
        self.assertEqual(first["target"], USERNAME)
        self.assertEqual(first["ip"], "127.0.0.1")
        self.assertIs(first["ok"], True)
        self.assertEqual(first["detail"], "")

        # 写操作（POST /api/settings）产生新的审计记录，位于最前。
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={"default_theme": "dark"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        entries = self.audit_data(cookie)
        newest = entries[0]
        self.assertEqual(newest["action"], "settings.update")
        self.assertEqual(newest["target"], "default_theme")
        self.assertEqual(newest["detail"], "default_theme=dark")
        self.assertEqual(newest["user"], USERNAME)
        self.assertEqual(newest["ip"], "127.0.0.1")
        self.assertIs(newest["ok"], True)
        self.assertEqual(entries[1]["action"], "auth.login")

        # 时间戳按新 → 旧排列（允许同毫秒相等）。
        stamps = [entry["ts"] for entry in entries]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

        # 读取审计本身不是写操作，不产生新记录。
        self.assertEqual(self.audit_data(cookie), entries)

    def test_limit_clamping(self):
        cookie, _, _ = self.login()
        for i in range(1005):
            self.app.audit.log("test.event", target=str(i))

        one = self.audit_data(cookie, "?limit=1")
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["target"], "1004")

        for query in ("?limit=0", "?limit=-5", "?limit=-99999"):
            data = self.audit_data(cookie, query)
            self.assertEqual(len(data), 1, query)
            self.assertEqual(data[0]["target"], "1004", query)

        # 缺失 / 非法 / 空 → 默认 200。
        default = self.audit_data(cookie)
        self.assertEqual(len(default), 200)
        for query in ("?limit=abc", "?limit=2.5", "?limit=", "?limit=%20"):
            data = self.audit_data(cookie, query)
            self.assertEqual(len(data), 200, query)
            self.assertEqual(data[0]["target"], "1004", query)
            self.assertEqual(data[-1]["target"], "805", query)

        # 正常范围内按请求条数返回，新 → 旧。
        data = self.audit_data(cookie, "?limit=50")
        self.assertEqual(len(data), 50)
        self.assertEqual([e["target"] for e in data[:3]], ["1004", "1003", "1002"])
        self.assertEqual(data[-1]["target"], "955")

        # 超过上限 → 夹取到 1000。
        for query in ("?limit=1001", "?limit=99999", "?limit=1000000000"):
            data = self.audit_data(cookie, query)
            self.assertEqual(len(data), 1000, query)
            self.assertEqual(data[0]["target"], "1004", query)
            self.assertEqual(data[-1]["target"], "5", query)

        # 上限本身合法。
        self.assertEqual(len(self.audit_data(cookie, "?limit=1000")), 1000)

    def test_post_not_allowed(self):
        cookie, csrf, _ = self.login()
        resp = self.request("POST", "/api/audit", json_body={}, cookie=cookie, csrf=csrf)
        self.assertEqual(resp.status, 405)
        self.assertEqual(resp.json()["code"], "err.bad_request")


if __name__ == "__main__":
    unittest.main()
