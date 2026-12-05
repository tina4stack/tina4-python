# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""AutoCrud ``secure_reads``: an opt-in token requirement on the read routes.

ADR-0094, as amended on 2026-12-05: ``AutoCrud.register(..., secure_reads=True)``
and ``AutoCrud.discover(..., secure_reads=True)`` make the list and get-by-id
routes require a token, exactly as a ``@secured()`` route does, and the route
list and Swagger report them as secured. The default stays ``False``: reads are
public, with no change in behaviour.

NO MOCKS: a real SQLite file, real ORM models (one discovered from a real model
file on disk), real tokens, the real Router dispatched through the real front
controller by TestClient, and the real Swagger generator. Case names match
tina4-php, tina4-ruby and tina4-nodejs.
"""
from __future__ import annotations

import os
import sys
import textwrap

os.environ.setdefault("TINA4_SECRET", "autocrud-secure-reads-secret-0123456789abcdef")

import pytest

import tina4_python.orm.model as orm_model
from tina4_python.auth import get_token
from tina4_python.core.router import Router
from tina4_python.crud import AutoCrud
from tina4_python.database import Database
from tina4_python.orm import ORM, IntegerField, StringField
from tina4_python.swagger import Swagger
from tina4_python.test_client import TestClient


class SecureReadItem(ORM):
    table_name = "secure_read_item"
    id = IntegerField(primary_key=True, auto_increment=True)
    name = StringField()


@pytest.fixture
def database(tmp_path):
    database = Database(f"sqlite:///{tmp_path / 'secure_reads.db'}")
    for table in ("secure_read_item", "discovered_read_item"):
        database.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(50))")
        database.execute(f"INSERT INTO {table} (name) VALUES ('first row')")
    database.commit()
    SecureReadItem._db = database
    orm_model._database = database
    Router.clear()
    AutoCrud.clear()
    try:
        yield database
    finally:
        Router.clear()
        AutoCrud.clear()
        SecureReadItem._db = None
        orm_model._database = None
        database.close()


def _token() -> dict:
    return {"Authorization": f"Bearer {get_token({'sub': 'reader'})}"}


def _route(method: str, path: str) -> dict:
    matches = [r for r in Router.get_routes() if r["method"] == method and r["path"] == path]
    assert len(matches) == 1, matches
    return matches[0]


def test_autocrud_secure_reads_refuses_an_anonymous_list(database):
    AutoCrud.register(SecureReadItem, secure_reads=True)
    result = TestClient().get("/api/secure_read_item")
    assert result.status == 401
    assert b"first row" not in result.body


def test_autocrud_secure_reads_refuses_an_anonymous_get_by_id(database):
    AutoCrud.register(SecureReadItem, secure_reads=True)
    result = TestClient().get("/api/secure_read_item/1")
    assert result.status == 401
    assert b"first row" not in result.body


def test_autocrud_secure_reads_serves_an_authorised_read(database):
    AutoCrud.register(SecureReadItem, secure_reads=True)
    client = TestClient()
    listed = client.get("/api/secure_read_item", headers=_token())
    assert listed.status == 200
    assert [row["name"] for row in listed.json()["records"]] == ["first row"]
    one = client.get("/api/secure_read_item/1", headers=_token())
    assert one.status == 200
    assert one.json()["name"] == "first row"


def test_autocrud_secure_reads_is_reported_in_route_lists_and_swagger(database):
    AutoCrud.register(SecureReadItem, secure_reads=True)
    assert _route("GET", "/api/secure_read_item")["auth_required"] is True
    assert _route("GET", "/api/secure_read_item/{id}")["auth_required"] is True
    spec = Swagger().generate(Router.get_routes())
    for path in ("/api/secure_read_item", "/api/secure_read_item/{id}"):
        operation = spec["paths"][path]["get"]
        assert operation.get("security"), (path, operation)
        assert "401" in operation["responses"]


def test_autocrud_reads_stay_public_by_default(database):
    AutoCrud.register(SecureReadItem)
    client = TestClient()
    listed = client.get("/api/secure_read_item")
    assert listed.status == 200
    assert [row["name"] for row in listed.json()["records"]] == ["first row"]
    one = client.get("/api/secure_read_item/1")
    assert one.status == 200
    assert one.json()["name"] == "first row"
    assert _route("GET", "/api/secure_read_item")["auth_required"] is False
    spec = Swagger().generate(Router.get_routes())
    assert not spec["paths"]["/api/secure_read_item"]["get"].get("security")
    # Writes stay secure by default either way.
    assert client.post("/api/secure_read_item", json={"name": "x"}).status == 401


def test_autocrud_discover_honours_secure_reads(database, tmp_path):
    models = tmp_path / "secure_reads_models" / "orm"
    models.mkdir(parents=True)
    (models / "discovered_read_item.py").write_text(textwrap.dedent("""
        from tina4_python.orm import ORM, IntegerField, StringField

        class DiscoveredReadItem(ORM):
            table_name = "discovered_read_item"
            id = IntegerField(primary_key=True, auto_increment=True)
            name = StringField()
    """), encoding="utf-8")
    try:
        assert AutoCrud.discover(str(models), secure_reads=True) == ["DiscoveredReadItem"]
        client = TestClient()
        assert client.get("/api/discovered_read_item").status == 401
        assert client.get("/api/discovered_read_item/1").status == 401
        listed = client.get("/api/discovered_read_item", headers=_token())
        assert listed.status == 200
        assert [row["name"] for row in listed.json()["records"]] == ["first row"]
    finally:
        for name in [n for n in sys.modules if n.endswith("discovered_read_item")]:
            del sys.modules[name]
