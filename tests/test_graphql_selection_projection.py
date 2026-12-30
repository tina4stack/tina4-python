# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A selection set returns the selected fields, whatever the resolver hands back.

Same cases as tina4-ruby's spec/graphql_selection_projection_spec.rb, so the
four frameworks are held to one behaviour:

* a resolver returning ``db.fetch(...)`` (a DatabaseResult, the book's list-query
  example) came back as ONE object with every selected field null, though the
  field's type is a list. A result is now its rows;
* ORM records, ``Model.all()`` / ``Model.where()`` and a stored ``False`` keep
  working (they already did here; Ruby broke them);
* two GraphQL validation rules (spec 5.3.1 and 5.3.3) keep a response to the
  fields the schema declares. A field the type does not declare is refused,
  so a ``SELECT *`` resolver cannot be asked for a column the type leaves out
  (``hidden_hash`` below), and an object-typed field with no selection set is
  refused rather than sent whole.

Real SQLite file, real ORM, the real GraphQL engine, and a real route through
the real front controller (TestClient) for the HTTP cases. No doubles.
"""
from __future__ import annotations

import os

os.environ.setdefault("TINA4_SECRET", "gql-selection-secret-0123456789ab")

import pytest

from tina4_python.core.router import noauth, post
from tina4_python.database import Database
from tina4_python.graphql import GraphQL
from tina4_python.orm import ORM, BooleanField, IntegerField, StringField, bind_database
from tina4_python.test_client import TestClient


class GqlSelItem(ORM):
    table_name = "gql_sel_item"
    id = IntegerField(primary_key=True)
    name = StringField()
    secret_note = StringField()
    active = BooleanField()


ENDPOINT = "/gql-selection-projection"


@pytest.fixture
def gql(tmp_path):
    db = Database("sqlite:///" + str(tmp_path / "sel.db"))
    bind_database(db)
    db.execute(
        "CREATE TABLE gql_sel_item (id INTEGER PRIMARY KEY, name VARCHAR(20), secret_note VARCHAR(20), "
        "active BOOLEAN, hidden_hash VARCHAR(40))"
    )
    for row in [[1, "alpha", "s0", 1, "h-alpha"], [2, "bravo", "s1", 0, "h-bravo"]]:
        db.execute("INSERT INTO gql_sel_item (id, name, secret_note, active, hidden_hash) VALUES (?, ?, ?, ?, ?)", row)
    db.commit()

    engine = GraphQL()
    schema = engine.schema
    schema.from_orm(GqlSelItem)
    schema.add_query("viaFetch", {}, "[GqlSelItem]",
                     lambda r, a, c: db.fetch("SELECT * FROM gql_sel_item ORDER BY id"))
    schema.add_query("viaAll", {}, "[GqlSelItem]", lambda r, a, c: GqlSelItem.all())
    schema.add_query("viaWhere", {}, "[GqlSelItem]", lambda r, a, c: GqlSelItem.where("id > ?", [1]))
    schema.add_query("viaRecords", {}, "[GqlSelItem]",
                     lambda r, a, c: [GqlSelItem.find_by_id(1), GqlSelItem.find_by_id(2)])
    schema.add_query("viaFind", {}, "GqlSelItem", lambda r, a, c: GqlSelItem.find_by_id(1))
    # Rows holding a real False, the way a resolver maps DB rows.
    schema.add_query("viaRows", {}, "[GqlSelItem]", lambda r, a, c: [
        {**row, "active": row["active"] == 1}
        for row in db.fetch("SELECT * FROM gql_sel_item ORDER BY id").records
    ])
    schema.add_query("viaRow", {}, "GqlSelItem", lambda r, a, c: {"name": "bravo", "active": False})
    schema.add_query("itemCount", {}, "Int", lambda r, a, c: 2)

    @noauth()
    @post(ENDPOINT)
    async def _graphql(request, response):
        body = request.body or {}
        return response(engine.execute(body.get("query", ""), body.get("variables")))

    yield engine
    db.close()


def _data(gql, query, field):
    result = gql.execute(query)
    assert "errors" not in result, result
    return result["data"][field]


def _refused(gql, query, message):
    result = gql.execute(query)
    assert result["data"] is None, result
    assert [e["message"] for e in result["errors"]] == [message], result


def test_from_orm_list_and_single_queries_keep_to_the_selected_fields(gql):
    assert _data(gql, "{ gqlselitems { name } }", "gqlselitems") == [{"name": "alpha"}, {"name": "bravo"}]
    assert _data(gql, '{ gqlselitem(id: "1") { name } }', "gqlselitem") == {"name": "alpha"}


def test_database_result_is_projected_to_the_selected_fields(gql):
    assert _data(gql, "{ viaFetch { name } }", "viaFetch") == [{"name": "alpha"}, {"name": "bravo"}]


def test_orm_record_is_projected_to_the_selected_fields(gql):
    assert _data(gql, "{ viaFind { name } }", "viaFind") == {"name": "alpha"}
    assert _data(gql, "{ viaFind { secret_note } }", "viaFind") == {"secret_note": "s0"}


def test_each_record_in_a_model_collection_resolves_its_fields(gql):
    assert _data(gql, "{ viaAll { id name } }", "viaAll") == [{"id": 1, "name": "alpha"}, {"id": 2, "name": "bravo"}]
    assert _data(gql, "{ viaWhere { name } }", "viaWhere") == [{"name": "bravo"}]
    assert _data(gql, "{ viaRecords { name } }", "viaRecords") == [{"name": "alpha"}, {"name": "bravo"}]
    assert _data(gql, "{ viaRecords { secret_note } }", "viaRecords") == [{"secret_note": "s0"}, {"secret_note": "s1"}]


def test_a_false_field_stays_false(gql):
    assert _data(gql, "{ viaRows { name active } }", "viaRows") == [
        {"name": "alpha", "active": True}, {"name": "bravo", "active": False},
    ]
    assert _data(gql, "{ viaRow { active } }", "viaRow") == {"active": False}


def test_a_field_the_type_does_not_declare_is_refused(gql):
    message = 'Cannot query field "hidden_hash" on type "GqlSelItem".'
    _refused(gql, "{ viaFetch { name hidden_hash } }", message)
    _refused(gql, "{ viaFind { hidden_hash } }", message)
    _refused(gql, "{ viaFetch { ...F } } fragment F on GqlSelItem { name hidden_hash }", message)
    _refused(gql, "{ viaFetch { ... on GqlSelItem { hidden_hash } } }", message)


def test_an_object_field_without_a_selection_set_is_refused(gql):
    _refused(gql, "{ viaFetch }", 'Field "viaFetch" of type "[GqlSelItem]" must have a selection of subfields.')
    _refused(gql, "{ viaFind }", 'Field "viaFind" of type "GqlSelItem" must have a selection of subfields.')


def test_scalars_and_typename_are_still_answered(gql):
    assert _data(gql, "{ itemCount }", "itemCount") == 2
    assert _data(gql, "{ viaFind { __typename name } }", "viaFind")["name"] == "alpha"


def test_unselected_and_undeclared_columns_stay_out_of_the_http_response(gql):
    client = TestClient()
    for field in ("viaFetch", "viaFind", "viaAll"):
        r = client.post(ENDPOINT, json={"query": f"{{ {field} {{ name }} }}"})
        assert r.status == 200
        body = r.text()
        assert "alpha" in body, body
        for leaked in ("secret_note", "s0", "hidden_hash", "h-alpha"):
            assert leaked not in body, f"{field} sent {leaked}: {body}"
    for query in ("{ viaFetch }", "{ viaFind }", "{ viaFetch { name hidden_hash } }"):
        r = client.post(ENDPOINT, json={"query": query})
        assert r.status == 200
        assert "h-alpha" not in r.text() and "errors" in r.json(), f"{query}: {r.text()}"
