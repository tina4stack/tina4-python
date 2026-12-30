# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A JSON body nested deeper than json.loads can follow is malformed JSON.

json.loads recurses, so a body of 100000 nested lists raised RecursionError
while the request was being built, before any route ran. On 3.13.173 the
built-in server dropped the connection with no answer and uvicorn sent a bare
500, on every JSON route in the app. The body is now read the way any other
malformed JSON is: request.body holds the raw string and the route answers.

Real child servers (built-in and uvicorn) over a real socket; nothing mocked.
"""
import http.client
import json
import subprocess
from pathlib import Path

import pytest
from conftest import boot_child_server

from tina4_python.core.request import _parse_body

DEPTH = 100000

APP_ROUTES = r'''
from tina4_python.core.router import Router


def echo(request, response):
    body = request.body
    return response({"type": type(body).__name__, "length": len(body) if isinstance(body, str) else None})


Router.post("/deep/echo", echo, auth_required=False)
Router.get("/deep/alive", lambda request, response: response({"alive": True}))
'''


def _write_app(project: Path, port: int) -> None:
    (project / "src" / "routes" / "deep_echo.py").write_text(APP_ROUTES, encoding="utf-8")
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def port(request, tmp_path_factory):
    root = tmp_path_factory.mktemp(f"deep_{request.param}")
    env = {
        "TINA4_DEBUG": "false",
        "TINA4_LOG_DIR": str(root / "logs"),
        "TINA4_DEFAULT_WEBSERVER": "true" if request.param == "builtin" else "false",
    }
    proc, port = boot_child_server(root, _write_app, extra_env=env, log_dir=root / "logs",
                                   unset_env=("TINA4_DEFAULT_WEBSERVER",))
    try:
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _send(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        conn.close()


def test_a_json_body_too_deep_for_the_parser_reaches_the_route_as_malformed_json(port):
    status, body = _send(port, "POST", "/deep/echo", b"[" * DEPTH + b"]" * DEPTH)
    assert status == 200
    assert body == {"type": "str", "length": DEPTH * 2}
    assert _send(port, "GET", "/deep/alive") == (200, {"alive": True})


def test_a_json_body_the_parser_can_follow_still_parses(port):
    status, body = _send(port, "POST", "/deep/echo", b"[" * 40 + b"]" * 40)
    assert (status, body) == (200, {"type": "list", "length": None})


def test_parse_body_reads_a_too_deep_json_body_as_its_raw_text():
    raw = b"[" * DEPTH + b"]" * DEPTH
    assert _parse_body(raw, "application/json") == raw.decode()
