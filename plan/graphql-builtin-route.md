# Task: Built-in GraphQL HTTP route (Python)

**Outcome:** `GraphQL.register_route(path=None)` serves the engine the way tina4-php's
`register()` and tina4-ruby's `register_route` do: a public POST that takes only the
`application/json` media type (415 otherwise) and stays behind the CSRF check. The docs
and skills stop teaching a hand-written `@noauth() @post` route.

## Scope
- [x] Read PHP `register()` and Ruby `register_route` (v3, plus the in-flight strict-media-type branches)
- [x] `register_route()` + `is_json_media_type()` in `tina4_python/graphql/__init__.py`
- [x] Real-server tests, mutation-proved
- [x] Docs: `tina4_python/CLAUDE.md` (the false "engine serves HTTP" line), README, example app,
      developer skill (3 trees), GraphiQL claim in the AI context files, CHANGELOG
- [ ] CI green with zero skips

## Parity
| Behaviour | Python | PHP | Ruby | Node |
|-----------|--------|-----|------|------|
| Built-in POST route | ✅ | ✅ | ✅ | ✅ (this release) |
| Media type exactly application/json | ✅ | in flight | in flight | ✅ |
| Public (no bearer) | ✅ | ✅ | in flight | ✅ |
| Behind CSRF when TINA4_CSRF=true | ✅ | ✅ | ✅ | ✅ |
| GET handler | ❌ by design | ❌ | ✅ (queries only) | ❌ by design |

GET stays Ruby-only, as ADR-0083 scopes it.

## Tests (written first, real - no mocks, positive + negative)
- [x] tests/test_graphql_builtin_route.py: JSON no token 200 + query runs; charset 200; APPLICATION/JSON 200;
      `text/plain; application/json`, `text/plain; x=application/json`, form-urlencoded, text/plain, multipart,
      `application/json-patch+json`, no Content-Type all 415 with the mutation NOT run; variables; context
      request; malformed JSON; path without a slash; `.secure()` chained; last of no_auth/secure wins;
      TINA4_CSRF=true no/bad token 403 with the mutation NOT run; API-key bearer passes CSRF.

## Bugs
- [x] tina4_python/CLAUDE.md said the engine serves HTTP; nothing did.
- [x] README taught `register_route` with a GraphiQL GET page that never existed.

## Commits
- (see PR)

## Status: In Progress
