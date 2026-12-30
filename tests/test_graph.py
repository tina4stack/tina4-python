# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Contract suite for the graph data layer (Feature 139) — against REAL engines.
"""No mocks. Every live case runs a real connection and real round-trips, and is
PARAMETERISED over every provisioned engine (provider substitutability, exactly
like the relational engine matrix): Ultipa, Neo4j, Memgraph, ArangoDB. Each
engine's URL comes from its own TINA4_TEST_<ENGINE>_URL; an engine whose URL is
unset/unreachable is skipped. Case names match fixtures/graph_contract.json.

Only the raw-query dialect and the cleanup differ per engine (GQL vs Cypher vs
AQL) — the portable node/edge/traverse surface is identical everywhere, which is
the whole point of the layer.
"""
import os
import socket
import time
from urllib.parse import urlparse

import pytest

from tina4_python.graph import GraphDatabase, GraphNode, GraphEdge, GraphResult
from tina4_python.graph.adapter import GraphError, GraphConnectTimeout

LABEL = "T4GraphContractTest"

# Per-engine: env var for the URL, the raw read query (native dialect) that finds
# a node by name, and the cleanup statement for the test label.
_CYPHER_RAW = f"MATCH (n:`{LABEL}`) WHERE n.name = $nm RETURN n.name AS name"
_CYPHER_CLEAN = f"MATCH (n:`{LABEL}`) DETACH DELETE n"
ENGINES = {
    "ultipa": {"env": "TINA4_TEST_ULTIPA_URL", "raw": _CYPHER_RAW, "clean": _CYPHER_CLEAN},
    "neo4j": {"env": "TINA4_TEST_NEO4J_URL", "raw": _CYPHER_RAW, "clean": _CYPHER_CLEAN},
    "memgraph": {"env": "TINA4_TEST_MEMGRAPH_URL", "raw": _CYPHER_RAW, "clean": _CYPHER_CLEAN},
    "arango": {
        "env": "TINA4_TEST_ARANGO_URL",
        "raw": "FOR n IN tina4_nodes FILTER n.name == @nm RETURN {name: n.name}",
        "clean": f"FOR n IN tina4_nodes FILTER '{LABEL}' IN n._labels REMOVE n IN tina4_nodes",
    },
}


def _reachable(url) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=2.0):
            return True
    except OSError:
        return False


def _live_engines():
    live = []
    for name, cfg in ENGINES.items():
        # Ultipa CE's licence forbids hosted environments, GitHub's runners
        # included, so its cases carry ultipa_lab: CI deselects them and the lab
        # (TINA4_TEST_ULTIPA_URL, lab/ultipa) runs them.
        marks = [pytest.mark.ultipa_lab] if name == "ultipa" else []
        url = os.environ.get(cfg["env"])
        if not (url and _reachable(url)):
            marks.append(pytest.mark.skip(
                reason=f"[needs:{name}] {name} not configured/reachable ({cfg['env']})"))
        live.append(pytest.param(name, marks=marks, id=name))
    return live


@pytest.fixture
def graph(request):
    """A connected adapter for the parametrised engine, on a clean slate."""
    cfg = ENGINES[request.param]
    db = GraphDatabase.create(os.environ[cfg["env"]])
    db.execute(cfg["clean"])
    db._t4_raw = cfg["raw"]  # stash the engine's raw read for the raw-query case
    try:
        yield db
    finally:
        db.execute(cfg["clean"])
        db.close()


_engines = pytest.mark.parametrize("graph", _live_engines(), indirect=True)


def live(test):
    """Run a case against every graph engine. The graph_live mark lets CI run these
    in its graph job, where the engines are provisioned, and deselect them from the
    main test job, where they would only skip."""
    return pytest.mark.graph_live(_engines(test))


# ── driver-optional + URL routing run WITHOUT any live engine ───────────────

def test_graph_driver_optional():
    """The core imports with no engine driver; a missing driver raises an
    actionable install error naming the package and command."""
    import importlib
    importlib.import_module("tina4_python.graph")  # pulls in no engine driver
    from tina4_python.graph import adapter as adapter_module
    saved = adapter_module._ENGINE_ADAPTERS["ultipa"]
    adapter_module._ENGINE_ADAPTERS["ultipa"] = (
        "tina4_python.graph.adapters._absent", "X", "tina4-ultipa", "uv add tina4-ultipa")
    try:
        with pytest.raises(GraphError) as excinfo:
            GraphDatabase.create("ultipa://h:60061/g")
        assert "tina4-ultipa" in str(excinfo.value)
    finally:
        adapter_module._ENGINE_ADAPTERS["ultipa"] = saved


def test_graph_connect_by_url_selects_adapter():
    from tina4_python.graph import GraphUrl
    assert GraphUrl("ultipa://h:60061/g").engine == "ultipa"
    assert GraphUrl("neo4j://h/db").engine == "bolt"
    assert GraphUrl("memgraph://h/db").engine == "bolt"
    assert GraphUrl("arango://h/db").engine == "arango"
    with pytest.raises(ValueError):
        GraphUrl("mysql://h/db")


# ── the portable core + raw pass-through, per LIVE engine ───────────────────

@live
def test_graph_connect_by_url_live(graph):
    assert graph is not None


@live
def test_graph_add_node(graph):
    node = graph.add_node(LABEL, {"name": "Ada", "age": 36})
    assert isinstance(node, GraphNode)
    assert node.id is not None and LABEL in node.labels
    assert node.properties["name"] == "Ada" and node.properties["age"] == 36


@live
def test_graph_add_edge(graph):
    a = graph.add_node(LABEL, {"name": "Ada"})
    b = graph.add_node(LABEL, {"name": "Bob"})
    edge = graph.add_edge(a.id, b.id, "KNOWS", {"since": 2020})
    assert isinstance(edge, GraphEdge)
    assert edge.id is not None and edge.type == "KNOWS"
    assert edge.from_id == a.id and edge.to_id == b.id
    assert edge.properties["since"] == 2020


@live
def test_graph_get_node_roundtrip_and_miss(graph):
    a = graph.add_node(LABEL, {"name": "Ada", "age": 36})
    got = graph.get_node(a.id)
    assert got.properties["name"] == "Ada" and got.properties["age"] == 36
    tmp = graph.add_node(LABEL, {"x": 1})
    graph.delete_node(tmp.id)
    assert graph.get_node(tmp.id) is None  # a miss is not an error


@live
def test_graph_update_delete_node(graph):
    a = graph.add_node(LABEL, {"name": "Ada", "age": 36})
    graph.update_node(a.id, {"name": "Ada Lovelace", "city": "London"})
    updated = graph.get_node(a.id)
    assert updated.properties["name"] == "Ada Lovelace"
    assert updated.properties["city"] == "London"
    assert updated.properties["age"] == 36  # merge, not replace
    graph.delete_node(a.id)
    assert graph.get_node(a.id) is None


@live
def test_graph_update_node_adds_several_new_keys(graph):
    # Ultipa 6.3 refused a SET of two or more keys a node lacks when the same
    # statement returned properties(n) ("write conflict"); the update must land.
    a = graph.add_node(LABEL, {"name": "Grace"})
    out = graph.update_node(a.id, {"city": "New York", "born": 1906, "navy": True})
    assert out is not None and out.id == a.id and out.properties["city"] == "New York"
    got = graph.get_node(a.id).properties
    assert (got["name"], got["city"], got["born"], got["navy"]) == ("Grace", "New York", 1906, True)
    graph.delete_node(a.id)


@live
def test_graph_neighbors(graph):
    a = graph.add_node(LABEL, {"name": "Ada"})
    b = graph.add_node(LABEL, {"name": "Bob"})
    graph.add_edge(a.id, b.id, "KNOWS", {})
    out = {n.id for n in graph.neighbors(a.id, direction="out", edge_type="KNOWS")}
    assert b.id in out and a.id not in out
    assert graph.neighbors(a.id, edge_type="NOPE") == []  # unmatched → empty


@live
def test_graph_traverse_depth(graph):
    a = graph.add_node(LABEL, {"name": "A"})
    b = graph.add_node(LABEL, {"name": "B"})
    c = graph.add_node(LABEL, {"name": "C"})
    graph.add_edge(a.id, b.id, "KNOWS", {})
    graph.add_edge(b.id, c.id, "KNOWS", {})
    reached = {n.id for n in graph.traverse(a.id, depth=2, direction="out", edge_type="KNOWS")}
    assert b.id in reached and c.id in reached  # 2 hops reach both


@live
def test_graph_raw_query_bound_params(graph):
    graph.add_node(LABEL, {"name": "Bob"})
    result = graph.query(graph._t4_raw, {"nm": "Bob"})
    assert isinstance(result, GraphResult)
    assert len(result) >= 1 and result.records[0]["name"] == "Bob"


@live
def test_graph_write_fails_loud(graph):
    with pytest.raises(GraphError):
        graph.execute("THIS IS NOT A VALID STATEMENT")
    assert graph.get_error() is not None


# No engine is dialled (the host is a black hole), so the gate is the driver,
# not an engine URL: graph_live sends it to the graph job, which installs the
# graph extra (tina4-ultipa included). It used to skip unless an Ultipa URL was
# set, which CI never sets, so it ran nowhere but the lab.
@pytest.mark.graph_live
def test_graph_connect_timeout(monkeypatch):
    """An unreachable host throws GraphConnectTimeout within the bound, naming
    host and port (mirrors the relational connect-timeout contract)."""
    monkeypatch.setenv("TINA4_GRAPH_CONNECT_TIMEOUT", "2")
    started = time.monotonic()
    with pytest.raises(GraphConnectTimeout) as excinfo:
        # 10.255.255.1 completes no handshake — a real black hole, not a refusal.
        GraphDatabase.create("ultipa://admin:x@10.255.255.1:60071/default").get_node("x")
    elapsed = time.monotonic() - started
    assert elapsed < 6
    assert "10.255.255.1" in str(excinfo.value) and "60071" in str(excinfo.value)


# Needs python-arango, not a server: graph_live sends it to the graph job, which
# installs the graph extra. The main job deselects it instead of skipping it.
@pytest.mark.graph_live
@pytest.mark.parametrize("target", ["black-hole", "refusing-listener"])
def test_arango_connect_honours_the_bound(monkeypatch, target):
    """The Arango connect gives up within TINA4_GRAPH_CONNECT_TIMEOUT.

    python-arango retries a failed request three times with a 1s/2s/4s backoff
    (urllib3), and its host resolver tries the host three times more, so a down
    server held a connect for ~18s against a refusing port and over 50s against
    a black hole whatever the bound said. MEASURED on Windows 2026-12-04: 21s
    per case in the credential-redaction suite.
    """
    import socket
    import threading

    monkeypatch.setenv("TINA4_GRAPH_CONNECT_TIMEOUT", "2")
    if target == "black-hole":
        host, port = "10.255.255.1", 60072  # completes no handshake
    else:
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(64)
        host, port = server.getsockname()

        def refuse():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                conn.close()

        threading.Thread(target=refuse, daemon=True).start()
    started = time.monotonic()
    try:
        with pytest.raises(GraphConnectTimeout) as excinfo:
            GraphDatabase.create(f"arango://root:x@{host}:{port}/_system")
    finally:
        if target != "black-hole":
            server.close()
    elapsed = time.monotonic() - started
    assert elapsed < 6, f"the Arango connect took {elapsed:.1f}s against a 2s bound"
    assert host in str(excinfo.value) and str(port) in str(excinfo.value)
