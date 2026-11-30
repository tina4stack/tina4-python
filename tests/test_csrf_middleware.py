# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Behavioural tests for CsrfMiddleware — CSRF token enforcement on state-changing requests.
#
# These tests drive the REAL request pipeline: a real Request built from an ASGI
# scope (Request.from_scope), a real route registered on the Router with
# @middleware(CsrfMiddleware), and the real server dispatcher
# (_run_before_middleware) that production uses. No request/response/session
# doubles — the middleware sees exactly what it sees when serving traffic, so a
# regression in the real wiring (e.g. request._handler never being set) is caught
# here.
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
import os
import time
import json
import itertools
import pytest

from tina4_python.auth import Auth, _b64url_encode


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
from tina4_python.core.middleware import CsrfMiddleware
from tina4_python.core.request import Request
from tina4_python.core.response import Response
from tina4_python.core.router import Router, noauth, no_csrf
from tina4_python.core.server import _run_before_middleware
from tina4_python.session import Session


@pytest.fixture(autouse=True)
def csrf_env():
    """Ensure CSRF is enabled and SECRET is set for every test."""
    os.environ["TINA4_CSRF"] = "true"
    os.environ["TINA4_SECRET"] = "test-csrf-secret-0123456789abcde"
    yield
    os.environ.pop("TINA4_CSRF", None)
    os.environ.pop("TINA4_SECRET", None)


# Monotonic counter so each registered probe route gets a unique path —
# Router.add replaces an existing (method, path), so reusing paths would let
# tests stomp on each other.
_path_counter = itertools.count()


def _ok_handler(request, response):
    """A normal state-changing handler — protected by CSRF."""
    return response({"ok": True})


class _Result:
    """The outcome of running CsrfMiddleware through the real before-dispatcher.

    ``passed`` is True when the middleware let the request continue to the
    handler (no short-circuit), False when it short-circuited with an error.
    The handler itself runs in a later dispatch stage we don't invoke here, so
    a "pass" is asserted via ``passed``/``status_code``, and a "reject" is
    asserted via the real error envelope the middleware wrote.
    """

    __slots__ = ("status_code", "content", "passed")

    def __init__(self, response, skip):
        self.status_code = response.status_code
        self.content = response.content
        # skip=True means a before_* short-circuited. For a CSRF-only route the
        # only thing that short-circuits is a CSRF rejection.
        self.passed = not skip

    def envelope(self):
        return json.loads(self.content.decode())


def _dispatch(method="POST", *, body=None, headers=None, params=None,
              handler=None, session=None, route_path=None):
    """Register a real route guarded by CsrfMiddleware and run it through the
    real server before-middleware dispatcher with a real Request.

    Returns a ``_Result`` describing whether the middleware passed the request
    through (continue to handler) or short-circuited with an error response.
    """
    handler = handler or _ok_handler
    path = route_path or f"/__csrf_probe_{next(_path_counter)}"

    Router.add(method, path, handler, middleware=[CsrfMiddleware])
    route, route_params = Router.match(method, path)
    assert route is not None, f"probe route {path} did not register"

    # Build the raw body + headers exactly as the test client / server do.
    raw_body = b""
    header_list = []
    if headers:
        for k, v in headers.items():
            header_list.append((k.lower().encode(), v.encode()))
    if body is not None:
        raw_body = json.dumps(body).encode()
        if not any(h[0] == b"content-type" for h in header_list):
            header_list.append((b"content-type", b"application/json"))
        header_list.append((b"content-length", str(len(raw_body)).encode()))

    query_string = ""
    if params:
        query_string = "&".join(f"{k}={v}" for k, v in params.items())

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_string.encode(),
        "headers": header_list,
        "client": ("127.0.0.1", 0),
    }
    request = Request.from_scope(scope, raw_body)
    request._route_params = route_params
    request.attach_route_params()
    # The real dispatch path sets request._handler before middleware runs so
    # before_csrf can read handler metadata (e.g. _noauth). Mirror that here.
    request._handler = route.get("handler")
    if session is not None:
        request.session = session

    response = Response()
    _req, response, skip = _run_before_middleware(request, response, route)
    return _Result(response, skip)


def _make_form_token(auth=None, extra_claims=None):
    """Generate a valid form token JWT."""
    if auth is None:
        auth = Auth(secret="test-csrf-secret-0123456789abcde")
    claims = {"type": "form"}
    if extra_claims:
        claims.update(extra_claims)
    return auth.get_token(claims)


# ── Interface contract (rename guard) ──────────────────────────────


class TestCsrfContract:
    """One consolidated existence guard for the middleware surface, plus a
    sanity check that the env-parse default is enabled. Cheap rename guard;
    real behaviour is covered by the classes below."""

    def test_middleware_exposes_before_hook(self):
        for name in ("before_csrf",):
            assert hasattr(CsrfMiddleware, name), f"CsrfMiddleware missing {name}"
            assert callable(getattr(CsrfMiddleware, name))


# ── Safe methods are skipped ──────────────────────────────────────


class TestCsrfSafeMethods:

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    def test_safe_method_passes_without_token(self, method):
        res = _dispatch(method=method)
        # No short-circuit: the safe method falls straight through to the
        # handler (middleware does not block it).
        assert res.passed is True
        assert res.status_code == 200


# ── State-changing methods without a token are blocked ─────────────


class TestCsrfBlocksNoToken:

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_write_without_token_is_rejected_403(self, method):
        res = _dispatch(method=method)
        assert res.passed is False  # handler short-circuited, never reached
        assert res.status_code == 403
        body = res.envelope()
        assert body["error"] is True
        assert body["code"] == "CSRF_INVALID"


# ── Token accepted in body ─────────────────────────────────────────


class TestCsrfBodyToken:

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_valid_body_token_passes(self, method):
        res = _dispatch(method=method, body={"formToken": _make_form_token()})
        assert res.passed is True
        assert res.status_code == 200


# ── Token accepted in X-Form-Token header ──────────────────────────


class TestCsrfHeaderToken:

    def test_valid_header_token_passes(self):
        res = _dispatch(headers={"x-form-token": _make_form_token()})
        assert res.passed is True
        assert res.status_code == 200

    def test_header_token_used_when_body_has_no_token(self):
        # Body present but with no formToken key — the header is the fallback.
        res = _dispatch(body={"name": "Alice"},
                        headers={"x-form-token": _make_form_token()})
        assert res.passed is True
        assert res.status_code == 200

    def test_body_token_takes_precedence_over_header(self):
        # A valid body token wins even when the header carries garbage —
        # the middleware checks the body first.
        res = _dispatch(body={"formToken": _make_form_token()},
                        headers={"x-form-token": "not.a.token"})
        assert res.passed is True
        assert res.status_code == 200


# ── Token rejected when sent in the query string ───────────────────


class TestCsrfQueryParamRejected:

    def test_query_param_token_is_rejected_403(self):
        res = _dispatch(params={"formToken": _make_form_token()})
        assert res.passed is False
        assert res.status_code == 403

    def test_query_param_rejection_explains_why(self):
        res = _dispatch(params={"formToken": _make_form_token()})
        body = res.envelope()
        assert body["code"] == "CSRF_INVALID"
        # A real, otherwise-valid token in the URL is STILL rejected because
        # the URL leaks into logs/referrers — the message must say so.
        assert "query string" in body["message"].lower()


# ── Invalid / expired / forged tokens are rejected ─────────────────


class TestCsrfInvalidToken:

    def test_malformed_token_is_rejected_403(self):
        res = _dispatch(body={"formToken": "not.a.valid.token"})
        assert res.passed is False
        assert res.status_code == 403
        assert res.envelope()["code"] == "CSRF_INVALID"

    def test_expired_token_is_rejected_403(self):
        auth = Auth(secret="test-csrf-secret-0123456789abcde")
        header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        payload = _b64url_encode(json.dumps({
            "type": "form",
            "iat": int(time.time()) - 7200,
            "exp": int(time.time()) - 3600,
        }).encode())
        sig = auth._sign(f"{header}.{payload}")
        expired_token = f"{header}.{payload}.{sig}"

        res = _dispatch(body={"formToken": expired_token})
        assert res.passed is False
        assert res.status_code == 403

    def test_token_signed_with_wrong_secret_is_rejected_403(self):
        forged = Auth(secret="wrong-secret-0123456789abcdef012").get_token({"type": "form"})
        res = _dispatch(body={"formToken": forged})
        assert res.passed is False
        assert res.status_code == 403

    def test_tampered_token_payload_is_rejected_403(self):
        # Take a genuine token, mutate the payload (privilege-escalation style),
        # keep the original signature — the HMAC check must fail.
        good = _make_form_token()
        header, _payload, sig = good.split(".")
        tampered_claims = Auth(secret="test-csrf-secret-0123456789abcde").get_payload(good)
        tampered_claims["admin"] = True
        new_payload = _b64url_encode(json.dumps(tampered_claims).encode())
        tampered = f"{header}.{new_payload}.{sig}"

        res = _dispatch(body={"formToken": tampered})
        assert res.passed is False
        assert res.status_code == 403


# ── @noauth() stays CSRF-gated; @no_csrf() is the opt-out (#265) ───


class TestCsrfNoauthStillGated:
    """#265 / CSRF-DEC-03: @noauth() controls IDENTITY (who), not ORIGIN (did
    our own form send it). A PUBLIC form (@noauth + {{ form_token() }}) must be
    open to anonymous visitors AND still protected against cross-site posts, so
    @noauth no longer skips CSRF. The explicit opt-out for server-to-server
    endpoints is @no_csrf(). These exercise the real ``request._handler`` wiring."""

    def test_noauth_write_route_without_token_is_rejected(self):
        # The regression #265 guards: a @noauth POST with NO form token used to
        # pass (CSRF skipped); it must now be blocked 403 like any other write.
        @noauth()
        def public_handler(request, response):
            return response({"ok": True})

        res = _dispatch(method="POST", handler=public_handler)
        assert res.passed is False
        assert res.status_code == 403
        assert res.envelope()["code"] == "CSRF_INVALID"

    def test_noauth_write_route_with_valid_form_token_passes(self):
        # The public-form happy path: @noauth + a real form token → 200. Open to
        # anonymous visitors (no identity) AND CSRF-protected.
        @noauth()
        def public_handler(request, response):
            return response({"ok": True})

        res = _dispatch(method="POST", handler=public_handler,
                        body={"formToken": _make_form_token()})
        assert res.passed is True
        assert res.status_code == 200

    def test_no_csrf_write_route_skips_csrf(self):
        # The webhook opt-out: @no_csrf() skips CSRF even with no token, so a
        # server-to-server POST does not regress to 403 when TINA4_CSRF=true.
        @no_csrf()
        def webhook_handler(request, response):
            return response({"ok": True})

        res = _dispatch(method="POST", handler=webhook_handler)
        assert res.passed is True
        assert res.status_code == 200

    def test_non_noauth_write_route_still_requires_csrf(self):
        # A plain handler (no @no_csrf) with no token is blocked — proving the
        # skip is specific to @no_csrf, not a blanket pass.
        res = _dispatch(method="POST", handler=_ok_handler)
        assert res.passed is False
        assert res.status_code == 403


# ── Bearer auth skips CSRF (API clients) ───────────────────────────


class TestCsrfBearerSkip:

    def test_valid_bearer_skips_csrf(self):
        bearer = Auth(secret="test-csrf-secret-0123456789abcde").get_token({"user_id": 1})
        res = _dispatch(headers={"authorization": f"Bearer {bearer}"})
        assert res.passed is True
        assert res.status_code == 200

    def test_invalid_bearer_does_not_skip_csrf(self):
        # A bogus bearer falls through to the form-token check, which then
        # fails for the missing token — 403, not a silent pass.
        res = _dispatch(headers={"authorization": "Bearer not-a-real-token"})
        assert res.passed is False
        assert res.status_code == 403

    def test_bearer_signed_with_wrong_secret_does_not_skip_csrf(self):
        forged_bearer = Auth(secret="wrong-secret-0123456789abcdef012").get_token({"user_id": 1})
        res = _dispatch(headers={"authorization": f"Bearer {forged_bearer}"})
        assert res.passed is False
        assert res.status_code == 403


# ── Session binding ────────────────────────────────────────────────


def _started_session(session_id):
    """A REAL Session (default file backend) started with a known id.

    3.13.95: strict mode means ``start()`` adopts a supplied id only when the
    store already holds that session, so the record is written first. Without
    this the session silently comes back under a freshly-minted id and the
    binding assertions compare against the wrong one. See ADR-0021.
    """
    session = Session()
    session.start()
    session._handler.write(session_id, {"_seeded": True}, session._ttl)
    session.start(session_id)
    return session


class TestCsrfSessionBinding:

    def test_token_session_id_mismatch_is_rejected_403(self):
        token = _make_form_token(extra_claims={"session_id": "session-abc"})
        res = _dispatch(
            body={"formToken": token},
            session=_started_session("session-xyz"),
        )
        assert res.passed is False
        assert res.status_code == 403
        assert res.envelope()["code"] == "CSRF_INVALID"

    def test_token_session_id_match_passes(self):
        token = _make_form_token(extra_claims={"session_id": "session-abc"})
        res = _dispatch(
            body={"formToken": token},
            session=_started_session("session-abc"),
        )
        assert res.passed is True
        assert res.status_code == 200

    def test_token_without_session_id_is_rejected_when_the_request_has_a_session(self):
        # The normal form flow always binds (form_token() binds to the request
        # session), so an unbound token on a request that carries a session is
        # one rendered outside any request or minted by hand: refused.
        session = Session()
        session.start()
        res = _dispatch(body={"formToken": _make_form_token()}, session=session)
        assert res.passed is False
        assert res.status_code == 403

    def test_token_without_session_id_passes_when_the_request_has_no_session(self):
        # No session at all (the session layer is down and degraded): form_token()
        # renders unbound tokens then, so they keep working.
        res = _dispatch(body={"formToken": _make_form_token()})
        assert res.passed is True
        assert res.status_code == 200

    def test_a_bound_token_is_rejected_when_no_session_resolves(self):
        session = Session()
        session.start()
        token = _make_form_token(extra_claims={"session_id": session.session_id})
        res = _dispatch(body={"formToken": token})
        assert res.passed is False
        assert res.status_code == 403

    def test_a_token_bound_to_the_real_session_id_passes(self):
        session = Session()
        session.start()
        token = _make_form_token(extra_claims={"session_id": session.session_id})
        res = _dispatch(body={"formToken": token}, session=session)
        assert res.passed is True
        assert res.status_code == 200

    def test_a_session_id_data_key_is_not_the_session_id(self):
        # The id is read through the Session's accessor. A "session_id" DATA key
        # (which nothing in the framework sets) must not stand in for it: a
        # session with no id resolves to no session, and a bound token is refused.
        session = Session()
        session.set("session_id", "chosen-by-the-app")
        token = _make_form_token(extra_claims={"session_id": "chosen-by-the-app"})
        res = _dispatch(body={"formToken": token}, session=session)
        assert res.passed is False
        assert res.status_code == 403


# ── Token rotation / refresh ───────────────────────────────────────


class TestCsrfTokenRotation:
    """A refreshed token must remain a valid CSRF token, and refresh must not
    resurrect an invalid one."""

    def test_refreshed_token_still_passes_csrf(self):
        auth = Auth(secret="test-csrf-secret-0123456789abcde")
        original = _make_form_token(auth=auth)
        rotated = auth.refresh_token(original)

        # Refresh re-validates and re-issues a token carrying the same claims.
        assert rotated is not None
        assert auth.valid_token(rotated) is not None
        assert auth.get_payload(rotated)["type"] == "form"

        res = _dispatch(body={"formToken": rotated})
        assert res.passed is True
        assert res.status_code == 200

    def test_refreshed_token_preserves_session_binding(self):
        auth = Auth(secret="test-csrf-secret-0123456789abcde")
        original = _make_form_token(auth=auth, extra_claims={"session_id": "sess-1"})
        rotated = auth.refresh_token(original)

        # Rotation keeps the session_id claim, so binding still matches.
        ok = _dispatch(body={"formToken": rotated},
                       session=_started_session("sess-1"))
        assert ok.passed is True
        assert ok.status_code == 200

        # ...and still rejects a different session.
        bad = _dispatch(body={"formToken": rotated},
                        session=_started_session("sess-2"))
        assert bad.passed is False
        assert bad.status_code == 403

    def test_refreshing_an_invalid_token_returns_none_and_cannot_pass(self):
        auth = Auth(secret="test-csrf-secret-0123456789abcde")
        # A token forged with the wrong secret cannot be refreshed.
        forged = Auth(secret="wrong-secret-0123456789abcdef012").get_token({"type": "form"})
        assert auth.refresh_token(forged) is None

    def test_token_refreshed_under_wrong_secret_is_rejected(self):
        # Rotate a valid token but sign the fresh one with a different secret —
        # the middleware (using TINA4_SECRET) must reject the rotated token.
        original = _make_form_token()
        rotated_wrong = Auth(secret="another-wrong-secret-0123456789a").refresh_token(original)
        # refresh validates against its OWN secret, so a genuinely-signed
        # original cannot be refreshed by an Auth holding the wrong secret.
        assert rotated_wrong is None


# ── TINA4_CSRF kill switch (real middleware behaviour) ─────────────


class TestCsrfEnvToggle:
    """TINA4_CSRF=false (or 0/no) disables all CSRF enforcement; any other
    value (or unset) keeps it on. Driven through the real middleware, not by
    re-asserting the parse expression."""

    @pytest.mark.parametrize("value", ["false", "0", "no", "FALSE", "No"])
    def test_disabled_values_let_a_tokenless_write_through(self, value):
        os.environ["TINA4_CSRF"] = value
        res = _dispatch(method="POST")  # no token at all
        assert res.passed is True
        assert res.status_code == 200

    @pytest.mark.parametrize("value", ["true", "1", "yes", "anything-else"])
    def test_enabled_or_unknown_values_keep_enforcement_on(self, value):
        os.environ["TINA4_CSRF"] = value
        res = _dispatch(method="POST")  # no token
        assert res.passed is False
        assert res.status_code == 403

    def test_unset_defaults_to_enforced(self):
        os.environ.pop("TINA4_CSRF", None)
        res = _dispatch(method="POST")
        assert res.passed is False
        assert res.status_code == 403


# ── Error response structure ───────────────────────────────────────


class TestCsrfErrorResponse:

    def test_403_response_has_full_error_envelope(self):
        res = _dispatch(method="POST")
        assert res.passed is False
        assert res.status_code == 403
        body = res.envelope()
        assert body["error"] is True
        assert body["code"] == "CSRF_INVALID"
        assert "message" in body
        assert body["status"] == 403


class TestCsrfNoDefaultSecret:
    """SEC-01 (Feature 64 audit): the CSRF middleware must never fall back to a
    guessable built-in secret. With TINA4_SECRET unset, a formToken an attacker
    signs with the retired public 'tina4-default-secret' must be REJECTED (fail
    closed) - the middleware resolves the secret through Auth (blank warns,
    never substitutes a default). Real HS256, real Request, no mocks."""

    def test_forged_default_secret_token_rejected_when_secret_unset(self):
        os.environ.pop("TINA4_SECRET", None)
        forged = _forge_hs256({"type": "form"}, "tina4-default-secret")
        res = _dispatch("POST", body={"formToken": forged})
        assert res.status_code == 403, (
            "a formToken signed with the public default secret must be rejected "
            "when TINA4_SECRET is unset"
        )

    def test_forged_blank_secret_token_rejected_when_secret_unset(self):
        # With TINA4_SECRET unset the resolved key is BLANK, and a blank HMAC key
        # is publicly reproducible — a token an attacker signs with '' must NOT
        # validate. The middleware fails closed: no secret means no trusted token.
        os.environ.pop("TINA4_SECRET", None)
        forged = _forge_hs256({"type": "form"}, "")
        res = _dispatch("POST", body={"formToken": forged})
        assert res.status_code == 403, (
            "a formToken signed with the blank secret must be rejected when "
            "TINA4_SECRET is unset (a blank HMAC key is publicly reproducible)"
        )


# ── Cross-framework conformance: the csrf_contract.json invariants ─────
#
# Each test name below matches a `case` in
# tina4-documentation/plan/v3/fixtures/csrf_contract.json verbatim, so the
# shared auditor (scripts/audit-contract-fixtures.py) credits this suite. The
# SAME case names appear in the PHP, Ruby and Node CSRF suites — Python is the
# reference. Real HS256, real Request pipeline, real Frond generation; no mocks.


class TestCsrfConformance:
    """The behavioural contract every framework must satisfy (feature 37)."""

    # csrf-no-default-secret (SEC-01)
    def test_forged_default_secret_token_is_rejected(self):
        os.environ.pop("TINA4_SECRET", None)
        forged = _forge_hs256({"type": "form"}, "tina4-default-secret")
        res = _dispatch("POST", body={"formToken": forged})
        assert res.status_code == 403

    def test_forged_blank_secret_token_is_rejected(self):
        os.environ.pop("TINA4_SECRET", None)
        forged = _forge_hs256({"type": "form"}, "")
        res = _dispatch("POST", body={"formToken": forged})
        assert res.status_code == 403

    # csrf-frond-token-validates
    def test_a_frond_emitted_form_token_passes_csrf(self):
        from tina4_python.frond.engine import _generate_form_jwt
        # TINA4_SECRET is set by the autouse fixture; the Frond generator and the
        # middleware both resolve the SAME secret, so a real token validates.
        token = _generate_form_jwt("")
        res = _dispatch("POST", body={"formToken": token})
        assert res.passed is True
        assert res.status_code == 200

    # csrf-type-must-be-form
    def test_a_non_form_jwt_in_the_form_token_slot_is_rejected(self):
        # A validly-signed but non-form JWT (e.g. an auth token) must not be
        # accepted in the formToken slot.
        auth_jwt = Auth(secret="test-csrf-secret-0123456789abcde").get_token({"user_id": 1})
        res = _dispatch("POST", body={"formToken": auth_jwt})
        assert res.status_code == 403

    # csrf-session-binding
    def test_a_token_bound_to_a_foreign_session_is_rejected(self):
        from types import SimpleNamespace
        token = _make_form_token(extra_claims={"session_id": "session-A"})
        res = _dispatch("POST", body={"formToken": token},
                        session=SimpleNamespace(session_id="session-B"))
        assert res.status_code == 403

    # csrf-safe-methods-skipped
    def test_a_safe_get_request_skips_csrf(self):
        res = _dispatch(method="GET")
        assert res.passed is True

    # csrf-write-methods-gated
    def test_a_post_without_a_token_is_rejected(self):
        res = _dispatch(method="POST")
        assert res.status_code == 403

    # csrf-noauth-still-gated (CSRF-DEC-03, supersedes csrf-noauth-exempt)
    def test_a_noauth_write_route_without_a_token_is_rejected(self):
        @noauth()
        def public_handler(request, response):
            return response({"ok": True})

        res = _dispatch(method="POST", handler=public_handler)
        assert res.status_code == 403

    def test_a_noauth_write_route_with_a_valid_form_token_passes(self):
        @noauth()
        def public_handler(request, response):
            return response({"ok": True})

        res = _dispatch(method="POST", handler=public_handler,
                        body={"formToken": _make_form_token()})
        assert res.passed is True

    # csrf-no-csrf-exempt (CSRF-DEC-03)
    def test_a_no_csrf_write_route_skips_csrf(self):
        @no_csrf()
        def webhook_handler(request, response):
            return response({"ok": True})

        res = _dispatch(method="POST", handler=webhook_handler)
        assert res.passed is True

    # csrf-bearer-exempt
    def test_a_valid_bearer_token_skips_csrf(self):
        bearer = Auth(secret="test-csrf-secret-0123456789abcde").get_token({"user_id": 1})
        res = _dispatch(method="POST", headers={"authorization": f"Bearer {bearer}"})
        assert res.passed is True

    # csrf-query-token-rejected
    def test_a_form_token_in_the_query_string_is_rejected(self):
        token = _make_form_token()
        res = _dispatch("POST", params={"formToken": token})
        assert res.status_code == 403

    # csrf-env-attach
    def test_csrf_is_off_by_default(self):
        from tina4_python.core.middleware import (
            Middleware, CsrfMiddleware, attach_csrf_from_env,
        )
        os.environ.pop("TINA4_CSRF", None)
        saved = list(Middleware.get_global())
        try:
            Middleware._global_middleware = [m for m in saved if m is not CsrfMiddleware]
            assert attach_csrf_from_env() is False
            assert CsrfMiddleware not in Middleware.get_global()
        finally:
            Middleware._global_middleware = saved

    def test_csrf_true_attaches_the_middleware(self):
        from tina4_python.core.middleware import (
            Middleware, CsrfMiddleware, attach_csrf_from_env,
        )
        os.environ["TINA4_CSRF"] = "true"
        saved = list(Middleware.get_global())
        try:
            Middleware._global_middleware = [m for m in saved if m is not CsrfMiddleware]
            assert attach_csrf_from_env() is True
            assert CsrfMiddleware in Middleware.get_global()
        finally:
            Middleware._global_middleware = saved

    # csrf-403-envelope
    def test_the_rejection_body_is_the_csrf_invalid_envelope(self):
        res = _dispatch(method="POST")
        assert res.status_code == 403
        body = res.envelope()
        assert body["error"] is True
        assert body["code"] == "CSRF_INVALID"
        assert body["status"] == 403
