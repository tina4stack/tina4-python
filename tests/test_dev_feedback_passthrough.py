# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The feedback widget's intake proxy forwards the agent's reply untouched.

``POST /__feedback/api/turn`` checks the feedback allow-list and the per-user
rate limit, stamps the verified sender, and forwards the turn to the agent
server's ``/feedback/intake``. What the agent answers - success or error - is
what the widget gets: the same bytes, status and content type. It must never
parse the reply and send it again through ``response(dict)``: strict JSON
(ADR-0050) refuses an integer beyond +/-(2**53-1), and even a legal reply comes
back with its spacing and content type rewritten.

REAL child server (debug on: the feedback routes are served by the dev-admin
stage, which runs on the built-in server), REAL signed JWTs for identity, and a
REAL stand-in agent on a loopback port. The witness is the exact byte string
the agent wrote, and whether the agent was reached at all.
"""
import http.client
import http.server
import json
import subprocess
import threading

import pytest
from conftest import boot_child_server, read_child_log

from tina4_python.auth import Auth

SECRET = "feedback-passthrough-test-secret-0123456789abcdef"
ALICE = "alice@example.com"      # whitelisted: the forwarding cases
BOB = "bob@example.com"          # whitelisted: spends the rate limit
MALLORY = "mallory@example.com"  # not on the list

# The agent's replies, chosen by the turn's "case". Each is written verbatim;
# none is what json.dumps(json.loads(body)) would produce.
REPLIES = {
    # 2**53 + 1: strict JSON refuses it, so a re-serialising proxy fails.
    "bigint": (200, "application/json", b'{"turn": 9007199254740993}'),
    # Legal JSON with spacing, a charset and a non-200 success status.
    "spaced": (201, "application/json; charset=utf-8", b'{ "reply" :"ok",\n  "ids":[ 1 ,2 ] }'),
    # Not JSON at all.
    "text": (200, "text/plain; charset=utf-8", b"thanks - noted\n"),
    # An error reply is forwarded as sent too, status and media type included.
    "error": (422, "application/problem+json", b'{"type":"about:blank","n":9007199254740993}'),
    # Bob's turns, for the rate limit.
    "plain": (200, "application/json", b'{"ok":true}'),
}


@pytest.fixture(scope="module")
def agent():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            turn = json.loads(raw)
            received.append((self.path, turn.get("case"), turn.get("sender")))
            status, content_type, body = REPLIES[turn["case"]]
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, received
    finally:
        server.shutdown()
        server.server_close()


def _write_app(project, port):
    (project / "app.py").write_text(
        "from tina4_python.core.server import start\n"
        "if __name__ == '__main__':\n"
        f"    start(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


@pytest.fixture(scope="module")
def intake(agent, tmp_path_factory):
    agent_port, received = agent
    root = tmp_path_factory.mktemp("feedback_proxy")
    env = {
        "TINA4_DEBUG": "true",
        "TINA4_SECRET": SECRET,
        "TINA4_ENABLE_FEEDBACK": "true",
        "TINA4_FEEDBACK_WHITELIST": f"{ALICE}, {BOB}",
        "TINA4_SUPERVISOR_URL": f"http://127.0.0.1:{agent_port}",
        "TINA4_LOG_DIR": str(root / "logs"),
    }
    proc, port = boot_child_server(
        root, _write_app, extra_env=env,
        unset_env=("TINA4_DEFAULT_WEBSERVER", "TINA4_FEEDBACK_DEV_USER", "TINA4_JWT_ALGORITHM",
                   "TINA4_AGENT_PORT", "TINA4_API_KEY"))
    try:
        yield proc, port, received
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _turn(port, user, case):
    token = Auth(secret=SECRET, algorithm="HS256").get_token({"email": user})
    payload = json.dumps({"case": case, "message": "the save button does nothing"}).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("POST", "/__feedback/api/turn", body=payload, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        })
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), resp.read()
    finally:
        conn.close()


@pytest.mark.parametrize("case", ["bigint", "spaced", "text", "error"])
def test_the_intake_proxy_forwards_the_agent_reply_byte_for_byte(intake, case):
    proc, port, received = intake
    expected = REPLIES[case]
    assert _turn(port, ALICE, case) == expected, read_child_log(proc)
    # The agent was reached, with the sender stamped from the verified token.
    assert ("/feedback/intake", case, ALICE) in received


def test_a_user_off_the_allow_list_never_reaches_the_agent(intake):
    proc, port, received = intake
    status, _, body = _turn(port, MALLORY, "bigint")
    assert status == 403, read_child_log(proc)
    assert b"9007199254740993" not in body
    assert not any(sender == MALLORY for _, _, sender in received)


def test_the_rate_limit_stops_the_sixth_turn_before_the_agent(intake):
    proc, port, received = intake
    for _ in range(5):
        assert _turn(port, BOB, "plain") == REPLIES["plain"], read_child_log(proc)
    status, _, _ = _turn(port, BOB, "plain")
    assert status == 429
    assert sum(1 for _, _, sender in received if sender == BOB) == 5
