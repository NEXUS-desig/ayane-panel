"""Task 7 测试：WebSocket 帧、一次性令牌、终端会话与端到端 API。

- 纯单元测试：RFC6455 accept key / 握手头、WSConn 编解码（掩码、分片、ping→pong、
  关闭、超时续传、长度编码）、TokenStore 一次性与过期/绑定；
- 会话桥接：``run_terminal_loop`` 用假会话（队列）在双平台上做确定性测试
  （输入、输出、resize 夹取、ping/pong、退出消息、空闲超时、客户端关闭）；
- 实机测试：Windows ConPTY / 管道回退与 Linux PTY 的真实 shell 输出；
- 端到端：真实 HTTP 服务 → 登录 → token → 原始 socket WebSocket 握手 →
  ready/输入/输出/resize/ping → 关闭；缺失/伪造/重复/无 Cookie token 均 401。
"""

from __future__ import annotations

import base64
import codecs
import http.client
import io
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from ayane_panel.auth import COOKIE_NAME
from ayane_panel.config import DEFAULTS, hash_password, save_config
from ayane_panel.httpd import PanelHTTPServer, build_app
from ayane_panel.terminal import (
    TokenStore,
    WSConn,
    WSProtocolError,
    clamp_size,
    encode_frame,
    run_terminal_loop,
    ws_accept_key,
    ws_handshake,
)

USERNAME = "admin"
PASSWORD = "correct-horse-8"
# 模块级只哈希一次，避免每个用例重复 PBKDF2。
PASSWORD_HASH = hash_password(PASSWORD)

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

TERMINAL_THREAD_NAMES = (
    "ayane-conpty-reader",
    "ayane-pipe-reader",
    "ayane-term-writer",
    "ayane-term-resize",
    "ayane-term-sender",
)


# ---------------------------------------------------------------------------
# 通用测试辅助
# ---------------------------------------------------------------------------


def recv_exact(sock, count, timeout=5.0):
    """从原始 socket 精确读取 ``count`` 字节。"""
    sock.settimeout(timeout)
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError(f"socket closed after {len(buf)}/{count} bytes")
        buf.extend(chunk)
    return bytes(buf)


def wait_until(predicate, timeout=3.0, interval=0.01):
    """轮询直到 ``predicate()`` 为真；超时返回 False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def wait_no_terminal_threads(timeout=5.0):
    """等待终端读取线程（ConPTY/管道）全部退出。"""
    return wait_until(
        lambda: not any(
            t.name in TERMINAL_THREAD_NAMES and t.is_alive()
            for t in threading.enumerate()
        ),
        timeout=timeout,
        interval=0.02,
    )


# ---------------------------------------------------------------------------
# WebSocket：accept key / 握手
# ---------------------------------------------------------------------------


class WsAcceptTests(unittest.TestCase):
    def test_ws_accept_header(self):
        # RFC6455 §1.3 样例
        self.assertEqual(
            ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )
        # 前后空白被忽略
        self.assertEqual(
            ws_accept_key("  dGhlIHNhbXBsZSBub25jZQ== "),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_ws_handshake_success(self):
        headers = {
            "Upgrade": "websocket",
            "Connection": "keep-alive, Upgrade",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            "Sec-WebSocket-Version": "13",
        }
        wfile = io.BytesIO()
        self.assertTrue(ws_handshake(io.BytesIO(), wfile, headers))
        raw = wfile.getvalue()
        self.assertTrue(raw.startswith(b"HTTP/1.1 101 "), raw[:80])
        self.assertIn(b"Upgrade: websocket\r\n", raw)
        self.assertIn(b"Connection: Upgrade\r\n", raw)
        self.assertIn(
            b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n", raw
        )
        self.assertTrue(raw.endswith(b"\r\n\r\n"))

    def test_ws_handshake_rejects_bad_headers(self):
        good = {
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        }
        cases = [
            {k: v for k, v in good.items() if k != "Sec-WebSocket-Key"},
            {k: v for k, v in good.items() if k != "Upgrade"},
            {**good, "Upgrade": "h2c"},
            {"Upgrade": "websocket", "Sec-WebSocket-Key": "x"},  # 缺 Connection
            {"Upgrade": "websocket", "Connection": "keep-alive", "Sec-WebSocket-Key": "x"},
            {**good, "Sec-WebSocket-Version": "8"},
        ]
        for headers in cases:
            wfile = io.BytesIO()
            self.assertFalse(ws_handshake(io.BytesIO(), wfile, headers), headers)
            raw = wfile.getvalue()
            self.assertTrue(raw.startswith(b"HTTP/1.1 400 "), raw[:80])
            self.assertTrue(raw.endswith(b"\r\n\r\nbad request"))


# ---------------------------------------------------------------------------
# WebSocket：WSConn 帧编解码
# ---------------------------------------------------------------------------


class WsFrameTests(unittest.TestCase):
    def _pair(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def test_ws_frame_roundtrip(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)
        client = WSConn(b, is_server=False)

        # 客户端 → 服务端：掩码文本（中文）、二进制
        client.send_text("你好")
        self.assertEqual(server.recv(), (1, "你好".encode("utf-8")))
        client.send_binary(b"\x00\x01\xff")
        self.assertEqual(server.recv(), (2, b"\x00\x01\xff"))

        # 16 位 / 64 位长度（客户端发送时自动掩码）
        client.send_text("x" * 300)
        self.assertEqual(server.recv(), (1, b"x" * 300))
        sender = threading.Thread(target=client.send_binary, args=(b"y" * 70000,))
        sender.start()
        try:
            self.assertEqual(server.recv(timeout=5.0), (2, b"y" * 70000))
        finally:
            sender.join(5.0)
        self.assertFalse(sender.is_alive())

        # 分片消息：手工发送两个掩码帧（opcode 1 + 续帧 opcode 0）
        b.sendall(encode_frame(1, "你".encode("utf-8"), fin=False, mask=True))
        b.sendall(encode_frame(0, "好".encode("utf-8"), fin=True, mask=True))
        self.assertEqual(server.recv(), (1, "你好".encode("utf-8")))

        # 分片中间可穿插控制帧（ping）：自动回 pong，最终合并文本
        b.sendall(encode_frame(1, b"he", fin=False, mask=True))
        b.sendall(encode_frame(9, b"pi", mask=True))
        b.sendall(encode_frame(0, b"llo", fin=True, mask=True))
        self.assertEqual(server.recv(), (1, b"hello"))
        pong = recv_exact(b, 4)
        self.assertEqual(pong, bytes([0x8A, 0x02]) + b"pi")

        # 对端 PONG 被静默跳过
        b.sendall(encode_frame(10, b"pong", mask=True))
        b.sendall(encode_frame(2, b"after", mask=True))
        self.assertEqual(server.recv(), (2, b"after"))

        # 服务端要求客户端帧带掩码：未掩码 → 协议错误（并回 close 1002）
        b.sendall(encode_frame(1, b"unmasked", mask=False))
        with self.assertRaises(WSProtocolError):
            server.recv()
        close_frame = recv_exact(b, 4)
        self.assertEqual(close_frame[:2], bytes([0x88, 0x02]))
        self.assertEqual(int.from_bytes(close_frame[2:4], "big"), 1002)

    def test_ws_server_frames_and_close(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)
        client = WSConn(b, is_server=False)

        server.send_text("hi")
        self.assertEqual(client.recv(), (1, b"hi"))
        server.send_binary(b"\x01\x02")
        self.assertEqual(client.recv(), (2, b"\x01\x02"))

        # 服务端 close → 客户端 recv 返回 None，并自动回 close
        server.close(1000)
        self.assertIsNone(client.recv())
        # 客户端帧带掩码：0x88 0x82 + 4 字节 mask + 2 字节掩码后的状态码
        close_reply = recv_exact(a, 2 + 4 + 2)
        self.assertEqual(close_reply[:2], bytes([0x88, 0x82]))
        mask = close_reply[2:6]
        code_hi = close_reply[6] ^ mask[0]
        code_lo = close_reply[7] ^ mask[1]
        self.assertEqual((code_hi << 8) | code_lo, 1000)

        # 再次 close 幂等，不重复发送
        server.close(1000)
        with self.assertRaises((socket.timeout, TimeoutError, OSError)):
            recv_exact(a, 1, timeout=0.1)

    def test_ws_send_length_encoding(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)

        # ≤125：单字节长度；服务端帧不带掩码
        server.send_text("a" * 125)
        head = recv_exact(b, 2)
        self.assertEqual(head, bytes([0x81, 125]))
        self.assertEqual(recv_exact(b, 125), b"a" * 125)

        # 126..65535：16 位扩展长度
        server.send_text("b" * 126)
        head = recv_exact(b, 4)
        self.assertEqual(head, bytes([0x81, 126, 0, 126]))
        self.assertEqual(recv_exact(b, 126), b"b" * 126)

        # >65535：64 位扩展长度（65536 恰好越过 16 位边界）
        payload = b"c" * 65536
        sender = threading.Thread(target=server.send_binary, args=(payload,))
        sender.start()
        try:
            head = recv_exact(b, 10)
            self.assertEqual(head[0], 0x82)  # FIN + binary
            self.assertEqual(head[1], 127)  # 无掩码位 + 64 位长度
            self.assertEqual(int.from_bytes(head[2:10], "big"), 65536)
            self.assertEqual(recv_exact(b, 65536), payload)
        finally:
            sender.join(10.0)
        self.assertFalse(sender.is_alive())

    def test_ws_close_frame_encoding(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)
        server.close(1001)
        raw = recv_exact(b, 4)
        # FIN + close opcode 0x88；掩码位 0；长度 2；状态码 1001 大端
        self.assertEqual(raw, bytes([0x88, 0x02, 0x03, 0xE9]))

    def test_ws_timeout_returns_none_and_partial_frame_resumes(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)

        # 无数据 → 超时抛 TimeoutError（调用方据此继续泵输出）
        with self.assertRaises(TimeoutError):
            server.recv(timeout=0.05)

        # 帧只到达一部分 → 超时；剩余字节到达后从缓冲区续传，不丢数据
        frame = encode_frame(1, "你好".encode("utf-8"), mask=True)
        b.sendall(frame[:3])
        with self.assertRaises(TimeoutError):
            server.recv(timeout=0.05)
        b.sendall(frame[3:])
        self.assertEqual(server.recv(timeout=2.0), (1, "你好".encode("utf-8")))

        # 帧之间超时也不破坏后续帧
        frame2 = encode_frame(2, b"abc", mask=True)
        b.sendall(frame2[:2])
        with self.assertRaises(TimeoutError):
            server.recv(timeout=0.05)
        b.sendall(frame2[2:])
        self.assertEqual(server.recv(timeout=2.0), (2, b"abc"))

    def test_ws_send_timeout_bounds_blocking_send(self):
        """send_timeout 给阻塞 sendall 设上限：对端不读时不会无限阻塞。"""
        a, b = self._pair()
        ws = WSConn(a, is_server=True, send_timeout=0.3)
        chunk = b"x" * (256 * 1024)
        started = time.monotonic()
        with self.assertRaises(OSError):
            # 循环发送直到写缓冲填满（单帧 4MB 在 Windows 回环上可能被整体缓冲）
            for _ in range(64):
                ws.send_binary(chunk)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.0, f"send_binary blocked {elapsed:.2f}s without bound")

    def test_ws_peer_eof_returns_none(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)
        b.sendall(encode_frame(1, b"last", mask=True))
        b.close()
        self.assertEqual(server.recv(), (1, b"last"))
        self.assertIsNone(server.recv())
        self.assertIsNone(server.recv())  # 关闭后幂等

    def test_ws_protocol_errors(self):
        a, b = self._pair()
        server = WSConn(a, is_server=True)
        # 保留位非 0
        b.sendall(bytes([0xC1, 0x80]) + os.urandom(4))
        with self.assertRaises(WSProtocolError):
            server.recv()

        a2, b2 = self._pair()
        server2 = WSConn(a2, is_server=True)
        # 未知 opcode 3
        b2.sendall(encode_frame(3, b"", mask=True))
        with self.assertRaises(WSProtocolError):
            server2.recv()

        a3, b3 = self._pair()
        server3 = WSConn(a3, is_server=True)
        # 空分片续帧（无起始数据帧）
        b3.sendall(encode_frame(0, b"x", fin=True, mask=True))
        with self.assertRaises(WSProtocolError):
            server3.recv()

        a4, b4 = self._pair()
        server4 = WSConn(a4, is_server=True)
        # 控制帧分片（FIN=0）非法
        b4.sendall(encode_frame(9, b"x", fin=False, mask=True))
        with self.assertRaises(WSProtocolError):
            server4.recv()


# ---------------------------------------------------------------------------
# TokenStore
# ---------------------------------------------------------------------------


class TokenStoreTests(unittest.TestCase):
    def test_token_store_one_time_and_expiry(self):
        clock = {"now": 1000.0}
        store = TokenStore(ttl=60.0, now_fn=lambda: clock["now"])

        # 一次性：首次成功，第二次失败
        token = store.issue("admin")
        self.assertIsInstance(token, str)
        self.assertGreaterEqual(len(token), 24)
        self.assertTrue(store.consume(token, "admin"))
        self.assertFalse(store.consume(token, "admin"))
        # 未知 / 空 / 非字符串
        self.assertFalse(store.consume("not-a-token", "admin"))
        self.assertFalse(store.consume("", "admin"))
        self.assertFalse(store.consume(None, "admin"))  # type: ignore[arg-type]

        # 绑定：不匹配不消耗（合法用户仍可使用）；未提供绑定也不算匹配
        bound = store.issue("admin")
        self.assertFalse(store.consume(bound, "other"))
        self.assertFalse(store.consume(bound, None))
        self.assertTrue(store.consume(bound, "admin"))
        self.assertFalse(store.consume(bound, "admin"))

        # 过期：注入时钟；边界 now >= expires 视为过期
        t3 = store.issue("admin")
        clock["now"] = 1000.0 + 59.9
        self.assertTrue(store.consume(t3, "admin"))

        t4 = store.issue("admin")
        clock["now"] = 1000.0 + 59.9 + 60.0
        self.assertFalse(store.consume(t4, "admin"))
        self.assertEqual(len(store), 0)  # 过期条目被清理

        # 无绑定令牌：任意绑定均可消费一次
        free = store.issue()
        self.assertTrue(store.consume(free, "anyone"))
        self.assertFalse(store.consume(free, "anyone"))

    def test_token_store_issue_prunes_expired(self):
        clock = {"now": 50.0}
        store = TokenStore(ttl=10.0, now_fn=lambda: clock["now"])
        for _ in range(5):
            store.issue("admin")
        self.assertEqual(len(store), 5)
        clock["now"] = 70.0
        fresh = store.issue("admin")
        self.assertEqual(len(store), 1)
        self.assertTrue(store.consume(fresh, "admin"))

    def test_token_store_bounded(self):
        clock = {"now": 0.0}
        store = TokenStore(ttl=600.0, now_fn=lambda: clock["now"], max_tokens=4)
        tokens = []
        for i in range(10):
            clock["now"] = float(i)
            tokens.append(store.issue("admin"))
        self.assertLessEqual(len(store), 4)
        # 最早的令牌被淘汰，最新的仍可用
        self.assertFalse(store.consume(tokens[0], "admin"))
        self.assertTrue(store.consume(tokens[-1], "admin"))


# ---------------------------------------------------------------------------
# 尺寸夹取
# ---------------------------------------------------------------------------


class ClampTests(unittest.TestCase):
    def test_clamp_size(self):
        self.assertEqual(clamp_size(80, 24), (80, 24))
        self.assertEqual(clamp_size(0, -5), (2, 2))
        self.assertEqual(clamp_size(1, 9999), (2, 500))
        self.assertEqual(clamp_size(1000, 1000), (500, 500))
        self.assertEqual(clamp_size(None, None), (80, 24))
        self.assertEqual(clamp_size("100", "40"), (100, 40))
        self.assertEqual(clamp_size("abc", "abc"), (80, 24))
        self.assertEqual(clamp_size(True, False), (80, 24))
        self.assertEqual(clamp_size(12.5, 24.0), (80, 24))
        self.assertEqual(clamp_size(80, 24, default_cols=100, default_rows=30), (80, 24))


# ---------------------------------------------------------------------------
# 会话桥接循环（假会话，双平台确定性测试）
# ---------------------------------------------------------------------------


class FakeSession:
    """队列驱动的假终端会话：行为与真实 session 接口一致。"""

    mode = "pipe"

    def __init__(self):
        self.out = queue.Queue()
        self.written = bytearray()
        self.resizes = []
        self.closed = False
        self.exit_code = None
        self.close_calls = 0

    def read(self, timeout=0.1):
        if self.closed and self.out.empty():
            return b""
        try:
            if timeout is None or timeout <= 0:
                item = self.out.get_nowait()
            else:
                item = self.out.get(timeout=timeout)
        except queue.Empty:
            return None
        return item

    def write(self, data):
        if self.closed:
            raise OSError("closed")
        self.written.extend(data)

    def resize(self, cols, rows):
        if self.closed:
            raise OSError("closed")
        self.resizes.append((cols, rows))

    def close(self):
        self.closed = True
        self.close_calls += 1


class BlockingWriteSession(FakeSession):
    """``write`` 阻塞在 Event 上（模拟被前台程序卡住的 WriteFile/管道写）。"""

    def __init__(self):
        super().__init__()
        self.write_started = threading.Event()
        self.release_write = threading.Event()
        self.write_calls = 0

    def write(self, data):
        self.write_calls += 1
        self.write_started.set()
        self.release_write.wait(10.0)
        if not self.closed:
            self.written.extend(data)

    def close(self):
        super().close()
        # 真实会话关闭（终止子进程/关闭伪控制台）会让阻塞中的写失败返回
        self.release_write.set()


class TerminalBridgeTests(unittest.TestCase):
    def _start(self, session, **kwargs):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        # 与 serve_terminal 一致：读循环不直接发送（auto_control=False），
        # 出站走有界队列 + 发送线程，并设发送超时兜底。
        server_ws = WSConn(
            a, is_server=True, auto_control=False, send_timeout=5.0
        )
        client_ws = WSConn(b, is_server=False)
        kwargs.setdefault("idle_timeout", 30.0)
        kwargs.setdefault("poll_interval", 0.02)
        thread = threading.Thread(
            target=run_terminal_loop,
            args=(server_ws, session),
            kwargs=kwargs,
            daemon=True,
        )
        thread.start()
        self.addCleanup(lambda: thread.join(5.0))
        return client_ws, thread

    def _recv_text(self, ws, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("timed out waiting for text frame")
            try:
                msg = ws.recv(timeout=remaining)
            except TimeoutError:
                continue
            if msg is None:
                raise AssertionError("connection closed while waiting for text")
            opcode, payload = msg
            if opcode == 1:
                return json.loads(payload.decode("utf-8"))

    def test_bridge_input_output_resize_ping_and_exit(self):
        session = FakeSession()
        client, thread = self._start(session)

        # 输入
        client.send_text(json.dumps({"type": "in", "data": "echo hi\r"}))
        self.assertTrue(wait_until(lambda: bytes(session.written) == b"echo hi\r"))
        self.assertTrue(thread.is_alive())

        # 输出（二进制帧）
        session.out.put(b"first-output")
        self.assertEqual(client.recv(timeout=2.0), (2, b"first-output"))

        # resize：夹取到 2..500
        client.send_text(json.dumps({"type": "resize", "cols": 1, "rows": 9999}))
        self.assertTrue(wait_until(lambda: session.resizes == [(2, 500)]))
        client.send_text(json.dumps({"type": "resize", "cols": 120, "rows": 40}))
        self.assertTrue(wait_until(lambda: session.resizes[-1] == (120, 40)))
        # 非法 resize 被忽略（不改变既有记录）
        client.send_text(json.dumps({"type": "resize", "cols": "abc", "rows": 40}))
        client.send_text(json.dumps({"type": "resize", "cols": True, "rows": 40}))
        client.send_text(json.dumps({"type": "resize", "cols": 80}))

        # 应用层 ping → pong；畸形 JSON / 非对象 / 未知类型 / 二进制输入都不致命
        client.send_text("not json")
        client.send_text(json.dumps([1, 2, 3]))
        client.send_text(json.dumps({"type": "unknown", "x": 1}))
        client.send_binary(b"\x00\x01")
        client.send_text(json.dumps({"type": "ping"}))
        self.assertEqual(self._recv_text(client), {"type": "pong"})
        self.assertEqual(session.resizes, [(2, 500), (120, 40)])

        # 会话结束（EOF）→ exit 消息（带退出码）→ close 帧 → 会话被关闭
        session.exit_code = 7
        session.out.put(b"bye")
        session.out.put(b"")
        self.assertEqual(client.recv(timeout=2.0), (2, b"bye"))
        self.assertEqual(self._recv_text(client), {"type": "exit", "code": 7})
        self.assertIsNone(client.recv(timeout=2.0))
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(session.closed)

    def test_bridge_normalizes_chunked_output(self):
        # 大输出分多次 read(0) 读取，逐块以二进制帧发出（顺序完整）
        session = FakeSession()
        chunks = [b"a" * 100, b"b" * 50, b"c" * 10]
        for chunk in chunks:
            session.out.put(chunk)
        client, thread = self._start(session)
        got = bytearray()
        deadline = time.monotonic() + 3.0
        while len(got) < sum(len(c) for c in chunks) and time.monotonic() < deadline:
            try:
                msg = client.recv(timeout=0.5)
            except TimeoutError:
                continue
            self.assertIsNotNone(msg)
            self.assertEqual(msg[0], 2)
            got.extend(msg[1])
        self.assertEqual(bytes(got), b"".join(chunks))
        client.close(1000)
        thread.join(3.0)
        self.assertTrue(session.closed)

    def test_bridge_idle_timeout(self):
        session = FakeSession()
        session.exit_code = 0
        client, thread = self._start(session, idle_timeout=0.15, poll_interval=0.02)
        msg = self._recv_text(client, timeout=3.0)
        self.assertEqual(msg, {"type": "exit", "code": 0, "reason": "idle"})
        self.assertIsNone(client.recv(timeout=2.0))
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(session.closed)

    def test_bridge_client_close_ends_session(self):
        session = FakeSession()
        client, thread = self._start(session, idle_timeout=30.0)
        client.close(1000)
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(session.closed)
        self.assertEqual(session.close_calls, 1)

    def test_bridge_blocked_write_does_not_block_resize_ping_or_close(self):
        """回归：session.write 阻塞（前台程序不读输入）不得钉死桥接循环。"""
        session = BlockingWriteSession()
        self.addCleanup(session.release_write.set)
        client, thread = self._start(session)

        # 输入触发写线程阻塞
        client.send_text(json.dumps({"type": "in", "data": "x" * 4096}))
        self.assertTrue(
            session.write_started.wait(2.0), "writer thread never started write"
        )
        self.assertTrue(thread.is_alive())

        # 写被阻塞期间：resize 仍由独立线程立即应用
        client.send_text(json.dumps({"type": "resize", "cols": 111, "rows": 33}))
        self.assertTrue(
            wait_until(lambda: session.resizes == [(111, 33)], timeout=2.0),
            "resize blocked behind a blocked session.write",
        )

        # 输出仍能泵出；应用层 ping 仍能及时 pong（循环未被阻塞）
        session.out.put(b"pump-during-block")
        self.assertEqual(client.recv(timeout=2.0), (2, b"pump-during-block"))
        client.send_text(json.dumps({"type": "ping"}))
        self.assertEqual(self._recv_text(client), {"type": "pong"})

        # 写仍处于阻塞（模拟前景程序未读输入）：追加输入只入队，不阻塞循环
        client.send_text(json.dumps({"type": "in", "data": "\x03"}))
        self.assertEqual(session.write_calls, 1)

        # 客户端关闭：循环立即收尾；session.close() 解除阻塞写，线程全部退出
        started = time.monotonic()
        client.close(1000)
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive(), "bridge loop pinned by blocked session.write")
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertTrue(session.closed)
        self.assertTrue(
            wait_no_terminal_threads(3.0), "bridge threads leaked after blocked write"
        )
        self.assertEqual(bytes(session.written), b"")

    def test_bridge_idle_timeout_while_write_blocked(self):
        """回归：写线程阻塞时 30 分钟空闲检查/收尾路径仍可运行。"""
        session = BlockingWriteSession()
        session.exit_code = 0
        self.addCleanup(session.release_write.set)
        client, thread = self._start(
            session, idle_timeout=0.2, poll_interval=0.02
        )
        client.send_text(json.dumps({"type": "in", "data": "blocked"}))
        self.assertTrue(session.write_started.wait(2.0))
        msg = self._recv_text(client, timeout=3.0)
        self.assertEqual(msg, {"type": "exit", "code": 0, "reason": "idle"})
        self.assertTrue(
            wait_until(lambda: not thread.is_alive(), timeout=3.0),
            "idle timeout did not fire while session.write was blocked",
        )
        self.assertTrue(session.closed)
        self.assertTrue(
            wait_no_terminal_threads(3.0), "bridge threads leaked after idle timeout"
        )

    def test_bridge_slow_consumer_tears_down_without_blocking(self):
        """回归：对端不读、输出洪泛时，有界出站队列/发送超时使循环有界退出。"""
        session = FakeSession()
        for _ in range(200):
            session.out.put(b"x" * 65536)
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        server_ws = WSConn(
            a, is_server=True, auto_control=False, send_timeout=2.0
        )
        thread = threading.Thread(
            target=run_terminal_loop,
            args=(server_ws, session),
            kwargs={"idle_timeout": 30.0, "poll_interval": 0.02},
            daemon=True,
        )
        started = time.monotonic()
        thread.start()
        # 完全不读对端 b（慢消费者）→ 出站队列满 / 发送超时 → 断开收尾
        thread.join(timeout=8.0)
        elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive(), "loop pinned by slow/non-reading consumer")
        self.assertLess(elapsed, 8.0)
        self.assertTrue(session.closed)
        self.assertTrue(
            wait_no_terminal_threads(3.0), "bridge threads leaked after slow consumer"
        )


# ---------------------------------------------------------------------------
# 实机终端会话（Windows / Linux）
# ---------------------------------------------------------------------------


def _collect_until(session, marker, command, timeout=10.0):
    """向会话写入命令并收集输出直到出现 marker；返回累计字节。"""
    buf = bytearray()
    session.write(command)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = session.read(0.1)
        if chunk is None:
            continue
        if chunk == b"":
            break
        buf.extend(chunk)
        if marker in buf:
            break
    return bytes(buf)


@unittest.skipUnless(IS_WINDOWS, "Windows 实机测试")
class WindowsSessionLiveTests(unittest.TestCase):
    def test_clamp_helpers(self):
        from ayane_panel.platforms import pty_windows

        self.assertEqual(pty_windows.clamp_size(80, 24), (80, 24))
        self.assertEqual(pty_windows.clamp_size(0, 10000), (2, 500))
        self.assertEqual(pty_windows.clamp_size("abc", None), (80, 24))

    def _exercise(self, session):
        self.addCleanup(session.close)
        self.assertIn(session.mode, ("conpty", "pipe"))
        self.assertIsNone(session.exit_code)
        # ConPTY 下命令文本会被回显；用拼接式输出确保 marker 仅来自真实执行结果
        buf = _collect_until(
            session, b"AYANE_PANEL_OK", b"Write-Output ('AYANE_' + 'PANEL_OK')\r\n"
        )
        self.assertIn(b"AYANE_PANEL_OK", buf, buf[-2000:])
        # resize 不应抛异常
        session.resize(100, 30)
        session.resize(1, 99999)
        # close 必须及时返回，且幂等
        started = time.monotonic()
        session.close()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 6.0, f"close() took {elapsed:.2f}s")
        session.close()
        # 关闭后 exit_code 可知，read 最终返回 b""（EOF）
        self.assertIsNotNone(session.exit_code)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            chunk = session.read(0.05)
            if chunk == b"":
                break
        else:
            self.fail("session.read() did not report EOF after close()")

    def test_spawn_terminal_windows_live(self):
        from ayane_panel.platforms import get_backend
        from ayane_panel.platforms import pty_windows

        session = get_backend().spawn_terminal(80, 24)
        self.addCleanup(session.close)
        self._exercise(session)
        self.assertTrue(wait_no_terminal_threads(5.0), "terminal reader thread leaked")

        # 显式验证管道回退会话（mode == "pipe"）同样可用
        pipe_session = pty_windows.PipeTerminal(80, 24)
        self.addCleanup(pipe_session.close)
        self.assertEqual(pipe_session.mode, "pipe")
        self._exercise(pipe_session)
        self.assertTrue(wait_no_terminal_threads(5.0), "pipe reader thread leaked")

    def test_spawn_terminal_custom_shell_config(self):
        from ayane_panel.platforms import pty_windows

        # cmd.exe 覆盖：ConPTY 下也能执行 dir/echo
        session = pty_windows.ConPtySession(80, 24, shell="cmd.exe")
        self.addCleanup(session.close)
        self.assertEqual(session.mode, "conpty")
        buf = _collect_until(session, b"AYANE_CMD_OK", b"echo AYANE_CMD_OK\r\n")
        self.assertIn(b"AYANE_CMD_OK", buf, buf[-2000:])
        session.close()

    def test_spawn_terminal_natural_exit(self):
        """shell 自行退出（用户输入 exit）：read 必须报告 EOF 并带出退出码。"""
        from ayane_panel.platforms import get_backend

        session = get_backend().spawn_terminal(80, 24)
        self.addCleanup(session.close)
        # 等 shell 就绪（首块输出）
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            chunk = session.read(0.1)
            if chunk:
                break
        session.write(b"Write-Output ('AYANE_' + 'BYE')\r\n")
        time.sleep(0.3)
        session.write(b"exit\r\n")
        buf = bytearray()
        eof = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            chunk = session.read(0.1)
            if chunk is None:
                continue
            if chunk == b"":
                eof = True
                break
            buf.extend(chunk)
        self.assertTrue(eof, "session did not report EOF after exit")
        self.assertIn(b"AYANE_BYE", buf, bytes(buf[-1500:]))
        self.assertTrue(
            wait_until(lambda: session.exit_code is not None, timeout=2.0),
            "exit_code not available after EOF",
        )
        self.assertEqual(session.exit_code, 0)
        self.assertEqual(session.read(0.05), b"")
        session.close()
        self.assertTrue(wait_no_terminal_threads(5.0), "terminal reader thread leaked")

    def test_spawn_falls_back_to_pipe_when_conpty_fails(self):
        from ayane_panel.platforms import pty_windows
        from ayane_panel.platforms.windows import WindowsBackend

        with mock.patch.object(
            pty_windows, "ConPtySession", side_effect=OSError("conpty unavailable")
        ):
            session = WindowsBackend().spawn_terminal(80, 24)
        self.addCleanup(session.close)
        self.assertEqual(session.mode, "pipe")
        buf = _collect_until(
            session,
            b"AYANE_FALLBACK_OK",
            b"Write-Output ('AYANE_' + 'FALLBACK_OK')\r\n",
        )
        self.assertIn(b"AYANE_FALLBACK_OK", buf, buf[-2000:])
        session.close()
        self.assertTrue(wait_no_terminal_threads(5.0), "pipe reader thread leaked")

    def test_spawn_passes_terminal_shell_to_conpty(self):
        from ayane_panel.platforms import pty_windows
        from ayane_panel.platforms.windows import WindowsBackend

        captured = {}

        class _FakeSession:
            mode = "conpty"

            def read(self, timeout=0.1):
                return b""

            def close(self):
                pass

        def fake_conpty(cols, rows, shell=""):
            captured["args"] = (cols, rows, shell)
            return _FakeSession()

        backend = WindowsBackend(terminal_shell="cmd.exe")
        with mock.patch.object(pty_windows, "ConPtySession", side_effect=fake_conpty):
            session = backend.spawn_terminal(90, 33)
            session.close()
        self.assertEqual(captured["args"], (90, 33, "cmd.exe"))


@unittest.skipUnless(IS_LINUX, "Linux 实机测试")
class LinuxSessionLiveTests(unittest.TestCase):
    def test_clamp_helpers(self):
        from ayane_panel.platforms import pty_linux

        self.assertEqual(pty_linux.clamp_size(80, 24), (80, 24))
        self.assertEqual(pty_linux.clamp_size(0, 10000), (2, 500))

    def test_spawn_terminal_linux_live(self):
        from ayane_panel.platforms import get_backend

        session = get_backend().spawn_terminal(80, 24)
        self.addCleanup(session.close)
        self.assertEqual(session.mode, "pty")
        self.assertIsNone(session.exit_code)
        buf = _collect_until(
            session, b"AYANE_PANEL_OK", b"printf 'AYANE_%s\\n' PANEL_OK\n"
        )
        self.assertIn(b"AYANE_PANEL_OK", buf, buf[-2000:])
        session.resize(100, 30)
        session.resize(1, 99999)
        started = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - started, 6.0)
        session.close()
        self.assertIsNotNone(session.exit_code)


# ---------------------------------------------------------------------------
# HTTP API + WebSocket 端到端
# ---------------------------------------------------------------------------


class ClientResponse:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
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


class TerminalApiUnitTests(unittest.TestCase):
    def test_register_wires_ws_handler_token_route_and_backend_shell(self):
        from ayane_panel.api import terminal_api
        from ayane_panel.httpd import Router
        from ayane_panel.terminal import serve_terminal

        class _Backend:
            terminal_shell = ""

        class _App:
            def __init__(self):
                self.config = {"terminal_shell": "cmd.exe"}
                self.terminal_tokens = None
                self.ws_handlers = None
                self.backend = _Backend()

        app = _App()
        router = Router()
        terminal_api.register(router, app)

        self.assertIsInstance(app.terminal_tokens, TokenStore)
        self.assertIs(app.ws_handlers[terminal_api.WS_PATH], serve_terminal)
        self.assertEqual(app.backend.terminal_shell, "cmd.exe")

        # POST /api/terminal/token：默认要求登录 + CSRF
        route, params = router.match("POST", "/api/terminal/token")
        self.assertIsNotNone(route)
        self.assertEqual(params, {})
        self.assertTrue(route.auth)
        self.assertTrue(route.csrf)

        # 处理器：签发 60 秒一次性令牌并绑定当前用户
        ctx = types.SimpleNamespace(app=app, user="admin")
        resp = route.fn(ctx)
        payload = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(set(payload["data"]), {"token", "expires_in"})
        self.assertEqual(payload["data"]["expires_in"], 60)
        token = payload["data"]["token"]
        self.assertFalse(app.terminal_tokens.consume(token, "other"))
        self.assertTrue(app.terminal_tokens.consume(token, "admin"))
        self.assertFalse(app.terminal_tokens.consume(token, "admin"))

    def test_register_keeps_existing_store_and_handles_missing_config(self):
        from ayane_panel.api import terminal_api
        from ayane_panel.httpd import Router

        store = TokenStore()
        app = types.SimpleNamespace(
            config=None, terminal_tokens=store, ws_handlers={}, backend=None
        )
        terminal_api.register(Router(), app)
        self.assertIs(app.terminal_tokens, store)
        self.assertIn(terminal_api.WS_PATH, app.ws_handlers)


class TerminalHttpTestCase(unittest.TestCase):
    """独立临时配置 + 全新 app + 127.0.0.1:0 真实服务器。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ayane-term-")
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
        cookie = None
        for value in resp.headers_all("Set-Cookie"):
            first = value.split(";", 1)[0].strip()
            if first.startswith(COOKIE_NAME + "="):
                cookie = first[len(COOKIE_NAME) + 1 :]
                break
        self.assertIsNotNone(cookie)
        return cookie, payload["data"]["csrf"]

    def issue_token(self):
        cookie, csrf = self.login()
        resp = self.request(
            "POST", "/api/terminal/token", cookie=cookie, csrf=csrf
        )
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        return cookie, csrf, data


def ws_handshake_raw(port, path, cookie=None, timeout=10.0):
    """原始 socket WebSocket 握手；返回 (sock, status_line, headers, body, key)。

    响应头逐字节读取，避免把服务器 101 之后立即发送的 WS 帧读进本地缓冲；
    非 101 响应则继续读到连接关闭（服务器返回 Connection: close）。
    """
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    if cookie is not None:
        lines.append(f"Cookie: {COOKIE_NAME}={cookie}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))

    raw = bytearray()
    while b"\r\n\r\n" not in raw:
        chunk = sock.recv(1)
        if not chunk:
            break
        raw.extend(chunk)
        if len(raw) > 65536:
            raise AssertionError("handshake response headers too large")
    head, _, rest = bytes(raw).partition(b"\r\n\r\n")
    lines_out = head.split(b"\r\n")
    status_line = lines_out[0].decode("ascii", "replace")
    headers = {}
    for line in lines_out[1:]:
        name, sep, value = line.partition(b":")
        if sep:
            headers[name.decode("ascii", "replace").strip().lower()] = (
                value.decode("ascii", "replace").strip()
            )
    body = bytearray(rest)
    if " 101 " not in status_line:
        # 错误响应：读到连接关闭（服务端发送 Connection: close）
        while True:
            try:
                chunk = sock.recv(4096)
            except (socket.timeout, TimeoutError):
                break
            if not chunk:
                break
            body.extend(chunk)
    return sock, status_line, headers, bytes(body), key


class TerminalApiLiveTests(TerminalHttpTestCase):
    def platform_command(self):
        """产生 marker ``AYANE_HI_OK`` 的命令（回显文本本身不含连续 marker）。"""
        if IS_WINDOWS:
            return "Write-Output ('AYANE_' + 'HI_OK')\r\n"
        return "printf 'AYANE_%s\\n' HI_OK\n"

    def _recv_text(self, ws, timeout=10.0):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("timed out waiting for text frame")
            try:
                msg = ws.recv(timeout=remaining)
            except TimeoutError:
                continue
            if msg is None:
                raise AssertionError("connection closed while waiting for text")
            opcode, payload = msg
            if opcode == 1:
                return json.loads(payload.decode("utf-8"))

    def test_terminal_token_api(self):
        # 未登录 → 401
        resp = self.request("POST", "/api/terminal/token")
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.json()["code"], "err.unauthorized")
        # 已登录但缺/错 CSRF → 403
        cookie, csrf = self.login()
        for bad in (None, "wrong-token"):
            resp = self.request(
                "POST", "/api/terminal/token", cookie=cookie, csrf=bad
            )
            self.assertEqual(resp.status, 403)
            self.assertEqual(resp.json()["code"], "err.csrf")
        # 正确 → {token, expires_in: 60}
        resp = self.request("POST", "/api/terminal/token", cookie=cookie, csrf=csrf)
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(set(data), {"token", "expires_in"})
        self.assertIsInstance(data["token"], str)
        self.assertGreaterEqual(len(data["token"]), 24)
        self.assertEqual(data["expires_in"], 60)
        # 两个令牌互不相同
        resp2 = self.request("POST", "/api/terminal/token", cookie=cookie, csrf=csrf)
        self.assertNotEqual(resp2.json()["data"]["token"], data["token"])
        # 令牌不写入审计
        audit_file = self.app.data_dir / "audit.jsonl"
        if audit_file.exists():
            text = audit_file.read_text(encoding="utf-8")
            self.assertNotIn(data["token"], text)

    def test_ws_terminal_api_live(self):
        cookie, csrf, data = self.issue_token()
        token = data["token"]

        # 1) 缺 token → 未握手前 HTTP 401 JSON
        sock, status, _headers, body, _key = ws_handshake_raw(
            self.port, "/api/terminal/ws?cols=80&rows=24", cookie=cookie
        )
        sock.close()
        self.assertIn(" 401 ", status)
        self.assertEqual(json.loads(body)["code"], "err.unauthorized")

        # 2) 伪造 token → 401
        sock, status, _headers, body, _key = ws_handshake_raw(
            self.port, "/api/terminal/ws?token=forged-token&cols=80&rows=24", cookie=cookie
        )
        sock.close()
        self.assertIn(" 401 ", status)
        self.assertEqual(json.loads(body)["code"], "err.unauthorized")

        # 3) 有 token 但无会话 Cookie（绑定不匹配）→ 401，且不消耗令牌
        sock, status, _headers, body, _key = ws_handshake_raw(
            self.port, f"/api/terminal/ws?token={token}&cols=80&rows=24", cookie=None
        )
        sock.close()
        self.assertIn(" 401 ", status)
        self.assertEqual(json.loads(body)["code"], "err.unauthorized")

        # 4) 正确 token + Cookie → 101 握手
        sock, status, headers, _body, key = ws_handshake_raw(
            self.port, f"/api/terminal/ws?token={token}&cols=120&rows=30", cookie=cookie
        )
        try:
            self.assertIn(" 101 ", status)
            self.assertEqual(headers.get("upgrade", "").lower(), "websocket")
            self.assertIn("upgrade", headers.get("connection", "").lower())
            self.assertEqual(headers.get("sec-websocket-accept"), ws_accept_key(key))

            ws = WSConn(sock, is_server=False)

            # ready 控制消息（ConPTY / pipe / pty）
            ready = self._recv_text(ws, timeout=15.0)
            self.assertEqual(ready.get("type"), "ready", ready)
            self.assertIn(ready.get("mode"), ("conpty", "pipe", "pty"))

            # 输入命令 → 累积二进制输出直到 marker 出现
            ws.send_text(json.dumps({"type": "in", "data": self.platform_command()}))
            marker = b"AYANE_HI_OK"
            out = bytearray()
            deadline = time.monotonic() + 20.0
            error_msg = None
            while time.monotonic() < deadline and marker not in out:
                try:
                    msg = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                self.assertIsNotNone(msg, "connection closed before command output")
                opcode, payload = msg
                if opcode == 2:
                    out.extend(payload)
                elif opcode == 1:
                    text_msg = json.loads(payload.decode("utf-8"))
                    if text_msg.get("type") == "error":
                        error_msg = text_msg
                        break
            self.assertIsNone(error_msg, f"terminal error: {error_msg}")
            self.assertIn(marker, out, bytes(out[-2000:]))

            # resize + 应用层 ping/pong（在实时会话上）
            ws.send_text(json.dumps({"type": "resize", "cols": 100, "rows": 32}))
            ws.send_text(json.dumps({"type": "ping"}))
            got_pong = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not got_pong:
                try:
                    msg = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if msg is None:
                    break
                opcode, payload = msg
                if opcode == 1:
                    text_msg = json.loads(payload.decode("utf-8"))
                    if text_msg.get("type") == "pong":
                        got_pong = True
                    elif text_msg.get("type") == "exit":
                        break
            self.assertTrue(got_pong, "no pong received for application ping")

            # 客户端关闭 → 服务端收尾并关闭连接
            ws.close(1000)
            self.assertIsNone(ws.recv(timeout=5.0))
        finally:
            sock.close()

        self.assertTrue(
            wait_no_terminal_threads(5.0), "terminal reader thread leaked after session"
        )

        # 5) 重复使用同一 token → 401（一次性）
        sock, status, _headers, body, _key = ws_handshake_raw(
            self.port, f"/api/terminal/ws?token={token}&cols=80&rows=24", cookie=cookie
        )
        sock.close()
        self.assertIn(" 401 ", status)
        self.assertEqual(json.loads(body)["code"], "err.unauthorized")

        # 6) 审计：记录了终端打开（成功），且不含 token 明文
        entries = [e for e in self.app.audit.tail(100) if e["action"] == "terminal.open"]
        self.assertTrue(entries, "terminal.open audit entry missing")
        self.assertTrue(any(e["ok"] for e in entries))
        self.assertEqual(entries[0]["user"], USERNAME)
        audit_text = (self.app.data_dir / "audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(token, audit_text)

    def test_ws_terminal_utf8_and_natural_exit(self):
        """UTF-8 中文输出跨帧完整到达；用户输入 exit 后收到 exit(code=0) 并关闭。"""
        cookie, _csrf, data = self.issue_token()
        token = data["token"]
        sock, status, _headers, _body, _key = ws_handshake_raw(
            self.port,
            f"/api/terminal/ws?token={token}&cols=80&rows=24",
            cookie=cookie,
        )
        try:
            self.assertIn(" 101 ", status)
            ws = WSConn(sock, is_server=False)
            ready = self._recv_text(ws, timeout=15.0)
            self.assertEqual(ready.get("type"), "ready", ready)

            if IS_WINDOWS:
                command = "Write-Output ('中文测试_' + 'OK')\r\n"
                exit_command = "exit\r\n"
            else:
                command = "printf '中文测试_%s\\n' OK\n"
                exit_command = "exit\n"
            ws.send_text(json.dumps({"type": "in", "data": command}))
            marker = "中文测试_OK".encode("utf-8")
            out = bytearray()
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and marker not in out:
                try:
                    msg = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                self.assertIsNotNone(msg, "connection closed before UTF-8 output")
                opcode, payload = msg
                if opcode == 2:
                    out.extend(payload)
            self.assertIn(marker, out, bytes(out[-1500:]))
            # 原始输出可按 UTF-8 严格解码（增量解码容忍末尾被截断的半个字符，
            # 但任何完整的非法字节序列都会抛 UnicodeDecodeError）
            decoder = codecs.getincrementaldecoder("utf-8")()
            text = decoder.decode(bytes(out), final=False)
            self.assertIn("中文测试_OK", text, text[-300:])

            # 用户输入 exit：会话自然结束 → exit 文本帧(code=0) → close 帧
            ws.send_text(json.dumps({"type": "in", "data": exit_command}))
            exit_msg = None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    msg = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if msg is None:
                    break
                opcode, payload = msg
                if opcode == 1:
                    obj = json.loads(payload.decode("utf-8"))
                    if obj.get("type") == "exit":
                        exit_msg = obj
                        break
            self.assertIsNotNone(exit_msg, "no exit message after typing exit")
            self.assertEqual(exit_msg.get("code"), 0, exit_msg)
            closed = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    if ws.recv(timeout=0.5) is None:
                        closed = True
                        break
                except TimeoutError:
                    continue
            self.assertTrue(closed, "server did not close WS after session exit")
        finally:
            sock.close()
        self.assertTrue(wait_no_terminal_threads(5.0), "terminal reader thread leaked")

    def test_ws_terminal_spawn_error_message(self):
        """握手成功后启动终端失败：发送 error 文本帧（统一错误码）并关闭。"""
        from ayane_panel.platforms.base import Unsupported

        cookie, _csrf, data = self.issue_token()
        token = data["token"]
        with mock.patch.object(
            self.app.backend,
            "spawn_terminal",
            side_effect=Unsupported("no pty support here"),
        ):
            sock, status, _headers, _body, _key = ws_handshake_raw(
                self.port,
                f"/api/terminal/ws?token={token}&cols=80&rows=24",
                cookie=cookie,
            )
            try:
                self.assertIn(" 101 ", status)
                ws = WSConn(sock, is_server=False)
                msg = self._recv_text(ws, timeout=5.0)
                self.assertEqual(msg.get("type"), "error", msg)
                self.assertEqual(msg.get("code"), "err.unsupported")
                self.assertIn("no pty support here", msg.get("message", ""))
                # 服务器随后发送 close 帧并断开
                closed = False
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        if ws.recv(timeout=0.5) is None:
                            closed = True
                            break
                    except TimeoutError:
                        continue
                self.assertTrue(closed, "server did not close after spawn error")
            finally:
                sock.close()
        entries = [
            e for e in self.app.audit.tail(50) if e["action"] == "terminal.open"
        ]
        self.assertTrue(entries)
        self.assertFalse(entries[0]["ok"])
        self.assertEqual(entries[0]["detail"], "err.unsupported")
        self.assertEqual(entries[0]["user"], USERNAME)

    def test_malformed_ws_handshake_does_not_consume_token(self):
        """升级头畸形 → 400，且该一次性令牌不被消耗（可在正常握手中使用）。"""
        cookie, _csrf, data = self.issue_token()
        token = data["token"]
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            sock.sendall(
                (
                    f"GET /api/terminal/ws?token={token} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    # 故意缺少 Sec-WebSocket-Key
                    f"Cookie: {COOKIE_NAME}={cookie}\r\n\r\n"
                ).encode("ascii")
            )
            first = sock.recv(4096)
        finally:
            sock.close()
        self.assertIn(b" 400 ", first.split(b"\r\n", 1)[0], first[:200])

        sock2, status, _headers, _body, _key = ws_handshake_raw(
            self.port,
            f"/api/terminal/ws?token={token}&cols=80&rows=24",
            cookie=cookie,
        )
        try:
            self.assertIn(" 101 ", status)
            ws = WSConn(sock2, is_server=False)
            ready = self._recv_text(ws, timeout=10.0)
            self.assertEqual(ready.get("type"), "ready", ready)
            ws.close(1000)
        finally:
            sock2.close()
        self.assertTrue(wait_no_terminal_threads(5.0))

    def _large_paste_scenario(self, force_pipe: bool):
        """大粘贴（写线程被前台程序阻塞）期间循环仍响应 ping，关闭时有界收尾。"""
        from ayane_panel.platforms import pty_windows

        cookie, _csrf, data = self.issue_token()
        token = data["token"]
        expected_mode = "pipe" if force_pipe else "conpty"
        apply_patch = force_pipe

        def _connect():
            return ws_handshake_raw(
                self.port,
                f"/api/terminal/ws?token={token}&cols=80&rows=24",
                cookie=cookie,
            )

        if apply_patch:
            # 强制走管道回退（ConPTY 初始化失败）；patch 必须覆盖 spawn 阶段
            with mock.patch.object(
                pty_windows,
                "ConPtySession",
                side_effect=OSError("force pipe fallback"),
            ):
                sock, status, _headers, _body, _key = _connect()
                ws = WSConn(sock, is_server=False)
                ready = self._recv_text(ws, timeout=15.0)
        else:
            sock, status, _headers, _body, _key = _connect()
            ws = WSConn(sock, is_server=False)
            ready = self._recv_text(ws, timeout=15.0)
        try:
            self.assertIn(" 101 ", status)
            self.assertEqual(ready.get("type"), "ready", ready)
            self.assertEqual(ready.get("mode"), expected_mode)

            # 让 PowerShell 进入前台等待（不读 stdin）
            ws.send_text(
                json.dumps({"type": "in", "data": "Start-Sleep -Seconds 8\r\n"})
            )
            time.sleep(0.5)
            # 大粘贴：管道 200KB（>4KB 缓冲）；ConPTY 1MB（>输入管道缓冲）
            size = 200_000 if force_pipe else 1_000_000
            ws.send_text(
                json.dumps({"type": "in", "data": ("x" * size) + "\r\n"})
            )
            time.sleep(0.3)

            # 循环必须仍能及时处理 ping → pong
            ping_at = time.monotonic()
            ws.send_text(json.dumps({"type": "ping"}))
            pong = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not pong:
                try:
                    msg = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                self.assertIsNotNone(msg, "connection closed unexpectedly")
                opcode, payload = msg
                if opcode == 1:
                    obj = json.loads(payload.decode("utf-8"))
                    if obj.get("type") == "pong":
                        pong = True
                    elif obj.get("type") == "error":
                        self.fail(f"terminal error: {obj}")
            self.assertTrue(
                pong, "bridge loop did not answer ping while write was blocked"
            )
            self.assertLess(time.monotonic() - ping_at, 4.0)

            # 客户端 close：终止子进程解除阻塞写，服务器应有界收尾并关闭 socket
            close_at = time.monotonic()
            ws.close(1000)
            sock.settimeout(0.5)
            eof = False
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                try:
                    raw = sock.recv(4096)
                except (socket.timeout, TimeoutError):
                    continue
                if not raw:
                    eof = True
                    break
            self.assertTrue(eof, "server did not close socket while write was blocked")
            self.assertLess(time.monotonic() - close_at, 6.0)
        finally:
            sock.close()
        self.assertTrue(
            wait_no_terminal_threads(6.0),
            "bridge threads leaked after large paste",
        )

    @unittest.skipUnless(IS_WINDOWS, "Windows 管道回退实机测试")
    def test_ws_terminal_pipe_large_paste_does_not_pin_loop(self):
        """回归：管道回退模式大粘贴（>4KB 管道缓冲）阻塞写线程时不钉死循环。

        前台 PowerShell 正在 Start-Sleep（不读 stdin），客户端写入 200KB：
        旧实现会在桥接循环线程里阻塞在 stdin.write 上，导致 ping/关闭/空闲检查
        全部失效；现在写线程独立，循环仍须及时回 pong，关闭时有界收尾。
        """
        self._large_paste_scenario(force_pipe=True)

    @unittest.skipUnless(IS_WINDOWS, "Windows ConPTY 实机测试")
    def test_ws_terminal_conpty_large_paste_does_not_pin_loop(self):
        """回归：ConPTY 下 1MB 输入（前台 Start-Sleep 不读输入）不钉死循环。"""
        self._large_paste_scenario(force_pipe=False)

    def test_ws_unknown_path_and_plain_upgrade_still_404(self):
        # 正常升级头但路径未注册 → 404 JSON（不握手）
        sock, status, _headers, body, _key = ws_handshake_raw(
            self.port, "/api/not-a-ws-path"
        )
        sock.close()
        self.assertIn(" 404 ", status)
        self.assertEqual(json.loads(body)["code"], "err.not_found")
        # 只有 Upgrade 没有 Connection: Upgrade → 不进入 WS 分支；无路由 → 404 JSON
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "GET",
                "/api/terminal/ws?token=x",
                headers={"Upgrade": "websocket", "Connection": "keep-alive"},
            )
            resp = conn.getresponse()
            body = resp.read()
        finally:
            conn.close()
        self.assertEqual(resp.status, 404)
        self.assertEqual(json.loads(body)["code"], "err.not_found")


if __name__ == "__main__":
    unittest.main()
