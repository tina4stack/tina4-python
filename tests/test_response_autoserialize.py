# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""response() auto-serializes ORM models, lists of models, and query results.

A route can hand a domain object straight to ``response(...)`` /
``response.json(...)`` without calling ``.to_dict()``/``.to_json()`` by hand.
A str stays text, never sniffed (ADR-0050).
"""
import json

from tina4_python.core.response import Response
from tina4_python.database import Database


class _Model:
    """Duck-typed ORM model — exposes a callable to_dict()."""

    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return self._data


def _real_result(rows):
    """A real DatabaseResult from a real SQLite query."""
    db = Database("sqlite:///:memory:")
    db.execute("CREATE TABLE t (id INTEGER)")
    for row in rows:
        db.insert("t", row)
    return db.fetch("SELECT id FROM t ORDER BY id")


def _body(resp):
    return resp.content.decode()


def test_response_serializes_model():
    r = Response()(_Model({"id": 1, "name": "alpha", "active": True}))
    assert r.content_type == "application/json"
    assert json.loads(_body(r)) == {"id": 1, "name": "alpha", "active": True}


def test_response_serializes_list_of_models():
    r = Response()([_Model({"id": 1}), _Model({"id": 2})])
    assert r.content_type == "application/json"
    assert json.loads(_body(r)) == [{"id": 1}, {"id": 2}]


def test_response_serializes_database_result():
    r = Response()(_real_result([{"id": 1}, {"id": 2}]))
    assert r.content_type == "application/json"
    assert json.loads(_body(r)) == [{"id": 1}, {"id": 2}]


def test_json_method_serializes_model():
    r = Response().json(_Model({"id": 9, "name": "z"}))
    assert r.content_type == "application/json"
    assert json.loads(_body(r)) == {"id": 9, "name": "z"}


def test_plain_dict_unchanged():
    r = Response()({"ok": True})
    assert r.content_type == "application/json"
    assert json.loads(_body(r)) == {"ok": True}


def test_string_is_text_even_when_it_looks_like_markup():
    r = Response()("<h1>hi</h1>")
    assert r.content_type.startswith("text/plain")
    assert _body(r) == "<h1>hi</h1>"


def test_nested_model_in_dict():
    # A model nested inside a returned dict is normalised too, at any depth
    # (ADR-0050 recursive-orm-and-results); nothing is str()-ed.
    r = Response()({"count": 1, "item": _Model({"id": 7})})
    assert json.loads(_body(r)) == {"count": 1, "item": {"id": 7}}
