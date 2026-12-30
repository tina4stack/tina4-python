# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The conversion table at the converter level (feature 143, ADR-0124).

tina4_python.shapes.convert is the one place that decides what counts as a
whole number, a number, a yes/no, a date and text; Shape.read and
Validator.integer both call it. This runs every row of the fixture's table
(cases SHP-16 to SHP-20) straight through the converter, so a converter that
drifts is named here rather than only through a shape. Pure functions over the
fixture's rows; nothing mocked.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tina4_python.shapes import convert

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "shapes_contract.json").read_text(encoding="utf-8"))
TABLES = {case["given"]["kind"]: case["given"] for inv in FIXTURE["invariants"]
          for case in inv["cases"] if case["id"] in ("SHP-16", "SHP-17", "SHP-18", "SHP-19", "SHP-20")}
CONVERTERS = {
    "whole": (convert.to_whole, int),
    "number": (convert.to_number, float),
    "yesno": (convert.to_yesno, bool),
    "date": (convert.to_date, datetime),
    "text": (convert.to_text, str),
}


def _written(value):
    if isinstance(value, datetime):
        u = value.astimezone(timezone.utc)
        return (f"{u.year:04d}-{u.month:02d}-{u.day:02d}T{u.hour:02d}:{u.minute:02d}:"
                f"{u.second:02d}.{u.microsecond // 1000:03d}Z")
    return value


@pytest.mark.parametrize("kind", sorted(CONVERTERS))
def test_each_converter_accepts_the_rows_its_table_accepts_as_the_right_type(kind):
    to_kind, native = CONVERTERS[kind]
    for row in TABLES[kind]["accepted"]:
        ok, value = to_kind(row["in"])
        assert ok, row
        assert type(value) is native, (row, type(value).__name__)
        assert _written(value) == row["out"], row


@pytest.mark.parametrize("kind", sorted(CONVERTERS))
def test_each_converter_refuses_the_rows_its_table_refuses_with_the_message_tail(kind):
    to_kind, _ = CONVERTERS[kind]
    for row in TABLES[kind]["refused"]:
        assert to_kind(row["in"]) == (False, row["problem"].removeprefix("value ")), row


@pytest.mark.parametrize("kind", ["whole", "number", "date"])
def test_the_converter_itself_still_refuses_empty_text_that_a_shape_reads_as_not_given(kind):
    # Empty text is a rule of reading a field (SHP-26), not of the table.
    to_kind, _ = CONVERTERS[kind]
    rows = TABLES[kind]["not_given"]
    assert rows
    for row in rows:
        assert to_kind(row["in"]) == (False, row["converter_refuses"].removeprefix("value ")), row


def test_the_yes_no_converter_reads_a_ticked_checkboxs_on():
    case = next(c for inv in FIXTURE["invariants"] for c in inv["cases"] if c["id"] == "SHP-25")["given"]
    for row in case["accepted"]:
        assert convert.to_yesno(row["in"]) == (True, row["out"]), row
    for row in case["refused"]:
        assert convert.to_yesno(row["in"]) == (False, row["problem"].removeprefix("value ")), row


def test_every_kind_in_the_fixture_has_a_converter():
    assert set(TABLES) == set(CONVERTERS)
