# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CACHE CONTRACT - a swallowed backend error is logged, not silent.

cache_contract.json invariant ``a-swallowed-backend-error-is-logged``
(ADR-0024 amendment 2026-12-17, per-operation warning, throttled):

    A Redis/Valkey cache operation that swallows a backend error to stay
    fail-open (get -> miss, set -> no-op, delete -> False, clear -> partial,
    stats -> size 0) logs a WARNING naming the operation - get, set, delete,
    clear or stats, never the wire command - so a degrading cache is visible.
    At most one warning per operation per 60 seconds; the next one carries how
    many were held back. Fail-open is unchanged: the operation never raises, and
    a genuine miss logs nothing. Building a backend that cannot be reached logs
    the factory's fallback line only, never a "serving fail-open" line.

Every error here is real and comes from a real server or a real closed port:

- WRONGTYPE: a list planted at the cache's own key; the string GET draws it.
- NOPERM: the backend signs in as its own ACL user; the test then takes every
  command away from that user (``ACL SETUSER <user> -@all``). Redis applies it
  to the open connection, so every operation on both transports gets a real
  NOPERM reply (SELECT stays allowed, so the raw transport reaches the
  command itself). This is how set, delete, clear and stats are made to fail on a
  live server: none of them has a data-dependent error.
- A dropped connection: ``ACL DELUSER`` makes the server close the user's
  connections, and the reconnect is refused.
- An unreachable port: a port bound, read and released, so connect() fails at
  the OS level. The backend built there uses the raw transport.

Each case runs on both transports the backend has: the ``redis`` package and
the zero-dependency raw RESP. The raw cases need no driver, so the CI
zero-dependency leg runs them with the driver uninstalled.

Captured through stdout (capsys), not caplog: Tina4's ``Log`` writes through its
own formatter, not the stdlib ``logging`` tree.
"""
import os
import secrets
import socket
import time
from urllib.parse import urlsplit

import pytest

from tina4_python.cache import _RedisBackend, _create_backend

_PREFIX = "tina4:cache:"
_OPS = ("get", "set", "delete", "clear", "stats")


def _redis_url() -> str:
    """The lab/CI Redis, honouring its database and password, or skip.

    A skip is a hard failure under TINA4_REQUIRE_SERVICES, so this never passes
    quietly on a box with no Redis.
    """
    url = os.environ.get("TINA4_TEST_REDIS_URL") or "redis://127.0.0.1:6379"
    parts = urlsplit(url)
    try:
        with socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 6379), timeout=2):
            pass
    except OSError:
        pytest.skip(f"[needs:redis] no reachable redis at {parts.hostname}:{parts.port}")
    return url


def _admin(*args):
    """Run one command as the test's own administrator, on the URL's database
    and with its password. Uses the framework's raw RESP session, so it needs
    no driver and an error reply raises."""
    admin = _RedisBackend(_redis_url())
    return admin._resp_exchange(*args)


def _closed_port() -> int:
    """A port nothing listens on: bound, read and released."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _pin(backend, transport):
    """Select which of the backend's two shipped transports runs (the pattern
    test_cache_clear_invalidates uses). Not a stand-in: both open real sockets
    to the real server."""
    if transport == "raw":
        backend._client = None
        backend._use_raw = True
        return backend
    if backend._client is None:
        if os.environ.get("TINA4_TEST_NO_REDIS_DRIVER") == "1":
            pytest.skip("[needs:runtime=redis-driver] driver variant not applicable: zero-dependency run by design")
        pytest.skip("redis client library not installed")
    backend._use_raw = False
    return backend


def _backend(transport, url=None):
    backend = _RedisBackend(url or _redis_url())
    assert backend.is_available(), "the cache could not reach the lab redis"
    return _pin(backend, transport)


def _acl_user_url():
    """Create a throwaway ACL user with every right and return (user, url)."""
    parts = urlsplit(_redis_url())
    user = "tina4_swallow_" + secrets.token_hex(4)
    password = secrets.token_hex(12)
    _admin("ACL", "SETUSER", user, "on", ">" + password, "~*", "&*", "+@all")
    url = f"redis://{user}:{password}@{parts.hostname}:{parts.port or 6379}{parts.path}"
    return user, url


def _drop_user(user):
    try:
        _admin("ACL", "DELUSER", user)
    except Exception:
        pass


def _lines(out: str, op: str):
    return [line for line in out.splitlines() if f"Cache {op} failed" in line]


def _assert_one_line_per_op(out: str):
    for op in _OPS:
        assert len(_lines(out, op)) == 1, f"expected exactly one '{op}' warning; captured: {out!r}"
    for wire in ("setex", "del ", "scan", "ping"):
        assert f"Cache {wire}" not in out.lower(), f"a wire command named the op: {out!r}"


def _run_every_op(backend):
    """Each operation returns its fail-open value."""
    assert backend.get("swallowed") is None
    assert backend.set("swallowed", {"v": 1}, 60) is None
    assert backend.delete("swallowed") is False
    assert backend.clear() is None
    assert backend.stats()["size"] == 0


transports = pytest.mark.parametrize("transport", ["raw", "driver"])


@transports
def test_a_swallowed_backend_error_is_logged(transport, capsys):
    """A real WRONGTYPE on get stays a miss (fail-open) and logs a warning."""
    backend = _backend(transport)
    key = "p07_err_" + transport
    try:
        _admin("DEL", _PREFIX + key)
        _admin("RPUSH", _PREFIX + key, "a", "b")
        capsys.readouterr()

        assert backend.get(key) is None, "a backend error on get must stay a miss (fail-open)"

        out = capsys.readouterr().out
        assert len(_lines(out, "get")) == 1, f"a swallowed get must log one warning; captured: {out!r}"
        assert "fail-open" in out and "WRONGTYPE" in out
    finally:
        _admin("DEL", _PREFIX + key)


@transports
def test_a_genuine_miss_logs_nothing(transport, capsys):
    """NEGATIVE: a clean miss on a healthy backend is not an error."""
    backend = _backend(transport)
    key = "p07_absent_" + transport
    _admin("DEL", _PREFIX + key)
    capsys.readouterr()

    assert backend.get(key) is None, "an absent key is a miss"
    backend.set(key, 1, 60)
    backend.delete(key)
    backend.stats()

    out = capsys.readouterr().out
    assert "fail-open" not in out, f"a healthy cache must log nothing; captured: {out!r}"


@transports
def test_a_swallowed_op_never_raises(transport):
    """Fail-open regression: a backend error does not reach the caller."""
    backend = _backend(transport)
    key = "p07_noraise_" + transport
    try:
        _admin("DEL", _PREFIX + key)
        _admin("RPUSH", _PREFIX + key, "a", "b")
        assert backend.get(key) is None
    finally:
        _admin("DEL", _PREFIX + key)


@transports
def test_every_operation_logs_its_own_swallowed_error(transport, capsys):
    """get, set, delete, clear and stats each log one warning under their own
    name when the live server refuses them (NOPERM)."""
    user, url = _acl_user_url()
    try:
        backend = _backend(transport, url)
        backend.set("swallowed", 1, 60)  # live and permitted first
        _admin("ACL", "SETUSER", user, "-@all", "+select")
        capsys.readouterr()

        _run_every_op(backend)

        out = capsys.readouterr().out
        _assert_one_line_per_op(out)
        assert "no permissions" in out, f"the server's own error should be logged; captured: {out!r}"
    finally:
        _drop_user(user)


@transports
def test_a_dropped_connection_is_logged(transport, capsys):
    """The server closes the connection mid-life and refuses the reconnect."""
    user, url = _acl_user_url()
    try:
        backend = _backend(transport, url)
        assert backend.get("dropped") is None  # a clean miss while live
        _drop_user(user)
        capsys.readouterr()

        assert backend.get("dropped") is None

        out = capsys.readouterr().out
        assert len(_lines(out, "get")) == 1, f"a lost connection must log one warning; captured: {out!r}"
    finally:
        _drop_user(user)


def test_building_an_unreachable_backend_logs_no_fail_open_line(capsys):
    """NEGATIVE: the start-up probe is not a swallowed operation. Building a
    backend at a closed port logs the factory's fallback line, never
    'serving fail-open'."""
    url = f"redis://127.0.0.1:{_closed_port()}"
    capsys.readouterr()

    backend = _RedisBackend(url)
    fallback = _create_backend(backend="redis", url=url)

    out = capsys.readouterr().out
    assert not backend.is_available()
    assert fallback.name() == "file"
    assert "falling back to 'file'" in out, f"the fallback must still be logged; captured: {out!r}"
    assert "fail-open" not in out, f"building a backend must not claim fail-open; captured: {out!r}"


def test_an_unreachable_backend_logs_each_operation(capsys):
    """A real connection error (closed port) on every operation: each returns
    its fail-open value and logs one warning under its own name."""
    backend = _RedisBackend(f"redis://127.0.0.1:{_closed_port()}")
    capsys.readouterr()

    _run_every_op(backend)

    _assert_one_line_per_op(capsys.readouterr().out)


def test_the_warning_is_throttled_per_operation(capsys):
    """During a real outage: one warning per operation per window, and the next
    one says how many were held back."""
    backend = _RedisBackend(f"redis://127.0.0.1:{_closed_port()}")
    capsys.readouterr()

    for _ in range(5):
        backend.get("outage")
    backend.set("outage", 1, 60)
    out = capsys.readouterr().out
    assert len(_lines(out, "get")) == 1, f"five failed gets inside the window log once; captured: {out!r}"
    assert len(_lines(out, "set")) == 1, f"the window is per operation; captured: {out!r}"
    assert "not logged" not in out

    # The window is 60 seconds; shorten it on this instance and wait it out.
    backend.warn_interval = 0.2
    time.sleep(0.3)
    backend.get("outage")
    out = capsys.readouterr().out
    held = _lines(out, "get")
    assert len(held) == 1, f"the window reopens with one line; captured: {out!r}"
    assert "4 more not logged since the last warning" in held[0], f"the count of held lines; captured: {out!r}"

    # A new window starts at that line, and the count starts again from zero.
    backend.warn_interval = 60.0
    backend.get("outage")
    backend.get("outage")
    assert _lines(capsys.readouterr().out, "get") == [], "a new window holds the next failures back"


def test_a_rejected_select_falls_back_to_file(capsys):
    """A SELECT the server refuses is not swallowed: the backend is unusable and
    the factory falls back, instead of serving database 0."""
    parts = urlsplit(_redis_url())
    netloc = parts.netloc.rsplit("@", 1)
    host = netloc[-1]
    creds = netloc[0] + "@" if len(netloc) == 2 else ""
    url = f"redis://{creds}{host}/99999"

    backend = _create_backend(backend="redis", url=url)

    assert backend.name() == "file", "a rejected SELECT must not leave the cache on database 0"
    assert "fail-open" not in capsys.readouterr().out
