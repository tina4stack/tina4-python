# Task: SSE streams notice a client leaving (real server, real client)

**Outcome:** `TestSSEHardening` no longer drives `app()` with an in-test
`send`/`receive` pair and a patched `server.handle`. Every SSE case boots a real
Tina4 server (the built-in asyncio server AND uvicorn) on a real socket and reads
the stream with a real HTTP client that then hangs up. The defect the stand-in hid
is fixed in the framework.

## Scope
- [x] Reproduce for real: a client hangs up on `/sse/ticks` and `/sse/idle` on both servers
- [x] `tests/test_sse_real_server.py`: 5 cases x 2 servers, replacing `TestSSEHardening` (removed from `tests/test_websocket_hardening.py`)
- [x] `_send_stream_response`: race the pump against `http.disconnect`, treat a failed write as the client leaving, close the source on every way out, log the leave at DEBUG
- [x] Built-in server `receive()`: the body once, then wait for the socket to close and answer `http.disconnect` (ASGI)
- [x] The pump yields to the loop after every chunk (async sources too)
- [x] Mutation-prove every case
- [x] CHANGELOG entry

## Parity
| Concern | Python | PHP | Ruby | Node |
|---------|--------|-----|------|------|
| Ticking stream stops + cleanup runs after a real hang-up | fixed here | checked, see PR | checked, see PR | checked, see PR |
| Client leaving logged at DEBUG, not as a source error | fixed here | checked | ERROR (tina4-ruby PR, item 3) | checked |

## Tests (real server, real client, no doubles)
- [x] hang-up stops a ticking generator and runs its `finally` (asyncio, uvicorn)
- [x] hang-up closes an idle generator (asyncio, uvicorn)
- [x] hang-up closes a generator that outpaces the client (asyncio, uvicorn)
- [x] hang-up logged at DEBUG, never `SSE/stream source error` (asyncio, uvicorn)
- [x] a RESET connection (SO_LINGER 0: WinError 64 / 10054 / 10053 on Windows) is a normal leave: DEBUG, nothing at ERROR, generator closed (ticks + flood, asyncio + uvicorn)
- [x] a generator raising mid-stream ends the stream cleanly, ERROR logged, server still answers (asyncio, uvicorn)

## Bugs
- [x] Built-in server: a hang-up was logged `ERROR SSE/stream source error: Connection lost`, and the generator's `finally` never ran
- [x] Built-in server: an idle generator was never closed (receive() never reported a disconnect)
- [x] uvicorn: a ticking generator ran forever after the client left (uvicorn's send() is a silent no-op for a gone client, and nothing listened for `http.disconnect`)
- [x] Windows, built-in server: a reset client was logged `ERROR SSE/stream source error: [WinError 64] The specified network name is no longer available`
- [x] uvicorn: a generator that never awaits spun the event loop forever after the client left (the async pump never yielded)

## Commits
- (filled in at commit)

## Status: Complete
