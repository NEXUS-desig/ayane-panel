"""Ayane Panel 认证：HMAC 会话 Cookie、CSRF、Basic Auth、登录限速与密码校验。

仅使用标准库；密码哈希与校验复用 ``ayane_panel.config`` 的 PBKDF2 实现。

会话 Cookie 格式：``base64url(json_payload).hmac_sha256_hex``，
payload 为 ``{"u": 用户名, "exp": 过期 epoch 秒, "csrf": CSRF token}``；
签名使用构造时传入的 ``app_secret``，校验时使用 ``hmac.compare_digest``。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import secrets
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional

from .config import hash_password, verify_password

COOKIE_NAME = "ayane_panel_session"

# 登录失败限速：同一 IP 在 300 秒窗口内最多 10 次失败。
RATE_WINDOW_SECONDS = 300
RATE_MAX_FAILURES = 10

CSRF_TOKEN_BYTES = 24


def _safe_compare(a: str, b: str) -> bool:
    """常量时间比较两个字符串；无法编码为 UTF-8 时视为不等。"""
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except (UnicodeEncodeError, TypeError):
        return False


class Auth:
    """会话签发/校验、CSRF 校验、Basic Auth 与登录失败限速。

    ``now_fn`` 可注入（默认 ``time.time``），便于测试确定性控制时间。
    """

    def __init__(
        self,
        secret: bytes,
        username: str,
        password_hash: str,
        session_hours: int,
        allow_basic: bool = False,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if not isinstance(secret, (bytes, bytearray)):
            raise TypeError("secret must be bytes")
        if not secret:
            raise ValueError("secret must not be empty")
        self.secret = bytes(secret)
        self.username = username
        self.password_hash = password_hash
        self.session_hours = session_hours
        self.allow_basic = bool(allow_basic)
        # 默认动态读取 time.time()，便于测试 monkeypatch time.time 或替换 now_fn。
        self.now_fn: Callable[[], float] = (
            now_fn if now_fn is not None else (lambda: time.time())
        )
        self._lock = threading.Lock()
        self._failures: Dict[str, Deque[float]] = {}

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------

    def _sign(self, payload_b64: str) -> str:
        return hmac.new(
            self.secret, payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()

    def make_session(self, username: str) -> Dict[str, Any]:
        """签发会话，返回 ``{"cookie", "csrf", "expires"}``（expires 为 epoch 秒）。"""
        now = self.now_fn()
        expires = now + self.session_hours * 3600
        csrf = secrets.token_urlsafe(CSRF_TOKEN_BYTES)
        payload = {"u": username, "exp": expires, "csrf": csrf}
        raw = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        cookie = f"{payload_b64}.{self._sign(payload_b64)}"
        return {"cookie": cookie, "csrf": csrf, "expires": expires}

    def verify_cookie(self, value: Any) -> Optional[Dict[str, Any]]:
        """校验会话 Cookie；通过返回 payload dict，否则 None（不抛异常）。"""
        if not isinstance(value, str) or not value:
            return None
        parts = value.split(".")
        if len(parts) != 2:
            return None
        payload_b64, signature = parts
        if not payload_b64 or not signature:
            return None

        try:
            expected = self._sign(payload_b64)
        except UnicodeEncodeError:
            return None
        if not hmac.compare_digest(
            expected.encode("ascii"), signature.encode("utf-8", "surrogatepass")
        ):
            return None

        try:
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            raw = base64.b64decode(padded, altchars=b"-_", validate=True)
            payload = json.loads(raw.decode("utf-8"))
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict):
            return None

        username = payload.get("u")
        expires = payload.get("exp")
        csrf = payload.get("csrf")
        if not isinstance(username, str) or not username or username != self.username:
            return None
        if not isinstance(csrf, str) or not csrf:
            return None
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            return None
        if isinstance(expires, float) and not math.isfinite(expires):
            return None
        if expires <= self.now_fn():
            return None
        return payload

    def verify_csrf(self, session: Any, header: Any) -> bool:
        """校验请求头中的 ``X-CSRF-Token`` 是否与会话中的 token 一致。"""
        if not isinstance(session, dict) or not isinstance(header, str) or not header:
            return False
        token = session.get("csrf")
        if not isinstance(token, str) or not token:
            return False
        return _safe_compare(token, header)

    # ------------------------------------------------------------------
    # 密码 / Basic Auth
    # ------------------------------------------------------------------

    def authenticate(self, username: Any, password: Any) -> bool:
        """校验用户名与明文密码。"""
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        user_ok = _safe_compare(username, self.username)
        pass_ok = verify_password(password, self.password_hash)
        return bool(user_ok and pass_ok)

    def verify_basic(self, header: Any) -> Optional[str]:
        """解析 ``Authorization: Basic base64(user:pass)``。

        仅当 ``allow_basic`` 为 True、用户名匹配且密码校验通过时返回用户名，
        否则返回 None。
        """
        if not self.allow_basic or not isinstance(header, str):
            return None
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            return None
        token = parts[1].strip()
        if not token:
            return None
        try:
            raw = base64.b64decode(token, validate=True)
            decoded = raw.decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return None
        if ":" not in decoded:
            return None
        username, password = decoded.split(":", 1)
        if not self.authenticate(username, password):
            return None
        return username

    def set_password(self, new_password: str) -> None:
        """更新内存中的密码哈希；调用方负责把新哈希持久化到配置。"""
        new_hash = hash_password(new_password)
        with self._lock:
            self.password_hash = new_hash

    # ------------------------------------------------------------------
    # 登录失败限速
    # ------------------------------------------------------------------

    def _prune(self, ip: str, now: float) -> Optional[Deque[float]]:
        """移除该 IP 超出 300 秒窗口的失败记录；调用方需持有 ``_lock``。"""
        dq = self._failures.get(ip)
        if dq is None:
            return None
        cutoff = now - RATE_WINDOW_SECONDS
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._failures.pop(ip, None)
            return None
        return dq

    def check_rate(self, ip: str) -> bool:
        """返回 True 表示允许尝试；False 表示已被限速（HTTP 429）。"""
        now = self.now_fn()
        with self._lock:
            dq = self._prune(ip, now)
            if dq is None:
                return True
            return len(dq) < RATE_MAX_FAILURES

    def record_failure(self, ip: str) -> None:
        now = self.now_fn()
        with self._lock:
            dq = self._prune(ip, now)
            if dq is None:
                dq = deque()
                self._failures[ip] = dq
            dq.append(now)

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
