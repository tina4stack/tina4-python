# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Graceful shutdown contract (Feature 39, ADR-0047 as accepted 2026-12-08).

The Python runner for tina4-documentation/plan/v3/fixtures/
shutdown_contract.json (a byte-identical copy lives in tests/fixtures/).

No mocks, nothing patched:

* budget and coordinator cases drive the real resolver and a real
  ShutdownCoordinator; hooks and closeables are real functions that record
  their own calls;
* process cases boot the real framework in a child process, hold a real
  request open over a real TCP socket and deliver a real signal to the exact
  server pid (POSIX SIGTERM; on Windows the real CTRL_BREAK_EVENT a service
  manager sends, which runs the same shutdown). The process group is killed
  only in cleanup.
"""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import (
    IS_WINDOWS,
    boot_child_server,
    child_pythonpath,
    free_port,
    kill_process_tree,
    port_open,
    read_child_log,
    spawn_kwargs,
)

from tina4_python.core.shutdown import ShutdownConfigError, ShutdownCoordinator, drain_whole_seconds, resolve_budget

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "shutdown_contract.json").read_text(encoding="utf-8"))
CASES = {case["id"]: case for inv in FIXTURE["invariants"] for case in inv["cases"]}
TOL = FIXTURE["constants"]["budget_float_tolerance"]
REPO_ROOT = Path(__file__).resolve().parent.parent


def test_every_fixture_case_is_carried_by_this_runner():
    source = Path(__file__).read_text(encoding="utf-8")
    applicable = [c for c in CASES.values() if "python" in c.get("applies_to", ["python"])]
    missing = [c["id"] for c in applicable if c["id"].replace("-", "_") not in source]
    assert missing == [], f"fixture cases with no test here: {missing}"
    assert FIXTURE["version"] == 1 and len(CASES) == 42


# ════════════════════════════════════════════════════════════════════════════
# budget-split
# ════════════════════════════════════════════════════════════════════════════

def _budget_case(case_id):
    case = CASES[case_id]
    budget = resolve_budget(case["given"]["raw"])
    then = case["then"]
    if "drain_whole_seconds" in then:
        assert drain_whole_seconds(budget) == then["drain_whole_seconds"]
        return
    assert abs(budget.timeout_seconds - then["timeout_seconds"]) < TOL
    assert abs(budget.reserve_seconds - then["reserve_seconds"]) < TOL
    assert abs(budget.drain_seconds - then["drain_seconds"]) < TOL


def test_budget_unset_selects_30_seconds():  # SD_T01
    _budget_case("SD-T01")


def test_budget_blank_selects_30_seconds():  # SD_T02
    _budget_case("SD-T02")


def test_budget_reserve_is_a_quarter_below_20_seconds():  # SD_T03
    _budget_case("SD-T03")


def test_budget_reserve_caps_at_5_seconds():  # SD_T04
    _budget_case("SD-T04")


def test_budget_reserve_meets_the_cap_at_20_seconds():  # SD_T05
    _budget_case("SD-T05")


def test_budget_accepts_fractional_seconds():  # SD_T06
    _budget_case("SD-T06")


def test_budget_trims_surrounding_whitespace():  # SD_T07
    _budget_case("SD-T07")


def test_drain_whole_seconds_rounds_up():  # SD_T08
    _budget_case("SD-T08")


def test_drain_whole_seconds_never_rounds_to_zero():  # SD_T09
    _budget_case("SD-T09")


def test_drain_whole_seconds_of_the_default_is_25():  # SD_T10
    _budget_case("SD-T10")


def test_the_resolver_reads_the_environment_when_given_nothing(tmp_path):
    """resolve_budget() with no argument reads TINA4_SHUTDOWN_TIMEOUT itself
    (a real child interpreter, so the parent environment is never touched)."""
    out = subprocess.run(
        [sys.executable, "-c",
         "from tina4_python.core.shutdown import resolve_budget; print(resolve_budget())"],
        env={**os.environ, "PYTHONPATH": child_pythonpath(), "TINA4_SHUTDOWN_TIMEOUT": "8"},
        capture_output=True, text=True, timeout=60, check=False)
    assert "timeout_seconds=8.0, reserve_seconds=2.0, drain_seconds=6.0" in out.stdout, out.stderr


# ════════════════════════════════════════════════════════════════════════════
# invalid-timeout-fails
# ════════════════════════════════════════════════════════════════════════════

def _rejects(case_id):
    case = CASES[case_id]
    with pytest.raises(ShutdownConfigError) as caught:
        resolve_budget(case["given"]["raw"])
    assert case["then"]["message_contains"] in str(caught.value)


def test_budget_rejects_zero():  # SD_V01
    _rejects("SD-V01")


def test_budget_rejects_zero_point_zero():  # SD_V02
    _rejects("SD-V02")


def test_budget_rejects_a_negative_number():  # SD_V03
    _rejects("SD-V03")


def test_budget_rejects_words():  # SD_V04
    _rejects("SD-V04")


def test_budget_rejects_a_unit_suffix():  # SD_V05
    _rejects("SD-V05")


def test_budget_rejects_exponent_notation():  # SD_V06
    _rejects("SD-V06")


def test_budget_rejects_infinity():  # SD_V07
    _rejects("SD-V07")


def test_budget_rejects_nan():  # SD_V08
    _rejects("SD-V08")


def test_budget_rejects_a_leading_plus():  # SD_V09
    _rejects("SD-V09")


# ════════════════════════════════════════════════════════════════════════════
# one-state-machine + lifo-hooks (a real coordinator, real callbacks)
# ════════════════════════════════════════════════════════════════════════════

class _Recorder:
    """A real logger target: keeps every line the coordinator writes."""

    def __init__(self):
        self.lines = []

    def info(self, message):
        self.lines.append(("info", message))

    def warning(self, message):
        self.lines.append(("warning", message))

    def error(self, message):
        self.lines.append(("error", message))

    def text(self):
        return "\n".join(m for _, m in self.lines)


def _coordinator():
    log = _Recorder()
    return ShutdownCoordinator(resolve_budget("4"), log=log), log


def test_coordinator_starts_in_starting():  # SD_S01
    c, _ = _coordinator()
    assert c.state == "STARTING" and c.shutting_down() is False


def test_coordinator_walks_the_six_states_in_order():  # SD_S02
    c, _ = _coordinator()
    c.mark_running()
    assert c.shutdown("test") is True
    assert c.history == CASES["SD-S02"]["then"]["history"]


def test_shutting_down_is_true_from_quiescing():  # SD_S03
    c, _ = _coordinator()
    c.mark_running()
    seen = []
    before = c.shutting_down()
    c.on_shutdown(lambda: seen.append(c.shutting_down()))
    c.shutdown("test")
    assert (before, seen, c.shutting_down()) == (False, [True], True)


def test_a_second_shutdown_request_is_a_no_op():  # SD_S04
    c, _ = _coordinator()
    c.mark_running()
    calls = []
    c.on_shutdown(lambda: calls.append("a"))
    assert c.shutdown("first") is True
    history = list(c.history)
    assert c.shutdown("second") is False
    assert calls == ["a"] and c.history == history and c.history[-1] == "STOPPED"


def test_hooks_run_in_reverse_registration_order():  # SD_H01
    c, _ = _coordinator()
    calls = []
    for name in ("a", "b", "c"):
        c.on_shutdown(lambda n=name: calls.append(n))
    c.shutdown()
    assert calls == ["c", "b", "a"]


def test_a_removed_hook_does_not_run():  # SD_H02
    c, _ = _coordinator()
    calls = []
    ha = c.on_shutdown(lambda: calls.append("a"))
    c.on_shutdown(lambda: calls.append("b"))
    ha.remove()
    ha.remove()  # a second remove is harmless
    c.shutdown()
    assert calls == ["b"]


def test_the_same_callback_registered_twice_runs_twice():  # SD_H03
    c, _ = _coordinator()
    calls = []

    def a():
        calls.append("a")

    c.on_shutdown(a)
    c.on_shutdown(a)
    c.shutdown()
    assert calls == ["a", "a"]


def test_a_failing_hook_does_not_stop_the_next():  # SD_H04
    c, log = _coordinator()
    calls = []

    def raises():
        calls.append("raises")
        raise RuntimeError("hook exploded")

    c.on_shutdown(lambda: calls.append("a"))
    c.on_shutdown(raises)
    c.shutdown()
    assert calls == ["raises", "a"]
    assert "shutdown_resource_error" in log.text() and "hook exploded" in log.text()


def test_registering_after_shutdown_began_fails():  # SD_H05
    c, _ = _coordinator()
    calls, errors = [], []

    def late():
        try:
            c.on_shutdown(lambda: calls.append("b"))
        except RuntimeError as exc:
            errors.append(str(exc))

    c.on_shutdown(late)
    c.shutdown()
    assert calls == [] and len(errors) == 1


def test_hooks_run_before_framework_resources_close():  # SD_H06
    c, _ = _coordinator()
    calls = []
    c.register_closeable("log", lambda: calls.append("close:log"), logging=True)
    c.register_closeable("db", lambda: calls.append("close:db"))
    c.register_closeable("queue", lambda: calls.append("close:queue"))
    c.on_shutdown(lambda: calls.append("a"))
    c.on_shutdown(lambda: calls.append("b"))
    c.shutdown()
    assert calls == CASES["SD-H06"]["then"]["calls"]


def test_a_failing_closeable_does_not_skip_the_rest():  # SD_H07
    c, log = _coordinator()
    calls = []

    def broken():
        calls.append("close:broken")
        raise OSError("close failed")

    c.register_closeable("db", lambda: calls.append("close:db"))
    c.register_closeable("broken", broken)
    c.shutdown()
    assert calls == ["close:broken", "close:db"]
    assert "shutdown_resource_error resource=broken" in log.text()


def test_an_async_hook_is_awaited_before_resources_close():  # SD_H08
    c, _ = _coordinator()
    calls = []

    async def hook():
        await asyncio.sleep(0.05)
        calls.append("async")

    c.register_closeable("db", lambda: calls.append("close:db"))
    c.on_shutdown(hook)
    c.shutdown()
    assert calls == ["async", "close:db"]


# ════════════════════════════════════════════════════════════════════════════
# Process cases: a real server, a real socket, a real signal
# ════════════════════════════════════════════════════════════════════════════

def _app_source(port: int, marker: Path, db_path: Path) -> str:
    return "\n".join([
        "import pathlib, sys",
        "import tina4_python",
        f"_expected = {str(REPO_ROOT)!r}",
        "_loaded = str(pathlib.Path(tina4_python.__file__).resolve())",
        "print(f'TINA4_IMPORT={_loaded}', flush=True)",
        "if not _loaded.startswith(_expected):",
        "    sys.exit(97)",
        "import asyncio",
        "from tina4_python import get, on_shutdown",
        "from tina4_python.core.server import start",
        "from tina4_python.database import Database",
        "from tina4_python.orm import bind_database",
        f"_db = Database('sqlite:///' + {str(db_path)!r})",
        "bind_database(_db)",
        "_db.execute('CREATE TABLE IF NOT EXISTS probe (id INTEGER)')",
        "_db.execute('INSERT INTO probe (id) VALUES (7)')",
        "_db.commit()",
        f"_marker = pathlib.Path({str(marker)!r})",
        "def _hook(name):",
        "    def run():",
        "        # Read the pool BEFORE querying: a closed pool reopens lazily, so",
        "        # only the count of open connections shows Tina4 has not closed it.",
        "        state = 'open' if _db.active_count() > 0 else 'closed'",
        "        row = _db.fetch_one('SELECT id FROM probe')",
        "        with _marker.open('a') as fh:",
        "            fh.write(f\"{name}:{state}:{row['id']}\\n\")",
        "    return run",
        "on_shutdown(_hook('first'))",
        "on_shutdown(_hook('second'))",
        "@get('/ping')",
        "async def ping(request, response):",
        "    return response('pong')",
        "@get('/slow')",
        "async def slow(request, response):",
        "    await asyncio.sleep(3)",
        "    return response('SLOW-DONE')",
        "@get('/very-slow')",
        "async def very_slow(request, response):",
        "    await asyncio.sleep(10)",
        "    return response('VERY-SLOW-DONE')",
        f"start(port={port}, no_browser=True, no_reload=True)",
        "",
    ])


def _boot(tmp_path, env=None, production=False):
    marker = tmp_path / "hooks.txt"
    db_path = tmp_path / "probe.db"
    extra = {} if production else {"TINA4_DEFAULT_WEBSERVER": "true"}
    extra.update(env or {})

    def write_app(proj, port):
        (proj / "app.py").write_text(_app_source(port, marker, db_path))

    proc, port = boot_child_server(
        tmp_path, write_app, extra_env=extra, log_dir=tmp_path / "logs", new_session=True,
        unset_env=("TINA4_SHUTDOWN_TIMEOUT", "TINA4_DEBUG", "TINA4_DEFAULT_WEBSERVER"))
    return proc, port, marker


def _signal_server(proc):
    """The exact server pid gets the signal a container runtime sends (POSIX),
    or the real CTRL_BREAK_EVENT a Windows service manager sends."""
    if IS_WINDOWS:
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        os.kill(proc.pid, signal.SIGTERM)


def _begin(port, path):
    sock = socket.create_connection(("127.0.0.1", port), timeout=30)
    sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
    return sock


def _read_all(sock):
    chunks = []
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        pass
    finally:
        sock.close()
    return b"".join(chunks)


def _wait(proc, timeout):
    start = time.monotonic()
    proc.wait(timeout=timeout)
    return time.monotonic() - start


def test_sigterm_drains_the_in_flight_request_and_exits_0(tmp_path):  # SD_P01
    proc = None
    try:
        proc, port, _ = _boot(tmp_path)
        sock = _begin(port, "/slow")
        time.sleep(0.8)
        _signal_server(proc)
        reply = _read_all(sock)
        _wait(proc, 30)
        log = read_child_log(proc)
        assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"SLOW-DONE"), reply
        assert proc.returncode == 0, log
        for event in CASES["SD-P01"]["then"]["logged"]:
            assert event in log, f"{event} missing from:\n{log}"
    finally:
        kill_process_tree(proc)


def test_sigterm_runs_hooks_lifo_before_the_database_closes(tmp_path):  # SD_P02
    proc = None
    try:
        proc, _port, marker = _boot(tmp_path)
        _signal_server(proc)
        _wait(proc, 30)
        assert proc.returncode == 0, read_child_log(proc)
        # Both hooks ran, newest first, and each could still query the database.
        assert marker.read_text().splitlines() == ["second:open:7", "first:open:7"]
    finally:
        kill_process_tree(proc)


def test_a_slow_drain_cannot_starve_the_hooks(tmp_path):  # SD_R01
    case = CASES["SD-R01"]
    proc = None
    try:
        proc, port, marker = _boot(tmp_path, env=case["given"]["env"])
        sock = _begin(port, "/very-slow")
        time.sleep(0.5)
        signalled = time.monotonic()
        _signal_server(proc)
        proc.wait(timeout=30)
        elapsed = time.monotonic() - signalled
        _read_all(sock)
        log = read_child_log(proc)
        window = case["then"]["exit_after_signal_seconds"]
        assert proc.returncode == 0, log
        assert window["min"] <= elapsed <= window["max"], f"exited {elapsed:.2f}s after the signal\n{log}"
        assert marker.read_text().splitlines() == ["second:open:7", "first:open:7"], log
        for event in case["then"]["logged"]:
            assert event in log, f"{event} missing from:\n{log}"
    finally:
        kill_process_tree(proc)


def _boot_refused(tmp_path, value):
    """Boot a real server with a bad budget: it must stop before it listens."""
    port = free_port()
    proj = tmp_path / f"refused_{port}"
    (proj / "src" / "routes").mkdir(parents=True)
    (proj / "app.py").write_text(_app_source(port, tmp_path / "m.txt", tmp_path / "r.db"))
    env = {**os.environ, "PYTHONPATH": child_pythonpath(), "TINA4_OVERRIDE_CLIENT": "true",
           "TINA4_NO_BROWSER": "true", "TINA4_SUPPRESS": "true", "TINA4_NO_AI_PORT": "true",
           "TINA4_DEFAULT_WEBSERVER": "true", "PORT": str(port),
           "TINA4_SECRET": os.environ.get("TINA4_SECRET") or "x" * 40,
           "TINA4_SHUTDOWN_TIMEOUT": value}
    env.pop("TINA4_DEBUG", None)
    log_path = tmp_path / f"refused_{port}.log"
    with open(log_path, "wb") as sink:
        proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(proj), env=env,
                                stdout=sink, stderr=subprocess.STDOUT, **spawn_kwargs(True))
    accepted = False
    try:
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline:
            accepted = accepted or port_open(port, 0.2)
            time.sleep(0.05)
    finally:
        kill_process_tree(proc)
    return proc.returncode, accepted, log_path.read_text(errors="replace")


def _assert_boot_refused(tmp_path, case_id):
    case = CASES[case_id]
    code, accepted, output = _boot_refused(tmp_path, case["given"]["env"]["TINA4_SHUTDOWN_TIMEOUT"])
    assert code not in (None, 0), output
    assert accepted is False, "the port accepted a connection before the boot was refused"
    assert case["then"]["output_contains"] in output, output


def test_boot_stops_on_a_zero_timeout(tmp_path):  # SD_V10
    _assert_boot_refused(tmp_path, "SD-V10")


def test_boot_stops_on_a_negative_timeout(tmp_path):  # SD_V11
    _assert_boot_refused(tmp_path, "SD-V11")


def test_boot_stops_on_a_malformed_timeout(tmp_path):  # SD_V12
    _assert_boot_refused(tmp_path, "SD-V12")


# ── the production path: uvicorn owns the signal, Tina4 owns the cleanup ──

def test_production_lifespan_runs_the_hooks_before_the_database_closes(tmp_path):
    """Under uvicorn the ASGI lifespan runs the same LIFO hooks, with the
    database still open, inside the cleanup reserve."""
    pytest.importorskip("uvicorn", reason="[needs:uvicorn] the production path needs uvicorn installed")
    proc = None
    try:
        proc, _port, marker = _boot(tmp_path, production=True)
        _signal_server(proc)
        _wait(proc, 30)
        log = read_child_log(proc)
        assert "Production server: uvicorn" in log, log
        assert marker.read_text().splitlines() == ["second:open:7", "first:open:7"], log
        assert "shutdown_completed" in log, log
    finally:
        kill_process_tree(proc)
