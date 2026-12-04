# Task: Per-route request-body limit (`max_body_size`)

**Outcome:** an app can keep `TINA4_MAX_UPLOAD_SIZE` small and raise the body cap only on
upload routes. The route's cap is enforced while the body is read, before middleware.

## Scope
- [x] `@max_body_size(n)` decorator + `RouteRef.max_body_size(n)` + `max_body_size=` option
- [x] `Router.body_limit(method, path)` lookup from the request head
- [x] Built-in server: declared and chunked bodies use the route cap
- [x] ASGI path (`_read_bounded_body`, `Request.from_scope`) uses the route cap
- [x] Docs (CLAUDE.md)
- [ ] PHP / Ruby / Node parity

## Parity
| Feature            | Python | PHP | Ruby | Node |
|--------------------|--------|-----|------|------|
| per-route body cap | ✅     | ❌  | ❌   | ❌   |

## Tests (real child server, built-in + uvicorn, no mocks)
- [x] ordinary route: body over the global cap -> 413
- [x] upload route: body 32x the global cap -> 200
- [x] upload route: body over its own cap -> 413
- [x] decorator below `@put` applies; chained `RouteRef` can lower the cap
- [x] chunked body counted against the route cap
- [x] unmatched path keeps the global cap
- [x] invalid limits refused
- [x] mutation: route lookup disabled -> 10 tests red

## Bugs
- (none)

## Commits
- per-route-body-limit  feat(router): per-route max_body_size (this PR)

## Status: In Progress
