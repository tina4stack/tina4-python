# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The rate limiter's switch, its settings, what it counts, and its size.

The rules, the same in tina4-php, tina4-ruby and tina4-nodejs (where the
limiter is already on by default):

* Setting ``TINA4_RATE_LIMIT`` alone switches the limiter on; unset or empty
  means off. ``false``, ``0``, ``no`` or ``off`` switches every limiter that
  reads it off, and that is logged once (ADR-0101's off list).
* A limit or window that is not a positive whole number stops startup with a
  message naming the setting. The policy is read once, at startup.
* Health and readiness probes are never counted; every other request is,
  before route matching (a 404 counts) and before the auth gate (a failed
  sign-in counts). A route's own limiter runs after the gate.
* Addresses whose window has passed are swept once a window, and a flood of
  other addresses never resets a client's count.

Real requests through the real front controller (TestClient), no doubles.
"""
import os
import subprocess
import sys
import time

import pytest

import tina4_python.core.rate_limiter as rate_limiter_module
from tina4_python.core.middleware import RateLimiterMiddleware
from tina4_python.core.rate_limiter import RateLimitConfigError, RateLimiter
from tina4_python.core.router import get, middleware, noauth, post
from tina4_python.test_client import TestClient


class _RouteLimit:
    """A route's own limiter of 5, using the framework's hook name and RateLimiter."""

    limiter = None

    @staticmethod
    def before_rate_limit(request, response):
        return _RouteLimit.limiter.apply(request, response)


def _register_routes():
    """Register this file's routes for each test: other suites clear the router
    between tests, so routes registered once at import can be gone by now."""
    from tina4_python.core.router import Router

    if Router.match("POST", "/rl170/login")[0] is not None:
        return

    @noauth()
    @post("/rl170/login")
    async def _login(request, response):
        return response({"error": "wrong password"}, 401)

    @middleware(RateLimiterMiddleware)
    @noauth()
    @post("/rl170/registered")
    async def _registered(request, response):
        return response({"error": "wrong password"}, 401)

    @get("/rl170/page")
    async def _page(request, response):
        return response({"ok": True})

    @middleware(_RouteLimit)
    @post("/rl170/orders")
    async def _orders(request, response):
        return response({"ok": True})


def _reset():
    # getattr: the suite must import against code without these, so a red is an
    # assertion failure, not an ImportError.
    getattr(rate_limiter_module, "reset_policy", lambda: None)()
    getattr(rate_limiter_module, "_WARNED", set()).clear()
    RateLimiterMiddleware._limiter = None


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("TINA4_RATE_LIMIT", raising=False)
    monkeypatch.delenv("TINA4_RATE_WINDOW", raising=False)
    import tina4_python.core.server as server
    server._rate_limiter.reset()
    _reset()
    _register_routes()
    yield
    server._rate_limiter.reset()
    _reset()


def _statuses(count, path="/rl170/login", headers=None, method="post"):
    client = TestClient()
    seen = {}
    for i in range(count):
        if method == "post":
            status = client.post(path, json={"password": str(i)}, headers=headers).status
        else:
            status = client.get(path, headers=headers).status
        seen[status] = seen.get(status, 0) + 1
    return seen


def _logged(capfd, needle):
    output = capfd.readouterr()
    return (output.out + output.err).count(needle)


# -- the switch ------------------------------------------------------------------

def test_with_no_setting_there_is_no_limiting():
    assert 429 not in _statuses(150)


def test_an_empty_setting_is_no_setting(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "")
    assert 429 not in _statuses(150)


def test_the_limit_setting_alone_switches_limiting_on(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "5")
    assert _statuses(8) == {401: 5, 429: 3}


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "OFF", " No "])
def test_the_off_switch_turns_a_registered_limiter_off_and_says_so_once(monkeypatch, capfd, value):
    monkeypatch.setenv("TINA4_RATE_LIMIT", value)
    assert 429 not in _statuses(150, "/rl170/registered")
    assert _logged(capfd, "rate limiting disabled") == 1


# -- values that cannot work stop startup ----------------------------------------

@pytest.mark.parametrize("value", ["-1", "abc", "2.5", "5x"])
def test_a_limit_that_is_not_a_positive_number_stops_startup(monkeypatch, value):
    monkeypatch.setenv("TINA4_RATE_LIMIT", value)
    with pytest.raises(RateLimitConfigError, match="TINA4_RATE_LIMIT"):
        TestClient()


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_a_window_that_is_not_a_positive_number_stops_startup(monkeypatch, value):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "3")
    monkeypatch.setenv("TINA4_RATE_WINDOW", value)
    with pytest.raises(RateLimitConfigError, match="TINA4_RATE_WINDOW"):
        TestClient()


def test_the_limiter_class_refuses_the_same_values(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "-1")
    with pytest.raises(RateLimitConfigError, match="TINA4_RATE_LIMIT"):
        RateLimiter()


def test_a_real_boot_with_a_bad_limit_exits_naming_the_setting(tmp_path):
    env = {**os.environ, "TINA4_RATE_LIMIT": "banana", "TINA4_SECRET": "k" * 48, "TINA4_DEBUG": "false"}
    result = subprocess.run(
        [sys.executable, "-c", "from tina4_python.core.server import _bootstrap_application; _bootstrap_application()"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "TINA4_RATE_LIMIT='banana'" in result.stderr


def test_the_policy_is_read_once_at_startup(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "5")
    client = TestClient()
    monkeypatch.setenv("TINA4_RATE_LIMIT", "1000")  # not re-read per request
    seen = {}
    for i in range(8):
        status = client.post("/rl170/login", json={}).status
        seen[status] = seen.get(status, 0) + 1
    assert seen == {401: 5, 429: 3}


# -- what is counted -------------------------------------------------------------

def test_health_and_readiness_probes_are_never_counted(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "2")
    client = TestClient()
    for path in ("/__health", "/health", "/__health/", "/__ready", "/ready"):
        for _ in range(4):
            response = client.get(path)
            assert response.status != 429, f"{path} was counted"
            assert response.headers.get("x-ratelimit-limit") is None, f"{path} carried rate-limit headers"
    # The probes left the client's budget untouched: two requests still pass.
    assert [client.get("/rl170/page").status for _ in range(3)] == [200, 200, 429]


def test_a_request_with_no_route_is_counted(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "3")
    assert _statuses(5, "/rl170/nowhere", method="get") == {404: 3, 429: 2}


def test_the_global_limiter_counts_failed_sign_ins(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "5")
    _RouteLimit.limiter = RateLimiter(1000, 60)  # the route's own limiter is not what counts
    seen = _statuses(8, "/rl170/orders", headers={"Authorization": "Bearer wrong-token"})
    assert seen == {401: 5, 429: 3}


def test_a_route_limiter_counts_once_per_request_that_passes_auth(monkeypatch):
    _RouteLimit.limiter = RateLimiter(5, 60)
    from tina4_python.auth import get_token
    token = get_token({"sub": "user-1"})
    seen = _statuses(8, "/rl170/orders", headers={"Authorization": f"Bearer {token}"})
    assert seen == {200: 5, 429: 3}


# -- the table of addresses ------------------------------------------------------

def test_addresses_whose_window_has_passed_are_dropped():
    limiter = RateLimiter(5, 1)
    for i in range(500):
        limiter.check(f"2001:db8::{i:x}")
    time.sleep(1.3)
    limiter.check("203.0.113.9")
    assert len(limiter._requests) == 1


def test_a_flood_of_other_addresses_never_resets_a_count():
    limiter = RateLimiter(3, 60)
    for _ in range(3):
        assert limiter.check("203.0.113.9")[0]
    for i in range(12_000):
        limiter.check(f"2001:db8::{i >> 16:x}:{i & 0xffff:x}")
    assert limiter.check("203.0.113.9")[0] is False


# -- importing the framework prints nothing ------------------------------------

@pytest.mark.parametrize("value", ["off", "abc"])
def test_importing_the_server_prints_nothing_and_does_not_fail(value):
    """The server's limiter is built at import. A CLI command that prints JSON
    (``tina4python commands --json``) must not find a log line on its stdout,
    and must not fail on a setting only the server reads."""
    env = {**os.environ, "TINA4_RATE_LIMIT": value}
    result = subprocess.run(
        [sys.executable, "-c", "import tina4_python.core.server"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "TINA4_RATE_LIMIT" not in result.stdout, result.stdout
