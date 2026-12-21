# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A save never brings back a session another process ended.

A save read the record and then wrote it. A logout that landed between the two was
undone, so a copied cookie outlived the logout for whoever kept requests in
flight. NO MOCKS: real processes over every real store
(fixtures/session_logout_contract.json, the same file in all four frameworks).
"""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tina4_python.session import FileSessionHandler, Session

HERE = Path(__file__).parent
CONTRACT = json.loads((HERE / "fixtures" / "session_logout_contract.json").read_text(encoding="utf-8"))
WORKER = str(HERE / "fixtures" / "session_logout_worker.py")


def _service(env, host, port):
    return os.environ.get(f"TINA4_TEST_{env}_HOST", host), int(os.environ.get(f"TINA4_TEST_{env}_PORT", port))


_SERVICES = {
    "redis": _service("REDIS", "127.0.0.1", 6379),
    "valkey": _service("VALKEY", "127.0.0.1", 6380),
    "memcached": _service("MEMCACHED", "127.0.0.1", 11211),
    "mongodb": _service("MONGO", "127.0.0.1", 27017),
}


def _store_environment(store, tmp_path) -> dict:
    """What an application would put in .env for this store."""
    settings = {"TINA4_SESSION_BACKEND": store, "TINA4_SESSION_TTL": "3600",
                "TINA4_SESSION_PATH": str(tmp_path / "sessions")}
    if store in _SERVICES:
        host, port = _SERVICES[store]
        try:
            socket.create_connection((host, port), timeout=2).close()
        except OSError:
            message = f"{store} is not reachable at {host}:{port}"
            if os.environ.get("TINA4_REQUIRE_SERVICES"):
                pytest.fail(f"TINA4_REQUIRE_SERVICES is set but {message}")
            pytest.skip(message)
        name = store.upper()
        settings.update({f"TINA4_SESSION_{name}_HOST": host, f"TINA4_SESSION_{name}_PORT": str(port),
                         "TINA4_SESSION_MONGO_URI": f"mongodb://{host}:{port}",
                         "TINA4_SESSION_MONGO_DB": "tina4_session_logout"})
    if store == "database":
        settings["TINA4_DATABASE_URL"] = "sqlite:///" + (tmp_path / "sessions.db").as_posix()
    return settings


def _worker(environment, *arguments):
    return subprocess.Popen(
        [sys.executable, WORKER, *map(str, arguments)], cwd=HERE.parent, text=True,
        env={**os.environ, **environment}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _result(process, given=None):
    out, err = process.communicate(given, timeout=60)
    assert process.returncode == 0, err[-2000:]
    return json.loads(out.strip().splitlines()[-1])


@pytest.mark.parametrize("store", CONTRACT["stores"])
def test_a_logout_holds_while_other_processes_keep_saving_the_session(store, tmp_path):
    environment = _store_environment(store, tmp_path)
    ids = _result(_worker(environment, "seed", CONTRACT["sessions"]))
    assert _result(_worker(environment, "read", ",".join(ids))) == ids, "precondition: every session is signed in"

    modes = ["save"] * CONTRACT["savers"] + ["logout"]
    workers = [_worker(environment, mode, ",".join(ids), CONTRACT["slot_seconds"]) for mode in modes]
    for worker in workers:
        line = worker.stdout.readline()
        assert line.strip() == "READY", line + worker.stderr.read()
    start = f"{time.time() + 0.1}\n"
    for worker in workers:
        worker.stdin.write(start)
        worker.stdin.flush()
    saves = [_result(worker) for worker in workers][:-1]

    assert all(saves), f"every saver must have saved, or nothing was raced: {saves}"
    assert _result(_worker(environment, "read", ",".join(ids))) == [], "a session came back after its logout"


@pytest.mark.parametrize("store", CONTRACT["stores"])
def test_update_writes_a_stored_session_and_refuses_an_ended_one(store, tmp_path, monkeypatch):
    for name, value in _store_environment(store, tmp_path).items():
        monkeypatch.setenv(name, value)
    if store == "database":
        from tina4_python.database import Database
        from tina4_python.session import DatabaseSessionHandler
        database = Database(os.environ["TINA4_DATABASE_URL"])
        handler = DatabaseSessionHandler(database)
    else:
        handler = Session._resolve_handler()
    session_id = os.urandom(16).hex()

    assert handler.update(session_id, {"user": "alice"}, 60) is False, "nothing is stored yet"
    assert not handler.read(session_id), "a refused update must not create the session"

    handler.write(session_id, {"user": "alice"}, 60)
    assert handler.update(session_id, {"user": "alice", "n": 1}, 60) is True
    assert handler.read(session_id) == {"user": "alice", "n": 1}

    handler.destroy(session_id)
    assert handler.update(session_id, {"user": "alice"}, 60) is False
    assert not handler.read(session_id)

    handler.write(session_id, {"user": "bob"}, 60)
    assert handler.read(session_id) == {"user": "bob"}, "a plain write still creates a session"
    handler.destroy(session_id)


def test_gc_removes_the_marker_of_a_session_that_ended_long_ago(tmp_path):
    handler = FileSessionHandler(str(tmp_path))
    for session_id in ("old", "recent"):
        handler.write(session_id, {"user": "alice"}, 60)
        handler.destroy(session_id)
    assert len(list(tmp_path.iterdir())) == 2, "each ended session leaves one marker and no record"
    long_ago = time.time() - 7200
    os.utime(handler._ended(handler._file("old")), (long_ago, long_ago))

    handler.gc()

    assert [entry.name for entry in tmp_path.iterdir()] == [handler._ended(handler._file("recent")).name]
