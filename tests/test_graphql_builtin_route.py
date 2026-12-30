# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""GraphQL.register_route() - the built-in HTTP route (tina4-php register(),
tina4-ruby register_route; ADR-0083).

  * POST <path>, public: no bearer token needed, the query runs;
  * the request media type must be exactly application/json - the part before
    any ';', trimmed, any case. Anything else is 415 with the PHP/Ruby body
    and the resolver never runs (the mutation's side effect is checked);
  * with TINA4_CSRF=true the route is still behind the CSRF check: no token or
    a bad token is 403 and the mutation does not run.

Every case boots a REAL child server and sends real HTTP. NO MOCKS. The
mutation writes a line to a file in the project, and the tests read that file.

Mutation-proved: a substring test for application/json turns
"text/plain; application/json" red; comparing without lower() turns
APPLICATION/JSON red; comparing the whole header turns the charset case red;
dropping .no_auth() turns the no-token cases red (401); chaining .no_csrf()
turns the CSRF cases red.
"""
import http.client
import json
import textwrap

import pytest

from conftest import boot_child_server

SECRET = "gqlroute-contract-secret-0123456789abcdef"
API_KEY = "gqlroute-api-key-0123456789abcdef0123"
JSON_REQUIRED = {"data": None, "errors": [{"message": "GraphQL requires a Content-Type of application/json"}]}
QUERY = json.dumps({"query": "{ ping }"})
MUTATION = json.dumps({"query": "mutation { bump }"})

ROUTES = textwrap.dedent('''
    from pathlib import Path

    from tina4_python.graphql import GraphQL

    BUMPS = Path(__file__).resolve().parents[2] / "bumps.txt"


    def bump(root, args, ctx):
        with BUMPS.open("a") as handle:
            handle.write("bump\\n")
        return True


    gql = GraphQL()
    gql.schema.add_query("ping", {}, "String", lambda root, args, ctx: "pong")
    gql.schema.add_query("sawRequest", {}, "Boolean",
                         lambda root, args, ctx: ctx.get("request") is not None)
    gql.schema.add_query("echo", {"word": "String"}, "String", lambda root, args, ctx: args.get("word"))
    gql.schema.add_mutation("bump", {}, "Boolean", bump)
    gql.register_route()

    other = GraphQL()
    other.schema.add_query("where", {}, "String", lambda root, args, ctx: "api")
    other.register_route("api/graphql")

    locked = GraphQL()
    locked.schema.add_query("secret", {}, "String", lambda root, args, ctx: "s3cret")
    locked.register_route("/locked/graphql").secure()

    # The router rule register_route().secure() relies on: the last of
    # .no_auth() and .secure() wins.
    from tina4_python.core.router import Router


    async def plain(request, response):
        return response({"ok": True})


    Router.post("/plain/noauth-then-secure", plain).no_auth().secure()
    Router.post("/plain/secure-then-noauth", plain).secure().no_auth()
''')


class Served:
    def __init__(self, port, project):
        self.port = port
        self.project = project

    def post(self, body, content_type="application/json", path="/graphql", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        sent = {} if content_type is None else {"Content-Type": content_type}
        sent.update(headers or {})
        connection.request("POST", path, body=body.encode(), headers=sent)
        reply = connection.getresponse()
        raw = reply.read()
        connection.close()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw.decode(errors="replace")
        return reply.status, payload

    def bumps(self):
        path = self.project / "bumps.txt"
        return path.read_text().count("bump") if path.exists() else 0


def serve(tmp_path_factory, name, csrf):
    tmp_path = tmp_path_factory.mktemp(name)
    projects = []

    def write_app(project_dir, port):
        projects.append(project_dir)
        (project_dir / "src" / "routes" / "gqlroute.py").write_text(ROUTES)
        (project_dir / "app.py").write_text("from tina4_python.core import run\nif __name__ == '__main__':\n    run()\n")

    env = {
        "TINA4_DEBUG": "false",
        "TINA4_AUTO_MIGRATE": "false",
        "TINA4_SECRET": SECRET,
        "TINA4_API_KEY": API_KEY,
        "TINA4_SESSION_BACKEND": "file",
        "TINA4_CSRF": "true" if csrf else "false",
    }
    process, port = boot_child_server(
        tmp_path, write_app, extra_env=env, log_dir=tmp_path / "logs",
        unset_env=("TINA4_GRAPHQL_ENDPOINT",),
    )
    return process, Served(port, projects[-1])


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    process, served = serve(tmp_path_factory, "gqlroute", csrf=False)
    try:
        yield served
    finally:
        process.terminate()
        process.wait(timeout=15)


@pytest.fixture(scope="module")
def csrf_server(tmp_path_factory):
    process, served = serve(tmp_path_factory, "gqlroute-csrf", csrf=True)
    try:
        yield served
    finally:
        process.terminate()
        process.wait(timeout=15)


def test_a_json_post_with_no_token_runs_the_query(server):
    status, payload = server.post(QUERY)
    assert status == 200, payload
    assert payload == {"data": {"ping": "pong"}}


def test_a_json_mutation_with_no_token_runs(server):
    before = server.bumps()
    status, payload = server.post(MUTATION)
    assert status == 200, payload
    assert payload == {"data": {"bump": True}}
    assert server.bumps() == before + 1


def test_a_charset_parameter_is_still_json(server):
    status, payload = server.post(QUERY, "application/json; charset=utf-8")
    assert (status, payload) == (200, {"data": {"ping": "pong"}})


def test_the_media_type_is_compared_in_any_case(server):
    status, payload = server.post(QUERY, "APPLICATION/JSON")
    assert (status, payload) == (200, {"data": {"ping": "pong"}})


@pytest.mark.parametrize("content_type", [
    "text/plain; application/json",
    "text/plain; x=application/json",
    "application/x-www-form-urlencoded",
    "text/plain",
    "multipart/form-data; boundary=x",
    "application/json-patch+json",
    None,
])
def test_any_other_media_type_is_415_and_the_mutation_does_not_run(server, content_type):
    body = "query=mutation%20%7B%20bump%20%7D" if content_type == "application/x-www-form-urlencoded" else MUTATION
    before = server.bumps()
    status, payload = server.post(body, content_type)
    assert (status, payload) == (415, JSON_REQUIRED), f"{content_type!r} -> {status} {payload}"
    assert server.bumps() == before, f"{content_type!r} ran the mutation"


def test_variables_reach_the_resolver(server):
    body = json.dumps({"query": "query ($w: String) { echo(word: $w) }", "variables": {"w": "hi"}})
    assert server.post(body) == (200, {"data": {"echo": "hi"}})


def test_the_request_is_in_the_resolver_context(server):
    assert server.post(json.dumps({"query": "{ sawRequest }"})) == (200, {"data": {"sawRequest": True}})


def test_malformed_json_is_an_error_envelope(server):
    status, payload = server.post("{not json")
    assert (status, payload) == (200, {"data": None, "errors": [{"message": "Invalid JSON in request body"}]})


def test_a_path_without_a_leading_slash_is_served_from_root(server):
    assert server.post(json.dumps({"query": "{ where }"}), path="/api/graphql") == (200, {"data": {"where": "api"}})


def test_secure_chained_on_the_route_requires_a_token(server):
    body = json.dumps({"query": "{ secret }"})
    status, _ = server.post(body, path="/locked/graphql")
    assert status == 401
    assert server.post(body, path="/locked/graphql", headers={"Authorization": f"Bearer {API_KEY}"}) == (
        200, {"data": {"secret": "s3cret"}})


def test_the_last_of_no_auth_and_secure_wins(server):
    status, _ = server.post("{}", path="/plain/noauth-then-secure")
    assert status == 401
    status, _ = server.post("{}", path="/plain/secure-then-noauth")
    assert status == 200


@pytest.mark.parametrize("headers", [{}, {"X-Form-Token": "not-a-real-token"}], ids=["no-token", "bad-token"])
def test_with_csrf_on_a_post_without_a_valid_token_is_403(csrf_server, headers):
    before = csrf_server.bumps()
    status, payload = csrf_server.post(MUTATION, headers=headers)
    assert status == 403, payload
    assert csrf_server.bumps() == before, "the mutation ran without a CSRF token"


def test_with_csrf_on_an_api_client_bearer_still_gets_through(csrf_server):
    before = csrf_server.bumps()
    status, payload = csrf_server.post(MUTATION, headers={"Authorization": f"Bearer {API_KEY}"})
    assert (status, payload) == (200, {"data": {"bump": True}})
    assert csrf_server.bumps() == before + 1
