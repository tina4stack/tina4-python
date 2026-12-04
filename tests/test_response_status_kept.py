# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A status set with ``status()`` is kept by the body helpers that follow it.

``response.status(404)`` then ``response(data)`` answered 200: the call reset
the status to its default. With no status argument the call (like ``json()``,
``html()`` and ``render()``) now keeps the status already set; an explicit
argument still wins. ADR-0019 decision 3 states the rule for the helpers.

Real dispatch through ``core.server.app``. Case names match tina4-php,
tina4-ruby and tina4-nodejs.
"""
import pytest

from tina4_python.core.router import get, noauth
from tina4_python.test_client import TestClient


@pytest.fixture(autouse=True)
def _routes():
    """Registered per test: other suites clear the shared route table."""

    @get("/rsk/call")
    @noauth()
    async def _rsk_call(request, response):
        response.status(404)
        return response({"missing": True})

    @get("/rsk/call-explicit")
    @noauth()
    async def _rsk_call_explicit(request, response):
        response.status(404)
        return response({"created": True}, 201)

    @get("/rsk/call-default")
    @noauth()
    async def _rsk_call_default(request, response):
        return response({"ok": True})

    @get("/rsk/json")
    @noauth()
    async def _rsk_json(request, response):
        response.status(404)
        return response.json({"missing": True})


def test_a_status_set_before_calling_the_response_is_kept():
    r = TestClient().get("/rsk/call")
    assert r.status == 404
    assert r.json() == {"missing": True}


def test_an_explicit_status_on_the_call_still_wins():
    assert TestClient().get("/rsk/call-explicit").status == 201


def test_calling_a_fresh_response_still_answers_200():
    assert TestClient().get("/rsk/call-default").status == 200


def test_a_status_set_before_json_is_kept():
    assert TestClient().get("/rsk/json").status == 404
