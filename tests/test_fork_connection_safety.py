"""A forked process never uses a database connection it inherited (ADR-0074).

A pre-fork server (gunicorn --preload) or any os.fork() / multiprocessing fork
copies the parent's open connections into the child, sockets included. Without a
guard the child's statement ran on the PARENT's server session: inside the
parent's open transaction, so the parent's rollback undid the child's committed
write. And when the child exited, MySQL's driver sent its goodbye (COM_QUIT) on
that same session, so the parent's next statement failed.

The contract: the child leaves inherited connections (never uses them, never
closes them) and opens its own; the parent's transaction and session are
untouched, before and after the child exits.

NO MOCKS: tests/fork_probe.py runs in its own interpreter against a real engine;
the parent opens and uses a connection, opens a transaction, forks; the child
writes and commits, then exits with a full interpreter shutdown; the parent
rolls back and keeps working. Rows are read on a fresh connection.
"""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from db_engine_matrix import engines

PROBE = Path(__file__).resolve().parent / "fork_probe.py"

DDL = {
    "postgres": "CREATE TABLE {t} (id SERIAL PRIMARY KEY, note VARCHAR(100) NOT NULL)",
    "mysql": "CREATE TABLE {t} (id INT AUTO_INCREMENT PRIMARY KEY, note VARCHAR(100) NOT NULL) ENGINE=InnoDB",
}


def _cases():
    out = []
    for name, url, user, password in engines():
        if name not in DDL:
            continue
        for pool in ("0", "default"):
            out.append(pytest.param((name, url, user, password, pool), id=f"{name}-pool-{pool}"))
    return out


@pytest.mark.skipif(not hasattr(os, "fork"), reason="[needs:os=posix] os.fork does not exist on this platform")
@pytest.mark.parametrize("case", _cases())
def test_a_forked_child_never_uses_the_parents_connection(case, tmp_path):
    from tina4_python.database import Database
    name, url, user, password, pool = case
    table = f"t4fork_{uuid.uuid4().hex[:10]}"
    setup = Database(url, user, password, pool=0)
    setup.execute(DDL[name].format(t=table))
    setup.commit()
    try:
        env = dict(os.environ, PYTHONPATH=str(PROBE.parent.parent))
        done = subprocess.run([sys.executable, str(PROBE), url, user, password, pool, table],
                              capture_output=True, text=True, timeout=120, env=env)
        assert done.returncode == 0, done.stderr[-2000:]
        report = json.loads(done.stdout.strip().splitlines()[-1])
        assert report["child"] == "ok", report
        assert report["rows"] == ["child, committed"], (
            f"{name}: the child's committed write and the parent's rollback must stay "
            f"independent - got {report['rows']}"
        )
        assert report["parent_after"] == "ok", (
            f"{name}: the parent's session must survive the child's exit - {report['parent_after']}"
        )
    finally:
        setup.execute(f"DROP TABLE {table}")
        setup.commit()
        setup.close()


MEMORY_PROBE = r'''
import os, sys
from tina4_python.database import Database
db = Database("sqlite:///:memory:")
db.execute("CREATE TABLE kept (id INTEGER PRIMARY KEY, note TEXT)")
db.execute("INSERT INTO kept (note) VALUES ('made before the fork')")
db.commit()
pid = os.fork()
if pid == 0:
    rows = db.fetch("SELECT note FROM kept").records
    os._exit(0 if [r["note"] for r in rows] == ["made before the fork"] else 3)
_, status = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(status))
'''


@pytest.mark.skipif(not hasattr(os, "fork"), reason="[needs:os=posix] os.fork does not exist on this platform")
def test_an_in_memory_sqlite_database_is_kept_across_a_fork():
    """The one connection a child keeps: an in-memory database exists only in its
    handle, so leaving it would hand the child an empty database."""
    env = dict(os.environ, PYTHONPATH=str(PROBE.parent.parent))
    done = subprocess.run([sys.executable, "-c", MEMORY_PROBE], capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0, f"child could not read the in-memory database it was forked with: {done.stderr[-1500:]}"
