# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The Api client never follows a redirect from https down to http.

urllib's redirect handling followed an https -> http hop for GET/HEAD (and for
a 301/302/303 on POST, re-sent as GET), so a request the caller made over TLS
was re-sent in clear text to wherever the Location header pointed - same-origin
headers and all when only the scheme changed.

Now the hop is refused and the caller gets the 3xx itself, in the same shape
the module already uses for a 3xx it does not follow (urllib raises HTTPError
and ``_attempt`` turns it into ``{"http_code": 3xx, "body", "headers",
"error"}``).

Real servers, real sockets, no mocks. The TLS server needs a throwaway
self-signed certificate, made with the ``openssl`` binary; where that binary is
absent the TLS cases skip and the decision-level cases (the redirect handler
called directly, which is the exact code urllib calls) still pin the rule.
"""
from __future__ import annotations

import email.message
import http.server
import io
import shutil
import ssl
import subprocess
import threading
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request

import pytest

from tina4_python.api import Api, _AuthStripRedirectHandler


class _Server:
    """A real threaded server. ``/redirect?code=&to=`` answers a 3xx to ``to``;
    anything else answers 200 JSON and is recorded."""

    def __init__(self, tls_context: ssl.SSLContext | None = None):
        self.hits: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path.startswith("/redirect?"):
                    query = parse_qs(urlsplit(self.path).query)
                    payload = b'{"moved": true}'
                    self.send_response(int(query.get("code", ["302"])[0]))
                    location = query["to"][0].replace("\r", "").replace("\n", "")
                    self.send_header("Location", location)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                outer.hits.append(self.path)
                payload = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_POST = do_GET

        self._httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        if tls_context is not None:
            self._httpd.socket = tls_context.wrap_socket(self._httpd.socket, server_side=True)
        scheme = "https" if tls_context is not None else "http"
        self.port = self._httpd.server_address[1]
        self.base_url = f"{scheme}://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()


def _redirect(to: str, code: int = 302) -> str:
    return f"/redirect?code={code}&to={quote(to, safe='')}"


@pytest.fixture(scope="module")
def tls_context(tmp_path_factory) -> ssl.SSLContext:
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl binary not available to make a throwaway TLS certificate")
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    made = subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=127.0.0.1"],
        capture_output=True, timeout=60,
    )
    if made.returncode != 0 or not cert.exists():
        pytest.skip("openssl could not make a throwaway TLS certificate")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    return context


# --------------------------------------------------------------------------- #
# Real servers over real sockets
# --------------------------------------------------------------------------- #

class TestOverRealSockets:
    @pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
    def test_https_to_http_redirect_is_not_followed(self, tls_context, code):
        with _Server(tls_context) as secure, _Server() as plain:
            api = Api(secure.base_url, verify_ssl=False)
            result = api.get(_redirect(f"{plain.base_url}/landed", code))
            assert plain.hits == [], "the request was re-sent over plain http"
            assert result["http_code"] == code
            assert result["body"] == {"moved": True}
            assert result["error"], "a refused redirect must carry an error"
            assert "https" in result["error"] and "http" in result["error"]
            location = {k.lower(): v for k, v in result["headers"].items()}["location"]
            assert location == f"{plain.base_url}/landed"

    def test_https_to_http_redirect_on_post_is_not_followed(self, tls_context):
        with _Server(tls_context) as secure, _Server() as plain:
            api = Api(secure.base_url, verify_ssl=False)
            result = api.post(_redirect(f"{plain.base_url}/landed", 303), {"a": 1})
            assert plain.hits == []
            assert result["http_code"] == 303

    def test_https_to_http_redirect_on_download_is_not_followed(self, tls_context, tmp_path):
        with _Server(tls_context) as secure, _Server() as plain:
            api = Api(secure.base_url, verify_ssl=False)
            dest = tmp_path / "out.json"
            result = api.download(_redirect(f"{plain.base_url}/landed"), dest_path=str(dest))
            assert plain.hits == []
            assert result["http_code"] == 302
            assert result["path"] is None
            assert not dest.exists()

    def test_https_to_https_redirect_is_still_followed(self, tls_context):
        with _Server(tls_context) as secure:
            api = Api(secure.base_url, verify_ssl=False)
            result = api.get(_redirect(f"{secure.base_url}/landed"))
            assert result["http_code"] == 200
            assert result["body"] == {"ok": True}
            assert secure.hits == ["/landed"]

    def test_http_to_https_redirect_is_still_followed(self, tls_context):
        with _Server(tls_context) as secure, _Server() as plain:
            api = Api(plain.base_url, verify_ssl=False)
            result = api.get(_redirect(f"{secure.base_url}/landed"))
            assert result["http_code"] == 200
            assert secure.hits == ["/landed"]


class TestPlainHttpRedirectsStillFollow:
    def test_http_to_http_same_origin(self):
        with _Server() as plain:
            result = Api(plain.base_url).get(_redirect(f"{plain.base_url}/landed"))
            assert result["http_code"] == 200
            assert result["body"] == {"ok": True}
            assert plain.hits == ["/landed"]

    def test_http_to_http_other_origin(self):
        with _Server() as first, _Server() as second:
            result = Api(first.base_url).get(_redirect(f"{second.base_url}/landed"))
            assert result["http_code"] == 200
            assert second.hits == ["/landed"]


# --------------------------------------------------------------------------- #
# Decision level: the redirect handler urllib calls for every 3xx
# --------------------------------------------------------------------------- #

def _decide(from_url: str, to_url: str, code: int = 302, method: str = "GET"):
    headers = email.message.Message()
    headers["Location"] = to_url
    return _AuthStripRedirectHandler().redirect_request(
        Request(from_url, method=method), io.BytesIO(b""), code, "Found", headers, to_url)


class TestRedirectDecision:
    @pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
    def test_https_to_http_raises_the_3xx(self, code):
        with pytest.raises(HTTPError) as refused:
            _decide("https://127.0.0.1:8443/a", "http://127.0.0.1:8080/b", code)
        assert refused.value.code == code

    def test_https_to_http_same_host_and_port_also_refused(self):
        with pytest.raises(HTTPError):
            _decide("https://127.0.0.1:8443/a", "http://127.0.0.1:8443/b")

    def test_scheme_compare_ignores_case(self):
        with pytest.raises(HTTPError):
            _decide("HTTPS://127.0.0.1:8443/a", "HTTP://127.0.0.1:8080/b")

    @pytest.mark.parametrize("src,dst", [
        ("https://127.0.0.1:8443/a", "https://127.0.0.1:9443/b"),
        ("http://127.0.0.1:8080/a", "http://127.0.0.1:9090/b"),
        ("http://127.0.0.1:8080/a", "https://127.0.0.1:8443/b"),
    ])
    def test_other_hops_are_followed(self, src, dst):
        followed = _decide(src, dst)
        assert followed is not None
        assert followed.full_url == dst
