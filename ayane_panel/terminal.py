"""网页终端：RFC6455 WebSocket 工具、一次性令牌与会话桥接。

仅使用标准库；本模块不 import ``httpd``（避免循环依赖），``serve_terminal``
由 ``httpd.Handler`` 的 WebSocket 升级分支以 ``ws_fn(handler)`` 形式调用
（``handler`` 为 ``BaseHTTPRequestHandler`` 实例，``handler.server.app`` 为
``PanelApp``）。

WebSocket 协议（见设计文档 §4.3）
--------------------------------
客户端 → 服务端（文本帧 JSON）：
- ``{"type":"in","data":"..."}``            键盘输入（UTF-8 文本）
- ``{"type":"resize","cols":C,"rows":R}``   调整终端大小（夹取到 2..500）
- ``{"type":"ping"}``                       应用层心跳

服务端 → 客户端：
- 二进制帧 = 终端输出原始字节（前端用 ``TextDecoder("utf-8",{stream:true})``
  流式解码，天然处理跨帧截断的 UTF-8）
- 文本帧 JSON：
  - ``{"type":"ready","mode":"pty|conpty|pipe"}``
  - ``{"type":"pong"}``
  - ``{"type":"exit","code":<int|null>}``（空闲超时关闭时额外带
    ``"reason":"idle"``）
  - ``{"type":"error","code":"err.xxx","message":"..."}``

一次性令牌
----------
``POST /api/terminal/token``（需登录 + CSRF）签发 60 秒有效、单次使用的令牌，
并绑定到当前登录用户名。WebSocket 握手时服务端还要校验请求携带的会话
Cookie 属于同一用户（浏览器同源 WebSocket 会自动带上 Cookie）；绑定不匹配
返回 HTTP 401 且不消耗令牌。令牌明文绝不写入审计日志。

会话桥接
--------
建连成功后调用 ``app.backend.spawn_terminal(cols, rows)`` 获取统一会话对象：
``read(timeout=0.1) -> bytes|None``（None 暂无数据；``b""`` 会话结束）、
``write(bytes)``、``resize(cols, rows)``、``close()``、``exit_code -> int|None``、
``mode -> str``。``run_terminal_loop`` 的循环线程只做非阻塞/短超时操作：
先排空会话输出（``read(0)``）入有界出站队列，再以短超时读取客户端帧
（``poll_interval`` 默认 40ms；本轮有输出时只做非阻塞检查），因此不会忙等，
空闲时延迟上限为一个 ``poll_interval``，输入到达立即唤醒。

循环线程**从不执行可能无限阻塞的 I/O**：``session.write`` 交给写线程
（有界输入队列，满时丢弃最旧输入保留最新）、``session.resize`` 交给独立
resize 线程（只保留最新尺寸）、所有 WS 出站帧交给有界队列 + 发送线程
（队列满即断开慢消费者；发送线程的阻塞 sendall 另有 socket 发送超时兜底）。
空闲超时（默认 30 分钟无客户端输入）与关闭/断开检查因此始终可运行；
收尾时先关闭会话（终止子进程 / 关闭伪控制台以解除阻塞中的写），再在
有界时间内停止并 join 全部桥接线程。
"""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import os
import queue
import secrets
import select
import socket
import struct
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from typing import Any, Dict, Optional, Tuple

from .auth import COOKIE_NAME

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

#: 一次性令牌有效期（秒）。
TOKEN_TTL = 60.0
#: 无客户端输入的空闲超时（秒）。
IDLE_TIMEOUT = 30 * 60.0
#: 客户端帧读取/输出泵的轮询间隔（秒）。
POLL_INTERVAL = 0.04
#: 单次循环最多连续读取的输出块数（避免大输出饿死输入处理）。
MAX_READS_PER_TICK = 32
#: 单帧 / 单条消息上限（防御恶意超大帧）。
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_MESSAGE_BYTES = 4 * 1024 * 1024

#: 服务端 WS 套接字的 I/O 超时（秒）：给阻塞 sendall 设上限（慢消费者兜底），
#: 读侧由 select 驱动不受影响。
SEND_TIMEOUT = 10.0
#: 出站发送队列上限（帧数）：慢消费者（对端不读）队列满即断开连接。
OUT_QUEUE_MAX = 64
#: 正常结束时等待 exit/close 帧刷出的最长时间（秒），超时则中断连接收尾。
FLUSH_TIMEOUT = 2.0
#: 客户端输入写队列上限（条数 / 字节数）：写线程阻塞时丢弃最旧输入，保留最新。
WRITER_QUEUE_MAX = 256
WRITER_QUEUE_MAX_BYTES = 2 * 1024 * 1024

MIN_DIM = 2
MAX_DIM = 500
DEFAULT_COLS = 80
DEFAULT_ROWS = 24

_HTTP_REASONS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    500: "Internal Server Error",
    501: "Not Implemented",
}


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class WSProtocolError(Exception):
    """WebSocket 协议错误（对端违反 RFC6455）。"""


class _WSClosed(Exception):
    """内部：对端关闭连接或 socket 读写失败。"""


# ---------------------------------------------------------------------------
# 尺寸夹取
# ---------------------------------------------------------------------------


def _to_dim(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        dim = value
    elif isinstance(value, float) and value.is_integer():
        dim = int(value)
    elif isinstance(value, str):
        try:
            dim = int(value.strip())
        except ValueError:
            return default
    else:
        return default
    if dim < MIN_DIM:
        return MIN_DIM
    if dim > MAX_DIM:
        return MAX_DIM
    return dim


def clamp_size(
    cols: Any = DEFAULT_COLS,
    rows: Any = DEFAULT_ROWS,
    default_cols: int = DEFAULT_COLS,
    default_rows: int = DEFAULT_ROWS,
) -> Tuple[int, int]:
    """把列/行夹取到 ``MIN_DIM..MAX_DIM``；非法值回退默认值。"""
    return _to_dim(cols, default_cols), _to_dim(rows, default_rows)


def _strict_dim(value: Any) -> Optional[int]:
    """严格解析 resize 参数：非法返回 None（整条 resize 消息被忽略）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# RFC6455 工具
# ---------------------------------------------------------------------------


def ws_accept_key(key: str) -> str:
    """计算 ``Sec-WebSocket-Accept``（RFC6455 §1.3）。"""
    material = (str(key or "").strip() + WS_GUID).encode("utf-8")
    return base64.b64encode(hashlib.sha1(material).digest()).decode("ascii")


def _header_get(headers: Any, name: str) -> str:
    """大小写不敏感地读取请求头（兼容 httpd.Headers / HTTPMessage / dict）。"""
    if headers is None:
        return ""
    value = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:  # noqa: BLE001
            value = None
    if value is None:
        target = name.lower()
        try:
            items = headers.items()
        except Exception:  # noqa: BLE001
            items = ()
        for key, val in items:
            if str(key).lower() == target:
                value = val
                break
    return "" if value is None else str(value)


def _connection_has_upgrade(headers: Any) -> bool:
    connection = _header_get(headers, "Connection")
    return any(
        token.strip().lower() == "upgrade" for token in connection.split(",")
    )


def _write_raw(wfile: Any, data: bytes) -> None:
    wfile.write(data)
    flush = getattr(wfile, "flush", None)
    if callable(flush):
        flush()


def _upgrade_reason(headers: Any) -> Optional[str]:
    """校验 WebSocket 升级请求头；合法返回 None，否则返回原因。"""
    upgrade = _header_get(headers, "Upgrade").strip().lower()
    key = _header_get(headers, "Sec-WebSocket-Key").strip()
    version = _header_get(headers, "Sec-WebSocket-Version").strip()
    if upgrade != "websocket":
        return "Upgrade header must be websocket"
    if not _connection_has_upgrade(headers):
        return "Connection header must include the upgrade token"
    if not key:
        return "Sec-WebSocket-Key is required"
    if version and version != "13":
        return "unsupported Sec-WebSocket-Version"
    return None


def _write_handshake_bad_request(wfile: Any) -> None:
    body = b"bad request"
    raw = (
        "HTTP/1.1 400 Bad Request\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body
    _write_raw(wfile, raw)


def ws_handshake(rfile: Any, wfile: Any, headers: Any) -> bool:
    """写出手写 HTTP 101 响应。

    校验 ``Upgrade: websocket``、``Connection`` 含 ``upgrade`` token、
    ``Sec-WebSocket-Key`` 非空且 ``Sec-WebSocket-Version``（若提供）为 13。
    成功返回 True（已写出 101）；失败写出 HTTP 400 并返回 False。
    ``rfile`` 仅为接口对称保留（请求体已由 HTTP 层消费，握手无请求体）。
    """
    del rfile
    if _upgrade_reason(headers) is not None:
        _write_handshake_bad_request(wfile)
        return False
    key = _header_get(headers, "Sec-WebSocket-Key").strip()
    accept = ws_accept_key(key)
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    ).encode("ascii")
    _write_raw(wfile, response)
    return True


def _apply_mask(data: bytes, key: bytes) -> bytes:
    if not data:
        return b""
    return bytes(byte ^ key[index & 3] for index, byte in enumerate(data))


def encode_frame(
    opcode: int,
    payload: bytes = b"",
    *,
    fin: bool = True,
    mask: bool = False,
    mask_key: Optional[bytes] = None,
) -> bytes:
    """编码单个 WebSocket 帧（长度 7/16/64 位；``mask=True`` 时加掩码）。"""
    data = bytes(payload)
    first = (0x80 if fin else 0x00) | (int(opcode) & 0x0F)
    length = len(data)
    mask_bit = 0x80 if mask else 0x00
    if length < 126:
        header = bytes([first, mask_bit | length])
    elif length < 65536:
        header = bytes([first, mask_bit | 126]) + struct.pack("!H", length)
    else:
        header = bytes([first, mask_bit | 127]) + struct.pack("!Q", length)
    if not mask:
        return header + data
    key = bytes(mask_key) if mask_key is not None else os.urandom(4)
    if len(key) != 4:
        raise ValueError("mask_key must be 4 bytes")
    return header + key + _apply_mask(data, key)


def _validate_text(data: bytes) -> None:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WSProtocolError("invalid UTF-8 in text frame") from exc


class WSConn:
    """RFC6455 WebSocket 连接（服务端/客户端双向，基于阻塞 socket + select）。

    - 服务端模式（``is_server=True``）：要求客户端帧带掩码，发出的帧不加掩码；
    - 客户端模式（``is_server=False``，测试/客户端用）：发出的帧加掩码；
    - ``recv(timeout=None)``：返回 ``(opcode, payload)``（仅完整的文本/二进制
      消息）。默认（``auto_control=True``）PING 自动回 PONG 后继续等待、收到
      CLOSE 自动回 close 后返回 ``None``、PONG 静默跳过、协议错误尽力回 close
      1002；``auto_control=False`` 时 ``recv`` 不发送任何帧（供异步发送架构
      使用）：PING 以 ``(OP_PING, payload)`` 返回、CLOSE 以 ``(OP_CLOSE, payload)``
      返回并把连接标记为已关闭、协议错误仅标记关闭并抛错，由调用方通过自己的
      发送队列异步回复/收尾，避免阻塞读循环。EOF 返回 ``None``；超时抛
      ``TimeoutError``——已读取但尚未收完的字节保留在内部缓冲区，下次
      ``recv`` 继续解析；协议错误抛 :class:`WSProtocolError`；
    - 发送方法（``send_text``/``send_binary``/``send_json``/``ping``/``pong``/
      ``close``）线程安全（同一把锁）；
    - 读等待用 ``select``，不依赖 socket timeout；可选 ``send_timeout`` 会设置
      到底层 socket（只给阻塞 ``sendall`` 设上限；读侧 select 先判可读，不受影响）。
    - ``abort()``：不发送任何帧，直接 shutdown 底层 socket，用于唤醒阻塞中的
      发送/接收线程（慢消费者或收尾超时）。
    """

    def __init__(
        self,
        sock: Any,
        is_server: bool = True,
        *,
        send_timeout: Optional[float] = None,
        auto_control: bool = True,
    ) -> None:
        self.sock = sock
        self.is_server = bool(is_server)
        self.auto_control = bool(auto_control)
        self._buf = bytearray()
        self._frag_opcode: Optional[int] = None
        self._frag_data = bytearray()
        self._send_lock = threading.Lock()
        self._closed = False
        self._close_sent = False
        if send_timeout is not None:
            try:
                self.sock.settimeout(float(send_timeout))
            except (OSError, ValueError):
                pass

    @property
    def closed(self) -> bool:
        return self._closed

    # -- 读 -------------------------------------------------------------

    def _wait_readable(self, deadline: Optional[float]) -> bool:
        if deadline is None:
            timeout: Optional[float] = None
        else:
            timeout = deadline - time.monotonic()
            if timeout < 0:
                timeout = 0.0
        try:
            readable, _, _ = select.select([self.sock], [], [], timeout)
        except (OSError, ValueError) as exc:
            raise _WSClosed() from exc
        return bool(readable)

    def _fill(self, deadline: Optional[float]) -> None:
        if not self._wait_readable(deadline):
            raise TimeoutError("websocket recv timed out")
        try:
            data = self.sock.recv(65536)
        except OSError as exc:
            # Python 3.9 的 socket.timeout 与内建 TimeoutError 不是同一类；
            # 统一转换为内建 TimeoutError（超时后缓冲保留，可继续 recv）。
            if isinstance(exc, (socket.timeout, TimeoutError)):
                raise TimeoutError("websocket recv timed out") from exc
            raise _WSClosed() from exc
        if not data:
            raise _WSClosed()
        self._buf.extend(data)

    def _ensure(self, count: int, deadline: Optional[float]) -> None:
        """确保内部缓冲区至少有 ``count`` 字节。

        超时抛 ``TimeoutError`` 且**不消费**已缓冲字节；完整帧解析完毕后才
        从缓冲区一次性移除，因此超时发生在帧中间也不会丢失帧头/掩码进度。
        """
        while len(self._buf) < count:
            self._fill(deadline)

    def _read_frame(self, deadline: Optional[float]) -> Tuple[bool, int, bytes]:
        self._ensure(2, deadline)
        first, second = self._buf[0], self._buf[1]
        fin = bool(first & 0x80)
        if first & 0x70:
            raise WSProtocolError("reserved bits must be zero")
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if self.is_server and not masked:
            raise WSProtocolError("client frames must be masked")
        if not self.is_server and masked:
            raise WSProtocolError("server frames must not be masked")
        offset = 2
        if length == 126:
            self._ensure(offset + 2, deadline)
            length = struct.unpack_from("!H", self._buf, offset)[0]
            offset += 2
        elif length == 127:
            self._ensure(offset + 8, deadline)
            length = struct.unpack_from("!Q", self._buf, offset)[0]
            offset += 8
            if length >> 63:
                raise WSProtocolError("invalid 64-bit payload length")
        if opcode >= 0x8:
            if opcode not in (OP_CLOSE, OP_PING, OP_PONG):
                raise WSProtocolError("unknown control opcode")
            if not fin:
                raise WSProtocolError("control frames must not be fragmented")
            if length > 125:
                raise WSProtocolError("control frame payload too large")
        elif opcode not in (OP_CONT, OP_TEXT, OP_BINARY):
            raise WSProtocolError("unknown opcode")
        if length > MAX_FRAME_BYTES:
            raise WSProtocolError("frame too large")
        mask_key = b""
        if masked:
            self._ensure(offset + 4, deadline)
            mask_key = bytes(self._buf[offset : offset + 4])
            offset += 4
        if length:
            self._ensure(offset + length, deadline)
        payload = bytes(self._buf[offset : offset + length])
        del self._buf[: offset + length]
        if masked:
            payload = _apply_mask(payload, mask_key)
        return fin, opcode, payload

    def _handle_peer_close(self, payload: bytes) -> None:
        if not self._close_sent:
            self._close_sent = True
            code_bytes = payload[:2] if len(payload) >= 2 else struct.pack("!H", 1000)
            try:
                self._send_frame(OP_CLOSE, code_bytes)
            except OSError:
                pass
        self._closed = True

    def _fail_protocol(self) -> None:
        self._closed = True
        if not self._close_sent:
            self._close_sent = True
            try:
                self._send_frame(OP_CLOSE, struct.pack("!H", 1002))
            except OSError:
                pass

    def recv(self, timeout: Optional[float] = None) -> Optional[Tuple[int, bytes]]:
        """读取一条完整消息；超时抛 ``TimeoutError``，关闭/EOF 返回 ``None``。"""
        if self._closed:
            return None
        deadline = (
            None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        )
        try:
            while True:
                fin, opcode, payload = self._read_frame(deadline)
                if opcode == OP_CLOSE:
                    if self.auto_control:
                        self._handle_peer_close(payload)
                        return None
                    self._closed = True
                    return OP_CLOSE, payload
                if opcode == OP_PING:
                    if not self.auto_control:
                        return OP_PING, payload
                    try:
                        self._send_frame(OP_PONG, payload)
                    except OSError:
                        self._closed = True
                        return None
                    continue
                if opcode == OP_PONG:
                    continue
                if opcode == OP_CONT:
                    if self._frag_opcode is None:
                        raise WSProtocolError("unexpected continuation frame")
                    if len(self._frag_data) + len(payload) > MAX_MESSAGE_BYTES:
                        raise WSProtocolError("message too large")
                    self._frag_data.extend(payload)
                    if fin:
                        msg_opcode = self._frag_opcode
                        data = bytes(self._frag_data)
                        self._frag_opcode = None
                        self._frag_data.clear()
                        if msg_opcode == OP_TEXT:
                            _validate_text(data)
                        return msg_opcode, data
                    continue
                # OP_TEXT / OP_BINARY
                if self._frag_opcode is not None:
                    raise WSProtocolError("new data frame during fragmented message")
                if fin:
                    if opcode == OP_TEXT:
                        _validate_text(payload)
                    return opcode, payload
                self._frag_opcode = opcode
                self._frag_data = bytearray(payload)
        except TimeoutError:
            raise
        except _WSClosed:
            self._closed = True
            return None
        except WSProtocolError:
            if self.auto_control:
                self._fail_protocol()
            else:
                self._closed = True
            raise

    # -- 写 -------------------------------------------------------------

    def _send_frame(self, opcode: int, payload: bytes = b"", fin: bool = True) -> None:
        frame = encode_frame(
            opcode, payload, fin=fin, mask=not self.is_server
        )
        with self._send_lock:
            self.sock.sendall(frame)

    def send_text(self, text: str) -> None:
        if self._closed:
            raise OSError("websocket is closed")
        self._send_frame(OP_TEXT, str(text).encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        if self._closed:
            raise OSError("websocket is closed")
        self._send_frame(OP_BINARY, bytes(data))

    def send_json(self, obj: Any) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def ping(self, payload: bytes = b"") -> None:
        if self._closed:
            raise OSError("websocket is closed")
        self._send_frame(OP_PING, bytes(payload))

    def pong(self, payload: bytes = b"") -> None:
        if self._closed:
            raise OSError("websocket is closed")
        self._send_frame(OP_PONG, bytes(payload))

    def abort(self) -> None:
        """立即中断连接（不发送 CLOSE 帧）：shutdown 套接字唤醒阻塞的收发线程。"""
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self, code: int = 1000) -> None:
        """发送 CLOSE 帧（幂等）。不关闭底层 socket（由 HTTP 层负责）。"""
        with self._send_lock:
            if self._close_sent:
                self._closed = True
                return
            self._close_sent = True
            self._closed = True
            frame = encode_frame(
                OP_CLOSE,
                struct.pack("!H", int(code) & 0xFFFF),
                fin=True,
                mask=not self.is_server,
            )
            try:
                self.sock.sendall(frame)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 一次性令牌
# ---------------------------------------------------------------------------


class TokenStore:
    """线程安全的一次性令牌存储（默认 60 秒有效）。

    - ``issue(binding)`` 生成 ``secrets.token_urlsafe(24)`` 并记录绑定（如用户名）；
    - ``consume(token, binding=None)``：令牌存在、未过期、未使用且绑定匹配时
      返回 True 并立即作废；未知/过期/已使用/绑定不匹配返回 False。
      绑定不匹配时不消耗令牌（合法持有者仍可在有效期内使用），过期条目在
      每次操作时顺手清理；
    - ``now_fn`` 可注入（单测假时钟）；``max_tokens`` 防止无限增长（超出时
      淘汰最早过期的令牌）。
    """

    def __init__(
        self,
        ttl: float = TOKEN_TTL,
        now_fn: Optional[Callable[[], float]] = None,
        max_tokens: int = 256,
    ) -> None:
        self.ttl = float(ttl)
        self._now = now_fn if callable(now_fn) else time.monotonic
        self.max_tokens = max(1, int(max_tokens))
        self._lock = threading.Lock()
        # token -> (expires_at, binding)
        self._tokens: Dict[str, Tuple[float, str]] = {}

    def _prune(self, now: float) -> None:
        expired = [key for key, (exp, _b) in self._tokens.items() if now >= exp]
        for key in expired:
            self._tokens.pop(key, None)

    def issue(self, binding: str = "") -> str:
        token = secrets.token_urlsafe(24)
        now = self._now()
        with self._lock:
            self._prune(now)
            if len(self._tokens) >= self.max_tokens:
                oldest = min(self._tokens, key=lambda k: self._tokens[k][0])
                self._tokens.pop(oldest, None)
            self._tokens[token] = (now + self.ttl, str(binding or ""))
        return token

    def consume(self, token: str, binding: Optional[str] = None) -> bool:
        if not isinstance(token, str) or not token:
            return False
        now = self._now()
        with self._lock:
            self._prune(now)
            entry = self._tokens.get(token)
            if entry is None:
                return False
            _expires_at, stored_binding = entry
            if stored_binding:
                if not isinstance(binding, str) or binding != stored_binding:
                    return False
            self._tokens.pop(token, None)
            return True

    def __len__(self) -> int:
        now = self._now()
        with self._lock:
            self._prune(now)
            return len(self._tokens)


# ---------------------------------------------------------------------------
# 会话桥接
# ---------------------------------------------------------------------------


def _wait_exit_code(session: Any, timeout: float = 1.5) -> Optional[int]:
    """短暂轮询会话退出码（子进程刚退出时 waitpid/poll 可能尚未就绪）。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            code = session.exit_code
        except Exception:  # noqa: BLE001 - 退出码不可得时按 None 处理
            code = None
        if code is not None:
            try:
                return int(code)
            except (TypeError, ValueError):
                return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.02)


class _SessionWriter:
    """客户端输入 → 终端会话的异步写线程（桥接循环只入队，永不阻塞在 write 上）。

    有界队列（条数 ``WRITER_QUEUE_MAX`` + 字节 ``WRITER_QUEUE_MAX_BYTES``）：
    前台程序不读输入/写线程被阻塞时，新输入继续入队；溢出时**丢弃最旧**条目、
    保留最新输入（Ctrl+C 等后续输入不会被旧的大块粘贴饿死，内存有上界）。
    单条消息允许超过字节上限（单条消息本身受 WS ``MAX_MESSAGE_BYTES`` 约束）。
    ``stop()`` 清空队列并等待写线程退出；当前阻塞的 ``session.write`` 由
    ``session.close()`` 解除（终止子进程/关闭伪控制台使写失败）。
    """

    def __init__(self, session: Any) -> None:
        self._session = session
        self._cond = threading.Condition()
        self._items: "collections.deque[Tuple[str, Any, int]]" = collections.deque()
        self._bytes = 0
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="ayane-term-writer", daemon=True
        )
        self._thread.start()

    def submit_write(self, data: bytes) -> None:
        self._submit("write", data, len(data))

    def _submit(self, kind: str, payload: Any, size: int) -> None:
        with self._cond:
            if self._closed:
                return
            while self._items and (
                len(self._items) >= WRITER_QUEUE_MAX
                or self._bytes + size > WRITER_QUEUE_MAX_BYTES
            ):
                _kind, _payload, dropped = self._items.popleft()
                self._bytes -= dropped
            self._items.append((kind, payload, size))
            self._bytes += size
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._items and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                kind, payload, size = self._items.popleft()
                self._bytes -= size
            try:
                if kind == "write":
                    self._session.write(payload)
                else:
                    self._session.resize(payload[0], payload[1])
            except Exception:  # noqa: BLE001 - 会话关闭/写失败：丢弃该条，继续服务后续输入
                continue

    def stop(self, timeout: float = 3.0) -> None:
        with self._cond:
            self._closed = True
            self._items.clear()
            self._bytes = 0
            self._cond.notify_all()
        thread = self._thread
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)


class _ResizeWorker:
    """``session.resize`` 的异步执行线程（latest-wins：只保留最新一次尺寸）。"""

    def __init__(self, session: Any) -> None:
        self._session = session
        self._cond = threading.Condition()
        self._pending: Optional[Tuple[int, int]] = None
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="ayane-term-resize", daemon=True
        )
        self._thread.start()

    def submit(self, cols: int, rows: int) -> None:
        with self._cond:
            if self._closed:
                return
            self._pending = (int(cols), int(rows))
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                cols, rows = self._pending  # type: ignore[misc]
                self._pending = None
            try:
                self._session.resize(cols, rows)
            except Exception:  # noqa: BLE001 - 尺寸调整失败不应影响会话
                continue

    def stop(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._closed = True
            self._pending = None
            self._cond.notify_all()
        thread = self._thread
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)


class _OutboundSender:
    """WS 出站帧的有界队列 + 发送线程（桥接循环只入队，永不阻塞在 sendall 上）。

    慢消费者策略：队列满（``OUT_QUEUE_MAX`` 帧）时入队失败，循环立即
    ``ws.abort()`` 断开连接；发送线程的阻塞 ``sendall`` 另有 ``SEND_TIMEOUT``
    兜底（由 ``WSConn(send_timeout=...)`` 设置），超时/失败时标记 ``failed``
    并中断 socket，主循环随之退出。
    """

    def __init__(self, ws: WSConn, max_queue: int = OUT_QUEUE_MAX) -> None:
        self.ws = ws
        self.queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue(maxsize=max_queue)
        self.failed = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="ayane-term-sender", daemon=True
        )
        self._thread.start()

    def send_binary(self, data: bytes) -> bool:
        return self._put("binary", data)

    def send_text(self, text: str) -> bool:
        return self._put("text", text)

    def send_json(self, obj: Any) -> bool:
        return self._put(
            "text", json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        )

    def send_pong(self, payload: bytes) -> bool:
        return self._put("pong", bytes(payload))

    def close(self, code: int = 1000) -> bool:
        return self._put("close", int(code))

    def _put(self, kind: str, payload: Any) -> bool:
        if self.failed.is_set() or self._done.is_set():
            return False
        try:
            self.queue.put_nowait((kind, payload))
            return True
        except queue.Full:
            return False

    def _run(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get()
                if kind == "binary":
                    self.ws.send_binary(payload)
                elif kind == "text":
                    self.ws.send_text(payload)
                elif kind == "pong":
                    self.ws.pong(payload)
                elif kind == "close":
                    self.ws.close(int(payload))
                    return
                else:  # "stop"
                    return
        except OSError:
            self.failed.set()
            self.ws.abort()
        except Exception:  # noqa: BLE001 - 发送线程异常同样按连接失败处理
            self.failed.set()
            self.ws.abort()
        finally:
            self._done.set()

    def finish(self, flush_timeout: float = 0.0) -> None:
        """收尾发送线程：先最多等 ``flush_timeout`` 让已入队的 exit/close 发出；
        否则中断阻塞中的发送并 join（有界，不无限挂起）。"""
        if flush_timeout > 0:
            self._done.wait(timeout=flush_timeout)
        if not self._done.is_set():
            try:
                self.queue.put_nowait(("stop", None))
            except queue.Full:
                pass
            self._done.wait(timeout=0.05)
        if not self._done.is_set():
            self.ws.abort()
        thread = self._thread
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)


def _handle_client_message(
    payload: bytes,
    writer: _SessionWriter,
    resizer: _ResizeWorker,
    out: _OutboundSender,
) -> bool:
    """处理客户端文本帧 JSON；返回 False 表示出站队列满（慢消费者，应断开）。"""
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return True
    if not isinstance(data, dict):
        return True
    kind = data.get("type")
    if kind == "in":
        text = data.get("data")
        if isinstance(text, str) and text:
            writer.submit_write(text.encode("utf-8"))
    elif kind == "resize":
        cols = _strict_dim(data.get("cols"))
        rows = _strict_dim(data.get("rows"))
        if cols is not None and rows is not None:
            cols, rows = clamp_size(cols, rows)
            resizer.submit(cols, rows)
    elif kind == "ping":
        return out.send_json({"type": "pong"})
    # 未知类型：忽略（向前兼容）
    return True


_NO_MESSAGE = object()


def run_terminal_loop(
    ws: WSConn,
    session: Any,
    *,
    idle_timeout: Optional[float] = IDLE_TIMEOUT,
    poll_interval: float = POLL_INTERVAL,
    max_reads: int = MAX_READS_PER_TICK,
) -> None:
    """驱动已建立的 WebSocket 与终端会话，直到会话结束/客户端关闭/空闲超时。

    线程模型（本循环线程永不做可能无限阻塞的 I/O）：
    - 会话输入写入（``session.write``）由 ``_SessionWriter`` 守护线程执行；
    - ``session.resize`` 由 ``_ResizeWorker`` 守护线程执行；
    - 所有 WS 出站帧（二进制输出 / 控制文本 / WS pong / close）经
      ``_OutboundSender`` 有界队列 + 守护线程发送；队列满即断开（慢消费者），
      发送线程的阻塞 sendall 另有 socket 发送超时兜底；
    - 循环线程只做：非阻塞 ``session.read(0)``、短超时 ``ws.recv``、入队与空闲检查。

    - 正常会话结束（``read() == b""``）：等待退出码，发送
      ``{"type":"exit","code":N}``，发送 close 1000；
    - 空闲超时：关闭会话，发送带 ``"reason":"idle"`` 的 exit 消息并 close 1000；
    - 客户端 close：回 close 帧后收尾；客户端断开：直接收尾；
    - 任何退出路径都会关闭会话并停止/join 所有桥接线程（有界等待）。
    """
    out = _OutboundSender(ws)
    writer = _SessionWriter(session)
    resizer = _ResizeWorker(session)
    last_input = time.monotonic()
    flush_timeout = 0.0
    try:
        while True:
            # 1) 非阻塞地排空会话输出 → 有界出站队列
            ended = False
            produced = False
            for _ in range(max(1, int(max_reads))):
                try:
                    chunk = session.read(0)
                except (OSError, ValueError):
                    chunk = b""
                if chunk is None:
                    break
                if not chunk:  # b"" = EOF
                    ended = True
                    break
                if not out.send_binary(chunk):
                    # 慢消费者：出站队列已满 → 立即中断连接
                    ws.abort()
                    return
                produced = True
            if out.failed.is_set():
                return
            if ended:
                code = _wait_exit_code(session, 1.5)
                if out.send_json({"type": "exit", "code": code}):
                    out.close(1000)
                    flush_timeout = FLUSH_TIMEOUT
                else:
                    ws.abort()
                return

            # 2) 读取客户端帧：本轮有新输出时只做非阻塞检查（输出高速流动时不
            #    被 poll_interval 拖慢），没有输出时才最多等 poll_interval。
            check_timeout = 0.0 if produced else poll_interval
            timed_out = False
            try:
                message = ws.recv(timeout=check_timeout)
            except TimeoutError:
                message = _NO_MESSAGE
                timed_out = True
            except WSProtocolError:
                # 协议错误：尽力异步回 close 1002 后收尾
                if out.close(1002):
                    flush_timeout = 0.5
                else:
                    ws.abort()
                return
            if message is None:
                # 对端断开 / EOF
                return
            if not timed_out:
                opcode, payload = message  # type: ignore[misc]
                last_input = time.monotonic()
                if opcode == OP_TEXT:
                    if not _handle_client_message(payload, writer, resizer, out):
                        ws.abort()
                        return
                elif opcode == OP_PING:
                    if not out.send_pong(payload):
                        ws.abort()
                        return
                elif opcode == OP_CLOSE:
                    code = (
                        int.from_bytes(payload[:2], "big")
                        if len(payload) >= 2
                        else 1000
                    )
                    if out.close(code):
                        flush_timeout = 1.0
                    else:
                        ws.abort()
                    return
                # 客户端二进制帧：协议约定输入走文本 JSON，忽略

            # 3) 空闲超时（无客户端输入）
            if idle_timeout is not None and (
                time.monotonic() - last_input
            ) >= idle_timeout:
                try:
                    session.close()
                except Exception:  # noqa: BLE001
                    pass
                code = _wait_exit_code(session, 0.5)
                if out.send_json(
                    {"type": "exit", "code": code, "reason": "idle"}
                ):
                    out.close(1000)
                    flush_timeout = FLUSH_TIMEOUT
                else:
                    ws.abort()
                return
    except WSProtocolError:
        return
    except (OSError, ValueError):
        return
    finally:
        # 先关闭会话（终止子进程/关闭伪控制台）以解除可能阻塞在 write 的写线程
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass
        out.finish(flush_timeout)
        writer.stop()
        resizer.stop()


# ---------------------------------------------------------------------------
# WebSocket 入口（由 httpd.Handler 的升级分支调用）
# ---------------------------------------------------------------------------


def _split_target(target: str) -> Tuple[str, Dict[str, str]]:
    raw = target or "/"
    if raw.startswith(("http://", "https://")):
        parts = urllib.parse.urlsplit(raw)
        path, query = parts.path or "/", parts.query
    else:
        path, _, query = raw.partition("?")
    pairs = urllib.parse.parse_qs(query, keep_blank_values=True)
    return path or "/", {
        key: (values[-1] if values else "") for key, values in pairs.items()
    }


def _respond_http_error(
    handler: Any, status: int, code: str, message: str
) -> None:
    """在 WebSocket 握手前写出手写 HTTP 错误响应（JSON 错误信封）。"""
    body = json.dumps(
        {"ok": False, "code": code, "message": message},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    reason = _HTTP_REASONS.get(status, "Error")
    raw = (
        f"HTTP/1.1 {int(status)} {reason}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body
    try:
        _write_raw(handler.wfile, raw)
    except OSError:
        pass
    try:
        handler.close_connection = True
    except Exception:  # noqa: BLE001
        pass


def _app_from_handler(handler: Any) -> Any:
    server = getattr(handler, "server", None)
    return getattr(server, "app", None)


def _client_ip(handler: Any) -> str:
    address = getattr(handler, "client_address", None)
    if isinstance(address, (tuple, list)) and address:
        return str(address[0])
    return ""


def _session_binding(app: Any, handler: Any) -> str:
    """从 WS 握手请求的 Cookie 中解析已登录用户名（绑定校验用）。"""
    if app is None:
        return ""
    headers = getattr(handler, "headers", None)
    raw_cookie = ""
    try:
        raw_cookie = str(headers.get("Cookie") or "") if headers is not None else ""
    except Exception:  # noqa: BLE001
        raw_cookie = ""
    if not raw_cookie:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw_cookie)
    except Exception:  # noqa: BLE001 - 畸形 Cookie 视为未登录
        return ""
    morsel = jar.get(COOKIE_NAME)
    if morsel is None:
        return ""
    try:
        session = app.auth.verify_cookie(morsel.value)
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(session, dict):
        return ""
    return str(session.get("u", "") or "")


def _spawn_error(app: Any, exc: BaseException) -> Tuple[str, str]:
    """把启动终端时的异常映射为 (错误码, 消息)。"""
    mapper = getattr(app, "error_mapper", None)
    if callable(mapper):
        try:
            mapped = mapper(exc)
        except Exception:  # noqa: BLE001
            mapped = None
        if mapped is not None:
            code = getattr(mapped, "code", None)
            if isinstance(code, str) and code:
                message = getattr(mapped, "message", "") or str(exc)
                return code, str(message)
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code, str(exc) or code
    return "err.internal", str(exc) or "failed to start terminal"


def _audit(app: Any, handler: Any, ok: bool, detail: str, user: str) -> None:
    audit = getattr(app, "audit", None)
    if audit is None:
        return
    try:
        audit.log(
            "terminal.open",
            target="terminal",
            ok=ok,
            detail=detail,
            user=user,
            ip=_client_ip(handler),
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响终端
        pass


def serve_terminal(handler: Any) -> None:
    """``/api/terminal/ws`` 的 WebSocket 入口（由 ``httpd`` 升级分支调用）。

    流程：解析 query（``token``/``cols``/``rows``）→ 校验升级请求头（畸形→
    HTTP 400，不消耗令牌）→ 校验一次性令牌与会话 Cookie 绑定（失败：握手前
    HTTP 401 JSON）→ 手写 101 握手 → 启动终端会话（失败：发送
    ``{"type":"error",...}`` 文本帧并关闭）→ 发送 ``{"type":"ready","mode":...}``
    → :func:`run_terminal_loop`。
    """
    app = _app_from_handler(handler)
    _path, query = _split_target(str(getattr(handler, "path", "/") or "/"))

    backend = getattr(app, "backend", None) if app is not None else None
    if backend is None:
        _respond_http_error(handler, 501, "err.unsupported", "terminal is not available")
        return

    # 先校验 WebSocket 升级头（不合法 → 400；此时不消耗令牌）；再校验令牌。
    if _upgrade_reason(handler.headers) is not None:
        ws_handshake(handler.rfile, handler.wfile, handler.headers)
        return

    binding = _session_binding(app, handler)
    store = getattr(app, "terminal_tokens", None)
    token = query.get("token", "")
    if store is None or not store.consume(token, binding):
        _respond_http_error(
            handler, 401, "err.unauthorized", "invalid or expired terminal token"
        )
        return

    if not ws_handshake(handler.rfile, handler.wfile, handler.headers):
        return

    cols, rows = clamp_size(query.get("cols", DEFAULT_COLS), query.get("rows", DEFAULT_ROWS))
    try:
        session = backend.spawn_terminal(cols, rows)
    except Exception as exc:  # noqa: BLE001 - 任何启动失败都以 WS error 消息返回
        code, message = _spawn_error(app, exc)
        _audit(app, handler, False, code, binding)
        ws = WSConn(handler.connection, is_server=True, send_timeout=SEND_TIMEOUT)
        try:
            ws.send_json({"type": "error", "code": code, "message": message})
            ws.close(1011)
        except OSError:
            pass
        return

    # auto_control=False：读循环不直接发送（自动 pong/close 回复改由发送线程队列
    # 异步发出）；send_timeout 给发送线程的阻塞 sendall 设上限。
    ws = WSConn(
        handler.connection,
        is_server=True,
        send_timeout=SEND_TIMEOUT,
        auto_control=False,
    )
    try:
        mode = str(getattr(session, "mode", "pipe") or "pipe")
        _audit(app, handler, True, f"mode={mode}", binding)
        ws.send_json({"type": "ready", "mode": mode})
        run_terminal_loop(ws, session)
    except (OSError, WSProtocolError, ValueError):
        pass
    finally:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "DEFAULT_COLS",
    "DEFAULT_ROWS",
    "FLUSH_TIMEOUT",
    "IDLE_TIMEOUT",
    "MAX_DIM",
    "MAX_FRAME_BYTES",
    "MAX_MESSAGE_BYTES",
    "MIN_DIM",
    "OP_BINARY",
    "OP_CLOSE",
    "OP_CONT",
    "OP_PING",
    "OP_PONG",
    "OP_TEXT",
    "OUT_QUEUE_MAX",
    "POLL_INTERVAL",
    "SEND_TIMEOUT",
    "TOKEN_TTL",
    "WRITER_QUEUE_MAX",
    "WRITER_QUEUE_MAX_BYTES",
    "TokenStore",
    "WSConn",
    "WSProtocolError",
    "clamp_size",
    "encode_frame",
    "run_terminal_loop",
    "serve_terminal",
    "ws_accept_key",
    "ws_handshake",
]
