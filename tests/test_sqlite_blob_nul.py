# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A bytes value bound into a SQLite BLOB column round-trips byte for byte.

Guard for the PHP bug where a binary string bound as TEXT came back cut at its
first NUL: silent data loss. Python binds bytes as a BLOB and reads a BLOB back
as bytes, which is the contract the other three frameworks follow. This file
keeps it that way through Database execute/fetch/fetch_one and the ORM
save/find_by_id/load path. Real SQLite file in a temp dir, no doubles.
"""
import os
import shutil
import tempfile

import pytest

from tina4_python.database import Database
from tina4_python.orm import ORM, BlobField, IntegerField, bind_database
from tina4_python.orm import model as orm_model

SMALL = b"\x00\x01\xffab\x00cd\x00"


def _big_payload() -> bytes:
    """64 KiB of random bytes with a NUL at every 7th offset."""
    data = bytearray(os.urandom(65536))
    data[::7] = bytes(len(data[::7]))
    return bytes(data)


PAYLOADS = [pytest.param(SMALL, id="nul-led-9-bytes"), pytest.param(_big_payload(), id="64KiB-with-nuls")]


class BlobNulItem(ORM):
    table_name = "blob_nul_item"
    id = IntegerField(primary_key=True)
    data = BlobField()


@pytest.fixture
def db():
    tmp = tempfile.mkdtemp()
    database = Database(f"sqlite:///{tmp}/blobnul.db")
    database.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, data BLOB)")
    database.execute("CREATE TABLE blob_nul_item (id INTEGER PRIMARY KEY, data BLOB)")
    database.commit()
    bound = orm_model._database  # the ORM test rebinds; put the suite's binding back
    yield database
    orm_model._database = bound
    database.close()
    shutil.rmtree(tmp, ignore_errors=True)


def _assert_stored_as_blob(db, table: str, payload: bytes):
    meta = db.fetch_one(f"SELECT typeof(data) AS t, length(data) AS n FROM {table} WHERE id = 1")
    assert meta["t"] == "blob"
    assert meta["n"] == len(payload)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_database_execute_and_fetch_keep_every_byte(db, payload):
    db.execute("INSERT INTO blobs (id, data) VALUES (?, ?)", [1, payload])
    db.commit()

    one = db.fetch_one("SELECT data FROM blobs WHERE id = ?", [1])
    assert type(one["data"]) is bytes
    assert len(one["data"]) == len(payload)
    assert one["data"] == payload

    rows = db.fetch("SELECT data FROM blobs WHERE id = ?", [1]).records
    assert rows[0]["data"] == payload

    _assert_stored_as_blob(db, "blobs", payload)


@pytest.mark.parametrize("payload", PAYLOADS)
def test_orm_save_and_load_keep_every_byte(db, payload):
    bind_database(db)
    item = BlobNulItem()
    item.id = 1
    item.data = payload
    assert item.save()

    found = BlobNulItem.find_by_id(1)
    assert type(found.data) is bytes
    assert len(found.data) == len(payload)
    assert found.data == payload

    loaded = BlobNulItem()
    assert loaded.load("id = ?", [1])
    assert loaded.data == payload

    _assert_stored_as_blob(db, "blob_nul_item", payload)


def test_plain_text_still_binds_as_text(db):
    # Negative: a str (even one Python would happily store) stays TEXT and
    # matches a TEXT comparison; only bytes become a BLOB.
    db.execute("CREATE TABLE names (id INTEGER PRIMARY KEY, name TEXT)")
    db.execute("INSERT INTO names (id, name) VALUES (?, ?)", [1, "Zoë"])
    db.commit()
    row = db.fetch_one("SELECT name, typeof(name) AS t FROM names WHERE name = ?", ["Zoë"])
    assert row == {"name": "Zoë", "t": "text"}
