"""A small RFC 6455 WebSocket client on the standard library.

Just enough for one long-lived subscription connection: handshake, masked text frames out, text frames
in (including fragmented and 16/64-bit length frames), ping -> pong, close. The socket factory is
injectable so the parser and reconnect logic are tested on recorded bytes with no network.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
from typing import Callable, Optional

OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_FRAME = 16 * 1024 * 1024


class WsError(Exception):
    """The connection is no longer usable: handshake failed, peer closed, malformed frame, socket error."""


class WsClosed(WsError):
    pass


def tls_socket_factory(host: str, port: int = 443, timeout: float = 10.0) -> Callable[[], socket.socket]:
    def make():
        raw = socket.create_connection((host, port), timeout=timeout)
        return ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    return make


class WebSocket:
    def __init__(self, host: str, path: str = "/ws", socket_factory: Optional[Callable[[], socket.socket]] = None,
                 read_timeout: float = 5.0):
        self.host, self.path = host, path
        self._factory = socket_factory or tls_socket_factory(host)
        self.read_timeout = read_timeout
        self.sock: Optional[socket.socket] = None
        self._buf = b""
        self._fragments: list[bytes] = []
        self.frames_in = 0

    # ---- lifecycle -----------------------------------------------------------------------------
    def connect(self) -> None:
        self.sock = self._factory()
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode()
        self.sock.sendall(req)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WsError("connection closed during handshake")
            head += chunk
            if len(head) > 65536:
                raise WsError("oversized handshake response")
        status, _, rest = head.partition(b"\r\n\r\n")
        status_line = status.split(b"\r\n")[0]
        if b" 101 " not in status_line:
            raise WsError(f"handshake refused: {status_line[:80]!r}")
        self._buf = rest           # bytes after the headers already belong to the frame stream
        self._fragments = []
        self.sock.settimeout(self.read_timeout)

    def close(self) -> None:
        if self.sock is not None:
            try:
                self._send_frame(OP_CLOSE, b"")
            except Exception:  # noqa: BLE001
                pass
            try:
                self.sock.close()
            except Exception:  # noqa: BLE001
                pass
            self.sock = None

    # ---- sending -------------------------------------------------------------------------------
    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.sock is None:
            raise WsError("not connected")
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            head = bytes([0x80 | opcode, 0x80 | n])
        elif n < 65536:
            head = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", n)
        else:
            head = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self.sock.sendall(head + mask + masked)
        except OSError as e:
            raise WsError(f"send failed: {e}") from e

    def send_json(self, obj: dict) -> None:
        self._send_frame(OP_TEXT, json.dumps(obj).encode())

    # ---- receiving -----------------------------------------------------------------------------
    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise
            except OSError as e:
                raise WsError(f"recv failed: {e}") from e
            if not chunk:
                raise WsClosed("peer closed the connection")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv_text(self) -> Optional[str]:
        """Next complete text message, or None on a read timeout (so callers can check deadlines).
        Handles pings and fragmentation internally; raises WsError on anything malformed."""
        while True:
            try:
                b0, b1 = self._recv_exact(2)
            except socket.timeout:
                return None
            fin, opcode, masked, ln = bool(b0 & 0x80), b0 & 0x0F, bool(b1 & 0x80), b1 & 0x7F
            if b0 & 0x70:
                raise WsError("reserved bits set: malformed frame")
            if masked:
                raise WsError("server frames must not be masked: malformed frame")
            if ln == 126:
                ln = struct.unpack(">H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_exact(8))[0]
            if ln > MAX_FRAME:
                raise WsError(f"frame of {ln} bytes exceeds the {MAX_FRAME} limit: malformed frame")
            payload = self._recv_exact(ln)
            self.frames_in += 1
            if opcode == OP_PING:
                self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                raise WsClosed("close frame from peer")
            if opcode in (OP_TEXT, OP_BIN):
                if self._fragments:
                    raise WsError("new message started inside a fragmented one: malformed frame")
                if fin:
                    return self._decode(payload)
                self._fragments = [payload]
                continue
            if opcode == OP_CONT:
                if not self._fragments:
                    raise WsError("continuation frame with no message in progress: malformed frame")
                self._fragments.append(payload)
                if fin:
                    data, self._fragments = b"".join(self._fragments), []
                    return self._decode(data)
                continue
            raise WsError(f"unknown opcode {opcode}: malformed frame")

    @staticmethod
    def _decode(payload: bytes) -> str:
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as e:
            raise WsError(f"invalid UTF-8 in text frame: {e}") from e
