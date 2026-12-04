# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ID-token verification against the provider's JWKS (ADR-0114), in both SSO modes.

Signatures are checked with the ``cryptography`` package when the application has
installed it: the same opt-in Auth RS256 uses. Tina4 never declares it.
TINA4_SSO_VERIFY=jwks requires it at configuration. Introspection mode (the
default) must not grow a dependency, so without the package an RS256 ID token is
verified with the standard library alone (``_rs256_verify_stdlib``: RFC 8017
RSASSA-PKCS1-v1_5 verification, which re-encodes the expected block and compares
it whole), and an ES256 one is refused naming the package.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from tina4_python.sso import SsoError

# Only these algorithms are accepted, each pinned to the key type (and curve) that
# may verify it. none, HS* and everything else are refused before a key is used.
ALGORITHMS = {"RS256": ("RSA", None), "ES256": ("EC", "P-256")}

# At most one unknown-kid refetch per window (seconds): a stream of invented kids
# can never become a provider fetch per request.
REFETCH_COOLDOWN = 60

_NO_KEY_ID = "OIDC ID token has no key id"

_CRYPTOGRAPHY_MISSING = (
    "jwks verification needs the cryptography package. Python's standard library "
    "has no RSA or ECDSA, and Tina4 does not add a dependency for you. Install it:\n"
    "    uv add cryptography       (or: pip install cryptography)\n"
    "Or keep TINA4_SSO_VERIFY=introspection, which needs no package."
)


# DER DigestInfo prefix for SHA-256 (RFC 8017 section 9.2, note 1).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _rs256_verify_stdlib(n, e, signing_input, signature):
    """RSASSA-PKCS1-v1_5 / SHA-256 verification (RFC 8017 8.2.2) with stdlib integers.

    Nothing is parsed out of the decrypted block: the expected encoding is built from
    the message digest and compared with the whole block, so a block with extra or
    misplaced bytes can never pass.
    """
    size = (n.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    value = int.from_bytes(signature, "big")
    if value >= n:
        return False
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(signing_input).digest()
    if size < len(digest_info) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    return hmac.compare_digest(pow(value, e, n).to_bytes(size, "big"), expected)


class _StdlibRsaKey:
    """An RSA public key held as integers, for _rs256_verify_stdlib."""

    def __init__(self, n, e):
        self.n, self.e = n, e


def _cryptography_or_none():
    try:
        return require_cryptography()
    except SsoError:
        return None


def require_cryptography():
    """The asymmetric primitives jwks mode needs, or a loud SsoError.

    The import is the detection. Called at configuration (so a missing package
    fails at startup, not at the first login) and again at verification.
    """
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError:
        raise SsoError(_CRYPTOGRAPHY_MISSING) from None
    return InvalidSignature, hashes, ec, padding, rsa, encode_dss_signature


def _b64url(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _uint(part: str) -> int:
    return int.from_bytes(_b64url(part), "big")


def _numeric(value) -> bool:
    """An RFC 7519 NumericDate: a JSON number. bool is an int subclass, so excluded."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class JwksVerifier:
    """Verifies ID tokens for one issuer and client, caching the provider's keys by kid."""

    def __init__(self, issuer, client_id, clock_skew, fetch_jwks, max_age=3600):
        self.issuer = issuer
        self.client_id = client_id
        self.clock_skew = clock_skew
        self.max_age = max_age
        self._fetch_jwks = fetch_jwks
        self._keys = None
        self._published = []
        self._loaded_at = None
        self._refetched_at = None

    def verify(self, token, nonce=None, signature=True):
        """The verified claims of an ID token, or SsoError. nonce=None skips the nonce check.

        signature=False checks the claims only and leaves the signature to TLS, for a
        token received straight from the token endpoint (OIDC Core 3.1.3.7).
        """
        parts, header, claims, raw_signature = self._parse(token)
        if signature:
            alg, kid = self._algorithm(header)
            key = self._public_key(self._signing_key(kid, alg), alg)
            self._check_signature(alg, key, f"{parts[0]}.{parts[1]}".encode(), raw_signature)
        self._check_claims(claims, nonce)
        return claims

    @staticmethod
    def _parse(token):
        parts = token.split(".") if isinstance(token, str) else []
        if len(parts) != 3:
            raise SsoError("OIDC ID token is malformed")
        try:
            header, claims = json.loads(_b64url(parts[0])), json.loads(_b64url(parts[1]))
            signature = _b64url(parts[2])
        except (ValueError, TypeError) as exc:
            raise SsoError("OIDC ID token is malformed") from exc
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise SsoError("OIDC ID token is malformed")
        return parts, header, claims, signature

    @staticmethod
    def _algorithm(header):
        alg, kid = header.get("alg"), header.get("kid")
        if alg not in ALGORITHMS:
            raise SsoError("OIDC ID token algorithm is not allowed")
        if kid is not None and (not isinstance(kid, str) or not kid):
            raise SsoError(_NO_KEY_ID)
        return alg, kid

    def _load(self):
        """Fetch the key set and REPLACE the cache, so a key the provider removed stops verifying."""
        keys = self._fetch_jwks().get("keys")
        if not isinstance(keys, list):
            raise SsoError("OIDC JWKS is malformed")
        self._published = [key for key in keys if isinstance(key, dict)]
        self._keys = {key["kid"]: key for key in self._published if isinstance(key.get("kid"), str)}
        self._loaded_at = time.monotonic()

    def _signing_key(self, kid, alg):
        """The JWK for kid, or the one key that fits alg when the token names none.

        The set is fetched on first use and again once it is older than max_age. An
        unknown kid refetches once, unless this verification already fetched, and at
        most once per REFETCH_COOLDOWN.
        """
        now = time.monotonic()
        fresh = self._keys is None or now - self._loaded_at >= self.max_age
        if fresh:
            self._load()
        if kid is None:
            return self._only_fitting_key(alg)
        if kid not in self._keys and not fresh and (
                self._refetched_at is None or now - self._refetched_at >= REFETCH_COOLDOWN):
            self._refetched_at = now
            self._load()
        if kid not in self._keys:
            raise SsoError("OIDC ID token signing key is unknown")
        return self._keys[kid]

    def _only_fitting_key(self, alg):
        """A token without a kid is verified only when exactly one published key fits its algorithm."""
        fitting = [key for key in self._published if self._fits(key, alg)]
        if len(fitting) != 1:
            raise SsoError(_NO_KEY_ID)
        return fitting[0]

    @staticmethod
    def _fits(jwk, alg):
        """A key of the algorithm's type (and curve) whose own use and alg agree with it."""
        kty, crv = ALGORITHMS[alg]
        if jwk.get("kty") != kty or (crv is not None and jwk.get("crv") != crv):
            return False
        return jwk.get("use", "sig") == "sig" and jwk.get("alg", alg) == alg

    @classmethod
    def _public_key(cls, jwk, alg):
        """Import a JWK the algorithm may use."""
        if not cls._fits(jwk, alg):
            raise SsoError("OIDC ID token signing key does not match its algorithm")
        kty = ALGORITHMS[alg][0]
        primitives = _cryptography_or_none()
        if primitives is None and kty != "RSA":
            require_cryptography()  # raises, naming the package and the install command
        try:
            if primitives is None:
                return _StdlibRsaKey(_uint(jwk["n"]), _uint(jwk["e"]))
            _, _, ec, _, rsa, _ = primitives
            if kty == "RSA":
                return rsa.RSAPublicNumbers(_uint(jwk["e"]), _uint(jwk["n"])).public_key()
            return ec.EllipticCurvePublicNumbers(_uint(jwk["x"]), _uint(jwk["y"]), ec.SECP256R1()).public_key()
        except (KeyError, TypeError, ValueError) as exc:
            raise SsoError("OIDC ID token signing key is malformed") from exc

    @staticmethod
    def _check_signature(alg, key, signing_input, signature):
        if isinstance(key, _StdlibRsaKey):
            if not _rs256_verify_stdlib(key.n, key.e, signing_input, signature):
                raise SsoError("OIDC ID token signature is invalid")
            return
        invalid_signature, hashes, ec, padding, _, encode_dss_signature = require_cryptography()
        try:
            if alg == "RS256":
                key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
                return
            if len(signature) != 64:
                raise invalid_signature()
            r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
            key.verify(encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA256()))
        except invalid_signature:
            raise SsoError("OIDC ID token signature is invalid") from None

    def _check_claims(self, claims, nonce):
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise SsoError("OIDC ID token has no subject")
        if claims.get("iss") != self.issuer:
            raise SsoError("OIDC ID token issuer mismatch")
        self._check_audience(claims)
        self._check_times(claims)
        if nonce is not None and not hmac.compare_digest(str(claims.get("nonce", "")).encode(), str(nonce).encode()):
            raise SsoError("OIDC ID token nonce mismatch")

    def _check_audience(self, claims):
        audience = claims.get("aud")
        valid = audience == self.client_id if isinstance(audience, str) else (
            isinstance(audience, list) and self.client_id in audience)
        if not valid:
            raise SsoError("OIDC ID token audience mismatch")
        if "azp" in claims and claims["azp"] != self.client_id:
            raise SsoError("OIDC ID token authorized party mismatch")

    def _check_times(self, claims):
        now = time.time()
        if not _numeric(claims.get("exp")):
            raise SsoError("OIDC ID token exp is missing or invalid")
        if now >= claims["exp"] + self.clock_skew:
            raise SsoError("OIDC ID token has expired")
        if not _numeric(claims.get("iat")):
            raise SsoError("OIDC ID token iat is missing or invalid")
        if claims["iat"] > now + self.clock_skew:
            raise SsoError("OIDC ID token was issued in the future")
        if "nbf" not in claims:
            return
        if not _numeric(claims["nbf"]):
            raise SsoError("OIDC ID token nbf is invalid")
        if now < claims["nbf"] - self.clock_skew:
            raise SsoError("OIDC ID token is not yet valid")
