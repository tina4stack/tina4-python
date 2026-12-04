# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A per-route request-body limit: ``@max_body_size(n)`` / ``.max_body_size(n)``.

TINA4_MAX_UPLOAD_SIZE was one global cap, enforced while the body is read and
before routing. An app that accepts large uploads had to raise it for EVERY
route, so a JSON endpoint would also buffer a 140MB body. Now the global value
can stay small and only the upload routes raise it.

The route is matched from the request head, before a body byte is read, so a
route's cap is enforced the same way the global one is: a declared length over
it is refused unread, and a chunked body is counted as it arrives.

No mocks: a real child server on a real loopback socket, run on both the
built-in server and uvicorn (the ASGI path).
"""
import http.client
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import _TEST_SECRET, child_pythonpath, free_port

from tina4_python.core.router import Router, max_body_size, post

GLOBAL_LIMIT = 65_536          # 64KB: the small default for ordinary routes
UPLOAD_LIMIT = 2_097_152       # 2MB: raised on the upload routes only
TINY_LIMIT = 16


def _write_project(root: Path, port: int) -> None:
    (root / "src" / "routes").mkdir(parents=True, exist_ok=True)
    (root / "src" / "routes" / "routes.py").write_text(
        "from tina4_python.core.router import Router, post, put, noauth, max_body_size\n"
        "\n"
        "@post('/api/json')\n"
        "@noauth()\n"
        "async def json_route(request, response):\n"
        "    return response({'bytes': len(request.raw_body)}, 200)\n"
        "\n"
        f"@max_body_size({UPLOAD_LIMIT})\n"
        "@post('/upload')\n"
        "@noauth()\n"
        "async def upload(request, response):\n"
        "    return response({'bytes': len(request.raw_body)}, 200)\n"
        "\n"
        # Decorator BELOW the route decorator: applied before registration.
        "@put('/files/{id}')\n"
        "@noauth()\n"
        f"@max_body_size({UPLOAD_LIMIT})\n"
        "async def put_file(request, response):\n"
        "    return response({'bytes': len(request.raw_body)}, 200)\n"
        "\n"
        "async def tiny(request, response):\n"
        "    return response({'bytes': len(request.raw_body)}, 200)\n"
        "\n"
        f"Router.post('/tiny', tiny).no_auth().max_body_size({TINY_LIMIT})\n"
    )
    (root / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n"
    )


def _boot(root: Path, port: int, builtin: bool) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({
        "TINA4_OVERRIDE_CLIENT": "true",
        "TINA4_DEBUG": "false",
        "TINA4_NO_BROWSER": "true",
        # The module-scoped server boots before conftest's per-test secret fixture.
        "TINA4_SECRET": _TEST_SECRET,
        "PYTHONPATH": child_pythonpath(),
        "TINA4_PORT": str(port),
        "TINA4_MAX_UPLOAD_SIZE": str(GLOBAL_LIMIT),
        "TINA4_DEFAULT_WEBSERVER": "true" if builtin else "false",
    })
    proc = subprocess.Popen(
        [sys.executable, "app.py"],
        cwd=str(root), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return proc
        except OSError:
            if proc.poll() is not None:
                raise AssertionError(f"child server died:\n{proc.stdout.read()}")
            time.sleep(0.2)
    proc.terminate()
    raise AssertionError("child server never bound the port")


def _send(port: int, path: str, body: bytes, method: str = "POST"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(method, path, body=body,
                     headers={"Content-Type": "application/octet-stream"})
        res = conn.getresponse()
        return res.status, res.read().decode(errors="replace")
    except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
        return None, ""  # refused and closed while we were still writing
    finally:
        conn.close()


def _send_chunked(port: int, path: str, total: int, block: int = 16_384):
    """No Content-Length: only a running count can stop this body."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        sent = 0
        try:
            while sent < total:
                n = min(block, total - sent)
                conn.send(b"%x\r\n" % n + b"a" * n + b"\r\n")
                sent += n
            conn.send(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            return None, ""
        res = conn.getresponse()
        return res.status, res.read().decode(errors="replace")
    except (http.client.RemoteDisconnected, ConnectionResetError):
        return None, ""
    finally:
        conn.close()


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def server(request, tmp_path_factory):
    builtin = request.param == "builtin"
    if not builtin:
        pytest.importorskip("uvicorn")
    root = tmp_path_factory.mktemp(f"body-limit-{request.param}")
    port = free_port()
    _write_project(root, port)
    proc = _boot(root, port, builtin)
    try:
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


class TestRouteBodyLimit:
    def test_ordinary_route_refuses_a_body_over_the_global_limit(self, server):
        """AC-1: a large body on a non-upload route is refused with 413."""
        status, body = _send(server, "/api/json", b"a" * (GLOBAL_LIMIT * 4))
        assert status == 413, f"expected 413, got {status}: {body[:300]}"
        assert "TINA4_MAX_UPLOAD_SIZE" in body

    def test_ordinary_route_serves_a_body_under_the_global_limit(self, server):
        status, body = _send(server, "/api/json", b"a" * 1024)
        assert status == 200, f"expected 200, got {status}: {body[:300]}"
        assert '"bytes":1024' in body.replace(" ", "")

    def test_upload_route_accepts_a_body_far_over_the_global_limit(self, server):
        """AC-2: uploads still accept large bodies."""
        size = UPLOAD_LIMIT - 1024  # 32x the global limit
        status, body = _send(server, "/upload", b"a" * size)
        assert status == 200, f"expected 200, got {status}: {body[:300]}"
        assert f'"bytes":{size}' in body.replace(" ", "")

    def test_upload_route_still_refuses_a_body_over_its_own_limit(self, server):
        status, body = _send(server, "/upload", b"a" * (UPLOAD_LIMIT + 1))
        assert status in (413, None), f"expected 413, got {status}: {body[:300]}"
        if status == 413:
            assert "max_body_size" in body

    def test_decorator_below_the_route_decorator_also_applies(self, server):
        size = GLOBAL_LIMIT * 8
        status, body = _send(server, "/files/42", b"a" * size, method="PUT")
        assert status == 200, f"expected 200, got {status}: {body[:300]}"

    def test_chained_route_ref_can_lower_the_limit(self, server):
        status, _ = _send(server, "/tiny", b"a" * TINY_LIMIT)
        assert status == 200
        status, body = _send(server, "/tiny", b"a" * (TINY_LIMIT + 1))
        assert status == 413, f"expected 413, got {status}: {body[:300]}"

    def test_chunked_body_uses_the_route_limit(self, server):
        status, body = _send_chunked(server, "/upload", GLOBAL_LIMIT * 4)
        assert status == 200, f"expected 200, got {status}: {body[:300]}"
        status, _ = _send_chunked(server, "/api/json", GLOBAL_LIMIT * 4)
        assert status in (413, None), f"expected 413 (or an early close), got {status}"

    def test_unmatched_path_keeps_the_global_limit(self, server):
        status, _ = _send(server, "/nowhere", b"a" * (GLOBAL_LIMIT * 4))
        assert status in (413, None), f"expected 413, got {status}"


class TestMaxBodySizeRegistration:
    def setup_method(self):
        self._saved = list(Router.get_routes())

    def teardown_method(self):
        Router.clear()
        for route in self._saved:
            Router.get_routes().append(route)

    def test_route_without_a_limit_reports_none(self):
        async def h(request, response):
            return response("ok")
        Router.post("/body-limit/none", h)
        assert Router.body_limit("POST", "/body-limit/none") is None

    def test_limit_follows_the_matched_route_and_its_params(self):
        @max_body_size(1234)
        @post("/body-limit/{id}")
        async def h(request, response):
            return response("ok")
        assert Router.body_limit("POST", "/body-limit/7") == 1234
        assert Router.body_limit("GET", "/body-limit/7") is None

    @pytest.mark.parametrize("bad", [-1, 1.5, "10", True, None])
    def test_invalid_limit_is_refused(self, bad):
        with pytest.raises(ValueError):
            max_body_size(bad)
