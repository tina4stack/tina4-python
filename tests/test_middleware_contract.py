# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Middleware hook-result contract (Feature 33, ADR-0045 as amended 2026-12-08).

The Python runner for tina4-documentation/plan/v3/fixtures/
middleware_contract.json (a byte-identical copy lives in tests/fixtures/).

The fixture is executable data. The child app below READS the same file and,
for every scope and case, registers GET /mw/<scope>/<case id> with the probe
middleware between two witness middlewares. The probe applies the case's
``given`` in place and returns what the case names. This module then sends one
real HTTP request per case and scope and asserts the case's ``then``.

No mocks and nothing patched: a real child server (the built-in asyncio server
and uvicorn), a real loopback socket and the real log file the server wrote.
"""
import http.client
import json
import subprocess
from pathlib import Path

import pytest
from conftest import boot_child_server, read_child_log

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "middleware_contract.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
SCOPES = FIXTURE["scopes"]
CASES = {case["id"]: case for inv in FIXTURE["invariants"] for case in inv["cases"]}

# Which probe class and hook a log line must name, per scope.
PROBE_CLASS = {"route": "RouteProbe", "global": "GlobalProbe", "pre_match": "PreMatchProbe"}

APP_ROUTES = r'''
import json
import os

from tina4_python.core.middleware import Middleware
from tina4_python.core.response import Response
from tina4_python.core.router import Router

FIXTURE = json.loads(open(os.environ["MW_FIXTURE"], encoding="utf-8").read())
CASES = {c["id"].lower(): c for inv in FIXTURE["invariants"] for c in inv["cases"]}


def _case(request, scope):
    prefix = "/mw/" + scope + "/"
    path = request.path
    if not path.startswith(prefix):
        return None
    return CASES.get(path[len(prefix):])


def _apply(case, request, response):
    given = case["given"]
    sets = given.get("sets") or {}
    if "status" in sets:
        response.status(sets["status"])
    if "text" in sets:
        response.text(sets["text"])
    if "header" in sets:
        response.header(*sets["header"])
    returns = given["returns"]
    if returns == "nothing":
        return None
    if returns == "pair":
        return request, response
    if returns == "foreign_pair":
        return request, Response()
    if returns == "false":
        return False
    if returns == "true":
        return True
    if returns == "text":
        return "nope"
    if returns == "own_response":
        return response
    if returns == "response":
        spec = given["response"]
        fresh = Response().text(spec["text"], spec["status"])
        if spec.get("location"):
            fresh.header("Location", spec["location"])
        return fresh
    raise AssertionError("unknown returns: " + returns)


def _probe(name, scope, pre_match=False):
    def before_probe(request, response):
        case = _case(request, scope)
        if case is not None and case["given"].get("before_returns") == "false":
            return False
        if case is None or case["given"]["phase"] != "before":
            return None
        return _apply(case, request, response)

    def after_probe(request, response):
        case = _case(request, scope)
        if case is None or case["given"]["phase"] != "after":
            return None
        return _apply(case, request, response)

    attrs = {"before_probe": staticmethod(before_probe), "after_probe": staticmethod(after_probe)}
    if pre_match:
        attrs["pre_match"] = True
    return type(name, (), attrs)


def _witness(name, scope, number, pre_match=False):
    def before_witness(request, response):
        if request.path.startswith("/mw/" + scope + "/"):
            response.header("X-W%d-Before" % number, "1")
        return None

    def after_witness(request, response):
        if request.path.startswith("/mw/" + scope + "/"):
            response.header("X-W%d-After" % number, "1")
        return None

    attrs = {"before_witness": staticmethod(before_witness), "after_witness": staticmethod(after_witness)}
    if pre_match:
        attrs["pre_match"] = True
    return type(name, (), attrs)


def handler(request, response):
    response.header("X-Handler", "ran")
    case = CASES.get(request.path.rsplit("/", 1)[-1])
    extra = (case or {}).get("given", {}).get("handler_sets") or {}
    if "header" in extra:
        response.header(*extra["header"])
    if "cookie" in extra:
        response.cookie(*extra["cookie"])
    if "content_disposition" in extra:
        response.header("Content-Disposition", extra["content_disposition"])
    return response.json({"handler": "ran"}, 200)


RouteProbe = _probe("RouteProbe", "route")
RouteW1 = _witness("RouteW1", "route", 1)
RouteW2 = _witness("RouteW2", "route", 2)

for _scope, _w1, _probe_cls, _w2 in (
    ("global", _witness("GlobalW1", "global", 1), _probe("GlobalProbe", "global"),
     _witness("GlobalW2", "global", 2)),
    ("pre_match", _witness("PreMatchW1", "pre_match", 1, True), _probe("PreMatchProbe", "pre_match", True),
     _witness("PreMatchW2", "pre_match", 2, True)),
):
    Middleware.use(_w1)
    Middleware.use(_probe_cls)
    Middleware.use(_w2)

for _id in CASES:
    Router.get("/mw/route/" + _id, handler).middleware(RouteW1, RouteProbe, RouteW2)
    Router.get("/mw/global/" + _id, handler)
    Router.get("/mw/pre_match/" + _id, handler)
'''


def _write_app(project: Path, port: int) -> None:
    (project / "src" / "routes" / "mw_contract.py").write_text(APP_ROUTES, encoding="utf-8")
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


class Wire:
    """One booted child server."""

    def __init__(self, proc, port, kind, log_dir):
        self.proc, self.port, self.kind, self.log_dir = proc, port, kind, log_dir

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request("GET", path, headers={"Accept": "application/json"})
            resp = conn.getresponse()
            return resp.status, resp.getheaders(), resp.read()
        finally:
            conn.close()

    def log_text(self) -> str:
        parts = [read_child_log(self.proc)]
        for log in Path(self.log_dir).rglob("*.log"):
            parts.append(log.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(parts)


@pytest.fixture(scope="module", params=["builtin", "uvicorn"])
def wire(request, tmp_path_factory):
    kind = request.param
    root = tmp_path_factory.mktemp(f"mw_{kind}")
    log_dir = root / "logs"
    env = {
        "TINA4_DEBUG": "false",
        "TINA4_LOG_DIR": str(log_dir),
        "TINA4_DEFAULT_WEBSERVER": "true" if kind == "builtin" else "false",
        "MW_FIXTURE": str(FIXTURE_PATH),
    }
    proc, port = boot_child_server(root, _write_app, extra_env=env, log_dir=log_dir,
                                   unset_env=("TINA4_DEFAULT_WEBSERVER",))
    server = Wire(proc, port, kind, log_dir)
    try:
        _, headers, _ = server.get("/mw/route/mw-b05")
        server_header = (_header(headers, "server") or "").lower()
        assert ("uvicorn" in server_header) == (kind == "uvicorn"), (kind, server_header)
        yield server
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _header(headers, name):
    values = [v for n, v in headers if n.lower() == name.lower()]
    assert len(values) <= 1, f"{name} sent {len(values)} times: {values}"
    return values[0] if values else None


def _run_case(wire, case_id):
    """Send the case at every scope and assert its ``then``. Returns nothing."""
    case = CASES[case_id]
    then = case["then"]
    for scope in SCOPES:
        where = f"{case_id} [{scope}] on {wire.kind}"
        status, headers, body = wire.get(f"/mw/{scope}/{case_id.lower()}")
        assert status == then["status"], (where, status, body)
        if "body" in then:
            assert body.decode() == then["body"], (where, body)
        if "json_body" in then:
            assert json.loads(body) == then["json_body"], (where, body)
        if "json_code" in then:
            envelope = json.loads(body)
            assert envelope["code"] == then["json_code"], (where, envelope)
            assert envelope["status"] == then["status"], (where, envelope)
        if "location" in then:
            assert _header(headers, "location") == then["location"], (where, headers)
        for name, value in (then.get("header_values") or {}).items():
            assert _header(headers, name) == value, (where, name, headers)
        for name in then.get("headers_present") or []:
            assert _header(headers, name) is not None, (where, "missing", name, headers)
        for name in then.get("headers_absent") or []:
            assert _header(headers, name) is None, (where, "present", name, headers)
        cookie_names = [v.split("=", 1)[0].strip() for n, v in headers if n.lower() == "set-cookie"]
        for name in then.get("cookies_present") or []:
            assert name in cookie_names, (where, "no Set-Cookie for", name, cookie_names)
        if then.get("logged"):
            hook = f"{case['given']['phase']}_probe"
            wanted = f"{PROBE_CLASS[scope]}.{hook}"
            if "log_contains" in then:
                wanted += " " + then["log_contains"]
            assert wanted in wire.log_text(), (where, "log does not name", wanted)


def test_the_fixture_copy_is_the_shared_contract():
    # Every case id is carried by a named test below, and the copy is the one
    # the docs repo owns (its _comment names this path).
    source = Path(__file__).read_text(encoding="utf-8").lower()
    missing = [cid for cid in CASES if cid.replace("-", "_").lower() not in source]
    assert missing == [], f"fixture cases with no test here: {missing}"
    assert "tina4-python/tests/fixtures/middleware_contract.json" in "\n".join(FIXTURE["_comment"])
    assert len(CASES) == 24 and SCOPES == ["route", "global", "pre_match"]


# ── before-hook-result-table ────────────────────────────────────────────────

def test_mw_b01_a_before_hook_that_returns_a_response_answers_with_it_and_the_handler_never_runs(wire):
    _run_case(wire, "MW-B01")


def test_mw_b02_a_before_hook_that_returns_a_redirect_response_sends_it_with_its_location(wire):
    _run_case(wire, "MW-B02")


def test_mw_b03_a_before_hook_that_returns_false_on_an_untouched_response_sends_the_canonical_403(wire):
    _run_case(wire, "MW-B03")


def test_mw_b04_a_before_hook_that_returns_false_keeps_the_response_it_set(wire):
    _run_case(wire, "MW-B04")


def test_mw_b05_a_before_hook_that_returns_nothing_continues_to_the_handler(wire):
    _run_case(wire, "MW-B05")


def test_mw_b06_a_before_hook_that_returns_the_request_and_response_pair_continues_to_the_handler(wire):
    _run_case(wire, "MW-B06")


def test_mw_b07_a_before_hook_that_leaves_a_401_and_returns_nothing_stops_the_chain(wire):
    _run_case(wire, "MW-B07")


def test_mw_b08_a_before_hook_that_leaves_a_401_and_returns_the_pair_stops_the_chain(wire):
    _run_case(wire, "MW-B08")


def test_mw_b09_a_before_hook_that_leaves_exactly_400_stops_the_chain(wire):
    _run_case(wire, "MW-B09")


def test_mw_b10_a_before_hook_that_leaves_a_status_below_400_continues_to_the_handler(wire):
    _run_case(wire, "MW-B10")


def test_mw_b11_a_before_hook_that_returns_true_is_a_protocol_error_and_a_clean_500(wire):
    _run_case(wire, "MW-B11")


def test_mw_b12_a_before_hook_that_returns_a_string_is_a_protocol_error_and_a_clean_500(wire):
    _run_case(wire, "MW-B12")


def test_mw_b13_a_before_hook_that_returns_a_pair_of_other_objects_is_a_protocol_error_and_a_clean_500(wire):
    _run_case(wire, "MW-B13")


def test_mw_b14_a_before_hook_that_leaves_a_bare_401_with_no_body_stops_the_chain(wire):
    _run_case(wire, "MW-B14")


# ── after-hook-result-table ─────────────────────────────────────────────────

def test_mw_a01_an_after_hook_that_returns_a_response_replaces_it_and_the_after_chain_continues(wire):
    _run_case(wire, "MW-A01")


def test_mw_a02_an_after_hook_that_returns_nothing_keeps_the_response_and_the_after_chain_continues(wire):
    _run_case(wire, "MW-A02")


def test_mw_a03_an_after_hook_that_returns_false_is_a_protocol_error_a_clean_500_and_the_after_chain_continues(wire):
    _run_case(wire, "MW-A03")


def test_mw_a04_an_after_hook_that_returns_the_request_and_response_pair_keeps_the_response_logs_a_warning_and_the_after_chain_continues(wire):
    _run_case(wire, "MW-A04")


def test_mw_a05_an_after_hook_that_returns_true_is_a_protocol_error_a_clean_500_and_the_after_chain_continues(wire):
    _run_case(wire, "MW-A05")


def test_mw_a06_an_after_hook_that_leaves_a_401_does_not_stop_the_after_chain(wire):
    _run_case(wire, "MW-A06")


def test_mw_a07_an_after_hook_that_returns_the_response_it_was_given_keeps_the_after_chain_going(wire):
    _run_case(wire, "MW-A07")


def test_mw_a08_an_after_hook_replaces_the_response_after_its_own_before_hook_refused(wire):
    _run_case(wire, "MW-A08")


def test_mw_a09_a_clean_500_from_an_after_hook_keeps_the_fields_the_request_set_and_drops_the_failed_bodys(wire):
    _run_case(wire, "MW-A09")


def test_mw_a10_an_after_hook_that_returns_a_pair_with_another_response_is_a_protocol_error_a_clean_500_and_the_after_chain_continues(wire):
    _run_case(wire, "MW-A10")
