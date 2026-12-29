# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tests for tina4_python.websocket
#
# Every WebSocketConnection here sits on a REAL loopback TCP connection (the
# `connections` fixture in conftest.py): a real listening socket on 127.0.0.1
# and a real client socket connected to it. Frames are written by one end and
# read by _read_frame on the other, so they cross the kernel; the peer address
# is the one the kernel reports. (A hand-built transport object used to stand
# in for the socket here, and frames were pushed into a bare StreamReader with
# feed_data, so no byte ever went over a socket.) The build_frame, accept-key,
# header-parsing, constant and route-registration tests are pure functions and
# need no socket.
import asyncio
import os
import struct
import time

import pytest
from tina4_python.websocket import (
    compute_accept_key, _parse_http_headers as parse_http_headers, build_frame, _read_frame as read_frame,
    WebSocketConnection, WebSocketManager, WebSocketServer,
    OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG, OP_CONTINUATION,
    CLOSE_NORMAL, CLOSE_GOING_AWAY, CLOSE_PROTOCOL_ERROR, MAGIC_STRING,
)


# ── Real-socket helpers ───────────────────────────────────────


async def _read_over_socket(connections, frame: bytes, **kwargs):
    """Write `frame` from a real client socket; read it on the server end."""
    ends = await connections.pair()
    await ends.peer.send(frame)
    return await asyncio.wait_for(read_frame(ends.reader, **kwargs), 5)


def _client_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    """A masked frame, as a browser sends it (RFC 6455 section 5.3)."""
    mask_key = os.urandom(4)
    head = bytearray([(0x80 if fin else 0) | opcode])
    length = len(payload)
    if length < 126:
        head.append(0x80 | length)
    elif length < 65536:
        head.append(0x80 | 126)
        head.extend(struct.pack(">H", length))
    else:
        head.append(0x80 | 127)
        head.extend(struct.pack(">Q", length))
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(head) + mask_key + masked


async def _bare_connection(connections):
    """A WebSocketConnection built with only the reader and writer, so every
    other argument takes its default."""
    ends = await connections.pair()
    return WebSocketConnection(ends.reader, ends.writer)


# ── Unit Tests ────────────────────────────────────────────────


class TestAcceptKey:
    def test_rfc_example(self):
        # RFC 6455 Section 4.2.2 example
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        expected = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
        assert compute_accept_key(key) == expected

    def test_deterministic(self):
        key = "abc123"
        assert compute_accept_key(key) == compute_accept_key(key)


class TestParseHeaders:
    def test_upgrade_request(self):
        raw = (
            b"GET /ws/chat HTTP/1.1\r\n"
            b"Host: example.com\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n"
            b"\r\n"
        )
        headers = parse_http_headers(raw)
        assert headers["_method"] == "GET"
        assert headers["_path"] == "/ws/chat"
        assert headers["upgrade"] == "websocket"
        assert headers["sec-websocket-key"] == "dGhlIHNhbXBsZSBub25jZQ=="
        assert headers["sec-websocket-version"] == "13"


class TestBuildFrame:
    def test_text_frame(self):
        payload = b"Hello"
        frame = build_frame(OP_TEXT, payload)
        assert frame[0] == 0x81  # FIN + TEXT
        assert frame[1] == 5    # payload length
        assert frame[2:] == b"Hello"

    def test_empty_frame(self):
        frame = build_frame(OP_TEXT, b"")
        assert frame[0] == 0x81
        assert frame[1] == 0

    def test_medium_frame(self):
        payload = b"x" * 200
        frame = build_frame(OP_TEXT, payload)
        assert frame[1] == 126  # Extended 16-bit length
        length = struct.unpack(">H", frame[2:4])[0]
        assert length == 200

    def test_large_frame(self):
        payload = b"x" * 70000
        frame = build_frame(OP_BINARY, payload)
        assert frame[1] == 127  # Extended 64-bit length
        length = struct.unpack(">Q", frame[2:10])[0]
        assert length == 70000

    def test_non_fin_frame(self):
        frame = build_frame(OP_TEXT, b"part", fin=False)
        assert frame[0] & 0x80 == 0  # FIN bit not set

    def test_close_frame(self):
        payload = struct.pack(">H", CLOSE_NORMAL) + b"bye"
        frame = build_frame(OP_CLOSE, payload)
        assert frame[0] == 0x88  # FIN + CLOSE

    def test_ping_frame(self):
        frame = build_frame(OP_PING, b"")
        assert frame[0] == 0x89  # FIN + PING

    def test_pong_frame(self):
        frame = build_frame(OP_PONG, b"")
        assert frame[0] == 0x8A  # FIN + PONG


class TestReadFrame:
    async def test_unmasked_text(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_TEXT, b"Hello"))
        assert fin is True
        assert opcode == OP_TEXT
        assert data == b"Hello"

    async def test_masked_text(self, connections):
        # Build a masked frame manually (client→server)
        payload = b"Hello"
        mask_key = b"\x37\xfa\x21\x3d"
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        frame = bytearray()
        frame.append(0x81)  # FIN + TEXT
        frame.append(0x80 | len(payload))  # MASK bit + length
        frame.extend(mask_key)
        frame.extend(masked)

        fin, opcode, data = await _read_over_socket(connections, bytes(frame))
        assert fin is True
        assert opcode == OP_TEXT
        assert data == b"Hello"

    async def test_oversized_frame_rejected(self, connections):
        with pytest.raises(ConnectionError, match="payload of 100 bytes is past the 50-byte limit"):
            await _read_over_socket(connections, build_frame(OP_TEXT, b"x" * 100), max_size=50)


# ── Connection Manager ───────────────────────────────────────


class TestWebSocketManager:
    async def test_add_remove(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open(path="/chat")
        mgr.add(ws)
        assert mgr.count() == 1
        assert mgr.count_by_path("/chat") == 1
        mgr.remove(ws)
        assert mgr.count() == 0

    async def test_get_by_path(self, connections):
        mgr = WebSocketManager()
        ws1 = await connections.open(path="/chat")
        ws2 = await connections.open(path="/chat")
        ws3 = await connections.open(path="/live")
        mgr.add(ws1)
        mgr.add(ws2)
        mgr.add(ws3)
        assert len(mgr.get_by_path("/chat")) == 2
        assert len(mgr.get_by_path("/live")) == 1
        assert len(mgr.get_by_path("/other")) == 0

    async def test_get_by_id(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        assert mgr.get(ws.id) is ws
        assert mgr.get("nonexistent") is None

    async def test_paths_independent(self, connections):
        mgr = WebSocketManager()
        ws1 = await connections.open(path="/a")
        ws2 = await connections.open(path="/b")
        mgr.add(ws1)
        mgr.add(ws2)
        assert mgr.count() == 2
        assert mgr.count_by_path("/a") == 1
        assert mgr.count_by_path("/b") == 1

    async def test_remove_cleans_path(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open(path="/chat")
        mgr.add(ws)
        mgr.remove(ws)
        assert "/chat" not in mgr._paths


class TestWebSocketConnectionProperties:
    async def test_connection_id_unique(self, connections):
        # The client socket is bound to 127.0.0.2 while the server listens on
        # 127.0.0.1, so ip can only be right if it reads the PEER's address.
        ws1 = await connections.open(path="/test", headers={"x-custom": "1"},
                                     params={"room": "lobby"}, client_host="127.0.0.2")
        ws2 = await connections.open(path="/test")
        assert ws1.id != ws2.id
        assert ws1.path == "/test"
        assert ws1.headers == {"x-custom": "1"}
        assert ws1.params == {"room": "lobby"}
        assert ws1.ip == "127.0.0.2"
        assert ws2.ip == "127.0.0.1"

    async def test_closed_default(self, connections):
        ws = await _bare_connection(connections)
        assert ws.closed is False


class TestWebSocketServer:
    def test_route_registration(self):
        server = WebSocketServer()

        @server.route("/ws/chat")
        async def chat(ws):
            pass

        assert "/ws/chat" in server._handlers
        assert "handler" in server._handlers["/ws/chat"]

    def test_on_connect_registration(self):
        server = WebSocketServer()

        @server.on_connect("/ws/chat")
        async def connected(ws):
            pass

        assert "/ws/chat" in server._handlers
        assert "on_connect" in server._handlers["/ws/chat"]

    def test_on_disconnect_registration(self):
        server = WebSocketServer()

        @server.on_disconnect("/ws/chat")
        async def disconnected(ws):
            pass

        assert "on_disconnect" in server._handlers["/ws/chat"]


# ── Additional Tests: Accept Key ──────────────────────────────


class TestAcceptKeyExtra:
    def test_different_keys_produce_different_accepts(self):
        key1 = "dGhlIHNhbXBsZSBub25jZQ=="
        key2 = "x3JJHMbDL1EzLkh9GBhXDw=="
        assert compute_accept_key(key1) != compute_accept_key(key2)

    def test_produces_nonempty_base64(self):
        result = compute_accept_key("x3JJHMbDL1EzLkh9GBhXDw==")
        assert len(result) > 0
        assert result.endswith("=")

    def test_empty_key(self):
        result = compute_accept_key("")
        assert len(result) > 0

    def test_magic_string_value(self):
        assert MAGIC_STRING == "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ── Additional Tests: Header Parsing ─────────────────────────


class TestParseHeadersExtra:
    def test_host_header(self):
        raw = (
            b"GET /ws HTTP/1.1\r\n"
            b"Host: localhost:8080\r\n"
            b"\r\n"
        )
        headers = parse_http_headers(raw)
        assert headers["host"] == "localhost:8080"

    def test_missing_path(self):
        raw = b"\r\n"
        headers = parse_http_headers(raw)
        assert "_method" not in headers or "_path" not in headers

    def test_case_insensitive_keys(self):
        raw = (
            b"GET / HTTP/1.1\r\n"
            b"Content-Type: application/json\r\n"
            b"\r\n"
        )
        headers = parse_http_headers(raw)
        assert headers["content-type"] == "application/json"


# ── Additional Tests: Build Frame ────────────────────────────


class TestBuildFrameExtra:
    def test_binary_frame_opcode(self):
        frame = build_frame(OP_BINARY, b"\x00\x01\x02\x03")
        assert frame[0] & 0x0F == OP_BINARY

    def test_continuation_frame_opcode(self):
        frame = build_frame(OP_CONTINUATION, b"continuation")
        assert frame[0] & 0x0F == OP_CONTINUATION

    def test_non_fin_with_correct_payload(self):
        frame = build_frame(OP_TEXT, b"partial", fin=False)
        assert frame[0] & 0x80 == 0  # FIN not set
        assert frame[2:] == b"partial"

    def test_fin_frame_has_fin_set(self):
        frame = build_frame(OP_TEXT, b"complete", fin=True)
        assert frame[0] & 0x80 == 0x80

    def test_boundary_125_bytes_small_encoding(self):
        payload = b"x" * 125
        frame = build_frame(OP_TEXT, payload)
        assert frame[1] == 125

    def test_boundary_126_bytes_extended_encoding(self):
        payload = b"x" * 126
        frame = build_frame(OP_TEXT, payload)
        assert frame[1] == 126

    def test_boundary_65535_uses_16bit(self):
        payload = b"x" * 65535
        frame = build_frame(OP_TEXT, payload)
        assert frame[1] == 126

    def test_boundary_65536_uses_64bit(self):
        payload = b"x" * 65536
        frame = build_frame(OP_TEXT, payload)
        assert frame[1] == 127

    def test_ping_with_data(self):
        frame = build_frame(OP_PING, b"ping-payload")
        assert frame[0] == 0x89
        assert frame[2:] == b"ping-payload"

    def test_pong_with_data(self):
        frame = build_frame(OP_PONG, b"pong-data")
        assert frame[0] == 0x8A
        assert frame[2:] == b"pong-data"

    def test_close_with_reason(self):
        reason = "Server shutting down"
        payload = struct.pack(">H", 1001) + reason.encode("utf-8")
        frame = build_frame(OP_CLOSE, payload)
        assert frame[0] == 0x88
        # Verify close code in frame payload
        assert struct.unpack(">H", frame[2:4])[0] == 1001
        assert frame[4:].decode("utf-8") == reason


# ── Additional Tests: Read Frame ─────────────────────────────


class TestReadFrameExtra:
    async def test_round_trip_empty(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_TEXT, b""))
        assert fin is True
        assert opcode == OP_TEXT
        assert data == b""

    async def test_round_trip_single_char(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_TEXT, b"a"))
        assert data == b"a"

    async def test_round_trip_unicode(self, connections):
        payload = "Unicode: \u00e9\u00e8\u00ea".encode("utf-8")
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_TEXT, payload))
        assert data.decode("utf-8") == "Unicode: \u00e9\u00e8\u00ea"

    async def test_round_trip_medium_payload(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_TEXT, b"B" * 200))
        assert len(data) == 200
        assert data[0] == 0x42
        assert data[199] == 0x42
        assert fin is True
        assert opcode == OP_TEXT

    async def test_round_trip_large_payload(self, connections):
        # 64-bit length: larger than one socket read, so the payload arrives in
        # several segments and readexactly has to reassemble it.
        payload = os.urandom(70000)
        _fin, opcode, data = await _read_over_socket(connections, build_frame(OP_BINARY, payload))
        assert opcode == OP_BINARY
        assert data == payload

    async def test_round_trip_binary(self, connections):
        payload = bytes(range(256))
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_BINARY, payload))
        assert opcode == OP_BINARY
        assert data == payload

    async def test_close_frame_round_trip(self, connections):
        close_payload = struct.pack(">H", CLOSE_NORMAL)
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_CLOSE, close_payload))
        assert opcode == OP_CLOSE
        assert struct.unpack(">H", data[:2])[0] == 1000

    async def test_close_with_reason_round_trip(self, connections):
        reason = "Server shutting down"
        close_payload = struct.pack(">H", 1001) + reason.encode("utf-8")
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_CLOSE, close_payload))
        assert opcode == OP_CLOSE
        assert struct.unpack(">H", data[:2])[0] == 1001
        assert data[2:].decode("utf-8") == reason

    async def test_ping_round_trip(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_PING, b"ping-payload"))
        assert opcode == OP_PING
        assert data == b"ping-payload"

    async def test_pong_round_trip(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_PONG, b"pong-data"))
        assert opcode == OP_PONG
        assert data == b"pong-data"

    async def test_non_fin_frame_read(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_TEXT, b"partial", fin=False))
        assert fin is False
        assert data == b"partial"

    async def test_empty_ping_round_trip(self, connections):
        fin, opcode, data = await _read_over_socket(connections, build_frame(OP_PING, b""))
        assert opcode == OP_PING
        assert data == b""


# ── Additional Tests: Constants ──────────────────────────────


class TestConstants:
    def test_op_text(self):
        assert OP_TEXT == 0x1

    def test_op_binary(self):
        assert OP_BINARY == 0x2

    def test_op_close(self):
        assert OP_CLOSE == 0x8

    def test_op_ping(self):
        assert OP_PING == 0x9

    def test_op_pong(self):
        assert OP_PONG == 0xA

    def test_close_normal(self):
        assert CLOSE_NORMAL == 1000

    def test_close_protocol_error(self):
        assert CLOSE_PROTOCOL_ERROR == 1002

    def test_close_going_away(self):
        assert CLOSE_GOING_AWAY == 1001

    def test_close_unsupported(self):
        from tina4_python.websocket import CLOSE_UNSUPPORTED
        assert CLOSE_UNSUPPORTED == 1003

    def test_close_too_large(self):
        from tina4_python.websocket import CLOSE_TOO_LARGE
        assert CLOSE_TOO_LARGE == 1009

    def test_op_continuation(self):
        assert OP_CONTINUATION == 0x0


# ── Additional Tests: Close Codes ────────────────────────────


class TestCloseCodes:
    async def test_close_1000_round_trip(self, connections):
        frame = build_frame(OP_CLOSE, struct.pack(">H", 1000))
        _, _, data = await _read_over_socket(connections, frame)
        assert struct.unpack(">H", data[:2])[0] == 1000

    async def test_close_1001_round_trip(self, connections):
        frame = build_frame(OP_CLOSE, struct.pack(">H", 1001))
        _, _, data = await _read_over_socket(connections, frame)
        assert struct.unpack(">H", data[:2])[0] == 1001

    async def test_close_1002_round_trip(self, connections):
        frame = build_frame(OP_CLOSE, struct.pack(">H", 1002))
        _, _, data = await _read_over_socket(connections, frame)
        assert struct.unpack(">H", data[:2])[0] == 1002

    async def test_close_sends_normal_code_by_default(self, connections):
        ws = await connections.open()
        await ws.close()
        assert ws.closed is True
        _fin, opcode, payload = await ws.peer.frame()
        assert opcode == OP_CLOSE
        assert struct.unpack(">H", payload[:2])[0] == CLOSE_NORMAL
        assert payload[2:] == b""
        # close() also shut the socket: the client reads end-of-stream.
        assert await asyncio.wait_for(ws.peer.reader.read(1), 5) == b""

    async def test_close_sends_given_code_and_reason(self, connections):
        ws = await connections.open()
        await ws.close(CLOSE_GOING_AWAY, "server restarting")
        _fin, opcode, payload = await ws.peer.frame()
        assert opcode == OP_CLOSE
        assert struct.unpack(">H", payload[:2])[0] == CLOSE_GOING_AWAY
        assert payload[2:] == b"server restarting"


# ── Additional Tests: WebSocket Connection ───────────────────


class TestWebSocketConnectionExtra:
    async def test_default_path(self, connections):
        ws = await _bare_connection(connections)
        assert ws.path == "/"

    async def test_default_headers(self, connections):
        ws = await _bare_connection(connections)
        assert ws.headers == {}

    async def test_default_params(self, connections):
        ws = await _bare_connection(connections)
        assert ws.params == {}

    async def test_connected_at_set(self, connections):
        before = time.time()
        ws = await _bare_connection(connections)
        assert ws.connected_at >= before
        assert ws.connected_at <= time.time()

    async def test_on_message_handler(self, connections):
        ws = await connections.open()
        handler = lambda msg: None
        ws.on_message(handler)
        assert ws._on_message is handler

    async def test_on_close_handler(self, connections):
        ws = await connections.open()
        handler = lambda: None
        ws.on_close(handler)
        assert ws._on_close is handler

    async def test_on_error_handler(self, connections):
        ws = await connections.open()
        handler = lambda err: None
        ws.on_error(handler)
        assert ws._on_error is handler

    async def test_manager_set_on_add(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open(path="/test")
        mgr.add(ws)
        assert ws._manager is mgr

    async def test_frame_loop_over_real_socket(self, connections):
        """The connection's own frame loop, fed by a real client: masked
        fragments join into one message, a ping is answered with a pong
        carrying the same bytes, and a client close is echoed and ends the
        loop with on_close called."""
        ws = await connections.open()
        received, closed = [], []
        ws.on_message(received.append)
        ws.on_close(lambda: closed.append(True))
        loop_task = asyncio.create_task(ws._run())

        await ws.peer.send(_client_frame(OP_TEXT, b"Hel", fin=False))
        await ws.peer.send(_client_frame(OP_CONTINUATION, b"lo, ", fin=False))
        await ws.peer.send(_client_frame(OP_CONTINUATION, b"world", fin=True))
        await ws.peer.send(_client_frame(OP_PING, b"are you there"))
        _fin, opcode, payload = await ws.peer.frame()
        assert opcode == OP_PONG
        assert payload == b"are you there"
        assert received == ["Hello, world"]

        await ws.peer.send(_client_frame(OP_CLOSE, struct.pack(">H", CLOSE_NORMAL)))
        _fin, opcode, payload = await ws.peer.frame()
        assert opcode == OP_CLOSE
        assert struct.unpack(">H", payload[:2])[0] == CLOSE_NORMAL
        await asyncio.wait_for(loop_task, 5)
        assert ws.closed is True
        assert closed == [True]


# ── Additional Tests: WebSocket Manager ──────────────────────


class TestWebSocketManagerExtra:
    async def test_remove_nonexistent(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.remove(ws)  # Should not raise
        assert mgr.count() == 0

    def test_count_by_path_empty(self):
        mgr = WebSocketManager()
        assert mgr.count_by_path("/nowhere") == 0

    def test_get_by_path_empty(self):
        mgr = WebSocketManager()
        assert mgr.get_by_path("/nowhere") == []

    async def test_multiple_paths_multiple_connections(self, connections):
        mgr = WebSocketManager()
        for _ in range(3):
            mgr.add(await connections.open(path="/chat"))
        for _ in range(2):
            mgr.add(await connections.open(path="/live"))
        assert mgr.count() == 5
        assert mgr.count_by_path("/chat") == 3
        assert mgr.count_by_path("/live") == 2


# ── Additional Tests: WebSocket Server ───────────────────────


class TestWebSocketServerExtra:
    def test_default_host_port(self):
        server = WebSocketServer()
        assert server.host == "0.0.0.0"
        assert server.port == 7146

    def test_custom_host_port(self):
        server = WebSocketServer(host="127.0.0.1", port=9000)
        assert server.host == "127.0.0.1"
        assert server.port == 9000

    def test_initial_manager_empty(self):
        server = WebSocketServer()
        assert server.manager.count() == 0

    def test_route_returns_handler(self):
        server = WebSocketServer()

        @server.route("/ws/test")
        async def handler(ws):
            pass

        assert handler is not None

    def test_on_connect_creates_path_entry(self):
        server = WebSocketServer()

        @server.on_connect("/ws/new")
        async def on_connect(ws):
            pass

        assert "/ws/new" in server._handlers

    def test_multiple_routes(self):
        server = WebSocketServer()

        @server.route("/ws/a")
        async def handler_a(ws):
            pass

        @server.route("/ws/b")
        async def handler_b(ws):
            pass

        assert "/ws/a" in server._handlers
        assert "/ws/b" in server._handlers

    def test_on_disconnect_without_prior_route(self):
        server = WebSocketServer()

        @server.on_disconnect("/ws/orphan")
        async def on_disconnect(ws):
            pass

        assert "/ws/orphan" in server._handlers
        assert "on_disconnect" in server._handlers["/ws/orphan"]


# ── Rooms / Namespaces ────────────────────────────────────────


class TestWebSocketRooms:
    """Tests for named room (namespace) support on WebSocketConnection and WebSocketManager."""

    # ── Connection-level rooms ─────────────────────────────────

    async def test_rooms_empty_initially(self, connections):
        ws = await connections.open()
        assert len(ws.rooms) == 0

    async def test_join_room_adds_to_rooms_set(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        assert "chat" in ws.rooms

    async def test_leave_room_removes_from_rooms_set(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        ws.leave_room("chat")
        assert "chat" not in ws.rooms

    async def test_join_room_idempotent(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        ws.join_room("chat")
        assert mgr.room_count("chat") == 1

    async def test_leave_room_nonmember_is_no_op(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.leave_room("nonexistent")  # must not raise

    async def test_connection_in_multiple_rooms(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        ws.join_room("lobby")
        assert "chat" in ws.rooms
        assert "lobby" in ws.rooms

    # ── Manager-level rooms ────────────────────────────────────

    def test_room_count_zero_for_unknown_room(self):
        mgr = WebSocketManager()
        assert mgr.room_count("ghost") == 0

    async def test_room_count_reflects_members(self, connections):
        mgr = WebSocketManager()
        ws1 = await connections.open()
        ws2 = await connections.open()
        mgr.add(ws1)
        mgr.add(ws2)
        ws1.join_room("chat")
        ws2.join_room("chat")
        assert mgr.room_count("chat") == 2

    async def test_room_count_decreases_on_leave(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        ws.leave_room("chat")
        assert mgr.room_count("chat") == 0

    async def test_get_room_connections_returns_members(self, connections):
        mgr = WebSocketManager()
        ws1 = await connections.open()
        ws2 = await connections.open()
        ws3 = await connections.open()
        mgr.add(ws1)
        mgr.add(ws2)
        mgr.add(ws3)
        ws1.join_room("chat")
        ws2.join_room("chat")
        conns = mgr.get_room_connections("chat")
        assert ws1 in conns
        assert ws2 in conns
        assert ws3 not in conns

    def test_get_room_connections_empty_for_unknown_room(self):
        mgr = WebSocketManager()
        assert mgr.get_room_connections("ghost") == []

    async def test_remove_connection_clears_all_rooms(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        ws.join_room("lobby")
        mgr.remove(ws)
        assert mgr.room_count("chat") == 0
        assert mgr.room_count("lobby") == 0

    async def test_room_empty_after_last_member_leaves(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("temp")
        ws.leave_room("temp")
        assert mgr.get_room_connections("temp") == []

    async def test_multiple_connections_in_different_rooms(self, connections):
        mgr = WebSocketManager()
        ws1 = await connections.open()
        ws2 = await connections.open()
        mgr.add(ws1)
        mgr.add(ws2)
        ws1.join_room("alpha")
        ws2.join_room("beta")
        assert mgr.room_count("alpha") == 1
        assert mgr.room_count("beta") == 1
        assert ws1 not in mgr.get_room_connections("beta")
        assert ws2 not in mgr.get_room_connections("alpha")

    async def test_connection_leaves_one_room_stays_in_others(self, connections):
        mgr = WebSocketManager()
        ws = await connections.open()
        mgr.add(ws)
        ws.join_room("chat")
        ws.join_room("lobby")
        ws.leave_room("chat")
        assert "chat" not in ws.rooms
        assert "lobby" in ws.rooms
        assert mgr.room_count("chat") == 0
        assert mgr.room_count("lobby") == 1


class TestWebSocketParityGaps:
    """Parity additions: get_client_rooms() and route(handler=) overload."""

    async def test_get_client_rooms_returns_room_names(self, connections):
        mgr = WebSocketManager()
        ws1 = await connections.open()
        ws2 = await connections.open()
        mgr.add(ws1)
        mgr.add(ws2)
        ws1.join_room("alpha")
        ws1.join_room("beta")
        ws2.join_room("beta")

        rooms1 = mgr.get_client_rooms(ws1.id)
        rooms2 = mgr.get_client_rooms(ws2.id)
        rooms_missing = mgr.get_client_rooms("nonexistent-id")

        assert sorted(rooms1) == ["alpha", "beta"]
        assert rooms2 == ["beta"]
        assert rooms_missing == []

    def test_route_accepts_optional_handler(self):
        server = WebSocketServer()

        async def my_handler(ws):
            pass

        # Direct registration (non-decorator form)
        result = server.route("/ws/direct", my_handler)

        assert "/ws/direct" in server._handlers
        assert server._handlers["/ws/direct"]["handler"] is my_handler
        # Returns the handler itself for fluent use
        assert result is my_handler
