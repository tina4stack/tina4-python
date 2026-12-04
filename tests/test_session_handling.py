# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Session cookie and store rules, through the real dispatch pipeline.

The same cases, with the same names, exist in all four frameworks:

* the cookie's Secure flag follows X-Forwarded-Proto only when the header comes
  from a proxy listed in TINA4_TRUSTED_PROXIES; TINA4_SESSION_SECURE=true forces
  it on for a TLS proxy that is not listed;
* TINA4_SESSION_TTL=0 means never expires on both sides: the record keeps no
  deadline and the cookie carries no Max-Age, so the browser keeps it until it
  closes; a value that is not a whole number of zero or more is replaced by the
  default 3600;
* ending a session sends a cookie that tells the browser to drop it;
* every response for a stored session sends the cookie again, so the browser's
  copy slides with the stored deadline;
* when the store fails to answer the read, the cookie's id is kept (not
  rotated) but nothing is written under it and no cookie of any kind is sent
  for that request;
* the file store is swept whichever of its two names selected it;
* two requests of one session that save at the same instant in one process
  keep both changes, and the record is never left unreadable.

No mocks: requests go through TestClient (the real front controller) and the
stores are real files. A failing read is a real one: a directory where the
record's file should be.
"""

import json
import os
import threading
import time
from pathlib import Path

import pytest

from tina4_python.core.router import get
from tina4_python.session import FileSessionHandler, Session
from tina4_python.test_client import TestClient


def _register_routes():
    """Registered for every test: other test modules clear the router."""

    @get("/session-handling/touch")
    async def _touch(request, response):
        request.session.set("seen", (request.session.get("seen") or 0) + 1)
        return response({"seen": request.session.get("seen")})

    @get("/session-handling/read")
    async def _read(request, response):
        return response({"seen": request.session.get("seen")})

    @get("/session-handling/logout")
    async def _logout(request, response):
        request.session.destroy()
        return response({"logged_out": True})

    @get("/session-handling/ended-elsewhere")
    async def _ended_elsewhere(request, response):
        # Another request logs this session out while this one is in flight.
        other = Session()
        other.start(request.session.session_id)
        other.destroy()
        request.session.set("late", 1)
        return response({"ok": True})

    @get("/session-handling/fresh-logout")
    async def _fresh_logout(request, response):
        request.session.set("x", 1)
        request.session.destroy()
        return response({"ok": True})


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
def _session_env(tmp_path, env):
    _register_routes()
    env.set("TINA4_SESSION_PATH", str(tmp_path / "sessions"))
    for name in ("TINA4_TRUSTED_PROXIES", "TINA4_SESSION_SECURE", "TINA4_SESSION_SAMESITE",
                 "TINA4_SESSION_TTL", "TINA4_SESSION_BACKEND", "TINA4_SESSION_NAME",
                 "TINA4_SESSION_STRICT"):
        env.unset(name)
    return tmp_path / "sessions"


def _send(path, peer="203.0.113.9", headers=None, scheme="http"):
    """One request through the real dispatch, from `peer`, the way an ASGI
    server hands it over."""
    headers = headers or {}
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": scheme,
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "server": ("localhost", 7145), "client": (peer, 40000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return TestClient()._dispatch(scope, b"")


def _session_cookie(response):
    for line in response.get_all("set-cookie"):
        if line.startswith("tina4_session="):
            return line
    return None


def _attrs(cookie_line):
    return [part.strip() for part in cookie_line.split(";")[1:]]


def _pair(cookie_line):
    return cookie_line.split(";")[0]


# ── Secure flag and forwarded headers ────────────────────────────────────────

def test_forwarded_proto_from_an_unlisted_peer_does_not_make_the_cookie_secure():
    cookie = _session_cookie(_send("/session-handling/touch", headers={"X-Forwarded-Proto": "https"}))
    assert cookie is not None
    assert "Secure" not in _attrs(cookie), cookie


def test_forwarded_proto_from_an_unlisted_peer_does_not_take_secure_off_a_real_https_request():
    cookie = _session_cookie(_send("/session-handling/touch", headers={"X-Forwarded-Proto": "http"},
                                   scheme="https"))
    assert cookie is not None
    assert "Secure" in _attrs(cookie), cookie


def test_forwarded_proto_from_a_listed_proxy_makes_the_cookie_secure(env):
    env.set("TINA4_TRUSTED_PROXIES", "127.0.0.1")
    cookie = _session_cookie(_send("/session-handling/touch", peer="127.0.0.1",
                                   headers={"X-Forwarded-Proto": "https"}))
    assert cookie is not None
    assert "Secure" in _attrs(cookie), cookie


def test_session_secure_setting_forces_secure_behind_an_unlisted_proxy(env):
    env.set("TINA4_SESSION_SECURE", "true")
    cookie = _session_cookie(_send("/session-handling/touch", peer="127.0.0.1",
                                   headers={"X-Forwarded-Proto": "https"}))
    assert cookie is not None
    assert "Secure" in _attrs(cookie), cookie


# ── TINA4_SESSION_TTL values ─────────────────────────────────────────────────

def test_ttl_zero_keeps_the_record_and_sends_a_cookie_the_browser_keeps(env, _session_env):
    env.set("TINA4_SESSION_TTL", "0")
    first = _send("/session-handling/touch")
    cookie = _session_cookie(first)
    assert cookie is not None
    assert not any(a.lower().startswith(("max-age", "expires")) for a in _attrs(cookie)), cookie
    stored = [json.loads(f.read_text()) for f in _session_env.glob("*.json")]
    assert [record["_expires"] for record in stored] == [0]
    again = _send("/session-handling/read", headers={"Cookie": _pair(cookie)})
    assert again.json() == {"seen": 1}


@pytest.mark.parametrize("value", ["-1", "abc", "1e3", "12.5", " "])
def test_ttl_that_is_not_a_whole_number_uses_the_default(env, value):
    env.set("TINA4_SESSION_TTL", value)
    first = _send("/session-handling/touch")
    assert first.json() == {"seen": 1}
    cookie = _session_cookie(first)
    assert cookie is not None
    assert "Max-Age=3600" in _attrs(cookie), cookie
    again = _send("/session-handling/read", headers={"Cookie": _pair(cookie)})
    assert again.json() == {"seen": 1}


# ── Ending a session ─────────────────────────────────────────────────────────

def test_destroy_sends_a_cookie_that_ends_the_session_in_the_browser():
    cookie = _session_cookie(_send("/session-handling/touch"))
    logout = _send("/session-handling/logout", headers={"Cookie": _pair(cookie)})
    cleared = _session_cookie(logout)
    assert cleared is not None, logout.get_all("set-cookie")
    assert _pair(cleared) == "tina4_session="
    assert "Max-Age=0" in _attrs(cleared), cleared


def test_a_session_ended_by_another_request_is_forgotten_with_no_cookie(_session_env):
    cookie = _session_cookie(_send("/session-handling/touch"))
    reply = _send("/session-handling/ended-elsewhere", headers={"Cookie": _pair(cookie)})
    assert reply.get_all("set-cookie") == []
    assert list(_session_env.glob("*.json")) == []


def test_destroy_of_a_session_the_browser_never_held_sends_no_cookie():
    assert _session_cookie(_send("/session-handling/fresh-logout")) is None


# ── Sliding expiry ───────────────────────────────────────────────────────────

def test_every_response_for_a_stored_session_sends_the_cookie_again():
    cookie = _session_cookie(_send("/session-handling/touch"))
    again = _session_cookie(_send("/session-handling/read", headers={"Cookie": _pair(cookie)}))
    assert again is not None
    assert _pair(again) == _pair(cookie)
    assert "Max-Age=3600" in _attrs(again), again


# ── A store whose read fails ─────────────────────────────────────────────────

# A real failing read: a directory where the record's file should be. Taking
# it away again is the store answering.

def test_a_failed_read_keeps_the_cookie_id_and_writes_nothing_under_it(_session_env):
    chosen = "ClientChosenSessionId0001"
    _session_env.mkdir(parents=True, exist_ok=True)
    recover = _block(_session_env, chosen)
    session = Session(handler=FileSessionHandler(str(_session_env)))
    assert session.start(chosen) == chosen          # not rotated (ADR-0021 s6)
    assert session.is_unconfirmed()
    session.set("user", "alice")
    recover()                                       # the store answers again
    assert session.save() is False                  # ...and still nothing is written
    assert not session.is_stored()                  # so no cookie goes out
    assert not _record(_session_env, chosen).exists()
    later = Session(handler=FileSessionHandler(str(_session_env)))
    assert later.start(chosen) != chosen            # the store never issued it


def test_a_failed_read_leaves_the_users_real_session_untouched(_session_env):
    real = Session(handler=FileSessionHandler(str(_session_env)))
    sid = real.start()
    real.set("user", "alice")
    real.save()

    recover = _block(_session_env, sid)
    blip = Session(handler=FileSessionHandler(str(_session_env)))
    assert blip.start(sid) == sid
    blip.set("theme", "dark")
    recover()
    assert blip.save() is False
    # The browser's cookie is unchanged: no Set-Cookie for this session.
    assert not blip.is_stored() and blip.is_unconfirmed()

    after = Session(handler=FileSessionHandler(str(_session_env)))
    assert after.start(sid) == sid
    assert after.all() == {"user": "alice"}


# Through the real pipeline, with a real failing read: a directory where the
# record's file should be. Removing it mid-request is the store answering again.

def _record(store, sid):
    import hashlib
    return store / f"{hashlib.sha256(sid.encode()).hexdigest()}.json"


_RECOVER = []


def _register_outage_routes():
    @get("/session-handling/outage-write")
    async def _outage_write(request, response):
        request.session.set("theme", "dark")
        for recover in _RECOVER:
            recover()
        return response({"id": request.session.session_id})

    @get("/session-handling/outage-logout")
    async def _outage_logout(request, response):
        kept = request.session.session_id
        request.session.destroy()
        return response({"id": kept})


def _block(store, sid):
    record = _record(store, sid)
    aside = record.with_name(record.name + ".aside")
    if record.exists():
        record.rename(aside)
    record.mkdir(parents=True)

    def recover():
        record.rmdir()
        if aside.exists():
            aside.rename(record)
    return recover


@pytest.mark.parametrize("write", ["fails", "works"])
def test_a_failed_read_request_neither_saves_nor_sends_a_cookie(_session_env, write):
    _register_outage_routes()
    first = _send("/session-handling/touch")
    sid = _pair(_session_cookie(first)).split("=", 1)[1]
    recover = _block(_session_env, sid)
    if write == "works":
        _RECOVER.append(recover)
    try:
        reply = _send("/session-handling/outage-write", headers={"Cookie": f"tina4_session={sid}"})
    finally:
        _RECOVER.clear()
    assert reply.json() == {"id": sid}                       # the id is not rotated
    assert reply.get_all("set-cookie") == []                 # no cookie of any kind
    if write == "fails":
        recover()
    assert json.loads(_record(_session_env, sid).read_text())["_data"] == {"seen": 1}


@pytest.mark.parametrize("write", ["fails", "works"])
def test_a_failed_read_request_stores_nothing_under_a_client_chosen_id(_session_env, write):
    _register_outage_routes()
    chosen = "ClientChosenSessionId0001"
    _session_env.mkdir(parents=True, exist_ok=True)
    recover = _block(_session_env, chosen)
    if write == "works":
        _RECOVER.append(recover)
    try:
        reply = _send("/session-handling/outage-write", headers={"Cookie": f"tina4_session={chosen}"})
    finally:
        _RECOVER.clear()
    if write == "fails":
        recover()
    assert reply.get_all("set-cookie") == []
    assert not _record(_session_env, chosen).exists()


def test_a_logout_during_a_failed_read_sends_no_cookie(_session_env):
    _register_outage_routes()
    first = _send("/session-handling/touch")
    sid = _pair(_session_cookie(first)).split("=", 1)[1]
    recover = _block(_session_env, sid)
    try:
        reply = _send("/session-handling/outage-logout", headers={"Cookie": f"tina4_session={sid}"})
    finally:
        recover()
    assert reply.json() == {"id": sid}
    assert reply.get_all("set-cookie") == []


# ── The file store's two names ───────────────────────────────────────────────

@pytest.mark.parametrize("name", ["file", "filesystem"])
def test_expired_file_records_are_swept_whichever_name_selected_the_store(env, _session_env, name):
    env.set("TINA4_SESSION_BACKEND", name)
    env.set("TINA4_SESSION_TTL", "1")
    for n in range(5):
        session = Session()
        session.start()
        session.set("n", n)
        session.save()
    assert len(list(_session_env.glob("*.json"))) == 5
    time.sleep(2.2)
    Session().gc()
    assert list(_session_env.glob("*.json")) == []


# ── Two saves of one session at the same instant ────────────────────────────

def test_two_saves_of_one_session_at_the_same_instant_keep_both_changes(_session_env):
    def new():
        return Session(handler=FileSessionHandler(str(_session_env)))

    outcomes = []
    for _ in range(60):
        first = new()
        sid = first.start()
        first.set("base", 1)
        first.save()

        a, b = new(), new()
        a.start(sid)
        b.start(sid)
        a.set("cart", ["book"] * 50)
        b.set("theme", "dark")
        gate = threading.Barrier(2)

        def finish(session):
            gate.wait()
            session.save()

        threads = [threading.Thread(target=finish, args=(s,)) for s in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        check = new()
        check.start(sid)
        outcomes.append(sorted(check.all()))

    assert outcomes == [["base", "cart", "theme"]] * 60, sorted(set(map(str, outcomes)))


def test_a_request_starting_while_another_saves_always_finds_the_session(_session_env):
    def new():
        return Session(handler=FileSessionHandler(str(_session_env)))

    first = new()
    sid = first.start()
    first.set("base", 1)
    first.save()

    stop = time.monotonic() + 1.5
    missed = []

    def writer():
        n = 0
        while time.monotonic() < stop:
            s = new()
            s.start(sid)
            s.set("cart", [f"book{n}"] * 2000)
            s.save()
            n += 1

    def reader():
        while time.monotonic() < stop:
            if new().start(sid) != sid:
                missed.append(1)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert missed == [], f"{len(missed)} requests found the session gone while it was being saved"
