# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Memcached Session Handler — zero-dependency text protocol over TCP.
"""
Memcached session handler.

Memcached was already one of the seven CACHE backends in all four frameworks but
was NOT a session backend in any of them, even though it is the classic PHP
session store. This closes that gap.

Speaks the memcached TEXT protocol directly over a socket, so there is no client
dependency — the same zero-dependency choice the Redis/Valkey handlers make.

BACKEND-FAILURE POLICY. A genuine key miss returns ``{}`` silently (no session
yet is normal). A TRANSPORT failure — server unreachable, connection dropped
mid-reply, a protocol error — RAISES, so the Session layer can log-loud and
degrade. Collapsing the two is how a dead cache silently logs every user out.

Memcached has no persistence and no replication: a restart drops every session.
That is a deliberate trade (it is a cache), and it is why file/database remain
the defaults.

Environment variables:
    TINA4_SESSION_MEMCACHED_HOST   — hostname (default: localhost)
    TINA4_SESSION_MEMCACHED_PORT   — port (default: 11211)
    TINA4_SESSION_MEMCACHED_PREFIX — key prefix (default: tina4:session:)
    TINA4_SESSION_TTL              — session TTL in seconds (default: 3600)
"""
import hashlib
import json
import os
import socket
import time

from tina4_python.session import SessionHandler, session_ttl

# Memcached rejects a key over 250 bytes or containing a space/control char.
# A session id is normally short hex, but the prefix is caller-supplied, so any
# key that could exceed the limit is hashed rather than truncated — truncating
# would let two different sessions collide on one key.
_MAX_KEY_BYTES = 250

# memcached's exptime field changes meaning at 30 days: at or below this it is
# RELATIVE seconds, above it the server reads an ABSOLUTE UNIX TIMESTAMP. See
# MemcachedSessionHandler._exptime for why we convert instead of clamping.
_MAX_RELATIVE_EXPTIME = 2592000


class MemcachedSessionHandler(SessionHandler):
    """Memcached-backed session handler with native TTL expiry."""

    def __init__(self, **config):
        self._host = config.get("host", os.environ.get("TINA4_SESSION_MEMCACHED_HOST", "localhost"))
        self._port = int(config.get("port", os.environ.get("TINA4_SESSION_MEMCACHED_PORT", "11211")))
        self._prefix = config.get("prefix", os.environ.get("TINA4_SESSION_MEMCACHED_PREFIX", "tina4:session:"))
        self._ttl = int(config["ttl"]) if "ttl" in config else session_ttl()
        self._timeout = float(config.get("timeout", 5))
        # Set once the server answers `stats` without a clock (see _server_now).
        self._server_has_no_clock = False

    def _key(self, session_id: str) -> str:
        key = f"{self._prefix}{session_id}"
        if len(key.encode()) > _MAX_KEY_BYTES or any(c.isspace() or ord(c) < 33 for c in key):
            return f"{self._prefix}{hashlib.sha256(session_id.encode()).hexdigest()}"
        return key

    def _command(self, payload: bytes, terminators: tuple[bytes, ...]) -> bytes:
        """Run one memcached command and return the raw reply.

        RAISES on any transport failure. The cache backend swallows these and
        returns b"" — correct for a cache (a miss and an outage are both "not
        cached"), wrong for a session, where an outage must be distinguishable
        from "no session yet".
        """
        sock = None
        try:
            sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
            sock.settimeout(self._timeout)
            sock.sendall(payload)
            buf = b""
            while not any(buf.endswith(t) or t in buf for t in terminators):
                chunk = sock.recv(4096)
                if not chunk:
                    raise RuntimeError("connection closed before a complete reply")
                buf += chunk
            return buf
        except Exception as exc:
            raise RuntimeError(
                f"Memcached session backend at {self._host}:{self._port} failed: {exc}"
            ) from exc
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    # ── SessionHandler Interface ─────────────────────────────────

    def read(self, session_id: str) -> dict:
        """Return the stored session, or {} for a genuine miss."""
        resp = self._command(f"get {self._key(session_id)}\r\n".encode(), (b"END\r\n",))
        if not resp.startswith(b"VALUE"):
            return {}                      # genuine miss — not an error
        try:
            header, rest = resp.split(b"\r\n", 1)
            nbytes = int(header.split()[3])
            return json.loads(rest[:nbytes].decode())
        except (ValueError, IndexError, json.JSONDecodeError):
            # A corrupt/unparseable value is treated as no session rather than
            # crashing the request; the next write replaces it.
            return {}

    @staticmethod
    def _exptime(ttl: int, server_now: int) -> int:
        """Convert a ttl in SECONDS to memcached's dual-meaning exptime field.

        memcached documents exptime as RELATIVE seconds up to 2592000 (30 days),
        and as an ABSOLUTE UNIX TIMESTAMP for anything larger. Sending a raw ttl
        of 2592001 therefore does not mean "30 days and one second" - it means
        1970-01-31, which is already past, so the item expires the instant it is
        stored. memcached still replies STORED, so the write looks fine and the
        very next read is a miss: a silent logout on every request.

        Measured against real memcached 1.6.45: ttl=2592000 survives, ttl=2592001
        vanishes instantly.

        We CONVERT rather than CLAMP. Clamping a 60-day session down to 30 days
        would silently shorten a lifetime the operator explicitly asked to be
        longer, which is the same class of lie in the other direction.

        The absolute stamp is ``server_now + ttl`` on memcached's OWN clock
        (see _server_now), never this host's: memcached judges it against its
        own "now" (start time plus a monotonic tick), which drifts from the wall
        clock - measured 3s behind on a CI runner, 118-124s on Docker Desktop.
        """
        if ttl > _MAX_RELATIVE_EXPTIME:
            return server_now + ttl
        return ttl

    def _server_now(self) -> int:
        """memcached's own "now": ``stats`` -> ``STAT time <unix seconds>``.

        Read on every write that needs an absolute exptime (a slow server clock
        drifts away from any offset measured once); a write at or below 30 days
        never pays for it. A server that answers without a time (a proxy that
        does not forward ``stats``) falls back to this host's clock and is not
        asked again. A transport failure raises, as every session command does.
        """
        if not self._server_has_no_clock:
            reply = self._command(b"stats\r\n", (b"END\r\n", b"ERROR\r\n"))
            for line in reply.split(b"\r\n"):
                parts = line.split()
                if len(parts) == 3 and parts[:2] == [b"STAT", b"time"] and parts[2].isdigit():
                    return int(parts[2])
            self._server_has_no_clock = True
        return int(time.time())

    def write(self, session_id: str, data: dict, ttl: int = 0):
        """Store the session with a TTL (0 falls back to TINA4_SESSION_TTL)."""
        self._store("set", session_id, data, ttl)

    def update(self, session_id: str, data: dict, ttl: int = 0) -> bool:
        """`replace`: the server writes only a key that is still there."""
        return self._store("replace", session_id, data, ttl)

    def _store(self, verb: str, session_id: str, data: dict, ttl: int) -> bool:
        ttl = ttl if ttl > 0 else self._ttl
        server_now = self._server_now() if ttl > _MAX_RELATIVE_EXPTIME else 0
        effective_ttl = self._exptime(ttl, server_now)
        payload = json.dumps(data, default=str).encode()
        cmd = f"{verb} {self._key(session_id)} 0 {effective_ttl} {len(payload)}\r\n".encode()
        resp = self._command(cmd + payload + b"\r\n", (b"STORED\r\n", b"ERROR\r\n",
                                                       b"SERVER_ERROR", b"CLIENT_ERROR"))
        if verb == "replace" and resp.startswith(b"NOT_STORED"):
            return False
        if not resp.startswith(b"STORED"):
            raise RuntimeError(f"Memcached did not store the session: {resp[:80]!r}")
        return True

    def destroy(self, session_id: str):
        """Delete the session. A key that was already gone is not an error."""
        self._command(
            f"delete {self._key(session_id)}\r\n".encode(),
            (b"DELETED\r\n", b"NOT_FOUND\r\n", b"ERROR\r\n"),
        )

    def gc(self, max_lifetime: int):
        """No-op — memcached expires keys itself via the TTL set on write."""
        pass

    def close(self):
        """No-op — each command uses its own short-lived connection."""
        pass
