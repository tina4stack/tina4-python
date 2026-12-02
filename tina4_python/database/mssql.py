# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 MSSQL Driver — Uses pymssql (optional).
"""
Microsoft SQL Server adapter using pymssql.

    db = Database("mssql://user:pass@localhost:1433/mydb")

Requires: pip install pymssql
"""
import re
from tina4_python.database.database_url import (
    DatabaseUrlError, check_options, parse_url, url_credentials, url_options,
)
from tina4_python.database.adapter import (
    DatabaseAdapter, DatabaseResult, SQLTranslator, SqlCrudMixin,
    call_with_deadline, connect_deadline, driver_connect_timeout_seconds,
)


class MSSQLAdapter(SqlCrudMixin, DatabaseAdapter):

    # The marker is the whole of what MSSQL's CRUD used to justify overriding.
    PARAM_MARKER = "%s"
    #: SQL Server uses bracketed identifiers.
    IDENTIFIER_QUOTE = ("[", "]")

    """Microsoft SQL Server database driver using pymssql."""

    def __init__(self):
        super().__init__()
        self._conn = None
        self._in_transaction: bool = False

    def connect(self, connection_string: str, username: str = "", password: str = "", **kwargs):
        """Connect to MSSQL.

        Connection string: mssql://user:pass@host:port/dbname
        Credentials priority: URL > username/password params > adapter defaults.

        URL options (ADR-0109): ``encrypt`` and ``trustServerCertificate``,
        ``true`` or ``false``. pymssql is a FreeTDS driver and cannot require
        TLS per connection - measured, ``encryption="require"`` connected
        UNENCRYPTED to SQL Server 2022 - so ``encrypt=true`` is refused rather
        than ignored. ``encrypt=false`` maps to ``encryption="off"``, and
        ``trustServerCertificate`` is accepted because FreeTDS does not verify
        the certificate anyway. Any other key is refused before connecting.
        """
        url_option = check_options("mssql", url_options(connection_string), {
            "encrypt": ("true", "false"),
            "trustServerCertificate": ("true", "false"),
        })
        if url_option.get("encrypt") == "true":
            raise DatabaseUrlError(
                "DatabaseUrl: option 'encrypt=true' is not supported by the pymssql driver: "
                "it cannot require TLS per connection")
        if url_option.get("encrypt") == "false":
            kwargs.setdefault("encryption", "off")
        try:
            import pymssql
        except ImportError:
            raise ImportError(
                "pymssql is required for MSSQL connections. Install one of:\n"
                "    uv add tina4-python[mssql]    # extra for projects using uv\n"
                "    pip install pymssql           # bare driver\n"
                "    uv add tina4-python[all-db]   # all five database drivers"
            )

        # The shared rule (GHSA-h2mr-m3v3-cq8c): urlparse misread a password
        # holding `/ ? #` as host:port and its error quoted the password.
        parsed = parse_url(connection_string, "Database")

        # Percent-DECODED (parse_url decodes; urlparse left userinfo escaped).

        _url_user, _url_pass = url_credentials(connection_string, username, password)
        host = parsed.hostname or "localhost"
        port = parsed.port or 1433

        # pymssql's login_timeout is NOT sufficient on its own. MEASURED against
        # a server that accepts the TCP connection and then never replies
        # (Ubuntu 24.04, pymssql 2.3.13): login_timeout=2, timeout=2, and both
        # together ALL failed to return — killed at 25s. FreeTDS applies
        # login_timeout to establishing the connection, and a black-holed peer
        # gets past that and then wedges waiting for the login response.
        #
        # So both mechanisms are used: login_timeout still tightens the driver's
        # own 60s default and lets it abort cleanly when it can, and the
        # watchdog is what actually guarantees the bound.
        with connect_deadline(host, port) as timeout_seconds:
            timeout_option = driver_connect_timeout_seconds(timeout_seconds)
            if timeout_option is not None and "login_timeout" not in kwargs:
                kwargs["login_timeout"] = timeout_option
            self._conn = call_with_deadline(
                lambda: pymssql.connect(
                    server=host,
                    port=str(port),
                    user=_url_user,
                    password=_url_pass,
                    database=parsed.path.lstrip("/") if parsed.path else "",
                    autocommit=False,
                    **kwargs,
                ),
                timeout_seconds,
            )

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def execute(self, sql: str, params: list = None) -> DatabaseResult:
        sql = self._translate_sql(sql, bool(params))

        # MSSQL does not support RETURNING — strip and emulate
        returning_cols = None
        returning_match = re.search(r"\s+RETURNING\s+(.+)$", sql, re.IGNORECASE)
        if returning_match:
            returning_cols = returning_match.group(1).strip()
            sql = sql[:returning_match.start()]

        cursor = self._conn.cursor(as_dict=True)
        cursor.execute(sql, tuple(params) if params else ())

        # Capture the affected-row count from the MAIN statement NOW, before any
        # follow-up SELECT (SCOPE_IDENTITY / RETURNING fetch) runs on the SAME
        # cursor and overwrites cursor.rowcount. Reading it at the end reflected
        # the SCOPE_IDENTITY SELECT instead of the INSERT, so every INSERT
        # reported affected_rows=0 (a batch insert summed to 0 even though the
        # rows landed — surfaced by the live MySQL/MSSQL batch test).
        affected = cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0

        records = []
        last_id = None

        # A statement that returns rows - SELECT, WITH ... SELECT, OUTPUT, EXEC
        # of a procedure with a result set - hands them back. Read them NOW: the
        # SCOPE_IDENTITY probe below runs on this cursor and discarded an
        # INSERT ... OUTPUT's rows unread.
        returns_rows = cursor.description is not None
        if returns_rows:
            records = [dict(row) for row in cursor.fetchall()]
            if not affected and cursor.rowcount is not None and cursor.rowcount > 0:
                affected = cursor.rowcount  # OUTPUT: counted once its rows are read

        # Get last inserted ID for INSERT statements
        sql_upper = sql.strip().upper()
        if sql_upper.startswith("INSERT"):
            try:
                cursor.execute("SELECT SCOPE_IDENTITY() AS id")
                row = cursor.fetchone()
                if row and row.get("id") is not None:
                    last_id = int(row["id"])
            except Exception:
                pass

        if returning_cols and last_id:
            # MSSQL has no RETURNING: emulate it by re-selecting the inserted row
            # by the table's REAL primary key - never a hardcoded `id`
            # (MSSQL-RETURNING-ID, the same defect feature 10 fixed in mysql.py and
            # shared with firebird.py). A model whose PK is not named `id` used to
            # raise "Invalid column name 'id'". The identifier is bracket-quoted
            # (embedded `]` escaped), not interpolated raw.
            table = self._unquote_ident(self._extract_table(sql))
            pk = self._returning_pk(table)
            if pk:
                cols = "*" if returning_cols.strip() == "*" else returning_cols
                fetch_sql = (
                    f"SELECT {cols} FROM {self._quote_mssql_ident(table)} "
                    f"WHERE {self._quote_mssql_ident(pk)} = %s"
                )
                cursor.execute(fetch_sql, (last_id,))
                row = cursor.fetchone()
                if row:
                    records = [dict(row)]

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
        # v3.13.12: strip trailing `;` — see DatabaseAdapter helper.
        sql = self._strip_trailing_semicolons(sql)
        sql = self._translate_sql(sql, bool(params))
        cursor = self._conn.cursor(as_dict=True)

        # #133: a write that returns rows (INSERT ... OUTPUT) runs ONCE, as
        # written - never paginated and never COUNT-probed (a probe would
        # repeat the write). _total_from_page treats the un-paginated page as
        # the total below.
        is_write = self._is_write_statement(sql)

        # Apply pagination — MSSQL uses OFFSET/FETCH.
        # v3.13.12: limit <= 0 means "no pagination" (fetch_all's
        # default — give me ALL rows).
        paginated = not (is_write or limit is None or limit <= 0)
        if not paginated:
            paginated_sql = sql
            paginated_params = tuple(params or [])
        else:
            # OFFSET/FETCH requires an ORDER BY; if none exists, add a default
            if not re.search(r"\bORDER\s+BY\b", sql, re.IGNORECASE):
                paginated_sql = f"{sql} ORDER BY (SELECT NULL) OFFSET %s ROWS FETCH NEXT %s ROWS ONLY"
            else:
                paginated_sql = f"{sql} OFFSET %s ROWS FETCH NEXT %s ROWS ONLY"
            paginated_params = tuple(params or []) + (offset, limit)
        cursor.execute(paginated_sql, paginated_params)
        rows = [dict(row) for row in cursor.fetchall()]
        self._commit_fetched_write(sql)  # #133: INSERT ... OUTPUT commits like execute()

        # ADR-0074: COUNT only when the page cannot prove the total. Best-effort
        # (0 on failure), on a fresh cursor, after the main query so it never
        # masks a real failure there. Strip a trailing top-level ORDER BY before
        # wrapping: SQL Server rejects ORDER BY in a derived-table subquery
        # without TOP/OFFSET/FETCH (#262).
        total = self._total_from_page(len(rows), limit, offset, paginated)
        if total is None:
            count_sql = f"SELECT COUNT(*) AS cnt FROM ({self._strip_trailing_order_by(sql)}) AS _count_subquery"
            probe = self._conn.cursor(as_dict=True)
            try:
                probe.execute(count_sql, tuple(params) if params else ())
                total = probe.fetchone()["cnt"]
            except Exception:
                total = 0
            finally:
                try:
                    probe.close()
                except Exception:
                    pass

        return DatabaseResult(records=rows, count=total, limit=limit, offset=offset, sql=sql, adapter=self)

    def fetch_one(self, sql: str, params: list = None) -> dict | None:
        sql = self._strip_trailing_semicolons(sql)
        sql = self._translate_sql(sql, bool(params))
        cursor = self._conn.cursor(as_dict=True)
        cursor.execute(sql, tuple(params) if params else ())
        row = cursor.fetchone()
        # #133: pymssql runs with autocommit=False, so an INSERT ... OUTPUT here
        # returned its id and held the row (and its lock) uncommitted until the
        # connection closed and rolled it back.
        self._commit_fetched_write(sql)
        return dict(row) if row else None

    def start_transaction(self):
        """Begin a transaction.

        Do NOT issue a raw "BEGIN TRANSACTION". pymssql is connected with
        ``autocommit=False``, so the driver ALREADY holds an open transaction -
        a raw BEGIN nests a second one and @@TRANCOUNT becomes 2. ``commit()``
        below calls the driver's commit, which emits ONE ``COMMIT``, taking
        @@TRANCOUNT 2 -> 1: the transaction stays open and keeps its locks
        while the connection goes idle. The write is visible on its own
        connection, so nothing looks wrong locally, but every OTHER connection
        that touches those rows blocks indefinitely (observed as a sleeping
        session with open_transaction_count = 2 blocking a SELECT on LCK_M_S).
        PHP, Ruby and Node all keep BEGIN/COMMIT balanced; Python was the
        outlier.

        Suppressing the per-statement autocommit in ``execute()`` is what makes
        the following statements one transaction - no SQL is needed here.
        """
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
        # v3.13.14 (#48): honour a schema-qualified name ("dbo.widget",
        # "sales.orders"). Schemas are everyday in SQL Server; pre-fix this
        # had no schema filter and matched the whole dotted string as a flat
        # TABLE_NAME, so any qualified table_name was invisible. A bare name
        # still matches in any schema (unchanged behaviour).
        schema, tbl = self._split_schema(name)
        row = self.fetch_one(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME = %s "
            "AND (%s IS NULL OR TABLE_SCHEMA = %s)",
            [tbl, schema, schema],
        )
        return row is not None

    def get_tables(self) -> list[str]:
        result = self.fetch(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
            limit=10000,
        )
        return [r["TABLE_NAME"] for r in result.records]

    def get_columns(self, table: str) -> list[dict]:
        # v3.13.14 (#48): honour a schema-qualified name; a bare name matches
        # in any schema (unchanged).
        schema, tbl = self._split_schema(table)
        sql = """
            SELECT c.COLUMN_NAME, c.DATA_TYPE, c.IS_NULLABLE, c.COLUMN_DEFAULT,
                   CASE WHEN pk.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS is_primary
            FROM INFORMATION_SCHEMA.COLUMNS c
            LEFT JOIN (
                SELECT ku.COLUMN_NAME
                FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
                JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku
                  ON tc.CONSTRAINT_NAME = ku.CONSTRAINT_NAME
                WHERE tc.TABLE_NAME = %s AND (%s IS NULL OR tc.TABLE_SCHEMA = %s)
                  AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
            ) pk ON c.COLUMN_NAME = pk.COLUMN_NAME
            WHERE c.TABLE_NAME = %s AND (%s IS NULL OR c.TABLE_SCHEMA = %s)
            ORDER BY c.ORDINAL_POSITION
        """
        result = self.fetch(sql, [tbl, schema, schema, tbl, schema, schema], limit=10000)
        return [
            {
                "name": r["COLUMN_NAME"],
                "type": r["DATA_TYPE"],
                "nullable": r["IS_NULLABLE"] == "YES",
                "default": r["COLUMN_DEFAULT"],
                "primary_key": bool(r["is_primary"]),
            }
            for r in result.records
        ]

    def get_database_type(self) -> str:
        return "mssql"

    # -- RETURNING emulation (real primary key) ------------------------

    def _unquote_ident(self, token: str) -> str:
        """Strip SQL Server bracket-quoting from a table token so it can be
        re-quoted / introspected. ``[t]`` -> ``t`` (``]]`` -> ``]``); a bare
        ``t`` is returned unchanged. Mirrors the Python MySQL adapter's
        ``_unquote_ident`` (feature 10) for the RETURNING re-select."""
        t = (token or "").strip()
        if len(t) >= 2 and t[0] == "[" and t[-1] == "]":
            return t[1:-1].replace("]]", "]")
        return t

    def _quote_mssql_ident(self, name: str) -> str:
        """Bracket-quote a (possibly schema-qualified) identifier, ESCAPING an
        embedded ``]``. The RETURNING re-select takes an identifier, not a bind
        parameter; strict-quoting makes a crafted name one escaped identifier
        instead of interpolating it raw."""
        schema, table = self._split_schema(name)

        def q(part: str) -> str:
            return "[" + part.replace("]", "]]") + "]"

        return q(table) if schema is None else f"{q(schema)}.{q(table)}"

    # -- SQL Translation -----------------------------------------------

    def _translate_sql(self, sql: str, rewrite_placeholders: bool = True) -> str:
        """Translate portable SQL to MSSQL dialect.

        MSSQL uses %s placeholders (pymssql), CONCAT() instead of ||,
        TOP instead of LIMIT, IDENTITY instead of AUTOINCREMENT,
        and no ILIKE.
        """
        # No parameters: sent exactly as written (see PostgreSQLAdapter._translate_sql).
        if rewrite_placeholders:
            sql = SQLTranslator.placeholder_style(sql, "%s")
        sql = SQLTranslator.concat_pipes_to_func(sql)
        sql = SQLTranslator.ilike_to_like(sql)
        sql = SQLTranslator.auto_increment_syntax(sql, "mssql")
        sql = SQLTranslator.boolean_to_int(sql)
        sql = SQLTranslator.ddl_types(sql, "mssql")
        return sql

    def _supports_returning(self) -> bool:
        return False
