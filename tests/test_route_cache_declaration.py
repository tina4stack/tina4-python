# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A route declared cached is response-cached - the runner for
cache_contract.json ``a-route-declared-cached-is-response-cached``.

tests/fixtures/cache_contract.json is a byte-identical copy of
tina4-documentation/plan/v3/fixtures/cache_contract.json; the PHP, Ruby and
Node suites read the same file and carry the same case names.

``@cached(max_age=N)`` and ``.cache()`` used to set a flag no dispatch path
read, so the documented per-route cache did nothing: the handler ran on every
request. Every case runs against a REAL child server over real HTTP, and each
handler counts its own calls, so a HIT is proven by the handler NOT running.
"""
import http.client
import json
import re
import textwrap
import time
from pathlib import Path

import pytest

from conftest import boot_child_server

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "cache_contract.json").read_text(encoding="utf-8"))
VALUES = FIXTURE["route_cache_declaration"]

ROUTES = textwrap.dedent('''
    from tina4_python.core.router import Router, cached, get

    CALLS = {}


    def _count(name):
        CALLS[name] = CALLS.get(name, 0) + 1
        return CALLS[name]


    @cached(max_age=%(ttl)d)
    @get("/route-cache/declared")
    async def declared(request, response):
        return response({"calls": _count("declared")})


    @get("/route-cache/declared-below")
    @cached(max_age=%(ttl)d)
    async def declared_below(request, response):
        return response({"calls": _count("declared-below")})


    async def chained(request, response):
        return response({"calls": _count("chained")})
    Router.get("/route-cache/chained", chained).cache(%(ttl)d)


    async def chained_default(request, response):
        return response({"calls": _count("chained-default")})
    Router.get("/route-cache/chained-default", chained_default).cache()


    @cached(max_age=%(ttl)d)
    @get("/route-cache/no-store")
    async def no_store(request, response):
        response.header("Cache-Control", "no-store")
        return response({"calls": _count("no-store")})


    @cached(max_age=%(ttl)d)
    @get("/route-cache/max-age")
    async def max_age(request, response):
        response.header("Cache-Control", "max-age=%(max_age)d")
        return response({"calls": _count("max-age")})


    @cached(max_age=%(ttl)d)
    @get("/route-cache/form")
    async def form(request, response):
        return response.render("form.twig", {})


    @cached(max_age=%(ttl)d)
    @get("/route-cache/ttl-clock")
    async def ttl_clock(request, response):
        return response({"calls": _count("ttl-clock")})


    @cached(max_age=%(ttl)d)
    @get("/route-cache/miss-lifetime")
    async def miss_lifetime(request, response):
        response.header("Cache-Control", "max-age=%(max_age)d")
        return response({"calls": _count("miss-lifetime")})


    @get("/route-cache/plain")
    async def plain(request, response):
        return response({"calls": _count("plain")})
''') % {"ttl": VALUES["declared_ttl"], "max_age": VALUES["response_max_age"]}


@pytest.fixture(scope="module")
def port(tmp_path_factory):
    root = tmp_path_factory.mktemp("route_cache")

    def write_app(project_dir, _port):
        (project_dir / "src" / "routes" / "route_cache_declaration.py").write_text(ROUTES)
        (project_dir / "src" / "templates").mkdir(parents=True, exist_ok=True)
        (project_dir / "src" / "templates" / "form.twig").write_text("{{ form_token_value() }}")
        (project_dir / "app.py").write_text("from tina4_python.core import run\nif __name__ == '__main__':\n    run()\n")

    env = {
        "TINA4_DEBUG": "false",
        "TINA4_AUTO_MIGRATE": "false",
        "TINA4_SECRET": "route-cache-declaration-secret-0123456789",
        "TINA4_SESSION_BACKEND": "file",
        "TINA4_SESSION_PATH": str(root / "sessions"),
        "TINA4_CACHE_BACKEND": "memory",
    }
    process, port = boot_child_server(root, write_app, extra_env=env, log_dir=root / "logs",
                                      unset_env=("TINA4_CACHE_TTL",))
    try:
        yield port
    finally:
        process.terminate()
        process.wait(timeout=15)


def _get(port, path):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    connection.request("GET", path)
    reply = connection.getresponse()
    body = reply.read().decode()
    connection.close()
    headers = {k.lower(): v for k, v in reply.getheaders()}
    return reply.status, headers, body


def _calls(body):
    return json.loads(body)["calls"]


def test_a_route_declared_cached_is_served_from_the_response_cache(port):
    for path in ("/route-cache/declared", "/route-cache/chained"):
        _, first_headers, first = _get(port, path)
        _, second_headers, second = _get(port, path)
        assert first_headers.get("x-cache") == "MISS", path
        assert second_headers.get("x-cache") == "HIT", path
        assert _calls(second) == _calls(first) == 1, f"{path}: the handler ran again"


def test_the_cached_decorator_caches_below_the_route_decorator_too(port):
    _get(port, "/route-cache/declared-below")
    _, headers, body = _get(port, "/route-cache/declared-below")
    assert headers.get("x-cache") == "HIT"
    assert _calls(body) == 1


def test_a_route_declared_cached_keeps_its_own_ttl(port):
    for path in ("/route-cache/declared", "/route-cache/chained"):
        _get(port, path)
        _, headers, _ = _get(port, path)
        assert headers.get("x-cache") == "HIT", path
        assert 0 < int(headers["x-cache-ttl"]) <= VALUES["declared_ttl"], path
        assert int(headers["x-cache-ttl"]) > VALUES["response_max_age"], path


def test_a_route_declared_cached_without_a_ttl_uses_the_default_ttl(port):
    _, first_headers, _ = _get(port, "/route-cache/chained-default")
    _, headers, body = _get(port, "/route-cache/chained-default")
    assert first_headers.get("x-cache-ttl") == str(VALUES["default_ttl"])
    assert headers.get("x-cache") == "HIT"
    assert VALUES["declared_ttl"] < int(headers["x-cache-ttl"]) <= VALUES["default_ttl"]
    assert _calls(body) == 1


def test_a_route_declared_cached_never_stores_a_no_store_response(port):
    _, _, first = _get(port, "/route-cache/no-store")
    _, headers, second = _get(port, "/route-cache/no-store")
    assert headers.get("x-cache") != "HIT"
    assert _calls(second) == _calls(first) + 1


def test_a_route_declared_cached_keeps_a_response_no_longer_than_its_own_max_age(port):
    _, first_headers, _ = _get(port, "/route-cache/max-age")
    _, headers, body = _get(port, "/route-cache/max-age")
    assert first_headers.get("x-cache") == "MISS"
    assert int(first_headers["x-cache-ttl"]) <= VALUES["response_max_age"]
    assert headers.get("x-cache") == "HIT"
    assert int(headers["x-cache-ttl"]) <= VALUES["response_max_age"]
    assert _calls(body) == 1


def test_a_route_declared_cached_never_stores_a_page_with_a_cookie_bound_form_token(port):
    _, first_headers, first = _get(port, "/route-cache/form")
    _, second_headers, second = _get(port, "/route-cache/form")
    assert re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", first.strip())
    assert first_headers.get("cache-control") == "no-store"
    assert second_headers.get("x-cache") != "HIT"
    assert second.strip() != first.strip(), "the next visitor must get its own token"


def test_a_route_not_declared_cached_is_not_cached(port):
    _, _, first = _get(port, "/route-cache/plain")
    _, headers, second = _get(port, "/route-cache/plain")
    assert "x-cache" not in headers
    assert _calls(second) == _calls(first) + 1


# -- x-cache-ttl-reports-the-entry-lifetime -----------------------------------


def test_a_miss_reports_the_lifetime_the_entry_was_stored_with(port):
    _, headers, _ = _get(port, "/route-cache/miss-lifetime")
    assert headers.get("x-cache") == "MISS"
    assert headers.get("x-cache-ttl") == str(VALUES["response_max_age"])


def test_a_hit_reports_the_seconds_the_entry_has_left(port):
    _, miss, _ = _get(port, "/route-cache/ttl-clock")
    assert miss.get("x-cache") == "MISS"
    assert miss.get("x-cache-ttl") == str(VALUES["declared_ttl"])
    time.sleep(VALUES["hit_wait_seconds"])
    _, hit, body = _get(port, "/route-cache/ttl-clock")
    assert hit.get("x-cache") == "HIT"
    left = int(hit["x-cache-ttl"])
    expected = VALUES["declared_ttl"] - VALUES["hit_wait_seconds"]
    assert expected - 1 <= left <= expected, left
    assert _calls(body) == 1


def test_a_response_the_cache_does_not_store_carries_no_x_cache_header(port):
    for _ in range(2):
        _, headers, _ = _get(port, "/route-cache/no-store")
        assert "x-cache" not in headers
        assert "x-cache-ttl" not in headers
