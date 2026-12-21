# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Session — Pluggable session backends, zero core dependencies.
"""
File-based sessions by default. Pluggable backends for Redis, MongoDB, Database.

    from tina4_python.session import Session, FileSessionHandler

    session = Session(handler=FileSessionHandler("/tmp/sessions"))
    session.start("session-id-123")
    session.set("user_id", 42)
    session.get("user_id")  # 42
    session.save()
"""
import os
import re
import json
import time
import hashlib
import secrets
import threading
from pathlib import Path


#: A session id is OPAQUE — an unguessable lookup token and nothing else. It is
#: never a filename, a path, a SQL fragment or a Redis key fragment, so the only
#: characters it may contain are the ones every backend treats as inert.
#:
#: The alphabet is the RFC 4648 base64url set, which is exactly what all four
#: frameworks already mint: Python ``secrets.token_urlsafe(32)``, Ruby
#: ``SecureRandom.hex(32)``, PHP/Node ``hex(16)``. Validation is therefore
#: non-breaking for every id the family has ever issued, while rejecting the
#: ``.`` and ``/`` that turn a cookie into a path traversal.
#:
#: There is deliberately NO entropy floor here. Unguessability is guaranteed by
#: the framework's own minting (``secrets.token_urlsafe(32)``), not by inspecting
#: an id a trusted caller passed to ``start()`` on purpose — an app is entitled
#: to run ``session.start("my-session-id")`` with an id it manages itself, and a
#: length rule would break that without closing any attack. The 128-character
#: ceiling only bounds what an attacker can push through a backend key.
_SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def is_valid_session_id(session_id) -> bool:
    """True when ``session_id`` is a well-formed opaque session identifier.

    Callers pass UNTRUSTED input here (the session cookie is attacker-chosen),
    so anything that is not a string of the opaque alphabet is rejected.
    """
    # fullmatch, not match: "$" also matches before a trailing newline, so
    # match() let "abc\n" through.
    return isinstance(session_id, str) and bool(_SESSION_ID_PATTERN.fullmatch(session_id))


#: A cookie name must be an HTTP token (RFC 9110 ``tchar``), the same rule the
#: response cookie API applies (ADR-0068).
_COOKIE_NAME_PATTERN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

#: Names already logged, so a bad setting is logged once, not on every request.
_logged_cookie_names: set = set()


def session_cookie_name() -> str:
    """Resolve the session cookie name — the single source of truth shared by
    the WRITE side (``Session.cookie_header``) and the READ side
    (``core/server._init_session``), so a cookie written under a renamed name is
    read back on the next request.

        TINA4_SESSION_NAME   Cookie name (default: ``tina4_session``)

    Keeping this in one place means the default can never drift between the two
    sides: an operator who sets ``TINA4_SESSION_NAME`` renames the cookie on both
    the emit and the parse paths at once.

    A blank value means the default. A value that is not an HTTP token (an
    ``=``, ``;``, space, line break or any other separator) could never be read
    back, so it is ignored: the error is logged once and ``tina4_session`` is
    used instead.
    """
    name = os.environ.get("TINA4_SESSION_NAME", "")
    if not name:
        return "tina4_session"
    if _COOKIE_NAME_PATTERN.fullmatch(name):
        return name
    if name not in _logged_cookie_names:
        _logged_cookie_names.add(name)
        from tina4_python.debug import Log
        Log.error(
            f"Cookie name must be a valid HTTP token [{json.dumps(name)}]: "
            "TINA4_SESSION_NAME is ignored and the session cookie is named tina4_session"
        )
    return "tina4_session"


def session_strict_mode() -> bool:
    """Is TINA4_SESSION_STRICT on? The single source of truth for the flag.

    Module level, not a Session attribute, because the REQUEST PATH has to be
    able to consult it when a Session could not be constructed at all - a
    handler whose constructor raises, or a refused TINA4_SESSION_BACKEND, both
    fail BEFORE there is an object to ask. That gap is why strict mode used to
    be inert on the request path: core/server.py swallowed the re-raise it was
    supposed to honour, and the caller got a cheerful 200 with no session.

        TINA4_SESSION_STRICT   re-raise instead of degrading (default: false)
    """
    return str(
        os.environ.get("TINA4_SESSION_STRICT", "false")
    ).strip().lower() in ("true", "1", "yes", "on")


#: TINA4_SESSION_TTL when it is unset, blank or not usable.
DEFAULT_SESSION_TTL = 3600

_ttl_warned: set = set()


def session_ttl() -> int:
    """The session lifetime in seconds, from ``TINA4_SESSION_TTL``.

    The one reader of the setting, so the stored deadline and the cookie can
    never disagree about it:

    * unset or blank: 3600;
    * a whole number of zero or more: that many seconds. ``0`` means the session
      never expires: the record keeps no deadline and the cookie carries no
      Max-Age, so the browser keeps it until it closes;
    * anything else (``-1``, ``abc``, ``1e3``, ``12.5``): 3600, with one warning
      naming the setting. A negative lifetime would hand the browser a cookie it
      deletes at once, and text used to break every request.
    """
    raw = os.environ.get("TINA4_SESSION_TTL")
    if raw is None or raw.strip() == "":
        return DEFAULT_SESSION_TTL
    value = raw.strip()
    if value.isascii() and value.isdigit():
        return int(value)
    if raw not in _ttl_warned:
        _ttl_warned.add(raw)
        from tina4_python.debug import Log
        Log.warning(
            f"TINA4_SESSION_TTL={raw!r} is not a whole number of seconds (0 or more); "
            f"using {DEFAULT_SESSION_TTL}"
        )
    return DEFAULT_SESSION_TTL


#: Saves of one session id inside this process take one of these locks, so
#: two requests (threads) that finish together merge one after the other
#: instead of both merging into the same old record. Striped, so the set never
#: grows with the number of sessions. Saves from different processes (several
#: workers, several hosts) are not covered: see Session.save().
_SAVE_LOCKS = tuple(threading.Lock() for _ in range(64))


def _save_lock(session_id: str) -> threading.Lock:
    return _SAVE_LOCKS[int(hashlib.sha256(session_id.encode()).hexdigest()[:8], 16) % len(_SAVE_LOCKS)]


def _fingerprint(value):
    """The stored form of a value, for telling whether a request changed it.

    A value that cannot be serialised gets a marker equal to nothing, so it
    always counts as changed: writing a value again is harmless, missing a
    change is not.
    """
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return object()


def _fingerprints(data: dict) -> dict:
    return {key: _fingerprint(value) for key, value in data.items()}


class SessionHandler:
    """Base class for session storage backends."""

    def read(self, session_id: str) -> dict:
        raise NotImplementedError

    def write(self, session_id: str, data: dict, ttl: int = 0):
        raise NotImplementedError

    def update(self, session_id: str, data: dict, ttl: int = 0) -> bool:
        """Write a record only if the store still holds it.

        False when it is gone: another request logged out or regenerated, and
        this write must not bring the session back. The built-in handlers do it
        in one step the store makes atomic. This default is for a handler that
        does not override it: a check and then a write, so a logout between the
        two can still be undone.
        """
        if not self.read(session_id):
            return False
        self.write(session_id, data, ttl)
        return True

    def destroy(self, session_id: str):
        raise NotImplementedError

    def gc(self, max_lifetime: int = 0):
        """Garbage-collect expired sessions."""
        pass


#: On Windows a record cannot be opened while a save renames its replacement
#: into place, and the rename is refused while the record is open. Either is
#: tried again this many times, 10 ms apart, before the error is reported.
#: POSIX has neither window.
_WINDOWS_RETRIES = 99 if os.name == "nt" else 0


def _retrying(action):
    for _ in range(_WINDOWS_RETRIES):
        try:
            return action()
        except PermissionError:
            time.sleep(0.01)
    return action()


def _read_file(target: Path) -> str:
    return _retrying(lambda: target.read_text(encoding="utf-8"))


def _replace_file(target: Path, text: str) -> None:
    """Write ``text`` to ``target`` whole or not at all.

    The record is written to a temporary file beside it and renamed over it, so
    a request reading the session while another saves it sees the old record or
    the new one, never a half-written file. A half-written file read as no
    session at all, which ended the session for that request.

    A record the operator made read-only is still refused, as it was when the
    record was written in place: the rename alone would replace it.
    """
    if target.exists():
        _retrying(lambda: open(target, "r+b").close())
    tmp = target.with_name(f"{target.name}.{secrets.token_hex(6)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        _retrying(lambda: os.replace(tmp, target))
    finally:
        tmp.unlink(missing_ok=True)


#: How long gc() leaves the marker of an ended session on disk.
_ENDED_MARKER_SECONDS = 3600


class FileSessionHandler(SessionHandler):
    """File-based session storage (default, zero-dep)."""

    def __init__(self, path: str = None, ttl: int = None):
        self._path = Path(
            path or os.environ.get("TINA4_SESSION_PATH", "data/sessions")
        )
        # TINA4_SESSION_TTL is the ONE session-lifetime variable and it must reach
        # EVERY backend (ADR-0024). redis, valkey, mongodb and memcached have
        # always read it; file and database had no ttl at all, so a bare
        # write(id, data) here stored _expires = 0 and the record NEVER EXPIRED
        # while the same call on memcached expired in an hour. Same call, two
        # contracts, on the two backends most likely to be used by default.
        #
        # This is a WRITE-time default only. read() must never consult it: the
        # deadline is absolute and baked in at write time, so a reader with a
        # different ttl can never judge someone else's record.
        self._ttl = int(ttl) if ttl is not None else session_ttl()
        self._path.mkdir(parents=True, exist_ok=True)

    def _file(self, session_id: str) -> Path:
        safe = hashlib.sha256(session_id.encode()).hexdigest()
        return self._path / f"{safe}.json"

    @staticmethod
    def _ended(record: Path) -> Path:
        """The marker destroy() leaves beside a record. A save that was already
        renaming its file into place finds it and takes the record away again."""
        return record.with_name(f"{record.name}.ended")

    def read(self, session_id: str) -> dict:
        f = self._file(session_id)
        if not f.exists() or self._ended(f).exists():
            return {}
        try:
            data = json.loads(_read_file(f))
            if data.get("_expires", 0) and time.time() > data["_expires"]:
                f.unlink(missing_ok=True)
                return {}
            return data.get("_data", {})
        except (PermissionError, IsADirectoryError):
            # Not "no such session": the record is there and could not be read.
            # Reported as a failed read, so this request neither ends the
            # session nor takes the client's id.
            raise
        except (json.JSONDecodeError, OSError):
            return {}

    def write(self, session_id: str, data: dict, ttl: int = 0):
        f = self._file(session_id)
        self._ended(f).unlink(missing_ok=True)
        self._store(f, data, ttl)

    def update(self, session_id: str, data: dict, ttl: int = 0) -> bool:
        f = self._file(session_id)
        ended = self._ended(f)
        if ended.exists() or not f.exists():
            return False
        self._store(f, data, ttl)
        # destroy() leaves its marker BEFORE it removes the record. So a rename
        # that landed after the removal always finds the marker here, and one
        # that landed before it was removed with the record.
        if ended.exists():
            _retrying(lambda: f.unlink(missing_ok=True))
            return False
        return True

    def _store(self, f: Path, data: dict, ttl: int) -> None:
        effective_ttl = ttl if ttl > 0 else self._ttl
        expires = time.time() + effective_ttl if effective_ttl > 0 else 0
        _replace_file(f, json.dumps({"_data": data, "_expires": expires}, default=str))

    def destroy(self, session_id: str):
        f = self._file(session_id)
        if not f.exists():
            return
        try:
            self._ended(f).touch()
        finally:
            _retrying(lambda: f.unlink(missing_ok=True))

    def gc(self, max_lifetime: int = 0):
        now = time.time()
        for f in self._path.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("_expires", 0) and now > data["_expires"]:
                    f.unlink(missing_ok=True)
            except (json.JSONDecodeError, OSError):
                f.unlink(missing_ok=True)
        # A marker only has to outlast a save that was already writing.
        for marker in self._path.glob("*.json.ended"):
            try:
                if now - marker.stat().st_mtime > _ENDED_MARKER_SECONDS:
                    marker.unlink(missing_ok=True)
            except OSError:
                pass


class DatabaseSessionHandler(SessionHandler):
    """Database-backed session storage. Uses whatever DB is connected."""

    def __init__(self, db, ttl: int = None):
        self._db = db
        # Same contract as FileSessionHandler above: TINA4_SESSION_TTL reaches
        # every backend (ADR-0024). Write-time default only - read() compares the
        # absolute stored deadline and never consults this.
        self._ttl = int(ttl) if ttl is not None else session_ttl()
        # NO NETWORK I/O IN A CONSTRUCTOR (ADR-0021). _ensure_table() runs
        # table_exists() + CREATE TABLE + commit() - real DDL on a real
        # connection - and it used to run HERE. Because the request path builds a
        # Session per request, that was DDL on every request, and it sat OUTSIDE
        # the log-loud-and-degrade policy: an unreachable database took the app
        # down at construction instead of degrading per request as designed.
        # The table is now created on first use, inside that policy.
        self._table_ready = False

    # The portable statement that shipped for every engine. VARCHAR(255) carries
    # TEXT affinity and DOUBLE PRECISION an 8-byte float on SQLite; it is DOUBLE
    # PRECISION (never REAL - REAL is single-precision float4 on PostgreSQL, which
    # test_session_expiry_contract pins) on the networked engines. Correct on
    # sqlite/postgres/mysql/mssql, which is why it was never per-engine before.
    _CREATE_TABLE_DEFAULT = "CREATE TABLE tina4_session (session_id VARCHAR(255) PRIMARY KEY, data TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)"
    # Firebird is the one engine that needs a different statement: it has NO TEXT
    # type, so the payload must be a VARCHAR (ceiling 8191 characters on this
    # engine alone), matching PHP/Ruby/Node. The prior single "data TEXT" CREATE
    # failed on Firebird with -607 "source column TEXT does not exist", so the
    # database session backend never worked there. table_exists() below covers
    # Firebird's lack of IF NOT EXISTS.
    _CREATE_TABLE_SQL = {
        "firebird": "CREATE TABLE tina4_session (session_id VARCHAR(255) NOT NULL PRIMARY KEY, data VARCHAR(8191) NOT NULL, expires_at DOUBLE PRECISION NOT NULL)",
    }

    #: How many times _ensure_table() tries the CREATE before a failure is real,
    #: and the base pause between tries (50, 100, 150, 200 ms). Same numbers in
    #: all four frameworks.
    _CREATE_ATTEMPTS = 5
    _CREATE_RETRY_DELAY = 0.05

    def _ensure_table(self):
        """Create tina4_session on first use - safely when processes race to do it.

        Every app that starts more than one process races here: all of them see
        no table and all of them CREATE. The losers fail, and each engine spells
        that differently - "already exists" on SQLite and MySQL, a pg_type unique
        violation on PostgreSQL, Msg 2714 on SQL Server, an RDB$RELATIONS unique
        violation on Firebird. So a failure is judged by RE-CHECKING whether the
        table now exists, never by parsing the message.

        The re-check is RETRIED because the loser can fail before the winner has
        committed: MySQL answers 1213 "Deadlock found" (two sessions upgrading
        the metadata lock inside CREATE TABLE) while the table is still
        invisible. Bounded, so a genuine failure (no CREATE grant) still raises.

        MEASURED before this: with six real processes, five of six died on EVERY
        engine - this used to CREATE with no guard at all.
        """
        if self._table_ready:
            return
        self._table_ready = True
        attempt = 1
        while not self._db.table_exists("tina4_session"):
            try:
                self._db.execute(self._create_table_sql())
                self._db.commit()
                return
            except Exception:
                # A failed statement leaves a PostgreSQL transaction aborted, and
                # a Firebird transaction can still be reading the old catalog;
                # roll back so the re-check sees the engine as it is now.
                try:
                    self._db.rollback()
                except Exception:
                    pass
                if attempt >= self._CREATE_ATTEMPTS:
                    if self._db.table_exists("tina4_session"):
                        return
                    raise
                time.sleep(self._CREATE_RETRY_DELAY * attempt)
                attempt += 1

    def _create_table_sql(self) -> str:
        try:
            engine = (self._db.get_database_type() or "").lower()
        except Exception:
            engine = ""
        return self._CREATE_TABLE_SQL.get(engine, self._CREATE_TABLE_DEFAULT)

    def read(self, session_id: str) -> dict:
        self._ensure_table()
        row = self._db.fetch_one(
            "SELECT data, expires_at FROM tina4_session WHERE session_id = ?",
            [session_id],
        )
        if not row:
            return {}
        if row["expires_at"] and time.time() > row["expires_at"]:
            self.destroy(session_id)
            return {}
        try:
            return json.loads(row["data"])
        except json.JSONDecodeError:
            return {}

    def write(self, session_id: str, data: dict, ttl: int = 0):
        self._ensure_table()
        if self._exists(session_id):
            self.update(session_id, data, ttl)
            return
        self._db.execute(
            "INSERT INTO tina4_session (session_id, data, expires_at) VALUES (?, ?, ?)",
            [session_id, json.dumps(data, default=str), self._deadline(ttl)],
        )
        self._db.commit()

    def update(self, session_id: str, data: dict, ttl: int = 0) -> bool:
        """An UPDATE never creates a row, so a session deleted meanwhile stays
        deleted. Whether it was there is read back: the adapters do not all
        report how many rows a statement touched."""
        self._ensure_table()
        self._db.execute(
            "UPDATE tina4_session SET data = ?, expires_at = ? WHERE session_id = ?",
            [json.dumps(data, default=str), self._deadline(ttl), session_id],
        )
        self._db.commit()
        return self._exists(session_id)

    def _deadline(self, ttl: int) -> float:
        effective_ttl = ttl if ttl > 0 else self._ttl
        return time.time() + effective_ttl if effective_ttl > 0 else 0

    def _exists(self, session_id: str) -> bool:
        return bool(self._db.fetch_one(
            "SELECT session_id FROM tina4_session WHERE session_id = ?",
            [session_id],
        ))

    def destroy(self, session_id: str):
        self._ensure_table()
        self._db.execute(
            "DELETE FROM tina4_session WHERE session_id = ?",
            [session_id],
        )
        self._db.commit()

    def gc(self, max_lifetime: int = 0):
        self._ensure_table()
        self._db.execute(
            "DELETE FROM tina4_session WHERE expires_at > 0 AND expires_at < ?",
            [time.time()],
        )
        self._db.commit()


class Session:
    """Session manager — works with any SessionHandler backend.

    Usage:
        session = Session()  # FileSessionHandler by default
        session.start()      # Generate or resume session
        session.set("key", "value")
        session.get("key")   # "value"
        session.save()
    """

    def __init__(self, handler: SessionHandler = None, ttl: int = None):
        self._handler = handler or self._resolve_handler()
        self._ttl = ttl or session_ttl()
        self._session_id: str | None = None
        self._data: dict = {}
        self._dirty: bool = False
        #: What this request last saw of the stored record, one fingerprint per
        #: key: taken by start() and again by every save. save() compares the
        #: live data against it to find the keys THIS request changed.
        self._loaded: dict = {}
        #: True when this request is working on a record the store holds:
        #: start() adopted one, or a save has written one since. An empty
        #: record does not count: it is no session (start() never adopts one).
        #: A save never re-creates such a record once another request has
        #: removed it.
        self._stored: bool = False
        #: True when clear() ran since the last save: the save then replaces the
        #: stored record instead of merging into it.
        self._cleared: bool = False
        #: True once this request found its session ended by another request
        #: (the record it loaded is gone). It stays ended for the rest of the
        #: request: regenerate() mints nothing either.
        self._ended: bool = False
        #: True when the LAST backend read raised rather than returning a miss.
        #: Lets start() tell "no such session" from "the store is unreachable".
        self._last_read_failed: bool = False
        #: True when start() kept the cookie's id because the store did not
        #: answer the read (ADR-0021 s6). The store has not confirmed the id, so
        #: for the rest of this request nothing is written under it and no
        #: cookie is sent: the browser keeps the cookie it holds and resumes
        #: once the store answers.
        self._unconfirmed: bool = False
        #: True once destroy() ran in this request: the one case the response
        #: tells the browser to drop the cookie (ADR-0087).
        self._destroyed: bool = False
        # Backend-failure policy (parity across all 4 frameworks): a backend
        # that becomes unreachable mid-request must NEVER take the whole app
        # down with it, and must NEVER fail silently. The default is
        # "log-loud + degrade" — a read failure logs an error and yields an
        # empty session, a write failure logs and is best-effort. Set
        # TINA4_SESSION_STRICT=true to re-raise instead (matches the `strict`
        # escape hatch used by events/seeding) when you'd rather a failed
        # persist surface loudly than be tolerated.
        self._strict: bool = session_strict_mode()

    # (session_strict_mode lives at module level so the REQUEST PATH can consult
    # the same flag without constructing a Session - see core/server.py, where a
    # failure happens BEFORE there is a Session to ask.)

    #: Every accepted TINA4_SESSION_BACKEND value, aliases included. Byte-identical
    #: membership in all four frameworks; this tuple is the one place it is written
    #: in Python, so the dispatch below and the error message can never disagree.
    VALID_BACKENDS = (
        "file", "filesystem",
        "redis",
        "valkey",
        "mongodb", "mongo",
        "memcached", "memcache",
        "database", "db",
    )

    #: The canonical name of each backend, for the error message. Listing every
    #: alias would make the message longer without making it clearer.
    CANONICAL_BACKENDS = ("file", "redis", "valkey", "mongodb", "memcached", "database")

    @staticmethod
    def _resolve_handler() -> SessionHandler:
        """
        Auto-select session handler from TINA4_SESSION_BACKEND env var.

        An UNRECOGNISED name raises ValueError. It used to fall through to the
        file handler silently, which is the worst possible answer: a typo in
        TINA4_SESSION_BACKEND ("redsi", "Redis" before normalisation was uniform)
        wrote sessions to local disk while the operator believed they were in
        Redis. Nothing logged, nothing failed, and the symptom appeared later as
        users being logged out whenever a request landed on another instance.

        A BLANK value still means file. An env var set to "" is a SET variable,
        so it never reaches os.environ.get's default; treating blank as an error
        would break every deployment that clears the var to take the default.
        """
        backend = os.environ.get("TINA4_SESSION_BACKEND", "file").lower().strip()
        if not backend:
            return FileSessionHandler()
        if backend not in Session.VALID_BACKENDS:
            raise ValueError(
                f'Unknown session backend "{backend}". '
                f'Valid backends: {", ".join(Session.CANONICAL_BACKENDS)}. '
                "Leave TINA4_SESSION_BACKEND unset for the file default."
            )
        if backend in ("file", "filesystem"):
            return FileSessionHandler()
        elif backend in ("redis",):
            from tina4_python.session_handlers import RedisSessionHandler
            return RedisSessionHandler()
        elif backend in ("valkey",):
            from tina4_python.session_handlers import ValkeySessionHandler
            return ValkeySessionHandler()
        elif backend in ("mongodb", "mongo"):
            from tina4_python.session_handlers import MongoDBSessionHandler
            return MongoDBSessionHandler()
        elif backend in ("memcached", "memcache"):
            from tina4_python.session_handlers import MemcachedSessionHandler
            return MemcachedSessionHandler()
        elif backend in ("database", "db"):
            # Resolve the same connection the ORM uses (global bound db, then
            # TINA4_DATABASE_URL). DatabaseSessionHandler "uses whatever DB is
            # connected" — so reuse the single ORM resolver rather than guess.
            from tina4_python.orm.model import ORM
            return DatabaseSessionHandler(ORM._get_db())
        # No else. The membership check above already rejected everything that is
        # not in VALID_BACKENDS, so a silent file fallback here would only be able
        # to hide a name that IS valid but has no branch - which is a bug in this
        # method, not a user's typo, and must not be swallowed.
        raise ValueError(
            f'Session backend "{backend}" is listed in VALID_BACKENDS but has no '
            "handler branch. This is a framework bug, not a configuration error."
        )

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def get_session_id(self) -> str | None:
        """Return the current session ID string."""
        return self._session_id

    # ── Backend-failure policy: log-loud + degrade ─────────────────────
    #
    # The handlers themselves stay honest — they raise when the backend
    # (Redis/Valkey/Mongo/DB) is unreachable. The Session layer is the single
    # place that decides the resilience policy so every backend behaves the
    # same: a transient outage logs and degrades rather than 500-ing every
    # request (cascade outage) or vanishing silently. A genuinely empty result
    # (no such session yet) is NOT an error — the handler returns {} without
    # raising, so it never hits these logs.

    def _log_backend_error(self, op: str, exc: Exception) -> None:
        from tina4_python.debug import Log
        Log.error(
            f"Session backend {op} failed "
            f"({type(self._handler).__name__}): {exc}"
        )

    def _safe_read(self, session_id: str) -> dict:
        """Read through the backend, recording WHY an empty result came back.

        ``_last_read_failed`` distinguishes "the store answered, and has no such
        session" from "the store did not answer at all". Strict mode must only
        discard an id on the first: treating an outage as "unknown id" rotates
        the session id on every request while the backend is down, which logs
        every user out over a blip and orphans their stored sessions.
        """
        self._last_read_failed = False
        try:
            return self._handler.read(session_id)
        except Exception as exc:
            self._last_read_failed = True
            self._log_backend_error("read", exc)
            if self._strict:
                raise
            return {}

    def _safe_write(self, session_id: str, data: dict, ttl: int) -> bool:
        try:
            self._handler.write(session_id, data, ttl)
            return True
        except Exception as exc:
            self._log_backend_error("write", exc)
            if self._strict:
                raise
            return False

    def _safe_update(self, session_id: str, data: dict, ttl: int):
        """True when written, False when the record is gone, None when the
        backend failed. A handler that is not a SessionHandler and has no
        update() is written to as before."""
        update = getattr(self._handler, "update", None)
        if update is None:
            return True if self._safe_write(session_id, data, ttl) else None
        try:
            return bool(update(session_id, data, ttl))
        except Exception as exc:
            self._log_backend_error("write", exc)
            if self._strict:
                raise
            return None

    def _safe_destroy(self, session_id: str) -> bool:
        try:
            self._handler.destroy(session_id)
            return True
        except Exception as exc:
            self._log_backend_error("destroy", exc)
            if self._strict:
                raise
            return False

    def start(self, session_id: str = None) -> str:
        """Start or resume a session. Returns the session ID.

        ``session_id`` is UNTRUSTED - it arrives from the session cookie, which
        the client fully controls. It is adopted ONLY when it passes both gates:

        1. It is a well-formed opaque identifier. Anything else could steer a
           filesystem path (arbitrary read/write on the file backend).
        2. STRICT MODE: the store already knows it. A well-formed id the store
           has never seen is discarded too, because adopting one is textbook
           session fixation - an attacker plants a cookie, the victim logs in
           under it, and the attacker replays the id they chose.

        Either gate failing mints a fresh id instead. This matches PHP's own
        ``session.use_strict_mode=1`` default, Django, Rails, and the behaviour
        Tina4 for Node already had.

        BREAKING: ``start("some-new-id")`` no longer returns that id for a
        session the store does not hold. Write the session first, or let the
        framework mint the id and read it back from ``session_id``.
        """
        if session_id is not None and not is_valid_session_id(session_id):
            session_id = None

        self._unconfirmed = False
        if session_id:
            existing = self._safe_read(session_id)
            if existing or self._last_read_failed:
                # Adopt when the store HAS the session, and also when the store
                # could not be reached: an outage is not evidence the id is
                # unknown, and rotating on it would log every user out over a
                # blip. The backend-failure policy is degrade, not rotate
                # (ADR-0021 s6).
                self._session_id = session_id
                self._data = existing
                self._dirty = False
                self._stored = bool(existing)
                # An id kept through a failed read is not confirmed by the
                # store. Nothing is written under it for this request and no
                # cookie goes out: a save would write a near-empty record over
                # the user's real one, or store an id the client chose.
                self._unconfirmed = not existing
                self._loaded = _fingerprints(existing)
                self._cleared = False
                self._ended = False
                return self._session_id
            # The store answered and has no such session: never adopt an id we
            # did not issue.

        self._session_id = secrets.token_urlsafe(32)
        self._data = {}
        self._dirty = False
        self._stored = False
        self._loaded = {}
        self._cleared = False
        self._ended = False
        return self._session_id

    def get(self, key: str, default=None):
        """Get a session value."""
        return self._data.get(key, default)

    def set(self, key: str, value):
        """Set a session value."""
        self._data[key] = value
        self._dirty = True

    def delete(self, key: str):
        """Remove a session key."""
        self._data.pop(key, None)
        self._dirty = True

    # Alias for backward compatibility
    unset = delete

    def has(self, key: str) -> bool:
        return key in self._data

    # ── Dict-style access ──────────────────────────────────────────────
    #
    # Flask, Django, and FastAPI all let users treat the session like a
    # dict (``session["key"] = value``, ``"key" in session``). We mirror
    # that. The four dunders below delegate to the same store as the
    # explicit set/get/delete/has API.

    def __getitem__(self, key: str):
        if key not in self._data:
            raise KeyError(key)
        return self._data[key]

    def __setitem__(self, key: str, value) -> None:
        self._data[key] = value
        self._dirty = True

    def __delitem__(self, key: str) -> None:
        if key not in self._data:
            raise KeyError(key)
        del self._data[key]
        self._dirty = True

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def all(self) -> dict:
        """Get all session data."""
        return {
            key: value for key, value in self._data.items()
            if key not in {"_tina4_sso", "_tina4_sso_pending"}
        }

    def clear(self):
        """Clear all session data."""
        self._data.clear()
        self._dirty = True
        self._cleared = True

    def save(self):
        """Persist this request's changes to the backend.

        Another request may have changed or ended this session since this one
        loaded it: a logout, a regenerate(), a set() that took a privilege away.
        Writing back the whole snapshot loaded at the start undid all of those,
        so a request in flight across a logout logged the user straight back
        in. The save therefore re-reads the stored record and writes only what
        THIS request changed onto it, and never re-creates a record another
        request removed: it ends the session for this request instead, so no
        cookie goes out for it.

        Expiry slides on activity (ADR-0087): a request that started a session
        the store already holds re-writes it even when it changed nothing, so
        the backend deadline moves forward to ``now + TINA4_SESSION_TTL`` and
        the session times out after INACTIVITY, not a fixed span after its last
        change. The re-write is the same re-read, MERGED record the
        concurrent-save contract computes, so sliding never clobbers a
        concurrent change and never re-creates an ended record. A request with
        no stored session has no deadline to move and writes nothing;
        ``TINA4_SESSION_TTL=0`` still means never-expires (ADR-0027). PHP is the
        reference for this behaviour; Python, Ruby and Node adopt it.

        Returns True on a successful persist (or when there is nothing to
        write), False if the backend was unreachable (logged). The dirty flag is
        only cleared on success so a later save() retries once the backend
        recovers.
        """
        # No session id (before start(), or after destroy()/an ended session):
        # nothing to persist, and no deadline to slide.
        if not self._session_id:
            return True
        # A brand-new session this request has never stored and has not changed
        # has no record to slide and nothing of its own to write yet. A STORED
        # session re-writes even when not dirty, to slide its deadline forward.
        if self.is_fresh():
            return True
        # The id came from the cookie through a failed read (start()): the store
        # has not confirmed it, so nothing is written under it. False, with the
        # dirty flag kept, as for any write the backend did not take.
        if self._unconfirmed:
            return False
        # Two requests of this session finishing together in this process take
        # turns here, so each merges into the record the other just wrote and
        # both changes are kept. Across processes the saves can still overlap:
        # each writes a whole record (the file store renames a finished file
        # into place), so the record is never left broken, but the later save
        # can drop what the earlier one changed (last writer wins). A logout is
        # the exception: a stored session is written only while the store still
        # holds it (SessionHandler.update), so no save brings one back.
        with _save_lock(self._session_id):
            return self._save_merged()

    def _end(self) -> bool:
        """Another request ended this session: forget it and write nothing."""
        self._forget()
        self._ended = True
        return True

    def _save_merged(self) -> bool:
        record = self._data
        resumed = self._stored
        if resumed:
            current = self._safe_read(self._session_id)
            if self._last_read_failed:
                # Whether the record still exists is unknown, so nothing is
                # written; the dirty flag is kept for a later retry.
                return False
            if not current:
                return self._end()
            if not self._cleared:
                record = self._merged(current)
        write = self._safe_update if resumed else self._safe_write
        written = write(self._session_id, record, self._ttl)
        if resumed and written is False:
            return self._end()
        if written:
            self._dirty = False
            # An empty record is no session (start() never adopts one), so the
            # next save writes whole rather than take this request's own empty
            # write for a logout.
            self._stored = bool(record)
            self._cleared = False
            self._loaded = _fingerprints(self._data)
            return True
        return False

    def is_unconfirmed(self) -> bool:
        """Whether start() kept the cookie's id through a failed store read.
        Such a session is never written and never given a cookie (not even an
        expiring one) for the rest of the request."""
        return self._unconfirmed

    def is_stored(self) -> bool:
        """Whether the store holds this session: start() resumed a record, or a
        save has written one. Only such a session is given a cookie: a cookie
        for a session whose write failed would name nothing, and would replace
        the one the browser already holds."""
        return bool(self._session_id) and self._stored

    def is_fresh(self) -> bool:
        """Whether this session is only an id: nothing has stored it and it
        holds no data. Such a session has no record and needs no cookie, so
        save() writes nothing for it and the server sends no cookie for it. It
        stops being fresh when something is stored in it. Calls that mark a
        session changed without leaving anything in it (deleting a key it never
        had, clear(), regenerate() on an empty session) leave it fresh: a record
        with no data is not a session."""
        return not self._stored and not self._data

    def _merged(self, current: dict) -> dict:
        """The stored record with only this request's own changes applied to it:
        the keys it set or changed since it last loaded or saved, minus the keys
        it removed. Every other key keeps the value the store holds now."""
        record = dict(current)
        for key, value in self._data.items():
            if self._loaded.get(key) != _fingerprint(value):
                record[key] = value
        for key in self._loaded:
            if key not in self._data:
                record.pop(key, None)
        return record

    def _forget(self):
        """Forget the session in memory: no data, no id, nothing left to save.
        What destroy() does after removing the record, and what save() does when
        it finds another request already removed it."""
        self._data.clear()
        self._session_id = None
        self._dirty = False
        self._stored = False
        self._cleared = False
        self._loaded = {}

    def destroy(self):
        """Destroy the session entirely.

        The record is removed and the id forgotten. When the request brought
        the session's cookie, the response carries a cookie that tells the
        browser to drop it (see ``clear_cookie_header``)."""
        if self._session_id:
            self._safe_destroy(self._session_id)
            self._forget()
            self._destroyed = True

    def is_destroyed(self) -> bool:
        """Whether destroy() ran in this request. Only then does the response
        carry an expired cookie; a session save() found ended by another request
        is forgotten with no cookie at all (ADR-0087)."""
        return self._destroyed

    def regenerate(self) -> str | None:
        """Regenerate session ID (prevents fixation attacks).

        Call this right after a successful login or any privilege change to
        defeat session fixation — the pre-auth ID is discarded and the data
        carried onto a fresh, unguessable ID.

        What is carried is the session as it is stored now with this request's
        own changes applied, the same merge save() does. If another request
        ended the session after this one loaded it (a logout, or a regenerate
        of its own), it stays ended: nothing is carried, no id is minted and
        None is returned, so no cookie goes out to replace the one that request
        sent.
        """
        if self._ended:
            return None
        old_id = self._session_id
        if old_id and self._stored:
            current = self._safe_read(old_id)
            if not self._last_read_failed:
                if not current:
                    self._forget()
                    self._ended = True
                    return None
                if not self._cleared:
                    merged = self._merged(current)
                    self._data.clear()
                    self._data.update(merged)
        # An id kept through a failed read (start()) names a record this request
        # never saw: it is left alone rather than destroyed with nothing carried.
        if old_id and not self._unconfirmed:
            self._safe_destroy(old_id)
        self._session_id = secrets.token_urlsafe(32)
        self._unconfirmed = False
        self._dirty = True
        # Nothing is stored under the new id yet, so the save writes it whole.
        self._stored = False
        self.save()
        return self._session_id

    def flash(self, key: str, value=None):
        """Set a flash message (auto-deleted after next read).

        Call with value to set, without to get (and auto-remove).
        """
        flash_key = f"_flash_{key}"
        if value is not None:
            self.set(flash_key, value)
        else:
            val = self.get(flash_key)
            self.unset(flash_key)
            return val

    def get_flash(self, key: str, default=None):
        """Get flash data by key (alias for flash(key) without value)."""
        result = self.flash(key)
        return result if result is not None else default

    def cookie_header(self, cookie_name: str = None, request=None) -> str:
        """Return a Set-Cookie header value for this session.

        Cookie attributes are env-driven so deployments can flip security
        flags without redeploying app code:

            TINA4_SESSION_NAME      Cookie name (default: tina4_session)
            TINA4_SESSION_HTTPONLY  HttpOnly flag (default: true)
            TINA4_SESSION_SECURE    Secure flag (default: false). Forces
                                    Secure on regardless of request scheme.
            TINA4_SESSION_SAMESITE  SameSite attribute (default: Lax)
            TINA4_SESSION_TTL       Max-Age (default: 3600). 0 sends no
                                    Max-Age: the browser keeps the cookie
                                    until it closes, and the record never
                                    expires.

        The Secure attribute is set when ANY of the following holds:

          1. TINA4_SESSION_SECURE is truthy (explicit opt-in), OR
          2. SameSite is ``None`` — browsers reject SameSite=None without
             Secure, OR
          3. the request is really on https — ``request.is_secure_scheme()``:
             the connection's own scheme, or x-forwarded-proto (first hop of a
             comma chain) when the peer is listed in TINA4_TRUSTED_PROXIES.
             Behind a TLS proxy that is not listed, set TINA4_SESSION_SECURE=true
             (or list the proxy).

        Plain HTTP with no proxy signal and no TLS stays non-Secure: a Secure
        cookie over plain http is undeliverable and would silently break the
        session. Pass ``request`` so the scheme can be detected; omit it and
        only the env/SameSite signals apply.
        """
        return self._cookie(self._session_id, self._ttl if self._ttl > 0 else None, cookie_name, request)

    def clear_cookie_header(self, cookie_name: str = None, request=None) -> str:
        """A Set-Cookie header value that tells the browser to drop the session
        cookie: an empty value with ``Max-Age=0`` and the same attributes the
        cookie was set with. Sent on the response of a request that ended the
        session it brought, so the browser stops presenting the dead id."""
        return self._cookie("", 0, cookie_name, request)

    def _cookie(self, value: str, max_age, cookie_name: str = None, request=None) -> str:
        if cookie_name is None:
            cookie_name = session_cookie_name()
        samesite = os.environ.get("TINA4_SESSION_SAMESITE", "Lax")
        # Default true for HttpOnly (matches v2 behaviour) — only drop the
        # flag when the operator explicitly opts out.
        httponly = str(os.environ.get("TINA4_SESSION_HTTPONLY", "true")).strip().lower() in ("true", "1", "yes", "on")
        secure = str(os.environ.get("TINA4_SESSION_SECURE", "false")).strip().lower() in ("true", "1", "yes", "on")
        secure = (
            secure
            or samesite.strip().lower() == "none"
            or (request is not None and request.is_secure_scheme())
        )

        parts = [f"{cookie_name}={value}", "Path=/"]
        if httponly:
            parts.append("HttpOnly")
        if secure:
            parts.append("Secure")
        parts.append(f"SameSite={samesite}")
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        return "; ".join(parts)

    def gc(self):
        """Run garbage collection on the backend (best-effort)."""
        try:
            self._handler.gc(self._ttl)
        except Exception as exc:
            self._log_backend_error("gc", exc)
            if self._strict:
                raise


__all__ = [
    "Session", "SessionHandler",
    "FileSessionHandler", "DatabaseSessionHandler",
    "session_cookie_name", "session_ttl",
]
