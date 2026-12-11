# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The signed CSRF cookie - the runner for the ADR-0119 cases of csrf_contract.json.

tests/fixtures/csrf_contract.json is a byte-identical copy of
tina4-documentation/plan/v3/fixtures/csrf_contract.json; the PHP, Ruby and Node
suites read the same file and carry the same case names.

A visitor with no session gets a form token bound to the signed tina4_csrf
cookie, and nothing is stored in the session store. A visitor with a session
keeps the session binding. A page that carries a cookie-bound token is never
cached. Every case runs against a REAL child server: real HTTP, real cookies on
real requests, the real response cache. The signature and binding are checked
with an independent HMAC, never with the framework's own helper.
"""
import base64
import hashlib
import hmac
import http.client
import json
import re
import textwrap
from pathlib import Path

import pytest

from conftest import boot_child_server

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "csrf_contract.json").read_text(encoding="utf-8"))
COOKIE = FIXTURE["csrf_cookie"]
NAME = COOKIE["name"]
SECRET = "csrf-cookie-contract-secret-0123456789abcdef"

ROUTES = textwrap.dedent('''
    from tina4_python.cache import ResponseCache
    from tina4_python.core.router import get, middleware, noauth, post


    @get("/csrf-cookie/form")
    async def form(request, response):
        return response.render("form.twig", {})


    @get("/csrf-cookie/public-form")
    async def public_form(request, response):
        response.header("Cache-Control", "public, max-age=600")
        return response.render("form.twig", {})


    @get("/csrf-cookie/login")
    async def login(request, response):
        request.session.set("user", "visitor")
        return response({"signed_in": True})


    @middleware(ResponseCache)
    @get("/csrf-cookie/cached-form")
    async def cached_form(request, response):
        return response.render("form.twig", {})


    @middleware(ResponseCache)
    @get("/csrf-cookie/cached-plain")
    async def cached_plain(request, response):
        return response({"plain": True})


    @noauth()
    @post("/csrf-cookie/contact")
    async def contact(request, response):
        return response({"sent": True})
''')


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _mac(secret: str, label: str, value: str) -> str:
    return _b64(hmac.new(secret.encode(), (label + value).encode(), hashlib.sha256).digest())


def _signature(secret, value):
    return _mac(secret, "tina4-csrf-cookie|", value)


def _binding(secret, value):
    return _mac(secret, "tina4-csrf-binding|", value)


def _claims(token):
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


class Browser:
    """One cookie jar sent with every request over a real socket."""

    def __init__(self, port):
        self.port = port
        self.cookies = {}
        self.set_cookies = []
        self.headers = {}

    def request(self, method, path, body=None, extra=None):
        headers = dict(extra or {})
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        connection.request(method, path, body=payload, headers=headers)
        reply = connection.getresponse()
        text = reply.read().decode()
        connection.close()
        self.set_cookies = [v for k, v in reply.getheaders() if k.lower() == "set-cookie"]
        self.headers = {k.lower(): v for k, v in reply.getheaders() if k.lower() != "set-cookie"}
        for value in self.set_cookies:
            name, rest = value.split("=", 1)
            self.cookies[name] = rest.split(";", 1)[0]
        return reply.status, text

    def token(self, path="/csrf-cookie/form", extra=None):
        status, text = self.request("GET", path, extra=extra)
        assert status == 200, text
        token = text.strip()
        assert re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token), token
        return token

    def csrf_set_cookie(self):
        found = [c for c in self.set_cookies if c.startswith(NAME + "=")]
        return found[0] if found else None

    def post(self, token):
        return self.request("POST", "/csrf-cookie/contact", body={"formToken": token})[0]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("csrf_cookie")
    sessions = root / "sessions"

    def write_app(project_dir, port):
        (project_dir / "src" / "routes" / "csrf_cookie_contract.py").write_text(ROUTES)
        (project_dir / "src" / "templates").mkdir(parents=True, exist_ok=True)
        (project_dir / "src" / "templates" / "form.twig").write_text("{{ form_token_value() }}")
        (project_dir / "app.py").write_text("from tina4_python.core import run\nif __name__ == '__main__':\n    run()\n")

    env = {
        "TINA4_DEBUG": "false",
        "TINA4_AUTO_MIGRATE": "false",
        "TINA4_SECRET": SECRET,
        "TINA4_CSRF": "true",
        "TINA4_SESSION_BACKEND": "file",
        "TINA4_SESSION_PATH": str(sessions),
        "TINA4_TRUSTED_PROXIES": "127.0.0.1",
        "TINA4_CACHE_BACKEND": "memory",
    }
    process, port = boot_child_server(root, write_app, extra_env=env, log_dir=root / "logs",
                                      unset_env=("TINA4_SESSION_SECURE", "TINA4_SESSION_SAMESITE"))
    try:
        yield port, sessions
    finally:
        process.terminate()
        process.wait(timeout=15)


def _stored_sessions(sessions):
    return sorted(p.name for p in sessions.glob("*")) if sessions.exists() else []


# -- csrf-anon-cookie-issued --------------------------------------------------


def test_an_anonymous_form_render_sets_the_signed_csrf_cookie(server):
    port, _ = server
    visitor = Browser(port)
    token = visitor.token()

    set_cookie = visitor.csrf_set_cookie()
    assert set_cookie, f"no {NAME} cookie in {visitor.set_cookies}"
    pair, *attributes = [part.strip() for part in set_cookie.split(";")]
    cookie = pair.split("=", 1)[1]
    value, signature = cookie.split(".")
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", value)
    assert signature == _signature(SECRET, value)
    assert attributes == COOKIE["attributes"]

    claims = _claims(token)
    assert claims["type"] == "form"
    assert "session_id" not in claims
    assert claims[COOKIE["binding_claim"]] == _binding(SECRET, value)
    assert value not in token
    assert not any(c.startswith("tina4_session=") for c in visitor.set_cookies)


def test_the_csrf_cookie_is_secure_on_an_https_request(server):
    port, _ = server
    plain, https = Browser(port), Browser(port)
    plain.token()
    https.token(extra={"X-Forwarded-Proto": "https"})

    assert "Secure" not in [p.strip() for p in plain.csrf_set_cookie().split(";")]
    assert [p.strip() for p in https.csrf_set_cookie().split(";")][1:] == COOKIE["attributes"] + ["Secure"]


def test_an_anonymous_form_render_stores_no_session(server):
    port, sessions = server
    before = _stored_sessions(sessions)
    visitor = Browser(port)
    for _ in range(3):
        visitor.token()
    Browser(port).token()

    assert _stored_sessions(sessions) == before
    assert "tina4_session" not in visitor.cookies


def test_a_valid_csrf_cookie_is_reused_not_reissued(server):
    port, _ = server
    visitor = Browser(port)
    first = visitor.token()
    cookie = visitor.cookies[NAME]
    second = visitor.token()

    assert visitor.csrf_set_cookie() is None, "a valid cookie must not be replaced"
    assert visitor.cookies[NAME] == cookie
    assert _claims(second)[COOKIE["binding_claim"]] == _claims(first)[COOKIE["binding_claim"]]
    assert visitor.post(first) == 200
    assert visitor.post(second) == 200


def test_the_csrf_cookie_and_binding_match_the_known_answer():
    from tina4_python.core import csrf_cookie

    answer = COOKIE["known_answer"]
    assert csrf_cookie.COOKIE_NAME == NAME
    assert csrf_cookie.BINDING_CLAIM == COOKIE["binding_claim"]
    assert csrf_cookie.sign(answer["value"], answer["secret"]) == answer["cookie"]
    assert csrf_cookie.binding(answer["value"], answer["secret"]) == answer["binding"]
    assert csrf_cookie.verified_value(answer["cookie"], answer["secret"]) == answer["value"]
    assert csrf_cookie.verified_value(answer["cookie"], answer["secret"] + "x") is None
    assert len(csrf_cookie.new_value()) == 43


# -- csrf-anon-cookie-binding -------------------------------------------------


def test_an_anonymous_form_token_with_its_csrf_cookie_passes(server):
    visitor = Browser(server[0])
    assert visitor.post(visitor.token()) == 200


def test_an_anonymous_form_token_without_its_csrf_cookie_is_rejected(server):
    visitor = Browser(server[0])
    token = visitor.token()
    del visitor.cookies[NAME]

    status, text = visitor.request("POST", "/csrf-cookie/contact", body={"formToken": token})
    assert status == 403
    assert "CSRF_INVALID" in text


def test_a_tampered_csrf_cookie_is_rejected(server):
    visitor = Browser(server[0])
    token = visitor.token()
    value, signature = visitor.cookies[NAME].split(".")
    visitor.cookies[NAME] = f"{value}.{('A' if signature[0] != 'A' else 'B') + signature[1:]}"

    assert visitor.post(token) == 403


def test_an_unsigned_csrf_cookie_is_rejected(server):
    visitor = Browser(server[0])
    token = visitor.token()
    visitor.cookies[NAME] = visitor.cookies[NAME].split(".")[0]

    assert visitor.post(token) == 403


def test_a_csrf_cookie_from_another_visitor_is_rejected(server):
    victim, attacker = Browser(server[0]), Browser(server[0])
    victim.token()
    stolen = attacker.token()
    attacker.cookies[NAME] = victim.cookies[NAME]

    assert attacker.post(stolen) == 403


# -- csrf-session-wins --------------------------------------------------------


def test_a_visitor_with_a_session_gets_a_session_bound_token_and_no_csrf_cookie(server):
    visitor = Browser(server[0])
    visitor.request("GET", "/csrf-cookie/login")
    assert "tina4_session" in visitor.cookies
    token = visitor.token()

    assert visitor.csrf_set_cookie() is None
    assert NAME not in visitor.cookies
    claims = _claims(token)
    assert claims.get("session_id")
    assert COOKIE["binding_claim"] not in claims
    assert visitor.post(token) == 200


# -- csrf-cookie-page-never-cached --------------------------------------------


def test_a_page_that_issues_the_csrf_cookie_is_marked_no_store(server):
    visitor = Browser(server[0])
    visitor.token()
    assert visitor.csrf_set_cookie()
    assert visitor.headers.get("cache-control") == COOKIE["cache_control"]

    # A Cache-Control the route set does not reopen the page to caches.
    other = Browser(server[0])
    other.token("/csrf-cookie/public-form")
    assert other.csrf_set_cookie()
    assert other.headers.get("cache-control") == COOKIE["cache_control"]


def test_a_page_that_reuses_the_csrf_cookie_is_still_marked_no_store(server):
    visitor = Browser(server[0])
    visitor.token()
    visitor.token()
    assert visitor.csrf_set_cookie() is None
    assert visitor.headers.get("cache-control") == COOKIE["cache_control"]


def test_a_page_that_issues_the_csrf_cookie_is_never_stored_by_the_response_cache(server):
    port = server[0]
    # The cache is live on this server: a plain page is stored and served again.
    plain = Browser(port)
    plain.request("GET", "/csrf-cookie/cached-plain")
    probe = Browser(port)
    probe.request("GET", "/csrf-cookie/cached-plain")
    assert probe.headers.get("x-cache") == "HIT"

    first, second = Browser(port), Browser(port)
    first_token = first.token("/csrf-cookie/cached-form")
    assert first.headers.get("x-cache") is None, "the form page must not be stored"
    second_token = second.token("/csrf-cookie/cached-form")
    assert second.headers.get("x-cache") is None
    assert second.csrf_set_cookie(), "the second visitor gets its own render and cookie"
    assert second_token != first_token
    assert first.post(first_token) == 200
    assert second.post(second_token) == 200
