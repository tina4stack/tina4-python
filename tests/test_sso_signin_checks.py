# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SSO sign-in, identity choice and sign-out, through the mounted /auth routes.

NO DOUBLES: a real OpenID provider (discovery, JWKS, token, introspection,
UserInfo and end-session endpoints) runs on a loopback socket inside this
suite, its RSA keys are generated here, every ID token carries a real
signature, and every request goes through TestClient into the real router,
auth gate and file Session.
"""
import base64
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tina4_python.auth import Auth
from tina4_python.core.router import Router
from tina4_python.sso import Sso, SsoError
from tina4_python.test_client import TestClient

CLIENT_ID = "client-1"
SUBJECT = "subject-1"
REPO_ROOT = str(Path(__file__).resolve().parent.parent)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _uint(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid):
    numbers = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256", "n": _uint(numbers.n), "e": _uint(numbers.e)}


def sign(claims, key=SIGNING_KEY, kid="k1", alg="RS256"):
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
    signature = b"" if alg == "none" else key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64(signature)}"


class Provider:
    """A tiny OpenID provider over real HTTP on loopback."""

    def __init__(self):
        self.keys = [_jwk(SIGNING_KEY, "k1")]
        self.jwks_fetches = 0
        self.end_session = True
        self.id_token = None
        self.expires_in = 3600
        self.introspection = {"active": True, "client_id": CLIENT_ID, "sub": SUBJECT, "preferred_username": "ada"}
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                base = provider.issuer
                if self.path == "/.well-known/openid-configuration":
                    document = {
                        "issuer": base, "authorization_endpoint": base + "/authorize",
                        "token_endpoint": base + "/token", "introspection_endpoint": base + "/introspect",
                        "userinfo_endpoint": base + "/userinfo", "jwks_uri": base + "/jwks",
                    }
                    if provider.end_session:
                        document["end_session_endpoint"] = base + "/logout"
                    return self._json(document)
                if self.path == "/jwks":
                    provider.jwks_fetches += 1
                    return self._json({"keys": provider.keys})
                if self.path == "/userinfo":
                    return self._json({"sub": SUBJECT, "email": "ada@example.test"})
                self.send_error(404)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/introspect":
                    return self._json({**provider.introspection, "iss": provider.issuer})
                if self.path == "/token":
                    tokens = {"access_token": "AT-1", "refresh_token": "RT-SECRET-1", "token_type": "Bearer",
                              "id_token": provider.id_token}
                    if provider.expires_in is not None:
                        tokens["expires_in"] = provider.expires_in
                    return self._json(tokens)
                self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def claims(self, nonce, **overrides):
        now = int(time.time())
        base = {"iss": self.issuer, "aud": CLIENT_ID, "sub": SUBJECT, "exp": now + 300, "iat": now, "nonce": nonce}
        base.update(overrides)
        return {key: value for key, value in base.items() if value is not None}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def provider():
    value = Provider()
    yield value
    value.close()


@pytest.fixture
def app(provider, monkeypatch, tmp_path):
    """The SSO routes mounted from configuration, plus one secured route."""
    for name in ("TINA4_SSO_VERIFY", "TINA4_SSO_POST_LOGOUT_REDIRECT_URI", "TINA4_SSO_CLOCK_SKEW",
                 "TINA4_SSO_SCOPES", "TINA4_SSO_CLAIM_MAP", "TINA4_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TINA4_SECRET", "k" * 48)
    monkeypatch.setenv("TINA4_SESSION_PATH", str(tmp_path / "sessions"))
    monkeypatch.setenv("TINA4_SSO_ISSUER", provider.issuer)
    monkeypatch.setenv("TINA4_SSO_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("TINA4_SSO_CLIENT_SECRET", "s3cret")
    monkeypatch.setenv("TINA4_SSO_REDIRECT_URI", "http://127.0.0.1:7145/auth/callback")
    Router.clear()
    Sso._mounted = False

    async def me(request, response):
        return response.json({"user": request.user})

    Router.get("/me", me).secure()
    assert Sso.mount_configured()
    yield {"client": TestClient(), "sessions": tmp_path / "sessions"}
    Router.clear()
    Sso._mounted = False


def cookie_of(response, old=None):
    found = [c.split(";")[0] for c in response.get_all("set-cookie") if c.startswith("tina4_session=")]
    return {"Cookie": found[0]} if found else old


def start(app):
    response = app["client"].get("/auth/login")
    query = parse_qs(urlparse(response.headers["location"]).query)
    return cookie_of(response), query["state"][0], query["nonce"][0]


def sign_in(app, provider, token=None, **claims):
    cookie, state, nonce = start(app)
    provider.id_token = token(nonce) if callable(token) else sign(provider.claims(nonce, **claims))
    response = app["client"].get(f"/auth/callback?code=abc&state={state}", headers=cookie)
    return response, cookie_of(response, cookie)


def stored_records(app):
    return [p.read_text() for p in app["sessions"].glob("*") if p.is_file() and "RT-SECRET-1" in p.read_text()]


# ── the ID token is verified in the default (introspection) mode ─────────────

def test_introspection_mode_accepts_a_properly_signed_id_token(app, provider):
    response, cookie = sign_in(app, provider)
    assert response.status == 302, response.text()
    assert app["client"].get("/me", headers=cookie).json()["user"]["subject"] == SUBJECT


@pytest.mark.parametrize("label,make,error", [
    ("unsigned", lambda p: lambda n: sign(p.claims(n), alg="none"), "algorithm is not allowed"),
    ("signed by an unpublished key", lambda p: lambda n: sign(p.claims(n), key=OTHER_KEY), "signature is invalid"),
    ("from another issuer", lambda p: lambda n: sign(p.claims(n, iss="https://issuer.invalid")), "issuer mismatch"),
    ("for another audience", lambda p: lambda n: sign(p.claims(n, aud="another-app")), "audience mismatch"),
    ("for another authorized party", lambda p: lambda n: sign(p.claims(n, azp="another-app")), "authorized party"),
    ("long expired", lambda p: lambda n: sign(p.claims(n, exp=1)), "has expired"),
    ("issued in the future", lambda p: lambda n: sign(p.claims(n, iat=int(time.time()) + 600)), "issued in the future"),
    ("without iat", lambda p: lambda n: sign(p.claims(n, iat=None)), "iat is missing or invalid"),
    ("without a subject", lambda p: lambda n: sign(p.claims(n, sub=None)), "no subject"),
    ("for another subject", lambda p: lambda n: sign(p.claims(n, sub="someone-else")), "subject does not match"),
])
def test_introspection_mode_refuses_an_id_token(app, provider, label, make, error):
    response, cookie = sign_in(app, provider, token=make(provider))
    assert response.status == 400, (label, response.status)
    assert error in response.json()["message"], (label, response.json())
    assert app["client"].get("/me", headers=cookie).status == 401


def test_introspection_mode_refetches_the_key_set_for_an_unknown_kid(app, provider):
    response, _ = sign_in(app, provider)
    assert response.status == 302 and provider.jwks_fetches == 1
    provider.keys = [_jwk(OTHER_KEY, "k2")]
    response, cookie = sign_in(app, provider, token=lambda n: sign(provider.claims(n), key=OTHER_KEY, kid="k2"))
    assert response.status == 302, response.text()
    assert provider.jwks_fetches == 2
    response, _ = sign_in(app, provider, token=lambda n: sign(provider.claims(n), key=OTHER_KEY, kid="k2"))
    assert response.status == 302 and provider.jwks_fetches == 2, "a known kid is served from the cache"


def test_introspection_mode_without_cryptography_verifies_rs256_with_the_standard_library(provider):
    """A real interpreter with no site-packages signs in against the real provider."""
    body = textwrap.dedent("""
        import importlib.util, json, sys
        assert importlib.util.find_spec("cryptography") is None, "CONTROL: cryptography still importable"
        from urllib.parse import parse_qs, urlparse
        from urllib.request import Request, urlopen
        from tina4_python.sso import Sso, SsoError

        class Session(dict):
            def set(self, key, value): self[key] = value
            def save(self): pass
            def delete(self, key): self.pop(key, None)
            def regenerate(self): pass

        issuer, = sys.argv[1:]
        for label in ("good", "forged"):
            sso = Sso(issuer=issuer, client_id="client-1", client_secret="s3cret",
                      redirect_uri="http://127.0.0.1:7145/auth/callback")
            session = Session()
            query = parse_qs(urlparse(sso.login(session)).query)
            urlopen(Request(issuer + "/__sign", data=json.dumps(
                {"nonce": query["nonce"][0], "forged": label == "forged"}).encode())).read()
            try:
                result = sso.callback(session, {"state": query["state"][0], "code": "abc"})
                print(label, "ACCEPTED", result["identity"]["subject"])
            except SsoError as error:
                print(label, "REFUSED", error)
    """)

    original = provider.server.RequestHandlerClass.do_POST

    def do_post(handler):
        if handler.path == "/__sign":
            request = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            key = OTHER_KEY if request["forged"] else SIGNING_KEY
            provider.id_token = sign(provider.claims(request["nonce"]), key=key)
            return handler._json({})
        return original(handler)

    provider.server.RequestHandlerClass.do_POST = do_post
    env = {**os.environ, "PYTHONPATH": REPO_ROOT}
    env.pop("TINA4_SSO_VERIFY", None)
    proc = subprocess.run([sys.executable, "-S", "-c", body, provider.issuer], env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == f"good ACCEPTED {SUBJECT}", proc.stdout
    assert lines[1].startswith("forged REFUSED") and "signature is invalid" in lines[1], proc.stdout


# ── the callback state ───────────────────────────────────────────────────────

def test_a_wrong_state_leaves_the_pending_sign_in_in_place(app, provider):
    cookie, state, nonce = start(app)
    provider.id_token = sign(provider.claims(nonce))
    wrong = app["client"].get("/auth/callback?code=abc&state=wrong-state", headers=cookie)
    assert wrong.status == 400
    right = app["client"].get(f"/auth/callback?code=abc&state={state}", headers=cookie)
    assert right.status == 302, right.text()
    again = app["client"].get(f"/auth/callback?code=abc&state={state}", headers=cookie_of(right, cookie))
    assert again.status == 400, "a matching state is still single-use"


@pytest.mark.parametrize("state", ["caf%C3%A9", "%00", "a" * 5000])
def test_an_unusual_state_is_refused_with_400(app, provider, state):
    cookie, _, _ = start(app)
    response = app["client"].get(f"/auth/callback?code=abc&state={state}", headers=cookie)
    assert response.status == 400, response.text()
    assert response.json()["code"] == "SSO_CALLBACK_FAILED"


def test_a_non_ascii_state_is_refused_by_callback():
    sso = Sso(issuer="https://id.example", client_id=CLIENT_ID, client_secret="s3cret",
              redirect_uri="https://app.example/auth/callback")

    class Session(dict):
        def set(self, key, value):
            self[key] = value

        def delete(self, key):
            self.pop(key, None)

    session = Session({Sso.PENDING_KEY: {"state": "expected", "nonce": "n", "verifier": "v",
                                         "created_at": int(time.time())}})
    with pytest.raises(SsoError, match="state is invalid"):
        sso.callback(session, {"state": "café", "code": "abc"})


# ── a token and a live SSO session on one request: the token decides ─────────

def test_a_valid_token_decides_the_identity_over_a_live_sso_session(app, provider):
    response, cookie = sign_in(app, provider)
    assert response.status == 302
    other = Auth.get_token_static({"sub": "someone-else"})
    me = app["client"].get("/me", headers={**cookie, "Authorization": f"Bearer {other}"})
    assert me.status == 200
    assert me.json()["user"]["sub"] == "someone-else"
    assert "subject" not in me.json()["user"]
    assert app["client"].get("/me", headers=cookie).json()["user"]["subject"] == SUBJECT


# ── sign-out ────────────────────────────────────────────────────────────────

def test_sign_out_sends_the_provider_an_absolute_return_address(app, provider):
    _, cookie = sign_in(app, provider)
    response = app["client"].post("/auth/logout", json={}, headers=cookie)
    assert response.status == 302, response.text()
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["post_logout_redirect_uri"] == ["http://127.0.0.1:7145/"]


def test_sign_out_return_address_keeps_the_local_path(app, provider):
    _, cookie = sign_in(app, provider)
    response = app["client"].post("/auth/logout?return_to=/bye", json={}, headers=cookie)
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["post_logout_redirect_uri"] == ["http://127.0.0.1:7145/bye"]


def test_sign_out_works_after_the_provider_token_lifetime(app, provider):
    provider.expires_in = 2
    response, cookie = sign_in(app, provider)
    assert response.status == 302
    assert app["client"].get("/me", headers=cookie).status == 200
    assert len(stored_records(app)) == 1
    time.sleep(2.5)
    assert app["client"].get("/me", headers=cookie).status == 401
    response = app["client"].post("/auth/logout", json={}, headers=cookie)
    assert response.status == 302, response.text()
    assert stored_records(app) == [], "the provider's tokens must leave the session store"


def test_sign_out_without_a_session_still_answers(app, provider):
    response = app["client"].post("/auth/logout", json={})
    assert response.status == 302, response.text()
