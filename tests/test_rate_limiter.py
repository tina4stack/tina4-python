# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tests for tina4_python.core.middleware.RateLimiter (v3)
import time
import pytest
from tina4_python.core.middleware import RateLimiter
from tina4_python.core.response import Response


def _hdr(resp):
    return {name.lower(): value for name, value in resp._headers}


@pytest.fixture
def clean_rate_env(monkeypatch):
    """Remove rate limiter env vars so defaults apply."""
    monkeypatch.delenv("TINA4_RATE_LIMIT", raising=False)
    monkeypatch.delenv("TINA4_RATE_WINDOW", raising=False)


class TestRateLimiterDefaults:

    def test_default_limit(self, clean_rate_env):
        # ADR-0049: off by default; when switched on the default is 240 per 60s.
        rl = RateLimiter()
        assert rl.limit == 240

    def test_default_window(self, clean_rate_env):
        rl = RateLimiter()
        assert rl.window == 60


class TestRateLimiterEnvConfig:

    def test_custom_limit(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "50")
        rl = RateLimiter()
        assert rl.limit == 50

    def test_custom_window(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_WINDOW", "30")
        rl = RateLimiter()
        assert rl.window == 30


class TestRateLimiterCheck:

    def test_first_request_allowed(self, clean_rate_env):
        rl = RateLimiter()
        allowed, info = rl.check("192.168.1.1")
        assert allowed is True

    def test_info_has_limit_field(self, clean_rate_env):
        rl = RateLimiter()
        _, info = rl.check("192.168.1.1")
        assert "limit" in info
        assert info["limit"] == 240

    def test_info_has_remaining_field(self, clean_rate_env):
        rl = RateLimiter()
        _, info = rl.check("192.168.1.1")
        assert "remaining" in info

    def test_info_has_reset_field(self, clean_rate_env):
        rl = RateLimiter()
        _, info = rl.check("192.168.1.1")
        assert "reset" in info

    def test_info_has_window_field(self, clean_rate_env):
        rl = RateLimiter()
        _, info = rl.check("192.168.1.1")
        assert "window" in info

    def test_remaining_decreases(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "10")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        rl = RateLimiter()
        _, info1 = rl.check("10.0.0.1")
        _, info2 = rl.check("10.0.0.1")
        assert info2["remaining"] < info1["remaining"]

    def test_exceeds_limit_blocked(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "3")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        rl = RateLimiter()
        for _ in range(3):
            rl.check("10.0.0.1")
        allowed, info = rl.check("10.0.0.1")
        assert allowed is False
        assert info["remaining"] == 0

    def test_different_ips_independent(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "2")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        rl = RateLimiter()
        rl.check("10.0.0.1")
        rl.check("10.0.0.1")
        # IP 1 is at limit, IP 2 should still be allowed
        allowed, _ = rl.check("10.0.0.2")
        assert allowed is True


class TestRateLimiterHeaders:

    def test_apply_headers_sets_limit(self, clean_rate_env):
        rl = RateLimiter()
        resp = Response()
        info = {"limit": 100, "remaining": 99, "reset": 60}
        rl.apply_headers(resp, info)
        assert _hdr(resp).get("x-ratelimit-limit") == "100"

    def test_apply_headers_sets_remaining(self, clean_rate_env):
        rl = RateLimiter()
        resp = Response()
        info = {"limit": 100, "remaining": 50, "reset": 60}
        rl.apply_headers(resp, info)
        assert _hdr(resp).get("x-ratelimit-remaining") == "50"

    def test_apply_headers_sets_reset(self, clean_rate_env):
        rl = RateLimiter()
        resp = Response()
        info = {"limit": 100, "remaining": 50, "reset": 1786363030}
        rl.apply_headers(resp, info)
        assert _hdr(resp).get("x-ratelimit-reset") == "1786363030"


class TestRateLimiterCleanup:
    """A bucket that has refilled carries no state and is swept (ADR-0049)."""

    def test_cleanup_removes_expired_ips(self):
        from tina4_python.core.rate_limiter import MemoryStore
        store = MemoryStore()
        store.consume("ip:10.0.0.1", 100, 1, 0.0, 1786363000.0)
        # one token back in 1/100 s; a window later the sweep finds it full
        store.consume("ip:10.0.0.2", 100, 1, 10.0, 1786363010.0)
        assert store.size() == 1

    def test_cleanup_keeps_active_ips(self):
        from tina4_python.core.rate_limiter import MemoryStore
        store = MemoryStore()
        store.consume("ip:10.0.0.9", 100, 60, 0.0, 1786363000.0)   # full again at 0.6s
        for _ in range(50):
            store.consume("ip:10.0.0.1", 100, 60, 59.0, 1786363059.0)  # full again at 89s
        store.consume("ip:10.0.0.2", 100, 60, 60.0, 1786363060.0)  # the next sweep
        assert store.size() == 2


class TestRateLimiterEnforcement:
    """Lock the enforcement entry points, not just check()/apply_headers().

    RateLimiter.apply() holds the enforcement path, and the two before_rate_limit
    staticmethods (the class-based middleware entry points) delegate to it. These
    entry points had no coverage before, so a refactor could quietly stop
    returning the 429 with nothing going red. Real Response object, plain request
    holder — no doubles.
    """

    def _request(self, ip="10.0.0.1"):
        import types
        return types.SimpleNamespace(ip=ip)

    def test_apply_allows_under_limit(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "3")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        rl = RateLimiter()
        resp = Response()
        _, out = rl.apply(self._request(), resp)
        assert out.status_code == 200
        assert _hdr(resp).get("x-ratelimit-limit") == "3"

    def test_apply_refuses_over_limit_with_429_and_retry_after(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "3")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        rl = RateLimiter()
        statuses = []
        for _ in range(4):
            resp = Response()
            _, out = rl.apply(self._request(), resp)
            statuses.append(out.status_code)
        assert statuses == [200, 200, 200, 429]
        # the refused response carries retry-after and the rate-limit headers
        assert _hdr(resp).get("retry-after") is not None
        assert _hdr(resp).get("x-ratelimit-remaining") == "0"

    def test_shared_before_rate_limit_refuses_over_limit(self, monkeypatch):
        monkeypatch.setenv("TINA4_RATE_LIMIT", "2")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        RateLimiter._shared_instance = None
        statuses = []
        for _ in range(3):
            resp = Response()
            _, out = RateLimiter.before_rate_limit(self._request("10.0.0.2"), resp)
            statuses.append(out.status_code)
        RateLimiter._shared_instance = None
        assert statuses == [200, 200, 429]

    def test_middleware_before_rate_limit_refuses_over_limit(self, monkeypatch):
        from tina4_python.core.middleware import RateLimiterMiddleware
        monkeypatch.setenv("TINA4_RATE_LIMIT", "2")
        monkeypatch.setenv("TINA4_RATE_WINDOW", "60")
        statuses = []
        for _ in range(3):
            resp = Response()
            _, out = RateLimiterMiddleware.before_rate_limit(self._request("10.0.0.3"), resp)
            statuses.append(out.status_code)
        assert statuses == [200, 200, 429]
