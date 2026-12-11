# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The shared provider (ADR-0049): one atomic Lua script over raw RESP, no
client library. The script is byte-identical in the four frameworks and in
rate_limit_contract.json (algorithm.redis_script).
"""
import socket
import threading

from tina4_python.core.rate_limit_config import ProviderUrl, parse_url
from tina4_python.core.rate_limit_store import MemoryStore, ProviderUnavailable, RateLimitDecision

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
