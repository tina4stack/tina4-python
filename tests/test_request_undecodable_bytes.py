# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bytes that are not valid UTF-8 in a header, the query string or a form body.

They arrive from the client as raw bytes. Decoding them used to raise out of
the application before any route or error page ran. Each such byte now reads
as U+FFFD and the request is answered. Valid UTF-8 reads exactly as before.

The ASGI scope is driven through the real ``core.server.app`` (the scope an
ASGI server hands over carries these bytes as they arrived). No test doubles.
"""
import asyncio

import pytest

from tina4_python.core.router import noauth, post
from tina4_python.core.server import app


@pytest.fixture(autouse=True)
def _routes():
    """Registered per test: other suites clear the shared route table."""

    @post("/rub/echo")
    @noauth()
    async def _rub_echo(request, response):
        return response.json({
            "header": request.headers.get("x-thing"),
            "query": request.query.get("a"),
            "body": (request.body or {}).get("a") if isinstance(request.body, dict) else None,
        })


def _send(headers=(), query=b"", body=b""):
    scope = {
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/rub/echo", "raw_path": b"/rub/echo", "query_string": query,
        "headers": list(headers) + [(b"content-length", str(len(body)).encode())],
        "client": ("127.0.0.1", 0), "server": ("localhost", 7145), "root_path": "",
    }
    sent = {"status": None, "body": b""}

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
        elif message["type"] == "http.response.body":
            sent["body"] += message.get("body", b"") or b""

    asyncio.run(app(scope, receive, send))
    return sent


def test_undecodable_header_bytes_do_not_end_the_request():
    sent = _send(headers=[(b"x-thing", b"ok\xff")])
    assert sent["status"] == 200
    assert '"header":"ok\ufffd"'.encode() in sent["body"]  # direct Unicode (ADR-0050)


def test_undecodable_query_bytes_do_not_end_the_request():
    sent = _send(query=b"a=x\xff")
    assert sent["status"] == 200
    assert '"query":"x\ufffd"'.encode() in sent["body"]


def test_undecodable_form_body_bytes_do_not_end_the_request():
    sent = _send(headers=[(b"content-type", b"application/x-www-form-urlencoded")], body=b"a=x\xff")
    assert sent["status"] == 200
    assert '"body":"x\ufffd"'.encode() in sent["body"]


def test_valid_utf8_still_reads_as_written():
    sent = _send(headers=[(b"x-thing", "café".encode()), (b"content-type", b"application/x-www-form-urlencoded")],
                 query="a=café".encode(), body="a=café".encode())
    assert sent["status"] == 200
    assert '"header":"café"'.encode() in sent["body"] or b'"header":"caf\\u00e9"' in sent["body"]
