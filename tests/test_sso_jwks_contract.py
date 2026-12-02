# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ADR-0114: SSO verifies the ID token against the provider's JWKS (tina4-nodejs#230).

Runs tests/fixtures/sso_jwks_contract.json, the same executable fixture the other
three frameworks run. NO DOUBLES: real RSA and EC keys are generated here, the
discovery document, JWKS, token and UserInfo endpoints are served by a real HTTP
server on a loopback socket, every token carries a real signature, and the Tina4
Session is a real file Session. The "cryptography absent" state is a real child
interpreter started with -S (no site-packages), not a stub.
"""
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from tina4_python.session import FileSessionHandler, Session
from tina4_python.sso import Sso, SsoError

CONTRACT = json.loads((Path(__file__).parent / "fixtures" / "sso_jwks_contract.json").read_text())
CONFIG = CONTRACT["configuration"]
REPO_ROOT = str(Path(__file__).resolve().parent.parent)

# Every fixture case this suite runs, by name. Pinned here so the contract audit
# finds each name in this file and so a case added to (or dropped from) the
# fixture fails this suite instead of silently going unrun.
CASE_NAMES = [
    "jwks mode needs no client secret or introspection endpoint",
    "discovery without jwks uri fails",
    "negative clock skew fails configuration",
    "negative jwks max age fails configuration",
    "rs256 token from a published key is accepted",
    "es256 token from a published key is accepted",
    "token naming an unpublished kid is rejected",
    "token without a kid is accepted when exactly one published key fits",
    "token without a kid is rejected when several published keys fit",
    "published key without a kid verifies a token without a kid",
    "tampered payload is rejected",
    "token signed by an unpublished key under a published kid is rejected",
    "encryption key cannot verify a token",
    "key published for another algorithm cannot verify a token",
    "alg none is rejected",
    "hs256 signed with the public key is rejected",
    "token without a subject is rejected",
    "wrong issuer is rejected",
    "wrong audience is rejected",
    "audience list containing the client is accepted",
    "authorized party mismatch is rejected",
    "token expired beyond the clock skew is rejected",
    "token expired within the clock skew is accepted",
    "token not yet valid is rejected",
    "token without exp is rejected",
    "token with a non numeric exp is rejected",
    "nonce mismatch is rejected",
    "userinfo for another subject is rejected",
    "key rotation refetches once and then serves from the cache",
    "unknown kid refetches at most once",
    "a removed key stops verifying once the cache is older than the max age",
    "refresh with a new id token updates the identity",
    "refresh id token for another subject clears sso",
    "refresh with a forged id token clears sso",
    "refresh without an id token keeps the identity",
    "introspection userinfo for the same subject is merged",
    "introspection userinfo for another subject is rejected",
    "introspection without a subject takes the userinfo subject",
    "introspection refresh with userinfo for another subject clears sso",
    "jwks without cryptography fails configuration",
]


def _cases(invariant_id):
    return next(inv["cases"] for inv in CONTRACT["invariants"] if inv["id"] == invariant_id)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _uint(value: int, size: int = 0) -> str:
    return _b64(value.to_bytes(size or (value.bit_length() + 7) // 8, "big"))


# ── keys and tokens ──────────────────────────────────────────────────────────

def _generate_keys():
    keys = {}
    for name, spec in CONTRACT["keys"].items():
        if spec["kty"] == "RSA":
            private = rsa.generate_private_key(public_exponent=65537, key_size=spec["bits"])
            numbers = private.public_key().public_numbers()
            jwk = {"kty": "RSA", "n": _uint(numbers.n), "e": _uint(numbers.e)}
        else:
            private = ec.generate_private_key(ec.SECP256R1())
            numbers = private.public_key().public_numbers()
            jwk = {"kty": "EC", "crv": "P-256", "x": _uint(numbers.x, 32), "y": _uint(numbers.y, 32)}
        keys[name] = {"private": private, "jwk": {**jwk, **spec["jwk"]}}
    return keys


KEYS = _generate_keys()


def _resolve(value, issuer, nonce):
    if isinstance(value, list):
        return [_resolve(item, issuer, nonce) for item in value]
    if not isinstance(value, str):
        return value
    if value == "$issuer":
        return issuer
    if value == "$client_id":
        return CONFIG["client_id"]
    if value == "$nonce":
        return nonce
    if value.startswith("$now"):
        return int(time.time()) + int(value[4:] or 0)
    return value


def make_token(spec, issuer, nonce):
    """Build and REALLY sign an ID token from a fixture token spec."""
    claims = {**CONTRACT["base_claims"], **spec.get("claims", {})}
    for name in spec.get("remove", []):
        claims.pop(name, None)
    claims = {key: _resolve(value, issuer, nonce) for key, value in claims.items()}
    header = {"alg": spec["alg"], "typ": "JWT"}
    if spec.get("kid") is not None:
        header["kid"] = spec["kid"]
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
    data = signing_input.encode()
    if spec["alg"] == "RS256":
        signature = KEYS[spec["key"]]["private"].sign(data, padding.PKCS1v15(), hashes.SHA256())
    elif spec["alg"] == "ES256":
        r, s = decode_dss_signature(KEYS[spec["key"]]["private"].sign(data, ec.ECDSA(hashes.SHA256())))
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    elif spec["alg"] == "HS256":
        secret = KEYS[spec["hmac_secret_from"]]["private"].public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        signature = hmac.new(secret, data, hashlib.sha256).digest()
    else:
        signature = b""
    if spec.get("tamper") == "payload":
        forged = {**claims, "sub": "attacker"}
        signing_input = f"{signing_input.split('.')[0]}.{_b64(json.dumps(forged).encode())}"
    return f"{signing_input}.{_b64(signature)}"


# ── a real OIDC provider on a loopback socket ────────────────────────────────

class Provider:
    """Discovery, JWKS, token and UserInfo endpoints over real HTTP."""

    def __init__(self):
        self.publish([name for name, spec in CONTRACT["keys"].items() if spec["published"]])
        self.jwks_fetches = 0
        self.with_jwks_uri = True
        self.id_token = None
        self.userinfo = dict(CONTRACT["userinfo"])
        self.introspection = None  # a dict switches the provider into introspection mode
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
                if self.path == "/.well-known/openid-configuration":
                    document = {
                        "issuer": provider.issuer,
                        "authorization_endpoint": provider.issuer + "/authorize",
                        "token_endpoint": provider.issuer + "/token",
                        "userinfo_endpoint": provider.issuer + "/userinfo",
                    }
                    if provider.with_jwks_uri:
                        document["jwks_uri"] = provider.issuer + "/jwks"
                    if provider.introspection is not None:
                        document["introspection_endpoint"] = provider.issuer + "/introspect"
                    return self._json(document)
                if self.path == "/jwks":
                    provider.jwks_fetches += 1
                    return self._json({"keys": provider.keys})
                if self.path == "/userinfo":
                    return self._json(provider.userinfo)
                self.send_error(404)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/introspect" and provider.introspection is not None:
                    return self._json(provider.introspection)
                if self.path != "/token":
                    return self.send_error(404)
                tokens = {"access_token": "opaque-access-token", "token_type": "Bearer",
                          "expires_in": 300, "refresh_token": "refresh-token"}
                if provider.id_token is not None:
                    tokens["id_token"] = provider.id_token
                return self._json(tokens)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def publish(self, names):
        self.keys = [KEYS[name]["jwk"] for name in names]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def provider():
    value = Provider()
    yield value
    value.close()


@pytest.fixture
def no_client_secret(monkeypatch):
    # Test-environment isolation: a developer's shell must not turn this into a
    # confidential client. Nothing in the framework is patched.
    monkeypatch.delenv("TINA4_SSO_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("TINA4_SSO_CLOCK_SKEW", raising=False)


def make_sso(provider, case=None, **overrides):
    """A fresh Sso for a case: jwks by default, introspection (with its secret) when the case says so."""
    case = case or {}
    options = dict(verify=case.get("verify", CONFIG["verify"]), claim_map=CONFIG["claim_map"])
    if options["verify"] == "introspection":
        options["client_secret"] = "tina4-secret"
        response = {k: v for k, v in CONTRACT["introspection_response"].items()
                    if k not in case.get("remove_introspection", [])}
        provider.introspection = {k: _resolve(v, provider.issuer, None) for k, v in response.items()}
    options.update(case.get("options", {}))
    options.update(overrides)
    return Sso(issuer=provider.issuer, client_id=CONFIG["client_id"], redirect_uri=CONFIG["redirect_uri"], **options)


def real_session(directory):
    value = Session(FileSessionHandler(directory))
    value.start()
    return value


def sign_in(sso, provider, spec, userinfo=None):
    """login() then callback() through the real provider, with the case's ID token."""
    directory = tempfile.mkdtemp(prefix="tina4-sso-jwks-")
    session = real_session(directory)
    query = parse_qs(urlparse(sso.login(session, "/dashboard")).query)
    provider.id_token = make_token(spec, provider.issuer, query["nonce"][0])
    provider.userinfo = {**CONTRACT["userinfo"], **(userinfo or {})}
    try:
        return sso.callback(session, {"state": query["state"][0], "code": "code-1"}), session
    except SsoError as error:
        error.session = session
        raise


def expect_outcome(sso, provider, case_or_step, userinfo=None):
    if "publish" in case_or_step:
        provider.publish(case_or_step["publish"])
    if case_or_step["expect"] == "accept":
        result, session = sign_in(sso, provider, case_or_step["token"], userinfo)
        identity = result["identity"]
        assert identity["issuer"] == provider.issuer
        assert {key: identity[key] for key in CONTRACT["accepted_identity"]} == CONTRACT["accepted_identity"]
        assert session.get(Sso.SESSION_KEY)["identity"] == identity
        return session
    with pytest.raises(SsoError) as caught:
        sign_in(sso, provider, case_or_step["token"], userinfo)
    assert case_or_step["error"] in str(caught.value)
    assert caught.value.session.get(Sso.SESSION_KEY) is None, "a rejected token must create no identity"
    return None


# ── the suite ────────────────────────────────────────────────────────────────

def test_fixture_cases_are_the_ones_this_suite_runs():
    assert CONTRACT["adr"] == "ADR-0114"
    assert [case["name"] for inv in CONTRACT["invariants"] for case in inv["cases"]] == CASE_NAMES


def test_jwks_mode_needs_no_client_secret_or_introspection_endpoint(provider, no_client_secret):
    sso = make_sso(provider)
    assert sso.client_secret is None
    metadata = sso.discover()
    assert "introspection_endpoint" not in metadata and metadata["jwks_uri"]
    expect_outcome(sso, provider, _cases("id-token-signature-verifies-against-published-keys")[0])


def test_discovery_without_jwks_uri_fails(provider, no_client_secret):
    provider.with_jwks_uri = False
    with pytest.raises(SsoError, match="jwks_uri"):
        make_sso(provider).discover()


def test_negative_clock_skew_fails_configuration(provider, no_client_secret):
    with pytest.raises(SsoError, match="TINA4_SSO_CLOCK_SKEW"):
        make_sso(provider, clock_skew=-1)
    assert make_sso(provider).clock_skew == CONFIG["clock_skew"]


def test_negative_jwks_max_age_fails_configuration(provider, no_client_secret):
    with pytest.raises(SsoError, match="TINA4_SSO_JWKS_MAX_AGE"):
        make_sso(provider, jwks_max_age=-1)
    assert make_sso(provider).jwks_max_age == CONFIG["jwks_max_age"]


TOKEN_CASES = [
    case for inv in ("id-token-signature-verifies-against-published-keys", "id-token-algorithm-is-pinned",
                     "id-token-claims-are-strict", "userinfo-subject-must-match-the-verified-token")
    for case in _cases(inv) if "refresh_userinfo" not in case
]


@pytest.mark.parametrize("case", TOKEN_CASES, ids=[case["name"] for case in TOKEN_CASES])
def test_token_case(provider, no_client_secret, case):
    expect_outcome(make_sso(provider, case), provider, case, case.get("userinfo"))


INTROSPECTION_REFRESH = [case for case in _cases("userinfo-subject-must-match-the-verified-token") if "refresh_userinfo" in case]


@pytest.mark.parametrize("case", INTROSPECTION_REFRESH, ids=[case["name"] for case in INTROSPECTION_REFRESH])
def test_introspection_refresh_case(provider, no_client_secret, case):
    sso = make_sso(provider, case)
    session = expect_outcome(sso, provider, {**case, "expect": "accept"})
    provider.userinfo = {**CONTRACT["userinfo"], **case["refresh_userinfo"]}
    with pytest.raises(SsoError, match=case["error"]):
        sso.refresh(session)
    assert session.get(Sso.SESSION_KEY) is None, "a failed refresh must clear SSO"


@pytest.mark.parametrize("case", _cases("jwks-cache-refetches-sparingly-and-expires"),
                         ids=[case["name"] for case in _cases("jwks-cache-refetches-sparingly-and-expires")])
def test_jwks_cache_and_refetch(provider, no_client_secret, case):
    sso = make_sso(provider, case)
    for step in case["steps"]:
        if "publish" in step:
            provider.publish(step["publish"])
            continue
        if "sleep_seconds" in step:
            time.sleep(step["sleep_seconds"])  # real wall-clock time: the cache max age is real time
            continue
        expect_outcome(sso, provider, step)
        assert provider.jwks_fetches == step["jwks_fetches"], step


@pytest.mark.parametrize("case", _cases("refresh-verifies-a-returned-id-token"),
                         ids=[case["name"] for case in _cases("refresh-verifies-a-returned-id-token")])
def test_refresh_case(provider, no_client_secret, case):
    sso = make_sso(provider)
    session = expect_outcome(sso, provider, _cases("id-token-signature-verifies-against-published-keys")[0])
    spec = case["refresh_token"]
    provider.id_token = None if spec is None else make_token(spec, provider.issuer, None)
    if case["expect"] == "accept":
        identity = sso.refresh(session)
        assert identity["roles"] == case["expect_roles"]
        assert session.get(Sso.SESSION_KEY)["identity"]["roles"] == case["expect_roles"]
        assert session.get(Sso.SESSION_KEY)["access_token"] == "opaque-access-token"
        return
    with pytest.raises(SsoError, match=case["error"]):
        sso.refresh(session)
    assert session.get(Sso.SESSION_KEY) is None, "a failed refresh must clear SSO"


def test_jwks_without_cryptography_fails_configuration():
    body = textwrap.dedent("""
        import importlib.util
        assert importlib.util.find_spec("pytest") is None, "CONTROL: site-packages still visible"
        assert importlib.util.find_spec("cryptography") is None
        from tina4_python.sso import Sso, SsoError
        try:
            Sso(issuer="http://127.0.0.1:9", client_id="tina4-app",
                redirect_uri="http://127.0.0.1:9/auth/callback", verify="jwks")
        except SsoError as error:
            print("REFUSED:", str(error).replace(chr(10), " "))
        else:
            print("ACCEPTED")
    """)
    proc = subprocess.run([sys.executable, "-S", "-c", body], env={**os.environ, "PYTHONPATH": REPO_ROOT},
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("REFUSED:"), proc.stdout
    assert "cryptography" in proc.stdout and "pip install cryptography" in proc.stdout
