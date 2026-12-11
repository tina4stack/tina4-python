# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""TINA4_COEP - the Cross-Origin-Embedder-Policy opt-in (ADR-0097).

tina4-documentation/plan/v3/fixtures/securityheaders_contract.json names these
cases (invariant secheaders-coep-opt-in); the PHP, Ruby and Node suites carry the
same names.

  * unset or blank: no Cross-Origin-Embedder-Policy header at all;
  * require-corp, credentialless or unsafe-none: sent exactly as written, on a
    routed response, a static file and a 404 alike;
  * any other value: no header, one warning naming the value and the three
    values that work, and the request is still served;
  * a header a route set itself is kept.

Every case boots a REAL child server through run(), sends real HTTP and reads the
server's real log file. NO MOCKS.

Mutation-proved: emitting COEP with a default value turns "coep is absent by
default" red; sending an unrecognised value verbatim turns "an invalid tina4 coep
value sends no header and warns" red.
"""
import http.client
import textwrap
from contextlib import contextmanager

from conftest import boot_child_server

COEP = "cross-origin-embedder-policy"
VALID = ("require-corp", "credentialless", "unsafe-none")

ROUTES = textwrap.dedent('''
    from tina4_python.core.router import get


    @get("/coep-probe")
    async def probe(request, response):
        return response("ok")


    @get("/coep-own")
    async def own(request, response):
        response.header("Cross-Origin-Embedder-Policy", "credentialless")
        return response("own")
''')


class Served:
    def __init__(self, port, log_path):
        self.port = port
        self.log_path = log_path

    def get(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        connection.request("GET", path)
        reply = connection.getresponse()
        reply.read()
        connection.close()
        return reply.status, {name.lower(): value for name, value in reply.getheaders()}

    def coep_warnings(self):
        return [line for line in self.log_path.read_text(errors="replace").splitlines() if "TINA4_COEP" in line]


@contextmanager
def serve(tmp_path, coep=None):
    def write_app(project_dir, port):
        (project_dir / "src" / "routes" / "coep_contract.py").write_text(ROUTES)
        (project_dir / "src" / "public").mkdir(parents=True, exist_ok=True)
        (project_dir / "src" / "public" / "coep.txt").write_text("static")
        (project_dir / "app.py").write_text("from tina4_python.core import run\nif __name__ == '__main__':\n    run()\n")

    env = {
        "TINA4_DEBUG": "false",
        "TINA4_AUTO_MIGRATE": "false",
        "TINA4_SECRET": "coep-contract-secret-0123456789abcdef",
        "TINA4_SESSION_BACKEND": "file",
        "TINA4_CSP": "default-src 'self'",
    }
    if coep is not None:
        env["TINA4_COEP"] = coep
    process, port = boot_child_server(
        tmp_path, write_app, extra_env=env, log_dir=tmp_path / "logs", unset_env=("TINA4_COEP", "TINA4_COOP"),
    )
    try:
        yield Served(port, process.tina4_log_path)
    finally:
        process.terminate()
        process.wait(timeout=15)


def test_coep_is_absent_by_default(tmp_path):
    for setting in (None, "", "   "):
        with serve(tmp_path, setting) as server:
            status, headers = server.get("/coep-probe")
            assert status == 200
            assert COEP not in headers, f"TINA4_COEP={setting!r} sent {headers.get(COEP)!r}"
            assert headers.get("cross-origin-opener-policy") == "same-origin-allow-popups"
            assert server.coep_warnings() == []


def test_a_valid_tina4_coep_value_is_sent_as_written(tmp_path):
    for value in VALID:
        with serve(tmp_path, value) as server:
            status, headers = server.get("/coep-probe")
            assert status == 200
            assert headers.get(COEP) == value
            assert server.coep_warnings() == []


def test_an_invalid_tina4_coep_value_sends_no_header_and_warns(tmp_path):
    for value in ("require_corp", "Require-Corp", "same-origin"):
        with serve(tmp_path, value) as server:
            for _ in range(3):
                status, headers = server.get("/coep-probe")
                assert status == 200, "a bad TINA4_COEP must never cost a request"
                assert COEP not in headers, f"TINA4_COEP={value!r} was sent anyway"
            warnings = server.coep_warnings()
            assert len(warnings) == 1, warnings
            assert value in warnings[0], warnings[0]
            for named in VALID:
                assert named in warnings[0], warnings[0]


def test_coep_rides_every_response(tmp_path):
    with serve(tmp_path, "require-corp") as server:
        for path, want in (("/coep-probe", 200), ("/coep.txt", 200), ("/no-such-page", 404)):
            status, headers = server.get(path)
            assert status == want, path
            assert headers.get(COEP) == "require-corp", f"{path}: {headers.get(COEP)!r}"


def test_a_route_set_coep_is_not_overwritten(tmp_path):
    with serve(tmp_path, "require-corp") as server:
        status, headers = server.get("/coep-own")
        assert status == 200
        assert headers.get(COEP) == "credentialless"
