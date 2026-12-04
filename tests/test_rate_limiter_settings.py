# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The rate limiter's default, its off switch, its settings, its place before the
auth gate, and its size.

The rules, the same in tina4-php, tina4-ruby and tina4-nodejs:

* The limiter is on by default: 100 requests per 60 seconds per client address.
  ``TINA4_RATE_LIMIT`` and ``TINA4_RATE_WINDOW`` only change the numbers.
* ``TINA4_RATE_LIMIT=off`` (or ``false``, or ``0``) switches it off, and that is
  logged once as "rate limiting disabled".
* Any other limit that is not a positive whole number, or a window that is not a
  positive whole number of seconds, is logged once and replaced by the default.
  It never refuses every request and never switches limiting off.
* A limiter attached to one route counts the requests the auth gate refuses.
* The table of client addresses is bounded, and addresses whose window has
  passed are dropped.

The test session runs with ``TINA4_RATE_LIMIT=off`` (conftest.py); every test
here sets the variables it needs. Real requests through the real front
controller (TestClient), no doubles.
"""
import time

import pytest

import tina4_python.core.rate_limiter as rate_limiter_module
import tina4_python.core.server as server
from tina4_python.core.rate_limiter import RateLimiter
from tina4_python.core.router import middleware, noauth, post
from tina4_python.test_client import TestClient


@noauth()
@post("/rl170/login")
async def _login(request, response):
    return response({"error": "wrong password"}, 401)


class _RouteLimit:
    """A route's own limiter, using the framework's hook name and RateLimiter class.

    The global limiter is switched off in the route tests, so this one does the counting."""

    limiter = None

    @staticmethod
    def before_rate_limit(request, response):
        return _RouteLimit.limiter.apply(request, response)


@middleware(_RouteLimit)
@post("/rl170/orders")
async def _orders(request, response):
    return response({"ok": True})


def _reset_warnings():
    # getattr: the suite must import against code that has no ledger yet, so a
    # red is an assertion failure, not an ImportError.
    getattr(rate_limiter_module, "_WARNED", set()).clear()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("TINA4_RATE_LIMIT", raising=False)
    monkeypatch.delenv("TINA4_RATE_WINDOW", raising=False)
    server._rate_limiter.reset()
    _reset_warnings()
    yield
    server._rate_limiter.reset()
    _reset_warnings()


def _statuses(count, path="/rl170/login", headers=None):
    client = TestClient()
    seen = {}
    for i in range(count):
        status = client.post(path, json={"password": str(i)}, headers=headers).status
        seen[status] = seen.get(status, 0) + 1
    return seen


def _logged(capfd, needle):
    output = capfd.readouterr()
    return (output.out + output.err).count(needle)


# -- on by default, off only when asked ----------------------------------------

def test_with_no_setting_the_default_limit_applies():
    assert _statuses(105) == {401: 100, 429: 5}


def test_an_empty_setting_is_the_default(monkeypatch, capfd):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "")
    assert _statuses(105) == {401: 100, 429: 5}
    assert _logged(capfd, "TINA4_RATE_LIMIT") == 0


def test_the_limit_setting_changes_the_number(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "5")
    assert _statuses(8) == {401: 5, 429: 3}


@pytest.mark.parametrize("value", ["off", "false", "0", "OFF"])
def test_the_off_switch_turns_limiting_off_and_says_so_once(monkeypatch, capfd, value):
    monkeypatch.setenv("TINA4_RATE_LIMIT", value)
    assert 429 not in _statuses(150)
    assert _logged(capfd, "rate limiting disabled") == 1


# -- values that cannot work fall back to the default and are logged once ------

@pytest.mark.parametrize("value", ["-1", "abc", "2.5"])
def test_a_limit_that_is_not_a_positive_number_uses_the_default(monkeypatch, capfd, value):
    monkeypatch.setenv("TINA4_RATE_LIMIT", value)
    client = TestClient()
    first = client.post("/rl170/login", json={})
    assert first.status == 401, f"TINA4_RATE_LIMIT={value!r} refused the first request"
    assert first.headers.get("x-ratelimit-limit") == "100"
    assert _statuses(100) == {401: 99, 429: 1}
    assert _logged(capfd, "TINA4_RATE_LIMIT") == 1, f"TINA4_RATE_LIMIT={value!r} must be logged exactly once"


@pytest.mark.parametrize("value", ["0", "-1", "abc", ""])
def test_a_window_that_is_not_a_positive_number_uses_the_default(monkeypatch, capfd, value):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "3")
    monkeypatch.setenv("TINA4_RATE_WINDOW", value)
    assert _statuses(5) == {401: 3, 429: 2}, f"TINA4_RATE_WINDOW={value!r} switched limiting off"
    assert _logged(capfd, "TINA4_RATE_WINDOW") == (0 if value == "" else 1)


def test_the_limiter_class_applies_the_same_rule(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "-1")
    monkeypatch.setenv("TINA4_RATE_WINDOW", "-5")
    limiter = RateLimiter()
    assert (limiter.limit, limiter.window) == (100, 60)


# -- a route limiter counts the requests the auth gate refuses ------------------

@pytest.fixture
def route_limit_of_five(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_LIMIT", "off")  # the global limiter is not what counts here
    limiter = RateLimiter()
    limiter.limit = 5
    _RouteLimit.limiter = limiter
    yield
    _RouteLimit.limiter = None


def test_a_route_limiter_counts_requests_that_fail_auth(route_limit_of_five):
    seen = _statuses(8, "/rl170/orders", headers={"Authorization": "Bearer wrong-token"})
    assert seen == {401: 5, 429: 3}


def test_a_route_limiter_counts_once_per_request_that_passes_auth(route_limit_of_five):
    from tina4_python.auth import get_token
    token = get_token({"sub": "user-1"})
    seen = _statuses(8, "/rl170/orders", headers={"Authorization": f"Bearer {token}"})
    assert seen == {200: 5, 429: 3}


# -- the table of addresses is bounded ----------------------------------------

def test_addresses_whose_window_has_passed_are_dropped(monkeypatch):
    monkeypatch.setenv("TINA4_RATE_WINDOW", "1")
    limiter = RateLimiter()
    for i in range(500):
        limiter.check(f"2001:db8::{i:x}")
    time.sleep(1.3)
    limiter.check("203.0.113.9")
    assert len(limiter._requests) == 1


def test_the_table_of_addresses_has_an_upper_bound():
    limiter = RateLimiter()
    cap = getattr(RateLimiter, "MAX_TRACKED", 10_000)
    for i in range(cap + 50):
        limiter.check(f"2001:db8::{i >> 16:x}:{i & 0xffff:x}")
    assert len(limiter._requests) <= cap


# -- importing the framework prints nothing ------------------------------------

@pytest.mark.parametrize("value", ["off", "abc"])
def test_importing_the_server_prints_nothing_for_a_logged_setting(value):
    """The server's limiter is built at import. A CLI command that prints JSON
    (``tina4python commands --json``) must not find a log line on its stdout:
    the setting is logged when the limiter is first used, not at import."""
    import os
    import subprocess
    import sys
    env = {**os.environ, "TINA4_RATE_LIMIT": value}
    result = subprocess.run(
        [sys.executable, "-c", "import tina4_python.core.server"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "TINA4_RATE_LIMIT" not in result.stdout, result.stdout
