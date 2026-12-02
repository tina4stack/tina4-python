# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Two dispatch guarantees, proven on a REAL child server over REAL sockets.

1. response.stream() sends bytes chunks byte-for-byte (parity with the fix for
   tina4-nodejs#228, where Buffer chunks were decoded to UTF-8 text and every
   invalid byte arrived as U+FFFD). str chunks are sent as UTF-8.

2. A path parameter named like the handler's own request/response argument
   (``request``, ``req``, ``response``, ``res``) never replaces that argument
   (parity with the fix for tina4-nodejs#233). The segment is still in
   ``request.params``. Other path parameters keep binding by name, in any
   position.

No mocks: the routes run in a real ``tina4_python`` server process.
"""

import http.client
import json

import pytest

from conftest import boot_child_server

ALL_BYTES = bytes(i % 256 for i in range(512))
JPEG_HEAD = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x80, 0x9C, 0x00, 0x00])

APP = r'''
import asyncio
from tina4_python.core.router import get
from tina4_python.core.request import Request
from tina4_python.core.response import Response
from tina4_python.core.server import run

ALL_BYTES = bytes(i % 256 for i in range(512))
JPEG_HEAD = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x80, 0x9C, 0x00, 0x00])


def describe(value):
    if isinstance(value, str):
        return "string:" + value
    if isinstance(value, Request):
        return "request"
    if isinstance(value, Response):
        return "response"
    return type(value).__name__


def pick_response(*values):
    for value in values:
        if isinstance(value, Response):
            return value
    raise RuntimeError("no Response among the handler arguments")


@get("/stream-binary/async-bytes")
async def stream_async_bytes(request, response):
    async def gen():
        yield JPEG_HEAD
        yield ALL_BYTES
    return response.stream(gen(), "application/octet-stream")


@get("/stream-binary/sync-bytes")
async def stream_sync_bytes(request, response):
    def gen():
        yield JPEG_HEAD
        yield bytearray(ALL_BYTES)
    return response.stream(gen(), "application/octet-stream")


@get("/stream-binary/mixed")
async def stream_mixed(request, response):
    async def gen():
        yield "naïve "
        yield b"\x00\xff"
        yield " ✓"
    return response.stream(gen(), "application/octet-stream")


@get("/stream-binary/split-multibyte")
async def stream_split(request, response):
    async def gen():
        yield b"caf\xc3"
        yield b"\xa9"
    return response.stream(gen(), "text/plain; charset=utf-8")


@get("/rn/items/{request}")
async def rn_request(request, response):
    out = pick_response(request, response)
    params = request.params if isinstance(request, Request) else {}
    return out.json({"first": describe(request), "second": describe(response),
                     "param": params.get("request")})


@get("/rn/outs/{response}")
async def rn_response(request, response):
    out = pick_response(request, response)
    params = request.params if isinstance(request, Request) else {}
    return out.json({"first": describe(request), "second": describe(response),
                     "param": params.get("response")})


@get("/rn/short/{req}")
async def rn_req(req, res):
    out = pick_response(req, res)
    params = req.params if isinstance(req, Request) else {}
    return out.json({"first": describe(req), "second": describe(res),
                     "param": params.get("req")})


@get("/rn/shortres/{res}")
async def rn_res(req, res):
    out = pick_response(req, res)
    params = req.params if isinstance(req, Request) else {}
    return out.json({"first": describe(req), "second": describe(res),
                     "param": params.get("res")})


@get("/rn/things/{id}")
async def rn_things(request, id, response):
    out = pick_response(request, id, response)
    return out.json({"first": describe(request), "id": id, "third": describe(response)})


@get("/rn/legacy/{id}")
async def rn_legacy(id, request, response):
    return response.json({"id": id, "second": describe(request), "third": describe(response)})


@get("/rn/defaults/{id}")
async def rn_defaults(request, response, id, _kind="kept"):
    # AutoCRUD's handlers carry a defaulted extra (_cls=model_class): it must
    # keep its default, never be filled with the request or response.
    return response.json({"first": describe(request), "second": describe(response),
                          "id": id, "kind": _kind})


@get("/rn/positional/{id}")
def rn_positional(a, b, id):
    # Unnamed, unannotated framework slots still bind positionally.
    return b.json({"a": describe(a), "b": describe(b), "id": id})


run(host="127.0.0.1", port=__PORT__, no_browser=True, no_reload=True)
'''


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("stream_binary_reserved_args")

    def write_app(project, port):
        (project / "app.py").write_text(APP.replace("__PORT__", str(port)), encoding="utf-8")

    proc, port = boot_child_server(tmp_path, write_app)
    try:
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def _get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type", ""), resp.read()
    finally:
        conn.close()


def _get_json(port, path):
    status, _, body = _get(port, path)
    try:
        return status, json.loads(body.decode("utf-8"))
    except ValueError:
        return status, body[:200]


class TestStreamBinary:
    def test_async_bytes_chunks_arrive_byte_for_byte(self, server):
        status, content_type, body = _get(server, "/stream-binary/async-bytes")
        assert status == 200
        assert content_type == "application/octet-stream"
        assert body == JPEG_HEAD + ALL_BYTES

    def test_sync_bytes_and_bytearray_chunks_arrive_byte_for_byte(self, server):
        status, _, body = _get(server, "/stream-binary/sync-bytes")
        assert status == 200
        assert body == JPEG_HEAD + ALL_BYTES

    def test_str_chunks_are_utf8_and_bytes_chunks_raw_in_one_stream(self, server):
        _, _, body = _get(server, "/stream-binary/mixed")
        assert body == "naïve ".encode() + b"\x00\xff" + " ✓".encode()

    def test_multibyte_character_split_across_chunks_is_intact(self, server):
        _, _, body = _get(server, "/stream-binary/split-multibyte")
        assert body == "café".encode()


@pytest.mark.parametrize("path,param", [
    ("/rn/items/abc", "abc"),
    ("/rn/outs/xyz", "xyz"),
    ("/rn/short/s1", "s1"),
    ("/rn/shortres/r1", "r1"),
])
def test_reserved_name_path_param_does_not_replace_handler_args(server, path, param):
    status, body = _get_json(server, path)
    assert status == 200, body
    assert body["first"] == "request", body
    assert body["second"] == "response", body
    assert body["param"] == param, body


def test_ordinary_path_param_binds_by_name_in_the_middle(server):
    status, body = _get_json(server, "/rn/things/42")
    assert status == 200, body
    assert body == {"first": "request", "id": "42", "third": "response"}


def test_a_defaulted_extra_parameter_keeps_its_default(server):
    status, body = _get_json(server, "/rn/defaults/9")
    assert status == 200, body
    assert body == {"first": "request", "second": "response", "id": "9", "kind": "kept"}


def test_unnamed_slots_bind_request_then_response(server):
    status, body = _get_json(server, "/rn/positional/5")
    assert status == 200, body
    assert body == {"a": "request", "b": "response", "id": "5"}


def test_ordinary_path_param_first_still_binds(server):
    status, body = _get_json(server, "/rn/legacy/7")
    assert status == 200, body
    assert body == {"id": "7", "second": "request", "third": "response"}
