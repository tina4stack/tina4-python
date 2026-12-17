# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# PAGE-DEC-01 pagination clamp + cap - feature 24 (pagination_contract.json).
# Completed in 3.13.171 with the lower bounds and the 2^53-1 offset ceiling.
#
# The audit's PAGE-NEGATIVE-OFFSET finding: `page < 1` was NOT clamped in the
# AutoCrud list handler, so `offset = (page - 1) * per_page` handed the driver a
# NEGATIVE offset - a hard ERROR on PostgreSQL ("OFFSET must not be negative")
# and a silent 0-offset on SQLite (still wrong: the envelope reported page:0).
# PAGE-NO-MAX-LIMIT: an oversized ?limit=/?per_page= was honoured verbatim - a
# client could request the whole table in one query.
#
# PAGE-DEC-01 (OWNER-DECISIONS.md Batch 4): clamp page >= 1 (so offset is never
# negative) and cap the per-page size at MAX_PER_PAGE (100 - the same row cap
# ORM.all()/db.fetch() already default to, and Node's own DEFAULT_ROW_CAP).
#
# Real SQLite (always) + real PostgreSQL :55432 tina4/tina4 (when reachable,
# TINA4_TEST_PG_* to relocate) through the REAL AutoCrud list handler via
# TestClient -> the real ASGI front controller. No mocks. The page=0 case is
# the one that matters on PostgreSQL: before the fix it is a genuine driver
# ERROR, not just a wrong number.
#
# Mutation-proof (manual): revert the `page = max(1, page)` clamp in
# tina4_python/crud/__init__.py and `test_page_zero_clamps_to_page_one`'s
# postgres parametrisation goes RED with "OFFSET must not be negative" surfaced
# through the response; restore the clamp and it is GREEN again.
import os
import socket
from urllib.parse import urlsplit

import pytest

from tina4_python.crud import AutoCrud
from tina4_python.core.router import Router
from tina4_python.database import Database
from tina4_python.orm.model import ORM, bind_database
import tina4_python.orm.model as orm_model
from tina4_python.orm.fields import IntegerField, StringField
from tina4_python.test_client import TestClient


def _pg_url() -> str:
    """The canonical TINA4_TEST_PG_URL (ADR-0038); CI's coordinate is the fallback."""
    url = (os.environ.get("TINA4_TEST_PG_URL") or "").strip()
    if url:
        return url
    host = os.environ.get("TINA4_TEST_PG_HOST", "127.0.0.1")
    port = os.environ.get("TINA4_TEST_PG_PORT", "55432")
    user = os.environ.get("TINA4_TEST_PG_USERNAME", "tina4")
    pwd = os.environ.get("TINA4_TEST_PG_PASSWORD", "tina4")
    name = os.environ.get("TINA4_TEST_PG_DB", "tina4_py")
    return f"postgresql://{user}:{pwd}@{host}:{port}/{name}"


def _pg_reachable() -> bool:
    parts = urlsplit(_pg_url())
    try:
        with socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 5432), timeout=2.0):
            return True
    except OSError:
        return False


# PostgreSQL is ALWAYS a parameter. When it is unreachable the case SKIPS with
# a [needs:postgres] tag, and the conftest gate turns that skip into a FAILURE
# under TINA4_REQUIRE_SERVICES whenever TINA4_TEST_PG_URL is set (CI and the
# lab) - the engine that actually rejects a negative or out-of-range OFFSET is
# never silently dropped from the run.
_DB_PARAMS = ["sqlite", "postgres"]

# The offset ceiling, 2^53-1: the largest integer every runtime in the family
# (JavaScript's Number included) holds exactly, inside PostgreSQL's bigint.
MAX_OFFSET = 9007199254740991


@pytest.fixture(autouse=True)
def clear_state():
    Router.clear()
    AutoCrud.clear()
    yield
    Router.clear()
    AutoCrud.clear()
    orm_model._database = None


@pytest.fixture(params=_DB_PARAMS)
def db(request, tmp_path):
    """A real, bound Database with a fresh `page_clamp_widget` table.

    Parametrised over SQLite (always) and PostgreSQL (when TINA4_TEST_PG_HOST
    is reachable) so the negative-offset proof runs against the engine that
    actually rejects it.
    """
    if request.param == "sqlite":
        database = Database(f"sqlite:///{tmp_path}/pageclamp.db")
    else:
        if not _pg_reachable():
            pytest.skip(f"[needs:postgres] no reachable PostgreSQL at {urlsplit(_pg_url()).netloc.rsplit('@', 1)[-1]}")
        database = Database(_pg_url())

    database.execute("DROP TABLE IF EXISTS page_clamp_widget")
    database.commit()
    bind_database(database)
    yield database

    try:
        database.execute("DROP TABLE IF EXISTS page_clamp_widget")
        database.commit()
    except Exception:
        pass
    database.close()


def _make_model():
    class PageClampWidget(ORM):
        table_name = "page_clamp_widget"
        id = IntegerField(primary_key=True, auto_increment=True)
        name = StringField(required=True)

    return PageClampWidget


def test_page_zero_clamps_to_page_one(db):
    """page=0 (or negative) never produces a negative offset to the driver.

    Before PAGE-DEC-01 this was a hard error on PostgreSQL and a silent-wrong
    envelope (page:0) on SQLite. After the fix, both engines return 200 with
    page:1, offset:0 - the full row set, never truncated.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    for bad_page in ("0", "-3"):
        resp = TestClient().get(f"/api/page_clamp_widget?page={bad_page}&per_page=10")
        assert resp.status == 200, (
            f"page={bad_page} must not error (got {resp.status}): {resp.text()}"
        )
        body = resp.json()
        assert body["page"] == 1, f"page={bad_page} -> envelope page {body['page']}, want 1"
        assert body["offset"] == 0, f"page={bad_page} -> envelope offset {body['offset']}, want 0"
        assert len(body["records"]) == 5


def test_oversized_per_page_is_capped(db):
    """An oversized ?per_page=/?limit= is capped at MAX_PER_PAGE (100) - the
    envelope's per_page/limit report the CAP, never the requested huge value."""
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    resp = TestClient().get("/api/page_clamp_widget?per_page=1000000")
    assert resp.status == 200
    body = resp.json()
    assert body["per_page"] == 100, f"got per_page={body['per_page']}"
    assert body["limit"] == 100, f"got limit={body['limit']}"

    # The alternate ?limit= spelling (no ?page=) takes the same cap.
    resp2 = TestClient().get("/api/page_clamp_widget?limit=999999")
    assert resp2.status == 200
    body2 = resp2.json()
    assert body2["limit"] == 100, f"got limit={body2['limit']}"
    assert body2["per_page"] == 100, f"got per_page={body2['per_page']}"


def test_negative_offset_clamps_to_zero(db):
    """A direct ?offset=-5 is clamped to 0 before it reaches SQL (PAGE-DEC-01).

    The page/per_page path already forced offset >= 0 via the page clamp, but a
    direct ?offset=-5 on the limit/offset path slipped a NEGATIVE offset straight
    to the driver - a hard "OFFSET must not be negative" on PostgreSQL, a
    silent-wrong page on SQLite. After the fix both engines return 200 with
    offset 0 (page 1) and the full row set.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    for bad_offset in ("-5", "-100"):
        resp = TestClient().get(f"/api/page_clamp_widget?offset={bad_offset}&limit=10")
        assert resp.status == 200, (
            f"offset={bad_offset} must not error (got {resp.status}): {resp.text()}"
        )
        body = resp.json()
        assert body["offset"] == 0, f"offset={bad_offset} -> envelope offset {body['offset']}, want 0"
        assert body["page"] == 1, f"offset={bad_offset} -> envelope page {body['page']}, want 1"
        assert len(body["records"]) == 5


def test_zero_or_negative_limit_clamps_to_one(db):
    """A direct ?limit=0 (or negative) is clamped to 1 before it reaches SQL (PAGE-DEC-01).

    Measured on v3 before the fix, ?limit=0 read the WHOLE table - a bypass of
    the MAX_PER_PAGE cap - and a negative limit did the same. After the fix the
    endpoint returns 200 with limit 1 - the smallest sane page - never limit 0.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    for bad_limit in ("0", "-5"):
        resp = TestClient().get(f"/api/page_clamp_widget?limit={bad_limit}")
        assert resp.status == 200, (
            f"limit={bad_limit} must not error (got {resp.status}): {resp.text()}"
        )
        body = resp.json()
        assert body["limit"] == 1, f"limit={bad_limit} -> envelope limit {body['limit']}, want 1"
        assert body["per_page"] == 1, f"limit={bad_limit} -> envelope per_page {body['per_page']}, want 1"
        assert len(body["records"]) == 1, f"limit={bad_limit} -> {len(body['records'])} records, want 1"
        assert body["total"] == 5, f"total must stay the true count: got {body['total']}"


def test_per_page_zero_on_page_path_clamps_to_one(db):
    """?page=2&per_page=0 (or negative) clamps per_page to 1 on the page path.

    The page/per_page path has its own floor, separate from the limit/offset
    path's, so it needs its own case: before the fix per_page=0 reached SQL as
    LIMIT 0 (offset (2-1)*0 = 0) and a negative per_page derived a NEGATIVE
    offset. After it, page 2 of a one-row page is the second row.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    for bad_per_page in ("0", "-5"):
        resp = TestClient().get(f"/api/page_clamp_widget?page=2&per_page={bad_per_page}&sort=id")
        assert resp.status == 200, (
            f"per_page={bad_per_page} must not error (got {resp.status}): {resp.text()}"
        )
        body = resp.json()
        assert body["per_page"] == 1, f"per_page={bad_per_page} -> envelope per_page {body['per_page']}, want 1"
        assert body["limit"] == 1, f"per_page={bad_per_page} -> envelope limit {body['limit']}, want 1"
        assert body["page"] == 2, f"per_page={bad_per_page} -> envelope page {body['page']}, want 2"
        assert body["offset"] == 1, f"per_page={bad_per_page} -> envelope offset {body['offset']}, want 1"
        assert [r["name"] for r in body["records"]] == ["w1"], body["records"]
        assert body["total"] == 5


def test_offset_with_zero_limit_is_not_an_error(db):
    """?offset=7&limit=0 is a one-row page at offset 7, never an error.

    The page is derived as offset // limit + 1, so a zero limit that reached
    that division unfloored would raise ZeroDivisionError - a 500. Ten rows,
    so offset 7 lands on a real row (w7).
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(10)])
    db.commit()
    AutoCrud.register(Widget)

    resp = TestClient().get("/api/page_clamp_widget?offset=7&limit=0&sort=id")
    assert resp.status == 200, f"offset=7&limit=0 must not error (got {resp.status}): {resp.text()}"
    body = resp.json()
    assert body["limit"] == 1, f"got limit={body['limit']}"
    assert body["offset"] == 7, f"got offset={body['offset']}"
    assert body["page"] == 8, f"got page={body['page']}"
    assert [r["name"] for r in body["records"]] == ["w7"], body["records"]
    assert body["total"] == 10


def test_non_numeric_limit_falls_back_to_default(db):
    """?limit=abc falls back to the default page size (10), never 1 and never a 500."""
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(12)])
    db.commit()
    AutoCrud.register(Widget)

    resp = TestClient().get("/api/page_clamp_widget?limit=abc")
    assert resp.status == 200, f"limit=abc must not error (got {resp.status}): {resp.text()}"
    body = resp.json()
    assert body["limit"] == 10, f"got limit={body['limit']}"
    assert body["per_page"] == 10, f"got per_page={body['per_page']}"
    assert body["offset"] == 0, f"got offset={body['offset']}"
    assert len(body["records"]) == 10, f"got {len(body['records'])} records"
    assert body["total"] == 12


def test_huge_offset_clamps(db):
    """An offset past 2^53-1 clamps to 9007199254740991, never a 500.

    Before the fix ?offset=99999999999999999999 reached the driver verbatim:
    OverflowError binding it on SQLite, "bigint out of range" on PostgreSQL.
    The page path derives the same overflow from a huge ?page=, so both
    spellings are checked. The envelope reports the clamped offset and the page
    derived from it; the true total is untouched and the page is empty.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    for query in ("offset=99999999999999999999&limit=10", "page=99999999999999999999&limit=10"):
        resp = TestClient().get(f"/api/page_clamp_widget?{query}")
        assert resp.status == 200, f"{query} must not error (got {resp.status}): {resp.text()}"
        body = resp.json()
        assert body["offset"] == MAX_OFFSET, f"{query} -> offset {body['offset']}, want {MAX_OFFSET}"
        assert body["limit"] == 10, f"{query} -> limit {body['limit']}"
        assert body["page"] == MAX_OFFSET // 10 + 1, f"{query} -> page {body['page']}"
        assert body["records"] == [], f"{query} -> {len(body['records'])} records"
        assert body["total"] == 5, f"{query} -> total {body['total']}"


def test_huge_offset_with_limit_one_reports_a_representable_page(db):
    """?offset=<huge>&limit=1 answers 200 with page 9007199254740991, never a 500.

    The offset clamps to 2^53-1, and with a one-row page floor(offset / limit) + 1
    is 2^53 - one past the largest integer JSON carries exactly, so the strict
    response encoder refused the envelope. PAGE-DEC-01 (clamp, never refuse):
    the reported page is capped at 2^53-1 as well. Both spellings: a direct
    ?offset= and a huge ?page=.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": f"w{i}"} for i in range(5)])
    db.commit()
    AutoCrud.register(Widget)

    for query in ("offset=99999999999999999999&limit=1", "page=99999999999999999999&limit=1"):
        resp = TestClient().get(f"/api/page_clamp_widget?{query}")
        assert resp.status == 200, f"{query} must not error (got {resp.status}): {resp.text()}"
        body = resp.json()
        assert body["offset"] == MAX_OFFSET, f"{query} -> offset {body['offset']}"
        assert body["limit"] == 1, f"{query} -> limit {body['limit']}"
        assert body["page"] == MAX_OFFSET, f"{query} -> page {body['page']}, want {MAX_OFFSET}"
        assert body["records"] == [], f"{query} -> {len(body['records'])} records"
        assert body["total"] == 5, f"{query} -> total {body['total']}"


def test_to_paginate_caps_a_huge_page(db):
    """to_paginate() caps the page at 2^53-1 for a direct caller too.

    Both envelope producers - DatabaseResult (db.fetch) and ModelCollection (the
    ORM reads) - derive page = floor(offset / limit) + 1, so both are capped and
    both are pinned here. Python's AutoCrud derives its own page (the case
    above); this keeps the direct callers at parity with PHP/Ruby/Node.
    """
    Widget = _make_model()
    Widget.create_table()
    db.commit()
    db.insert("page_clamp_widget", [{"name": "w0"}])
    db.commit()

    envelope = db.fetch("SELECT * FROM page_clamp_widget", limit=1, offset=MAX_OFFSET).to_paginate()
    assert envelope["page"] == MAX_OFFSET, f"got page {envelope['page']}"
    assert envelope["offset"] == MAX_OFFSET
    assert envelope["records"] == []

    collected = Widget.all(limit=1, offset=MAX_OFFSET).to_paginate()
    assert collected["page"] == MAX_OFFSET, f"ModelCollection got page {collected['page']}"
    assert collected["offset"] == MAX_OFFSET
    assert collected["records"] == []
