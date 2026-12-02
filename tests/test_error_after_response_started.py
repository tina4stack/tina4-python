# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""An error raised after the response has started is logged and the response
ended; the server goes on answering.

A route's streamed response starts once the handler returns, so the error that
can arrive after the status line and headers are on the wire is the stream's
own source raising. It must be logged, end the response cleanly (no 500 page,
no second status line) and leave the server serving the next request. Parity
with tina4-nodejs, where a handler that raises after starting its stream is
handled the same way.

A REAL child server over REAL sockets; the child's own log output. No mocks.
"""

import socket
import time

import pytest

from conftest import boot_child_server, read_child_log

APP = r'''
import asyncio
from tina4_python.core.router import get
from tina4_python.core.server import run


@get("/started/async-source-error")
async def async_source_error(request, response):
    async def gen():
        yield "data: first\n\n"
        await asyncio.sleep(0.1)
        raise RuntimeError("source failed after the response started (async)")
    return response.stream(gen())


@get("/started/sync-source-error")
async def sync_source_error(request, response):
    def gen():
        yield b"partial body"
        raise RuntimeError("source failed after the response started (sync)")
    return response.stream(gen(), "text/plain")


@get("/started/ok")
async def ok(request, response):
    return response.json({"ok": True})


run(host="127.0.0.1", port=__PORT__, no_browser=True, no_reload=True)
'''


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("error_after_response_started")

    def write_app(project, port):
        (project / "app.py").write_text(APP.replace("__PORT__", str(port)), encoding="utf-8")

    proc, port = boot_child_server(tmp_path, write_app)
    try:
        yield proc, port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def _complete(raw: bytes) -> bool:
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        return False
    lower = head.lower()
    if b"transfer-encoding: chunked" in lower:
        return raw.endswith(b"\r\n0\r\n\r\n")
    for line in lower.split(b"\r\n"):
        if line.startswith(b"content-length:"):
            return len(body) >= int(line.split(b":", 1)[1])
    return False


def _raw_get(port, path, timeout=5.0):
    """GET over a raw socket; returns (raw bytes, ended) where ended means the
    response arrived complete or the server closed the connection after it."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    raw = b""
    deadline = time.monotonic() + timeout
    closed = False
    try:
        while time.monotonic() < deadline and not _complete(raw):
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                closed = True
                break
            raw += data
    finally:
        sock.close()
    return raw, _complete(raw) or closed


@pytest.mark.parametrize("path,first,message", [
    ("/started/async-source-error", b"data: first", "source failed after the response started (async)"),
    ("/started/sync-source-error", b"partial body", "source failed after the response started (sync)"),
])
def test_an_error_after_the_response_started_is_logged_and_the_response_ended(server, path, first, message):
    proc, port = server
    raw, ended = _raw_get(port, path)

    assert raw.startswith(b"HTTP/1.1 200"), raw[:80]
    assert first in raw
    assert b"HTTP/1.1 500" not in raw and b"Internal Server Error" not in raw
    assert ended, "the response must end, not hang"

    next_raw, _ = _raw_get(port, "/started/ok")
    assert next_raw.startswith(b"HTTP/1.1 200"), "the server must answer the next request"
    assert proc.poll() is None, "the server process must still be running"

    deadline = time.monotonic() + 3
    while message not in read_child_log(proc) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert message in read_child_log(proc), "the error must be logged"
