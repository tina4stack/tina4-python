# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The store's middleware, driven by real requests through the dispatcher.

Calling ``AdminAuth.before_admin`` directly proves nothing about the guard: it
once had a name the dispatcher never calls, its direct tests passed, and every
admin page was open. So each case here sends a request and looks at the answer.
"""
import pytest
from src.middleware.admin_auth import AdminAuth
from src.middleware.request_logger import RequestLogger, started

from tina4_python.auth import get_token
from tina4_python.core.middleware import Middleware
from tina4_python.core.router import Router
from tina4_python.test_client import TestClient

CUSTOMER = {"user_id": 2, "role": "customer"}
ADMIN = {"user_id": 1, "role": "admin"}


@pytest.fixture(scope="module", autouse=True)
def routes():
    async def admin_page(request, response):
        return response("admin page")

    async def sign_in(role, request, response):
        request.session.set("token", get_token(ADMIN if role == "admin" else CUSTOMER))
        return response("signed in")

    async def timed(request, response):
        return response("timed" if started.get() else "not timed")

    Router.add("GET", "/mw-test/admin", admin_page, middleware=[AdminAuth])
    Router.add("GET", "/mw-test/sign-in/{role}", sign_in)
    Router.add("GET", "/mw-test/timed", timed, middleware=[RequestLogger])


def _admin_page_as(role=None):
    client, headers = TestClient(), {}
    if role:
        signed_in = client.get(f"/mw-test/sign-in/{role}")
        headers["Cookie"] = signed_in.headers["set-cookie"].split(";", 1)[0]
    return client.get("/mw-test/admin", headers=headers)


def test_the_store_middleware_has_hooks_the_dispatcher_calls():
    Middleware.assert_hooks(Router.get_routes())


def test_no_token_redirects_to_login():
    answer = _admin_page_as()
    assert answer.status == 302
    assert answer.headers["location"] == "/login"


def test_a_customer_is_forbidden():
    answer = _admin_page_as("customer")
    assert answer.status == 403
    assert b"admin access required" in answer.body


def test_an_admin_reaches_the_page():
    answer = _admin_page_as("admin")
    assert (answer.status, answer.body) == (200, b"admin page")


def test_the_request_logger_stamps_the_request_and_keeps_the_response():
    answer = TestClient().get("/mw-test/timed")
    assert (answer.status, answer.body) == (200, b"timed")
