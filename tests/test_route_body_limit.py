# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A per-route request-body limit: ``@max_body_size(n)`` / ``.max_body_size(n)``.

ADR-0121, contract invariant ``route-body-limit`` in
tina4-documentation/plan/v3/fixtures/http_hardening_contract.json. Every case
name of that invariant is a test name below.

TINA4_MAX_UPLOAD_SIZE was one global cap, enforced while the body is read and
before routing. An app that accepts large uploads had to raise it for EVERY
route, so a JSON endpoint would also buffer a 140MB body. Now the global value
can stay small and only the upload routes raise it.

The route is matched from the request head, before a body byte is read, so a
route's cap is enforced the same way the global one is: a declared length over
it is refused unread, and a chunked body is counted as it arrives.

No mocks: a real child server on a real loopback socket, run on both the
built-in server and uvicorn (the ASGI path). The refusals are read off the
wire: a declared length over a cap is sent as a request head with NO body, so
the only way to get the 413 is for the server to answer before reading one.
"""
import http.client
import json
import re
import socket
import subprocess

import pytest
from conftest import boot_child_server

from tina4_python.core.router import RouteGroup, Router, max_body_size, post, put

GLOBAL_LIMIT = 65_536          # 64KB: TINA4_MAX_UPLOAD_SIZE for ordinary routes
UPLOAD_LIMIT = 2_097_152       # 2MB: raised on the upload routes only
TINY_LIMIT = 16                # lowered on /tiny
GLOBAL_SOURCE = "TINA4_MAX_UPLOAD_SIZE"
ROUTE_SOURCE = "the route's max_body_size"

SECURITY_HEADERS = ("x-frame-options", "x-content-type-options", "content-security-policy",
                    "referrer-policy", "x-xss-protection", "permissions-policy")

# Every way a route can carry a limit. Each one raises the cap to UPLOAD_LIMIT
# on the (method, path) listed; the child app below declares them.
DECLARATION_FORMS = {
    "decorator above the route decorator": ("POST", "/upload"),
    "decorator below the route decorator": ("PUT", "/files/42"),
    "decorator above stacked route decorators, first route": ("POST", "/stacked/a"),
    "decorator above stacked route decorators, second route": ("PUT", "/stacked/b"),
    "decorator between stacked route decorators, outer route": ("POST", "/between/a"),
    "decorator between stacked route decorators, inner route": ("PUT", "/between/b"),
    "route decorator option": ("POST", "/option"),
    "RouteRef chain": ("POST", "/chain"),
    "Router option": ("POST", "/router-option"),
    "RouteGroup chain": ("POST", "/grp/upload"),
}

ROUTES = f"""
import sys

from tina4_python.core.router import Router, get, post, put, noauth, max_body_size


async def echo(request, response):
    return response({{'bytes': len(request.raw_body)}}, 200)


@get('/ping')
async def ping(request, response):
    return response({{'ok': True}}, 200)


@post('/api/json')
@noauth()
async def json_route(request, response):
    return await echo(request, response)


@max_body_size({UPLOAD_LIMIT})
@post('/upload')
@noauth()
async def upload(request, response):
    return await echo(request, response)


@put('/files/{{id}}')
@noauth()
@max_body_size({UPLOAD_LIMIT})
async def put_file(request, response):
    return await echo(request, response)


@max_body_size({UPLOAD_LIMIT})
@post('/stacked/a')
@put('/stacked/b')
@noauth()
async def stacked(request, response):
    return await echo(request, response)


@post('/between/a')
@max_body_size({UPLOAD_LIMIT})
@put('/between/b')
@noauth()
async def between(request, response):
    return await echo(request, response)


@post('/option', max_body_size={UPLOAD_LIMIT})
@noauth()
async def option(request, response):
    return await echo(request, response)


async def chain(request, response):
    return await echo(request, response)


async def router_option(request, response):
    return await echo(request, response)


async def group_upload(request, response):
    return await echo(request, response)


async def tiny(request, response):
    return await echo(request, response)


async def no_body(request, response):
    return await echo(request, response)


Router.post('/chain', chain).no_auth().max_body_size({UPLOAD_LIMIT})
Router.post('/router-option', router_option, max_body_size={UPLOAD_LIMIT}).no_auth()
Router.group('/grp', lambda group: group.post('/upload', group_upload).no_auth()
             .max_body_size({UPLOAD_LIMIT}))
Router.post('/tiny', tiny).no_auth().max_body_size({TINY_LIMIT})
Router.post('/no-body', no_body).no_auth().max_body_size(0)


# Secured (no @noauth): the limit is decided from the head, before the auth gate.
@max_body_size({UPLOAD_LIMIT})
@post('/secure-upload')
async def secure_upload(request, response):
    return await echo(request, response)


# Count every call to Router.match - read-only observation through
# sys.monitoring (PEP 669); nothing in the framework is replaced or wrapped.
_MATCHES = [0]
_TOOL = sys.monitoring.PROFILER_ID
sys.monitoring.use_tool_id(_TOOL, 'route-body-limit-test')


def _count_match(code, offset):
    _MATCHES[0] += 1


sys.monitoring.register_callback(_TOOL, sys.monitoring.events.PY_START, _count_match)
sys.monitoring.set_local_events(_TOOL, Router.match.__code__, sys.monitoring.events.PY_START)


@get('/match-count')
async def match_count(request, response):
    return response({{'matches': _MATCHES[0]}}, 200)
"""


def _write_app(project, port):
    (project / "src" / "routes" / "routes.py").write_text(ROUTES)
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n"
    )


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def server(request, tmp_path_factory):
    builtin = request.param == "builtin"
    env = {
        "TINA4_DEBUG": "false",
        "TINA4_MAX_UPLOAD_SIZE": str(GLOBAL_LIMIT),
        "TINA4_DEFAULT_WEBSERVER": "true" if builtin else "false",
    }
    root = tmp_path_factory.mktemp(f"body-limit-{request.param}")
    proc, port = boot_child_server(root, _write_app, extra_env=env, log_dir=root / "logs")
    try:
        yield {"port": port, "builtin": builtin}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


# ── Wire helpers ────────────────────────────────────────────────────────────


class Answer:
    """One HTTP response read off the socket."""

    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    def text(self):
        return self.body.decode("utf-8", errors="replace")

    def __repr__(self):
        return f"<Answer {self.status} {self.headers} {self.body[:300]!r}>"


def _read_answer(sock) -> Answer:
    """Read one response: the head, then exactly Content-Length body bytes."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            raise AssertionError(f"connection closed before a response head: {data!r}")
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    while len(body) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk
    return Answer(status, headers, body[:length])


def _exchange(port, raw: bytes, timeout: float = 15.0) -> Answer:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(raw)
        return _read_answer(sock)


def _head(method, path, extra="") -> bytes:
    return (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n"
            f"Content-Type: application/octet-stream\r\n{extra}\r\n").encode()


def _declare_only(port, method, path, length) -> Answer:
    """Send a request head declaring ``length`` body bytes, and NO body.

    The server can only answer this before reading the body, because the body
    never comes: a server that tried to read it would sit until its request
    timeout instead.
    """
    return _exchange(port, _head(method, path, f"Content-Length: {length}\r\n"))


def _send(port, method, path, body: bytes) -> Answer:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(method, path, body=body,
                     headers={"Content-Type": "application/octet-stream"})
        res = conn.getresponse()
        return Answer(res.status, {k.lower(): v for k, v in res.getheaders()}, res.read())
    finally:
        conn.close()


def _send_chunked(port, path, sizes) -> Answer:
    """A chunked body (no Content-Length): only a running count can stop it.

    The whole body is sent before the response is read. Each case stops at the
    chunk that crosses the cap, so the client is never still mid-send when the
    server answers, and the 413 is read off the socket rather than inferred
    from a reset.
    """
    body = b"".join(b"%x\r\n" % n + b"a" * n + b"\r\n" for n in sizes) + b"0\r\n\r\n"
    return _exchange(port, _head("POST", path, "Transfer-Encoding: chunked\r\n") + body)


def _bytes_served(answer: Answer) -> int:
    return json.loads(answer.text())["bytes"]


def _body_413(size, limit, source) -> str:
    return json.dumps({"error": f"Request body ({size} bytes) exceeds {source} ({limit} bytes)"},
                      separators=(",", ":"))


def _assert_413(answer: Answer, size, limit, source):
    assert answer.status == 413, answer
    assert answer.text() == _body_413(size, limit, source), answer


def _match_count(port) -> int:
    return json.loads(_send(port, "GET", "/match-count", b"").text())["matches"]


def _matches_during(port, request) -> int:
    """How many times Router.match ran for ``request`` alone.

    Two back-to-back reads of the counter measure what one counter request
    costs; that is subtracted from a read / request / read sequence.
    """
    first = _match_count(port)
    second = _match_count(port)
    baseline = second - first
    before = _match_count(port)
    request()
    after = _match_count(port)
    return after - before - baseline


# ── The ten contract cases, on both servers ────────────────────────────────


class TestRouteBodyLimit:
    def test_a_route_without_a_limit_refuses_a_body_over_the_global_limit(self, server):
        size = GLOBAL_LIMIT * 4
        answer = _declare_only(server["port"], "POST", "/api/json", size)
        _assert_413(answer, size, GLOBAL_LIMIT, GLOBAL_SOURCE)

    def test_a_route_without_a_limit_serves_a_body_under_the_global_limit(self, server):
        answer = _send(server["port"], "POST", "/api/json", b"a" * 1024)
        assert answer.status == 200, answer
        assert _bytes_served(answer) == 1024

    def test_a_route_with_a_raised_limit_accepts_a_body_over_the_global_limit(self, server):
        size = UPLOAD_LIMIT - 1024  # 32x the global limit
        answer = _send(server["port"], "POST", "/upload", b"a" * size)
        assert answer.status == 200, answer
        assert _bytes_served(answer) == size

    def test_a_route_refuses_a_declared_body_over_its_own_limit_before_reading_it(self, server):
        size = UPLOAD_LIMIT + 1
        answer = _declare_only(server["port"], "POST", "/upload", size)
        _assert_413(answer, size, UPLOAD_LIMIT, ROUTE_SOURCE)

    def test_a_route_can_lower_the_limit_below_the_global_limit(self, server):
        port = server["port"]
        answer = _send(port, "POST", "/tiny", b"a" * TINY_LIMIT)
        assert answer.status == 200, answer
        assert _bytes_served(answer) == TINY_LIMIT
        # Well under the global cap, over the route's own.
        _assert_413(_declare_only(port, "POST", "/tiny", TINY_LIMIT + 1),
                    TINY_LIMIT + 1, TINY_LIMIT, ROUTE_SOURCE)
        _assert_413(_send(port, "POST", "/tiny", b"a" * (TINY_LIMIT + 1)),
                    TINY_LIMIT + 1, TINY_LIMIT, ROUTE_SOURCE)

    def test_a_route_limit_of_zero_takes_no_body(self, server):
        port = server["port"]
        answer = _send(port, "POST", "/no-body", b"")
        assert answer.status == 200, answer
        assert _bytes_served(answer) == 0
        _assert_413(_declare_only(port, "POST", "/no-body", 1), 1, 0, ROUTE_SOURCE)

    def test_a_chunked_body_is_counted_against_the_route_limit(self, server):
        port = server["port"]
        # Raised: four times the global cap, chunked, is served whole.
        answer = _send_chunked(port, "/upload", [16_384] * 16)
        assert answer.status == 200, answer
        assert _bytes_served(answer) == GLOBAL_LIMIT * 4
        # Lowered: one 64-byte chunk passes the route's 16 bytes.
        answer = _send_chunked(port, "/tiny", [64])
        assert answer.status == 413, answer
        counted = re.fullmatch(
            r'\{"error":"Request body \((\d+) bytes\) exceeds the route\'s max_body_size '
            r'\(16 bytes\)"\}', answer.text())
        assert counted, answer
        assert TINY_LIMIT < int(counted.group(1)) <= 64, answer

    def test_a_chunked_body_on_a_route_without_a_limit_is_counted_against_the_global_limit(
            self, server):
        answer = _send_chunked(server["port"], "/api/json", [16_384] * 5)
        assert answer.status == 413, answer
        assert re.fullmatch(
            r'\{"error":"Request body \(\d+ bytes\) exceeds TINA4_MAX_UPLOAD_SIZE '
            r'\(65536 bytes\)"\}', answer.text()), answer

    def test_an_unmatched_path_keeps_the_global_limit(self, server):
        port = server["port"]
        size = GLOBAL_LIMIT + 1
        _assert_413(_declare_only(port, "POST", "/nowhere", size), size, GLOBAL_LIMIT, GLOBAL_SOURCE)
        # A method the raised route does not answer is unmatched too.
        _assert_413(_declare_only(port, "PATCH", "/upload", size), size, GLOBAL_LIMIT, GLOBAL_SOURCE)

    def test_the_413_over_a_route_limit_names_the_routes_max_body_size(self, server):
        size = UPLOAD_LIMIT * 2
        answer = _declare_only(server["port"], "POST", "/upload", size)
        assert answer.status == 413, answer
        # Byte for byte the contract's second 413 wording.
        assert answer.body == (
            b'{"error":"Request body (4194304 bytes) exceeds the route\'s max_body_size '
            b'(2097152 bytes)"}'), answer
        # And the ADR-0068 transport shape.
        assert answer.headers.get("content-type", "").startswith("application/json"), answer
        assert int(answer.headers["content-length"]) == len(answer.body), answer
        for name in SECURITY_HEADERS:
            assert answer.headers.get(name), f"{name} missing: {answer}"
        assert "strict-transport-security" not in answer.headers, answer
        if server["builtin"]:
            assert answer.headers.get("connection", "").lower() == "close", answer

    @pytest.mark.parametrize("form", sorted(DECLARATION_FORMS))
    def test_every_route_declaration_form_can_set_the_limit(self, server, form):
        port = server["port"]
        method, path = DECLARATION_FORMS[form]
        size = GLOBAL_LIMIT * 4
        answer = _send(port, method, path, b"a" * size)
        assert answer.status == 200, f"{form}: {answer}"
        assert _bytes_served(answer) == size
        _assert_413(_declare_only(port, method, path, UPLOAD_LIMIT + 1),
                    UPLOAD_LIMIT + 1, UPLOAD_LIMIT, ROUTE_SOURCE)

    def test_the_limit_is_applied_before_the_auth_gate(self, server):
        """ADR-0121 s8: decided from the head, before the dispatcher runs."""
        port = server["port"]
        size = UPLOAD_LIMIT + 1
        # Over the raised cap: refused unread, before any token is asked for.
        _assert_413(_declare_only(port, "POST", "/secure-upload", size),
                    size, UPLOAD_LIMIT, ROUTE_SOURCE)
        # Under it: the body is read, then the gate refuses the missing token.
        answer = _send(port, "POST", "/secure-upload", b"a" * (GLOBAL_LIMIT * 4))
        assert answer.status == 401, answer

    def test_a_request_without_a_body_skips_the_route_lookup(self, server):
        """ADR-0121 consequence: the extra Router.match runs only for a body."""
        port = server["port"]
        no_body = _matches_during(port, lambda: _send(port, "GET", "/ping", b""))
        zero_length = _matches_during(
            port, lambda: _exchange(port, _head("POST", "/api/json", "Content-Length: 0\r\n")))
        with_body = _matches_during(port, lambda: _send(port, "POST", "/api/json", b"a" * 10))
        assert no_body >= 1, no_body  # the dispatcher still matches the route
        assert zero_length == no_body, (zero_length, no_body)
        # A body costs one lookup per reader that bounds it: the built-in
        # server's own reader and then the ASGI layer it hands the body to;
        # under uvicorn, the ASGI layer alone. Without a body, none of them.
        readers = 2 if server["builtin"] else 1
        assert with_body - no_body == readers, (with_body, no_body)


# ── Registration, in process ───────────────────────────────────────────────


class TestMaxBodySizeRegistration:
    def setup_method(self):
        self._saved = list(Router.get_routes())

    def teardown_method(self):
        Router.clear()
        for route in self._saved:
            Router.get_routes().append(route)

    def test_a_route_without_a_limit_reports_none(self):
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

    def test_every_route_declaration_form_can_set_the_limit_at_registration(self):
        @max_body_size(101)
        @post("/reg/above")
        async def above(request, response):
            return response("ok")

        @post("/reg/below")
        @max_body_size(102)
        async def below(request, response):
            return response("ok")

        @max_body_size(103)
        @post("/reg/stacked/a")
        @put("/reg/stacked/b")
        async def stacked(request, response):
            return response("ok")

        @post("/reg/between/a")
        @max_body_size(104)
        @put("/reg/between/b")
        async def between(request, response):
            return response("ok")

        @post("/reg/option", max_body_size=105)
        async def option(request, response):
            return response("ok")

        async def plain(request, response):
            return response("ok")

        Router.post("/reg/chain", plain).max_body_size(106)
        Router.put("/reg/router-option", plain, max_body_size=107)
        Router.group("/reg/grp", lambda group: group.post("/up", plain).max_body_size(108))

        expected = {
            ("POST", "/reg/above"): 101,
            ("POST", "/reg/below"): 102,
            ("POST", "/reg/stacked/a"): 103,
            ("PUT", "/reg/stacked/b"): 103,
            ("POST", "/reg/between/a"): 104,
            ("PUT", "/reg/between/b"): 104,
            ("POST", "/reg/option"): 105,
            ("POST", "/reg/chain"): 106,
            ("PUT", "/reg/router-option"): 107,
            ("POST", "/reg/grp/up"): 108,
        }
        found = {key: Router.body_limit(*key) for key in expected}
        assert found == expected

    def test_a_stacked_decorator_reaches_three_routes(self):
        @max_body_size(55)
        @post("/reg/three/a")
        @put("/reg/three/b")
        @post("/reg/three/c")
        async def three(request, response):
            return response("ok")
        assert [Router.body_limit("POST", "/reg/three/a"),
                Router.body_limit("PUT", "/reg/three/b"),
                Router.body_limit("POST", "/reg/three/c")] == [55, 55, 55]

    def test_zero_is_a_valid_limit(self):
        @max_body_size(0)
        @post("/reg/zero")
        async def zero(request, response):
            return response("ok")
        assert Router.body_limit("POST", "/reg/zero") == 0

    BAD = (-1, 1.5, 2.0, "10", True, False, None, [10])

    @pytest.mark.parametrize("bad", BAD, ids=repr)
    def test_an_invalid_limit_is_refused_at_registration(self, bad):
        with pytest.raises(ValueError, match="max_body_size"):
            max_body_size(bad)

    @pytest.mark.parametrize("bad", BAD, ids=repr)
    def test_an_invalid_limit_is_refused_on_the_route_ref_chain(self, bad):
        async def h(request, response):
            return response("ok")
        ref = Router.post("/reg/bad-chain", h)
        with pytest.raises(ValueError, match="max_body_size"):
            ref.max_body_size(bad)
        assert Router.body_limit("POST", "/reg/bad-chain") is None

    @pytest.mark.parametrize("bad", BAD, ids=repr)
    def test_an_invalid_limit_is_refused_as_a_route_option(self, bad):
        async def h(request, response):
            return response("ok")
        with pytest.raises(ValueError, match="max_body_size"):
            Router.post("/reg/bad-option", h, max_body_size=bad)
        with pytest.raises(ValueError, match="max_body_size"):
            post("/reg/bad-decorator-option", max_body_size=bad)(h)
        with pytest.raises(ValueError, match="max_body_size"):
            RouteGroup(Router, "/reg/g", []).post("/bad", h, max_body_size=bad)
        # Refused before it was registered: nothing reaches the route table.
        assert Router.match("POST", "/reg/bad-option") == (None, {})
        assert Router.match("POST", "/reg/bad-decorator-option") == (None, {})
        assert Router.match("POST", "/reg/g/bad") == (None, {})
