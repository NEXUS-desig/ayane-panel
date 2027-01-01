"""Task 2 测试：HMAC 会话 Cookie、CSRF、Basic Auth、登录限速与密码校验。"""

import base64
import hashlib
import hmac
import json
import time
import unittest
from unittest import mock

from ayane_panel.auth import COOKIE_NAME, Auth
from ayane_panel.config import hash_password

USERNAME = "admin"
PASSWORD = "correct-horse-8"
SECRET = b"unit-test-secret-key-0123456789"
# 模块级只哈希一次，避免每个用例重复 ~200k 次 PBKDF2 迭代。
PASSWORD_HASH = hash_password(PASSWORD)


class FakeClock:
    """可注入 Auth 的确定性时钟。"""

    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def basic_header(user, password):
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def decode_cookie_payload(cookie):
    payload_b64 = cookie.split(".")[0]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    return json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))


def sign_payload(secret, raw_bytes):
    payload_b64 = base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("=")
    sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 12, now_fn=self.clock)

    def test_cookie_name_constant(self):
        self.assertEqual(COOKIE_NAME, "ayane_panel_session")

    def test_make_and_verify_session(self):
        sess = self.auth.make_session(USERNAME)
        self.assertEqual(set(sess), {"cookie", "csrf", "expires"})
        self.assertTrue(sess["csrf"])
        self.assertIsInstance(sess["csrf"], str)
        self.assertEqual(sess["expires"], self.clock.t + 12 * 3600)
        self.assertGreater(sess["expires"], self.clock.t)

        # Cookie 格式：base64url(json).hmac_sha256_hex
        self.assertEqual(sess["cookie"].count("."), 1)
        payload_b64, sig = sess["cookie"].split(".")
        self.assertNotIn("=", payload_b64)
        self.assertEqual(len(sig), 64)
        raw = decode_cookie_payload(sess["cookie"])
        self.assertEqual(set(raw), {"u", "exp", "csrf"})
        self.assertEqual(raw["u"], USERNAME)
        self.assertEqual(raw["csrf"], sess["csrf"])
        self.assertEqual(raw["exp"], sess["expires"])

        payload = self.auth.verify_cookie(sess["cookie"])
        self.assertIsNotNone(payload)
        self.assertEqual(payload["u"], USERNAME)
        self.assertEqual(payload["csrf"], sess["csrf"])
        self.assertGreater(payload["exp"], self.clock.t)

        # 每次签发的 CSRF token 都不同
        other = self.auth.make_session(USERNAME)
        self.assertNotEqual(other["csrf"], sess["csrf"])
        self.assertNotEqual(other["cookie"], sess["cookie"])

    def test_default_clock_is_time_time(self):
        auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 1)
        before = time.time()
        sess = auth.make_session(USERNAME)
        after = time.time()
        self.assertAlmostEqual(sess["expires"], before + 3600, delta=5)
        self.assertLessEqual(sess["expires"], after + 3600 + 5)
        self.assertIsNotNone(auth.verify_cookie(sess["cookie"]))

    def test_monkeypatch_time_time(self):
        auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 1)
        with mock.patch("time.time", return_value=1_000_000_000.0):
            sess = auth.make_session(USERNAME)
            self.assertEqual(sess["expires"], 1_000_003_600.0)
            self.assertIsNotNone(auth.verify_cookie(sess["cookie"]))
        # 取消 patch 后回到真实时间（2027 年），该会话已过期
        self.assertIsNone(auth.verify_cookie(sess["cookie"]))

    def test_now_fn_attribute_override(self):
        auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 1)
        t = [1_000_000_000.0]
        auth.now_fn = lambda: t[0]
        sess = auth.make_session(USERNAME)
        self.assertEqual(sess["expires"], 1_000_003_600.0)
        t[0] += 3600
        self.assertIsNone(auth.verify_cookie(sess["cookie"]))
        auth.record_failure("1.1.1.1")
        self.assertTrue(auth.check_rate("1.1.1.1"))

    def test_unicode_username_session(self):
        auth = Auth(SECRET, "管理员", PASSWORD_HASH, 12, now_fn=self.clock)
        sess = auth.make_session("管理员")
        payload = auth.verify_cookie(sess["cookie"])
        self.assertIsNotNone(payload)
        self.assertEqual(payload["u"], "管理员")
        self.assertEqual(payload["csrf"], sess["csrf"])

    def test_verify_cookie_rejects_tamper_and_expiry(self):
        sess = self.auth.make_session(USERNAME)
        payload_b64, sig = sess["cookie"].split(".")

        # 改签名中的一位
        i = 5
        flipped = "0" if sig[i] != "0" else "1"
        tampered_sig = sig[:i] + flipped + sig[i + 1 :]
        self.assertIsNone(self.auth.verify_cookie(f"{payload_b64}.{tampered_sig}"))

        # 改 payload 但保留旧签名
        raw = decode_cookie_payload(sess["cookie"])
        raw["u"] = "root"
        forged_b64 = base64.urlsafe_b64encode(
            json.dumps(raw, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        self.assertIsNone(self.auth.verify_cookie(f"{forged_b64}.{sig}"))

        # 换 secret 验签
        other = Auth(b"another-secret-value", USERNAME, PASSWORD_HASH, 12, now_fn=self.clock)
        self.assertIsNone(other.verify_cookie(sess["cookie"]))

        # 签名被截断 / 追加内容
        self.assertIsNone(self.auth.verify_cookie(f"{payload_b64}.{sig[:-1]}"))
        self.assertIsNone(self.auth.verify_cookie(f"{payload_b64}.{sig}extra"))

        # session_hours=-1 构造的会话立即过期
        expired_auth = Auth(SECRET, USERNAME, PASSWORD_HASH, -1, now_fn=self.clock)
        expired = expired_auth.make_session(USERNAME)
        self.assertLess(expired["expires"], self.clock.t)
        self.assertIsNone(expired_auth.verify_cookie(expired["cookie"]))

        # 到期边界：exp == now 时拒绝，提前 1 秒仍有效
        self.clock.advance(12 * 3600)
        self.assertIsNone(self.auth.verify_cookie(sess["cookie"]))
        self.clock.t -= 1
        self.assertIsNotNone(self.auth.verify_cookie(sess["cookie"]))

    def test_verify_cookie_rejects_other_username(self):
        # 同一 secret 签出但用户名与当前配置不符的会话应被拒绝
        sess = self.auth.make_session("intruder")
        self.assertIsNone(self.auth.verify_cookie(sess["cookie"]))

    def test_verify_cookie_rejects_malformed(self):
        for value in (None, "", ".", "abc", "a.b.c", "onlyonepart", "...", 123, b"x.y", []):
            self.assertIsNone(self.auth.verify_cookie(value))

        # 签名合法但 payload 不是 JSON / 不是对象 / 缺字段 / exp 类型错误
        for bad_raw in (
            b"not-json",
            b"[]",
            b'"string"',
            b'{"u":"admin"}',
            b'{"u":"admin","exp":"soon","csrf":"x"}',
            b'{"u":"admin","exp":true,"csrf":"x"}',
            b'{"u":"","exp":9999999999,"csrf":"x"}',
            b'{"u":"admin","exp":9999999999,"csrf":""}',
            b'{"u":"admin","exp":9999999999,"csrf":123}',
        ):
            cookie = sign_payload(SECRET, bad_raw)
            self.assertIsNone(self.auth.verify_cookie(cookie), bad_raw)

        # 非 ASCII 签名/载荷不得抛异常
        payload_b64, _ = self.auth.make_session(USERNAME)["cookie"].split(".")
        self.assertIsNone(self.auth.verify_cookie(f"{payload_b64}.é"))
        self.assertIsNone(self.auth.verify_cookie("é.abc"))

    def test_csrf_mismatch(self):
        sess = self.auth.make_session(USERNAME)
        verified = self.auth.verify_cookie(sess["cookie"])
        self.assertTrue(self.auth.verify_csrf(sess, sess["csrf"]))
        self.assertTrue(self.auth.verify_csrf(verified, sess["csrf"]))
        self.assertFalse(self.auth.verify_csrf(sess, "x"))
        self.assertFalse(self.auth.verify_csrf(sess, ""))
        self.assertFalse(self.auth.verify_csrf(sess, None))
        self.assertFalse(self.auth.verify_csrf(None, sess["csrf"]))
        self.assertFalse(self.auth.verify_csrf({}, sess["csrf"]))
        self.assertFalse(self.auth.verify_csrf({"csrf": ""}, ""))
        self.assertFalse(self.auth.verify_csrf({"csrf": ""}, "x"))
        self.assertFalse(self.auth.verify_csrf({"csrf": None}, "None"))
        self.assertFalse(self.auth.verify_csrf({"csrf": 123}, "123"))
        # 另一会话的 CSRF token 不匹配
        other = self.auth.make_session(USERNAME)
        self.assertFalse(self.auth.verify_csrf(sess, other["csrf"]))
        # 大小写/前后缀不同
        self.assertFalse(self.auth.verify_csrf(sess, sess["csrf"].upper()))
        self.assertFalse(self.auth.verify_csrf(sess, sess["csrf"] + " "))
        # 非字符串 header 不崩溃
        self.assertFalse(self.auth.verify_csrf(sess, 123))
        self.assertFalse(self.auth.verify_csrf(sess, ["x"]))


class BasicAuthTests(unittest.TestCase):
    def setUp(self):
        self.auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 12, allow_basic=True)

    def test_basic_auth(self):
        self.assertEqual(
            self.auth.verify_basic(basic_header(USERNAME, PASSWORD)), USERNAME
        )
        # 认证方案名大小写不敏感
        token = basic_header(USERNAME, PASSWORD).split(" ", 1)[1]
        self.assertEqual(self.auth.verify_basic(f"basic {token}"), USERNAME)
        self.assertEqual(self.auth.verify_basic(f"BASIC   {token}"), USERNAME)

        self.assertIsNone(self.auth.verify_basic(basic_header(USERNAME, "wrong-password")))
        self.assertIsNone(self.auth.verify_basic(basic_header("other", PASSWORD)))
        self.assertIsNone(self.auth.verify_basic(basic_header("", PASSWORD)))

    def test_basic_auth_malformed(self):
        no_colon = base64.b64encode(b"adminonly").decode("ascii")
        bad_utf8 = base64.b64encode(b"\xff\xfe:\xff").decode("ascii")
        for header in (
            None,
            "",
            "Basic",
            "Basic ",
            "Bearer abc",
            "Basic !!!not-base64!!!",
            f"Basic {no_colon}",
            f"Basic {bad_utf8}",
            123,
            b"Basic abc",
        ):
            self.assertIsNone(self.auth.verify_basic(header), repr(header))

    def test_basic_disabled_by_default(self):
        auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 12)
        self.assertIsNone(auth.verify_basic(basic_header(USERNAME, PASSWORD)))
        self.assertFalse(auth.allow_basic)

    def test_basic_uses_updated_password(self):
        auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 12, allow_basic=True)
        auth.set_password("new-password-99")
        self.assertEqual(
            auth.verify_basic(basic_header(USERNAME, "new-password-99")), USERNAME
        )
        self.assertIsNone(auth.verify_basic(basic_header(USERNAME, PASSWORD)))


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 12, now_fn=self.clock)

    def test_rate_limit(self):
        ip = "192.168.1.50"
        self.assertTrue(self.auth.check_rate(ip))
        for _ in range(9):
            self.auth.record_failure(ip)
        # 9 次失败仍允许尝试
        self.assertTrue(self.auth.check_rate(ip))
        self.auth.record_failure(ip)
        # 10 次失败 → 限速
        self.assertFalse(self.auth.check_rate(ip))

        # 不同 IP 不受影响
        self.assertTrue(self.auth.check_rate("10.0.0.9"))

        # 登录成功清零
        self.auth.record_success(ip)
        self.assertTrue(self.auth.check_rate(ip))
        self.auth.record_failure(ip)
        self.assertTrue(self.auth.check_rate(ip))

    def test_rate_limit_window_expires(self):
        ip = "172.16.0.8"
        for _ in range(10):
            self.auth.record_failure(ip)
        self.assertFalse(self.auth.check_rate(ip))
        self.clock.advance(299)
        self.assertFalse(self.auth.check_rate(ip))
        self.clock.advance(2)  # 距首次失败 301 秒 > 300 秒窗口
        self.assertTrue(self.auth.check_rate(ip))
        # 窗口过期后重新计数
        self.auth.record_failure(ip)
        self.assertTrue(self.auth.check_rate(ip))

    def test_partial_window_slides(self):
        # 10 次失败跨窗口滑动：最早的过期后应恢复放行
        for _ in range(5):
            self.auth.record_failure("only-here")  # 无关 IP
            self.auth.record_failure("1.2.3.4")
        self.clock.advance(200)
        for _ in range(5):
            self.auth.record_failure("1.2.3.4")
        self.assertFalse(self.auth.check_rate("1.2.3.4"))
        self.clock.advance(100)  # 前 5 次恰好满 300 秒过期，后 5 次仍在窗口内
        self.assertTrue(self.auth.check_rate("1.2.3.4"))

    def test_record_success_unknown_ip(self):
        self.auth.record_success("never-seen-ip")
        self.assertTrue(self.auth.check_rate("never-seen-ip"))


class AuthenticateTests(unittest.TestCase):
    def setUp(self):
        self.auth = Auth(SECRET, USERNAME, PASSWORD_HASH, 12)

    def test_authenticate(self):
        self.assertTrue(self.auth.authenticate(USERNAME, PASSWORD))
        self.assertFalse(self.auth.authenticate(USERNAME, "wrong"))
        self.assertFalse(self.auth.authenticate(USERNAME, PASSWORD + " "))
        self.assertFalse(self.auth.authenticate(USERNAME, PASSWORD.upper()))
        self.assertFalse(self.auth.authenticate("root", PASSWORD))
        self.assertFalse(self.auth.authenticate("", PASSWORD))
        self.assertFalse(self.auth.authenticate(None, PASSWORD))
        self.assertFalse(self.auth.authenticate(USERNAME, None))
        self.assertFalse(self.auth.authenticate(USERNAME, 123))

    def test_authenticate_unicode(self):
        auth = Auth(SECRET, "管理员", hash_password("密码Abc123!"), 12)
        self.assertTrue(auth.authenticate("管理员", "密码Abc123!"))
        self.assertFalse(auth.authenticate("管理员", "密码Abc123"))
        self.assertFalse(auth.authenticate("admin", "密码Abc123!"))

    def test_set_password(self):
        old_hash = self.auth.password_hash
        self.auth.set_password("new-password-99")
        self.assertNotEqual(self.auth.password_hash, old_hash)
        self.assertNotIn("new-password-99", self.auth.password_hash)
        self.assertTrue(self.auth.password_hash.startswith("pbkdf2_sha256$"))
        self.assertFalse(self.auth.authenticate(USERNAME, PASSWORD))
        self.assertTrue(self.auth.authenticate(USERNAME, "new-password-99"))
        # 会话签名独立于密码哈希：改密后旧会话仍可通过验签
        sess = self.auth.make_session(USERNAME)
        self.assertIsNotNone(self.auth.verify_cookie(sess["cookie"]))


if __name__ == "__main__":
    unittest.main()
