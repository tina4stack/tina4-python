# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Routes are matched on the path as it arrived, not on its decoded form.

An ASGI server hands the app ``scope["path"]`` ALREADY percent-decoded. The
router used to match on it, so:

* an encoded slash crossed a segment boundary - ``/f/a%2Fb`` matched
  ``/f/{x}/{y}`` with ``x="a"``, ``y="b"`` (a request can pick which route
  answers it by encoding its slashes);
* the route regex ended in ``$``, which in Python's ``re`` also matches just
  before a trailing newline - ``/admin%0A`` reached ``/admin``.

The router now matches on ``scope["raw_path"]`` (falling back to ``path`` only
when a server sends none), decodes each captured param once with ``unquote``
(never ``unquote_plus``: ``+`` is a literal in a path) and anchors with ``\\Z``.
Node and Ruby already behave this way.

Every case runs against a REAL uvicorn server in this process (real socket,
uvicorn's own decoding of the request line) and the built-in dev server in a
REAL child process. No mocks.
"""
from __future__ import annotations

import http.client
import subprocess
import threading
import time
from pathlib import Path

import pytest

from conftest import boot_child_server, free_port, port_open
from tina4_python.core.router import Router, get, websocket


# --------------------------------------------------------------------------- #
# Routes under test
# --------------------------------------------------------------------------- #

def _register_routes() -> None:
    @get("/__rp/admin")
    async def _admin(request, response):
        return response({"route": "admin"})

    # Two-segment route registered FIRST, so before the fix it won the race for
    # an encoded-slash request that belongs to the one-segment route.
    @get("/__rp/f/{x}/{y}")
    async def _two(request, response):
        return response({"route": "two", "x": request.params["x"], "y": request.params["y"]})

    @get("/__rp/f/{x}")
    async def _one(request, response):
        return response({"route": "one", "x": request.params["x"]})

    @get("/__rp/n/{id:int}")
    async def _typed(request, response):
        return response({"route": "typed", "id": request.params["id"]})

    @get("/__rp/rest/{p:path}")
    async def _rest(request, response):
        return response({"route": "rest", "p": request.params["p"]})

    @get("/__rp/café")
    async def _unicode(request, response):
        return response({"route": "unicode"})


# --------------------------------------------------------------------------- #
# A real uvicorn server, in-process
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def uvicorn_port():
    import uvicorn
    from tina4_python.core.server import app

    _register_routes()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", lifespan="off",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not port_open(port) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert port_open(port), "uvicorn did not start"
    yield port
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _routes_present():
    # Re-register per test: other suites clear the registry between tests.
    _register_routes()


def _get(port: int, target: str) -> tuple[int, str]:
    """A REAL GET whose request-target goes on the wire byte for byte."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest("GET", target, skip_accept_encoding=True)
        conn.putheader("Accept", "application/json")
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def _json(body: str) -> dict:
    import json
    return json.loads(body)


# --------------------------------------------------------------------------- #
# Through a real uvicorn server
# --------------------------------------------------------------------------- #

class TestTrailingNewlineDoesNotMatch:
    def test_admin_still_matches(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/admin")
        assert status == 200 and _json(body)["route"] == "admin"

    def test_admin_with_trailing_slash_still_matches(self, uvicorn_port):
        status, _ = _get(uvicorn_port, "/__rp/admin/")
        assert status == 200

    def test_encoded_newline_after_admin_is_404(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/admin%0A")
        assert status == 404, f"/admin%0A must not reach /admin, got {status} {body[:200]}"

    def test_encoded_newline_after_trailing_slash_is_404(self, uvicorn_port):
        status, _ = _get(uvicorn_port, "/__rp/admin/%0A")
        assert status == 404


class TestEncodedSlashStaysInsideItsSegment:
    def test_encoded_slash_reaches_the_one_segment_route(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/f/a%2Fb")
        assert status == 200, body[:200]
        data = _json(body)
        assert data["route"] == "one", f"%2F crossed a segment: {data}"
        assert data["x"] == "a/b"

    def test_lowercase_encoded_slash_too(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/f/a%2fb")
        assert status == 200
        assert _json(body) == {"route": "one", "x": "a/b"}

    def test_a_real_slash_still_reaches_the_two_segment_route(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/f/a/b")
        assert status == 200
        assert _json(body) == {"route": "two", "x": "a", "y": "b"}

    def test_path_param_decodes_encoded_slash(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/rest/a%2Fb/c")
        assert status == 200
        assert _json(body)["p"] == "a/b/c"


class TestParamDecoding:
    def test_percent_20_decodes_to_a_space(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/f/a%20b")
        assert status == 200
        assert _json(body) == {"route": "one", "x": "a b"}

    def test_plus_stays_plus(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/f/a+b")
        assert status == 200
        assert _json(body) == {"route": "one", "x": "a+b"}

    def test_decoded_exactly_once(self, uvicorn_port):
        # %252F is an encoded "%2F" - one decode gives the three characters
        # "%2F", never a slash.
        status, body = _get(uvicorn_port, "/__rp/f/a%252Fb")
        assert status == 200
        assert _json(body) == {"route": "one", "x": "a%2Fb"}

    def test_utf8_param_decodes(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/f/caf%C3%A9")
        assert status == 200
        assert _json(body)["x"] == "café"

    def test_typed_int_param_still_casts(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/n/42")
        assert status == 200
        assert _json(body) == {"route": "typed", "id": 42}

    def test_typed_int_param_refuses_a_newline(self, uvicorn_port):
        status, _ = _get(uvicorn_port, "/__rp/n/42%0A")
        assert status == 404

    def test_encoded_unicode_static_route_still_matches(self, uvicorn_port):
        status, body = _get(uvicorn_port, "/__rp/caf%C3%A9")
        assert status == 200
        assert _json(body)["route"] == "unicode"


class TestStaticTraversalStillRefused:
    @pytest.fixture
    def public_dir(self, tmp_path, monkeypatch):
        pub = tmp_path / "pub"
        (pub / "css").mkdir(parents=True)
        (pub / "css" / "app.css").write_text("body{color:green}")
        (tmp_path / "secret.env").write_text("NOT_FOR_THE_WEB=1")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))
        return pub

    def test_static_file_still_served(self, uvicorn_port, public_dir):
        status, body = _get(uvicorn_port, "/css/app.css")
        assert status == 200 and "color:green" in body

    @pytest.mark.parametrize("target", [
        "/..%2Fsecret.env",
        "/css/..%2F..%2Fsecret.env",
        "/%2E%2E%2Fsecret.env",
        "/..%5Csecret.env",
        "/css/..%5C..%5Csecret.env",
    ])
    def test_encoded_traversal_is_refused(self, uvicorn_port, public_dir, target):
        status, body = _get(uvicorn_port, target)
        assert status == 404, f"{target} -> {status}"
        assert "NOT_FOR_THE_WEB" not in body


# --------------------------------------------------------------------------- #
# The router's own surface (WebSocket matching and Allow building share it)
# --------------------------------------------------------------------------- #

class TestRouterSurface:
    def test_methods_allowed_ignores_trailing_newline(self):
        assert Router.methods_allowed_for_path("/__rp/admin") != []
        assert Router.methods_allowed_for_path("/__rp/admin%0A") == []
        # A path handed over already decoded carries the newline itself.
        assert Router.methods_allowed_for_path("/__rp/admin\n") == []

    def test_match_refuses_a_literal_trailing_newline(self):
        assert Router.match("GET", "/__rp/admin")[0] is not None
        assert Router.match("GET", "/__rp/admin\n")[0] is None
        assert Router.match("GET", "/__rp/admin/\n")[0] is None

    def test_websocket_route_encoded_slash_stays_in_segment(self):
        @websocket("/__rp/ws/{x}/{y}")
        async def _ws_two(connection, event, data):
            pass

        route, _ = Router.match_ws("/__rp/ws/a%2Fb")
        assert route is None
        route, params = Router.match_ws("/__rp/ws/a%20b/c")
        assert route is not None
        assert params == {"x": "a b", "y": "c"}

    def test_websocket_route_trailing_newline_does_not_match(self):
        @websocket("/__rp/ws-one")
        async def _ws_one(connection, event, data):
            pass

        assert Router.match_ws("/__rp/ws-one")[0] is not None
        assert Router.match_ws("/__rp/ws-one%0A")[0] is None
        assert Router.match_ws("/__rp/ws-one\n")[0] is None


# --------------------------------------------------------------------------- #
# A real child process: `python app.py`, on the built-in webserver (its own
# HTTP -> ASGI bridge) and on the production ASGI server it picks (uvicorn)
# --------------------------------------------------------------------------- #

_CHILD_APP = (
    "from tina4_python.core import run\n"
    "from tina4_python.core.router import get\n\n"
    "@get('/__rp/admin')\n"
    "async def admin(request, response):\n"
    "    return response({'route': 'admin'})\n\n"
    "@get('/__rp/f/{x}/{y}')\n"
    "async def two(request, response):\n"
    "    return response({'route': 'two', 'x': request.params['x'], 'y': request.params['y']})\n\n"
    "@get('/__rp/f/{x}')\n"
    "async def one(request, response):\n"
    "    return response({'route': 'one', 'x': request.params['x']})\n\n"
    "run()\n"
)


@pytest.fixture(scope="module", params=["builtin", "production"])
def child_port(request, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp(f"rawpath_{request.param}")
    pub = tmp_path / "pub"
    (pub / "css").mkdir(parents=True)
    (pub / "css" / "app.css").write_text("body{color:green}")
    (tmp_path / "secret.env").write_text("NOT_FOR_THE_WEB=1")

    env = {"TINA4_PUBLIC_DIR": str(pub)}
    if request.param == "builtin":
        env["TINA4_DEFAULT_WEBSERVER"] = "true"

    def write_app(proj: Path, port: int) -> None:
        (proj / "app.py").write_text(_CHILD_APP, encoding="utf-8")

    proc, port = boot_child_server(tmp_path, write_app, extra_env=env)
    yield port
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


class TestChildServer:
    def test_admin_and_encoded_newline(self, child_port):
        assert _get(child_port, "/__rp/admin")[0] == 200
        assert _get(child_port, "/__rp/admin%0A")[0] == 404

    def test_encoded_slash_reaches_one_segment_route(self, child_port):
        status, body = _get(child_port, "/__rp/f/a%2Fb")
        assert status == 200
        assert _json(body) == {"route": "one", "x": "a/b"}

    def test_param_decoding(self, child_port):
        assert _json(_get(child_port, "/__rp/f/a%20b")[1]) == {"route": "one", "x": "a b"}
        assert _json(_get(child_port, "/__rp/f/a+b")[1]) == {"route": "one", "x": "a+b"}
        assert _json(_get(child_port, "/__rp/f/a/b")[1]) == {"route": "two", "x": "a", "y": "b"}

    def test_static_still_served_and_traversal_refused(self, child_port):
        status, body = _get(child_port, "/css/app.css")
        assert status == 200 and "color:green" in body
        for target in ("/..%2Fsecret.env", "/css/..%2F..%2Fsecret.env", "/..%5Csecret.env"):
            status, body = _get(child_port, target)
            assert status == 404, f"{target} -> {status}"
            assert "NOT_FOR_THE_WEB" not in body
