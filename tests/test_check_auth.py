# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# The route auth gate (_check_auth in server.py), driven through the real
# front controller.
#
# The gate looks for a token in priority order:
#   1. Authorization: Bearer header (API clients, frond.js after FreshToken)
#   2. the request body's formToken (frond.js saveForm with {{ form_token() }})
#   3. the session's "token" (for @secured() GET routes after sign-in)
#
# When a body formToken authenticates, the response hands it back in a
# FreshToken header so frond.js can use the Authorization header from then on.
#
# Every request here is a real request through TestClient: real routes, a real
# file session carried by its cookie, real JWTs signed with a real secret. The
# only test-side setting is the environment, which monkeypatch restores.
import pytest

from tina4_python.auth import Auth
from tina4_python.core.router import Router, get as route_get, noauth, post as route_post, secured
from tina4_python.test_client import TestClient


SECRET = "test-check-auth-secret-012345678"


@pytest.fixture(autouse=True)
def _app(tmp_path, monkeypatch):
    """Real routes and a real file session store, cleared again afterwards."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TINA4_SECRET", SECRET)
    monkeypatch.delenv("TINA4_API_KEY", raising=False)
    monkeypatch.delenv("TINA4_CSRF", raising=False)
    monkeypatch.delenv("TINA4_SESSION_BACKEND", raising=False)
    monkeypatch.setenv("TINA4_SESSION_PATH", str(tmp_path / "sessions"))
    Router.clear()

    # Sign-in: stores whatever token the test names in the visitor's session.
    @noauth()
    @route_get("/sign-in")
    async def sign_in(request, response):
        request.session.set("token", request.query.get("token", ""))
        return response.json({"signed_in": True})

    @route_get("/public")
    async def public(request, response):
        return response.json({"public": True})

    @secured()
    @route_get("/secure/dashboard")
    async def dashboard(request, response):
        return response.json({"user": request.user})

    @route_post("/secure/action")
    async def action(request, response):
        return response.json({"user": request.user})

    yield
    Router.clear()


class Browser:
    """One cookie jar, sent with every request through the real dispatcher."""

    def __init__(self):
        self.client = TestClient()
        self.cookies = {}

    def _headers(self, headers):
        merged = dict(headers or {})
        if self.cookies:
            merged["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return merged

    def _keep(self, response):
        for value in response.get_all("set-cookie"):
            name, rest = value.split("=", 1)
            self.cookies[name] = rest.split(";", 1)[0]
        return response

    def sign_in(self, token):
        response = self.get(f"/sign-in?token={token}")
        assert response.status == 200 and self.cookies, "sign-in must leave a session cookie"
        return response

    def get(self, path, headers=None):
        return self._keep(self.client.get(path, headers=self._headers(headers)))

    def post(self, path, json=None, body=None, headers=None):
        return self._keep(self.client.post(path, json=json, body=body, headers=self._headers(headers)))


def _make_token(claims=None):
    """A valid JWT signed with the app's secret."""
    return Auth(secret=SECRET).get_token(claims or {"user_id": 1})


def _bearer(token):
    return {"authorization": f"Bearer {token}"}


def _fresh_tokens(response):
    return response.get_all("freshtoken")


# ── Public routes skip auth ──────────────────────────────────────


class TestPublicRoutes:

    def test_public_route_passes_without_any_token(self):
        res = Browser().get("/public")
        assert res.status == 200
        assert res.json() == {"public": True}

    def test_public_route_ignores_invalid_token(self):
        res = Browser().get("/public", headers=_bearer("invalid-junk"))
        assert res.status == 200


# ── Priority 1: Authorization header ────────────────────────────


class TestAuthorizationHeader:

    def test_valid_bearer_token_passes(self):
        res = Browser().post("/secure/action", json={}, headers=_bearer(_make_token({"user_id": 7})))
        assert res.status == 200
        assert res.json()["user"]["user_id"] == 7

    def test_invalid_bearer_token_falls_through(self):
        res = Browser().post("/secure/action", json={}, headers=_bearer("not-a-real-jwt"))
        assert res.status == 401

    def test_missing_header_falls_through(self):
        res = Browser().post("/secure/action", json={})
        assert res.status == 401

    def test_api_key_accepted(self, monkeypatch):
        monkeypatch.setenv("TINA4_API_KEY", "my-secret-api-key")
        res = Browser().post("/secure/action", json={}, headers=_bearer("my-secret-api-key"))
        assert res.status == 200

    def test_wrong_api_key_rejected(self, monkeypatch):
        monkeypatch.setenv("TINA4_API_KEY", "correct-key")
        res = Browser().post("/secure/action", json={}, headers=_bearer("wrong-key"))
        assert res.status == 401


# ── Priority 2: Body formToken ───────────────────────────────────


class TestBodyFormToken:

    def test_valid_auth_token_in_body_passes(self):
        # frond.js puts the auth token it received as a FreshToken into the
        # formToken field; that identity token passes.
        res = Browser().post("/secure/action", json={"formToken": _make_token({"user_id": 3})})
        assert res.status == 200
        assert res.json()["user"]["user_id"] == 3

    def test_a_frond_form_token_in_body_is_refused(self):
        # A form token ("type": "form") proves where a write came from, not who
        # sent it: it never authenticates and earns no FreshToken (ADR-0079).
        res = Browser().post("/secure/action", json={"formToken": _make_token({"type": "form"})})
        assert res.status == 401
        assert _fresh_tokens(res) == []

    def test_body_token_returns_fresh_token_header(self):
        token = _make_token({"user_id": 1})
        res = Browser().post("/secure/action", json={"formToken": token})
        assert res.status == 200
        fresh = _fresh_tokens(res)
        assert len(fresh) == 1
        # The token is handed back as it arrived, not re-signed with a new life.
        assert fresh[0] == token
        assert Auth(secret=SECRET).valid_token(fresh[0])

    def test_invalid_form_token_rejected(self):
        res = Browser().post("/secure/action", json={"formToken": "garbage-token"})
        assert res.status == 401

    def test_empty_form_token_rejected(self):
        res = Browser().post("/secure/action", json={"formToken": ""})
        assert res.status == 401

    def test_form_token_not_checked_when_header_valid(self):
        """If Authorization header is valid, body token is not needed."""
        res = Browser().post(
            "/secure/action",
            json={"formToken": "this-would-fail-if-checked"},
            headers=_bearer(_make_token({"user_id": 1})),
        )
        assert res.status == 200
        assert _fresh_tokens(res) == []

    def test_non_dict_body_does_not_crash(self):
        """A body that is not a form or JSON object is refused, not a 500."""
        res = Browser().post("/secure/action", body="raw-string-body",
                             headers={"content-type": "text/plain"})
        assert res.status == 401


# ── Priority 3: Session token ───────────────────────────────────


class TestSessionToken:

    def test_valid_session_token_passes(self):
        browser = Browser()
        browser.sign_in(_make_token({"customer_id": 42, "role": "customer"}))
        res = browser.get("/secure/dashboard")
        assert res.status == 200
        assert res.json()["user"]["customer_id"] == 42

    def test_the_session_belongs_to_its_own_visitor(self):
        """A second visitor without the first one's cookie is not signed in."""
        Browser().sign_in(_make_token({"customer_id": 42}))
        assert Browser().get("/secure/dashboard").status == 401

    def test_invalid_session_token_rejected(self):
        browser = Browser()
        browser.sign_in("expired-or-bad-token")
        assert browser.get("/secure/dashboard").status == 401

    def test_no_session_rejected(self):
        assert Browser().get("/secure/dashboard").status == 401

    def test_session_layer_down_rejected(self, monkeypatch):
        # An unknown backend makes the session fail to start, so the request is
        # served with no session at all (ADR-0021 degrade).
        monkeypatch.setenv("TINA4_SESSION_BACKEND", "no-such-backend")
        assert Browser().get("/secure/dashboard").status == 401

    def test_empty_session_token_rejected(self):
        browser = Browser()
        browser.sign_in("")
        assert browser.get("/secure/dashboard").status == 401

    def test_session_not_checked_when_header_valid(self):
        """If Authorization header is valid, session is not needed."""
        browser = Browser()
        browser.sign_in("bad-token")
        res = browser.get("/secure/dashboard", headers=_bearer(_make_token({"user_id": 9})))
        assert res.status == 200
        assert res.json()["user"]["user_id"] == 9

    def test_session_not_checked_when_body_token_valid(self):
        """If the body token is a valid auth token, session is not needed."""
        browser = Browser()
        browser.sign_in("bad-token")
        res = browser.post("/secure/action", json={"formToken": _make_token({"user_id": 1})})
        assert res.status == 200


# ── Priority chain ───────────────────────────────────────────────


class TestPriorityChain:

    def test_all_three_sources_invalid_returns_401(self):
        browser = Browser()
        browser.sign_in("bad")
        res = browser.post("/secure/action", json={"formToken": "bad"}, headers=_bearer("bad"))
        assert res.status == 401

    def test_failed_header_is_401_even_with_a_valid_session(self):
        """A token that is presented and fails is a failure: a valid session
        behind it does not rescue the request."""
        browser = Browser()
        browser.sign_in(_make_token({"customer_id": 1}))
        assert browser.get("/secure/dashboard").status == 200, "CONTROL: the session alone signs in"
        res = browser.post("/secure/action", json={"formToken": "bad"}, headers=_bearer("bad"))
        assert res.status == 401

    def test_failed_header_is_401_even_with_a_valid_body_token(self):
        """A token that is presented and fails is a failure: a valid body token
        behind it does not rescue the request."""
        res = Browser().post("/secure/action", json={"formToken": _make_token({"user_id": 1})},
                             headers=_bearer("bad"))
        assert res.status == 401
        assert _fresh_tokens(res) == []

    def test_401_response_body_is_json(self):
        """An API client gets the structured JSON error envelope."""
        res = Browser().post("/secure/action", json={}, headers={"accept": "application/json"})
        assert res.status == 401
        body = res.json()
        assert body["status"] == 401
        assert body["error"] is True
        assert body["code"] == "UNAUTHORIZED"
