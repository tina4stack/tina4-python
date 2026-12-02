# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Database URL query options -- ADR-0113 (tina4-nodejs#229, Feature 4 decision 4).

A database URL's query string is connection options: parsed once by the
shared URL rule, handed to the driver or refused before connecting, never part
of the database name and never silently dropped. Before this, Python dropped
the query for PostgreSQL, MySQL and MSSQL, so `?sslmode=require` connected in
plain text.

The SAME case names are proven in all four frameworks; the shared fixture is
tina4-documentation/plan/v3/fixtures/database_url_options_contract.json.

Real engines only, no mocks. The pure cases point a URL at 127.0.0.1:1 (a
closed port): the refusal must come from the option check, before any socket
is opened. The live cases use the same env contract as the migration and
provider suites (TINA4_TEST_PG_* / TINA4_TEST_MYSQL_* / TINA4_TEST_MSSQL_*,
TINA4_TEST_FIREBIRD_URL).
"""
from __future__ import annotations

import os
import socket
from urllib.parse import quote

import pytest

from tina4_python.database import Database
from tina4_python.database.database_url import DatabaseUrl

PG_HOST = os.environ.get("TINA4_TEST_PG_HOST", "127.0.0.1")
PG_PORT = int(os.environ.get("TINA4_TEST_PG_PORT", "55432"))
PG_USER = os.environ.get("TINA4_TEST_PG_USERNAME", "tina4")
PG_PASS = os.environ.get("TINA4_TEST_PG_PASSWORD", "tina4")
PG_DB = os.environ.get("TINA4_TEST_PG_DB", "tina4_py")

MYSQL_HOST = os.environ.get("TINA4_TEST_MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.environ.get("TINA4_TEST_MYSQL_PORT", "3306"))
MYSQL_USER = os.environ.get("TINA4_TEST_MYSQL_USERNAME", "tina4")
MYSQL_PASS = os.environ.get("TINA4_TEST_MYSQL_PASSWORD", "tina4")
MYSQL_DB = os.environ.get("TINA4_TEST_MYSQL_DB", "tina4_test")

MSSQL_HOST = os.environ.get("TINA4_TEST_MSSQL_HOST", "127.0.0.1")
MSSQL_PORT = int(os.environ.get("TINA4_TEST_MSSQL_PORT", "1433"))
MSSQL_USER = os.environ.get("TINA4_TEST_MSSQL_USERNAME", "sa")
MSSQL_PASS = os.environ.get("TINA4_TEST_MSSQL_PASSWORD", "TinaSQL123!Secure")
MSSQL_DB = os.environ.get("TINA4_TEST_MSSQL_DB", "tina4_test")

FIREBIRD_URL = os.environ.get("TINA4_TEST_FIREBIRD_URL")

# A value that must never appear in any message: option values can be secrets.
SENTINEL = "s3ntinel-0ption-Va1ue"
# A closed port: a refusal that reaches the network would say "connection
# refused" instead of naming the option.
CLOSED = "127.0.0.1:1"


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2.0):
            return True
    except OSError:
        return False


needs_pg = pytest.mark.skipif(
    not _reachable(PG_HOST, PG_PORT),
    reason=f"[needs:postgres] no reachable PostgreSQL at {PG_HOST}:{PG_PORT} (set TINA4_TEST_PG_*)",
)
needs_mysql = pytest.mark.skipif(
    not _reachable(MYSQL_HOST, MYSQL_PORT),
    reason=f"[needs:mysql] no reachable MySQL at {MYSQL_HOST}:{MYSQL_PORT} (set TINA4_TEST_MYSQL_*)",
)
needs_mssql = pytest.mark.skipif(
    not _reachable(MSSQL_HOST, MSSQL_PORT),
    reason=f"[needs:mssql] no reachable MSSQL at {MSSQL_HOST}:{MSSQL_PORT} (set TINA4_TEST_MSSQL_*)",
)
needs_firebird = pytest.mark.skipif(
    not FIREBIRD_URL, reason="[needs:firebird] TINA4_TEST_FIREBIRD_URL not set (needs a live Firebird)"
)


def _refusal(url: str) -> str:
    """The message the first use of Database(url) raises. It must raise.

    Database connects lazily, on the first borrow, so the refusal surfaces on
    the first statement.
    """
    db = Database(url, pool=0)
    try:
        with pytest.raises(Exception) as info:
            db.fetch_one("SELECT 1")
    finally:
        try:
            db.close()
        except Exception:
            pass
    return str(info.value)


def _pg(query: str) -> Database:
    return Database(f"postgresql://{PG_HOST}:{PG_PORT}/{PG_DB}?{query}", PG_USER, PG_PASS, pool=0)


def _mysql(query: str) -> Database:
    return Database(f"mysql://{MYSQL_HOST}:{MYSQL_PORT}/{MYSQL_DB}?{query}", MYSQL_USER, MYSQL_PASS, pool=0)


def _mssql(query: str) -> Database:
    return Database(f"mssql://{MSSQL_HOST}:{MSSQL_PORT}/{MSSQL_DB}?{query}", MSSQL_USER, MSSQL_PASS, pool=0)


def _scalar(db: Database, sql: str):
    row = db.fetch_one(sql)
    assert row is not None, sql
    return next(iter(row.values()))


# ── query-is-options-not-database ───────────────────────────────────────────

def test_query_string_never_reaches_the_database_name():
    cases = {
        "mssql://u:p@db.example:1433/sales?encrypt=true&readOnlyIntent=true": ("mssql", "sales"),
        "sqlserver://u:p@db.example/sales?trustServerCertificate=true": ("mssql", "sales"),
        "postgres://u:p@db.example:5432/sales?sslmode=require": ("postgres", "sales"),
        "mysql://u:p@db.example/sales?charset=utf8mb4": ("mysql", "sales"),
        "firebird://u:p@db.example:3050//var/lib/firebird/sales.fdb?charset=NONE": ("firebird", "/var/lib/firebird/sales.fdb"),
    }
    for url, (engine, database) in cases.items():
        parsed = DatabaseUrl(url)
        assert parsed.engine == engine, url
        assert parsed.database == database, url
        assert "?" not in parsed.dsn(), url
        assert parsed.options, url
    # A `?` inside the password is the password, not the query.
    parsed = DatabaseUrl("postgres://u:pa?ss@db.example/sales")
    assert parsed.password == "pa?ss"
    assert parsed.database == "sales"
    assert parsed.options == {}


def test_query_options_are_percent_decoded_in_order():
    parsed = DatabaseUrl("postgres://u:p@h/db?b=1&&a=x%20y&a=z+w&flag&k%3Dey=v%26al")
    assert list(parsed.options) == ["b", "a", "flag", "k=ey"]
    assert parsed.options["a"] == ["x y", "z+w"]  # decoded once; `+` stays `+`
    assert parsed.options["b"] == ["1"]
    assert parsed.options["flag"] == [""]
    assert parsed.options["k=ey"] == ["v&al"]
    # sqlite keeps its raw path; it has no options.
    assert DatabaseUrl("sqlite:///data/app.db").options == {}
    # A `%` not followed by two hex digits is refused, and the URL is not echoed.
    for bad in ("?a=%zz", "?a=50%", "?%G1=x"):
        with pytest.raises(ValueError) as info:
            DatabaseUrl(f"postgres://u:{SENTINEL}@h/db{bad}")
        assert "malformed percent-encoding in the query" in str(info.value)
        assert SENTINEL not in str(info.value)


# ── unknown-option-refused ──────────────────────────────────────────────────

def test_unsupported_option_is_refused_without_echoing_its_value():
    refusals = {
        f"mysql://u:p@{CLOSED}/db?bogus={SENTINEL}": "unsupported option 'bogus' for mysql (supported: charset)",
        f"mssql://u:p@{CLOSED}/db?readOnlyIntent={SENTINEL}":
            "unsupported option 'readOnlyIntent' for mssql (supported: encrypt, trustServerCertificate)",
        f"mssql://u:p@{CLOSED}/db?encrypt={SENTINEL}":
            "invalid value for option 'encrypt' for mssql (expected: true, false)",
        f"firebird://u:p@{CLOSED}//db.fdb?driver={SENTINEL}": "unsupported option 'driver' for firebird (supported: charset)",
        # PostgreSQL: libpq validates its own keywords and refuses an unknown one.
        f"postgres://u:p@{CLOSED}/db?bogus={SENTINEL}": "bogus",
    }
    for url, expected in refusals.items():
        message = _refusal(url)
        assert expected in message, (url, message)
        assert SENTINEL not in message, (url, message)
        assert "refused" not in message.lower(), (url, message)  # never reached the socket


def test_repeated_option_is_refused():
    for url, key in (
        (f"mysql://u:p@{CLOSED}/db?charset=latin1&charset=utf8mb4", "charset"),
        (f"postgres://u:p@{CLOSED}/db?application_name=a&application_name=b", "application_name"),
        (f"mssql://u:p@{CLOSED}/db?encrypt=false&encrypt=false", "encrypt"),
    ):
        assert f"option '{key}' is given more than once" in _refusal(url), url


# ── postgres-options-reach-the-server ───────────────────────────────────────

@needs_pg
def test_postgres_application_name_reaches_the_server():
    marker = "a2py-appname-0109"
    db = _pg(f"application_name={quote(marker)}")
    try:
        assert _scalar(db, "SELECT current_setting('application_name') AS v") == marker
    finally:
        db.close()


@needs_pg
def test_postgres_sslmode_require_refuses_a_plaintext_server():
    # The lab and CI PostgreSQL run with ssl=off. Before ADR-0113 the query was
    # dropped and this connected in plain text.
    message = _refusal(f"postgresql://{PG_USER}:{quote(PG_PASS, safe='')}@{PG_HOST}:{PG_PORT}/{PG_DB}?sslmode=require")
    assert "SSL" in message, message
    db = _pg("sslmode=disable")
    try:
        assert _scalar(db, "SELECT 1 AS v") == 1
    finally:
        db.close()


def test_postgres_endpoint_keys_in_query_are_refused():
    for key in ("host", "hostaddr", "port", "dbname", "user", "password", "passfile", "service"):
        message = _refusal(f"postgres://u:p@{CLOSED}/db?{key}={SENTINEL}")
        assert f"option '{key}' is not allowed in the query for postgres (set it in the URL itself)" in message, message
        assert SENTINEL not in message


# ── mysql-charset-reaches-the-server ────────────────────────────────────────

@needs_mysql
def test_mysql_charset_option_sets_the_connection_charset():
    db = _mysql("charset=latin1")
    try:
        assert _scalar(db, "SELECT @@character_set_client AS v") == "latin1"
    finally:
        db.close()


# ── mssql-encrypt-honoured-or-refused ───────────────────────────────────────

@needs_mssql
def test_mssql_database_name_excludes_the_query():
    db = _mssql("trustServerCertificate=true")
    try:
        assert _scalar(db, "SELECT DB_NAME() AS v") == MSSQL_DB
    finally:
        db.close()


@needs_mssql
def test_mssql_encrypt_is_honoured_or_refused_never_ignored():
    # pymssql is a FreeTDS driver: measured, encryption="require" connects
    # UNENCRYPTED to SQL Server 2022. So encrypt=true is refused, never ignored.
    message = _refusal(
        f"mssql://{MSSQL_USER}:{quote(MSSQL_PASS, safe='')}@{MSSQL_HOST}:{MSSQL_PORT}/{MSSQL_DB}"
        "?encrypt=true&trustServerCertificate=true")
    assert "option 'encrypt=true' is not supported by the pymssql driver" in message, message
    # encrypt=false describes what this driver does, and the session agrees.
    db = _mssql("encrypt=false&trustServerCertificate=true")
    try:
        assert _scalar(db, "SELECT encrypt_option AS v FROM sys.dm_exec_connections "
                           "WHERE session_id = @@SPID") == "FALSE"
    finally:
        db.close()


# ── firebird-unknown-option-refused ─────────────────────────────────────────

@needs_firebird
def test_firebird_unknown_option_is_refused():
    base = FIREBIRD_URL.split("?", 1)[0]
    db = Database(f"{base}?charset=UTF8", pool=0)
    try:
        assert _scalar(db, "SELECT 1 AS v FROM RDB$DATABASE") == 1
    finally:
        db.close()
    for key in ("bogus", "driver"):
        message = _refusal(f"{base}?{key}={SENTINEL}")
        assert f"unsupported option '{key}' for firebird (supported: charset)" in message, message
        assert SENTINEL not in message


# ── secret-valued-url-options-are-redacted ──────────────────────────────────

# Every key the shared rule treats as secret-valued: an exact name, or a name
# containing password / secret / token, in any case.
SECRET_KEYS = ("password", "pass", "pwd", "passwd", "sslpassword",
               "api_token", "client_secret", "PGPASSWORD")


@pytest.fixture
def shown(caplog, capfd):
    """Everything a human could see: log records and fd-level stdout/stderr."""
    import logging
    caplog.set_level(logging.DEBUG)

    def read() -> str:
        out, err = capfd.readouterr()
        return "\n".join([caplog.text, out, err])

    return read


@needs_pg
def test_secret_valued_url_options_are_redacted_everywhere(monkeypatch, tmp_path, shown):
    import json

    from tina4_python.core.server import _auto_migrate_on_startup
    from tina4_python.database.database_url import redact_url
    from tina4_python.mcp import McpServer
    from tina4_python.mcp.tools import register_dev_tools

    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "000001_secret_option_probe.sql").write_text("SELECT 1;\n", encoding="utf-8")
    monkeypatch.setenv("TINA4_AUTO_MIGRATE", "true")
    monkeypatch.chdir(tmp_path)  # the runner reads ./migrations
    # The boot line that names the configured URL is a DEBUG line.
    from tina4_python.debug import Log
    monkeypatch.setenv("TINA4_LOG_LEVEL", "DEBUG")
    Log.reset()

    for key in SECRET_KEYS:
        url = (f"postgresql://{PG_USER}:{quote(PG_PASS, safe='')}@{PG_HOST}:{PG_PORT}/{PG_DB}"
               f"?{key}={SENTINEL}&sslmode=require")

        # The one redaction primitive: the value goes, the key and the other
        # options stay readable.
        redacted = redact_url(url)
        assert SENTINEL not in redacted, (key, redacted)
        assert f"{key}=***" in redacted, (key, redacted)
        assert "sslmode=require" in redacted, (key, redacted)

        # The value object's displays.
        parsed = DatabaseUrl(url)
        for display in (repr(parsed), str(parsed), parsed.to_safe_string()):
            assert SENTINEL not in display, (key, display)

        # The real error from a real connect against the lab PostgreSQL (TLS
        # off, so sslmode=require fails; `password` is refused before it).
        message = _refusal(url)
        assert SENTINEL not in message, (key, message)

        # The boot log: startup migrations against the same URL.
        monkeypatch.setenv("TINA4_DATABASE_URL", url)
        _auto_migrate_on_startup()
        logged = shown()
        assert "could not connect to postgresql://" in logged, logged
        assert "sslmode=require" in logged, logged
        assert SENTINEL not in logged, (key, logged)

        # The dev MCP env listing, through the real JSON-RPC dispatch.
        server = McpServer("/__dev/mcp-secret-options")
        register_dev_tools(server)
        reply = server.handle_message(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "env_list", "arguments": {}},
        }))
        assert SENTINEL not in reply, (key, reply)
        listed = json.loads(json.loads(reply)["result"]["content"][0]["text"])
        assert f"{key}=***" in listed["TINA4_DATABASE_URL"], listed["TINA4_DATABASE_URL"]
        assert "sslmode=require" in listed["TINA4_DATABASE_URL"], listed["TINA4_DATABASE_URL"]
