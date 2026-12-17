# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 rate limiting - one token bucket per canonical client IP (ADR-0049).
"""
Rate limiting, as ADR-0049 settles it (amended 2026-12-08: OFF by default).

The policy is read once, at startup:

    TINA4_RATE_LIMIT      off when unset, empty, 0, false, off or no; true, on
                          or yes turn it on at 240 per window; a positive whole
                          number turns it on at that limit.
    TINA4_RATE_WINDOW     seconds, a decimal greater than zero (default 60).
                          Checked even while limiting is off.
    TINA4_RATE_LIMIT_URL  memory:// (default, one process) or
                          redis://[[user]:password@]host[:port][/db][?prefix=name]
                          (valkey:// too) to share one quota between workers.
    TINA4_TRUSTED_PROXIES validated here too, since it decides the client key.

A value that cannot work stops startup (``RateLimitConfigError``) naming the
setting. Limiting on with memory:// and more than one worker stops startup too:
the quota would silently be multiplied by the worker count.

The bucket: capacity = limit, refill = limit/window tokens a second on a
monotonic clock, one token per request; a refused request takes no token. The
shared provider runs one Lua script (the same bytes in all four frameworks,
from rate_limit_contract.json) so the consume is atomic across workers.

Health and readiness probes and a valid CORS preflight are never counted. A
provider outage lets requests through, logs a bounded error and reports the
limiter degraded until the provider answers again; it never falls back to
process memory.
"""
import json
import os
import threading
import time

# The public names stay importable from here.
from tina4_python.core.rate_limit_config import (  # noqa: F401
    DEFAULT_LIMIT, DEFAULT_PREFIX, DEFAULT_URL, DEFAULT_WINDOW, OFF_VALUES, ON_VALUES,
    SAFE_INTEGER_MAX, ProviderUrl, RateLimitConfigError, RateLimitPolicy, effective_workers,
    parse_policy, parse_url, redact_url, validate_topology,
)
from tina4_python.core.rate_limit_redis import REDIS_SCRIPT, RedisStore, build_store  # noqa: F401
from tina4_python.core.rate_limit_store import (  # noqa: F401
    MemoryStore, ProviderUnavailable, RateLimitDecision, bucket_step,
)

UNKNOWN_KEY = "ip:unknown"

#: Settings already logged, so each is logged once per process.
_WARNED: set = set()


def _log(level: str, message: str) -> None:
    try:
        from tina4_python.debug import Log
        getattr(Log, level)(message)
    except Exception:  # pragma: no cover - logging must never break a request
        import logging
        getattr(logging.getLogger("tina4"), level if level != "warning" else "warning")(message)


def _log_once(key, message: str, level: str = "warning") -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    _log(level, message)


class RateLimitCoordinator:
    """The one owner of the global policy's buckets in this process."""

    #: Seconds between two outage diagnostics, so an outage cannot flood the log.
    OUTAGE_LOG_INTERVAL = 60.0

    def __init__(self, policy: RateLimitPolicy, store=None):
        self.policy = policy
        self.store = store if store is not None else build_store(policy.url)
        self.degraded = False
        self._next_outage_log = 0.0
        self._lock = threading.Lock()

    def consume(self, key: str, limit=None, window=None) -> RateLimitDecision | None:
        """Take one token for ``key``. None means the provider is down: let it through."""
        try:
            decision = self.store.consume(key, limit or self.policy.limit, window or self.policy.window)
        except ProviderUnavailable as exc:
            self._outage(exc)
            return None
        if self.degraded:
            with self._lock:
                self.degraded = False
            _log("info", "Rate-limit provider answered again; limiting resumed.")
        return decision

    def _outage(self, exc) -> None:
        now = time.monotonic()
        with self._lock:
            self.degraded = True
            if now < self._next_outage_log:
                return
            self._next_outage_log = now + self.OUTAGE_LOG_INTERVAL
        _log("error", f"Rate-limit provider {redact_url(self.policy.url)} is unavailable "
                      f"({exc}); requests are allowed until it answers.")

    def close(self) -> None:
        self.store.close()


_policy: RateLimitPolicy | None = None
_coordinator: RateLimitCoordinator | None = None
_coordinator_lock = threading.Lock()


def load_policy() -> RateLimitPolicy:
    """Read and check the policy once, at startup. Raises ``RateLimitConfigError``.

    With limiting on this also checks the topology and that a shared provider
    answers, so a deployment that cannot hold its quota never starts.
    """
    global _policy, _coordinator
    policy = parse_policy()
    validate_topology(policy.enabled, policy.url, effective_workers())
    coordinator = RateLimitCoordinator(policy)
    if policy.enabled:
        try:
            coordinator.store.ping()
        except ProviderUnavailable as exc:
            coordinator.close()
            raise RateLimitConfigError(
                f"TINA4_RATE_LIMIT_URL={redact_url(policy.url)!r} is unreachable ({exc}). Start the "
                "provider, fix the URL, or use memory:// with one worker."
            ) from None
    with _coordinator_lock:
        old, _coordinator, _policy = _coordinator, coordinator, policy
    if old is not None:
        old.close()
    if policy.enabled and parse_url(policy.url).scheme != "memory":
        # A shared provider is an ACTIVATED dependency, so it gates readiness
        # (ADR-0046 decision D). The check reads the degraded flag only: no
        # network call, so it can never be the slow part of a probe.
        from tina4_python.core.health import Readiness
        Readiness._register_framework("rate_limit", _readiness_check)
    if policy.off:
        _log_once(("TINA4_RATE_LIMIT", "off"),
                  f"TINA4_RATE_LIMIT={os.environ.get('TINA4_RATE_LIMIT', '')}: rate limiting disabled.")
    elif policy.enabled:
        _log_once(("policy", policy), (
            f"Rate limiting on: {policy.limit} per {policy.window}s, store "
            f"{parse_url(policy.url).scheme}, {len(_trusted_entries())} trusted proxy entries, "
            f"{effective_workers()} worker(s)."), level="info")
    return policy


def _trusted_entries() -> tuple:
    from tina4_python.core.request import trusted_proxy_networks
    return trusted_proxy_networks()


def current_policy() -> RateLimitPolicy:
    """The policy read at startup. Before anything has started (a script, or a
    test that calls the dispatcher directly) it is read from the environment
    each time, without being kept."""
    return _policy if _policy is not None else parse_policy()


def coordinator() -> RateLimitCoordinator:
    """The process's one coordinator, built from the current policy on first use."""
    global _coordinator
    with _coordinator_lock:
        if _coordinator is None:
            _coordinator = RateLimitCoordinator(current_policy())
        return _coordinator


def _readiness_check() -> bool:
    """The framework ``rate_limit`` readiness check: ready unless degraded."""
    return not is_degraded()


def is_degraded() -> bool:
    """True while the shared provider is unreachable (a readiness signal)."""
    return _coordinator is not None and _coordinator.degraded


def reset_policy() -> None:
    """Forget the loaded policy, its buckets and the logged-once ledger (for tests)."""
    global _policy, _coordinator
    with _coordinator_lock:
        old, _coordinator, _policy = _coordinator, None, None
    if old is not None:
        old.close()
    _WARNED.clear()


def is_probe(request) -> bool:
    """A health or readiness probe, which is never counted. Exact paths only."""
    path = (getattr(request, "path", "") or "").rstrip("/") or "/"
    return path in current_policy().probe_paths


def client_key(request) -> str:
    """The bucket key: ``ip:<canonical client address>``."""
    ip = getattr(request, "ip", "") or ""
    return f"ip:{ip}" if ip else UNKNOWN_KEY


# ── the wire ────────────────────────────────────────────────────────────


def denied_body(decision: RateLimitDecision) -> bytes:
    return json.dumps({"error": "Too Many Requests", "status": 429,
                       "retry_after": decision.retry_after}, separators=(",", ":")).encode()


def apply_headers(response, decision: RateLimitDecision) -> None:
    """The framework-owned rate fields, replacing anything a route set."""
    response.header("X-RateLimit-Limit", str(decision.limit))
    response.header("X-RateLimit-Remaining", str(decision.remaining))
    response.header("X-RateLimit-Reset", str(decision.reset))


def write_denied(response, decision: RateLimitDecision, head: bool = False) -> None:
    """Turn ``response`` into the canonical 429 (rate_limit_contract.json wire.denied)."""
    response.status(429)
    response.content = b"" if head else denied_body(decision)
    response.content_type = "application/json"
    response.header("Content-Type", "application/json")
    response.header("Cache-Control", "no-store")
    response.header("Retry-After", str(decision.retry_after))
    apply_headers(response, decision)


_DECISION_ATTR = "_tina4_rate_decision"


def decide(request):
    """The global policy's decision for this request, consumed at most once.

    The dispatcher's stage and any registered RateLimiterMiddleware share the
    one coordinator, and a second call for the same request returns the first
    answer instead of taking a second token. None: not limited (off, a probe,
    or the provider is down).
    """
    if hasattr(request, _DECISION_ATTR):
        return getattr(request, _DECISION_ATTR)
    decision = None
    if not current_policy().off and not is_probe(request):
        decision = coordinator().consume(client_key(request))
    try:
        setattr(request, _DECISION_ATTR, decision)
    except AttributeError:  # pragma: no cover - a request type with __slots__
        pass
    return decision


# RateLimiter uses this module's coordinator, so it is imported last.
from tina4_python.core.rate_limit_middleware import RateLimiter  # noqa: E402, F401
