# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for the WebSocket-primary DevReload path.

DevReload is WebSocket-primary: ``POST /__dev/api/reload`` re-imports the
changed module in-process and then broadcasts an instant reload message to
every browser connected on ``/__dev_reload``. The mtime poll is only a
fallback. These tests cover both halves:

* ``_api_reload`` broadcasts a JSON ``{type, file, mtime}`` payload (CSS vs
  code distinction) to real sockets registered on ``/__dev_reload``.
* A real browser connecting on ``/__dev_reload`` receives the broadcast
  end-to-end against a live server (no Rust CLI — the POST is issued directly,
  exactly as the CLI watcher does), and the server is not respawned.
"""
import asyncio
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

from conftest import boot_child_server

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── _api_reload broadcasts on /__dev_reload ─────────────────────────────────
#
# _api_reload runs in-process with a real Request (parsed from a real JSON body
# by Request.from_scope), a real Response, and the server's real WebSocket
# manager. The browsers are real WebSocketConnections on real loopback sockets
# (the `connections` fixture in conftest.py), registered on /__dev_reload, and
# each test reads the frame the broadcast really wrote. (A stand-in request and a
# broadcast replaced by a list-appending function used to be used here, so no
# frame was ever written to a socket.)


def _reload_request(body: dict):
    from tina4_python.core.request import Request
    raw = json.dumps(body).encode()
    return Request.from_scope({
        "type": "http", "method": "POST", "path": "/__dev/api/reload",
        "raw_path": b"/__dev/api/reload", "query_string": b"",
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode())],
        "client": ("127.0.0.1", 0),
    }, body=raw)


async def _api_reload_answer(body: dict) -> dict:
    from tina4_python.core.response import Response
    from tina4_python.dev_admin import _api_reload
    result = await _api_reload(_reload_request(body), Response())
    assert result.status_code == 200
    return json.loads(result.content)


@pytest.fixture
async def dev_reload_browsers(connections):
    """Opens real browsers on /__dev_reload in the server's own manager and
    takes them out again when the test ends."""
    from tina4_python.core.server import _ws_manager
    opened = []

    async def open_browser(dead=False):
        conn = await connections.open(path="/__dev_reload", dead=dead)
        _ws_manager.add(conn)
        opened.append(conn)
        return conn

    yield open_browser
    for conn in opened:
        _ws_manager.remove(conn)


async def _no_more_frames(peer):
    with pytest.raises(asyncio.TimeoutError):
        await peer.frame(timeout=0.3)


async def test_api_reload_broadcasts_reload_payload(dev_reload_browsers, connections):
    """A code change broadcasts type=reload on /__dev_reload with file+mtime."""
    from tina4_python.core.server import _ws_manager
    browser = await dev_reload_browsers()
    # A socket on another path must not hear the dev-reload broadcast.
    elsewhere = await connections.open(path="/ws/chat")
    _ws_manager.add(elsewhere)
    try:
        answer = await _api_reload_answer({"type": "code", "file": "src/routes/index.py"})
    finally:
        _ws_manager.remove(elsewhere)

    assert answer["ok"] is True
    assert answer["type"] == "code"
    # Exactly one message, on the dev-reload path.
    [message] = await browser.peer.receive(1)
    await _no_more_frames(browser.peer)
    await _no_more_frames(elsewhere.peer)
    payload = json.loads(message)
    assert payload["type"] == "reload"  # code normalised to reload on the wire
    assert payload["file"] == "src/routes/index.py"
    assert isinstance(payload["mtime"], int)


async def test_api_reload_broadcasts_css_type(dev_reload_browsers):
    """A CSS change broadcasts type=css so the client swaps stylesheets."""
    browser = await dev_reload_browsers()
    await _api_reload_answer({"type": "css", "file": "src/public/css/app.css"})

    [message] = await browser.peer.receive(1)
    await _no_more_frames(browser.peer)
    payload = json.loads(message)
    assert payload["type"] == "css"
    assert payload["file"] == "src/public/css/app.css"


async def test_api_reload_survives_broadcast_failure(dev_reload_browsers):
    """A browser whose socket is gone never 500s the reload endpoint, and the
    browsers still connected get the reload anyway. The dead one's socket is
    really torn down, so the broadcast's write to it really fails."""
    from tina4_python.core.server import _ws_manager
    gone = await dev_reload_browsers(dead=True)
    alive = await dev_reload_browsers()

    answer = await _api_reload_answer({"type": "code", "file": "src/routes/x.py"})

    assert answer["ok"] is True  # endpoint still succeeds
    [message] = await alive.peer.receive(1)
    assert json.loads(message)["file"] == "src/routes/x.py"
    assert _ws_manager.get(gone.id) is None  # the dead browser was pruned


async def test_dev_reload_ws_route_registered():
    """Registering the /__dev_reload route makes it matchable (debug mode)."""
    from tina4_python.core.router import Router
    from tina4_python.core.server import _register_dev_reload_ws

    _register_dev_reload_ws()
    route, _params = Router.match_ws("/__dev_reload")
    assert route is not None
    assert route["path"] == "/__dev_reload"


# ── Integration: live server, real WebSocket round-trip ─────────────────────

async def _ws_recv_one(host, port, path, timeout):
    """Connect a raw RFC 6455 client, return (connected, first_text_payload)."""
    reader, writer = await asyncio.open_connection(host, port)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    writer.write(req.encode())
    await writer.drain()
    resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    if b"101" not in resp.split(b"\r\n")[0]:
        writer.close()
        return False, None
    # Read one frame.
    b1 = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
    length = b1[1] & 0x7F
    if length == 126:
        length = struct.unpack(">H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", await reader.readexactly(8))[0]
    if b1[1] & 0x80:  # masked (servers don't mask, but be safe)
        await reader.readexactly(4)
    payload = await reader.readexactly(length) if length else b""
    writer.close()
    return True, payload.decode("utf-8", errors="replace")


def _post_reload(host, port, body):
    import http.client
    conn = http.client.HTTPConnection(host, port, timeout=10)
    conn.request("POST", "/__dev/api/reload", json.dumps(body),
                 {"Content-Type": "application/json"})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, data


def _http_get(host, port, path):
    import http.client
    conn = http.client.HTTPConnection(host, port, timeout=10)
    conn.request("GET", path)
    r = conn.getresponse()
    data = r.read().decode("utf-8", errors="replace")
    conn.close()
    return r.status, data


async def test_live_ws_reload_roundtrip(tmp_path):
    """End-to-end: edit a route, POST reload, browser WS receives it; no respawn."""
    # Scaffold a throwaway project that imports the framework under test. The
    # shared boot helper owns the project directory (it retries a lost port race
    # with a fresh one), so the paths this test later EDITS are captured here.
    proj: Path | None = None
    index: Path | None = None

    def write_app(project: Path, port: int) -> None:
        nonlocal proj, index
        proj = project
        (project / ".env").write_text(
            "TINA4_DEBUG=true\nTINA4_LOG_LEVEL=ERROR\nTINA4_OVERRIDE_CLIENT=true\n"
        )
        (project / "app.py").write_text("from tina4_python.core import run\nrun()\n")
        index = project / "src" / "routes" / "index.py"
        index.write_text(
            "from tina4_python import get\n\n\n"
            "@get('/')\nasync def home(request, response):\n"
            "    return response('<h1>Version 1</h1>')\n"
        )

    def serving_version_1(port: int) -> bool:
        """Readiness is about CONTENT here, not just an open socket: the test
        must know version 1 is being served before it edits the route."""
        try:
            status, body = _http_get("127.0.0.1", port, "/")
            return status == 200 and "Version 1" in body
        except OSError:
            return False

    proc, port = boot_child_server(
        tmp_path, write_app, boot_timeout=20, ready=serving_version_1
    )
    try:
        assert proc.poll() is None, "server process exited during startup"
        pid_before = proc.pid

        # Connect a browser-like WS client; once it's up, edit + POST.
        async def _client():
            return await _ws_recv_one("127.0.0.1", port, "/__dev_reload", timeout=15)

        client_task = asyncio.create_task(_client())
        await asyncio.sleep(0.5)  # let the upgrade complete and register

        # Edit the handler V1 -> V2 on disk, then POST the reload the CLI would.
        # Bump the mtime explicitly so the in-process re-import (which is
        # mtime-gated) detects the change regardless of filesystem timestamp
        # granularity — a real editor save always advances mtime.
        index.write_text(
            "from tina4_python import get\n\n\n"
            "@get('/')\nasync def home(request, response):\n"
            "    return response('<h1>Version 2</h1>')\n"
        )
        future = time.time() + 5
        os.utime(index, (future, future))
        status, _ = _post_reload("127.0.0.1", port, {"type": "code", "file": "src/routes/index.py"})
        assert status == 200

        connected, payload = await asyncio.wait_for(client_task, timeout=15)
        # (a) WS client received the broadcast.
        assert connected, "WebSocket handshake failed (/__dev_reload not registered?)"
        assert payload is not None
        msg = json.loads(payload)
        assert msg["type"] == "reload"
        assert msg["file"] == "src/routes/index.py"

        # (b) In-process re-import — V2 is served, no restart.
        status, body = _http_get("127.0.0.1", port, "/")
        assert status == 200
        assert "Version 2" in body

        # (c) Same process — no respawn.
        assert proc.poll() is None
        assert proc.pid == pid_before
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
