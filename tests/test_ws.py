"""The stdlib WebSocket client against recorded bytes: no network."""
import socket
import struct
import unittest

from wallet_judge.discovery.ws import WebSocket, WsClosed, WsError

HANDSHAKE_OK = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n"


def frame(opcode, payload, fin=True, rsv=0, masked=False):
    b0 = (0x80 if fin else 0) | (rsv << 4) | opcode
    n = len(payload)
    if n < 126:
        head = bytes([b0, (0x80 if masked else 0) | n])
    elif n < 65536:
        head = bytes([b0, (0x80 if masked else 0) | 126]) + struct.pack(">H", n)
    else:
        head = bytes([b0, (0x80 if masked else 0) | 127]) + struct.pack(">Q", n)
    return head + (b"\0\0\0\0" + payload if masked else payload)


class FakeSock:
    """Feeds scripted bytes; records what the client sends; can time out or hang up on cue."""

    def __init__(self, chunks, close_after=False):
        self.chunks, self.close_after, self.sent, self.closed = list(chunks), close_after, [], False

    def sendall(self, b): self.sent.append(b)
    def settimeout(self, t): pass
    def close(self): self.closed = True

    def recv(self, n):
        if self.chunks:
            c = self.chunks.pop(0)
            if c == "timeout":
                raise socket.timeout()
            return c
        if self.close_after:
            return b""
        raise socket.timeout()


def client(*chunks, close_after=False):
    sock = FakeSock([HANDSHAKE_OK] + list(chunks), close_after=close_after)
    ws = WebSocket("h", socket_factory=lambda: sock)
    ws.connect()
    return ws, sock


class Frames(unittest.TestCase):
    def test_text_small_medium_large_lengths(self):
        small, med, big = b"x" * 10, b"y" * 300, b"z" * 70000
        ws, _ = client(frame(1, small), frame(1, med), frame(1, big))
        self.assertEqual(ws.recv_text(), small.decode())
        self.assertEqual(ws.recv_text(), med.decode())
        self.assertEqual(ws.recv_text(), big.decode())
        self.assertEqual(ws.frames_in, 3)

    def test_bytes_split_arbitrarily_across_recv_calls(self):
        f = frame(1, b"hello world")
        ws, _ = client(f[:1], f[1:3], f[3:])
        self.assertEqual(ws.recv_text(), "hello world")

    def test_fragmented_message_is_reassembled(self):
        ws, _ = client(frame(1, b"abc", fin=False), frame(0, b"def", fin=False), frame(0, b"ghi", fin=True))
        self.assertEqual(ws.recv_text(), "abcdefghi")

    def test_ping_gets_a_pong_and_is_transparent(self):
        ws, sock = client(frame(9, b"pp"), frame(1, b"data"))
        self.assertEqual(ws.recv_text(), "data")
        pong = [b for b in sock.sent if b[0] & 0x0F == 0xA]
        self.assertEqual(len(pong), 1)
        self.assertTrue(pong[0][1] & 0x80)         # client frames are masked

    def test_read_timeout_returns_none_not_error(self):
        ws, _ = client("timeout", frame(1, b"late"))
        self.assertIsNone(ws.recv_text())
        self.assertEqual(ws.recv_text(), "late")

    def test_bytes_after_handshake_headers_are_not_lost(self):
        sock = FakeSock([HANDSHAKE_OK + frame(1, b"early")])
        ws = WebSocket("h", socket_factory=lambda: sock); ws.connect()
        self.assertEqual(ws.recv_text(), "early")


class Malformed(unittest.TestCase):
    def assertMalformed(self, *chunks):
        ws, _ = client(*chunks)
        with self.assertRaises(WsError) as cm:
            ws.recv_text()
        self.assertIn("malformed", str(cm.exception))

    def test_reserved_bits(self): self.assertMalformed(frame(1, b"x", rsv=4))
    def test_masked_server_frame(self): self.assertMalformed(frame(1, b"x", masked=True))
    def test_unknown_opcode(self): self.assertMalformed(frame(3, b"x"))
    def test_continuation_without_start(self): self.assertMalformed(frame(0, b"x"))
    def test_new_message_inside_fragment(self): self.assertMalformed(frame(1, b"a", fin=False), frame(1, b"b"))
    def test_oversized_frame(self): self.assertMalformed(bytes([0x81, 127]) + struct.pack(">Q", 1 << 40))

    def test_invalid_utf8(self):
        ws, _ = client(frame(1, b"\xff\xfe"))
        with self.assertRaises(WsError):
            ws.recv_text()

    def test_handshake_refused(self):
        sock = FakeSock([b"HTTP/1.1 403 Forbidden\r\n\r\n"])
        with self.assertRaises(WsError):
            WebSocket("h", socket_factory=lambda: sock).connect()


class Disconnects(unittest.TestCase):
    def test_close_frame_raises_closed(self):
        ws, _ = client(frame(8, b""))
        with self.assertRaises(WsClosed):
            ws.recv_text()

    def test_peer_hangup_raises_closed(self):
        ws, _ = client(close_after=True)
        with self.assertRaises(WsClosed):
            ws.recv_text()

    def test_close_sends_close_frame_and_releases_socket(self):
        ws, sock = client()
        ws.close()
        self.assertTrue(sock.closed)
        self.assertEqual(sock.sent[-1][0] & 0x0F, 0x8)
        self.assertIsNone(ws.sock)

    def test_send_json_is_masked_text(self):
        ws, sock = client()
        ws.send_json({"method": "subscribe"})
        f = sock.sent[-1]
        self.assertEqual(f[0], 0x81); self.assertTrue(f[1] & 0x80)
