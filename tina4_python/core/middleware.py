# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Middleware — orchestrator plus built-in middleware classes.
"""
Standardized middleware orchestrator and built-in middleware.

Middleware classes follow a simple convention:
    - Static methods named ``before_*`` run BEFORE the route handler
    - Static methods named ``after_*`` run AFTER the route handler
    - Each method receives ``(request, response)``

What a hook RETURNS decides what happens next. ADR-0045 (amended 2026-12-08)
gives before hooks and after hooks DIFFERENT tables, at every scope (global,
pre-match and per-route) and through both public entry points (this
orchestrator and the dispatcher in ``core.server``):

    BEFORE hooks
    ==========================  ==============================================
    a Response object           answer with it and stop, at ANY status
    False                       stop; a still-default response becomes a 403
    None                        continue
    the (request, response)     continue. It does NOT rebind: hooks mutate the
    pair (the framework's own)  framework request and response in place
    anything else               protocol error: logged, clean 500, stop
    ==========================  ==============================================

    After a ``None`` or pair return, a response at 400 or more stops the chain
    and is sent as it stands (a fail-closed rule, not a legacy path).

    AFTER hooks
    ==========================  ==============================================
    a Response object           replaces the current response
    None                        keeps it
    the (request, response)     keeps it, and logs a warning once per hook; it is
    pair (the framework's own)  what after hooks were told to return before 3.13.171
    anything else (False        protocol error: logged, clean 500
    included)
    ==========================  ==============================================

    The after chain never stops: every remaining after hook still runs, and
    there is no status rule.

Usage::

    from tina4_python.core.middleware import Middleware, CorsMiddleware

    Middleware.use(CorsMiddleware)
    request, response = Middleware.run_before([CorsMiddleware], request, response)
    request, response = Middleware.run_after([RequestLoggerMiddleware], request, response)

Zero dependencies — stdlib only.
"""
import os
import time
import logging
import threading
from urllib.parse import urlparse

from tina4_python.core.rate_limiter import RateLimiter  # noqa: F401 — re-export for backward compat
from tina4_python.core.cors_policy import CorsConfigError, CorsPolicy, resolve_cors_policy  # noqa: F401
from tina4_python.core.response import Response


def _render_forbidden(request, response) -> None:
    """The 403 a middleware gets when it says no without saying what to send.

    ERR-DEC-01/ERR-403-SPLIT: routed through the SAME negotiated renderer as
    404/500 (``server._render_error_page`` + ``server._json_error_body``), so
    a middleware refusal looks like every other error page -- a user
    template if the app ships one, the framework's ``403.twig`` otherwise,
    negotiated JSON for an API client. Lazy import: ``server`` imports this
    module at load time, so importing it back at module scope would be
    circular; by the time a real request reaches here both modules are
    fully loaded (the same pattern ``before_csrf`` already uses).
    """
    from tina4_python.core.server import _render_error_page, _json_error_body
    from tina4_python.debug import get_request_id

    request_id = get_request_id() or ""
    accept = ""
    headers = getattr(request, "headers", None)
    if headers is not None:
        accept = headers.get("accept", "") or ""

    if request is not None and hasattr(request, "wants_json"):
        wants_json = request.wants_json()
    else:
        from tina4_python.core.request import accept_prefers_json
        wants_json = accept_prefers_json(accept)

    if wants_json:
        response.status(403).json(_json_error_body(403, request_id))
        return

    path = getattr(request, "path", "") or ""
    html = _render_error_page(403, path, request_id)
    if html:
        response.status(403).html(html)
    else:
        response.status(403).json(_json_error_body(403, request_id))


class MiddlewareProtocolError(TypeError):
    """A middleware hook returned a value outside its result table (ADR-0045)."""


class MiddlewareConfigError(RuntimeError):
    """A registered middleware has no hook, so it would never run (ADR-0123)."""


_PAIR_WARNED: set = set()


class Middleware:
    """Standardized middleware orchestrator.

    Registers middleware classes globally and runs their ``before_*`` /
    ``after_*`` static methods. Mirrors the PHP, Ruby and Node.js
    orchestrators.

    Ordering rule (v3.13.38) — deterministic, never alphabetical:

    * Across middleware classes: REGISTRATION order — the order they were
      attached via ``Middleware.use`` / ``@middleware`` / ``Router.group``.
    * Within a single class: DEFINITION order — ``before_*`` / ``after_*``
      methods run in the order they appear in the class body (Python
      preserves this in ``__dict__``), NOT ``dir()`` alphabetical order.

    ``before_*`` always runs before the route handler, ``after_*`` after.
    """

    _global_middleware: list = []

    @classmethod
    def use(cls, middleware_class) -> None:
        """Register a middleware class to run on every request."""
        if middleware_class not in cls._global_middleware:
            cls._global_middleware.append(middleware_class)

    @classmethod
    def get_global(cls) -> list:
        """Return the list of globally registered middleware classes."""
        return list(cls._global_middleware)

    @classmethod
    def pre_match_middleware(cls) -> list:
        """Global middleware that runs BEFORE route matching.

        A middleware opts in with ``pre_match = True``. Everything else stays
        where it has always run - after matching - so this is additive and no
        existing middleware changes behaviour.

        The two groups need opposite things. CORS must run before matching so
        its headers survive a short-circuited 401/403; a browser shown a 401
        without them reports a CORS error and the real status never reaches the
        developer. CSRF must run AFTER, because it reads the matched route's
        metadata (``request._handler`` / ``_noauth``) to honour a route marked
        ``@noauth`` - PHP shipped exactly that bypass as dead code once,
        because the metadata was not assigned yet.

        NOT named ``before_match`` - hook discovery treats every ``before_*``
        attribute as a middleware hook and would call the flag itself with
        (request, response).
        """
        return [m for m in cls._global_middleware if getattr(m, "pre_match", False) is True]

    @classmethod
    def post_match_middleware(cls) -> list:
        """Global middleware that runs after matching. This is the default."""
        return [m for m in cls._global_middleware if getattr(m, "pre_match", False) is not True]

    @classmethod
    def reset(cls) -> None:
        """Clear all globally registered middleware (primarily for tests)."""
        cls._global_middleware = []

    @staticmethod
    def _is_own_pair(result, request, response) -> bool:
        """True for the framework's own ``(request, response)`` pair.

        A pair carrying any other object is NOT a continue: it used to rebind,
        and silently ignoring a hook that hands back a different response (a
        401 it built) would send the request on to the handler - fail open.
        """
        return (isinstance(result, (tuple, list)) and len(result) == 2
                and result[0] is request and result[1] is response)

    @classmethod
    def apply_before_result(cls, result, request, response, middleware, hook: str):
        """Read a ``before_*`` hook's return value (ADR-0045, before table).

        Returns ``(response, stop)``. A protocol error is logged here, naming
        the middleware and hook, and answered with the negotiated 500.
        """
        if isinstance(result, Response):
            return result, True
        if result is False:
            if response.status_code == 200 and not response.content:
                _render_forbidden(request, response)
            return response, True
        if result is None or cls._is_own_pair(result, request, response):
            # Fail closed: a hook that left 400 or more has refused the request.
            return response, response.status_code >= 400
        return cls.protocol_error(response, middleware, hook, result, request), True

    @classmethod
    def apply_after_result(cls, result, request, response, middleware, hook: str):
        """Read an ``after_*`` hook's return value (ADR-0045, after table).

        Returns the response the remaining after hooks see. The after chain
        never stops here: an after hook cannot cancel cleanup owed to the other
        layers, and a 4xx is exactly what an after hook exists to decorate.
        """
        if isinstance(result, Response):
            return result
        if result is None:
            return response
        if cls._is_own_pair(result, request, response):
            # What every after hook was told to return before 3.13.171. It says
            # the same thing as None, so it keeps the response (ADR-0045,
            # amended 2026-12-18); the log asks for the current form, once.
            cls._warn_pair(middleware, hook)
            return response
        return cls.protocol_error(response, middleware, hook, result, request)

    @staticmethod
    def _warn_pair(middleware, hook: str) -> None:
        """Log the older after-hook return form, once per hook per process."""
        klass = middleware if isinstance(middleware, type) else type(middleware)
        key = (klass.__module__, klass.__qualname__, hook)
        if key in _PAIR_WARNED:
            return
        _PAIR_WARNED.add(key)
        from tina4_python.debug import Log
        Log.warning(f"Middleware {klass.__name__}.{hook} returned the request/response pair; the "
                    "response was kept. An after hook returns None, or a Response to replace it (ADR-0045).")

    @classmethod
    def has_hooks(cls, middleware) -> bool:
        """Whether the dispatcher finds any ``before_*`` / ``after_*`` hook on it."""
        return bool(cls._discover_methods(middleware, "before_")
                    or cls._discover_methods(middleware, "after_"))

    @classmethod
    def hookless_error(cls, middleware, where: str = "") -> MiddlewareConfigError:
        """The error for a middleware nothing would ever call, naming what it does have."""
        if isinstance(middleware, type) or not hasattr(middleware, "__name__"):
            klass = middleware if isinstance(middleware, type) else type(middleware)
            name = klass.__name__
            found = [n for n, v in vars(klass).items()
                     if not n.startswith("_") and (callable(v) or isinstance(v, (staticmethod, classmethod)))]
        else:
            name, found = middleware.__name__, []
        return MiddlewareConfigError(
            f"Middleware {name}{f' ({where})' if where else ''} has no before_* or after_* hook, so it "
            "would never run and would guard nothing. Name a hook such as before_check"
            + (f"; its methods are: {', '.join(found[:5])}." if found else "."))

    @classmethod
    def assert_hooks(cls, routes) -> None:
        """Refuse a middleware that would never run, at boot (ADR-0123).

        ``AdminAuth.before`` reads like a guard, but only ``before_*`` names are
        hooks, so the route it was attached to was served to everybody. Covers the
        global middleware and every route's own. Raises ``MiddlewareConfigError``.
        """
        from tina4_python.core.server import _is_function_middleware
        used = [(mw, "global") for mw in cls._global_middleware]
        used += [(mw, f"{route.get('method', '?')} {route.get('path')}")
                 for route in routes for mw in route.get("middleware") or []]
        for mw, where in used:
            if not _is_function_middleware(mw) and not cls.has_hooks(mw):
                raise cls.hookless_error(mw, where)

    @classmethod
    def protocol_error(cls, response, middleware, hook: str, result, request=None):
        """Log a hook return outside its table and answer the negotiated 500."""
        phase = "before" if hook.startswith("before") else "after"
        allowed = ("a Response, False, None or the (request, response) pair"
                   if phase == "before" else "a Response or None")
        error = MiddlewareProtocolError(
            f"returned {type(result).__name__}; a {phase} hook returns {allowed} (ADR-0045)")
        return cls.middleware_500(response, middleware, hook, error, request)

    @staticmethod
    def middleware_500(response, middleware, method_name: str, error: Exception, request=None):
        """Log a throwing middleware method and produce the NEGOTIATED 500.

        A middleware that raises must never crash the worker or leak an
        unhandled exception past the pipeline. We LOG it (so it is visible,
        never silent) and answer a clean 500 through the SAME negotiation every
        other framework error uses (ERR-DEC-02, tina4#342): ``errors/500.twig``
        for a browser, the JSON envelope ``{error, code, message, status,
        request_id}`` for an API client -- the real exception kept out of the
        body (CWE-209). It used to return an unconditional
        ``{"error": "Internal Server Error", "status": 500}`` JSON body, so a
        browser whose middleware threw got raw JSON instead of the 500 page and
        no request_id. ``request`` is optional only for backward compatibility;
        the framework always passes it, and without it the JSON envelope (with
        request_id) is used. ``middleware`` may be a class or an instance.
        """
        from tina4_python.debug import Log, get_request_id
        from tina4_python.core.server import _render_negotiated_error, _json_error_body
        klass = middleware if isinstance(middleware, type) else type(middleware)
        Log.error(
            f"Middleware {klass.__name__}.{method_name} raised "
            f"{type(error).__name__}: {error}"
        )
        request_id = get_request_id() or ""
        if request is not None:
            _render_negotiated_error(request, response, 500, request_id)
        else:
            response.status(500).json(_json_error_body(500, request_id))
        return response

    @classmethod
    def run_before(cls, middleware_classes, request, response):
        """Run every ``before_*`` static method on the given classes.

        Obeys the before table in ``apply_before_result``. A hook that RAISES
        is logged and becomes a clean 500, and stops - the remaining hooks do
        not run.

        Returns ``(request, response)``.
        """
        for mw_class in middleware_classes:
            if not cls.has_hooks(mw_class):
                return request, cls.middleware_500(
                    response, mw_class, "before_*", cls.hookless_error(mw_class), request)
            for method_name in cls._discover_methods(mw_class, "before_"):
                try:
                    result = getattr(mw_class, method_name)(request, response)
                except Exception as error:
                    return request, cls.middleware_500(response, mw_class, method_name, error, request)
                response, stop = cls.apply_before_result(result, request, response, mw_class, method_name)
                if stop:
                    return request, response
        return request, response

    @classmethod
    def run_after(cls, middleware_classes, request, response):
        """Run every ``after_*`` static method on the given classes.

        Obeys the after table in ``apply_after_result``: a returned Response
        replaces the current one, and a throw or a protocol error becomes a
        clean 500. In every case the REMAINING after hooks still run - they add
        headers and logging an error response needs as much as a success.
        """
        for mw_class in middleware_classes:
            for method_name in cls._discover_methods(mw_class, "after_"):
                try:
                    result = getattr(mw_class, method_name)(request, response)
                except Exception as error:
                    response = cls.middleware_500(response, mw_class, method_name, error, request)
                    continue
                response = cls.apply_after_result(result, request, response, mw_class, method_name)
        return request, response

    @staticmethod
    def _discover_methods(mw_class, prefix: str) -> list:
        """Return prefixed method names in DEFINITION order (not alphabetical).

        Walks the MRO from the base classes up to the most-derived so a
        subclass's own methods run after the methods it inherits, and uses
        each class's ``__dict__`` (insertion-ordered in Python 3.7+) to
        preserve the order methods were written in the source. A subclass
        override keeps the position of its first definition.
        """
        seen = set()
        names = []
        klass = mw_class if isinstance(mw_class, type) else type(mw_class)
        for base in reversed(klass.__mro__):
            for name in base.__dict__:
                if (
                    name.startswith(prefix)
                    and name not in seen
                    and callable(getattr(mw_class, name, None))
                ):
                    seen.add(name)
                    names.append(name)
        return names


_CORS_DENY_WARNED: set = set()


def _cors_warn_once(reason: str, message: str) -> None:
    """Log an actionable CORS warning at most once per REASON per process.

    Keyed by the reason only (``unconfigured``, ``denied``,
    ``wildcard_credentials``), never by origin - ADR-0048: CORS denial
    diagnostics are bounded, "no per-origin ledger and no per-origin warning".
    A per-origin key let every attacker-chosen Origin header add a ledger entry
    that was never freed and another log line. The message still names the
    origin that triggered the first occurrence.

    A rejected cross-origin request is otherwise invisible: the browser reports
    a generic CORS failure and the server log says nothing, so the operator has
    to read the framework source to discover which env var to set. Warning on
    EVERY rejected request would flood the log under a scripted probe, so each
    reason warns once.
    """
    if reason in _CORS_DENY_WARNED:
        return
    _CORS_DENY_WARNED.add(reason)
    try:
        from tina4_python.debug import Log
        Log.warning(message)
    except Exception:  # pragma: no cover — logging must never break a request
        logging.getLogger("tina4").warning(message)


class CorsMiddleware:
    """CORS handler — reads config from env, injects headers.

    Deny by default (ADR-0018). With ``TINA4_CORS_ORIGINS`` unset, NO
    ``Access-Control-Allow-Origin`` is emitted and the browser's own CORS check
    blocks the cross-origin request. ``*`` still works, but has to be asked for.

    Credentials and the wildcard are mutually exclusive. The Fetch Standard's
    CORS check treats ``*`` as a literal (not a wildcard) once the request's
    credentials mode is "include", so ``ACAO: *`` plus
    ``Access-Control-Allow-Credentials: true`` is rejected by every browser.
    The server's policy refuses the pair at startup (ADR-0048,
    ``resolve_cors_policy``); an instance built by hand with it still never
    emits the pair - the wildcard wins and credentials are dropped with a
    warning.

    An allowed actual response carries ``Access-Control-Expose-Headers``
    (``TINA4_CORS_EXPOSE_HEADERS``, default ``X-Request-ID``) so browser code
    can read the request id; a preflight and a refusal carry none.

    ``Vary: Origin`` is emitted whenever the ACAO value is COMPUTED from the
    request's Origin — i.e. whenever an allow-list is configured, match or miss.
    RFC 9110 s12.5.5: a Vary field name list tells cache recipients they "MUST
    NOT use this response to satisfy a later request unless the later request
    has the same values for the listed header fields". Without it a shared cache
    can hand one origin's ACAO (or a miss's lack of one) to a different origin.
    A constant ``*`` genuinely does not vary, so it is NOT sent there — that
    would fragment a CDN's cache per-origin for a response identical to all.

    Access-Control-Allow-Methods / -Allow-Headers are static configured lists
    here; they are never derived from the request's Access-Control-Request-*
    headers, so those field names do NOT belong in Vary.
    """

    @staticmethod
    def before_cors(request, response):
        """Inject CORS headers on every request (class-based middleware convention).

        No preflight branch here on purpose: ``server._stage_cors_preflight``
        answers a preflight (204 + policy headers + ``Allow``) and returns
        before the middleware chain runs, so this hook only ever sees a real
        request. The branch that used to test ``is_preflight`` here ran the
        exact same two lines as the fall-through - it was superseded when the
        preflight moved into the dispatcher stage.
        """
        # The server's one policy, resolved at startup - never a second copy
        # built from the environment on every request (ADR-0048).
        from tina4_python.core.server import _cors
        _cors.apply(request, response)
        return request, response

    def __init__(self, policy: CorsPolicy | None = None):
        """Build from ``policy``, or from the environment as it stands.

        The server builds its instance from the validated policy it resolves
        at startup (``resolve_cors_policy``). Built with no policy, the
        environment is read as given - an embedding or a test that constructs
        one by hand gets what it set, unvalidated.
        """
        if policy is not None:
            self.origins = ",".join(policy.origins)
            self.methods = ",".join(policy.methods)
            self.headers = ",".join(policy.headers)
            self.expose_headers = ", ".join(policy.expose_headers)
            self.max_age = str(policy.max_age)
            self.credentials = policy.credentials
        else:
            # Default is EMPTY, not "*" — deny by default (ADR-0018).
            self.origins = os.environ.get("TINA4_CORS_ORIGINS", "")
            self.methods = os.environ.get(
                "TINA4_CORS_METHODS", "GET,POST,PUT,PATCH,DELETE,OPTIONS"
            )
            self.headers = os.environ.get(
                "TINA4_CORS_HEADERS",
                "Content-Type,Authorization,X-Request-ID"
            )
            self.expose_headers = ", ".join(
                p.strip() for p in os.environ.get("TINA4_CORS_EXPOSE_HEADERS", "X-Request-ID").split(",") if p.strip()
            )
            self.max_age = os.environ.get("TINA4_CORS_MAX_AGE", "86400")
            self.credentials = os.environ.get(
                "TINA4_CORS_CREDENTIALS", "false"
            ).lower() in ("true", "1", "yes")
        # Everything as built, so a refresh can tell the instance was changed
        # by hand (a policy field, or an override set on it) and leave it be.
        self._as_built = dict(vars(self))

    @property
    def allowed_origins(self) -> list:
        """The configured origins, split and emptied of blanks."""
        return [o.strip() for o in self.origins.split(",") if o.strip()]

    def is_configured(self) -> bool:
        """True when an operator has actually declared a CORS policy."""
        return bool(self.allowed_origins)

    def allowed_origin(self, request_origin: str) -> str:
        """Return the origin to set in Access-Control-Allow-Origin ("" = none)."""
        allowed = self.allowed_origins
        if not allowed:
            return ""
        if "*" in allowed:
            return "*"
        if request_origin and request_origin in allowed:
            return request_origin
        return ""

    @staticmethod
    def _normalised_origin(value: str) -> str | None:
        """``scheme://host[:port]`` lower-cased, with the default port dropped.

        http:80 and https:443 are the default ports, so ``http://a`` and
        ``http://a:80`` are the same origin. ``None`` for anything that is not
        an http(s) origin (``null``, an empty value, a malformed port).
        """
        try:
            parsed = urlparse((value or "").strip())
            port = parsed.port
        except ValueError:
            return None
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if scheme not in ("http", "https") or not host:
            return None
        if ":" in host:
            host = f"[{host}]"
        if port is None or (scheme, port) in (("http", 80), ("https", 443)):
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"

    def is_same_origin(self, request) -> bool:
        """True when the request's Origin is the request's OWN origin (#139).

        Browsers send ``Origin`` on every same-origin POST/PUT/PATCH/DELETE, so
        its presence alone does not make a request cross-origin. The request's
        own origin is ``request.url``'s scheme and host - the same
        x-forwarded-proto aware scheme the session cookie trusts. Being
        same-origin only silences the CORS warning: it never adds a CORS header
        and never grants anything a cross-origin caller would not get.
        """
        origin = self._normalised_origin(request.headers.get("origin", ""))
        return origin is not None and origin == self._normalised_origin(getattr(request, "url", "") or "")

    def apply(self, request, response):
        """Inject CORS headers into the response."""
        request_origin = request.headers.get("origin", "")
        allowed = self.allowed_origins
        # A same-origin request needs no CORS headers and must never be warned
        # about - the warning used to fire on an app's own SPA saving a form.
        warn = bool(request_origin) and not self.is_same_origin(request)

        if not allowed:
            if warn:
                # Never suggest '*': it would open the API to every website to
                # silence a warning about one origin. Name that origin instead.
                _cors_warn_once(
                    "unconfigured",
                    f"CORS: cross-origin request from {request_origin} got no CORS headers - no "
                    f"policy is configured, so the browser will block the response. If this origin "
                    f"should be allowed, add it: TINA4_CORS_ORIGINS={request_origin}"
                )
            return response

        is_wildcard = "*" in allowed
        # An allow-list decision reads the request Origin, so the response
        # varies by it — on a MISS too, or a cache can serve the no-ACAO
        # response to an origin that should have been allowed.
        if not is_wildcard:
            self._vary_origin(response)

        origin = self.allowed_origin(request_origin)
        if not origin:
            if warn:
                _cors_warn_once(
                    "denied",
                    f"CORS: origin {request_origin} is not in TINA4_CORS_ORIGINS "
                    f"({self.origins}) - the browser will block this response. If this origin "
                    f"should be allowed, add it to the list: "
                    f"TINA4_CORS_ORIGINS={self.origins},{request_origin}"
                )
            return response

        response.header("access-control-allow-origin", origin)
        response.header("access-control-allow-methods", self.methods)
        response.header("access-control-allow-headers", self.headers)
        response.header("access-control-max-age", self.max_age)
        self._expose(request, response)

        if self.credentials:
            if origin == "*":
                _cors_warn_once(
                    "wildcard_credentials",
                    "CORS: TINA4_CORS_CREDENTIALS is true but TINA4_CORS_ORIGINS is '*'. "
                    "The Fetch Standard forbids Access-Control-Allow-Origin: * with "
                    "credentials, so credentials are NOT being sent. List the exact "
                    "origins instead, e.g. TINA4_CORS_ORIGINS=https://app.example.com."
                )
            else:
                response.header("access-control-allow-credentials", "true")

        return response

    def _expose(self, request, response) -> None:
        """What browser code may read off the ACTUAL response (ADR-0048). On a
        preflight the field means nothing, so it is left off."""
        expose = getattr(self, "expose_headers", "")
        if expose and not self.is_preflight(request):
            response.header("access-control-expose-headers", expose)

    @staticmethod
    def _vary_origin(response) -> None:
        """Add Origin to Vary without clobbering an existing Vary value.

        The real Response keeps ``_headers`` as a list of pairs. Anything else
        just gets a plain header() call - a CORS header is never worth raising
        out of the middleware chain over.
        """
        headers = getattr(response, "_headers", None)
        if not isinstance(headers, list):
            response.header("vary", "Origin")
            return
        for index, (name, value) in enumerate(headers):
            if name.lower() == "vary":
                parts = [p.strip() for p in value.split(",") if p.strip()]
                if not any(p.lower() == "origin" for p in parts):
                    headers[index] = (name, ", ".join(parts + ["Origin"]))
                return
        response.header("vary", "Origin")

    def is_preflight(self, request) -> bool:
        """Check if this is an OPTIONS preflight request."""
        return (
            request.method == "OPTIONS"
            and "origin" in request.headers
            and "access-control-request-method" in request.headers
        )


class RateLimiterMiddleware:
    """The global rate limit as route middleware (ADR-0049).

    Delegates to the process's one coordinator: registering it on a route
    while the global limiter is on never takes a second token for the same
    request, and it never keeps a bucket store of its own. Config via env:
    TINA4_RATE_LIMIT (off by default; true or a positive number turns it on),
    TINA4_RATE_WINDOW (default 60s). A value that cannot work raises
    RateLimitConfigError.
    """

    @staticmethod
    def before_rate_limit(request, response):
        """Middleware hook - enforces the global rate limit before the route handler."""
        return RateLimiter._shared().apply(request, response)

    @staticmethod
    def check(ip: str):
        """Take one token for an IP. Returns (allowed, info)."""
        return RateLimiter._shared().check(ip)


_CSP_DEFAULT_WARNED: list = []


def _csp_default_warn_once() -> None:
    """Warn once per process that the default CSP is in force (TINA4_CSP unset).

    Secure-by-default keeps ``default-src 'self'`` (SECHDR-DEC-01), but that
    default is invisible: it blocks runtime-injected inline styles, cross-origin
    fonts/scripts/CDNs, ``data:`` URIs, and cross-origin WebSocket/XHR (a separate
    API or LiveKit host) — and the failure surfaces only in the browser at
    runtime, long after a deploy has gone green. So the framework says so once,
    naming the escape hatch. It NEVER fails the boot or a request — logging a
    heads-up must not be the reason ``tina4 serve`` or a production start dies.
    Fires only when TINA4_CSP is ABSENT; setting it (even to empty) is an explicit
    opt-in and stays silent.
    """
    if _CSP_DEFAULT_WARNED:
        return
    _CSP_DEFAULT_WARNED.append(True)
    message = (
        "TINA4_CSP is not set, so Tina4 is serving the default Content-Security-Policy "
        "\"default-src 'self'\" on every response. The framework injects a per-response "
        "nonce into style-src and script-src, so its own inline <style>/<script> (and "
        "your templates using the csp_nonce() Frond global) work under this policy. The "
        "default still blocks cross-origin fonts/scripts/CDNs, data: URIs, and "
        "cross-origin WebSocket/XHR (e.g. a separate API or LiveKit host). If your app "
        "uses any of these, set TINA4_CSP to a policy that allows them (see "
        "https://tina4.com); to silence this notice without changing behaviour, set "
        "TINA4_CSP=\"default-src 'self'\"."
    )
    try:
        from tina4_python.debug import Log
        Log.warning(message)
    except Exception:  # pragma: no cover — logging must never break a request
        logging.getLogger("tina4").warning(message)


# The values a browser recognises in Cross-Origin-Embedder-Policy (WHATWG HTML,
# "embedder policy"). Matched exactly, as the browser matches them.
COEP_VALUES = ("require-corp", "credentialless", "unsafe-none")
_COEP_INVALID_WARNED: set = set()


def resolve_coep() -> str | None:
    """The Cross-Origin-Embedder-Policy value to send, or None to send none (ADR-0097).

    TINA4_COEP is an opt-in with no default: unset or blank sends no header, so a
    default app embeds cross-origin images, scripts and frames exactly as before.
    Set it to require-corp or credentialless (with TINA4_COOP=same-origin) and the
    page becomes crossOriginIsolated, which is what SharedArrayBuffer and WASM
    threads need; unsafe-none is sent as written.

    Any other value sends NO header and logs one warning per distinct value. A
    browser reads an unrecognised COEP as unsafe-none anyway, so sending it would
    only make the response look isolated when it is not; refusing a boot or a
    request over a header would be worse.
    """
    value = os.environ.get("TINA4_COEP", "").strip()
    if not value:
        return None
    if value in COEP_VALUES:
        return value
    if value not in _COEP_INVALID_WARNED:
        _COEP_INVALID_WARNED.add(value)
        message = (
            f'TINA4_COEP="{value}" is not a Cross-Origin-Embedder-Policy value, so no '
            "Cross-Origin-Embedder-Policy header is sent. Use require-corp, "
            "credentialless or unsafe-none."
        )
        try:
            from tina4_python.debug import Log
            Log.warning(message)
        except Exception:  # pragma: no cover - logging must never break a request
            logging.getLogger("tina4").warning(message)
    return None


class SecurityHeadersMiddleware:
    """Injects security headers on every response.

    Secure-by-default (SECHDR-DEC-01): the framework registers this in the
    default middleware chain at boot via ``attach_security_headers`` (called
    unconditionally from ``server.run``/``server.start``), so a default Tina4 app
    ships the security headers with no opt-in. HSTS is HTTPS-only.

    Configurable via environment variables:
        TINA4_FRAME_OPTIONS        — X-Frame-Options (default: SAMEORIGIN)
        TINA4_HSTS                 — Strict-Transport-Security max-age value
                                     (default: "" = off; set to "31536000" to enable)
        TINA4_CSP                  — Content-Security-Policy (default: "default-src 'self'")
        TINA4_REFERRER_POLICY      — Referrer-Policy (default: strict-origin-when-cross-origin)
        TINA4_PERMISSIONS_POLICY   — Permissions-Policy (default: camera=(), microphone=(), geolocation=())
        TINA4_COOP                 — Cross-Origin-Opener-Policy (default: same-origin-allow-popups)
        TINA4_COEP                 — Cross-Origin-Embedder-Policy (default: unset = no header;
                                     require-corp | credentialless | unsafe-none)
    """

    @staticmethod
    def before_security(request, response):
        """Set security headers before the route handler runs.

        Registered in the default chain (secure-by-default, SECHDR-DEC-01), so a
        default app emits these headers with no opt-in. Header names use the
        canonical Title-Case spelling shared with PHP/Ruby/Node — HTTP header
        names are case-insensitive, so this is purely so the four frameworks are
        byte-identical on the wire.
        """
        response.header(
            "X-Frame-Options",
            os.environ.get("TINA4_FRAME_OPTIONS", "SAMEORIGIN"),
        )
        response.header("X-Content-Type-Options", "nosniff")

        # HSTS is HTTPS-only (SECHDR-DEC-02). A downgrade-protection header on a
        # plain-HTTP response is inert at best and ships a bad max-age on an
        # unencrypted scheme at worst, so emit it ONLY when TINA4_HSTS is set AND
        # the client request is HTTPS. is_secure_scheme() honours
        # x-forwarded-proto then the native scheme — the same single source of
        # truth the session cookie's Secure flag uses. Defensive getattr keeps a
        # non-Request (e.g. a bare test double) from turning every response into a
        # 500 now that this runs on every request.
        hsts = os.environ.get("TINA4_HSTS", "")
        is_https = bool(getattr(request, "is_secure_scheme", lambda: False)())
        if hsts and is_https:
            response.header(
                "Strict-Transport-Security",
                f"max-age={hsts}; includeSubDomains",
            )

        if os.environ.get("TINA4_CSP") is None:
            _csp_default_warn_once()
        # Always name a per-response nonce in style-src AND script-src so the
        # framework's own inline <style>/<script> (and user templates using the
        # Frond csp_nonce() global) run under the strict policy without ever
        # adding 'unsafe-inline'. The value comes from the request contextvar so
        # it matches the nonce the HTML body stamps on its inline elements.
        from tina4_python.core.csp import current_csp_nonce, resolve_csp_header
        response.header(
            "Content-Security-Policy",
            resolve_csp_header(current_csp_nonce()),
        )
        response.header(
            "Referrer-Policy",
            os.environ.get("TINA4_REFERRER_POLICY", "strict-origin-when-cross-origin"),
        )
        response.header("X-XSS-Protection", "0")
        response.header(
            "Permissions-Policy",
            os.environ.get(
                "TINA4_PERMISSIONS_POLICY",
                "camera=(), microphone=(), geolocation=()",
            ),
        )
        # Cross-Origin-Opener-Policy severs the window-reference link to a
        # cross-origin page, closing reverse-tab-nabbing and cross-window
        # XS-Leaks that X-Frame-Options (framing only) does not. The default is
        # same-origin-allow-popups, NOT same-origin: it isolates the page from
        # whoever opened it while still letting the page talk to popups IT opens,
        # so an OAuth / OIDC / payment popup that posts a token back to its opener
        # keeps working out of the box. Set TINA4_COOP=same-origin for full
        # isolation (the switch, with COEP, for crossOriginIsolated), or
        # unsafe-none to opt out. Honoured only in a secure context — so it
        # applies on https and on http://localhost, and is inert elsewhere.
        response.header(
            "Cross-Origin-Opener-Policy",
            os.environ.get("TINA4_COOP", "same-origin-allow-popups"),
        )
        # Cross-Origin-Embedder-Policy is opt-in (ADR-0097): absent unless
        # TINA4_COEP names a value the browser recognises. With COOP same-origin
        # it makes the page crossOriginIsolated (SharedArrayBuffer, WASM threads).
        coep = resolve_coep()
        if coep is not None:
            response.header("Cross-Origin-Embedder-Policy", coep)

        return request, response


class CsrfMiddleware:
    """CSRF token validation middleware.

    Not attached by default. Set ``TINA4_CSRF=true`` (or ``1``/``yes``/``on``)
    in the environment and the framework auto-attaches this middleware at boot
    (see ``attach_csrf_from_env``); or register it explicitly via
    ``Router.use(CsrfMiddleware)``. Once attached it enforces unless the kill
    switch ``TINA4_CSRF=false`` (or ``0``/``no``) is set — so with the middleware
    attached but ``TINA4_CSRF`` unset, enforcement is ON (the attach is the opt-in).

    Behaviour:
        - Skips GET, HEAD, OPTIONS requests.
        - Skips routes that opt out with @no_csrf() (server-to-server webhooks).
          @noauth() does NOT skip CSRF (#265): a public form can be open to
          anonymous visitors AND still be protected against cross-site posts.
        - Fails CLOSED: with TINA4_SECRET unset the signing secret resolves to
          blank (there is NO built-in default), and a blank HMAC key is
          publicly reproducible — so no token can be trusted and every write is
          rejected (403). This is the SEC-01 no-default-secret guarantee.
        - Skips requests whose Authorization: Bearer value is a valid identity
          token or the TINA4_API_KEY (API clients), read exactly as the route
          gate reads it: a value with surrounding whitespace does not skip.
        - Checks request.body["formToken"] then request.headers["X-Form-Token"].
        - Rejects if token found in request.query["formToken"] (log warning, 403).
        - Validates token with Auth.valid_token using the resolved SECRET, and
          enforces that the token's ``type`` claim is ``"form"`` — a non-form
          JWT presented in the formToken slot is rejected.
        - If token payload has session_id, verifies it matches request.session.session_id.
        - If token payload has csrf_cookie (a visitor with no session, ADR-0119),
          verifies the signed tina4_csrf cookie and that its value matches.
        - Returns 403 with response.error("CSRF_INVALID", ...) on failure.
    """

    _logger = logging.getLogger("tina4.csrf")

    @staticmethod
    def before_csrf(request, response):
        """Validate CSRF token before the route handler runs."""
        # TINA4_CSRF=false (or 0/no) disables all CSRF checks, even when the
        # middleware is attached explicitly — this is the documented kill
        # switch ("TINA4_CSRF=false disables all checks"). When unset the
        # default is enabled (true).
        csrf_enabled = os.environ.get("TINA4_CSRF", "true").lower() not in ("false", "0", "no")
        if not csrf_enabled:
            return request, response

        # Skip safe HTTP methods
        method = getattr(request, "method", "GET").upper()
        if method in ("GET", "HEAD", "OPTIONS"):
            return request, response

        # Skip routes that explicitly opt OUT of CSRF with @no_csrf() — the
        # escape hatch for server-to-server endpoints (webhooks, callbacks) that
        # carry no browser session and so have no cross-site-forgery surface.
        # @noauth() no longer skips CSRF (#265): a PUBLIC form must be able to be
        # both open to anonymous visitors AND protected against cross-site posts,
        # so a form token is still validated on an anonymous write route. @noauth
        # controls IDENTITY (who), CSRF controls ORIGIN (did our own form send
        # it) — they are orthogonal, and a webhook opts out of CSRF explicitly.
        handler = getattr(request, "_handler", None)
        if handler and getattr(handler, "_no_csrf", False):
            return request, response

        # Resolve the signing secret ONCE, fail-closed (blank when TINA4_SECRET
        # is unset — there is NO built-in default). A blank HMAC key is publicly
        # reproducible, so a token signed with it (or with the retired public
        # 'tina4-default-secret') is a forgery: reject every write rather than
        # validate against a guessable key. SEC-01, fail closed hard.
        from tina4_python.auth import Auth as _CsrfAuth, _resolve_secret
        secret = _resolve_secret()
        if not secret:
            return request, response.error(
                "CSRF_INVALID",
                "CSRF token cannot be validated: TINA4_SECRET is not set",
                403,
            )
        auth = _CsrfAuth(secret=secret)

        # Skip requests with a valid Bearer token (API clients)
        headers = getattr(request, "headers", {})
        auth_header = ""
        if isinstance(headers, dict):
            auth_header = headers.get("authorization", headers.get("Authorization", ""))
        elif hasattr(headers, "get"):
            auth_header = headers.get("authorization", "")

        # The scheme is read with the shared helper, so "bearer" and "BEARER"
        # count like "Bearer" (RFC 9110 s11.1). A value with whitespace around
        # it still does not excuse the request from the form-token check: only
        # "<scheme> <token>" with exactly one space and no padding skips it.
        from tina4_python.auth import bearer_token_from_header
        bearer_token = bearer_token_from_header(auth_header)
        if bearer_token and isinstance(auth_header, str) and auth_header == auth_header[:6] + " " + bearer_token:
            # Only an IDENTITY token marks an API client; a form token in the
            # Bearer slot is not one and does not skip the check (ADR-0079 s1).
            from tina4_python.auth import is_identity_payload
            if is_identity_payload(auth.valid_token(bearer_token)):
                return request, response
            # The TINA4_API_KEY authenticates a client, not a browser: no
            # form token is asked of it either.
            if _csrf_api_key_matches(_CsrfAuth, bearer_token):
                return request, response

        # Reject if token is in query string (security risk — log warning).
        # Read the QUERY STRING only, never request.params: params is
        # route-only (REQ-PARAM-POLLUTION, 3.13.99), so on a parameterized
        # write route (e.g. PUT /api/orders/{id}) it is a non-empty, truthy
        # dict that would short-circuit an `or` fallback and never reach the
        # real query string — silently letting a smuggled ?formToken= past
        # this check on exactly the routes that have route params.
        query = getattr(request, "query", None) or {}
        if isinstance(query, dict) and query.get("formToken"):
            CsrfMiddleware._logger.warning(
                "CSRF token found in query string — rejected for security. "
                "Use POST body or X-Form-Token header instead."
            )
            return request, response.error(
                "CSRF_INVALID",
                "Form token must not be sent in the URL query string",
                403,
            )

        # Extract token: body first, then header
        token = None
        body = getattr(request, "body", None) or {}
        if isinstance(body, dict):
            token = body.get("formToken")

        if not token:
            if isinstance(headers, dict):
                token = headers.get("x-form-token", headers.get("X-Form-Token", ""))
            elif hasattr(headers, "get"):
                token = headers.get("x-form-token", "")

        if not token:
            return request, response.error(
                "CSRF_INVALID",
                "Invalid or missing form token",
                403,
            )

        # Validate the token signature / expiry
        if not auth.valid_token(token):
            return request, response.error(
                "CSRF_INVALID",
                "Invalid or missing form token",
                403,
            )

        payload = auth.get_payload(token) or {}

        # Enforce the form-token TYPE — a valid signature is not enough: a
        # non-form JWT (e.g. an auth/session token) must never be accepted in
        # the formToken slot.
        if payload.get("type") != "form":
            return request, response.error(
                "CSRF_INVALID",
                "Invalid or missing form token",
                403,
            )

        # The token's binding, fail closed: see _csrf_binding_holds.
        if not _csrf_binding_holds(payload, request, secret):
            return request, response.error(
                "CSRF_INVALID",
                "Invalid or missing form token",
                403,
            )

        return request, response


def _csrf_api_key_matches(auth_cls, token) -> bool:
    """Whether ``token`` is the configured TINA4_API_KEY. Never raises."""
    try:
        return bool(auth_cls.validate_api_key(token))
    except (TypeError, ValueError):
        return False


def _csrf_binding_holds(payload, request, secret) -> bool:
    """Whether a form token's binding admits this request.

    A token rendered for a visitor with no session is bound to the signed
    tina4_csrf cookie (ADR-0119): it passes only with a cookie the server signed
    whose value matches the token's binding. Any session_id claim must also hold
    (see _csrf_session_binding_holds).
    """
    from tina4_python.core import csrf_cookie
    if csrf_cookie.BINDING_CLAIM in payload:
        cookies = getattr(request, "cookies", None) or {}
        if not csrf_cookie.binding_holds(payload.get(csrf_cookie.BINDING_CLAIM),
                                         cookies.get(csrf_cookie.COOKIE_NAME), secret):
            return False
        if not payload.get("session_id"):
            return True
    return _csrf_session_binding_holds(payload.get("session_id"),
                                       _csrf_current_session_id(request))


def _csrf_current_session_id(request):
    """The id of the session this request carries, or None when none resolves.

    Read through the Session's own ``session_id`` accessor, the one
    form_token() binds with. Never ``session.get("session_id")``: that is a
    DATA key nothing sets, so it could only ever stand in for the real id.
    """
    session = getattr(request, "session", None)
    session_id = getattr(session, "session_id", None) if session is not None else None
    return session_id or None


def _csrf_session_binding_holds(token_session_id, current_session_id) -> bool:
    """Whether a form token's session binding admits this request.

    A bound token (a non-empty ``session_id`` claim) passes only on the session
    it was rendered for: a different session, or none that resolves, is refused.

    An unbound token passes only when the request carries no session at all.
    Every dispatched request has a session before a template renders, and
    form_token() binds to it (keeping a fresh session alive), so the normal form
    flow never produces an unbound token. One comes only from a render outside
    any request or a hand-minted ``get_token({"type": "form"})``, and accepting
    it on a request that has a session would let one visitor's token be
    replayed against any other. With no session (the session layer is down and
    degraded, ADR-0021) form_token() itself renders unbound tokens, so forms keep
    working, and there is no session-borne credential to forge.
    """
    if not token_session_id:
        return current_session_id is None
    return current_session_id is not None and token_session_id == current_session_id


def attach_csrf_from_env() -> bool:
    """Auto-attach ``CsrfMiddleware`` when ``TINA4_CSRF`` is enabled in the env.

    CSRF is OFF by default: with ``TINA4_CSRF`` unset the middleware is never
    attached, so a default app has no CSRF gate. Setting ``TINA4_CSRF`` to a
    truthy value (``true``/``1``/``yes``/``on``, case-insensitive) attaches it
    globally at boot so every state-changing route is gated — the env flag is
    the switch, no code change needed. Idempotent (``Middleware.use`` de-dupes).
    Returns True when the middleware is now attached.

    The framework calls this once during ``server.run``/``server.start``; a
    ``false``/``0``/``no`` value still lets an explicit ``Router.use`` opt-in be
    disabled at runtime by the kill switch in ``before_csrf``.
    """
    value = os.environ.get("TINA4_CSRF", "").strip().lower()
    if value in ("true", "1", "yes", "on"):
        Middleware.use(CsrfMiddleware)
        return True
    return False


def attach_security_headers() -> bool:
    """Register ``SecurityHeadersMiddleware`` in the default chain (secure-by-default).

    Unlike CSRF (opt-in via ``TINA4_CSRF``) this is UNCONDITIONAL: a default Tina4
    app ships the security headers with no opt-in — the SECHDR-DEC-01 posture that
    closes the SECHDR-OFF-BY-DEFAULT gap (the middleware existed with good defaults
    but was never registered). Idempotent (``Middleware.use`` de-dupes). The
    framework calls this once during ``server.run``/``server.start``. Returns True
    (always attached).
    """
    Middleware.use(SecurityHeadersMiddleware)
    return True


class RequestLoggerMiddleware:
    """Request logger — stamps start time before the handler and logs elapsed time after.

    Mirrors the PHP, Ruby and Node.js RequestLogger classes.

    v3.13.14: routes through the Tina4 ``Log`` class (was stdlib
    ``logging.getLogger``, whose ``info()`` is silently dropped by an
    unconfigured root logger — so these lines never reached stdout).
    The dev server also logs every request globally (see
    ``server._finalize_response``); this middleware remains for callers
    that want per-route request logging.
    """

    _start_times: dict = {}
    _lock = threading.Lock()

    @staticmethod
    def before_log(request, response):
        """Record the request start time."""
        key = id(request)
        with RequestLoggerMiddleware._lock:
            RequestLoggerMiddleware._start_times[key] = time.monotonic()
        return request, response

    @staticmethod
    def after_log(request, response):
        """Log the request method, path, status code, and elapsed time."""
        key = id(request)
        with RequestLoggerMiddleware._lock:
            start = RequestLoggerMiddleware._start_times.pop(key, None)
        elapsed_ms = round((time.monotonic() - start) * 1000, 3) if start is not None else 0.0
        method = getattr(request, "method", "?")
        # Log the path only. request.url carries the query string, which can hold
        # OAuth codes, reset tokens and API keys passed as query parameters.
        path = getattr(request, "path", None) or "/"
        status = getattr(response, "status_code", None) or getattr(response, "status", 0)
        from tina4_python.debug import Log
        Log.info(f"{method} {path} -> {status} ({elapsed_ms}ms)")
        return None
