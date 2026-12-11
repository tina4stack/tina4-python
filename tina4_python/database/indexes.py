# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Foreign key column indexes, the same way on every engine (tina4: ADR-0122).

``create_table()`` indexes every foreign key column, and generated migrations
write ``CREATE INDEX IF NOT EXISTS`` for it. PostgreSQL and SQLite understand
``IF NOT EXISTS`` on an index; MySQL, MSSQL and Firebird don't, so there the
catalogue is read first and an index that already exists is left alone.
"""
import hashlib
import re

# PostgreSQL and Firebird cap identifiers at 63 characters (MySQL at 64).
_MAX_INDEX_NAME = 63

# Engines that accept CREATE INDEX IF NOT EXISTS. The rest get a catalogue check.
_NATIVE_IF_NOT_EXISTS = ("sqlite", "postgresql", "postgres")

# CREATE INDEX IF NOT EXISTS <name> ON <table> (...) - the migration form.
CREATE_INDEX_IF_NOT_EXISTS_RE = re.compile(
    r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+"
    r"(?:\"([^\"]+)\"|\[([^\]]+)\]|`([^`]+)`|(\w+))\s+ON\s+"
    r"(?:\"([^\"]+)\"|\[([^\]]+)\]|`([^`]+)`|([\w.]+))",
    re.IGNORECASE,
)


def fk_index_name(table: str, column: str) -> str:
    """``idx_<table>_<column>``, a dot in the table becoming ``_``.

    A name past 63 characters keeps its first 54, then ``_`` and the first 8
    hex characters of the SHA-1 of the full name, so it stays unique and is
    spelled the same by all four frameworks.
    """
    name = f"idx_{table.replace('.', '_')}_{column}"
    if len(name) <= _MAX_INDEX_NAME:
        return name
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return f"{name[:54]}_{digest}"


def index_exists(db, table: str, index: str) -> bool:
    """True when the engine's catalogue already holds ``index`` on ``table``."""
    engine = (db.get_database_type() or "").lower()
    bare = table.split(".")[-1]
    if engine == "mysql":
        sql = ("SELECT COUNT(*) AS n FROM information_schema.statistics "
               "WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?")
        params = [bare, index]
    elif engine == "mssql":
        sql = "SELECT COUNT(*) AS n FROM sys.indexes WHERE object_id = OBJECT_ID(?) AND name = ?"
        params = [table, index]
    elif engine == "firebird":
        sql = "SELECT COUNT(*) AS n FROM RDB$INDICES WHERE RDB$INDEX_NAME = ?"
        params = [index.upper()]
    elif engine in ("postgresql", "postgres"):
        sql = "SELECT COUNT(*) AS n FROM pg_indexes WHERE indexname = ?"
        params = [index.lower()]
    else:
        sql = "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'index' AND name = ?"
        params = [index]
    row = db.fetch_one(sql, params)
    if not row:
        return False
    return int(next(iter(row.values())) or 0) > 0


def create_index_sql(engine: str, index: str, table_sql: str, column: str) -> str:
    """The CREATE INDEX statement for ``engine`` (IF NOT EXISTS where it parses)."""
    engine = (engine or "").lower()
    guard = "IF NOT EXISTS " if engine in _NATIVE_IF_NOT_EXISTS else ""
    return f"CREATE INDEX {guard}{index} ON {table_sql} ({column})"


def ensure_index(db, table: str, table_sql: str, column: str, index: str) -> bool:
    """Create ``index`` on ``table(column)`` unless it is already there.

    Returns True when a statement ran, False when the index already existed.
    """
    engine = (db.get_database_type() or "").lower()
    if engine not in _NATIVE_IF_NOT_EXISTS and index_exists(db, table, index):
        return False
    db.execute(create_index_sql(engine, index, table_sql, column))
    return True


def skip_create_index(db, stmt: str) -> str | None:
    """A skip reason when a migration's ``CREATE INDEX IF NOT EXISTS`` names an
    index that already exists, on an engine without ``IF NOT EXISTS`` for an
    index (MySQL, MSSQL, Firebird). None means run the statement, after
    :func:`rewrite_create_index` has dropped the ``IF NOT EXISTS``.
    """
    engine = (db.get_database_type() or "").lower()
    if engine in _NATIVE_IF_NOT_EXISTS:
        return None
    m = CREATE_INDEX_IF_NOT_EXISTS_RE.match(stmt)
    if not m:
        return None
    index = next(g for g in m.groups()[1:5] if g)
    table = next(g for g in m.groups()[5:9] if g)
    if index_exists(db, table, index):
        return f"Index {index} already exists on {table}, skipping CREATE INDEX"
    return None


def rewrite_create_index(db, stmt: str) -> str:
    """Drop ``IF NOT EXISTS`` from a CREATE INDEX on an engine that can't parse it."""
    engine = (db.get_database_type() or "").lower()
    if engine in _NATIVE_IF_NOT_EXISTS or not CREATE_INDEX_IF_NOT_EXISTS_RE.match(stmt):
        return stmt
    return re.sub(r"\bIF\s+NOT\s+EXISTS\s+", "", stmt, count=1, flags=re.IGNORECASE)
