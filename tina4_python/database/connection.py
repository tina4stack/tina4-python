# Tina4 Database Connection — Parse DATABASE_URL, auto-detect driver.
"""
The Database class parses a connection URL and creates the right adapter.

    db = Database("sqlite:///data/app.db")
    db = Database("postgresql://user:pass@host:5432/dbname")
    db = Database()  # Reads DATABASE_URL from environment

Connection pooling (ADR-0074): every Database is a bounded pool, default 10
(TINA4_DB_POOL). Each operation borrows a connection EXCLUSIVELY and returns it;
a transaction keeps its connection until commit()/rollback().
    db = Database("sqlite:///data/app.db", pool=4)  # at most 4 connections

Async routes use the async API so the event loop never blocks:
    rows = await db.fetch_async("SELECT * FROM users WHERE id = ?", [1])
"""
import asyncio
import contextlib
import contextvars
import hashlib
import importlib
import os
import threading
import time
import weakref
from urllib.parse import urlparse
from tina4_python.database.database_url import DatabaseUrl, DatabaseUrlError, parse_url, redact_url
from tina4_python.database.adapter import DatabaseAdapter, DatabaseResult, column_key
from tina4_python.database.async_api import DatabaseAsyncMixin


def _connect_or_explain(adapter: DatabaseAdapter, path: str,
                        username: str = "", password: str = "", **kwargs) -> None:
    """Connect, and on failure say WHICH target failed - redacted.

    A driver's own message names the host and the reason but never the
    configured URL, so an operator running several connections could not tell
    which one refused them. ``redact_url`` is the only form allowed to carry
    that context: the connect path IS the full URL for every engine except
    sqlite, so interpolating it raw would put the password in the error that is
    about to be logged, overlaid and shipped to CI.
    """
    try:
        adapter.connect(path, username=username, password=password, **kwargs)
    except (ImportError, DatabaseUrlError):
        # "install psycopg2" is already the actionable message; wrapping it in
        # a connection error would bury the one instruction that fixes it. A
        # refused URL option (ADR-0113) is a configuration error raised before
        # any connection was attempted, and its message is already safe.
        raise
    except Exception as cause:
        # The driver's own text goes through the primitive as well: a driver
        # that echoes its DSN must not undo the redaction of the target.
        raise ConnectionError(
            f"Database: could not connect to {_display_target(path)}: {redact_url(str(cause))}"
        ) from cause


def _display_target(path: str) -> str:
    """The connect target for an error: redacted, and WITHOUT its query.

    ``redact_url`` keeps a ``?key=value`` query, and since ADR-0113 the query
    is driver options, some of which are secrets (libpq's ``sslpassword``).
    The query (found by the shared rule, so a ``?`` in the password is not
    it) is cut off; the URL is otherwise shown as written. A sqlite file path
    is not a URL and goes to the primitive unchanged.
    """
    try:
        parts = parse_url(path, "Database")
        tail = (f"?{parts.query}" if parts.query else "") + (f"#{parts.fragment}" if parts.fragment else "")
        if tail and path.endswith(tail):
            path = path[: -len(tail)]
    except ValueError:
        pass
    return redact_url(path)


# ADR-0074: the pool lives in pool.py; re-exported here because callers import
# ConnectionPool from this module.
from tina4_python.database.pool import (  # noqa: E402
    ConnectionPool, DatabasePoolExhausted, resolve_pool_size,
)

#: The route being served, set by the dispatcher around every handler call, so
#: a debug warning can name the route that made a blocking call.
current_route: contextvars.ContextVar = contextvars.ContextVar("tina4_current_route", default=None)

#: Routes already warned about - once per route, not once per call.
_warned_routes: set = set()


def _running_event_loop():
    """The event loop running on this thread, or ``None`` when there is none.

    A supported replacement for the private ``asyncio._get_running_loop()``:
    ``asyncio.get_running_loop()`` answers on a running loop and raises
    ``RuntimeError`` off one (ADR-0074). It runs only after the TINA4_DEBUG
    gate below, so its off-loop ``RuntimeError`` never fires on the hot sync
    path in production.
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _warn_if_blocking_the_event_loop(operation: str) -> None:
    """Debug-mode warning: a sync DB call on a thread that is running an event
    loop freezes every other request on that loop until the statement returns.

    Gated on TINA4_DEBUG first, so production pays nothing; only then does it
    look for a running loop. Callers invoke it unconditionally - the loop check
    lives here, not at every call site, so the supported (raising)
    ``asyncio.get_running_loop()`` never touches the hot sync path outside
    debug mode (ADR-0074).
    """
    from tina4_python.dotenv import is_truthy
    if not is_truthy(os.environ.get("TINA4_DEBUG", "")):
        return
    if _running_event_loop() is None:
        return
    route = current_route.get() or "(no route - a coroutine outside a request)"
    if route in _warned_routes:
        return
    _warned_routes.add(route)
    from tina4_python.debug import Log
    Log.warning(
        f"Database: sync {operation}() ran on the event loop in {route}. It blocks "
        f"every other request until the query returns. Fix: declare the route with "
        f"plain `def` (Tina4 runs it in a worker thread), or use the async API: "
        f"`await db.{operation}_async(...)`. (ADR-0074)"
    )


class _Borrow:
    """The connection a context (a thread, or an asyncio task) currently holds.

    ``depth`` counts start_transaction() calls. ``sticky`` borrows (a
    transaction, or a manual-commit write) outlive the operation that took them
    and are released by commit()/rollback(); if their context ends first - a
    request that never committed - the finalizer rolls back and returns the
    connection, so a forgotten commit cannot leak a pooled connection.
    """

    __slots__ = ("adapter", "depth", "sticky", "_async_lock", "_finalizer", "__weakref__")

    def __init__(self, adapter, sticky: bool = False, pool=None):
        self.adapter = adapter
        self.depth = 0
        self.sticky = sticky
        self._async_lock = None
        self._finalizer = None
        if sticky:
            self._finalizer = weakref.finalize(self, _return_abandoned, pool, adapter, os.getpid())
            self._finalizer.atexit = False  # the process is ending; the server rolls back

    def async_lock(self) -> "asyncio.Lock":
        """Serialises the async statements of ONE transaction on its connection."""
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def release(self, pool) -> None:
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None
        pool.checkin(self.adapter)


def _return_abandoned(pool, adapter, pid: int | None = None) -> None:
    """A context ended while still holding a transaction: roll it back, return it.

    Not in a forked child: a borrow that came through a fork holds the PARENT's
    connection, and rolling it back would roll back the parent's transaction on
    the parent's session (ADR-0074). The child has already left that connection.
    """
    if pool is None or (pid is not None and pid != os.getpid()):
        return
    try:
        from tina4_python.debug import Log
        Log.warning("Database: a transaction was still open when its request/thread "
                    "ended - rolled back and the connection returned to the pool. "
                    "Commit or roll back explicitly (or use `with db.transaction():`).")
    except Exception:  # noqa: BLE001 - never raise from a finalizer
        pass
    pool.checkin(adapter)


# Driver registry — maps URL scheme to adapter class
_DRIVERS: dict[str, type] = {}


def register_driver(scheme: str, adapter_class: type):
    """Register a database adapter for a URL scheme.

    ADR-0044 / DBA-S02: fails loud, at registration, when the class does not
    implement every required adapter capability — instead of failing later
    with a bare AttributeError on whichever call path happens to touch the
    gap first.
    """
    from tina4_python.database.adapter import validate_adapter
    validate_adapter(adapter_class, scheme)
    _DRIVERS[scheme] = adapter_class


# Register built-in SQLite eagerly. It is stdlib, so importing it drags in no
# third-party package -- the zero-dependency default carries no import cost.
from tina4_python.database.sqlite import SQLiteAdapter
register_driver("sqlite", SQLiteAdapter)

# Every OTHER adapter is registered LAZILY: its module -- and the third-party
# driver that module imports -- is loaded only when a URL for that scheme is
# actually connected. Importing tina4_python.database (which happens on the first
# Database(url), regardless of engine) therefore never drags psycopg2,
# firebird-driver (+ protobuf + dateutil), pymssql or pymongo into an app that
# does not use them. Connecting to Postgres loads only psycopg2; a SQLite app
# loads no third-party driver at all. This mirrors PHP/Ruby autoload and Node's
# optionalDependencies + dynamic import. Aliases share the same target so the
# canonical engine and every alias resolve to one adapter class.
_LAZY_DRIVERS: dict[str, tuple[str, str]] = {
    "postgres": ("tina4_python.database.postgres", "PostgreSQLAdapter"),
    "postgresql": ("tina4_python.database.postgres", "PostgreSQLAdapter"),
    "pgsql": ("tina4_python.database.postgres", "PostgreSQLAdapter"),  # PDO / Laravel / Doctrine (issue #58)
    "mysql": ("tina4_python.database.mysql", "MySQLAdapter"),
    "mssql": ("tina4_python.database.mssql", "MSSQLAdapter"),
    "sqlserver": ("tina4_python.database.mssql", "MSSQLAdapter"),
    "firebird": ("tina4_python.database.firebird", "FirebirdAdapter"),
    "odbc": ("tina4_python.database.odbc", "ODBCAdapter"),
    "mongodb": ("tina4_python.database.mongodb", "MongoDBAdapter"),
    "pymongo": ("tina4_python.database.mongodb", "MongoDBAdapter"),
}


def known_drivers() -> set[str]:
    """Every URL scheme the framework can resolve: eagerly-registered (sqlite,
    plus anything an app registered by hand via register_driver) and the
    lazily-registered built-ins that import their driver on first use."""
    return set(_DRIVERS) | set(_LAZY_DRIVERS)


def _resolve_lazy_driver(scheme: str) -> None:
    """Import a lazily-declared adapter and register it, on first use.

    Raises a clear ValueError if the adapter's driver package is not installed,
    rather than an opaque ImportError from deep in the driver.
    """
    module_path, class_name = _LAZY_DRIVERS[scheme]
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ValueError(
            f"Database driver '{scheme}' is unavailable: {exc}. "
            f"Install the driver package and it will register automatically."
        ) from exc
    register_driver(scheme, getattr(module, class_name))


#: Every live Database, so a forked child can drop a borrow it inherited.
_LIVE_DATABASES: "weakref.WeakSet[Database]" = weakref.WeakSet()


def _database_readiness_check() -> bool:
    """The framework ``database`` readiness check (ADR-0046).

    Probes every open Database in this process with the engine's cheapest
    non-mutating statement. It runs on the readiness pool, and the readiness
    deadline answers the probe at the timeout even when a driver call blocks.
    """
    for db in list(_LIVE_DATABASES):
        if not getattr(db, "_readiness_closed", True):
            db._readiness_probe()
    return True


def _register_database_readiness() -> None:
    from tina4_python.core.health import Readiness
    Readiness._register_framework("database", _database_readiness_check)


def _forget_inherited_borrows_after_fork() -> None:
    """In a forked child (ADR-0074): the forking thread's context came through
    the fork, and with it any connection it held (a transaction open in the
    parent). That connection is the parent's session, so the child forgets the
    borrow; its next statement borrows a connection of its own. The SQLite
    process write lock may have been held by a thread that does not exist here."""
    for db in list(_LIVE_DATABASES):
        db._borrowed.set(None)
    from tina4_python.database.sqlite import SQLiteAdapter
    SQLiteAdapter._write_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_inherited_borrows_after_fork)


class Database(DatabaseAsyncMixin):
    """Database connection manager.

    Parses DATABASE_URL, selects the right driver, and delegates all
    operations to the adapter. This is what the rest of the framework uses.
    """

    #: Live Database instances, so the request dispatcher can reset the
    #: request-scoped query cache on every connection at the start of a request.
    _instances: "weakref.WeakSet[Database]" = weakref.WeakSet()

    @classmethod
    def get_connection(cls, url: str = None, username: str = "", password: str = "",
                       pool: int | None = None, **kwargs) -> "Database":
        """Open a database connection — convention name matching SQLAlchemy
        ``engine.connect()`` and Django's ``connections["default"]``.

        Equivalent to ``Database(url, username, password, pool=pool, **kwargs)``
        but the intent is clearer at call sites: this opens / returns a
        connection rather than constructing a configuration object.

            db = Database.get_connection()                   # from env
            db = Database.get_connection("sqlite:///app.db") # explicit URL
        """
        return cls(url=url, username=username, password=password, pool=pool, **kwargs)

    def __init__(self, url: str = None, username: str = "", password: str = "",
                 pool: int | None = None, **kwargs):
        # get_last_id() / get_error() answer for THIS context (thread or task),
        # never for whichever concurrent request wrote last (ADR-0074).
        self._last_id_var: contextvars.ContextVar = contextvars.ContextVar(
            f"tina4_db_last_id_{id(self)}", default=None)
        self._last_error_var: contextvars.ContextVar = contextvars.ContextVar(
            f"tina4_db_last_error_{id(self)}", default=None)
        self.url = url or os.environ.get("TINA4_DATABASE_URL", "sqlite:///data/tina4.db")
        # Priority: constructor params > env vars > empty
        self.username = username or os.environ.get("TINA4_DATABASE_USERNAME", "")
        self.password = password or os.environ.get("TINA4_DATABASE_PASSWORD", "")
        self._connect_kwargs = kwargs  # Extra kwargs passed through to adapter.connect()
        self.last_error = None  # Last execute() error message
        self._last_id = None   # Last insert ID from execute/insert
        self._pk_cache = {}    # table -> primary-key column name (or None)

        # tina4: ADR-0074 - every Database is a bounded pool and every operation
        # BORROWS a connection exclusively. The old default (pool=0) shared ONE
        # connection between concurrent requests, so they queued on it and
        # shared its transaction. Size: explicit pool= > TINA4_DB_POOL > 10;
        # 0 means one connection, lent exclusively.
        connect_path = self._connection_path()
        self.pool_size = resolve_pool_size(pool)
        if connect_path == ":memory:":
            # Every sqlite :memory: connection is a separate, empty database.
            self.pool_size = 1
        self._pool = ConnectionPool(
            pool_size=self.pool_size,
            factory=self._create_adapter,
            connect_path=connect_path,
            username=self.username,
            password=self.password,
            **kwargs,
        )
        # The connection THIS context (thread or asyncio task) holds. A
        # ContextVar, not a threading.local: sync code sees it per thread, an
        # asyncio task sees its own, and the async API's worker threads inherit
        # the awaiting task's value - which is how a transaction follows its
        # task onto whichever worker runs the next statement.
        self._borrowed: contextvars.ContextVar = contextvars.ContextVar(
            f"tina4_db_borrow_{id(self)}", default=None)
        _LIVE_DATABASES.add(self)
        # ADR-0046 decision D: an opened database is an ACTIVATED dependency, so
        # it gates readiness by default. close() takes it out of the probe;
        # Readiness.unregister("database") downgrades it for good.
        self._readiness_closed = False
        _register_database_readiness()
        # Manual-commit mode (TINA4_AUTOCOMMIT=false): a write keeps its
        # connection until commit()/rollback(), exactly as the single shared
        # connection used to, but now per context.
        self._manual_commit = False
        if pool is None:
            # Connect eagerly so a bad URL fails at startup, as it always has.
            # An explicit pool= keeps the old lazy behaviour.
            first = self._pool.checkout()
            self._manual_commit = not first.autocommit
            self._pool.checkin(first)
        else:
            self._manual_commit = os.environ.get(
                "TINA4_AUTOCOMMIT", "true").lower() not in ("true", "1", "yes")

        # Query cache. One store, two layers — BOTH opt-in:
        #   • request-scoped (DEFAULT OFF — opt-in via TINA4_AUTO_CACHING=true) —
        #     dedupes identical SELECTs within a request. It ships OFF because a
        #     cache that can hand back pre-write state in a read-after-write —
        #     classically `SELECT MAX(id)` (or a generator read) right before an
        #     INSERT in the same request — is a correctness footgun as a default
        #     (duplicate keys, stale grids). _cache_invalidate() on writes helps
        #     but every new query shape has to remember to play along, so we make
        #     it a deliberate per-app choice. When ON it clears at the start of
        #     every HTTP request and on any write, with a short safety TTL.
        #   • persistent (opt-in, TINA4_DB_CACHE=true) — cross-request TTL cache
        #     that is NOT cleared per request; entries expire by TINA4_DB_CACHE_TTL.
        from tina4_python.dotenv import is_truthy
        self._cache_persistent: bool = is_truthy(os.environ.get("TINA4_DB_CACHE", "false"))
        self._cache_request_scoped: bool = is_truthy(os.environ.get("TINA4_AUTO_CACHING", "false"))
        self._cache_enabled: bool = self._cache_persistent or self._cache_request_scoped
        if self._cache_persistent:
            self._cache_ttl: int = int(os.environ.get("TINA4_DB_CACHE_TTL", "30"))
        else:
            self._cache_ttl = int(os.environ.get("TINA4_AUTO_CACHING_TTL", "5"))
        self._query_cache: dict[str, tuple[float, object]] = {}  # key -> (expires_at, result)
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        self._cache_lock = threading.Lock()
        # Persistent mode uses the unified CacheBackend (memory/file/redis/valkey/
        # mongodb/database via TINA4_DB_CACHE_BACKEND) so multiple instances can
        # share one cache with global write-invalidation. Request-scoped mode keeps
        # the in-process dict above (ephemeral, fastest, never serialized).
        self._cache_backend = None
        if self._cache_persistent:
            try:
                from tina4_python.cache import _create_backend
                self._cache_backend = _create_backend(
                    backend=os.environ.get("TINA4_DB_CACHE_BACKEND", "memory"),
                    url=os.environ.get("TINA4_DB_CACHE_URL"),
                )
            except Exception:
                self._cache_backend = None  # fall back to the in-process dict
        Database._instances.add(self)

    @property
    def last_error(self) -> str | None:
        """The last error in THIS context (thread or asyncio task)."""
        return self._last_error_var.get()

    @last_error.setter
    def last_error(self, value: str | None) -> None:
        self._last_error_var.set(value)

    @property
    def _last_id(self):
        return self._last_id_var.get()

    @_last_id.setter
    def _last_id(self, value) -> None:
        self._last_id_var.set(value)

    def _adopt_state(self, context: contextvars.Context) -> None:
        """Carry last_id / last_error back from a worker's context copy."""
        self._last_id_var.set(context.get(self._last_id_var))
        self._last_error_var.set(context.get(self._last_error_var))

    @staticmethod
    def _serialize_result(result) -> dict:
        """Flatten a cached read to a JSON-friendly dict for shared backends.

        ``fetch()`` yields a ``DatabaseResult``; ``fetch_one()`` yields a plain
        dict (or None). Both go through here, so both shapes are handled: this
        used to read ``result.records`` unconditionally, which made every
        ``fetch_one()`` raise ``AttributeError`` the moment TINA4_DB_CACHE was
        turned on. The envelope records which shape it holds so the read side
        hands back exactly what the caller expects.
        """
        if isinstance(result, DatabaseResult):
            return {
                "_shape": "result",
                "records": result.records, "count": result.count,
                "limit": result.limit, "offset": result.offset,
                "affected_rows": result.affected_rows, "last_id": result.last_id,
            }
        return {"_shape": "row", "row": result}

    @staticmethod
    def _deserialize_result(data: dict):
        """Reconstruct a cached read from its backend envelope.

        Returns a ``DatabaseResult`` for a ``fetch()`` entry and the plain row
        (dict or None) for a ``fetch_one()`` entry.
        """
        if isinstance(data, dict) and data.get("_shape") == "row":
            return data.get("row")
        return DatabaseResult(
            records=data.get("records", []), count=data.get("count", 0),
            limit=data.get("limit", 0), offset=data.get("offset", 0),
            affected_rows=data.get("affected_rows", 0), last_id=data.get("last_id"),
        )

    def _create_adapter(self) -> DatabaseAdapter:
        """Select adapter based on the URL's canonical engine.

        The engine comes from DatabaseUrl, which resolves aliases once
        (`postgresql`/`pgsql` -> `postgres`, `sqlserver` -> `mssql`,
        `sqlite3` -> `sqlite`), so this no longer re-derives the scheme with its
        own urlparse call and its own startswith("sqlite") special case.
        """
        try:
            scheme = DatabaseUrl(self.url).engine
        except ValueError:
            # DatabaseUrl rejects the scheme before we can look it up. From the
            # facade's point of view that is the same failure, so keep the
            # message callers already handle.
            scheme = (urlparse(self.url).scheme or "").lower()

        if scheme not in _DRIVERS:
            if scheme in _LAZY_DRIVERS:
                # First connection to this engine: import + register its adapter.
                _resolve_lazy_driver(scheme)
            else:
                available = ", ".join(sorted(known_drivers()))
                raise ValueError(
                    f"Unknown database driver '{scheme}'. "
                    f"Available: {available}. "
                    f"Install the driver package and it will register automatically."
                )

        return _DRIVERS[scheme]()

    def _connection_path(self) -> str:
        """Extract connection-specific path/params from the URL.

        SQLite URL convention (matches PHP and the Python CLAUDE.md docs):

            sqlite::memory:                → in-memory database
            sqlite:///:memory:             → in-memory database (URL form)
            sqlite:///app.db               → ./app.db  (relative to cwd)
            sqlite:///data/app.db          → ./data/app.db  (relative)
            sqlite:///./data/app.db        → ./data/app.db  (relative, explicit)
            sqlite:////absolute/path.db    → /absolute/path.db  (absolute)
            sqlite:///C:/Users/app.db      → C:/Users/app.db  (Windows absolute)

        Directories are auto-created (mode ``0775``, masked by the umask)
        ONLY when the resolved parent stays inside the current working
        directory (the project root). An absolute path is trusted and
        never auto-created. A RELATIVE path whose parent resolves OUTSIDE
        cwd (``../../etc/foo.db``) is REFUSED with a ``ValueError`` — Tina4
        never ``os.makedirs`` outside the project, which is both hostile on
        read-only filesystems and a latent footgun (ADR-0086).
        """
        parsed = urlparse(self.url)

        if not parsed.scheme.startswith("sqlite"):
            # For other drivers, return the full URL (adapter parses it)
            return self.url

        # In-memory forms — passthrough
        if self.url in ("sqlite::memory:", "sqlite:///:memory:"):
            return ":memory:"

        # Strip the scheme on the RAW url string, NOT via urlparse. urlparse collapses
        # "sqlite:/x" and "sqlite:///x" to the same .path, which loses the distinction
        # between a one-slash ABSOLUTE path and the documented three-slash RELATIVE form —
        # that was the "sqlite:<abspath> silently goes relative" footgun. Mirror the
        # sequential strip php/ruby/nodejs use (strip sqlite:/// then sqlite:// then sqlite:):
        #   sqlite:///app.db       → "app.db"        (three slashes = relative to cwd)
        #   sqlite:///data/app.db  → "data/app.db"
        #   sqlite:////abs/app.db  → "/abs/app.db"   (four slashes = absolute)
        #   sqlite:///C:/Users/x   → "C:/Users/x"    (Windows absolute)
        #   sqlite:/abs/app.db     → "/abs/app.db"   (one slash = a real absolute path)
        #   sqlite://rel/app.db    → "rel/app.db"    (two-slash legacy = relative)
        #   sqlite:app.db          → "app.db"        (relative)
        url = self.url
        # `sqlite3:` is a documented alias for `sqlite:`. Normalise it FIRST or
        # none of the prefixes below match and `stripped` keeps the whole URL,
        # so the database file is literally named "sqlite3:app.db". That is not
        # merely ugly: a colon is an illegal filename character on Windows, so
        # the documented alias is unusable there.
        #
        # DatabaseUrl._parse_sqlite already normalises it. This function
        # duplicates that strip instead of calling it, which is exactly how the
        # two drifted. Collapsing them is filed as follow-on work.
        if url.startswith("sqlite3:"):
            url = "sqlite:" + url[len("sqlite3:"):]
        if url.startswith("sqlite:///"):
            stripped = url[len("sqlite:///"):]
        elif url.startswith("sqlite://"):
            stripped = url[len("sqlite://"):]
        elif url.startswith("sqlite:"):
            stripped = url[len("sqlite:"):]
        else:
            stripped = url
        if stripped == ":memory:":
            return ":memory:"

        # Windows absolute path (drive-letter form): C:/... or C:\...
        is_windows_abs = (
            len(stripped) >= 3
            and stripped[0].isalpha()
            and stripped[1] == ":"
            and stripped[2] in ("/", "\\")
        )
        # Unix absolute path — a leading "/" that survived the scheme strip
        # (four-slash "sqlite:////abs" or the one-slash "sqlite:/abs" form).
        is_unix_abs = stripped.startswith("/")

        if is_windows_abs or is_unix_abs:
            path = stripped
            # Don't auto-create directories outside cwd. If the user gave
            # an absolute path, they're responsible for it existing.
        else:
            # Relative — resolve under the project root (cwd).
            cwd = os.getcwd()
            path = os.path.join(cwd, stripped)
            # Create the parent, but ONLY when it stays inside cwd (ADR-0086).
            # A relative path whose parent resolves OUTSIDE cwd (e.g.
            # "../../etc/foo.db") is REFUSED loudly here — never a silent mkdir
            # outside the project (the PHP/Ruby footgun) and never a path that
            # only fails cryptically when the driver opens it (the old Python
            # silent-skip). Absolute paths are trusted and never reach this
            # branch. The created directory is mode 0775 (masked by the umask),
            # matching every framework.
            directory = os.path.dirname(path)
            if directory:
                if os.path.commonpath([os.path.abspath(directory), cwd]) != cwd:
                    raise ValueError(
                        f"SQLite path {self.url!r} resolves outside the project "
                        f"directory: {os.path.abspath(directory)!r} is not within "
                        f"{cwd!r}. Tina4 refuses to create directories outside the "
                        f"project (ADR-0086). Use an absolute path for a database "
                        f"that lives outside the project."
                    )
                os.makedirs(directory, mode=0o775, exist_ok=True)

        return path

    # ── Query Cache ──────────────────────────────────────────────

    @staticmethod
    def _cache_identity(url: str) -> str:
        """Stable identity of the DATABASE a cache entry came from.

        ``engine://host:port/database`` - and deliberately NOTHING else.

        WHY IT EXISTS: the key used to be ``sha256(sql + params)`` with nothing
        naming the connection, so on any SHARED backend two databases
        cross-served each other's rows. Two apps pointed at one Redis, or one
        app with a primary and an analytics connection, silently read each
        other's data. Identical SQL text across tenants is the COMMON case, not
        an edge case, so the collision was the normal outcome.

        WHY NO CREDENTIALS: a password in the key means every rotation silently
        cold-starts the cache, and a shared backend's key namespace is visible
        to every tenant of that backend - a secret must never be folded into it.
        The username is out for the same reason plus a second: two connections
        differing only by role read the SAME rows and should share the entry.

        WHY NOTHING PER-PROCESS: no pid, no object id, no salt. Those would
        isolate the databases by accident and destroy the point of a shared
        cache, because no instance would ever hit another instance's entry.
        """
        try:
            parsed = DatabaseUrl(url)
            return f"{parsed.engine}://{parsed.host or ''}:{parsed.port or ''}/{parsed.database}"
        except Exception:
            # An unparseable URL still needs a STABLE identity, and falling back
            # to a constant would silently restore the cross-serving bug. The
            # raw URL is stable and distinct; it is only reached for a URL the
            # connection layer is about to reject anyway.
            return url

    def _cache_key(self, sql: str, params) -> str:
        """Generate a cache key from DATABASE IDENTITY + SQL + params.

        The NUL separators keep the three parts from running together, so a
        table named after the tail of a database name cannot forge another
        database's key.
        """
        raw = f"{self._cache_identity(self.url)}\x00{sql}\x00{params or []}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _cache_get(self, key: str):
        """Return cached result or None if miss/expired."""
        # Persistent mode → shared CacheBackend (serialized DatabaseResult).
        if self._cache_backend is not None:
            raw = self._cache_backend.get(key)
            return self._deserialize_result(raw) if isinstance(raw, dict) else None
        # Request-scoped mode → in-process dict (stores the object directly).
        with self._cache_lock:
            entry = self._query_cache.get(key)
            if entry is None:
                return None
            expires_at, result = entry
            if time.monotonic() > expires_at:
                del self._query_cache[key]
                return None
            return result

    def _cache_set(self, key: str, result):
        """Store a result in the cache with TTL."""
        if self._cache_backend is not None:
            self._cache_backend.set(key, self._serialize_result(result), self._cache_ttl)
            return
        with self._cache_lock:
            self._query_cache[key] = (time.monotonic() + self._cache_ttl, result)

    def _cache_invalidate(self):
        """Clear the entire query cache (called on writes)."""
        if self._cache_backend is not None:
            self._cache_backend.clear()
            return
        with self._cache_lock:
            self._query_cache.clear()

    def cache_new_request(self):
        """Clear the request-scoped query cache at the start of an HTTP request.

        No-op in persistent mode (TINA4_DB_CACHE=true) so cross-request entries
        survive up to their TTL. Cumulative hit/miss counters are preserved.
        """
        if self._cache_request_scoped and not self._cache_persistent:
            with self._cache_lock:
                self._query_cache.clear()

    @classmethod
    def reset_request_caches(cls):
        """Clear the request-scoped query cache on every live Database instance.

        The request dispatcher calls this at the start of each HTTP request so
        request-scoped caching never serves rows across requests (zero
        cross-request staleness). Persistent-mode connections are left alone.
        """
        for inst in list(cls._instances):
            try:
                inst.cache_new_request()
            except Exception:
                pass

    def cache_stats(self) -> dict:
        """Return query cache statistics."""
        if self._cache_backend is not None:
            bs = self._cache_backend.stats()
            return {
                "enabled": True,
                "mode": "persistent",
                "hits": self._cache_hits,
                "misses": self._cache_misses,
                "size": bs.get("size", 0),
                "ttl": self._cache_ttl,
                "backend": bs.get("backend", self._cache_backend.name()),
            }
        with self._cache_lock:
            return {
                "enabled": self._cache_enabled,
                "mode": ("persistent" if self._cache_persistent
                         else "request" if self._cache_request_scoped else "off"),
                "hits": self._cache_hits,
                "misses": self._cache_misses,
                "size": len(self._query_cache),
                "ttl": self._cache_ttl,
                "backend": "memory",
            }

    def cache_clear(self):
        """Flush the query cache and reset counters - BOTH layers.

        This used to clear only the in-process dict, so with TINA4_DB_CACHE=true
        it was a no-op on every provider: clearing the cache after a bulk import
        appeared to work in development (where the cache IS in-process) and did
        nothing in production (where it is shared). ``_cache_invalidate()`` on
        the write path already routed to the backend, so the two ways of
        clearing the same cache disagreed. PHP, Ruby and Node all cleared the
        backend already - Python was the outlier.
        """
        if self._cache_backend is not None:
            self._cache_backend.clear()
        with self._cache_lock:
            self._query_cache.clear()
            self._cache_hits = 0
            self._cache_misses = 0

    # ── Borrowing a connection (ADR-0074) ─────────────────────

    def _acquire(self, operation: str):
        """``(adapter, token)`` for one operation.

        Reuses the connection this context already holds (an open transaction,
        or an outer operation) - ``token`` is then ``None`` and nothing is
        released. Otherwise borrows one from the pool EXCLUSIVELY and records it
        in this context, so nested facade calls land on the same connection;
        ``_release`` returns it.
        """
        _warn_if_blocking_the_event_loop(operation)
        borrow = self._borrowed.get()
        if borrow is not None:
            return borrow.adapter, None
        adapter = self._pool.checkout()
        return adapter, self._borrowed.set(_Borrow(adapter))

    def _acquire_leaf(self, operation: str):
        """``_acquire`` for a single adapter call that never calls back into this
        facade (fetch, fetch_one, execute, insert, delete): nothing nested can
        need the pin, so skip recording it. ``token`` is the adapter to return."""
        _warn_if_blocking_the_event_loop(operation)
        borrow = self._borrowed.get()
        if borrow is not None:
            return borrow.adapter, None
        adapter = self._pool.checkout()
        return adapter, adapter

    def _release(self, adapter, token) -> None:
        if token is None:
            return
        if token is not adapter:
            self._borrowed.reset(token)
        self._pool.checkin(adapter)

    @contextlib.contextmanager
    def _lease(self, operation: str):
        """``with self._lease("op") as adapter:`` - one connection for a multi-step op."""
        adapter, token = self._acquire(operation)
        try:
            yield adapter
        finally:
            self._release(adapter, token)

    def _acquire_for_write(self, operation: str, nested: bool = False):
        """Like ``_acquire``, except that in manual-commit mode
        (TINA4_AUTOCOMMIT=false) the write KEEPS its connection until
        commit()/rollback() - the write is uncommitted, so the connection that
        holds it must be the one the commit lands on."""
        if self._manual_commit and self._borrowed.get() is None:
            _warn_if_blocking_the_event_loop(operation)
            adapter = self._pool.checkout()
            self._borrowed.set(_Borrow(adapter, sticky=True, pool=self._pool))
            return adapter, None
        return self._acquire(operation) if nested else self._acquire_leaf(operation)

    def _get_adapter(self) -> DatabaseAdapter:
        """The connection this context holds, else an idle one WITHOUT lending it.

        For introspection and driver-specific setup only - every statement the
        facade runs goes through ``_acquire``. Use ``checkout()``/``checkin()``
        to borrow a connection for raw driver work.
        """
        borrow = self._borrowed.get()
        if borrow is not None:
            return borrow.adapter
        return self._pool.peek()

    @property
    def _tx_local(self):
        """Read-only view of this context's transaction pin (``adapter``, ``depth``)."""
        from types import SimpleNamespace
        borrow = self._borrowed.get()
        if borrow is None or not borrow.sticky:
            return SimpleNamespace(adapter=None, depth=0)
        return SimpleNamespace(adapter=borrow.adapter, depth=borrow.depth)

    # ── Delegate to adapter — with cache integration ─────────

    def close(self):
        """Close every pooled connection. The pool reopens lazily if used again."""
        self._readiness_closed = True
        self._pool.close_all()

    def _readiness_probe(self) -> None:
        """One non-mutating round trip on a borrowed connection; raises on failure.

        A connection that fails the probe is retired rather than returned, so
        the next borrower opens a fresh one instead of re-drawing a dead socket.
        """
        adapter = self._pool.checkout()
        try:
            adapter.readiness_probe()
        except BaseException:
            self._pool.discard(adapter)
            raise
        self._pool.checkin(adapter)

    def get_error(self) -> str | None:
        """Return the last execute() error message, or None if no error."""
        return self.last_error

    def get_last_id(self):
        """Return the last insert ID from execute() or insert()."""
        return self._last_id

    def execute(self, sql: str, params: list = None):
        """Execute a write statement. Returns True for simple writes.

        If the SQL contains RETURNING, CALL, EXEC, or stored procedure calls,
        returns a DatabaseResult with the result set instead.

        On failure, **raises** the underlying database error (and stores the
        message on ``last_error`` for :meth:`get_error`). It does NOT return
        ``False`` — pre-3.13.x it swallowed the driver exception and returned
        ``False``, which silently turned an unchecked ``INSERT``/``UPDATE``/
        ``DELETE`` into a phantom success while the write never landed. execute()
        now fails loud, mirroring :meth:`fetch`, so the caller's ``try/except``
        (or the dev error overlay) sees the real cause. Wrap writes you expect to
        fail in ``try/except`` instead of testing the return value.
        """
        if self._cache_enabled:
            self._cache_invalidate()
        adapter, token = self._acquire_for_write("execute")
        try:
            result = adapter.execute(sql, params)
            self.last_error = None
            # Capture last_id from adapter result
            if hasattr(result, "last_id") and result.last_id is not None:
                self._last_id = result.last_id
            sql_upper = sql.strip().upper()
            # Any statement that produced a result set returns it, in the same
            # DatabaseResult type fetch() returns - a SELECT, WITH ... SELECT,
            # RETURNING / OUTPUT, or a procedure with rows. A write that returns
            # no rows keeps returning True. The keyword test stays for adapters
            # that cannot report a result set (e.g. MongoDB's translated SQL).
            if (getattr(result, "_returns_rows", False)
                    or "RETURNING" in sql_upper or sql_upper.startswith("CALL ")
                    or sql_upper.startswith("EXEC ") or sql_upper.startswith("SELECT ")):
                if isinstance(result, DatabaseResult):
                    result.adapter = self  # never a connection that went back to the pool
                return result
            return True
        except Exception as e:
            # Fail LOUD. Capture the cause on last_error for get_error(), then
            # re-raise — same contract as fetch()/_fetch_direct(). Returning
            # False here (the old behaviour) silently dropped failed writes.
            self.last_error = str(e)
            raise
        finally:
            self._release(adapter, token)

    def execute_many(self, sql: str, params_list: list[list] = None) -> DatabaseResult:
        if self._cache_enabled:
            self._cache_invalidate()
        adapter, token = self._acquire_for_write("execute_many")
        try:
            return adapter.execute_many(sql, params_list)
        finally:
            self._release(adapter, token)

    def fetch(self, sql: str, params: list = None,
              limit: int = 100, offset: int = 0, no_cache: bool = False) -> DatabaseResult:
        """Fetch rows with pagination.

        v3.13.11 (issue #49 Gap 3): mirror :meth:`execute` and capture
        ``last_error`` here too — pre-v3.13.11 a failed ``fetch`` left
        ``db.get_error()`` returning ``None`` even though the adapter
        had stored the failure on its own ``last_error``. Callers had
        no way to read the cause via the public API.

        ``no_cache=True`` bypasses the query cache for this one call — no
        lookup and no store — and runs the query straight against the DB.
        Works in either cache mode (request-scoped auto-cache or persistent
        DB cache). The default (``False``) preserves today's behaviour.

        A write that returns rows (``INSERT ... RETURNING``) is never served
        from the cache and flushes it, exactly as :meth:`execute` does (#133).
        """
        if self._cache_enabled and DatabaseAdapter._is_write_statement(sql):
            self._cache_invalidate()
            no_cache = True
        if self._cache_enabled and not no_cache:
            key = self._cache_key(sql + f":L{limit}:S{offset}", params)
            cached = self._cache_get(key)
            if cached is not None:
                with self._cache_lock:
                    self._cache_hits += 1
                return cached
            result = self._fetch_direct(sql, params, limit, offset)
            self._cache_set(key, result)
            with self._cache_lock:
                self._cache_misses += 1
            return result
        return self._fetch_direct(sql, params, limit, offset)

    def _fetch_direct(self, sql: str, params: list, limit: int, offset: int) -> DatabaseResult:
        """Run a fetch straight against the adapter — no cache lookup or store.

        Shared by the cached and ``no_cache`` paths so error capture stays
        identical regardless of caching.

        FAIL LOUD: a SQL error in the adapter's ``fetch`` propagates (same
        contract as :meth:`execute`). The cause is captured on ``last_error``
        for :meth:`get_error` before the re-raise — preferring the adapter's
        own message (set in its error path) over the str() of the exception.
        """
        adapter, token = self._acquire_leaf("fetch")
        try:
            result = adapter.fetch(sql, params, limit, offset)
            self.last_error = None
            # The result outlives the borrow: point column_info() at the facade,
            # which borrows again, never at a connection now lent to someone else.
            result.adapter = self
            return result
        except Exception as e:
            self.last_error = getattr(adapter, "last_error", None) or str(e) or self.last_error
            raise
        finally:
            self._release(adapter, token)

    def _fetch_one_direct(self, sql: str, params: list) -> dict | None:
        """Run a fetch_one straight against the adapter — no cache lookup/store.

        v3.13.37 (DB-contract A): ``fetch_one`` used to call the adapter
        directly, so a SQL error raised (good) but ``db.get_error()`` stayed
        ``None`` — the public API couldn't read the cause. Route every
        fetch_one through here so it FAILS LOUD *and* populates ``last_error``
        exactly like :meth:`execute` / :meth:`_fetch_direct`.
        """
        adapter, token = self._acquire_leaf("fetch_one")
        try:
            result = adapter.fetch_one(sql, params)
            self.last_error = None
            return result
        except Exception as e:
            self.last_error = getattr(adapter, "last_error", None) or str(e) or self.last_error
            raise
        finally:
            self._release(adapter, token)

    def fetch_all(self, sql: str, params: list = None,
                  limit: int = 0, offset: int = 0, no_cache: bool = False) -> list[dict]:
        """Fetch ALL rows and return the records list directly.

        Symmetric with ``fetch_one``. For the common case where you just
        want the rows and don't need the ``DatabaseResult`` metadata
        (count, affected_rows, last_id, sql), this is one less attribute
        access than ``fetch(...).records``.

            rows = db.fetch_all("SELECT * FROM users WHERE active = ?", [1])
            for row in rows:
                print(row["name"])

        v3.13.12: default ``limit`` is **0** (no truncation) — the method
        name says ``fetch_all``, so it returns all matching rows. Pre-v3.13.12
        silently truncated to 100. Pass an explicit ``limit=N`` to cap.

        ``no_cache=True`` bypasses the query cache for this one call (see
        :meth:`fetch`). Returns ``[]`` (not ``None``) when no rows match.
        """
        return self.fetch(sql, params, limit, offset, no_cache=no_cache).records

    def fetch_one(self, sql: str, params: list = None, no_cache: bool = False) -> dict | None:
        """Fetch a single row as a dict, or ``None`` when no row matches.

        ``no_cache=True`` bypasses the query cache for this one call — no
        lookup and no store — and runs the query straight against the DB
        (see :meth:`fetch`). The default (``False``) preserves today's
        behaviour. A write that returns rows bypasses and flushes the cache (#133).
        """
        if self._cache_enabled and DatabaseAdapter._is_write_statement(sql):
            self._cache_invalidate()
            no_cache = True
        if self._cache_enabled and not no_cache:
            key = self._cache_key(sql + ":ONE", params)
            cached = self._cache_get(key)
            if cached is not None:
                with self._cache_lock:
                    self._cache_hits += 1
                return cached
            # _fetch_one_direct RAISES on a SQL error (and captures last_error),
            # so a failed read never reaches _cache_set below — we never cache a
            # null/empty produced by a buried failure.
            result = self._fetch_one_direct(sql, params)
            self._cache_set(key, result)
            with self._cache_lock:
                self._cache_misses += 1
            return result
        return self._fetch_one_direct(sql, params)

    def quote_identifier(self, name: str) -> str:
        """Quote a table/column name for THIS connection's dialect.

        Exposed so the ORM can build SQL that survives a reserved-word name
        (``table_name = "order"``) without knowing which driver is bound.
        """
        return self._get_adapter().quote_identifier(name)

    def insert(self, table: str, data: dict | list) -> DatabaseResult:
        if self._cache_enabled:
            self._cache_invalidate()
        adapter, token = self._acquire_for_write("insert")
        try:
            result = adapter.insert(table, data)
        finally:
            self._release(adapter, token)
        if result.last_id is not None:
            self._last_id = result.last_id
        return result

    def primary_key(self, table: str) -> list[str]:
        """The table's primary-key columns, introspected once and cached.

        Returns a LIST because a primary key may span several columns. A
        composite key is still one primary key; it just has more than one
        column. Returns ``[]`` when the table has no primary key or cannot be
        introspected.

        Uses the cross-engine ``get_columns()`` contract (v3.13.14, #48), which
        reports ``primary_key`` per column on every adapter.
        """
        if table not in self._pk_cache:
            try:
                columns = self.get_columns(table)
                pk_columns = [c for c in columns if c.get("primary_key")]
                # ADR-0044 amendment: sort by primary_key_position so a composite
                # PRIMARY KEY (b, a) returns ["b", "a"] (declared key order), not
                # table-column order. A column whose adapter doesn't report a
                # position (None) sorts last, stable among themselves.
                pk_columns.sort(
                    key=lambda c: (c.get("primary_key_position") is None,
                                    c.get("primary_key_position") or 0)
                )
                self._pk_cache[table] = [c["name"] for c in pk_columns]
            except Exception:  # noqa: BLE001 - a missing table is not an error here
                self._pk_cache[table] = []
        return self._pk_cache[table]

    def _as_where(self, filter_sql, params):
        """Normalise a filter to ``(sql, params)``, accepting a dict or a string.

        The declared type on ``delete`` has always been ``str | dict | list``, but
        only the base adapter honoured the dict and every engine overrides it, so a
        dict landed in the SQL string verbatim. Normalising here makes the declared
        type true for every engine at once.
        """
        if isinstance(filter_sql, dict):
            if not filter_sql:
                return "", []
            where = " AND ".join(
                f"{self.quote_identifier(column_key(k))} = ?" for k in filter_sql
            )
            return where, list(filter_sql.values())
        return filter_sql, params or []

    @staticmethod
    def _match_key_columns(table: str, key_columns: list, data: dict) -> tuple[dict, list]:
        """Map each introspected key column to the caller's own key for it.

        Returns ``({engine_column: caller_key}, [engine columns not in data])``.

        The engines disagree about identifier case BY DESIGN and always will:
        Firebird folds an unquoted identifier to UPPER, PostgreSQL folds it to
        LOWER, MySQL and SQLite preserve what was typed. Introspection therefore
        hands back the ENGINE's spelling while ``data`` carries whatever the
        caller typed, and comparing the two case-sensitively made a correct call
        fail on whichever engine folds the other way.

        That is a case-sensitivity bug, not a Firebird quirk - Firebird only
        made it visible first, because the shared write-path contract writes
        lower-case keys and Firebird reports upper-case ones. PostgreSQL has the
        mirror image for an upper-case caller key.

        Matching case-insensitively fixes both without naming either engine, and
        without lower-casing what introspection returns - which would special-case
        one engine and break a genuinely quoted mixed-case table, a real thing on
        Firebird.

        Ambiguity is refused rather than guessed: if ``data`` carries both ``id``
        and ``ID`` there is no defensible way to choose, and choosing wrong here
        writes the WHERE clause of an UPDATE.
        """
        resolved: dict = {}
        missing: list = []
        for column in key_columns:
            folded = column.lower()
            matches = [key for key in data if str(key).lower() == folded]
            if len(matches) > 1:
                raise ValueError(
                    f"update was given more than one key for the primary-key column "
                    f"{column!r}: {sorted(matches)!r} (table={table!r}). These differ "
                    f"only by case, so which one identifies the row is ambiguous - "
                    f"pass exactly one, or pass an explicit filter."
                )
            if matches:
                resolved[column] = matches[0]
            else:
                missing.append(column)
        return resolved, missing

    def update(self, table: str, data: dict,
               filter_sql: str | dict = "", params: list = None) -> DatabaseResult:
        """Update rows. A write with no filter is an error, not a full-table write.

        With no explicit filter, the primary key is taken out of ``data`` and used
        as the WHERE clause. With neither a filter nor a primary key in ``data``,
        this raises rather than overwriting every row (audit feature 4, P1).
        """
        adapter, token = self._acquire_for_write("update", nested=True)
        try:
            return self._update_on(adapter, table, data, filter_sql, params)
        finally:
            self._release(adapter, token)

    def _update_on(self, adapter, table, data, filter_sql, params) -> DatabaseResult:
        filter_sql, params = self._as_where(filter_sql, params)

        if not filter_sql:
            pk_columns = self.primary_key(table)
            resolved, missing = self._match_key_columns(table, pk_columns, data)
            if not pk_columns or missing:
                raise ValueError(
                    f"update requires a filter or the complete primary key in the "
                    f"data; pass filter explicitly to update multiple rows "
                    f"(table={table!r}, primary key={pk_columns!r}, "
                    f"missing from data={missing!r}). "
                    f"To empty a table use truncate({table!r})."
                )
            # Every primary-key column becomes part of the WHERE clause. A
            # composite key that used only its first column would match every
            # row sharing that value - the data-loss bug this method exists to
            # prevent, reintroduced.
            #
            # The WHERE is built from the ENGINE's column name and the CALLER's
            # value, which is why the pop goes through `resolved`.
            data = dict(data)
            params = [data.pop(resolved[c]) for c in pk_columns]
            if not data:
                raise ValueError(
                    f"update was given only the primary key {pk_columns!r} and no "
                    f"columns to set (table={table!r})"
                )
            filter_sql = " AND ".join(
                f"{self.quote_identifier(c)} = ?" for c in pk_columns
            )

        if self._cache_enabled:
            self._cache_invalidate()
        result = adapter.update(table, data, filter_sql, params)
        return self._without_last_id(result)

    def delete(self, table: str,
               filter_sql: str | dict | list = "", params: list = None) -> DatabaseResult:
        """Delete rows. A filterless delete raises; use ``truncate()`` to empty."""
        if isinstance(filter_sql, list):
            total = 0
            for row_filter in filter_sql:
                total += self.delete(table, row_filter).affected_rows
            return DatabaseResult(affected_rows=total)

        filter_sql, params = self._as_where(filter_sql, params)
        if not filter_sql:
            raise ValueError(
                f"delete requires a filter (table={table!r}). "
                f"To remove every row use truncate({table!r})."
            )

        if self._cache_enabled:
            self._cache_invalidate()
        adapter, token = self._acquire_for_write("delete")
        try:
            result = adapter.delete(table, filter_sql, params)
        finally:
            self._release(adapter, token)
        return self._without_last_id(result)

    def truncate(self, table: str) -> DatabaseResult:
        """Remove every row. The explicit spelling of a whole-table delete."""
        if self._cache_enabled:
            self._cache_invalidate()
        adapter, token = self._acquire_for_write("truncate")
        try:
            result = adapter.delete(table, "1 = 1", [])
        finally:
            self._release(adapter, token)
        return self._without_last_id(result)

    @staticmethod
    def _without_last_id(result: DatabaseResult) -> DatabaseResult:
        """``last_id`` is insert-only, per the documented contract.

        PHP already does this via ``writeResult($adapter, withLastId: false)``;
        Python reported the connection's last insert id on an UPDATE.
        """
        if result is not None and getattr(result, "last_id", None) is not None:
            result.last_id = None
        return result

    def start_transaction(self):
        """Begin a transaction on a connection this context keeps until
        commit()/rollback(), so every statement in between - and the final
        commit or rollback - runs on that one connection, and no other request
        can see or commit it (ADR-0074: the old shared connection let a
        concurrent request's commit() commit someone else's insert).

        Nested-begin guard (v3.13.37, DB-contract C): a second
        ``start_transaction()`` in a context that already has one open is a
        double-begin — the inner BEGIN silently commits or no-ops on most
        engines, leaving the connection mid-transaction with the caller none
        the wiser. We keep a depth counter and log a clear warning instead of
        silently re-beginning. The pin stays on the original connection so
        commit/rollback still land on it.
        """
        borrow = self._borrowed.get()
        if borrow is not None and borrow.depth > 0:
            try:
                from tina4_python.debug import Log
                Log.warning(
                    "start_transaction() called while a transaction is already "
                    f"open on this thread (depth would become {borrow.depth + 1}). "
                    "Nested transactions are not supported — the existing "
                    "transaction stays open on its pinned connection and this "
                    "nested begin is ignored. Commit or rollback the outer "
                    "transaction first."
                )
            except Exception:
                pass
            borrow.depth += 1
            return
        if borrow is None:
            _warn_if_blocking_the_event_loop("start_transaction")
            self._begin_on(self._pool.checkout())
            return
        # Inside an operation's (or a manual-commit write's) borrow: open the
        # transaction on the connection already held.
        borrow.adapter.start_transaction()
        borrow.depth = 1

    def _begin_on(self, adapter) -> None:
        """Start a transaction on a freshly borrowed ``adapter`` and pin it to
        this context. A connection whose BEGIN fails is proven bad, so it is
        RETIRED (not returned to the pool) - the next borrower opens a fresh one
        rather than re-drawing the poisoned connection."""
        try:
            adapter.start_transaction()
        except BaseException:
            self._pool.discard(adapter)
            raise
        borrow = _Borrow(adapter, sticky=True, pool=self._pool)
        borrow.depth = 1
        self._borrowed.set(borrow)

    def _end_transaction(self, borrow) -> None:
        """Release a transaction's connection once it is committed or rolled back."""
        borrow.depth = 0
        if borrow.sticky:
            self._borrowed.set(None)
            borrow.release(self._pool)

    def commit(self):
        """Commit the current transaction and release its connection.

        FAIL LOUD (v3.13.37, DB-contract C): if the underlying commit raises,
        capture ``last_error`` and RE-RAISE — never swallow. On failure the
        connection stays PINNED so the caller's follow-up ``rollback()`` lands
        on the SAME connection. The pin is released ONLY on a successful commit.

        With no transaction open this commits on a borrowed connection, which is
        a harmless no-op in the default autocommit mode.
        """
        borrow = self._borrowed.get()
        if borrow is None:
            with self._lease("commit") as adapter:
                adapter.commit()
            self.last_error = None
            return
        if borrow.depth > 1:
            # Inner commit of an ignored nested begin — just unwind the depth.
            borrow.depth -= 1
            return
        _warn_if_blocking_the_event_loop("commit")
        try:
            borrow.adapter.commit()
            self.last_error = None
        except Exception as e:
            # Keep the pin so rollback() reaches this same connection.
            self.last_error = str(e)
            raise
        self._end_transaction(borrow)

    def rollback(self):
        """Roll back the current transaction and release its connection.

        Rollback is the terminal cleanup of a transaction, so it ALWAYS releases
        the pin (and the depth counter) — even after a failed commit it routes
        to the retained connection and cleans it up. If the underlying rollback
        itself raises, ``last_error`` is captured and the error re-raised, but
        the pin is still released: the pool retires a connection that cannot
        roll back rather than lending it out again.
        """
        borrow = self._borrowed.get()
        if borrow is None:
            with self._lease("rollback") as adapter:
                adapter.rollback()
            self.last_error = None
            return
        _warn_if_blocking_the_event_loop("rollback")
        try:
            borrow.adapter.rollback()
            self.last_error = None
        except Exception as e:
            self.last_error = str(e)
            raise
        finally:
            # Terminal cleanup — always release the pin.
            self._end_transaction(borrow)

    @contextlib.contextmanager
    def transaction(self):
        """``with db.transaction():`` - commit on success, roll back on any error."""
        self.start_transaction()
        try:
            yield self
        except BaseException:
            self.rollback()
            raise
        self.commit()

    def table_exists(self, name: str) -> bool:
        with self._lease("table_exists") as adapter:
            return adapter.table_exists(name)

    def get_tables(self) -> list[str]:
        with self._lease("get_tables") as adapter:
            return adapter.get_tables()

    def get_columns(self, table: str) -> list[dict]:
        with self._lease("get_columns") as adapter:
            return adapter.get_columns(table)

    def get_database_type(self) -> str:
        # Pure: the adapter class answers without touching its connection.
        return self._get_adapter().get_database_type()

    @property
    def autocommit(self) -> bool:
        """Whether writes auto-commit. On by default; TINA4_AUTOCOMMIT=false for manual commits."""
        return not self._manual_commit

    @autocommit.setter
    def autocommit(self, value: bool):
        """Applies to every open connection and to every one the pool opens later."""
        self._manual_commit = not value

        def apply(adapter):
            adapter.autocommit = value
        self._pool.add_connect_hook(apply)

    def _ensure_sequence_table(self):
        """Create the tina4_sequences table if it doesn't exist."""
        if not self.table_exists("tina4_sequences"):
            engine = self.get_database_type()
            if engine == "mssql":
                self.execute(
                    "CREATE TABLE tina4_sequences ("
                    "seq_name VARCHAR(200) NOT NULL PRIMARY KEY, "
                    "current_value INTEGER NOT NULL DEFAULT 0)"
                )
            else:
                self.execute(
                    "CREATE TABLE IF NOT EXISTS tina4_sequences ("
                    "seq_name VARCHAR(200) NOT NULL PRIMARY KEY, "
                    "current_value INTEGER NOT NULL DEFAULT 0)"
                )
            self.commit()

    def _sequence_seed_value(self, adapter, table: str, pk_column: str) -> int:
        """Best-effort MAX(pk) seed for a new sequence row. 0 if table missing/empty."""
        if not table:
            return 0
        try:
            max_row = adapter.fetch_one(
                f"SELECT MAX({pk_column}) AS max_id FROM {table}"
            )
            if max_row and max_row.get("max_id") is not None:
                return int(max_row["max_id"])
        except Exception:
            pass  # Table doesn't exist — start at 0
        return 0

    def _sequence_next(self, seq_name: str, table: str = None, pk_column: str = "id") -> int:
        """Atomically increment and return the next value from tina4_sequences.

        v3.13.37 (DB-contract B): the old read-increment-read path had a race —
        two concurrent callers could read the same ``current_value`` and return
        the same id (duplicate primary keys). This now uses a single atomic
        increment-and-return per engine, pinned to ONE connection so the two
        statements (where two are needed) land on the same connection:

          * SQLite >= 3.35:  ``UPDATE ... SET current_value = current_value + 1
            WHERE seq_name = ? RETURNING current_value`` — one atomic statement.
            Older SQLite: wrap read+write in an IMMEDIATE write transaction so
            the increment is serialised under SQLite's write lock.
          * MySQL:  ``UPDATE ... SET current_value = LAST_INSERT_ID(current_value
            + 1) ...`` then ``SELECT LAST_INSERT_ID()`` on the SAME connection
            (LAST_INSERT_ID is per-connection → race-safe).
          * MSSQL:  ``UPDATE ... SET current_value += 1 OUTPUT
            inserted.current_value WHERE seq_name = ?`` — one atomic statement.

        Seeding the row is race-safe: an atomic insert-if-absent (ON CONFLICT /
        INSERT IGNORE / NOT EXISTS) seeded from MAX(pk) runs BEFORE the atomic
        increment, so there is never a read-then-insert gap. On error we RAISE
        (never silently fall back to 1).
        """
        engine = self.get_database_type()

        # One connection for the whole sequence operation so the seed +
        # increment + read all hit the SAME connection. Inside an open
        # transaction that is the transaction's connection.
        with self._lease("get_next_id") as adapter:
            if engine == "sqlite":
                # SQLite does ensure-table + seed + increment all under the
                # adapter write lock (concurrent writers otherwise contend).
                return self._sequence_next_sqlite(adapter, seq_name, table, pk_column)
            self._ensure_sequence_table()
            if engine == "mysql":
                return self._sequence_next_mysql(adapter, seq_name, table, pk_column)
            if engine == "mssql":
                return self._sequence_next_mssql(adapter, seq_name, table, pk_column)
            # Any other engine routed here (defensive) — generic atomic-ish path.
            return self._sequence_next_generic(adapter, seq_name, table, pk_column)

    def _sequence_next_sqlite(self, adapter, seq_name: str, table: str, pk_column: str) -> int:
        import sqlite3
        conn = getattr(adapter, "_conn", None)
        if conn is None:
            raise RuntimeError("get_next_id: SQLite adapter has no live connection")

        # The ENTIRE op (ensure-table + seed read + increment) runs under the
        # adapter's process-wide write lock. In single-connection mode every
        # thread shares ONE sqlite3.Connection, so any concurrent .execute()
        # on it — even a read — raises "bad parameter or other API misuse".
        # Holding _write_lock for the whole op serialises every connection
        # touch, and on SQLite >= 3.35 the single UPDATE … RETURNING is itself
        # atomic, so the lock + that one statement are all the atomicity we
        # need — no duplicate ids under concurrency.
        with SQLiteAdapter._write_lock:
            # Ensure the sequence table exists (idempotent) on this connection.
            exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='tina4_sequences'"
            ).fetchone()
            if not exists:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS tina4_sequences ("
                    "seq_name VARCHAR(200) NOT NULL PRIMARY KEY, "
                    "current_value INTEGER NOT NULL DEFAULT 0)"
                )
            seed = self._sequence_seed_value(adapter, table, pk_column)
            conn.execute(
                "INSERT OR IGNORE INTO tina4_sequences (seq_name, current_value) "
                "VALUES (?, ?)",
                [seq_name, seed],
            )
            if sqlite3.sqlite_version_info >= (3, 35, 0):
                # One atomic increment-and-return.
                row = conn.execute(
                    "UPDATE tina4_sequences SET current_value = current_value + 1 "
                    "WHERE seq_name = ? RETURNING current_value",
                    [seq_name],
                ).fetchone()
            else:
                # Older SQLite (< 3.35, no RETURNING): increment then read.
                # Still race-safe because we hold _write_lock across both, so
                # no other caller can read or write the counter in between.
                conn.execute(
                    "UPDATE tina4_sequences SET current_value = current_value + 1 "
                    "WHERE seq_name = ?",
                    [seq_name],
                )
                row = conn.execute(
                    "SELECT current_value FROM tina4_sequences WHERE seq_name = ?",
                    [seq_name],
                ).fetchone()
            # autocommit per statement (isolation_level=None) already persists
            # the increment; commit defensively if a txn is somehow open.
            if conn.in_transaction:
                conn.execute("COMMIT")
        if not row:
            raise RuntimeError(
                f"get_next_id: sequence row '{seq_name}' vanished mid-increment"
            )
        return int(row["current_value"])

    def _sequence_next_mysql(self, adapter, seq_name: str, table: str, pk_column: str) -> int:
        # Race-safe seed: INSERT IGNORE is a no-op if the row exists.
        seed = self._sequence_seed_value(adapter, table, pk_column)
        adapter.execute(
            "INSERT IGNORE INTO tina4_sequences (seq_name, current_value) "
            "VALUES (?, ?)",
            [seq_name, seed],
        )
        self.commit()
        # LAST_INSERT_ID(expr) stashes expr in this CONNECTION's session var
        # and returns it — atomic per-connection, no read-back race.
        adapter.execute(
            "UPDATE tina4_sequences "
            "SET current_value = LAST_INSERT_ID(current_value + 1) "
            "WHERE seq_name = ?",
            [seq_name],
        )
        self.commit()
        row = adapter.fetch_one("SELECT LAST_INSERT_ID() AS next_id")
        if not row:
            raise RuntimeError(
                f"get_next_id: LAST_INSERT_ID() returned nothing for '{seq_name}'"
            )
        return int(list(row.values())[0])

    def _sequence_next_mssql(self, adapter, seq_name: str, table: str, pk_column: str) -> int:
        # Race-safe seed: INSERT only when absent (single statement).
        seed = self._sequence_seed_value(adapter, table, pk_column)
        adapter.execute(
            "INSERT INTO tina4_sequences (seq_name, current_value) "
            "SELECT ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM tina4_sequences WHERE seq_name = ?)",
            [seq_name, seed, seq_name],
        )
        self.commit()
        # Single atomic statement: increment + return the new value via OUTPUT.
        result = adapter.execute(
            "UPDATE tina4_sequences SET current_value = current_value + 1 "
            "OUTPUT inserted.current_value AS next_id WHERE seq_name = ?",
            [seq_name],
        )
        self.commit()
        records = getattr(result, "records", None)
        if records:
            return int(records[0]["next_id"])
        raise RuntimeError(
            f"get_next_id: OUTPUT produced no row for sequence '{seq_name}'"
        )

    def _sequence_next_generic(self, adapter, seq_name: str, table: str, pk_column: str) -> int:
        """Fallback ATOMIC sequence-next for any engine routed here (the
        PostgreSQL sequence-table fallback, ODBC, and other engines without a
        native sequence).

        The increment and the read are ONE statement — ``UPDATE ...
        current_value = current_value + 1 ... RETURNING current_value`` — so two
        concurrent callers can never read the same post-increment value. The old
        path did the ``UPDATE`` then a SEPARATE ``SELECT current_value``: between
        the two, another caller could increment and commit, so both callers read
        the same value and returned a DUPLICATE id (a TOCTOU). Seeds the row
        (insert-if-absent) BEFORE the atomic increment, so there is no
        read-then-insert gap.
        """
        seed = self._sequence_seed_value(adapter, table, pk_column)
        try:
            adapter.execute(
                "INSERT INTO tina4_sequences (seq_name, current_value) VALUES (?, ?)",
                [seq_name, seed],
            )
            self.commit()
        except Exception:
            # Row likely already exists (PK conflict) — fine, keep going.
            self.rollback()
        # Single atomic increment-and-return. PostgreSQL (the engine that reaches
        # this fallback) supports UPDATE ... RETURNING, so the value we read is
        # exactly the one this statement wrote — no separate-SELECT race window.
        result = adapter.execute(
            "UPDATE tina4_sequences SET current_value = current_value + 1 "
            "WHERE seq_name = ? RETURNING current_value",
            [seq_name],
        )
        self.commit()
        records = getattr(result, "records", None)
        if records:
            return int(records[0]["current_value"])
        raise RuntimeError(f"get_next_id: sequence row '{seq_name}' missing")

    def get_next_id(self, table: str, pk_column: str = "id", generator_name: str = None) -> int:
        """Get the next available ID for a table.

        Engine-specific strategies:
            - Firebird: uses GEN_ID(generator, 1) — atomic increment
            - PostgreSQL: uses nextval(sequence) — atomic increment;
              auto-creates sequence if missing
            - SQLite/MySQL/MSSQL: uses tina4_sequences table with atomic
              UPDATE + SELECT (race-safe, replaces old MAX+1)

        Args:
            table: Table name.
            pk_column: Primary key column name (default: "id").
            generator_name: Firebird generator, PostgreSQL sequence name,
                            or sequence table key override.

        Returns:
            The next integer ID.
        """
        engine = self.get_database_type()

        if engine == "mongodb":
            # MongoDB gets a DEDICATED atomic path: the adapter's
            # findOneAndUpdate($inc) on a counters collection, which is
            # monotonic and concurrency-safe. It is NEVER routed through the
            # relational tina4_sequences fallback, whose arithmetic
            # ``current_value + 1`` UPDATE has no MongoDB translation (the
            # increment would be silently dropped and every call return the same
            # id — a duplicate-key generator).
            with self._lease("get_next_id") as adapter:
                return adapter.get_next_id(table, pk_column)

        if engine == "firebird":
            gen_name = generator_name or f"GEN_{table.upper()}_ID"
            # Create generator if it doesn't exist
            try:
                self.execute(f"CREATE GENERATOR {gen_name}")
                self.commit()
            except Exception:
                pass  # Already exists
            row = self.fetch_one(
                f"SELECT GEN_ID({gen_name}, 1) AS next_id FROM RDB$DATABASE"
            )
            return int(row["next_id"]) if row else 1

        if engine == "postgresql":
            seq_name = generator_name or f"{table}_{pk_column}_seq"
            # Fast path: the sequence already exists — nextval() is atomic.
            try:
                row = self.fetch_one(f"SELECT nextval('{seq_name}') AS next_id")
                if row and row.get("next_id") is not None:
                    return int(row["next_id"])
            except Exception:
                pass  # Sequence doesn't exist — create it idempotently below.

            # First use: create the sequence IDEMPOTENTLY (CREATE SEQUENCE IF NOT
            # EXISTS), seeded from MAX(pk). Two concurrent first-callers therefore
            # share ONE sequence — the loser's create is a no-op, not an error, so
            # it never falls to the tina4_sequences table and draws a DUPLICATE id
            # from a second, independent counter (the first-use race).
            try:
                max_row = self.fetch_one(
                    f"SELECT COALESCE(MAX({pk_column}), 0) AS max_id FROM {table}"
                )
                start = int(max_row["max_id"]) + 1 if max_row else 1
                self.execute(
                    f"CREATE SEQUENCE IF NOT EXISTS {seq_name} START WITH {start}"
                )
                self.commit()
            except Exception:
                # A concurrent creator won the catalog race — the sequence exists
                # now; draw from it below rather than the racy table path.
                pass

            # ALWAYS draw from the sequence now that it exists. Never fall to the
            # sequence table just because our own CREATE lost the race.
            try:
                row = self.fetch_one(f"SELECT nextval('{seq_name}') AS next_id")
                if row and row.get("next_id") is not None:
                    return int(row["next_id"])
            except Exception:
                pass  # Truly cannot use a sequence — last-resort table below.

        # SQLite / MySQL / MSSQL / PostgreSQL fallback — atomic sequence table
        seq_key = generator_name or f"{table}.{pk_column}"
        return self._sequence_next(seq_key, table=table, pk_column=pk_column)

    def register_function(self, name: str, num_params: int, func: callable, deterministic: bool = True):
        """Register a custom SQL function (SQLite only).

        Usage:
            db.register_function("double", 1, lambda x: x * 2)
            db.fetch_one("SELECT double(5) as result")  # {"result": 10}
        """
        adapter = self._get_adapter()
        if not hasattr(adapter, "register_function"):
            raise NotImplementedError(
                f"{adapter.get_database_type()} does not support custom function registration"
            )
        # Every pooled connection, including the ones the pool opens later.
        self._pool.add_connect_hook(
            lambda each: each.register_function(name, num_params, func, deterministic))

    @property
    def adapter(self) -> DatabaseAdapter:
        """The underlying adapter, for driver-specific setup and introspection.

        The connection this context holds (inside a transaction, or inside
        ``run_async``), else an idle one that is NOT lent to you. To run raw
        driver statements, borrow one: ``adapter = db.checkout()`` ...
        ``db.checkin(adapter)``.
        """
        return self._get_adapter()

    @property
    def pool(self) -> ConnectionPool:
        """The connection pool (ADR-0074: always present, bounded by TINA4_DB_POOL)."""
        return self._pool

    # ── Factory methods ───────────────────────────────────────────

    @staticmethod
    def create(url: str, username: str = "", password: str = "", pool: int | None = None) -> "Database":
        """Static factory — construct and return a Database instance.

        Equivalent to Database(url, username, password, pool=pool) but
        named consistently with the PHP and Node.js Tina4 frameworks.

        Args:
            url:      Connection URL (e.g. "sqlite:///data/app.db").
            username: Database username (optional, overrides env).
            password: Database password (optional, overrides env).
            pool:     Pool size - None for TINA4_DB_POOL (default 10), 0 for one connection.

        Returns:
            A new Database instance.
        """
        return Database(url, username=username, password=password, pool=pool)

    @staticmethod
    def from_env(env_key: str = "TINA4_DATABASE_URL", pool: int | None = None) -> "Database | None":
        """Construct a Database instance from environment variables.

        Reads the connection URL from the named env var (default
        TINA4_DATABASE_URL), and TINA4_DATABASE_USERNAME /
        TINA4_DATABASE_PASSWORD for credentials.

        Args:
            env_key: Environment variable name holding the connection URL.
            pool:    Pool size - None for TINA4_DB_POOL (default 10), 0 for one connection.

        Returns:
            A new Database instance, or None if the env var is not set.
        """
        url = os.environ.get(env_key)
        if not url:
            return None
        username = os.environ.get("TINA4_DATABASE_USERNAME", "")
        password = os.environ.get("TINA4_DATABASE_PASSWORD", "")
        return Database(url, username=username, password=password, pool=pool)

    # ── Adapter / pool inspection ─────────────────────────────────

    def get_adapter(self) -> DatabaseAdapter:
        """Same as the ``adapter`` property: held or idle, never lent to you."""
        return self._get_adapter()

    def pool_size(self) -> int:
        """Return the maximum number of connections in the pool."""
        return self._pool.size

    def active_count(self) -> int:
        """Return how many connections the pool has opened (lent or idle)."""
        return self._pool.active_count

    def checkout(self) -> DatabaseAdapter:
        """Borrow a connection EXCLUSIVELY. Pair every checkout with checkin()."""
        return self._pool.checkout()

    def checkin(self, adapter: DatabaseAdapter) -> None:
        """Return a borrowed connection. An open transaction on it is rolled back."""
        self._pool.checkin(adapter)

    def close_all(self) -> None:
        """Close all connections — pool or single.

        After calling this, the Database instance should not be used.
        """
        self.close()
