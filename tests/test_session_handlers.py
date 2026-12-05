# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tests for Tina4 Session Handlers — Redis, MongoDB, Valkey.
"""
Tests cover:
- Handler interface/contract verification (construction only, no dependency)
- Real write/read/destroy/expiry/gc round-trips against the LIVE Redis, Valkey
  and MongoDB, verified out-of-band with an INDEPENDENT client
- Loud skips naming host and port when a service is absent

3.13.95 -- the no-mock sweep. This file used to carry three MagicMock classes
(TestRedisHandlerMocked, TestMongoDBHandlerMocked, TestValkeyHandlerMocked) plus
two MagicMock-backed Session tests. They asserted the SHAPE of a call
(`setex.assert_called_once_with(...)`) and never proved a single byte reached a
server -- the same defect that let the Node MongoDB queue redeliver every
completed job for two releases. Every one of them is gone; the assertions they
were reaching for are now made against the real store.

The out-of-band verification clients below (`redis.Redis`, `pymongo.MongoClient`)
are NOT doubles: they are second, independent connections to the same real
server, used to observe what the handler actually stored. That is the
`test_write_path_contract.py::ContractConnection` pattern -- a write visible only
on the writing handle is exactly the bug a second connection catches.
"""
import json
import os
import socket as _socket
import time
import uuid
from urllib.parse import urlparse
import pytest


# ── Live-service targets ─────────────────────────────────────────
# The integration tests below run a real write->read->destroy round-trip against
# the provisioned Redis/MongoDB/Valkey. They are gated on the service being
# REACHABLE (not on an opt-in env var), so they RUN BY DEFAULT whenever the
# local/CI infra is up — the same pattern the other real-service suites use
# (test_queue_backends, test_database_drivers). An env var still overrides the
# target (CI sets TINA4_TEST_REDIS_URL, TINA4_TEST_MONGO_URI and
# TINA4_TEST_VALKEY_URL); it just defaults to the local docker infra.
# Under TINA4_REQUIRE_SERVICES (CI) a "not reachable" skip becomes a hard failure
# (see conftest.py), so a provisioned session backend can never silently no-op.


def _service_target(env_var: str, default_url: str, default_port: int) -> tuple[str, int]:
    parsed = urlparse(os.environ.get(env_var) or default_url)
    return (parsed.hostname or "localhost", parsed.port or default_port)


def _reachable(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with _socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_REDIS_HOST, _REDIS_PORT = _service_target("TINA4_TEST_REDIS_URL", "redis://localhost:6379", 6379)
_MONGO_HOST, _MONGO_PORT = _service_target("TINA4_TEST_MONGO_URI", "mongodb://localhost:27017", 27017)
_VALKEY_HOST, _VALKEY_PORT = _service_target("TINA4_TEST_VALKEY_URL", "redis://localhost:6380", 6380)


# ── Interface Contract Tests ─────────────────────────────────────



@pytest.fixture()
def no_session_env(monkeypatch):
    """Assert a DEFAULT against the code's defaults, not the machine's environment.

    A test that constructs a handler with no arguments and asserts host ==
    "localhost" is only testing the default when the environment holds no
    TINA4_SESSION_* / TINA4_*_HOST overrides. It passed on a laptop and failed
    the moment the four suites ran side by side with a per-framework Redis DB,
    Mongo database and memcached instance -- at which point it was measuring the
    machine, not the framework.

    Same shape as no_backend_env in tests/test_queue_backends.py.
    """
    prefixes = ("TINA4_SESSION_", "TINA4_REDIS", "TINA4_VALKEY", "TINA4_MONGO",
                "TINA4_MEMCACHED")
    for name in [k for k in os.environ if k.startswith(prefixes)]:
        monkeypatch.delenv(name, raising=False)


class TestSessionHandlerContract:
    """Verify that all handlers extend SessionHandler and implement required methods."""

    def test_redis_handler_extends_session_handler(self):
        from tina4_python.session import SessionHandler
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        assert issubclass(RedisSessionHandler, SessionHandler)
        handler = RedisSessionHandler()
        assert callable(getattr(handler, "read", None))
        assert callable(getattr(handler, "write", None))
        assert callable(getattr(handler, "destroy", None))
        assert callable(getattr(handler, "gc", None))

    def test_mongodb_handler_extends_session_handler(self):
        from tina4_python.session import SessionHandler
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        assert issubclass(MongoDBSessionHandler, SessionHandler)
        handler = MongoDBSessionHandler()
        assert callable(getattr(handler, "read", None))
        assert callable(getattr(handler, "write", None))
        assert callable(getattr(handler, "destroy", None))
        assert callable(getattr(handler, "gc", None))

    def test_valkey_handler_extends_session_handler(self):
        from tina4_python.session import SessionHandler
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        assert issubclass(ValkeySessionHandler, SessionHandler)
        handler = ValkeySessionHandler()
        assert callable(getattr(handler, "read", None))
        assert callable(getattr(handler, "write", None))
        assert callable(getattr(handler, "destroy", None))
        assert callable(getattr(handler, "gc", None))

    def test_database_handler_extends_session_handler(self):
        from tina4_python.session import SessionHandler, DatabaseSessionHandler
        from tina4_python.database import Database

        db = Database("sqlite::memory:")
        assert issubclass(DatabaseSessionHandler, SessionHandler)
        handler = DatabaseSessionHandler(db)
        assert callable(getattr(handler, "read", None))
        assert callable(getattr(handler, "write", None))
        assert callable(getattr(handler, "destroy", None))
        assert callable(getattr(handler, "gc", None))


# ── Redis Handler Tests ──────────────────────────────────────────


class TestRedisHandlerConfig:
    """Test Redis handler configuration without connecting."""

    def test_default_config(self, no_session_env):
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        handler = RedisSessionHandler()
        assert handler._host == "localhost"
        assert handler._port == 6379
        assert handler._db == 0
        assert handler._ttl == 3600  # default documented in redis_handler.py
        assert handler._prefix == "tina4:session:"

    def test_custom_config(self):
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        handler = RedisSessionHandler(
            host="redis.example.com",
            port=6380,
            db=2,
            ttl=3600,
            prefix="myapp:sess:",
            password="secret",
        )
        assert handler._host == "redis.example.com"
        assert handler._port == 6380
        assert handler._db == 2
        assert handler._ttl == 3600
        assert handler._prefix == "myapp:sess:"
        assert handler._password == "secret"

    def test_env_config(self, no_session_env, monkeypatch):
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        monkeypatch.setenv("TINA4_SESSION_REDIS_HOST", "redis-env")
        monkeypatch.setenv("TINA4_SESSION_REDIS_PORT", "6390")
        monkeypatch.setenv("TINA4_SESSION_REDIS_PASSWORD", "envpass")
        monkeypatch.setenv("TINA4_SESSION_REDIS_DB", "3")
        monkeypatch.setenv("TINA4_SESSION_TTL", "7200")

        handler = RedisSessionHandler()
        assert handler._host == "redis-env"
        assert handler._port == 6390
        assert handler._password == "envpass"
        assert handler._db == 3
        assert handler._ttl == 7200

    def test_gc_is_noop(self):
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        handler = RedisSessionHandler()
        handler.gc(1800)  # Should not raise


# TestRedisHandlerMocked lived here. It drove read/write/destroy/close against a
# MagicMock and asserted setex/delete CALL SHAPES. Deleted in the no-mock sweep;
# every assertion it made now runs against the live Redis in
# TestRedisIntegration below, where the key name, the TTL and the deletion are
# read back off the server with an independent client.


# ── MongoDB Handler Tests ────────────────────────────────────────


class TestMongoDBHandlerConfig:
    """Test MongoDB handler configuration without connecting."""

    def test_default_config(self, no_session_env):
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        handler = MongoDBSessionHandler()
        assert handler._host == "localhost"
        assert handler._port == 27017
        assert handler._database == "tina4"
        assert handler._collection_name == "sessions"
        assert handler._ttl == 3600  # default documented in mongodb_handler.py

    def test_custom_config(self):
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        handler = MongoDBSessionHandler(
            url="mongodb://mongo.example.com:27018",
            database="myapp",
            collection="user_sessions",
            ttl=3600,
        )
        assert handler._host == "mongo.example.com"
        assert handler._port == 27018
        assert handler._database == "myapp"
        assert handler._collection_name == "user_sessions"
        assert handler._ttl == 3600

    def test_env_config(self, no_session_env, monkeypatch):
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        monkeypatch.setenv("TINA4_SESSION_MONGO_URL", "mongodb://mongo-env:27019")
        monkeypatch.setenv("TINA4_SESSION_MONGO_DB", "envdb")
        monkeypatch.setenv("TINA4_SESSION_MONGO_COLLECTION", "env_sessions")
        monkeypatch.setenv("TINA4_SESSION_TTL", "7200")

        handler = MongoDBSessionHandler()
        assert handler._host == "mongo-env"
        assert handler._port == 27019
        assert handler._database == "envdb"
        assert handler._collection_name == "env_sessions"
        assert handler._ttl == 7200

    def test_url_parsing(self):
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        handler = MongoDBSessionHandler(url="mongodb://user:pass@db.host.com:27020/mydb")
        assert handler._host == "db.host.com"
        assert handler._port == 27020


@pytest.mark.skipif(
    not _reachable(_MONGO_HOST, _MONGO_PORT),
    reason=f"MongoDB is not reachable at {_MONGO_HOST}:{_MONGO_PORT}",
)
class TestMongoDBHandlerReal:
    """MongoDB handler against a REAL MongoDB server.

    This class replaces a MagicMock-based one. The mocks asserted the SHAPE of
    the pymongo calls (``update_one`` was called, the filter had ``$lt`` on
    ``last_accessed``), which is not the same thing as the handler working - and
    two of those assertions were pinning the destroy-on-unstamped defect in
    place, so the mock suite went green while the bug shipped.

    Every assertion below is made OUT OF BAND with an independent pymongo
    handle, never through the code under test.
    """

    @pytest.fixture
    def handler(self):
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        pytest.importorskip("pymongo", reason="pymongo is not installed")
        instance = MongoDBSessionHandler(
            url=f"mongodb://{_MONGO_HOST}:{_MONGO_PORT}",
            database="tina4_test",
            collection="session_handlers",
            ttl=3600,
        )
        instance._collection.delete_many({})
        yield instance
        try:
            instance._collection.delete_many({})
        finally:
            instance.close()

    def _probe(self):
        """An INDEPENDENT client for out-of-band assertions."""
        import pymongo

        return pymongo.MongoClient(
            f"mongodb://{_MONGO_HOST}:{_MONGO_PORT}", serverSelectionTimeoutMS=3000
        )["tina4_test"]["session_handlers"]

    def test_read_returns_empty_when_no_doc(self, handler):
        assert handler.read("no-such-session") == {}

    def test_read_returns_session_data(self, handler):
        handler.write("session-1", {"user_id": 42}, 3600)
        assert handler.read("session-1") == {"user_id": 42}

    def test_read_expired_session_returns_empty_and_destroys(self, handler):
        """A GENUINELY expired document still reads empty and is still destroyed."""
        self._probe().insert_one({
            "_id": "session-1",
            "data": {"user_id": 42},
            "expires_at": time.time() - 120,
        })

        assert handler.read("session-1") == {}
        assert self._probe().find_one({"_id": "session-1"}) is None

    def test_read_unstamped_document_survives(self, handler):
        """A document carrying NO expiry must be returned and KEPT.

        The old relative shape (``time.time() - doc.get("last_accessed", 0) >
        self._ttl``) fed a missing stamp into a subtraction that is always true
        and then called destroy(), so an unstamped document was silently
        destroyed on first read.
        """
        self._probe().insert_one({"_id": "naked", "data": {"user_id": 42}})

        assert handler.read("naked") == {"user_id": 42}
        assert self._probe().find_one({"_id": "naked"}) is not None

    def test_write_upserts(self, handler):
        handler.write("session-1", {"user_id": 42}, 3600)
        handler.write("session-1", {"user_id": 43}, 3600)

        assert self._probe().count_documents({"_id": "session-1"}) == 1
        assert handler.read("session-1") == {"user_id": 43}

    def test_write_honours_the_per_call_ttl(self, handler):
        handler.write("shortlived", {"user_id": 42}, 1)

        stored = self._probe().find_one({"_id": "shortlived"})
        assert stored["expires_at"] - time.time() < 5, "a ttl of 1s must not become the 3600s default"

    def test_destroy(self, handler):
        handler.write("session-1", {"user_id": 42}, 3600)
        handler.destroy("session-1")

        assert self._probe().find_one({"_id": "session-1"}) is None

    def test_gc_deletes_expired_but_keeps_unstamped(self, handler):
        probe = self._probe()
        probe.insert_one({"_id": "stale", "data": {"a": 1}, "expires_at": time.time() - 120})
        probe.insert_one({"_id": "naked", "data": {"a": 1}})
        probe.insert_one({"_id": "zeroed", "data": {"a": 1}, "expires_at": 0})

        handler.gc(1800)

        assert probe.find_one({"_id": "stale"}) is None, "a genuinely expired doc must be swept"
        assert probe.find_one({"_id": "naked"}) is not None, "an unstamped doc must never be swept"
        assert probe.find_one({"_id": "zeroed"}) is not None, "a zero-stamped doc must never be swept"



# ── Valkey Handler Tests ─────────────────────────────────────────


class TestValkeyHandlerConfig:
    """Test Valkey handler configuration without connecting."""

    def test_default_config(self, no_session_env):
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        handler = ValkeySessionHandler()
        assert handler._host == "localhost"
        assert handler._port == 6379
        assert handler._db == 0
        assert handler._ttl == 3600  # default documented in valkey_handler.py
        assert handler._prefix == "tina4:session:"

    def test_custom_config(self):
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        handler = ValkeySessionHandler(
            host="valkey.example.com",
            port=6380,
            db=1,
            ttl=3600,
            prefix="valkey:sess:",
            password="valkeypass",
        )
        assert handler._host == "valkey.example.com"
        assert handler._port == 6380
        assert handler._db == 1
        assert handler._ttl == 3600
        assert handler._prefix == "valkey:sess:"
        assert handler._password == "valkeypass"

    def test_env_config(self, no_session_env, monkeypatch):
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        monkeypatch.setenv("TINA4_SESSION_VALKEY_HOST", "valkey-env")
        monkeypatch.setenv("TINA4_SESSION_VALKEY_PORT", "6400")
        monkeypatch.setenv("TINA4_SESSION_VALKEY_PASSWORD", "envpass")
        monkeypatch.setenv("TINA4_SESSION_VALKEY_DB", "5")
        monkeypatch.setenv("TINA4_SESSION_TTL", "900")

        handler = ValkeySessionHandler()
        assert handler._host == "valkey-env"
        assert handler._port == 6400
        assert handler._password == "envpass"
        assert handler._db == 5
        assert handler._ttl == 900

    def test_gc_is_noop(self):
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        handler = ValkeySessionHandler()
        handler.gc(1800)  # Should not raise


# TestValkeyHandlerMocked lived here. It never opened a socket to Valkey, so it
# would have kept passing with the handler pointed at the wrong port entirely.
# Deleted; see TestValkeyIntegration, which talks to the real daemon on 6380.


# ── Database Session Handler Tests ────────────────────────────────


class TestDatabaseSessionHandler:
    """Test DatabaseSessionHandler with a real SQLite in-memory database."""

    def _make_handler(self):
        from tina4_python.session import DatabaseSessionHandler
        from tina4_python.database import Database

        db = Database("sqlite::memory:")
        handler = DatabaseSessionHandler(db)
        return handler

    def test_write_and_read(self):
        handler = self._make_handler()
        handler.write("sess-1", {"user_id": 42, "role": "admin"}, ttl=1800)
        result = handler.read("sess-1")
        assert result == {"user_id": 42, "role": "admin"}

    def test_read_nonexistent(self):
        handler = self._make_handler()
        result = handler.read("nonexistent-session")
        assert result == {}

    def test_destroy(self):
        handler = self._make_handler()
        handler.write("sess-2", {"user_id": 99}, ttl=1800)
        assert handler.read("sess-2") == {"user_id": 99}
        handler.destroy("sess-2")
        assert handler.read("sess-2") == {}

    def test_expiry(self):
        handler = self._make_handler()
        handler.write("sess-3", {"user_id": 7}, ttl=1)
        time.sleep(1.5)
        result = handler.read("sess-3")
        assert result == {}

    def test_gc(self):
        handler = self._make_handler()
        # Write two sessions with very short TTL (already expired)
        handler.write("expired-1", {"a": 1}, ttl=1)
        handler.write("expired-2", {"b": 2}, ttl=1)
        # Write one session that is still valid
        handler.write("valid-1", {"c": 3}, ttl=3600)
        time.sleep(1.5)
        handler.gc(1800)
        # Expired sessions should be cleaned up
        assert handler.read("expired-1") == {}
        assert handler.read("expired-2") == {}
        # Valid session should still exist
        assert handler.read("valid-1") == {"c": 3}


class TestResolveHandlerDatabase:
    """Test that Session._resolve_handler returns DatabaseSessionHandler for database backend."""

    def test_resolve_handler_database(self, monkeypatch):
        from tina4_python.session import Session, DatabaseSessionHandler
        from tina4_python.database import Database
        from tina4_python.orm import model as orm_model

        monkeypatch.setenv("TINA4_SESSION_BACKEND", "database")
        # Bind a REAL in-memory SQLite database — the database backend resolves
        # whatever connection the ORM is bound to, exactly as it does in a live
        # app. No patching: _resolve_handler() runs for real and the returned
        # handler is wired to this real db.
        prev_db = orm_model._database
        db = Database("sqlite::memory:")
        orm_model.bind_database(db)
        try:
            handler = Session._resolve_handler()
            assert isinstance(handler, DatabaseSessionHandler)
            # Exercise the real handler end-to-end against the real SQLite db.
            handler.write("resolve-1", {"user_id": 5}, ttl=3600)
            assert handler.read("resolve-1") == {"user_id": 5}
            handler.destroy("resolve-1")
            assert handler.read("resolve-1") == {}
        finally:
            orm_model._database = prev_db


# ── Session Integration Tests ────────────────────────────────────


class TestSessionWithHandlers:
    """Session over a REAL backend, proven by a CROSS-INSTANCE read-back.

    Both tests here used a MagicMock client and asserted
    ``session.get("user_id") == 42`` immediately after ``session.set`` -- which
    reads the in-process dict, not the store. They passed for a handler that
    discarded every write. The only assertion that proves a value left the
    process is a SECOND Session, built on a SECOND handler instance, resuming
    the same id and finding the value; that is what these do now.
    """

    def test_session_with_redis_handler(self):
        """Session over a REAL Redis: mint, persist, resume, destroy.

        3.13.95: this test used a MagicMock Redis client, which is a mock test
        and forbidden outright -- it also meant the Redis session path had never
        been proven against a live server. It now drives the real one, and it
        pins strict mode (ADR-0021): a known id resumes, an unknown one does not.

        A SEPARATE handler for the reader (from feature/no-mock-sweep) so the
        value is proven to cross a real connection, not just an in-process cache.
        The id is the one start() ISSUES -- ADR-0021 refuses to adopt an id the
        store never issued, so asserting start(chosen) == chosen cannot hold.
        """
        from tina4_python.session import Session
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        if not _reachable(_REDIS_HOST, _REDIS_PORT):
            pytest.skip(f"redis not reachable at {_REDIS_HOST}:{_REDIS_PORT}")
        writer = RedisSessionHandler(host=_REDIS_HOST, port=_REDIS_PORT)

        session = Session(handler=writer, ttl=600)
        sid = session.start()
        session.set("user_id", 42)
        assert session.save() is True
        try:
            reader = RedisSessionHandler(host=_REDIS_HOST, port=_REDIS_PORT)
            resumed = Session(handler=reader, ttl=600)
            assert resumed.start(sid) == sid, "a real Redis session failed to resume"
            assert resumed.get("user_id") == 42, (
                "the value never reached Redis -- Session.save() did not persist"
            )

            # Negative half: an id Redis has never seen is not adopted.
            assert Session(handler=reader, ttl=600).start("neverissuedbyus000") != \
                "neverissuedbyus000"
        finally:
            writer.destroy(sid)

    def test_session_with_valkey_handler(self):
        """Same contract over a REAL Valkey (previously a MagicMock too)."""
        from tina4_python.session import Session
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        if not _reachable(_VALKEY_HOST, _VALKEY_PORT):
            pytest.skip(f"valkey not reachable at {_VALKEY_HOST}:{_VALKEY_PORT}")
        writer = ValkeySessionHandler(host=_VALKEY_HOST, port=_VALKEY_PORT)

        session = Session(handler=writer, ttl=600)
        sid = session.start()
        session.set("user_id", 43)
        assert session.save() is True
        try:
            # Separate handler == separate connection to the real server.
            reader = ValkeySessionHandler(host=_VALKEY_HOST, port=_VALKEY_PORT)
            resumed = Session(handler=reader, ttl=600)
            assert resumed.start(sid) == sid, "a real Valkey session failed to resume"
            assert resumed.get("user_id") == 43

            # A SECOND write on the original session must also cross the wire.
            # (This half came from feature/no-mock-sweep; it has to live inside
            # the same try, because the finally below destroys sid and ADR-0021
            # then correctly refuses to adopt it again.)
            session.set("lang", "en")
            assert session.save() is True
            again = Session(handler=ValkeySessionHandler(host=_VALKEY_HOST, port=_VALKEY_PORT), ttl=600)
            assert again.start(sid) == sid
            assert again.get("lang") == "en", (
                "the value never reached Valkey -- Session.save() did not persist"
            )
        finally:
            writer.destroy(sid)
            writer.close()


# ── Integration Tests (require actual services) ─────────────────


def _observer(host: int, port: int, db: int = 0):
    """A SECOND, independent connection to the real Redis/Valkey.

    Not a double -- it is the witness. Everything the deleted MagicMock classes
    asserted about key names and TTLs is asserted here against what the server
    actually holds, on a connection the handler under test does not own.

    It must witness the SAME database the handler wrote to. It was pinned to
    db=0 while the handler honours TINA4_SESSION_REDIS_DB, so the moment the
    four suites ran side by side on their own db numbers the witness looked in
    an empty database and reported "nothing stored", "TTL -2" and "exists 0" -
    eight failures that read as data loss and were only ever a mismatch about
    WHERE to look.
    """
    import redis as redis_pkg

    return redis_pkg.Redis(host=host, port=port, db=db, decode_responses=True)


class _RedisLikeContract:
    """Shared real-server contract for the Redis and Valkey handlers.

    Valkey is a separate daemon on a separate port speaking its own build of the
    protocol; running the identical contract against both is the point.
    """

    HOST: str = ""
    PORT: int = 0
    NAME: str = ""
    # The key PREFIX is a coordinate like the host, the port and the db number.
    # Every assertion below used to spell "tina4:session:" literally, which is
    # only the DEFAULT - the handlers read TINA4_SESSION_REDIS_PREFIX and
    # TINA4_SESSION_VALKEY_PREFIX, so the moment a deployment or an isolated test
    # run names its keys, the witness would look for a key nobody wrote and
    # report data loss. Each subclass resolves it from the same variable its
    # handler reads.
    PREFIX: str = "tina4:session:"

    def _handler(self, **kw):
        raise NotImplementedError

    def _sid(self):
        return f"itest-{uuid.uuid4().hex}"

    def test_read_write_destroy_cycle(self):
        handler = self._handler(ttl=60)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"user_id": 99})
            assert handler.read(sid)["user_id"] == 99
            handler.destroy(sid)
            assert handler.read(sid) == {}
            assert obs.exists(f"{self.PREFIX}{sid}") == 0, "the key survived destroy()"
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()

    def test_read_of_a_never_written_id_is_empty(self):
        # A genuinely unknown key on a HEALTHY server: empty, not an error.
        handler = self._handler(ttl=60)
        try:
            assert handler.read(self._sid()) == {}
        finally:
            handler.close()

    def test_write_stores_json_under_the_prefixed_key(self):
        # Replaces setex.assert_called_once_with(...): read the real bytes back
        # off the server on an independent connection.
        handler = self._handler(ttl=600)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"user_id": 42, "role": "admin"}, ttl=600)
            raw = obs.get(f"{self.PREFIX}{sid}")
            assert raw is not None, f"nothing stored at {self.PREFIX}{sid}"
            assert json.loads(raw) == {"user_id": 42, "role": "admin"}
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()

    def test_explicit_ttl_is_applied_by_the_server(self):
        handler = self._handler(ttl=60)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"user_id": 42}, ttl=600)
            ttl = obs.ttl(f"{self.PREFIX}{sid}")
            assert 590 <= ttl <= 600, f"server reports TTL {ttl}, expected ~600"
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()

    def test_default_ttl_is_applied_by_the_server(self):
        handler = self._handler(ttl=1800)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"user_id": 42})  # no ttl arg -> handler default
            ttl = obs.ttl(f"{self.PREFIX}{sid}")
            assert 1790 <= ttl <= 1800, f"server reports TTL {ttl}, expected ~1800"
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()

    def test_a_custom_prefix_changes_the_real_key(self):
        prefix = f"probe:{uuid.uuid4().hex[:8]}:"
        handler = self._handler(ttl=60, prefix=prefix)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"a": 1})
            assert obs.exists(f"{prefix}{sid}") == 1
            assert obs.exists(f"{self.PREFIX}{sid}") == 0
        finally:
            obs.delete(f"{prefix}{sid}")
            obs.close()
            handler.close()

    @pytest.mark.slow
    def test_the_ttl_actually_expires_the_session(self):
        # The MagicMock version could only ever assert the NUMBER 600 was passed.
        # This waits for the real server to drop the real key.
        handler = self._handler(ttl=60)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"user_id": 1}, ttl=1)
            assert handler.read(sid) == {"user_id": 1}
            time.sleep(1.5)
            assert obs.exists(f"{self.PREFIX}{sid}") == 0, "server kept an expired key"
            assert handler.read(sid) == {}
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()

    def test_corrupt_stored_bytes_read_as_an_empty_session(self):
        # Genuinely corrupt data in the real store, planted by an independent
        # client -- not a mocked return value.
        handler = self._handler(ttl=60)
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            obs.set(f"{self.PREFIX}{sid}", "not-json")
            assert handler.read(sid) == {}
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()

    def test_close_releases_the_connection_and_is_repeatable(self):
        handler = self._handler(ttl=60)
        sid = self._sid()
        try:
            handler.write(sid, {"x": 1})
            handler.close()
            handler.close()  # idempotent against a real client
            # redis-py reconnects on demand: the handler is still usable, which
            # proves close() released rather than corrupted the pool.
            assert handler.read(sid) == {"x": 1}
        finally:
            handler.destroy(sid)
            handler.close()

    def test_the_zero_dependency_raw_protocol_path_talks_to_the_same_server(self):
        """The RESP fallback used when the `redis` package is absent.

        Selecting it is real configuration (the same switch __init__ makes when
        the import fails), not a double: the socket, the RESP framing and the
        server are all real. Nothing in the suite had ever run this path.
        """
        handler = self._handler(ttl=60)
        handler._use_redis_pkg = False
        handler._redis_client = None
        sid = self._sid()
        obs = _observer(self.HOST, self.PORT, self.DB)
        try:
            handler.write(sid, {"raw": True}, ttl=300)
            assert obs.ttl(f"{self.PREFIX}{sid}") > 0
            assert handler.read(sid) == {"raw": True}
            handler.destroy(sid)
            assert obs.exists(f"{self.PREFIX}{sid}") == 0
        finally:
            obs.delete(f"{self.PREFIX}{sid}")
            obs.close()
            handler.close()


@pytest.mark.skipif(
    not _reachable(_REDIS_HOST, _REDIS_PORT),
    reason=f"redis not reachable at {_REDIS_HOST}:{_REDIS_PORT}",
)
class TestRedisIntegration(_RedisLikeContract):
    """Real Redis. No doubles anywhere in this class."""

    HOST, PORT, NAME = _REDIS_HOST, _REDIS_PORT, "redis"
    DB = int(os.environ.get("TINA4_SESSION_REDIS_DB", "0") or 0)
    PREFIX = os.environ.get("TINA4_SESSION_REDIS_PREFIX") or "tina4:session:"

    def _handler(self, **kw):
        from tina4_python.session_handlers.redis_handler import RedisSessionHandler

        return RedisSessionHandler(host=_REDIS_HOST, port=_REDIS_PORT, **kw)


@pytest.mark.skipif(
    not _reachable(_VALKEY_HOST, _VALKEY_PORT),
    reason=f"valkey not reachable at {_VALKEY_HOST}:{_VALKEY_PORT}",
)
class TestValkeyIntegration(_RedisLikeContract):
    """Real Valkey on its own port and its own daemon. No doubles."""

    HOST, PORT, NAME = _VALKEY_HOST, _VALKEY_PORT, "valkey"
    DB = int(os.environ.get("TINA4_SESSION_VALKEY_DB", "0") or 0)
    PREFIX = os.environ.get("TINA4_SESSION_VALKEY_PREFIX") or "tina4:session:"

    def _handler(self, **kw):
        from tina4_python.session_handlers.valkey_handler import ValkeySessionHandler

        return ValkeySessionHandler(host=_VALKEY_HOST, port=_VALKEY_PORT, **kw)


@pytest.mark.skipif(
    not _reachable(_MONGO_HOST, _MONGO_PORT),
    reason=f"mongo not reachable at {_MONGO_HOST}:{_MONGO_PORT}",
)
class TestMongoDBIntegration:
    """Real MongoDB. Documents are observed with an independent pymongo client."""

    URL = f"mongodb://{_MONGO_HOST}:{_MONGO_PORT}"

    def _handler(self, **kw):
        from tina4_python.session_handlers.mongodb_handler import MongoDBSessionHandler

        return MongoDBSessionHandler(url=self.URL, **kw)

    def _observer(self, collection="sessions"):
        """The witness must open the SAME database the handler wrote to.

        This was pinned to client["tina4"] while the handler honours
        TINA4_SESSION_MONGO_DB, so with a per-framework database configured the
        witness looked in an empty one and reported count_documents == 0 and
        find_one is None - four failures that read as the session never being
        written. Same root cause as the redis/valkey witness and the TTL probe:
        a test reaching past the framework to the real server must resolve the
        SAME configuration the framework resolved.
        """
        import pymongo

        client = pymongo.MongoClient(self.URL, serverSelectionTimeoutMS=3000)
        database = os.environ.get("TINA4_SESSION_MONGO_DB") or "tina4"
        return client, client[database][collection]

    def _sid(self):
        return f"itest-{uuid.uuid4().hex}"

    def test_read_write_destroy_cycle(self):
        handler = self._handler(ttl=60)
        sid = self._sid()
        client, coll = self._observer()
        try:
            handler.write(sid, {"user_id": 99})
            assert handler.read(sid)["user_id"] == 99
            handler.destroy(sid)
            assert handler.read(sid) == {}
            assert coll.find_one({"_id": sid}) is None, "the document survived destroy()"
        finally:
            coll.delete_one({"_id": sid})
            client.close()
            handler.close()

    def test_a_second_handler_instance_reads_the_same_document(self):
        # Durability, not local state: the reader is a separate client.
        writer = self._handler(ttl=60)
        reader = self._handler(ttl=60)
        sid = self._sid()
        try:
            writer.write(sid, {"user_id": 7, "role": "admin"})
            assert reader.read(sid) == {"user_id": 7, "role": "admin"}
        finally:
            writer.destroy(sid)
            writer.close()
            reader.close()

    def test_read_of_a_never_written_id_is_empty(self):
        handler = self._handler(ttl=60)
        try:
            assert handler.read(self._sid()) == {}
        finally:
            handler.close()

    def test_write_upserts_rather_than_duplicating(self):
        handler = self._handler(ttl=60)
        sid = self._sid()
        client, coll = self._observer()
        try:
            handler.write(sid, {"n": 1})
            handler.write(sid, {"n": 2})
            assert coll.count_documents({"_id": sid}) == 1
            assert coll.find_one({"_id": sid})["data"] == {"n": 2}
        finally:
            coll.delete_one({"_id": sid})
            client.close()
            handler.close()

    @pytest.mark.slow
    def test_a_genuinely_aged_document_reads_empty_and_is_removed(self):
        # The mocked version fabricated last_accessed. This lets a REAL document
        # age past a REAL ttl and then checks Mongo no longer holds it.
        handler = self._handler(ttl=1)
        sid = self._sid()
        client, coll = self._observer()
        try:
            handler.write(sid, {"user_id": 42})
            assert coll.find_one({"_id": sid}) is not None
            time.sleep(1.5)
            assert handler.read(sid) == {}
            assert coll.find_one({"_id": sid}) is None, (
                "an expired read must destroy the document, not just hide it"
            )
        finally:
            coll.delete_one({"_id": sid})
            client.close()
            handler.close()

    @pytest.mark.slow
    def test_gc_removes_only_the_genuinely_expired_documents(self):
        # Own collection so gc() cannot disturb anything else in the database.
        coll_name = f"sessions_gc_{uuid.uuid4().hex[:8]}"
        handler = self._handler(ttl=3600, collection=coll_name)
        client, coll = self._observer(coll_name)
        old_a, old_b, fresh = self._sid(), self._sid(), self._sid()
        try:
            # Expiry is an ABSOLUTE deadline baked in at write time, so the
            # per-call ttl is what makes a document genuinely expired. gc() takes
            # max_lifetime for interface parity only and does NOT use it -- the
            # old relative "anything touched more than Ns ago" shape cannot
            # express this, and passing 1 here swept nothing.
            handler.write(old_a, {"a": 1}, 1)
            handler.write(old_b, {"b": 2}, 1)
            time.sleep(2)
            handler.write(fresh, {"c": 3}, 3600)
            handler.gc(1)
            assert coll.find_one({"_id": old_a}) is None
            assert coll.find_one({"_id": old_b}) is None
            assert coll.find_one({"_id": fresh}) is not None, "gc ate a live session"
            assert coll.count_documents({}) == 1
        finally:
            coll.drop()
            client.close()
            handler.close()


# ── Import Tests ─────────────────────────────────────────────────


class TestImports:
    """Test that handlers can be imported from the package."""

    def test_import_from_package(self):
        from tina4_python.session_handlers import (
            RedisSessionHandler,
            MongoDBSessionHandler,
            ValkeySessionHandler,
        )

        assert RedisSessionHandler is not None
        assert MongoDBSessionHandler is not None
        assert ValkeySessionHandler is not None

    def test_instantiate_without_connection(self):
        from tina4_python.session_handlers import (
            RedisSessionHandler,
            MongoDBSessionHandler,
            ValkeySessionHandler,
        )

        redis_h = RedisSessionHandler()
        mongo_h = MongoDBSessionHandler()
        valkey_h = ValkeySessionHandler()
        assert redis_h is not None
        assert mongo_h is not None
        assert valkey_h is not None
