# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# A WebSocket connection is released when the peer closes its side (parity with
# tina4-nodejs): a client that ends its TCP side without a close frame has the
# server close its side too and drop the connection, on both server paths - the
# built-in server (a real child process) and the standalone WebSocketServer. A
# connection whose peer stays is kept. Real sockets - no doubles.
import asyncio
import base64
import os

from conftest import boot_child_server
from tina4_python.websocket import WebSocketServer


class Peer:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls, port: int, path: str) -> "Peer":
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                     f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        assert b" 101 " in head.split(b"\r\n")[0], head
        return cls(reader, writer)

    async def server_closed_its_side(self, seconds: float = 3) -> bool:
        try:
            while True:
                if not await asyncio.wait_for(self.reader.read(65536), seconds):
                    return True
        except (asyncio.TimeoutError, TimeoutError):
            return False
        except (ConnectionError, OSError):
            return True

    async def close(self) -> None:
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), 2)
        except Exception:
            pass


async def _until(predicate, seconds: float = 5) -> bool:
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


async def peer_close_case(port: int, path: str, open_count=None) -> None:
    stays = await Peer.open(port, path)
    leaves = await Peer.open(port, path)
    try:
        if open_count is not None:
            assert await _until(lambda: open_count() == 2), open_count()
        leaves.writer.write_eof()  # FIN, no close frame
        assert await leaves.server_closed_its_side(), "the server kept its side open"
        if open_count is not None:
            assert await _until(lambda: open_count() == 1), open_count()
        assert not stays.reader.at_eof(), "a connection whose peer stays was closed"
    finally:
        await stays.close()
        await leaves.close()


class TestStandaloneServer:
    async def test_a_connection_the_peer_closed_is_released(self):
        server = WebSocketServer(host="127.0.0.1", port=0)
        await server.start()
        try:
            await peer_close_case(server._server.sockets[0].getsockname()[1], "/peer", server.manager.count)
        finally:
            await asyncio.wait_for(server.stop(), 10)


def _write_app(project, port):
    (project / "app.py").write_text(
        "from tina4_python.core.router import websocket\n"
        "from tina4_python.core.server import run\n\n"
        "@websocket('/ws/peer')\n"
        "async def peer(connection, event, data):\n"
        "    pass\n\n"
        f"run(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n"
    )


class TestBuiltInServer:
    async def test_a_connection_the_peer_closed_is_released(self, tmp_path):
        proc, port = boot_child_server(
            tmp_path, _write_app, extra_env={"TINA4_DEBUG": "false", "TINA4_DEFAULT_WEBSERVER": "true"})
        try:
            await peer_close_case(port, "/ws/peer")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
