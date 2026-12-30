# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# A field's pattern must match the WHOLE value (owner ruling, 2026-12-30).
#
# Measured on 3.13.174: Python matched from the start only (re.match), so
# "abcx" passed "abc"; PHP, Ruby and Node matched anywhere, so "xabc" passed
# too, and "a|b" took "ab" everywhere. The same table runs in all four:
#   tina4-php/tests/RegexFullMatchTest.php
#   tina4-ruby/spec/regex_full_match_spec.rb
#   tina4-nodejs/test/regexFullMatch.test.ts
# Pure logic over real Validator and ORM objects, plus a real SQLite save.
import re

import pytest

from tina4_python.database import Database
from tina4_python.orm import ORM, IntegerField, StringField, bind_database
from tina4_python.validator import Validator

# (pattern, value, matches) - the same rows, the same answers, in all four.
TABLE = [
    ("abc", "abc", True), ("abc", "xabc", False), ("abc", "abcx", False),
    ("abc", "a", False), ("abc", "ab", False),
    ("^abc", "abc", True), ("^abc", "xabc", False), ("^abc", "abcx", False),
    ("^abc", "a", False), ("^abc", "ab", False),
    ("abc$", "abc", True), ("abc$", "xabc", False), ("abc$", "abcx", False),
    ("abc$", "a", False), ("abc$", "ab", False),
    ("a|b", "abc", False), ("a|b", "xabc", False), ("a|b", "abcx", False),
    ("a|b", "a", True), ("a|b", "ab", False),
    # the other branch of an alternation is whole too
    ("a|b", "b", True),
    # an already-anchored pattern still works
    ("^abc$", "abc", True),
    # a trailing newline can't slip past $
    ("abc$", "abc\n", False),
    ("^abc$", "abc\n", False),
    # nor can a second line slip past ^ and $
    ("^abc$", "abc\nabc", False),
]

IDS = [f"{p!r} {v!r}" for p, v, _ in TABLE]


def validator_accepts(pattern, value):
    return Validator({"code": value}).regex("code", pattern).is_valid()


def orm_accepts(pattern, value):
    class FullMatchCode(ORM):
        table_name = "fullmatch_code"
        id = IntegerField(primary_key=True, auto_increment=True)
        code = StringField(regex=pattern)

    model = FullMatchCode()
    model.code = value  # assignment stores as-is; validate() then enforces
    return model.validate() == []


@pytest.mark.parametrize("pattern,value,matches", TABLE, ids=IDS)
def test_the_validator_regex_rule_matches_the_whole_value(pattern, value, matches):
    assert validator_accepts(pattern, value) is matches


@pytest.mark.parametrize("pattern,value,matches", TABLE, ids=IDS)
def test_an_orm_field_pattern_matches_the_whole_value(pattern, value, matches):
    assert orm_accepts(pattern, value) is matches


@pytest.mark.parametrize("pattern,value,matches", TABLE, ids=IDS)
def test_a_field_reading_a_value_matches_the_whole_value(pattern, value, matches):
    # Field.validate is the coercing write path: it raises on a mismatch.
    field = StringField(regex=pattern)
    field.name = "code"
    if matches:
        assert field.validate(value) == value
    else:
        with pytest.raises(ValueError, match="does not match pattern"):
            field.validate(value)


def test_the_old_partial_match_is_still_available_by_writing_it():
    # The CHANGELOG's upgrading note: wrap the pattern in .* to match a part.
    assert validator_accepts(".*abc.*", "xabcx")
    assert orm_accepts(".*abc.*", "xabcx")


def test_a_pattern_keeps_its_flags():
    assert validator_accepts(re.compile("ABC", re.IGNORECASE), "abc")
    assert not validator_accepts(re.compile("ABC", re.IGNORECASE), "abcx")
    assert orm_accepts("(?i)ABC", "abc")
    assert not orm_accepts("(?i)ABC", "xabc")


def test_swagger_publishes_a_field_pattern_anchored():
    # JSON Schema's pattern matches anywhere, so the field's whole-value rule is
    # published as ^(?:pattern)$ and a client validates what the server accepts.
    from tina4_python.swagger import Swagger

    class FullMatchDoc(ORM):
        table_name = "fullmatch_doc"
        id = IntegerField(primary_key=True, auto_increment=True)
        code = StringField(regex="a|b")
        anchored = StringField(regex="^abc$")
        free = StringField()

    props = Swagger._model_schema(FullMatchDoc)["properties"]
    assert props["code"] == {"type": "string", "pattern": "^(?:a|b)$"}
    assert props["anchored"] == {"type": "string", "pattern": "^(?:^abc$)$"}
    assert "pattern" not in props["free"]
    # the published text answers as the server does, in an ECMA-style search
    published = re.compile(props["code"]["pattern"])
    for value, matches in [("a", True), ("b", True), ("ab", False), ("xa", False)]:
        assert bool(published.search(value)) is matches, value
        assert validator_accepts("a|b", value) is matches, value


def test_a_partly_matching_value_never_reaches_the_database(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'fullmatch.db'}")
    db.execute("CREATE TABLE fullmatch_save (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT)")
    db.commit()
    bind_database(db)

    class FullMatchSave(ORM):
        table_name = "fullmatch_save"
        id = IntegerField(primary_key=True, auto_increment=True)
        code = StringField(regex=r"[A-Z]{3}")

    try:
        bad = FullMatchSave()
        bad.code = "ABCD"
        assert bad.save() is False
        good = FullMatchSave()
        good.code = "ABC"
        assert good.save() is not False
        rows = db.fetch("SELECT code FROM fullmatch_save").records
        assert [r["code"] for r in rows] == ["ABC"]
    finally:
        db.close()
