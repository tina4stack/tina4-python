# Task: One buffered response, strict JSON, explicit types (ADR-0050, Python)

## Scope
Port ADR-0050 as amended by the owner on 2026-12-08 into tina4-python, against the
shared fixture `tina4-documentation/plan/v3/fixtures/response_types_contract.json`
(10 invariants, 63 cases, copied byte-identical to `tests/fixtures/`).

- Automatic selection is by TYPE: a Response is used unchanged; `None` keeps what the
  handler set (204 only when it touched nothing); str is text/plain; bytes are
  octet-stream; everything else is strict JSON. The markup sniff is gone, no warning period.
- Strict JSON (`tina4_python/core/response_data.py`): one normaliser shared by
  `response()`, `response.json()`, `Model.to_json()` and `DatabaseResult.to_json()`.
  ISO 8601 (T, Z for UTC, trimmed fraction only when non-zero), base64 bytes, UUID and
  Decimal as strings, `to_response_data` / `to_dict` protocols recurse. A set, NaN,
  Infinity, an unsafe integer, a non-string key, a cycle or an unknown object raise
  `ResponseSerializationError` with a bounded `$.path`; the message names the type, never
  the value. `default=str` is gone.
- One buffered builder: helpers set state and return the same builder; the finaliser
  commits once. Status 200-599 (`InvalidResponseStatus`); `header()` replaces
  case-insensitively, `add_header()` appends, Set-Cookie accumulates. A failed handler's
  changes are rolled back before the 500 is built.
- Bodyless finalisation: 204/205 drop the representation, Content-Type and
  Content-Length; 304 keeps validators and cache fields only; HEAD sends no body.
- `file(path, status=200, content_type=None, download=False, filename=None, root=None)`:
  ADR-0012 confinement kept (`..` is 403, `root=` confines, an absolute path without root
  is served); opened once (O_NONBLOCK, fstat S_ISREG) so a directory, FIFO or missing
  file is 404; streamed in 64 KiB chunks with send backpressure; RFC 6266
  Content-Disposition with `filename*`; one 30-entry MIME table.
- The ADR-0068/0121 transport rejections written before dispatch stay outside the
  builder rule.

## Parity
PHP, Ruby and Node are ported by parallel workers against the same fixture. Nothing is
shared between the four workers; the fixture is the only common input.

## Tests
- `tests/test_response_types_contract.py`: every case id from the fixture (a meta-test
  fails if one is missing). The wire cases run on BOTH servers (built-in asyncio and
  uvicorn) over a real loopback socket in a child process. The ORM cases use a real
  SQLite database and the file cases a real temp filesystem. RT-F07 serves a real 64 MiB
  file to a slow reader with a 64 KiB receive buffer and measures the server's RSS.
- No mocks, no fake Response, nothing patched.
- Red on origin/v3 before the code (`red-before` run), green after.

- [x] Contract suite: 90 tests, green on both servers, 0 skips under
  `TINA4_REQUIRE_SERVICES=1`.
- [x] Mutation proof for every invariant (24 mutations, all red; table in the PR).
  Two first-pass survivors exposed weak tests, now fixed:
  - RT-N01/F13: `http.client` never reads a HEAD body, so those tests now use a raw
    socket.
  - RT-B01: the first mutation was not a real break, so it was replaced with one that
    fixes the response when the handler returns.
- [x] Stale tests updated, each listed with its reason in the PR.
- [x] Full suite on this Windows box, run with HOME and USERPROFILE pointed at temp dirs:
  - origin/v3 baseline: 9577 passed, 998 skipped, 0 failed.
  - HEAD (6 commits): 9655 passed, 1007 skipped.
  - The 4 failures in the paired run are not the change, and none involves response code:
    - real-MinIO S3 302: fails on origin/v3 too.
    - Docker tag clash between the two parallel runs.
    - file-cache TTL and dual-port timing under double load: both pass 3/3 alone.
  - HEAD's skip list is a subset of origin/v3's from the same paired run.
- [x] `tina4 metrics --fail-on-regression`: no regression. I split functions instead of
  re-baselining:
  - `_commit_response` -> `_validator_headers`, `_is_not_modified`,
    `_inject_feedback_widget`
  - `build_headers` -> `_encode_and_tag`, `_content_length`
  - in `response_data`, `_int` + `_float` -> `_number`

## Bugs found on the way
- `cache/__init__.py`: a cache HIT replayed the body without the stored content type.
- `README.md`: the CRUD example called a `CRUD.to_crud(request, {...})` form that does
  not exist; it now shows `Crud.to_crud(request, model=User, ...)` with `response.html()`.
- `tests/test_response_types_contract.py` (own): RT-N01/F13 passed vacuously because
  `http.client` never reads a HEAD body.
- `tests/test_static.py`: an unused `unittest.mock` import, removed.
- Environment, not code: the real-MinIO S3 test got `302 Moved Temporarily` on
  origin/v3 too, during the second HEAD run.

## Commits
- `response: add a strict JSON normaliser shared by responses and the ORM`
- `response: build one buffered response with explicit types`
- `response: switch framework callers off the markup sniff`
- `response: pin the ADR-0050 contract and update stale tests`
- `response: document the ADR-0050 migration`
- `response: update the stale tests the full suite found`
- `response: record the verification in the plan`
