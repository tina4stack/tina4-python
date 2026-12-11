# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CORS - the runner for cors_contract.json (ADR-0018, ADR-0048, ADR-0066).

tina4-documentation/plan/v3/fixtures/cors_contract.json names these cases; the
PHP, Ruby and Node suites carry the same names.

  * deny by default: no policy grants nobody; an allow-list grants only its own;
  * a same-origin request (Origin equals the request's own scheme + host) is
    neither warned about nor granted anything - with or without a policy;
  * the warning for a refused origin names it, says how to add THAT origin and
    never advises '*';
  * refusals are remembered by REASON, never by origin (bounded diagnostics);
  * ADR-0048 (accepted 2026-12-08): a default app applies the policy with no
    registration; '*' with credentials stops startup naming both settings; an
    allowed actual response exposes X-Request-ID (configurable), a preflight
    and a refusal expose nothing; one policy is resolved after .env loads and
    validated, so every ``policy.invalid`` vector in the fixture stops boot
    naming its key, every ``policy.valid`` vector boots and grants as listed,
    and changing the environment after startup changes nothing.

The fixture is a byte-identical copy (tests/fixtures/cors_contract.json); the
startup vectors are read from it, not copied into this file.

Every case boots a REAL child server through ``run()`` (a fresh process, so the
warn-once state starts empty), sends real HTTP and reads the server's REAL log
from its own output file. NO MOCKS.
"""
import http.client
import json
import os
import pathlib
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from conftest import boot_child_server, child_pythonpath, free_port, port_open

FIXTURE = json.loads((pathlib.Path(__file__).parent / "fixtures" / "cors_contract.json").read_text(encoding="utf-8"))
POLICY = FIXTURE["policy"]
CORS_KEYS = tuple(POLICY["keys"])

ALLOWED = "https://allowed.example"
OTHER = "https://other.example"
REASONS = {"unconfigured", "denied", "wildcard_credentials"}

ROUTES = textwrap.dedent('''
    from tina4_python.core.middleware import _CORS_DENY_WARNED
    from tina4_python.core.router import get, noauth, post


    @noauth()
    @post("/cors-contract/save")
    async def save(request, response):
        return response({"saved": True})


    @get("/cors-contract/ledger")
    async def ledger(request, response):
        return response({"keys": sorted(_CORS_DENY_WARNED)})


    @noauth()
    @post("/cors-contract/environ")
    async def environ(request, response):
        # Rewrites the process environment AFTER startup, the way a careless
        # library or a hot-reload hook might. The policy must not follow it.
        import os
        os.environ["TINA4_CORS_ORIGINS"] = "https://other.example"
        os.environ["TINA4_CORS_EXPOSE_HEADERS"] = "X-Changed"
        return response({"changed": True})
''')


class Served:
    def __init__(self, port, log_path):
        self.port, self.log_path = port, log_path
        self.own_origin = f"http://127.0.0.1:{port}"

    def post(self, origin, host=None, path="/cors-contract/save"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {"Content-Type": "application/json", "Origin": origin}
        if host:
            headers["Host"] = host
        connection.request("POST", path, body=b"{}", headers=headers)
        reply = connection.getresponse()
        reply.read()
        connection.close()
        return reply.status, {name.lower(): value for name, value in reply.getheaders()}

    def preflight(self, origin):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        connection.request("OPTIONS", "/cors-contract/save", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST"})
        reply = connection.getresponse()
        reply.read()
        connection.close()
        return reply.status, {name.lower(): value for name, value in reply.getheaders()}

    def ledger(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        connection.request("GET", "/cors-contract/ledger")
        keys = json.loads(connection.getresponse().read())["keys"]
        connection.close()
        return keys

    def cors_warnings(self):
        return [line for line in self.log_path.read_text(errors="replace").splitlines() if "CORS" in line]


APP = "from tina4_python.core import run\nif __name__ == '__main__':\n    run()\n"


def _base_env():
    return {
        "TINA4_DEBUG": "false",
        "TINA4_AUTO_MIGRATE": "false",
        "TINA4_SECRET": "cors-contract-secret-0123456789abcdef",
        "TINA4_SESSION_BACKEND": "file",
        "TINA4_CSP": "default-src 'self'",  # an explicit CSP keeps the default-CSP notice out of the log
    }


@contextmanager
def serve(tmp_path, origins=None, env=None, dotenv=None):
    """A real child server through run(). The app registers no CORS middleware:
    whatever CORS it does is the framework's default wiring."""
    def write_app(project_dir, port):
        (project_dir / "src" / "routes" / "cors_contract.py").write_text(ROUTES)
        (project_dir / "app.py").write_text(APP)
        if dotenv:
            (project_dir / ".env").write_text(dotenv)

    child_env = _base_env()
    if origins:
        child_env["TINA4_CORS_ORIGINS"] = origins
    child_env.update(env or {})
    process, port = boot_child_server(
        tmp_path, write_app, extra_env=child_env, log_dir=tmp_path / "logs",
        unset_env=CORS_KEYS,
    )
    try:
        yield Served(port, process.tina4_log_path)
    finally:
        process.terminate()
        process.wait(timeout=15)


def test_a_cross_origin_request_is_denied_by_default(tmp_path):
    with serve(tmp_path) as served:
        status, headers = served.post(OTHER)
    assert status == 200, "CORS never refuses on the server - the browser enforces it"
    assert "access-control-allow-origin" not in headers, "no policy configured, yet an origin was granted"


def test_only_a_listed_origin_is_granted(tmp_path):
    with serve(tmp_path, origins=ALLOWED) as served:
        _, listed = served.post(ALLOWED)
        _, unlisted = served.post(OTHER)
    assert listed.get("access-control-allow-origin") == ALLOWED
    assert "access-control-allow-origin" not in unlisted, f"an unlisted origin was granted: {unlisted}"


def test_a_same_origin_request_is_neither_warned_about_nor_granted(tmp_path):
    for policy in (None, ALLOWED):
        with serve(tmp_path / (policy and "allow-list" or "unset"), origins=policy) as served:
            status, headers = served.post(served.own_origin)
            warnings = served.cors_warnings()
        assert status == 200
        granted = sorted(name for name in headers if name.startswith("access-control-"))
        assert not granted, f"policy={policy}: a same-origin request was granted {granted}"
        assert not warnings, f"policy={policy}: a same-origin request was warned about (#139): {warnings}"


def test_a_different_port_or_scheme_is_cross_origin(tmp_path):
    with serve(tmp_path) as served:
        served.post(f"http://127.0.0.1:{served.port + 1}")
        port_warnings = served.cors_warnings()
    assert port_warnings, "an Origin on another port is cross-origin and must be warned about"
    with serve(tmp_path / "scheme") as served:
        served.post(f"https://127.0.0.1:{served.port}")
        scheme_warnings = served.cors_warnings()
    assert scheme_warnings, "an Origin with another scheme is cross-origin and must be warned about"


def test_a_refused_origin_warning_names_the_origin_and_never_advises_a_wildcard(tmp_path):
    for policy, refused in ((None, OTHER), (ALLOWED, OTHER)):
        with serve(tmp_path / (policy and "allow-list" or "unset"), origins=policy) as served:
            served.post(refused)
            warnings = served.cors_warnings()
        assert len(warnings) == 1, f"policy={policy}: expected one warning, got {warnings}"
        assert refused in warnings[0], f"the warning does not name the refused origin: {warnings[0]}"
        assert "TINA4_CORS_ORIGINS=" in warnings[0], f"the warning does not say how to add it: {warnings[0]}"
        assert "*" not in warnings[0], f"the warning advises a wildcard: {warnings[0]}"


def test_many_refused_origins_produce_one_warning_per_reason_and_no_per_origin_ledger(tmp_path):
    probes = [f"https://probe{number}.attacker.example" for number in range(30)]
    for policy in (None, ALLOWED):
        with serve(tmp_path / (policy and "allow-list" or "unset"), origins=policy) as served:
            for origin in probes:
                served.post(origin)
            warnings = served.cors_warnings()
            keys = served.ledger()
        assert len(warnings) == 1, f"policy={policy}: 30 refused origins logged {len(warnings)} warnings"
        assert set(keys) <= REASONS, f"policy={policy}: the warn-once ledger holds more than reasons: {keys[:5]}"


def boot_expecting_refusal(tmp_path, env):
    """Start run() with ``env`` and wait for it to stop on its own.

    Returns (exit code, everything it printed, whether the port ever opened).
    A server that starts is a failure of the case, so it is killed after 30 s.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "routes").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "routes" / "cors_contract.py").write_text(ROUTES)
    (tmp_path / "app.py").write_text(APP)
    port = free_port()
    child_env = {key: value for key, value in os.environ.items() if key not in CORS_KEYS}
    child_env.update(_base_env())
    child_env.update({
        "PYTHONPATH": child_pythonpath(), "TINA4_NO_BROWSER": "true", "TINA4_SUPPRESS": "true",
        "TINA4_NO_AI_PORT": "true", "TINA4_OVERRIDE_CLIENT": "true", "TINA4_PORT": str(port),
    })
    child_env.update(env)
    listened, code = False, None
    with open(tmp_path / "boot.log", "wb") as out:
        process = subprocess.Popen([sys.executable, "app.py"], cwd=tmp_path, env=child_env,
                                   stdout=out, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        try:
            while code is None and time.monotonic() < deadline:
                listened = listened or port_open(port, timeout=0.2)
                code = process.poll()
                time.sleep(0.2)
        finally:
            if code is None:
                process.kill()
                process.wait(timeout=15)
    return code, (tmp_path / "boot.log").read_text(errors="replace"), listened


# ----------------------------------------------------------------- ADR-0048

def test_a_default_app_applies_the_cors_policy_without_registering_it(tmp_path):
    # ROUTES registers no CORS middleware and app.py only calls run().
    assert "CorsMiddleware" not in ROUTES.replace("_CORS_DENY_WARNED", "") and "use(" not in APP
    with serve(tmp_path, origins=ALLOWED) as served:
        _, headers = served.post(ALLOWED)
    assert headers.get("access-control-allow-origin") == ALLOWED, f"a default app applied no CORS policy: {headers}"


def test_a_wildcard_origin_with_credentials_fails_startup_naming_both_settings(tmp_path):
    code, output, listened = boot_expecting_refusal(
        tmp_path, {"TINA4_CORS_ORIGINS": "*", "TINA4_CORS_CREDENTIALS": "true"})
    assert code not in (None, 0), f"'*' with credentials started a server (exit {code}):\n{output}"
    assert not listened, "the server listened with a policy that cannot work"
    assert "TINA4_CORS_ORIGINS" in output and "TINA4_CORS_CREDENTIALS" in output, (
        f"the startup error does not name both settings:\n{output}")


def test_a_listed_origin_with_credentials_starts_and_grants_credentials(tmp_path):
    with serve(tmp_path, env={"TINA4_CORS_ORIGINS": ALLOWED, "TINA4_CORS_CREDENTIALS": "true"}) as served:
        _, headers = served.post(ALLOWED)
    assert headers.get("access-control-allow-origin") == ALLOWED
    assert headers.get("access-control-allow-credentials") == "true"


def test_an_allowed_response_exposes_x_request_id_by_default(tmp_path):
    with serve(tmp_path, origins=ALLOWED) as served:
        _, listed = served.post(ALLOWED)
    with serve(tmp_path / "wildcard", origins="*") as served:
        _, wildcard = served.post(OTHER)
    for headers in (listed, wildcard):
        assert headers.get("access-control-expose-headers") == POLICY["expose_headers_default"], headers


def test_expose_headers_is_configurable(tmp_path):
    configured = POLICY["expose_headers_configured"]
    with serve(tmp_path, env={"TINA4_CORS_ORIGINS": ALLOWED, "TINA4_CORS_EXPOSE_HEADERS": configured["env"]}) as served:
        _, headers = served.post(ALLOWED)
    assert headers.get("access-control-expose-headers") == configured["header"]


def test_a_preflight_and_a_refused_response_carry_no_expose_headers(tmp_path):
    with serve(tmp_path, origins=ALLOWED) as served:
        status, preflight = served.preflight(ALLOWED)
        _, refused = served.post(OTHER)
    assert status == 204 and preflight.get("access-control-allow-origin") == ALLOWED, preflight
    assert "access-control-expose-headers" not in preflight, f"a preflight exposed headers: {preflight}"
    assert "access-control-expose-headers" not in refused, f"a refused origin was told what to read: {refused}"


def test_a_policy_set_only_in_dotenv_is_applied(tmp_path):
    with serve(tmp_path, dotenv=f"TINA4_CORS_ORIGINS={ALLOWED}\nTINA4_CORS_EXPOSE_HEADERS=X-From-Dotenv\n") as served:
        _, headers = served.post(ALLOWED)
    assert headers.get("access-control-allow-origin") == ALLOWED, f".env policy not applied: {headers}"
    assert headers.get("access-control-expose-headers") == "X-From-Dotenv"


def test_an_invalid_cors_setting_fails_startup_naming_the_setting(tmp_path):
    vectors = list(enumerate(POLICY["invalid"]))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda item: (item[1], boot_expecting_refusal(tmp_path / f"v{item[0]}", item[1]["env"])), vectors))
    failures = []
    for vector, (code, output, listened) in results:
        if code in (None, 0) or listened:
            failures.append(f"{vector['env']} started (exit {code}) - {vector['why']}")
        elif not all(name in output for name in vector["names"]):
            failures.append(f"{vector['env']} stopped without naming {vector['names']}:\n{output[-400:]}")
    assert not failures, "\n".join(failures)


def test_a_valid_cors_setting_starts_and_grants_as_listed(tmp_path):
    for number, vector in enumerate(POLICY["valid"]):
        with serve(tmp_path / f"v{number}", env=vector["env"]) as served:
            _, headers = served.post(vector["origin"])
        assert headers.get("access-control-allow-origin") == vector["allow_origin"], (vector["env"], headers)
        assert headers.get("access-control-allow-credentials") == vector["allow_credentials"], (vector["env"], headers)


def test_the_policy_does_not_change_after_startup(tmp_path):
    with serve(tmp_path, origins=ALLOWED) as served:
        served.post(ALLOWED, path="/cors-contract/environ")
        _, listed = served.post(ALLOWED)
        _, other = served.post(OTHER)
    assert listed.get("access-control-allow-origin") == ALLOWED, f"the policy followed the environment: {listed}"
    assert listed.get("access-control-expose-headers") == POLICY["expose_headers_default"], listed
    assert "access-control-allow-origin" not in other, f"an origin set after startup was granted: {other}"
