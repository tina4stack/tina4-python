# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# A form token rendered during a request is bound to that request's session.
#
# The CSRF check compares a token's session_id with the session of the write
# that carries it, but it can only do so when the token HAS a session_id. The
# rendered token never had one: form_token() read a process-wide id that no
# dispatch path set, so a token rendered for one browser was accepted on a
# write carrying any other browser's session cookie. These tests render the
# token through the real front controller, in one browser, and post it in
# another.
import os
import re

import pytest

from tina4_python.auth import get_token
from tina4_python.cache import ResponseCache
from tina4_python.core.middleware import CsrfMiddleware, Middleware
from tina4_python.core.router import Router, get as route_get, middleware, noauth, post as route_post
from tina4_python.frond.engine import Frond
from tina4_python.test_client import TestClient


@pytest.fixture(autouse=True)
def _app(tmp_path, monkeypatch):
    (tmp_path / "src" / "templates").mkdir(parents=True)
    (tmp_path / "src" / "templates" / "form.twig").write_text("{{ form_token_value() }}")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TINA4_CSRF", "true")
    monkeypatch.setenv("TINA4_SECRET", "test-csrf-secret-0123456789abcdef")
    monkeypatch.setenv("TINA4_SESSION_PATH", str(tmp_path / "sessions"))
    Router.clear()
    saved = list(Middleware.get_global())
    Middleware._global_middleware = [CsrfMiddleware]

    @route_get("/login")
    async def login(request, response):
        request.session.set("token", get_token({"user": "victim"}))
        return response.json({"logged_in": True})

    @route_get("/form")
    async def form(request, response):
        request.session.set("seen", True)
        return response.render("form.twig", {})

    @route_get("/fresh")
    async def fresh(request, response):
        return response.render("form.twig", {})

    @middleware(ResponseCache)
    @route_get("/cached")
    async def cached(request, response):
        return response.render("form.twig", {})

    @route_post("/save")
    async def save(request, response):
        return response.json({"saved": True})

    # A public form: no identity is required, so CSRF alone decides the write.
    @noauth()
    @route_post("/contact")
    async def contact(request, response):
        return response.json({"sent": True})

    yield
    Router.clear()
    Middleware._global_middleware = saved


class Browser:
    """One cookie jar, sent with every request through the real dispatcher."""

    def __init__(self):
        self.client = TestClient()
        self.cookies = {}

    def _headers(self):
        if not self.cookies:
            return {}
        return {"cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}

    def _keep(self, response):
        for value in response.get_all("set-cookie"):
            name, rest = value.split("=", 1)
            self.cookies[name] = rest.split(";", 1)[0]
        return response

    def get(self, path):
        return self._keep(self.client.get(path, headers=self._headers()))

    def post(self, path, token):
        return self._keep(self.client.post(path, json={"formToken": token}, headers=self._headers()))


def _rendered_token(browser, path="/form"):
    token = browser.get(path).text().strip()
    assert re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token), token
    return token


def test_a_token_rendered_for_one_session_is_refused_on_another():
    attacker, victim = Browser(), Browser()
    stolen = _rendered_token(attacker)
    victim.get("/login")
    _rendered_token(victim)

    assert victim.post("/save", stolen).status == 403


def test_a_token_rendered_for_a_session_passes_on_that_session():
    victim = Browser()
    victim.get("/login")
    own = _rendered_token(victim)

    assert victim.post("/save", own).status == 200


def test_a_page_that_writes_no_session_binds_to_the_csrf_cookie():
    # Nothing stores a session on /fresh, so the token is bound to the signed
    # tina4_csrf cookie instead (ADR-0119): the visitor's own POST passes,
    # even after it signs in, and nobody else's does.
    visitor, other = Browser(), Browser()
    token = _rendered_token(visitor, "/fresh")
    assert list(visitor.cookies) == ["tina4_csrf"], "no session is stored for the form"
    visitor.get("/login")
    other.get("/login")

    assert visitor.post("/save", token).status == 200
    assert other.post("/save", token).status == 403


def test_a_cached_page_does_not_replay_one_visitors_token_to_the_next():
    # The session cookie is set after the response cache decides to store the
    # page, so a page whose token is bound to a NEW session must not be stored:
    # every later visitor would be served the first visitor's token.
    first, second = Browser(), Browser()
    first_token = _rendered_token(first, "/cached")
    second_token = _rendered_token(second, "/cached")

    assert first.post("/save", first_token).status != 403
    assert second.post("/save", second_token).status != 403


def test_a_render_outside_a_request_is_unbound():
    token = str(Frond().render_string("{{ form_token_value() }}")).strip()
    from tina4_python.auth import Auth
    assert "session_id" not in Auth(secret=os.environ["TINA4_SECRET"]).get_payload(token)


def test_a_dispatch_does_not_leave_its_session_bound_afterwards():
    # An embedder awaits handle() in its own task; a token it renders after the
    # request is finished belongs to no request and must not carry its session.
    import asyncio
    from tina4_python.auth import Auth
    from tina4_python.core.request import Request
    from tina4_python.core.server import handle

    async def dispatch_then_render():
        scope = {"type": "http", "method": "GET", "path": "/form", "query_string": b"",
                 "headers": [], "client": ("127.0.0.1", 1)}
        await handle(Request.from_scope(scope, b""))
        return str(Frond().render_string("{{ form_token_value() }}")).strip()

    token = asyncio.run(dispatch_then_render())
    assert "session_id" not in Auth(secret=os.environ["TINA4_SECRET"]).get_payload(token)


# ── The binding fails closed ───────────────────────────────────────
#
# The check used to run only when BOTH sides had an id: a token with no
# session_id claim skipped it, and so did a write whose session id could not be
# resolved. A token rendered for a visitor with a session is bound to it, and
# one rendered for a visitor without one is bound to the signed CSRF cookie
# (ADR-0119, see above), so the normal form flow always produces a bound token
# that its own POST matches.


def _unbound_token():
    """A real form token rendered outside any request: it carries no session_id."""
    from tina4_python.auth import Auth
    token = str(Frond().render_string("{{ form_token_value() }}")).strip()
    assert "session_id" not in Auth(secret=os.environ["TINA4_SECRET"]).get_payload(token)
    return token


def _session_layer_down(monkeypatch):
    # An unknown backend makes Session() raise inside _init_session, which logs
    # and serves the request with request.session = None (ADR-0021 degrade).
    monkeypatch.setenv("TINA4_SESSION_BACKEND", "no-such-backend")


def test_a_bound_token_is_refused_when_the_write_has_no_session(monkeypatch):
    victim = Browser()
    victim.get("/login")
    own = _rendered_token(victim)
    _session_layer_down(monkeypatch)

    assert victim.post("/contact", own).status == 403


def test_an_unbound_token_is_refused_on_a_write_that_has_a_session():
    victim = Browser()
    victim.get("/login")

    assert victim.post("/contact", _unbound_token()).status == 403


def test_an_unbound_token_passes_when_the_write_has_no_session(monkeypatch):
    # Frond renders an unbound token while the session layer is down, so the
    # form keeps working through the outage; there is no session to forge with.
    token = _unbound_token()
    _session_layer_down(monkeypatch)

    assert Browser().post("/contact", token).status == 200


def test_the_normal_form_round_trip_passes_from_a_first_visit():
    visitor = Browser()
    token = _rendered_token(visitor, "/fresh")

    assert visitor.post("/contact", token).status == 200


def test_csrf_disabled_still_lets_any_token_through(monkeypatch):
    attacker, victim = Browser(), Browser()
    stolen = _rendered_token(attacker)
    victim.get("/login")
    monkeypatch.setenv("TINA4_CSRF", "false")

    assert victim.post("/contact", stolen).status == 200
    assert victim.post("/contact", _unbound_token()).status == 200
