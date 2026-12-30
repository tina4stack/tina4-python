# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""DocStore - one SQLite connection, many worker threads (issue #424).

The server runs a sync route handler on a worker thread, so two requests can
be inside the docstore at the same time. The SQLite backend shares ONE
sqlite3.Connection between every collection and thread (check_same_thread=False
lets it be shared, and gives nothing more). Before the fix a second thread's
execute()/commit() could land in the middle of the first thread's cursor, and
the reader got sqlite3.InterfaceError, a JSONDecodeError, or another statement's
row.

Each test here fails on the pre-fix code: the threads meet at a barrier first,
so they collide inside the same statement group instead of running one after
another.
"""
import threading

import pytest

from tina4_python.docstore import SqliteDatabase


READERS = 12
READ_ROUNDS = 100


@pytest.fixture
def db(tmp_path):
    """A file-backed store - the default, and the one that shares the connection."""
    database = SqliteDatabase(str(tmp_path / "docstore.db"))
    yield database
    database.close()


def _run_threads(targets):
    """Start every target on one barrier, join them all, return the exceptions."""
    errors = []
    barrier = threading.Barrier(len(targets))

    def run(target):
        barrier.wait()
        try:
            target()
        except Exception as error:  # the test asserts this list is empty
            errors.append(f"{type(error).__name__}: {error}")

    threads = [threading.Thread(target=run, args=(target,)) for target in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a worker thread did not finish"
    return errors


def test_concurrent_readers_see_the_stored_rows(db):
    """12 threads read the same rows at once - every read is exact or the test fails.

    This is the issue's own reproduction: find_one() and a full find() while the
    other threads do the same. Pre-fix it records InterfaceError, JSONDecodeError
    and AssertionError (another row came back).
    """
    items = db.get_collection("items")
    items.insert_many([
        {"_id": f"{i:024x}", "name": f"item {i}", "n": i} for i in range(200)
    ])

    def reader():
        for _ in range(READ_ROUNDS):
            assert db.get_collection("items").find_one({"_id": f"{7:024x}"})["n"] == 7
            assert len(list(db.get_collection("items").find({}))) == 200

    assert _run_threads([reader] * READERS) == []


def test_concurrent_update_one_counts_every_increment(db):
    """Concurrent read-modify-write: no increment is lost and no call fails.

    $inc is read-then-write in this backend (SELECT the document, $inc it,
    UPDATE it back). Unless the lock is held across both halves two threads
    read the same value and one increment disappears.
    """
    counters = db.get_collection("counters")
    counters.insert_one({"_id": "hits", "n": 0})
    per_thread = 50

    def bump():
        for _ in range(per_thread):
            counters.update_one({"_id": "hits"}, {"$inc": {"n": 1}})

    assert _run_threads([bump] * READERS) == []
    assert counters.find_one({"_id": "hits"})["n"] == READERS * per_thread


def test_readers_and_writers_together_never_see_a_half_document(db):
    """A writer replaces a document while readers read it: only whole documents.

    The two shapes have different lengths, the case that used to surface as a
    JSONDecodeError when a reader met the connection mid-write.
    """
    docs = db.get_collection("docs")
    docs.insert_one({"_id": "doc", "shape": "short"})
    writes = 100

    def writer():
        for i in range(writes):
            long = i % 2 == 0
            docs.replace_one(
                {"_id": "doc"},
                {"_id": "doc", "shape": "long" if long else "short", "pad": "x" * (40 if long else 0)},
            )

    def reader():
        for _ in range(writes):
            doc = docs.find_one({"_id": "doc"})
            assert doc is not None and doc["shape"] in ("short", "long")

    assert _run_threads([writer] + [reader] * 4) == []


def test_a_single_thread_still_sees_its_own_writes(db):
    """Negative control for the lock: the ordinary path is unchanged."""
    notes = db.get_collection("notes")
    notes.insert_one({"_id": "a", "text": "one"})
    notes.update_one({"_id": "a"}, {"$set": {"text": "two"}})
    assert notes.find_one({"_id": "a"})["text"] == "two"
    assert notes.count_documents({}) == 1
    assert notes.delete_one({"_id": "a"}).deleted_count == 1
    assert notes.find_one({"_id": "a"}) is None
