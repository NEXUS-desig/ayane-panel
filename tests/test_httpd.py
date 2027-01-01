"""Task 3 测试：HTTP 核心、路由、静态、认证与设置 API。"""

from __future__ import annotations

import base64
import contextlib
import gzip
import http.client
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from ayane_panel import VERSION
from ayane_panel.api import auth_api, settings_api
from ayane_panel.api.auth_api import host_info
from ayane_panel.auth import COOKIE_NAME
from ayane_panel.config import (
    DEFAULTS,
    ConfigError,
    hash_password,
    load_config,
    save_config,
    verify_password,
)
from ayane_panel.errors import (
    ApiError,
    STATUS_BY_CODE,
    platform_error_mapper,
    status_for_code,
)
from ayane_panel.httpd import (
    Ctx,
    PanelApp,
    PanelHTTPServer,
    Request,
    Response,
    Router,
    accepts_gzip,
    build_app,
    is_compressible,
    mime_type,
)
from ayane_panel.terminal import TokenStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent
USERNAME = "admin"
PASSWORD = "correct-horse-8"
NEW_PASSWORD = "brand-new-pass-9"
# 模块级只哈希一次，避免每个用例重复 ~200k 次 PBKDF2 迭代。
PASSWORD_HASH = hash_password(PASSWORD)


# ---------------------------------------------------------------------------
# HTTP 测试辅助
# ---------------------------------------------------------------------------


class ClientResponse:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers  # list[(name, value)]
        self.body = body

    def header(self, name):
        lname = name.lower()
        for key, value in self.headers:
            if key.lower() == lname:
                return value
        return None

    def headers_all(self, name):
        lname = name.lower()
        return [v for k, v in self.headers if k.lower() == lname]

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def extract_cookie(resp, name=COOKIE_NAME):
    for value in resp.headers_all("Set-Cookie"):
        first = value.split(";", 1)[0].strip()
        if first.startswith(name + "="):
            return first[len(name) + 1 :]
    return None


def basic_header(user, password):
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


class HttpTestCase(unittest.TestCase):
    """每个用例：独立临时配置 + 全新 app + 127.0.0.1:0 测试服务器。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-http-")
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
            # 显式停止采样线程（幂等；server_close() 也会停止，双保险避免
            # 后台线程泄漏到后续测试并干扰模块级 mock/全局 patch）。
            self.app.sampler.stop()
        finally:
            try:
                self.server.shutdown()
            finally:
                self.server.server_close()
                self.thread.join(timeout=5)

    def request(
        self,
        method,
        path,
        body=None,
        headers=None,
        json_body=None,
        cookie=None,
        csrf=None,
        auth_header=None,
    ):
        hdrs = dict(headers or {})
        payload = body
        if json_body is not None:
            payload = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            payload = body.encode("utf-8")
        if cookie is not None:
            hdrs["Cookie"] = f"{COOKIE_NAME}={cookie}"
        if csrf is not None:
            hdrs["X-CSRF-Token"] = csrf
        if auth_header is not None:
            hdrs["Authorization"] = auth_header
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return ClientResponse(resp.status, resp.getheaders(), raw)
        finally:
            conn.close()

    def login(self, username=USERNAME, password=PASSWORD):
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": username, "password": password},
        )
        self.assertEqual(resp.status, 200, resp.text)
        payload = resp.json()
        self.assertTrue(payload["ok"])
        cookie = extract_cookie(resp)
        self.assertIsNotNone(cookie)
        return cookie, payload["data"]["csrf"], resp


# ---------------------------------------------------------------------------
# 健康检查 / 认证
# ---------------------------------------------------------------------------


class HealthAndAuthTests(HttpTestCase):
    def test_health_no_auth(self):
        resp = self.request("GET", "/api/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            resp.json(),
            {"ok": True, "data": {"status": "ok", "version": VERSION}},
        )
        self.assertEqual(resp.header("Content-Type"), "application/json; charset=utf-8")
        self.assertIsNone(resp.header("Set-Cookie"))

    def test_api_requires_auth(self):
        for method, path in (
            ("GET", "/api/auth/me"),
            ("GET", "/api/settings"),
            ("POST", "/api/settings"),
            ("POST", "/api/auth/password"),
            ("POST", "/api/auth/logout"),
        ):
            resp = self.request(method, path, json_body={})
            self.assertEqual(resp.status, 401, f"{method} {path}")
            body = resp.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "err.unauthorized")
            self.assertIsInstance(body["message"], str)

    def test_login_wrong_and_right(self):
        # 错误密码
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": USERNAME, "password": "wrong-password"},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.login_failed")
        self.assertIsNone(extract_cookie(resp))
        # 错误用户名
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": "root", "password": PASSWORD},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.login_failed")
        # 非字符串凭据同样视为登录失败
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": USERNAME, "password": 12345},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.login_failed")

        # 正确凭据
        cookie, csrf, resp = self.login()
        body = resp.json()
        self.assertEqual(body["data"]["user"], USERNAME)
        self.assertTrue(isinstance(csrf, str) and csrf)
        set_cookie = resp.header("Set-Cookie")
        self.assertIsNotNone(set_cookie)
        self.assertTrue(set_cookie.startswith(f"{COOKIE_NAME}={cookie};"))
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertIn(f"Max-Age={12 * 3600}", set_cookie)

        # 带 Cookie 访问 /api/auth/me
        resp = self.request("GET", "/api/auth/me", cookie=cookie)
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["user"], USERNAME)
        self.assertEqual(data["csrf"], csrf)
        self.assertIsInstance(data["is_admin"], bool)
        self.assertIsInstance(data["hostname"], str)
        self.assertTrue(data["hostname"])
        self.assertIsInstance(data["os"], str)
        self.assertTrue(data["os"])
        self.assertEqual(data["version"], VERSION)

        # 审计：成功与失败各有一条 auth.login
        entries = [
            e for e in self.app.audit.tail(50) if e["action"] == "auth.login"
        ]
        oks = sorted(e["ok"] for e in entries)
        self.assertEqual(oks, [False, False, False, True])
        success = [e for e in entries if e["ok"]][0]
        self.assertEqual(success["user"], USERNAME)
        self.assertEqual(success["target"], USERNAME)
        self.assertEqual(success["ip"], "127.0.0.1")

    def test_login_uses_separate_csrf_per_session(self):
        _, csrf1, _ = self.login()
        _, csrf2, _ = self.login()
        self.assertNotEqual(csrf1, csrf2)

    def test_rate_limit_login(self):
        for attempt in range(10):
            resp = self.request(
                "POST",
                "/api/auth/login",
                json_body={"username": USERNAME, "password": "not-the-password"},
            )
            self.assertEqual(resp.status, 401, f"attempt {attempt + 1}: {resp.text}")
            self.assertEqual(resp.json()["code"], "err.login_failed")
        # 第 11 次即使凭据正确也返回 429
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": USERNAME, "password": PASSWORD},
        )
        self.assertEqual(resp.status, 429)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "err.rate_limited")
        self.assertIsNone(extract_cookie(resp))
        # 限速检查先于请求体解析
        resp = self.request("POST", "/api/auth/login", body="{bad")
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.json()["code"], "err.rate_limited")

    def test_logout_invalidates(self):
        cookie, csrf, _ = self.login()
        # 不带 CSRF 的登出被拒绝
        resp = self.request("POST", "/api/auth/logout", cookie=cookie)
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")
        # 带 CSRF 登出
        resp = self.request("POST", "/api/auth/logout", cookie=cookie, csrf=csrf)
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json(), {"ok": True, "data": {}})
        set_cookie = resp.header("Set-Cookie")
        self.assertIsNotNone(set_cookie)
        self.assertTrue(set_cookie.startswith(f"{COOKIE_NAME}=;"))
        self.assertIn("Max-Age=0", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Path=/", set_cookie)
        # 浏览器清掉 Cookie 后访问受保护 API → 401
        resp = self.request("GET", "/api/auth/me", cookie="")
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.unauthorized")
        resp = self.request("GET", "/api/auth/me")
        self.assertEqual(resp.status, 401)
        actions = [e["action"] for e in self.app.audit.tail(50)]
        self.assertIn("auth.logout", actions)
        logout_entry = self.app.audit.tail(50)[0]
        self.assertEqual(logout_entry["action"], "auth.logout")
        self.assertEqual(logout_entry["user"], USERNAME)
        self.assertEqual(logout_entry["ip"], "127.0.0.1")

    def test_basic_auth_behavior(self):
        good = basic_header(USERNAME, PASSWORD)
        # 默认禁用 Basic
        resp = self.request("GET", "/api/auth/me", auth_header=good)
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.unauthorized")

        # 打开 allow_basic_auth（与会话保持一致：Auth.allow_basic + config）
        self.app.auth.allow_basic = True
        self.app.config["allow_basic_auth"] = True

        resp = self.request("GET", "/api/auth/me", auth_header=good)
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["user"], USERNAME)
        self.assertIsNone(data["csrf"])  # Basic-only 没有会话 CSRF
        self.assertEqual(data["version"], VERSION)

        resp = self.request("GET", "/api/settings", auth_header=good)
        self.assertEqual(resp.status, 200)

        # 错误 Basic 密码
        resp = self.request(
            "GET", "/api/auth/me", auth_header=basic_header(USERNAME, "nope-nope")
        )
        self.assertEqual(resp.status, 401)

        # 无 Cookie 的 Basic 写操作无法通过 CSRF
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={"default_lang": "en"},
            auth_header=good,
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")

        # Cookie 会话 + Basic 头同时存在：使用 Cookie 会话的 CSRF 正常写入
        cookie, csrf, _ = self.login()
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={"default_lang": "en"},
            cookie=cookie,
            csrf=csrf,
            auth_header=good,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json()["data"]["default_lang"], "en")


# ---------------------------------------------------------------------------
# 改密
# ---------------------------------------------------------------------------


class PasswordTests(HttpTestCase):
    def test_change_password_flow(self):
        cookie, csrf, _ = self.login()

        # 缺少 CSRF → 403
        resp = self.request(
            "POST",
            "/api/auth/password",
            json_body={"current": PASSWORD, "new": NEW_PASSWORD},
            cookie=cookie,
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")

        # 当前密码错误 → 400 err.password_wrong
        resp = self.request(
            "POST",
            "/api/auth/password",
            json_body={"current": "wrong-current", "new": NEW_PASSWORD},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.password_wrong")

        # 新密码不合法 → 400 err.invalid_arg
        for bad_new in ("short", "", "1234567", 12345678, None, ["12345678"]):
            resp = self.request(
                "POST",
                "/api/auth/password",
                json_body={"current": PASSWORD, "new": bad_new},
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(resp.status, 400, f"new={bad_new!r}")
            self.assertEqual(resp.json()["code"], "err.invalid_arg")
        # 非字符串 current
        resp = self.request(
            "POST",
            "/api/auth/password",
            json_body={"current": None, "new": NEW_PASSWORD},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.password_wrong")
        # 失败尝试后密码未变
        self.assertEqual(self.app.auth.password_hash, PASSWORD_HASH)

        # 正确改密
        resp = self.request(
            "POST",
            "/api/auth/password",
            json_body={"current": PASSWORD, "new": NEW_PASSWORD},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json()["ok"], True)

        # 旧会话仍然有效（含 CSRF 写操作）
        resp = self.request("GET", "/api/auth/me", cookie=cookie)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json()["data"]["csrf"], csrf)
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={"default_theme": "dark"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200)

        # 配置已持久化
        self.assertEqual(
            self.app.config["password_hash"], self.app.auth.password_hash
        )
        self.assertTrue(verify_password(NEW_PASSWORD, self.app.auth.password_hash))
        disk = load_config(self.config_path)
        self.assertTrue(verify_password(NEW_PASSWORD, disk["password_hash"]))
        self.assertFalse(verify_password(PASSWORD, disk["password_hash"]))
        self.assertNotIn("_generated_password", disk)

        # 旧密码登录失败；新密码登录成功
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": USERNAME, "password": PASSWORD},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.login_failed")
        new_cookie, new_csrf, _ = self.login(password=NEW_PASSWORD)
        self.assertTrue(new_cookie)
        self.assertTrue(new_csrf)

        entries = [
            e for e in self.app.audit.tail(100) if e["action"] == "auth.password"
        ]
        self.assertTrue(entries)
        self.assertTrue(any(e["ok"] for e in entries))
        self.assertTrue(any(not e["ok"] for e in entries))
        self.assertTrue(all(e["user"] == USERNAME for e in entries))


# ---------------------------------------------------------------------------
# 配置并发写入（app.config_lock）
# ---------------------------------------------------------------------------


class ConfigConcurrencyTests(HttpTestCase):
    def test_concurrent_password_and_settings_updates_are_serialized(self):
        """并发改密 + 改设置：串行化后磁盘与内存必须同时保留两项更新。

        若无 ``app.config_lock``：设置线程先快照旧配置（旧密码哈希），在其
        ``save_config`` 被拖慢期间改密线程完成落盘并写入新哈希；随后设置
        线程用旧快照覆盖磁盘，新密码哈希丢失（重启后旧密码复活）。
        """
        cookie, csrf, _ = self.login()
        settings_entered = threading.Event()
        password_saved = threading.Event()
        real_settings_save = settings_api.save_config
        real_auth_save = auth_api.save_config

        def slow_settings_save(path, cfg):
            settings_entered.set()
            # 给改密线程留出足够窗口（持锁时改密线程会被阻塞直到这里完成）
            password_saved.wait(0.8)
            return real_settings_save(path, cfg)

        def signalling_auth_save(path, cfg):
            try:
                return real_auth_save(path, cfg)
            finally:
                password_saved.set()

        results = {}

        def do_settings():
            results["settings"] = self.request(
                "POST",
                "/api/settings",
                json_body={"default_theme": "dark"},
                cookie=cookie,
                csrf=csrf,
            )

        def do_password():
            try:
                results["password"] = self.request(
                    "POST",
                    "/api/auth/password",
                    json_body={"current": PASSWORD, "new": NEW_PASSWORD},
                    cookie=cookie,
                    csrf=csrf,
                )
            finally:
                password_saved.set()

        with mock.patch.object(
            settings_api, "save_config", side_effect=slow_settings_save
        ), mock.patch.object(
            auth_api, "save_config", side_effect=signalling_auth_save
        ):
            t_settings = threading.Thread(target=do_settings)
            t_password = threading.Thread(target=do_password)
            t_settings.start()
            self.assertTrue(settings_entered.wait(5), "settings save was not reached")
            t_password.start()
            t_settings.join(10)
            t_password.join(10)

        self.assertFalse(t_settings.is_alive(), "settings request hung")
        self.assertFalse(t_password.is_alive(), "password request hung")
        self.assertEqual(
            results["settings"].status, 200, results["settings"].text
        )
        self.assertEqual(
            results["password"].status, 200, results["password"].text
        )

        # 磁盘：两项更新都在；新密码哈希未被设置保存的旧快照覆盖
        disk = load_config(self.config_path)
        self.assertEqual(disk["default_theme"], "dark")
        self.assertTrue(verify_password(NEW_PASSWORD, disk["password_hash"]))
        self.assertFalse(verify_password(PASSWORD, disk["password_hash"]))
        # 内存与磁盘一致
        self.assertEqual(self.app.config["default_theme"], "dark")
        self.assertEqual(
            self.app.config["password_hash"], disk["password_hash"]
        )
        self.assertTrue(verify_password(NEW_PASSWORD, self.app.auth.password_hash))

    def test_change_password_rollback_keeps_memory_and_disk_consistent(self):
        """落盘失败时（持锁）回滚内存哈希；之后的设置保存不会写出新哈希。"""
        cookie, csrf, _ = self.login()
        with mock.patch.object(
            auth_api, "save_config", side_effect=ConfigError("disk full")
        ):
            resp = self.request(
                "POST",
                "/api/auth/password",
                json_body={"current": PASSWORD, "new": NEW_PASSWORD},
                cookie=cookie,
                csrf=csrf,
            )
        self.assertEqual(resp.status, 500)
        self.assertEqual(resp.json()["code"], "err.internal")
        # 内存已回滚；旧密码仍可登录、旧哈希可继续签发会话
        self.assertEqual(self.app.auth.password_hash, PASSWORD_HASH)
        self.assertEqual(self.app.config["password_hash"], PASSWORD_HASH)
        resp = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": USERNAME, "password": PASSWORD},
        )
        self.assertEqual(resp.status, 200, resp.text)
        # 磁盘仍是旧哈希
        disk = load_config(self.config_path)
        self.assertTrue(verify_password(PASSWORD, disk["password_hash"]))
        self.assertFalse(verify_password(NEW_PASSWORD, disk["password_hash"]))


# ---------------------------------------------------------------------------
# 设置 API
# ---------------------------------------------------------------------------


class SettingsTests(HttpTestCase):
    def test_csrf_required_for_post(self):
        cookie, csrf, _ = self.login()
        # 无 token
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={"default_lang": "en"},
            cookie=cookie,
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")
        # 错 token
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={"default_lang": "en"},
            cookie=cookie,
            csrf="wrong-token",
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.csrf")
        # 两次失败都没有改配置
        self.assertEqual(load_config(self.config_path)["default_lang"], "zh")

        # 正确 token
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={
                "default_lang": "en",
                "default_theme": "dark",
                "refresh_seconds": 5,
            },
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["default_lang"], "en")
        self.assertEqual(data["default_theme"], "dark")
        self.assertEqual(data["refresh_seconds"], 5)
        # 内存与磁盘均已更新
        self.assertEqual(self.app.config["default_lang"], "en")
        self.assertEqual(self.app.config["default_theme"], "dark")
        self.assertEqual(self.app.config["refresh_seconds"], 5)
        disk = load_config(self.config_path)
        self.assertEqual(disk["default_lang"], "en")
        self.assertEqual(disk["default_theme"], "dark")
        self.assertEqual(disk["refresh_seconds"], 5)
        self.assertEqual(disk["host"], "127.0.0.1")
        self.assertEqual(disk["port"], 0)
        self.assertEqual(disk["username"], USERNAME)

        # GET /api/settings
        resp = self.request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(resp.status, 200, resp.text)
        settings = resp.json()["data"]
        self.assertEqual(
            set(settings),
            {
                "default_lang",
                "default_theme",
                "refresh_seconds",
                "host",
                "port",
                "username",
                "allow_basic_auth",
            },
        )
        self.assertEqual(settings["default_lang"], "en")
        self.assertEqual(settings["username"], USERNAME)
        self.assertIs(settings["allow_basic_auth"], False)

        # 审计
        actions = [e["action"] for e in self.app.audit.tail(50)]
        self.assertIn("settings.update", actions)

    def test_settings_validation(self):
        cookie, csrf, _ = self.login()
        invalid_payloads = [
            {"default_lang": "fr"},
            {"default_lang": 1},
            {"default_lang": None},
            {"default_theme": "blue"},
            {"default_theme": ""},
            {"refresh_seconds": 0},
            {"refresh_seconds": 31},
            {"refresh_seconds": -1},
            {"refresh_seconds": "5"},
            {"refresh_seconds": 2.5},
            {"refresh_seconds": True},
            {"refresh_seconds": None},
            # 有效字段 + 无效字段：整体拒绝，不能部分写入
            {"default_lang": "ja", "refresh_seconds": 99},
        ]
        for payload in invalid_payloads:
            resp = self.request(
                "POST",
                "/api/settings",
                json_body=payload,
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(resp.status, 400, f"{payload!r}: {resp.text}")
            body = resp.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "err.invalid_arg")
        self.assertEqual(self.app.config["default_lang"], "zh")
        disk = load_config(self.config_path)
        self.assertEqual(disk["default_lang"], "zh")
        self.assertEqual(disk["refresh_seconds"], 2)

        # 不可通过设置接口修改的字段被忽略
        resp = self.request(
            "POST",
            "/api/settings",
            json_body={
                "host": "1.2.3.4",
                "port": 1234,
                "username": "evil",
                "allow_basic_auth": True,
                "password_hash": "x",
                "default_lang": "ja",
            },
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(resp.status, 200, resp.text)
        disk = load_config(self.config_path)
        self.assertEqual(disk["host"], "127.0.0.1")
        self.assertEqual(disk["port"], 0)
        self.assertEqual(disk["username"], USERNAME)
        self.assertFalse(disk["allow_basic_auth"])
        self.assertEqual(disk["default_lang"], "ja")
        self.assertEqual(disk["default_theme"], "auto")

        # 边界值 1 / 30 合法；zh/en/ja 与 light/dark/auto 合法
        for lang in ("zh", "en", "ja"):
            for seconds in (1, 30):
                resp = self.request(
                    "POST",
                    "/api/settings",
                    json_body={"default_lang": lang, "refresh_seconds": seconds},
                    cookie=cookie,
                    csrf=csrf,
                )
                self.assertEqual(resp.status, 200, resp.text)
        for theme in ("light", "dark", "auto"):
            resp = self.request(
                "POST",
                "/api/settings",
                json_body={"default_theme": theme},
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(resp.status, 200, resp.text)


# ---------------------------------------------------------------------------
# 请求体 / JSON 错误
# ---------------------------------------------------------------------------


class RequestBodyTests(HttpTestCase):
    def test_invalid_json_body_returns_400(self):
        cookie, csrf, _ = self.login()
        cases = [
            b"{bad",
            b"",
            b"   ",
            b"[1,2,3]",
            b'"a string"',
            b"null",
            b"123",
            b"{",
            b'{"a":}',
            b"\xff\xfe",
        ]
        for payload in cases:
            resp = self.request(
                "POST",
                "/api/settings",
                body=payload,
                headers={"Content-Type": "application/json"},
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(
                resp.status, 400, f"payload={payload!r}: {resp.status} {resp.text}"
            )
            body = resp.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "err.bad_request")
        # 配置未被触碰
        self.assertEqual(load_config(self.config_path)["default_lang"], "zh")

        # 公开接口无效 JSON 同样 400（不是 500）
        resp = self.request(
            "POST",
            "/api/auth/login",
            body=b"{bad",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["code"], "err.bad_request")

    def test_body_too_large_413(self):
        with mock.patch("ayane_panel.httpd.MAX_BODY_BYTES", 64):
            resp = self.request(
                "POST",
                "/api/auth/login",
                body=b"x" * 200,
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(resp.status, 413)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "err.bad_request")

    def test_body_too_large_413_survives_segmented_body(self):
        """请求头与请求体分 TCP 段到达时，413 响应不能因未读数据 RST 而丢失。

        回归：旧实现拒绝超大请求体后直接关闭连接；若请求体后到并留在内核
        接收缓冲区，close 会发送 TCP RST，客户端（尤其 Windows）会丢弃已
        写出的 413 响应并报 WinError 10053。
        """
        with mock.patch("ayane_panel.httpd.MAX_BODY_BYTES", 64):
            for _ in range(10):
                sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
                try:
                    sock.sendall(
                        b"POST /api/auth/login HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Content-Length: 200\r\n\r\n"
                    )
                    time.sleep(0.02)
                    sock.sendall(b"x" * 200)
                    chunks = []
                    while True:
                        data = sock.recv(4096)
                        if not data:
                            break
                        chunks.append(data)
                finally:
                    sock.close()
                raw = b"".join(chunks)
                head, _, body = raw.partition(b"\r\n\r\n")
                self.assertIn(b" 413 ", head.split(b"\r\n", 1)[0], raw[:120])
                self.assertEqual(
                    json.loads(body.decode("utf-8"))["code"], "err.bad_request"
                )

    def test_invalid_content_length_returns_400(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(
                b"POST /api/auth/login HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: nope\r\n"
                b"Connection: close\r\n\r\n"
            )
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        raw = b"".join(chunks)
        head, _, body = raw.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0]
        self.assertIn(b" 400 ", status_line, raw[:200])
        self.assertEqual(json.loads(body.decode("utf-8"))["code"], "err.bad_request")

    def test_query_parse(self):
        def query_handler(ctx):
            return Response.ok({"query": ctx.query, "path": ctx.req.path})

        self.app.router.add(
            "GET", "/api/_test/query", query_handler, auth=False, csrf=False
        )
        resp = self.request(
            "GET",
            "/api/_test/query?a=1&b=hello%20world&b=second&empty=&flag"
            "&plus=a+b&enc=%E4%B8%AD",
        )
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(
            data["query"],
            {
                "a": "1",
                "b": "second",
                "empty": "",
                "flag": "",
                "plus": "a b",
                "enc": "中",
            },
        )
        self.assertEqual(data["path"], "/api/_test/query")

        resp = self.request("GET", "/api/_test/query")
        self.assertEqual(resp.json()["data"]["query"], {})

        # query 不参与路径匹配
        self.app.router.add(
            "GET", "/api/_test/only-get", query_handler, auth=False, csrf=False
        )
        resp = self.request("GET", "/api/_test/only-get?x=1")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json()["data"]["query"], {"x": "1"})


# ---------------------------------------------------------------------------
# 路由与 404/405
# ---------------------------------------------------------------------------


class RoutingTests(HttpTestCase):
    def test_unknown_api_404_json(self):
        for method, path in (
            ("GET", "/api/nope"),
            ("POST", "/api/nope"),
            ("GET", "/api"),
            ("GET", "/api/"),
            ("DELETE", "/api/auth/nope"),
        ):
            resp = self.request(method, path)
            self.assertEqual(resp.status, 404, f"{method} {path}: {resp.text}")
            body = resp.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "err.not_found")
            self.assertEqual(
                resp.header("Content-Type"), "application/json; charset=utf-8"
            )

    def test_unknown_non_api_404_text(self):
        for path in ("/nope", "/favicon.ico", "/apiary", "/staticx/a.js"):
            resp = self.request("GET", path)
            self.assertEqual(resp.status, 404, path)
            self.assertEqual(
                resp.header("Content-Type"), "text/plain; charset=utf-8"
            )
            self.assertIn("not found", resp.text)
            with self.assertRaises(ValueError):
                resp.json()

    def test_method_mismatch_405(self):
        resp = self.request("GET", "/api/auth/login")
        self.assertEqual(resp.status, 405)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "err.bad_request")
        resp = self.request("DELETE", "/api/auth/me")
        self.assertEqual(resp.status, 405)
        self.assertEqual(resp.json()["code"], "err.bad_request")

    def test_dynamic_route_params_live(self):
        def item_handler(ctx):
            return Response.ok(
                {"item_id": ctx.params["item_id"], "raw": ctx.params.get("raw")}
            )

        self.app.router.add(
            "GET", "/api/items/{item_id}", item_handler, auth=False, csrf=False
        )
        self.app.router.add(
            "GET",
            "/api/items/{item_id}/raw",
            lambda ctx: Response.ok({"raw": ctx.params["item_id"]}),
            auth=False,
            csrf=False,
        )
        resp = self.request("GET", "/api/items/42")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json()["data"], {"item_id": "42", "raw": None})
        resp = self.request("GET", "/api/items/%E4%B8%AD")
        self.assertEqual(resp.json()["data"]["item_id"], "中")
        resp = self.request("GET", "/api/items/42/raw")
        self.assertEqual(resp.json()["data"], {"raw": "42"})
        resp = self.request("GET", "/api/items/42/extra")
        self.assertEqual(resp.status, 404)


# ---------------------------------------------------------------------------
# 静态文件 / gzip / 流式 / HEAD
# ---------------------------------------------------------------------------


class StaticAndTransferTests(HttpTestCase):
    def test_static_index_and_traversal(self):
        resp = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn(b"<html", resp.body)
        self.assertEqual(resp.header("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(resp.header("Cache-Control"), "no-cache")
        index_body = resp.body

        resp = self.request("GET", "/index.html")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, index_body)

        resp = self.request("GET", "/static/index.html")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, index_body)
        self.assertEqual(resp.header("Cache-Control"), "no-cache")

        # 穿越：指向 static 根之外已存在的真实文件也不能读到
        traversals = (
            "/static/../panel.py",
            "/static/../config.example.json",
            "/static/../ayane_panel/config.py",
            "/static/%2e%2e/panel.py",
            "/static/..%2fpanel.py",
            "/static/js/../../panel.py",
            "/static/..%5cpanel.py",
            "/static//etc/passwd",
            "/static/C:/Windows/win.ini",
        )
        for path in traversals:
            resp = self.request("GET", path)
            self.assertEqual(resp.status, 404, f"{path}: {resp.status}")
            self.assertNotIn(b"import", resp.body, path)
            self.assertNotIn(b"config", resp.body, path)
            self.assertEqual(
                resp.header("Content-Type"), "text/plain; charset=utf-8", path
            )

        for path in ("/static/nope.js", "/static/", "/static/.", "/static/js/"):
            resp = self.request("GET", path)
            self.assertEqual(resp.status, 404, path)
            self.assertIn("not found", resp.text)

    def test_static_mime_types_live(self):
        root = self.tmp / "static_root"
        (root / "js").mkdir(parents=True)
        (root / "index.html").write_text("<html>temp</html>", encoding="utf-8")
        (root / "js" / "app.js").write_text("export const x = 1;", encoding="utf-8")
        (root / "js" / "mod.mjs").write_text("export default 1;", encoding="utf-8")
        (root / "app.css").write_text("body{}", encoding="utf-8")
        (root / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (root / "data.bin").write_bytes(b"\x00\x01\x02")
        self.app.static_root = root

        cases = (
            ("/", "text/html; charset=utf-8"),
            ("/static/js/app.js", "text/javascript"),
            ("/static/js/mod.mjs", "text/javascript"),
            ("/static/app.css", "text/css"),
            ("/static/logo.png", "image/png"),
            ("/static/data.bin", "application/octet-stream"),
        )
        for path, ctype in cases:
            resp = self.request("GET", path)
            self.assertEqual(resp.status, 200, path)
            self.assertEqual(resp.header("Content-Type"), ctype, path)
            self.assertEqual(resp.header("Cache-Control"), "no-cache", path)

    def test_gzip_when_accepted(self):
        big = {"blob": "x" * 4096, "n": 7}
        self.app.router.add(
            "GET",
            "/api/_test/big",
            lambda ctx: Response.ok(big),
            auth=False,
            csrf=False,
        )
        self.app.router.add(
            "GET",
            "/api/_test/binary",
            lambda ctx: Response(
                status=200, body=b"\x00" * 4096, content_type="application/octet-stream"
            ),
            auth=False,
            csrf=False,
        )

        resp = self.request(
            "GET", "/api/_test/big", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.header("Content-Encoding"), "gzip")
        self.assertEqual(
            resp.header("Content-Type"), "application/json; charset=utf-8"
        )
        self.assertEqual(int(resp.header("Content-Length")), len(resp.body))
        self.assertIn("Accept-Encoding", resp.header("Vary") or "")
        plain = gzip.decompress(resp.body)
        self.assertEqual(json.loads(plain.decode("utf-8")), {"ok": True, "data": big})

        # 支持逗号分隔的编码列表
        resp = self.request(
            "GET",
            "/api/_test/big",
            headers={"Accept-Encoding": "deflate, gzip, br"},
        )
        self.assertEqual(resp.header("Content-Encoding"), "gzip")
        self.assertEqual(json.loads(gzip.decompress(resp.body).decode()), {"ok": True, "data": big})

        # 未声明 gzip → 不压缩
        resp = self.request("GET", "/api/_test/big")
        self.assertIsNone(resp.header("Content-Encoding"))
        self.assertEqual(resp.json(), {"ok": True, "data": big})

        # q=0 → 不压缩
        resp = self.request(
            "GET", "/api/_test/big", headers={"Accept-Encoding": "gzip;q=0"}
        )
        self.assertIsNone(resp.header("Content-Encoding"))

        # 低于 1024 字节 → 不压缩
        resp = self.request(
            "GET", "/api/health", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(resp.status, 200)
        self.assertIsNone(resp.header("Content-Encoding"))
        self.assertEqual(resp.json()["data"]["status"], "ok")

        # 非可压缩类型 → 不压缩
        resp = self.request(
            "GET", "/api/_test/binary", headers={"Accept-Encoding": "gzip"}
        )
        self.assertIsNone(resp.header("Content-Encoding"))
        self.assertEqual(resp.body, b"\x00" * 4096)

    def test_response_streaming_iterable(self):
        chunks = [b"hello ", b"streamed ", b"world\n", b"x" * 1500, b""]
        closed = []

        def gen():
            try:
                for chunk in chunks:
                    yield chunk
            finally:
                closed.append(True)

        self.app.router.add(
            "GET",
            "/api/_test/stream",
            lambda ctx: Response(
                status=200, body=gen(), content_type="application/octet-stream"
            ),
            auth=False,
            csrf=False,
        )
        resp = self.request(
            "GET", "/api/_test/stream", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, b"".join(chunks))
        self.assertEqual(resp.header("Content-Type"), "application/octet-stream")
        self.assertIsNone(resp.header("Content-Encoding"))
        self.assertIsNone(resp.header("Content-Length"))
        self.assertEqual((resp.header("Connection") or "").lower(), "close")
        self.assertTrue(closed)

    def test_response_streaming_explicit_content_length(self):
        def gen():
            yield b"abc"
            yield b"def"

        self.app.router.add(
            "GET",
            "/api/_test/stream-len",
            lambda ctx: Response(
                status=206,
                body=gen(),
                headers={"Content-Range": "bytes 0-5/6", "Content-Length": "6"},
                content_type="application/octet-stream",
            ),
            auth=False,
            csrf=False,
        )
        resp = self.request("GET", "/api/_test/stream-len")
        self.assertEqual(resp.status, 206)
        self.assertEqual(resp.body, b"abcdef")
        self.assertEqual(resp.header("Content-Length"), "6")
        self.assertEqual(resp.header("Content-Range"), "bytes 0-5/6")
        self.assertEqual((resp.header("Connection") or "").lower(), "close")

    def test_head_request(self):
        get_resp = self.request("GET", "/")
        resp = self.request("HEAD", "/")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, b"")
        self.assertEqual(resp.header("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(int(resp.header("Content-Length")), len(get_resp.body))

        get_health = self.request("GET", "/api/health")
        resp = self.request("HEAD", "/api/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, b"")
        self.assertEqual(int(resp.header("Content-Length")), len(get_health.body))


# ---------------------------------------------------------------------------
# WebSocket 升级钩子 / 错误映射
# ---------------------------------------------------------------------------


class HookTests(HttpTestCase):
    def test_ws_upgrade_hook(self):
        # 未注册 ws handler → 404 JSON（注意 /api/terminal/ws 已由 Task 7 注册）
        resp = self.request(
            "GET",
            "/api/_unregistered/ws",
            headers={"Connection": "Upgrade", "Upgrade": "websocket"},
        )
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["code"], "err.not_found")

        # 注册后：do_GET 的升级分支把原始 handler 交给回调
        seen = []

        def fake_ws(handler):
            seen.append(handler)
            handler.wfile.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nws-ok"
            )
            handler.close_connection = True

        self.app.ws_handlers["/api/terminal/ws"] = fake_ws
        resp = self.request(
            "GET",
            "/api/terminal/ws",
            headers={"Connection": "Upgrade", "Upgrade": "websocket"},
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, b"ws-ok")

        # 非升级请求仍走普通路由（不存在 → 404）
        resp = self.request("GET", "/api/terminal/ws")
        self.assertEqual(resp.status, 404)

    def test_ws_upgrade_requires_connection_upgrade_token(self):
        """升级条件收紧：必须同时有 Upgrade: websocket 与 Connection 的 upgrade token。"""
        seen = []

        def fake_ws(handler):
            seen.append(handler)
            handler.wfile.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            )
            handler.close_connection = True

        self.app.ws_handlers["/api/_test/ws"] = fake_ws
        for headers in (
            {"Upgrade": "websocket"},
            {"Upgrade": "websocket", "Connection": "keep-alive"},
            {"Upgrade": "websocket", "Connection": "keep-alive, upgrade2"},
            {"Connection": "Upgrade"},
            {"Upgrade": "h2c", "Connection": "Upgrade"},
        ):
            resp = self.request("GET", "/api/_test/ws", headers=headers)
            self.assertEqual(resp.status, 404, f"{headers}: {resp.text}")
            self.assertEqual(resp.json()["code"], "err.not_found")
            self.assertEqual(seen, [], headers)

        # 大小写不敏感 + 逗号分隔多 token → 进入 WS 分支
        for headers in (
            {"Upgrade": "WebSocket", "Connection": "Upgrade"},
            {"Upgrade": "websocket", "Connection": "keep-alive, Upgrade"},
            {"Upgrade": "websocket", "Connection": "UPGRADE, keep-alive"},
        ):
            resp = self.request("GET", "/api/_test/ws", headers=headers)
            self.assertEqual(resp.status, 200, f"{headers}: {resp.text}")
            self.assertEqual(resp.body, b"ok")
        self.assertEqual(len(seen), 3)

        # 路径未注册：即使升级头正确也返回 404 JSON（不握手）
        resp = self.request(
            "GET",
            "/api/_test/unknown-ws",
            headers={"Upgrade": "websocket", "Connection": "Upgrade"},
        )
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["code"], "err.not_found")

    def test_error_mapper_used(self):
        def raise_perm(ctx):
            raise PermissionError("denied by OS")

        def raise_value(ctx):
            raise ValueError("kaboom")

        def raise_api(ctx):
            raise ApiError("err.needs_admin", 403, "root required", {"module": "x"})

        self.app.router.add(
            "GET", "/api/_test/perm", raise_perm, auth=False, csrf=False
        )
        self.app.router.add(
            "GET", "/api/_test/boom", raise_value, auth=False, csrf=False
        )
        self.app.router.add(
            "GET", "/api/_test/api", raise_api, auth=False, csrf=False
        )

        # 未设置 mapper：未捕获异常 → 500 err.internal + stderr traceback
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            resp = self.request("GET", "/api/_test/boom")
        self.assertEqual(resp.status, 500)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "err.internal")
        self.assertIn("ValueError", buf.getvalue())

        # ApiError 直接映射，data 透传
        resp = self.request("GET", "/api/_test/api")
        self.assertEqual(resp.status, 403)
        body = resp.json()
        self.assertEqual(body["code"], "err.needs_admin")
        self.assertEqual(body["message"], "root required")
        self.assertEqual(body["data"], {"module": "x"})

        # 设置 mapper 后平台异常被映射
        self.app.error_mapper = platform_error_mapper
        resp = self.request("GET", "/api/_test/perm")
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.json()["code"], "err.permission_denied")
        # 无法映射的异常仍为 500
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            resp = self.request("GET", "/api/_test/boom")
        self.assertEqual(resp.status, 500)
        self.assertEqual(resp.json()["code"], "err.internal")
        self.assertIn("ValueError", buf.getvalue())

        # mapper 自身抛异常 → 退回 500，不崩溃
        def broken_mapper(exc):
            raise RuntimeError("mapper exploded")

        self.app.error_mapper = broken_mapper
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            resp = self.request("GET", "/api/_test/perm")
        self.assertEqual(resp.status, 500)
        self.assertEqual(resp.json()["code"], "err.internal")

    def test_handler_must_return_response(self):
        self.app.router.add(
            "GET",
            "/api/_test/none",
            lambda ctx: {"not": "a response"},
            auth=False,
            csrf=False,
        )
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            resp = self.request("GET", "/api/_test/none")
        self.assertEqual(resp.status, 500)
        self.assertEqual(resp.json()["code"], "err.internal")
        self.assertIn("TypeError", buf.getvalue())


# ---------------------------------------------------------------------------
# 应用装配 / 数据目录 / 会话密钥
# ---------------------------------------------------------------------------


class AppWiringTests(HttpTestCase):
    def test_app_attributes(self):
        self.assertIsInstance(self.app, PanelApp)
        # Task 4：build_app 装配平台后端、采样线程与错误映射器。
        self.assertIsNotNone(self.app.backend)
        self.assertIsNotNone(self.app.sampler)
        self.assertIn(self.app.backend.os_name, ("linux", "windows"))
        self.assertTrue(self.app.sampler.running)
        self.assertEqual(self.app.config_path, self.config_path)
        self.assertEqual(self.app.data_dir, self.tmp / "data")
        self.assertIsInstance(self.app.router, Router)
        # Task 7：终端 WS 路径已注册；一次性令牌存储为 TokenStore。
        self.assertIn("/api/terminal/ws", self.app.ws_handlers)
        self.assertTrue(callable(self.app.ws_handlers["/api/terminal/ws"]))
        self.assertIsInstance(self.app.terminal_tokens, TokenStore)
        self.assertIs(self.app.error_mapper, platform_error_mapper)
        self.assertEqual(Path(self.app.static_root).name, "static")
        # 配置读-改-写共享锁：可重入
        with self.app.config_lock:
            with self.app.config_lock:
                pass

    def test_session_secret_persisted_and_shared(self):
        secret_path = self.tmp / "data" / "session_secret"
        self.assertTrue(secret_path.is_file())
        secret = secret_path.read_bytes()
        self.assertEqual(len(secret), 32)
        if os.name != "nt":
            self.assertEqual(secret_path.stat().st_mode & 0o777, 0o600)

        cookie, csrf, _ = self.login()
        # 同一配置的第二个 app 实例（模拟重启）能校验旧会话
        app2 = build_app(self.config_path)
        self.addCleanup(app2.sampler.stop)
        self.assertEqual(app2.auth.secret, secret)
        payload = app2.auth.verify_cookie(cookie)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["u"], USERNAME)
        self.assertTrue(app2.auth.verify_csrf(payload, csrf))
        self.assertEqual(secret_path.read_bytes(), secret)

    def test_data_dir_absolute_and_override(self):
        abs_dir = self.tmp / "absdata"
        cfg = dict(DEFAULTS)
        cfg.update(
            {
                "username": USERNAME,
                "password_hash": PASSWORD_HASH,
                "data_dir": str(abs_dir),
            }
        )
        cfg_path = self.tmp / "cfg2.json"
        save_config(cfg_path, cfg)

        app = build_app(cfg_path)
        self.addCleanup(app.sampler.stop)
        self.assertEqual(app.data_dir, abs_dir)
        self.assertTrue((abs_dir / "session_secret").is_file())
        self.assertEqual(app.audit.path, abs_dir / "audit.jsonl")
        app.audit.log("test.event")
        self.assertTrue((abs_dir / "audit.jsonl").is_file())

        override = self.tmp / "override"
        app2 = build_app(cfg_path, data_dir=str(override))
        self.addCleanup(app2.sampler.stop)
        self.assertEqual(app2.data_dir, override)
        self.assertTrue((override / "session_secret").is_file())
        # 覆盖只影响运行时，不改写 config 中的 data_dir
        self.assertEqual(app2.config["data_dir"], str(abs_dir))


class SamplerLifecycleTests(unittest.TestCase):
    """回归：HttpTestCase 生命周期结束后不残留 ``ayane-sampler`` 线程。"""

    def test_http_testcase_teardown_stops_sampler(self):
        class Probe(HttpTestCase):
            def runTest(self):
                self.assertTrue(self.app.sampler.running)

        before = {
            t for t in threading.enumerate() if t.name == "ayane-sampler" and t.is_alive()
        }
        probe = Probe()
        probe.setUp()
        try:
            probe.runTest()
            self.assertTrue(probe.app.sampler.running)
        finally:
            probe.tearDown()
        self.assertFalse(probe.app.sampler.running)
        deadline = time.time() + 2.0
        alive = set()
        while time.time() < deadline:
            alive = {
                t
                for t in threading.enumerate()
                if t.name == "ayane-sampler" and t.is_alive()
            } - before
            if not alive:
                break
            time.sleep(0.02)
        self.assertEqual(alive, set(), "sampler thread leaked after HttpTestCase tearDown")


# ---------------------------------------------------------------------------
# 单元测试：Router / Response / Ctx / 错误 / MIME / host_info
# ---------------------------------------------------------------------------


def _ok(ctx):
    return Response.ok()


class RouterUnitTests(unittest.TestCase):
    def test_literal_and_param(self):
        router = Router()
        route = router.add("GET", "/api/items/{item_id}", _ok, auth=False, csrf=False)
        self.assertIsInstance(route, object)
        r, params = router.match("GET", "/api/items/42")
        self.assertIsNotNone(r)
        self.assertEqual(params, {"item_id": "42"})
        self.assertEqual(router.match("GET", "/api/items"), (None, None))
        self.assertEqual(router.match("GET", "/api/items/42/extra"), (None, None))
        self.assertEqual(router.match("GET", "/api/items/"), (None, None))
        # 小写 method 也能匹配
        self.assertIsNotNone(router.match("get", "/api/items/42")[0])

    def test_trailing_star(self):
        router = Router()
        router.add("GET", "/api/files/*", _ok, auth=False, csrf=False)
        _, params = router.match("GET", "/api/files/a/b/c")
        self.assertEqual(params, {"*": "a/b/c"})
        _, params = router.match("GET", "/api/files/")
        self.assertEqual(params, {"*": ""})
        _, params = router.match("GET", "/api/files")
        self.assertEqual(params, {"*": ""})
        self.assertEqual(router.match("GET", "/api/filesx/a"), (None, None))

    def test_registration_order(self):
        first = lambda ctx: Response.ok({"which": "param"})
        second = lambda ctx: Response.ok({"which": "literal"})
        router = Router()
        router.add("GET", "/api/x/{a}", first)
        router.add("GET", "/api/x/fixed", second)
        route, params = router.match("GET", "/api/x/fixed")
        self.assertIs(route.fn, first)
        self.assertEqual(params, {"a": "fixed"})

        router2 = Router()
        router2.add("GET", "/api/x/fixed", second)
        router2.add("GET", "/api/x/{a}", first)
        route, _ = router2.match("GET", "/api/x/fixed")
        self.assertIs(route.fn, second)

    def test_method_mismatch_405(self):
        router = Router()
        router.add("POST", "/api/only-post", _ok)
        with self.assertRaises(ApiError) as cm:
            router.match("GET", "/api/only-post")
        self.assertEqual(cm.exception.status, 405)
        self.assertEqual(cm.exception.code, "err.bad_request")
        self.assertIsInstance(cm.exception.message, str)
        self.assertEqual(router.match("GET", "/api/other"), (None, None))

    def test_multiple_params_and_root(self):
        router = Router()
        router.add("GET", "/", _ok, auth=False, csrf=False)
        router.add("GET", "/api/logs/{source}/{kind}", _ok, auth=False, csrf=False)
        route, params = router.match("GET", "/")
        self.assertIsNotNone(route)
        self.assertEqual(params, {})
        _, params = router.match("GET", "/api/logs/file/error")
        self.assertEqual(params, {"source": "file", "kind": "error"})
        self.assertEqual(router.match("GET", "/api/logs/file"), (None, None))

    def test_auth_and_csrf_flags(self):
        router = Router()
        route = router.add("POST", "/api/x", _ok)
        self.assertTrue(route.auth)
        self.assertTrue(route.csrf)
        route2 = router.add("GET", "/api/y", _ok, auth=False, csrf=False)
        self.assertFalse(route2.auth)
        self.assertFalse(route2.csrf)
        self.assertEqual(route2.method, "GET")

    def test_invalid_pattern(self):
        router = Router()
        with self.assertRaises(ValueError):
            router.add("GET", "no-slash", _ok)
        with self.assertRaises(ValueError):
            router.add("GET", "/api/{", _ok)
        with self.assertRaises(ValueError):
            router.add("GET", "/api/x/*/y", _ok)


class ResponseUnitTests(unittest.TestCase):
    def test_classmethods(self):
        resp = Response.ok({"a": 1})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.content_type, "application/json; charset=utf-8")
        self.assertEqual(
            json.loads(resp.body.decode("utf-8")), {"ok": True, "data": {"a": 1}}
        )
        self.assertEqual(json.loads(Response.ok().body.decode("utf-8")), {"ok": True, "data": None})

        err = Response.error("err.not_found", 404, "gone")
        self.assertEqual(err.status, 404)
        self.assertEqual(
            json.loads(err.body.decode("utf-8")),
            {"ok": False, "code": "err.not_found", "message": "gone"},
        )
        err_data = Response.error("err.exists", 409, "dup", data={"path": "/a"})
        self.assertEqual(json.loads(err_data.body.decode("utf-8"))["data"], {"path": "/a"})

        raw = Response.json([1, 2, 3], status=201)
        self.assertEqual(raw.status, 201)
        self.assertEqual(json.loads(raw.body.decode("utf-8")), [1, 2, 3])

        red = Response.redirect("/login")
        self.assertEqual(red.status, 302)
        self.assertEqual(red.headers, {"Location": "/login"})
        self.assertIsNone(red.content_type)

        default = Response()
        self.assertEqual(default.status, 200)
        self.assertEqual(default.body, b"")
        self.assertEqual(default.headers, {})

    def test_request_json_and_headers(self):
        req = Request(
            "post",
            "/api/x",
            query={"a": "1"},
            headers={"Content-Type": "application/json", "X-CSRF-Token": "tok"},
            body=b'{"x": 1}',
            client_ip="1.2.3.4",
        )
        self.assertEqual(req.method, "POST")
        self.assertEqual(req.path, "/api/x")
        self.assertEqual(req.query, {"a": "1"})
        self.assertEqual(req.client_ip, "1.2.3.4")
        self.assertEqual(req.json(), {"x": 1})
        self.assertEqual(req.headers.get("content-type"), "application/json")
        self.assertEqual(req.headers.get("CONTENT-TYPE"), "application/json")
        self.assertEqual(req.headers.get("x-csrf-token"), "tok")
        self.assertIsNone(req.headers.get("missing"))
        self.assertIn("content-type", req.headers)
        self.assertEqual(req.json(), {"x": 1})

        for bad in (b"", b"   ", b"{", b"[1]", b'"x"', b"123", b"null", b"\xff", b"true"):
            req = Request("POST", "/", body=bad)
            with self.assertRaises(ApiError) as cm:
                req.json()
            self.assertEqual(cm.exception.code, "err.bad_request")
            self.assertEqual(cm.exception.status, 400)

    def test_ctx_fields(self):
        req = Request(
            "POST", "/api/x", query={"q": "1"}, body=b'{"a": 2}', client_ip="9.9.9.9"
        )
        ctx = Ctx(None, req, {"id": "5"})
        self.assertEqual(ctx.query, {"q": "1"})
        self.assertEqual(ctx.params, {"id": "5"})
        self.assertEqual(ctx.ip, "9.9.9.9")
        self.assertEqual(ctx.user, "")
        self.assertIsNone(ctx.csrf)
        self.assertIsNone(ctx.session)
        self.assertEqual(ctx.json, {"a": 2})
        self.assertIs(ctx.json, ctx.json)  # 解析结果缓存


class ErrorsUnitTests(unittest.TestCase):
    def test_status_mapping(self):
        # 完整错误码目录（Global Constraints）+ 受控补充（password_wrong / not_text）。
        expected = {
            "err.bad_request": 400,
            "err.unauthorized": 401,
            "err.forbidden": 403,
            "err.csrf": 403,
            "err.rate_limited": 429,
            "err.not_found": 404,
            "err.unsupported": 501,
            "err.needs_admin": 403,
            "err.invalid_arg": 400,
            "err.op_failed": 500,
            "err.offset_conflict": 409,
            "err.exists": 409,
            "err.not_dir": 400,
            "err.is_dir": 400,
            "err.permission_denied": 403,
            "err.login_failed": 401,
            "err.internal": 500,
            "err.password_wrong": 400,
            "err.not_text": 400,
        }
        for code, status in expected.items():
            self.assertEqual(STATUS_BY_CODE.get(code), status, code)
            self.assertEqual(status_for_code(code), status, code)
        # 目录之外的多余错误码不得存在
        self.assertEqual(set(STATUS_BY_CODE), set(expected))
        self.assertNotIn("err.ops", STATUS_BY_CODE)
        self.assertNotIn("err.too_large", STATUS_BY_CODE)
        # 未知错误码默认 400
        self.assertEqual(status_for_code("err.definitely_unknown"), 400)
        self.assertEqual(ApiError("err.unknown_thing").status, 400)
        self.assertEqual(ApiError("err.op_failed").status, 500)
        self.assertEqual(ApiError("err.not_dir").status, 400)
        self.assertEqual(ApiError("err.is_dir").status, 400)

    def test_api_error_defaults(self):
        err = ApiError("err.not_found")
        self.assertEqual(err.code, "err.not_found")
        self.assertEqual(err.status, 404)
        self.assertEqual(err.message, "")
        self.assertIsNone(err.data)
        self.assertEqual(ApiError("err.weird").status, 400)
        err2 = ApiError("err.custom", 418, "teapot", {"x": 1})
        self.assertEqual((err2.status, err2.message, err2.data), (418, "teapot", {"x": 1}))

    def test_platform_error_mapper(self):
        class InvalidArg(Exception):
            pass

        class NeedsAdmin(Exception):
            pass

        class Unsupported(Exception):
            pass

        class NotFound(Exception):
            pass

        class OpsError(Exception):
            pass

        class OffsetConflict(Exception):
            def __init__(self, msg, expected_offset=None):
                super().__init__(msg)
                self.expected_offset = expected_offset

        class Exists(Exception):
            pass

        cases = [
            (InvalidArg("bad"), "err.invalid_arg", 400),
            (NeedsAdmin("root"), "err.needs_admin", 403),
            (Unsupported("no"), "err.unsupported", 501),
            (NotFound("x"), "err.not_found", 404),
            (OpsError("oops"), "err.op_failed", 500),
            (Exists("dup"), "err.exists", 409),
            (PermissionError("denied"), "err.permission_denied", 403),
        ]
        for exc, code, status in cases:
            mapped = platform_error_mapper(exc)
            self.assertIsInstance(mapped, ApiError, repr(exc))
            self.assertEqual((mapped.code, mapped.status), (code, status), repr(exc))

        mapped = platform_error_mapper(OffsetConflict("stale", expected_offset=42))
        self.assertEqual(
            (mapped.code, mapped.status, mapped.data),
            ("err.offset_conflict", 409, {"offset": 42}),
        )

        # 窄子类沿 MRO 映射到基类错误码
        class CustomNeedsAdmin(NeedsAdmin):
            pass

        mapped = platform_error_mapper(CustomNeedsAdmin("elevate"))
        self.assertEqual((mapped.code, mapped.status), ("err.needs_admin", 403))

        class Coded(Exception):
            code = "err.not_text"
            status = 400

        mapped = platform_error_mapper(Coded("binary file"))
        self.assertEqual((mapped.code, mapped.status), ("err.not_text", 400))
        self.assertEqual(mapped.message, "binary file")

        self.assertIsNone(platform_error_mapper(ValueError("x")))
        err = ApiError("err.csrf", 403, "nope")
        self.assertIs(platform_error_mapper(err), err)


class MimeHelperTests(unittest.TestCase):
    def test_mime_type(self):
        self.assertEqual(mime_type("app.js"), "text/javascript")
        self.assertEqual(mime_type(Path("static/js/i18n.js")), "text/javascript")
        self.assertEqual(mime_type("x.mjs"), "text/javascript")
        self.assertEqual(mime_type("style.css"), "text/css")
        self.assertEqual(mime_type("index.html"), "text/html; charset=utf-8")
        self.assertEqual(mime_type("data.json"), "application/json; charset=utf-8")
        self.assertEqual(mime_type("a.PNG"), "image/png")
        self.assertEqual(mime_type("font.woff2"), "font/woff2")
        self.assertEqual(mime_type("icon.ico"), "image/x-icon")
        self.assertEqual(mime_type("blob.bin"), "application/octet-stream")
        self.assertEqual(mime_type("noext"), "application/octet-stream")

    def test_accepts_gzip_and_compressible(self):
        self.assertFalse(accepts_gzip(""))
        self.assertFalse(accepts_gzip(None))
        self.assertTrue(accepts_gzip("gzip"))
        self.assertTrue(accepts_gzip("GZIP"))
        self.assertTrue(accepts_gzip("deflate, gzip, br"))
        self.assertTrue(accepts_gzip("gzip;q=0.5"))
        self.assertFalse(accepts_gzip("gzip;q=0"))
        self.assertFalse(accepts_gzip("gzip; q=0.0"))
        self.assertFalse(accepts_gzip("deflate, br"))
        self.assertTrue(accepts_gzip("*"))
        self.assertFalse(accepts_gzip("gzip;q=0, *"))

        self.assertTrue(is_compressible("application/json; charset=utf-8"))
        self.assertTrue(is_compressible("text/javascript"))
        self.assertTrue(is_compressible("text/css"))
        self.assertTrue(is_compressible("image/svg+xml"))
        self.assertTrue(is_compressible("application/ld+json"))
        self.assertFalse(is_compressible("application/octet-stream"))
        self.assertFalse(is_compressible("image/png"))
        self.assertFalse(is_compressible("application/zip"))
        self.assertFalse(is_compressible(None))


class HostInfoTests(unittest.TestCase):
    def test_fallback_without_backend(self):
        info = host_info(types.SimpleNamespace(backend=None))
        self.assertEqual(set(info), {"is_admin", "hostname", "os"})
        self.assertIsInstance(info["is_admin"], bool)
        self.assertIsInstance(info["hostname"], str)
        self.assertTrue(info["hostname"])
        self.assertIsInstance(info["os"], str)
        if sys.platform.startswith("linux"):
            self.assertEqual(info["os"], "linux")
        if sys.platform.startswith("win"):
            self.assertEqual(info["os"], "windows")

    def test_routes_through_backend(self):
        class FakeBackend:
            os_name = "linux"

            def is_admin(self):
                return True

            def hostname(self):
                return "srv-01"

            def static_info(self):
                return {"hostname": "ignored", "os": "ignored"}

        info = host_info(types.SimpleNamespace(backend=FakeBackend()))
        self.assertEqual(
            info, {"is_admin": True, "hostname": "srv-01", "os": "linux"}
        )

    def test_backend_static_info_fallback(self):
        class FakeBackend:
            def is_admin(self):
                return False

            def static_info(self):
                return {"hostname": "from-static", "os": "windows"}

        info = host_info(types.SimpleNamespace(backend=FakeBackend()))
        self.assertEqual(
            info, {"is_admin": False, "hostname": "from-static", "os": "windows"}
        )

    def test_backend_failure_falls_back(self):
        class Broken:
            def is_admin(self):
                raise RuntimeError("boom")

            def static_info(self):
                raise RuntimeError("boom")

        info = host_info(types.SimpleNamespace(backend=Broken()))
        self.assertIsInstance(info["is_admin"], bool)
        self.assertTrue(info["hostname"])
        self.assertTrue(info["os"])


if __name__ == "__main__":
    unittest.main()
