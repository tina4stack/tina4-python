# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# The CSRF check and the route gate must agree on who sent a write, and a role
# or permission guard must hold whatever else the route is marked with.
#
# Every request here goes through the real dispatcher (TestClient), with the
# CSRF middleware attached the way TINA4_CSRF=true attaches it at boot.
import os

import pytest

from tina4_python.auth import Auth
from tina4_python.core.middleware import CsrfMiddleware, Middleware, attach_csrf_from_env
from tina4_python.core.router import Router, can, get as route_get, noauth, post as route_post, role
from tina4_python.test_client import TestClient

SECRET = "csrf-and-guards-secret-0123456789abcdef"
API_KEY = "K" * 40
_ENV_KEYS = ("TINA4_CSRF", "TINA4_SECRET", "TINA4_API_KEY", "TINA4_SESSION_PATH")


@pytest.fixture(autouse=True)
def _env(tmp_path):
    """Real settings for each test, put back as they were afterwards."""
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    cwd = os.getcwd()
    os.chdir(tmp_path)
    os.environ.update({
        "TINA4_CSRF": "true", "TINA4_SECRET": SECRET, "TINA4_API_KEY": API_KEY,
        "TINA4_SESSION_PATH": str(tmp_path / "sessions"),
    })
    yield
    os.chdir(cwd)
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(autouse=True)
def _app(_env):
    Router.clear()
    saved = list(Middleware.get_global())
    Middleware._global_middleware = []
    assert attach_csrf_from_env() is True

    @route_get("/login")
    async def login(request, response):
        request.session.set("token", Auth.get_token_static({"sub": "victim"}))
        return response.json({"ok": True})

    @route_post("/transfer")
    async def transfer(request, response):
        return response.json({"done_as": request.user})

    @noauth()
    @route_post("/public-write")
    async def public_write(request, response):
        return response.json({"ran": True})

    yield
    Router.clear()
    Middleware._global_middleware = saved


def _victim_cookie(client):
    cookie = client.get("/login").get_all("set-cookie")[0].split(";")[0]
    return {"Cookie": cookie}


# ── The CSRF check reads the Bearer header the way the gate does ──────────────

@pytest.mark.parametrize("header", [
    "Bearer {token} ",       # trailing space
    "Bearer  {token}",       # two spaces after the scheme
    "Bearer {token}\t",      # trailing tab
])
def test_a_bearer_value_the_gate_would_read_differently_does_not_skip_the_form_token_check(header):
    client = TestClient()
    cookie = _victim_cookie(client)
    other = Auth.get_token_static({"sub": "someone-else"})

    r = client.post("/transfer", json={"amount": 100},
                    headers={**cookie, "Authorization": header.format(token=other)})

    assert r.status == 403, (r.status, r.text())
    assert "victim" not in r.text()


def test_a_well_formed_bearer_token_still_skips_the_form_token_check():
    client = TestClient()
    token = Auth.get_token_static({"sub": "api-client"})

    r = client.post("/transfer", json={"amount": 1}, headers={"Authorization": f"Bearer {token}"})

    assert r.status == 200, (r.status, r.text())
    assert r.json()["done_as"]["sub"] == "api-client"


@pytest.mark.parametrize("scheme", ["bearer", "BEARER", "BeArEr"])
def test_the_bearer_scheme_in_any_case_skips_the_form_token_check(scheme):
    # The scheme name is case-insensitive (RFC 9110 s11.1): the CSRF check
    # reads it with the same helper as the route gate.
    client = TestClient()
    token = Auth.get_token_static({"sub": "api-client"})

    r = client.post("/transfer", json={"amount": 1}, headers={"Authorization": f"{scheme} {token}"})
    assert r.status == 200, (r.status, r.text())
    assert r.json()["done_as"]["sub"] == "api-client"

    r = client.post("/public-write", json={}, headers={"Authorization": f"{scheme} {API_KEY}"})
    assert r.status == 200, (r.status, r.text())


def test_a_padded_value_after_a_lower_case_scheme_still_does_not_skip():
    client = TestClient()
    cookie = _victim_cookie(client)
    other = Auth.get_token_static({"sub": "someone-else"})
    r = client.post("/transfer", json={"amount": 100},
                    headers={**cookie, "Authorization": f"bearer {other} "})
    assert r.status == 403, (r.status, r.text())


def test_a_session_cookie_alone_still_needs_a_form_token():
    client = TestClient()
    r = client.post("/transfer", json={"amount": 100}, headers=_victim_cookie(client))
    assert r.status == 403


# ── A role or permission guard survives a public marker in either order ───────

def _guarded_routes():
    async def handler(request, response):
        return response.json({"ran": True})

    @noauth()
    @role("admin")
    @route_post("/purge-a")
    async def purge_a(request, response):
        return response.json({"ran": True})

    @role("admin")
    @noauth()
    @route_post("/purge-b")
    async def purge_b(request, response):
        return response.json({"ran": True})

    @noauth()
    @can("orders.delete")
    @route_post("/purge-p")
    async def purge_p(request, response):
        return response.json({"ran": True})

    Router.post("/purge-c", handler).role("admin").no_auth()
    Router.get("/report-c", handler).role("admin").no_auth()

    # A guard on the handler with auth switched off in the registration itself.
    async def opened(request, response):
        return response.json({"ran": True})
    Router.post("/purge-o", role("admin")(opened), auth_required=False)


@pytest.mark.parametrize("method,path", [
    ("post", "/purge-a"), ("post", "/purge-b"), ("post", "/purge-c"),
    ("post", "/purge-p"), ("get", "/report-c"), ("post", "/purge-o"),
])
def test_a_guarded_route_marked_public_still_refuses_an_anonymous_caller(method, path):
    # The form-token check is switched off so only the route gate decides.
    os.environ["TINA4_CSRF"] = "false"
    _guarded_routes()
    client = TestClient()
    r = client.get(path) if method == "get" else client.post(path, json={})
    assert r.status == 401, (path, r.status, r.text())
    assert "ran" not in r.text()


@pytest.mark.parametrize("path", ["/purge-a", "/purge-b", "/purge-c"])
def test_a_guarded_route_marked_public_admits_the_right_role_and_refuses_the_wrong_one(path):
    os.environ["TINA4_CSRF"] = "false"
    _guarded_routes()
    client = TestClient()
    admin = Auth.get_token_static({"sub": "a", "roles": ["admin"]})
    user = Auth.get_token_static({"sub": "u", "roles": ["user"]})

    assert client.post(path, json={}, headers={"Authorization": f"Bearer {admin}"}).status == 200
    assert client.post(path, json={}, headers={"Authorization": f"Bearer {user}"}).status == 403


def test_the_route_list_reports_a_guarded_public_route_as_needing_a_token():
    _guarded_routes()
    listed = {r["path"]: r.get("auth_required") for r in Router.get_routes()}
    for path in ("/purge-a", "/purge-b", "/purge-c", "/purge-p", "/report-c"):
        assert listed[path] is True, (path, listed[path])


# ── The sample settings file states the default the code uses ────────────────

def test_the_sample_settings_file_states_the_csrf_default_the_code_uses():
    from pathlib import Path
    example = Path(__file__).resolve().parent.parent / "example" / ".env.example"
    lines = [ln for ln in example.read_text(encoding="utf-8").splitlines() if "TINA4_CSRF=" in ln]
    assert lines == [lines[0]] and lines[0].startswith("# TINA4_CSRF=false"), lines
    assert "off by default" in lines[0]

    os.environ.pop("TINA4_CSRF")
    Middleware._global_middleware = []
    assert attach_csrf_from_env() is False
    assert CsrfMiddleware not in Middleware._global_middleware


# ── The Swagger document says what the gate does ──────────────────────────────

def test_swagger_documents_a_guarded_public_route_as_needing_a_token():
    from tina4_python.swagger import Swagger
    _guarded_routes()
    spec = Swagger().generate(Router.get_routes())
    for path, method in (("/purge-a", "post"), ("/purge-b", "post"), ("/purge-c", "post"),
                         ("/purge-p", "post"), ("/report-c", "get"), ("/purge-o", "post")):
        operation = spec["paths"][path][method]
        assert operation.get("security"), (path, operation.get("security"))
        assert "401" in operation["responses"], path


# ── A write authenticated by the API key is not a browser form ────────────────

def test_a_write_authenticated_by_the_api_key_is_not_asked_for_a_form_token():
    r = TestClient().post("/transfer", json={"amount": 1}, headers={"Authorization": f"Bearer {API_KEY}"})
    assert r.status == 200, (r.status, r.text())


def test_the_api_key_also_skips_the_form_token_check_on_a_public_write():
    r = TestClient().post("/public-write", json={}, headers={"Authorization": f"Bearer {API_KEY}"})
    assert r.status == 200, (r.status, r.text())


def test_a_wrong_api_key_does_not_skip_the_form_token_check():
    r = TestClient().post("/public-write", json={}, headers={"Authorization": "Bearer " + "X" * 40})
    assert r.status == 403
