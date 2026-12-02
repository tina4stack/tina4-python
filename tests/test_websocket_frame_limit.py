# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# TINA4_WS_MAX_FRAME_SIZE, the same setting, default (1 MiB) and behaviour in all
# four frameworks. A frame whose declared payload length is past the limit, or a
# 64-bit length with the most significant bit set (RFC 6455 section 5.2), is
# refused on the frame HEADER before the payload is read: a warning is logged
# ("WebSocket connection closed: ..."), that connection is closed and the server
# keeps serving.
#
# NO DOUBLES: real servers on real loopback TCP sockets, on both server paths
# where Tina4 parses frames - the built-in server (a real child process, its log
# read from the file it writes) and the standalone WebSocketServer. (Under an
# ASGI server, uvicorn/hypercorn parse the frames, not Tina4.)
import asyncio
import base64
import os
import struct

import pytest

from conftest import boot_child_server, read_child_log
from tina4_python.websocket import (
    DEFAULT_MAX_FRAME_SIZE, WebSocketServer, _read_frame, max_frame_size,
)

MIB = 1048576


def client_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """A masked client frame (a client must mask), in the shortest length form."""
    n = len(payload)
    if n < 126:
        head = bytes([0x80 | opcode, 0x80 | n])
    elif n < 65536:
        head = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", n)
    mask = os.urandom(4)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def header64(length: int) -> bytes:
    """A client text frame HEADER declaring ``length`` in the 64-bit form, with its mask - no payload."""
    return bytes([0x81, 0x80 | 127]) + struct.pack(">Q", length) + b"MASK"


class Client:
    """A raw upgraded WebSocket client on a real socket."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls, port: int, path: str) -> "Client":
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                     f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        assert b" 101 " in head.split(b"\r\n")[0], head
        return cls(reader, writer)

    async def send(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def text(self, timeout: float = 10) -> str:
        """The next text frame the server sends (server frames are unmasked)."""
        async def read():
            while True:
                b0, b1 = await self.reader.readexactly(2)
                n = b1 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", await self.reader.readexactly(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", await self.reader.readexactly(8))[0]
                payload = await self.reader.readexactly(n)
                if b0 & 0x0F == 0x1:
                    return payload.decode()
        return await asyncio.wait_for(read(), timeout)

    async def closed_within(self, seconds: float = 3) -> bool:
        """True once the server has closed the connection (EOF or reset)."""
        try:
            while True:
                chunk = await asyncio.wait_for(self.reader.read(65536), seconds)
                if not chunk:
                    return True
        except (asyncio.TimeoutError, TimeoutError):
            return False
        except (ConnectionError, OSError):
            return True

    def close(self) -> None:
        self.writer.close()


class Clients:
    """Every client a test opens, closed on the way out whether the test passed or not.

    A client left open after a failed assertion keeps its server-side handler
    alive, and since Python 3.12 Server.wait_closed() waits for it - a red test
    would hang in teardown instead of failing.
    """

    def __init__(self):
        self._opened: list[Client] = []

    async def open(self, port: int, path: str) -> Client:
        client = await Client.open(port, path)
        self._opened.append(client)
        return client

    async def __aenter__(self) -> "Clients":
        return self

    async def __aexit__(self, *exc) -> None:
        for client in self._opened:
            client.writer.close()
            try:
                await asyncio.wait_for(client.writer.wait_closed(), 2)
            except Exception:
                pass


async def refusal_cases(clients: Clients, port: int, path: str, logged) -> None:
    """(a), (b) and (c) at the default limit; ``logged()`` returns what the server logged since the last call."""
    logged()
    a = await clients.open(port, path)
    await a.send(header64(MIB + 1))
    assert await a.closed_within(), "the server waited for an oversized frame"
    out = logged()
    assert "WebSocket connection closed: WebSocket frame payload of 1048577 bytes is past the 1048576-byte limit" in out, out

    b = await clients.open(port, path)
    await b.send(header64((1 << 63) + 3) + b"abc")
    assert await b.closed_within(), "the connection was left open"
    out = logged()
    assert "WebSocket connection closed: WebSocket frame length has its most significant bit set" in out, out
    assert "abc" not in out, "the payload reached the log"

    c = await clients.open(port, path)
    await c.send(client_frame(b"a" * MIB))
    assert await c.text() == f"echo:{MIB}", "a frame of exactly 1 MiB was not delivered"
    await c.send(client_frame(b"hello"))
    assert await c.text() == "echo:5", "the server stopped serving after the refusals"


async def lowered_limit_cases(clients: Clients, port: int, path: str) -> None:
    """(d) TINA4_WS_MAX_FRAME_SIZE=200: 200 bytes accepted, 201 closes."""
    ok = await clients.open(port, path)
    await ok.send(client_frame(b"b" * 200))
    assert await ok.text() == "echo:200"
    refused = await clients.open(port, path)
    await refused.send(client_frame(b"c" * 201))
    assert await refused.closed_within(), "a 201-byte frame passed a 200-byte limit"


# ── max_frame_size() and the header check ───────────────────────────────────

class TestMaxFrameSize:
    def test_default_is_one_mib(self, monkeypatch):
        monkeypatch.delenv("TINA4_WS_MAX_FRAME_SIZE", raising=False)
        assert max_frame_size() == DEFAULT_MAX_FRAME_SIZE == MIB

    def test_reads_a_positive_whole_number(self, monkeypatch):
        monkeypatch.setenv("TINA4_WS_MAX_FRAME_SIZE", " 4096 ")
        assert max_frame_size() == 4096

    @pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5", "", "²"])
    def test_falls_back_to_the_default_for_anything_else(self, monkeypatch, value):
        monkeypatch.setenv("TINA4_WS_MAX_FRAME_SIZE", value)
        assert max_frame_size() == MIB

    async def test_a_set_top_bit_is_refused_even_under_a_huge_limit(self):
        reader = asyncio.StreamReader()
        reader.feed_data(header64((1 << 63) + 3))
        reader.feed_eof()  # a missing check then fails on the short read, not by waiting
        # ConnectionError (FrameLengthError's base) and the type by name: another test
        # reloads tina4_python.websocket, which gives FrameLengthError a new identity.
        with pytest.raises(ConnectionError, match="most significant bit set") as refused:
            await asyncio.wait_for(_read_frame(reader, 1 << 64), 2)
        assert type(refused.value).__name__ == "FrameLengthError"

    async def test_a_length_past_the_limit_is_refused_on_the_header_alone(self):
        reader = asyncio.StreamReader()
        reader.feed_data(header64(201))  # no payload follows
        reader.feed_eof()
        with pytest.raises(ConnectionError, match="payload of 201 bytes is past the 200-byte limit") as refused:
            await asyncio.wait_for(_read_frame(reader, 200), 2)
        assert type(refused.value).__name__ == "FrameLengthError"


# ── Standalone WebSocketServer ──────────────────────────────────────────────

@pytest.fixture
async def standalone():
    server = WebSocketServer(host="127.0.0.1", port=0)

    @server.route("/frame-limit")
    async def handler(conn):
        @conn.on_message
        async def on_message(message):
            await conn.send(f"echo:{len(message)}")

    await server.start()
    yield server._server.sockets[0].getsockname()[1]
    await asyncio.wait_for(server.stop(), 10)


class TestStandaloneServer:
    async def test_a_decorator_style_route_receives_messages(self, standalone):
        # Regression: a route registered with @conn.on_message closed right after the 101.
        async with Clients() as clients:
            client = await clients.open(standalone, "/frame-limit")
            await client.send(client_frame(b"hello"))
            assert await client.text() == "echo:5"

    async def test_a_disconnected_client_releases_its_socket(self):
        # Regression: the server never closed its side once the peer left, so the
        # transport leaked and stop() waited on it forever.
        server = WebSocketServer(host="127.0.0.1", port=0)

        @server.route("/release")
        async def handler(conn):
            @conn.on_message
            async def on_message(message):
                await conn.send("ok")

        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        try:
            async with Clients() as clients:
                client = await clients.open(port, "/release")
                await client.send(client_frame(b"x"))
                assert await client.text() == "ok"
            await asyncio.sleep(0.3)
        finally:
            await asyncio.wait_for(server.stop(), 5)

    async def test_refuses_oversized_and_top_bit_lengths_with_a_warning(self, standalone, monkeypatch, capsys):
        monkeypatch.delenv("TINA4_WS_MAX_FRAME_SIZE", raising=False)
        async with Clients() as clients:
            await refusal_cases(clients, standalone, "/frame-limit", lambda: capsys.readouterr().out)

    async def test_a_lowered_limit_from_the_environment(self, standalone, monkeypatch):
        monkeypatch.setenv("TINA4_WS_MAX_FRAME_SIZE", "200")
        async with Clients() as clients:
            await lowered_limit_cases(clients, standalone, "/frame-limit")


# ── Built-in server (a real child process) ──────────────────────────────────

def _write_app(project, port):
    (project / "app.py").write_text(
        "from tina4_python.core.router import websocket\n"
        "from tina4_python.core.server import run\n\n"
        "@websocket('/ws/frame-limit')\n"
        "async def frame_limit(connection, event, data):\n"
        "    if event == 'message':\n"
        "        await connection.send(f'echo:{len(data)}')\n\n"
        f"run(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n"
    )


def _boot(tmp_path, env):
    return boot_child_server(tmp_path, _write_app, extra_env={"TINA4_DEBUG": "false", "TINA4_DEFAULT_WEBSERVER": "true", **env},
                             unset_env=("TINA4_WS_MAX_FRAME_SIZE",))


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()


class TestBuiltInServer:
    async def test_refuses_oversized_and_top_bit_lengths_with_a_warning(self, tmp_path):
        proc, port = _boot(tmp_path, {})
        seen = {"n": 0}

        def logged():
            text = read_child_log(proc)
            new, seen["n"] = text[seen["n"]:], len(text)
            return new

        async def wait_logged(marker):
            # the child writes its log asynchronously - give each refusal a moment to land
            for _ in range(50):
                if marker in read_child_log(proc)[seen["n"]:]:
                    break
                await asyncio.sleep(0.1)
            return logged()

        try:
            async with Clients() as clients:
                logged()
                a = await clients.open(port, "/ws/frame-limit")
                await a.send(header64(MIB + 1))
                assert await a.closed_within(), "the server waited for an oversized frame"
                out = await wait_logged("byte limit")
                assert "WebSocket connection closed: WebSocket frame payload of 1048577 bytes is past the 1048576-byte limit" in out, out

                b = await clients.open(port, "/ws/frame-limit")
                await b.send(header64((1 << 63) + 3) + b"abc")
                assert await b.closed_within(), "the connection was left open"
                out = await wait_logged("most significant bit")
                assert "WebSocket connection closed: WebSocket frame length has its most significant bit set" in out, out
                assert "abc" not in out, "the payload reached the log"

                c = await clients.open(port, "/ws/frame-limit")
                await c.send(client_frame(b"a" * MIB))
                assert await c.text() == f"echo:{MIB}", "a frame of exactly 1 MiB was not delivered"
                await c.send(client_frame(b"hello"))
                assert await c.text() == "echo:5", "the server stopped serving after the refusals"
        finally:
            _stop(proc)

    async def test_a_lowered_limit_from_the_environment(self, tmp_path):
        proc, port = _boot(tmp_path, {"TINA4_WS_MAX_FRAME_SIZE": "200"})
        try:
            async with Clients() as clients:
                await lowered_limit_cases(clients, port, "/ws/frame-limit")
        finally:
            _stop(proc)
