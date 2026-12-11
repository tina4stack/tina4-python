# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Request — Parsed HTTP request.
"""
Clean request object with parsed body, params, headers, and cookies.
"""
import functools
import ipaddress
import json
import os
import re
from urllib.parse import parse_qs, parse_qsl, unquote

from tina4_python.env import _log_warning

DEFAULT_MAX_UPLOAD_SIZE = 10_485_760  # 10MB


@functools.lru_cache(maxsize=64)
def _parse_limit(name: str, raw: str, default: int, zero_allowed: bool) -> int:
    """Parse one limit value; cached so a bad value warns once, not per request."""
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        _log_warning(f"{name}={raw} is not a number - using {default}")
        return default
    if value < 0 or (value == 0 and not zero_allowed):
        _log_warning(f"{name}={raw} is not a usable limit - using {default}")
        return default
    return value


def _resolve_limit(name: str, default: int, zero_allowed: bool = False) -> int:
    """An integer limit from the environment; a bad value warns and uses the default."""
    return _parse_limit(name, os.environ.get(name, "").strip(), default, zero_allowed)


def max_upload_size() -> int:
    """TINA4_MAX_UPLOAD_SIZE in bytes, read when it is used (ADR-0072, #143).

    Never read it into a module constant: this module is imported before
    run() loads .env, so a constant kept the 10MB default whatever .env said.
    """
    return _resolve_limit("TINA4_MAX_UPLOAD_SIZE", DEFAULT_MAX_UPLOAD_SIZE)


def __getattr__(name: str):
    # Back-compat for `from tina4_python.core.request import TINA4_MAX_UPLOAD_SIZE`:
    # the value is resolved at access time instead of frozen at import.
    if name == "TINA4_MAX_UPLOAD_SIZE":
        return max_upload_size()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def accept_prefers_json(accept_header: str) -> bool:
    """Content negotiation for an error response (feature 42, ERR-DEC-02).

    ``Accept: application/json`` (an API client) prefers JSON; a browser
    Accept (``text/html``, ``*/*``, or no header at all) prefers HTML. A
    mixed Accept header — a real browser's
    ``text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8`` —
    is resolved by q-value: whichever of the two media types this function
    cares about is weighted higher wins; a tie or neither present defaults
    to HTML, the historical/back-compatible behaviour for an unspecified
    client. This is the ONE shared decision reused by the 403/404/500 error
    paths, ported with the same algorithm to PHP/Ruby/Node so a JSON API
    client sees the SAME negotiated shape everywhere (ERR-403-SPLIT).
    """
    if not accept_header:
        return False
    best_json_q = -1.0
    best_html_q = -1.0
    for part in accept_header.split(","):
        part = part.strip()
        if not part:
            continue
        segments = part.split(";")
        media = segments[0].strip().lower()
        q = 1.0
        for param in segments[1:]:
            param = param.strip()
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 1.0
        if media == "application/json":
            best_json_q = max(best_json_q, q)
        elif media in ("text/html", "*/*", "application/xhtml+xml"):
            best_html_q = max(best_html_q, q)
    if best_json_q < 0:
        return False
    if best_html_q < 0:
        return True
    return best_json_q > best_html_q


class PayloadTooLarge(Exception):
    """Raised when request body exceeds TINA4_MAX_UPLOAD_SIZE."""
    pass


def _refuse_oversized_body(content_length: str | None, body: bytes,
                           body_limit: int | None, limit_source: str) -> None:
    """Raise PayloadTooLarge when the declared or actual body passes the cap.

    ``body_limit`` is the matched route's ``max_body_size`` (ADR-0121) and
    ``limit_source`` the name the 413 reports it under; None means
    TINA4_MAX_UPLOAD_SIZE.
    """
    declared = int(content_length or 0)
    upload_limit = max_upload_size() if body_limit is None else body_limit
    if declared > upload_limit or len(body) > upload_limit:
        raise PayloadTooLarge(
            f"Request body ({max(declared, len(body))} bytes) exceeds "
            f"{limit_source} ({upload_limit} bytes)"
        )


class CaseInsensitiveDict(dict):
    """Dict subclass for HTTP headers — string keys are case-insensitive.

    HTTP header field-names are case-insensitive per RFC 7230 §3.2.
    With this class, ``request.headers["Content-Type"]``,
    ``request.headers.get("content-type")``, and
    ``request.headers.get("CONTENT-TYPE")`` all return the same value.

    Keys are stored lowercase internally. Cross-framework parity:
    same behaviour now ships in tina4-php (Tina4\\Request),
    tina4-ruby (Tina4::Request), tina4-nodejs (Tina4Request) so the
    chapter 10 documented examples (``headers.get("Content-Type")``)
    finally do what they read like. tina4-book#141 PY-10-03.
    """

    def __init__(self, *args, **kwargs):
        super().__init__()
        if args or kwargs:
            self.update(dict(*args, **kwargs))

    @staticmethod
    def _norm(key):
        return key.lower() if isinstance(key, str) else key

    def __setitem__(self, key, value):
        super().__setitem__(self._norm(key), value)

    def __getitem__(self, key):
        return super().__getitem__(self._norm(key))

    def __contains__(self, key):
        return super().__contains__(self._norm(key))

    def __delitem__(self, key):
        super().__delitem__(self._norm(key))

    def get(self, key, default=None):
        return super().get(self._norm(key), default)

    def setdefault(self, key, default=None):
        return super().setdefault(self._norm(key), default)

    def pop(self, key, *args):
        return super().pop(self._norm(key), *args)

    def update(self, *args, **kwargs):
        # Route through __setitem__ so every key gets normalised.
        for k, v in dict(*args, **kwargs).items():
            self[k] = v


# Core wire-derived fields, set once while the Request is built (from_scope())
# and never reassigned afterward — REQ-IMMUTABILITY-DIVERGE (3.13.99). PHP's
# `readonly` properties and Ruby's writer-less attr_reader/lazy getters are
# already at this posture (the reference); Python and Node were "fully
# mutable" and both close the gap this release. NOT included: `params`
# (attached by the router AFTER from_scope() returns), `session`/`user`
# (stashed by middleware over the request's lifetime), and the `_`-prefixed
# dispatch-internal fields.
_READONLY_FIELDS = frozenset((
    "method", "path", "raw_path", "url", "scheme", "query_string", "query", "headers",
    "body", "raw_body", "cookies", "files", "ip", "remote_ip", "content_type",
))


class Request:
    """Parsed HTTP request — everything a route handler needs."""

    __slots__ = (
        "method", "path", "raw_path", "url", "scheme", "query_string", "params", "query",
        "headers", "body", "raw_body", "cookies", "files", "ip", "remote_ip",
        "content_type", "session", "user", "_route_params", "_handler", "_frozen",
        "_tina4_rate_decision",
    )

    def __init__(self):
        self._frozen = False            # See __setattr__ — flipped True at the end
                                        # of from_scope(), the real construction path.
        self.method: str = "GET"
        self.path: str = "/"
        self.raw_path: str = ""         # Path as it arrived, still percent-encoded;
                                        # what the router matches on. "" = use path.
        self.url: str = "/"
        self.scheme: str = "http"       # Native connection scheme (see is_secure_scheme)
        self.query_string: str = ""
        self.params: dict = {}          # Route params ONLY (never query/body — REQ-PARAM-POLLUTION,
                                        # 3.13.99). Attached by the router via attach_route_params().
        self.query: dict = {}           # Query string params only (separate from route params)
        self.headers: dict = CaseInsensitiveDict()  # Case-insensitive HTTP headers
        self.body: dict | str | None = None  # Parsed body
        self.raw_body: bytes = b""
        self.cookies: dict = {}
        self.files: dict = {}
        self.ip: str = ""
        self.remote_ip: str = ""        # Raw socket peer (never X-Forwarded-For) — for trust decisions
        self.content_type: str = ""
        self.session = None             # Set by session middleware
        self.user = None                # Authenticated payload — set by auth middleware
                                        # after token validation (REQ-PY-NO-USER, 3.13.99).
        self._route_params: dict = {}   # Dynamic route params ({id}, etc.)
        self._handler = None            # Matched route handler — set by dispatch
                                        # before middleware runs, so before_*
                                        # middleware (e.g. CsrfMiddleware) can read
                                        # handler metadata like _noauth.

    def __setattr__(self, name, value):
        """Block reassigning a core wire-derived field once the request is built.

        Mutable during __init__/from_scope() (``_frozen`` is False until the very
        end of from_scope()); once built, a handler that does
        ``request.method = "..."`` / ``request.headers = {...}`` etc. now raises,
        instead of silently mutating shared request state mid-pipeline
        (REQ-IMMUTABILITY-DIVERGE). ``params``/``session``/``user`` and the
        ``_``-prefixed dispatch fields stay writable — the router and middleware
        legitimately set them after construction.
        """
        if name in _READONLY_FIELDS and getattr(self, "_frozen", False):
            raise AttributeError(
                f"Request.{name} is read-only once built (REQ-IMMUTABILITY-DIVERGE)"
            )
        object.__setattr__(self, name, value)

    def is_secure_scheme(self) -> bool:
        """True when the client's request scheme is https.

        Proxy-aware: TLS is normally terminated at a proxy (nginx, HAProxy,
        ALB, Cloudflare, most container deploys) which then forwards plain
        HTTP, so the native ASGI scheme reads ``http`` on exactly the deploys
        that ARE encrypted. ``x-forwarded-proto`` carries the scheme the
        client actually used; the FIRST hop of a comma-separated chain
        (``"https, http"``) is the client-facing one. Falls back to the
        native connection scheme when no forwarded header is present.

        This is the single source of truth for the URL scheme AND for the
        Secure flag on the session cookie, so both agree instead of one
        concluding ``https://`` while the other drops Secure (#95; mirrors
        tina4-php ``Request::isSecureScheme()``, php#175).
        """
        forwarded = self.headers.get("x-forwarded-proto", "")
        if forwarded and is_trusted_proxy(self.remote_ip):
            return forwarded.split(",")[0].strip().lower() == "https"
        return (self.scheme or "").lower() == "https"

    def wants_json(self) -> bool:
        """True when this request's Accept header prefers a JSON response.

        The shared content-negotiation rule (feature 42, ERR-DEC-02): an API
        client sending ``Accept: application/json`` gets a JSON error body;
        a browser gets the HTML error page. See ``accept_prefers_json``.
        """
        return accept_prefers_json(self.headers.get("accept", ""))

    @classmethod
    def from_scope(cls, scope: dict, body: bytes = b"", body_limit: int | None = None,
                   limit_source: str = "TINA4_MAX_UPLOAD_SIZE") -> "Request":
        """Build a Request from an ASGI scope + body.

        ``body_limit`` is the matched route's cap (``max_body_size``); None
        means TINA4_MAX_UPLOAD_SIZE.
        """
        req = cls()
        req.method = scope.get("method", "GET")
        req.raw_path = scope_raw_path(scope)
        # The path middleware and handlers read is the path the router
        # matches, decoded once from the path as sent (see routing_path).
        # ASGI's own ``path`` is decoded differently by each server (fully by
        # uvicorn, not at all by the built-in server), so it is not used.
        req.path = routing_path(req.raw_path)
        # A byte that is not valid UTF-8 is read as U+FFFD rather than ending
        # the request with an exception: a query string, a header and a form
        # body all come from the client as raw bytes.
        req.query_string = scope.get("query_string", b"").decode("utf-8", errors="replace")
        req.raw_body = body

        # Parse headers (ASGI sends as list of [name, value] byte pairs)
        for name, value in scope.get("headers", []):
            req.headers[name.decode("utf-8", errors="replace").lower()] = value.decode("utf-8", errors="replace")

        req.content_type = req.headers.get("content-type", "")
        # Raw socket peer address — NEVER honours X-Forwarded-For, so it can
        # be trusted for loopback/remote authorisation (e.g. the MCP guard).
        _client = scope.get("client")
        req.remote_ip = _client[0] if _client else ""
        # Resolved AFTER remote_ip: the peer decides whether the forwarding
        # headers may be believed at all (TINA4_TRUSTED_PROXIES).
        req.ip = _extract_ip(scope, req.headers, req.remote_ip)

        # Native connection scheme (ASGI: "http"/"https"; TLS terminated at a
        # proxy shows "http" here — x-forwarded-proto carries the real one).
        req.scheme = scope.get("scheme") or "http"

        # Reconstruct the full absolute URL — scheme://host[:port]/path[?query].
        # is_secure_scheme() is the single source of truth for the scheme (and
        # for the session cookie's Secure flag): it honours x-forwarded-proto
        # (first hop of a comma chain wins) then the native scheme, so an app
        # behind a TLS-terminating proxy still sees https. PHP/Ruby/Node parity.
        scheme = "https" if req.is_secure_scheme() else "http"
        # X-Forwarded-Host is honoured ONLY when the raw socket peer is a trusted
        # proxy (TINA4_TRUSTED_PROXIES) -- the same gate already applied to
        # X-Forwarded-For. An untrusted client can otherwise forge the host and
        # control the absolute request.url (password-reset links, cache keys,
        # open-redirect base). Parity with PHP/Ruby/Node.
        forwarded_host = (
            req.headers.get("x-forwarded-host")
            if is_trusted_proxy(req.remote_ip)
            else None
        )
        host = forwarded_host or req.headers.get("host") or "localhost"
        # Built from the path as sent: a URL keeps its percent-encoding.
        url = f"{scheme}://{host}{req.raw_path or '/'}"
        if req.query_string:
            url = f"{url}?{req.query_string}"
        req.url = url

        _refuse_oversized_body(req.headers.get("content-length"), body, body_limit, limit_source)

        # Parse query params. `params` is NOT seeded here — it is route-only
        # (REQ-PARAM-POLLUTION, 3.13.99) and is attached later, by the router,
        # via attach_route_params(). Client query values live in `query` alone.
        if req.query_string:
            parsed = parse_qs(req.query_string, keep_blank_values=True)
            req.query = {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}

        # Parse cookies
        cookie_header = req.headers.get("cookie", "")
        if cookie_header:
            for pair in cookie_header.split(";"):
                pair = pair.strip()
                if "=" in pair:
                    k, _, v = pair.partition("=")
                    req.cookies[k.strip()] = v.strip()

        # Parse body
        req.body = _parse_body(body, req.content_type)

        # Separate files from body for multipart uploads
        if isinstance(req.body, dict) and "multipart/form-data" in req.content_type:
            files = {}
            fields = {}
            for key, value in req.body.items():
                if _is_file_value(value):
                    # Content stays as raw bytes — no base64 encoding. A repeated
                    # field name is a list of descriptors (no silent drop).
                    files[key] = value
                else:
                    fields[key] = value
            req.files = files
            req.body = fields

        # Construction complete — core wire-derived fields are now read-only
        # (see __setattr__ / _READONLY_FIELDS). `params` is attached later by
        # the router (attach_route_params()) and stays writable.
        req._frozen = True

        return req

    def attach_route_params(self):
        """Set `params` to the matched route's params — ROUTE-ONLY.

        Client query/body values never enter `params` (REQ-PARAM-POLLUTION,
        3.13.99 — a param-pollution/security fix): a route `/{id}` hit with
        `?id=other` yields `params["id"]` == the route value; the client value
        is only ever in `query`. Called by the dispatcher once a route matches
        (`_route_params` is set first), replacing the old `merge_route_params`
        (which folded a query-seeded `params` dict together with route values).
        """
        self.params = dict(self._route_params)

    def param(self, key: str, default=None):
        """Get a value by key: the matched ROUTE param first, then the query string.

        A read convenience only — `params` and `query` stay separate
        collections (REQ-PARAM-POLLUTION); a route value always wins over a
        client-supplied query value of the same name. Mirrors PHP's/Node's
        `param()`.
        """
        if key in self.params:
            return self.params[key]
        return self.query.get(key, default)

    def header(self, name: str) -> str | None:
        """Get a specific header value by name (case-insensitive).

        Case-insensitive only — no dash/underscore normalisation
        (REQ-HEADER-DASH-DIVERGE, 3.13.99): `header("X-Custom")` and
        `header("x-custom")` resolve the same header; `header("x_custom")`
        does NOT also match `X-Custom` (it used to, via a `-`->`_` remap this
        release removes to match the PHP/Node reference — case-fold only,
        matching RFC 7230 §3.2, which does not treat `-`/`_` as equivalent).
        """
        return self.headers.get(name.lower(), None)

    def bearer_token(self) -> str | None:
        """Extract the Bearer token from the Authorization header.

        Same reading as the route gate: the scheme is matched without regard
        to case, and blanks around the token are ignored.
        """
        from tina4_python.auth import bearer_token_from_header
        return bearer_token_from_header(self.headers.get("authorization", ""))

    def parse_body(self) -> dict | str | None:
        """Parse the raw body based on content type. Returns the parsed result."""
        return _parse_body(self.raw_body, self.content_type)


# Parsed TINA4_TRUSTED_PROXIES, cached on the raw env string so a change is
# picked up but the parse does not run per request. (raw_value, networks)
_trusted_proxy_cache: tuple = (None, ())


# The two escapes that stay encoded while a path is matched: an encoded "/"
# must stay inside its segment (``/f/a%2Fb`` is ONE segment, so it can never
# reach ``/f/{x}/{y}``), and an encoded "%" must not turn into the start of a
# new escape (``%252F`` is the text ``%2F``, never a slash).
_KEPT_ESCAPES = re.compile(r"(%2[fF]|%25)")


def routing_path(path: str) -> str:
    """The form of a request path that routes are matched against.

    ``path`` is the path as it arrived (ASGI ``raw_path``). Every escape is
    decoded once except ``%2F`` and ``%25``, so a route still matches an
    encoded literal segment (``/caf%C3%A9`` reaches ``/café``) while an
    encoded slash can never cross a segment boundary. Each captured param is
    then decoded exactly once by the router.

    ``Request.path`` holds this same value, so a middleware that decides by
    path reads exactly the path the router matches: ``/%61dmin`` is
    ``/admin`` to both. Decoding is done once, from the path as sent; the
    result is never decoded again.
    """
    if "%" not in path:
        return path
    pieces = _KEPT_ESCAPES.split(path)
    return "".join(piece if i % 2 else unquote(piece) for i, piece in enumerate(pieces))


def scope_raw_path(scope: dict) -> str:
    """The request path as it arrived, still percent-encoded.

    ASGI ``path`` is already decoded, so an encoded ``/`` (``%2F``) and a
    decoded control character are indistinguishable from the real thing in it.
    Routing must see ``raw_path``; ``path`` is the fallback only for a server
    that sends no ``raw_path``.
    """
    raw = scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)) and raw:
        return bytes(raw).decode("utf-8", errors="replace").partition("?")[0]
    return scope.get("path", "/")


def _normalise_ip(value: str) -> str:
    """Strip the decorations a SOCKET PEER address can arrive with.

    Handles ``[::1]`` bracket form and an IPv6 zone id (``fe80::1%eth0``). Only
    the transport's own peer address is read this leniently; configuration and
    forwarded headers go through :func:`_strict_ip`, which refuses both.
    """
    value = value.strip()
    if value.startswith("[") and "]" in value:
        value = value[1:value.index("]")]
    if "%" in value:
        value = value.split("%", 1)[0]
    return value


def _unmapped(address):
    """An IPv4-mapped IPv6 address as its IPv4 form, so one client has one key."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _parse_ip(value: str):
    """Parse a socket peer, unmapping IPv4-in-IPv6. Returns None if unparseable.

    A peer arriving as ``::ffff:10.0.0.1`` must match an allow-list entry of
    ``10.0.0.0/8`` - dual-stack listeners hand out the mapped form routinely.
    """
    try:
        return _unmapped(ipaddress.ip_address(_normalise_ip(value or "")))
    except ValueError:
        return None


def _strict_ip(value: str):
    """Exactly one IP address, or None (ADR-0049).

    For configuration and forwarded headers: no brackets, ports, zone ids,
    hostnames or zero-padded octets. IPv4-mapped IPv6 is unmapped.
    """
    if not value or "%" in value or value != value.strip():
        return None
    try:
        return _unmapped(ipaddress.ip_address(value))
    except ValueError:
        return None


def canonical_ip(value: str) -> str:
    """The canonical text of a socket peer address, or "" when it is not one.

    IPv6 is compressed lower case and IPv4-mapped IPv6 is its IPv4 form, so
    ``2001:DB8:0:0:0:0:0:1`` and ``2001:db8::1`` are the same client.
    """
    parsed = _parse_ip(value)
    return str(parsed) if parsed is not None else ""


class TrustedProxyConfigError(ValueError):
    """TINA4_TRUSTED_PROXIES holds an entry that cannot work (ADR-0049)."""


def _proxy_entry(entry: str):
    """One trusted-proxy entry as a network, or None when it is malformed."""
    if not entry or "%" in entry:
        return None
    if "/" not in entry:
        address = _strict_ip(entry)
        if address is None:
            return None
        return ipaddress.ip_network(f"{address}/{address.max_prefixlen}")
    head, _, prefix = entry.partition("/")
    if _strict_ip(head) is None or not prefix.isascii() or not prefix.isdigit():
        return None
    try:
        # A CIDR with host bits set names its network: 10.0.0.5/8 is 10.0.0.0/8.
        return ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return None


def parse_trusted_proxies(raw: str) -> tuple:
    """Parse ``TINA4_TRUSTED_PROXIES``. Raises :class:`TrustedProxyConfigError`.

    A comma list (``10.0.0.0/8, 192.168.1.5, ::1, fd00::/8``) or a JSON array of
    strings. Empty or unset means trust NOTHING, the secure default. Every
    entry must be an exact address or a CIDR range: an empty member, a port,
    brackets, a zone id, a hostname, a zero-padded octet, an out-of-range
    prefix or a value mixing the two forms stops startup (ADR-0049 supersedes
    ADR-0019's skip-and-log), because a silently skipped entry leaves a real
    proxy untrusted and looks like the whole site over-limiting.
    """
    text = (raw or "").strip()
    if not text:
        return ()
    if text.startswith("["):
        try:
            entries = json.loads(text)
        except ValueError:
            entries = None
        if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
            raise TrustedProxyConfigError(
                f"TINA4_TRUSTED_PROXIES={raw!r} is not valid: a list must be a JSON array of "
                'address or CIDR strings, e.g. ["10.0.0.0/8", "fd00::/8"].'
            )
    else:
        entries = [entry.strip() for entry in text.split(",")]
    networks = []
    for entry in entries:
        network = _proxy_entry(entry)
        if network is None:
            raise TrustedProxyConfigError(
                f"TINA4_TRUSTED_PROXIES={raw!r} is not valid: {entry!r} is not an IP address or "
                "CIDR range. Use exact addresses or networks, e.g. 10.0.0.0/8, 192.168.1.5, fd00::/8 "
                "(no ports, brackets, zone ids or empty entries)."
            )
        networks.append(network)
    return tuple(networks)


def trusted_proxy_networks() -> tuple:
    """The configured trusted-proxy networks, from ``TINA4_TRUSTED_PROXIES``.

    Startup validates the setting (an invalid one stops the boot); this is the
    per-request read, cached on the raw string. Should the environment be
    changed to an invalid value after startup, nothing is trusted - the safe
    reading - and that is logged once.
    """
    global _trusted_proxy_cache
    raw = os.environ.get("TINA4_TRUSTED_PROXIES", "")
    cached_raw, cached_networks = _trusted_proxy_cache
    if raw == cached_raw:
        return cached_networks
    try:
        networks = parse_trusted_proxies(raw)
    except TrustedProxyConfigError as exc:
        from tina4_python.debug import Log
        Log.error(f"{exc} Trusting no proxy.")
        networks = ()
    _trusted_proxy_cache = (raw, networks)
    return networks


def _covered(address, networks) -> bool:
    return any(address in network for network in networks)


def is_trusted_proxy(address: str) -> bool:
    """Is this address a configured trusted proxy?"""
    networks = trusted_proxy_networks()
    if not networks or not address:
        return False
    parsed = _parse_ip(address)
    return parsed is not None and _covered(parsed, networks)


def _extract_ip(scope: dict, headers: dict, peer: str = "") -> str:
    """Resolve the canonical client IP (ADR-0049), or "" when the peer is unknown.

    ``X-Forwarded-For`` is set by whoever sends it, so it is consulted only
    when the raw socket peer is listed in ``TINA4_TRUSTED_PROXIES``; otherwise
    the peer IS the client.

    From a trusted peer every comma member must be exactly one IP address. One
    malformed member (empty, a port, brackets, a zone id, a hostname) voids the
    whole chain and the peer is used, so a malformed value can never choose a
    rate-limit bucket. For a valid chain the RIGHTMOST hop that is not itself a
    trusted proxy wins (a client can prepend; the proxy appends); when every hop
    is trusted, the leftmost. With no X-Forwarded-For, one valid X-Real-IP is
    used. Every result is canonical: IPv6 compressed lower case, IPv4-mapped
    unmapped.
    """
    peer_ip = _parse_ip(peer)
    if peer_ip is None:
        return ""
    networks = trusted_proxy_networks()
    if not networks or not _covered(peer_ip, networks):
        return str(peer_ip)

    forwarded = headers.get("x-forwarded-for", "")
    if forwarded.strip():
        hops = [_strict_ip(member.strip()) for member in forwarded.split(",")]
        if any(hop is None for hop in hops):
            return str(peer_ip)
        for hop in reversed(hops):
            if not _covered(hop, networks):
                return str(hop)
        return str(hops[0])

    real_ip = headers.get("x-real-ip", "").strip()
    if real_ip:
        parsed = _strict_ip(real_ip)
        return str(parsed) if parsed is not None else str(peer_ip)
    return str(peer_ip)


def _has_unpaired_surrogate(value) -> bool:
    """True when a string (or object key) in a parsed JSON value cannot be
    encoded as UTF-8, which only an escaped half of a surrogate pair produces.
    Iterative, so a deeply nested body cannot exhaust the stack."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _parse_body(body: bytes, content_type: str) -> dict | str | None:
    """Parse request body based on content type."""
    if not body:
        return None

    if "application/json" in content_type:
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return body.decode(errors="replace")
        # An escaped half of a surrogate pair (a high one with no low one after
        # it, or a low one alone) holds no valid text, so the body is read as
        # malformed JSON - the raw string - instead of handing the route a value
        # that cannot be encoded. Only an escape can produce one, hence the
        # cheap check first.
        if b"\\u" in body and _has_unpaired_surrogate(parsed):
            return body.decode(errors="replace")
        return parsed

    if "application/x-www-form-urlencoded" in content_type:
        return _nest_form_fields(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))

    if "multipart/form-data" in content_type:
        return _parse_multipart(body, content_type)

    # Plain text or unknown
    try:
        return body.decode()
    except UnicodeDecodeError:
        return None


def _parse_multipart(body: bytes, content_type: str) -> dict:
    """Parse multipart/form-data body. Returns dict with fields and files.

    Uses sequential scanning instead of split() to handle binary files
    that may contain the boundary string in their content.
    """
    result = {}
    fields: list[tuple[str, str]] = []

    # Extract boundary
    boundary = None
    for part in content_type.split(";"):
        part = part.strip()
        if part.startswith("boundary="):
            boundary = part[9:].strip('"')
            break

    if not boundary:
        return result

    delimiter = f"--{boundary}".encode()
    close_delimiter = f"--{boundary}--".encode()
    crlf = b"\r\n"
    double_crlf = b"\r\n\r\n"

    # Find first delimiter
    pos = body.find(delimiter)
    if pos == -1:
        return result
    pos += len(delimiter)

    while pos < len(body):
        # Skip CRLF after delimiter
        if body[pos:pos + 2] == crlf:
            pos += 2

        # Find end of headers (double CRLF)
        header_end = body.find(double_crlf, pos)
        if header_end == -1:
            break

        header_section = body[pos:header_end].decode(errors="replace")
        content_start = header_end + 4

        # Find next delimiter — scan for \r\n--boundary
        next_delim = body.find(crlf + delimiter, content_start)
        if next_delim == -1:
            break

        content = body[content_start:next_delim]

        # Check if this is the close delimiter
        after_delim = next_delim + len(crlf) + len(delimiter)
        if body[after_delim:after_delim + 2] == b"--":
            # This is the final part
            is_last = True
        else:
            is_last = False

        # Move past delimiter for next iteration
        pos = after_delim

        # Parse Content-Disposition and Content-Type
        name = None
        filename = None
        file_type = "application/octet-stream"
        for line in header_section.split("\r\n"):
            if "Content-Disposition" in line:
                for token in line.split(";"):
                    token = token.strip()
                    if token.startswith("name="):
                        name = token[5:].strip('"')
                    elif token.startswith("filename="):
                        filename = token[9:].strip('"')
            elif "Content-Type" in line:
                file_type = line.split(":", 1)[1].strip()

        if not name:
            if is_last:
                break
            continue

        if filename:
            descriptor = {
                "filename": filename,
                "type": file_type,
                "content": bytes(content),
                "size": len(content),
            }
            # Repeated field name -> collect ALL descriptors into a list; never
            # silently keep only the last (the multi-file data-loss bug). A
            # single occurrence stays a plain descriptor (backward compatible).
            existing = result.get(name)
            if isinstance(existing, list):
                existing.append(descriptor)
            elif isinstance(existing, dict) and "filename" in existing:
                result[name] = [existing, descriptor]
            else:
                result[name] = descriptor
        else:
            fields.append((name, content.decode(errors="replace")))

        if is_last:
            break

    # Text fields nest after the loop. One named after a file field
    # (``photo[caption]`` beside a ``photo`` upload) keeps its flat key, so it
    # never collides with the file (files are separated out by key afterwards).
    return {**_nest_form_fields(fields, reserved=frozenset(result)), **result}


# A field name nested deeper than this keeps its flat key. Rack's
# param_depth_limit, the same limit tina4-ruby's form parser applies.
_FORM_DEPTH_LIMIT = 32

# A form with more fields than this is not nested at all, so a crafted body
# cannot turn each small field into a deep structure. Rack's params_limit.
_FORM_FIELD_LIMIT = 4096

# A field name longer than this keeps its flat key, so nesting never copies a
# huge name once per level.
_FORM_NAME_LIMIT = 1024


class _FormNestError(ValueError):
    """A field name that is both a value and a container."""


class _Nested(dict):
    """A dict built by nesting, as opposed to a value that happens to be one."""


def _nest_form_fields(pairs, reserved=frozenset()) -> dict:
    """Nest ``(name, value)`` form pairs the way PHP and Rack nest a form.

    ``tags[]`` collects a list, ``user[name]`` builds a dict, ``a[][x]`` a list
    of dicts, and a repeated plain name keeps every value as a list. Used for
    urlencoded and multipart bodies alike, so a form arrives in one shape
    however it was encoded. A field that cannot nest - its name conflicts with
    an earlier one (``a=1`` then ``a[b]=2``), nests too deep, is longer than
    ``_FORM_NAME_LIMIT``, or starts with a ``reserved`` name (a file field's) -
    keeps its flat key; the rest still nest. A later plain name replaces a dict
    of that name, as Rack and parse_str do, and joins a list.
    """
    params = _Nested()
    if len(pairs) > _FORM_FIELD_LIMIT:
        for name, value in pairs:
            _append_value(params, name, value)
        return _plain(params)
    for name, value in pairs:
        base = name.split("[", 1)[0] if name.find("[", 1) != -1 else name
        if base in reserved or len(name) > _FORM_NAME_LIMIT or name.count("[") >= _FORM_DEPTH_LIMIT:
            _append_value(params, name, value)
            continue
        try:
            _nest_one(params, name, value, 0)
        except _FormNestError:
            _append_value(params, name, value)
    return _plain(params)


def _append_value(params: dict, key: str, value) -> None:
    """Store a plain field; a repeat turns it into a list of every value."""
    if key not in params:
        params[key] = value
    elif isinstance(params[key], _RepeatedValues):
        params[key].append(value)
    else:
        params[key] = _RepeatedValues([params[key], value])


class _RepeatedValues(list):
    """The values of a repeated plain field name (``p=1&p=2``)."""


def _nest_one(params: dict, name: str, value, depth: int):
    """Rack::QueryParser#normalize_params, ported from tina4-ruby's form parser.

    It raises where Rack raises on a conflict; a plain name after a list of
    that name joins the list, where Rack would replace it.
    """
    key, after = _split_field_name(name, depth)
    if not key:
        return None
    if not after:
        return _nest_leaf(params, key, value, depth)
    if after == "[":
        params[name] = value
    elif after == "[]":
        _list_at(params, key).append(value)
    elif after.startswith("[]"):
        _nest_list_item(_list_at(params, key), after, value, depth)
    else:
        current = params.setdefault(key, _Nested())
        if not isinstance(current, _Nested):
            raise _FormNestError(f"expected a dict for {key!r}")
        params[key] = _nest_one(current, after, value, depth + 1)
    return params


def _split_field_name(name: str, depth: int) -> tuple[str, str]:
    """The next key of a field name, and the bracketed rest after it."""
    if depth == 0:
        start = name.find("[", 1)
        return (name[:start], name[start:]) if start != -1 else (name, "")
    if name.startswith("[]"):
        return "[]", name[2:]
    close = name.find("]", 1)
    if name.startswith("[") and close != -1:
        return name[1:close], name[close + 1:]
    return name, ""


def _nest_leaf(params: dict, key: str, value, depth: int):
    if key == "[]" and depth:
        return [value]
    if depth:
        params[key] = value
        return params
    # A plain name after a list of that name joins the list (``tags[]=1&tags=2``);
    # after a dict it replaces it, as Rack and parse_str do.
    existing = params.get(key)
    if isinstance(existing, list) and not isinstance(existing, _RepeatedValues):
        existing.append(value)
    elif isinstance(existing, _Nested):
        params[key] = value
    else:
        _append_value(params, key, value)
    return params


def _list_at(params: dict, key: str) -> list:
    current = params.setdefault(key, [])
    if not isinstance(current, list) or isinstance(current, _RepeatedValues):
        raise _FormNestError(f"expected a list for {key!r}")
    return current


def _nest_list_item(items: list, after: str, value, depth: int) -> None:
    """``a[][x]``: fill the last record unless it already has ``x``, else start one."""
    child_key = after[3:-1] if after[2:3] == "[" and after.endswith("]") else ""
    if not child_key or "[" in child_key or "]" in child_key:
        child_key = after[2:]
    last = items[-1] if items else None
    if isinstance(last, _Nested) and not _has_nested_key(last, child_key):
        _nest_one(last, child_key, value, depth + 1)
    else:
        items.append(_nest_one(_Nested(), child_key, value, depth + 1))


def _has_nested_key(params: dict, key: str) -> bool:
    if "[]" in key:
        return False
    level = params
    for part in [p for p in re.split(r"[\[\]]+", key) if p]:
        if not isinstance(level, _Nested) or part not in level:
            return False
        level = level[part]
    return True


def _plain(value):
    """Turn the nesting markers back into ordinary dicts and lists."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _is_file_value(value) -> bool:
    """True when a parsed multipart entry is a file (or a list of files).

    A file entry is a descriptor dict carrying a ``filename`` key, or a
    non-empty list of such descriptors (a repeated field name). Everything else
    is a plain form field.
    """
    if isinstance(value, list):
        return bool(value) and _is_file_value(value[0])
    # Content is bytes only on a real upload; a nested text field such as
    # doc[filename]=x is a dict too, but every value in it is a str.
    return isinstance(value, dict) and "filename" in value and isinstance(value.get("content"), bytes)


def save_upload(file: dict, target_dir: str, filename: str | None = None) -> str:
    """Persist an uploaded file's content inside ``target_dir`` under a SAFE name.

    The client-supplied filename is untrusted. Directory components are stripped
    (so ``../../evil`` or ``/etc/passwd`` becomes ``evil`` / ``passwd``), a NUL
    byte or an unusable name (``''``/``.``/``..``) is refused, and the resolved
    path is confined to ``target_dir`` (realpath containment) so an upload can
    never write outside it.

    :param file: an uploaded-file descriptor (``request.files[name]``) carrying
                 at least ``content`` (raw bytes); ``filename`` is used when the
                 ``filename`` argument is not given.
    :param target_dir: the directory to write into (created if missing).
    :param filename: an explicit name to use instead of the client filename.
    :return: the absolute path written.
    :raises ValueError: when the derived name is unsafe or would escape.
    """
    raw = filename if filename is not None else file.get("filename", "")
    if not isinstance(raw, str):
        raw = str(raw or "")
    if "\x00" in raw:
        raise ValueError("upload filename contains a null byte")
    # Reduce to a single path segment, handling BOTH separators so a Windows
    # "..\\..\\evil" cannot smuggle a directory part past a POSIX basename.
    base = raw.replace("\\", "/").rsplit("/", 1)[-1]
    if base in ("", ".", ".."):
        raise ValueError(f"upload filename is not a usable name: {raw!r}")
    os.makedirs(target_dir, exist_ok=True)
    dest = os.path.join(target_dir, base)
    # Defence in depth: the resolved parent of the destination must be exactly
    # the resolved target dir.
    real_dir = os.path.realpath(target_dir)
    real_parent = os.path.realpath(os.path.dirname(dest))
    if real_parent != real_dir:
        raise ValueError(f"refusing to write outside {target_dir!r}: {raw!r}")
    content = file.get("content", b"")
    if isinstance(content, str):
        content = content.encode()
    # Never write THROUGH a link already at target/base: a symlink (even a
    # dangling one) leads out of target_dir, and a hard link shares its bytes
    # with a file elsewhere. Such an entry is removed so the upload gets a file
    # of its own; a plain file is rewritten in place and keeps its mode.
    if os.path.islink(dest):
        os.unlink(dest)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    # 0o600: an uploaded file is created owner-only, never group/other readable
    # or writable (CWE-732). The mode applies only when O_CREAT makes the file;
    # a plain file rewritten in place keeps its own mode, per the note above.
    fd = os.open(dest, flags, 0o600)
    if os.fstat(fd).st_nlink > 1:
        os.close(fd)
        os.unlink(dest)
        fd = os.open(dest, flags | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.truncate(0)
        handle.write(content)
    return dest
