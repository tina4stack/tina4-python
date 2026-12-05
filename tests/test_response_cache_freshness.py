# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The shared response cache honours the response's own freshness lifetime.

RFC 9111 s4.2.1 reads the lifetime from ``s-maxage``, then ``max-age``, then
``Expires``; s4.2.4 forbids serving a stale response, and ``must-revalidate``
(s5.2.2.2) forbids it without revalidation, which this cache cannot do. So a
response that is stale on arrival (``max-age=0``, ``s-maxage=0``,
``Expires: 0``) is never stored, and an entry never outlives the lifetime the
response states. ADR-0020's opt-in for a response to an authorised request
(``public`` / ``s-maxage`` / ``must-revalidate``) is unchanged for a response
that is still fresh - the positive control below pins it - and since the
2026-12-05 amendment such an entry is served to the same credential only.

Real dispatch through ``core.server.app``, real tokens, the real cache
backend. Case names match tina4-php, tina4-ruby and tina4-nodejs.
"""
import os
import time

os.environ.setdefault("TINA4_SECRET", "response-cache-freshness-secret-0123456789ab")

import pytest

from tina4_python.auth import get_token
from tina4_python.cache import ResponseCache
from tina4_python.core.router import get, middleware, secured
from tina4_python.test_client import TestClient

_ROUTES: dict[str, dict] = {}


def _route(name: str, headers: dict) -> str:
    """A secured, cached route whose body names the caller."""
    path = f"/rcf/{name}"
    if path in _ROUTES:
        return path
    _ROUTES[path] = headers

    async def handler(request, response):
        for key, value in headers.items():
            response.header(key, value)
        return response.json({"page_for": request.user["sub"]})

    get(path)(secured()(middleware(ResponseCache)(handler)))
    return path


def _as(user: str) -> dict:
    return {"Authorization": f"Bearer {get_token({'sub': user})}"}


@pytest.fixture
def client():
    ResponseCache().clear_cache()
    yield TestClient()
    ResponseCache().clear_cache()


@pytest.mark.parametrize("name,headers", [
    ("max-age-zero-must-revalidate", {"Cache-Control": "max-age=0, must-revalidate"}),
    ("public-max-age-zero", {"Cache-Control": "public, max-age=0"}),
    ("s-maxage-zero", {"Cache-Control": "s-maxage=0"}),
    ("public-expires-zero", {"Cache-Control": "public", "Expires": "0"}),
])
def test_response_cache_does_not_store_a_response_that_is_stale_on_arrival(client, name, headers):
    path = _route(name, headers)
    assert client.get(path, headers=_as("alice")).json() == {"page_for": "alice"}
    second = client.get(path, headers=_as("bob"))
    assert second.status == 200
    assert second.json() == {"page_for": "bob"}


def test_response_cache_keeps_an_entry_no_longer_than_its_own_lifetime(client):
    path = _route("s-maxage-one", {"Cache-Control": "public, s-maxage=1"})
    alice = _as("alice")
    assert client.get(path, headers=alice).headers.get("X-Cache") == "MISS"
    # Still fresh: the opt-in stands, the stored page is served (to the same
    # credential only, ADR-0020 rule 1 as amended 2026-12-05).
    assert client.get(path, headers=alice).headers.get("X-Cache") == "HIT"
    time.sleep(1.3)
    # Past its own lifetime (the configured TTL is 60): never served stale.
    assert client.get(path, headers=alice).headers.get("X-Cache") == "MISS"


def test_response_cache_still_serves_a_fresh_public_response(client):
    path = _route("public-fresh", {"Cache-Control": "public, max-age=60"})
    alice = _as("alice")
    assert client.get(path, headers=alice).json() == {"page_for": "alice"}
    second = client.get(path, headers=alice)
    assert second.json() == {"page_for": "alice"}
    assert second.headers.get("X-Cache") == "HIT"
