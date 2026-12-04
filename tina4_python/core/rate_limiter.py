# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 RateLimiter — sliding window per-IP rate limiter.
"""
In-memory sliding window rate limiter.

Thread-safe. Bounded: at most ``RateLimiter.MAX_TRACKED`` client addresses are
held, and addresses whose window has passed are dropped.

Reads its numbers from the environment:
    TINA4_RATE_LIMIT  — max requests per window (default: 100). Setting it
                        switches the server's limiter on; ``off``, ``false`` or
                        ``0`` switches every limiter that reads it off.
    TINA4_RATE_WINDOW — window duration in seconds (default: 60)

Any other value that is not a positive whole number is logged once and the
default is used instead: a typing mistake never refuses every request and never
switches limiting off. The client address is ``request.ip``, which honours
forwarding headers only from ``TINA4_TRUSTED_PROXIES`` - list your proxy there,
or every client behind it shares one limit. Counts are per process: under
``uvicorn --workers N`` each worker counts on its own, so the effective limit is
the limit times the number of workers.
"""
import os
import time
import threading

DEFAULT_LIMIT = 100
DEFAULT_WINDOW = 60
OFF_VALUES = ("off", "false", "0")
#: Whether the server's limiter runs when TINA4_RATE_LIMIT is not set at all.
ON_BY_DEFAULT = False

#: (setting, value) pairs already logged, so each is logged once per process.
_WARNED: set = set()


def _log_once(key: tuple, message: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    try:
        from tina4_python.debug import Log
        Log.warning(message)
    except Exception:  # pragma: no cover - logging must never break a request
        import logging
        logging.getLogger("tina4").warning(message)


def _positive_int(name: str, raw: str, default: int, log: bool = True) -> int:
    value = raw.strip()
    if value == "":
        return default
    if value.isascii() and value.isdigit() and int(value) > 0:
        return int(value)
    if log:
        _log_once((name, raw), f"{name}={raw!r} is not a positive whole number; using the default of {default}.")
    return default


def read_settings(log: bool = True) -> tuple[str, int, int]:
    """(switch, limit, window) from TINA4_RATE_LIMIT and TINA4_RATE_WINDOW.

    ``switch`` is ``"on"`` (set to anything but an off value), ``"off"`` (set to
    ``off``, ``false`` or ``0``) or ``"unset"`` (absent or empty). ``log=False``
    reads quietly: the server's limiter is built at import, and a CLI command
    that prints JSON must not get a log line on its stdout.
    """
    raw_limit = os.environ.get("TINA4_RATE_LIMIT", "")
    raw_window = os.environ.get("TINA4_RATE_WINDOW", "")
    value = raw_limit.strip()
    if value == "":
        switch, limit = "unset", DEFAULT_LIMIT
    elif value.lower() in OFF_VALUES:
        if log:
            _log_once(("TINA4_RATE_LIMIT", "off"), f"TINA4_RATE_LIMIT={raw_limit}: rate limiting disabled.")
        switch, limit = "off", DEFAULT_LIMIT
    else:
        switch, limit = "on", _positive_int("TINA4_RATE_LIMIT", raw_limit, DEFAULT_LIMIT, log)
    return switch, limit, _positive_int("TINA4_RATE_WINDOW", raw_window, DEFAULT_WINDOW, log)


class RateLimiter:
    """Sliding window rate limiter — per-IP, in-memory.

    Thread-safe and bounded: holds at most ``MAX_TRACKED`` addresses, sweeps
    addresses whose window has passed, and when full drops the address seen
    longest ago.
    """

    MAX_TRACKED = 10_000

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
        limiter = RateLimiter._shared()
        limiter.configure_from_env()
        if limiter.switched_off:
            return request, response
        return limiter.apply(request, response)

    def __init__(self, limit: int | None = None, window: int | None = None):
        """Numbers given here are used as they are; the ones left out come from the environment."""
        self._env_snapshot: tuple = ()
        self._fixed = (limit, window)
        self.enabled = ON_BY_DEFAULT
        self.switched_off = False
        # Numbers are available at once; a bad value is logged on first use
        # (configure_from_env), not when the module is imported.
        self._apply(read_settings(log=False))
        self._requests: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._last_cleanup = time.monotonic()

    def configure_from_env(self) -> None:
        """Re-read limit and window from the environment if they changed.

        The shared limiter is built when the module is imported, but ``.env``
        is loaded AFTER that. Snapshotting at construction meant an app that
        set TINA4_RATE_LIMIT in ``.env`` kept the 100/60 defaults - the
        documented setting silently did nothing. Cheap: two env reads and a
        tuple compare, and it only assigns when something actually changed.
        """
        raw = (
            os.environ.get("TINA4_RATE_LIMIT", ""),
            os.environ.get("TINA4_RATE_WINDOW", ""),
        )
        if raw == self._env_snapshot:
            return
        self._apply(read_settings())
        self._env_snapshot = raw

    def _apply(self, settings: tuple[str, int, int]) -> None:
        switch, limit, window = settings
        # ``enabled``: the server's own limiter runs. ``switched_off``: the
        # operator turned limiting off, so a registered limiter stands down too.
        self.enabled = switch == "on" or (switch == "unset" and ON_BY_DEFAULT)
        self.switched_off = switch == "off"
        fixed_limit, fixed_window = self._fixed
        self.limit = fixed_limit if fixed_limit is not None else limit
        self.window = fixed_window if fixed_window is not None else window

    def check(self, ip: str) -> tuple[bool, dict]:
        """Check if request is allowed.

        Returns (allowed, info) where info has remaining/limit/reset fields.
        """
        now = time.monotonic()

        with self._lock:
            # Sweep addresses whose window has passed - at least once a window,
            # and never less often than once a minute.
            if now - self._last_cleanup > min(self.window, 60):
                self._cleanup(now)
                self._last_cleanup = now

            # Re-inserted on every request, so the dict stays in last-seen order
            # and the address seen longest ago is first when the table is full.
            cutoff = now - self.window
            timestamps = [t for t in self._requests.pop(ip, ()) if t > cutoff]
            if len(self._requests) >= self.MAX_TRACKED:
                self._cleanup(now)
                while len(self._requests) >= self.MAX_TRACKED:
                    del self._requests[next(iter(self._requests))]
            self._requests[ip] = timestamps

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

        Checks the IP, sets headers, and returns 429 if over limit.
        Returns (request, response).
        """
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
