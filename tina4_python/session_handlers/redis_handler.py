# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Redis Session Handler — Redis via `redis` package or raw RESP protocol.
"""
Redis session handler. Uses the `redis` package if available, falls back to
raw RESP protocol over TCP sockets (zero dependencies).

Environment variables:
    TINA4_SESSION_REDIS_HOST     — hostname (default: localhost)
    TINA4_SESSION_REDIS_PORT     — port (default: 6379)
    TINA4_SESSION_REDIS_PASSWORD — password (default: none)
    TINA4_SESSION_REDIS_DB       — database number (default: 0)
    TINA4_SESSION_REDIS_PREFIX   — key prefix (default: tina4:session:)
    TINA4_SESSION_TTL            — session TTL in seconds (default: 3600)
"""
import json
import os
import socket

from tina4_python.session import SessionHandler, session_ttl


class RedisSessionHandler(SessionHandler):
    """Redis-backed session handler with TTL support.

    Uses `redis` package when available, raw RESP protocol as fallback.

    Valkey is wire-compatible with Redis, so ValkeySessionHandler subclasses this
    and only changes the env-var prefix and the brand word in messages -- the RESP
    protocol logic below is shared, not duplicated.
    """

    # Subclasses (Valkey) override these two; every method below is inherited.
    _ENV = "REDIS"
    _BRAND = "Redis"

    def __init__(self, **config):
        env = self._ENV
        self._host = config.get("host", os.environ.get(f"TINA4_SESSION_{env}_HOST", "localhost"))
        self._port = int(config.get("port", os.environ.get(f"TINA4_SESSION_{env}_PORT", "6379")))
        self._password = config.get("password") or os.environ.get(f"TINA4_SESSION_{env}_PASSWORD") or None
        self._db = int(config.get("db", os.environ.get(f"TINA4_SESSION_{env}_DB", "0")))
        self._ttl = int(config["ttl"]) if "ttl" in config else session_ttl()
        self._prefix = config.get(
            "prefix", os.environ.get(f"TINA4_SESSION_{env}_PREFIX", "tina4:session:")
        )

        self._redis_client = None
        self._use_redis_pkg = False

        # Raw socket state
        self._socket: socket.socket | None = None

        # Try redis package first
        try:
            import redis as redis_pkg
            self._redis_client = redis_pkg.Redis(
                host=self._host,
                port=self._port,
                db=self._db,
                password=self._password,
                decode_responses=True,
            )
            self._use_redis_pkg = True
        except ImportError:
            pass

    def _key(self, session_id: str) -> str:
        return f"{self._prefix}{session_id}"

    # ── SessionHandler Interface ─────────────────────────────────

    def read(self, session_id: str) -> dict:
        """Read session data by session ID."""
        if self._use_redis_pkg:
            data = self._redis_client.get(self._key(session_id))
            if data is None:
                return {}
            try:
                return json.loads(data)
            except json.JSONDecodeError:
                return {}
        else:
            self._ensure_connected()
            data = self._send_command("GET", self._key(session_id))
            if data is None:
                return {}
            try:
                return json.loads(data)
            except json.JSONDecodeError:
                return {}

    def write(self, session_id: str, data: dict, ttl: int = 0):
        """Write session data with TTL."""
        effective_ttl = ttl if ttl > 0 else self._ttl
        payload = json.dumps(data, default=str)
        key = self._key(session_id)

        if self._use_redis_pkg:
            if effective_ttl > 0:
                self._redis_client.setex(key, effective_ttl, payload)
            else:
                self._redis_client.set(key, payload)
        else:
            self._ensure_connected()
            if effective_ttl > 0:
                self._send_command("SETEX", key, str(effective_ttl), payload)
            else:
                self._send_command("SET", key, payload)

    def update(self, session_id: str, data: dict, ttl: int = 0) -> bool:
        """SET ... XX: the server writes only a key that is still there."""
        effective_ttl = ttl if ttl > 0 else self._ttl
        expiry = ["EX", str(effective_ttl)] if effective_ttl > 0 else []
        command = ["SET", self._key(session_id), json.dumps(data, default=str), *expiry, "XX"]
        if self._use_redis_pkg:
            return bool(self._redis_client.execute_command(*command))
        self._ensure_connected()
        return self._send_command(*command) is not None

    def destroy(self, session_id: str):
        """Delete a session."""
        if self._use_redis_pkg:
            self._redis_client.delete(self._key(session_id))
        else:
            self._ensure_connected()
            self._send_command("DEL", self._key(session_id))

    def gc(self, max_lifetime: int):
        """Garbage collection. Redis handles TTL automatically."""
        pass

    def close(self):
        """Close the connection."""
        if self._use_redis_pkg:
            if self._redis_client:
                self._redis_client.close()
        else:
            self._close_raw()

    # ── Raw RESP Protocol Implementation ─────────────────────────

    def _ensure_connected(self):
        if self._socket is None:
            self._connect_raw()

    def _connect_raw(self):
        self._socket = socket.create_connection((self._host, self._port), timeout=10)
        self._socket.settimeout(30)

        if self._password:
            result = self._send_command("AUTH", self._password)
            if result != "OK":
                raise RuntimeError(f"{self._BRAND} authentication failed")

        if self._db > 0:
            result = self._send_command("SELECT", str(self._db))
            if result != "OK":
                raise RuntimeError(f"{self._BRAND} SELECT database {self._db} failed")

    def _close_raw(self):
        if self._socket:
            try:
                self._send_command("QUIT")
            except (OSError, ConnectionError):
                pass
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

    def _send_command(self, *args: str):
        """Send a RESP command and read the reply.

        A bulk string's length is its length in BYTES. Counting characters
        broke every command once a password or key prefix held a non-ASCII
        character: the server read the wrong number of bytes.
        """
        cmd = f"*{len(args)}\r\n".encode("ascii")
        for arg in args:
            data = str(arg).encode("utf-8")
            cmd += b"$" + str(len(data)).encode("ascii") + b"\r\n" + data + b"\r\n"
        self._socket.sendall(cmd)
        return self._read_reply()

    def _read_reply(self):
        """Read a RESP reply from the socket."""
        line = self._read_line()
        reply_type = line[0]
        data = line[1:]

        if reply_type == "+":
            return data
        elif reply_type == "-":
            raise RuntimeError(f"{self._BRAND} error: {data}")
        elif reply_type == ":":
            return int(data)
        elif reply_type == "$":
            length = int(data)
            if length == -1:
                return None
            value = self._recv_exact(length + 2)  # +2 for \r\n
            return value[:length].decode("utf-8")
        elif reply_type == "*":
            count = int(data)
            if count == -1:
                return None
            result = []
            for _ in range(count):
                result.append(self._read_reply())
            return result
        else:
            raise RuntimeError(f"Unknown RESP reply type: {reply_type}")

    def _read_line(self) -> str:
        """Read a line terminated by \\r\\n."""
        line = b""
        while True:
            char = self._socket.recv(1)
            if not char:
                raise RuntimeError(f"Connection closed while reading from {self._BRAND}")
            if char == b"\r":
                self._socket.recv(1)  # consume \n
                break
            line += char
        return line.decode("utf-8")

    def _recv_exact(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self._socket.recv(n - len(data))
            if not chunk:
                raise RuntimeError(f"Connection closed while reading {self._BRAND} data")
            data += chunk
        return data
