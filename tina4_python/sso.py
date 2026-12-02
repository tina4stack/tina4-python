# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Provider-neutral, configuration-first OpenID Connect SSO."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request as UrlRequest, urlopen


class SsoError(RuntimeError):
    """An OIDC configuration, protocol, or verification failure."""


# ADR-0114: jwks mode verifies the ID token locally. Only these algorithms are
# accepted, each pinned to the key type (and curve) that may verify it. none,
# HS* and everything else are refused before any key is touched.
_JWKS_ALGORITHMS = {"RS256": ("RSA", None), "ES256": ("EC", "P-256")}

# At most one unknown-kid JWKS refetch per window (seconds), so a stream of
# invented kids can never become a provider fetch per request (ADR-0114 s5).
_JWKS_REFETCH_COOLDOWN = 60

_CRYPTOGRAPHY_MISSING = (
    "jwks verification needs the cryptography package. Python's standard library "
    "has no RSA or ECDSA, and Tina4 does not add a dependency for you. Install it:\n"
    "    uv add cryptography       (or: pip install cryptography)\n"
    "Or keep TINA4_SSO_VERIFY=introspection, which needs no package."
)


def _require_cryptography():
    """The asymmetric primitives jwks mode needs, or a loud SsoError.

    The same opt-in Auth RS256 uses: the import is the detection, and Tina4 never
    declares the package. Called at configuration (so a missing package fails at
    startup, not at the first login) and again at verification.
    """
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError:
        raise SsoError(_CRYPTOGRAPHY_MISSING) from None
    return InvalidSignature, hashes, ec, padding, rsa, encode_dss_signature


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _numeric(value) -> bool:
    """An RFC 7519 NumericDate: a JSON number. bool is an int subclass, so excluded."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same(left, right) -> bool:
    """Constant-time string equality that also accepts non-ASCII input."""
    return hmac.compare_digest(str(left).encode(), str(right).encode())


def _expires_at(tokens: dict) -> int:
    """When the provider's access token lapses; 0 when it gave no lifetime.

    0 means "no provider expiry" and the identity then lives as long as the
    session. It must never be "now", which is already in the past by the next
    request (ADR-0079 s5).
    """
    lifetime = int(tokens.get("expires_in") or 0)
    return int(time.time()) + lifetime if lifetime > 0 else 0


def live_session_identity(stored) -> "dict | None":
    """The stored SSO identity, only while it is live (ADR-0079 s5).

    ``stored`` is the reserved ``_tina4_sso`` session value. The identity needs
    an issuer and a subject, and a numeric ``expires_at`` that is 0 (no
    provider lifetime) or still in the future.
    """
    if not isinstance(stored, dict):
        return None
    identity = stored.get("identity")
    if not (isinstance(identity, dict) and identity.get("issuer") and identity.get("subject")):
        return None
    expires_at = stored.get("expires_at", 0)
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    if expires_at and int(time.time()) >= expires_at:
        return None
    return identity


class Sso:
    PENDING_KEY = "_tina4_sso_pending"
    SESSION_KEY = "_tina4_sso"
    _mounted = False

    def __init__(self, issuer=None, client_id=None, client_secret=None,
                 redirect_uri=None, scopes=None, verify=None,
                 post_logout_redirect_uri=None, claim_map=None, timeout=10,
                 clock_skew=None):
        self.issuer = (issuer or os.environ.get("TINA4_SSO_ISSUER", "")).rstrip("/")
        self.client_id = client_id or os.environ.get("TINA4_SSO_CLIENT_ID", "")
        self.client_secret = client_secret if client_secret is not None else os.environ.get("TINA4_SSO_CLIENT_SECRET")
        self.redirect_uri = redirect_uri or os.environ.get("TINA4_SSO_REDIRECT_URI", "")
        self.scopes = scopes or self._json_env("TINA4_SSO_SCOPES", ["openid", "profile", "email"])
        self.verify = (verify or os.environ.get("TINA4_SSO_VERIFY", "introspection")).lower()
        self.post_logout_redirect_uri = post_logout_redirect_uri or os.environ.get("TINA4_SSO_POST_LOGOUT_REDIRECT_URI")
        self.claim_map = claim_map or self._json_env("TINA4_SSO_CLAIM_MAP", {})
        self.timeout = timeout
        self.clock_skew = self._clock_skew(clock_skew)
        self.metadata = {}
        self._jwks = None
        self._jwks_refetched_at = None
        self._validate_config()

    @classmethod
    def from_issuer(cls, issuer=None, **kwargs):
        value = cls(issuer=issuer, **kwargs)
        value.discover()
        return value

    @staticmethod
    def configured():
        return all(os.environ.get(key) for key in (
            "TINA4_SSO_ISSUER", "TINA4_SSO_CLIENT_ID", "TINA4_SSO_REDIRECT_URI"
        ))

    @staticmethod
    def _json_env(name, default):
        raw = os.environ.get(name)
        if raw is None or raw == "":
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SsoError(f"{name} must be valid JSON") from exc

    @staticmethod
    def _clock_skew(value):
        """TINA4_SSO_CLOCK_SKEW: seconds of leeway on exp/nbf, a non-negative integer (default 60)."""
        raw = value if value is not None else os.environ.get("TINA4_SSO_CLOCK_SKEW", 60)
        if isinstance(raw, str) and raw.strip().isdigit():
            raw = int(raw.strip())
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise SsoError("TINA4_SSO_CLOCK_SKEW must be a non-negative integer")
        return raw

    @staticmethod
    def _loopback(host):
        return host in {"localhost", "127.0.0.1", "::1"}

    @classmethod
    def _secure_url(cls, value, name):
        parsed = urlparse(value)
        if not parsed.scheme or not parsed.hostname:
            raise SsoError(f"{name} must be an absolute URL")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and cls._loopback(parsed.hostname)):
            raise SsoError(f"{name} must use HTTPS except on loopback")

    def _validate_config(self):
        if not self.issuer or not self.client_id or not self.redirect_uri:
            raise SsoError("TINA4_SSO_ISSUER, TINA4_SSO_CLIENT_ID and TINA4_SSO_REDIRECT_URI are required")
        self._secure_url(self.issuer, "issuer")
        self._secure_url(self.redirect_uri, "redirect URI")
        if self.verify not in {"introspection", "jwks"}:
            raise SsoError("TINA4_SSO_VERIFY must be introspection or jwks")
        if self.verify == "jwks":
            _require_cryptography()
        if self.verify == "introspection" and not self.client_secret:
            raise SsoError("introspection verification requires TINA4_SSO_CLIENT_SECRET")
        if not isinstance(self.scopes, list) or "openid" not in self.scopes:
            raise SsoError("TINA4_SSO_SCOPES must be a list containing openid")

    def _request_json(self, url, form=None, bearer=None, basic=False):
        headers = {"Accept": "application/json"}
        data = None
        if form is not None:
            data = urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if basic:
            raw = f"{self.client_id}:{self.client_secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        try:
            with urlopen(UrlRequest(url, data=data, headers=headers), timeout=self.timeout) as response:
                result = json.loads(response.read().decode())
        except (HTTPError, URLError, OSError, json.JSONDecodeError) as exc:
            raise SsoError("OIDC provider request failed") from exc
        if not isinstance(result, dict):
            raise SsoError("OIDC provider returned a non-object response")
        return result

    def discover(self, force=False):
        if self.metadata and not force:
            return dict(self.metadata)
        result = self._request_json(f"{self.issuer}/.well-known/openid-configuration")
        if result.get("issuer") != self.issuer:
            raise SsoError("OIDC discovery issuer does not exactly match configuration")
        required = ["authorization_endpoint", "token_endpoint"]
        if self.verify == "introspection":
            required.append("introspection_endpoint")
        else:
            required.append("jwks_uri")
        for key in required:
            if not result.get(key):
                raise SsoError(f"OIDC discovery is missing {key}")
            self._secure_url(result[key], key)
        self.metadata = result
        return dict(result)

    @staticmethod
    def _safe_return(value):
        if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
            return "/"
        return "/" if any(ord(char) < 32 for char in value) else value

    def login(self, request_or_session, return_to="/"):
        session = getattr(request_or_session, "session", request_or_session)
        if session is None:
            raise SsoError("SSO login requires a Tina4 Session")
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        session.set(self.PENDING_KEY, {
            "state": state, "nonce": nonce, "verifier": verifier,
            "return_to": self._safe_return(return_to), "created_at": int(time.time()),
        })
        session.save()
        query = urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "response_type": "code", "scope": " ".join(self.scopes),
            "state": state, "nonce": nonce, "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return f"{self.discover()['authorization_endpoint']}?{query}"

    @staticmethod
    def _jwt_payload(token):
        try:
            part = token.split(".")[1]
            return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        except (IndexError, ValueError, json.JSONDecodeError) as exc:
            raise SsoError("provider returned an invalid ID token") from exc

    def _introspect(self, access_token):
        result = self._request_json(self.discover()["introspection_endpoint"], {
            "token": access_token, "token_type_hint": "access_token"
        }, basic=True)
        if result.get("active") is not True or result.get("iss") != self.issuer:
            raise SsoError("OIDC access token is inactive or has the wrong issuer")
        audience = result.get("aud", result.get("client_id"))
        valid = self.client_id in audience if isinstance(audience, list) else audience == self.client_id
        valid = valid or result.get("client_id") == self.client_id
        if not valid:
            raise SsoError("OIDC token audience mismatch")
        return result

    def _load_jwks(self):
        """Fetch the provider's key set and REPLACE the cache, so a removed key stops verifying."""
        result = self._request_json(self.discover()["jwks_uri"])
        keys = result.get("keys")
        if not isinstance(keys, list):
            raise SsoError("OIDC JWKS is malformed")
        self._jwks = {
            key["kid"]: key for key in keys
            if isinstance(key, dict) and isinstance(key.get("kid"), str)
        }

    def _signing_key(self, kid):
        """The published JWK for kid: cached, with one refetch per cooldown for an unknown kid."""
        if self._jwks is None:
            self._load_jwks()
        if kid not in self._jwks:
            now = time.monotonic()
            if self._jwks_refetched_at is None or now - self._jwks_refetched_at >= _JWKS_REFETCH_COOLDOWN:
                self._jwks_refetched_at = now
                self._load_jwks()
        key = self._jwks.get(kid)
        if key is None:
            raise SsoError("OIDC ID token signing key is unknown")
        return key

    @staticmethod
    def _public_key(jwk, alg, crypto):
        """Import a JWK the algorithm may use; the JWK's own use/alg must agree with it."""
        kty, crv = _JWKS_ALGORITHMS[alg]
        if (jwk.get("kty") != kty or (crv and jwk.get("crv") != crv)
                or jwk.get("use", "sig") != "sig" or jwk.get("alg", alg) != alg):
            raise SsoError("OIDC ID token signing key does not match its algorithm")
        _, _, ec, _, rsa, _ = crypto
        try:
            if kty == "RSA":
                return rsa.RSAPublicNumbers(
                    int.from_bytes(_b64url_decode(jwk["e"]), "big"),
                    int.from_bytes(_b64url_decode(jwk["n"]), "big"),
                ).public_key()
            return ec.EllipticCurvePublicNumbers(
                int.from_bytes(_b64url_decode(jwk["x"]), "big"),
                int.from_bytes(_b64url_decode(jwk["y"]), "big"),
                ec.SECP256R1(),
            ).public_key()
        except (KeyError, TypeError, ValueError) as exc:
            raise SsoError("OIDC ID token signing key is malformed") from exc

    def _verify_id_token(self, token, nonce=None):
        """Verify an ID token's signature against the JWKS, then its claims (ADR-0114)."""
        parts = token.split(".") if isinstance(token, str) else []
        if len(parts) != 3:
            raise SsoError("OIDC ID token is malformed")
        try:
            header = json.loads(_b64url_decode(parts[0]))
            claims = json.loads(_b64url_decode(parts[1]))
            signature = _b64url_decode(parts[2])
        except (ValueError, TypeError) as exc:
            raise SsoError("OIDC ID token is malformed") from exc
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise SsoError("OIDC ID token is malformed")
        alg = header.get("alg")
        if alg not in _JWKS_ALGORITHMS:
            raise SsoError("OIDC ID token algorithm is not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise SsoError("OIDC ID token has no key id")
        crypto = _require_cryptography()
        invalid_signature, hashes, ec, padding, _, encode_dss_signature = crypto
        key = self._public_key(self._signing_key(kid), alg, crypto)
        signing_input = f"{parts[0]}.{parts[1]}".encode()
        try:
            if alg == "RS256":
                key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
            else:
                if len(signature) != 64:
                    raise invalid_signature()
                der = encode_dss_signature(
                    int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
                )
                key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
        except invalid_signature:
            raise SsoError("OIDC ID token signature is invalid") from None
        self._check_id_token_claims(claims, nonce)
        return claims

    def _check_id_token_claims(self, claims, nonce):
        if claims.get("iss") != self.issuer:
            raise SsoError("OIDC ID token issuer mismatch")
        audience = claims.get("aud")
        if not (audience == self.client_id if isinstance(audience, str)
                else isinstance(audience, list) and self.client_id in audience):
            raise SsoError("OIDC ID token audience mismatch")
        if "azp" in claims and claims["azp"] != self.client_id:
            raise SsoError("OIDC ID token authorized party mismatch")
        now = time.time()
        expires = claims.get("exp")
        if not _numeric(expires):
            raise SsoError("OIDC ID token exp is missing or invalid")
        if now >= expires + self.clock_skew:
            raise SsoError("OIDC ID token has expired")
        if "nbf" in claims:
            if not _numeric(claims["nbf"]):
                raise SsoError("OIDC ID token nbf is invalid")
            if now < claims["nbf"] - self.clock_skew:
                raise SsoError("OIDC ID token is not yet valid")
        if nonce is not None and not _same(claims.get("nonce", ""), nonce):
            raise SsoError("OIDC ID token nonce mismatch")

    def _with_userinfo(self, claims, access_token, metadata):
        """Merge UserInfo over verified ID-token claims, only for the same subject (OIDC Core 5.3.2)."""
        if not metadata.get("userinfo_endpoint"):
            return claims
        info = self._request_json(metadata["userinfo_endpoint"], bearer=access_token)
        if info.get("sub") != claims.get("sub"):
            raise SsoError("OIDC UserInfo subject does not match the ID token")
        return {**claims, **info}

    @staticmethod
    def _claim(claims, path, fallback):
        value = claims
        for part in (path or fallback).split("."):
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value

    def _normalize(self, claims):
        subject = self._claim(claims, self.claim_map.get("subject"), "sub")
        issuer = self._claim(claims, self.claim_map.get("issuer"), "iss") or self.issuer
        if not subject or issuer != self.issuer:
            raise SsoError("OIDC identity is missing a valid issuer or subject")
        roles = self._claim(claims, self.claim_map.get("roles"), "realm_access.roles") or []
        roles += (claims.get("resource_access", {}).get(self.client_id, {}) or {}).get("roles", [])
        groups = self._claim(claims, self.claim_map.get("groups"), "groups") or []
        return {
            "issuer": issuer, "subject": subject,
            "username": self._claim(claims, self.claim_map.get("username"), "preferred_username"),
            "email": self._claim(claims, self.claim_map.get("email"), "email"),
            "name": self._claim(claims, self.claim_map.get("name"), "name"),
            "roles": sorted(set(map(str, roles))), "groups": sorted(set(map(str, groups))),
        }

    def callback(self, request_or_session, query=None):
        session = getattr(request_or_session, "session", request_or_session)
        query = query if query is not None else getattr(request_or_session, "query", {})
        pending = session.get(self.PENDING_KEY) if session else None
        if session:
            session.delete(self.PENDING_KEY)
        state, code = str(query.get("state", "")), str(query.get("code", ""))
        if not isinstance(pending, dict) or not code or not hmac.compare_digest(state, str(pending.get("state", ""))):
            raise SsoError("OIDC callback state is invalid or already consumed")
        if int(time.time()) - int(pending.get("created_at", 0)) > 600:
            raise SsoError("OIDC callback state has expired")
        tokens = self._request_json(self.discover()["token_endpoint"], {
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.redirect_uri, "client_id": self.client_id,
            "code_verifier": pending["verifier"],
        }, basic=bool(self.client_secret))
        access_token, id_token = tokens.get("access_token"), tokens.get("id_token")
        if not access_token or not id_token:
            raise SsoError("OIDC token response is incomplete")
        if self.verify == "jwks":
            claims = self._verify_id_token(id_token, nonce=str(pending.get("nonce", "")))
            claims = self._with_userinfo(claims, access_token, self.discover())
        else:
            claims = self._introspect(access_token)
            if not hmac.compare_digest(str(self._jwt_payload(id_token).get("nonce", "")), str(pending.get("nonce", ""))):
                raise SsoError("OIDC ID token nonce mismatch")
            if self.discover().get("userinfo_endpoint"):
                claims.update(self._request_json(self.discover()["userinfo_endpoint"], bearer=access_token))
        identity = self._normalize(claims)
        session.regenerate()
        session.set(self.SESSION_KEY, {
            "version": 1, "identity": identity, "access_token": access_token,
            "refresh_token": tokens.get("refresh_token"), "id_token": id_token,
            "expires_at": _expires_at(tokens),
        })
        return {"identity": identity, "return_to": self._safe_return(pending.get("return_to"))}

    def identity(self, request_or_session):
        session = getattr(request_or_session, "session", request_or_session)
        stored = session.get(self.SESSION_KEY) if session else None
        identity = live_session_identity(stored)
        if identity is not None and hasattr(request_or_session, "user"):
            request_or_session.user = identity
        return identity

    def refresh(self, request_or_session):
        session = getattr(request_or_session, "session", request_or_session)
        stored = session.get(self.SESSION_KEY) if session else None
        refresh_token = stored.get("refresh_token") if isinstance(stored, dict) else None
        if not refresh_token:
            if session:
                session.delete(self.SESSION_KEY)
            raise SsoError("OIDC session cannot be refreshed")
        try:
            tokens = self._request_json(self.discover()["token_endpoint"], {
                "grant_type": "refresh_token", "refresh_token": refresh_token,
                "client_id": self.client_id,
            }, basic=bool(self.client_secret))
            access_token = tokens.get("access_token")
            if self.verify == "jwks":
                identity = self._refreshed_identity(stored, tokens)
            else:
                claims = self._introspect(access_token)
                if self.discover().get("userinfo_endpoint"):
                    claims.update(self._request_json(self.discover()["userinfo_endpoint"], bearer=access_token))
                identity = self._normalize(claims)
            stored.update({
                "identity": identity, "access_token": access_token,
                "refresh_token": tokens.get("refresh_token") or refresh_token,
                "id_token": tokens.get("id_token") or stored.get("id_token"),
                "expires_at": _expires_at(tokens),
            })
            session.set(self.SESSION_KEY, stored)
            return identity
        except Exception:
            session.delete(self.SESSION_KEY)
            raise

    def _refreshed_identity(self, stored, tokens):
        """jwks mode: verify a returned ID token (no nonce) for the same subject, else keep the identity."""
        if not tokens.get("access_token"):
            raise SsoError("OIDC refresh response is incomplete")
        if not tokens.get("id_token"):
            return stored["identity"]
        claims = self._verify_id_token(tokens["id_token"])
        if self._normalize(claims)["subject"] != (stored.get("identity") or {}).get("subject"):
            raise SsoError("OIDC refreshed ID token subject changed")
        return self._normalize(self._with_userinfo(claims, tokens["access_token"], self.discover()))

    def logout(self, request_or_session, return_to="/"):
        session = getattr(request_or_session, "session", request_or_session)
        stored = session.get(self.SESSION_KEY) if session else {}
        id_token = stored.get("id_token") if isinstance(stored, dict) else None
        if session:
            session.destroy()
        endpoint = self.discover().get("end_session_endpoint")
        target = self.post_logout_redirect_uri or self._safe_return(return_to)
        if not endpoint:
            return target
        params = {"post_logout_redirect_uri": target, "client_id": self.client_id}
        if id_token:
            params["id_token_hint"] = id_token
        return f"{endpoint}?{urlencode(params)}"

    @classmethod
    def mount_configured(cls):
        """Mount the canonical routes when SSO configuration is present."""
        if cls._mounted or not cls.configured():
            return False
        from tina4_python.core.router import Router

        owned = {("GET", "/auth/login"), ("GET", "/auth/callback"), ("POST", "/auth/logout")}
        collisions = [
            f"{route['method']} {route['path']}" for route in Router.get_routes()
            if (route["method"], route["path"]) in owned
        ]
        if collisions:
            raise SsoError("SSO route collision: " + ", ".join(collisions))
        sso = cls.from_issuer()

        def login_route(request, response):
            return response.redirect(sso.login(request, request.query.get("return_to", "/")))

        def callback_route(request, response):
            try:
                return response.redirect(sso.callback(request)["return_to"])
            except SsoError as exc:
                return response.error("SSO_CALLBACK_FAILED", str(exc), 400)

        def logout_route(request, response):
            return response.redirect(sso.logout(request, request.query.get("return_to", "/")))

        Router.add("GET", "/auth/login", login_route, auth_required=False)
        Router.add("GET", "/auth/callback", callback_route, auth_required=False)
        Router.add("POST", "/auth/logout", logout_route, auth_required=True)
        cls._mounted = True
        return True


SSO = Sso
