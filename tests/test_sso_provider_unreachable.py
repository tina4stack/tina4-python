# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# SSO configured while the identity provider cannot be reached, the same rule
# in all four frameworks:
#
#   * Start-up: a configuration error, or a discovery document that is wrong
#     (another issuer), still stops the start. A provider that merely cannot be
#     reached logs one warning and the application serves.
#   * Ordinary routes never contact the provider.
#   * The SSO routes fetch discovery when first used; when that fails they
#     answer 503 SSO_PROVIDER_UNAVAILABLE, and the fetch is retried at most
#     once per 60 seconds. Signing out still ends the local session and
#     returns to the application.
#
# Before, the application could not start at all while the provider was down.
# NO DOUBLES: a real loopback discovery endpoint (http.server on a real socket,
# stopped and started on the same port), a REAL child server booted through
# tina4's own run(), real HTTP.
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import boot_child_server, free_port, kill_process_tree, read_child_log

HELLO_ROUTE = '''
from tina4_python.core.router import get, noauth


@noauth()
@get("/hello")
async def hello(request, response):
    return response({"hello": True})
'''


class Provider:
    """A real discovery endpoint on a fixed loopback port that can go down and come back."""

    def __init__(self, port, issuer_override=None):
        self.port = port
        self.issuer = f"http://127.0.0.1:{port}"
        self.document_issuer = issuer_override or self.issuer
        self.hits = 0
        self.server = None

    def start(self):
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path != "/.well-known/openid-configuration":
                    self.send_response(404)
                    self.end_headers()
                    return
                provider.hits += 1
                body = json.dumps({
                    "issuer": provider.document_issuer,
                    "authorization_endpoint": f"{provider.issuer}/authorize",
                    "token_endpoint": f"{provider.issuer}/token",
                    "introspection_endpoint": f"{provider.issuer}/introspect",
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


def _write_app(project, port):
    (project / "src" / "routes" / "hello.py").write_text(HELLO_ROUTE)
    (project / "app.py").write_text(
        "from tina4_python.core import run\n"
        f"run(host='127.0.0.1', port={port}, no_browser=True, no_reload=True)\n")


def _env(provider):
    return lambda port: {
        "TINA4_DEBUG": "false",
        "TINA4_SSO_ISSUER": provider.issuer,
        "TINA4_SSO_CLIENT_ID": "tina4-app",
        "TINA4_SSO_CLIENT_SECRET": "tina4-secret",
        "TINA4_SSO_REDIRECT_URI": f"http://127.0.0.1:{port}/auth/callback",
    }


def _get(port, path, method="GET"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        return response.status, response.getheader("Location"), response.read().decode(errors="replace")
    finally:
        conn.close()


@pytest.fixture
def provider():
    value = Provider(free_port())
    yield value
    value.stop()


def test_the_application_starts_and_serves_while_the_provider_is_down(tmp_path, provider):
    proc, port = boot_child_server(tmp_path, _write_app, extra_env=_env(provider), log_dir=tmp_path / "logs")
    try:
        assert _get(port, "/hello")[0] == 200
        assert _get(port, "/__health")[0] == 200
        log = read_child_log(proc)
        assert log.count("identity provider could not be reached at start-up") == 1, log
    finally:
        kill_process_tree(proc)


def test_ordinary_routes_never_contact_the_provider_and_sign_in_fetches_discovery_on_first_use(tmp_path, provider):
    proc, port = boot_child_server(tmp_path, _write_app, extra_env=_env(provider), log_dir=tmp_path / "logs")
    try:
        provider.start()
        for _ in range(3):
            assert _get(port, "/hello")[0] == 200
        assert provider.hits == 0
        status, location, body = _get(port, "/auth/login")
        assert status == 302, body
        assert location.startswith(f"{provider.issuer}/authorize?")
        assert provider.hits == 1
        assert _get(port, "/auth/login")[0] == 302
        assert provider.hits == 1, "the discovery document is cached once fetched"
    finally:
        kill_process_tree(proc)


def test_sign_in_answers_503_while_the_provider_is_down_and_retries_at_most_once_a_minute(tmp_path, provider):
    proc, port = boot_child_server(tmp_path, _write_app, extra_env=_env(provider), log_dir=tmp_path / "logs")
    try:
        status, _, body = _get(port, "/auth/login")
        assert status == 503, body
        assert json.loads(body)["code"] == "SSO_PROVIDER_UNAVAILABLE"
        status, location, body = _get(port, "/auth/logout", "POST")
        assert (status, location) == (302, "/"), body
        provider.start()
        assert _get(port, "/auth/login")[0] == 503
        assert provider.hits == 0, "no new fetch within 60 seconds of a failed one"
        assert _get(port, "/hello")[0] == 200
    finally:
        kill_process_tree(proc)


def test_a_wrong_discovery_document_still_stops_the_start(tmp_path):
    port = free_port()
    wrong = Provider(free_port(), issuer_override="https://another-issuer.example").start()
    project = tmp_path / "app"
    (project / "src" / "routes").mkdir(parents=True)
    _write_app(project, port)
    env = {**os.environ, **_env(wrong)(port), "TINA4_NO_BROWSER": "true", "TINA4_SUPPRESS": "true",
           "TINA4_NO_AI_PORT": "true", "TINA4_OVERRIDE_CLIENT": "true",
           "PYTHONPATH": os.pathsep.join([str(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                          os.environ.get("PYTHONPATH", "")])}
    try:
        result = subprocess.run([sys.executable, "app.py"], cwd=str(project), env=env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode != 0
        assert "OIDC discovery issuer does not exactly match configuration" in result.stdout + result.stderr
        assert wrong.hits == 1
    finally:
        wrong.stop()
