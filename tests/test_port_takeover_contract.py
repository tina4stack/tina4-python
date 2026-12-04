# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real-process conformance for identity-checked port takeover (feature 129).

`tina4 serve` reclaims a busy port so a restart does not fail with "address
already in use". Before TAKEOVER-DEC-01/02/03 both takeover paths SIGTERM'd
WHATEVER held the port -- a foreign dev server, a database, a stray listener --
with no check that the victim was a Tina4 dev server. This suite pins the fix.

NO MOCKS. Every case starts a REAL child process that binds a REAL port and
asserts the outcome BY PID: a foreign holder must still be alive afterwards; a
Tina4 holder must be gone. The Tina4 holder records its identity through the REAL
framework `write_pidfile` (the same call the dev server makes for itself).

Mutation proof: delete the identity gate in
`tina4_python/core/port_takeover.take_over_port` (kill every selectable holder,
not just PID-file-confirmed ones) and `test_a_foreign_holder_is_not_killed...`
and `test_the_runtime_path_also_spares_a_foreign_holder` go RED -- the foreign
child gets SIGTERM'd. Restore it and they pass.
"""

import os
import socket
import subprocess
import sys
import time

import pytest

from conftest import kill_process_tree, spawn_kwargs
from tina4_python.core.port_takeover import (
    take_over_port,
    write_pidfile,
    KILLED,
    NOTHING,
    REFUSED_FOREIGN,
    REFUSED_OPTOUT,
    REFUSED_PROD,
)

# A child that binds a real port and (for the Tina4 case) writes the real PID
# file, then blocks. Its own PID is what the identity check must match.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CHILD = r"""
import sys, socket, time
sys.path.insert(0, {repo!r})
port = int(sys.argv[1]); base = sys.argv[2]; tina4 = sys.argv[3] == "1"
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port)); s.listen(5)
if tina4:
    from tina4_python.core.port_takeover import write_pidfile
    write_pidfile(port, base)   # REAL framework identity write, records this PID
import os
sys.stdout.write("READY %d\n" % os.getpid()); sys.stdout.flush()
time.sleep(60)
""".format(repo=_REPO_ROOT)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _listening(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def _wait_exit(proc: subprocess.Popen, timeout: float = 3.0) -> bool:
    """True once *proc* has terminated. poll() reaps it, so a SIGTERM'd child
    is not mistaken for alive as an un-reaped zombie (os.kill(pid, 0) would)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return proc.poll() is not None


class _Reaper:
    """Kill everything this suite spawned -- leave NOTHING on the lab."""

    def __init__(self):
        self.procs: list[subprocess.Popen] = []

    def spawn(self, port: int, base_dir: str, tina4: bool) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", _CHILD, str(port), base_dir, "1" if tina4 else "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **spawn_kwargs(new_session=True),
        )
        self.procs.append(proc)
        # The child prints READY only once it holds the port (and, for a Tina4
        # child, has written its PID file), so takeover sees a consistent state.
        # Wait on that line, not on connect probes: the child never accepts, so
        # each probe stays in its listen backlog, and on Windows a full backlog
        # (5) refuses every later probe (measured: "never bound" while netstat
        # showed it LISTENING with five probes queued).
        # READY carries the child's own PID. On Windows a venv's python.exe is a
        # launcher that runs the interpreter as ITS child, so proc.pid is the
        # launcher; the port holder, the PID takeover must match, is the
        # interpreter.
        ready = proc.stdout.readline().decode().split()
        if ready[:1] != ["READY"]:
            raise RuntimeError(f"child exited early: {proc.stderr.read()!r}")
        proc.holder_pid = int(ready[1])
        assert _listening(port), f"the child reported READY but nothing listens on {port}"
        if tina4:
            assert os.path.exists(os.path.join(base_dir, f".tina4-serve-{port}.pid"))
        return proc

    def cleanup(self):
        for proc in self.procs:
            kill_process_tree(proc)


@pytest.fixture
def reaper():
    r = _Reaper()
    try:
        yield r
    finally:
        r.cleanup()


# ── the four conformance cases (all real processes, asserted by PID) ────────

def test_a_foreign_holder_is_not_killed_and_takeover_refuses(reaper, tmp_path):
    """A NON-Tina4 listener on the port is spared; takeover refuses with a message."""
    port = _free_port()
    foreign = reaper.spawn(port, str(tmp_path), tina4=False)

    result = take_over_port(port, dev=True, no_takeover=False, base_dir=str(tmp_path))

    assert result.status == REFUSED_FOREIGN
    assert "non-Tina4" in result.message
    assert result.killed == []
    # The foreign process must STILL be alive -- proven by PID, not by a mock.
    assert foreign.poll() is None, "takeover killed a foreign (non-Tina4) process"
    assert _listening(port), "the foreign listener was terminated"


def test_a_tina4_dev_server_holder_is_reclaimed(reaper, tmp_path):
    """A real Tina4 holder (identified via its PID file) IS reclaimed."""
    port = _free_port()
    server = reaper.spawn(port, str(tmp_path), tina4=True)

    result = take_over_port(port, dev=True, no_takeover=False, base_dir=str(tmp_path))

    assert result.status == KILLED
    assert result.killed == [server.holder_pid]
    assert _wait_exit(server), "the Tina4 dev server was not reclaimed"


def test_opt_out_refuses_to_kill_the_holder(reaper, tmp_path):
    """TINA4_NO_TAKEOVER / --no-kill refuses to kill even a real Tina4 holder."""
    port = _free_port()
    server = reaper.spawn(port, str(tmp_path), tina4=True)

    result = take_over_port(port, dev=True, no_takeover=True, base_dir=str(tmp_path))

    assert result.status == REFUSED_OPTOUT
    assert result.killed == []
    assert server.poll() is None, "opt-out still killed the holder"


def test_production_mode_refuses_to_kill_the_holder(reaper, tmp_path):
    """Outside dev mode, takeover never kills a port holder (dev-gated)."""
    port = _free_port()
    server = reaper.spawn(port, str(tmp_path), tina4=True)

    result = take_over_port(port, dev=False, no_takeover=False, base_dir=str(tmp_path))

    assert result.status == REFUSED_PROD
    assert result.killed == []
    assert server.poll() is None, "production bind killed a port holder"


def test_the_runtime_path_also_spares_a_foreign_holder(reaper, tmp_path, monkeypatch):
    """The runtime bind-failure fallback runs the SAME identity gate (DEC-02).

    Proves the runtime path is no longer a weaker twin: a foreign holder makes
    it raise and leaves the process alive, instead of SIGTERMing it.
    """
    from tina4_python.core.server import _kill_port

    port = _free_port()
    foreign = reaper.spawn(port, str(tmp_path), tina4=False)
    monkeypatch.setenv("TINA4_DEBUG", "true")
    monkeypatch.delenv("TINA4_NO_TAKEOVER", raising=False)

    with pytest.raises(RuntimeError, match="non-Tina4"):
        _kill_port(port)

    assert foreign.poll() is None, "the runtime path killed a foreign process"
    assert _listening(port)


def _bindable(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _port_and_longer_neighbour() -> "tuple[int, int]":
    """A free port P and a free port whose number starts with P's digits (P0..P9)."""
    for port in range(5100, 6553):
        if not _bindable(port):
            continue
        for neighbour in range(port * 10, port * 10 + 10):
            if _bindable(neighbour):
                return port, neighbour
    pytest.fail("no free port pair P / P0..P9 between 5100 and 65539 on this host")


def test_a_listener_on_a_longer_port_number_does_not_hold_the_port(reaper, tmp_path):
    """Port 5123 is not held by a listener on 51230.

    The Windows holder lookup matched ":5123" anywhere in a netstat line, so a
    listener on 51230-51239 (or any connection to or from such a port) counted as
    the holder of 5123: takeover then reported a FREE port as held by a non-Tina4
    process. The match must be the local address's port, exactly.
    """
    port, neighbour = _port_and_longer_neighbour()
    other = reaper.spawn(neighbour, str(tmp_path), tina4=False)

    result = take_over_port(port, dev=True, no_takeover=False, base_dir=str(tmp_path))

    assert result.status == NOTHING, (
        f"port {port} is free, but takeover saw a holder ({result.status}: {result.message}); "
        f"the only listener is on {neighbour}")
    assert other.poll() is None
