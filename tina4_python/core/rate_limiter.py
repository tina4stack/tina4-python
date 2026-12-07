# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 RateLimiter — sliding window per-IP rate limiter.
"""
In-memory sliding window rate limiter.

Thread-safe. Addresses whose window has passed are swept once a window, so the
table holds only the addresses active in the current window.

The server's limiter reads its policy once, at startup:
    TINA4_RATE_LIMIT  — max requests per window. Setting it switches the
                        limiter on (default 100 when the limiter is used without
                        it). ``false``, ``0``, ``no`` or ``off`` switches every
                        limiter that reads it off, and that is logged once.
    TINA4_RATE_WINDOW — window duration in seconds (default: 60)

Any other value that is not a positive whole number stops startup with a
message naming the setting (``RateLimitConfigError``).

Health and readiness probes (``TINA4_HEALTH_PATH`` or ``/__health``,
``/health``, ``TINA4_READINESS_PATH`` or ``/__ready``, ``/ready``) are never
counted. The client address is ``request.ip``, which honours forwarding headers
only from ``TINA4_TRUSTED_PROXIES``.

Known limitation until Feature 35 (ADR-0049): counts are kept per process.
"""
import os
import time
import threading
from typing import NamedTuple

DEFAULT_LIMIT = 100
DEFAULT_WINDOW = 60
#: The values that switch limiting off, as for every Tina4 opt-out (ADR-0101).
OFF_VALUES = ("false", "0", "no", "off")

#: Settings already logged, so each is logged once per process.
_WARNED: set = set()


class RateLimitConfigError(ValueError):
    """TINA4_RATE_LIMIT or TINA4_RATE_WINDOW holds a value that cannot work."""


class RateLimitPolicy(NamedTuple):
    #: The server's limiter runs (TINA4_RATE_LIMIT is set and not an off value).
    enabled: bool
    #: The operator switched limiting off, so a registered limiter stands down too.
    off: bool
    limit: int
    window: int
    #: Health and readiness paths, never counted.
    probe_paths: frozenset


def _log_once(key, message: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    try:
        from tina4_python.debug import Log
        Log.warning(message)
    except Exception:  # pragma: no cover - logging must never break a request
        import logging
        logging.getLogger("tina4").warning(message)


def _positive_int(name: str, raw: str, what: str) -> int:
    value = raw.strip()
    if value.isascii() and value.isdigit() and int(value) > 0:
        return int(value)
    raise RateLimitConfigError(
        f"{name}={raw!r} is not valid: set it to a positive whole number of {what}"
        + (", or to off to switch rate limiting off." if name == "TINA4_RATE_LIMIT" else ".")
    )


def _probe_paths(environ) -> frozenset:
    health = environ.get("TINA4_HEALTH_PATH", "").strip() or "/__health"
    ready = environ.get("TINA4_READINESS_PATH", "").strip() or "/__ready"
    return frozenset(p.rstrip("/") or "/" for p in (health, "/__health", "/health", ready, "/__ready", "/ready"))


def parse_policy(environ=None) -> RateLimitPolicy:
    """Read the policy from the environment. Raises ``RateLimitConfigError``."""
    environ = os.environ if environ is None else environ
    raw_limit = environ.get("TINA4_RATE_LIMIT", "")
    raw_window = environ.get("TINA4_RATE_WINDOW", "")
    value = raw_limit.strip()
    off = value.lower() in OFF_VALUES
    limit = DEFAULT_LIMIT if off or value == "" else _positive_int("TINA4_RATE_LIMIT", raw_limit, "requests per window")
    window = DEFAULT_WINDOW if raw_window.strip() == "" else _positive_int("TINA4_RATE_WINDOW", raw_window, "seconds")
    return RateLimitPolicy(value != "" and not off, off, limit, window, _probe_paths(environ))


_policy: RateLimitPolicy | None = None


def load_policy() -> RateLimitPolicy:
    """Read the policy once, at startup. Raises ``RateLimitConfigError``."""
    global _policy
    _policy = parse_policy()
    if _policy.off:
        _log_once(("TINA4_RATE_LIMIT", "off"),
                  f"TINA4_RATE_LIMIT={os.environ.get('TINA4_RATE_LIMIT', '')}: rate limiting disabled.")
    return _policy


def current_policy() -> RateLimitPolicy:
    """The policy read at startup. Before anything has started (a script, or a
    test that calls the dispatcher directly) it is read from the environment
    each time, without being kept."""
    return _policy if _policy is not None else parse_policy()


def reset_policy() -> None:
    """Forget the loaded policy and the logged-once ledger (for tests)."""
    global _policy
    _policy = None
    _WARNED.clear()


def is_probe(request) -> bool:
    """A health or readiness probe, which is never counted."""
    path = (getattr(request, "path", "") or "").rstrip("/") or "/"
    return path in current_policy().probe_paths


class RateLimiter:
    """Sliding window rate limiter — per-IP, in-memory.

    Thread-safe. Addresses whose window has passed are swept once a window.
    """

    _shared_instance = None
    _shared_lock = threading.Lock()

    @classmethod
    def _shared(cls) -> "RateLimiter":
        with cls._shared_lock:
            if cls._shared_instance is None:
                cls._shared_instance = cls()
            return cls._shared_instance

    @staticmethod
    def before_rate_limit(request, response):
        """Class-based middleware entry point — enforces the shared rate limit."""
        if current_policy().off:
            return request, response
        return RateLimiter._shared().apply(request, response)

    def __init__(self, limit: int | None = None, window: int | None = None):
        """Numbers given here are used as they are; the ones left out are read
        from the environment now. Raises ``RateLimitConfigError``."""
        policy = parse_policy() if limit is None or window is None else None
        self.limit = limit if limit is not None else policy.limit
        self.window = window if window is not None else policy.window
        self._requests: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._last_cleanup = time.monotonic()

    def configure_from_env(self) -> None:
        """Re-read limit and window from the environment. Raises ``RateLimitConfigError``."""
        policy = parse_policy()
        self.limit, self.window = policy.limit, policy.window

    def check(self, ip: str) -> tuple[bool, dict]:
        """Check if request is allowed.

        Returns (allowed, info) where info has remaining/limit/reset fields.
        """
        now = time.monotonic()

        with self._lock:
            # Sweep addresses whose window has passed, once a window.
            if now - self._last_cleanup >= self.window:
                self._cleanup(now)
                self._last_cleanup = now

            if ip not in self._requests:
                self._requests[ip] = []

            # Remove expired timestamps
            cutoff = now - self.window
            timestamps = self._requests[ip]
            self._requests[ip] = [t for t in timestamps if t > cutoff]
            timestamps = self._requests[ip]

            remaining = max(0, self.limit - len(timestamps))
            reset = int(self.window - (now - timestamps[0])) if timestamps else self.window

            if len(timestamps) >= self.limit:
                return False, {
                    "limit": self.limit,
                    "remaining": 0,
                    "reset": reset,
                    "window": self.window,
                }

            timestamps.append(now)
            return True, {
                "limit": self.limit,
                "remaining": remaining - 1,
                "reset": self.window,
                "window": self.window,
            }

    def _cleanup(self, now: float):
        """Remove IPs with no recent requests."""
        cutoff = now - self.window
        expired = [ip for ip, ts in self._requests.items() if not ts or ts[-1] <= cutoff]
        for ip in expired:
            del self._requests[ip]

    def apply(self, request, response):
        """Apply rate limiting to a request/response pair.

        Checks the IP, sets headers, and returns 429 if over limit. Health and
        readiness probes pass untouched. Returns (request, response).
        """
        if is_probe(request):
            return request, response
        ip = getattr(request, "ip", None) or "unknown"
        allowed, info = self.check(ip)
        self.apply_headers(response, info)
        if not allowed:
            retry_after = max(1, int(info.get("reset", self.window)))
            response.header("retry-after", str(retry_after))
            if hasattr(response, "error"):
                response.error("Too Many Requests", f"Rate limit exceeded. Retry in {retry_after}s.", 429)
            else:
                setattr(response, "status_code", 429)
        return request, response

    def reset(self):
        """Clear all tracked request data."""
        with self._lock:
            self._requests.clear()

    def apply_headers(self, response, info: dict):
        """Add rate limit headers to response."""
        response.header("x-ratelimit-limit", str(info["limit"]))
        response.header("x-ratelimit-remaining", str(info["remaining"]))
        response.header("x-ratelimit-reset", str(info["reset"]))
        return response
