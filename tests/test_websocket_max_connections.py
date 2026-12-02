# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# TINA4_WS_MAX_CONNECTIONS, the same setting, default (10000) and behaviour in
# all four frameworks: once a server holds that many open WebSocket connections,
# the next upgrade is answered "HTTP/1.1 503 Service Unavailable" before the
# handshake, and a connection that closes frees its slot.
#
# NO DOUBLES: real servers on real loopback TCP sockets, on both server paths
# where Tina4 performs the upgrade - the built-in server (a real child process)
# and the standalone WebSocketServer.
import asyncio
import base64
import os

import pytest

from conftest import boot_child_server
from tina4_python.websocket import DEFAULT_MAX_CONNECTIONS, WebSocketServer, max_connections

CAP = 3


class Upgrades:
    """Upgrade requests on real sockets; every socket is closed on the way out, pass or fail."""

    def __init__(self, port: int, path: str):
        self.port, self.path = port, path
        self._writers = []

    async def open(self) -> tuple[str, asyncio.StreamWriter]:
        """Send an upgrade request; returns the status line and the socket's writer."""
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.port), 5)
        self._writers.append(writer)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(f"GET {self.path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nUpgrade: websocket\r\n"
                     f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        return head.split(b"\r\n")[0].decode(), writer

    async def status(self) -> str:
        return (await self.open())[0]

    async def close(self, writer) -> None:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception:
            pass

    async def __aenter__(self) -> "Upgrades":
        return self

    async def __aexit__(self, *exc) -> None:
        for writer in self._writers:
            await self.close(writer)


async def cap_cases(port: int, path: str) -> None:
    """Open CAP connections, the next is refused 503, closing one frees a slot."""
    async with Upgrades(port, path) as up:
        held = []
        for i in range(CAP):
            status, writer = await up.open()
            assert " 101 " in f"{status} ", f"connection {i + 1} of {CAP} was refused: {status}"
            held.append(writer)

        assert await up.status() == "HTTP/1.1 503 Service Unavailable", "an upgrade past the cap was accepted"

        await up.close(held.pop())
        # the server notices the close asynchronously - the slot frees within a moment
        for _ in range(50):
            status = await up.status()
            if " 101 " in f"{status} ":
                break
            await asyncio.sleep(0.1)
        assert " 101 " in f"{status} ", f"a closed connection did not free its slot: {status}"

        assert await up.status() == "HTTP/1.1 503 Service Unavailable", "the freed slot was counted twice"


# ── max_connections() ───────────────────────────────────────────────────────

class TestMaxConnections:
    def test_default_is_ten_thousand(self, monkeypatch):
        monkeypatch.delenv("TINA4_WS_MAX_CONNECTIONS", raising=False)
        assert max_connections() == DEFAULT_MAX_CONNECTIONS == 10000

    def test_reads_a_positive_whole_number(self, monkeypatch):
        monkeypatch.setenv("TINA4_WS_MAX_CONNECTIONS", " 25 ")
        assert max_connections() == 25

    @pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5", "", "²"])
    def test_falls_back_to_the_default_for_anything_else(self, monkeypatch, value):
        monkeypatch.setenv("TINA4_WS_MAX_CONNECTIONS", value)
        assert max_connections() == 10000


# ── Standalone WebSocketServer ──────────────────────────────────────────────

class TestStandaloneServer:
    async def test_the_upgrade_past_the_cap_is_refused_and_a_close_frees_a_slot(self, monkeypatch):
        monkeypatch.setenv("TINA4_WS_MAX_CONNECTIONS", str(CAP))
        server = WebSocketServer(host="127.0.0.1", port=0)
        await server.start()
        try:
            await cap_cases(server._server.sockets[0].getsockname()[1], "/cap")
        finally:
            await asyncio.wait_for(server.stop(), 10)

    async def test_under_the_default_cap_upgrades_are_accepted(self, monkeypatch):
        monkeypatch.delenv("TINA4_WS_MAX_CONNECTIONS", raising=False)
        server = WebSocketServer(host="127.0.0.1", port=0)
        await server.start()
        try:
            async with Upgrades(server._server.sockets[0].getsockname()[1], "/cap") as up:
                for _ in range(CAP + 2):
                    assert " 101 " in f"{await up.status()} "
        finally:
            await asyncio.wait_for(server.stop(), 10)


# ── Built-in server (a real child process) ──────────────────────────────────

def _write_app(project, port):
    (project / "app.py").write_text(
        "from tina4_python.core.router import websocket\n"
        "from tina4_python.core.server import run\n\n"
        "@websocket('/ws/cap')\n"
        "async def cap(connection, event, data):\n"
        "    pass\n\n"
        f"run(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n"
    )


def _boot(tmp_path, env):
    return boot_child_server(
        tmp_path, _write_app,
        extra_env={"TINA4_DEBUG": "false", "TINA4_DEFAULT_WEBSERVER": "true", **env},
        unset_env=("TINA4_WS_MAX_CONNECTIONS",))


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()


class TestBuiltInServer:
    async def test_the_upgrade_past_the_cap_is_refused_and_a_close_frees_a_slot(self, tmp_path):
        proc, port = _boot(tmp_path, {"TINA4_WS_MAX_CONNECTIONS": str(CAP)})
        try:
            await cap_cases(port, "/ws/cap")
        finally:
            _stop(proc)

    async def test_under_the_default_cap_upgrades_are_accepted(self, tmp_path):
        proc, port = _boot(tmp_path, {})
        try:
            async with Upgrades(port, "/ws/cap") as up:
                for _ in range(CAP + 2):
                    assert " 101 " in f"{await up.status()} "
        finally:
            _stop(proc)
