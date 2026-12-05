# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""X-Forwarded-Proto counts for HSTS and the CORS same-origin check only when
it comes from a proxy listed in TINA4_TRUSTED_PROXIES.

The same cases exist in the other three frameworks. Through the real dispatch
(HSTS) and a real Request (same-origin); no mocks.
"""
import asyncio
import os

import pytest

import tina4_python.core.server as server
from tina4_python.core.middleware import CorsMiddleware, Middleware, attach_security_headers
from tina4_python.core.request import Request
from tina4_python.core.router import Router, get as route_get

HSTS = "31536000"


class _Env:
    """Real environment variables, set for one test and put back after it."""

    def __init__(self):
        self._saved = {}

    def set(self, name, value):
        self._saved.setdefault(name, os.environ.get(name))
        os.environ[name] = value

    def unset(self, name):
        self._saved.setdefault(name, os.environ.get(name))
        os.environ.pop(name, None)

    def restore(self):
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@pytest.fixture
def env():
    variables = _Env()
    yield variables
    variables.restore()


@pytest.fixture(autouse=True)
def _app(env):
    for name in ("TINA4_TRUSTED_PROXIES", "TINA4_HSTS", "TINA4_CORS_ORIGINS"):
        env.unset(name)
    Router.clear()
    Middleware.reset()

    @route_get("/forwarded-probe")
    async def _probe(request, response):
        return response("ok")

    attach_security_headers()
    yield
    Router.clear()
    Middleware.reset()


def _request(peer: str) -> Request:
    scope = {
        "type": "http", "method": "GET", "path": "/forwarded-probe", "query_string": b"",
        "scheme": "http", "client": (peer, 40000),
        "headers": [(b"host", b"app.example"), (b"x-forwarded-proto", b"https"),
                    (b"origin", b"https://app.example")],
    }
    return Request.from_scope(scope, b"")


def _hsts(peer: str):
    response = asyncio.run(server.handle(_request(peer)))
    return next((v for k, v in response._headers if k.lower() == "strict-transport-security"), None)


def test_forwarded_proto_from_an_unlisted_peer_does_not_turn_on_hsts(env):
    env.set("TINA4_HSTS", HSTS)
    assert _hsts("203.0.113.9") is None


def test_forwarded_proto_from_a_listed_proxy_turns_on_hsts(env):
    env.set("TINA4_HSTS", HSTS)
    env.set("TINA4_TRUSTED_PROXIES", "127.0.0.1")
    assert _hsts("127.0.0.1") == f"max-age={HSTS}; includeSubDomains"


def test_forwarded_proto_from_an_unlisted_peer_does_not_make_an_https_origin_same_origin():
    assert CorsMiddleware().is_same_origin(_request("203.0.113.9")) is False


def test_forwarded_proto_from_a_listed_proxy_decides_the_same_origin_scheme(env):
    env.set("TINA4_TRUSTED_PROXIES", "127.0.0.1")
    assert CorsMiddleware().is_same_origin(_request("127.0.0.1")) is True
