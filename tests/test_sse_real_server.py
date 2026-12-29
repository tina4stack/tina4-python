# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A streamed (SSE) response on a REAL Tina4 server, read by a REAL HTTP client.

Every case boots a child server on a real socket - once on Tina4's own asyncio
server and once on uvicorn, the production server run() hands the socket to -
opens the stream with http.client, reads the first event and then does what the
case needs: hangs up, or reads on to the end. What happened on the server side
comes from the generator itself (it writes its progress to a file) and from the
server's own log, never from a captured ``send``.

These replace TestSSEHardening, which drove app() with an in-test send/receive
pair and a source that raised CancelledError to "disconnect". That stand-in hid
the real defect: neither server ever told the stream its client had gone, so a
generator ran on after the client left (forever, under uvicorn), an idle one
was never closed, and on the asyncio server the dead socket was logged as an
ERROR "source error".
"""

import http.client
import json
import socket
import struct
import time
from pathlib import Path

import pytest

from conftest import REPO_ROOT, boot_child_server, read_child_log

SERVERS = ("asyncio", "uvicorn")

# How long the server has to notice a client that hung up. The fix notices at
# once (the socket closes); this only bounds a slow CI host.
NOTICE_SECONDS = 10.0


def _app_source(port: int, events: Path) -> str:
    return "\n".join([
        # The child must run THIS checkout, not the copy installed in the venv.
        "import pathlib, sys",
        "import tina4_python",
        f"_expected = {str(REPO_ROOT)!r}",
        "_loaded = str(pathlib.Path(tina4_python.__file__).resolve())",
        "if not _loaded.startswith(_expected):",
        "    print(f'FATAL: tina4_python came from {_loaded}, not {_expected}', flush=True)",
        "    sys.exit(97)",
        "",
        "import asyncio",
        "from tina4_python import get",
        "from tina4_python.core.server import start",
        "",
        f"EVENTS = pathlib.Path({str(events)!r})",
        "",
        "def note(line):",
        "    with EVENTS.open('a', encoding='utf-8') as handle:",
        "        handle.write(line + '\\n')",
        "",
        "@get('/ping')",
        "async def ping(request, response):",
        "    return response('pong')",
        "",
        "# Ticks for as long as anyone is listening.",
        "@get('/sse/ticks')",
        "async def ticks(request, response):",
        "    async def generate():",
        "        count = 0",
        "        try:",
        "            while True:",
        "                count += 1",
        "                note(f'tick {count}')",
        "                yield f'data: tick {count}\\n\\n'",
        "                await asyncio.sleep(0.05)",
        "        finally:",
        "            note('ticks closed')",
        "    return response.stream(generate())",
        "",
        "# One event, then waits for something that never comes: the only way the",
        "# server can end this one is to notice the client has gone.",
        "@get('/sse/idle')",
        "async def idle(request, response):",
        "    async def generate():",
        "        try:",
        "            yield 'data: hello\\n\\n'",
        "            note('idle waiting')",
        "            await asyncio.Event().wait()",
        "        finally:",
        "            note('idle closed')",
        "    return response.stream(generate())",
        "",
        "# Never waits: it produces faster than any client reads, so it is",
        "# parked at a yield, behind a blocked write, whenever the client leaves.",
        "@get('/sse/flood')",
        "async def flood(request, response):",
        "    async def generate():",
        "        payload = 'x' * 65536",
        "        count = 0",
        "        try:",
        "            while True:",
        "                count += 1",
        "                if count == 1 or count % 100 == 0:",
        "                    note(f'flood {count}')",
        "                yield f'data: {payload}\\n\\n'",
        "        finally:",
        "            note('flood closed')",
        "    return response.stream(generate())",
        "",
        "# One event, then the generator itself fails.",
        "@get('/sse/boom')",
        "async def boom(request, response):",
        "    async def generate():",
        "        yield 'data: one\\n\\n'",
        "        raise ValueError('generator blew up')",
        "    return response.stream(generate())",
        "",
        f"start(host='127.0.0.1', port={port})",
        "",
    ])


@pytest.fixture(params=SERVERS)
def sse_server(request, tmp_path):
    """A real child server streaming the routes above. Yields (port, proc, events)."""
    if request.param == "uvicorn":
        # A dev dependency (`uv sync`). Missing, this errors: it never skips.
        import uvicorn  # noqa: F401
    events = tmp_path / "events.txt"
    events.write_text("", encoding="utf-8")

    def write_app(project: Path, port: int) -> None:
        (project / "app.py").write_text(_app_source(port, events), encoding="utf-8")

    env = {"TINA4_LOG_LEVEL": "DEBUG", "TINA4_LOG_FORMAT": "json"}
    if request.param == "asyncio":
        env["TINA4_DEFAULT_WEBSERVER"] = "true"
    proc, port = boot_child_server(
        tmp_path, write_app, extra_env=env, log_dir=tmp_path / "logs",
        unset_env=("TINA4_DEBUG", "TINA4_DEFAULT_WEBSERVER"))
    try:
        yield port, proc, events
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            proc.wait(timeout=10)


def _open_stream(port: int, path: str):
    """GET an event stream with a real HTTP client; returns (connection, response)."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request("GET", path, headers={"Accept": "text/event-stream"})
    # The real socket: http.client hands it to the response (and forgets it)
    # when the stream is delimited by the connection closing.
    connection.raw_socket = connection.sock
    response = connection.getresponse()
    assert response.status == 200
    assert response.getheader("content-type", "").startswith("text/event-stream")
    return connection, response


def _first_event(response) -> str:
    line = response.readline().decode()
    assert response.readline() == b"\n"  # the blank line that ends an SSE event
    return line


def _hang_up(connection, response) -> None:
    """The client goes away: the browser tab closes. The socket really closes."""
    response.close()
    connection.close()


def _reset(connection, response) -> None:
    """The client's connection is RESET, not closed: SO_LINGER 0 makes the
    kernel send an RST. On Windows the server's pending read or write then
    fails with WinError 64 ("the specified network name is no longer
    available"), 10054 (ConnectionResetError) or 10053
    (ConnectionAbortedError) - a client leaving all the same."""
    connection.raw_socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    response.close()
    connection.close()


def _events(path: Path) -> list:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _wait_for(predicate, timeout: float = NOTICE_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _log_records(proc) -> list:
    records = []
    for line in read_child_log(proc).splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return records


def _records_about(proc, prefix: str) -> list:
    return [r for r in _log_records(proc) if str(r.get("message", "")).startswith(prefix)]


def _ping(port: int) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/ping")
        return connection.getresponse().read().decode()
    finally:
        connection.close()


class TestSSEClientDisconnect:
    def test_hang_up_stops_a_ticking_generator_and_runs_its_cleanup(self, sse_server):
        port, proc, events = sse_server
        connection, response = _open_stream(port, "/sse/ticks")
        assert _first_event(response) == "data: tick 1\n"
        _hang_up(connection, response)

        assert _wait_for(lambda: "ticks closed" in _events(events)), (
            f"the generator was never closed after the client left; events={_events(events)[-5:]}\n"
            f"{read_child_log(proc)[-2000:]}")
        # ...and it really stopped: no tick after the close.
        ticks_at_close = _events(events).index("ticks closed")
        time.sleep(0.5)
        assert _events(events)[ticks_at_close + 1:] == []

    def test_hang_up_closes_an_idle_generator(self, sse_server):
        port, proc, events = sse_server
        connection, response = _open_stream(port, "/sse/idle")
        assert _first_event(response) == "data: hello\n"
        assert _wait_for(lambda: "idle waiting" in _events(events))
        _hang_up(connection, response)

        assert _wait_for(lambda: "idle closed" in _events(events)), (
            f"an idle stream was never told its client left; events={_events(events)}\n"
            f"{read_child_log(proc)[-2000:]}")

    def test_hang_up_closes_a_generator_that_outpaces_the_client(self, sse_server):
        """The client reads one event and leaves with megabytes unread, so its
        socket resets. The generator is parked at a yield behind a blocked
        write: nothing but the server closing it runs its cleanup."""
        port, proc, events = sse_server
        connection, response = _open_stream(port, "/sse/flood")
        assert response.readline().startswith(b"data: xxx")
        assert _wait_for(lambda: "flood 1" in _events(events))
        time.sleep(0.5)  # the socket buffers fill and the server's write blocks
        _hang_up(connection, response)

        assert _wait_for(lambda: "flood closed" in _events(events)), (
            f"the generator was never closed after the client left; events={_events(events)[-5:]}\n"
            f"{read_child_log(proc)[-2000:]}")
        assert _wait_for(lambda: _records_about(proc, "SSE/stream client disconnected"))
        assert {r["level"] for r in _records_about(proc, "SSE/stream client disconnected")} == {"DEBUG"}
        # A reset socket is the client leaving, not the source failing.
        assert _records_about(proc, "SSE/stream source error") == []
        assert _ping(port) == "pong"

    def test_hang_up_is_logged_at_debug_not_as_a_source_error(self, sse_server):
        port, proc, events = sse_server
        connection, response = _open_stream(port, "/sse/ticks")
        _first_event(response)
        _hang_up(connection, response)

        assert _wait_for(lambda: _records_about(proc, "SSE/stream client disconnected")), (
            f"no client-disconnected line in the server log:\n{read_child_log(proc)[-2000:]}")
        levels = {r["level"] for r in _records_about(proc, "SSE/stream client disconnected")}
        assert levels == {"DEBUG"}
        # A client leaving is normal: it is never reported as the source failing.
        assert _records_about(proc, "SSE/stream source error") == []
        assert _ping(port) == "pong"


    @pytest.mark.parametrize("path, closed", [("/sse/ticks", "ticks closed"), ("/sse/flood", "flood closed")])
    def test_a_reset_connection_is_a_normal_leave(self, sse_server, path, closed):
        port, proc, events = sse_server
        connection, response = _open_stream(port, path)
        assert response.readline().startswith(b"data: ")
        time.sleep(0.5)  # a flood fills the socket buffers; a tick is mid-sleep
        _reset(connection, response)

        assert _wait_for(lambda: closed in _events(events)), (
            f"the generator was never closed after the reset; events={_events(events)[-5:]}\n"
            f"{read_child_log(proc)[-2000:]}")
        assert _wait_for(lambda: _records_about(proc, "SSE/stream client disconnected"))
        assert {r["level"] for r in _records_about(proc, "SSE/stream client disconnected")} == {"DEBUG"}
        # Whatever the OS called the reset, nothing about it reached ERROR.
        assert _records_about(proc, "SSE/stream source error") == []
        errors = [r for r in _log_records(proc) if r.get("level") in ("ERROR", "CRITICAL")]
        assert errors == [], errors
        assert _ping(port) == "pong"


class TestSSESourceError:
    def test_generator_raising_mid_stream_ends_the_stream_cleanly(self, sse_server):
        port, proc, _events_file = sse_server
        connection, response = _open_stream(port, "/sse/boom")
        try:
            # The client gets the chunk sent before the failure, then a clean end
            # of the body (EOF on asyncio, the chunked terminator on uvicorn) -
            # never a reset and never the error text.
            assert response.read() == b"data: one\n\n"
        finally:
            connection.close()

        assert _wait_for(lambda: _records_about(proc, "SSE/stream source error"))
        errors = _records_about(proc, "SSE/stream source error")
        assert [r["level"] for r in errors] == ["ERROR"]
        assert "generator blew up" in errors[0]["message"]
        # The worker survived: the same server still answers.
        assert _ping(port) == "pong"
