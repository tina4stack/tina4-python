# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 PostgreSQL Driver — Uses psycopg2 (optional).
"""
PostgreSQL adapter using psycopg2.

    db = Database("postgresql://user:pass@localhost:5432/mydb")
    db = Database("postgres://user:pass@localhost:5432/mydb")

Requires: pip install psycopg2-binary
"""
import re
from tina4_python.database.database_url import parse_url, url_credentials
from tina4_python.database.adapter import (
    DatabaseAdapter, DatabaseResult, SQLTranslator, SqlCrudMixin,
    connect_deadline, driver_connect_timeout_seconds,
)


class PostgreSQLAdapter(SqlCrudMixin, DatabaseAdapter):
    """PostgreSQL database driver using psycopg2."""

    # PostgreSQL is the only engine wanting RETURNING on an INSERT; that plus
    # the marker is the whole of what its CRUD used to justify overriding.
    PARAM_MARKER = "%s"
    INSERT_RETURNING = " RETURNING *"

    def __init__(self):
        super().__init__()
        self._conn = None
        self._connect_args = None
        self._in_transaction: bool = False
        self.last_error: str | None = None

    @staticmethod
    def _safe_execute(cursor, sql: str, params=None):
        """Wrapper for ``cursor.execute`` that side-steps psycopg2's
        always-on ``%`` substitution when no params are needed.

        Issue #40: psycopg2 interprets ``%`` characters in the SQL
        as parameter placeholders WHENEVER the ``params`` argument is
        supplied — even an empty list ``[]``. So a migration body
        containing ``RAISE EXCEPTION 'thing % conflicts with %', a, b``
        (perfectly valid PL/pgSQL) blows up with the misleading
        ``list index out of range`` because psycopg2 thinks ``%`` is a
        placeholder and there are no values to substitute.

        Pass ``None`` (or omit the second arg) and psycopg2 skips the
        substitution pass entirely — literal ``%`` flows through
        untouched. So we route empty/None params through that path.

        Kept static for direct unit-test access (a number of
        regression tests in test_postgres_percent_substitution.py call
        it with a fake cursor). For the error-aware variant that adds
        logging + auto-rollback (issue #46), use the instance method
        :meth:`_exec_with_handling`.
        """
        if params:
            # #138: with parameters psycopg reads every % as a placeholder, so a
            # literal % (LIKE 'a%', a PL/pgSQL message) is doubled first.
            cursor.execute(SQLTranslator.escape_literal_percent(sql), params)
        else:
            cursor.execute(sql)

    def _heal_aborted_txn(self):
        """Issue #46 follow-on (v3.13.8): pre-flight rollback if the
        connection arrived in an aborted-transaction state.

        v3.13.6 added auto-rollback inside :meth:`_on_query_error` — that
        clears the abort *on* a failure the wrapper catches. But the
        connection can still arrive poisoned from elsewhere:

        - A boot-time query that failed before request handling started
          (migration probe, ORM ``information_schema`` lookup, etc.)
        - A failure inside an explicit transaction where the user owned
          the rollback but never issued one
        - A direct ``cursor.execute`` call in another adapter method
          (e.g. the ``SELECT lastval()`` SAVEPOINT probe) that managed to
          leave the txn dirty

        In all those cases the *next* query — even one routed through
        our wrapper — hits ``InFailedSqlTransaction`` immediately, and
        the cascade message buries whatever the original cause was.

        Healing fix: before executing, ask psycopg2 whether the
        connection is in ``TRANSACTION_STATUS_INERROR`` and rollback if
        so. Only when NOT inside an explicit transaction — explicit txns
        stay under the caller's control.

        Reported by Schalk (24rent) against v3.13.7.
        """
        if self._in_transaction or self._conn is None:
            return
        try:
            import psycopg2.extensions as _ext
            status = self._conn.info.transaction_status
        except Exception:
            return
        if status != _ext.TRANSACTION_STATUS_INERROR:
            return
        try:
            self._conn.rollback()
        except Exception:
            # If even the heal-rollback fails, fall through — the next
            # cursor.execute will raise with the real psycopg2 error and
            # _on_query_error will pick it up. Better than masking.
            return
        try:
            from tina4_python.debug import Log
            Log.warning(
                "PostgreSQL connection arrived in aborted-transaction "
                "state — issued pre-flight ROLLBACK so the next query "
                "starts clean. Look back in the log for the original "
                "PostgreSQL query failed entry."
            )
        except Exception:
            pass

    def _exec_with_handling(self, cursor, sql: str, params=None):
        """Run a query through :meth:`_safe_execute` and surface failures.

        Issue #46: psycopg2 keeps the connection in an
        ``InFailedSqlTransaction`` state after any failed query — every
        subsequent statement returns the cascade message ``current
        transaction is aborted, commands ignored until end of transaction
        block``, *far* from the actual cause. Without framework-side
        logging, the original SQL + error never reach the user.

        This method:

        0. (v3.13.8) Pre-flight heal — if the connection arrived in an
           aborted-transaction state from anywhere outside this wrapper,
           rollback first so this query starts on a clean txn.
        1. Logs failures via ``Log.error`` with SQL+params context
        2. Stores them on ``self.last_error``
        3. Auto-rollbacks on failure when NOT inside an explicit
           transaction (so the next caller gets a clean connection)
        4. Re-raises so callers still see the failure

        Inside an explicit transaction we do NOT auto-rollback — the
        user owns that transaction (could be running a SAVEPOINT/retry
        pattern). We still log + store ``last_error`` so they can
        diagnose, and the heal step also defers to explicit txns.
        """
        self._heal_aborted_txn()
        nothing_pending = self._nothing_pending()
        try:
            self._safe_execute(cursor, sql, params)
            return cursor
        except Exception as e:
            if self._in_transaction or not self._connection_is_dead():
                self._on_query_error(e, sql, params)
                raise
            self._reconnect()
            if not nothing_pending:
                # Uncommitted work went down with the old connection, so the
                # statement is not retried on its own; the caller sees the error.
                self._on_query_error(e, sql, params)
                raise
            if not self._reconnect_retry_enabled():
                # TINA4_DB_RECONNECT_RETRY=false (ADR-0110): the link is healed
                # but the statement is not re-run, so an app whose session
                # state went down with the old connection hears about it.
                self._on_query_error(e, sql, params)
                raise
            self._log_reconnect_retry(e, sql)
        cursor = self._conn.cursor(cursor_factory=type(cursor))
        try:
            self._safe_execute(cursor, sql, params)
        except Exception as e:
            self._on_query_error(e, sql, params)
            raise
        return cursor

    def _connection_is_dead(self) -> bool:
        """True when psycopg2 has marked the link closed under us (the server
        dropped it, or the socket was reset). An adapter the caller closed
        itself has ``_conn = None`` and is not "dead" - it stays closed.
        """
        return self._conn is not None and self._conn.closed != 0

    def _nothing_pending(self) -> bool:
        """True when the connection holds no uncommitted work, so a statement
        that fails because the link died can be run again on a new one."""
        try:
            import psycopg2.extensions as _ext
            return self._conn.info.transaction_status == _ext.TRANSACTION_STATUS_IDLE
        except Exception:
            return False

    def _reconnect(self):
        """Replace a dropped connection with a new one, opened from the
        arguments the original :meth:`connect` received. Session state set with
        ``SET`` after connecting does not carry over; connect ``options`` do,
        and so does anything a pool connect hook sets: the hooks run again on
        the new connection before any statement does (ADR-0110, #337).
        """
        try:
            self._conn.close()
        except Exception:
            pass
        connection_string, username, password, kwargs = self._connect_args
        self.connect(connection_string, username, password, **kwargs)
        try:
            from tina4_python.debug import Log
            Log.warning("PostgreSQL connection was closed by the server - reconnected.")
        except Exception:
            pass
        self._replay_connect_hooks()

    def _ensure_connection(self):
        """Rebuild a server-dropped connection BEFORE a cursor is opened on it.

        #236 recovers a link that dies DURING a statement, but execute()/fetch()
        build the cursor first, and ``self._conn.cursor()`` raises
        ``InterfaceError: connection already closed`` on an already-closed link,
        before the reconnect path can run. That is the state a FAILED reconnect
        leaves behind - a failover where ``_reconnect`` closed the old link and
        the replacement connect could not reach the new primary - after which
        every later statement wedged there until the process restarted (#242).
        Healing here, when the link is dead and no explicit transaction owns it,
        lets a later statement recover once the server returns. A reconnect that
        fails again propagates, but leaves the link dead, so the NEXT statement
        retries rather than giving up for good.
        """
        if not self._in_transaction and self._connection_is_dead():
            self._reconnect()

    def _log_reconnect_retry(self, exc: Exception, sql: str):
        try:
            from tina4_python.debug import Log
            preview = sql.strip().splitlines()[0][:200] if sql else "<no sql>"
            Log.warning(
                f"PostgreSQL statement hit a dropped connection "
                f"({exc.__class__.__name__}: {str(exc).strip()}) - retrying once "
                f"on the new connection.",
                sql=preview,
            )
        except Exception:
            pass

    def _on_query_error(self, exc: Exception, sql: str, params=None):
        """Handle a failed query: log, store, auto-rollback if implicit.

        v3.13.11 (issue #49 Gap 1): inside an explicit transaction the
        auto-rollback step defers to the user — they may be running a
        SAVEPOINT/retry pattern. The visibility half stays: the original
        cause is still logged via ``Log.error``, and an additional
        ``Log.warning`` makes the context explicit so a tail-the-log
        operator can spot the upstream cause that's about to be buried
        by a downstream ``InFailedSqlTransaction`` cascade.
        """
        # Lazy import — avoid circular import at module load and let the
        # framework boot without Log if something exotic is happening.
        try:
            from tina4_python.debug import Log
            preview = sql.strip().splitlines()[0][:200] if sql else "<no sql>"
            Log.error(
                f"PostgreSQL query failed: {exc.__class__.__name__}: {exc}",
                sql=preview,
                params=params,
            )
            # v3.13.11: extra in-txn marker so the original cause is
            # easy to spot above the cascade line.
            if self._in_transaction:
                Log.warning(
                    "Above failure occurred inside an explicit transaction — "
                    "auto-rollback skipped (caller owns the transaction). "
                    "Subsequent queries on this connection will cascade with "
                    "'current transaction is aborted' until rollback() is called."
                )
        except Exception:
            pass

        self.last_error = str(exc)

        # If the query failed *outside* an explicit transaction block,
        # rollback the implicit one so the connection becomes usable
        # again. Without this, every subsequent query on this connection
        # cascades into ``InFailedSqlTransaction`` until something else
        # calls rollback. With it, the next caller sees a clean conn
        # and the actual error from this call propagates as the cause.
        if not self._in_transaction and self._conn is not None:
            try:
                self._conn.rollback()
            except Exception:
                # Don't mask the original error if rollback itself fails.
                pass

    def _log_silent_probe_failure(self, exc: Exception, sql: str, params=None):
        """v3.13.11 (issue #49 Gap 1): log a probe-query failure as a
        warning WITHOUT touching ``last_error`` or rolling back.

        Used by the COUNT probe in :meth:`fetch` which is best-effort —
        it's allowed to fail without surfacing to the caller — but inside
        an explicit transaction the connection is now poisoned, the
        paginated query that follows will cascade, and the real cause
        used to be lost entirely. This logs it so an operator scrolling
        back through the log can spot the upstream cause.
        """
        try:
            from tina4_python.debug import Log
            preview = sql.strip().splitlines()[0][:200] if sql else "<no sql>"
            Log.warning(
                f"PostgreSQL probe query failed (original cause, before "
                f"any cascade): {exc.__class__.__name__}: {exc}",
                sql=preview,
                params=params,
            )
        except Exception:
            pass

    def _end_read_txn(self):
        """v3.13.15 (issue #51): close the implicit transaction a read
        opens, so the connection doesn't leak as ``idle in transaction``.

        psycopg2 runs with ``autocommit = False`` (the framework's safe
        default — writes must be committed explicitly). A bare ``SELECT``
        therefore opens a transaction too, and with nothing to commit it
        sits ``idle in transaction`` for the life of the connection,
        holding a pool slot and any locks it touched. Short-lived boot
        connections (the migration runner's ``MAX(batch)`` lookup) leak
        one each, eventually exhausting ``max_connections`` — at which
        point module autodiscovery fails mid-boot and every route 404s
        while ``/health-check`` still passes ("ready but broken").

        A read has nothing to persist, so a ROLLBACK is the safe close.
        Inside an explicit ``start_transaction()`` the caller owns the
        transaction, so we defer (mirrors the heal / error-path guards).
        Writes go through :meth:`execute`, which is deliberately left
        untouched — with autocommit off they must be committed explicitly,
        so auto-closing them here would silently drop data.
        """
        if self._in_transaction or self._conn is None:
            return
        try:
            self._conn.rollback()
        except Exception:
            # Never let bookkeeping mask the rows we already fetched.
            pass

    def _end_fetch_txn(self, sql: str):
        """Issue #133: close the implicit transaction fetch()/fetch_one() opened.

        A read ends in the #51 ROLLBACK. A write that returns rows
        (``INSERT/UPDATE/DELETE ... RETURNING``, a data-modifying CTE) goes
        through fetch_one() naturally - the caller wants the new id - and that
        rollback silently discarded the row after handing its id out. A write is
        committed on exactly execute()'s gate instead: outside an explicit
        transaction and with autocommit on. With autocommit off it stays open
        for the caller's commit(), again exactly like execute().
        """
        if not self._is_write_statement(sql):
            self._end_read_txn()
            return
        self._commit_fetched_write(sql)

    def connect(self, connection_string: str, username: str = "", password: str = "", **kwargs):
        """Connect to PostgreSQL.

        Connection string: postgresql://user:pass@host:port/dbname
        Credentials priority: URL > username/password params > adapter defaults.
        """
        try:
            import psycopg2
            import psycopg2.extras
        except ImportError:
            raise ImportError(
                "psycopg2 is required for PostgreSQL connections. Install one of:\n"
                "    uv add tina4-python[postgres]   # extra for projects using uv\n"
                "    pip install psycopg2-binary    # bare driver\n"
                "    uv add tina4-python[all-db]    # all five database drivers"
            )

        self._connect_args = (connection_string, username, password, dict(kwargs))
        # The shared rule (GHSA-h2mr-m3v3-cq8c): urlparse misread a password
        # holding `/ ? #` as host:port and its error quoted the password.
        parsed = parse_url(connection_string, "Database")

        # Percent-DECODED (parse_url decodes; urlparse left userinfo escaped).

        _url_user, _url_pass = url_credentials(connection_string, username, password)
        host = parsed.hostname or "localhost"
        port = parsed.port or 5432

        # libpq's own connect_timeout — it covers the whole connection
        # sequence (TCP, TLS, authentication), not just the socket connect,
        # and aborts inside the driver so no thread or socket is left behind.
        # An explicit connect_timeout in kwargs is the caller overriding us.
        with connect_deadline(host, port) as timeout_seconds:
            timeout_option = driver_connect_timeout_seconds(timeout_seconds)
            if timeout_option is not None and "connect_timeout" not in kwargs:
                kwargs["connect_timeout"] = timeout_option
            self._conn = psycopg2.connect(
                host=host,
                port=port,
                user=_url_user,
                password=_url_pass,
                dbname=parsed.path.lstrip("/") if parsed.path else "",
                **kwargs,
            )
        # Use RealDictCursor for dict-style rows
        self._conn.autocommit = False

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def execute(self, sql: str, params: list = None) -> DatabaseResult:
        import psycopg2.extras

        sql = self._translate_sql(sql, bool(params))

        # Handle RETURNING clause natively
        has_returning = bool(
            re.search(r"\bRETURNING\b", sql, re.IGNORECASE)
        )

        self._ensure_connection()
        cursor = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cursor = self._exec_with_handling(cursor, sql, params)

        # Capture rowcount NOW, before the lastval()/SAVEPOINT probes below run
        # their own cursor.execute() calls and overwrite cursor.rowcount. A
        # no-RETURNING INSERT was reporting affected_rows=0 because those probe
        # statements clobbered the INSERT's rowcount before it was read at the end.
        affected = cursor.rowcount if cursor.rowcount >= 0 else 0

        records = []
        last_id = None

        # Any statement that returns rows hands them back - a SELECT and a
        # WITH ... SELECT too, not only RETURNING (execute() of a SELECT used to
        # come back EMPTY). Read them before the lastval() probe below reuses
        # the cursor.
        returns_rows = cursor.description is not None
        if returns_rows:
            records = [self._decode_blobs(dict(row)) for row in cursor.fetchall()]
            if has_returning and records and "id" in records[0]:
                last_id = records[0]["id"]

        # A key column not named "id" (``person_id SERIAL``) is invisible to the
        # RETURNING read above, so fall through to the lastval() probe for it.
        if not has_returning or (records and "id" not in records[0]):
            # Try to get last inserted ID for INSERT statements.
            #
            # Issue #38: ``SELECT lastval()`` raises on tables with no sequence
            # (UUID, ULID, hash PKs etc.). The exception itself isn't fatal,
            # but psycopg2 marks the whole transaction as aborted, so every
            # subsequent statement on this connection fails with
            # ``InFailedSqlTransaction`` — far away from the real cause and
            # with ``last_error`` still ``None``.
            #
            # Fix: wrap the probe in a SAVEPOINT. If ``lastval()`` raises, we
            # ROLLBACK TO SAVEPOINT and the outer transaction stays usable;
            # ``last_id`` just stays ``None`` (same as before for non-INSERT
            # statements). On success we RELEASE SAVEPOINT.
            sql_upper = sql.strip().upper()
            if sql_upper.startswith("INSERT"):
                cursor.execute("SAVEPOINT _t4_lastval_probe")
                try:
                    cursor.execute("SELECT lastval()")
                    row = cursor.fetchone()
                    if row:
                        last_id = list(row.values())[0]
                    cursor.execute("RELEASE SAVEPOINT _t4_lastval_probe")
                except Exception:
                    cursor.execute("ROLLBACK TO SAVEPOINT _t4_lastval_probe")
                # lastval() is session-wide: on a table with no sequence it is a
                # value from some EARLIER insert. Only trust it when the row this
                # INSERT returned actually holds it.
                if records and last_id not in records[0].values():
                    last_id = None

        # NOTE: affected_rows was captured right after the main statement above,
        # before the lastval()/SAVEPOINT probes ran their own cursor.execute()
        # calls (which reset cursor.rowcount). Do not recompute it from
        # cursor.rowcount here or a no-RETURNING INSERT reports 0.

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
        return result.with_rows() if returns_rows else result

    def fetch(self, sql: str, params: list = None,
              limit: int = 100, offset: int = 0) -> DatabaseResult:
        # v3.13.12: strip trailing `;` before the framework wraps with
        # COUNT(*) and appends LIMIT/OFFSET — otherwise a user-supplied
        # `"SELECT * FROM users;"` produces invalid wrapped SQL.
        sql = self._strip_trailing_semicolons(sql)
        sql = self._translate_sql(sql, bool(params))

        # v3.13.8: heal first so the COUNT probe below doesn't open on a
        # poisoned connection — the probe uses raw _safe_execute (it's
        # allowed to fail without polluting last_error) so it bypasses
        # _exec_with_handling's heal step.
        self._heal_aborted_txn()

        # A PLAIN cursor (tuples), not RealDictCursor. RealDictCursor builds a
        # RealDictRow per row (an OrderedDict subclass -- a full dict allocation
        # with per-row column-name binding) which the old code then COPIED again
        # via dict(row): two dict allocations per row. Reading tuples and building
        # each dict once from the cached column names avoids both. Measured on
        # real PostgreSQL 16.14, a 5,000-row x 6-col fetch: 14.27ms -> 6.27ms
        # (2.28x), byte-identical output incl. native types (int/bool/Decimal/None)
        # -- cursor_factory only chooses the row CONTAINER, never value coercion,
        # so psycopg2's type adaptation is unchanged.
        self._ensure_connection()
        cursor = self._conn.cursor()

        # #133: a write that returns rows (INSERT ... RETURNING) can be
        # neither COUNT-probed nor paginated - PostgreSQL rejects both, and a
        # probe that ran would perform the write twice. It runs once, as
        # written; _total_from_page treats the un-paginated page as the total.
        is_write = self._is_write_statement(sql)

        # Apply pagination — the real query, so use the error-handling
        # wrapper. v3.13.12: limit <= 0 means "no pagination" (fetch_all's
        # default — give me ALL rows, not a silent first-100 slice).
        # _has_trailing_limit: only SQLite deduped before, so SQL that already
        # carried its own LIMIT became `... LIMIT 3 LIMIT %s OFFSET %s` here --
        # a syntax error MEASURED on a live PostgreSQL. It worked on sqlite and
        # crashed on the server, which is the swap ADR-0024 exists to protect.
        paginated = not (is_write or limit is None or limit <= 0 or self._has_trailing_limit(sql))
        paginated_sql, paginated_params = self._paginate_sql(sql, params, limit, offset, paginated)
        cursor = self._exec_with_handling(cursor, paginated_sql, paginated_params)
        columns = [d[0] for d in cursor.description] if cursor.description else []
        indexes = range(len(columns))
        rows = [
            self._decode_blobs({columns[i]: row[i] for i in indexes})
            for row in cursor.fetchall()
        ]

        # ADR-0074: the COUNT probe runs only when the page cannot prove the
        # total (it used to run the statement a second time on every fetch).
        # For a write (is_write -> not paginated) the page IS the total, so no
        # probe runs (#133: a probe would repeat the write).
        total = self._total_from_page(len(rows), limit, offset, paginated)
        if total is None:
            total = self._count_probe(cursor, sql, params)

        # v3.13.15 (#51): rows are materialised above — close the implicit
        # transaction so the connection doesn't sit idle-in-transaction; a
        # write is committed rather than rolled back (#133).
        self._end_fetch_txn(sql)

        return DatabaseResult(records=rows, count=total, limit=limit, offset=offset, sql=sql, adapter=self)

    def _count_probe(self, cursor, sql: str, params) -> int:
        """Best-effort COUNT(*) of ``sql``; 0 on failure, never tainting last_error.

        Inside an explicit transaction the probe runs under a SAVEPOINT, so a
        failed probe cannot leave the caller's transaction aborted after its
        rows were already returned. Outside one, a failure is rolled back so
        the connection is clean for the next statement.
        """
        count_sql = f"SELECT COUNT(*) AS cnt FROM ({sql}) AS _count_subquery"
        guarded = self._in_transaction
        try:
            if guarded:
                cursor.execute("SAVEPOINT _t4_count_probe")
            self._safe_execute(cursor, count_sql, params)
            total = cursor.fetchone()[0]
            if guarded:
                cursor.execute("RELEASE SAVEPOINT _t4_count_probe")
            return total
        except Exception as e:
            # v3.13.11 (issue #49 Gap 1): log the probe failure as a warning so
            # the original cause appears in the log even though it is swallowed.
            self._log_silent_probe_failure(e, count_sql, params)
            try:
                if guarded:
                    cursor.execute("ROLLBACK TO SAVEPOINT _t4_count_probe")
                elif self._conn is not None:
                    self._conn.rollback()
            except Exception:
                pass
            return 0

    def fetch_one(self, sql: str, params: list = None) -> dict | None:
        import psycopg2.extras

        # v3.13.12: see fetch() — trailing semicolons break the wrappers.
        sql = self._strip_trailing_semicolons(sql)
        sql = self._translate_sql(sql, bool(params))
        self._ensure_connection()
        cursor = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cursor = self._exec_with_handling(cursor, sql, params)
        row = cursor.fetchone()
        result = self._decode_blobs(dict(row)) if row else None
        # v3.13.15 (#51): close the implicit transaction so the connection
        # doesn't sit 'idle in transaction' (psycopg2 autocommit is off). This
        # is the path the migration runner's MAX(batch) lookup leaked through.
        # A write (INSERT ... RETURNING id) is committed, not rolled back (#133).
        self._end_fetch_txn(sql)
        return result

    @staticmethod
    def _decode_blobs(row: dict) -> dict:
        """Ensure binary columns (bytea) are proper bytes, not memoryview."""
        for key, value in row.items():
            if isinstance(value, memoryview):
                row[key] = bytes(value)
        return row

    def start_transaction(self):
        # psycopg2 starts transactions automatically, but we track state
        self._in_transaction = True

    def commit(self):
        if self._conn:
            self._conn.commit()
        self._in_transaction = False

    def rollback(self):
        if self._conn:
            self._conn.rollback()
        self._in_transaction = False

    def table_exists(self, name: str) -> bool:
        # v3.13.x (#48): support schema-qualified names ("schema.table") and the
        # connection search_path. to_regclass() resolves a (possibly qualified)
        # relation name to its OID using the SAME rules Postgres applies to a
        # FROM clause, returning NULL when absent. Pre-fix this hardcoded
        # schemaname='public' AND matched the whole dotted string as a flat
        # tablename, so a table in a non-public schema was invisible —
        # table_exists() always returned False, so create_table()/migrations
        # misfired and ORM introspection saw nothing.
        row = self.fetch_one("SELECT to_regclass(%s) AS oid", [name])
        return bool(row and row.get("oid") is not None)

    def get_tables(self) -> list[str]:
        # v3.13.x (#48): list tables from every user schema, not just public.
        # public tables stay bare ("users"); tables in other schemas are
        # returned schema-qualified ("gift_cards.gift_card") so the names round
        # -trip back through table_exists()/get_columns().
        result = self.fetch(
            """
            SELECT schemaname, tablename FROM pg_tables
            WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY schemaname, tablename
            """,
            limit=10000,
        )
        return [
            r["tablename"] if r["schemaname"] == "public"
            else f"{r['schemaname']}.{r['tablename']}"
            for r in result.records
        ]

    def get_columns(self, table: str) -> list[dict]:
        # v3.13.x (#48): honour a schema-qualified name; default to public.
        schema, tbl = self._split_schema(table)
        schema = schema or "public"
        sql = """
            SELECT c.column_name, c.data_type, c.is_nullable, c.column_default,
                   CASE WHEN pk.column_name IS NOT NULL THEN true ELSE false END AS is_primary
            FROM information_schema.columns c
            LEFT JOIN (
                SELECT ku.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage ku
                  ON tc.constraint_name = ku.constraint_name
                WHERE tc.table_name = %s AND tc.table_schema = %s AND tc.constraint_type = 'PRIMARY KEY'
            ) pk ON c.column_name = pk.column_name
            WHERE c.table_name = %s AND c.table_schema = %s
            ORDER BY c.ordinal_position
        """
        result = self.fetch(sql, [tbl, schema, tbl, schema], limit=10000)
        return [
            {
                "name": r["column_name"],
                "type": r["data_type"],
                "nullable": r["is_nullable"] == "YES",
                "default": r["column_default"],
                "primary_key": r["is_primary"],
            }
            for r in result.records
        ]

    def get_database_type(self) -> str:
        return "postgresql"

    # -- SQL Translation -----------------------------------------------

    def _translate_sql(self, sql: str, rewrite_placeholders: bool = True) -> str:
        """Translate portable SQL to PostgreSQL dialect.

        PostgreSQL uses %s placeholders, supports ILIKE natively,
        || for concat, RETURNING, and LIMIT/OFFSET. ``rewrite_placeholders`` is
        False when the caller passed no parameters.
        """
        # tina4: SQL with NO parameters is sent exactly as written - no ? rewrite
        # (and, on PostgreSQL, no % doubling), so the jsonb operators ?, ?| and ?&
        # work in a parameterless query. With parameters every ? in code is a
        # placeholder: use jsonb_exists(), jsonb_exists_any() or
        # jsonb_exists_all() instead of ?, ?| or ?&.
        if rewrite_placeholders:
            sql = SQLTranslator.placeholder_style(sql, "%s")
        sql = SQLTranslator.auto_increment_syntax(sql, "postgresql")
        # v3.13.16: do NOT run boolean_to_int on PostgreSQL — PG has a native
        # BOOLEAN type, so TRUE/FALSE are valid literals and 1/0 are NOT
        # interchangeable with them. Converting (e.g. `DEFAULT FALSE` -> `DEFAULT 0`,
        # or `WHERE active = TRUE` -> `= 1`) raises "column is of type boolean but
        # expression is of type integer" / "operator does not exist: boolean = integer".
        # boolean_to_int stays for INTEGER/BIT-backed engines (SQLite, Firebird, MSSQL).
        return sql

    def _supports_returning(self) -> bool:
        return True
