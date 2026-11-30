# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Content-Type precedence for post/put/patch, send_request and stream_bytes
# (cross-framework rule, same as tina4-ruby):
#   1. an explicit per-call content_type wins,
#   2. else a Content-Type configured on the client (constructor headers /
#      add_headers, or a stream's per-call extra_headers) applies,
#   3. else application/json.
# Every test drives a REAL loopback HTTP server that records the Content-Type
# it actually received. No mocks.
import http.server
import threading

import pytest

from tina4_python.api import Api

FORM = "application/x-www-form-urlencoded"


class _ContentTypeRecorder:
    def __init__(self):
        self.content_type = None
        self.body = None
        recorder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _record(self):
                length = int(self.headers.get("Content-Length") or 0)
                recorder.body = self.rfile.read(length) if length else b""
                recorder.content_type = self.headers.get("Content-Type")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_POST = do_PUT = do_PATCH = _record

        self._httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def server():
    recorder = _ContentTypeRecorder()
    yield recorder
    recorder.stop()


@pytest.mark.parametrize("verb", ["post", "put", "patch"])
class TestVerbContentType:
    def test_explicit_content_type_is_sent(self, server, verb):
        getattr(Api(server.base_url), verb)("/x", body="a=b", content_type=FORM)
        assert server.content_type == FORM

    def test_explicit_content_type_beats_configured(self, server, verb):
        api = Api(server.base_url, headers={"Content-Type": "text/plain"})
        getattr(api, verb)("/x", body="a=b", content_type=FORM)
        assert server.content_type == FORM

    def test_explicit_content_type_beats_configured_in_any_case(self, server, verb):
        api = Api(server.base_url, headers={"content-type": "text/plain"})
        getattr(api, verb)("/x", body="a=b", content_type=FORM)
        assert server.content_type == FORM

    def test_configured_content_type_applies_when_none_given(self, server, verb):
        api = Api(server.base_url, headers={"Content-Type": "application/vnd.api+json"})
        getattr(api, verb)("/x", body={"a": 1})
        assert server.content_type == "application/vnd.api+json"
        assert server.body == b'{"a": 1}'

    def test_add_headers_content_type_applies_to_a_string_body(self, server, verb):
        api = Api(server.base_url)
        api.add_headers({"content-type": "text/plain"})
        getattr(api, verb)("/x", body="hi")
        assert server.content_type == "text/plain"

    def test_defaults_to_application_json(self, server, verb):
        getattr(Api(server.base_url), verb)("/x", body={"a": 1})
        assert server.content_type == "application/json"
        assert server.body == b'{"a": 1}'


class TestSendRequestContentType:
    def test_passes_explicit_content_type_through(self, server):
        Api(server.base_url).send_request("POST", "/x", body="a=b", content_type=FORM)
        assert server.content_type == FORM

    def test_configured_content_type_applies_when_none_passed(self, server):
        api = Api(server.base_url, headers={"Content-Type": "text/plain"})
        api.send_request("PUT", "/x", body="hi")
        assert server.content_type == "text/plain"

    def test_defaults_to_application_json(self, server):
        Api(server.base_url).send_request("PATCH", "/x", body={"a": 1})
        assert server.content_type == "application/json"


class TestBodilessRequest:
    def test_configured_content_type_still_sent_without_a_body(self, server):
        api = Api(server.base_url, headers={"Content-Type": "text/plain"})
        api.post("/x")
        assert server.content_type == "text/plain"


class TestStreamContentType:
    def test_per_call_header_applies_when_none_given(self, server):
        api = Api(server.base_url, headers={"Content-Type": "text/plain"})
        b"".join(api.stream_bytes("/x", method="POST", body="hi",
                                  extra_headers={"Content-Type": "text/csv"}))
        assert server.content_type == "text/csv"

    def test_configured_header_applies_when_none_given(self, server):
        api = Api(server.base_url, headers={"Content-Type": "text/plain"})
        b"".join(api.stream_bytes("/x", method="POST", body="hi"))
        assert server.content_type == "text/plain"

    def test_explicit_content_type_beats_per_call_header(self, server):
        api = Api(server.base_url)
        b"".join(api.stream_bytes("/x", method="POST", body="a=b", content_type=FORM,
                                  extra_headers={"content-type": "text/csv"}))
        assert server.content_type == FORM

    def test_defaults_to_application_json(self, server):
        b"".join(Api(server.base_url).stream_bytes("/x", method="POST", body={"a": 1}))
        assert server.content_type == "application/json"


class TestUploadContentType:
    def test_multipart_beats_a_configured_content_type(self, server):
        api = Api(server.base_url, headers={"Content-Type": "text/plain"})
        api.upload("/x", file_bytes=b"data", filename="a.txt")
        assert server.content_type.startswith("multipart/form-data; boundary=")

    def test_per_call_header_still_overrides_multipart(self, server):
        api = Api(server.base_url)
        api.upload("/x", file_bytes=b"data", filename="a.txt",
                   headers={"Content-Type": "multipart/mixed; boundary=x"})
        assert server.content_type == "multipart/mixed; boundary=x"
