# Task: Per-route request-body limit (`max_body_size`)

**Outcome:** an app can keep `TINA4_MAX_UPLOAD_SIZE` small and raise the body cap only on
upload routes. The route's cap is enforced while the body is read, before middleware.
Decision: ADR-0121 (tina4-documentation/plan/v3/decisions/ADR-0121.md); contract invariant
`route-body-limit` in tina4-documentation/plan/v3/fixtures/http_hardening_contract.json.

## Scope
- [x] `@max_body_size(n)` decorator + `RouteRef.max_body_size(n)` + `max_body_size=` option
- [x] `Router.body_limit(method, path)` lookup from the request head
- [x] Built-in server: declared and chunked bodies use the route cap
- [x] ASGI path (`_read_bounded_body`, `Request.from_scope`) uses the route cap
- [x] `@max_body_size` above stacked route decorators reaches every route of the handler (ADR-0121 s7)
- [x] `max_body_size=None` as an explicit route option is refused, like every other form (s6)
- [x] A request with no body skips the route lookup (built-in: by its framing headers; ASGI: lazily, on the first body byte, since HTTP/2 can carry a body with neither header)
- [x] Docs: CLAUDE.md, README.md, tina4_python/CLAUDE.md, with the s8 note (the limit applies before the auth gate)
- [ ] PHP / Ruby / Node parity (ADR-0121, separate PRs)

## Parity
| Feature            | Python | PHP | Ruby | Node |
|--------------------|--------|-----|------|------|
| per-route body cap | ✅     | ❌  | ❌   | ❌   |

## Tests (tests/test_route_body_limit.py: real child server, built-in + uvicorn, no mocks)
- [x] the ten `route-body-limit` contract cases, by name
- [x] declared lengths are sent as a head with no body; the 413 body is asserted byte for byte
- [x] chunked bodies end at the chunk that crosses the cap, so the 413 is read, never inferred from a reset
- [x] every declaration form: decorator above / below / above two stacked routes / between them, decorator option, RouteRef chain, Router option, RouteGroup chain
- [x] zero means no body; the limit applies before the auth gate (413 unread, 401 once read)
- [x] invalid values refused on the decorator, the chain and the option (bool, negative, float, string, None, list)
- [x] the no-body lookup skip, counted with sys.monitoring on Router.match (observation only)
- [x] mutation-proven (table in the PR)

## Bugs
- [x] `@max_body_size` above `@post('/a')` + `@put('/b')` reached only the last-registered route
- [x] the test fixture read the child's stdout through an undrained pipe (wedges on Windows at ~4KB); now `boot_child_server`

## Commits
- 35d9dd78  feat(router): per-route request body limit with max_body_size (jacquestvanzuydam)
- see PR for the follow-up commits

## Status: Complete (Python)
