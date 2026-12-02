"""A parent that opens and uses a database, then forks (ADR-0074).

Run by tests/test_fork_connection_safety.py in its own interpreter, so the child
exits the way a real pre-fork worker does - sys.exit(), with full interpreter
shutdown - rather than inside pytest. Prints one JSON line:

    {"child": "ok" | "<error>", "rows": [...], "parent_after": "ok" | "<error>"}

    python tests/fork_probe.py <url> <user> <password> <pool|default> <table>
"""
import gc
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tina4_python.database import Database  # noqa: E402

url, user, password, pool_arg, table = sys.argv[1:6]
pool = None if pool_arg == "default" else int(pool_arg)

db = Database(url, user, password, pool=pool)
db.fetch_one(f"SELECT COUNT(*) AS n FROM {table}")        # the parent opens and USES it
db.start_transaction()
db.execute(f"INSERT INTO {table} (note) VALUES (?)", ["parent, rolled back"])

read_end, write_end = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(read_end)
    try:
        db.execute(f"INSERT INTO {table} (note) VALUES (?)", ["child, committed"])
        db.commit()
        outcome = "ok"
    except Exception as error:  # noqa: BLE001 - reported to the parent
        outcome = f"{type(error).__name__}: {error}"
    os.write(write_end, outcome.encode()[:500])
    os.close(write_end)
    gc.collect()
    sys.exit(0)  # a real exit: interpreter shutdown frees what it can

os.close(write_end)
child = os.read(read_end, 1000).decode() or "no report"
os.close(read_end)
os.waitpid(pid, 0)
db.rollback()

try:
    db.fetch_one("SELECT 1 AS one")
    parent_after = "ok"
except Exception as error:  # noqa: BLE001
    parent_after = f"{type(error).__name__}: {error}"

witness = Database(url, user, password, pool=0)
rows = [r.get("note", r.get("NOTE")) for r in witness.fetch(f"SELECT note FROM {table} ORDER BY id", limit=100).records]
witness.close()
db.close()
print(json.dumps({"child": child, "rows": rows, "parent_after": parent_after}))
