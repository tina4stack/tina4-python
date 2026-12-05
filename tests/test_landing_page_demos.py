# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# The demos live in tina4stack/tina4-demos. The framework ships no demo code:
# the landing page links to the demos and makes no request of its own, and the
# dev admin has no gallery endpoints.
"""
Driven through the REAL front controller (``tina4_python.core.server.app``) -
a real GET /, and real requests to the gated /__dev dispatch stage. No doubles.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

import tina4_python
from tina4_python.test_client import TestClient

DEMOS_REPO = "https://github.com/tina4stack/tina4-demos"
PYTHON_DEMOS = DEMOS_REPO + "/tree/main/python"

# Anything on the page that would send a request (a script call, or an inline
# handler that makes one).
_NETWORK_CALLS = re.compile(
    r"\bfetch\s*\(|XMLHttpRequest|sendBeacon|EventSource|new\s+WebSocket|import\s*\(",
)


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    from tina4_python.core.router import Router
    import tina4_python.core.server as srv

    Router.clear()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TINA4_DEBUG", "true")
    srv._template_cache = None
    yield
    Router.clear()
    srv._template_cache = None


def _landing() -> str:
    r = TestClient().get("/")
    assert r.status == 200
    return r.text()


def _dev_dispatch(method: str, path: str) -> int:
    """One request to the real ASGI app from a loopback peer, same origin."""
    from tina4_python.core.server import app

    raw = b"{}" if method == "POST" else b""
    headers = [(b"host", b"localhost:7145"), (b"origin", b"http://localhost:7145")]
    if raw:
        headers += [(b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode())]
    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": headers,
        "client": ("127.0.0.1", 12345), "server": ("localhost", 7145), "root_path": "",
    }
    status: list[int] = []

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    asyncio.run(app(scope, receive, send))
    return status[0]


def test_the_landing_page_links_to_the_demos_repository():
    body = _landing()
    assert 'id="demos"' in body
    assert f'href="{PYTHON_DEMOS}"' in body
    assert f'href="{DEMOS_REPO}"' in body
    assert 'href="#demos"' in body


def test_the_landing_page_makes_no_network_call():
    body = _landing()
    # The whole page, not just its <script> elements: the Getting Started
    # sample is the only other code on it, and it makes no such call either.
    match = _NETWORK_CALLS.search(body)
    assert match is None, body[max(0, match.start() - 200):match.end() + 200] if match else ""
    assert "/__dev/api/" not in body
    assert "<form" not in body.lower()


def test_the_dev_admin_has_no_gallery_endpoints():
    # A dev endpoint that exists answers from the same peer, so a 404 below is
    # the missing route, not the gate.
    assert _dev_dispatch("GET", "/__dev/api/system") == 200
    assert _dev_dispatch("GET", "/__dev/api/gallery") == 404
    assert _dev_dispatch("POST", "/__dev/api/gallery/deploy") == 404


def test_the_package_ships_no_gallery_folder():
    assert not (Path(tina4_python.__file__).parent / "gallery").exists()
