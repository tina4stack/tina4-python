# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tests for static file serving in tina4_python.core.server (v3)
import os
import pytest
import mimetypes
from pathlib import Path
from conftest import needs_symlinks
from tina4_python.core.server import _try_static
from tina4_python.core.response import Response


def _served_bytes(resp):
    """The bytes the finaliser sends: the buffered body, or - since file()
    streams (ADR-0050) - the opened file read through, then closed."""
    if resp._file is None:
        return resp.content
    try:
        return resp._file.read()
    finally:
        resp._drop_file()


# Framework public directory
_PUBLIC_DIR = Path(__file__).resolve().parent.parent / "tina4_python" / "public"


class TestMimeTypeDetection:

    def test_css_mime_type(self):
        mime, _ = mimetypes.guess_type("style.css")
        assert mime == "text/css"

    def test_js_mime_type(self):
        mime, _ = mimetypes.guess_type("app.js")
        assert "javascript" in mime

    def test_png_mime_type(self):
        mime, _ = mimetypes.guess_type("image.png")
        assert mime == "image/png"

    def test_jpg_mime_type(self):
        mime, _ = mimetypes.guess_type("photo.jpg")
        assert mime == "image/jpeg"

    def test_svg_mime_type(self):
        mime, _ = mimetypes.guess_type("icon.svg")
        assert mime is not None
        assert "svg" in mime

    def test_html_mime_type(self):
        mime, _ = mimetypes.guess_type("page.html")
        assert mime == "text/html"

    def test_json_mime_type(self):
        mime, _ = mimetypes.guess_type("data.json")
        assert mime == "application/json"

    def test_webp_mime_type(self):
        mime, _ = mimetypes.guess_type("photo.webp")
        assert mime is not None

    def test_ico_mime_type(self):
        mime, _ = mimetypes.guess_type("favicon.ico")
        assert mime is not None

    def test_unknown_extension_returns_none(self):
        mime, _ = mimetypes.guess_type("file.xyz123abc")
        assert mime is None


class TestFrameworkPublicFiles:

    def test_tina4_min_css_exists(self):
        assert (_PUBLIC_DIR / "css" / "tina4.min.css").is_file()

    def test_tina4_min_js_exists(self):
        assert (_PUBLIC_DIR / "js" / "tina4.min.js").is_file()

    def test_frond_min_js_exists(self):
        assert (_PUBLIC_DIR / "js" / "frond.min.js").is_file()

    def test_favicon_exists(self):
        assert (_PUBLIC_DIR / "favicon.ico").is_file()

    def test_tina4_css_unminified_exists(self):
        assert (_PUBLIC_DIR / "css" / "tina4.css").is_file()

    def test_logo_exists(self):
        assert (_PUBLIC_DIR / "images" / "logo.svg").is_file()

    def test_dev_admin_js_exists(self):
        assert (_PUBLIC_DIR / "js" / "tina4-dev-admin.min.js").is_file()

    def test_dev_admin_js_has_no_unminified_duplicate(self):
        """Exactly one dev-admin bundle ships.

        The package carried tina4-dev-admin.js AND tina4-dev-admin.min.js as
        BYTE-IDENTICAL copies -- roughly 940K of dead weight in every install,
        referenced by nothing (the server, the SPA shell and the static route all
        name the .min.js). Copying the bundle back under a second name would
        silently double it again, so assert the duplicate stays gone.

        Parity: PHP src/public/js, Ruby lib/tina4/public/js, Node
        packages/core/public/js each ship the .min.js alone.
        """
        js_dir = _PUBLIC_DIR / "js"
        assert (js_dir / "tina4-dev-admin.min.js").is_file()
        assert not (js_dir / "tina4-dev-admin.js").exists()


class TestStaticFileSerialization:

    def test_response_file_sets_content_type_css(self, tmp_path):
        css = tmp_path / "test.css"
        css.write_text("body { color: red; }")
        resp = Response()
        resp.file(str(css))
        assert resp.content_type == "text/css; charset=utf-8"  # the shared MIME table (ADR-0050)

    def test_response_file_sets_content_type_js(self, tmp_path):
        js = tmp_path / "test.js"
        js.write_text("console.log('hi');")
        resp = Response()
        resp.file(str(js))
        assert "javascript" in resp.content_type

    def test_response_file_sets_content_type_png(self, tmp_path):
        png = tmp_path / "test.png"
        png.write_bytes(b"\x89PNG\r\n")
        resp = Response()
        resp.file(str(png))
        assert resp.content_type == "image/png"

    def test_response_file_reads_content(self, tmp_path):
        txt = tmp_path / "test.html"
        txt.write_text("<h1>hello</h1>")
        resp = Response()
        resp.file(str(txt))
        assert _served_bytes(resp) == b"<h1>hello</h1>"

    def test_response_file_unknown_type_uses_octet_stream(self, tmp_path):
        unknown = tmp_path / "data.xyz123"
        unknown.write_bytes(b"\x00\x01\x02")
        resp = Response()
        resp.file(str(unknown))
        assert resp.content_type == "application/octet-stream"


class TestStaticFile404:

    def test_nonexistent_file_returns_404(self):
        resp = Response()
        resp.file("/nonexistent/path/to/file.css")
        assert resp.status_code == 404

    def test_nonexistent_file_content(self):
        resp = Response()
        resp.file("/nonexistent/file.js")
        assert resp.content == b"File not found"

    def test_nonexistent_file_content_type(self):
        resp = Response()
        resp.file("/no/such/file.png")
        assert resp.content_type == "text/plain; charset=utf-8"


class TestDirectoryTraversalPrevention:

    def test_try_static_traversal_returns_none(self):
        result = _try_static("/../../../etc/passwd")
        assert result is None

    def test_try_static_dot_dot_slash(self):
        result = _try_static("/../../etc/shadow")
        assert result is None

    def test_try_static_encoded_traversal(self):
        result = _try_static("/..%2F..%2Fetc/passwd")
        assert result is None

    def test_try_static_nonexistent_path(self):
        result = _try_static("/nonexistent/file/abc123.css")
        assert result is None

    def test_try_static_valid_framework_asset(self):
        # The framework built-in files should be servable
        result = _try_static("/css/tina4.min.css")
        # This may return None if CWD does not have a public dir,
        # but should not raise an error
        if result is not None:
            assert result.status_code != 404

    def test_try_static_returns_response_or_none(self):
        result = _try_static("/js/tina4.min.js")
        assert result is None or isinstance(result, Response)


class TestStaticCacheControl:
    """Static assets must be revalidated on every use so a redeployed file
    reaches the browser on the next load without a manual hard refresh:
    Cache-Control: no-cache, must-revalidate + an ETag validator (no mocks)."""

    def test_static_response_sets_revalidate_cache_control_and_etag(self, tmp_path, monkeypatch):
        from tina4_python.core.server import _try_static
        # Real file on disk served through the real _try_static path.
        pub = tmp_path / "pub"
        pub.mkdir()
        (pub / "app.js").write_text("console.log('v1')")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        resp = _try_static("/app.js")
        assert resp is not None, "static file should be found"

        cc = None
        for name, value in resp._headers:
            if str(name).lower() == "cache-control":
                cc = value
        assert cc == "no-cache, must-revalidate", f"cache-control={cc!r}"

        # build_headers() computes an ETag validator, so a browser's
        # If-None-Match revalidation gets a cheap 304 rather than a re-download.
        built = resp.build_headers("")
        etags = [v for (n, v) in built if n == b"etag"]
        assert etags and etags[0], "static response must carry an ETag validator"

        # Last-Modified is emitted too (validator parity with PHP/Ruby/Node).
        lm = None
        for name, value in resp._headers:
            if str(name).lower() == "last-modified":
                lm = value
        assert lm and lm.endswith("GMT"), f"last-modified={lm!r}"

    @pytest.mark.asyncio
    async def test_static_304_end_to_end_via_asgi_app(self, tmp_path, monkeypatch):
        """Real ASGI app + real file, no mocks: a static GET returns 200 with
        Cache-Control + ETag + Last-Modified; a revalidation with If-None-Match
        OR If-Modified-Since returns 304; a stale/mismatched validator returns 200."""
        from tina4_python.core.server import app

        pub = tmp_path / "pub"
        pub.mkdir()
        (pub / "s.css").write_text("body{color:red}")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        async def drive(extra_headers):
            scope = {
                "type": "http", "method": "GET", "path": "/s.css",
                "raw_path": b"/s.css", "query_string": b"",
                "headers": [(b"host", b"localhost")] + extra_headers,
                "client": ("127.0.0.1", 5555), "server": ("127.0.0.1", 7145),
                "scheme": "http",
            }

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            captured = {"status": None, "headers": [], "body": b""}

            async def send(msg):
                if msg["type"] == "http.response.start":
                    captured["status"] = msg["status"]
                    captured["headers"] = msg.get("headers", [])
                elif msg["type"] == "http.response.body":
                    captured["body"] += msg.get("body", b"")

            await app(scope, receive, send)
            hdrs = {k.decode().lower(): v.decode() for (k, v) in captured["headers"]}
            return captured["status"], hdrs, captured["body"]

        status, hdrs, body = await drive([])
        assert status == 200
        assert hdrs.get("cache-control") == "no-cache, must-revalidate"
        etag = hdrs.get("etag")
        last_mod = hdrs.get("last-modified")
        assert etag and last_mod and body

        status, _, body = await drive([(b"if-none-match", etag.encode())])
        assert status == 304 and body == b""

        status, _, body = await drive([(b"if-modified-since", last_mod.encode())])
        assert status == 304 and body == b""

        status, _, body = await drive([(b"if-modified-since", b"Wed, 01 Jan 2020 00:00:00 GMT")])
        assert status == 200 and body


class TestStaticContractFeature41:
    """Feature 41 shared contract (static_contract.json): realpath + separator
    confinement (ADR-0050), the dotfile block, and TINA4_PUBLIC_DIR honoured -
    proven through the real _try_static path with REAL files and a REAL symlink,
    no mocks. TINA4_PUBLIC_DIR is the first search dir, so it gives every case an
    absolute, controlled public root that exercises the same confinement helper."""

    def test_a_legit_asset_is_served_with_its_content_type(self, tmp_path, monkeypatch):
        pub = tmp_path / "pub"
        (pub / "css").mkdir(parents=True)
        (pub / "css" / "app.css").write_text("body{color:green}")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        resp = _try_static("/css/app.css")
        assert resp is not None
        assert resp.status_code == 200
        assert _served_bytes(resp) == b"body{color:green}"
        assert "css" in resp.content_type

    def test_a_dot_dot_traversal_path_is_refused(self, tmp_path, monkeypatch):
        pub = tmp_path / "pub"
        pub.mkdir()
        (tmp_path / "secret.env").write_text("TINA4_SECRET=leaked")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        assert _try_static("/css/../../secret.env") is None

    @needs_symlinks
    def test_a_symlink_escaping_the_public_dir_is_refused(self, tmp_path, monkeypatch):
        # A real secret OUTSIDE the public dir, reached by a real symlink placed
        # INSIDE it. A lexical `..` check cannot see this; realpath containment must.
        pub = tmp_path / "pub"
        pub.mkdir()
        secret = tmp_path / "outside-secret.txt"
        secret.write_text("SUPER SECRET")
        os.symlink(secret, pub / "leak.txt")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        assert _try_static("/leak.txt") is None

    def test_a_dotenv_file_is_refused(self, tmp_path, monkeypatch):
        pub = tmp_path / "pub"
        pub.mkdir()
        (pub / ".env").write_text("TINA4_SECRET=leaked")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        assert _try_static("/.env") is None

    def test_a_dotgit_file_is_refused(self, tmp_path, monkeypatch):
        pub = tmp_path / "pub"
        (pub / ".git").mkdir(parents=True)
        (pub / ".git" / "config").write_text("[core]")
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(pub))

        assert _try_static("/.git/config") is None

    def test_tina4_public_dir_env_relocates_the_root(self, tmp_path, monkeypatch):
        # A public root chosen purely by TINA4_PUBLIC_DIR; the working directory
        # deliberately has no app public/, so a hit proves the env override.
        custom = tmp_path / "custom"
        custom.mkdir()
        (custom / "brand.css").write_text(".brand{color:teal}")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("TINA4_PUBLIC_DIR", str(custom))

        resp = _try_static("/brand.css")
        assert resp is not None
        assert resp.status_code == 200
        assert _served_bytes(resp) == b".brand{color:teal}"
