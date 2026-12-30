# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""How the MySQL adapter connects to MySQL 8: the transport the other three match.

- A server that offers TLS gets a TLS connection. mysql-connector does that by
  default and does not check the certificate.
- A server without TLS still connects, in plaintext.
- A caching_sha2_password login without TLS is refused. The server's RSA key is
  never fetched over plaintext, where anyone on the path could swap it.

NO MOCKS: real MySQL servers. TINA4_TEST_MYSQL_URL is the normal MySQL 8 (it has
TLS). TINA4_TEST_MYSQL_NOTLS_URL and TINA4_TEST_MYSQL_NOTLS_SHA2_URL point at a
second MySQL 8 started without TLS: the first account uses
mysql_native_password, the second caching_sha2_password and must never have
logged in (a completed full login is cached until FLUSH PRIVILEGES or a
restart, and later logins then skip the RSA step). Parity with
tina4-nodejs/test/mysqlNoBackslashEscapes.test.ts, tina4-php's
MySQLTransportTest and tina4-ruby's mysql_transport_spec.

Mutation-proof: pass ``ssl_disabled=True`` in MySQLAdapter.connect and the TLS
case goes RED. The refusal is mysql-connector's own (Tina4 adds no code for it),
so that case is proven by breaking its precondition instead: log the
caching_sha2_password account in once over the server's socket, which caches
it, and the plaintext login succeeds and the case goes RED.
"""
import os

import pytest

from tina4_python.database import Database

CIPHER_SQL = ("SELECT VARIABLE_VALUE AS v FROM performance_schema.session_status "
              "WHERE VARIABLE_NAME = 'Ssl_cipher'")


def _url(name, needs):
    url = os.environ.get(name, "").strip()
    if not url:
        pytest.skip(f"[needs:{needs}] {name} is not configured")
    return url


def _cipher(url):
    db = Database(url, pool=0)
    try:
        return str((db.fetch_one(CIPHER_SQL) or {}).get("v") or "")
    finally:
        db.close()


def test_a_server_that_offers_tls_gets_a_tls_connection():
    assert _cipher(_url("TINA4_TEST_MYSQL_URL", "mysql")) != ""


def test_a_server_without_tls_still_connects_in_plaintext():
    assert _cipher(_url("TINA4_TEST_MYSQL_NOTLS_URL", "mysql-notls")) == ""


def test_caching_sha2_without_tls_is_refused_never_sent_under_a_key_fetched_in_plaintext():
    url = _url("TINA4_TEST_MYSQL_NOTLS_SHA2_URL", "mysql-notls")
    with pytest.raises(Exception) as refused:
        db = Database(url, pool=0)
        try:
            db.fetch_one("SELECT 1 AS one")
        finally:
            db.close()
    message = str(refused.value)
    assert "secure connection" in message or "Access denied" in message, message
