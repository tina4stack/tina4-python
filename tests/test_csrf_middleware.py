# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Behavioural tests for CsrfMiddleware — CSRF token enforcement on state-changing requests.
#
# Every case sends a real request through the front controller (TestClient):
# CsrfMiddleware is attached globally the way TINA4_CSRF=true attaches it, the
# routes carry real @noauth()/@no_csrf() marks, sessions are real file sessions
# carried by the session cookie, and the form tokens that should pass are the
# ones Frond renders into a page for that visitor's session. Nothing builds a
# request, sets a handler or injects a session by hand, so the dispatcher's own
# wiring (the matched handler reaching the middleware, the session it starts)
# is under test too.
#
# Tina4 CSRF convention:
#   - GET/HEAD/OPTIONS are skipped (safe methods)
#   - POST/PUT/PATCH/DELETE require a valid formToken
#   - Token accepted in request.body["formToken"] or X-Form-Token header
#   - Token rejected if sent in query params (security risk)
#   - Routes marked @no_csrf() skip CSRF (webhook opt-out)
#   - @noauth() does NOT skip CSRF (#265 / CSRF-DEC-03): a public form stays gated
#   - Requests with a valid Authorization: Bearer skip CSRF
#   - Session binding: token session_id must match the request session
#   - TINA4_CSRF=false disables all checks
import json
import time

import pytest

from tina4_python.auth import Auth, _b64url_encode
from tina4_python.core.middleware import CsrfMiddleware, Middleware
from tina4_python.core.router import (
    Router, delete as route_delete, get as route_get, no_csrf, noauth,
    patch as route_patch, post as route_post, put as route_put,
)
from tina4_python.test_client import TestClient

SECRET = "test-csrf-secret-0123456789abcde"
WRITE_METHODS = ["POST", "PUT", "PATCH", "DELETE"]


def _forge_hs256(claims: dict, key: str) -> str:
    """Sign an HS256 JWT with a raw HMAC, as a forger would.

    Auth refuses to SIGN with a blank or short key (ADR-0079 s2), so a token
    made with the retired public 'tina4-default-secret' or the blank key is
    built by hand here: the point is that the middleware REJECTS it.
    """
    import hashlib
    import hmac as _hmac
    claims = dict(claims, iat=int(time.time()), exp=int(time.time()) + 3600)
    head = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64url_encode(json.dumps(claims).encode())
    sig = _hmac.new(key.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url_encode(sig)}"


@pytest.fixture(autouse=True)
def _app(tmp_path, monkeypatch):
    """CSRF on, a real secret and file session store, real routes."""
    (tmp_path / "src" / "templates").mkdir(parents=True)
    (tmp_path / "src" / "templates" / "form.twig").write_text("{{ form_token_value() }}")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TINA4_CSRF", "true")
    monkeypatch.setenv("TINA4_SECRET", SECRET)
    monkeypatch.setenv("TINA4_SESSION_PATH", str(tmp_path / "sessions"))
    monkeypatch.delenv("TINA4_SESSION_BACKEND", raising=False)
    monkeypatch.delenv("TINA4_API_KEY", raising=False)
    Router.clear()
    saved = Middleware.get_global()
    Middleware.reset()
    Middleware.use(CsrfMiddleware)

    # The page a visitor's form token is rendered into, bound to their session.
    @route_get("/csrf/form")
    async def form(request, response):
        return response.render("form.twig", {})

    # Signs the visitor in with an identity token in the session.
    @route_get("/csrf/sign-in")
    async def sign_in(request, response):
        request.session.set("token", Auth(secret=SECRET).get_token({"user_id": 1}))
        return response.json({"signed_in": True})

    # Gives the visitor a session of its own. A visitor without one gets a
    # token bound to the signed CSRF cookie instead (ADR-0119).
    @route_get("/csrf/start-session")
    async def start_session(request, response):
        request.session.set("visited", True)
        return response.json({"started": True})

    # Stores a "session_id" DATA key, which is not the session's id.
    @route_get("/csrf/data-key")
    async def data_key(request, response):
        request.session.set("session_id", "chosen-by-the-app")
        return response.json({"stored": True})

    # A public write: no identity needed, so CSRF alone decides.
    async def public_write(request, response):
        return response.json({"ok": True})

    for register in (route_post, route_put, route_patch, route_delete):
        noauth()(register("/csrf/public")(public_write))

    # A server-to-server endpoint that opts out of CSRF.
    @no_csrf()
    @noauth()
    @route_post("/csrf/webhook")
    async def webhook(request, response):
        return response.json({"ok": True})

    # A write that needs a signed-in identity (the default for a write route).
    @route_post("/csrf/secure")
    async def secure_write(request, response):
        return response.json({"ok": True})

    yield
    Router.clear()
    Middleware.reset()
    for cls in saved:
        Middleware.use(cls)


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

    def request(self, method, path, *, body=None, headers=None):
        # TestClient's own request builder: it carries every method (HEAD and
        # OPTIONS have no shortcut) through the same front controller.
        return self._keep(self.client._request(method, path, json=body, headers=self._headers(headers)))

    def form_token(self):
        """The form token Frond renders into this visitor's page."""
        token = self.request("GET", "/csrf/form").text().strip()
        assert token.count(".") == 2, token
        return token

    def start_session(self):
        """Give this visitor a stored session, so its form tokens bind to it."""
        self.request("GET", "/csrf/start-session")
        return self

    def session_id(self):
        """This visitor's session id, as the rendered form token binds it."""
        self.start_session()
        session_id = Auth(secret=SECRET).get_payload(self.form_token()).get("session_id")
        assert session_id, "a token rendered during a request must be bound to its session"
        return session_id


def _write(method="POST", *, body=None, headers=None, path="/csrf/public", browser=None):
    return (browser or Browser()).request(method, path, body=body, headers=headers)


def _sign(claims, secret=SECRET):
    return Auth(secret=secret).get_token(claims)


def _session_layer_down(monkeypatch):
    # An unknown backend makes Session() raise inside _init_session, which logs
    # and serves the request with request.session = None (ADR-0021 degrade).
    monkeypatch.setenv("TINA4_SESSION_BACKEND", "no-such-backend")


def _is_csrf_refusal(response):
    return response.status == 403 and response.json()["code"] == "CSRF_INVALID"


# ── Interface contract (rename guard) ──────────────────────────────


class TestCsrfContract:
    """One consolidated existence guard for the middleware surface. Real
    behaviour is covered by the classes below."""

    def test_middleware_exposes_before_hook(self):
        for name in ("before_csrf",):
            assert hasattr(CsrfMiddleware, name), f"CsrfMiddleware missing {name}"
            assert callable(getattr(CsrfMiddleware, name))


# ── Safe methods are skipped ──────────────────────────────────────


class TestCsrfSafeMethods:

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_safe_method_passes_without_token(self, method):
        res = Browser().request(method, "/csrf/form")
        assert res.status == 200

    def test_options_passes_without_token(self):
        res = Browser().request("OPTIONS", "/csrf/public")
        assert res.status < 400, res.status


# ── State-changing methods without a token are blocked ─────────────


class TestCsrfBlocksNoToken:

    @pytest.mark.parametrize("method", WRITE_METHODS)
    def test_write_without_token_is_rejected_403(self, method):
        res = _write(method)
        assert res.status == 403
        body = res.json()
        assert body["error"] is True
        assert body["code"] == "CSRF_INVALID"


# ── Token accepted in body ─────────────────────────────────────────


class TestCsrfBodyToken:

    @pytest.mark.parametrize("method", WRITE_METHODS)
    def test_valid_body_token_passes(self, method):
        browser = Browser()
        res = _write(method, body={"formToken": browser.form_token()}, browser=browser)
        assert res.status == 200
        assert res.json() == {"ok": True}


# ── Token accepted in X-Form-Token header ──────────────────────────


class TestCsrfHeaderToken:

    def test_valid_header_token_passes(self):
        browser = Browser()
        res = _write(headers={"x-form-token": browser.form_token()}, browser=browser)
        assert res.status == 200

    def test_header_token_used_when_body_has_no_token(self):
        # Body present but with no formToken key — the header is the fallback.
        browser = Browser()
        res = _write(body={"name": "Alice"}, headers={"x-form-token": browser.form_token()},
                     browser=browser)
        assert res.status == 200

    def test_body_token_takes_precedence_over_header(self):
        # A valid body token wins even when the header carries garbage —
        # the middleware checks the body first.
        browser = Browser()
        res = _write(body={"formToken": browser.form_token()},
                     headers={"x-form-token": "not.a.token"}, browser=browser)
        assert res.status == 200


# ── Token rejected when sent in the query string ───────────────────


class TestCsrfQueryParamRejected:

    def test_query_param_token_is_rejected_403(self):
        browser = Browser()
        res = _write(path=f"/csrf/public?formToken={browser.form_token()}", browser=browser)
        assert res.status == 403

    def test_query_param_rejection_explains_why(self):
        browser = Browser()
        res = _write(path=f"/csrf/public?formToken={browser.form_token()}", browser=browser)
        body = res.json()
        assert body["code"] == "CSRF_INVALID"
        # A real, otherwise-valid token in the URL is STILL rejected because
        # the URL leaks into logs/referrers — the message must say so.
        assert "query string" in body["message"].lower()


# ── Invalid / expired / forged tokens are rejected ─────────────────
#
# Each refused token carries the visitor's own session_id, so the only thing
# wrong with it is the thing the test names.


class TestCsrfInvalidToken:

    def test_malformed_token_is_rejected_403(self):
        res = _write(body={"formToken": "not.a.valid.token"})
        assert _is_csrf_refusal(res)

    def test_expired_token_is_rejected_403(self):
        browser = Browser()
        auth = Auth(secret=SECRET)
        header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        payload = _b64url_encode(json.dumps({
            "type": "form",
            "session_id": browser.session_id(),
            "iat": int(time.time()) - 7200,
            "exp": int(time.time()) - 3600,
        }).encode())
        expired_token = f"{header}.{payload}.{auth._sign(f'{header}.{payload}')}"

        res = _write(body={"formToken": expired_token}, browser=browser)
        assert res.status == 403

    def test_token_signed_with_wrong_secret_is_rejected_403(self):
        browser = Browser()
        forged = _sign({"type": "form", "session_id": browser.session_id()},
                       "wrong-secret-0123456789abcdef012")
        res = _write(body={"formToken": forged}, browser=browser)
        assert res.status == 403

    def test_tampered_token_payload_is_rejected_403(self):
        # Take a genuine token, mutate the payload (privilege-escalation style),
        # keep the original signature — the HMAC check must fail.
        browser = Browser()
        good = browser.form_token()
        header, _payload, sig = good.split(".")
        tampered_claims = Auth(secret=SECRET).get_payload(good)
        tampered_claims["admin"] = True
        tampered = f"{header}.{_b64url_encode(json.dumps(tampered_claims).encode())}.{sig}"

        res = _write(body={"formToken": tampered}, browser=browser)
        assert res.status == 403


# ── @noauth() stays CSRF-gated; @no_csrf() is the opt-out (#265) ───


class TestCsrfNoauthStillGated:
    """#265 / CSRF-DEC-03: @noauth() controls IDENTITY (who), not ORIGIN (did
    our own form send it). A PUBLIC form (@noauth + {{ form_token() }}) must be
    open to anonymous visitors AND still protected against cross-site posts, so
    @noauth no longer skips CSRF. The explicit opt-out for server-to-server
    endpoints is @no_csrf(). The marks are read by the real dispatcher."""

    def test_noauth_write_route_without_token_is_rejected(self):
        # The regression #265 guards: a @noauth POST with NO form token used to
        # pass (CSRF skipped); it must now be blocked 403 like any other write.
        assert _is_csrf_refusal(_write("POST"))

    def test_noauth_write_route_with_valid_form_token_passes(self):
        # The public-form happy path: @noauth + a real form token → 200. Open to
        # anonymous visitors (no identity) AND CSRF-protected.
        browser = Browser()
        res = _write("POST", body={"formToken": browser.form_token()}, browser=browser)
        assert res.status == 200

    def test_no_csrf_write_route_skips_csrf(self):
        # The webhook opt-out: @no_csrf() skips CSRF even with no token, so a
        # server-to-server POST does not regress to 403 when TINA4_CSRF=true.
        res = _write("POST", path="/csrf/webhook")
        assert res.status == 200
        assert res.json() == {"ok": True}

    def test_non_noauth_write_route_still_requires_csrf(self):
        # A signed-in visitor on a write route that is not @no_csrf, with no
        # token, is blocked — proving the skip is specific to @no_csrf, not a
        # blanket pass for authenticated writes.
        browser = Browser()
        browser.request("GET", "/csrf/sign-in")
        res = _write("POST", path="/csrf/secure", browser=browser)
        assert _is_csrf_refusal(res)
        # CONTROL: the same visitor with its form token gets through, so the
        # 403 above is CSRF and not the identity gate.
        ok = _write("POST", path="/csrf/secure", body={"formToken": browser.form_token()},
                    browser=browser)
        assert ok.status == 200


# ── Bearer auth skips CSRF (API clients) ───────────────────────────


class TestCsrfBearerSkip:

    def test_valid_bearer_skips_csrf(self):
        res = _write(headers={"authorization": f"Bearer {_sign({'user_id': 1})}"})
        assert res.status == 200

    def test_invalid_bearer_does_not_skip_csrf(self):
        # A bogus bearer falls through to the form-token check, which then
        # fails for the missing token — 403, not a silent pass.
        res = _write(headers={"authorization": "Bearer not-a-real-token"})
        assert _is_csrf_refusal(res)

    def test_bearer_signed_with_wrong_secret_does_not_skip_csrf(self):
        forged_bearer = _sign({"user_id": 1}, "wrong-secret-0123456789abcdef012")
        res = _write(headers={"authorization": f"Bearer {forged_bearer}"})
        assert _is_csrf_refusal(res)


# ── Session binding ────────────────────────────────────────────────


class TestCsrfSessionBinding:

    def test_token_session_id_mismatch_is_rejected_403(self):
        visitor = Browser()
        token = _sign({"type": "form", "session_id": "session-abc"})
        visitor.start_session()  # the visitor has a session of its own
        assert _is_csrf_refusal(_write(body={"formToken": token}, browser=visitor))

    def test_token_session_id_match_passes(self):
        visitor = Browser()
        token = _sign({"type": "form", "session_id": visitor.session_id()})
        res = _write(body={"formToken": token}, browser=visitor)
        assert res.status == 200

    def test_token_without_session_id_is_rejected_when_the_request_has_a_session(self):
        # The normal form flow always binds (form_token() binds to the request
        # session), so an unbound token on a request that carries a session is
        # one rendered outside any request or minted by hand: refused.
        visitor = Browser().start_session()
        res = _write(body={"formToken": _sign({"type": "form"})}, browser=visitor)
        assert _is_csrf_refusal(res)

    def test_token_without_session_id_passes_when_the_request_has_no_session(self, monkeypatch):
        # No session at all (the session layer is down and degraded): form_token()
        # binds to the signed CSRF cookie then (ADR-0119), so forms keep working.
        _session_layer_down(monkeypatch)
        visitor = Browser()
        token = visitor.form_token()
        assert "session_id" not in Auth(secret=SECRET).get_payload(token)
        assert "csrf_cookie" in Auth(secret=SECRET).get_payload(token)
        res = _write(body={"formToken": token}, browser=visitor)
        assert res.status == 200

    def test_a_bound_token_is_rejected_when_no_session_resolves(self, monkeypatch):
        visitor = Browser().start_session()
        token = visitor.form_token()
        _session_layer_down(monkeypatch)
        assert _is_csrf_refusal(_write(body={"formToken": token}, browser=visitor))

    def test_a_token_bound_to_the_real_session_id_passes(self):
        visitor = Browser().start_session()
        res = _write(body={"formToken": visitor.form_token()}, browser=visitor)
        assert res.status == 200

    def test_a_session_id_data_key_is_not_the_session_id(self):
        # The id is read through the Session's accessor. A "session_id" DATA key
        # (which nothing in the framework sets) must not stand in for it.
        visitor = Browser()
        visitor.request("GET", "/csrf/data-key")
        token = _sign({"type": "form", "session_id": "chosen-by-the-app"})
        assert _is_csrf_refusal(_write(body={"formToken": token}, browser=visitor))


# ── Token rotation / refresh ───────────────────────────────────────


class TestCsrfTokenRotation:
    """A refreshed token must remain a valid CSRF token, and refresh must not
    resurrect an invalid one."""

    def test_refreshed_token_still_passes_csrf(self):
        auth = Auth(secret=SECRET)
        visitor = Browser()
        rotated = auth.refresh_token(visitor.form_token())

        # Refresh re-validates and re-issues a token carrying the same claims.
        assert rotated is not None
        assert auth.valid_token(rotated) is not None
        assert auth.get_payload(rotated)["type"] == "form"

        res = _write(body={"formToken": rotated}, browser=visitor)
        assert res.status == 200

    def test_refreshed_token_preserves_session_binding(self):
        auth = Auth(secret=SECRET)
        visitor, other = Browser(), Browser()
        rotated = auth.refresh_token(visitor.form_token())
        other.form_token()

        # Rotation keeps the session_id claim, so binding still matches...
        assert _write(body={"formToken": rotated}, browser=visitor).status == 200
        # ...and still rejects a different session.
        assert _is_csrf_refusal(_write(body={"formToken": rotated}, browser=other))

    def test_refreshing_an_invalid_token_returns_none_and_cannot_pass(self):
        auth = Auth(secret=SECRET)
        # A token forged with the wrong secret cannot be refreshed.
        forged = _sign({"type": "form"}, "wrong-secret-0123456789abcdef012")
        assert auth.refresh_token(forged) is None

    def test_token_refreshed_under_wrong_secret_is_rejected(self):
        # refresh validates against its OWN secret, so a genuinely-signed
        # original cannot be refreshed by an Auth holding the wrong secret.
        original = Browser().form_token()
        assert Auth(secret="another-wrong-secret-0123456789a").refresh_token(original) is None


# ── TINA4_CSRF kill switch (real middleware behaviour) ─────────────


class TestCsrfEnvToggle:
    """TINA4_CSRF=false (or 0/no) disables all CSRF enforcement; any other
    value (or unset) keeps it on. Driven through the real middleware, not by
    re-asserting the parse expression."""

    @pytest.mark.parametrize("value", ["false", "0", "no", "FALSE", "No"])
    def test_disabled_values_let_a_tokenless_write_through(self, value, monkeypatch):
        monkeypatch.setenv("TINA4_CSRF", value)
        assert _write("POST").status == 200  # no token at all

    @pytest.mark.parametrize("value", ["true", "1", "yes", "anything-else"])
    def test_enabled_or_unknown_values_keep_enforcement_on(self, value, monkeypatch):
        monkeypatch.setenv("TINA4_CSRF", value)
        assert _is_csrf_refusal(_write("POST"))

    def test_unset_defaults_to_enforced(self, monkeypatch):
        # The middleware is attached; with TINA4_CSRF unset it enforces.
        monkeypatch.delenv("TINA4_CSRF")
        assert _is_csrf_refusal(_write("POST"))


# ── Error response structure ───────────────────────────────────────


class TestCsrfErrorResponse:

    def test_403_response_has_full_error_envelope(self):
        res = _write("POST", headers={"accept": "application/json"})
        assert res.status == 403
        body = res.json()
        assert body["error"] is True
        assert body["code"] == "CSRF_INVALID"
        assert "message" in body
        assert body["status"] == 403


class TestCsrfNoDefaultSecret:
    """SEC-01 (Feature 64 audit): the CSRF middleware must never fall back to a
    guessable built-in secret. With TINA4_SECRET unset, a formToken signed with
    the retired public 'tina4-default-secret' must be REJECTED (fail closed)."""

    def test_forged_default_secret_token_rejected_when_secret_unset(self, monkeypatch):
        monkeypatch.delenv("TINA4_SECRET")
        forged = _forge_hs256({"type": "form"}, "tina4-default-secret")
        res = _write("POST", body={"formToken": forged})
        assert res.status == 403, (
            "a formToken signed with the public default secret must be rejected "
            "when TINA4_SECRET is unset"
        )

    def test_forged_blank_secret_token_rejected_when_secret_unset(self, monkeypatch):
        # With TINA4_SECRET unset the resolved key is BLANK, and a blank HMAC key
        # is publicly reproducible — a token signed with '' must NOT validate.
        monkeypatch.delenv("TINA4_SECRET")
        forged = _forge_hs256({"type": "form"}, "")
        res = _write("POST", body={"formToken": forged})
        assert res.status == 403, (
            "a formToken signed with the blank secret must be rejected when "
            "TINA4_SECRET is unset (a blank HMAC key is publicly reproducible)"
        )


# ── Cross-framework conformance: the csrf_contract.json invariants ─────
#
# Each test name below matches a `case` in
# tina4-documentation/plan/v3/fixtures/csrf_contract.json verbatim, so the
# shared auditor (scripts/audit-contract-fixtures.py) credits this suite. The
# SAME case names appear in the PHP, Ruby and Node CSRF suites — Python is the
# reference. Real HS256, real dispatch, real Frond rendering; no doubles.


class TestCsrfConformance:
    """The behavioural contract every framework must satisfy (feature 37)."""

    # csrf-no-default-secret (SEC-01)
    def test_forged_default_secret_token_is_rejected(self, monkeypatch):
        monkeypatch.delenv("TINA4_SECRET")
        forged = _forge_hs256({"type": "form"}, "tina4-default-secret")
        assert _write("POST", body={"formToken": forged}).status == 403

    def test_forged_blank_secret_token_is_rejected(self, monkeypatch):
        monkeypatch.delenv("TINA4_SECRET")
        forged = _forge_hs256({"type": "form"}, "")
        assert _write("POST", body={"formToken": forged}).status == 403

    # csrf-frond-token-validates
    def test_a_frond_emitted_form_token_passes_csrf(self):
        # The token Frond renders into the page validates against the SAME
        # secret the middleware resolves.
        visitor = Browser()
        res = _write("POST", body={"formToken": visitor.form_token()}, browser=visitor)
        assert res.status == 200

    # csrf-type-must-be-form
    def test_a_non_form_jwt_in_the_form_token_slot_is_rejected(self):
        # A validly-signed, session-bound but non-form JWT (e.g. an auth token)
        # must not be accepted in the formToken slot.
        visitor = Browser()
        auth_jwt = _sign({"user_id": 1, "session_id": visitor.session_id()})
        assert _is_csrf_refusal(_write("POST", body={"formToken": auth_jwt}, browser=visitor))

    # csrf-session-binding
    def test_a_token_bound_to_a_foreign_session_is_rejected(self):
        session_a, session_b = Browser().start_session(), Browser().start_session()
        token = session_a.form_token()
        assert Auth(secret=SECRET).get_payload(token).get("session_id")
        assert _write("POST", body={"formToken": token}, browser=session_b).status == 403

    # csrf-safe-methods-skipped
    def test_a_safe_get_request_skips_csrf(self):
        assert Browser().request("GET", "/csrf/form").status == 200

    # csrf-write-methods-gated
    def test_a_post_without_a_token_is_rejected(self):
        assert _write("POST").status == 403

    # csrf-noauth-still-gated (CSRF-DEC-03, supersedes csrf-noauth-exempt)
    def test_a_noauth_write_route_without_a_token_is_rejected(self):
        assert _write("POST", path="/csrf/public").status == 403

    def test_a_noauth_write_route_with_a_valid_form_token_passes(self):
        visitor = Browser()
        res = _write("POST", path="/csrf/public", body={"formToken": visitor.form_token()},
                     browser=visitor)
        assert res.status == 200

    # csrf-no-csrf-exempt (CSRF-DEC-03)
    def test_a_no_csrf_write_route_skips_csrf(self):
        assert _write("POST", path="/csrf/webhook").status == 200

    # csrf-bearer-exempt
    def test_a_valid_bearer_token_skips_csrf(self):
        res = _write("POST", headers={"authorization": f"Bearer {_sign({'user_id': 1})}"})
        assert res.status == 200

    # csrf-query-token-rejected
    def test_a_form_token_in_the_query_string_is_rejected(self):
        visitor = Browser()
        res = _write("POST", path=f"/csrf/public?formToken={visitor.form_token()}", browser=visitor)
        assert res.status == 403

    # csrf-env-attach
    def test_csrf_is_off_by_default(self, monkeypatch):
        from tina4_python.core.middleware import attach_csrf_from_env
        monkeypatch.delenv("TINA4_CSRF")
        Middleware.reset()
        assert attach_csrf_from_env() is False
        assert CsrfMiddleware not in Middleware.get_global()
        # And with nothing attached, a tokenless write goes through.
        assert _write("POST").status == 200

    def test_csrf_true_attaches_the_middleware(self, monkeypatch):
        from tina4_python.core.middleware import attach_csrf_from_env
        monkeypatch.setenv("TINA4_CSRF", "true")
        Middleware.reset()
        assert attach_csrf_from_env() is True
        assert CsrfMiddleware in Middleware.get_global()
        assert _is_csrf_refusal(_write("POST"))

    # csrf-403-envelope
    def test_the_rejection_body_is_the_csrf_invalid_envelope(self):
        res = _write("POST", headers={"accept": "application/json"})
        assert res.status == 403
        body = res.json()
        assert body["error"] is True
        assert body["code"] == "CSRF_INVALID"
        assert body["status"] == 403
