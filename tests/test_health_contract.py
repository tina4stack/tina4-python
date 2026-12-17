# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Health and readiness (ADR-0046) - the Python runner for health_contract.json v3.

tests/fixtures/health_contract.json is a byte-identical copy of
tina4-documentation/plan/v3/fixtures/health_contract.json. Its data sections
(paths, path_validation, transport, readiness) drive the cases below; the case
names are the fixture's, so scripts/audit-contract-fixtures.py can find them.

No doubles. Every behavioural case boots a REAL child server and talks to it
over a REAL loopback socket. Readiness checks hit the REAL lab PostgreSQL
(TINA4_TEST_PG_URL): a slow check is a real ``pg_sleep``, an unreachable
database is a real closed port, and a hanging one is a real TCP listener that
accepts and never answers - which is exactly what a blackholed database is.
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import (_TEST_SECRET, boot_child_server, child_pythonpath, free_port,
                      kill_process_tree, send_graceful_shutdown)
from tina4_python.core import health
from tina4_python.core.health import SystemRouteError
from tina4_python.core.readiness import Readiness

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "health_contract.json").read_text(encoding="utf-8"))
PG_URL = os.environ.get("TINA4_TEST_PG_URL", "")

needs_pg = pytest.mark.skipif(not PG_URL, reason="[needs:postgres] TINA4_TEST_PG_URL is not set")

APP = r'''
import os
from tina4_python.core.router import get, post
from tina4_python.core.middleware import Middleware
from tina4_python.core.health import Readiness
from tina4_python.core.server import start

HITS = os.environ.get("TEST_HITS_FILE")


class Blocker:
    """A dependency-style global middleware: every request it sees is a 503."""

    @staticmethod
    def before_block(request, response):
        with open(HITS, "a") as sink:
            sink.write(request.path + "\n")
        return request, response("blocked by middleware", 503)


if os.environ.get("TEST_BLOCKING_MW") == "1":
    Middleware.use(Blocker)


async def late(request, response):
    return response("late")


@get("/slow")
async def slow(request, response):
    import asyncio
    await asyncio.sleep(4)
    return response("drained")


@get("/register-more")
async def register_more(request, response):
    from tina4_python.core.router import Router
    for n in range(5):
        Router.add("GET", f"/late/{n}", late)
    return response("registered")


@get("/{slug}")
async def cms(slug, request, response):
    return response("cms page " + slug)


conflict = os.environ.get("TEST_CONFLICT", "")
if conflict:
    method, path = conflict.split(":", 1)
    (get if method == "GET" else post)(path)(cms)

modes = set(filter(None, os.environ.get("TEST_READY_MODES", "").split(",")))
if "pass" in modes:
    Readiness.register("alpha", lambda: True)
if "async" in modes:
    async def epsilon():
        return True
    Readiness.register("epsilon", epsilon)
if "fail" in modes:
    Readiness.register("beta", lambda: False)
if "throw" in modes:
    def gamma():
        raise RuntimeError("db.internal.example:5432 password=hunter2")
    Readiness.register("gamma", gamma)
if "malformed" in modes:
    Readiness.register("delta", lambda: "yes")
if modes & {"pg", "pg_sleep", "two_slow", "dead_db"}:
    from tina4_python.database import Database
if "pg" in modes:
    live = Database(os.environ["TEST_PG_URL"])
if "dead_db" in modes:
    dead = Database(os.environ["TEST_DEAD_URL"], pool=1)
if "pg_sleep" in modes:
    sleeper = Database(os.environ["TEST_PG_URL"], pool=3)
    Readiness.register("slow", lambda: sleeper.fetch_one("SELECT pg_sleep(10)") is not None)
if "two_slow" in modes:
    pair = Database(os.environ["TEST_PG_URL"], pool=3)
    Readiness.register("slow_a", lambda: pair.fetch_one("SELECT pg_sleep(1.5)") is not None)
    Readiness.register("slow_b", lambda: pair.fetch_one("SELECT pg_sleep(1.5)") is not None)
if "unregister_db" in modes:
    Readiness.unregister("database")

if __name__ == "__main__":
    start(host="127.0.0.1", port=int(os.environ["PORT"]), no_browser=True, no_reload=True)
'''

PROBE_ENV = ("TINA4_HEALTH_PATH", "TINA4_READINESS_PATH", "TINA4_READINESS_TIMEOUT",
             "TINA4_RATE_LIMIT", "TINA4_DEBUG")


def _write_app(proj: Path, port: int) -> None:
    (proj / "app.py").write_text(APP, encoding="utf-8")


def _serve(tmp_path, **env):
    """Boot a real child server; env values become the child's environment."""
    env.setdefault("TINA4_DEBUG", "false")
    return boot_child_server(tmp_path, _write_app, extra_env=env, unset_env=PROBE_ENV)


def _stop(proc) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _request(port: int, method: str, path: str, headers=None, timeout: float = 15):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, headers=headers or {})
        res = conn.getresponse()
        return res.status, {k.lower(): v for k, v in res.getheaders()}, res.read().decode("utf-8", "replace")
    finally:
        conn.close()


def _boot_must_fail(tmp_path, **env) -> str:
    """Run the app and require it to REFUSE to start; return what it printed."""
    proj = tmp_path / f"fail_{free_port()}"
    (proj / "src" / "routes").mkdir(parents=True)
    _write_app(proj, 0)
    child_env = {k: v for k, v in os.environ.items() if k not in PROBE_ENV}
    child_env.update({
        "PYTHONPATH": child_pythonpath(), "TINA4_OVERRIDE_CLIENT": "true",
        "TINA4_NO_BROWSER": "true", "TINA4_NO_AI_PORT": "true", "TINA4_DEBUG": "false",
        "TINA4_SECRET": _TEST_SECRET, "PORT": str(free_port()),
    })
    child_env.update(env)
    done = subprocess.run([sys.executable, "app.py"], cwd=str(proj), env=child_env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode != 0, f"the server started although it must refuse to:\n{done.stdout}{done.stderr}"
    return done.stdout + done.stderr


@pytest.fixture
def hits(tmp_path):
    path = tmp_path / "middleware-hits.txt"
    path.write_text("", encoding="utf-8")
    return path


def test_the_runner_reads_fixture_version_3():
    assert FIXTURE["version"] == 3
    assert FIXTURE["adr"] == "ADR-0046"


# ── system-route-tier ─────────────────────────────────────────────────────


class TestSystemRouteTier:

    def test_a_blocking_global_middleware_does_not_run_on_health_or_ready(self, tmp_path, hits):
        proc, port = _serve(tmp_path, TEST_BLOCKING_MW="1", TEST_HITS_FILE=str(hits))
        try:
            # The middleware is live: an application path IS refused by it.
            assert _request(port, "GET", "/some-page")[0] == 503
            assert hits.read_text(encoding="utf-8").split() == ["/some-page"]
            for path in ("/health", "/__health", "/ready", "/__ready"):
                status, _, body = _request(port, "GET", path)
                assert status == 200, (path, body)
            assert hits.read_text(encoding="utf-8").split() == ["/some-page"], \
                "application middleware ran on a system route"
        finally:
            _stop(proc)

    @pytest.mark.parametrize("conflict", ["GET:/health", "POST:/__ready"])
    def test_an_exact_application_route_on_a_reserved_path_fails_startup(self, tmp_path, conflict):
        output = _boot_must_fail(tmp_path, TEST_CONFLICT=conflict)
        assert conflict.split(":", 1)[1] in output
        assert "reserved" in output

    def test_a_parameterised_catch_all_does_not_shadow_health(self, tmp_path):
        proc, port = _serve(tmp_path)
        try:
            assert _request(port, "GET", "/about")[2] == "cms page about"
            for path in ("/health", "/__health"):
                status, headers, body = _request(port, "GET", path)
                assert status == 200
                assert json.loads(body)["status"] == "ok", body
            assert json.loads(_request(port, "GET", "/ready")[2])["checks"] == {}
        finally:
            _stop(proc)


# ── strict-path-validation ────────────────────────────────────────────────


class TestStrictPathValidation:

    @pytest.mark.parametrize("value", FIXTURE["path_validation"]["invalid"])
    @pytest.mark.parametrize("variable", ["TINA4_HEALTH_PATH", "TINA4_READINESS_PATH"])
    def test_every_invalid_path_in_the_fixture_is_refused(self, variable, value):
        with pytest.raises(SystemRouteError, match=variable):
            health.resolve_paths({variable: value})

    @pytest.mark.parametrize("value", FIXTURE["path_validation"]["valid"])
    def test_every_valid_path_in_the_fixture_is_accepted(self, value):
        assert health.resolve_paths({"TINA4_HEALTH_PATH": value}).health == value
        if value != "/__health":
            assert health.resolve_paths({"TINA4_READINESS_PATH": value}).ready == value

    @pytest.mark.parametrize("env", FIXTURE["path_validation"]["collisions"])
    def test_a_colliding_readiness_path_is_refused(self, env):
        with pytest.raises(SystemRouteError):
            health.resolve_paths(env)

    @pytest.mark.parametrize("env", FIXTURE["path_validation"]["allowed_overlaps"])
    def test_an_alias_named_as_its_own_primary_is_allowed(self, env):
        health.resolve_paths(env)

    def test_an_invalid_health_path_fails_startup(self, tmp_path):
        output = _boot_must_fail(tmp_path, TINA4_HEALTH_PATH="/health/")
        assert "TINA4_HEALTH_PATH" in output

    def test_a_dotenv_health_path_is_honoured(self, tmp_path):
        def write(proj, port):
            _write_app(proj, port)
            (proj / ".env").write_text("TINA4_HEALTH_PATH=/from-dotenv\n", encoding="utf-8")

        proc, port = boot_child_server(tmp_path, write, unset_env=PROBE_ENV,
                                       extra_env={"TINA4_DEBUG": "false"})
        try:
            status, _, body = _request(port, "GET", "/from-dotenv")
            assert status == 200 and json.loads(body)["status"] == "ok", body
            # The default primary path is no longer a system path: the app's
            # catch-all answers it. The /health alias survives.
            assert _request(port, "GET", "/__health")[2] == "cms page __health"
            assert json.loads(_request(port, "GET", "/health")[2])["status"] == "ok"
        finally:
            _stop(proc)


# ── transport-headers-and-methods ─────────────────────────────────────────


@pytest.fixture
def plain_server(tmp_path, hits):
    proc, port = _serve(tmp_path, TEST_BLOCKING_MW="1", TEST_HITS_FILE=str(hits))
    try:
        yield port
    finally:
        _stop(proc)


SYSTEM_PATHS = ("/health", "/__health", "/ready", "/__ready")


class TestTransport:

    def test_get_and_head_carry_no_store_and_no_validators(self, plain_server):
        transport = FIXTURE["transport"]
        for path in SYSTEM_PATHS:
            for method in transport["success_methods"]:
                # An If-None-Match a cache might send must never turn into a 304.
                status, headers, _ = _request(plain_server, method, path, {"If-None-Match": "*"})
                assert status == 200, (method, path)
                for name, value in transport["required_headers"].items():
                    assert headers.get(name.lower()) == value, (method, path, headers)
                for name in transport["forbidden_headers"]:
                    assert name.lower() not in headers, (method, path, headers)
                assert headers["content-type"].startswith(transport["content_type"])

    def test_head_has_no_body(self, plain_server):
        for path in SYSTEM_PATHS:
            get_status, get_headers, get_body = _request(plain_server, "GET", path)
            status, headers, body = _request(plain_server, "HEAD", path)
            assert status == get_status
            assert body == ""
            assert headers["content-type"] == get_headers["content-type"]

    def test_options_answers_204_with_allow(self, plain_server):
        expected = FIXTURE["transport"]["options"]
        for path in SYSTEM_PATHS:
            status, headers, body = _request(plain_server, "OPTIONS", path)
            assert status == expected["status"], path
            assert headers["allow"] == expected["allow"]

    def test_other_methods_answer_405_with_allow(self, plain_server, hits):
        transport = FIXTURE["transport"]
        for path in SYSTEM_PATHS:
            for method in transport["refused_methods"]:
                status, headers, _ = _request(plain_server, method, path)
                assert status == transport["refused_status"], (method, path)
                assert headers["allow"] == transport["options"]["allow"]
        assert hits.read_text(encoding="utf-8") == "", "a refused method fell through to the application"


# ── monotonic-uptime ──────────────────────────────────────────────────────


class TestUptime:

    def test_uptime_never_decreases_across_requests(self, tmp_path):
        proc, port = _serve(tmp_path)
        try:
            seen = []
            for path in ("/health", "/__ready", "/__health", "/ready") * 3:
                body = json.loads(_request(port, "GET", path)[2])
                assert body["uptime"] >= 0 and round(body["uptime"], 2) == body["uptime"]
                seen.append(body["uptime"])
            time.sleep(1.1)
            seen.append(json.loads(_request(port, "GET", "/health")[2])["uptime"])
            assert seen == sorted(seen), seen
            assert seen[-1] - seen[0] >= 1.0, f"uptime did not advance with real time: {seen}"
        finally:
            _stop(proc)

    def test_registering_routes_does_not_reset_uptime(self, tmp_path):
        proc, port = _serve(tmp_path)
        try:
            time.sleep(1.2)
            before = json.loads(_request(port, "GET", "/health")[2])["uptime"]
            # Registered BEFORE the catch-all, so this really adds routes.
            assert _request(port, "GET", "/register-more")[2] == "registered"
            assert _request(port, "GET", "/late/3")[2] == "late"
            after = json.loads(_request(port, "GET", "/health")[2])["uptime"]
            assert before >= 1.0
            assert after >= before, (before, after)
        finally:
            _stop(proc)


# ── readiness-endpoint ────────────────────────────────────────────────────


def _ready(port, path="/__ready"):
    status, headers, body = _request(port, "GET", path)
    return status, json.loads(body), body


class TestReadinessEndpoint:

    def test_no_checks_is_ready_with_an_empty_checks_object(self, tmp_path):
        proc, port = _serve(tmp_path)
        try:
            status, body, _ = _ready(port)
            assert status == 200
            assert list(body) == FIXTURE["readiness_body"]["keys"]
            assert body["status"] == "ok" and body["checks"] == {}
            assert body["framework"] == FIXTURE["body"]["framework"]["python"]
        finally:
            _stop(proc)

    def test_a_passing_check_is_ready(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="pass,async")
        try:
            status, body, _ = _ready(port)
            assert status == 200, body
            assert body["status"] == "ok"
            assert {n: c["status"] for n, c in body["checks"].items()} == {"alpha": "ok", "epsilon": "ok"}
        finally:
            _stop(proc)

    @pytest.mark.parametrize("mode,name", [("fail", "beta")])
    def test_a_failing_check_is_not_ready(self, tmp_path, mode, name):
        proc, port = _serve(tmp_path, TEST_READY_MODES=f"pass,{mode}")
        try:
            status, body, _ = _ready(port)
            assert status == 503 and body["status"] == "error"
            assert body["checks"][name]["status"] == "error"
            assert body["checks"]["alpha"]["status"] == "ok"
        finally:
            _stop(proc)

    def test_a_throwing_check_is_not_ready(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="throw")
        try:
            status, body, raw = _ready(port)
            assert status == 503 and body["checks"]["gamma"]["status"] == "error"
        finally:
            _stop(proc)

    def test_a_malformed_result_is_not_ready(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="malformed")
        try:
            status, body, _ = _ready(port)
            assert status == 503 and body["checks"]["delta"]["status"] == "error"
        finally:
            _stop(proc)

    def test_the_readiness_body_is_exact_sorted_and_redacted(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="throw,malformed,fail,pass")
        try:
            status, body, raw = _ready(port)
            assert status == 503
            assert list(body) == FIXTURE["readiness_body"]["keys"]
            assert list(body["checks"]) == ["alpha", "beta", "delta", "gamma"], raw
            for name, check in body["checks"].items():
                assert list(check) == FIXTURE["readiness_body"]["check_keys"], name
                assert check["status"] in FIXTURE["readiness_body"]["check_status_values"]
                assert isinstance(check["latency_ms"], int) and check["latency_ms"] >= 0
            for secret in ("hunter2", "db.internal", "RuntimeError", "Traceback"):
                assert secret not in raw, f"readiness leaked {secret!r}: {raw}"
        finally:
            _stop(proc)

    def test_a_failed_readiness_leaves_liveness_at_200(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="fail,throw")
        try:
            assert _ready(port)[0] == 503
            for path in ("/health", "/__health"):
                status, _, body = _request(port, "GET", path)
                assert status == 200 and json.loads(body)["status"] == "ok"
        finally:
            _stop(proc)

    def test_the_custom_readiness_path_and_ready_alias_both_answer(self, tmp_path):
        proc, port = _serve(tmp_path, TINA4_READINESS_PATH="/ops/ready", TEST_READY_MODES="fail")
        try:
            for path in ("/ops/ready", "/ready"):
                status, body, _ = _ready(port, path)
                assert status == 503 and body["checks"]["beta"]["status"] == "error", path
            assert _request(port, "GET", "/__ready")[2] == "cms page __ready"
        finally:
            _stop(proc)

    def test_the_debug_readiness_body_also_carries_the_version(self, tmp_path):
        from tina4_python import __version__
        proc, port = _serve(tmp_path, TINA4_DEBUG="true")
        try:
            status, body, _ = _ready(port)
            assert status == 200
            assert list(body) == FIXTURE["readiness_body"]["debug_keys"]
            assert body["version"] == __version__
        finally:
            _stop(proc)


# ── readiness-during-shutdown ─────────────────────────────────────────────


class TestReadinessDuringShutdown:

    def test_readiness_is_not_ready_while_shutdown_drains(self, tmp_path):
        """ADR-0047 x ADR-0046: the moment a graceful shutdown starts, readiness
        answers 503 while an in-flight request still drains; liveness stays 200.

        The listener closes at QUIESCING, so the probe rides a keep-alive
        connection opened before the signal - exactly how a load balancer's
        pooled health-check connection sees a draining instance."""
        proc, port = boot_child_server(
            tmp_path, _write_app, unset_env=PROBE_ENV, new_session=True,
            extra_env={"TINA4_DEBUG": "false", "TINA4_SHUTDOWN_TIMEOUT": "20",
                       "TEST_READY_MODES": "pass", "TINA4_DEFAULT_WEBSERVER": "TRUE"})
        try:
            probe = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            probe.request("GET", "/__ready")
            first = probe.getresponse()
            assert first.status == 200, first.read()
            first.read()

            slow = {}

            def in_flight():
                slow["answer"] = _request(port, "GET", "/slow", timeout=30)

            worker = threading.Thread(target=in_flight)
            worker.start()
            time.sleep(0.8)  # the slow request is now in flight
            send_graceful_shutdown(proc)
            time.sleep(0.8)  # the signal has been handled; the request still drains
            assert worker.is_alive(), "the slow request finished before the probe could see the drain"

            probe.request("GET", "/__ready")
            during = probe.getresponse()
            body = json.loads(during.read())
            assert during.status == 503, body
            assert body["status"] == "error" and body["checks"] == {}, body
            assert list(body) == FIXTURE["readiness_body"]["keys"]

            probe.request("GET", "/health")
            live = probe.getresponse()
            assert live.status == 200, "a draining process is still alive"
            live.read()
            probe.close()

            worker.join(timeout=30)
            assert slow["answer"][0] == 200 and slow["answer"][2] == "drained", slow
            assert proc.wait(timeout=30) == 0
        finally:
            kill_process_tree(proc)


# ── readiness-registry (the registry itself; no I/O to double) ────────────


@pytest.fixture
def clean_registry():
    Readiness._reset()
    yield Readiness
    Readiness._reset()


class TestReadinessRegistry:

    def test_a_duplicate_name_fails_registration(self, clean_registry):
        clean_registry.register("database", lambda: True)
        with pytest.raises(ValueError, match="already registered"):
            clean_registry.register("database", lambda: False)

    def test_an_invalid_name_fails_registration(self, clean_registry):
        for name in FIXTURE["readiness"]["invalid_names"]:
            with pytest.raises(ValueError):
                clean_registry.register(name, lambda: True)
        for name in FIXTURE["readiness"]["valid_names"]:
            clean_registry.register(name, lambda: True)
        assert [c["name"] for c in clean_registry.list()] == sorted(FIXTURE["readiness"]["valid_names"])

    def test_unregister_downgrades_a_check(self, clean_registry, tmp_path):
        clean_registry._register_framework("database", lambda: True)
        assert clean_registry.unregister("database") is True
        clean_registry._register_framework("database", lambda: True)
        assert clean_registry.list() == [], "a downgraded framework check came back"

    def test_clearing_application_checks_keeps_framework_checks(self, clean_registry):
        clean_registry._register_framework("database", lambda: True)
        clean_registry.register("payments", lambda: True)
        clean_registry.clear_application_checks()
        assert clean_registry.list() == [{"name": "database", "owner": "framework"}]

    @needs_pg
    def test_an_unregistered_dead_database_no_longer_withdraws_traffic(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="dead_db,unregister_db",
                            TEST_DEAD_URL=f"postgresql://127.0.0.1:{free_port()}/gone")
        try:
            status, body, _ = _ready(port)
            assert status == 200 and body["checks"] == {}, body
        finally:
            _stop(proc)


# ── readiness-deadline ────────────────────────────────────────────────────


class TestReadinessDeadline:

    @needs_pg
    def test_a_hanging_check_is_bounded_by_the_readiness_timeout(self, tmp_path):
        """A real pg_sleep(10) against a 1.5s deadline answers at the deadline."""
        proc, port = _serve(tmp_path, TEST_READY_MODES="pg_sleep", TEST_PG_URL=PG_URL,
                            TINA4_READINESS_TIMEOUT="1.5")
        try:
            started = time.monotonic()
            status, body, _ = _ready(port)
            elapsed = time.monotonic() - started
            assert status == 503 and body["checks"]["slow"]["status"] == "error", body
            assert 1.4 <= elapsed < 3.5, f"readiness took {elapsed:.2f}s against a 1.5s deadline"
            assert body["checks"]["slow"]["latency_ms"] >= 1400
            # A second probe while the first sleep is still running is bounded too.
            started = time.monotonic()
            assert _ready(port)[0] == 503
            assert time.monotonic() - started < 3.5
        finally:
            _stop(proc)

    @pytest.mark.parametrize("value", FIXTURE["readiness"]["timeout_invalid"])
    def test_every_invalid_timeout_in_the_fixture_is_refused(self, value):
        with pytest.raises(SystemRouteError, match="TINA4_READINESS_TIMEOUT"):
            health.resolve_timeout({"TINA4_READINESS_TIMEOUT": value})

    @pytest.mark.parametrize("value", FIXTURE["readiness"]["timeout_valid"])
    def test_every_valid_timeout_in_the_fixture_is_accepted(self, value):
        assert health.resolve_timeout({"TINA4_READINESS_TIMEOUT": value}) == float(value)

    def test_the_default_timeout_is_the_fixture_default(self):
        assert health.resolve_timeout({}) == FIXTURE["readiness"]["timeout_default_seconds"]

    def test_an_invalid_readiness_timeout_fails_startup(self, tmp_path):
        output = _boot_must_fail(tmp_path, TINA4_READINESS_TIMEOUT="abc")
        assert "TINA4_READINESS_TIMEOUT" in output


# ── readiness-concurrency ─────────────────────────────────────────────────


class TestReadinessConcurrency:

    @needs_pg
    def test_two_slow_checks_run_concurrently(self, tmp_path):
        """Two real pg_sleep(1.5) checks finish in ~1.5s, not the 3s a serial run takes."""
        proc, port = _serve(tmp_path, TEST_READY_MODES="two_slow", TEST_PG_URL=PG_URL,
                            TINA4_READINESS_TIMEOUT="5")
        try:
            started = time.monotonic()
            status, body, _ = _ready(port)
            elapsed = time.monotonic() - started
            assert status == 200, body
            assert body["checks"]["slow_a"]["status"] == body["checks"]["slow_b"]["status"] == "ok"
            assert elapsed < 2.6, f"two 1.5s checks took {elapsed:.2f}s: they ran one after the other"
        finally:
            _stop(proc)


# ── readiness-database ────────────────────────────────────────────────────


class _Blackhole:
    """A REAL TCP listener that accepts and never answers - a blackholed server."""

    def __enter__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        return self

    def __exit__(self, *exc):
        self.sock.close()


class TestReadinessDatabase:

    def test_an_open_database_registers_a_database_check(self, clean_registry, tmp_path):
        from tina4_python.database import Database
        db = Database(f"sqlite:///{(tmp_path / 'ready.db').as_posix()}")
        try:
            assert {"name": "database", "owner": "framework"} in clean_registry.list()
        finally:
            db.close()

    @needs_pg
    def test_a_reachable_database_is_ready(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="pg", TEST_PG_URL=PG_URL)
        try:
            status, body, _ = _ready(port)
            assert status == 200, body
            assert body["checks"] == {"database": {"status": "ok", "latency_ms": body["checks"]["database"]["latency_ms"]}}
        finally:
            _stop(proc)

    @needs_pg
    def test_an_unreachable_database_is_not_ready(self, tmp_path):
        proc, port = _serve(tmp_path, TEST_READY_MODES="dead_db",
                            TEST_DEAD_URL=f"postgresql://127.0.0.1:{free_port()}/gone")
        try:
            status, body, raw = _ready(port)
            assert status == 503 and body["checks"]["database"]["status"] == "error", body
            assert "127.0.0.1" not in raw and "gone" not in raw
            # Liveness is not readiness: a dead database never restarts the pod.
            assert _request(port, "GET", "/health")[0] == 200
        finally:
            _stop(proc)

    @needs_pg
    def test_a_blackholed_database_probe_is_bounded(self, tmp_path):
        with _Blackhole() as hole:
            proc, port = _serve(tmp_path, TEST_READY_MODES="dead_db", TINA4_READINESS_TIMEOUT="1.5",
                                TEST_DEAD_URL=f"postgresql://127.0.0.1:{hole.port}/hangs")
            try:
                started = time.monotonic()
                status, body, _ = _ready(port)
                elapsed = time.monotonic() - started
                assert status == 503 and body["checks"]["database"]["status"] == "error", body
                assert elapsed < 3.5, f"a blackholed database held readiness for {elapsed:.2f}s"
                assert _request(port, "GET", "/health", timeout=5)[0] == 200
            finally:
                _stop(proc)


# ── readiness-rate-limit ──────────────────────────────────────────────────


REDIS_URL = os.environ.get("TINA4_TEST_REDIS_URL", "")


@pytest.mark.skipif(not REDIS_URL, reason="[needs:redis] TINA4_TEST_REDIS_URL is not set")
def test_a_degraded_rate_limit_provider_is_not_ready(tmp_path):
    """ADR-0046 decision D x ADR-0049: a shared rate-limit provider is an activated
    dependency. While it is unreachable the limiter fails open and reports
    degraded, and readiness withdraws the instance. The outage is REAL: the lab
    Redis sits behind a TCP relay, and the relay is cut. The check reads the flag
    only, so the probe answers at once, with no network call of its own."""
    import uuid
    from test_rate_limit_contract import Relay

    rest = REDIS_URL[REDIS_URL.index("://") + 3:]
    host, port = rest.split("/")[0].rsplit(":", 1)
    db = rest.partition("/")[2] or "0"
    relay = Relay(host, int(port))
    proc = None
    try:
        proc, app_port = _serve(tmp_path, TINA4_RATE_LIMIT="1000", TINA4_RATE_WINDOW="60",
                                TINA4_RATE_LIMIT_URL=f"redis://127.0.0.1:{relay.port}/{db}"
                                                     f"?prefix=t46-{uuid.uuid4().hex[:8]}")
        status, body, _ = _ready(app_port)
        assert status == 200 and body["checks"]["rate_limit"]["status"] == "ok", body
        assert _request(app_port, "GET", "/a-page")[0] == 200

        relay.close()
        time.sleep(0.2)
        assert _request(app_port, "GET", "/a-page")[0] == 200, "the limiter fails open"
        started = time.monotonic()
        status, body, raw = _ready(app_port)
        assert status == 503 and body["checks"]["rate_limit"]["status"] == "error", body
        assert time.monotonic() - started < 1.0, "the rate_limit check made a network call"
        assert str(relay.port) not in raw
        assert _request(app_port, "GET", "/health")[0] == 200
    finally:
        relay.close()
        if proc is not None:
            _stop(proc)


# ── dockerfile-healthcheck ────────────────────────────────────────────────


SHIPPED_DOCKERFILES = sorted(
    [ROOT / "Dockerfile", ROOT / "example" / "Dockerfile"]
    + list((ROOT / "docker").glob("*/Dockerfile"))
    + list((ROOT / "tina4_python" / "templates" / "docker").glob("*/Dockerfile"))
)


@pytest.mark.parametrize("dockerfile", SHIPPED_DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_shipped_dockerfile_has_one_healthcheck_on_health(dockerfile):
    """Built and watched to reach healthy on Docker before this was claimed
    (see the PR); this case keeps every shipped Dockerfile on the contract."""
    # Instructions, with backslash continuations joined into one logical line.
    lines = [line.strip() for line in
             dockerfile.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()]
    checks = [line for line in lines if line.upper().startswith("HEALTHCHECK")]
    assert len(checks) == 1, f"{dockerfile}: {len(checks)} HEALTHCHECK instructions"
    check = checks[0]
    assert "/health" in check and "/__health" not in check
    assert "curl" not in check and "wget" not in check, "the runtime-native probe needs no extra tool"
    for option in ("--interval=30s", "--timeout=3s", "--start-period=10s", "--retries=3"):
        assert option in check
