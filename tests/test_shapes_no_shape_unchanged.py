# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AC-1 of shapes (feature 143, ADR-0124, case SHP-01): an app that declares no
shape answers byte for byte as it did before shapes existed.

tests/fixtures/shapes_no_shape_recording.json was recorded by THIS file on the
release before shapes (v3 at 0c0c5a0b, 3.13.173), by running it there with
TINA4_SHAPES_RECORD set to the recording's path. Here it replays the same
requests from shapes_contract.json against the same app on the built-in server
and uvicorn, and compares status, every header and the body bytes. Only the
values that change per request are blanked: the Date header and the
Content-Security-Policy nonce. Each request sends a fixed X-Request-ID, which
the framework honours, so the request id is compared too.

This module imports nothing from tina4_python.shapes on purpose, so the same
file runs on the release before shapes. A real child server and a real socket;
nothing mocked.
"""
import http.client
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from conftest import boot_child_server

FIXTURES = Path(__file__).parent / "fixtures"
CASE = next(case for inv in json.loads((FIXTURES / "shapes_contract.json").read_text(encoding="utf-8"))["invariants"]
            for case in inv["cases"] if case["id"] == "SHP-01")
RECORDING = FIXTURES / "shapes_no_shape_recording.json"
VOLATILE = {"date"}
REQUEST_ID = "shapes-ac1"
NONCE = re.compile(r"'nonce-[^']+'")

APP_ROUTES = r'''
from tina4_python.core.router import Router

Router.get("/plain/hello", lambda request, response: response({"hello": "world"}))
Router.post("/plain/echo", lambda request, response: response({"body": request.body}), auth_required=False)
'''


def _write_app(project: Path, port: int) -> None:
    (project / "src" / "routes" / "plain.py").write_text(APP_ROUTES, encoding="utf-8")
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


def _send(port, spec):
    path = "/swagger/openapi.json" if spec["path"].startswith("the app's OpenAPI") else spec["path"]
    # A fixed request id: the framework honours it, so the id in a 404 body and
    # the X-Request-ID header are compared too instead of blanked.
    headers = {"Accept": "application/json", "X-Request-ID": REQUEST_ID}
    body = None
    if "json" in spec:
        body = json.dumps(spec["json"]).encode()
        headers["Content-Type"] = "application/json"
    elif "raw" in spec:
        body = spec["raw"].encode()
        headers["Content-Type"] = spec["content_type"]
    elif "nested_list_depth" in spec:
        n = spec["nested_list_depth"]
        body = b"[" * n + b"]" * n
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(spec["method"], path, body=body, headers=headers)
        resp = conn.getresponse()
        kept = [[name.lower(), NONCE.sub("'nonce-*'", value)] for name, value in resp.getheaders()
                if name.lower() not in VOLATILE]
        return {"request": spec, "status": resp.status, "headers": kept,
                "body": resp.read().decode("utf-8", errors="backslashreplace")}
    finally:
        conn.close()


def _record(kind, tmp_path_factory):
    root = tmp_path_factory.mktemp(f"noshape_{kind}")
    env = {
        "TINA4_DEBUG": "false",
        "TINA4_SWAGGER_ENABLED": "true",
        "TINA4_SWAGGER_SERVERS": "http://127.0.0.1",
        "TINA4_LOG_DIR": str(root / "logs"),
        "TINA4_DEFAULT_WEBSERVER": "true" if kind == "builtin" else "false",
    }
    proc, port = boot_child_server(root, _write_app, extra_env=env, log_dir=root / "logs",
                                   unset_env=("TINA4_DEFAULT_WEBSERVER",))
    try:
        return [_send(port, spec) for spec in CASE["then"]["recorded_requests"]]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.mark.parametrize("kind", ["builtin", "uvicorn"])
def test_an_app_that_declares_no_shape_answers_byte_for_byte_as_before(kind, tmp_path_factory):
    answers = _record(kind, tmp_path_factory)
    target = os.environ.get("TINA4_SHAPES_RECORD")
    if target:
        # Run on the release before shapes to make the recording, never in CI.
        recorded = json.loads(Path(target).read_text(encoding="utf-8")) if Path(target).exists() else {}
        recorded[kind] = answers
        Path(target).write_bytes((json.dumps(recorded, indent=1, ensure_ascii=True) + "\n").encode())
    recorded = json.loads(RECORDING.read_text(encoding="utf-8"))[kind]
    assert len(answers) == len(recorded)
    for now, before in zip(answers, recorded):
        assert now == before, now["request"]
