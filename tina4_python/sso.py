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


class SsoProviderUnavailable(SsoError):
    """The provider's discovery document could not be fetched (network, HTTP or
    a body that is not a JSON object). Not a configuration error: the SSO routes
    answer 503 SSO_PROVIDER_UNAVAILABLE and the fetch is retried later."""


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
    # Ceilings for the two time settings: a larger leeway would switch the ID
    # token's expiry check off, and keys trusted longer than a day would keep a
    # key the provider removed working long after it was withdrawn.
    MAX_CLOCK_SKEW = 300
    MAX_JWKS_MAX_AGE = 86400
    # After a failed discovery fetch the next one waits this long, so a provider
    # that is down is not asked again on every sign-in attempt.
    DISCOVERY_RETRY_SECONDS = 60
    _mounted = False

    def __init__(self, issuer=None, client_id=None, client_secret=None,
                 redirect_uri=None, scopes=None, verify=None,
                 post_logout_redirect_uri=None, claim_map=None, timeout=10,
                 clock_skew=None, jwks_max_age=None):
        self.issuer = (issuer or os.environ.get("TINA4_SSO_ISSUER", "")).rstrip("/")
        self.client_id = client_id or os.environ.get("TINA4_SSO_CLIENT_ID", "")
        self.client_secret = client_secret if client_secret is not None else os.environ.get("TINA4_SSO_CLIENT_SECRET")
        self.redirect_uri = redirect_uri or os.environ.get("TINA4_SSO_REDIRECT_URI", "")
        self.scopes = scopes or self._json_env("TINA4_SSO_SCOPES", ["openid", "profile", "email"])
        self.verify = (verify or os.environ.get("TINA4_SSO_VERIFY", "introspection")).lower()
        self.post_logout_redirect_uri = post_logout_redirect_uri or os.environ.get("TINA4_SSO_POST_LOGOUT_REDIRECT_URI")
        self.claim_map = claim_map or self._json_env("TINA4_SSO_CLAIM_MAP", {})
        self.timeout = timeout
        self.clock_skew = self._seconds(clock_skew, "TINA4_SSO_CLOCK_SKEW", 60, self.MAX_CLOCK_SKEW)
        self.jwks_max_age = self._seconds(jwks_max_age, "TINA4_SSO_JWKS_MAX_AGE", 3600, self.MAX_JWKS_MAX_AGE)
        self.metadata = {}
        self._discovery_failure = None  # (monotonic time, error) of the last failed discovery
        self._jwks_verifier = None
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
    def _seconds(value, name, default, ceiling):
        """A whole number of seconds from 0 to ceiling: argument, else env, else default.

        TINA4_SSO_CLOCK_SKEW (default 60, at most 300) is the leeway on ID-token
        exp/nbf; TINA4_SSO_JWKS_MAX_AGE (default 3600, at most 86400) is how long
        fetched signing keys are trusted. Text must be plain ASCII digits, with
        nothing around them: " 60" fails configuration (ADR-0114 addendum).
        """
        raw = value if value is not None else os.environ.get(name, default)
        if isinstance(raw, str):
            raw = int(raw) if raw.isascii() and raw.isdigit() else None
        if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= ceiling:
            raise SsoError(f"{name} must be a whole number of seconds from 0 to {ceiling}")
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
            from tina4_python.sso_jwks import require_cryptography

            require_cryptography()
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
        """The provider's validated discovery document, fetched on first use and cached.

        A fetch that fails raises SsoProviderUnavailable; a document that is wrong
        (another issuer, a missing or insecure endpoint) raises SsoError. Either
        way the next fetch waits DISCOVERY_RETRY_SECONDS (force=True skips the wait).
        """
        if self.metadata and not force:
            return dict(self.metadata)
        failure = self._discovery_failure
        if failure and not force and time.monotonic() - failure[0] < self.DISCOVERY_RETRY_SECONDS:
            raise type(failure[1])(str(failure[1]))
        try:
            result = self._discover_document()
        except SsoError as exc:
            self._discovery_failure = (time.monotonic(), exc)
            raise
        self._discovery_failure = None
        self.metadata = result
        return dict(result)

    def _discover_document(self):
        try:
            result = self._request_json(f"{self.issuer}/.well-known/openid-configuration")
        except SsoError as exc:
            raise SsoProviderUnavailable("OIDC provider is unavailable") from exc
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
        return result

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

    def _verify_id_token(self, token, nonce=None, signature=True):
        """The ID token's verified claims, in both modes (ADR-0114, tina4_python.sso_jwks).

        iss, aud/azp, exp, iat, sub and (at sign-in) the nonce. jwks mode also checks the
        signature against the provider's JWKS; introspection mode leaves the signature
        to TLS, as the token comes straight from the token endpoint (OIDC Core 3.1.3.7).
        """
        if self._jwks_verifier is None:
            from tina4_python.sso_jwks import JwksVerifier

            self._jwks_verifier = JwksVerifier(
                self.issuer, self.client_id, self.clock_skew,
                lambda: self._request_json(self.discover()["jwks_uri"]), self.jwks_max_age,
            )
        return self._jwks_verifier.verify(token, nonce, signature)

    def _with_userinfo(self, claims, access_token, metadata):
        """Merge UserInfo over verified claims, only for the same subject (OIDC Core 5.3.2).

        Both modes: the subject is the ID token's (jwks) or the introspected one. An
        introspection response without a sub (RFC 7662 makes it optional) takes UserInfo's.
        """
        if not metadata.get("userinfo_endpoint"):
            return claims
        info = self._request_json(metadata["userinfo_endpoint"], bearer=access_token)
        if claims.get("sub") is not None and info.get("sub") != claims["sub"]:
            raise SsoError("OIDC UserInfo subject does not match the verified token")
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

    @staticmethod
    def _introspected_subject(claims, id_claims):
        """The introspected identity must be the ID token's subject (OIDC Core 3.1.3.7).

        An introspection answer without a sub (RFC 7662 makes it optional) takes the
        ID token's, so UserInfo is then checked against the verified subject.
        """
        if claims.get("sub") is None:
            return {**claims, "sub": id_claims["sub"]}
        if claims["sub"] != id_claims["sub"]:
            raise SsoError("OIDC ID token subject does not match the introspected token")
        return claims

    def callback(self, request_or_session, query=None):
        session = getattr(request_or_session, "session", request_or_session)
        query = query if query is not None else getattr(request_or_session, "query", {})
        pending = session.get(self.PENDING_KEY) if session else None
        state, code = str(query.get("state", "")), str(query.get("code", ""))
        # Compare first, consume after: a callback with a wrong state is refused and
        # leaves the sign-in in progress alone; only the matching one uses it up.
        # Bytes, so a non-ASCII state is refused rather than raising.
        if not isinstance(pending, dict) or not code or not hmac.compare_digest(
                state.encode(), str(pending.get("state", "")).encode()):
            raise SsoError("OIDC callback state is invalid or already consumed")
        session.delete(self.PENDING_KEY)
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
        claims = self._verify_id_token(id_token, nonce=str(pending.get("nonce", "")),
                                       signature=self.verify == "jwks")
        if self.verify == "introspection":
            claims = self._introspected_subject(self._introspect(access_token), claims)
        claims = self._with_userinfo(claims, access_token, self.discover())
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
                if tokens.get("id_token"):
                    claims = self._introspected_subject(claims, self._verify_id_token(tokens["id_token"], signature=False))
                claims = self._with_userinfo(claims, access_token, self.discover())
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

    def _absolute_return(self, path):
        """The local path on this application's origin, which is the redirect URI's."""
        parsed = urlparse(self.redirect_uri)
        return f"{parsed.scheme}://{parsed.netloc}{path}"

    def logout(self, request_or_session, return_to="/"):
        """End the local session, whatever state the SSO identity is in, then hand off.

        The session (and the provider tokens in it) is destroyed first and always.
        The provider is told an ABSOLUTE return address: TINA4_SSO_POST_LOGOUT_REDIRECT_URI
        when set, else the safe local path on the redirect URI's origin.
        """
        session = getattr(request_or_session, "session", request_or_session)
        stored = session.get(self.SESSION_KEY) if session else {}
        id_token = stored.get("id_token") if isinstance(stored, dict) else None
        if session:
            session.destroy()
        local = self._safe_return(return_to)
        try:
            endpoint = self.discover().get("end_session_endpoint")
        except SsoError:
            endpoint = None
        if not endpoint:
            return self.post_logout_redirect_uri or local
        target = self.post_logout_redirect_uri or self._absolute_return(local)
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
        # Configuration errors fail here. Discovery is tried once: a wrong document
        # stops the start-up, but a provider that cannot be reached only logs a
        # warning - the application serves, ordinary routes never need the
        # provider, and the SSO routes fetch discovery when they are first used.
        sso = cls()
        try:
            sso.discover()
        except SsoProviderUnavailable:
            sso._discovery_failure = None
            from tina4_python.debug import Log
            Log.warning("SSO: the identity provider could not be reached at start-up; serving anyway, "
                        "and the SSO routes will fetch its discovery document when first used")

        def unavailable(response):
            return response.error("SSO_PROVIDER_UNAVAILABLE", "The identity provider could not be reached", 503)

        def login_route(request, response):
            try:
                return response.redirect(sso.login(request, request.query.get("return_to", "/")))
            except SsoProviderUnavailable:
                return unavailable(response)

        def callback_route(request, response):
            try:
                return response.redirect(sso.callback(request)["return_to"])
            except SsoProviderUnavailable:
                return unavailable(response)
            except SsoError as exc:
                return response.error("SSO_CALLBACK_FAILED", str(exc), 400)

        def logout_route(request, response):
            return response.redirect(sso.logout(request, request.query.get("return_to", "/")))

        Router.add("GET", "/auth/login", login_route, auth_required=False)
        Router.add("GET", "/auth/callback", callback_route, auth_required=False)
        # Public on purpose: signing out must work once the provider's token lifetime
        # has passed, which is exactly when the gate stops counting the identity.
        Router.add("POST", "/auth/logout", logout_route, auth_required=False)
        cls._mounted = True
        return True


SSO = Sso
