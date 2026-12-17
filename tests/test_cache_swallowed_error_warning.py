# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CACHE CONTRACT - a swallowed backend error is logged, not silent (point 07).

cache_contract.json invariant ``a-swallowed-backend-error-is-logged``:

    Every cache op that swallows a backend/service error to stay fail-open
    (get -> miss, set -> no-op, delete -> False, clear -> partial) first logs a
    WARNING naming the operation, so a silently-degrading cache is VISIBLE in the
    logs. Fail-open behaviour itself is UNCHANGED: the op never raises to the
    caller, and a genuine miss (no error) logs nothing. The swallow sites all
    route through one helper (``_warn_swallowed``), so proving it on get proves
    the shared path; set/delete/clear carry the identical call.

    Owner-approved (idea 07): fail-open is already the behaviour; what was added
    is a warning for each swallowed error, so a silently-degrading cache no longer
    passes without a word.

REAL BACKEND, REAL ERROR. No mocks. A second, REAL Redis client plants a LIST at
the cache's own (prefixed) key; the cache's string ``GET`` then draws a genuine
``WRONGTYPE`` reply from the live server - a real backend error the cache
swallows to stay fail-open. Redis itself raises it; nothing stands in for Redis.
(A WRONGTYPE, unlike a dropped connection, is not retried by the driver, so the
swallow is immediate - the proof stays deterministic and fast.)

Captured through stdout (capsys), not pytest's caplog: Tina4's ``Log`` writes
through its own formatter, not the stdlib ``logging`` tree, so caplog would see
nothing and a warning-exists assertion built on it would pass whether or not
anything was ever logged (the same reason test_cache_provider_selection gives).
"""
import os
import socket

import pytest

from tina4_python.cache import _create_backend

try:
    import redis as _redis_pkg
except ImportError:  # pragma: no cover - the test env installs redis
    _redis_pkg = None

_PREFIX = "tina4:cache:"


def _redis_url() -> str:
    """A REAL reachable Redis URL, or skip.

    A skip is a hard failure under TINA4_REQUIRE_SERVICES (the lab arms it), so
    this never silently passes on a box with no Redis.
    """
    if _redis_pkg is None:
        pytest.skip("[needs:redis-driver] the redis package is not installed")
    url = os.environ.get("TINA4_TEST_REDIS_URL") or "redis://127.0.0.1:6379"
    host = url.split("//", 1)[-1].split("/", 1)[0].split("@")[-1]
    hostname, _, port = host.partition(":")
    try:
        with socket.create_connection((hostname or "127.0.0.1", int(port or 6379)), timeout=2):
            pass
    except OSError:
        pytest.skip(f"[needs:redis] no reachable redis at {host} (set TINA4_TEST_REDIS_URL)")
    return url


def _backend_and_client():
    url = _redis_url()
    backend = _create_backend(backend="redis", url=url)
    if backend.name() != "redis":
        pytest.skip("[needs:redis-driver] redis backend fell back (driver missing or service unreachable)")
    client = _redis_pkg.Redis.from_url(url)
    return backend, client


def _plant_wrongtype(client, key: str) -> None:
    """Make the cache's own key hold a LIST, so the string GET draws a real
    WRONGTYPE from the live server - a genuine swallowed backend error."""
    full = _PREFIX + key
    client.delete(full)
    client.rpush(full, "a", "b")


def test_a_swallowed_backend_error_is_logged(capsys):
    """A real backend error on get stays a miss (fail-open) AND logs a warning."""
    backend, client = _backend_and_client()
    key = "p07_err"
    try:
        _plant_wrongtype(client, key)
        capsys.readouterr()  # drop anything emitted before the swallow

        assert backend.get(key) is None, "a backend error on get must stay a miss (fail-open)"

        got = (capsys.readouterr().out or "").lower()
        assert "cache" in got and "get" in got and "fail-open" in got, (
            f"a swallowed backend error must log a warning naming the op; captured: {got!r}"
        )
    finally:
        client.delete(_PREFIX + key)
        client.close()


def test_a_genuine_miss_logs_nothing(capsys):
    """NEGATIVE: a clean miss on a healthy backend is not an error - it stays quiet."""
    backend, client = _backend_and_client()
    key = "p07_absent"
    try:
        client.delete(_PREFIX + key)
        capsys.readouterr()

        assert backend.get(key) is None, "an absent key is a miss"

        got = (capsys.readouterr().out or "").lower()
        assert "fail-open" not in got and "swallow" not in got, (
            f"a clean cache miss must log nothing; captured: {got!r}"
        )
    finally:
        client.close()


def test_a_swallowed_op_never_raises(capsys):
    """Fail-open regression: a backend error does not propagate to the caller."""
    backend, client = _backend_and_client()
    key = "p07_noraise"
    try:
        _plant_wrongtype(client, key)
        # Must return the fail-open value, never raise, whatever the server said.
        assert backend.get(key) is None
    finally:
        client.delete(_PREFIX + key)
        client.close()
