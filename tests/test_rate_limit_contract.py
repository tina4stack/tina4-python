# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ADR-0049 rate limiting, against tests/fixtures/rate_limit_contract.json.

The fixture bytes are the same in tina4-php, tina4-ruby and tina4-nodejs. Its
vectors replay through the REAL policy parser, identity resolver and memory
store; the bucket vectors hand the store their recorded clock readings as
arguments (time is an input to the algorithm, not a stand-in for anything).

Everything else is real: child servers started with run() over TCP, the lab's
Redis and Valkey for the shared provider, and a real TCP relay in front of
Redis that the outage test closes and reopens. No doubles.
"""
import http.client
import json
import os
import pathlib
import socket
import subprocess
import sys
import textwrap
import threading
import time
import uuid

import pytest

from tina4_python.core import rate_limiter as rl
from tina4_python.core.rate_limit_redis import REDIS_SCRIPT
from tina4_python.core.request import TrustedProxyConfigError, _extract_ip, parse_trusted_proxies

FIXTURE = json.loads((pathlib.Path(__file__).parent / "fixtures" / "rate_limit_contract.json").read_text(encoding="utf-8"))
VECTORS = FIXTURE["vectors"]
DENIED = VECTORS["wire"]["denied"]
SECRET = "hunter2-rate-limit-secret"

ROUTES = textwrap.dedent('''
    from tina4_python.core.router import get, post, noauth, secured
    from tina4_python.core.rate_limiter import is_degraded


    @get("/rl/page")
    async def page(request, response):
        return response({"ok": True})


    @noauth()
    @post("/rl/page")
    async def page_post(request, response):
        return response({"ok": True})


    @secured()
    @post("/rl/secured")
    async def secured_post(request, response):
        return response({"ok": True})


    @get("/rl/spoof")
    async def spoof(request, response):
        response.header("X-RateLimit-Limit", "999")
        response.header("X-RateLimit-Remaining", "999")
        response.header("X-RateLimit-Reset", "1")
        return response({"ok": True})


    @get("/rl/degraded")
    async def degraded(request, response):
        return response({"degraded": is_degraded()})
''')

SERVE = textwrap.dedent('''
    import os
    from tina4_python.core.server import run

    run(host="127.0.0.1", port=int(os.environ["RL_PORT"]), no_browser=True)
''')


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _child_env(project: pathlib.Path, port: int, extra: dict) -> dict:
    env = {
        **os.environ,
        "RL_PORT": str(port),
        "TINA4_DEBUG": "false",
        "TINA4_OVERRIDE_CLIENT": "true",
        "TINA4_DEFAULT_WEBSERVER": "true",
        "TINA4_SUPPRESS": "true",
        "TINA4_NO_BROWSER": "true",
        "TINA4_AUTO_MIGRATE": "false",
        "TINA4_SECRET": "rate-limit-contract-secret-0123456789abcdef",
        "TINA4_SESSION_BACKEND": "file",
        "TINA4_SESSION_PATH": str(project / "sessions"),
    }
    for name in ("TINA4_RATE_LIMIT", "TINA4_RATE_WINDOW", "TINA4_RATE_LIMIT_URL", "TINA4_TRUSTED_PROXIES",
                 "TINA4_CORS_ORIGINS", "WEB_CONCURRENCY", "TINA4_HEALTH_PATH", "TINA4_READINESS_PATH"):
        env.pop(name, None)
    env.update(extra)
    return env


class Server:
    def __init__(self, tmp_path_factory, extra: dict):
        self.project = tmp_path_factory.mktemp("rl49")
        (self.project / "src" / "routes").mkdir(parents=True)
        (self.project / "src" / "routes" / "rl.py").write_text(ROUTES)
        (self.project / "serve.py").write_text(SERVE)
        self.port = _free_port()
        self.log = self.project / "server-output.log"
        with open(self.log, "wb") as output:
            self.process = subprocess.Popen([sys.executable, "serve.py"], cwd=str(self.project),
                                            env=_child_env(self.project, self.port, extra),
                                            stdout=output, stderr=subprocess.STDOUT)
        deadline = time.time() + 30
        while time.time() < deadline and self.process.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        self.stop()
        pytest.fail(f"child server never became ready (exit={self.process.poll()}):\n"
                    + self.log.read_text(errors="replace"))

    def request(self, method: str, path: str, headers: dict | None = None, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            reply = conn.getresponse()
            return reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read()
        finally:
            conn.close()

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)


@pytest.fixture
def start(tmp_path_factory):
    servers = []

    def _start(**extra):
        server = Server(tmp_path_factory, {k: str(v) for k, v in extra.items()})
        servers.append(server)
        return server

    yield _start
    for server in servers:
        server.stop()


def _boot_fails(tmp_path, extra: dict) -> str:
    """Start a real server that must exit before it ever accepts a connection."""
    (tmp_path / "src" / "routes").mkdir(parents=True, exist_ok=True)
    (tmp_path / "serve.py").write_text(SERVE)
    port = _free_port()
    result = subprocess.run([sys.executable, "serve.py"], cwd=str(tmp_path),
                            env=_child_env(tmp_path, port, extra),
                            capture_output=True, text=True, timeout=120)
    assert result.returncode != 0, f"the server started with {extra}:\n{result.stdout}{result.stderr}"
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    return result.stdout + result.stderr


def _ip(n: int) -> str:
    return f"198.51.100.{n}"


def _lab(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        pytest.fail(f"{name} is not set: point it at the lab (tina4-documentation lab/lab-env.sh python)")
    return value


def _url_for(lab_url: str, scheme: str = "redis", prefix: str | None = None) -> str:
    url = scheme + lab_url[lab_url.index("://"):]
    return f"{url}?prefix={prefix}" if prefix else url


def _rate_headers(headers: dict) -> dict:
    return {k: v for k, v in headers.items() if k.startswith("x-ratelimit-")}


# ── off-by-default ──────────────────────────────────────────────────────


def test_the_limiter_is_off_by_default(start):
    server = start()
    for _ in range(30):
        status, headers, _ = server.request("GET", "/rl/page")
        assert status == 200
        assert _rate_headers(headers) == {}, headers


def test_an_off_value_keeps_the_limiter_off(start):
    server = start(TINA4_RATE_LIMIT="off", TINA4_RATE_WINDOW="1")
    for _ in range(10):
        status, headers, _ = server.request("GET", "/rl/page")
        assert status == 200 and _rate_headers(headers) == {}


# ── policy-vectors ──────────────────────────────────────────────────────


def test_config_vectors_resolve():
    for case in VECTORS["config"]:
        if "error_names" in case:
            with pytest.raises(rl.RateLimitConfigError) as caught:
                rl.parse_policy(case["env"])
            assert case["error_names"] in str(caught.value), (case, str(caught.value))
            continue
        policy = rl.parse_policy(case["env"])
        expect = case["expect"]
        got = {"enabled": policy.enabled, "limit": policy.limit, "window": policy.window, "url": policy.url}
        assert got == expect, case
        assert type(policy.limit) is int


def test_true_turns_the_limiter_on_at_240_per_60_seconds(start):
    server = start(TINA4_RATE_LIMIT="true")
    status, headers, _ = server.request("GET", "/rl/page")
    assert status == 200
    assert headers["x-ratelimit-limit"] == "240"
    assert headers["x-ratelimit-remaining"] == "239"
    assert 0 <= int(headers["x-ratelimit-reset"]) - int(time.time()) <= 2


# ── invalid-config-fails-startup ────────────────────────────────────────


def test_a_real_server_refuses_to_boot_on_an_invalid_limit(tmp_path):
    output = _boot_fails(tmp_path / "limit", {"TINA4_RATE_LIMIT": "banana"})
    assert "TINA4_RATE_LIMIT" in output
    output = _boot_fails(tmp_path / "window", {"TINA4_RATE_WINDOW": "oops"})
    assert "TINA4_RATE_WINDOW" in output
    output = _boot_fails(tmp_path / "url", {"TINA4_RATE_LIMIT_URL": "memcached://127.0.0.1:11211"})
    assert "TINA4_RATE_LIMIT_URL" in output


def test_a_malformed_trusted_proxy_entry_stops_the_server(tmp_path):
    output = _boot_fails(tmp_path, {"TINA4_TRUSTED_PROXIES": "10.0.0.1,,10.0.0.2"})
    assert "TINA4_TRUSTED_PROXIES" in output


# ── trusted-proxy-vectors ───────────────────────────────────────────────


def test_trusted_proxy_vectors_resolve():
    for case in VECTORS["trusted_proxies"]:
        if "error_names" in case:
            with pytest.raises(TrustedProxyConfigError) as caught:
                parse_trusted_proxies(case["raw"])
            assert case["error_names"] in str(caught.value), case
            with pytest.raises(rl.RateLimitConfigError):
                rl.parse_policy({"TINA4_TRUSTED_PROXIES": case["raw"]})
            continue
        assert [str(n) for n in parse_trusted_proxies(case["raw"])] == case["expect"], case


# ── client-identity-vectors ─────────────────────────────────────────────


def test_client_identity_vectors_resolve(monkeypatch):
    for case in VECTORS["identity"]:
        monkeypatch.setenv("TINA4_TRUSTED_PROXIES", case["trusted"])
        ip = _extract_ip({}, case["headers"], case["peer"])
        key = f"ip:{ip}" if ip else rl.UNKNOWN_KEY
        assert key == case["key"], case


def test_a_malformed_forwarded_chain_cannot_choose_a_bucket(start):
    server = start(TINA4_RATE_LIMIT="2", TINA4_TRUSTED_PROXIES="127.0.0.1")
    chains = ["198.51.100.2,not-an-ip", "198.51.100.3:443", "[2001:db8::9]"]
    statuses = [server.request("GET", "/rl/page", {"X-Forwarded-For": chain})[0] for chain in chains]
    # Three different malformed chains, one bucket: the socket peer's.
    assert statuses == [200, 200, 429]
    # A valid chain from the same proxy is a different client with its own bucket.
    assert server.request("GET", "/rl/page", {"X-Forwarded-For": "198.51.100.2"})[0] == 200


# ── token-bucket-vectors ────────────────────────────────────────────────


def test_token_bucket_vectors_replay():
    for sequence in VECTORS["bucket"]:
        store = rl.MemoryStore()
        for event in sequence["events"]:
            decision = store.consume(event["key"], sequence["limit"], sequence["window"],
                                     event["mono"], event["epoch"])
            got = {"allowed": decision.allowed, "remaining": decision.remaining,
                   "reset": decision.reset, "retry_after": decision.retry_after}
            assert got == event["expect"], (sequence["name"], event)
            assert decision.limit == sequence["limit"]


def test_a_rejected_attempt_consumes_no_token(start):
    server = start(TINA4_RATE_LIMIT="1", TINA4_RATE_WINDOW="1")
    assert server.request("GET", "/rl/page")[0] == 200
    # Timed from the answer, not the send: the token was taken before it, so a
    # slow (loaded) server cannot make the wait look too short.
    first = time.monotonic()
    refused = 0
    while time.monotonic() - first < 0.6:
        status = server.request("GET", "/rl/page")[0]
        assert status == 429
        refused += 1
    assert refused >= 3
    time.sleep(max(0.0, first + 1.15 - time.monotonic()))
    # One token a second: the refusals took nothing, so the next one is here.
    assert server.request("GET", "/rl/page")[0] == 200


# ── probes-and-preflight-bypass ─────────────────────────────────────────


def test_classification_vectors_over_a_real_server(start):
    server = start(TINA4_RATE_LIMIT="50", TINA4_TRUSTED_PROXIES="127.0.0.1",
                   TINA4_CORS_ORIGINS="https://app.example")
    for n, case in enumerate(VECTORS["classification"], start=10):
        client = {"X-Forwarded-For": _ip(n)}
        status, headers, _ = server.request(case["method"], case["path"], {**case["headers"], **client})
        assert status != 429, case
        if not case["counts"]:
            assert _rate_headers(headers) == {}, case
        _, after, _ = server.request("GET", "/rl/page", client)
        expected_remaining = 50 - (2 if case["counts"] else 1)
        assert after["x-ratelimit-remaining"] == str(expected_remaining), (case, after)


def test_health_and_readiness_never_count(start):
    server = start(TINA4_RATE_LIMIT="2")
    assert [server.request("GET", "/rl/page")[0] for _ in range(3)] == [200, 200, 429]
    for path in ("/__health", "/health", "/__ready", "/ready"):
        for _ in range(3):
            status, headers, _ = server.request("GET", path)
            assert status != 429, path
            assert _rate_headers(headers) == {}, path
    assert server.request("GET", "/__health")[0] == 200


# ── wire-429 ────────────────────────────────────────────────────────────


def test_the_429_has_exact_bytes_and_headers(start):
    server = start(TINA4_RATE_LIMIT="3")
    for _ in range(3):
        assert server.request("GET", "/rl/page")[0] == 200
    before = time.time()
    status, headers, body = server.request("GET", "/rl/page")
    assert status == DENIED["status"]
    assert headers["content-type"].split(";")[0].strip() == DENIED["content_type_media"]
    assert headers["cache-control"] == "no-store"
    retry = headers["retry-after"]
    assert retry.isdigit() and 1 <= int(retry) <= 20
    assert body == DENIED["body_template"].replace("<retry_after>", retry).encode()
    assert headers["x-ratelimit-limit"] == "3"
    assert headers["x-ratelimit-remaining"] == "0"
    reset = int(headers["x-ratelimit-reset"])
    assert before + 55 <= reset <= before + 62, "X-RateLimit-Reset is the absolute epoch the bucket is full"
    example = DENIED["example"]
    decision = rl.RateLimitDecision(False, example["limit"], 0, example["reset"], example["retry_after"])
    assert rl.denied_body(decision) == example["body"].encode()


def _raw_head(server, path: str) -> tuple[bytes, bytes]:
    """HEAD over a raw socket, read to EOF: http.client never reads a HEAD body,
    so it cannot see one the server wrongly sends."""
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as sock:
        sock.sendall(f"HEAD {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def test_a_head_429_has_no_body(start):
    server = start(TINA4_RATE_LIMIT="1")
    assert server.request("HEAD", "/rl/page")[0] == 200
    head, rest = _raw_head(server, "/rl/page")
    lines = head.decode().split("\r\n")
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
    assert lines[0].split(" ")[1] == "429"
    assert rest == b"", f"a HEAD 429 carried a body: {rest[:80]!r}"
    assert headers["retry-after"].isdigit() and headers["cache-control"] == "no-store"
    assert headers["x-ratelimit-remaining"] == "0"


def test_the_429_carries_cors_for_an_allowed_origin(start):
    server = start(TINA4_RATE_LIMIT="1", TINA4_CORS_ORIGINS="https://app.example")
    origin = {"Origin": "https://app.example"}
    assert server.request("GET", "/rl/page", origin)[0] == 200
    status, headers, _ = server.request("GET", "/rl/page", origin)
    assert status == 429
    assert headers.get("access-control-allow-origin") == "https://app.example"


# ── allowed-headers-framework-owned ─────────────────────────────────────


def test_allowed_responses_carry_an_absolute_reset(start):
    server = start(TINA4_RATE_LIMIT="4", TINA4_RATE_WINDOW="60")
    before = time.time()
    _, headers, _ = server.request("GET", "/rl/page")
    assert headers["x-ratelimit-limit"] == "4"
    assert headers["x-ratelimit-remaining"] == "3"
    # one token spent at 4 per 60s: full again 15 seconds from now, as an epoch
    assert before + 14 <= int(headers["x-ratelimit-reset"]) <= before + 17


def test_a_route_cannot_overwrite_the_rate_headers(start):
    server = start(TINA4_RATE_LIMIT="5")
    _, headers, _ = server.request("GET", "/rl/spoof")
    assert headers["x-ratelimit-limit"] == "5"
    assert headers["x-ratelimit-remaining"] == "4"
    assert int(headers["x-ratelimit-reset"]) > time.time()


# ── memory-multi-worker-fails ───────────────────────────────────────────


def test_topology_vectors_resolve(tmp_path):
    for case in VECTORS["topology"]:
        if "error_names" in case:
            with pytest.raises(rl.RateLimitConfigError) as caught:
                rl.validate_topology(case["enabled"], case["url"], case["workers"])
            assert case["error_names"] in str(caught.value)
        else:
            rl.validate_topology(case["enabled"], case["url"], case["workers"])
    output = _boot_fails(tmp_path, {"TINA4_RATE_LIMIT": "10", "WEB_CONCURRENCY": "4"})
    assert "TINA4_RATE_LIMIT_URL" in output


# ── shared-provider-redis ───────────────────────────────────────────────


def _policy(url: str, limit: int, window: float = 60) -> rl.RateLimitPolicy:
    return rl.RateLimitPolicy(True, False, limit, window, url, frozenset())


def _witness(lab_url: str):
    """An out-of-band client on the same server, for looking at what was stored."""
    import redis
    return redis.Redis.from_url(lab_url)


def test_two_coordinators_share_one_redis_quota():
    lab = _lab("TINA4_TEST_REDIS_URL")
    prefix = f"t49-{uuid.uuid4().hex[:8]}"
    url = _url_for(lab, prefix=prefix)
    # The shared provider sends the fixture's script byte for byte (all four frameworks do).
    assert REDIS_SCRIPT == FIXTURE["algorithm"]["redis_script"]
    first, second = rl.RateLimitCoordinator(_policy(url, 5)), rl.RateLimitCoordinator(_policy(url, 5))
    try:
        allowed = [(first if n % 2 else second).consume("ip:203.0.113.9").allowed for n in range(8)]
        assert allowed == [True] * 5 + [False] * 3
        witness = _witness(lab)
        assert witness.exists(f"{prefix}:ip:203.0.113.9") == 1
        assert 0 < witness.pttl(f"{prefix}:ip:203.0.113.9") <= 60000
        witness.delete(f"{prefix}:ip:203.0.113.9")
    finally:
        first.close()
        second.close()


def _contend(url: str, limit: int, workers: int) -> int:
    allowed = []
    lock = threading.Lock()
    gate = threading.Barrier(workers)

    def worker():
        coordinator = rl.RateLimitCoordinator(_policy(url, limit))
        try:
            coordinator.store.ping()
            gate.wait()
            decision = coordinator.consume("ip:198.51.100.200")
            with lock:
                allowed.append(decision.allowed)
        finally:
            coordinator.close()

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(allowed) == workers
    return sum(allowed)


def test_concurrent_consumes_never_exceed_the_limit():
    lab = _lab("TINA4_TEST_REDIS_URL")
    assert _contend(_url_for(lab, prefix=f"t49-{uuid.uuid4().hex[:8]}"), 20, 60) == 20


def test_valkey_shares_a_quota_too():
    lab = _lab("TINA4_TEST_VALKEY_URL")
    url = _url_for(lab, scheme="valkey", prefix=f"t49-{uuid.uuid4().hex[:8]}")
    assert rl.parse_policy({"TINA4_RATE_LIMIT_URL": url}).url == url
    assert _contend(url, 7, 25) == 7


# ── provider-startup-validation ─────────────────────────────────────────


def test_an_unreachable_provider_stops_startup(tmp_path):
    dead = _free_port()
    output = _boot_fails(tmp_path, {"TINA4_RATE_LIMIT": "5",
                                    "TINA4_RATE_LIMIT_URL": f"redis://:{SECRET}@127.0.0.1:{dead}/0"})
    assert "TINA4_RATE_LIMIT_URL" in output and "unreachable" in output
    assert SECRET not in output


def test_the_provider_password_never_appears_in_errors(monkeypatch):
    dead = _free_port()
    monkeypatch.setenv("TINA4_RATE_LIMIT", "5")
    monkeypatch.setenv("TINA4_RATE_LIMIT_URL", f"redis://:{SECRET}@127.0.0.1:{dead}/0")
    with pytest.raises(rl.RateLimitConfigError) as caught:
        rl.load_policy()
    assert "TINA4_RATE_LIMIT_URL" in str(caught.value) and SECRET not in str(caught.value)
    with pytest.raises(rl.RateLimitConfigError) as caught:
        rl.parse_policy({"TINA4_RATE_LIMIT_URL": f"redis://:{SECRET}@cache:notaport/0"})
    assert SECRET not in str(caught.value)


def test_a_password_protected_redis_is_used_with_the_url_credentials(monkeypatch):
    lab = _lab("TINA4_TEST_REDIS_AUTH_URL")
    prefix = f"t49-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TINA4_RATE_LIMIT", "2")
    monkeypatch.setenv("TINA4_RATE_LIMIT_URL", _url_for(lab, prefix=prefix))
    rl.load_policy()
    assert [rl.coordinator().consume("ip:203.0.113.1").allowed for _ in range(3)] == [True, True, False]
    assert _witness(lab).delete(f"{prefix}:ip:203.0.113.1") == 1
    wrong = lab.replace(lab[lab.index("://") + 3:lab.index("@")], ":wrong-password")
    monkeypatch.setenv("TINA4_RATE_LIMIT_URL", _url_for(wrong, prefix=prefix))
    with pytest.raises(rl.RateLimitConfigError, match="TINA4_RATE_LIMIT_URL"):
        rl.load_policy()


# ── provider-outage-fails-open ──────────────────────────────────────────


class Relay:
    """A real TCP relay in front of the lab Redis that can be cut and restored."""

    def __init__(self, target_host: str, target_port: int, port: int | None = None):
        self.target = (target_host, target_port)
        self.port = port or _free_port()
        self.sockets = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port))
        self.listener.listen(16)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            if self.listener.fileno() == -1:
                client.close()
                return
            upstream = socket.create_connection(self.target, timeout=5)
            self.sockets += [client, upstream]
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    @staticmethod
    def _pipe(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for handle in (src, dst):
                try:
                    handle.close()
                except OSError:
                    pass

    def close(self):
        # shutdown() first: on Linux a close() from another thread does not wake
        # a blocked accept(), and the listener would keep accepting.
        try:
            self.listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.listener.close()
        for handle in self.sockets:
            try:
                handle.shutdown(socket.SHUT_RDWR)
                handle.close()
            except OSError:
                pass


def test_a_provider_outage_fails_open_and_reports_degraded(start):
    lab = _lab("TINA4_TEST_REDIS_URL")
    host_port = lab[lab.index("://") + 3:].split("/")[0]
    host, port = host_port.rsplit(":", 1)
    db = lab[lab.index("://") + 3:].partition("/")[2] or "0"
    relay = Relay(host, int(port))
    prefix = f"t49-{uuid.uuid4().hex[:8]}"
    client = {"X-Forwarded-For": "198.51.100.50"}

    def degraded(n):
        reply = server.request("GET", "/rl/degraded", {"X-Forwarded-For": _ip(150 + n)})
        assert reply[0] == 200
        return json.loads(reply[2])["degraded"]

    try:
        server = start(TINA4_RATE_LIMIT="1", TINA4_RATE_WINDOW="60", TINA4_TRUSTED_PROXIES="127.0.0.1",
                       TINA4_RATE_LIMIT_URL=f"redis://127.0.0.1:{relay.port}/{db}?prefix={prefix}")
        status, headers, _ = server.request("GET", "/rl/page", client)
        assert status == 200 and headers["x-ratelimit-remaining"] == "0"
        assert server.request("GET", "/rl/page", client)[0] == 429
        assert degraded(0) is False
        relay.close()
        time.sleep(0.2)
        for _ in range(3):
            status, headers, _ = server.request("GET", "/rl/page", client)
            assert status == 200, "an outage must let the request through"
            assert _rate_headers(headers) == {}
        assert degraded(1) is True
        log = server.log.read_text(errors="replace")
        assert log.count("Rate-limit provider") == 1, "the outage diagnostic is bounded"
        relay = Relay(host, int(port), relay.port)
        # Back on the same quota in Redis: the bucket is still empty, never a fresh memory one.
        assert server.request("GET", "/rl/page", client)[0] == 429
        assert degraded(2) is False
    finally:
        relay.close()
        witness = _witness(lab)
        for key in witness.scan_iter(f"{prefix}:*"):
            witness.delete(key)
