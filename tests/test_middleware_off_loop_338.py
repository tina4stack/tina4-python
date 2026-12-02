# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""#338: class-based before_/after_ middleware no longer runs on the event loop.

A plain ``def`` route handler runs in a worker thread (#262 / ADR-0074), so a
blocking handler stalls only its own request. Class middleware hooks were
called synchronously ON the loop, and an ``async def`` hook was never awaited,
so one hook doing blocking I/O (a DB lookup, a JWKS fetch) stalled every
in-flight request on the worker.

Now: a sync hook an application registers runs off the loop, like a sync
handler; an ``async def`` hook is awaited; ContextVars a hook sets stay visible
to the handler and the after hooks, as they were when hooks ran on the loop;
and ``current_route`` names the request before the first hook runs.

NO MOCKS: a real child server, real concurrent HTTP requests over real sockets.
"""
from __future__ import annotations

import json
import textwrap
import threading
import time
import urllib.error
import urllib.request

import pytest

from conftest import boot_child_server, kill_process_tree, read_child_log

ROUTES = textwrap.dedent('''
    import asyncio
    import contextvars
    import time

    from tina4_python.core.router import get, middleware
    from tina4_python.database.connection import current_route

    TENANT = contextvars.ContextVar("tenant", default="unset")


    class BlockingLookup:
        """Stands in for a middleware doing a sync DB lookup."""
        @staticmethod
        def before_lookup(request, response):
            time.sleep(1.5)
            return request, response


    class BlockingAfter:
        @staticmethod
        def after_audit(request, response):
            time.sleep(1.5)
            return request, response


    class AsyncDeny:
        @staticmethod
        async def before_deny(request, response):
            await asyncio.sleep(0.01)
            return False


    class AsyncHeader:
        @staticmethod
        async def before_tag(request, response):
            await asyncio.sleep(0.01)
            response.header("X-Async-Before", "awaited")
            return request, response

        @staticmethod
        async def after_tag(request, response):
            await asyncio.sleep(0.01)
            response.header("X-Async-After", "awaited")
            return request, response


    class SetsTenant:
        @staticmethod
        def before_tenant(request, response):
            TENANT.set("acme")
            response.header("X-Route-In-Hook", str(current_route.get()))
            return request, response

        @staticmethod
        def after_tenant(request, response):
            response.header("X-Tenant-After", TENANT.get())
            return request, response


    @middleware(BlockingLookup)
    @get("/slow-before")
    def slow_before(request, response):
        return response({"ok": True})


    @middleware(BlockingAfter)
    @get("/slow-after")
    def slow_after(request, response):
        return response({"ok": True})


    @get("/fast")
    def fast(request, response):
        return response({"ok": True})


    @middleware(AsyncDeny)
    @get("/async-deny")
    async def async_deny(request, response):
        return response({"reached": True})


    @middleware(AsyncHeader)
    @get("/async-header")
    async def async_header(request, response):
        return response({"ok": True})


    @middleware(SetsTenant)
    @get("/tenant-sync")
    def tenant_sync(request, response):
        return response({"tenant": TENANT.get()})


    @middleware(SetsTenant)
    @get("/tenant-async")
    async def tenant_async(request, response):
        return response({"tenant": TENANT.get()})
''')

APP = textwrap.dedent('''
    from tina4_python.core import run

    if __name__ == "__main__":
        run(host="127.0.0.1", port={port})
''')


def _write(proj, port):
    (proj / "src" / "routes" / "demo.py").write_text(ROUTES, encoding="utf-8")
    (proj / "app.py").write_text(APP.replace("{port}", str(port)), encoding="utf-8")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mw338")
    proc, port = boot_child_server(tmp, _write, extra_env={"TINA4_DEBUG": "false"})
    base = f"http://127.0.0.1:{port}"
    # Warm up: the first request pays one-off costs that are not under test.
    urllib.request.urlopen(base + "/fast", timeout=10).read()
    yield base, proc
    kill_process_tree(proc)


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read().decode("utf-8")


def _fast_while(base, slow_path) -> float:
    """Time GET /fast while ``slow_path`` is mid-hook on another connection."""
    slow_result = {}
    slow = threading.Thread(target=lambda: slow_result.update(r=_get(base + slow_path)))
    slow.start()
    time.sleep(0.3)  # the slow request is now inside its 1.5 s hook
    started = time.perf_counter()
    status, _, _ = _get(base + "/fast")
    elapsed = time.perf_counter() - started
    slow.join(timeout=15)
    assert status == 200
    assert slow_result["r"][0] == 200, slow_result
    return elapsed


def test_a_blocking_before_hook_does_not_stall_another_request(server):
    base, proc = server
    elapsed = _fast_while(base, "/slow-before")
    # On the loop, /fast waited out the remaining ~1.2 s of the hook.
    assert elapsed < 0.6, f"/fast took {elapsed:.3f}s behind a blocking before_ hook\n{read_child_log(proc)}"


def test_a_blocking_after_hook_does_not_stall_another_request(server):
    base, proc = server
    elapsed = _fast_while(base, "/slow-after")
    assert elapsed < 0.6, f"/fast took {elapsed:.3f}s behind a blocking after_ hook\n{read_child_log(proc)}"


def test_an_async_before_hook_is_awaited_and_its_false_denies(server):
    base, _ = server
    status, _, body = _get(base + "/async-deny")
    assert status == 403, (status, body)
    assert "reached" not in body


def test_async_before_and_after_hooks_both_take_effect(server):
    base, _ = server
    status, headers, _ = _get(base + "/async-header")
    assert status == 200
    assert headers.get("X-Async-Before") == "awaited"
    assert headers.get("X-Async-After") == "awaited"


@pytest.mark.parametrize("path", ["/tenant-sync", "/tenant-async"])
def test_a_contextvar_set_in_a_before_hook_reaches_the_handler_and_after_hooks(server, path):
    base, _ = server
    status, headers, body = _get(base + path)
    assert status == 200
    assert json.loads(body)["tenant"] == "acme"
    assert headers.get("X-Tenant-After") == "acme"


def test_current_route_is_set_before_the_first_hook_runs(server):
    base, _ = server
    _, headers, _ = _get(base + "/tenant-sync")
    assert headers.get("X-Route-In-Hook") == "GET /tenant-sync"
