# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""#337 / ADR-0110: a reconnect no longer drops session state silently.

Since #236 / #242 the PostgreSQL adapter replaces a connection the server
dropped and re-runs the statement once when nothing was pending. The new
connection has none of the old one's session state (``SET``,
``set_config(..., false)``), so an app whose row-level security reads a session
setting got rows of every tenant, with no error.

ADR-0110:
1. A reconnect replays the pool's connect hooks on the new connection BEFORE
   anything runs on it, so session state registered as a hook survives.
2. ``TINA4_DB_RECONNECT_RETRY=false`` turns the silent re-run off: the
   connection still heals, but the statement that hit the drop raises, as it
   did before 3.13.152, so the app can restore per-request state and retry.

NO MOCKS. A real PostgreSQL; the drop is a real ``pg_terminate_backend``
issued from a second connection.
"""

import os
import socket
from urllib.parse import urlparse

import pytest

PG_URL = os.environ.get("TINA4_TEST_PG_URL", "postgres://tina4:tina4@localhost:55432/tina4_py")
_PARSED = urlparse(PG_URL)
PG_HOST, PG_PORT = _PARSED.hostname or "localhost", _PARSED.port or 5432

SETTING_SQL = "SELECT current_setting('app.tenant', true) AS value, pg_backend_pid() AS pid"


def _pg_reachable() -> bool:
    try:
        with socket.create_connection((PG_HOST, PG_PORT), timeout=1.0):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _pg_reachable(),
    reason=f"[needs:postgres] PostgreSQL not reachable at {PG_HOST}:{PG_PORT}",
)


def _connect():
    from tina4_python.database import Database
    return Database(PG_URL)


@pytest.fixture
def admin():
    database = _connect()
    yield database
    database.close()


@pytest.fixture
def tested():
    database = _connect()
    yield database
    database.close()


def _drop(admin, pid: int):
    assert admin.fetch_one("SELECT pg_terminate_backend(?) AS gone", [pid])["gone"] is True


def test_a_reconnect_replays_the_connect_hooks_before_the_retry(tested, admin, monkeypatch):
    monkeypatch.delenv("TINA4_DB_RECONNECT_RETRY", raising=False)
    runs = []

    def tenant_hook(adapter):
        runs.append(1)
        adapter.execute("SELECT set_config('app.tenant', 'acme', false)")

    tested.pool.add_connect_hook(tenant_hook)
    before = tested.fetch_one(SETTING_SQL)
    assert before["value"] == "acme"
    runs_before_drop = len(runs)

    _drop(admin, before["pid"])

    # The re-run statement itself already sees the replayed state.
    after = tested.fetch_one(SETTING_SQL)
    assert after["pid"] != before["pid"], "expected a new backend"
    assert after["value"] == "acme", "the reconnect dropped the hook's session state"
    assert len(runs) == runs_before_drop + 1, "the hook should run exactly once per reconnect"

    # And it stays on the healed connection.
    assert tested.fetch_one(SETTING_SQL)["value"] == "acme"


def test_retry_off_surfaces_the_drop_then_heals_without_the_old_state(tested, admin, monkeypatch):
    monkeypatch.setenv("TINA4_DB_RECONNECT_RETRY", "false")
    tested.execute("SELECT set_config('app.tenant', 'acme', false)")
    before = tested.fetch_one(SETTING_SQL)
    assert before["value"] == "acme"

    _drop(admin, before["pid"])

    import psycopg2
    with pytest.raises(psycopg2.Error):
        tested.fetch_one(SETTING_SQL)

    # The connection healed; the per-request state is the caller's to restore.
    healed = tested.fetch_one(SETTING_SQL)
    assert healed["pid"] != before["pid"]
    assert healed["value"] in (None, "")


def test_retry_on_by_default_still_recovers_a_plain_statement(tested, admin, monkeypatch):
    monkeypatch.delenv("TINA4_DB_RECONNECT_RETRY", raising=False)
    before = tested.fetch_one(SETTING_SQL)
    _drop(admin, before["pid"])
    after = tested.fetch_one(SETTING_SQL)
    assert after["pid"] != before["pid"]



def test_a_hook_that_fails_on_reconnect_never_leaves_a_stateless_session(tested, admin, monkeypatch):
    """The hook fails once on the replay: the statement raises, and the next
    one reconnects again and runs the hook, instead of running without it."""
    monkeypatch.delenv("TINA4_DB_RECONNECT_RETRY", raising=False)
    state = {"calls": 0, "fail_on": None}

    def flaky_hook(adapter):
        state["calls"] += 1
        if state["calls"] == state["fail_on"]:
            raise RuntimeError("tenant lookup failed")
        adapter.execute("SELECT set_config('app.tenant', 'acme', false)")

    tested.pool.add_connect_hook(flaky_hook)
    before = tested.fetch_one(SETTING_SQL)
    state["fail_on"] = state["calls"] + 1

    _drop(admin, before["pid"])
    with pytest.raises(RuntimeError, match="tenant lookup failed"):
        tested.fetch_one(SETTING_SQL)

    after = tested.fetch_one(SETTING_SQL)
    assert after["value"] == "acme", "a statement ran on a session whose hook failed"
