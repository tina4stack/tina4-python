# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""THE WEBSOCKET BACKPLANE PUBLISH MUST NOT BLOCK THE EVENT LOOP.

The Redis backplane's LISTENER already runs in its own thread
(RedisBackplane.subscribe -> pubsub.run_in_thread). The PUBLISH side does not:
`WebSocketManager.broadcast*` (async, on the loop) calls `_publish`, which calls
the synchronous `redis.publish` inline. So every broadcast - a WS send, a WebRTC
signalling relay (broadcast_to_room), a chat fan-out - makes a blocking socket
round-trip ON the loop, freezing every other connection for its duration.

Proven the ADR-0074 way: a real WebSocketManager wired (by TINA4_WS_BACKPLANE)
to the REAL RedisBackplane on a REAL Redis (TINA4_TEST_REDIS_URL), a real clock
and threads. The latency is real too: the backplane reaches Redis through a TCP
relay on 127.0.0.1 that holds every Redis reply for DELAY seconds before passing
it on, the way a slow network would. Every byte still goes to and comes from the
real Redis. No local connections, so the broadcast is purely the publish. RED
before the offload, GREEN after. (An in-test backplane whose publish slept used
to stand in for Redis here.)
"""
import asyncio
import os
import threading
import time
from urllib.parse import urlsplit

import pytest

from tina4_python.websocket import WebSocketManager

REDIS_URL = os.environ.get("TINA4_TEST_REDIS_URL", "")
DELAY = 0.3
N = 4


class LatencyRelay:
    """A real TCP relay in front of the real Redis, on its own thread and event
    loop. Requests go straight through; each reply chunk is held DELAY seconds.
    Every client connection gets its own upstream connection and its own pumps,
    so round-trips on different connections overlap, as they would on a real
    slow link."""

    def __init__(self, upstream_host, upstream_port, delay):
        self._upstream = (upstream_host, upstream_port)
        self._delay = delay
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.port = None

    def start(self):
        self._thread.start()
        if not self._ready.wait(5):
            raise AssertionError("latency relay never started")
        return self

    def stop(self):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)

    def _serve(self):
        asyncio.set_event_loop(self._loop)
        server = self._loop.run_until_complete(
            asyncio.start_server(self._relay, "127.0.0.1", 0))
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            server.close()
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()

    async def _relay(self, client_reader, client_writer):
        upstream_reader, upstream_writer = await asyncio.open_connection(*self._upstream)

        async def pump(reader, writer, delay):
            try:
                while chunk := await reader.read(65536):
                    if delay:
                        await asyncio.sleep(delay)
                    writer.write(chunk)
                    await writer.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                writer.close()

        await asyncio.gather(
            pump(client_reader, upstream_writer, 0),
            pump(upstream_reader, client_writer, self._delay),
        )


@pytest.fixture
def slow_redis_manager(monkeypatch):
    """A WebSocketManager whose backplane is the real RedisBackplane, wired the
    way the server wires it (TINA4_WS_BACKPLANE=redis), reaching the real Redis
    through the latency relay. Closed when the test ends."""
    if not REDIS_URL:
        pytest.skip("redis not set: export TINA4_TEST_REDIS_URL (e.g. redis://localhost:6379)")
    pytest.importorskip("redis", reason="redis client not installed (uv sync --extra test)")
    target = urlsplit(REDIS_URL)
    relay = LatencyRelay(target.hostname or "127.0.0.1", target.port or 6379, DELAY).start()
    userinfo = target.netloc.rpartition("@")[0]
    netloc = f"{userinfo}@127.0.0.1:{relay.port}" if userinfo else f"127.0.0.1:{relay.port}"
    monkeypatch.setenv("TINA4_WS_BACKPLANE", "redis")
    monkeypatch.setenv("TINA4_WS_BACKPLANE_URL", target._replace(netloc=netloc).geturl())
    mgr = WebSocketManager()
    yield mgr
    try:
        if mgr._backplane is not None:
            mgr._backplane.close()
    finally:
        relay.stop()


async def _wire(mgr):
    """Wire the backplane (connect + subscribe, through the relay) before the
    clock starts, so only the publish is measured."""
    mgr._ensure_backplane()
    assert mgr._backplane is not None, "the real Redis backplane did not wire"


def test_backplane_publish_does_not_stall_the_event_loop(slow_redis_manager):
    """While one broadcast's publish runs, the loop must keep ticking."""
    mgr = slow_redis_manager
    ticks = []

    async def ticker():
        for _ in range(200):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    async def drive():
        await _wire(mgr)
        t = asyncio.ensure_future(ticker())
        await asyncio.sleep(0)
        await mgr.broadcast_all("hello")
        t.cancel()

    asyncio.run(drive())

    assert len(ticks) > 15, (
        f"the loop ticked only {len(ticks)} times during one broadcast's "
        f"{DELAY}s+ publish. The backplane publish ran ON the loop, so every "
        "connection was frozen with it."
    )


def test_concurrent_broadcasts_do_not_serialize_on_the_publish(slow_redis_manager):
    """N concurrent broadcasts must overlap their publishes, not queue on them.

    Serial (today): N * DELAY. Concurrent (after offload): ~DELAY.
    """
    mgr = slow_redis_manager

    async def drive():
        await _wire(mgr)
        # Warm-up, untimed: the first publishes also open their Redis
        # connections (a handshake of several round-trips through the relay).
        await asyncio.gather(*(mgr.broadcast_all(f"warm{i}") for i in range(N)))
        start = time.monotonic()
        await asyncio.gather(*(mgr.broadcast_all(f"m{i}") for i in range(N)))
        return time.monotonic() - start

    elapsed = asyncio.run(drive())
    serial = N * DELAY
    assert elapsed < serial * 0.6, (
        f"{N} concurrent broadcasts took {elapsed:.2f}s; serial would be ~{serial:.2f}s "
        f"and concurrent ~{DELAY:.2f}s. They serialised on the backplane publish."
    )
