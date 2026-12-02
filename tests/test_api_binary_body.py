# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The buffered Api verbs keep a binary response body byte-for-byte (ADR-0109).

The body used to be decoded with ``errors="replace"``, so every byte that is not
valid UTF-8 came back as U+FFFD and an image fetched through ``Api`` was
destroyed, while the status and headers arrived intact. PHP and Ruby already
returned the raw bytes (their strings are byte strings); Python and Node now
match them:

* a body that is valid UTF-8 is still decoded (and JSON-parsed when it parses),
  exactly as before;
* a body that is NOT valid UTF-8 is returned as the raw ``bytes``, alongside the
  usual ``http_code`` and ``headers`` - on a 2xx and on an error status alike.

Every case is a real round trip to a real local ``http.server`` on 127.0.0.1.
No mocks, no injected transport.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tina4_python.api import Api

ALL_BYTES = bytes(i % 256 for i in range(512))
JPEG_HEAD = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x80, 0x9C, 0x00, 0x00])
IMAGE = JPEG_HEAD + ALL_BYTES


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/photo.jpg":
            self._send(200, "image/jpeg", IMAGE)
        elif self.path == "/text":
            self._send(200, "text/plain; charset=utf-8", "café ✓ a\x00b".encode("utf-8"))
        elif self.path == "/json":
            self._send(200, "application/json", json.dumps({"name": "café"}).encode("utf-8"))
        elif self.path == "/missing.bin":
            self._send(404, "application/octet-stream", b"\xff\xfe\x00gone")
        else:
            self._send(404, "text/plain", b"not found")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length)
        self._send(200, "application/octet-stream", data)


@pytest.fixture(scope="module")
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_binary_body_comes_back_as_the_exact_bytes_with_status_and_headers(base_url):
    result = Api(base_url).get("/photo.jpg")
    assert result["error"] is None
    assert result["http_code"] == 200
    assert result["headers"]["Content-Type"] == "image/jpeg"
    assert isinstance(result["body"], bytes)
    assert result["body"] == IMAGE


def test_binary_request_body_round_trips_through_send_request(base_url):
    result = Api(base_url).send_request("POST", "/echo", IMAGE, "application/octet-stream")
    assert result["http_code"] == 200
    assert result["body"] == IMAGE


def test_binary_error_body_is_kept_as_bytes_too(base_url):
    result = Api(base_url).get("/missing.bin")
    assert result["http_code"] == 404
    assert result["headers"]["Content-Type"] == "application/octet-stream"
    assert result["body"] == b"\xff\xfe\x00gone"


def test_utf8_text_body_is_still_a_decoded_str(base_url):
    result = Api(base_url).get("/text")
    assert result["http_code"] == 200
    assert result["body"] == "café ✓ a\x00b"


def test_json_body_is_still_parsed(base_url):
    result = Api(base_url).get("/json")
    assert result["body"] == {"name": "café"}
