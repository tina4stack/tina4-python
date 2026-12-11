# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Firebird Driver — Uses firebird-driver or fdb (optional).
"""
Firebird adapter using firebird-driver (preferred) or fdb (fallback).

    db = Database("firebird://user:pass@localhost:3050/path/to/database.fdb")

Requires: pip install firebird-driver  (or pip install fdb for legacy)
"""
import os
import re
from urllib.parse import unquote
from tina4_python.database.database_url import check_options, parse_url, url_credentials, url_options
from tina4_python.database.adapter import (
    DatabaseAdapter, DatabaseResult, SQLTranslator, SqlCrudMixin,
    call_with_deadline, connect_deadline,
)


# Detects a Windows drive-letter prefix like "C:/" or "C:\". The leading-slash
# variant ("/C:/...") shows up after a URL parse strips one slash off
# "firebird://host:port/C:/...".
_WIN_DRIVE_RE = re.compile(r"^/?[A-Za-z]:[/\\]")


def _normalize_firebird_db_identifier(raw_path: str) -> str:
    """Turn the URL path component into a Firebird database identifier.

    Firebird is the awkward one — it needs either an absolute file path
    on the server, a Windows drive-letter path, or an alias name. The
    classic URI form uses a double-slash to keep the leading "/" of an
    absolute path through ``urlparse``::

        firebird://host:port//firebird/data/app.fdb   →  /firebird/data/app.fdb

    But that double slash is unintuitive to anyone used to the way
    postgres / mysql / mssql encode the database name. We accept five
    equivalent forms and normalise all of them:

    * ``//abs/path/db.fdb``    → ``/abs/path/db.fdb``    (classic double-slash)
    * ``/abs/path/db.fdb``     → ``/abs/path/db.fdb``    (single-slash, what most people type)
    * ``/C:/Data/db.fdb``      → ``C:/Data/db.fdb``      (Windows, leading URL slash dropped)
    * ``/C%3A/Data/db.fdb``    → ``C:/Data/db.fdb``      (Windows with URL-encoded colon)
    * ``/employee``            → ``employee``            (alias — single token)

    Aliases are detected as the leftover case: a single token with no
    slashes. Anything path-like is kept as a path.
    """
    decoded = unquote(raw_path)

    # Classic double-slash form: //abs/path → /abs/path
    if decoded.startswith("//"):
        decoded = decoded[1:]

    # Windows drive-letter — drop the URL-introduced leading slash.
    # /C:/Data/db.fdb → C:/Data/db.fdb
    if _WIN_DRIVE_RE.match(decoded):
        if decoded.startswith("/"):
            decoded = decoded[1:]
        return decoded

    # Look at the content after stripping the leading slash. If it's a
    # single token with no separators, it's a Firebird alias — return
    # WITHOUT the leading slash (the alias name itself is the identifier).
    body = decoded[1:] if decoded.startswith("/") else decoded
    if body and "/" not in body and "\\" not in body:
        return body

    # Otherwise it's a file path. If it already has a leading slash,
    # keep it. If it's a relative-looking path (slash-separated but no
    # leading "/") promote it to absolute — Firebird needs absolute paths
    # and we don't know the server's CWD anyway.
    return decoded if decoded.startswith("/") else "/" + decoded


def _resolve_firebird_charset(connection_string: str, kwarg_charset: str | None = None) -> str:
    """Resolve the Firebird connection charset (php #160).

    The adapter used to hardcode ``UTF8`` with no override, which
    double-encodes UTF-8 bytes stored under a legacy ``NONE`` database. This
    resolves the charset from, in precedence order:

    1. the connection URL query — ``firebird://host:port/path?charset=NONE``
    2. an explicit ``charset=`` keyword passed to :meth:`connect`
    3. the ``TINA4_DATABASE_CHARSET`` environment variable
    4. the ``UTF8`` default (unchanged — non-breaking for existing connections)

    Pure config resolution over its inputs (URL string, kwarg, env) — no
    connection is opened, so it is unit-testable without a live server.
    """
    # The shared rule (GHSA-h2mr-m3v3-cq8c): a password holding `?` is not a
    # query. `charset` is the only URL option; any other key is refused (ADR-0113).
    url_charset = check_options("firebird", url_options(connection_string), {"charset": None}).get("charset")
    return (
        url_charset
        or kwarg_charset
        or os.environ.get("TINA4_DATABASE_CHARSET")
        or "UTF8"
    )


# Try modern firebird-driver first, fall back to legacy fdb
_driver = None
_driver_name = None
try:
    import firebird.driver as _driver
    _driver_name = "firebird-driver"
except ImportError:
    try:
        import fdb as _driver
        _driver_name = "fdb"
    except ImportError:
        _driver = None
        _driver_name = None


class FirebirdAdapter(SqlCrudMixin, DatabaseAdapter):
    """Firebird database driver using firebird-driver or fdb."""

    #: Firebird has no FROM-less SELECT (ADR-0046 readiness probe).
    READINESS_SQL = "SELECT 1 AS ready FROM RDB$DATABASE"

    # Substring markers (lowercased) that identify a dead-socket Firebird
    # error worth reconnecting for. Idle Firebird connections die silently
    # behind NAT timeouts, server-side ConnectionIdleTimeout, or Docker
    # network rotation; without this the next prepare() crashes the request.
    _DEAD_CONN_MARKERS = (
        "error writing data to the connection",
        "error reading data from the connection",
        "connection shutdown",
        "connection lost",
        "network error",
        "connection is not active",
        "broken pipe",
    )

    # Firebird has no generic last-insert-id, so db.insert() appends RETURNING *
    # so execute() hands back the new row (native RETURNING first; a server that
    # rejects it falls back to reading GEN_<TABLE>_ID), giving db.insert().last_id
    # the real new key. Without
    # this the base class's empty INSERT_RETURNING meant a plain db.insert()
    # returned last_id=None on Firebird (FB-LASTID-GAP).
    INSERT_RETURNING = " RETURNING *"

    def __init__(self):
        super().__init__()
        self._conn = None
        self._in_transaction: bool = False
        # Remembered connection params — populated by connect(), used by
        # _reconnect() when a dead socket is detected mid-request.
        self._connect_params: dict | None = None

    def connect(self, connection_string: str, username: str = "", password: str = "", **kwargs):
        """Connect to Firebird.

        Connection string: firebird://user:pass@host:port/path/to/db.fdb
        Credentials priority: URL > username/password params > adapter defaults (SYSDBA/masterkey).
        ``?charset=`` is the only URL option (ADR-0113).
        """
        if _driver is None:
            raise ImportError(
                "A Firebird driver is required. Install one of:\n"
                "    uv add tina4-python[firebird]    # extra for projects using uv\n"
                "    pip install firebird-driver      # bare driver (or 'fdb' for legacy)\n"
                "    uv add tina4-python[all-db]      # all five database drivers"
            )

        # The shared rule (GHSA-h2mr-m3v3-cq8c), never urlparse: see database_url.
        parsed = parse_url(connection_string, "Database")
        host = parsed.hostname or "localhost"
        port = parsed.port or 3050

        # Firebird database identifier resolution — two layers:
        #
        # 1. ``TINA4_DATABASE_FIREBIRD_PATH`` env override wins if set.
        #    Useful for Windows users with raw backslash paths (no URL
        #    encoding required) and for ops setups that keep server URL
        #    and DB location in separate config layers.
        # 2. Otherwise normalise the URL path component — accepts every
        #    sensible variant (single/double slash, drive letter, alias).
        env_override = os.environ.get("TINA4_DATABASE_FIREBIRD_PATH", "")
        if env_override:
            db_path = env_override
        else:
            db_path = _normalize_firebird_db_identifier(parsed.path)

        user, password = url_credentials(connection_string, username, password)
        user = user or "SYSDBA"
        password = password or "masterkey"
        # php #160: honour ?charset= in the URL and TINA4_DATABASE_CHARSET so a
        # legacy NONE database isn't force-connected as UTF8 (double-encoding).
        # Pop the kwarg first so it isn't also forwarded into the driver connect
        # via **extra below (which would raise a duplicate-keyword error).
        charset = _resolve_firebird_charset(connection_string, kwargs.pop("charset", None))

        # Cache for transparent reconnect — never logged, lives only in
        # adapter memory alongside the connection it owns.
        self._connect_params = {
            "host": host, "port": port, "db_path": db_path,
            "user": user, "password": password, "charset": charset,
            "extra": dict(kwargs),
        }
        self._open()

    def _open(self) -> None:
        """Open the underlying Firebird connection from cached params."""
        p = self._connect_params
        if p is None:
            raise RuntimeError("FirebirdAdapter._open called before connect()")

        def open_connection():
            if _driver_name == "firebird-driver":
                # Modern firebird-driver uses dsn format: host/port:path
                dsn = (f"{p['host']}/{p['port']}:{p['db_path']}" if p['port'] != 3050
                       else f"{p['host']}:{p['db_path']}")
                return _driver.connect(
                    dsn,
                    user=p["user"],
                    password=p["password"],
                    charset=p["charset"],
                    **p["extra"],
                )
            # Legacy fdb
            return _driver.connect(
                host=p["host"],
                port=p["port"],
                database=p["db_path"],
                user=p["user"],
                password=p["password"],
                charset=p["charset"],
                **p["extra"],
            )

        # Neither firebird-driver nor fdb exposes a connect timeout — the work
        # happens inside fbclient, a ctypes call into C that no Python socket
        # timeout can reach — so the bound has to be a watchdog around the
        # call. Measured in the Node sibling: a Firebird driver that never
        # called back sat for 16 minutes at 0.0% CPU. This covers the reconnect
        # path too, because _reconnect() comes back through here.
        with connect_deadline(p["host"], p["port"]) as timeout_seconds:
            self._conn = call_with_deadline(open_connection, timeout_seconds)

    @classmethod
    def _is_dead_connection(cls, exc: BaseException) -> bool:
        """Match dead-socket error messages from firebird-driver / fdb.
        Substring + case-insensitive so we catch both driver wording variants.
        """
        msg = str(exc).lower()
        return any(m in msg for m in cls._DEAD_CONN_MARKERS)

    def _reconnect(self) -> None:
        """Force-close any stale handle and reopen. Safe to call repeatedly;
        idempotent on a dead connection."""
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass  # connection already gone — nothing to clean up
        self._conn = None
        self._in_transaction = False
        self._open()

    def _safe_cursor_execute(self, cursor, sql: str, params: list | None):
        """Execute on a cursor with one transparent reconnect+retry on
        dead-connection errors. Skipped inside an explicit transaction —
        atomicity beats resilience there; the caller handles rollback.

        Returns the cursor (possibly a fresh one after reconnect) so the
        caller can fetch results from it.
        """
        try:
            cursor.execute(sql, params or [])
            return cursor
        except Exception as e:
            if not self._is_dead_connection(e) or self._in_transaction:
                raise
            self._reconnect()
            cursor = self._conn.cursor()
            cursor.execute(sql, params or [])
            return cursor

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def __del__(self):
        # Deterministic teardown when a caller (or a test) drops this adapter
        # without calling close(). Without it, firebird-driver's OWN Connection
        # finalizer later runs a rollback on a transaction whose handle is no
        # longer valid -- "invalid transaction handle (expecting explicit
        # transaction start)" -- which surfaces as a
        # PytestUnraisableExceptionWarning (and GC noise in an app). Resolve any
        # open transaction and detach HERE, so the driver's finalizer finds an
        # already-closed connection and has nothing left to roll back
        # (FB-DEL-CLOSE). __del__ can run during interpreter shutdown and on an
        # already-dead connection, so swallow everything.
        conn = getattr(self, "_conn", None)
        if conn is None:
            return
        try:
            if self._active_transaction() is not None:
                conn.rollback()
        except Exception:  # noqa: BLE001 - stale/dead handle; nothing to undo
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - best-effort detach during GC
            pass
        self._conn = None

    def execute(self, sql: str, params: list = None) -> DatabaseResult:
        sql = self._translate_sql(sql)

        # RETURNING runs natively first (Firebird 2.1+; the lab's Firebird 5
        # returns the rows), so an IDENTITY table - which has no GEN_<TABLE>_ID
        # generator for the emulation below to read - still gets its id back.
        # Only a server that rejects the clause falls back to strip-and-emulate.
        # A failed statement changes nothing in Firebird, so the write still
        # runs exactly once.
        returning_cols = None
        returning_match = re.search(r"\s+RETURNING\s+(.+)$", sql, re.IGNORECASE)
        cursor = self._conn.cursor()
        native_rows = None
        if returning_match:
            try:
                cursor = self._safe_cursor_execute(cursor, sql, params)
                native_rows = cursor.description is not None
            except Exception:  # noqa: BLE001 - an older server: emulate below
                cursor = self._conn.cursor()
        if native_rows is None:
            if returning_match:
                returning_cols = returning_match.group(1).strip()
                sql = sql[:returning_match.start()]
            cursor = self._safe_cursor_execute(cursor, sql, params)

        # Any statement that returns rows (SELECT, WITH ... SELECT, native
        # RETURNING, a selectable procedure) hands them back. Read them now,
        # before the commit below closes the cursor.
        returns_rows = cursor.description is not None
        rows_now = []
        if returns_rows:
            col_names = [FirebirdAdapter._column_name(d[0]) for d in cursor.description]
            rows_now = [self._decode_blobs(dict(zip(col_names, row))) for row in cursor.fetchall()]

        # Capture the write's affected-row count NOW. firebird-driver's rowcount
        # reflects the LAST statement executed on the cursor, so the generator
        # re-select below (another execute on this same cursor) would otherwise
        # clobber the INSERT/UPDATE/DELETE count (FB-AFFECTED-FAB).
        #
        # A DDL statement (CREATE/DROP/ALTER TABLE, etc.) has NO row count:
        # firebird-driver's `rowcount` probes `get_info(RECORDS)` on the cursor,
        # which the server answers with an error response for DDL, and the driver
        # raises `InterfaceError: Result code does not match request code`. Reading
        # rowcount unconditionally therefore blew up every DDL execute (create_table,
        # migrations, the live-Firebird test fixtures) -- FB-DDL-ROWCOUNT. Guard it:
        # DDL (and any statement without a countable result) yields 0 affected rows.
        try:
            _row_count = cursor.rowcount
            affected = _row_count if _row_count >= 0 else 0
        except Exception:  # noqa: BLE001 - no rowcount on DDL; it is not a write
            affected = 0

        records = rows_now
        if native_rows and not affected:
            # A native RETURNING statement reports no row count once its rows are
            # read; it returns one row per row it wrote, so that IS the count.
            affected = len(records)
        last_id = None
        if native_rows and records and sql.strip().upper().startswith("INSERT"):
            # Native RETURNING: the new key is in the returned row, under the
            # table's REAL primary key (FB-RETURNING-ID), not necessarily `id`.
            last_id = records[0].get("id")
            if last_id is None:
                pk = self._returning_pk(self._unquote_ident(self._extract_table(sql)))
                last_id = (records[0].get(pk) or records[0].get(pk.lower())) if pk else None

        if returning_cols:
            # Firebird 2.1+ supports RETURNING but we already stripped it.
            # Use a generator/sequence approach to find the last ID.
            sql_upper = sql.strip().upper()
            if sql_upper.startswith("INSERT"):
                # Unquote the table the facade quoted (`"FBC_THING"` -> FBC_THING)
                # so GEN_<TABLE>_ID and get_columns() see the real relation name;
                # the malformed `GEN_"FBC_THING"_ID` silently failed the emulation.
                table = self._unquote_ident(self._extract_table(sql))
                try:
                    # Try to get the last inserted row by querying the generator
                    gen_name = f"GEN_{table.upper()}_ID"
                    cursor.execute(f"SELECT GEN_ID({gen_name}, 0) FROM RDB$DATABASE")
                    row = cursor.fetchone()
                    if row:
                        last_id = row[0]
                        # Re-select the inserted row by the table's REAL primary
                        # key, never a hardcoded `id` (FB-RETURNING-ID). A table
                        # whose PK is not named `id` raised a Firebird 'Dynamic
                        # SQL Error' from `WHERE id = ?` -- the same defect+fix
                        # features 10/11 applied to mysql.py and mssql.py. A
                        # composite / key-less table degrades to the generator
                        # last-id with no re-select rather than a wrong one.
                        pk = self._returning_pk(table)
                        if pk:
                            cols = "*" if returning_cols.strip() == "*" else returning_cols
                            fetch_sql = (
                                f"SELECT {cols} FROM {self.quote_identifier(table)} "
                                f"WHERE {self.quote_identifier(pk)} = ?"
                            )
                            cursor.execute(fetch_sql, [last_id])
                            desc = cursor.description
                            row = cursor.fetchone()
                            if row and desc:
                                col_names = [FirebirdAdapter._column_name(d[0]) for d in desc]
                                records = [dict(zip(col_names, row))]
                except Exception:
                    pass

        if not self._in_transaction and self.autocommit:
            self._conn.commit()

        result = DatabaseResult(
            records=records,
            count=len(records),
            affected_rows=affected,
            last_id=last_id,
            sql=sql,
            adapter=self,
        )
        return result.with_rows() if (returns_rows or records) else result

    def fetch(self, sql: str, params: list = None,
              limit: int = 100, offset: int = 0) -> DatabaseResult:
        # v3.13.12: strip trailing `;` — Firebird wraps with COUNT(*)
        # and appends ROWS pagination; a trailing semicolon breaks both.
        sql = self._strip_trailing_semicolons(sql)
        sql = self._translate_sql(sql)
        cursor = self._conn.cursor()

        # #133: a write that returns rows (INSERT ... RETURNING) runs ONCE, as
        # written - never paginated and never COUNT-probed (a probe would
        # repeat the write). _total_from_page treats the un-paginated page as
        # the total below.
        is_write = self._is_write_statement(sql)

        # Apply Firebird pagination — ROWS start TO end.
        # v3.13.12: limit <= 0 means "no pagination" (fetch_all's
        # default — give me ALL rows).
        paginated = not (is_write or limit is None or limit <= 0)
        if not paginated:
            paginated_sql = sql
        else:
            start = offset + 1
            end = offset + limit
            paginated_sql = f"{sql} ROWS {start} TO {end}"
        cursor = self._safe_cursor_execute(cursor, paginated_sql, params)  # FAILS LOUD

        desc = cursor.description
        col_names = [FirebirdAdapter._column_name(d[0]) for d in desc] if desc else []
        rows = [self._decode_blobs(dict(zip(col_names, row))) for row in cursor.fetchall()]
        self._commit_fetched_write(sql)  # #133: INSERT ... RETURNING commits like execute()

        # ADR-0074: COUNT only when the page cannot prove the total. Best-effort
        # (0 on failure) and after the main query, so it never masks a real
        # failure there.
        total = self._total_from_page(len(rows), limit, offset, paginated)
        if total is None:
            try:
                probe = self._safe_cursor_execute(self._conn.cursor(), f"SELECT COUNT(*) FROM ({sql})", params)
                total = probe.fetchone()[0]
            except Exception:
                total = 0

        return DatabaseResult(records=rows, count=total, limit=limit, offset=offset, sql=sql, adapter=self)

    def fetch_one(self, sql: str, params: list = None) -> dict | None:
        sql = self._strip_trailing_semicolons(sql)
        sql = self._translate_sql(sql)
        cursor = self._conn.cursor()
        cursor = self._safe_cursor_execute(cursor, sql, params)
        desc = cursor.description
        row = cursor.fetchone()
        # #133: an INSERT ... RETURNING here returned its id and was never
        # committed - no other connection saw the row, and it was lost when the
        # connection closed.
        self._commit_fetched_write(sql)
        if row is None:
            return None
        col_names = [FirebirdAdapter._column_name(d[0]) for d in desc] if desc else []
        return self._decode_blobs(dict(zip(col_names, row)))

    @staticmethod
    def _column_name(raw: str) -> str:
        """Firebird's stored column name, folded back only when it was folded.

        Firebird's identifier folding is ASYMMETRIC. An unquoted `AS x` is
        stored UPPERCASE, so the driver hands back "X" where every other engine
        Tina4 supports gives "x" -- PostgreSQL folds to lower, and MySQL, SQLite
        and MSSQL preserve what you wrote. Portable code that reads row["x"]
        therefore breaks on Firebird alone.

        A QUOTED `AS "MyCol"` is stored exactly as written, and that case is
        deliberate: the caller asked for it. This used to lowercase
        unconditionally, so "MyCol" came back "mycol" and there was no way to
        get a mixed-case key at all -- the same asymmetric-folding trap that
        made table_exists() miss quoted tables.

        So: fold back only a name that carries no lowercase letter, which is
        the only thing unquoted folding can produce. A quoted ALL-CAPS name is
        genuinely indistinguishable from a folded one and is lowercased too;
        that ambiguity is Firebird's, not ours, and quoting an all-caps name is
        the one spelling this cannot round-trip.
        """
        name = raw.strip()
        return name.lower() if name == name.upper() else name

    @staticmethod
    def _decode_blobs(row: dict) -> dict:
        """Ensure Firebird BLOB columns are proper bytes, not memoryview."""
        for key, value in row.items():
            if isinstance(value, memoryview):
                row[key] = bytes(value)
        return row

    def start_transaction(self):
        # fdb starts transactions automatically on first operation
        self._in_transaction = True

    def _active_transaction(self):
        """The connection's transaction manager when one is genuinely OPEN.

        ``firebird-driver`` (the preferred driver) delegates ``Connection.commit()``
        and ``.rollback()`` to ``main_transaction``, whose internal handle is
        ``None`` until a statement opens a transaction -- so calling either with
        nothing open raises ``AttributeError: 'NoneType' object has no attribute
        'commit'`` out of the driver's own core. The legacy ``fdb`` driver started
        a transaction implicitly, which is why the unconditional call was safe
        when this adapter was written (see ``start_transaction`` below) and why
        the breakage only appears on a real Firebird server with the modern
        driver installed.

        Returns None when there is nothing to commit or roll back; returns the
        manager (or a truthy sentinel on legacy ``fdb``, which exposes no
        ``main_transaction``) when the call must go through.
        """
        connection = self._conn
        if connection is None:
            return None
        transaction = getattr(connection, "main_transaction", None)
        if transaction is None:
            return connection  # legacy fdb: no manager to inspect, call through
        try:
            return transaction if transaction.is_active() else None
        except Exception:  # noqa: BLE001 - a driver without is_active(); call through
            return transaction

    def commit(self):
        # A commit with no open transaction has nothing to do, so it is a no-op
        # rather than an error -- matching every other adapter here.
        if self._active_transaction() is not None:
            self._conn.commit()
        self._in_transaction = False

    def rollback(self):
        # Same as commit(): nothing open means nothing to undo.
        if self._active_transaction() is not None:
            self._conn.rollback()
        self._in_transaction = False

    def table_exists(self, name: str) -> bool:
        """Is this table present, under either spelling Firebird could have stored?

        Firebird's folding rule is ASYMMETRIC::

            CREATE TABLE foo     ->  stored as FOO   (unquoted folds to UPPER)
            CREATE TABLE "Foo"   ->  stored as Foo   (quoted keeps its case)

        So upper-casing is CORRECT for the unquoted case - the common one - and
        WRONG for a quoted mixed-case table, which is a real thing on Firebird.
        Dropping the upper-case would not fix that; it would invert which half is
        broken.

        ``table_exists("Foo")`` is genuinely AMBIGUOUS: the caller could mean the
        quoted ``Foo`` or the unquoted ``FOO``. Match EITHER, and report present
        when either exists. Do not "simplify" this back to one comparison - that
        is the bug it replaces, where a quoted mixed-case table was reported
        absent and a CREATE TABLE idempotency guard never fired.
        """
        row = self.fetch_one(
            "SELECT RDB$RELATION_NAME FROM RDB$RELATIONS "
            "WHERE RDB$SYSTEM_FLAG = 0 AND RDB$VIEW_BLR IS NULL "
            "AND (TRIM(RDB$RELATION_NAME) = ? OR TRIM(RDB$RELATION_NAME) = ?)",
            [name, name.upper()],
        )
        return row is not None

    def get_tables(self) -> list[str]:
        result = self.fetch(
            "SELECT RDB$RELATION_NAME FROM RDB$RELATIONS "
            "WHERE RDB$SYSTEM_FLAG = 0 AND RDB$VIEW_BLR IS NULL "
            "ORDER BY RDB$RELATION_NAME",
            limit=10000,
        )
        return [r["rdb$relation_name"].strip() for r in result.records]

    def quote_identifier(self, name: str) -> str:
        """Quote an identifier the way Firebird actually stores it: UPPERCASE.

        Firebird folds an UNQUOTED identifier to upper case, and treats a QUOTED
        one as case-sensitive. So `CREATE TABLE probe_t (...)` stores `PROBE_T`,
        and the base implementation's `"probe_t"` then matches nothing:

            INSERT INTO "probe_t" ...  ->  Table unknown - probe_t

        That broke insert/update/delete/truncate against every table created the
        conventional (unquoted) way -- verified against a live Firebird 5.0.4.

        A name the caller has ALREADY quoted is passed through untouched, which is
        the escape hatch for a genuinely case-sensitive lower-case table created
        as `CREATE TABLE "orders"`.
        """
        if not name:
            return name
        open_q, close_q = self.IDENTIFIER_QUOTE
        name = name.strip()
        if name.startswith(open_q) and name.endswith(close_q):
            return name
        if "." in name:
            return ".".join(self.quote_identifier(part) for part in name.split("."))
        # Leave expressions and wildcards alone, exactly like the base class.
        if not name.replace("_", "").replace("$", "").isalnum():
            return name
        return f"{open_q}{name.upper().replace(close_q, close_q * 2)}{close_q}"

    def get_columns(self, table: str) -> list[dict]:
        sql = (
            "SELECT RF.RDB$FIELD_NAME, F.RDB$FIELD_TYPE, RF.RDB$NULL_FLAG, "
            "RF.RDB$DEFAULT_SOURCE "
            "FROM RDB$RELATION_FIELDS RF "
            "JOIN RDB$FIELDS F ON RF.RDB$FIELD_SOURCE = F.RDB$FIELD_NAME "
            "WHERE RF.RDB$RELATION_NAME = ? "
            "ORDER BY RF.RDB$FIELD_POSITION"
        )
        result = self.fetch(sql, [table.upper()], limit=10000)

        # The primary key comes from the constraint catalogue. This used to be
        # hardcoded False for every column, so primary_key() always reported []
        # on Firebird -- which silently broke anything that introspects the key,
        # including the filterless-write guard that takes the PK out of `data`.
        # Each key column also carries its 1-based place in the declared key
        # (primary_key_position, ADR-0044 amendment), so PRIMARY KEY (b, a)
        # sorts b, a. RDB$FIELD_POSITION in an index segment counts from 0.
        pk_sql = (
            "SELECT SG.RDB$FIELD_NAME, SG.RDB$FIELD_POSITION FROM RDB$INDEX_SEGMENTS SG "
            "JOIN RDB$RELATION_CONSTRAINTS RC ON SG.RDB$INDEX_NAME = RC.RDB$INDEX_NAME "
            "WHERE RC.RDB$CONSTRAINT_TYPE = 'PRIMARY KEY' "
            "AND RC.RDB$RELATION_NAME = ?"
        )
        pk_positions: dict[str, int] = {}
        try:
            pk_rows = self.fetch(pk_sql, [table.upper()], limit=10000)
            for row in pk_rows.records:
                value = row.get("rdb$field_name")
                if value:
                    pk_positions[value.strip().upper()] = int(row["rdb$field_position"]) + 1
        except Exception:  # noqa: BLE001 - no PK is not an error
            pk_positions = {}
        # Map Firebird field type codes to names
        type_map = {
            7: "SMALLINT", 8: "INTEGER", 10: "FLOAT", 12: "DATE",
            13: "TIME", 14: "CHAR", 16: "BIGINT", 27: "DOUBLE PRECISION",
            35: "TIMESTAMP", 37: "VARCHAR", 261: "BLOB",
        }

        def _key(r: dict) -> str:
            return r["rdb$field_name"].strip().upper() if r["rdb$field_name"] else ""

        return [
            {
                "name": r["rdb$field_name"].strip() if r["rdb$field_name"] else "",
                "type": type_map.get(r.get("rdb$field_type"), str(r.get("rdb$field_type", ""))),
                "nullable": r.get("rdb$null_flag") is None,
                "default": r.get("rdb$default_source"),
                "primary_key": _key(r) in pk_positions,
                "primary_key_position": pk_positions.get(_key(r)),
            }
            for r in result.records
        ]

    def get_database_type(self) -> str:
        return "firebird"

    @staticmethod
    def _unquote_ident(token: str) -> str:
        """Strip surrounding double-quotes (unescaping doubled ones) from a table
        token the facade quoted, so it can be re-introspected + re-quoted. The
        facade builds ``INSERT INTO "FBC_THING" ...``; this yields ``FBC_THING``
        so ``GEN_FBC_THING_ID`` and ``get_columns("FBC_THING")`` resolve."""
        token = (token or "").strip()
        if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
            return token[1:-1].replace('""', '"')
        return token

    # -- SQL Translation -----------------------------------------------

    def _translate_sql(self, sql: str) -> str:
        """Translate portable SQL to Firebird dialect.

        Firebird uses ? placeholders, ROWS...TO instead of LIMIT/OFFSET,
        || for concat (native), no ILIKE, no boolean type, and generators
        instead of AUTOINCREMENT.
        """
        sql = SQLTranslator.limit_to_rows(sql)
        sql = SQLTranslator.ilike_to_like(sql)
        sql = SQLTranslator.boolean_to_int(sql)
        sql = SQLTranslator.auto_increment_syntax(sql, "firebird")
        sql = SQLTranslator.ddl_types(sql, "firebird")
        return sql

    def _supports_returning(self) -> bool:
        # Firebird 2.1+ supports it, but we emulate for consistency
        return False
