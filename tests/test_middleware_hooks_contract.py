# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ADR-0123: a middleware without a hook never opens a route.

Case names are plan/v3/fixtures/middleware_hooks_contract.json's. Every case boots
the real server in a child process and talks to it over a real socket.
"""
import http.client
import os
import subprocess
import sys

import pytest

from conftest import _TEST_SECRET, boot_child_server, child_pythonpath, free_port, kill_process_tree

APP = r'''
import os
from tina4_python.core.middleware import Middleware
from tina4_python.core.router import Router, get, middleware
from tina4_python.core.server import start

MODE = os.environ["TEST_MODE"]


class Guard:
    """Reads like a guard, but only before_* names are hooks."""
    @staticmethod
    def before(request, response):
        return response({"error": "no"}, 403)


class OnlyBefore:
    @staticmethod
    def before_check(request, response):
        return None


class OnlyAfter:
    @staticmethod
    def after_check(request, response):
        response.header("X-After", "ran")


class Inherits(OnlyAfter):
    pass


async def wraps(request, response, next_handler):
    return await next_handler(request, response)


async def page(request, response):
    return response("the page")


@get("/fine")
@middleware(OnlyBefore, Inherits, wraps)
async def fine(request, response):
    return response("fine")


@get("/attach")
async def attach(request, response):
    Router.add("GET", "/late", page, middleware=[Guard])
    return response("attached")


if MODE == "global":
    Middleware.use(Guard)
if MODE == "route":
    Router.add("GET", "/admin", page, middleware=[Guard])

if __name__ == "__main__":
    start(host="127.0.0.1", port=int(os.environ["PORT"]), no_browser=True, no_reload=True)
'''


def _refused_boot(tmp_path, mode):
    (tmp_path / "src" / "routes").mkdir(parents=True)
    (tmp_path / "app.py").write_text(APP, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": child_pythonpath(), "TINA4_OVERRIDE_CLIENT": "true",
           "TINA4_NO_BROWSER": "true", "TINA4_NO_AI_PORT": "true", "TINA4_DEBUG": "false",
           "TINA4_SECRET": _TEST_SECRET, "PORT": str(free_port()), "TEST_MODE": mode}
    done = subprocess.run([sys.executable, "app.py"], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=60)
    output = done.stdout + done.stderr
    assert done.returncode != 0, f"the server started although it must refuse to:\n{output}"
    return output


def _get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        res = conn.getresponse()
        return res.status, res.getheader("X-After"), res.read().decode()
    finally:
        conn.close()


@pytest.fixture
def server(tmp_path):
    proc, port = boot_child_server(
        tmp_path, lambda proj, _port: (proj / "app.py").write_text(APP, encoding="utf-8"),
        extra_env={"TINA4_DEBUG": "false", "TEST_MODE": "fine"})
    yield port
    kill_process_tree(proc)


def test_a_global_middleware_class_without_a_hook_stops_the_boot(tmp_path):
    output = _refused_boot(tmp_path, "global")
    assert "Middleware Guard (global) has no before_* or after_* hook" in output
    assert "its methods are: before." in output


def test_a_route_middleware_class_without_a_hook_stops_the_boot_and_names_the_route(tmp_path):
    assert "Middleware Guard (GET /admin) has no before_* or after_* hook" in _refused_boot(tmp_path, "route")


def test_a_before_hook_an_after_hook_or_an_inherited_hook_is_enough_to_boot(server):
    assert _get(server, "/fine") == (200, "ran", "fine")


def test_a_class_without_a_hook_attached_after_the_boot_refuses_its_requests(server):
    assert _get(server, "/attach")[0] == 200
    status, _after, body = _get(server, "/late")
    assert status == 500
    assert "the page" not in body
    assert "INTERNAL_SERVER_ERROR" in body
