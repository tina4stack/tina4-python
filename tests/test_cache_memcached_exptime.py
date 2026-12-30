# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CACHE CONTRACT - a TTL means seconds, on every provider.

Pins ``a-ttl-is-expressed-in-one-unit-by-the-caller`` from
``plan/v3/fixtures/cache_contract.json`` (ADR-0024).

    The caller expresses a TTL in ONE unit - seconds - on every provider. A
    backend converts to whatever its wire protocol needs, and never silently
    shortens or discards the lifetime the caller asked for.

MEASURED: memcached's ``set`` exptime field is RELATIVE seconds at or below
2592000 (30 days) and an ABSOLUTE UNIX TIMESTAMP above it. All four cache
backends interpolated the caller's ttl RAW. So a ``TINA4_CACHE_TTL`` above 30
days made every cache write vanish INSTANTLY: the caller wrote a number of
seconds, the server read a date in 1970. memcached still answers ``STORED``, so
it presents as a 100% miss rate with nothing logged anywhere - the cache looks
like it is working and never returns a single hit.

CONVERT, NEVER CLAMP. Clamping to 2592000 also makes the entry survive, and is
also wrong: it silently shortens a lifetime the operator explicitly asked to
lengthen. That is the same class of silent-wrong-answer this whole contract
exists to stop.

WHY SURVIVAL ALONE IS NOT A TEST. A case that only checks "the value is still
there" passes under a CLAMP as easily as under a CONVERT, so it cannot tell the
right fix from the wrong one. These tests read the server's OWN reported
remaining lifetime with meta-get (``mg <key> t v`` -> ``t<seconds>``, memcached
1.6+) and require it to match what was asked for. That is the server answering,
not us.

WHOSE CLOCK. An absolute exptime is judged against memcached's OWN "now" (its
start time plus a monotonic tick, ``STAT time``), which drifts from the wall
clock: 3s behind on a CI runner, 10-184s on the Windows lab. The backend used to
stamp the expiry from THIS host's clock, so every long entry's lifetime moved by
the skew, and this file compensated by measuring the skew and shifting its
expectation. The backend now anchors on the server's clock, so the lifetime the
server reports is the ttl to within a tick whatever the skew - asserted to 2s,
with nothing measured first - and the anchor case pins serverNow + ttl.

Every assertion runs against a REAL memcached. Nothing is simulated.
"""
import os
import socket
import time
import uuid
from urllib.parse import urlparse

import pytest

from conftest import memcached_clock_lead, memcached_server_time
from tina4_python.cache import _MemcachedBackend

MEMCACHED_URL = os.environ.get("TINA4_TEST_MEMCACHED_URL", "memcached://localhost:11211")

# memcached's own boundary: at or below this, exptime is RELATIVE seconds;
# above it, exptime is an ABSOLUTE unix timestamp.
THIRTY_DAYS = 2592000
SIXTY_DAYS = 5184000

# Right after a write the server reports the ttl, less at most the ticks
# between the write and the read-back - never more. Any skew between this host's
# clock and the server's lies outside this.
LIFETIME_TOLERANCE = 2


def _reachable() -> bool:
    parsed = urlparse(MEMCACHED_URL if "://" in MEMCACHED_URL else "//" + MEMCACHED_URL)
    try:
        sock = socket.create_connection(
            (parsed.hostname or "localhost", parsed.port or 11211), timeout=2)
        sock.close()
        return True
    except OSError:
        return False


memcached_up = pytest.mark.skipif(not _reachable(),
                                  reason=f"[needs:memcached] memcached not reachable at {MEMCACHED_URL}")


def _address() -> tuple[str, int]:
    parsed = urlparse(MEMCACHED_URL if "://" in MEMCACHED_URL else "//" + MEMCACHED_URL)
    return parsed.hostname or "localhost", parsed.port or 11211


def _server_time() -> int:
    """memcached's own clock, on a socket this test opens (conftest)."""
    return memcached_server_time(*_address())


def _server_clock_lead() -> float:
    """memcached's clock vs this host's - read only to name a failure."""
    return memcached_clock_lead(*_address())


def _server_remaining_ttl(backend, key: str) -> int | None:
    """Ask the SERVER how much longer it intends to keep the entry.

    ``mg <key> t v`` returns ``VA <len> t<seconds>``; ``t-1`` means no expiry.
    Reading this rather than merely reading the value back is the whole point:
    survival cannot distinguish a CONVERT from a CLAMP, and the remaining
    lifetime can.
    """
    resp = backend._command(f"mg {backend._mc_key(key)} t v\r\n".encode(), b"\r\n")
    for token in resp.split(b"\r\n")[0].split():
        if token.startswith(b"t"):
            try:
                return int(token[1:])
            except ValueError:
                return None
    return None


@memcached_up
def test_a_ttl_beyond_the_thirty_day_cliff_survives():
    """The measured defect: a 60-day TTL made the write vanish instantly."""
    backend = _MemcachedBackend(MEMCACHED_URL)
    key = f"cliff-{uuid.uuid4().hex}"

    backend.set(key, {"v": "sixty days"}, SIXTY_DAYS)

    assert backend.get(key) == {"v": "sixty days"}, (
        "a TTL above memcached's 30-day boundary was written as a RELATIVE "
        "duration, so the server read it as a 1970 timestamp and expired the "
        "entry immediately - a 100% miss rate with STORED returned and nothing "
        "logged"
    )


@memcached_up
def test_a_ttl_beyond_the_cliff_keeps_its_full_lifetime():
    """CONVERT, not CLAMP - and only the server can settle which happened.

    This is the case that makes the suite a real gate. A clamp to 2592000 also
    survives, so it passes the test above; only the server's own reported
    remaining lifetime shows that the requested 60 days was honoured.
    """
    backend = _MemcachedBackend(MEMCACHED_URL)
    key = f"cliff-{uuid.uuid4().hex}"

    backend.set(key, {"v": "sixty days"}, SIXTY_DAYS)

    remaining = _server_remaining_ttl(backend, key)
    assert remaining is not None, "memcached did not report a remaining TTL (needs 1.6+)"
    # The expiry is stamped on the SERVER's clock, so the server reports the ttl
    # whatever this host's clock says - no skew is measured or subtracted.
    if not SIXTY_DAYS - LIFETIME_TOLERANCE <= remaining <= SIXTY_DAYS:
        lead = _server_clock_lead()
        pytest.fail(
            f"the server intends to keep this entry {remaining}s, not the "
            f"{SIXTY_DAYS}s that was asked for (at most {LIFETIME_TOLERANCE}s less). "
            f"A CLAMP to {THIRTY_DAYS} looks like a working cache and silently "
            "discards more than half the lifetime the operator configured; "
            f"{SIXTY_DAYS + round(-lead)}s would mean the expiry was stamped from "
            f"this host's clock, which is {round(-lead)}s off the server's."
        )


@memcached_up
def test_an_absolute_exptime_is_anchored_on_the_servers_clock():
    """The stamp is server_now + ttl, on memcached's clock, never this host's.

    Two halves, both checked against what memcached itself reports:
    - the backend's _server_now() is the server's STAT time, read on our own
      socket (on a skewed server a host-clock reading is off by the skew);
    - _exptime() adds the ttl to the anchor it is GIVEN. The anchor is the
      server's time a year back - a server a year behind - so a stamp computed
      from this host's clock cannot equal it on any machine.
    """
    backend = _MemcachedBackend(MEMCACHED_URL)
    before = _server_time()
    reported = backend._server_now()
    after = _server_time()
    assert before <= reported <= after, (
        f"_server_now() returned {reported}, outside the server's own "
        f"[{before}, {after}] (this host says {int(time.time())})"
    )
    year_behind = before - 365 * 86400
    assert _MemcachedBackend._exptime(SIXTY_DAYS, year_behind) == year_behind + SIXTY_DAYS, (
        "the absolute exptime ignored the anchor it was given - it is stamped "
        "from some other clock"
    )


@memcached_up
def test_the_thirty_day_boundary_itself_stays_relative():
    """Boundary control: 2592000 is still RELATIVE, so it must not convert.

    THE SERVER CANNOT SETTLE THIS ONE, and an earlier version of this test
    wrongly claimed it could. Sending a relative 2592000 and sending an absolute
    time()+2592000 produce the SAME deadline, so memcached reports an identical
    `t2592000` either way. MEASURED, by the PHP port: an off-by-one mutation
    (`>=` instead of `>`) left this file GREEN when it asserted only the
    server's remaining lifetime. Reproduced here before this line was written.

    So the boundary is settled on the COMPUTED exptime instead - a pure function
    over its inputs, needing no service and using no stand-in. Below/at the
    boundary the value must be the ttl ITSELF; above it, a unix timestamp.
    """
    now = _server_time()
    assert _MemcachedBackend._exptime(THIRTY_DAYS, now) == THIRTY_DAYS, (
        "at exactly 2592000 the exptime was CONVERTED to an absolute stamp. "
        "memcached treats 2592000 as relative, so the comparison is off by one "
        "and the server cannot show it - both forms expire at the same instant."
    )
    above = _MemcachedBackend._exptime(THIRTY_DAYS + 1, now)
    assert above == now + THIRTY_DAYS + 1, (
        f"just above the boundary the exptime is {above}, not the absolute stamp "
        f"{now + THIRTY_DAYS + 1}; a relative duration there is read as a 1970 timestamp"
    )
    assert _MemcachedBackend._exptime(THIRTY_DAYS - 1, now) == THIRTY_DAYS - 1

    # And the real round trip still has to work at the boundary.
    backend = _MemcachedBackend(MEMCACHED_URL)
    key = f"boundary-{uuid.uuid4().hex}"
    backend.set(key, {"v": "exactly thirty days"}, THIRTY_DAYS)

    assert backend.get(key) == {"v": "exactly thirty days"}
    remaining = _server_remaining_ttl(backend, key)
    assert remaining is not None and THIRTY_DAYS - LIFETIME_TOLERANCE <= remaining <= THIRTY_DAYS, (
        f"at exactly {THIRTY_DAYS}s the server reports {remaining}s remaining"
    )


@memcached_up
def test_a_short_ttl_still_expires():
    """NEGATIVE: the conversion must not turn every TTL into forever.

    A fix that sent an absolute stamp for EVERY ttl, or dropped expiry
    altogether, passes every case above. This one waits on a real wall clock and
    requires the entry to actually be gone.
    """
    backend = _MemcachedBackend(MEMCACHED_URL)
    key = f"short-{uuid.uuid4().hex}"

    backend.set(key, {"v": "brief"}, 1)
    assert backend.get(key) == {"v": "brief"}, "precondition: a short TTL is readable"

    time.sleep(2.2)

    assert backend.get(key) is None, (
        "a 1-second entry outlived its TTL - the conversion made a short "
        "lifetime permanent"
    )


@memcached_up
def test_the_local_write_log_uses_the_raw_ttl():
    """The trap sitting on the line AFTER the fix.

    The backend keeps a local map of the keys it wrote and the moment each
    expires, and it computed that deadline from the SAME variable sent to
    memcached. Convert that variable to an absolute stamp and leave this line
    alone, and the map's deadline becomes ``now + <a unix timestamp>`` - a date
    about 166 years out, so stats() reports expired entries as live forever.

    The map must be built from the RAW ttl.
    """
    backend = _MemcachedBackend(MEMCACHED_URL)
    key = f"shadow-{uuid.uuid4().hex}"

    before = time.time()
    backend.set(key, {"v": "sixty days"}, SIXTY_DAYS)

    deadlines = [expires for expires in backend._own.values() if expires]
    assert deadlines, "the write log recorded no deadline at all"
    recorded = max(deadlines)
    expected = before + SIXTY_DAYS
    assert abs(recorded - expected) <= 60, (
        f"the local write log expires this entry at {recorded}, expected about "
        f"{expected}. It was built from the CONVERTED exptime, so the deadline "
        "is now + a unix timestamp - roughly 166 years out."
    )
