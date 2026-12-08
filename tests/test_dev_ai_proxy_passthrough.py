# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The dev-admin AI proxy forwards the gateway's reply untouched.

``POST /ai/api/chat`` (single-shot) is a proxy: what the AI gateway sends is
what the dashboard gets - the same bytes, status and content type. It must never
parse the reply and serialise it again through ``response(dict)``: strict JSON
(ADR-0050) refuses an integer beyond +/-(2**53-1), so a re-serialising proxy
turns a perfectly good gateway reply into a 500, and even a legal reply comes
back with its spacing, key order and content type rewritten.

REAL child server (the built-in one: the dev admin only runs with TINA4_DEBUG on,
and debug always pins the built-in server) and a REAL stand-in gateway on a
loopback port. The witness is the exact byte string the gateway wrote.
"""
import http.client
import http.server
import json
import subprocess
import threading

import pytest
from conftest import boot_child_server, read_child_log

# The gateway's replies, chosen by the request's "model". Each is written
# verbatim; none is what json.dumps(json.loads(body)) would produce.
REPLIES = {
    # 2**53 + 1: strict JSON refuses it, so a re-serialising proxy 500s.
    "bigint": (b'{"n": 9007199254740993}', "application/json"),
    # Legal JSON, but spacing, key order and charset a re-serialiser rewrites.
    "spaced": (b'{ "z" :1,\n  "a":[ 2 ,3 ] }', "application/json; charset=utf-8"),
    # Not JSON at all, with its own media type.
    "ndjson": (b'{"a":1}\n{"b":2}\n', "application/x-ndjson"),
}


@pytest.fixture(scope="module")
def gateway():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            model = json.loads(raw).get("model")
            received.append((self.path, model))
            body, content_type = REPLIES[model]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, received
    finally:
        server.shutdown()
        server.server_close()


def _write_app(project, port):
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


@pytest.fixture(scope="module")
def proxy(gateway, tmp_path_factory):
    gateway_port, received = gateway
    root = tmp_path_factory.mktemp("ai_proxy")
    env = {
        "TINA4_DEBUG": "true",
        "TINA4_AI_URL": f"http://127.0.0.1:{gateway_port}/api/chat",
        "TINA4_LOG_DIR": str(root / "logs"),
    }
    proc, port = boot_child_server(
        root, _write_app, extra_env=env,
        unset_env=("TINA4_DEFAULT_WEBSERVER", "TINA4_HOST", "TINA4_DEV_ALLOWED_PEERS",
                   "TINA4_MCP", "TINA4_MCP_REMOTE", "TINA4_MCP_TOKEN", "TINA4_API_KEY"))
    try:
        yield proc, port, received
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _chat(port, model):
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}],
                          "stream": False}).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("POST", "/ai/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "Sec-Fetch-Site": "same-origin",
        })
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), resp.read()
    finally:
        conn.close()


@pytest.mark.parametrize("model", list(REPLIES))
def test_the_ai_proxy_forwards_the_gateway_reply_byte_for_byte(proxy, model):
    proc, port, received = proxy
    expected_body, expected_type = REPLIES[model]
    status, content_type, body = _chat(port, model)
    assert (status, content_type, body) == (200, expected_type, expected_body), read_child_log(proc)
    assert ("/api/chat", model) in received
