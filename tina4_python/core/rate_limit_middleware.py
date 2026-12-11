# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""``RateLimiter``: the global policy as middleware and service API, or a
route's own limit when given numbers (ADR-0049)."""
import math
import threading

from tina4_python.core import rate_limiter as _rl
from tina4_python.core.rate_limit_config import SAFE_INTEGER_MAX, RateLimitConfigError, parse_policy
from tina4_python.core.rate_limit_store import MemoryStore, RateLimitDecision

UNKNOWN_KEY = "ip:unknown"


def _route_limit(limit, window) -> tuple:
    """A route limiter's own numbers, the missing one taken from the policy."""
    policy = _rl.current_policy()
    limit = policy.limit if limit is None else limit
    window = policy.window if window is None else window
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= SAFE_INTEGER_MAX:
        raise RateLimitConfigError(f"RateLimiter limit={limit!r} is not a positive whole number.")
    if isinstance(window, bool) or not isinstance(window, (int, float)) \
            or not math.isfinite(window) or window <= 0:
        raise RateLimitConfigError(f"RateLimiter window={window!r} is not a number of seconds above zero.")
    return limit, window


class RateLimiter:
    """Rate-limit middleware and service API.

    ``RateLimiter()`` (no numbers) is the global policy: it delegates to the
    process's one coordinator, so registering it on a route never adds a second
    quota. ``RateLimiter(limit, window)`` is a route's own limit: the same
    bucket algorithm with its own buckets, keyed by the same canonical client
    address. Both stand down when TINA4_RATE_LIMIT is switched off.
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
        """Class-based middleware entry point - enforces the global policy."""
        return RateLimiter._shared().apply(request, response)

    def __init__(self, limit: int | None = None, window: float | None = None):
        """Numbers given here make a route's own limit; none means the global
        policy. Raises ``RateLimitConfigError`` for a number that cannot work."""
        self._global = limit is None and window is None
        if self._global:
            parse_policy()  # an invalid environment is refused here too
        else:
            limit, window = _route_limit(limit, window)
            self._store = MemoryStore()
        self._fixed = (limit, window)

    @property
    def limit(self) -> int:
        return _rl.current_policy().limit if self._global else self._fixed[0]

    @property
    def window(self):
        return _rl.current_policy().window if self._global else self._fixed[1]

    def check(self, ip: str) -> tuple[bool, dict]:
        """Take one token for ``ip``. Returns ``(allowed, info)``; info has
        limit/remaining/reset (absolute Unix seconds)/retry_after/window."""
        key = f"ip:{ip}" if ip else UNKNOWN_KEY
        if self._global:
            decision = _rl.coordinator().consume(key)
            if decision is None:
                return True, {}
        else:
            decision = self._store.consume(key, self._fixed[0], self._fixed[1])
        return decision.allowed, {**decision._asdict(), "window": self.window}

    def apply(self, request, response):
        """Count the request and, when it is over the limit, answer the canonical 429.

        Health and readiness probes pass untouched. Returns (request, response).
        """
        if _rl.current_policy().off or _rl.is_probe(request):
            return request, response
        if self._global:
            decision = _rl.decide(request)
        else:
            decision = self._store.consume(_rl.client_key(request), self._fixed[0], self._fixed[1])
        if decision is None:
            return request, response
        if decision.allowed:
            _rl.apply_headers(response, decision)
        else:
            _rl.write_denied(response, decision, str(getattr(request, "method", "")).upper() == "HEAD")
        return request, response

    def reset(self):
        """Clear every bucket this limiter holds."""
        if self._global:
            _rl.coordinator().store.reset()
        else:
            self._store.reset()

    def apply_headers(self, response, info: dict):
        """Add the rate-limit headers from a ``check()`` info dict."""
        if info:
            _rl.apply_headers(response, RateLimitDecision(
                info.get("allowed", True), info["limit"], info["remaining"], info["reset"],
                info.get("retry_after", 0)))
        return response
