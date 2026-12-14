"""A minimal WebSocket client (RFC 6455), enough for LG's remote API: text messages over ws:// or
wss://. The standard library has none, and the launcher keeps to the standard library."""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 4 * 1024 * 1024

OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WsError(Exception):
    """The connection failed, closed, or spoke something other than WebSocket."""


def accept_for(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def encode_frame(opcode: int, data: bytes, mask: bool) -> bytes:
    head = bytes([0x80 | opcode])
    n = len(data)
    bit = 0x80 if mask else 0
    if n < 126:
        head += bytes([bit | n])
    elif n < 1 << 16:
        head += bytes([bit | 126]) + struct.pack("!H", n)
    else:
        head += bytes([bit | 127]) + struct.pack("!Q", n)
    if not mask:
        return head + data
    key = os.urandom(4)
    return head + key + bytes(b ^ key[i & 3] for i, b in enumerate(data))


class _Reader:
    def __init__(self, sock: socket.socket, buffered: bytes = b""):
        self.sock, self.buf = sock, buffered

    def exactly(self, n: int) -> bytes:
        while len(self.buf) < n:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise
            except OSError as e:
                raise WsError(f"connection lost: {e}") from None
            if not chunk:
                raise WsError("the TV closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def read_frame(r: _Reader) -> tuple[bool, int, bytes]:
    """(fin, opcode, payload), unmasking a masked frame."""
    b0, b1 = r.exactly(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", r.exactly(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", r.exactly(8))[0]
    if n > MAX_MESSAGE:
        raise WsError(f"a {n}-byte frame is larger than any reply the launcher expects")
    key = r.exactly(4) if b1 & 0x80 else None
    data = r.exactly(n)
    if key:
        data = bytes(b ^ key[i & 3] for i, b in enumerate(data))
    return bool(b0 & 0x80), b0 & 0x0F, data


class WebSocket:
    def __init__(self, sock: socket.socket, buffered: bytes = b""):
        self.sock = sock
        self._r = _Reader(sock, buffered)

    @classmethod
    def connect(cls, host: str, port: int, secure: bool, timeout: float = 8) -> "WebSocket":
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise WsError(f"cannot connect to {host}:{port}: {e}") from None
        try:
            if secure:
                sock = _tls_context().wrap_socket(sock, server_hostname=host)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                          "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = sock.recv(4096)
                if not chunk or len(raw) > 16384:
                    raise WsError(f"{host}:{port} did not answer the WebSocket handshake")
                raw += chunk
            head, _, rest = raw.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            if len(lines[0].split()) < 2 or lines[0].split()[1] != "101":
                raise WsError(f"{host}:{port} refused the WebSocket upgrade: {lines[0][:80]}")
            headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
            if headers.get("sec-websocket-accept") != accept_for(key):
                raise WsError(f"{host}:{port} answered the handshake with the wrong accept key")
            return cls(sock, rest)
        except (OSError, ssl.SSLError, WsError) as e:
            sock.close()
            if isinstance(e, WsError):
                raise
            raise WsError(f"{'TLS' if secure else 'WebSocket'} handshake with {host}:{port} "
                          f"failed: {e}") from None

    def send_text(self, text: str) -> None:
        try:
            self.sock.sendall(encode_frame(OP_TEXT, text.encode(), mask=True))
        except OSError as e:
            raise WsError(f"connection lost: {e}") from None

    def recv_text(self, timeout: float) -> str:
        """The next text message; raises socket.timeout when none arrives in time."""
        self.sock.settimeout(timeout)
        parts: list[bytes] = []
        while True:
            fin, op, data = read_frame(self._r)
            if op == OP_PING:
                self.sock.sendall(encode_frame(OP_PONG, data, mask=True))
                continue
            if op == OP_PONG:
                continue
            if op == OP_CLOSE:
                code = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else None
                raise WsError(f"the TV closed the connection ({code}: "
                              f"{data[2:].decode('utf-8', 'replace')})")
            parts.append(data)
            if sum(map(len, parts)) > MAX_MESSAGE:
                raise WsError("message too large")
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.sendall(encode_frame(OP_CLOSE, struct.pack("!H", 1000), mask=True))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _tls_context() -> ssl.SSLContext:
    """The TV's certificate is self-signed (and old on webOS 4), so it is not verified: the same
    choice LG's own remote app and Home Assistant make. The client key still travels encrypted."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    return ctx
