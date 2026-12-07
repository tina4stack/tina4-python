# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Session stores and the servers that answer them: logins, refusals, bytes.

The same cases, with the same names, exist in all four frameworks:

* a MongoDB session store with credentials (in TINA4_SESSION_MONGO_URI, or in
  TINA4_SESSION_MONGO_USERNAME / TINA4_SESSION_MONGO_PASSWORD) signs in through
  the official driver, and a wrong password fails loudly;
* with credentials and no driver, every operation fails with an error that
  names the package, instead of talking to the server without logging in;
* the built-in MongoDB client fails loudly when the server refuses a command
  (here a database name the server will not accept), instead of losing the
  session without a word;
* the expired-record sweep leaves a record whose stamp is zero alone;
* the built-in Redis client counts bytes, so a key prefix with a non-ASCII
  character still round-trips.

No test doubles. The servers are the real MongoDB and Redis the suite already
uses (TINA4_TEST_MONGO_URI, TINA4_TEST_REDIS_URL). The login cases create a real
user on that MongoDB: a server that does not enforce logins still checks the
password of a client that offers one, so a wrong password is refused there too.
"Without the driver" is a real python subprocess started with -S, so no
site-packages directory is on its path at all.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
MONGO_URI = os.environ.get("TINA4_TEST_MONGO_URI", "mongodb://localhost:27017")
REDIS_URL = os.environ.get("TINA4_TEST_REDIS_URL", "redis://localhost:6379")
_MONGO = urlsplit(MONGO_URI)
_REDIS = urlsplit(REDIS_URL)
REPORT_MARKER = "TINA4_REPORT "

_SETTINGS = ("TINA4_SESSION_BACKEND", "TINA4_SESSION_MONGO_URI", "TINA4_SESSION_MONGO_URL",
             "TINA4_SESSION_MONGO_DB", "TINA4_SESSION_MONGO_COLLECTION", "TINA4_SESSION_MONGO_USERNAME",
             "TINA4_SESSION_MONGO_PASSWORD", "TINA4_SESSION_STRICT", "TINA4_SESSION_TTL")


def _require(name: str, host: str, port: int) -> None:
    try:
        with socket.create_connection((host, port), timeout=2):
            return
    except OSError:
        pytest.skip(f"[needs:{name}] {name} not reachable at {host}:{port}")


@contextmanager
def _settings(**values):
    saved = {name: os.environ.get(name) for name in _SETTINGS}
    try:
        for name in _SETTINGS:
            os.environ.pop(name, None)
        os.environ.update(values)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _server_address() -> str:
    return f"{_MONGO.hostname or 'localhost'}:{_MONGO.port or 27017}"


@pytest.fixture
def mongo_login():
    """A real user on the test MongoDB, in a database of its own, dropped afterwards."""
    _require("mongo", _MONGO.hostname or "localhost", _MONGO.port or 27017)
    import pymongo

    database = "tina4_login_" + uuid.uuid4().hex[:10]
    user, password = "u" + uuid.uuid4().hex[:10], "p" + uuid.uuid4().hex
    observer = pymongo.MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    observer[database].command("createUser", user, pwd=password, roles=[{"role": "readWrite", "db": database}])
    try:
        yield {"database": database, "user": user, "password": password, "observer": observer}
    finally:
        try:
            observer[database].command("dropUser", user)
            observer.drop_database(database)
        finally:
            observer.close()


def _stored(login, session_id):
    return login["observer"][login["database"]]["sessions"].find_one({"_id": session_id})


def _run_without_packages(source: str, environment: dict) -> dict:
    """Run ``source`` in a real python subprocess with no site-packages on its path."""
    with tempfile.TemporaryDirectory(prefix="tina4-no-packages-") as sandbox:
        script = Path(sandbox) / "case.py"
        script.write_text(source, encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("PYTHON") and not key.startswith("TINA4_SESSION_")}
        env.update({"PYTHONPATH": str(REPOSITORY_ROOT), "PYTHONNOUSERSITE": "1",
                    "PYTHONDONTWRITEBYTECODE": "1", "TINA4_SESSION_STRICT": "true"})
        env.update(environment)
        completed = subprocess.run([sys.executable, "-S", str(script)], env=env,
                                   capture_output=True, text=True, timeout=120)
    for line in completed.stdout.splitlines():
        if line.startswith(REPORT_MARKER):
            return json.loads(line[len(REPORT_MARKER):])
    raise AssertionError(f"no report.\nexit {completed.returncode}\n{completed.stdout}\n{completed.stderr}")


_WRITE_ONE_SESSION = '''
import json, sys
report = {"no_pymongo": False, "no_redis": False}
for name in ("pymongo", "redis"):
    try:
        __import__(name)
    except ImportError:
        report["no_" + name] = True
from tina4_python.session import Session
try:
    session = Session()
    session_id = session.start()
    session.set("user", "alice")
    session.save()
    again = Session()
    again.start(session_id)
    report["read_back"] = again.get("user")
    report["session_id"] = session_id
except Exception as error:
    report["error"] = f"{type(error).__name__}: {error}"
print("TINA4_REPORT " + json.dumps(report))
'''


# ── MongoDB: credentials go through the driver ───────────────────────────────

def test_mongo_credentials_in_the_uri_sign_in_through_the_driver(mongo_login):
    from tina4_python.session import Session
    uri = f"mongodb://{mongo_login['user']}:{mongo_login['password']}@{_server_address()}/?authSource={mongo_login['database']}"
    with _settings(TINA4_SESSION_BACKEND="mongodb", TINA4_SESSION_MONGO_URI=uri,
                   TINA4_SESSION_MONGO_DB=mongo_login["database"], TINA4_SESSION_STRICT="true"):
        session = Session()
        session_id = session.start()
        session.set("user", "alice")
        session.save()
        assert session._handler._use_pymongo is True
    assert _stored(mongo_login, session_id)["data"]["user"] == "alice"


def test_mongo_username_and_password_settings_sign_in_through_the_driver(mongo_login):
    from tina4_python.session import Session
    with _settings(TINA4_SESSION_BACKEND="mongodb",
                   TINA4_SESSION_MONGO_URI=f"mongodb://{_server_address()}/?authSource={mongo_login['database']}",
                   TINA4_SESSION_MONGO_USERNAME=mongo_login["user"],
                   TINA4_SESSION_MONGO_PASSWORD=mongo_login["password"],
                   TINA4_SESSION_MONGO_DB=mongo_login["database"], TINA4_SESSION_STRICT="true"):
        session = Session()
        session_id = session.start()
        session.set("user", "alice")
        session.save()
    assert _stored(mongo_login, session_id)["data"]["user"] == "alice"


def test_mongo_wrong_password_fails_loudly(mongo_login):
    from tina4_python.session import Session
    with _settings(TINA4_SESSION_BACKEND="mongodb",
                   TINA4_SESSION_MONGO_URI=f"mongodb://{_server_address()}/?authSource={mongo_login['database']}",
                   TINA4_SESSION_MONGO_USERNAME=mongo_login["user"],
                   TINA4_SESSION_MONGO_PASSWORD="not-" + mongo_login["password"],
                   TINA4_SESSION_MONGO_DB=mongo_login["database"], TINA4_SESSION_STRICT="true"):
        session = Session()
        session.start()
        session.set("user", "alice")
        with pytest.raises(Exception) as refused:
            session.save()
    assert "auth" in str(refused.value).lower(), refused.value


def test_mongo_credentials_without_the_driver_fail_naming_the_package(mongo_login):
    report = _run_without_packages(_WRITE_ONE_SESSION, {
        "TINA4_SESSION_BACKEND": "mongodb",
        "TINA4_SESSION_MONGO_URI": f"mongodb://{_server_address()}/?authSource={mongo_login['database']}",
        "TINA4_SESSION_MONGO_USERNAME": mongo_login["user"],
        "TINA4_SESSION_MONGO_PASSWORD": mongo_login["password"],
        "TINA4_SESSION_MONGO_DB": mongo_login["database"],
    })
    assert report["no_pymongo"] is True, report
    assert "pip install pymongo" in report.get("error", ""), report
    assert mongo_login["observer"][mongo_login["database"]]["sessions"].count_documents({}) == 0


def test_mongo_built_in_client_fails_loudly_when_the_server_refuses_a_command():
    _require("mongo", _MONGO.hostname or "localhost", _MONGO.port or 27017)
    report = _run_without_packages(_WRITE_ONE_SESSION, {
        "TINA4_SESSION_BACKEND": "mongodb",
        "TINA4_SESSION_MONGO_URI": MONGO_URI,
        # A space is not allowed in a database name: the server answers ok: 0.
        "TINA4_SESSION_MONGO_DB": "tina4 refused",
    })
    assert report["no_pymongo"] is True, report
    assert "Invalid namespace" in report.get("error", ""), report


def test_mongo_built_in_client_still_round_trips_without_credentials():
    _require("mongo", _MONGO.hostname or "localhost", _MONGO.port or 27017)
    import pymongo
    database = "tina4_builtin_" + uuid.uuid4().hex[:10]
    report = _run_without_packages(_WRITE_ONE_SESSION, {
        "TINA4_SESSION_BACKEND": "mongodb",
        "TINA4_SESSION_MONGO_URI": MONGO_URI,
        "TINA4_SESSION_MONGO_DB": database,
    })
    observer = pymongo.MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    try:
        assert report["no_pymongo"] is True, report
        assert report.get("read_back") == "alice", report
        assert observer[database]["sessions"].find_one({"_id": report["session_id"]})["data"]["user"] == "alice"
    finally:
        observer.drop_database(database)
        observer.close()


def test_mongo_sweep_removes_expired_records_and_keeps_a_zero_stamp():
    _require("mongo", _MONGO.hostname or "localhost", _MONGO.port or 27017)
    import pymongo
    from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler
    database = "tina4_sweep_" + uuid.uuid4().hex[:10]
    observer = pymongo.MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    try:
        sessions = observer[database]["sessions"]
        past = time.time() - 60
        sessions.insert_many([
            {"_id": "expired-1", "data": {}, "expires_at": past},
            {"_id": "expired-2", "data": {}, "expires_at": past},
            {"_id": "never-expires", "data": {}, "expires_at": 0},
            {"_id": "still-live", "data": {}, "expires_at": time.time() + 3600},
        ])
        MongoDBSessionHandler(url=MONGO_URI, database=database).gc(0)
        assert sorted(doc["_id"] for doc in sessions.find({})) == ["never-expires", "still-live"]
    finally:
        observer.drop_database(database)
        observer.close()


# ── Redis: bulk lengths are bytes ────────────────────────────────────────────

def test_redis_built_in_client_round_trips_a_non_ascii_key_prefix():
    _require("redis", _REDIS.hostname or "localhost", _REDIS.port or 6379)
    prefix = "sesión:" + uuid.uuid4().hex[:8] + ":"
    report = _run_without_packages(_WRITE_ONE_SESSION, {
        "TINA4_SESSION_BACKEND": "redis",
        "TINA4_SESSION_REDIS_HOST": _REDIS.hostname or "localhost",
        "TINA4_SESSION_REDIS_PORT": str(_REDIS.port or 6379),
        "TINA4_SESSION_REDIS_PREFIX": prefix,
    })
    assert report["no_redis"] is True, report
    assert report.get("read_back") == "alice", report
    # Seen from outside: the key really is stored under the UTF-8 prefix.
    with socket.create_connection((_REDIS.hostname or "localhost", _REDIS.port or 6379), timeout=5) as raw:
        key = (prefix + report["session_id"]).encode("utf-8")
        raw.sendall(b"*2\r\n$6\r\nEXISTS\r\n$" + str(len(key)).encode() + b"\r\n" + key + b"\r\n")
        exists = raw.recv(64)
        raw.sendall(b"*2\r\n$3\r\nDEL\r\n$" + str(len(key)).encode() + b"\r\n" + key + b"\r\n")
        raw.recv(64)
    assert exists == b":1\r\n", exists
