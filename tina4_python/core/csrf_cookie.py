# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The signed CSRF cookie for visitors without a session (ADR-0119).

When ``form_token()`` renders for a visitor with no session, the token is bound
to a random value the browser keeps in the ``tina4_csrf`` cookie instead of to a
stored session, so an anonymous form page writes nothing to the session store.

* The cookie is ``<value>.<signature>``: the value is 32 random bytes, the
  signature an HMAC-SHA256 of it under ``TINA4_SECRET``. A cookie the server did
  not sign is ignored, so a sibling subdomain cannot plant a value of its choice.
* The token carries a keyed hash of the value (the ``csrf_cookie`` claim), never
  the value itself.
* A response that sets the cookie or carries a cookie-bound token is sent with
  ``Cache-Control: no-store`` and the response cache never stores it: a stored
  page would hand one visitor's token to every later visitor.

The format is pinned by ``csrf_contract.json`` (``csrf_cookie``), identical in
the four frameworks.
"""
import base64
import contextvars
import hashlib
import hmac
import re
import secrets

COOKIE_NAME = "tina4_csrf"
BINDING_CLAIM = "csrf_cookie"

_SIGNATURE_LABEL = "tina4-csrf-cookie|"
_BINDING_LABEL = "tina4-csrf-binding|"
_VALUE_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _mac(secret: str, label: str, value: str) -> str:
    return _b64(hmac.new(secret.encode("utf-8"), (label + value).encode("utf-8"), hashlib.sha256).digest())


def new_value() -> str:
    """A fresh cookie value: 32 bytes from the secure random source."""
    return _b64(secrets.token_bytes(32))


def sign(value: str, secret: str) -> str:
    """The cookie for ``value``: ``<value>.<signature>``."""
    return f"{value}.{_mac(secret, _SIGNATURE_LABEL, value)}"


def binding(value: str, secret: str) -> str:
    """The keyed hash of ``value`` a form token carries in its csrf_cookie claim."""
    return _mac(secret, _BINDING_LABEL, value)


def verified_value(cookie, secret: str):
    """The value inside a cookie whose signature verifies, else None."""
    if not secret or not isinstance(cookie, str):
        return None
    value, dot, signature = cookie.partition(".")
    if not dot or not _VALUE_PATTERN.fullmatch(value):
        return None
    if not hmac.compare_digest(signature.encode("utf-8"), _mac(secret, _SIGNATURE_LABEL, value).encode("utf-8")):
        return None
    return value


def binding_holds(claim, cookie, secret: str) -> bool:
    """Whether a token's csrf_cookie claim matches a cookie the server signed."""
    value = verified_value(cookie, secret)
    if value is None or not isinstance(claim, str):
        return False
    return hmac.compare_digest(claim.encode("utf-8"), binding(value, secret).encode("utf-8"))


class _CookieState:
    """What this request did with the cookie. Mutated in place, so a handler run
    in a worker thread (which sees a copy of the context) reports back."""

    __slots__ = ("incoming", "value", "issue", "used")

    def __init__(self, incoming):
        self.incoming = incoming
        self.value = None
        self.issue = False
        self.used = False


_state: contextvars.ContextVar = contextvars.ContextVar("tina4_csrf_cookie", default=None)


def begin_request(request):
    """Open the cookie state for one dispatched request. Returns the contextvars
    token the caller passes to end_request()."""
    cookies = getattr(request, "cookies", None) or {}
    return _state.set(_CookieState(cookies.get(COOKIE_NAME)))


def end_request(token) -> None:
    _state.reset(token)


def bind_value(secret: str):
    """The cookie value this request's anonymous form token binds to, or None
    outside a request.

    The value of a valid incoming cookie is kept, so a second tab does not
    invalidate the first one's form; otherwise a new value is minted and the
    response will set it.
    """
    state = _state.get()
    if state is None:
        return None
    if state.value is None:
        state.value = verified_value(state.incoming, secret)
        if state.value is None:
            state.value = new_value()
            state.issue = True
    state.used = True
    return state.value


def in_use() -> bool:
    """Whether this request rendered a cookie-bound form token."""
    state = _state.get()
    return state is not None and state.used


def apply(request, response, secret: str) -> None:
    """Mark a response that carries a cookie-bound token as never cacheable, and
    set the cookie when this request minted it."""
    state = _state.get()
    if state is None or not state.used:
        return
    response.header("Cache-Control", "no-store")
    if state.issue:
        attributes = [f"{COOKIE_NAME}={sign(state.value, secret)}", "Path=/", "HttpOnly", "SameSite=Lax"]
        is_secure = getattr(request, "is_secure_scheme", None)
        if callable(is_secure) and is_secure():
            attributes.append("Secure")
        response.header("Set-Cookie", "; ".join(attributes))
