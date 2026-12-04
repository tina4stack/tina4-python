# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Session id at sign-in, the cookie name setting and the session id rule.

The same cases, with the same names, exist in all four frameworks:

* the documented sign-in calls regenerate(): the id the browser had before
  signing in no longer opens the signed-in session, and the new one does;
* a TINA4_SESSION_NAME that is not an HTTP token (ADR-0068) is ignored: the
  error is logged once and the cookie is named tina4_session, so the session
  still resumes;
* a session id that ends in a line break is not a well-formed id (ADR-0021).

No test doubles: requests go through TestClient (the real front controller),
the store is real files, and settings are real environment variables, set here
and restored afterwards.
"""

import os
from contextlib import contextmanager

import pytest

from tina4_python.core.router import get, noauth, post
from tina4_python.session import Session, is_valid_session_id, session_cookie_name
from tina4_python.test_client import TestClient

_SETTINGS = ("TINA4_SESSION_PATH", "TINA4_SESSION_NAME", "TINA4_SESSION_BACKEND", "TINA4_SESSION_TTL")


@contextmanager
def _settings(**values):
    saved = {name: os.environ.get(name) for name in _SETTINGS}
    try:
        for name in _SETTINGS:
            os.environ.pop(name, None)
        for name, value in values.items():
            os.environ[name] = value
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _register_routes():
    """Registered for every test: other test modules clear the router."""

    @get("/sign-in-settings/touch")
    async def _touch(request, response):
        request.session.set("seen", (request.session.get("seen") or 0) + 1)
        return response({"seen": request.session.get("seen")})

    @noauth()
    @post("/sign-in-settings/sign-in")
    async def _sign_in(request, response):
        # The documented sign-in: after the credentials check, a new id first,
        # then the identity.
        request.session.regenerate()
        request.session.set("user_id", 42)
        request.session.set("logged_in", True)
        return response({"ok": True})

    @get("/sign-in-settings/profile")
    async def _profile(request, response):
        return response({"user_id": request.session.get("user_id")})


@pytest.fixture(autouse=True)
def _store(tmp_path):
    _register_routes()
    with _settings(TINA4_SESSION_PATH=str(tmp_path / "sessions")):
        yield


def _cookie_pairs(response):
    return [line.split(";")[0] for line in response.get_all("set-cookie")]


def _session_id(response, name="tina4_session"):
    for pair in _cookie_pairs(response):
        if pair.startswith(name + "="):
            return pair[len(name) + 1:]
    return None


# ── Sign-in ──────────────────────────────────────────────────────────────────

def test_sign_in_replaces_the_session_id_the_browser_had_before():
    client = TestClient()
    before = _session_id(client.get("/sign-in-settings/touch"))
    assert before

    signed_in = client.post("/sign-in-settings/sign-in", json={},
                            headers={"Cookie": f"tina4_session={before}"})
    after = _session_id(signed_in)
    assert after and after != before, signed_in.get_all("set-cookie")

    old = client.get("/sign-in-settings/profile", headers={"Cookie": f"tina4_session={before}"})
    new = client.get("/sign-in-settings/profile", headers={"Cookie": f"tina4_session={after}"})
    assert old.json() == {"user_id": None}
    assert new.json() == {"user_id": 42}


# ── Cookie name ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["bad=name", "a;b", "a b", "a\nb", "naïve"])
def test_a_cookie_name_that_is_not_a_token_falls_back_to_the_default(name, capfd):
    with _settings(TINA4_SESSION_PATH=os.environ["TINA4_SESSION_PATH"], TINA4_SESSION_NAME=name):
        client = TestClient()
        first = client.get("/sign-in-settings/touch")
        session_id = _session_id(first)
        assert session_id, first.get_all("set-cookie")
        again = client.get("/sign-in-settings/touch", headers={"Cookie": f"tina4_session={session_id}"})
        assert again.json() == {"seen": 2}
        assert session_cookie_name() == "tina4_session"
    logged = capfd.readouterr().out
    assert logged.count("Cookie name must be a valid HTTP token") == 1, logged


def test_a_cookie_name_that_is_a_token_is_used():
    with _settings(TINA4_SESSION_PATH=os.environ["TINA4_SESSION_PATH"], TINA4_SESSION_NAME="app_sid"):
        client = TestClient()
        session_id = _session_id(client.get("/sign-in-settings/touch"), "app_sid")
        assert session_id
        again = client.get("/sign-in-settings/touch", headers={"Cookie": f"app_sid={session_id}"})
        assert again.json() == {"seen": 2}


def test_a_blank_cookie_name_means_the_default():
    with _settings(TINA4_SESSION_PATH=os.environ["TINA4_SESSION_PATH"], TINA4_SESSION_NAME=""):
        assert session_cookie_name() == "tina4_session"


# ── Session id rule ──────────────────────────────────────────────────────────

def test_a_session_id_ending_in_a_line_break_is_not_well_formed():
    assert is_valid_session_id("abcdefgh") is True
    assert is_valid_session_id("abcdefgh\n") is False
    assert is_valid_session_id("abcdefgh\r\n") is False


def test_a_stored_session_is_not_resumed_by_its_id_with_a_line_break_added():
    stored = Session()
    session_id = stored.start()
    stored.set("user", "alice")
    stored.save()

    other = Session()
    assert other.start(session_id + "\n") != session_id + "\n"
    assert other.get("user") is None
