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
import math
import os
import re
import socket
import threading
import time
from typing import NamedTuple
from urllib.parse import parse_qs, unquote

DEFAULT_LIMIT = 240
DEFAULT_WINDOW = 60
DEFAULT_URL = "memory://"
DEFAULT_PREFIX = "tina4:rl"
SAFE_INTEGER_MAX = 9007199254740991
#: The values that switch limiting off, as for every Tina4 opt-out (ADR-0101).
OFF_VALUES = ("false", "0", "no", "off")
#: The values that switch it on at the default limit.
ON_VALUES = ("true", "on", "yes")
UNKNOWN_KEY = "ip:unknown"

#: The shared provider's atomic consume. Byte-identical in the four frameworks
#: and in plan/v3/fixtures/rate_limit_contract.json (algorithm.redis_script).
REDIS_SCRIPT = "\n".join([
    "local limit = tonumber(ARGV[1])",
    "local window = tonumber(ARGV[2])",
    "local t = redis.call('TIME')",
    "local now = tonumber(t[1]) + tonumber(t[2]) / 1000000",
    "local s = redis.call('HMGET', KEYS[1], 'tokens', 'updated')",
    "local tokens = tonumber(s[1])",
    "local updated = tonumber(s[2])",
    "if tokens == nil or updated == nil then tokens = limit; updated = now end",
    "local elapsed = now - updated",
    "if elapsed < 0 then elapsed = 0 end",
    "tokens = math.min(limit, tokens + elapsed * limit / window)",
    "local allowed = 0",
    "if tokens >= 1 then tokens = tokens - 1; allowed = 1 end",
    "local full_in = (limit - tokens) * window / limit",
    "local retry = 0",
    "if allowed == 0 then retry = math.max(1, math.ceil((1 - tokens) * window / limit)) end",
    "local ttl = math.ceil(full_in * 1000)",
    "if ttl > 0 then",
    "  redis.call('HSET', KEYS[1], 'tokens', string.format('%.17g', tokens), 'updated', string.format('%.17g', now))",
    "  redis.call('PEXPIRE', KEYS[1], ttl)",
    "else",
    "  redis.call('DEL', KEYS[1])",
    "end",
    "return {allowed, math.floor(tokens), math.ceil(now + full_in), retry}",
])

#: Settings already logged, so each is logged once per process.
_WARNED: set = set()


class RateLimitConfigError(ValueError):
    """A rate-limit or trusted-proxy setting holds a value that cannot work."""


class ProviderUnavailable(RuntimeError):
    """The shared provider did not answer."""


class ProviderUrl(NamedTuple):
    scheme: str
    host: str
    port: int
    db: int
    username: str | None
    password: str | None
    prefix: str
    raw: str


class RateLimitPolicy(NamedTuple):
    #: The server's limiter runs for every request.
    enabled: bool
    #: The operator switched limiting off, so a registered limiter stands down too.
    off: bool
    limit: int
    window: float
    url: str
    #: Health and readiness paths, never counted.
    probe_paths: frozenset


class RateLimitDecision(NamedTuple):
    allowed: bool
    limit: int
    remaining: int
    #: Absolute Unix seconds at which the bucket is full again.
    reset: int
    #: Seconds until the next whole token; 0 when allowed, at least 1 when not.
    retry_after: int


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


# ── configuration ───────────────────────────────────────────────────────


def _parse_limit(raw: str) -> tuple[bool, bool, int]:
    """(enabled, off, limit) from TINA4_RATE_LIMIT."""
    value = (raw or "").strip()
    lowered = value.lower()
    if lowered == "" or lowered in OFF_VALUES:
        return False, lowered != "", DEFAULT_LIMIT
    if lowered in ON_VALUES:
        return True, False, DEFAULT_LIMIT
    if value.isascii() and value.isdigit() and 0 < int(value) <= SAFE_INTEGER_MAX:
        return True, False, int(value)
    raise RateLimitConfigError(
        f"TINA4_RATE_LIMIT={raw!r} is not valid: set it to a positive whole number of requests "
        "per window, to true to limit at 240, or to off."
    )


_WINDOW = re.compile(r"[0-9]+(\.[0-9]+)?")


def _parse_window(raw: str):
    value = (raw or "").strip()
    if value == "":
        return DEFAULT_WINDOW
    if value.isascii() and _WINDOW.fullmatch(value):
        number = float(value)
        if math.isfinite(number) and number > 0:
            return int(number) if number.is_integer() else number
    raise RateLimitConfigError(
        f"TINA4_RATE_WINDOW={raw!r} is not valid: set it to a number of seconds greater than "
        "zero, e.g. 60 or 0.5."
    )


def redact_url(raw: str) -> str:
    """The URL with any password replaced by ***, safe for a log line."""
    return re.sub(r"(://[^/@]*?:)[^/@]*@", r"\1***@", raw or "")


def parse_url(raw: str) -> ProviderUrl:
    """Parse TINA4_RATE_LIMIT_URL. Raises ``RateLimitConfigError``."""
    text = (raw or "").strip()
    if text == "" or text == DEFAULT_URL:
        return ProviderUrl("memory", "", 0, 0, None, None, DEFAULT_PREFIX, DEFAULT_URL)

    def fail(reason: str):
        return RateLimitConfigError(
            f"TINA4_RATE_LIMIT_URL={redact_url(text)!r} is not valid: {reason}. Use memory:// for "
            "one process, or redis://[[user]:password@]host[:port][/db][?prefix=name] (valkey:// too)."
        )

    match = re.fullmatch(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?P<rest>.*)", text)
    if not match:
        raise fail("it has no scheme")
    scheme = match.group("scheme").lower()
    if scheme not in ("redis", "valkey"):
        raise fail(f"{scheme}:// is not a rate-limit provider")
    rest = match.group("rest")
    rest, _, query = rest.partition("?")
    authority, _, path = rest.partition("/")
    userinfo, at, hostport = authority.rpartition("@")
    if not at:
        hostport, userinfo = authority, ""
    username = password = None
    if userinfo:
        user, colon, secret = userinfo.partition(":")
        username = unquote(user) or None
        password = unquote(secret) if colon else None
        if not colon:
            # redis://secret@host is the password form many clients accept.
            username, password = None, unquote(user)
    host, port_text = hostport, ""
    if hostport.startswith("["):
        close = hostport.find("]")
        if close == -1:
            raise fail("the host is malformed")
        host, port_text = hostport[1:close], hostport[close + 1:].lstrip(":")
    elif ":" in hostport:
        host, _, port_text = hostport.rpartition(":")
    if not host:
        raise fail("it has no host")
    if port_text and not (port_text.isascii() and port_text.isdigit() and 0 < int(port_text) < 65536):
        raise fail(f"the port {port_text!r} is not a number from 1 to 65535")
    db_text = path.strip("/")
    if db_text and not (db_text.isascii() and db_text.isdigit()):
        raise fail(f"the database {db_text!r} is not a number")
    prefix = DEFAULT_PREFIX
    if query:
        values = parse_qs(query).get("prefix")
        if values and values[0]:
            prefix = values[0]
    return ProviderUrl(scheme, host, int(port_text or 6379), int(db_text or 0),
                       username, password, prefix, text)


def _probe_paths(environ) -> frozenset:
    health = environ.get("TINA4_HEALTH_PATH", "").strip() or "/__health"
    ready = environ.get("TINA4_READINESS_PATH", "").strip() or "/__ready"
    return frozenset(p.rstrip("/") or "/" for p in (health, "/__health", "/health", ready, "/__ready", "/ready"))


def parse_policy(environ=None) -> RateLimitPolicy:
    """Read the policy from the environment. Raises ``RateLimitConfigError``.

    Every setting is checked whether or not limiting is on, so a typo is found
    the day it is written, not the day someone switches the limiter on.
    """
    environ = os.environ if environ is None else environ
    enabled, off, limit = _parse_limit(environ.get("TINA4_RATE_LIMIT", ""))
    window = _parse_window(environ.get("TINA4_RATE_WINDOW", ""))
    url = parse_url(environ.get("TINA4_RATE_LIMIT_URL", ""))
    from tina4_python.core.request import TrustedProxyConfigError, parse_trusted_proxies
    try:
        parse_trusted_proxies(environ.get("TINA4_TRUSTED_PROXIES", ""))
    except TrustedProxyConfigError as exc:
        raise RateLimitConfigError(str(exc)) from None
    return RateLimitPolicy(enabled, off, limit, window, url.raw, _probe_paths(environ))


def effective_workers(environ=None) -> int:
    """How many serving processes share this policy.

    Tina4's own Python server is one process; an external server that runs
    several (uvicorn/gunicorn/hypercorn --workers) declares it in
    WEB_CONCURRENCY, the convention those servers read.
    """
    environ = os.environ if environ is None else environ
    raw = (environ.get("WEB_CONCURRENCY", "") or "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() and int(raw) > 0 else 1


def validate_topology(enabled: bool, url: str, workers: int) -> None:
    """Limiting on with memory:// and several workers stops startup (ADR-0049)."""
    if enabled and parse_url(url).scheme == "memory" and workers > 1:
        raise RateLimitConfigError(
            f"TINA4_RATE_LIMIT_URL=memory:// cannot hold one quota across {workers} workers: each "
            "would count on its own and multiply the limit. Set TINA4_RATE_LIMIT_URL to a shared "
            "redis:// (or valkey://) URL, run one worker, or switch TINA4_RATE_LIMIT off."
        )


# ── the bucket ──────────────────────────────────────────────────────────


def bucket_step(state, limit, window, mono_now: float, epoch_now: float):
    """One consume on one bucket: ``(new_state, RateLimitDecision)``.

    ``state`` is ``(tokens, updated)`` or None for a full bucket. The clocks
    are arguments: the coordinator passes the real ones, the contract replays
    its recorded ones. The operation order is the contract's, so the four
    frameworks round identically.
    """
    if state is None:
        tokens, updated = float(limit), mono_now
    else:
        tokens, updated = state
    elapsed = mono_now - updated
    if elapsed < 0:
        elapsed = 0.0
    tokens = min(float(limit), tokens + elapsed * limit / window)
    allowed = tokens >= 1
    if allowed:
        tokens = tokens - 1
    full_in = (limit - tokens) * window / limit
    retry = 0 if allowed else max(1, math.ceil((1 - tokens) * window / limit))
    decision = RateLimitDecision(allowed, int(limit), math.floor(tokens),
                                 math.ceil(epoch_now + full_in), retry)
    return (tokens, mono_now), decision


class MemoryStore:
    """One process's buckets. Thread-safe; O(1) per key; idle keys are swept."""

    scheme = "memory"

    def __init__(self):
        self._buckets: dict[str, tuple[float, float, float]] = {}
        self._lock = threading.Lock()
        self._next_sweep = 0.0

    def consume(self, key: str, limit, window, mono_now: float | None = None,
                epoch_now: float | None = None) -> RateLimitDecision:
        mono_now = time.monotonic() if mono_now is None else mono_now
        epoch_now = time.time() if epoch_now is None else epoch_now
        with self._lock:
            if mono_now >= self._next_sweep:
                self._sweep(mono_now)
                self._next_sweep = mono_now + float(window)
            held = self._buckets.get(key)
            state, decision = bucket_step(held[:2] if held else None, limit, window, mono_now, epoch_now)
            full_at = state[1] + (limit - state[0]) * window / limit
            self._buckets[key] = (state[0], state[1], full_at)
            return decision

    def _sweep(self, mono_now: float) -> None:
        """Drop every bucket that has refilled: a full bucket carries no state."""
        for key in [k for k, (_, _, full_at) in self._buckets.items() if full_at <= mono_now]:
            del self._buckets[key]

    def reset(self, key: str | None = None) -> bool:
        with self._lock:
            if key is None:
                had = bool(self._buckets)
                self._buckets.clear()
                return had
            return self._buckets.pop(key, None) is not None

    def size(self) -> int:
        with self._lock:
            return len(self._buckets)

    def ping(self) -> None:
        return None

    def close(self) -> None:
        self.reset()


class RedisStore:
    """The shared provider: one atomic script over raw RESP, no client library."""

    scheme = "redis"

    def __init__(self, url: ProviderUrl, timeout: float = 2.0):
        self.url = url
        self._timeout = timeout
        self._sock = None
        self._reader = None
        self._lock = threading.Lock()

    @staticmethod
    def _encode(*args) -> bytes:
        out = [b"*%d\r\n" % len(args)]
        for arg in args:
            raw = arg if isinstance(arg, bytes) else str(arg).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(raw), raw))
        return b"".join(out)

    def _read(self):
        line = self._reader.readline()
        if not line:
            raise ProviderUnavailable("the provider closed the connection")
        prefix, body = line[:1], line[1:].rstrip(b"\r\n")
        if prefix == b"-":
            raise ProviderUnavailable(body.decode(errors="replace"))
        if prefix in (b"+",):
            return body.decode()
        if prefix == b":":
            return int(body)
        if prefix == b"$":
            length = int(body)
            if length < 0:
                return None
            return self._reader.read(length + 2)[:length].decode()
        if prefix == b"*":
            count = int(body)
            return None if count < 0 else [self._read() for _ in range(count)]
        raise ProviderUnavailable("unexpected reply from the provider")

    def _connect(self) -> None:
        sock = socket.create_connection((self.url.host, self.url.port), timeout=self._timeout)
        sock.settimeout(self._timeout)
        self._sock, self._reader = sock, sock.makefile("rb")
        if self.url.password is not None:
            auth = ("AUTH", self.url.username, self.url.password) if self.url.username else ("AUTH", self.url.password)
            self._sock.sendall(self._encode(*auth))
            self._read()
        if self.url.db:
            self._sock.sendall(self._encode("SELECT", self.url.db))
            self._read()

    def _drop(self) -> None:
        for handle in (self._reader, self._sock):
            try:
                if handle is not None:
                    handle.close()
            except OSError:
                pass
        self._sock = self._reader = None

    def _command(self, *args):
        with self._lock:
            try:
                if self._sock is None:
                    self._connect()
                self._sock.sendall(self._encode(*args))
                return self._read()
            except (OSError, ValueError, ProviderUnavailable) as exc:
                self._drop()
                if isinstance(exc, ProviderUnavailable):
                    raise
                raise ProviderUnavailable(str(exc)) from None

    def key(self, key: str) -> str:
        return f"{self.url.prefix}:{key}"

    def consume(self, key: str, limit, window, mono_now=None, epoch_now=None) -> RateLimitDecision:
        reply = self._command("EVAL", REDIS_SCRIPT, 1, self.key(key), limit, repr(float(window)))
        allowed, remaining, reset, retry = (int(v) for v in reply)
        return RateLimitDecision(bool(allowed), int(limit), remaining, reset, retry)

    def reset(self, key: str | None = None) -> bool:
        if key is None:
            return False
        return bool(self._command("DEL", self.key(key)))

    def ping(self) -> None:
        if self._command("PING") != "PONG":
            raise ProviderUnavailable("the provider did not answer PING")

    def close(self) -> None:
        with self._lock:
            self._drop()


def build_store(url: str):
    parsed = parse_url(url)
    return MemoryStore() if parsed.scheme == "memory" else RedisStore(parsed)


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

    def __init__(self, limit: int | None = None, window: int | float | None = None):
        """Numbers given here make a route's own limit; none means the global
        policy. Raises ``RateLimitConfigError`` for a number that cannot work."""
        self._global = limit is None and window is None
        if not self._global:
            policy = current_policy()
            if limit is None:
                limit = policy.limit
            if window is None:
                window = policy.window
            if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= SAFE_INTEGER_MAX:
                raise RateLimitConfigError(f"RateLimiter limit={limit!r} is not a positive whole number.")
            if isinstance(window, bool) or not isinstance(window, (int, float)) \
                    or not math.isfinite(window) or window <= 0:
                raise RateLimitConfigError(f"RateLimiter window={window!r} is not a number of seconds above zero.")
            self._store = MemoryStore()
        else:
            parse_policy()  # an invalid environment is refused here too
        self._fixed = (limit, window)

    @property
    def limit(self) -> int:
        return current_policy().limit if self._global else self._fixed[0]

    @property
    def window(self):
        return current_policy().window if self._global else self._fixed[1]

    def check(self, ip: str) -> tuple[bool, dict]:
        """Take one token for ``ip``. Returns ``(allowed, info)``; info has
        limit/remaining/reset (absolute Unix seconds)/retry_after/window."""
        key = f"ip:{ip}" if ip else UNKNOWN_KEY
        if self._global:
            decision = coordinator().consume(key)
            if decision is None:
                return True, {}
        else:
            decision = self._store.consume(key, self._fixed[0], self._fixed[1])
        return decision.allowed, {**decision._asdict(), "window": self.window}

    def apply(self, request, response):
        """Count the request and, when it is over the limit, answer the canonical 429.

        Health and readiness probes pass untouched. Returns (request, response).
        """
        if current_policy().off or is_probe(request):
            return request, response
        if self._global:
            decision = decide(request)
        else:
            decision = self._store.consume(client_key(request), self._fixed[0], self._fixed[1])
        if decision is None:
            return request, response
        if decision.allowed:
            apply_headers(response, decision)
        else:
            write_denied(response, decision, str(getattr(request, "method", "")).upper() == "HEAD")
        return request, response

    def reset(self):
        """Clear every bucket this limiter holds."""
        if self._global:
            coordinator().store.reset()
        else:
            self._store.reset()

    def apply_headers(self, response, info: dict):
        """Add the rate-limit headers from a ``check()`` info dict."""
        if info:
            apply_headers(response, RateLimitDecision(
                info.get("allowed", True), info["limit"], info["remaining"], info["reset"],
                info.get("retry_after", 0)))
        return response
