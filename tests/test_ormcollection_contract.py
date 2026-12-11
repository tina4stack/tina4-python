# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ORM ModelCollection - the runner for ormcollection_contract.json (ADR-0064).

tests/fixtures/ormcollection_contract.json is a byte-for-byte copy of
tina4-documentation/plan/v3/fixtures/ormcollection_contract.json. The table, the
seed and every call come from it; the PHP, Ruby and Node runners read the same
bytes and carry the same case names.

Every case runs on a real SQLite FILE and on the real PostgreSQL named by
TINA4_TEST_PG_URL. The table is filled with plain INSERTs, never through the ORM
under test. NO MOCKS.

Mutation-proved: returning len(page) as the collection total turns "where total
is outside pagination" red; dropping the soft-delete filter from where() turns
"the live total excludes soft deleted rows" red.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest

from tina4_python.database import Database
from tina4_python.orm import ORM, IntegerField, ModelCollection, StringField, bind_database

CONTRACT = json.loads(
    (Path(__file__).parent / "fixtures" / "ormcollection_contract.json").read_text(encoding="utf-8")
)
CALLS = {call["name"]: call for call in CONTRACT["calls"]}
PK_CALLS = {call["name"]: call for call in CONTRACT["pk_calls"]}
TABLE = CONTRACT["table"]
SCALARS = ("page", "per_page", "total_pages", "limit", "offset")


class OrmCollItem(ORM):
    table_name = TABLE
    soft_delete = True
    id = IntegerField(primary_key=True)
    name = StringField()
    category = StringField()
    is_deleted = IntegerField(default=0)


def _seed_rows():
    rows = []
    for block in CONTRACT["seed"]:
        for row_id in range(block["from"], block["to"] + 1):
            rows.append([row_id, f"{block['name_prefix']}{row_id}", block["category"], block["is_deleted"]])
    return rows


def _connect(engine, tmp_path):
    if engine == "sqlite":
        return Database(f"sqlite:///{tmp_path / 'ormcollection.db'}")
    url = os.environ.get("TINA4_TEST_PG_URL", "")
    if not url:
        pytest.skip("[needs:postgres] TINA4_TEST_PG_URL is not set")
    return Database(url, os.environ.get("TINA4_TEST_PG_USERNAME", ""), os.environ.get("TINA4_TEST_PG_PASSWORD", ""))


@pytest.fixture(params=CONTRACT["engines"])
def db(request, tmp_path):
    database = _connect(request.param, tmp_path)
    with contextlib.suppress(Exception):
        database.execute(f"DROP TABLE IF EXISTS {TABLE}")
        database.commit()
    database.execute(CONTRACT["ddl"])
    database.execute_many(
        f"INSERT INTO {TABLE} (id, name, category, is_deleted) VALUES (?, ?, ?, ?)", _seed_rows()
    )
    database.commit()
    bind_database(database)
    try:
        yield database
    finally:
        with contextlib.suppress(Exception):
            database.execute(f"DROP TABLE IF EXISTS {TABLE}")
            database.commit()
        database.close()


def _run(call):
    method, limit, offset = call["method"], call["limit"], call["offset"]
    if method == "where":
        return OrmCollItem.where(call["filter"], call["params"], limit=limit, offset=offset)
    if method == "select":
        return OrmCollItem.select(call["sql"], call["params"], limit=limit, offset=offset)
    if method == "find_filter":
        return OrmCollItem.find(call["filter_map"], limit=limit, offset=offset)
    if method == "all":
        return OrmCollItem.all(limit=limit, offset=offset)
    if method == "with_trashed":
        return OrmCollItem.with_trashed(call["filter"], call["params"], limit=limit, offset=offset)
    raise AssertionError(f"unknown method in fixture: {method}")


def _check(db, name):
    call = CALLS[name]
    expect = call["expect"]
    rows = _run(call)
    assert isinstance(rows, ModelCollection) and isinstance(rows, list), type(rows)
    assert len(rows) == expect["length"], f"{name}: page length"
    assert rows.get_total_records() == expect["total"], f"{name}: get_total_records()"

    envelope = rows.to_paginate()
    assert sorted(envelope) == sorted(CONTRACT["envelope_keys"]), sorted(envelope)
    assert envelope["total"] == expect["total"]
    for key in SCALARS:
        assert envelope[key] == expect[key], f"{name}: {key} = {envelope[key]}, want {expect[key]}"
    assert len(envelope["records"]) == expect["length"]
    for record in envelope["records"]:
        assert isinstance(record, dict) and not isinstance(record, ORM)
        assert sorted(record) == sorted(CONTRACT["model_keys"]), sorted(record)
    return rows, envelope


# ---------------------------------------------- total is outside pagination

def test_where_total_is_outside_pagination(db):
    _check(db, "where total is outside pagination")


def test_the_last_partial_page(db):
    _check(db, "the last partial page")


def test_an_empty_page_still_reports_the_total(db):
    _check(db, "an empty page still reports the total")


def test_zero_matches_report_a_zero_total(db):
    _check(db, "zero matches report a zero total")


# ------------------------------------------- every reader carries the total

def test_select_carries_the_total(db):
    _check(db, "select carries the total")


def test_find_with_a_filter_carries_the_total(db):
    _check(db, "find with a filter carries the total")


def test_all_carries_the_live_table_total(db):
    _check(db, "all carries the live table total")


# ----------------------------------------------------------- soft delete

def test_the_live_total_excludes_soft_deleted_rows(db):
    rows, _ = _check(db, "the live total excludes soft deleted rows")
    assert all(row.is_deleted == 0 for row in rows)


def test_with_trashed_counts_soft_deleted_rows(db):
    _check(db, "with trashed counts soft deleted rows")


# ------------------------------------------- the envelope matches db.fetch

def test_the_envelope_matches_db_fetch_to_paginate(db):
    for name, call in CALLS.items():
        rows = _run(call)
        orm = rows.to_paginate()
        raw = db.fetch(call["fetch_sql"], call.get("params", []), limit=call["limit"], offset=call["offset"]).to_paginate()
        assert sorted(orm) == sorted(raw), f"{name}: key sets differ"
        for key in ("total",) + SCALARS:
            assert orm[key] == raw[key], f"{name}: {key} orm={orm[key]} fetch={raw[key]}"
        assert len(orm["records"]) == len(raw["records"]), name
        for record, row in zip(orm["records"], raw["records"]):
            assert sorted(record) == sorted(row), f"{name}: record keys {sorted(record)} vs {sorted(row)}"


# ------------------------------------------------------- list compatibility

def test_the_collection_is_list_compatible(db):
    rows = _run(CALLS["where total is outside pagination"])
    assert isinstance(rows, list)
    assert len(rows) == 20
    assert isinstance(rows[0], OrmCollItem)
    assert [row.id for row in rows] == [row.id for row in iter(rows)]
    assert len(rows[2:5]) == 3 and isinstance(rows[2:5][0], OrmCollItem)
    encoded = json.loads(json.dumps([row.to_dict() for row in rows]))
    assert len(encoded) == 20 and sorted(encoded[0]) == sorted(CONTRACT["model_keys"])


# ---------------------------------------------- find(pk) stays a single model

def _find_pk(name):
    call = PK_CALLS[name]
    found = OrmCollItem.find(call["pk"])
    if call["expect"] is None:
        assert found is None, f"{name}: got {found!r}"
        return
    assert isinstance(found, OrmCollItem) and not isinstance(found, list), type(found)
    assert found.id == call["pk"]
    assert found.name == call["expect"]["name"]
    assert found.category == call["expect"]["category"]


def test_find_by_primary_key_returns_one_model(db):
    _find_pk("find by primary key returns one model")


def test_find_by_a_missing_primary_key_returns_null(db):
    _find_pk("find by a missing primary key returns null")


def test_find_by_a_soft_deleted_primary_key_returns_null(db):
    _find_pk("find by a soft deleted primary key returns null")


# ----------------------------------------------- Python: with_count is gone

def test_where_with_count_is_rejected(db):
    with pytest.raises(TypeError):
        OrmCollItem.where("category = ?", ["books"], with_count=True)
