# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ADR-0122 - foreign key columns are indexed by default; the constraint is opt-in.

Shared fixture: tina4-documentation/plan/v3/fixtures/foreign_key_contract.json

Every engine case runs against the REAL engines the TINA4_TEST_* variables name
(SQLite file, PostgreSQL, MySQL, MSSQL, Firebird). An index or a constraint is
proven by reading the engine's own catalogue and by the engine's own refusal of
an orphan insert or a restricted delete - never by matching DDL text. No mocks.
"""
import os
import time

import pytest

from tests.db_engine_matrix import engines as _matrix
from tina4_python.cli import _gen_model
from tina4_python.database import Database
from tina4_python.database.indexes import fk_index_name
from tina4_python.migration import Migration
from tina4_python.orm import (
    ORM,
    ForeignKeyField,
    ForeignKeyNotSupportedError,
    IntegerField,
    StringField,
    bind_database,
)

_SQL_ENGINES = ("sqlite", "postgres", "mysql", "mssql", "firebird")
ENGINES = [name for name, *_ in _matrix() if name in _SQL_ENGINES]
CONSTRAINT_ENGINES = [e for e in ENGINES if e != "firebird"]


# ── Models (unique names so ORM.__subclasses__() never collides) ─────────────
class FkcParent(ORM):
    table_name = "fkc_parent"
    id = IntegerField(primary_key=True, auto_increment=True)
    name = StringField()


class FkcPlain(ORM):
    table_name = "fkc_plain"
    id = IntegerField(primary_key=True, auto_increment=True)
    parent_id = ForeignKeyField(to=FkcParent, related_name="fkc_plains")


class FkcNoIndex(ORM):
    table_name = "fkc_noindex"
    id = IntegerField(primary_key=True, auto_increment=True)
    parent_id = ForeignKeyField(to=FkcParent, related_name="fkc_noindexes", index=False)


class FkcCascade(ORM):
    table_name = "fkc_cascade"
    id = IntegerField(primary_key=True, auto_increment=True)
    parent_id = ForeignKeyField(to=FkcParent, related_name="fkc_cascades",
                                constraint=True, on_delete="cascade")


class FkcSetNull(ORM):
    table_name = "fkc_setnull"
    id = IntegerField(primary_key=True, auto_increment=True)
    parent_id = ForeignKeyField(to=FkcParent, related_name="fkc_setnulls",
                                constraint=True, on_delete="set null")


class FkcRestrict(ORM):
    table_name = "fkc_restrict"
    id = IntegerField(primary_key=True, auto_increment=True)
    parent_id = ForeignKeyField(to=FkcParent, related_name="fkc_restricts",
                                constraint=True, on_delete="restrict")


class FkcNoAction(ORM):
    table_name = "fkc_noaction"
    id = IntegerField(primary_key=True, auto_increment=True)
    parent_id = ForeignKeyField(to=FkcParent, related_name="fkc_noactions", constraint=True)


class FkcGhost(ORM):
    table_name = "fkc_ghost"
    id = IntegerField(primary_key=True, auto_increment=True)


class FkcGhostChild(ORM):
    table_name = "fkc_ghost_child"
    id = IntegerField(primary_key=True, auto_increment=True)
    ghost_id = ForeignKeyField(to=FkcGhost, related_name="fkc_ghost_children", constraint=True)


_CHILDREN = ("fkc_plain", "fkc_noindex", "fkc_cascade", "fkc_setnull", "fkc_restrict",
             "fkc_noaction", "fkc_ghost_child", "fkc_book", "fkc_mig")
_PARENTS = ("fkc_parent", "fkc_ghost", "fkc_author")


# ── Real-engine helpers ─────────────────────────────────────────────────────
def _connect(engine, tmp_path):
    for name, url, user, password in _matrix(str(tmp_path / "fkc.db")):
        if name == engine:
            return Database(url, user, password)
    raise AssertionError(f"{engine} is not configured")


def _drop(db, table):
    try:
        if db.table_exists(table):
            db.execute(f"DROP TABLE {table}")
            db.commit()
    except Exception:
        db.rollback()


@pytest.fixture
def db_for(tmp_path):
    opened = []

    def _open(engine):
        db = _connect(engine, tmp_path)
        bind_database(db)
        for table in _CHILDREN + _PARENTS:
            _drop(db, table)
        opened.append(db)
        return db

    yield _open
    for db in opened:
        for table in _CHILDREN + _PARENTS:
            _drop(db, table)
        db.close()


def _scalar(row):
    return next(iter(row.values())) if row else None


def _indexes_on(db, engine, table, column):
    """Index names on table(column), read from the engine's catalogue."""
    if engine == "sqlite":
        rows = db.fetch(
            "SELECT il.name AS n FROM pragma_index_list(?) il "
            "JOIN pragma_index_info(il.name) ii WHERE ii.name = ?", [table, column]).records
    elif engine == "postgres":
        rows = db.fetch(
            "SELECT i.relname AS n FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
            "JOIN pg_class t ON t.oid = x.indrelid JOIN pg_attribute a ON a.attrelid = t.oid "
            "AND a.attnum = ANY(x.indkey) WHERE t.relname = ? AND a.attname = ? "
            "AND t.relnamespace = to_regnamespace(current_schema())::oid", [table, column]).records
    elif engine == "mysql":
        rows = db.fetch(
            "SELECT index_name AS n FROM information_schema.statistics WHERE "
            "table_schema = DATABASE() AND table_name = ? AND column_name = ?", [table, column]).records
    elif engine == "mssql":
        rows = db.fetch(
            "SELECT i.name AS n FROM sys.indexes i JOIN sys.index_columns ic ON "
            "ic.object_id = i.object_id AND ic.index_id = i.index_id JOIN sys.columns c ON "
            "c.object_id = ic.object_id AND c.column_id = ic.column_id "
            "WHERE i.object_id = OBJECT_ID(?) AND c.name = ?", [table, column]).records
    else:
        rows = db.fetch(
            "SELECT TRIM(s.RDB$INDEX_NAME) AS n FROM RDB$INDEX_SEGMENTS s JOIN RDB$INDICES i "
            "ON i.RDB$INDEX_NAME = s.RDB$INDEX_NAME WHERE i.RDB$RELATION_NAME = ? "
            "AND TRIM(s.RDB$FIELD_NAME) = ?", [table.upper(), column.upper()]).records
    return sorted(str(_scalar(r)).strip().lower() for r in rows)


def _fk_delete_rules(db, engine, table):
    """ON DELETE rule of every FOREIGN KEY on table, from the engine's catalogue."""
    if engine == "sqlite":
        rows = db.fetch("SELECT on_delete AS r FROM pragma_foreign_key_list(?)", [table]).records
    elif engine == "firebird":
        rows = db.fetch(
            "SELECT TRIM(rc.RDB$DELETE_RULE) AS r FROM RDB$RELATION_CONSTRAINTS c "
            "JOIN RDB$REF_CONSTRAINTS rc ON rc.RDB$CONSTRAINT_NAME = c.RDB$CONSTRAINT_NAME "
            "WHERE c.RDB$RELATION_NAME = ? AND c.RDB$CONSTRAINT_TYPE = 'FOREIGN KEY'",
            [table.upper()]).records
    else:
        scope = {"postgres": "current_schema()", "mysql": "DATABASE()", "mssql": "SCHEMA_NAME()"}[engine]
        rows = db.fetch(
            "SELECT rc.delete_rule AS r FROM information_schema.referential_constraints rc "
            "JOIN information_schema.table_constraints tc ON tc.constraint_name = rc.constraint_name "
            "AND tc.constraint_schema = rc.constraint_schema WHERE tc.table_name = ? "
            f"AND tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = {scope}", [table]).records
    return [str(_scalar(r)).strip().upper() for r in rows]


def _save(model):
    """True when the engine accepted the row, False when it refused it."""
    try:
        return bool(model.save())
    except Exception:
        model._get_db().rollback()
        return False


def _run(db, sql, params=None):
    """True when the engine ran the statement, False when it refused it."""
    try:
        db.execute(sql, params or [])
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False


def _count(db, table, where="1=1", params=None):
    return int(_scalar(db.fetch_one(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}", params or [])))


def _parent(name="p"):
    parent = FkcParent(name=name)
    assert parent.save()
    return parent


def _with_children(db, model, n=2):
    FkcParent.create_table()
    assert model.create_table() is True
    parent = _parent()
    for _ in range(n):
        assert _save(model(parent_id=parent.id))
    return parent


# ── fk-index-by-default ─────────────────────────────────────────────────────
@pytest.mark.parametrize("engine", ENGINES)
def test_fk_column_is_indexed_by_default(engine, db_for):
    db = db_for(engine)
    assert FkcParent.create_table() is True
    assert FkcPlain.create_table() is True
    assert _indexes_on(db, engine, "fkc_plain", "parent_id") == ["idx_fkc_plain_parent_id"]


@pytest.mark.parametrize("engine", ENGINES)
def test_index_false_creates_no_index(engine, db_for):
    db = db_for(engine)
    assert FkcParent.create_table() is True
    assert FkcNoIndex.create_table() is True
    assert db.table_exists("fkc_noindex")
    assert _indexes_on(db, engine, "fkc_noindex", "parent_id") == []


@pytest.mark.parametrize("engine", ENGINES)
def test_create_index_if_not_exists_is_idempotent_in_migrations(engine, db_for, tmp_path):
    db = db_for(engine)
    folder = tmp_path / f"migrations_{engine}"
    folder.mkdir()
    stamp = f"{int(time.time() * 1000)}{ENGINES.index(engine)}"
    index_sql = "CREATE INDEX IF NOT EXISTS idx_fkc_mig_parent_id ON fkc_mig (parent_id);\n"
    (folder / f"{stamp}1_fkc_mig_table.sql").write_text(
        "CREATE TABLE fkc_mig (id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER);\n" + index_sql)
    (folder / f"{stamp}2_fkc_mig_again.sql").write_text(index_sql)
    applied = Migration(db, str(folder)).migrate()
    assert len(applied) == 2
    assert _indexes_on(db, engine, "fkc_mig", "parent_id") == ["idx_fkc_mig_parent_id"]


def test_index_name_follows_the_fixture_rule():
    # foreign_key_contract.json index_name: the same bytes in all four frameworks
    # (PHP and Ruby pin the same long-form hash).
    assert fk_index_name("fkc_plain", "parent_id") == "idx_fkc_plain_parent_id"
    assert fk_index_name("public.posts", "user_id") == "idx_public_posts_user_id"
    long = fk_index_name("customer_subscription_billing_history_entries", "billing_account_reference_id")
    assert long == "idx_customer_subscription_billing_history_entries_bill_0ec3003f"
    assert len(long) == 63


# ── fk-constraint-opt-in ────────────────────────────────────────────────────
@pytest.mark.parametrize("engine", ENGINES)
def test_default_field_emits_no_constraint(engine, db_for):
    db = db_for(engine)
    assert FkcParent.create_table() is True
    assert FkcPlain.create_table() is True
    assert _fk_delete_rules(db, engine, "fkc_plain") == []
    # The engine accepts an orphan: nothing references fkc_parent.
    assert _save(FkcPlain(parent_id=999999))
    assert _count(db, "fkc_plain", "parent_id = ?", [999999]) == 1


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_opted_in_constraint_refuses_orphan_insert(engine, db_for):
    db = db_for(engine)
    assert FkcParent.create_table() is True
    assert FkcCascade.create_table() is True
    assert _fk_delete_rules(db, engine, "fkc_cascade") == ["CASCADE"]
    assert _save(FkcCascade(parent_id=999999)) is False
    assert _count(db, "fkc_cascade") == 0
    parent = _parent()
    assert _save(FkcCascade(parent_id=parent.id))
    assert _count(db, "fkc_cascade", "parent_id = ?", [parent.id]) == 1


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_on_delete_cascade_deletes_children(engine, db_for):
    db = db_for(engine)
    parent = _with_children(db, FkcCascade)
    assert _run(db, "DELETE FROM fkc_parent WHERE id = ?", [parent.id])
    assert _count(db, "fkc_cascade", "parent_id = ?", [parent.id]) == 0
    assert _count(db, "fkc_cascade") == 0


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_on_delete_set_null_clears_the_reference(engine, db_for):
    db = db_for(engine)
    parent = _with_children(db, FkcSetNull)
    assert _fk_delete_rules(db, engine, "fkc_setnull") == ["SET NULL"]
    assert _run(db, "DELETE FROM fkc_parent WHERE id = ?", [parent.id])
    assert _count(db, "fkc_setnull") == 2
    assert _count(db, "fkc_setnull", "parent_id IS NULL") == 2


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_on_delete_restrict_refuses_parent_delete(engine, db_for):
    db = db_for(engine)
    parent = _with_children(db, FkcRestrict)
    # MSSQL has no RESTRICT; the adapter writes NO ACTION, which it checks at once.
    assert _fk_delete_rules(db, engine, "fkc_restrict") == (
        ["NO ACTION"] if engine == "mssql" else ["RESTRICT"])
    assert _run(db, "DELETE FROM fkc_parent WHERE id = ?", [parent.id]) is False
    assert _count(db, "fkc_parent", "id = ?", [parent.id]) == 1
    assert _count(db, "fkc_restrict", "parent_id = ?", [parent.id]) == 2


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_on_delete_default_no_action_refuses_parent_delete(engine, db_for):
    db = db_for(engine)
    parent = _with_children(db, FkcNoAction)
    assert _fk_delete_rules(db, engine, "fkc_noaction") == ["NO ACTION"]
    assert _run(db, "DELETE FROM fkc_parent WHERE id = ?", [parent.id]) is False
    assert _count(db, "fkc_parent", "id = ?", [parent.id]) == 1
    assert _count(db, "fkc_noaction", "parent_id = ?", [parent.id]) == 2


# Defined only where the engine is configured, like every engine case here
# (the db_engine_matrix pattern): a run without MySQL or Firebird collects
# nothing for it instead of skipping. CI's firebird job runs the Firebird cases.
if "mysql" in ENGINES:
    def test_mysql_constraint_leaves_exactly_one_index(db_for):
        db = db_for("mysql")
        assert FkcParent.create_table() is True
        assert FkcCascade.create_table() is True
        assert _fk_delete_rules(db, "mysql", "fkc_cascade") == ["CASCADE"]
        # InnoDB made its own index for the constraint; it drops it once ours exists.
        assert _indexes_on(db, "mysql", "fkc_cascade", "parent_id") == ["idx_fkc_cascade_parent_id"]


if "firebird" in ENGINES:
    def test_firebird_constraint_raises_at_create_table(db_for):
        db = db_for("firebird")
        assert FkcParent.create_table() is True
        with pytest.raises(ForeignKeyNotSupportedError, match="Firebird"):
            FkcCascade.create_table()
        assert not db.table_exists("fkc_cascade")
        # The index still applies on Firebird without the constraint.
        assert FkcPlain.create_table() is True
        assert _indexes_on(db, "firebird", "fkc_plain", "parent_id") == ["idx_fkc_plain_parent_id"]


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_missing_referenced_table_fails_clearly(engine, db_for):
    db = db_for(engine)
    assert not db.table_exists("fkc_ghost")
    assert FkcGhostChild.create_table() is False
    assert not db.table_exists("fkc_ghost_child")
    # Parents first, and it works.
    assert FkcGhost.create_table() is True
    assert FkcGhostChild.create_table() is True
    assert _fk_delete_rules(db, engine, "fkc_ghost_child") == ["NO ACTION"]


# ── fk-on-delete-validation (pure: the definition raises, no engine) ─────────
def test_unknown_on_delete_raises_at_definition():
    with pytest.raises(ValueError, match="cascade, set null, restrict, no action"):
        ForeignKeyField(to=FkcParent, constraint=True, on_delete="explode")
    for spelling in ("CASCADE", "set_null", "Set Null", "restrict", "no_action"):
        assert ForeignKeyField(to=FkcParent, constraint=True, on_delete=spelling).on_delete


def test_on_delete_without_constraint_raises():
    with pytest.raises(ValueError, match="read-side-only"):
        ForeignKeyField(to=FkcParent, on_delete="cascade")


def test_set_null_on_required_column_raises():
    with pytest.raises(ValueError, match="set null"):
        ForeignKeyField(to=FkcParent, constraint=True, on_delete="set null", required=True)
    assert ForeignKeyField(to=FkcParent, constraint=True, on_delete="cascade", required=True)


# ── fk-generated-migration ──────────────────────────────────────────────────
@pytest.fixture
def project(tmp_path):
    old = os.getcwd()
    os.chdir(tmp_path)
    yield tmp_path
    os.chdir(old)


def _generate(fields_child, stamp):
    _gen_model("FkcAuthor", {"fields": "name:string", "_timestamp": f"{stamp}1"})
    _gen_model("FkcBook", {"fields": fields_child, "_timestamp": f"{stamp}2"})


@pytest.mark.parametrize("engine", ENGINES)
def test_generated_fk_migration_indexes_without_constraint(engine, db_for, project, capsys):
    db = db_for(engine)
    stamp = f"{int(time.time() * 1000)}{ENGINES.index(engine)}"
    # The child first: the generator warns that nothing creates fkc_author yet.
    _gen_model("FkcBook", {"fields": "title:string,author_id:fk:FkcAuthor", "_timestamp": f"{stamp}2"})
    assert "no migration creates it yet" in capsys.readouterr().out
    _gen_model("FkcAuthor", {"fields": "name:string", "_timestamp": f"{stamp}1"})
    model = (project / "src" / "orm" / "FkcBook.py").read_text()
    assert 'author_id = ForeignKeyField(to="FkcAuthor")' in model
    applied = Migration(db, "migrations").migrate()
    assert len(applied) == 2
    assert _indexes_on(db, engine, "fkc_book", "author_id") == ["idx_fkc_book_author_id"]
    assert _fk_delete_rules(db, engine, "fkc_book") == []


@pytest.mark.parametrize("engine", CONSTRAINT_ENGINES)
def test_generated_fk_migration_with_action_adds_constraint(engine, db_for, project):
    db = db_for(engine)
    stamp = f"{int(time.time() * 1000)}{ENGINES.index(engine)}"
    _generate("title:string,author_id:fk:FkcAuthor:cascade", stamp)
    model = (project / "src" / "orm" / "FkcBook.py").read_text()
    assert 'ForeignKeyField(to="FkcAuthor", constraint=True, on_delete="cascade")' in model
    assert len(Migration(db, "migrations").migrate()) == 2
    assert _fk_delete_rules(db, engine, "fkc_book") == ["CASCADE"]
    assert _indexes_on(db, engine, "fkc_book", "author_id") == ["idx_fkc_book_author_id"]
    assert _run(db, "INSERT INTO fkc_book (title, author_id) VALUES (?, ?)", ["orphan", 999999]) is False


def test_generated_fk_with_unknown_action_writes_nothing(project, capsys):
    _gen_model("FkcBad", {"fields": "author_id:fk:FkcAuthor:explode"})
    assert "unknown foreign key action 'explode'" in capsys.readouterr().out
    assert not (project / "src" / "orm" / "FkcBad.py").exists()
    assert not (project / "migrations").exists() or not list((project / "migrations").iterdir())
