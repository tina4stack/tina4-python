# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""After-hooks on a request the auth gate refuses.

The after pass covers exactly the middleware whose before pass was reached.
On a refused request that is the application-wide middleware (it runs before
the gate) and never the route's own middleware (it runs after the gate), so a
route's after-hook can no longer release what its before-hook never acquired.

Real dispatch through ``core.server.app``; real middleware classes; the trace
list is the hooks' own side effect. Case names match tina4-php, tina4-ruby and
tina4-nodejs.
"""
import os

os.environ.setdefault("TINA4_SECRET", "after-hooks-refused-secret-0123456789abcdef")

import pytest

from tina4_python.auth import get_token
from tina4_python.core.middleware import Middleware
from tina4_python.core.router import get, middleware, secured
from tina4_python.test_client import TestClient

TRACE: list[str] = []


class AppWidePair:
    @staticmethod
    def before_app_wide(request, response):
        TRACE.append("app before")
        return request, response

    @staticmethod
    def after_app_wide(request, response):
        TRACE.append("app after")
        return request, response


class RoutePair:
    @staticmethod
    def before_route_pair(request, response):
        TRACE.append("route before")
        return request, response

    @staticmethod
    def after_route_pair(request, response):
        TRACE.append("route after")
        return request, response


def _register_routes():
    """Registered per test: other suites clear the shared route table."""

    @get("/ahr/guarded")
    @secured()
    @middleware(RoutePair)
    async def _ahr_guarded(request, response):
        TRACE.append("handler")
        return response.json({"ok": True})


@pytest.fixture
def client():
    TRACE.clear()
    _register_routes()
    Middleware.use(AppWidePair)
    try:
        yield TestClient()
    finally:
        Middleware._global_middleware.remove(AppWidePair)


def test_a_refused_request_runs_the_app_wide_after_hooks(client):
    assert client.get("/ahr/guarded").status == 401
    assert "app after" in TRACE


def test_a_refused_request_does_not_run_the_routes_own_after_hooks(client):
    assert client.get("/ahr/guarded").status == 401
    assert TRACE == ["app before", "app after"]


def test_an_allowed_request_runs_every_hook_pair(client):
    token = get_token({"sub": "ahr-user"})
    r = client.get("/ahr/guarded", headers={"Authorization": f"Bearer {token}"})
    assert r.status == 200
    assert TRACE == ["app before", "route before", "handler", "app after", "route after"]
