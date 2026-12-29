# Task: Drive the WebSocket tests over real sockets

**Outcome:** no WebSocket test in tina4-python builds its connection on a
hand-made transport or swaps a framework collaborator for an in-test one. Every
connection sits on a real loopback TCP socket, every backplane publish goes to a
real Redis. Test-only change; no framework code moves.

## Scope
- [x] `tests/test_websocket.py`: `_MockTransport` + `asyncio.StreamWriter(transport, protocol, ...)` replaced by real loopback socket pairs; `feed_data` frame reads replaced by frames written from a real client socket
- [x] Shared `connections` fixture + `WsPeer` moved from `test_websocket_hardening.py` to `conftest.py` (one helper, two users)
- [x] `tests/test_dev_reload_ws.py`: `_Req`, `_resp_factory` and the monkeypatched `_ws_manager.broadcast` replaced by a real `Request`, a real `Response` and real sockets on `/__dev_reload`
- [x] `tests/test_ws_backplane_threading.py`: `SlowBackplane` replaced by the real `RedisBackplane` on a real Redis behind a latency relay
- [x] Mutation-prove every rewritten test
- [ ] `tests/test_websocket_hardening.py::TestSSEHardening`: still patches `server.handle` and drives `server.app` with captured ASGI `send`/`receive` and a source that raises `CancelledError` (reported, not fixed here: see Bugs)

## Parity
| Concern | Python | PHP | Ruby | Node |
|---------|--------|-----|------|------|
| WS tests on real sockets | this PR | not swept | not swept | not swept |

## Tests
- [x] `test_websocket.py`: 103 -> 107 (all 103 kept, 4 added)
- [x] `test_dev_reload_ws.py`: 5 -> 5
- [x] `test_ws_backplane_threading.py`: 2 -> 2

## Bugs
- [x] `TestSSEHardening` (2 tests) models a client disconnect as `CancelledError` raised by the source. Reading the code (not yet reproduced), on the built-in server a disconnect surfaces as a write error from `drain()`, which `_send_stream_response` would log as a source error without `aclose()`ing the source. A real rewrite needs a real server and a decision on what a disconnect should do there. Done on branch `fix/sse-client-disconnect` (from v3): it found real defects and fixes them; `TestSSEHardening` is replaced by `tests/test_sse_real_server.py`.
- [x] `tests/test_smoke.py` and `tests/test_websocket_frame_limit.py` fed frames into a bare `StreamReader`: now sent over a real socket to a real Tina4 `WebSocketServer` (branch `tests/websocket-frames-real-sockets`, stacked on this one). `Client`/`Clients`/`client_frame` moved to `conftest.py` beside `WsPeer`, plus a `ws_echo_server` fixture.

## Commits
- 5a654308  tests: drive websocket tests over real sockets (the five WS files: 151 -> 155 passed on Windows 11, Python 3.13.10, real Redis 7; mutation-proved)

- 5fa48c0d  tests: send websocket frames over a real socket to a real server (tina4-python#445, stacked on #443; mutation-proved)
- TestSSEHardening: replaced in tina4-python#444 (from v3)

## Status: Complete
