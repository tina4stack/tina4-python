# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Concurrent access regression tests for the SQLite DocStore backend."""

import threading

from tina4_python.docstore import SqliteDatabase


def test_sqlite_docstore_concurrent_reads_and_writes(tmp_path):
    """Route handlers run on worker threads; one shared connection must be safe."""
    db = SqliteDatabase(str(tmp_path / "store.db"))
    try:
        items = db.get_collection("items")
        items.insert_many(
            [{"_id": f"{i:024x}", "name": f"item {i}", "n": i} for i in range(100)]
        )

        # Negative case: a missing document still reads back as None.
        assert items.find_one({"_id": "ffffffffffffffffffffffff"}) is None

        errors = []

        def reader():
            for _ in range(80):
                try:
                    collection = db.get_collection("items")
                    row = collection.find_one({"_id": f"{7:024x}"})
                    assert row is not None and row["n"] == 7
                    docs = list(collection.find({}))
                    assert len(docs) >= 100
                    assert collection.count_documents({}) >= 100
                except Exception as error:  # noqa: BLE001 - collected for the assertion below
                    errors.append(f"reader: {type(error).__name__}: {error}")

        def writer(writer_id):
            for index in range(80):
                key = f"{10000 + writer_id * 1000 + index:024x}"
                try:
                    collection = db.get_collection("items")
                    collection.insert_one({"_id": key, "n": index, "owner": writer_id})
                    assert collection.find_one({"_id": key})["n"] == index
                    result = collection.update_one({"_id": key}, {"$set": {"n": index + 1}})
                    assert result.modified_count == 1
                    assert collection.find_one({"_id": key})["n"] == index + 1
                    assert collection.delete_one({"_id": key}).deleted_count == 1
                except Exception as error:  # noqa: BLE001 - collected for the assertion below
                    errors.append(f"writer: {type(error).__name__}: {error}")

        threads = [threading.Thread(target=reader) for _ in range(6)]
        threads += [threading.Thread(target=writer, args=(writer_id,)) for writer_id in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert items.count_documents({}) == 100
        assert items.find_one({"_id": f"{7:024x}"})["n"] == 7
    finally:
        db.close()
