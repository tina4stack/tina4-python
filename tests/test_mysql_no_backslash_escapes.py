# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MySQL parameters under the NO_BACKSLASH_ESCAPES SQL mode.

With NO_BACKSLASH_ESCAPES in the session's sql_mode a MySQL server reads a
backslash inside a string as a plain character. A driver that escapes a quote
as \\' whatever the mode (mysql2 <= 3.24.6 in Node did, GHSA-f763-mv98-7rv9)
lets a bound value end the string early. mysql-connector-python formats
parameters on the client too, but it follows the server's mode (both its C
extension and its pure-Python path double the quote instead), so the adapter is
safe; this file keeps it that way.

Every value goes in and out through Tina4's normal parameterised calls
(Database.insert / execute / fetch / fetch_one) on a real MySQL with
NO_BACKSLASH_ESCAPES set on the session, and must come back byte for byte,
matching only its own row. The same checks run again in the default mode.
Parity with tina4-nodejs/test/mysqlNoBackslashEscapes.test.ts.

NO MOCKS: the lab's / CI's real MySQL (TINA4_TEST_MYSQL_*). One connection
(pool=0), so the session mode set first is the one every statement sees.

Mutation-proof: make MySQLAdapter.execute/fetch interpolate the parameters
itself with quote-as-backslash-quote escaping (what mysql2 3.24.6 did) and every
NO_BACKSLASH_ESCAPES case below goes RED - the quote values match every row or
fail to parse, and the backslash values come back doubled.
"""
import os
import socket

import pytest

from tina4_python.database import Database

_MYSQL = dict(
    host=os.environ.get("TINA4_TEST_MYSQL_HOST", "127.0.0.1"),
    port=int(os.environ.get("TINA4_TEST_MYSQL_PORT", "3306")),
    user=os.environ.get("TINA4_TEST_MYSQL_USERNAME", "tina4"),
    pwd=os.environ.get("TINA4_TEST_MYSQL_PASSWORD", "tina4"),
    db=os.environ.get("TINA4_TEST_MYSQL_DB", "tina4_test"),
)

TABLE = "_tina4_test_nbe"

VALUES = [
    "x' OR 1=1 -- ",
    "x\\' OR 1=1 -- ",
    "x' OR '1'='1",
    "ends with a backslash\\",
    "C:\\temp\\new",
    "it's",
]


def _reachable(host, port) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2.0):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _reachable(_MYSQL["host"], _MYSQL["port"]),
    reason=f"[needs:mysql] no reachable MySQL at {_MYSQL['host']}:{_MYSQL['port']} (set TINA4_TEST_MYSQL_*)",
)


@pytest.fixture(params=[True, False], ids=["no_backslash_escapes", "default_mode"])
def db(request):
    database = Database(
        f"mysql://{_MYSQL['host']}:{_MYSQL['port']}/{_MYSQL['db']}",
        _MYSQL["user"], _MYSQL["pwd"], pool=0,
    )
    if request.param:
        database.execute("SET SESSION sql_mode = CONCAT(@@SESSION.sql_mode, ',NO_BACKSLASH_ESCAPES')")
    mode = database.fetch_one("SELECT @@SESSION.sql_mode AS v")["v"]
    assert ("NO_BACKSLASH_ESCAPES" in mode) is request.param, mode
    database.execute(f"DROP TABLE IF EXISTS {TABLE}")
    database.execute(f"CREATE TABLE {TABLE} (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(200) NOT NULL)")
    database.insert(TABLE, {"name": "alice"})
    database.insert(TABLE, {"name": "bob"})
    database.commit()
    yield database
    try:
        database.execute(f"DROP TABLE IF EXISTS {TABLE}")
        database.commit()
    finally:
        database.close()


@pytest.mark.parametrize("value", VALUES)
def test_a_quote_or_backslash_value_matches_no_other_row(db, value):
    rows = db.fetch(f"SELECT id, name FROM {TABLE} WHERE name = ?", [value]).records
    assert rows == []


@pytest.mark.parametrize("value", VALUES)
def test_a_quote_or_backslash_value_is_stored_exactly(db, value):
    written = db.insert(TABLE, {"name": value})
    db.commit()
    row_id = written.last_id or db.get_last_id()
    stored = db.fetch_one(f"SELECT name FROM {TABLE} WHERE id = ?", [row_id])
    assert stored["name"] == value
    matched = db.fetch(f"SELECT id FROM {TABLE} WHERE name = ?", [value]).records
    assert [int(r["id"]) for r in matched] == [int(row_id)]


def test_an_update_filter_value_cannot_widen_the_where(db):
    db.execute(f"UPDATE {TABLE} SET name = ? WHERE name = ?", ["changed", "nobody' OR 1=1 -- "])
    db.commit()
    names = sorted(r["name"] for r in db.fetch(f"SELECT name FROM {TABLE}").records)
    assert names == ["alice", "bob"]
