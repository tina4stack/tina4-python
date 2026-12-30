# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Response Cache — Multi-backend GET response caching middleware.
# Copyright 2007 - present Tina4
# License: MIT https://opensource.org/licenses/MIT
"""
Response cache for GET requests with pluggable backends.

Backends are selected via the ``TINA4_CACHE_BACKEND`` env var:

    memory     — in-process LRU cache (default, zero deps)
    file       — JSON files in ``data/cache/`` (see ``TINA4_CACHE_DIR``)
    redis      — Redis (uses the ``redis`` package, or raw RESP over TCP)
    valkey     — Valkey (same wire protocol as Redis)
    memcached  — Memcached (alias: ``memcache``); unauthenticated
    mongodb    — MongoDB (alias: ``mongo``)
    database   — the app's SQL database (alias: ``db``)

An unrecognised name RAISES, naming the bad value and the valid ones, instead of
falling through to memory: a typo (``TINA4_CACHE_BACKEND=redsi``) used to leave a
running app with a per-process cache while the operator believed it was in Redis.
If a configured backend's driver is missing or its service is unreachable, the
cache logs a warning and falls back to ``file`` — a real persistent cache, never
a silent no-op.

    from tina4_python.cache import ResponseCache, cache_stats, clear_cache
    from tina4_python.cache import cache_get, cache_set, cache_delete, cache_clear, cache_stats

    # As middleware on a route
    @middleware(ResponseCache)
    @get("/api/products")
    async def products(request, response):
        return response(expensive_query())

    # Direct usage
    cache_set("key", {"data": "value"}, ttl=120)
    value = cache_get("key")
    cache_delete("key")
    cache_clear()
    stats = cache_stats()  # {"hits": 42, "misses": 7, "size": 15, "backend": "memory"}

Environment:
    TINA4_CACHE_BACKEND       — memory | file | redis | valkey | memcached |
                                mongodb | database        (default: memory)
    TINA4_CACHE_URL           — connection string for redis / valkey / memcached /
                                mongodb, or a SQL URL for database. Per-backend
                                defaults: redis://localhost:6379,
                                valkey://localhost:6379,
                                memcached://localhost:11211,
                                mongodb://localhost:27017. The database backend
                                falls back to TINA4_DATABASE_URL, then to
                                sqlite:///data/tina4.db
    TINA4_CACHE_USERNAME      — credentials for redis / valkey / mongodb, read
    TINA4_CACHE_PASSWORD        only when the URL carries none of its own
                                (mirrors TINA4_DATABASE_USERNAME / _PASSWORD).
                                memcached is unauthenticated
    TINA4_CACHE_TTL           — default TTL in seconds   (default: 60)
    TINA4_CACHE_MAX_ENTRIES   — max cached entries        (default: 1000)
    TINA4_CACHE_DIR           — directory for the file backend
                                (default: data/cache)
"""
import os
import time
import json
import hashlib
import threading
import socket
from collections import OrderedDict
from pathlib import Path


# ── Backend interface ──────────────────────────────────────────────


class _CacheBackend:
    """Abstract cache backend."""

    # Set by a backend whose optional driver could not be imported: the
    # "package is required ... Install it with: ..." text the fallback appends.
    missing_driver_message: str | None = None

    # tina4: ADR-0024 (amendment 2026-12-17, per-operation warning). At most one
    # swallowed-error warning per operation per this many seconds; the next one
    # carries how many were held back. A per-instance attribute, not an env var.
    warn_interval: float = 60.0
    _warn_lock = threading.Lock()

    def _warn_swallowed(self, op: str, exc: BaseException) -> None:
        """Log a backend error this cache swallowed to stay fail-open.

        The cache never raises a backend failure to the caller - a failed get
        is a miss, a failed set a no-op, a failed delete a False - but a silent
        swallow hides a degrading backend. So the first failure of an operation
        logs one warning naming it (get, set, delete, clear or stats) and the
        error, and further failures of that operation within ``warn_interval``
        seconds are counted instead of logged: an outage costs one line per
        operation per minute, not one per request. The next warning says how
        many were held back. A genuine miss raises nothing and never gets here.
        Logging never breaks the operation.
        """
        now = time.monotonic()
        with self._warn_lock:
            state = self.__dict__.setdefault("_warn_state", {})
            logged_at, held = state.get(op, (None, 0))
            if logged_at is not None and now - logged_at < self.warn_interval:
                state[op] = (logged_at, held + 1)
                return
            state[op] = (now, 0)
        message = f"Cache {op} failed; serving fail-open (backend error swallowed)"
        if held:
            message = (f"Cache {op} failed; serving fail-open (backend error swallowed; "
                       f"{held} more not logged since the last warning)")
        try:
            from tina4_python.debug import Log
            Log.warning(message, error=str(exc))
        except Exception:
            pass

    def get(self, key: str):
        raise NotImplementedError

    def set(self, key: str, value, ttl: int):
        raise NotImplementedError

    def delete(self, key: str) -> bool:
        raise NotImplementedError

    def clear(self):
        raise NotImplementedError

    def stats(self) -> dict:
        raise NotImplementedError

    def name(self) -> str:
        raise NotImplementedError

    def sweep(self) -> int:
        """Drop expired entries, returning how many went.

        In-process backends (memory, file) hold entries until something looks
        at them, so an explicit sweep is the only way to reclaim the space.
        Network backends expire server-side and report 0. Mirrors PHP's
        ``CacheBackend::sweep()``.
        """
        return 0

    def is_available(self) -> bool:
        """Whether this backend is actually usable (driver present + service
        reachable). Local backends are always available; network/driver backends
        override this so the factory can fall back to the file backend."""
        return True


# ── Memory backend ─────────────────────────────────────────────────


class _MemoryBackend(_CacheBackend):
    """Thread-safe in-memory LRU cache with TTL."""

    def __init__(self, max_entries: int = 1000):
        self._store: OrderedDict[str, tuple] = OrderedDict()  # key -> (value, expires_at)
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._hits = 0
        self._misses = 0

    def get(self, key: str):
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None
            value, expires_at = entry
            if expires_at and time.monotonic() > expires_at:
                del self._store[key]
                self._misses += 1
                return None
            self._hits += 1
            self._store.move_to_end(key)
            return value

    def set(self, key: str, value, ttl: int):
        with self._lock:
            expires_at = time.monotonic() + ttl if ttl > 0 else None
            self._store[key] = (value, expires_at)
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def delete(self, key: str) -> bool:
        with self._lock:
            if key in self._store:
                del self._store[key]
                return True
            return False

    def clear(self):
        with self._lock:
            self._store.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict:
        with self._lock:
            # Sweep expired
            now = time.monotonic()
            expired = [k for k, (_, exp) in self._store.items() if exp and now > exp]
            for k in expired:
                del self._store[k]
            return {
                "hits": self._hits,
                "misses": self._misses,
                "size": len(self._store),
                "backend": "memory",
            }

    def sweep(self) -> int:
        with self._lock:
            now = time.monotonic()
            expired = [k for k, (_, exp) in self._store.items() if exp and now > exp]
            for k in expired:
                del self._store[k]
            return len(expired)

    def name(self) -> str:
        return "memory"


def _with_scheme(url: str, scheme: str) -> str:
    """A bare ``host:port`` gets ``scheme://``; anything that already starts
    with a scheme (even a malformed ``x:/`` or ``x//``) is left for the parser
    to accept or refuse."""
    import re
    if re.match(r"[A-Za-z][A-Za-z0-9+.\-]*(?::/|//)", url or ""):
        return url
    return f"{scheme}://{url}"


# ── Redis backend ──────────────────────────────────────────────────


class _RedisBackend(_CacheBackend):
    """Redis / Valkey backend. Uses the ``redis`` package if available,
    otherwise falls back to raw RESP protocol over TCP."""

    def __init__(self, url: str = "redis://localhost:6379", max_entries: int = 1000,
                 name: str = "redis"):
        self._url = url
        self._max_entries = max_entries
        self._name = name
        self._hits = 0
        self._misses = 0
        self._prefix = "tina4:cache:"
        self._client = None
        self._use_raw = False

        # Parse URL: scheme://[user[:password]@]host[:port][/db]. Credentials may
        # also be supplied via TINA4_CACHE_USERNAME / TINA4_CACHE_PASSWORD
        # (mirrors TINA4_DATABASE_USERNAME / TINA4_DATABASE_PASSWORD).
        # The shared rule (GHSA-h2mr-m3v3-cq8c): urlparse's `.port` raised a
        # stdlib error quoting a password that holds `/ ? #`.
        from tina4_python.database.database_url import parse_url
        parsed = parse_url(_with_scheme(url, "redis"), "Cache URL")
        self._host = parsed.hostname or "localhost"
        self._port = parsed.port or 6379
        db_path = (parsed.path or "").lstrip("/")
        self._db = int(db_path) if db_path.isdigit() else 0
        self._username = (parsed.username
                          or os.environ.get("TINA4_CACHE_USERNAME", "")) or None
        self._password = (parsed.password
                          or os.environ.get("TINA4_CACHE_PASSWORD", "")) or None

        # Try the redis package first
        try:
            import redis as redis_pkg
            kwargs = dict(host=self._host, port=self._port, db=self._db,
                          decode_responses=True, socket_timeout=5)
            if self._password:
                kwargs["password"] = self._password
            if self._username:
                kwargs["username"] = self._username
            self._client = redis_pkg.Redis(**kwargs)
            self._client.ping()
            self._available = True
        except Exception:
            self._client = None
            self._use_raw = True
            # No client — usable only if the server answers (and authenticates).
            self._available = self._probe()

    def _probe(self) -> bool:
        # Real AUTH+PING handshake so wrong credentials also fall back to file.
        # It talks to the socket directly, not through _resp_command: a probe
        # that fails is the factory's to report ("falling back to 'file'"), not
        # a swallowed operation, so it must not log "serving fail-open".
        try:
            return self._resp_exchange("PING") == "PONG"
        except Exception:
            return False

    def is_available(self) -> bool:
        return self._available

    @staticmethod
    def _resp_encode(*args) -> bytes:
        """Encode one command as a RESP array of bulk strings."""
        out = [f"*{len(args)}\r\n".encode()]
        for arg in args:
            raw = str(arg).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(raw), raw))
        return b"".join(out)

    @staticmethod
    def _resp_read(reader, error_out=None):
        """Read ONE complete RESP reply and return str | None | list.

        Reads through a buffered file object so a reply LARGER than one socket
        read is assembled in full. The previous implementation did a single
        ``recv(65536)`` and string-split the result, which silently truncated
        any bulk value or multi-bulk reply bigger than the buffer - so a large
        cached entry came back corrupt and a key scan came back short.

        ``error_out`` is an optional list: a RESP error reply (the ``-`` prefix,
        e.g. ``WRONGTYPE``) still returns ``None`` - the caller stays fail-open -
        but its message is appended here so the caller can log the swallowed
        backend error instead of losing it silently. Omitted by the callers that
        do not care (the AUTH/SELECT handshake, the recursive multi-bulk read).
        """
        line = reader.readline()
        if not line:
            return None
        prefix, body = line[:1], line[1:].strip()
        if prefix in (b"+", b":"):
            return body.decode()
        if prefix == b"-":
            if error_out is not None:
                error_out.append(body.decode(errors="replace"))
            return None
        if prefix == b"$":
            length = int(body)
            if length < 0:
                return None
            payload = reader.read(length + 2)  # value + trailing CRLF
            return payload[:length].decode()
        if prefix == b"*":
            count = int(body)
            if count < 0:
                return None
            return [_RedisBackend._resp_read(reader) for _ in range(count)]
        return body.decode()

    def _resp_session(self):
        """Open an authenticated RESP socket and return (socket, reader).

        The caller closes both. Kept separate from ``_resp_command`` so a
        multi-step conversation (a SCAN cursor loop) runs over ONE connection
        instead of reconnecting per command.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        reader = None
        try:
            sock.settimeout(5)
            sock.connect((self._host, self._port))
            reader = sock.makefile("rb")
            if self._password:
                if self._username:
                    sock.sendall(self._resp_encode("AUTH", self._username, self._password))
                else:
                    sock.sendall(self._resp_encode("AUTH", self._password))
                if self._resp_read(reader) != "OK":
                    raise OSError("redis AUTH rejected")
            if self._db != 0:
                # A rejected SELECT raises: carrying on would serve database 0.
                self._resp_call(sock, reader, "SELECT", self._db)
        except Exception:
            self._resp_close(reader, sock)
            raise
        return sock, reader

    def _resp_call(self, sock, reader, *args):
        """Send one command on an open session and return its reply.

        A RESP error reply (``-WRONGTYPE ...``, ``-NOPERM ...``) raises
        ``RuntimeError`` with the server's text, so a caller cannot mistake it
        for a nil and swallow it without a trace.
        """
        sock.sendall(self._resp_encode(*args))
        error_out = []
        reply = self._resp_read(reader, error_out)
        if error_out:
            raise RuntimeError(error_out[0])
        return reply

    @staticmethod
    def _resp_close(*handles):
        for handle in handles:
            try:
                if handle is not None:
                    handle.close()
            except Exception:
                pass

    def _resp_exchange(self, *args):
        """One command over a fresh authenticated session. Raises on failure."""
        sock = reader = None
        try:
            sock, reader = self._resp_session()
            return self._resp_call(sock, reader, *args)
        finally:
            self._resp_close(reader, sock)

    def _resp_command(self, op: str, *args):
        """Run one cache operation over raw RESP, fail-open.

        ``op`` is the operation name the warning reports (get, set, delete),
        never the wire command. Returns the decoded reply: a string for
        simple/bulk/integer replies, ``None`` for a nil or a failure, and a LIST
        for a multi-bulk reply. A failure is logged through ``_warn_swallowed``.
        """
        try:
            return self._resp_exchange(*args)
        except Exception as exc:
            self._warn_swallowed(op, exc)
            return None

    def get(self, key: str):
        full_key = self._prefix + key
        raw = None
        if self._client:
            try:
                raw = self._client.get(full_key)
            except Exception as exc:
                self._warn_swallowed("get", exc)
                raw = None
        elif self._use_raw:
            raw = self._resp_command("get", "GET", full_key)

        if raw is None:
            self._misses += 1
            return None
        self._hits += 1
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw

    def set(self, key: str, value, ttl: int):
        full_key = self._prefix + key
        serialized = json.dumps(value, default=str)
        if self._client:
            try:
                if ttl > 0:
                    self._client.setex(full_key, ttl, serialized)
                else:
                    self._client.set(full_key, serialized)
            except Exception as exc:
                self._warn_swallowed("set", exc)
        elif self._use_raw:
            if ttl > 0:
                self._resp_command("set", "SETEX", full_key, str(ttl), serialized)
            else:
                self._resp_command("set", "SET", full_key, serialized)

    def delete(self, key: str) -> bool:
        full_key = self._prefix + key
        if self._client:
            try:
                return bool(self._client.delete(full_key))
            except Exception as exc:
                self._warn_swallowed("delete", exc)
                return False
        elif self._use_raw:
            result = self._resp_command("delete", "DEL", full_key)
            return result == "1"
        return False

    def clear(self):
        """Remove EVERY entry this cache can serve - on BOTH transports.

        The raw RESP path used to be a literal ``pass``: "no easy pattern
        delete, let the TTL handle it". That made clear() a no-op on the
        ZERO-DEPENDENCY default install, so a write never invalidated the
        persistent DB query cache and every instance kept serving pre-write rows
        until the TTL ran out (ADR-0024 rule 4: the default provider counts
        double). The bug survived because `uv sync --extra test` installs the
        `redis` package, so every redis test took the DRIVER path.

        SCAN, not KEYS: clear() runs on every write in persistent DB-cache mode,
        and KEYS is O(N) and blocks the whole server for its duration. Redis's
        own documentation says to prefer SCAN in production. The scan is scoped
        to our prefix, so another application sharing the server is untouched -
        FLUSHALL/FLUSHDB would take their data with it and is never used here.
        """
        self._hits = 0
        self._misses = 0
        self._walk_prefixed_keys(delete=True)

    def _walk_prefixed_keys(self, delete: bool = False) -> int:
        """Scan every key under our prefix; optionally DEL each batch. Returns
        how many keys were seen, or 0 when the walk fails.

        ONE walk drives both clear() and stats(), so the two can never disagree
        about what this cache holds. A failure on either transport is swallowed
        here, once, and reported under the operation that asked: clear or stats.
        """
        try:
            if self._client:
                return self._walk_with_client(delete)
            if self._use_raw:
                return self._walk_with_raw_resp(delete)
        except Exception as exc:
            self._warn_swallowed("clear" if delete else "stats", exc)
        return 0

    def _walk_with_client(self, delete: bool) -> int:
        seen = 0
        batch = []
        for key in self._client.scan_iter(match=self._prefix + "*", count=500):
            batch.append(key)
            seen += 1
            if len(batch) >= 500:
                if delete:
                    self._client.delete(*batch)
                batch = []
        if batch and delete:
            self._client.delete(*batch)
        return seen

    def _walk_with_raw_resp(self, delete: bool) -> int:
        """The same walk over raw RESP: the whole cursor loop runs over a SINGLE
        connection, so a DEL batch does not reconnect. An error reply to SCAN or
        DEL raises (``_resp_call``) instead of ending the walk as if it were
        empty."""
        seen = 0
        sock, reader = self._resp_session()
        try:
            cursor = "0"
            while True:
                reply = self._resp_call(sock, reader, "SCAN", cursor, "MATCH",
                                        self._prefix + "*", "COUNT", "500")
                if not isinstance(reply, list) or len(reply) != 2:
                    break
                cursor, keys = reply[0], reply[1]
                if isinstance(keys, list) and keys:
                    seen += len(keys)
                    if delete:
                        self._resp_call(sock, reader, "DEL", *keys)
                if cursor in ("0", 0, None):
                    break
        finally:
            self._resp_close(reader, sock)
        return seen

    def stats(self) -> dict:
        """Report what this cache actually holds, on BOTH transports.

        ``size`` used to be a hardcoded 0 unless the ``redis`` package was
        loaded, so on the ZERO-DEPENDENCY raw transport - the default install -
        anything reading it was reading a constant: a monitoring dashboard,
        ``db.cache_stats()``, or an operator checking whether a clear had
        worked. Found in Ruby while writing the persistent-layer lock-in, and
        present identically here; ADR-0004 says the best implementation
        prevails, so it is fixed in all four rather than left diverging.

        It counts through the same scoped SCAN walk clear() uses, so the two can
        never disagree about what is in the cache.
        """
        return {
            "hits": self._hits,
            "misses": self._misses,
            "size": self._walk_prefixed_keys(),
            "backend": self._name,
        }

    def name(self) -> str:
        return self._name


# ── File backend ───────────────────────────────────────────────────


class _FileBackend(_CacheBackend):
    """File-based cache. Stores entries as JSON files in ``data/cache/``."""

    def __init__(self, cache_dir: str = "data/cache", max_entries: int = 1000):
        self._dir = Path(cache_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

    def _key_path(self, key: str) -> Path:
        safe = hashlib.sha256(key.encode()).hexdigest()
        return self._dir / f"{safe}.json"

    def get(self, key: str):
        path = self._key_path(key)
        with self._lock:
            if not path.exists():
                self._misses += 1
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                expires_at = data.get("expires_at")
                if expires_at and time.time() > expires_at:
                    path.unlink(missing_ok=True)
                    self._misses += 1
                    return None
                self._hits += 1
                return data.get("value")
            except (json.JSONDecodeError, OSError):
                self._misses += 1
                return None

    def set(self, key: str, value, ttl: int):
        path = self._key_path(key)
        expires_at = time.time() + ttl if ttl > 0 else None
        entry = {"key": key, "value": value, "expires_at": expires_at}
        with self._lock:
            # Evict oldest if at capacity
            try:
                files = sorted(self._dir.glob("*.json"), key=lambda f: f.stat().st_mtime)
                while len(files) >= self._max_entries:
                    oldest = files.pop(0)
                    oldest.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                path.write_text(json.dumps(entry, default=str), encoding="utf-8")
            except OSError:
                pass

    def delete(self, key: str) -> bool:
        path = self._key_path(key)
        with self._lock:
            if path.exists():
                path.unlink(missing_ok=True)
                return True
            return False

    def clear(self):
        with self._lock:
            self._hits = 0
            self._misses = 0
            for f in self._dir.glob("*.json"):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass

    def stats(self) -> dict:
        with self._lock:
            # Sweep expired
            now = time.time()
            count = 0
            for f in self._dir.glob("*.json"):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    exp = data.get("expires_at")
                    if exp and now > exp:
                        f.unlink(missing_ok=True)
                    else:
                        count += 1
                except (json.JSONDecodeError, OSError):
                    pass
            return {
                "hits": self._hits,
                "misses": self._misses,
                "size": count,
                "backend": "file",
            }

    def sweep(self) -> int:
        with self._lock:
            now = time.time()
            removed = 0
            for f in self._dir.glob("*.json"):
                try:
                    exp = json.loads(f.read_text(encoding="utf-8")).get("expires_at")
                    if exp and now > exp:
                        f.unlink(missing_ok=True)
                        removed += 1
                except (json.JSONDecodeError, OSError):
                    pass
            return removed

    def name(self) -> str:
        return "file"


# ── Valkey backend (Redis-protocol compatible) ─────────────────────


class _ValkeyBackend(_RedisBackend):
    """Valkey backend. Valkey speaks the Redis wire protocol, so it reuses the
    Redis client / raw-RESP transport and only reports a different name."""

    def __init__(self, url: str = "valkey://localhost:6379", max_entries: int = 1000):
        super().__init__(url=url.replace("valkey://", "redis://"),
                         max_entries=max_entries, name="valkey")


# ── Memcached backend (zero-dependency text protocol) ──────────────


# memcached's own boundary: an exptime at or below this is RELATIVE seconds,
# above it is an ABSOLUTE unix timestamp. See _MemcachedBackend._exptime.
MAX_RELATIVE_EXPTIME = 2592000  # 30 days


class _MemcachedBackend(_CacheBackend):
    """Memcached backend using the zero-dependency text protocol over TCP."""

    def __init__(self, url: str = "memcached://localhost:11211", max_entries: int = 1000):
        # The shared rule (GHSA-h2mr-m3v3-cq8c): splitting at the first `:`
        # ran int() on `password@host` and the ValueError quoted it.
        from tina4_python.database.database_url import parse_url
        parsed = parse_url(_with_scheme(url, "memcached"), "Cache URL")
        self._host = parsed.hostname or "localhost"
        self._port = parsed.port or 11211
        self._max_entries = max_entries
        self._prefix = "tina4:cache:"
        # The SHARED namespace generation counter. clear() bumps it; every real
        # key carries it, so a bump invalidates every instance at once.
        self._gen_key = self._prefix + "generation"
        self._hits = 0
        self._misses = 0
        # Keys THIS backend wrote, with the moment each expires (0 = no expiry).
        # Memcached has no KEYS/prefix scan, so a scoped count cannot be read
        # back from the server - see stats() for why the global counter it does
        # expose is the wrong answer.
        self._own: dict[str, float] = {}
        # Set once the server answers `stats` without a clock (see _server_now).
        self._server_has_no_clock = False
        self._available = self._command(b"version\r\n", b"\r\n").startswith(b"VERSION")

    def is_available(self) -> bool:
        return self._available

    def _generation(self) -> str:
        """Read the SHARED namespace generation from the server.

        memcached has no KEYS scan and no prefix delete, so the only way to
        invalidate globally without destroying other tenants is the documented
        namespace idiom: every real key carries a generation, and clear() bumps
        it. Every instance then computes a different key and the old entries
        become unreachable at once, expiring under the server's own TTL/LRU.

        The generation is read from the server on every operation, deliberately.
        Caching it in-process would reintroduce exactly the bug this fixes: an
        instance holding a stale generation keeps computing the OLD key, and the
        old key still holds the old value, so it serves a stale hit after
        another instance cleared. One extra round trip on a sub-millisecond
        local service is the price of cross-instance invalidation.
        """
        resp = self._command(f"get {self._gen_key}\r\n".encode(), b"END\r\n")
        if resp.startswith(b"VALUE"):
            try:
                header, rest = resp.split(b"\r\n", 1)
                nbytes = int(header.split()[3])
                return rest[:nbytes].decode()
            except Exception:
                pass
        return "0"

    def _mc_key(self, key: str) -> str:
        # Hash to a safe, bounded key (memcached keys: no spaces/control, <=250
        # chars). The generation sits IN the key so a clear() on ANY instance
        # orphans it for every instance at once.
        return (self._prefix + self._generation() + ":"
                + hashlib.sha256(key.encode()).hexdigest())

    def _command(self, payload: bytes, terminator: bytes | tuple[bytes, ...]) -> bytes:
        terminators = terminator if isinstance(terminator, tuple) else (terminator,)
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect((self._host, self._port))
            sock.sendall(payload)
            buf = b""
            while not any(t in buf for t in terminators):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            sock.close()
            return buf
        except Exception:
            return b""

    def get(self, key: str):
        resp = self._command(f"get {self._mc_key(key)}\r\n".encode(), b"END\r\n")
        if resp.startswith(b"VALUE"):
            try:
                header, rest = resp.split(b"\r\n", 1)
                nbytes = int(header.split()[3])
                self._hits += 1
                return json.loads(rest[:nbytes].decode())
            except Exception:
                pass
        self._misses += 1
        return None

    @staticmethod
    def _exptime(ttl: int, server_now: int) -> int:
        """Convert a TTL in seconds to memcached's exptime field.

        memcached reads exptime as RELATIVE seconds at or below 2592000 (30
        days) and as an ABSOLUTE UNIX TIMESTAMP above it. Interpolating the
        caller's ttl raw meant any TTL over 30 days was read as a date in 1970,
        so the entry expired the instant it was written - and memcached still
        answers STORED, so it presented as a 100% miss rate with nothing logged.

        CONVERT, never CLAMP. Clamping to 2592000 also makes the entry survive
        and is also wrong: it silently discards more than half the lifetime the
        operator explicitly configured, which is the same class of
        silent-wrong-answer as the bug it would be replacing.

        The absolute stamp is ``server_now + ttl``, where ``server_now`` is
        memcached's OWN clock (see _server_now). memcached judges an absolute
        exptime against its own "now" - its start time plus a monotonic tick -
        which falls behind the wall clock whenever its VM pauses or its
        monotonic clock runs slow: measured 3s behind on a CI runner and
        118-124s on Docker Desktop. Stamping from THIS host's clock moved every
        long entry's death by that skew; a server a day behind kept a 60-day
        entry for 61 days.
        """
        if ttl <= 0:
            return 0
        if ttl > MAX_RELATIVE_EXPTIME:
            return server_now + ttl
        return ttl

    def _server_now(self) -> int:
        """memcached's own "now": ``stats`` -> ``STAT time <unix seconds>``.

        Read on every write that needs an absolute exptime, never cached: a
        server whose clock runs slow drifts away from any offset measured once.
        A write at or below 30 days never pays for it. A server that ANSWERS
        without a time (a proxy that does not forward ``stats``) falls back to
        this host's clock and is not asked again; an unreachable one falls back
        for that write only.
        """
        if not self._server_has_no_clock:
            reply = self._command(b"stats\r\n", (b"END\r\n", b"ERROR\r\n"))
            for line in reply.split(b"\r\n"):
                parts = line.split()
                if len(parts) == 3 and parts[:2] == [b"STAT", b"time"] and parts[2].isdigit():
                    return int(parts[2])
            if reply:
                self._server_has_no_clock = True
        return int(time.time())

    def set(self, key: str, value, ttl: int):
        data = json.dumps(value, default=str).encode()
        server_now = self._server_now() if ttl > MAX_RELATIVE_EXPTIME else 0
        exptime = self._exptime(ttl, server_now)
        mc_key = self._mc_key(key)
        payload = f"set {mc_key} 0 {exptime} {len(data)}\r\n".encode() + data + b"\r\n"
        self._command(payload, b"\r\n")
        # The local write log takes the RAW ttl, never `exptime`. Above the
        # cliff `exptime` is already an absolute stamp, so `time.time() +
        # exptime` would put this entry's deadline about 166 years out and
        # stats() would report expired entries as live forever.
        self._own[mc_key] = (time.time() + ttl) if ttl > 0 else 0.0

    def delete(self, key: str) -> bool:
        mc_key = self._mc_key(key)
        resp = self._command(f"delete {mc_key}\r\n".encode(), b"\r\n")
        self._own.pop(mc_key, None)
        return resp.startswith(b"DELETED")

    def clear(self):
        """Invalidate EVERY entry this cache can serve, on EVERY instance.

        Two wrong answers were shipped before this one. `flush_all` wipes EVERY
        key on the instance including every other application's - cache_clear()
        is public API, so calling it destroyed other tenants' data. Deleting
        only the keys THIS process wrote fixed that but broke the contract the
        other way: a second instance kept serving rows the first had just
        invalidated, because it had never seen those keys.

        The namespace generation does both. Bumping the shared counter orphans
        every previously-written entry for every instance at once, and touches
        nothing outside our own prefix. The orphans are reclaimed by memcached's
        own TTL and LRU - unreachable is what "removed" means for a cache.

        The local write log is still cleared so stats() reports honestly, and
        its keys are deleted eagerly so the space comes back immediately rather
        than waiting for eviction.
        """
        self._hits = 0
        self._misses = 0
        for mc_key in list(self._own):
            self._command(f"delete {mc_key}\r\n".encode(), b"\r\n")
        self._own.clear()
        # incr is atomic, so two instances clearing at once still both advance.
        resp = self._command(f"incr {self._gen_key} 1\r\n".encode(), b"\r\n")
        if not resp.strip().isdigit():
            # No counter yet: create it. `add` fails harmlessly if another
            # instance created it in the gap, and the incr then applies.
            self._command(f"add {self._gen_key} 0 0 1\r\n1\r\n".encode(), b"\r\n")
            self._command(f"incr {self._gen_key} 1\r\n".encode(), b"\r\n")

    def stats(self) -> dict:
        """Report OUR entries, not the whole server's.

        This used to read memcached's `curr_items`, which is a GLOBAL counter:
        it includes every key written by every other tenant of that server. On a
        shared memcached (the normal deployment) `size` was therefore reporting
        somebody else's data, and every other backend here is scoped - memory
        counts its own dict, redis/valkey scan their own prefix, file counts its
        own directory, mongo its own collection, database its own table.
        Memcached was the only one leaking.

        It cannot be fixed by asking the server: memcached has no KEYS or
        prefix-scan command. So the count comes from our own write log, filtered
        by the TTLs we set. That is exact for the keys this process wrote; a key
        EVICTED early under memory pressure is invisible to us and would be
        over-counted, which is a far smaller and more honest error than counting
        another application's keys.
        """
        now = time.time()
        live = [k for k, expires in self._own.items() if expires == 0.0 or expires > now]
        # Drop the expired ones so the log cannot grow without bound.
        if len(live) != len(self._own):
            self._own = {k: self._own[k] for k in live}
        return {"hits": self._hits, "misses": self._misses, "size": len(live), "backend": "memcached"}

    def name(self) -> str:
        return "memcached"


# ── MongoDB backend (TTL collection) ───────────────────────────────


class _MongoBackend(_CacheBackend):
    """MongoDB backend backed by a TTL collection. Requires ``pymongo``.

    Reuses the same connection style as the Mongo session handler; the cache
    lives in collection ``tina4_cache`` with a TTL index on ``expires_at``."""

    def __init__(self, url: str = "mongodb://localhost:27017", max_entries: int = 1000):
        self._max_entries = max_entries
        self._hits = 0
        self._misses = 0
        self._coll = None
        try:
            import pymongo
        except ImportError:
            # Recorded so the fallback warning can say the one thing the user
            # can fix with one command - and ONLY when the driver really is
            # missing, never when Mongo is merely unreachable.
            self.missing_driver_message = (
                "The 'pymongo' package is required for the mongodb cache backend. "
                "Install it with: uv add pymongo (or: pip install pymongo)"
            )
            return
        try:
            mongo_kwargs = {"serverSelectionTimeoutMS": 5000}
            # Credentials from env when not embedded in the URL (parity with DB layer).
            if "@" not in url:
                mu = os.environ.get("TINA4_CACHE_USERNAME")
                mp = os.environ.get("TINA4_CACHE_PASSWORD")
                if mu:
                    mongo_kwargs["username"] = mu
                if mp:
                    mongo_kwargs["password"] = mp
            # Userinfo encoded by the shared rule, so pymongo reads it as Tina4 does.
            from tina4_python.database.database_url import normalise_url
            client = pymongo.MongoClient(normalise_url(_with_scheme(url, "mongodb"), "Cache URL"),
                                         **mongo_kwargs)
            try:
                db = client.get_default_database()
            except Exception:
                db = None
            if db is None:
                db = client["tina4_cache"]
            self._coll = db["tina4_cache"]
            self._coll.create_index("expires_at", expireAfterSeconds=0)
            client.admin.command("ping")
        except Exception:
            self._coll = None

    def is_available(self) -> bool:
        return self._coll is not None

    def get(self, key: str):
        if self._coll is None:
            self._misses += 1
            return None
        try:
            from datetime import datetime, timezone
            doc = self._coll.find_one({"_id": key})
            if not doc:
                self._misses += 1
                return None
            exp = doc.get("expires_at")
            if exp is not None and exp.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
                self._coll.delete_one({"_id": key})
                self._misses += 1
                return None
            self._hits += 1
            return json.loads(doc["value"])
        except Exception:
            self._misses += 1
            return None

    def set(self, key: str, value, ttl: int):
        if self._coll is None:
            return
        try:
            from datetime import datetime, timedelta, timezone
            doc = {"_id": key, "value": json.dumps(value, default=str)}
            if ttl > 0:
                doc["expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=ttl)
            self._coll.replace_one({"_id": key}, doc, upsert=True)
        except Exception:
            pass

    def delete(self, key: str) -> bool:
        if self._coll is None:
            return False
        try:
            return self._coll.delete_one({"_id": key}).deleted_count > 0
        except Exception:
            return False

    def clear(self):
        self._hits = 0
        self._misses = 0
        if self._coll is not None:
            try:
                self._coll.delete_many({})
            except Exception:
                pass

    def stats(self) -> dict:
        size = 0
        if self._coll is not None:
            try:
                size = self._coll.count_documents({})
            except Exception:
                pass
        return {"hits": self._hits, "misses": self._misses, "size": size, "backend": "mongodb"}

    def name(self) -> str:
        return "mongodb"


# ── Database backend (cache table in any Tina4-supported DB) ───────


class _DatabaseBackend(_CacheBackend):
    """Database backend — stores entries in a ``tina4_cache`` table in any
    Tina4-supported database. Zero extra infrastructure; reuses the Database
    layer. Its own connection has query caching disabled to avoid recursion."""

    def __init__(self, url: str | None = None, max_entries: int = 1000):
        from tina4_python.database.connection import Database
        self._max_entries = max_entries
        self._hits = 0
        self._misses = 0
        self._db = None
        self._available = False
        # The database backend reads TINA4_CACHE_URL (interpreted as a SQL URL),
        # falling back to the app's own TINA4_DATABASE_URL — cache in the DB you
        # already run, no extra connection var needed.
        url = (url or os.environ.get("TINA4_CACHE_URL")
               or os.environ.get("TINA4_DATABASE_URL", "sqlite:///data/tina4.db"))
        # The cache's own DB connection must not itself cache (no recursion).
        prev_auto = os.environ.get("TINA4_AUTO_CACHING")
        prev_db = os.environ.get("TINA4_DB_CACHE")
        os.environ["TINA4_AUTO_CACHING"] = "false"
        os.environ["TINA4_DB_CACHE"] = "false"
        try:
            self._db = Database(url)
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS tina4_cache "
                "(cache_key VARCHAR(255) PRIMARY KEY, value TEXT, expires_at DOUBLE PRECISION)"
            )
            self._available = True
        except Exception:
            self._available = False
        finally:
            for k, v in (("TINA4_AUTO_CACHING", prev_auto), ("TINA4_DB_CACHE", prev_db)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def is_available(self) -> bool:
        return self._available

    def get(self, key: str):
        row = self._db.fetch_one(
            "SELECT value, expires_at FROM tina4_cache WHERE cache_key = ?", [key])
        if not row:
            self._misses += 1
            return None
        exp = row.get("expires_at")
        if exp and float(exp) > 0 and time.time() > float(exp):
            self._db.execute("DELETE FROM tina4_cache WHERE cache_key = ?", [key])
            self._misses += 1
            return None
        self._hits += 1
        try:
            return json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            return row["value"]

    def set(self, key: str, value, ttl: int):
        exp = (time.time() + ttl) if ttl > 0 else 0
        serialized = json.dumps(value, default=str)
        self._db.execute("DELETE FROM tina4_cache WHERE cache_key = ?", [key])
        self._db.execute(
            "INSERT INTO tina4_cache (cache_key, value, expires_at) VALUES (?, ?, ?)",
            [key, serialized, exp])

    def delete(self, key: str) -> bool:
        existed = self._db.fetch_one(
            "SELECT 1 AS x FROM tina4_cache WHERE cache_key = ?", [key]) is not None
        self._db.execute("DELETE FROM tina4_cache WHERE cache_key = ?", [key])
        return existed

    def clear(self):
        self._hits = 0
        self._misses = 0
        self._db.execute("DELETE FROM tina4_cache")

    def sweep(self) -> int:
        """Delete expired rows and return how many went.

        The base class returns 0 because redis, valkey, memcached and mongodb
        expire entries SERVER-SIDE - nothing was evicted because there was
        nothing left to evict, and 0 is the honest answer. A SQL table expires
        nothing by itself. Before this override the database backend inherited
        that 0, so expired rows were removed only when someone happened to read
        that exact key again: the table grew without bound and the one API whose
        job is reclaiming that space reported success having done nothing.

        ``expires_at > 0`` is load-bearing: an entry stored with ttl <= 0 is
        permanent and carries 0, so a bare ``now > expires_at`` would evict every
        permanent entry on the first sweep.
        """
        now = time.time()
        row = self._db.fetch_one(
            "SELECT COUNT(*) AS c FROM tina4_cache WHERE expires_at > 0 AND expires_at < ?",
            [now])
        expired = int(row["c"]) if row and row.get("c") is not None else 0
        if expired:
            self._db.execute(
                "DELETE FROM tina4_cache WHERE expires_at > 0 AND expires_at < ?", [now])
        return expired

    def stats(self) -> dict:
        row = self._db.fetch_one("SELECT COUNT(*) AS c FROM tina4_cache")
        size = int(row["c"]) if row and row.get("c") is not None else 0
        return {"hits": self._hits, "misses": self._misses, "size": size, "backend": "database"}

    def name(self) -> str:
        return "database"


# ── Backend factory ────────────────────────────────────────────────


def _create_backend(
    backend: str | None = None,
    url: str | None = None,
    max_entries: int | None = None,
    cache_dir: str | None = None,
) -> _CacheBackend:
    """Create a cache backend from explicit params or env vars.

    Backends: memory (default), file, redis, valkey, memcached, mongodb, database.
    """
    backend = backend or os.environ.get("TINA4_CACHE_BACKEND", "memory")
    max_entries = max_entries or int(os.environ.get("TINA4_CACHE_MAX_ENTRIES", "1000"))

    backend = backend.lower().strip()
    if backend == "redis":
        url = url or os.environ.get("TINA4_CACHE_URL", "redis://localhost:6379")
        be = _RedisBackend(url=url, max_entries=max_entries)
    elif backend == "valkey":
        url = url or os.environ.get("TINA4_CACHE_URL", "valkey://localhost:6379")
        be = _ValkeyBackend(url=url, max_entries=max_entries)
    elif backend in ("memcached", "memcache"):
        url = url or os.environ.get("TINA4_CACHE_URL", "memcached://localhost:11211")
        be = _MemcachedBackend(url=url, max_entries=max_entries)
    elif backend in ("mongodb", "mongo"):
        url = url or os.environ.get("TINA4_CACHE_URL", "mongodb://localhost:27017")
        be = _MongoBackend(url=url, max_entries=max_entries)
    elif backend in ("database", "db"):
        be = _DatabaseBackend(url=url, max_entries=max_entries)
    elif backend == "file":
        cache_dir = cache_dir or os.environ.get("TINA4_CACHE_DIR", "data/cache")
        return _FileBackend(cache_dir=cache_dir, max_entries=max_entries)
    elif backend in ("memory", ""):
        return _MemoryBackend(max_entries=max_entries)
    else:
        # An UNRECOGNISED name RAISES, naming the bad value and the valid ones
        # — the same contract the session layer settled on. Falling through to
        # memory turned a typo (TINA4_CACHE_BACKEND=redsi) into a running app
        # with a per-process cache while the operator believed it was in Redis.
        raise ValueError(
            f"Unknown cache backend '{backend}'. Valid backends: "
            "memory, file, redis, valkey, memcached, mongodb, database."
        )

    # Graceful degradation: if the configured backend's driver is missing or the
    # service is unreachable, fall back to the file backend (persistent, zero-dep,
    # always available) rather than silently degrading to a no-op cache.
    if not be.is_available():
        try:
            from tina4_python.debug import Log
            missing_driver = be.missing_driver_message
            Log.warning(
                f"Cache backend '{backend}' is unavailable "
                f"(driver missing or service unreachable) — falling back to 'file'."
                + (f" {missing_driver}" if missing_driver else "")
            )
        except Exception:
            pass
        cache_dir = cache_dir or os.environ.get("TINA4_CACHE_DIR", "data/cache")
        return _FileBackend(cache_dir=cache_dir, max_entries=max_entries)
    return be


# ── Shared response-cache backend ─────────────────────────────────

_response_backend: _CacheBackend | None = None


def _get_response_backend() -> _CacheBackend:
    """The backend every default ResponseCache shares.

    Memoised at module level so a dispatcher that builds a fresh middleware
    instance per request still reads and writes ONE store. Mirrors Node's
    ``_getResponseBackend``.
    """
    global _response_backend
    if _response_backend is None:
        _response_backend = _create_backend()
    return _response_backend


def _reset_response_backend() -> None:
    """Drop the shared response-cache backend so the next use rebuilds it.

    Test seam only — mirrors Node's ``_resetBackend()``. Production code never
    needs it; ``clear_cache()`` empties the store without rebuilding it.
    """
    global _response_backend
    _response_backend = None


# ── Cache entry (for response cache) ──────────────────────────────


class _CacheEntry:
    """Single cached response."""
    __slots__ = ("body", "content_type", "status_code", "expires_at", "vary", "vary_values")

    def __init__(self, body: str, content_type: str, status_code: int, expires_at: float,
                 vary: list | None = None, vary_values: dict | None = None):
        self.body = body
        self.content_type = content_type
        self.status_code = status_code
        self.expires_at = expires_at
        # RFC 9111 s4.1 — the field names the origin nominated, and the values
        # they had on the request that caused this response to be stored.
        self.vary = vary or []
        self.vary_values = vary_values or {}

    def to_dict(self) -> dict:
        """Plain JSON-serialisable form, so every backend can round-trip it."""
        return {
            "body": self.body,
            "content_type": self.content_type,
            "status_code": self.status_code,
            "expires_at": self.expires_at,
            "vary": self.vary,
            "vary_values": self.vary_values,
        }

    @classmethod
    def from_dict(cls, data):
        """Rebuild from whatever a backend handed back, or None if unusable."""
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict) or "body" not in data:
            return None
        return cls(
            body=data.get("body", ""),
            content_type=data.get("content_type", "application/json"),
            status_code=int(data.get("status_code", 200)),
            expires_at=float(data.get("expires_at", 0.0)),
            vary=data.get("vary") or [],
            vary_values=data.get("vary_values") or {},
        )


# Response directives that let a SHARED cache store a response to a request
# carrying Authorization (RFC 9111 s3.5).
_SHARED_CACHE_DIRECTIVES = ("public", "s-maxage", "must-revalidate")


def _header_value(carrier, name: str) -> str | None:
    """Case-insensitive header lookup on a request or response, or None.

    Handles both shapes the framework uses: the ``Request``'s ``headers`` dict
    and the ``Response``'s ``_headers`` list of ``(name, value)`` pairs. Reading
    only the dict form made every Vary/Cache-Control check silently no-op on a
    real response.
    """
    target = name.lower()
    headers = getattr(carrier, "headers", None)
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == target:
                return str(value)
    pairs = getattr(carrier, "_headers", None)
    if isinstance(pairs, (list, tuple)):
        for pair in pairs:
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and str(pair[0]).lower() == target:
                return str(pair[1])
    return None


def _vary_fields(response) -> list:
    """The lower-cased field names in a response's Vary header."""
    raw = _header_value(response, "Vary")
    if not raw:
        return []
    return [f.strip().lower() for f in raw.split(",") if f.strip()]


def _cache_control_tokens(carrier) -> set:
    """The Cache-Control directive names on a request or response, lowercased.

    Parsed as comma-separated tokens with any ``=value`` stripped, rather than by
    substring search, so ``no-cache="Set-Cookie"`` is recognised as ``no-cache``
    and a directive name never matches as a fragment of a longer one.
    """
    raw = _header_value(carrier, "Cache-Control") or ""
    return {token.split("=", 1)[0].strip().lower() for token in raw.split(",") if token.strip()}


def _credential_hash(request) -> "str | None":
    """A hash of the credentials a request carries, or None for an anonymous one.

    ADR-0020 rule 1 (amended 2026-12-05): a stored response to a request that
    carried credentials is only ever served to that same credential. The
    credentials are the Authorization header (a Bearer token or the API key)
    and a session that holds an authenticated identity: a live SSO identity or
    a login token, the same two session slots the auth gate reads. Only this
    SHA-256 digest enters the cache key, never the raw value. A cookie whose
    session holds neither is anonymous, and its responses keep the old rules.
    """
    parts = []
    authorization = _header_value(request, "Authorization")
    if authorization is not None:
        parts.append("authorization\0" + authorization)
    session = getattr(request, "session", None)
    if session is not None and hasattr(session, "get"):
        if session.get("_tina4_sso") or session.get("token"):
            session_id = getattr(session, "session_id", None)
            if session_id:
                parts.append("session\0" + str(session_id))
    if not parts:
        return None
    return hashlib.sha256(("tina4-response-cache\0" + "\0".join(parts)).encode("utf-8")).hexdigest()


def _shared_cache_allowed(response) -> bool:
    """Does the response carry a directive that lets a shared cache store it?"""
    cc = (_header_value(response, "Cache-Control") or "").lower()
    return any(directive in cc for directive in _SHARED_CACHE_DIRECTIVES)


def _freshness_lifetime(response) -> "int | None":
    """The response's own freshness lifetime in seconds, for a SHARED cache.

    RFC 9111 s4.2.1: ``s-maxage`` first, then ``max-age``, then ``Expires``.
    None when the response states none, which leaves the cache's configured
    TTL to decide. A value that cannot be read counts as already stale (0):
    s4.2.1 asks a cache to treat invalid freshness information as stale, and
    s5.3 says an ``Expires`` that is not a valid date ("0" above all) is in
    the past.

    The cache can neither revalidate nor serve a stale response (s4.2.4), so
    an entry never outlives this lifetime and a response that is stale on
    arrival (``max-age=0``, ``s-maxage=0``, ``Expires: 0``) is not stored at
    all, whatever ``public`` or ``must-revalidate`` says.
    """
    directives = _cache_control_values(response)
    for name in ("s-maxage", "max-age"):
        if name in directives:
            value = directives[name]
            return int(value) if value.isascii() and value.isdigit() else 0
    expires = _header_value(response, "Expires")
    return None if expires is None else _seconds_until(expires)


def _cache_control_values(carrier) -> dict:
    """The Cache-Control directives as ``{name: value}``; the first of a repeat wins."""
    directives: dict = {}
    for token in (_header_value(carrier, "Cache-Control") or "").split(","):
        name, _, value = token.partition("=")
        name = name.strip().lower()
        if name and name not in directives:
            directives[name] = value.strip().strip('"')
    return directives


def _seconds_until(http_date: str) -> int:
    """Seconds from now to an HTTP-date, never below 0; 0 when it is not a date."""
    from email.utils import parsedate_to_datetime
    try:
        stamp = parsedate_to_datetime(http_date.strip()).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        return 0
    return max(0, int(stamp - time.time()))


def _store_ttl(response, cache_ttl: int) -> int:
    """How long a response may be stored: the cache's TTL cut to the response's
    own freshness lifetime. 0 means it must not be stored."""
    lifetime = _freshness_lifetime(response)
    return cache_ttl if lifetime is None else min(cache_ttl, lifetime)


# ── ResponseCache middleware ───────────────────────────────────────


class ResponseCache:
    """
    Middleware that caches GET responses using a pluggable backend.

    Cache key: method + URL (including query string). A response to a request
    that carried credentials (Authorization, or a session holding a signed-in
    identity) is stored under that key plus a hash of the credentials, so only
    the same credentials are ever served it (ADR-0020 rule 1).
    Configurable via constructor kwargs or environment variables.

    Parameters
    ----------
    ttl : int
        Time-to-live in seconds for each cached entry.
        Falls back to ``TINA4_CACHE_TTL`` env var, then 60.
    max_entries : int
        Maximum number of entries to keep.
        Falls back to ``TINA4_CACHE_MAX_ENTRIES`` env var, then 1000.
    status_codes : list[int]
        Only cache responses with these status codes. Default: ``[200]``.
    cleanup_interval : float
        Seconds between automatic sweeps of expired entries. Default: 30.
    backend : str
        Cache backend: ``memory`` | ``redis`` | ``file``.
        Falls back to ``TINA4_CACHE_BACKEND`` env var, then ``memory``.
    cache_url : str
        Redis URL. Falls back to ``TINA4_CACHE_URL``.
    """

    def __init__(
        self,
        ttl: int | None = None,
        max_entries: int | None = None,
        status_codes: list[int] | None = None,
        cleanup_interval: float = 30.0,
        backend: str | None = None,
        cache_url: str | None = None,
    ):
        env_ttl = os.environ.get("TINA4_CACHE_TTL")
        env_max = os.environ.get("TINA4_CACHE_MAX_ENTRIES")

        self.ttl: int = ttl if ttl is not None else (int(env_ttl) if env_ttl else 60)
        self.max_entries: int = max_entries if max_entries is not None else (int(env_max) if env_max else 1000)
        self.status_codes: set[int] = set(status_codes or [200])
        self._cleanup_interval: float = cleanup_interval

        # The backend stores the cached RESPONSES too, so a redis/valkey/
        # memcached/mongodb/database backend distributes them across workers
        # and instances (parity with PHP/Ruby/Node). Before 3.13.95 this object
        # was built and then never read on the request path: responses went to
        # a private per-instance dict, so TINA4_CACHE_BACKEND=redis reported
        # "redis" while two workers — and even two ResponseCache instances in
        # one process — shared nothing.
        #
        # With no explicit backend the module-level one is shared, so every
        # @middleware(ResponseCache) route hits the same store even when the
        # dispatcher builds a fresh instance per request (mirrors Node's
        # memoised _getResponseBackend). An explicit backend/URL gets its own.
        if backend is not None or cache_url is not None or max_entries is not None:
            self._backend = _create_backend(
                backend=backend,
                url=cache_url,
                max_entries=self.max_entries,
            )
        else:
            self._backend = _get_response_backend()

        self._lock = threading.Lock()
        self._hits: int = 0
        self._misses: int = 0

    # ── Middleware interface ──────────────────────────────────────

    def before_cache(self, request, response):
        """
        Middleware hook (before_* convention).

        If a valid cached entry exists for this GET request, return the
        cached response immediately. Otherwise let the request continue.
        """
        if self.ttl <= 0:
            return request, response

        method = getattr(request, "method", "GET")
        if method.upper() != "GET":
            return request, response

        # A caller with credentials reads its own entry first. An entry stored
        # for an anonymous request is public by construction and is still
        # served to it (ADR-0020 rule 1); an entry stored for one credential is
        # never served to anyone else, because no other caller can build its key.
        keys = [self.cache_key(request)]
        if _credential_hash(request) is not None:
            keys.insert(0, self._stored_key(request))
        entry = None
        for cache_key in keys:
            entry = _CacheEntry.from_dict(self._backend.get(cache_key))
            if entry is not None and time.time() < entry.expires_at and self._vary_matches(entry, request):
                break
            entry = None

        if entry is not None:
            with self._lock:
                self._hits += 1
            remaining = max(0, int(round(entry.expires_at - time.time())))
            # Replayed with the type it was stored with: a cached page stays
            # HTML and cached JSON stays JSON (a str alone is text/plain).
            hit_response = response(entry.body, entry.status_code, entry.content_type or None)
            self._set_cache_headers(hit_response, "HIT", remaining)
            # Returning the Response OBJECT is what answers - see the before
            # table in Middleware.apply_before_result (ADR-0045): a Response
            # answers at ANY status. The (request, response) pair only
            # continues, so the handler would still run and the cache would
            # never save a single call.
            return hit_response

        with self._lock:
            self._misses += 1
        return request, response

    def after_cache(self, request, response):
        """
        Middleware hook (after_* convention).

        Capture the response body and cache it if the status code is
        in the allowed set.

        The key is RECOMPUTED from the request rather than read off a tag the
        before-hook wrote: the framework ``Request`` uses ``__slots__``, so
        tagging it raised ``AttributeError`` on every real request and the
        middleware never worked outside the test stubs.
        """
        if self.ttl <= 0:
            return None

        method = getattr(request, "method", "GET")
        if method.upper() != "GET":
            return None

        # This response came OUT of the cache — the after pass still runs on a
        # short-circuit (by design, so audit/header hooks fire), so without this
        # the HIT would be re-stored and its X-Cache header overwritten to MISS.
        if _header_value(response, "X-Cache") == "HIT":
            return None

        route_ttl = self._get_route_ttl(request)
        cache_ttl = route_ttl if route_ttl is not None else self.ttl
        if cache_ttl <= 0:
            return None

        status_code = self._extract_status(response)
        if status_code not in self.status_codes:
            return None

        if not self._may_store(request, response):
            return None

        cache_ttl = _store_ttl(response, cache_ttl)
        if cache_ttl <= 0:
            return None

        vary = _vary_fields(response)
        entry = _CacheEntry(
            body=self._extract_body(response),
            content_type=self._extract_content_type(response),
            status_code=status_code,
            expires_at=time.time() + cache_ttl,
            vary=vary,
            vary_values={field: _header_value(request, field) for field in vary},
        )
        self._backend.set(self._stored_key(request), entry.to_dict(), cache_ttl)

        # The handler ran for this request → MISS. Advertise the TTL the
        # entry was just stored with so clients can see how long the next
        # HIT will live.
        self._set_cache_headers(response, "MISS", cache_ttl)

        return None

    # ── RFC 9111 conformance ─────────────────────────────────────

    @staticmethod
    def _may_store(request, response) -> bool:
        """May a SHARED cache store this response? (RFC 9111 s3, s4.1)

        Two normative constraints are enforced here:

        * s3 — "if the cache is shared: the Authorization header field is not
          present in the request ... or a response directive is present that
          explicitly allows shared caching". Without this, a response built for
          one authenticated caller is replayed to every later caller of the same
          URL, because the key is method + URL only.
        * s4.1 — "A stored response with a Vary header field value containing a
          member '*' always fails to match", so storing one is pointless.

        The same s3 reasoning applies to two cases the Authorization check alone
        does not cover, and both were storable before 3.13.108:

        * ``no-store`` forbids storage in any cache and ``private`` forbids it in
          a shared one. Neither was honoured, so a handler had no way at all to
          keep a response out of this cache — setting the correct standard header
          did nothing.
        * A caller identified by a session cookie is as specific as one carrying
          Authorization, and Tina4's own session mechanism IS a cookie. Because
          the key is method + URL, storing such a response replays one signed-in
          user's page to whoever asks for that URL next. A response that installs
          a session is per-user by construction for the same reason, whether it
          already carries the Set-Cookie or the session is about to add it.

        Both cookie cases stay cacheable when the response opts in explicitly with
        a shared-cache directive, which is how a genuinely public page served to
        cookie-bearing browsers keeps its hit rate.
        """
        if "*" in _vary_fields(response):
            return False
        # A page carrying a form token bound to the visitor's CSRF cookie is
        # never stored, whatever its headers say: every later visitor would be
        # handed the first visitor's token and get 403 (ADR-0119 s6).
        from tina4_python.core import csrf_cookie
        if csrf_cookie.in_use():
            return False
        directives = _cache_control_tokens(response)
        if directives & {"no-store", "private", "no-cache"}:
            return False
        if _header_value(request, "Authorization") is not None:
            return _shared_cache_allowed(response)
        if _header_value(request, "Cookie") is not None:
            return _shared_cache_allowed(response)
        if _header_value(response, "Set-Cookie") is not None:
            return _shared_cache_allowed(response)
        # The session cookie is added after this check, so a response that is
        # about to install one carries no Set-Cookie yet: a request that came
        # without a cookie and leaves its session holding data (a form token
        # bound to it marks it) is that case.
        session = getattr(request, "session", None)
        if session is not None and not session.is_fresh():
            return _shared_cache_allowed(response)
        return True

    @staticmethod
    def _vary_matches(entry, request) -> bool:
        """Do the nominated request headers match the ones that were stored?

        RFC 9111 s4.1 — the cache MUST NOT use a stored response unless every
        request header field nominated by its Vary value matches. An absent
        field only matches an absent field.
        """
        for field in entry.vary:
            if _header_value(request, field) != entry.vary_values.get(field):
                return False
        return True

    def cache_key(self, request) -> str:
        """The cache key for a request: method + URL + sorted query params."""
        url = getattr(request, "url", "/")
        params = getattr(request, "params", None)
        if params:
            qs = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
            return f"GET:{url}?{qs}"
        return f"GET:{url}"

    def _stored_key(self, request) -> str:
        """The key a response to this request is stored under.

        The URL key for an anonymous request; for one with credentials, the URL
        key plus a hash of those credentials (see ``_credential_hash``), so the
        entry can only be found again by a request carrying the same ones.
        """
        credential = _credential_hash(request)
        if credential is None:
            return self.cache_key(request)
        return f"{self.cache_key(request)}#credential={credential}"

    # ── Public API ───────────────────────────────────────────────

    def cache_stats(self) -> dict:
        """Return cache statistics.

        Returns
        -------
        dict
            ``{"hits": int, "misses": int, "size": int, "backend": str}``
        """
        with self._lock:
            hits, misses = self._hits, self._misses
        stats = self._backend.stats()
        return {
            "hits": hits,
            "misses": misses,
            "size": stats.get("size", 0),
            "backend": self._backend.name(),
        }

    def sweep(self) -> int:
        """Remove all expired entries. Returns count removed."""
        return self._backend.sweep() if hasattr(self._backend, "sweep") else 0

    def clear_cache(self) -> None:
        """Flush all cached entries and reset stats."""
        with self._lock:
            self._hits = 0
            self._misses = 0
        self._backend.clear()

    # ── Internal helpers ─────────────────────────────────────────

    @staticmethod
    def _set_cache_headers(response, status: str, ttl: int) -> None:
        """Set ``X-Cache`` / ``X-Cache-TTL`` on the outgoing response.

        ``status`` is ``"HIT"`` (served from cache) or ``"MISS"`` (handler
        ran). ``ttl`` is the entry's remaining seconds on a HIT, or the
        configured TTL on a MISS. We deliberately do NOT emit
        ``Cache-Control`` — browser-cache directives are the app's call.

        Works with the framework ``Response`` (``add_header``) and with any
        object exposing a ``headers`` dict, so middleware stubs and other
        response shapes keep working.
        """
        if response is None:
            return
        headers = {"X-Cache": status, "X-Cache-TTL": str(int(ttl))}
        setter = getattr(response, "add_header", None) or getattr(response, "header", None)
        if callable(setter):
            for name, value in headers.items():
                setter(name, value)
            return
        existing = getattr(response, "headers", None)
        if isinstance(existing, dict):
            existing.update(headers)

    @staticmethod
    def _get_route_ttl(request) -> int | None:
        """The per-route TTL from ``@cached(max_age=N)``, or None.

        Read off the matched handler, which the dispatcher attaches to the
        request as ``_handler``. ``@cached`` stamps ``_cache_max_age`` on the
        function; nothing read it before, so the decorator was inert and the
        documented per-route override did nothing. ``_route_meta`` is still
        honoured for callers that supply one, but it can never exist on a real
        ``Request`` (``__slots__``), which is why the handler is the source.
        """
        handler = getattr(request, "_handler", None)
        max_age = getattr(handler, "_cache_max_age", None)
        if max_age is not None:
            return int(max_age)
        meta = getattr(request, "_route_meta", None)
        if meta and "cache_max_age" in meta:
            return int(meta["cache_max_age"])
        return None

    @staticmethod
    def _extract_status(response) -> int:
        """Best-effort extraction of the HTTP status code from the response."""
        if hasattr(response, "status_code"):
            return int(response.status_code)
        if hasattr(response, "http_code"):
            return int(response.http_code)
        return 200

    @staticmethod
    def _extract_body(response) -> str:
        """Best-effort extraction of the response body.

        The framework ``Response`` holds bytes; ``str(b'{"n":1}')`` yields the
        literal ``b'{"n":1}'``, which is what a HIT would then replay to the
        client. Decode instead.
        """
        body = getattr(response, "body", None)
        if body is None:
            body = getattr(response, "content", None)
        if body is None:
            return str(response)
        if isinstance(body, (bytes, bytearray)):
            return bytes(body).decode("utf-8", errors="replace")
        return body if isinstance(body, str) else str(body)

    @staticmethod
    def _extract_content_type(response) -> str:
        """Best-effort extraction of the content type."""
        if hasattr(response, "content_type"):
            return str(response.content_type or "")
        if hasattr(response, "headers") and isinstance(response.headers, dict):
            for key, val in response.headers.items():
                if key.lower() == "content-type":
                    return str(val)
        return "application/json"

    def _cleanup_expired(self) -> None:
        """Drop expired entries from the backend."""
        self._backend.sweep()


# ── Module-level direct cache API (backend-aware) ─────────────────

_default_backend: _CacheBackend | None = None
_default_cache: ResponseCache | None = None
_default_ttl: int | None = None


def _get_backend() -> _CacheBackend:
    """Lazily create a module-level default backend instance."""
    global _default_backend
    if _default_backend is None:
        _default_backend = _create_backend()
    return _default_backend


def _get_default_ttl() -> int:
    """Get the default TTL from env or 60."""
    global _default_ttl
    if _default_ttl is None:
        env_ttl = os.environ.get("TINA4_CACHE_TTL")
        _default_ttl = int(env_ttl) if env_ttl else 60
    return _default_ttl


def _get_default() -> ResponseCache:
    """Lazily create a module-level default cache instance."""
    global _default_cache
    if _default_cache is None:
        _default_cache = ResponseCache()
    return _default_cache


# ── Direct cache functions (same across all 4 languages) ──────────


def cache_get(key: str):
    """Get a value from the cache by key. Returns None on miss."""
    return _get_backend().get(key)


def cache_set(key: str, value, ttl: int | None = None):
    """Store a value in the cache with optional TTL (seconds)."""
    effective_ttl = ttl if ttl is not None else _get_default_ttl()
    _get_backend().set(key, value, effective_ttl)


def cache_delete(key: str) -> bool:
    """Delete a key from the cache. Returns True if it existed."""
    return _get_backend().delete(key)


def sweep() -> int:
    """Remove expired entries from the cache. Returns count removed."""
    return _get_backend().sweep() if hasattr(_get_backend(), "sweep") else 0


def cache_clear():
    """Clear all entries from the cache."""
    _get_backend().clear()


def cache_stats() -> dict:
    """Return cache statistics from the active backend."""
    return _get_backend().stats()


# ── Legacy convenience functions ──────────────────────────────────


def clear_cache() -> None:
    """Flush the default ResponseCache instance (legacy API)."""
    _get_default().clear_cache()
