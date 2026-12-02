# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""#336 / ADR-0112: a module under src/ that fails to import at boot stops a
production start instead of serving without it.

Apps put startup code in src/app/: middleware registration, schedulers, and
guards such as "refuse to boot without this secret". Auto-discover used to log
the failure, write a data/.broken marker and serve anyway, so a guard that
raised turned a fail-closed check into a fail-open one, and /health stayed 200.

ADR-0112: outside debug, the BOOT discovery pass is strict - the first module
that fails to import stops startup with exit code 1, naming the file and the
cause. In debug it keeps the skip-and-log behaviour (a typo must not kill the
dev server), and a re-discovery pass (dev reload) never stops a running
server. TINA4_STRICT_DISCOVER overrides the default either way.

NO MOCKS: real project folders on disk, a real child process booting the real
server, real HTTP against it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
import urllib.request

import pytest

from conftest import (
    _TEST_SECRET,
    boot_child_server,
    child_pythonpath,
    free_port,
    kill_process_tree,
    port_open,
    read_child_log,
)

BOOT_GUARD = textwrap.dedent('''
    """An import-time boot guard: the app must not serve without REQUIRED_SECRET."""
    import os

    if not os.environ.get("REQUIRED_SECRET"):
        raise RuntimeError("Refusing to boot: REQUIRED_SECRET is not set")
''')

PING_ROUTE = textwrap.dedent('''
    from tina4_python.core.router import get


    @get("/ping")
    async def ping(request, response):
        return response({"ok": True})
''')

APP_PY = textwrap.dedent('''
    from tina4_python.core import run

    if __name__ == "__main__":
        run(host="127.0.0.1", port={port})
''')


def _write_project(proj, port, broken: bool = True):
    (proj / "src" / "routes").mkdir(parents=True, exist_ok=True)
    (proj / "src" / "app").mkdir(parents=True, exist_ok=True)
    (proj / "src" / "routes" / "ping.py").write_text(PING_ROUTE, encoding="utf-8")
    if broken:
        (proj / "src" / "app" / "boot.py").write_text(BOOT_GUARD, encoding="utf-8")
    (proj / "app.py").write_text(APP_PY.replace("{port}", str(port)), encoding="utf-8")


def _get(port: int, path: str) -> tuple[int, str]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


def _child_env(port: int, **extra) -> dict:
    env = {
        **os.environ,
        "PYTHONPATH": child_pythonpath(),
        "TINA4_OVERRIDE_CLIENT": "true",
        "TINA4_NO_BROWSER": "true",
        "TINA4_SUPPRESS": "true",
        "TINA4_NO_AI_PORT": "true",
        "TINA4_SECRET": _TEST_SECRET,
        "PORT": str(port),
    }
    env.pop("REQUIRED_SECRET", None)
    env.pop("TINA4_STRICT_DISCOVER", None)
    env.update(extra)
    return env


def _serves_our_app(port: int) -> bool:
    """Whether OUR app answers on the port (its /ping), not merely whether the
    port accepts: on Windows a free 127.0.0.1 port can still be held by an
    orphaned server listening on 0.0.0.0, and a bare connect would count it."""
    if not port_open(port, timeout=0.2):
        return False
    try:
        status, body = _get(port, "/ping")
    except Exception:
        return False
    return status == 200 and '"ok"' in body


def _run_to_exit(proj, env, argv, timeout: float = 60.0):
    """Run a child to completion; return (exit code, combined output, served)."""
    port = int(env["PORT"])
    log_path = proj / "child.log"
    with open(log_path, "wb") as sink:
        proc = subprocess.Popen(argv, cwd=str(proj), env=env,
                                stdout=sink, stderr=subprocess.STDOUT)
    served = False
    deadline = time.time() + timeout
    try:
        while time.time() < deadline and proc.poll() is None:
            if _serves_our_app(port):
                served = True
                break
            time.sleep(0.1)
    finally:
        if proc.poll() is None:
            kill_process_tree(proc)
        proc.wait(timeout=15)
    return proc.returncode, log_path.read_text(encoding="utf-8", errors="replace"), served


def test_production_boot_refuses_to_start_when_a_src_module_fails_to_import(tmp_path):
    port = free_port()
    proj = tmp_path / "prod_broken"
    _write_project(proj, port)

    code, out, served = _run_to_exit(
        proj, _child_env(port, TINA4_DEBUG="false"), [sys.executable, "app.py"])

    assert not served, f"the server opened its port with a broken boot module:\n{out}"
    assert code == 1, f"expected exit code 1, got {code}:\n{out}"
    assert "boot.py" in out, out
    assert "REQUIRED_SECRET is not set" in out, out
    assert "TINA4_STRICT_DISCOVER" in out, "the refusal must name the switch"


def test_asgi_entry_point_refuses_to_build_the_app_in_production(tmp_path):
    """uvicorn / hypercorn import asgi(); the same strict boot applies there."""
    port = free_port()
    proj = tmp_path / "asgi_broken"
    _write_project(proj, port)

    code, out, _ = _run_to_exit(
        proj, _child_env(port, TINA4_DEBUG="false"),
        [sys.executable, "-c", "from tina4_python.core.server import asgi; asgi(); print('BUILT')"])

    assert code == 1, f"expected exit code 1, got {code}:\n{out}"
    assert "BUILT" not in out, out
    assert "boot.py" in out, out


def test_debug_boot_keeps_serving_and_records_the_broken_marker(tmp_path):
    """Dev mode keeps skip-and-log: a typo must not take the dev server down."""
    proc, port = boot_child_server(
        tmp_path, lambda proj, p: _write_project(proj, p),
        extra_env={"TINA4_DEBUG": "true"}, unset_env=("REQUIRED_SECRET", "TINA4_STRICT_DISCOVER"))
    try:
        status, body = _get(port, "/ping")
        assert status == 200 and '"ok"' in body
        proj = tmp_path / f"srv_{port}"
        markers = list((proj / "data" / ".broken").glob("discover_*boot.py.broken"))
        assert markers, read_child_log(proc)
    finally:
        kill_process_tree(proc)


def test_production_opt_out_serves_without_the_broken_module(tmp_path):
    """TINA4_STRICT_DISCOVER=false restores the old behaviour, explicitly."""
    proc, port = boot_child_server(
        tmp_path, lambda proj, p: _write_project(proj, p),
        extra_env={"TINA4_DEBUG": "false", "TINA4_STRICT_DISCOVER": "false"},
        unset_env=("REQUIRED_SECRET",))
    try:
        status, _ = _get(port, "/ping")
        assert status == 200
    finally:
        kill_process_tree(proc)


def test_debug_opt_in_makes_the_dev_boot_strict_too(tmp_path):
    port = free_port()
    proj = tmp_path / "dev_strict"
    _write_project(proj, port)

    code, out, served = _run_to_exit(
        proj, _child_env(port, TINA4_DEBUG="true", TINA4_STRICT_DISCOVER="true"),
        [sys.executable, "app.py"])

    assert not served and code == 1, out


def test_production_boot_with_every_module_importing_serves(tmp_path):
    """Control: strict discovery does not stop a healthy app."""
    proc, port = boot_child_server(
        tmp_path, lambda proj, p: _write_project(proj, p, broken=False),
        extra_env={"TINA4_DEBUG": "false"}, unset_env=("REQUIRED_SECRET", "TINA4_STRICT_DISCOVER"))
    try:
        assert _get(port, "/ping")[0] == 200
    finally:
        kill_process_tree(proc)


def test_a_rediscovery_pass_never_raises_even_when_boot_is_strict(tmp_path, monkeypatch):
    """Hot-reload passes stay lenient: a file broken AFTER boot logs and skips."""
    from tina4_python.core import server as _server
    from tina4_python.core import router as _router

    (tmp_path / "src" / "routes").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("TINA4_DEBUG", "false")
    monkeypatch.delenv("TINA4_STRICT_DISCOVER", raising=False)
    for mod in list(sys.modules):
        if mod == "src" or mod.startswith("src."):
            del sys.modules[mod]
    _router._routes.clear()
    _server._discovered_mtimes.clear()

    (tmp_path / "src" / "routes" / "broken.py").write_text("raise RuntimeError('typo')\n", encoding="utf-8")
    # The reload path calls _auto_discover("src") - the lenient default.
    _server._auto_discover("src")
    assert list((tmp_path / "data" / ".broken").glob("discover_*broken.py.broken"))

    # The boot pass is the strict one.
    with pytest.raises(_server.DiscoveryError) as caught:
        _server._auto_discover("src", strict=True)
    assert "broken.py" in str(caught.value) and "typo" in str(caught.value)
    assert isinstance(caught.value.__cause__, RuntimeError)
