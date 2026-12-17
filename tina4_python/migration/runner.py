# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Migration Runner — Execute, create, and rollback SQL migrations.
"""
Migrations are .sql files in a migrations/ folder, named with either pattern:
    000001_create_users_table.sql       (sequential)
    20260324153045_add_email_column.sql  (timestamp — YYYYMMDDHHMMSS)

Both naming patterns are supported. New migrations use timestamp format by default.
Each file is executed once. State tracked in tina4_migration table.
Rollback uses matching .down.sql files.
"""
import hashlib
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from tina4_python.database.indexes import rewrite_create_index, skip_create_index

logger = logging.getLogger(__name__)


class MigrationBase:
    """Base class for programmatic Python migrations.

    Subclass this and implement up(db) and down(db).

    Example migration file (20240101000000_create_users.py)::

        from tina4_python.migration import MigrationBase

        class CreateUsers(MigrationBase):
            def up(self, db):
                db.execute(\"\"\"
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        email TEXT NOT NULL
                    )
                \"\"\")

            def down(self, db):
                db.execute("DROP TABLE IF EXISTS users")
    """

    def up(self, db=None) -> None:
        """Apply the migration. Override in subclass."""
        raise NotImplementedError("Migration subclass must implement up(db)")

    def down(self, db=None) -> None:
        """Reverse the migration. Override in subclass."""
        raise NotImplementedError("Migration subclass must implement down(db)")


def _execute_python_migration(db, filepath: Path, direction: str) -> None:
    """Load a .py migration file and call its up() or down() method."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_tina4_migration", filepath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Find the MigrationBase subclass defined in the module
    klass = None
    for attr in dir(module):
        obj = getattr(module, attr)
        if (
            isinstance(obj, type)
            and issubclass(obj, MigrationBase)
            and obj is not MigrationBase
        ):
            klass = obj
            break

    if klass is None:
        raise RuntimeError(f"No MigrationBase subclass found in {filepath}")

    instance = klass()
    getattr(instance, direction)(db)


def _create_v3_table(db) -> None:
    """Create the v3 tina4_migration table from scratch."""
    if _is_firebird(db):
        # Firebird: no AUTOINCREMENT, no TEXT type, use generator for IDs
        try:
            db.execute("CREATE GENERATOR GEN_TINA4_MIGRATION_ID")
            db.commit()
        except Exception:
            pass  # Generator may already exist
        db.execute("""
            CREATE TABLE tina4_migration (
                id INTEGER NOT NULL PRIMARY KEY,
                migration_name VARCHAR(500) NOT NULL UNIQUE,
                description VARCHAR(500),
                batch INTEGER DEFAULT 1 NOT NULL,
                executed_at VARCHAR(50) NOT NULL,
                passed INTEGER DEFAULT 1 NOT NULL
            )
        """)
    else:
        # Engine-aware bookkeeping DDL. Each engine spells an auto-increment
        # integer PK differently (SQLite AUTOINCREMENT, PostgreSQL SERIAL, MySQL
        # AUTO_INCREMENT, MSSQL IDENTITY), and a TEXT column cannot carry a UNIQUE
        # constraint on MySQL -- so migration_name is VARCHAR. (SQLite gives VARCHAR
        # TEXT affinity, so this stays behaviour-identical there.) Mirrors the
        # engine-aware DDL in ORM.create_table; without it `migrate()` died with
        # "syntax error at AUTOINCREMENT" on PostgreSQL/MySQL/MSSQL.
        engine = (db.get_database_type() or "sqlite").lower()
        id_column = {
            "postgresql": "id SERIAL PRIMARY KEY",
            "mysql": "id INTEGER PRIMARY KEY AUTO_INCREMENT",
            "mssql": "id INTEGER IDENTITY(1,1) PRIMARY KEY",
        }.get(engine, "id INTEGER PRIMARY KEY AUTOINCREMENT")
        db.execute(f"""
            CREATE TABLE tina4_migration (
                {id_column},
                migration_name VARCHAR(500) NOT NULL UNIQUE,
                description VARCHAR(500),
                batch INTEGER NOT NULL DEFAULT 1,
                executed_at VARCHAR(50) NOT NULL,
                passed INTEGER NOT NULL DEFAULT 1
            )
        """)
    db.commit()


def _column_names(db) -> set[str]:
    """Return the lowercased set of column names on tina4_migration."""
    try:
        return {
            (c.get("name") or "").lower()
            for c in db.get_columns("tina4_migration")
        }
    except Exception:
        return set()


def _build_stem_map(migration_folder: str | None) -> list[str]:
    """Scan the migrations folder and return a list of file stems.

    Used by the v2→v3 backfill to match a v2 row's `description` to the
    actual file on disk, so the resulting `migration_name` matches what
    `migrate()` will compare against next.
    """
    if not migration_folder:
        return []
    folder = Path(migration_folder)
    if not folder.is_dir():
        return []
    stems: list[str] = []
    for pattern in ("*.sql", "*.py"):
        for f in folder.glob(pattern):
            if f.name.endswith(".down.sql"):
                continue
            stems.append(f.stem)
    return stems


def _resolve_migration_name(description: str, stems: list[str]) -> str:
    """Find the file stem that corresponds to a v2 description, or fall back.

    Python v2 recorded `description` straight from os.listdir, so the value
    normally carries the file extension (".sql"/".py") while a stem never does.
    Match on the extension-stripped form as well, or a whole v2 history looks
    unapplied and replays — see tests/test_issue_115_v2_upgrade.py.

    Match strategy, in order (each tried against the description and against
    its extension-stripped form):
      1. Exact stem match.
      2. A stem ending in "_" + description (e.g. "000001_create_users"
         resolves a v2 description of "create_users").
      3. A stem containing description as a substring.
      4. Keep the description verbatim. The row still appears in
         getAppliedMigrations() but migrate() may re-run if a real file
         exists with a different name.
    """
    candidates = [description]
    bare = re.sub(r"\.(sql|py)$", "", description, flags=re.IGNORECASE)
    if bare != description:
        candidates.append(bare)

    for candidate in candidates:
        if candidate in stems:
            return candidate
    for candidate in candidates:
        for stem in stems:
            if stem.endswith("_" + candidate):
                return stem
    for candidate in candidates:
        for stem in stems:
            if candidate in stem:
                return stem
    return description


def _upgrade_v2_to_v3(db, migration_folder: str | None) -> None:
    """In-place upgrade of a Python-v2 tina4_migration table to v3.

    1. ALTER TABLE ADD the v3 columns (migration_name, batch, executed_at)
       alongside the existing v2 columns. v2 columns stay in place so a
       manual rollback path remains open; they are simply ignored from
       now on.
    2. Backfill every v2 row's migration_name by matching `description`
       against the on-disk file stems. Falls back to the description
       verbatim when no file matches. All legacy rows get batch=1 and
       executed_at='legacy'.
    """
    logger.warning(
        "Detected legacy v2 tina4_migration schema — performing in-place upgrade to v3"
    )

    # A v2 table has no id generator; on Firebird, ids for rows recorded after
    # the upgrade come from GEN_TINA4_MIGRATION_ID (see _record_migration), so
    # make sure it exists. Fresh v3 tables get it in _create_v3_table.
    if _is_firebird(db):
        try:
            db.execute("CREATE GENERATOR GEN_TINA4_MIGRATION_ID")
            db.commit()
        except Exception:
            pass  # Generator may already exist

    cols = _column_names(db)

    if "migration_name" not in cols:
        col_type = "VARCHAR(500)" if _is_firebird(db) else "TEXT"
        try:
            db.execute(f"ALTER TABLE tina4_migration ADD migration_name {col_type}")
            db.commit()
        except Exception as e:
            logger.debug(f"v2→v3 upgrade: ALTER ADD migration_name skipped: {e}")

    if "batch" not in cols:
        try:
            db.execute("ALTER TABLE tina4_migration ADD batch INTEGER DEFAULT 1")
            db.commit()
        except Exception as e:
            logger.debug(f"v2→v3 upgrade: ALTER ADD batch skipped: {e}")

    if "executed_at" not in cols:
        try:
            col_type = "VARCHAR(50)" if _is_firebird(db) else "TEXT"
            db.execute(
                f"ALTER TABLE tina4_migration ADD executed_at {col_type} DEFAULT 'legacy'"
            )
            db.commit()
        except Exception as e:
            logger.debug(f"v2→v3 upgrade: ALTER ADD executed_at skipped: {e}")

    # Backfill — best-effort match descriptions to files on disk
    stems = _build_stem_map(migration_folder)

    try:
        rows = db.fetch(
            "SELECT description, passed FROM tina4_migration WHERE migration_name IS NULL",
            limit=100000,
        ).records
    except Exception as e:
        logger.error(f"v2→v3 upgrade: failed to read legacy rows: {e}")
        return

    backfilled = 0
    failed_in_v2 = 0

    for row in rows:
        desc = (row.get("description") or "").strip()
        if not desc:
            continue

        migration_name = _resolve_migration_name(desc, stems)

        try:
            db.execute(
                "UPDATE tina4_migration SET migration_name = ?, batch = 1 "
                "WHERE description = ? AND migration_name IS NULL",
                [migration_name, desc],
            )
            db.commit()
            backfilled += 1
            if int(row.get("passed") or 0) == 0:
                failed_in_v2 += 1
        except Exception as e:
            logger.error(f"v2→v3 upgrade: failed to backfill {desc!r}: {e}")

    note = (
        f" ({failed_in_v2} were marked passed=0 in v2 and will re-apply on the next migrate)"
        if failed_in_v2
        else ""
    )
    logger.info(
        f"v2→v3 tina4_migration upgrade complete: {backfilled} rows backfilled{note}"
    )


def _ensure_tracking_table(db, migration_folder: str | None = None):
    """Create or upgrade the migration tracking table.

    Handles v2→v3 upgrade: v2 tables have `description` but no `migration_name`.
    When detected, adds the missing v3 columns and backfills `migration_name`
    by matching `description` against the on-disk file stems so subsequent
    `migrate()` calls do not re-apply already-applied migrations.

    See tests/test_issue_115_v2_upgrade.py for the contract.
    """
    if not db.table_exists("tina4_migration"):
        _create_v3_table(db)
        return

    cols = _column_names(db)

    # In-place rename for a table created by an older v3 (<= 3.13.54), which
    # named the column `migration_id`. The canonical name is now
    # `migration_name` (unified across all four frameworks). Add the new column
    # and copy the values across so already-applied migrations are still seen as
    # applied — without this the `migration_name`-based read below finds nothing
    # and every migration re-runs. The old `migration_id` column is left in
    # place: it cannot be dropped portably (SQLite cannot drop a NOT NULL or a
    # column without a full table rebuild). It is ignored on READS, but it is
    # NOT ignorable on WRITES — it is NOT NULL on that table, so
    # `_record_applied` must keep populating it (see there). Leaving it unwritten
    # is what broke every migration on an upgraded database in 3.13.55-3.13.75.
    if "migration_id" in cols and "migration_name" not in cols:
        col_type = "VARCHAR(500)" if _is_firebird(db) else "TEXT"
        try:
            db.execute(f"ALTER TABLE tina4_migration ADD migration_name {col_type}")
            db.execute("UPDATE tina4_migration SET migration_name = migration_id")
            db.commit()
            cols = _column_names(db)
        except Exception as e:
            logger.debug(f"v3 migration_id->migration_name rename skipped: {e}")

    has_v3_shape = (
        "migration_name" in cols
        and "batch" in cols
        and "executed_at" in cols
    )
    if not has_v3_shape:
        _upgrade_v2_to_v3(db, migration_folder)


def _get_executed(db) -> set[str]:
    """Get set of already-executed migration IDs."""
    try:
        result = db.fetch(
            "SELECT migration_name FROM tina4_migration WHERE passed = 1",
            limit=10000,
        )
        return {row["migration_name"] for row in result.records if row.get("migration_name")}
    except Exception:
        # Fallback for v2 tables where migration_name may not exist yet
        result = db.fetch(
            "SELECT description FROM tina4_migration WHERE passed = 1",
            limit=10000,
        )
        return {row["description"] for row in result.records if row.get("description")}


def _get_next_batch(db) -> int:
    """Get next batch number."""
    row = db.fetch_one("SELECT MAX(batch) as max_batch FROM tina4_migration")
    return (row["max_batch"] or 0) + 1 if row else 1


# Smart/curly quotes — editors, word processors, docs and chat apps silently
# convert a straight " to “ ” and a straight ' to ‘ ’ (plus primes ′ ″). Those
# characters are NOT valid SQL string/identifier delimiters, so a pasted-in
# migration fails to run ("syntax error near …"). Map them back to straight
# ASCII quotes. (Real string CONTENTS are unaffected by intent — we only swap
# the lookalike code points for their ASCII equivalents.)
_SMART_QUOTES = {
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',  # “ ” „ ‟ ″
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",  # ‘ ’ ‚ ‛ ′
}
_SMART_QUOTE_RE = re.compile("|".join(re.escape(c) for c in _SMART_QUOTES))


def _normalize_quotes(sql: str) -> str:
    """Replace smart/curly quotes with straight ASCII quotes so migration SQL
    authored or pasted from an editor/doc actually runs (those code points are
    not valid SQL delimiters)."""
    return _SMART_QUOTE_RE.sub(lambda m: _SMART_QUOTES[m.group(0)], sql)


_SET_TERM_RE = re.compile(r"^SET\s+TERM\s+(\S+)$", re.IGNORECASE)


def _parse_set_term(statement: str) -> str | None:
    """Return the new terminator from a ``SET TERM <new> <current>`` directive.

    ``SET TERM`` is a script-level directive (recognised by isql and other
    InterBase/Firebird tooling, not run by the engine) that changes the
    terminator separating statements. Recognising it lets a statement whose own
    body contains the default ``;`` terminator — a trigger, stored procedure or
    ``EXECUTE BLOCK`` — be kept intact rather than split on those inner ``;``.
    The terminator may be more than one character (e.g. ``!!``).

    :param statement: A single, already-stripped statement.
    :returns: The new terminator, or ``None`` when *statement* is not a
        ``SET TERM`` directive.
    """
    match = _SET_TERM_RE.match(statement.strip())
    return match.group(1) if match else None


def _split_statements(sql: str, delimiter: str = ";") -> list[str]:
    """Split SQL into individual statements with a single-pass, quote- and
    comment-aware scanner.

    The split decision is made character by character so the delimiter only ever
    fires in real statement position. This is the fix for issue #54: the old
    implementation split on ``delimiter`` BEFORE stripping ``-- …`` line comments,
    so a ``;`` *inside* a line comment fragmented one statement into several
    broken pieces. A scanner that knows where it is — code, comment, or string —
    cannot make that mistake.

    Handled, in priority order, only when NOT already inside a stored-proc block:

    - **Stored-procedure blocks** delimited by ``$$`` or ``//`` are kept intact
      (their inner ``;`` never splits). A ``//`` preceded by ``:`` is a URL
      scheme (``https://…``), not a block delimiter, so it is left alone.
    - **Block comments** ``/* … */`` are stripped.
    - **Line comments** ``-- …`` are stripped to end of line (the newline is
      kept, so line structure survives). A ``;`` here never splits.
    - **String literals** — single-quoted ``'…'`` and double-quoted identifiers
      ``"…"`` — are copied verbatim, honouring the SQL doubled-quote escape
      (``''`` / ``""``). A ``;``, ``--`` or ``/*`` inside a literal is data, not
      a delimiter or comment, so it is preserved untouched.
    - The **delimiter** ends a statement only when reached outside all of the
      above. Empty statements are dropped; each kept statement is trimmed.
    - A **SET TERM directive** (``SET TERM <new> <current>``) switches the active
      terminator and is consumed, never emitted, so a statement whose own body
      contains the default terminator survives as one. Multi-character
      terminators (e.g. ``!!``) are supported.

    Smart/curly quotes are normalized to straight ASCII first. Mirrors the
    tina4-php ``Migration::splitStatements`` scanner for cross-framework parity.

    Shape (mirror in php/ruby): a small scanner state — the source, a cursor,
    the current-statement buffer, the collected statements, the active
    delimiter and two block flags — advanced one token at a time by a step
    function that tries ORDERED token handlers (dollar-block, slash-block,
    inside-block passthrough, block-comment, line-comment, single-quote,
    double-quote, delimiter). The first handler that matches consumes its
    token; if none match, one literal character is copied. See
    :class:`_StatementScanner`.
    """
    # Normalize smart/curly quotes to straight ASCII first, so SQL pasted from
    # an editor/doc (which converts " → “ ” and ' → ‘ ’) actually runs.
    return _StatementScanner(_normalize_quotes(sql), delimiter).scan()


class _StatementScanner:
    """Single-pass, quote/comment/block-aware SQL statement scanner (issue #54).

    A step function (:meth:`_step`) over the characters of ``sql``: it tries an
    ordered list of token handlers and copies one literal character only when
    none of them fire. Each handler owns exactly one token shape and its guard,
    so the whole scanner stays a flat set of tiny methods — the same shape the
    php/ruby mirrors carry. State is deliberately explicit so the port is a
    field-for-field translation.
    """

    # The token handlers, in priority order. A handler returns True when it
    # consumed its token (advancing the cursor), False when it does not apply.
    _HANDLERS = (
        "_scan_dollar_block",
        "_scan_slash_block",
        "_scan_inside_block",
        "_scan_block_comment",
        "_scan_line_comment",
        "_scan_single_quote",
        "_scan_double_quote",
        "_scan_delimiter",
    )

    def __init__(self, sql: str, delimiter: str):
        self.sql = sql
        self.length = len(sql)
        self.cursor = 0
        self.delimiter = delimiter
        self.current: list[str] = []
        self.statements: list[str] = []
        self.in_dollar_block = False
        self.in_slash_block = False

    def scan(self) -> list[str]:
        while self.cursor < self.length:
            self._step()
        self._flush_trailing()
        return self.statements

    def _step(self) -> None:
        """Advance past exactly one token: the first matching handler, else one char."""
        for handler_name in self._HANDLERS:
            if getattr(self, handler_name)():
                return
        self.current.append(self.sql[self.cursor])
        self.cursor += 1

    def _two_char(self, first: str, second: str) -> bool:
        """Whether the cursor sits on the pair ``first``+``second``."""
        return (self.sql[self.cursor] == first
                and self.cursor + 1 < self.length
                and self.sql[self.cursor + 1] == second)

    def _scan_dollar_block(self) -> bool:
        """``$$`` toggles a stored-proc block (its inner ``;`` never splits)."""
        if self.in_slash_block or not self._two_char("$", "$"):
            return False
        self.current.append("$$")
        self.cursor += 2
        self.in_dollar_block = not self.in_dollar_block
        return True

    def _scan_slash_block(self) -> bool:
        """``//`` toggles a stored-proc block, unless preceded by ``:`` (a URL scheme)."""
        if self.in_dollar_block or not self._two_char("/", "/"):
            return False
        if self.cursor > 0 and self.sql[self.cursor - 1] == ":":
            return False  # https://… — not a block marker
        self.current.append("//")
        self.cursor += 2
        self.in_slash_block = not self.in_slash_block
        return True

    def _scan_inside_block(self) -> bool:
        """Inside a stored-proc block: copy the character verbatim."""
        if not (self.in_dollar_block or self.in_slash_block):
            return False
        self.current.append(self.sql[self.cursor])
        self.cursor += 1
        return True

    def _scan_block_comment(self) -> bool:
        """``/* … */`` is stripped."""
        if not self._two_char("/", "*"):
            return False
        end = self.sql.find("*/", self.cursor + 2)
        self.cursor = (end + 2) if end != -1 else self.length
        return True

    def _scan_line_comment(self) -> bool:
        """``-- …`` is stripped to end of line; the newline is left in place."""
        if not self._two_char("-", "-"):
            return False
        end = self.sql.find("\n", self.cursor + 2)
        self.cursor = end if end != -1 else self.length
        return True

    def _scan_single_quote(self) -> bool:
        """Single-quoted literal, honouring the ``''`` doubled-quote escape."""
        if self.sql[self.cursor] != "'":
            return False
        self._consume_quoted("'")
        return True

    def _scan_double_quote(self) -> bool:
        """Double-quoted identifier, honouring the ``""`` doubled-quote escape."""
        if self.sql[self.cursor] != '"':
            return False
        self._consume_quoted('"')
        return True

    def _consume_quoted(self, quote: str) -> None:
        """Copy a quoted run verbatim: a ``;``/``--``/``/*`` inside it is data."""
        self.current.append(quote)
        self.cursor += 1
        while self.cursor < self.length:
            ch = self.sql[self.cursor]
            if ch == quote and self._two_char(quote, quote):
                self.current.append(quote + quote)
                self.cursor += 2
            elif ch == quote:
                self.current.append(quote)
                self.cursor += 1
                return
            else:
                self.current.append(ch)
                self.cursor += 1

    def _scan_delimiter(self) -> bool:
        """The active delimiter ends a statement; a SET TERM directive is consumed."""
        if not (self.delimiter and self.sql.startswith(self.delimiter, self.cursor)):
            return False
        self.cursor += len(self.delimiter)
        self._collect_statement()
        return True

    def _collect_statement(self) -> None:
        """Flush ``current``: a SET TERM switches the delimiter, else emit if non-empty."""
        stmt = "".join(self.current).strip()
        self.current = []
        if not stmt:
            return
        new_term = _parse_set_term(stmt)
        if new_term is not None:
            self.delimiter = new_term
        else:
            self.statements.append(stmt)

    def _flush_trailing(self) -> None:
        """A trailing statement (no closing delimiter); a trailing SET TERM is a no-op."""
        stmt = "".join(self.current).strip()
        if stmt and _parse_set_term(stmt) is None:
            self.statements.append(stmt)


def _is_firebird(db) -> bool:
    """Check if the database connection is Firebird."""
    try:
        return db.get_database_type() == "firebird"
    except (AttributeError, Exception):
        return False


# Regex to match ALTER TABLE <table> ADD <column> ...
# Captures the table name and column name from the SQL statement.
_ALTER_ADD_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+"
    r"(?:\"([^\"]+)\"|(\S+))"       # table name (quoted or unquoted)
    r"\s+ADD\s+"
    r"(?:\"([^\"]+)\"|(\S+))",       # column name (quoted or unquoted)
    re.IGNORECASE,
)


def _firebird_column_exists(db, table: str, column: str) -> bool:
    """Check if a column already exists in a Firebird table via RDB$RELATION_FIELDS.

    Firebird does not support IF NOT EXISTS for ALTER TABLE ADD, so we query
    the system catalogue directly. Column and table names are compared in
    upper-case because Firebird stores unquoted identifiers that way.
    """
    row = db.fetch_one(
        "SELECT 1 FROM RDB$RELATION_FIELDS "
        "WHERE RDB$RELATION_NAME = ? AND TRIM(RDB$FIELD_NAME) = ?",
        [table.upper(), column.upper()],
    )
    return row is not None


def _should_skip_for_firebird(db, stmt: str) -> str | None:
    """If stmt is an ALTER TABLE ... ADD on Firebird and the column already exists, return a skip reason.

    Returns None if the statement should be executed normally.
    This makes ALTER TABLE ADD idempotent on Firebird, which lacks IF NOT EXISTS
    for column additions. Only genuine duplicates are skipped — other errors
    (bad syntax, wrong data type, etc.) will still raise normally on execute().
    """
    if not _is_firebird(db):
        return None

    m = _ALTER_ADD_RE.match(stmt)
    if not m:
        return None

    table = m.group(1) or m.group(2)
    column = m.group(3) or m.group(4)

    if _firebird_column_exists(db, table, column):
        return f"Column {column} already exists in {table}, skipping"

    return None


def _migration_sort_key(name: str):
    """Numeric-aware sort key for migration filenames so `9_*` sorts before
    `10_*` (plain lexical sort puts "10" before "9"). Files with a leading
    numeric/timestamp prefix sort first by that number; the rest sort after,
    lexically."""
    m = re.match(r"^(\d+)", name)
    return (0, int(m.group(1)), name) if m else (1, 0, name)


def _migration_source_files(folder: Path) -> list:
    """Every migration file the runner APPLIES — ``.sql`` and ``.py`` — sorted by
    the apply order (numeric/timestamp prefix). Excludes ``.down.sql`` rollback
    files and dunder ``.py`` helpers (``__init__`` etc.).

    The single source of truth so migrate(), get_files() and status() can never
    disagree on what is pending. They used to each glob ``*.sql`` separately while
    only migrate() also ran ``*.py``, so a pending ``.py`` migration was applied by
    migrate() yet never shown by status() and never triggered startup
    auto-migration (tina4-python#268).
    """
    if not folder.is_dir():
        return []
    return sorted(
        [f for f in folder.glob("*.sql") if not f.name.endswith(".down.sql")]
        + [f for f in folder.glob("*.py") if not f.name.startswith("__")],
        key=lambda f: _migration_sort_key(f.name),
    )


# CREATE TABLE <name> — name may be quoted ("x"), bracketed ([x] MSSQL), or bare.
_CREATE_TABLE_RE = re.compile(
    r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:\"([^\"]+)\"|\[([^\]]+)\]|(\w+))",
    re.IGNORECASE,
)


def _should_skip_create_table(db, stmt: str) -> str | None:
    """Make CREATE TABLE idempotent on engines lacking IF NOT EXISTS.

    Firebird and MSSQL do not support `CREATE TABLE IF NOT EXISTS`, so a raw
    CREATE in a re-run migration raises "object already exists". When the target
    table already exists on those engines, return a skip reason so the statement
    is skipped (mirrors the Firebird ALTER-TABLE-ADD idempotency guard).
    SQLite/MySQL/PostgreSQL support IF NOT EXISTS and are left to the engine.
    Only a genuine already-exists is skipped — every other error still raises.
    """
    try:
        engine = db.get_database_type()
    except Exception:
        return None
    if engine not in ("firebird", "mssql"):
        return None
    m = _CREATE_TABLE_RE.match(stmt)
    if not m:
        return None
    table = m.group(1) or m.group(2) or m.group(3)
    try:
        if db.table_exists(table):
            return f"Table {table} already exists, skipping CREATE TABLE"
    except Exception:
        return None
    return None


def _record_applied(db, name: str, desc: str, batch: int, passed: int = 1) -> None:
    """Write (or overwrite) the tracking row for a migration.

    Deletes any existing row for this migration_name first, so a leftover
    passed=0 row (a prior failure, or a v2 carry-over) is superseded and the
    migration re-applies cleanly instead of colliding on the UNIQUE
    migration_name. DELETE+INSERT is portable across every engine (no UPSERT
    dialect variance), leaving at most one row per migration_name with the
    latest recorded state.
    """
    now = datetime.now(timezone.utc).isoformat()
    db.execute("DELETE FROM tina4_migration WHERE migration_name = ?", [name])

    # Build the column list from the columns that ACTUALLY exist on this table,
    # so a legacy column an earlier in-place upgrade left behind is populated
    # rather than defaulted to NULL. A table created by v3 <= 3.13.54 carries
    # `migration_id NOT NULL UNIQUE`; the rename upgrade adds `migration_name`
    # beside it but cannot drop the NOT NULL portably (SQLite cannot drop it at
    # all without a table rebuild), so this insert has to satisfy it or every
    # migration on that database fails and none can ever apply.
    cols = _column_names(db)
    insert_cols = ["migration_name", "description", "batch", "executed_at", "passed"]
    values = [name, desc, batch, now, passed]

    # v3 <= 3.13.54: `migration_id` held exactly the value `migration_name` holds
    # now, so writing `name` restores that invariant. Safe against its UNIQUE:
    # the DELETE above removed this migration's own row first, so a re-run
    # replaces its row instead of colliding.
    if "migration_id" in cols:
        insert_cols.append("migration_id")
        values.append(name)

    if _is_firebird(db):
        row = db.fetch_one("SELECT GEN_ID(GEN_TINA4_MIGRATION_ID, 1) AS next_id FROM RDB$DATABASE")
        insert_cols.insert(0, "id")
        values.insert(0, row["next_id"] if row else 1)

    placeholders = ", ".join("?" for _ in insert_cols)
    db.execute(
        f"INSERT INTO tina4_migration ({', '.join(insert_cols)}) VALUES ({placeholders})",
        values,
    )


# ── Cross-process migration lock (issue #277) ─────────────────────────────
# Startup auto-migration runs once per process on a long-lived server and on
# EVERY request under php -S / php-fpm / mod_php, and nothing serialized it: when
# several workers or instances reached a fresh database at the same moment they
# each applied the same migration, so a data migration inserted its rows more
# than once and the losers failed on duplicate keys. One run-wide lock fixes it —
# the winner migrates while the rest block, then re-read the applied set and find
# nothing pending. The native DB advisory locks (PostgreSQL/MySQL/MSSQL) are
# session-scoped and the OS file lock is held by a process, so all of them
# auto-release when the holder dies: a crash mid-migration never deadlocks the
# next boot. (Cross-HOST production still wants TINA4_AUTO_MIGRATE=false + one
# `tina4 migrate` per deploy, since the file-lock engines serialize per host.)
_MIGRATION_LOCK_NAME = "tina4_migration_lock"
# A stable signed-64-bit key for PostgreSQL's pg_advisory_lock, derived from the
# name so it cannot collide with an application's own advisory-lock keys. It is a
# constant (not user input), so inlining it in the SQL is injection-safe.
_PG_ADVISORY_KEY = int.from_bytes(
    hashlib.sha256(_MIGRATION_LOCK_NAME.encode()).digest()[:8],
    "big", signed=True,
)


def _acquire_migration_lock(db, migration_folder: str):
    """Take the run-wide migration lock, blocking until it is held.

    Returns an opaque handle for _release_migration_lock. PostgreSQL/MySQL/MSSQL
    use a native session-scoped advisory lock; SQLite, Firebird and anything else
    fall back to an OS advisory file lock on a sidecar in the migrations folder.
    A backend that cannot lock degrades to the file lock, and finally to running
    unlocked (the pre-#277 behaviour) rather than blocking boot.
    """
    try:
        engine = (db.get_database_type() or "").lower()
    except Exception:
        engine = ""

    try:
        if engine.startswith("postgres"):
            db.fetch_one(f"SELECT pg_advisory_lock({_PG_ADVISORY_KEY}) AS locked")
            return ("postgres", None)
        if engine.startswith("mysql"):
            # -1 = wait indefinitely; GET_LOCK is connection-scoped.
            db.fetch_one(f"SELECT GET_LOCK('{_MIGRATION_LOCK_NAME}', -1) AS locked")
            return ("mysql", None)
        if engine in ("mssql", "sqlserver"):
            db.execute(
                "DECLARE @res INT; EXEC @res = sp_getapplock "
                f"@Resource = '{_MIGRATION_LOCK_NAME}', @LockMode = 'Exclusive', "
                "@LockOwner = 'Session', @LockTimeout = -1"
            )
            return ("mssql", None)
    except Exception as exc:
        logger.debug(f"DB migration lock unavailable ({engine}): {exc}; using a file lock")

    return _acquire_file_lock(migration_folder)


def _file_lock_path(migration_folder: str) -> str:
    """Where the advisory lock file lives: the SYSTEM TEMP directory, never the
    migrations folder. The lock is a runtime artifact, not a migration — a dotfile
    left in the tracked migrations/ directory gets committed by accident and blocks
    a plain rmdir of the folder. The name is derived from the ABSOLUTE migrations
    directory, so every worker of the SAME app lands on the SAME file and flock()
    serializes them, while two different apps get two different locks. The scope is
    identical to a sidecar in the folder; only the location changed. Parity with the
    PHP reference Migration::fileLockPath()."""
    try:
        key = os.path.realpath(migration_folder)
    except Exception:
        key = migration_folder
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return os.path.join(tempfile.gettempdir(), f"tina4-migration-{digest}.lock")


def _lock_exclusive(handle) -> None:
    """Block until this process holds the exclusive lock on ``handle``.

    POSIX: flock(). Windows has no fcntl, and the import failure used to drop
    every Windows worker into running UNLOCKED, so concurrent startup migrations
    on SQLite/Firebird each applied every migration (#277 again; 7 of 8 workers
    applied the same data migration). msvcrt.locking on the file's first byte
    is the Windows equivalent (LockFileEx underneath, released when the process
    exits); PHP's and Ruby's flock() use the same OS lock there. LK_LOCK gives up
    after ten one-second retries, so keep waiting, as flock() does.
    """
    if sys.platform != "win32":
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return
    import errno
    import msvcrt
    handle.seek(0)
    while True:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EDEADLOCK, errno.EACCES):
                raise


def _unlock(handle) -> None:
    if sys.platform != "win32":
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    import msvcrt
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _acquire_file_lock(migration_folder: str):
    """OS advisory file lock on a sidecar — the portable fallback (crash-safe: the
    kernel drops it when the process exits). A lock that cannot be taken at all
    degrades to running unlocked rather than blocking boot.
    """
    try:
        path = _file_lock_path(migration_folder)
        # Open for append-create: the file is only ever a lock target, nothing is
        # written to it, and we must not truncate a sidecar a holder is using.
        handle = open(path, "a", encoding="utf-8")
        _lock_exclusive(handle)
        return ("file", handle)
    except Exception as exc:
        logger.debug(f"file migration lock unavailable: {exc}; running unlocked")
        return ("none", None)


def _release_migration_lock(db, handle) -> None:
    kind, resource = handle
    try:
        if kind == "postgres":
            db.fetch_one(f"SELECT pg_advisory_unlock({_PG_ADVISORY_KEY}) AS released")
        elif kind == "mysql":
            db.fetch_one(f"SELECT RELEASE_LOCK('{_MIGRATION_LOCK_NAME}') AS released")
        elif kind == "mssql":
            db.execute(
                f"EXEC sp_releaseapplock @Resource = '{_MIGRATION_LOCK_NAME}', @LockOwner = 'Session'"
            )
        elif kind == "file" and resource is not None:
            try:
                _unlock(resource)
            finally:
                resource.close()
    except Exception as exc:
        logger.debug(f"migration lock release failed ({kind}): {exc}")


def _migrate(db, migration_folder: str = "migrations", delimiter: str = ";") -> list[str]:
    """Run all pending migrations under a cross-process lock (internal).

    Returns list of executed migration filenames. The lock serializes concurrent
    startup migrations (issue #277) so each migration applies exactly once no
    matter how many workers/instances boot at once. Use the Migration class for
    the public API.
    """
    lock = _acquire_migration_lock(db, migration_folder)
    try:
        return _run_pending(db, migration_folder, delimiter)
    finally:
        _release_migration_lock(db, lock)


# A freshly scaffolded migration carries a `tina4:edit` marker at each spot the
# developer must fill in (ADR-0063 scaffolding envelope). A placeholder whose
# body has NO executable SQL yet — the comment-only ALTER stub from a non-create
# `migrate:create`, or the commented view stub — is unfinished: applying it (and
# recording it passed) runs nothing and leaves the real SQL, written later under
# the same filename, never applied, with `tina4 migrate` reporting nothing
# pending (#288, #297). Such a migration is kept pending until it is written.
#
# A scaffolded CREATE TABLE still carries a `tina4:edit` hint but DOES have real,
# runnable DDL (id + created_at), so it applies normally — the ordinary
# `generate model` → `migrate` workflow is unaffected. The two signals together
# (marker present AND no executable statement) pick out only the empty scaffold.
_EDIT_PLACEHOLDER_RE = re.compile(r"(?:#|--|//|\{#)\s*tina4:edit\b", re.IGNORECASE)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _has_executable_sql(sql: str) -> bool:
    """True if any executable statement remains once comments are stripped."""
    body = _SQL_BLOCK_COMMENT_RE.sub("", sql)
    body = _SQL_LINE_COMMENT_RE.sub("", body)
    return bool(body.strip(" \t\r\n;"))


def _is_unapplied_scaffold(path: Path) -> bool:
    """True if a migration file is still the unedited scaffold placeholder.

    A ``.sql`` file qualifies when it still bears a ``tina4:edit`` marker AND has
    no executable statement; a ``.py`` scaffold qualifies on the marker alone.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if not _EDIT_PLACEHOLDER_RE.search(text):
        return False
    if path.suffix == ".py":
        return True
    return not _has_executable_sql(text)


def _run_pending(db, migration_folder: str = "migrations", delimiter: str = ";") -> list[str]:
    """Apply every pending migration, in order. Caller holds the run-wide lock.

    Returns list of executed migration filenames. Use _migrate() (which takes the
    cross-process lock) or the Migration class for the public API.
    """
    _ensure_tracking_table(db, migration_folder)

    folder = Path(migration_folder)
    if not folder.is_dir():
        return []

    executed = _get_executed(db)
    batch = _get_next_batch(db)
    ran = []

    # Collect both .sql and .py migration files, in apply order — the one
    # discovery helper that get_files() and status() also use (#268).
    migration_files = _migration_source_files(folder)
    # Warn (once) about filenames without a recognized NNNNNN_/timestamp prefix —
    # their ordering relative to numbered migrations is undefined, a silent
    # out-of-order-apply footgun.
    unprefixed = [f.name for f in migration_files if not re.match(r"^\d+[_-]", f.name)]
    if unprefixed:
        logger.warning(
            "Migration file(s) without a numeric/timestamp prefix may apply out of order: "
            + ", ".join(unprefixed)
        )

    for mig_file in migration_files:
        migration_name = mig_file.stem  # e.g., "000001_create_users_table"

        if migration_name in executed:
            continue

        # Never apply a migration that is still the empty, unedited scaffold —
        # keep it pending, loudly, so the developer's real SQL is not shadowed
        # (#288, #297).
        if _is_unapplied_scaffold(mig_file):
            logger.warning(
                f"Migration {mig_file.name} is still an unedited scaffold (a "
                "'tina4:edit' placeholder with no SQL yet) — skipped and kept "
                "pending. Write the migration and remove the tina4:edit line(s), "
                "then run migrate again."
            )
            continue

        try:
            # Defensive: on an engine/driver that defaults to a non-autocommit
            # connection even for reads (e.g. MySQL via mysql-connector-python,
            # connected with autocommit=False -- see MySQLAdapter.connect()), a
            # PRECEDING read (_ensure_tracking_table's table_exists()/get_columns(),
            # _get_executed(), _get_next_batch()) can leave an implicit
            # transaction open at the driver level. On a freshly-opened
            # connection whose tracking table already exists (so nothing wrote
            # -- and therefore committed -- before this point), that dangling
            # implicit transaction makes db.start_transaction() raise
            # "Transaction already in progress" on the very first migration
            # file. A best-effort commit here clears it; it is a safe no-op on
            # a connection that was already clean (nothing to commit).
            try:
                db.commit()
            except Exception:
                pass
            db.start_transaction()

            if mig_file.suffix == ".py":
                _execute_python_migration(db, mig_file, "up")
            else:
                sql = mig_file.read_text(encoding="utf-8")
                statements = _split_statements(sql, delimiter)
                for stmt in statements:
                    # Idempotency on engines lacking IF NOT EXISTS: Firebird
                    # ALTER-TABLE-ADD, and CREATE TABLE on Firebird/MSSQL.
                    # tina4: ADR-0122 - CREATE INDEX IF NOT EXISTS on MySQL/MSSQL/
                    # Firebird: skipped when the index exists, else run without
                    # the IF NOT EXISTS those engines cannot parse.
                    skip_reason = (_should_skip_for_firebird(db, stmt)
                                   or _should_skip_create_table(db, stmt)
                                   or skip_create_index(db, stmt))
                    if skip_reason:
                        logger.info(f"Migration {mig_file.name}: {skip_reason}")
                        continue
                    stmt = rewrite_create_index(db, stmt)
                    if db.execute(stmt) is False:
                        raise RuntimeError(f"Migration failed: {db.get_error() or stmt[:80]}")

            # Record as passed — supersede any leftover row for this migration
            # (a prior passed=0 failure or a v2 carry-over) so it re-applies
            # cleanly instead of colliding on the UNIQUE migration_name.
            desc = re.sub(r"^\d+_", "", migration_name, count=1).replace("_", " ")
            _record_applied(db, migration_name, desc, batch, passed=1)
            db.commit()
            ran.append(mig_file.name)

        except Exception as e:
            db.rollback()
            raise RuntimeError(
                f"Migration failed: {mig_file.name} — {e}"
            ) from e

    return ran


def _rollback(db, migration_folder: str = "migrations", delimiter: str = ";") -> list[str]:
    """Rollback the last batch of migrations (internal implementation).

    Looks for matching .down.sql files and executes them in reverse order.
    Returns list of rolled-back migration filenames.
    Use Migration class for the public API.
    """
    _ensure_tracking_table(db, migration_folder)

    # Get last batch
    row = db.fetch_one("SELECT MAX(batch) as max_batch FROM tina4_migration WHERE passed = 1")
    if not row or not row["max_batch"]:
        return []

    last_batch = row["max_batch"]
    result = db.fetch(
        "SELECT migration_name FROM tina4_migration WHERE batch = ? AND passed = 1 ORDER BY migration_name DESC",
        [last_batch],
        limit=10000,
    )

    folder = Path(migration_folder)
    rolled_back = []

    for migration in result.records:
        mid = migration["migration_name"]
        py_file = folder / f"{mid}.py"
        down_file = folder / f"{mid}.down.sql"

        try:
            # Defensive: see the matching comment in _migrate() -- a preceding
            # read (the batch SELECT above, or _ensure_tracking_table's own
            # reads) can leave an implicit transaction open on a driver that
            # defaults to non-autocommit even for reads (MySQL via
            # mysql-connector-python). Best-effort clear before opening the
            # real transaction; a safe no-op when there is nothing to commit.
            try:
                db.commit()
            except Exception:
                pass
            db.start_transaction()

            if py_file.exists():
                _execute_python_migration(db, py_file, "down")
                rolled_back_name = f"{mid}.py"
            elif down_file.exists():
                sql = down_file.read_text(encoding="utf-8")
                statements = _split_statements(sql, delimiter)
                for stmt in statements:
                    if db.execute(stmt) is False:
                        raise RuntimeError(f"Rollback failed: {db.get_error() or stmt[:80]}")
                rolled_back_name = f"{mid}.down.sql"
            else:
                raise RuntimeError(
                    f"Cannot rollback {mid}: no .py or .down.sql file found"
                )

            db.execute(
                "DELETE FROM tina4_migration WHERE migration_name = ?",
                [mid],
            )
            db.commit()
            rolled_back.append(rolled_back_name)

        except Exception as e:
            db.rollback()
            raise RuntimeError(
                f"Rollback failed: {mid} — {e}"
            ) from e

    return rolled_back


#: kind values that mean "a code migration" rather than a .sql pair.
#:
#: "code" is the CANONICAL spelling and means the same thing in all four
#: frameworks. Each framework also accepts its own language name as a legacy
#: alias, because that is what it took before this was unified.
#:
#: MEASURED 2026-08-06: the accepted value differed in every framework -
#: python "python", php "php", ruby "ruby" OR "python", node "class" - and NONE
#: of them validated it. So create_migration(..., kind="python") produced a code
#: migration in Python and Ruby and a SILENT .sql FILE in PHP and Node. The same
#: call, four artefacts, no error.
_CODE_KINDS = ("code", "python")
_SQL_KINDS = ("sql",)


def create_migration(description: str, migration_folder: str = "migrations", kind: str = "sql") -> str:
    """Create a new migration file with a YYYYMMDDHHMMSS timestamp prefix.

    kind="sql"    — creates {timestamp}_{description}.sql + .down.sql (default)
    kind="code"   — creates {timestamp}_{description}.py with a MigrationBase
                    subclass. "python" is accepted as a legacy alias.

    Raises ValueError on any other value: an unrecognised kind used to fall
    through to a .sql file, so a typo silently produced the wrong artefact.

    Returns the path to the created file.
    """
    kind = (kind or "sql").strip().lower()
    if kind not in _CODE_KINDS + _SQL_KINDS:
        raise ValueError(
            f"Unknown migration kind {kind!r}. Use 'sql' (default) or 'code' "
            f"(alias: 'python'). An unrecognised kind used to produce a .sql "
            f"file silently, which is why this now raises."
        )

    folder = Path(migration_folder)
    folder.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    clean = re.sub(r"[^a-z0-9]+", "_", description.lower()).strip("_")
    created_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')

    if kind in _CODE_KINDS:
        # Derive a CamelCase class name from description
        class_name = "".join(word.capitalize() for word in re.split(r"[^a-z0-9]+", description.lower()) if word)
        filename = f"{timestamp}_{clean}.py"
        filepath = folder / filename
        filepath.write_text(
            f"# Migration: {description}\n"
            f"# Created: {created_at}\n\n"
            f"from tina4_python.migration import MigrationBase\n\n\n"
            f"class {class_name}(MigrationBase):\n"
            f"    def up(self, db) -> None:\n"
            f"        pass  # db.execute(\"CREATE TABLE ...\")\n\n"
            f"    def down(self, db) -> None:\n"
            f"        pass  # db.execute(\"DROP TABLE IF EXISTS ...\")\n",
            encoding="utf-8",
        )
        return str(filepath)

    filename = f"{timestamp}_{clean}.sql"
    filepath = folder / filename

    filepath.write_text(
        f"-- Migration: {description}\n"
        f"-- Created: {created_at}\n\n",
        encoding="utf-8",
    )

    down_path = folder / f"{timestamp}_{clean}.down.sql"
    down_path.write_text(
        f"-- Rollback: {description}\n"
        f"-- Created: {created_at}\n\n",
        encoding="utf-8",
    )

    return str(filepath)


class Migration:
    """Object-oriented wrapper around the migration runner functions.

    Provides the canonical Tina4 Migration API with parity across all 4 frameworks:
        - migrate()          Run all pending migrations
        - rollback(steps=1)  Roll back last N batches
        - status()           Show completed/pending
        - create(description) Scaffold new .sql + .down.sql files
        - get_applied()      List applied migrations
        - get_pending()      List pending migrations
        - get_files()        List all migration files on disk

    Example::

        from tina4_python.migration import Migration

        m = Migration(db, "migrations")
        m.migrate()
        m.rollback(steps=2)
        m.status()
        m.create("add users table")
    """

    def __init__(self, db, migrations_dir: str = "migrations", delimiter: str = ";"):
        self._db = db
        self._dir = migrations_dir
        self._delim = delimiter
        # The tracking table is ensured lazily by migrate()/rollback()/status()/
        # record_migration(), NOT here — migrate() does it UNDER the run-wide lock
        # (issue #277). An eager ensure in the constructor ran an unprotected
        # CREATE TABLE tina4_migration before any lock, so several workers booting
        # a fresh database at once raced on it and collided on pg_type/pg_class —
        # the exact concurrent-CREATE the lock exists to stop. Every public method
        # that touches the table ensures it first (and triggers the v2→v3 upgrade
        # idempotently), so construction needs no table. Parity with the PHP
        # reference, which ensures lazily for the same reason.

    def migrate(self) -> list[str]:
        """Run all pending migrations. Returns list of applied filenames."""
        return _migrate(self._db, self._dir, self._delim)

    def rollback(self, steps: int = 1) -> list[str]:
        """Roll back the last N batches. Returns list of rolled-back filenames."""
        rolled: list[str] = []
        for _ in range(steps):
            batch = _rollback(self._db, self._dir, self._delim)
            if not batch:
                break
            rolled.extend(batch)
        return rolled

    def status(self) -> dict:
        """Return {"completed": [...], "pending": [...]} migration status."""
        return _status(self._db, self._dir)

    def create(self, description: str, kind: str = "sql") -> str:
        """Scaffold a new migration file. Returns the up-file path."""
        return create_migration(description, self._dir, kind=kind)

    def get_applied(self) -> list[dict]:
        """Return list of applied migration records."""
        return self.status()["completed"]

    def get_applied_migrations(self) -> list[dict]:
        """Alias for get_applied() — parity with PHP/Node."""
        return self.get_applied()

    def get_pending(self) -> list[dict]:
        """Return list of pending migration records."""
        return self.status()["pending"]

    def get_files(self) -> list[str]:
        """Sorted migration filenames on disk — both .sql and .py (the two the
        runner applies), excluding .down.sql and dunder .py (#268)."""
        return [f.name for f in _migration_source_files(Path(self._dir))]

    def record_migration(self, name: str, batch: int, passed: int = 1) -> None:
        """Insert a record into the migration tracking table.

        Args:
            name: Migration ID (stem of the filename, e.g. "20240101000000_create_users").
            batch: Batch number this migration belongs to.
            passed: 1 if the migration succeeded (default), 0 if it failed.
        """
        _ensure_tracking_table(self._db, self._dir)
        desc = re.sub(r"^\d+_", "", name, count=1).replace("_", " ")
        _record_applied(self._db, name, desc, batch, passed=passed)

    def remove_migration_record(self, name: str) -> None:
        """Delete a migration record from the tracking table by migration ID.

        Args:
            name: Migration ID to remove (stem of the filename).
        """
        self._db.execute(
            "DELETE FROM tina4_migration WHERE migration_name = ?",
            [name],
        )


def _status(db, migration_folder: str = "migrations") -> dict:
    """Get migration status (internal implementation).

    Returns {"completed": [...], "pending": [...]}, where each entry is
    a dict with 'migration_name', 'description', and (for completed)
    'executed_at' and 'batch'.
    """
    _ensure_tracking_table(db, migration_folder)

    folder = Path(migration_folder)
    if not folder.is_dir():
        return {"completed": [], "pending": []}

    executed = _get_executed(db)

    # Every migration the runner would apply — .sql AND .py — so a pending .py
    # migration shows up here instead of being invisible until it runs (#268).
    migration_files = _migration_source_files(folder)

    # Build completed list from the database with execution metadata
    result = db.fetch(
        "SELECT migration_name, description, batch, executed_at FROM tina4_migration WHERE passed = 1 ORDER BY migration_name",
        limit=10000,
    )
    completed = [
        {
            "migration_name": row["migration_name"],
            "description": row["description"],
            "batch": row["batch"],
            "executed_at": row["executed_at"],
        }
        for row in result.records
    ]

    # Build pending list from files not yet executed
    pending = []
    for sql_file in migration_files:
        migration_name = sql_file.stem
        if migration_name not in executed:
            desc = re.sub(r"^\d+_", "", migration_name, count=1).replace("_", " ")
            pending.append({
                "migration_name": migration_name,
                "description": desc,
            })

    return {"completed": completed, "pending": pending}
