# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The MCP HTTP transports send the JSON-RPC text the server encoded, untouched.

The MCP server encodes each JSON-RPC reply itself. Both HTTP transports - the
routes ``McpServer.register_routes`` mounts in an app, and the dev admin's
``/__dev/mcp`` - must send those bytes as they are. They used to parse the
text and send it again through ``response(dict)``. The JSON-RPC ``id`` is
chosen by the client and may be any JSON number, so ``"id": 9007199254740993``
(2**53 + 1) is a legal request that strict JSON (ADR-0050) refuses: the client
got a 500 instead of its answer.

REAL child servers: the app route on both the built-in server and uvicorn, and
``/__dev/mcp`` on the built-in server (the dev admin only runs with debug on,
and debug pins the built-in server).
"""
import http.client
import json
import subprocess

import pytest
from conftest import boot_child_server, read_child_log

BIG_ID = 9007199254740993
PING_BIG = json.dumps({"jsonrpc": "2.0", "id": BIG_ID, "method": "ping"}).encode()
PONG_BIG = b'{"jsonrpc":"2.0","id":9007199254740993,"result":{}}'
PING_SMALL = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode()
PONG_SMALL = b'{"jsonrpc":"2.0","id":7,"result":{}}'

APP_ROUTE = '''
from tina4_python.core import router
from tina4_python.mcp import McpServer

probe = McpServer("/rpc", name="Probe")
probe.register_routes(router)
'''


def _write_app(project, port):
    (project / "src" / "routes" / "rpc.py").write_text(APP_ROUTE, encoding="utf-8")
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


def _boot(tmp_path_factory, name, env):
    root = tmp_path_factory.mktemp(name)
    env = {"TINA4_LOG_DIR": str(root / "logs"), **env}
    return boot_child_server(
        root, _write_app, extra_env=env,
        unset_env=("TINA4_DEFAULT_WEBSERVER", "TINA4_MCP", "TINA4_MCP_REMOTE", "TINA4_MCP_TOKEN",
                   "TINA4_API_KEY", "TINA4_HOST", "TINA4_DEV_ALLOWED_PEERS"))


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def _post(port, path, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("POST", path, body=body, headers={
            "Content-Type": "application/json",
            "Sec-Fetch-Site": "same-origin",
        })
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), resp.read(), resp.getheader("Server") or ""
    finally:
        conn.close()


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def app_server(request, tmp_path_factory):
    kind = request.param
    proc, port = _boot(tmp_path_factory, f"mcp_{kind}", {
        "TINA4_DEBUG": "false",
        "TINA4_DEFAULT_WEBSERVER": "true" if kind == "builtin" else "false",
    })
    try:
        yield kind, proc, port
    finally:
        _stop(proc)


@pytest.fixture(scope="module")
def dev_server(tmp_path_factory):
    proc, port = _boot(tmp_path_factory, "mcp_dev", {"TINA4_DEBUG": "true"})
    try:
        yield proc, port
    finally:
        _stop(proc)


@pytest.mark.parametrize("ping, pong", [(PING_BIG, PONG_BIG), (PING_SMALL, PONG_SMALL)],
                         ids=["big-id", "small-id"])
@pytest.mark.parametrize("path", ["/rpc", "/rpc/message"])
def test_an_app_mcp_route_sends_the_encoded_reply_untouched(app_server, path, ping, pong):
    kind, proc, port = app_server
    status, content_type, body, server = _post(port, path, ping)
    assert ("uvicorn" in server.lower()) == (kind == "uvicorn"), (kind, server)
    assert (status, content_type, body) == (200, "application/json", pong), read_child_log(proc)


@pytest.mark.parametrize("ping, pong", [(PING_BIG, PONG_BIG), (PING_SMALL, PONG_SMALL)],
                         ids=["big-id", "small-id"])
@pytest.mark.parametrize("path", ["/__dev/mcp", "/__dev/mcp/message"])
def test_the_dev_mcp_endpoint_sends_the_encoded_reply_untouched(dev_server, path, ping, pong):
    proc, port = dev_server
    status, content_type, body, _ = _post(port, path, ping)
    assert (status, content_type, body) == (200, "application/json", pong), read_child_log(proc)
