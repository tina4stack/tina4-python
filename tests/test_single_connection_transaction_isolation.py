"""Single-connection mode lends its one connection exclusively (ADR-0074).

Cross-framework regression for tina4stack/tina4-nodejs#231: with one connection,
request B's plain write ran inside request A's open transaction, B's auto-commit
committed A's work, and A's rollback() had nothing left to undo; B's reads saw
A's uncommitted rows. Python's default is a pool of 10 (test_db_concurrency
covers it); this suite pins TINA4_DB_POOL=0, the single connection, which
ADR-0074 says is "lent exclusively rather than shared, so it serialises".

The contract, on the built-in async server, for the sync API (def routes), the
async API (async routes) and the ORM:
  * a rollback undoes only the owner's write; a concurrent write is kept;
  * a concurrent read never sees the owner's uncommitted row;
  * a waiter that outlasts TINA4_DB_POOL_TIMEOUT fails with an error naming
    TINA4_DB_POOL, and the owner's transaction is untouched.

Each case boots a REAL Tina4 server in a subprocess against a REAL engine (file
SQLite always; PostgreSQL / MySQL when TINA4_TEST_PG_URL / TINA4_TEST_MYSQL_URL
are set) and fires two genuinely concurrent HTTP requests. No mocks.
"""
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import free_port, kill_process_tree, send_graceful_shutdown, spawn_kwargs
from db_engine_matrix import engines

REPO_ROOT = Path(__file__).resolve().parent.parent

ROUTES = r'''
import asyncio, os, time
from tina4_python.core.router import get
from tina4_python.database import Database
from tina4_python.orm import ORM, IntegerField, StringField, bind_database

db = Database(os.environ["SC_URL"], os.environ.get("SC_USER", ""), os.environ.get("SC_PASSWORD", ""))
bind_database(db)
TABLE = "t4sc_ledger"


class Ledger(ORM):
    table_name = TABLE
    id = IntegerField(primary_key=True, auto_increment=True)
    note = StringField()


def _hold(request):
    return float(request.query.get("hold", 0.6))


@get("/ping")
async def ping(request, response):
    return response({"ok": True})


@get("/pool")
async def pool(request, response):
    return response({"size": db.pool.size})


@get("/a/sync/{action}")
def a_sync(request, response):
    db.start_transaction()
    try:
        db.execute(f"INSERT INTO {TABLE} (note) VALUES (?)", [f"A {request.params['action']}"])
        time.sleep(_hold(request))
    finally:
        if request.params["action"] == "commit":
            db.commit()
        else:
            db.rollback()
    return response({"ok": True})


@get("/a/async/{action}")
async def a_async(request, response):
    await db.start_transaction_async()
    try:
        await db.execute_async(f"INSERT INTO {TABLE} (note) VALUES (?)", [f"A {request.params['action']}"])
        await asyncio.sleep(_hold(request))
    finally:
        if request.params["action"] == "commit":
            await db.commit_async()
        else:
            await db.rollback_async()
    return response({"ok": True})


@get("/b/sync")
def b_sync(request, response):
    time.sleep(0.2)
    try:
        db.execute(f"INSERT INTO {TABLE} (note) VALUES (?)", ["B auto-committed"])
        db.commit()
        return response({"ok": True})
    except Exception as e:  # noqa: BLE001 - reported to the test
        return response({"ok": False, "error": str(e)})


@get("/b/async")
async def b_async(request, response):
    await asyncio.sleep(0.2)
    try:
        await db.execute_async(f"INSERT INTO {TABLE} (note) VALUES (?)", ["B auto-committed"])
        await db.commit_async()
        return response({"ok": True})
    except Exception as e:  # noqa: BLE001 - reported to the test
        return response({"ok": False, "error": str(e)})


@get("/c/sync")
def c_sync(request, response):
    time.sleep(0.2)
    return response({"n": int(db.fetch_one(f"SELECT COUNT(*) AS n FROM {TABLE}")["n"])})


@get("/c/async")
async def c_async(request, response):
    await asyncio.sleep(0.2)
    return response({"n": int((await db.fetch_one_async(f"SELECT COUNT(*) AS n FROM {TABLE}"))["n"])})


@get("/m/sync")
def m_sync(request, response):
    time.sleep(0.2)
    row = Ledger(note="M orm-saved")
    saved = row.save()
    return response({"ok": bool(saved), "error": None if saved else row.get_error()})


@get("/q/sync")
def q_sync(request, response):
    time.sleep(0.2)
    return response({"n": Ledger.count()})


@get("/notes")
def notes(request, response):
    rows = db.fetch(f"SELECT note FROM {TABLE} ORDER BY id", limit=1000).records
    return response({"notes": [r.get("note", r.get("NOTE")) for r in rows]})


@get("/reset")
def reset(request, response):
    db.execute(f"DELETE FROM {TABLE}")
    db.commit()
    return response({"ok": True})
'''

DDL = {
    "sqlite": "CREATE TABLE t4sc_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, note VARCHAR(100) NOT NULL)",
    "postgres": "CREATE TABLE t4sc_ledger (id SERIAL PRIMARY KEY, note VARCHAR(100) NOT NULL)",
    "mysql": "CREATE TABLE t4sc_ledger (id INT AUTO_INCREMENT PRIMARY KEY, note VARCHAR(100) NOT NULL) ENGINE=InnoDB",
}


def _prepare(name, url, user, password):
    from tina4_python.database import Database
    db = Database(url, user, password)
    try:
        try:
            db.execute("DROP TABLE t4sc_ledger")
            db.commit()
        except Exception:  # noqa: BLE001 - first run on this engine
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        db.execute(DDL[name])
        db.commit()
    finally:
        db.close()


def _get(port, path, timeout=60.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        res = conn.getresponse()
        body = res.read().decode(errors="replace")
        assert res.status == 200, f"{path} -> {res.status}: {body[:400]}"
        return json.loads(body)
    finally:
        conn.close()


def _stop(proc):
    if proc.poll() is None:
        try:
            send_graceful_shutdown(proc)
            proc.wait(timeout=10)
        except (ProcessLookupError, OSError, subprocess.TimeoutExpired):
            kill_process_tree(proc)


def _matrix():
    return [pytest.param((name, url, user, password), id=name)
            for name, url, user, password in engines() if name in DDL]


@pytest.fixture(scope="module", params=_matrix())
def served(request, tmp_path_factory):
    """A real built-in server holding ONE connection (TINA4_DB_POOL=0)."""
    name, url, user, password = request.param
    root = tmp_path_factory.mktemp(f"single-conn-{name}")
    if name == "sqlite":
        url = f"sqlite:///{root / 'ledger.db'}"
    _prepare(name, url, user, password)
    (root / "src" / "routes").mkdir(parents=True)
    (root / "src" / "routes" / "ledger.py").write_text(ROUTES)
    port = free_port()
    (root / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n"
    )
    env = dict(os.environ)
    env.update({
        "TINA4_OVERRIDE_CLIENT": "true", "TINA4_NO_BROWSER": "true", "TINA4_DEBUG": "false",
        "PYTHONPATH": str(REPO_ROOT), "TINA4_PORT": str(port), "TINA4_DEFAULT_WEBSERVER": "true",
        "TINA4_DB_POOL": "0", "TINA4_DB_POOL_TIMEOUT": "4",
        "SC_URL": url, "SC_USER": user, "SC_PASSWORD": password,
    })
    if len(env.get("TINA4_SECRET", "").encode()) < 32:
        env["TINA4_SECRET"] = "tina4-python-test-suite-secret-0123456789abcdef"
    log = open(root / "server.log", "w")  # noqa: SIM115 - closed with the process
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(root), env=env,
                            **spawn_kwargs(new_session=True), stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 60
    try:
        while True:
            if proc.poll() is not None:
                raise AssertionError(f"server died:\n{(root / 'server.log').read_text()}")
            try:
                _get(port, "/ping", timeout=1)
                break
            except (OSError, AssertionError):
                if time.time() > deadline:
                    raise AssertionError(f"server never answered:\n{(root / 'server.log').read_text()}")
                time.sleep(0.2)
        yield {"port": port, "engine": name, "root": root}
    finally:
        _stop(proc)
        log.close()


def _concurrently(port, first, second):
    """Fire `first`, then `second` 0.0s later on its own thread; both bodies."""
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("first", _get(port, first)))
    t.start()
    out["second"] = _get(port, second)
    t.join()
    return out["first"], out["second"]


def _notes(port):
    return _get(port, "/notes")["notes"]


def test_single_connection_mode_is_one_connection(served):
    assert _get(served["port"], "/pool")["size"] == 1


@pytest.mark.parametrize("api", ["sync", "async"])
def test_rollback_undoes_only_the_owner_and_keeps_a_concurrent_write(served, api):
    port = served["port"]
    _get(port, "/reset")
    _, b = _concurrently(port, f"/a/{api}/rollback", f"/b/{api}")
    assert b["ok"] is True, b
    assert _notes(port) == ["B auto-committed"], (
        f"{served['engine']}: the rolled-back request's insert leaked through the shared connection"
    )


@pytest.mark.parametrize("api", ["sync", "async"])
def test_a_commit_and_a_concurrent_write_both_persist(served, api):
    port = served["port"]
    _get(port, "/reset")
    _concurrently(port, f"/a/{api}/commit", f"/b/{api}")
    assert _notes(port) == ["A commit", "B auto-committed"]


@pytest.mark.parametrize("api", ["sync", "async"])
def test_a_concurrent_read_never_sees_an_uncommitted_row(served, api):
    port = served["port"]
    _get(port, "/reset")
    _, c = _concurrently(port, f"/a/{api}/rollback", f"/c/{api}")
    assert c["n"] == 0, f"{served['engine']}: a concurrent read saw another request's uncommitted row"


def test_the_orm_neither_joins_nor_reads_another_requests_transaction(served):
    port = served["port"]
    _get(port, "/reset")
    _, m = _concurrently(port, "/a/sync/rollback", "/m/sync")
    assert m["ok"] is True, m
    assert _notes(port) == ["M orm-saved"]
    _get(port, "/reset")
    _, q = _concurrently(port, "/a/sync/rollback", "/q/sync")
    assert q["n"] == 0


@pytest.mark.parametrize("api", ["sync", "async"])
def test_a_wait_past_the_pool_timeout_fails_closed_naming_tina4_db_pool(served, api):
    """The server runs with TINA4_DB_POOL_TIMEOUT=4: hold the connection for 6s."""
    port = served["port"]
    _get(port, "/reset")
    _, b = _concurrently(port, f"/a/{api}/rollback?hold=6", f"/b/{api}")
    assert b["ok"] is False and "TINA4_DB_POOL" in b["error"], b
    assert _notes(port) == [], "a timed-out waiter must not commit the owner's transaction"
