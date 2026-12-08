# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Response types contract (Feature 30, ADR-0050 as amended 2026-12-08).

The Python runner for tina4-documentation/plan/v3/fixtures/
response_types_contract.json (a copy lives in tests/fixtures/). Every case is
carried here by its fixture id and its fixture name, so
scripts/audit-contract-fixtures.py finds it.

No mocks, no fake Response, nothing patched:

* builder cases drive a fresh, real ``Response`` (pure logic, no collaborator);
* wire cases boot the real framework in a child process and talk to it over a
  real loopback TCP socket, once on the built-in asyncio server
  (TINA4_DEFAULT_WEBSERVER=true) and once under uvicorn (the ASGI server Tina4
  runs in production);
* ORM cases use a real SQLite database file, loaded through the real ORM;
* file cases use a real temporary filesystem; RT-F07 serves a real 64 MiB file
  to a deliberately slow reader and reads the server's resident memory from the
  operating system.
"""
import base64
import datetime as dt
import http.client
import inspect
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import IS_WINDOWS, boot_child_server, process_rss_mb, read_child_log

from tina4_python.core.response import Response, ResponseSerializationError

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "response_types_contract.json").read_text(encoding="utf-8"))
MIME_TABLE = FIXTURE["constants"]["mime_table"]
SAFE_MAX = FIXTURE["constants"]["safe_integer_max"]

BIG_FILE_BYTES = 64 * 1024 * 1024          # RT-F07: a real 64 MiB file
RSS_CEILING_MIB = 16                       # RT-F07: peak resident growth allowed


def _headers(resp: Response) -> dict:
    """The response's header fields as the finaliser builds them (lower-case)."""
    return {name.decode().lower(): value.decode() for name, value in resp.build_headers()}


def _field_count(resp: Response, name: str) -> int:
    return sum(1 for n, _ in resp.build_headers() if n.decode().lower() == name)


# ════════════════════════════════════════════════════════════════════════════
# The fixture itself: every case id is carried by this module.
# ════════════════════════════════════════════════════════════════════════════

def test_every_fixture_case_is_carried_by_this_runner():
    source = Path(__file__).read_text(encoding="utf-8")
    ids = [case["id"] for inv in FIXTURE["invariants"] for case in inv["cases"]]
    assert len(ids) == 63
    missing = [case_id for case_id in ids if case_id.replace("-", "_").lower() not in source]
    assert missing == [], f"fixture cases with no test here: {missing}"


# ════════════════════════════════════════════════════════════════════════════
# explicit-helpers-and-status (builder)
# ════════════════════════════════════════════════════════════════════════════

def test_rt_h01_json_null_is_a_200_with_body_null():
    resp = Response().json(None)
    assert resp.status_code == 200
    assert _headers(resp)["content-type"] == "application/json"
    assert resp.content == b"null"


def test_rt_h02_a_status_set_before_a_helper_is_kept():
    resp = Response().status(201).json({"id": 7})
    assert resp.status_code == 201
    assert resp.content == b'{"id":7}'
    # The same for every helper that takes an optional status.
    for call in (lambda r: r.html("x"), lambda r: r.text("x"), lambda r: r.xml("<a/>"),
                 lambda r: r.binary(b"x"), lambda r: r({"a": 1}), lambda r: r("x")):
        assert call(Response().status(201)).status_code == 201
    # A status passed to the helper wins over the chained one.
    assert Response().status(201).json({"id": 7}, 202).status_code == 202


def test_rt_h03_each_helper_sets_exactly_its_media_type():
    cases = [
        (lambda r: r.html("x"), "text/html; charset=utf-8"),
        (lambda r: r.text("x"), "text/plain; charset=utf-8"),
        (lambda r: r.xml("<a/>"), "application/xml; charset=utf-8"),
        (lambda r: r.binary(b"x"), "application/octet-stream"),
        (lambda r: r.binary(b"x", content_type="image/png"), "image/png"),
    ]
    for call, expected in cases:
        resp = call(Response())
        assert _headers(resp)["content-type"] == expected
        assert _field_count(resp, "content-type") == 1
    # The supplied binary type is validated like any header value.
    with pytest.raises(ValueError):
        Response().binary(b"x", content_type="image/png\r\nX-Injected: 1")


def test_rt_h04_the_error_helper_emits_the_canonical_object():
    resp = Response().error("VALIDATION_FAILED", "Email is required")
    assert resp.status_code == 400
    assert _headers(resp)["content-type"] == "application/json"
    assert resp.content == (b'{"error":true,"code":"VALIDATION_FAILED",'
                            b'"message":"Email is required","status":400}')


def test_rt_h05_an_object_passed_to_html_text_or_xml_is_a_type_error():
    class Stringy:
        def __str__(self):
            return "<b>stringified</b>"

    for helper in ("html", "text", "xml"):
        resp = Response()
        with pytest.raises(TypeError, match=helper):
            getattr(resp, helper)(Stringy())
        assert resp.content == b""  # nothing was set
    # str and bytes are the accepted content.
    assert Response().html("<p>é</p>").content == "<p>é</p>".encode()
    assert Response().text(b"raw").content == b"raw"


def test_rt_h06_a_final_status_outside_200_to_599_is_refused():
    for bad in (199, 600, 0, 100, True, "200", 200.0):
        resp = Response()
        with pytest.raises(ValueError):
            resp.status(bad)
        assert resp.status_code == 200
    for good in (200, 404, 599):
        assert Response().status(good).status_code == good
    with pytest.raises(ValueError):
        Response().json({"a": 1}, 600)


# ════════════════════════════════════════════════════════════════════════════
# strict-json-bytes (builder)
# ════════════════════════════════════════════════════════════════════════════

def test_rt_j01_json_bytes_are_compact_unicode_and_keep_key_order():
    resp = Response().json({"z": "café", "a": "a/b", "n": [1, 2]})
    assert resp.content == '{"z":"café","a":"a/b","n":[1,2]}'.encode()
    assert not resp.content.startswith(b"\xef\xbb\xbf")  # no BOM


def _refused(data, path):
    resp = Response().status(201).header("X-Kept", "1")
    with pytest.raises(ResponseSerializationError) as caught:
        resp.json(data)
    assert caught.value.path == path
    # Nothing about the response changed: refused BEFORE any state moved.
    assert resp.status_code == 201
    assert resp.content == b""
    assert _headers(resp)["x-kept"] == "1"
    return caught.value


def test_rt_j04_a_cycle_is_refused_with_its_path():
    a = {}
    a["self"] = a
    _refused(a, "$.self")
    # An indirect cycle names the position where it closes.
    b, c = {}, {}
    b["c"] = c
    c["b"] = b
    _refused(b, "$.c.b")
    lst = []
    lst.append(lst)
    _refused(lst, "$[0]")
    # Shared but acyclic references are fine.
    shared = {"k": 1}
    assert Response().json({"x": shared, "y": shared}).content == b'{"x":{"k":1},"y":{"k":1}}'


def test_rt_j05_a_set_is_refused_so_the_app_turns_it_into_a_list():
    error = _refused({"tags": {1, 2}}, "$.tags")
    assert "{1, 2}" not in str(error)
    _refused({"tags": frozenset([1])}, "$.tags")
    assert Response().json({"tags": sorted({2, 1})}).content == b'{"tags":[1,2]}'


def test_rt_j06_a_non_string_map_key_is_refused():
    _refused({1: "a"}, "$")
    _refused({"outer": {(1, 2): "a"}}, "$.outer")


def test_rt_j07_the_error_path_names_the_nested_position():
    class Unsupported:
        pass

    error = _refused({"users": [{}, {}, {"balance": Unsupported()}]}, "$.users[2].balance")
    assert "Unsupported" in str(error)
    assert "ResponseSerializationError" in f"{type(error).__name__}: {error}"


def test_strict_json_refuses_nan_infinity_and_unsafe_integers_at_the_builder():
    # The wire cases RT-J02/RT-J03 run these through a real server; this pins
    # the builder's own path and the exact safe-integer boundary.
    for bad in (math.nan, math.inf, -math.inf, Decimal("NaN"), Decimal("Infinity")):
        _refused({"x": bad}, "$.x")
    _refused({"n": SAFE_MAX + 1}, "$.n")
    _refused({"n": -(SAFE_MAX + 1)}, "$.n")
    assert Response().json({"n": SAFE_MAX}).content == b'{"n":9007199254740991}'
    assert Response().json({"n": -SAFE_MAX}).content == b'{"n":-9007199254740991}'


# ════════════════════════════════════════════════════════════════════════════
# json-types-match-orm-to-json (builder)
# ════════════════════════════════════════════════════════════════════════════

UTC = dt.UTC


def test_rt_t01_a_naive_datetime_is_iso_8601_with_a_t():
    assert Response().json({"at": dt.datetime(2026, 12, 8, 10, 0, 0)}).content == \
        b'{"at":"2026-12-08T10:00:00"}'


def test_rt_t02_a_utc_datetime_carries_z():
    assert Response().json({"at": dt.datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)}).content == \
        b'{"at":"2026-12-08T10:00:00Z"}'
    # Any other zone carries its offset.
    plus2 = dt.timezone(dt.timedelta(hours=2))
    assert Response().json({"at": dt.datetime(2026, 12, 8, 10, 0, 0, tzinfo=plus2)}).content == \
        b'{"at":"2026-12-08T10:00:00+02:00"}'


def test_rt_t03_a_fractional_second_appears_only_when_non_zero():
    at = dt.datetime(2026, 12, 8, 10, 0, 0, 250000, tzinfo=UTC)
    assert Response().json({"at": at}).content == b'{"at":"2026-12-08T10:00:00.25Z"}'
    assert Response().json({"at": at.replace(microsecond=1)}).content == \
        b'{"at":"2026-12-08T10:00:00.000001Z"}'
    # A time of day follows the same rule.
    assert Response().json({"t": dt.time(9, 30, 0, 500000)}).content == b'{"t":"09:30:00.5"}'
    assert Response().json({"t": dt.time(9, 30)}).content == b'{"t":"09:30:00"}'


def test_rt_t04_a_date_is_iso_8601():
    assert Response().json({"d": dt.date(2026, 12, 8)}).content == b'{"d":"2026-12-08"}'


def test_rt_t05_bytes_inside_a_structure_are_base64():
    assert Response().json({"b": b"hi"}).content == b'{"b":"aGk="}'
    assert Response().json({"b": bytearray(b"hi")}).content == b'{"b":"aGk="}'


def test_rt_t06_a_uuid_is_its_canonical_string():
    value = uuid.UUID("A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11")
    assert Response().json({"id": value}).content == \
        b'{"id":"a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"}'


def test_rt_t07_a_decimal_is_its_exact_string():
    assert Response().json({"price": Decimal("12.50")}).content == b'{"price":"12.50"}'


# ════════════════════════════════════════════════════════════════════════════
# recursive-orm-and-results + RT-T08 (real SQLite)
# ════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def orm_db(tmp_path):
    """A real SQLite file with a real ORM model bound to it (and only to it)."""
    from tina4_python.database import Database
    from tina4_python.orm import ORM, BlobField, DateTimeField, Field, IntegerField, StringField

    path = tmp_path / "contract.db"
    with sqlite3.connect(path) as raw:
        raw.execute("CREATE TABLE gadget (id INTEGER PRIMARY KEY, name TEXT, "
                    "made_at TEXT, price TEXT, blob BLOB)")
        raw.executemany("INSERT INTO gadget VALUES (?, ?, ?, ?, ?)", [
            (1, "Wíd", "2026-12-08T10:00:00", "12.50", b"\x00\xffhi"),
            (2, "Bolt", "2026-12-08T10:00:00.250000", "0.10", b"hi"),
        ])
    db = Database(f"sqlite:///{path}")

    class Gadget(ORM):
        _db = db
        table_name = "gadget"
        id = IntegerField(primary_key=True)
        name = StringField()
        made_at = DateTimeField()
        price = Field(Decimal)
        blob = BlobField()

    yield db, Gadget
    db.close()


def test_rt_r01_a_list_of_models_is_a_list_of_objects(orm_db):
    _, Gadget = orm_db
    body = json.loads(Response().json(Gadget.all()).content)
    assert isinstance(body, list) and len(body) == 2
    assert all(isinstance(row, dict) for row in body)
    assert set(body[0]) == {"id", "name", "made_at", "price", "blob"}
    assert body[0]["name"] == "Wíd" and body[1]["name"] == "Bolt"
    # A returned list of models takes the same path.
    assert json.loads(Response()(Gadget.all()).content) == body


def test_rt_r02_a_model_nested_in_a_map_is_normalised(orm_db):
    _, Gadget = orm_db
    model = Gadget.find(1)
    body = json.loads(Response().json({"user": model, "meta": {"owner": model}}).content)
    for obj in (body["user"], body["meta"]["owner"]):
        assert isinstance(obj, dict), obj
        assert obj["id"] == 1 and obj["price"] == "12.50"
        assert obj["made_at"] == "2026-12-08T10:00:00"
        assert obj["blob"] == base64.b64encode(b"\x00\xffhi").decode()


def test_rt_r03_a_database_result_nested_in_a_list_is_its_records(orm_db):
    db, _ = orm_db
    result = db.fetch("SELECT id, name FROM gadget ORDER BY id")
    assert type(result).__name__ == "DatabaseResult"
    assert Response().json([result]).content == \
        '[[{"id":1,"name":"Wíd"},{"id":2,"name":"Bolt"}]]'.encode()
    # A bare DatabaseResult returned from a handler is its records too.
    assert json.loads(Response()(result).content) == [{"id": 1, "name": "Wíd"}, {"id": 2, "name": "Bolt"}]


def test_rt_r04_an_application_protocol_value_recurses():
    class Wrapped:
        def to_response_data(self):
            return {"when": dt.datetime(2026, 12, 8, 10, 0, 0)}

    class Legacy:
        def to_dict(self):  # the documented application protocol
            return {"inner": Wrapped()}

    assert Response().json({"x": Wrapped()}).content == b'{"x":{"when":"2026-12-08T10:00:00"}}'
    assert Response().json({"x": Legacy()}).content == \
        b'{"x":{"inner":{"when":"2026-12-08T10:00:00"}}}'

    class Loops:
        def to_response_data(self):
            return {"again": self}

    _refused({"x": Loops()}, "$.x.again")


def test_rt_t08_a_model_returned_whole_matches_its_own_to_json(orm_db):
    _, Gadget = orm_db
    for pk in (1, 2):
        model = Gadget.find(pk)
        assert isinstance(model.made_at, dt.datetime)
        assert isinstance(model.price, Decimal)
        assert isinstance(model.blob, bytes)
        assert Response()(model).content.decode("utf-8") == model.to_json()
    # The values are the RT-T01/RT-T03/RT-T05/RT-T07 forms, not str().
    assert json.loads(Gadget.find(2).to_json()) == {
        "id": 2, "name": "Bolt", "made_at": "2026-12-08T10:00:00.25",
        "price": "0.10", "blob": "aGk="}
    # DatabaseResult.to_json() follows the same rule as response().
    db, _ = orm_db
    result = db.fetch("SELECT id, blob FROM gadget ORDER BY id")
    assert result.to_json() == Response().json(result).content.decode()


# ════════════════════════════════════════════════════════════════════════════
# redirect-contract (builder)
# ════════════════════════════════════════════════════════════════════════════

def test_rt_d01_the_five_redirect_statuses_are_accepted():
    for status in (301, 302, 303, 307, 308):
        resp = Response().redirect("/x", status)
        headers = _headers(resp)
        assert resp.status_code == status
        assert headers["location"] == "/x"
        assert resp.content == b""
        assert "content-type" not in headers
        assert _field_count(resp, "location") == 1
    assert Response().redirect("/x").status_code == 302
    # A second redirect replaces the Location, never adds one.
    assert _field_count(Response().redirect("/a").redirect("/b"), "location") == 1


def _redirect_refused(*args):
    resp = Response()
    with pytest.raises(ValueError):
        resp.redirect(*args)
    assert resp.status_code == 200 and "location" not in _headers(resp)


def test_rt_d02_any_other_redirect_status_is_refused():
    for status in (200, 304, 300, 305, 404, 500):
        _redirect_refused("/x", status)


def test_rt_d03_non_ascii_is_percent_encoded():
    assert _headers(Response().redirect("/café?q=é"))["location"] == "/caf%C3%A9?q=%C3%A9"
    assert _headers(Response().redirect("https://example.com/a?b=1#c"))["location"] == \
        "https://example.com/a?b=1#c"


def test_rt_d04_surrounding_whitespace_or_an_empty_location_is_refused():
    for bad in (" /x", "/x ", "", "/x\r\nSet-Cookie: a=1", "/x\x00", "/a\tb", "/a b"):
        _redirect_refused(bad)


# ════════════════════════════════════════════════════════════════════════════
# file-delivery (real temporary filesystem, builder)
# ════════════════════════════════════════════════════════════════════════════

def test_rt_f01_a_directory_is_404(tmp_path):
    resp = Response().file(str(tmp_path))
    assert resp.status_code == 404
    assert resp.content == b"File not found"


def test_rt_f02_a_missing_file_is_404(tmp_path):
    resp = Response().file(str(tmp_path / "missing.txt"))
    assert resp.status_code == 404
    assert resp.content == b"File not found"


def test_rt_f03_a_fifo_is_404_and_the_call_does_not_block(tmp_path):
    # POSIX makes a real named pipe; Windows has none, so per the fixture it
    # runs the RT-F01 directory case a second time instead.
    if hasattr(os, "mkfifo"):
        target = tmp_path / "pipe"
        os.mkfifo(target)
    else:
        target = tmp_path / "not-a-file"
        target.mkdir()
    started = time.monotonic()
    resp = Response().file(str(target))
    assert (time.monotonic() - started) * 1000 < 1000
    assert resp.status_code == 404


def test_rt_f04_a_dot_dot_segment_is_403_before_opening(tmp_path):
    (tmp_path / "secret.env").write_text("TOKEN=1")
    (tmp_path / "downloads").mkdir()
    for kwargs in ({}, {"root": str(tmp_path)}):
        resp = Response().file("downloads/../secret.env", **kwargs)
        assert resp.status_code == 403
        assert b"TOKEN" not in resp.content
    assert Response().file(str(tmp_path / "downloads" / ".." / "secret.env")).status_code == 403


def _reparse_link(link: Path, target: Path) -> str:
    """A link out of the root: a symlink where the OS allows one, else (Windows
    without the symlink privilege) a directory junction. Returns the path to
    ask for, relative to the link's parent."""
    try:
        os.symlink(target, link)
        return link.name
    except OSError:
        if not IS_WINDOWS:
            raise
    import _winapi
    _winapi.CreateJunction(str(target.parent), str(link))
    return f"{link.name}/{target.name}"


def test_rt_f05_a_symlink_out_of_root_is_403(tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("outside the root")
    (public / "inside.txt").write_text("fine")
    asked = _reparse_link(public / "link", secret)
    assert Path(public / asked).resolve() == secret.resolve()  # the link really resolves out
    resp = Response().file(asked, root=str(public))
    assert resp.status_code == 403
    assert Response().file("inside.txt", root=str(public)).status_code == 200


def test_rt_f06_an_absolute_path_without_root_is_served(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("served")
    resp = Response().file(str(outside.resolve()))
    assert resp.status_code == 200
    assert _headers(resp)["content-length"] == "6"


def test_rt_f08_content_type_comes_from_the_shared_table(tmp_path):
    assert len(MIME_TABLE) == 30
    for ext, expected in MIME_TABLE.items():
        target = tmp_path / f"asset{ext}"
        target.write_bytes(b"x")
        assert _headers(Response().file(str(target)))["content-type"] == expected, ext
        # An explicit type wins.
        assert _headers(Response().file(str(target), content_type="text/x-mine"))["content-type"] == \
            "text/x-mine"


def test_rt_f09_an_unknown_extension_is_octet_stream(tmp_path):
    (tmp_path / "data.qqq").write_bytes(b"x")
    assert _headers(Response().file("data.qqq", root=str(tmp_path)))["content-type"] == \
        "application/octet-stream"


def test_rt_f10_download_uses_the_basename(tmp_path):
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "report.csv").write_text("a,b\n")
    headers = _headers(Response().file("dir/report.csv", download=True, root=str(tmp_path)))
    assert headers["content-disposition"] == 'attachment; filename="report.csv"'
    assert "content-disposition" not in _headers(Response().file("dir/report.csv", root=str(tmp_path)))


def test_rt_f11_a_non_ascii_filename_gets_filename_star(tmp_path):
    target = tmp_path / "cv.pdf"
    target.write_bytes(b"%PDF")
    headers = _headers(Response().file(str(target), download=True, filename="résumé.pdf"))
    assert headers["content-disposition"] == \
        "attachment; filename=\"r_sum_.pdf\"; filename*=UTF-8''r%C3%A9sum%C3%A9.pdf"
    # A quote or backslash in an ASCII name is escaped inside the quoted string.
    headers = _headers(Response().file(str(target), download=True, filename='a"b.pdf'))
    assert headers["content-disposition"] == 'attachment; filename="a\\"b.pdf"'


def test_rt_f12_a_filename_with_a_separator_or_control_is_refused(tmp_path):
    target = tmp_path / "cv.pdf"
    target.write_bytes(b"%PDF")
    for bad in ("a/b.pdf", "a\\b.pdf", "a\r\nb.pdf", "a\x00b.pdf", "", ".."):
        with pytest.raises(ValueError):
            Response().file(str(target), download=True, filename=bad)


# ════════════════════════════════════════════════════════════════════════════
# canonical-surface
# ════════════════════════════════════════════════════════════════════════════

def test_rt_s01_every_neutral_operation_exists():
    resp = Response()
    for name in FIXTURE["invariants"][-1]["cases"][0]["then"]["has"]:
        assert callable(getattr(resp, name, None)), name


def test_rt_s02_file_takes_the_six_canonical_arguments():
    params = list(inspect.signature(Response.file).parameters)
    assert params == ["self", "path", "status", "content_type", "download", "filename", "root"]
    defaults = {n: p.default for n, p in inspect.signature(Response.file).parameters.items()}
    assert defaults["status"] == 200 and defaults["content_type"] is None
    assert defaults["download"] is False and defaults["filename"] is None and defaults["root"] is None


def test_rt_s03_ruby_drops_csv_and_add_cors_headers():
    # Ruby-only case: every other port asserts the names never existed.
    assert not hasattr(Response, "csv")
    assert not hasattr(Response, "add_cors_headers")


# ════════════════════════════════════════════════════════════════════════════
# Wire cases: the real app over a real TCP socket, on BOTH servers
# ════════════════════════════════════════════════════════════════════════════

ROUTES = '''
import math
import os

from tina4_python.core.router import get, middleware


class Opaque:
    """No to_response_data, no to_dict: JSON cannot represent it."""
    def __repr__(self):
        return "SENTINEL-OPAQUE-A10"
    __str__ = __repr__


class AfterHook:
    @staticmethod
    def after_mark(request, response):
        response.header("X-After", "1")
        response.status(202)
        return request, response


@get("/a01")
async def a01(request, response):
    response.status(202).text("ok")
    return response


@get("/a02")
async def a02(request, response):
    return None


@get("/a03")
async def a03(request, response):
    response.json({"a": 1})


@get("/a03/header")
async def a03_header(request, response):
    response.header("X-Only", "1")


@get("/a04")
async def a04(request, response):
    return {"b": 2, "a": 1}


@get("/a05")
async def a05(request, response):
    return "<h1>name</h1>"


@get("/a06")
async def a06(request, response):
    return "hello"


@get("/a07")
async def a07(request, response):
    return bytes([0x00, 0xFF])


@get("/a08/bool")
async def a08_bool(request, response):
    return True


@get("/a08/int")
async def a08_int(request, response):
    return 42


@get("/a08/float")
async def a08_float(request, response):
    return 1.5


@get("/a09")
async def a09(request, response):
    return 404


@get("/a10")
async def a10(request, response):
    return Opaque()


@get("/j02/first")
async def j02_nan(request, response):
    return {"x": math.nan}


@get("/j02/second")
async def j02_inf(request, response):
    return {"x": math.inf}


@get("/j03")
async def j03(request, response):
    return {"n": 9007199254740992}


@get("/j08")
async def j08(request, response):
    response.header("X-Before", "1")
    return {"x": Opaque()}


@middleware(AfterHook)
@get("/b01")
async def b01(request, response):
    return response.json({"a": 1})


@get("/b02")
async def b02(request, response):
    response.header("content-type", "text/plain")
    response.header("Content-Type", "text/csv")
    return response.text("x")


@get("/b03")
async def b03(request, response):
    response.cookie("a", "1")
    response.cookie("b", "2")
    return "x"


@get("/n01")
async def n01(request, response):
    return {"a": 1}


@get("/n02/{code:int}")
async def n02(code, request, response):
    return response.status(code).json({"a": 1})


@get("/n03")
async def n03(request, response):
    response.status(304)
    response.header("ETag", '"v1"')
    return response.json({"a": 1})


@get("/d05")
async def d05(request, response):
    response.cookie("s", "1")
    return response.redirect("/x")


@get("/f07")
async def f07(request, response):
    return response.file(os.environ["RT_BIG_FILE"])


@get("/f13")
async def f13(request, response):
    return response.file(os.environ["RT_SMALL_FILE"])


@get("/pid")
async def pid(request, response):
    # The serving process. On Windows a venv python.exe is a launcher that
    # starts the real interpreter as a child, so the Popen pid is not it.
    return {"pid": os.getpid()}


@get("/t08/{pk:int}")
async def t08(pk, request, response):
    from src.app.gadget import Gadget
    return Gadget.find(pk)
'''

GADGET_MODEL = '''
import os
from decimal import Decimal

from tina4_python.database import Database
from tina4_python.orm import ORM, Field, IntegerField, StringField, DateTimeField, BlobField

_db = Database("sqlite:///" + os.environ["RT_DB_PATH"])


class Gadget(ORM):
    _db = _db
    table_name = "gadget"
    id = IntegerField(primary_key=True)
    name = StringField()
    made_at = DateTimeField()
    price = Field(Decimal)
    blob = BlobField()
'''


def _make_db(path: Path) -> None:
    with sqlite3.connect(path) as raw:
        raw.execute("CREATE TABLE gadget (id INTEGER PRIMARY KEY, name TEXT, "
                    "made_at TEXT, price TEXT, blob BLOB)")
        raw.execute("INSERT INTO gadget VALUES (1, 'Wíd', '2026-12-08T10:00:00.250000', "
                    "'12.50', ?)", (b"\x00\xffhi",))


def _write_app(project: Path, port: int) -> None:
    (project / "src" / "routes" / "contract.py").write_text(ROUTES, encoding="utf-8")
    (project / "src" / "app").mkdir(parents=True, exist_ok=True)
    (project / "src" / "app" / "gadget.py").write_text(GADGET_MODEL, encoding="utf-8")
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


class Wire:
    """One booted child server: its process, port and log locations."""

    def __init__(self, proc, port, kind, log_dir, db_path):
        self.proc, self.port, self.kind = proc, port, kind
        self.log_dir, self.db_path = log_dir, db_path

    def request(self, path, method="GET", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, headers={"Accept": "application/json", **(headers or {})})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, resp.getheaders(), body
        finally:
            conn.close()

    def head_raw(self, path) -> tuple[bytes, bytes]:
        """A HEAD over a raw socket: the header block and EVERY byte after it.

        http.client never reads a body after HEAD, so it cannot see one sent in
        breach of RFC 9110 s9.3.2. Connection: close makes the server end the
        exchange, so whatever it wrote after the head arrives before EOF.
        """
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(f"HEAD {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
            data = b""
            while True:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        return head, rest

    def log_text(self) -> str:
        parts = [read_child_log(self.proc)]
        for log in Path(self.log_dir).rglob("*.log"):
            parts.append(log.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(parts)


def _one(headers, name):
    values = [v for n, v in headers if n.lower() == name.lower()]
    assert len(values) <= 1, f"{name} sent {len(values)} times: {values}"
    return values[0] if values else None


def _count(headers, name):
    return sum(1 for n, _ in headers if n.lower() == name.lower())


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def wire(request, tmp_path_factory):
    kind = request.param
    root = tmp_path_factory.mktemp(f"rt_{kind}")
    big = root / "big.bin"
    with open(big, "wb") as handle:
        handle.truncate(BIG_FILE_BYTES)  # a real 64 MiB file on disk
    small = root / "ten.txt"
    small.write_bytes(b"0123456789")
    db_path = root / "gadget.db"
    _make_db(db_path)
    log_dir = root / "logs"
    env = {
        "TINA4_DEBUG": "false",
        "TINA4_LOG_DIR": str(log_dir),
        "TINA4_DEFAULT_WEBSERVER": "true" if kind == "builtin" else "false",
        "RT_BIG_FILE": str(big),
        "RT_SMALL_FILE": str(small),
        "RT_DB_PATH": str(db_path),
    }
    proc, port = boot_child_server(root, _write_app, extra_env=env, log_dir=log_dir,
                                   unset_env=("TINA4_DEFAULT_WEBSERVER",))
    server = Wire(proc, port, kind, log_dir, db_path)
    try:
        # Prove which server answered: uvicorn names itself, the built-in does not.
        _, headers, _ = server.request("/a06")
        server_header = (_one(headers, "server") or "").lower()
        assert ("uvicorn" in server_header) == (kind == "uvicorn"), (kind, server_header)
        yield server
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


# ── automatic-selection-is-explicit ─────────────────────────────────────────

def test_rt_a01_a_returned_response_builder_is_used_unchanged(wire):
    status, headers, body = wire.request("/a01")
    assert (status, _one(headers, "content-type"), body) == (202, "text/plain; charset=utf-8", b"ok")


def test_rt_a02_a_handler_that_returns_nothing_and_touched_nothing_answers_204(wire):
    status, headers, body = wire.request("/a02")
    assert status == 204
    assert body == b""
    assert _one(headers, "content-type") is None
    assert _one(headers, "content-length") is None


def test_rt_a03_a_handler_that_returns_nothing_keeps_the_body_it_set(wire):
    status, headers, body = wire.request("/a03")
    assert (status, _one(headers, "content-type"), body) == (200, "application/json", b'{"a":1}')
    # Touching only a header is still touching: the response goes as left.
    status, headers, body = wire.request("/a03/header")
    assert status == 200 and _one(headers, "x-only") == "1"


def test_rt_a04_a_returned_map_is_strict_json(wire):
    status, headers, body = wire.request("/a04")
    assert (status, _one(headers, "content-type"), body) == (200, "application/json", b'{"b":2,"a":1}')


def test_rt_a05_a_returned_string_that_looks_like_markup_is_text_not_html(wire):
    status, headers, body = wire.request("/a05")
    assert (status, _one(headers, "content-type"), body) == \
        (200, "text/plain; charset=utf-8", b"<h1>name</h1>")


def test_rt_a06_a_returned_plain_string_is_text(wire):
    status, headers, body = wire.request("/a06")
    assert (status, _one(headers, "content-type"), body) == (200, "text/plain; charset=utf-8", b"hello")


def test_rt_a07_a_returned_byte_string_is_octet_stream(wire):
    status, headers, body = wire.request("/a07")
    assert (status, _one(headers, "content-type"), body.hex()) == (200, "application/octet-stream", "00ff")


def test_rt_a08_a_returned_boolean_or_number_is_a_json_scalar(wire):
    for path, expected in (("/a08/bool", b"true"), ("/a08/int", b"42"), ("/a08/float", b"1.5")):
        status, headers, body = wire.request(path)
        assert (status, _one(headers, "content-type"), body) == (200, "application/json", expected)


def test_rt_a09_a_returned_integer_is_never_taken_as_a_status(wire):
    status, headers, body = wire.request("/a09")
    assert (status, _one(headers, "content-type"), body) == (200, "application/json", b"404")


def _assert_production_500(wire, path, path_in_log, excluded):
    status, headers, body = wire.request(path)
    assert status == 500
    assert _one(headers, "content-type") == "application/json"
    envelope = json.loads(body)
    assert list(envelope) == ["error", "code", "message", "status", "request_id"]
    assert envelope["status"] == 500 and envelope["message"] == "Internal Server Error"
    for value in excluded:
        assert not re.search(value, body.decode()), f"{value!r} leaked into the body"
    deadline = time.time() + 5
    log = ""
    while time.time() < deadline:
        log = wire.log_text()
        if path_in_log in log:
            break
        time.sleep(0.1)
    assert "ResponseSerializationError" in log
    assert path_in_log in log
    for value in excluded:
        assert not re.search(value, log), f"{value!r} leaked into the log"
    return headers


def test_rt_a10_a_returned_value_json_cannot_represent_is_a_production_500(wire):
    _assert_production_500(wire, "/a10", "at $:", ["SENTINEL-OPAQUE-A10"])


def test_rt_j02_nan_and_infinity_are_refused(wire):
    _assert_production_500(wire, "/j02/first", "$.x", [r"(?i)\bnan\b"])
    _assert_production_500(wire, "/j02/second", "$.x", [r"(?i)\binf(inity)?\b"])


def test_rt_j03_an_unsafe_integer_is_refused(wire):
    _assert_production_500(wire, "/j03", "$.n", ["9007199254740992"])


def test_rt_j08_a_serialization_failure_commits_nothing(wire):
    headers = _assert_production_500(wire, "/j08", "$.x", ["SENTINEL-OPAQUE-A10"])
    assert _one(headers, "x-before") is None


# ── one-buffered-builder ────────────────────────────────────────────────────

def test_rt_b01_an_after_hook_can_still_change_a_response_a_helper_built(wire):
    status, headers, body = wire.request("/b01")
    assert (status, _one(headers, "x-after"), body) == (202, "1", b'{"a":1}')


def test_rt_b02_a_header_set_twice_under_different_casing_is_one_field(wire):
    _, headers, _ = wire.request("/b02")
    assert _count(headers, "content-type") == 1
    # Builder level: any singleton header, not only Content-Type.
    resp = Response().header("x-thing", "1").header("X-Thing", "2")
    assert _field_count(resp, "x-thing") == 1 and _headers(resp)["x-thing"] == "2"
    # add_header() is the explicit append.
    assert _field_count(Response().add_header("Link", "<a>").add_header("link", "<b>"), "link") == 2


def test_rt_b03_set_cookie_accumulates(wire):
    _, headers, _ = wire.request("/b03")
    assert _count(headers, "set-cookie") == 2


# ── bodyless-finalisation ───────────────────────────────────────────────────

def test_rt_n01_head_keeps_the_get_headers_and_sends_nothing(wire):
    status, headers, body = wire.request("/n01", method="HEAD")
    assert status == 200
    assert _one(headers, "content-type") == "application/json"
    assert _one(headers, "content-length") == "7"
    head, rest = wire.head_raw("/n01")
    assert head.startswith(b"HTTP/1.1 200")
    assert rest == b"", f"HEAD sent {len(rest)} body bytes"


def test_rt_n02_204_and_205_carry_no_representation(wire):
    for code in (204, 205):
        status, headers, body = wire.request(f"/n02/{code}")
        assert status == code
        assert body == b""
        assert _one(headers, "content-type") is None
        assert _one(headers, "content-length") is None


def test_rt_n03_304_keeps_validators_only(wire):
    status, headers, body = wire.request("/n03")
    assert status == 304
    assert body == b""
    assert _one(headers, "etag") == '"v1"'
    assert _one(headers, "content-type") is None
    assert _one(headers, "content-length") is None


def test_bodyless_rules_at_the_builder():
    # The finaliser's header build applies the same rules a fake server would
    # never prove; the wire cases above prove the transport honours them.
    for code in (204, 205, 304):
        resp = Response().status(code).header("ETag", '"v1"').json({"a": 1})
        headers = _headers(resp)
        assert "content-type" not in headers and "content-length" not in headers
        assert headers["etag"] == '"v1"'


# ── redirect-contract (wire) ────────────────────────────────────────────────

def test_rt_d05_a_redirect_keeps_cookies_set_before_it(wire):
    status, headers, body = wire.request("/d05")
    assert status == 302
    assert _count(headers, "set-cookie") == 1
    assert _one(headers, "location") == "/x"
    assert _one(headers, "content-type") is None
    assert body == b""


# ── file-delivery (wire) ────────────────────────────────────────────────────

def test_rt_f13_head_on_a_file_sends_no_bytes(wire):
    status, headers, body = wire.request("/f13", method="HEAD")
    assert (status, _one(headers, "content-length")) == (200, "10")
    head, rest = wire.head_raw("/f13")
    assert head.startswith(b"HTTP/1.1 200")
    assert rest == b"", f"HEAD on a file sent {len(rest)} body bytes"
    status, headers, body = wire.request("/f13")
    assert (status, _one(headers, "content-type"), body) == (200, "text/plain; charset=utf-8", b"0123456789")


def _read_head(sock) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        assert chunk, "server closed before the head arrived"
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def test_rt_f07_a_large_file_streams_under_a_memory_ceiling(wire):
    # Warm the route so one-off imports are not counted as growth.
    assert wire.request("/f13")[0] == 200
    server_pid = json.loads(wire.request("/pid")[2])["pid"]
    time.sleep(0.5)
    baseline = process_rss_mb(server_pid)
    assert baseline > 20, f"could not read the server's memory (pid {server_pid}): {baseline}"

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    sock.settimeout(30)
    sock.connect(("127.0.0.1", wire.port))
    peak = baseline
    try:
        sock.sendall(b"GET /f07 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        head, received = _read_head(sock)
        assert head.split(b"\r\n")[0].split(b" ")[1] == b"200"
        assert b"content-length: 67108864" in head.lower()
        received = len(received)
        # A slow reader: a trickle for a while, sampling the server's memory as
        # the transport stalls on backpressure.
        trickle_until = time.monotonic() + 2.0
        while time.monotonic() < trickle_until:
            received += len(sock.recv(16 * 1024))
            peak = max(peak, process_rss_mb(server_pid))
            time.sleep(0.05)
        while received < BIG_FILE_BYTES:
            chunk = sock.recv(1024 * 1024)
            if not chunk:
                break
            received += len(chunk)
            if received % (8 * 1024 * 1024) < 1024 * 1024:
                peak = max(peak, process_rss_mb(server_pid))
        assert received == BIG_FILE_BYTES
    finally:
        sock.close()
    growth = peak - baseline
    assert growth < RSS_CEILING_MIB, f"{wire.kind}: RSS grew {growth:.1f} MiB serving 64 MiB"


# ── RT-T08 over the wire ────────────────────────────────────────────────────

def test_rt_t08_a_model_returned_whole_matches_its_own_to_json_over_the_wire(wire):
    status, headers, body = wire.request("/t08/1")
    assert status == 200 and _one(headers, "content-type") == "application/json"
    from tina4_python.database import Database
    from tina4_python.orm import ORM, BlobField, DateTimeField, Field, IntegerField, StringField
    db = Database(f"sqlite:///{wire.db_path}")
    try:
        class Gadget(ORM):
            _db = db
            table_name = "gadget"
            id = IntegerField(primary_key=True)
            name = StringField()
            made_at = DateTimeField()
            price = Field(Decimal)
            blob = BlobField()

        assert body.decode("utf-8") == Gadget.find(1).to_json()
        assert json.loads(body)["made_at"] == "2026-12-08T10:00:00.25"
    finally:
        db.close()
