# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The path a middleware reads is the path the router matches.

``request.path`` is the path as sent with every percent-escape decoded once,
except ``%2F`` and ``%25`` - the same single decode the router applies before
it matches. A middleware that decides by path (an area guard) therefore sees
``/admin/report`` for ``/%61dmin/report``, exactly as the router does.
``request.raw_path`` keeps the path as sent.

Real dispatch through ``core.server.app`` (TestClient builds the same scope as
the built-in server: the path still percent-encoded). No test doubles.
Case names match tina4-php, tina4-ruby and tina4-nodejs.
"""
import os

os.environ.setdefault("TINA4_SECRET", "request-path-routing-form-secret-0123456789")

import pytest

from tina4_python.core.middleware import Middleware
from tina4_python.core.router import get, noauth
from tina4_python.test_client import TestClient

SEEN: list[str] = []
SERVED: list[str] = []


class AreaGuard:
    """Refuses everything under /rpf-admin - the guard an app writes by path."""

    @staticmethod
    def before_area_guard(request, response):
        SEEN.append(request.path)
        if request.path.startswith("/rpf-admin"):
            return response.json({"error": "blocked"}, 403)
        return request, response


def _register_routes():
    """Registered per test: other suites clear the shared route table."""

    @get("/rpf-admin/report")
    @noauth()
    async def _rpf_admin_report(request, response):
        SERVED.append(request.path)
        return response.json({"report": "admin"})

    @get("/rpf-open/{name}")
    @noauth()
    async def _rpf_open(request, response):
        SERVED.append(request.path)
        return response.json({"name": request.params["name"], "path": request.path, "raw": request.raw_path})


@pytest.fixture
def guarded():
    SEEN.clear()
    SERVED.clear()
    _register_routes()
    Middleware.use(AreaGuard)
    try:
        yield TestClient()
    finally:
        Middleware._global_middleware.remove(AreaGuard)


def test_a_path_guard_sees_an_escaped_letter_decoded(guarded):
    r = guarded.get("/%72pf-admin/report")
    assert r.status == 403
    assert SEEN == ["/rpf-admin/report"]
    assert SERVED == []


def test_a_path_guard_still_refuses_the_plain_path(guarded):
    assert guarded.get("/rpf-admin/report").status == 403
    assert SERVED == []


def test_a_percent_escape_is_decoded_only_once(guarded):
    # "%%37%32" decodes once to the text "%72", never on to "r": no route is
    # /%72pf-admin/report, so nothing is served (a second decode would reach
    # /rpf-admin/report past a guard that read the once-decoded path).
    r = guarded.get("/%%37%32pf-admin/report")
    assert r.status == 404
    assert SERVED == []


def test_a_doubled_leading_slash_does_not_reach_a_route(guarded):
    assert guarded.get("//rpf-admin/report").status == 404
    assert SERVED == []


def test_an_encoded_slash_stays_encoded_in_the_request_path(guarded):
    r = guarded.get("/rpf-open/a%2Fb")
    assert r.status == 200
    assert r.json() == {"name": "a/b", "path": "/rpf-open/a%2Fb", "raw": "/rpf-open/a%2Fb"}


def test_the_request_keeps_the_path_as_sent(guarded):
    r = guarded.get("/rpf-open/caf%C3%A9")
    assert r.status == 200
    assert r.json() == {"name": "café", "path": "/rpf-open/café", "raw": "/rpf-open/caf%C3%A9"}


def test_one_trailing_slash_reaches_the_route(guarded):
    assert guarded.get("/rpf-open/x/").status == 200


def test_more_than_one_trailing_slash_reaches_no_route(guarded):
    for path in ("/rpf-open/x//", "/rpf-open/x///"):
        assert guarded.get(path).status == 404, path
    assert SERVED == []


def test_a_dot_segment_is_not_resolved_before_matching(guarded):
    assert guarded.get("/rpf-x/../rpf-open/y").status == 404
    assert SERVED == []


def test_a_parameter_never_carries_a_parent_segment(guarded):
    for path in ("/rpf-open/..", "/rpf-open/%2e%2e", "/rpf-open/%2E%2E", "/rpf-open/a%2F.."):
        assert guarded.get(path).status == 404, path
    assert SERVED == []
