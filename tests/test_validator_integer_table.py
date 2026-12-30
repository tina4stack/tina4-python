# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Validator.integer follows the shapes conversion table (ADR-0124 decision 11).

On 3.13.173 the four Validator.integer checks disagreed on 1.5, true, "0x1A",
"1_000" and "1e3". Python accepted 1.5 and "1_000" (int() reads both). Every
row of the whole-number table in shapes_contract.json (case SHP-16) now gets
the same answer from the Validator as from a shape, with the same message.
Pure logic over the fixture's rows; nothing mocked.
"""
import json
from pathlib import Path

from tina4_python.validator import Validator

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "shapes_contract.json").read_text(encoding="utf-8"))
TABLE = next(case for inv in FIXTURE["invariants"] for case in inv["cases"] if case["id"] == "SHP-16")["given"]


def _errors(value):
    return Validator({"value": value}).integer("value").errors()


def test_validator_integer_passes_every_whole_number_the_table_accepts():
    for row in TABLE["accepted"]:
        assert _errors(row["in"]) == [], row


def test_validator_integer_refuses_every_value_the_table_refuses_with_its_words():
    for row in TABLE["refused"]:
        assert _errors(row["in"]) == [{"field": "value", "message": row["problem"]}], row


def test_validator_integer_refuses_the_five_values_the_frameworks_disagreed_on():
    for value in (1.5, True, "0x1A", "1_000", "1e3"):
        assert _errors(value) == [{"field": "value", "message": "value must be an integer"}], value


def test_validator_integer_still_refuses_empty_text_which_only_a_shape_reads_as_not_given():
    # Owner, 2026-12-30: empty text is not given in shapes only.
    for row in TABLE["not_given"]:
        assert _errors(row["in"]) == [{"field": "value", "message": row["converter_refuses"]}], row


def test_validator_integer_still_skips_a_field_that_is_not_there():
    assert Validator({}).integer("value").errors() == []
