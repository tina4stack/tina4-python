# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A cached response to a request with credentials is served to those credentials only.

ADR-0020 rule 1, as amended on 2026-12-05: a response to a request that carried
credentials (a Bearer token, the API key, or a session cookie whose session
holds a signed-in identity) may still be stored when it says ``public``,
``s-maxage`` or ``must-revalidate``, but it is stored under a hash of those
credentials. Another caller, anonymous or not, cannot build that key and so
never receives it. The raw credential is never part of a key. Responses to
anonymous requests keep the old rules, including being served to a caller who
happens to hold a token.

The cache is attached app-wide (``Middleware.use(ResponseCache)``), which runs it
ahead of the auth gate. Real dispatch through ``core.server.app`` by TestClient,
real tokens, real sessions, the real cache backend. Case names match
tina4-php, tina4-ruby and tina4-nodejs.
"""
import json
import os

os.environ.setdefault("TINA4_SECRET", "response-cache-per-credential-secret-0123456789")

import pytest

from tina4_python.auth import get_token
from tina4_python.cache import ResponseCache
from tina4_python.core.middleware import Middleware
from tina4_python.core.router import get, noauth, secured
from tina4_python.test_client import TestClient

API_KEY = "per-credential-api-key-0123456789"
_ROUTES: set[str] = set()


def _page(name: str, cache_control: str, *, secure: bool = True) -> str:
    """A route whose body names the caller, sent with the given Cache-Control."""
    path = f"/rcpc/{name}"
    if path in _ROUTES:
        return path
    _ROUTES.add(path)

    async def handler(request, response):
        user = request.user if isinstance(request.user, dict) else {}
        who = user.get("sub") or ("api-key" if request.headers.get("authorization") else "anonymous")
        response.header("Cache-Control", cache_control)
        return response.json({"page_for": who})

    get(path)(secured()(handler) if secure else noauth()(handler))
    return path


def _login_route() -> str:
    path = "/rcpc-login"
    if path not in _ROUTES:
        _ROUTES.add(path)

        async def login(request, response):
            request.session.set("token", get_token({"sub": request.query.get("user")}))
            return response.json({"signed_in": request.query.get("user")})

        get(path)(noauth()(login))
    return path


def _bearer(user: str) -> dict:
    return {"Authorization": f"Bearer {get_token({'sub': user})}"}


def _session_cookie(client: TestClient, user: str) -> dict:
    """Sign in through a real route and return the session cookie it set."""
    result = client.get(f"{_login_route()}?user={user}")
    assert result.status == 200
    cookie = result.headers.get("Set-Cookie")
    assert cookie, "the sign-in route set no session cookie"
    return {"Cookie": cookie.split(";", 1)[0]}


@pytest.fixture
def client():
    previous_key = os.environ.get("TINA4_API_KEY")
    os.environ["TINA4_API_KEY"] = API_KEY
    ResponseCache().clear_cache()
    Middleware.use(ResponseCache)
    try:
        yield TestClient()
    finally:
        Middleware._global_middleware.remove(ResponseCache)
        ResponseCache().clear_cache()
        if previous_key is None:
            os.environ.pop("TINA4_API_KEY", None)
        else:
            os.environ["TINA4_API_KEY"] = previous_key


@pytest.mark.parametrize("cache_control", ["public", "must-revalidate", "public, s-maxage=60"])
def test_response_cache_does_not_serve_a_credentialed_page_to_an_anonymous_caller(client, cache_control):
    path = _page("anon-" + cache_control.replace(" ", "").replace(",", "-").replace("=", ""), cache_control)
    first = client.get(path, headers=_bearer("alice"))
    assert first.json() == {"page_for": "alice"}
    anonymous = client.get(path)
    assert anonymous.status == 401
    assert b"alice" not in anonymous.body


@pytest.mark.parametrize("cache_control", ["public", "must-revalidate", "public, s-maxage=60"])
def test_response_cache_does_not_serve_a_credentialed_page_to_another_credential(client, cache_control):
    path = _page("other-" + cache_control.replace(" ", "").replace(",", "-").replace("=", ""), cache_control)
    assert client.get(path, headers=_bearer("alice")).json() == {"page_for": "alice"}
    other = client.get(path, headers=_bearer("bob"))
    assert other.status == 200
    assert other.json() == {"page_for": "bob"}
    assert other.headers.get("X-Cache") == "MISS"


@pytest.mark.parametrize("cache_control", ["public", "must-revalidate", "public, s-maxage=60"])
def test_response_cache_serves_a_credentialed_page_again_to_the_same_credential(client, cache_control):
    path = _page("same-" + cache_control.replace(" ", "").replace(",", "-").replace("=", ""), cache_control)
    alice = _bearer("alice")
    first = client.get(path, headers=alice)
    assert first.headers.get("X-Cache") == "MISS"
    client.get(path, headers=_bearer("bob"))
    client.get(path)
    again = client.get(path, headers=alice)
    assert again.status == 200
    assert again.json() == {"page_for": "alice"}
    assert again.headers.get("X-Cache") == "HIT"


def test_response_cache_partitions_a_signed_in_session_by_credential(client):
    path = _page("session", "public")
    alice = _session_cookie(client, "alice")
    bob = _session_cookie(client, "bob")
    assert client.get(path, headers=alice).json() == {"page_for": "alice"}
    assert client.get(path).status == 401
    other = client.get(path, headers=bob)
    assert other.json() == {"page_for": "bob"}
    assert other.headers.get("X-Cache") == "MISS"
    again = client.get(path, headers=alice)
    assert again.json() == {"page_for": "alice"}
    assert again.headers.get("X-Cache") == "HIT"


def test_response_cache_partitions_the_api_key_by_credential(client):
    path = _page("api-key", "public")
    key = {"Authorization": f"Bearer {API_KEY}"}
    assert client.get(path, headers=key).json() == {"page_for": "api-key"}
    anonymous = client.get(path)
    assert anonymous.status == 401
    assert client.get(path, headers=_bearer("bob")).json() == {"page_for": "bob"}
    again = client.get(path, headers=key)
    assert again.json() == {"page_for": "api-key"}
    assert again.headers.get("X-Cache") == "HIT"


def test_response_cache_stores_only_a_hash_of_the_credential(client):
    path = _page("hash-only", "public")
    token = get_token({"sub": "alice"})
    session = _session_cookie(client, "carol")
    assert client.get(path, headers={"Authorization": f"Bearer {token}"}).status == 200
    assert client.get(path, headers=session).status == 200
    store = ResponseCache()._backend._store
    keys = [key for key in store if path in key]
    assert len(keys) == 2, keys
    session_id = session["Cookie"].split("=", 1)[1]
    everything = json.dumps({key: store[key][0] for key in keys})
    for key in keys:
        assert "#credential=" in key
    assert token not in everything
    assert API_KEY not in everything
    assert session_id not in everything


def test_response_cache_still_serves_an_anonymous_page_to_a_credentialed_caller(client):
    path = _page("anonymous-page", "public", secure=False)
    first = client.get(path)
    assert first.json() == {"page_for": "anonymous"}
    assert first.headers.get("X-Cache") == "MISS"
    later = client.get(path, headers=_bearer("alice"))
    assert later.json() == {"page_for": "anonymous"}
    assert later.headers.get("X-Cache") == "HIT"
