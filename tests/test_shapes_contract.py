# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shapes contract (feature 143, ADR-0124) - the Python runner.

The answer key is tina4-documentation/plan/v3/fixtures/shapes_contract.json; a
byte-identical copy lives in tests/fixtures/. Every case reads its input and
its expected answer from that file, so the four frameworks are held to the same
rows. The read cases are pure logic over their input. The route cases boot a
REAL child server (the built-in asyncio server and uvicorn) and talk to it over
a real loopback socket. Nothing is mocked or patched.

AC-1 (an app with no shape answers byte for byte as before) is its own file,
tests/test_shapes_no_shape_unchanged.py, because its recording is made on the
release before shapes, where this module cannot even import.
"""
import http.client
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import boot_child_server

from tina4_python.orm.fields import (
    BlobField, BooleanField, DateTimeField, FloatField, IntegerField, JSONField, StringField,
)
from tina4_python.shapes import ListField, Shape, ShapeError, ShapeField
from tina4_python.validator import Validator

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "shapes_contract.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
CASES = {case["id"]: case for inv in FIXTURE["invariants"] for case in inv["cases"]}


# ── The fixture's shapes, declared with the real API ─────────────────────

class LineIn(Shape):
    product = StringField(required=True)
    quantity = IntegerField(required=True, min_value=1)
    price = FloatField(min_value=0)
    gift = BooleanField(default=False)


class AddressIn(Shape):
    street = StringField(required=True)
    city = StringField(required=True)


class OrderIn(Shape):
    customer = StringField(required=True, max_length=80)
    placed = DateTimeField()
    lines = ListField(LineIn, required=True)
    tags = ListField(StringField(), default=[])
    address = ShapeField(AddressIn)
    note = StringField()
    priority = IntegerField(default=3, choices=[1, 2, 3, 4, 5])


class StrictIn(Shape):
    refuse_unknown = True
    name = StringField(required=True)
    address = ShapeField(AddressIn)


class RulesIn(Shape):
    code = StringField(min_length=3, max_length=5, regex=r"^[A-Z]+$")
    size = IntegerField(min_value=1, max_value=10)
    colour = StringField(choices=["red", "green"])


class CharsIn(Shape):
    word = StringField(max_length=4)


class PatternIn(Shape):
    code = StringField(regex="AB|CD")


class DeepIn(Shape):
    name = StringField()


class FormIn(Shape):
    count = IntegerField()
    price = FloatField()
    due = DateTimeField()
    size = IntegerField(default=3)
    label = StringField()


class FormRequiredIn(Shape):
    count = IntegerField(required=True)
    price = FloatField(required=True)
    due = DateTimeField(required=True)


class ValueWhole(Shape):
    value = IntegerField()


class ValueNumber(Shape):
    value = FloatField()


class ValueYesNo(Shape):
    value = BooleanField()


class ValueDate(Shape):
    value = DateTimeField()


class ValueText(Shape):
    value = StringField()


SHAPES = {cls.__name__: cls for cls in (
    LineIn, AddressIn, OrderIn, StrictIn, RulesIn, CharsIn, PatternIn, DeepIn, FormIn, FormRequiredIn,
    ValueWhole, ValueNumber, ValueYesNo, ValueDate, ValueText,
)}
KIND_OF = {int: "whole", float: "number", bool: "yesno", datetime: "date", str: "text"}


# ── The canonical form of clean data, with the native types checked ──────

def canonical(value, field=None):
    """The fixture's comparison form. Fails on a value of the wrong native type."""
    if isinstance(value, Shape):
        return {name: canonical(getattr(value, name), f)
                for name, f in type(value)._shape_fields.items()}
    if value is None:
        return None
    if isinstance(field, ListField):
        assert isinstance(value, list), value
        return [canonical(item, field.of) for item in value]
    if isinstance(field, ShapeField):
        return canonical(value)
    kind = KIND_OF[field.field_type]
    if kind == "whole":
        assert type(value) is int, f"whole number came back as {type(value).__name__}: {value!r}"
    elif kind == "number":
        assert type(value) is float, f"number came back as {type(value).__name__}: {value!r}"
    elif kind == "yesno":
        assert type(value) is bool, f"yes/no came back as {type(value).__name__}: {value!r}"
    elif kind == "text":
        assert type(value) is str, f"text came back as {type(value).__name__}: {value!r}"
    elif kind == "date":
        assert type(value) is datetime and value.utcoffset() is not None, value
        u = value.astimezone(timezone.utc)
        return (f"{u.year:04d}-{u.month:02d}-{u.day:02d}T{u.hour:02d}:{u.minute:02d}:"
                f"{u.second:02d}.{u.microsecond // 1000:03d}Z")
    return value


def read_problems(shape, data):
    with pytest.raises(ShapeError) as caught:
        shape.read(data)
    return caught.value.problems


def nested_lists(depth):
    """``depth`` lists inside each other, the innermost empty - built without recursion."""
    value = []
    for _ in range(depth - 1):
        value = [value]
    return value


# ── The fixture itself ───────────────────────────────────────────────────

def test_the_shapes_declared_here_match_the_fixture_field_for_field():
    for name, spec in FIXTURE["shapes"].items():
        shape = SHAPES[name]
        assert shape.refuse_unknown is bool(spec.get("refuse_unknown")), name
        assert list(shape._shape_fields) == [f["name"] for f in spec["fields"]], name
        for f in spec["fields"]:
            field = shape._shape_fields[f["name"]]
            where = f"{name}.{f['name']}"
            if f["kind"] == "shape":
                assert isinstance(field, ShapeField) and field.shape is SHAPES[f["of"]], where
            elif f["kind"] == "list":
                assert isinstance(field, ListField), where
                if isinstance(f["of"], str):
                    assert isinstance(field.of, ShapeField) and field.of.shape is SHAPES[f["of"]], where
                else:
                    assert KIND_OF[field.of.field_type] == f["of"]["kind"], where
            else:
                assert KIND_OF[field.field_type] == f["kind"], where
            assert bool(field.required) is bool(f.get("required")), where
            assert field.default == f.get("default"), where
            for option in ("min_length", "max_length", "min_value", "max_value", "choices"):
                assert getattr(field, option, None) == f.get(option), (where, option)
            assert getattr(field, "regex_pattern", None) == f.get("regex"), where


# ── AC-4 to AC-9: reading ─────────────────────────────────────────────────

def _expect(case_id):
    case = CASES[case_id]
    shape = SHAPES[case["given"]["shape"]]
    if "problems" in case["then"]:
        assert read_problems(shape, case["given"]["data"]) == case["then"]["problems"]
    else:
        assert canonical(shape.read(case["given"]["data"])) == case["then"]["clean"]


def test_good_data_comes_back_with_every_value_as_its_declared_type():
    _expect("SHP-04")
    order = OrderIn.read(CASES["SHP-04"]["given"]["data"])
    assert order.lines[0].quantity == 2 and type(order.lines[0].quantity) is int
    assert isinstance(order.lines[0], LineIn) and isinstance(order.address, AddressIn)
    assert order.to_dict()["lines"][1] == {"product": "cake", "quantity": 1, "price": None, "gift": False}


def test_several_problems_are_all_reported_at_once_each_with_its_place():
    _expect("SHP-05")


def test_a_field_left_out_takes_its_default():
    _expect("SHP-06")
    # A mutable default is a fresh copy every read, never shared.
    first = OrderIn.read(CASES["SHP-06"]["given"]["data"])
    first.tags.append("changed")
    assert OrderIn.read(CASES["SHP-06"]["given"]["data"]).tags == []


def test_a_required_field_left_out_is_a_problem():
    _expect("SHP-07")


def test_an_optional_field_may_be_null_and_the_default_never_fills_a_null():
    _expect("SHP-08")


def test_a_required_field_sent_as_null_or_blank_is_a_problem():
    _expect("SHP-09")


def test_a_field_the_shape_does_not_name_is_left_out_and_is_not_an_error():
    _expect("SHP-10")
    order = OrderIn.read(CASES["SHP-10"]["given"]["data"])
    assert not hasattr(order, "is_admin")
    assert "zip" not in order.address.to_dict()


def test_a_shape_that_asks_for_unknown_fields_to_be_refused_reports_each_one():
    _expect("SHP-11")


def test_the_wrong_kind_of_thing_altogether_is_a_problem_not_an_exception():
    for row in CASES["SHP-12"]["given"]["rows"]:
        assert read_problems(OrderIn, row["data"]) == row["problems"], row["data"]


def test_data_nested_past_the_depth_limit_is_refused():
    for row in CASES["SHP-14"]["given"]["rows"]:
        data = {"name": "x", "extra": nested_lists(row["extra_list_depth"])}
        if "clean" in row:
            assert canonical(DeepIn.read(data)) == row["clean"]
        else:
            assert read_problems(DeepIn, data) == row["problems"], row["extra_list_depth"]


# ── AC-10: the conversion table ──────────────────────────────────────────

def _table(case_id):
    given = CASES[case_id]["given"]
    shape = SHAPES[given["shape"]]
    field = shape._shape_fields["value"]
    assert KIND_OF[field.field_type] == given["kind"]
    for row in given["accepted"]:
        clean = shape.read({"value": row["in"]})
        assert canonical(clean.value, field) == row["out"], row
    for row in given["refused"]:
        assert read_problems(shape, {"value": row["in"]}) == [
            {"field": "value", "message": row["problem"]}], row
    for row in given.get("not_given", []):
        # Read as the field left out: null here, the field has no default.
        assert canonical(shape.read({"value": row["in"]}).value, field) == row["out"], row


def _rows(case_id, shape):
    for row in CASES[case_id]["given"]["rows"]:
        if "clean" in row:
            assert canonical(shape.read(row["data"])) == row["clean"], row["data"]
        else:
            assert read_problems(shape, row["data"]) == row["problems"], row["data"]


def test_whole_numbers_follow_the_conversion_table():
    _table("SHP-16")


def test_numbers_follow_the_conversion_table():
    _table("SHP-17")


def test_yes_or_no_values_follow_the_conversion_table():
    _table("SHP-18")


def test_dates_follow_the_conversion_table():
    _table("SHP-19")


def test_text_follows_the_conversion_table():
    _table("SHP-20")


def test_a_ticked_checkboxs_on_reads_as_yes_and_off_is_still_refused():
    _table("SHP-25")


def test_an_optional_whole_number_number_or_date_sent_as_empty_text_reads_as_not_given():
    _rows("SHP-26", FormIn)


def test_a_required_whole_number_number_or_date_sent_as_empty_text_is_required():
    _rows("SHP-27", FormRequiredIn)


def test_empty_text_in_a_list_of_whole_numbers_is_still_refused():
    # The rule is for a field left blank on a form, not for an item of a list.
    class Counts(Shape):
        counts = ListField(IntegerField())

    assert read_problems(Counts, {"counts": ["1", ""]}) == [
        {"field": "counts[1]", "message": "counts[1] must be an integer"}]


def test_a_length_counts_characters_not_bytes():
    for row in CASES["SHP-21"]["given"]["rows"]:
        if "clean" in row:
            assert canonical(CharsIn.read(row["data"])) == row["clean"]
        else:
            assert read_problems(CharsIn, row["data"]) == row["problems"]


def test_a_whole_number_of_thousands_of_digits_is_refused_without_reaching_int():
    # int() refuses past 4300 digits with its own ValueError; the table must
    # answer first, with the range words.
    problems = read_problems(ValueWhole, {"value": "9" * 5000})
    assert problems == [{"field": "value", "message": "value must be at most 9007199254740991"}]
    problems = read_problems(ValueWhole, {"value": "-" + "9" * 5000})
    assert problems == [{"field": "value", "message": "value must be at least -9007199254740991"}]


def test_a_date_whose_offset_reaches_before_year_one_is_refused_not_raised():
    assert read_problems(ValueDate, {"value": "0001-01-01T00:30:00+01:00"}) == [
        {"field": "value", "message": "value must be a valid date"}]


# ── AC-11: the Validator's words ─────────────────────────────────────────

_VALIDATOR_RULES = {
    "min_length(code, 3)": lambda v: v.min_length("code", 3),
    "max_length(code, 5)": lambda v: v.max_length("code", 5),
    "regex(code, ^[A-Z]+$)": lambda v: v.regex("code", r"^[A-Z]+$"),
    "regex(code, AB|CD)": lambda v: v.regex("code", "AB|CD"),
    "min(size, 1)": lambda v: v.min("size", 1),
    "max(size, 10)": lambda v: v.max("size", 10),
    "integer(size)": lambda v: v.integer("size"),
    "in_list(colour, [red, green])": lambda v: v.in_list("colour", ["red", "green"]),
}


def test_a_pattern_matches_the_whole_text_not_a_part_of_it():
    for row in CASES["SHP-28"]["given"]["rows"]:
        validator = Validator(row["data"])
        _VALIDATOR_RULES[row["validator"]](validator)
        if "clean" in row:
            assert canonical(PatternIn.read(row["data"])) == row["clean"], row["data"]
            assert validator.errors() == [], row["data"]
        else:
            assert read_problems(PatternIn, row["data"]) == row["problems"], row["data"]
            assert [e["message"] for e in validator.errors()] == [p["message"] for p in row["problems"]]


def test_swagger_publishes_a_shapes_pattern_anchored():
    # SHP-28: JSON Schema's pattern matches anywhere, so the whole-text rule is
    # published as ^(?:pattern)$.
    from tina4_python.swagger import Swagger
    assert Swagger._shape_schema(PatternIn) == CASES["SHP-28"]["then"]["swagger_component"]


def test_problem_messages_use_the_validators_existing_words():
    for row in CASES["SHP-22"]["given"]["rows"]:
        assert read_problems(RulesIn, row["data"]) == row["problems"], row["data"]
        if "validator" in row:
            validator = Validator(row["data"])
            _VALIDATOR_RULES[row["validator"]](validator)
            assert [e["message"] for e in validator.errors()] == [p["message"] for p in row["problems"]]


# ── Declaring a shape ────────────────────────────────────────────────────

def test_a_field_kind_a_shape_cannot_read_is_refused_when_the_shape_is_declared():
    for field in (BlobField(), JSONField()):
        with pytest.raises(TypeError, match="can't be read from outside data"):
            type("Bad", (Shape,), {"payload": field})
    with pytest.raises(TypeError, match="validator="):
        type("Bad", (Shape,), {"age": IntegerField(validator=lambda v: v)})
    with pytest.raises(TypeError, match="Shape class"):
        ListField(dict)


def test_a_shape_inherits_the_fields_of_the_shape_it_extends():
    class Named(Shape):
        name = StringField(required=True)

    class Person(Named):
        age = IntegerField()

    assert list(Person._shape_fields) == ["name", "age"]
    assert canonical(Person.read({"name": "Ada", "age": "36"})) == {"name": "Ada", "age": 36}


# ── AC-2, AC-3, AC-8, AC-9, AC-12, AC-13: over a real server ─────────────

APP_ROUTES = r'''
import json
import os

from tina4_python.core.router import Router
from tina4_python.orm.fields import BooleanField, DateTimeField, FloatField, IntegerField, StringField
from tina4_python.shapes import ListField, Shape, ShapeField


class LineIn(Shape):
    product = StringField(required=True)
    quantity = IntegerField(required=True, min_value=1)
    price = FloatField(min_value=0)
    gift = BooleanField(default=False)


class AddressIn(Shape):
    street = StringField(required=True)
    city = StringField(required=True)


class OrderIn(Shape):
    customer = StringField(required=True, max_length=80)
    placed = DateTimeField()
    lines = ListField(LineIn, required=True)
    tags = ListField(StringField(), default=[])
    address = ShapeField(AddressIn)
    note = StringField()
    priority = IntegerField(default=3, choices=[1, 2, 3, 4, 5])


class StrictIn(Shape):
    refuse_unknown = True
    name = StringField(required=True)
    address = ShapeField(AddressIn)


CALLS = {"n": 0}


def _plain(value):
    if isinstance(value, Shape):
        return {k: _plain(v) for k, v in value.to_dict().items()}
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (value.microsecond // 1000)
    return value


def shaped(request, response):
    CALLS["n"] += 1
    return response({"body": request.body, "data": _plain(request.data)})


def plain(request, response):
    CALLS["n"] += 1
    return response({"body": request.body, "data": request.data})


def calls(request, response):
    return response({"calls": CALLS["n"]})


def _own(name):
    """A handler of its own per route, so no route borrows another's shape."""
    def handler(request, response):
        return shaped(request, response)
    handler.__name__ = name
    return handler


# Four spellings of the same thing. The documented one first: @accepts below
# the route decorator. Then @accepts above it, the chain, and the option.
from tina4_python.core.router import accepts, noauth, post
noauth()(post("/shapes/orders")(accepts(OrderIn)(_own("orders"))))
noauth()(accepts(OrderIn)(post("/shapes/above")(_own("above"))))
Router.post("/shapes/strict", _own("strict")).accepts(StrictIn).no_auth()
Router.post("/shapes/option", _own("option"), auth_required=False, accepts=OrderIn)
Router.post("/shapes/plain", plain, auth_required=False)
Router.get("/shapes/calls", calls)
'''


def _write_app(project: Path, port: int) -> None:
    (project / "src" / "routes" / "shapes_contract.py").write_text(APP_ROUTES, encoding="utf-8")
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


class Wire:
    """One booted child server."""

    def __init__(self, proc, port, kind):
        self.proc, self.port, self.kind = proc, port, kind

    def send(self, method, path, request=None):
        request = request or {}
        headers = {"Accept": "application/json"}
        body = None
        if "json" in request:
            body = json.dumps(request["json"]).encode()
            headers["Content-Type"] = "application/json"
        elif "raw" in request:
            body = request["raw"].encode()
            headers["Content-Type"] = request["content_type"]
        elif "nested_list_depth" in request:
            n = request["nested_list_depth"]
            body = b"[" * n + b"]" * n
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def calls(self):
        status, body = self.send("GET", "/shapes/calls")
        assert status == 200, (status, body)
        return json.loads(body)["calls"]


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def wire(request, tmp_path_factory):
    kind = request.param
    root = tmp_path_factory.mktemp(f"shapes_{kind}")
    env = {
        "TINA4_DEBUG": "false",
        "TINA4_SWAGGER_ENABLED": "true",
        "TINA4_LOG_DIR": str(root / "logs"),
        "TINA4_DEFAULT_WEBSERVER": "true" if kind == "builtin" else "false",
    }
    proc, port = boot_child_server(root, _write_app, extra_env=env, log_dir=root / "logs",
                                   unset_env=("TINA4_DEFAULT_WEBSERVER",))
    try:
        yield Wire(proc, port, kind)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_a_route_with_a_shape_is_checked_and_the_route_beside_it_without_one_is_not(wire):
    case = CASES["SHP-02"]
    status, body = wire.send("POST", "/shapes/orders", case["given"]["request"])
    assert status == case["then"]["/shapes/orders"]["status"], body
    assert json.loads(body)["code"] == case["then"]["/shapes/orders"]["code"]
    status, body = wire.send("POST", "/shapes/plain", case["given"]["request"])
    assert status == case["then"]["/shapes/plain"]["status"], body
    assert json.loads(body) == case["then"]["/shapes/plain"]["json_body"]


def test_the_request_body_still_holds_what_was_sent_and_the_clean_data_sits_beside_it(wire):
    case = CASES["SHP-03"]
    before = wire.calls()
    status, body = wire.send("POST", "/shapes/orders", case["given"]["request"])
    assert status == case["then"]["status"], body
    assert json.loads(body) == case["then"]["json_body"]
    assert wire.calls() - before == case["then"]["calls_added"]


def test_bad_data_on_a_route_gets_the_validation_envelope_and_the_handler_is_not_called(wire):
    case = CASES["SHP-23"]
    before = wire.calls()
    status, body = wire.send("POST", "/shapes/orders", case["given"]["request"])
    assert status == case["then"]["status"], body
    assert json.loads(body) == case["then"]["json_body"]
    # Byte order too: the envelope's keys come in the order the Validator idiom sends.
    assert list(json.loads(body)) == ["error", "code", "message", "status", "errors"]
    assert wire.calls() - before == case["then"]["calls_added"]


def test_an_empty_malformed_or_wrong_kind_of_body_on_a_route_is_a_400_not_a_500(wire):
    case = CASES["SHP-13"]
    then = case["then"]["each_row"]
    for row in case["given"]["rows"]:
        before = wire.calls()
        status, body = wire.send("POST", "/shapes/orders", row["request"])
        assert status == then["status"], (row, body)
        assert json.loads(body) == then["json_body"], row
        assert wire.calls() - before == then["calls_added"], row


def test_a_hostile_deeply_nested_body_on_a_route_is_a_400_not_a_500(wire):
    case = CASES["SHP-15"]
    then = case["then"]["each_row"]
    for row in case["given"]["rows"]:
        before = wire.calls()
        status, body = wire.send("POST", "/shapes/orders", row["request"])
        assert status == then["status"], (row, status, body[:300])
        assert json.loads(body)["code"] == then["code"], row
        assert wire.calls() - before == then["calls_added"], row


@pytest.mark.parametrize("path", ["/shapes/above", "/shapes/option"])
def test_accepts_above_the_route_decorator_and_as_a_route_option_check_the_route_the_same_way(wire, path):
    before = wire.calls()
    status, body = wire.send("POST", path, {"json": {"customer": "Ada"}})
    assert status == 400, body
    assert json.loads(body)["errors"] == [{"field": "lines", "message": "lines is required"}]
    assert wire.calls() == before
    status, body = wire.send("POST", path, {"json": {"customer": "Ada", "lines": [{"product": "t", "quantity": "1"}]}})
    assert status == 200, body
    assert json.loads(body)["data"]["lines"][0]["quantity"] == 1


def test_swagger_shows_the_shape_as_the_request_body_with_nothing_more_written(wire):
    then = CASES["SHP-24"]["then"]
    status, body = wire.send("GET", "/swagger/openapi.json")
    assert status == 200, body
    spec = json.loads(body)
    for path, expected in then["request_bodies"].items():
        assert spec["paths"][path]["post"]["requestBody"] == expected, path
    for name, expected in then["components"].items():
        assert spec["components"]["schemas"][name] == expected, name
    # The route without a shape gets no request body from a shape.
    assert "requestBody" not in spec["paths"]["/shapes/plain"]["post"]
