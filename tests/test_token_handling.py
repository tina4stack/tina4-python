# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Token handling, driven through the real dispatch (TestClient) where a route
# is involved. One rule per block, the same rule in all four frameworks:
#
#   * TINA4_API_KEY sent as Bearer opens a secured route with no user attached;
#     a role guard still refuses it.
#   * A Bearer token that is presented and fails verification is a 401, even
#     when the body, the session or a live SSO session would authenticate the
#     request. The body slot is the one carve-out (ADR-0079 s1.3): a body token
#     that fails (an expired or invalid form token) is skipped, as if no body
#     token had been sent.
#   * Every token the framework mints carries exp; a lifetime of 0 means the
#     configured default, and a negative one falls back to it.
#   * One lifetime rule for every helper: the argument (minutes), else
#     TINA4_TOKEN_EXPIRES_IN, else TINA4_TOKEN_LIMIT, else 60. A setting that is
#     not a positive whole number falls back to 60 instead of raising.
#   * Only a JSON object is a token payload.
#   * The FreshToken the gate returns for a body token never outlives the
#     token that was presented.
#   * The Bearer scheme is matched without regard to case or extra blanks.
#   * The API-key check compares bytes, so any text is refused, never raised.
#   * The gallery Auth demo signs with its own demo key, not the app secret.
import base64
import hashlib
import hmac
import importlib.util
import json
import os

import pytest

from tina4_python import auth as auth_module
from tina4_python.auth import Auth, AuthMiddleware
from tina4_python.core.router import Router
from tina4_python.test_client import TestClient

SECRET = "token-handling-secret-0123456789abcdef"
API_KEY = "A" * 40


# Every setting a test here changes. The fixture records the real values,
# sets the baseline, and puts the real values back in its teardown.
_ENV_NAMES = ("TINA4_SECRET", "TINA4_API_KEY", "TINA4_TOKEN_LIMIT",
              "TINA4_TOKEN_EXPIRES_IN", "TINA4_JWT_ALGORITHM", "TINA4_DEBUG")


def _set_env(name, value):
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


@pytest.fixture(autouse=True)
def _env():
    saved = {name: os.environ.get(name) for name in _ENV_NAMES}
    _set_env("TINA4_SECRET", SECRET)
    _set_env("TINA4_API_KEY", API_KEY)
    for name in ("TINA4_TOKEN_LIMIT", "TINA4_TOKEN_EXPIRES_IN", "TINA4_JWT_ALGORITHM"):
        _set_env(name, None)
    try:
        yield
    finally:
        for name, value in saved.items():
            _set_env(name, value)


async def _echo(request, response):
    return response({"user": getattr(request, "user", None)})


async def _login(request, response):
    request.session.set("token", Auth.get_token_static({"sub": "u1"}))
    return response({"ok": True})


async def _whoami(request, response):
    return response({"user": getattr(request, "user", None)})


async def _sso_login(request, response):
    # A live provider-verified identity, as the SSO callback stores it.
    request.session.set("_tina4_sso", {"identity": {"issuer": "https://id.test", "subject": "s1"},
                                       "expires_at": 0})
    return response({"ok": True})


@pytest.fixture(autouse=True)
def _routes():
    Router.add("GET", "/__tok/secure", _echo).secure()
    Router.add("POST", "/__tok/write", _echo)
    Router.add("GET", "/__tok/admin", _echo).role("admin")
    Router.add("GET", "/__tok/login", _login)
    Router.add("GET", "/__tok/sso-login", _sso_login)
    Router.add("GET", "/__tok/mw", _whoami, middleware=[AuthMiddleware])
    yield


def _claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def _lifetime(token):
    c = _claims(token)
    return c["exp"] - c["iat"] if "exp" in c else None


def _sign(payload_json: str) -> str:
    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    signing_input = b64(b'{"alg":"HS256","typ":"JWT"}') + "." + b64(payload_json.encode())
    sig = hmac.new(SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return signing_input + "." + b64(sig)


def _bearer(token):
    return {"Authorization": "Bearer " + token}


def _session_cookie(client, path="/__tok/login"):
    return client.get(path).get_all("set-cookie")[0].split(";")[0]


def _expired_form_token():
    # A form token whose exp passed a minute ago, signed with the real key
    # (get_token always stamps its own exp).
    import time as _time
    now = int(_time.time())
    return _sign(json.dumps({"type": "form", "nonce": "n", "iat": now - 120, "exp": now - 60}))


# ── API key as Bearer ──────────────────────────────────────────

def test_api_key_as_bearer_opens_a_secured_route_with_no_user():
    r = TestClient().get("/__tok/secure", headers=_bearer(API_KEY))
    assert r.status == 200
    assert r.json() == {"user": None}


def test_api_key_as_bearer_is_forbidden_on_a_role_guarded_route():
    assert TestClient().get("/__tok/admin", headers=_bearer(API_KEY)).status == 403


# ── A failed credential is a failure ──────────────────────────

def test_invalid_bearer_is_401_even_with_a_valid_body_token():
    token = Auth.get_token_static({"sub": "u1"})
    r = TestClient().post("/__tok/write", json={"formToken": token}, headers=_bearer("not-a-token"))
    assert r.status == 401


def test_invalid_bearer_is_401_even_with_a_valid_session():
    client = TestClient()
    cookie = _session_cookie(client)
    assert client.post("/__tok/write", json={}, headers={"Cookie": cookie}).status == 200
    r = client.post("/__tok/write", json={}, headers={**_bearer("not-a-token"), "Cookie": cookie})
    assert r.status == 401


def test_invalid_bearer_is_401_even_with_a_live_sso_session():
    client = TestClient()
    cookie = _session_cookie(client, "/__tok/sso-login")
    assert client.post("/__tok/write", json={}, headers={"Cookie": cookie}).status == 200
    r = client.post("/__tok/write", json={}, headers={**_bearer("not-a-token"), "Cookie": cookie})
    assert r.status == 401


def test_expired_form_token_in_the_body_falls_through_to_the_session():
    client = TestClient()
    cookie = _session_cookie(client)
    token = _expired_form_token()
    assert Auth.valid_token_static(token) is None
    r = client.post("/__tok/write", json={"formToken": token}, headers={"Cookie": cookie})
    assert r.status == 200


def test_invalid_body_token_falls_through_to_the_session():
    client = TestClient()
    cookie = _session_cookie(client)
    r = client.post("/__tok/write", json={"formToken": "not-a-token"}, headers={"Cookie": cookie})
    assert r.status == 200


def test_invalid_body_token_alone_is_still_401():
    assert TestClient().post("/__tok/write", json={"formToken": "not-a-token"}).status == 401


def test_form_token_in_the_body_still_falls_through_to_the_session():
    # A form token is not a credential: it is skipped, not failed (ADR-0079).
    client = TestClient()
    cookie = _session_cookie(client)
    form = Auth.get_token_static({"type": "form", "nonce": "n"})
    r = client.post("/__tok/write", json={"formToken": form}, headers={"Cookie": cookie})
    assert r.status == 200


# ── Every minted token expires ─────────────────────────────────

@pytest.mark.parametrize("lifetime", [0, -1])
def test_lifetime_of_zero_or_less_means_the_configured_default(lifetime):
    token = Auth().get_token({"sub": "u1"}, expires_in=lifetime)
    assert _lifetime(token) == 3600
    assert TestClient().get("/__tok/secure", headers=_bearer(token)).status == 200
    _set_env("TINA4_TOKEN_EXPIRES_IN", "5")
    for token in (Auth().get_token({"sub": "u1"}, expires_in=lifetime),
                  Auth.get_token_static({"sub": "u1"}, expires_in=lifetime),
                  auth_module.get_token({"sub": "u1"}, expires_in=lifetime),
                  auth_module.refresh_token(Auth.get_token_static({"sub": "u1"}), expires_in=lifetime),
                  Auth(expires_in=lifetime).get_token({"sub": "u1"})):
        assert _lifetime(token) == 300


@pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5", " "])
def test_a_lifetime_setting_that_is_not_a_positive_number_falls_back_to_60(value):
    _set_env("TINA4_TOKEN_LIMIT", value)
    assert _lifetime(Auth().get_token({"sub": "u1"})) == 3600
    assert _lifetime(Auth.get_token_static({"sub": "u1"})) == 3600
    from tina4_python.frond.engine import Frond
    assert _lifetime(Frond().render_string("{{ form_token_value() }}", {})) == 3600
    # Verification no longer raises on a bad setting.
    assert Auth.valid_token_static("a.b.c") is None


# ── One lifetime rule for every helper ─────────────────────────

@pytest.mark.parametrize("name", ["TINA4_TOKEN_EXPIRES_IN", "TINA4_TOKEN_LIMIT"])
def test_every_mint_helper_honours_the_lifetime_setting(name):
    _set_env(name, "5")
    p = {"sub": "u1"}
    from tina4_python.frond.engine import Frond
    assert _lifetime(Auth().get_token(p)) == 300
    assert _lifetime(Auth.get_token(p)) == 300
    assert _lifetime(Auth.get_token_static(p)) == 300
    assert _lifetime(auth_module.get_token(p)) == 300
    assert _lifetime(auth_module.refresh_token(Auth.get_token_static(p))) == 300
    assert _lifetime(Auth.refresh_token_static(Auth.get_token_static(p))) == 300
    assert _lifetime(Frond().render_string("{{ form_token_value() }}", {})) == 300


def test_expires_in_wins_over_token_limit():
    _set_env("TINA4_TOKEN_EXPIRES_IN", "5")
    _set_env("TINA4_TOKEN_LIMIT", "7")
    assert _lifetime(Auth.get_token_static({"sub": "u1"})) == 300


def test_the_same_lifetime_argument_means_the_same_thing_everywhere():
    p = {"sub": "u1"}
    t = Auth.get_token_static(p)
    assert {
        _lifetime(Auth().get_token(p, expires_in=2)),
        _lifetime(Auth.get_token_static(p, expires_in=2)),
        _lifetime(auth_module.get_token(p, expires_in=2)),
        _lifetime(auth_module.refresh_token(t, expires_in=2)),
        _lifetime(Auth(expires_in=2).get_token(p)),
    } == {120}


# ── Only a JSON object is a payload ────────────────────────────

@pytest.mark.parametrize("payload_json", ["[1,2]", "[]", '"x"', "5", "null", "true"])
def test_a_payload_that_is_not_an_object_is_refused(payload_json):
    token = _sign(payload_json)
    assert Auth.valid_token_static(token) is None
    assert auth_module.refresh_token(token) is None
    assert TestClient().get("/__tok/secure", headers=_bearer(token)).status == 401


def test_an_object_payload_still_verifies():
    assert Auth.valid_token_static(_sign('{"sub":"u1"}')) == {"sub": "u1"}


# ── FreshToken never outlives the presented token ──────────────

def test_fresh_token_keeps_the_expiry_of_the_token_it_replaces():
    token = Auth().get_token({"sub": "u1", "role": "admin"}, expires_in=1)
    original_exp = _claims(token)["exp"]
    client = TestClient()
    for _ in range(3):
        r = client.post("/__tok/write", json={"formToken": token})
        assert r.status == 200
        token = r.headers.get("FreshToken")
        assert token
        assert _claims(token)["exp"] <= original_exp


# ── Bearer scheme ──────────────────────────────────────────────

@pytest.mark.parametrize("scheme", ["Bearer ", "bearer ", "BEARER ", "Bearer  ", "bearer\t"])
def test_bearer_scheme_is_matched_without_regard_to_case_or_blanks(scheme):
    token = Auth.get_token_static({"sub": "u1"})
    header = {"Authorization": scheme + token + " "}
    assert TestClient().get("/__tok/secure", headers=header).status == 200
    assert Auth.authenticate_request_static({"authorization": scheme + token}) is not None


def test_auth_middleware_reads_a_lower_case_scheme():
    token = Auth.get_token_static({"sub": "u1"})
    client = TestClient()
    assert client.get("/__tok/mw").status == 401
    r = client.get("/__tok/mw", headers={"Authorization": "bearer " + token})
    assert r.status == 200
    assert r.json()["user"]["sub"] == "u1"


# ── API key comparison ─────────────────────────────────────────

@pytest.mark.parametrize("value", ["café", "A" * 39 + "é", "", "\x00"])
def test_api_key_check_refuses_any_text_without_raising(value):
    assert Auth.validate_api_key(value) is False
    assert Auth.authenticate_request_static({"authorization": "Bearer " + value}) is None


def test_api_key_check_still_accepts_the_key():
    assert Auth.validate_api_key(API_KEY) is True
    assert Auth.validate_api_key("clé-ü", expected="clé-ü") is True


# ── Gallery Auth demo ──────────────────────────────────────────

def test_gallery_auth_demo_token_does_not_open_application_routes():
    _set_env("TINA4_DEBUG", "false")
    path = os.path.join(os.path.dirname(auth_module.__file__), "..", "gallery", "auth", "src",
                        "routes", "api", "gallery_auth.py")
    spec = importlib.util.spec_from_file_location("gallery_auth_demo", os.path.abspath(path))
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
    client = TestClient()
    login = client.post("/api/gallery/auth/login", json={"username": "anyone", "password": "x"})
    assert login.status == 200
    token = login.json()["token"]
    assert Auth.valid_token_static(token) is None
    assert client.post("/__tok/write", json={}, headers=_bearer(token)).status == 401
    assert client.get("/__tok/secure", headers=_bearer(token)).status == 401
    # The demo's own verify endpoint still accepts its own token.
    assert client.get("/api/gallery/auth/verify?token=" + token).json()["valid"]
