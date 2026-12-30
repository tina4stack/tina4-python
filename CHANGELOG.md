# Changelog

Tina4 keeps ONE version across all four frameworks (Python, PHP, Ruby, Node.js), so a version
number means the same thing everywhere.

**The authoritative release notes for every shipped version live in the documentation:**
https://tina4.com/python/36-releases

This file records framework-specific changes. The release notes above remain the
authority for shipped versions.

## Unreleased

### Added

- **`GraphQL.register_route(path=None)` serves the engine over HTTP**, the same route tina4-php's `register()` and tina4-ruby's `register_route` serve. It registers a public `POST /graphql` (the path argument, else `TINA4_GRAPHQL_ENDPOINT`, else `/graphql`), takes `{"query", "variables"}` and answers with the `{"data", "errors"}` envelope `execute` returns. Resolvers get the request as `ctx["request"]`. The request's media type must be exactly `application/json` (any case, parameters allowed); anything else gets 415. With `TINA4_CSRF=true` the route is still behind the CSRF check. It returns the `RouteRef`, so `.secure()` requires a token. Nothing served HTTP before: the docs said the engine did, and it did not.

### Security

- **If you serve GraphQL from a route you wrote yourself, switch to `gql.register_route()`.** The route our docs and skills showed (`@noauth()` over `@post("/graphql")`) accepted a request sent in a way a browser allows from another site, so another site could run a mutation as your visitor. The built-in route accepts only `application/json`, which a browser cannot send to another site without asking it first, and it stays behind the CSRF check. The docs, the example app and the skills now use it. A client that posts GraphQL with any other content type must send `application/json`.
- **A GraphQL query gets only the fields its type declares.** Nothing checked a selected field against its type, so a resolver that returned whole rows (`db.fetch("SELECT * ...").records`) handed over any column a client named, a password hash the type leaves out included. A field the type does not declare is now refused with `Cannot query field "x" on type "T".`, and an object-typed field asked for with no selection set is refused with `Field "x" of type "T" must have a selection of subfields.` Both are the GraphQL spec's rules, and both run before any resolver. A query that relied on either now gets an error instead of data: declare the field on the type. A type the schema does not declare is not checked.

### Fixed

- **The SQLite DocStore is safe when requests run on worker threads.** Every collection and every thread shares one `sqlite3` connection (`check_same_thread=False`), with no lock: a second thread's `execute()`/`commit()` could land in the middle of the first thread's cursor, and a read then raised `sqlite3.InterfaceError`, failed to parse an empty document (`JSONDecodeError`), or silently returned another statement's row. Collection operations and the cursor fetch now hold one re-entrant lock for their whole duration, which also makes `update_one`'s read-modify-write atomic. Issue #424.

- **A memcached ttl over 30 days lasts exactly that long, whatever the server's clock says.** Past 30 days memcached reads the expiry as a moment on its own clock, and Tina4 worked that moment out from the app's clock. memcached's clock drifts from the wall clock (3s behind on a CI runner, 10-184s on Docker Desktop), so every long cache entry and session lived longer or shorter by the drift: a server a day behind kept a 60-day entry for 61 days. The cache backend and the session handler now read the server's own time (`stats`) and stamp the expiry from that. A ttl of 30 days or less is unchanged and costs nothing; a longer one costs one `stats` round trip per write. A proxy that answers `stats` without a time falls back to the app's clock.
- **A container factory can ask the container for its own dependencies.** `container.register("repo", lambda: Repo(container.get("db")))` hung forever: `get()` held its lock while the factory ran, and the nested `get()` waited on that same lock. The lock is re-entrant now. A singleton is still built once however many threads ask for it at the same moment, and a circular dependency raises `RecursionError` instead of hanging, the way the PHP, Ruby and Node containers fail on one.
- **A streamed (SSE) response notices its client leaving.** Neither server told a `response.stream()` generator that the client had gone. Under uvicorn a ticking generator ran on forever after the tab closed, and one that produced faster than the client read spun the event loop until the process was killed. An idle generator, waiting for its next event, was never closed on either server, so its `finally` never ran. Now the stream listens for the disconnect: the generator is stopped and closed at once, its `finally` runs, and the server goes on serving.
- A client leaving a stream is logged at DEBUG as `SSE/stream client disconnected`, however the operating system reports it. On the built-in server it used to be an ERROR that blamed the generator: `SSE/stream source error: Connection lost`, or on Windows, when the client's connection was reset, `SSE/stream source error: [WinError 64] The specified network name is no longer available`. A reset, a broken pipe and an aborted connection (`ConnectionResetError`, `BrokenPipeError`, `ConnectionAbortedError`, WinError 64, 10053, 10054) are all the client leaving. A generator that really raises is still an ERROR `SSE/stream source error`.
- The built-in server's ASGI `receive()` now does what the ASGI spec says after the request body: it waits, and answers `http.disconnect` when the client closes. Only a streamed response asks for it.
- The consumer `tina4python generate queue` writes stops when its service stops. It wrapped `Queue.consume()`, which never returns, so `runner.stop()` waited out its five-second join and left the thread polling the queue. It now takes one job at a time with `pop()` and returns once `context.stop_event` is set, waking at once when it is idle. Existing consumer files are not rewritten: generate a new one or copy the loop across.
- `generate queue` no longer says `tina4 serve` runs the consumer: nothing starts `src/services` on serve. The step now reads `Run the worker: tina4python queue work <topic>`.
- A GraphQL resolver that returns `db.fetch(...)` gets the selected fields of each row, as a list. The result came back as one object with every field null.
- **A pattern has to match the whole value.** `Validator.regex()` and a field's `regex=` only checked that the value started with a match, so `regex=r"[0-9]{4}"` took `"1234abc"`, `"a|b"` took `"ab"`, and `r"^abc$"` took `"abc\n"`. Now the whole value must match, from the first character to the last. PHP, Ruby and Node matched anywhere in the value, so they took `"x1234"` as well; all four answer the same now.

### Upgrading

- A pattern that relied on matching only the start of the value now refuses the rest. To keep the old answer, say so in the pattern: `"abc.*"` for "starts with", `".*abc.*"` for "contains". A pattern already written with `^` and `$` answers as before, except that a trailing newline no longer slips past the `$`.
- Swagger publishes a field's `regex=` as `^(?:pattern)$`: `regex="a|b"` reads `"pattern": "^(?:a|b)$"` in the model schema, so a client that validates against the OpenAPI document checks the whole value too. A client or snapshot that compares the pattern text sees the new string.

## 3.13.173 - 2026-12-21

### Security

- **What a block prints is text, never template code.** In a template with `{% extends %}` the output of every block was rendered a second time, so a visitor's text holding `{{ ... }}` ran as a template, and in Python that could reach the operating system. A block is rendered once now, and its output goes into the page as it is. If you update for one thing, update for this.
- Templates refuse names that start with two underscores (`__globals__`, `__class__`) on any object, in the sandbox and out of it.
- **Mail refuses a line break in an address, a header name or value, the reply-to, the subject, the from name or an attachment name.** The standard library already refused these, in its own words and differently between versions; the rule and the message are now the same in all four frameworks. The send returns a failure naming the field, before it connects. A header value may still be folded: a line break, then a space or tab, then more text.
- **A logout can no longer be undone.** A request that was saving the session when another one logged out wrote the deleted session back, so a copied cookie stayed signed in. A save now writes a stored session only while the store still holds it, on every store.
- **Login guards you copied from our docs need one more check.** The guards in the documentation accepted any valid token, and the form token a public page carries is one, so a visitor could pass them. The docs, the example app and the skills now check `is_identity_payload(payload)`. The built-in guards always refused it.

### Fixed

- `{% raw %}` text stays raw when an extending template comes from the cache and when a live region refreshes. A block inside a `{% live %}` region refreshes with fresh data; it used to stay as it was first shown.

### Upgrading

- A page that printed template code from its data through a block, on purpose, prints it as text now. Render such text with `render_string` yourself, and only when you wrote it.
- A `{% block %}` written inside a `{{ }}` or `{% %}` tag is an error.
- Log out with `destroy()`. Our examples used `clear`, which empties the session and leaves it alive.
- A session handler of your own works as before. Give it `update(id, data, ttl)`, which writes only a session that is still stored and answers whether it did, and a logout holds there too.
- If you wrote your own login guard with `valid_token()`, add the identity check above.

## 3.13.172 - 2026-12-18

### Breaking: a middleware class without a hook stops the boot (ADR-0123)

- A middleware class with no `before_*` or `after_*` hook was accepted and never ran, so a guard with a misnamed hook let every request through: `before` alone is not a hook name. The app now refuses to start with `MiddlewareConfigError`, naming the class, the route it is on and the methods it has. A class attached after the boot refuses its requests with a logged 500 instead of letting them through.
- **Upgrading:** if the boot stops, give the class a hook such as `before_check`, or remove it. If it was meant to guard a route, that route has been open: check what was reachable.
- The example app's `AdminAuth` and `RequestLogger` used `before` and `after`, which are not hook names, so its admin pages had no guard. They are `before_admin`, `before_log` and `after_log` now, tested through real requests. If you copied that guard, rename its hook.

### Fixed

- An `after_*` hook that returns the `(request, response)` pair keeps the response again, as it did up to 3.13.170, and logs a warning once per hook. 3.13.171 answered 500, which took down every page of an app with one such global hook. `None`, or a Response to replace it, is still the form to write. A pair carrying a different response stays a logged 500.

## 3.13.171 - 2026-12-17

### Breaking: middleware hooks answer from one table (ADR-0045)

- **An `after_*` hook that returns the `(request, response)` pair now answers 500.** It returns `None` to keep the response, or a Response to replace it. Anything else, the pair and `False` included, is logged as `middleware protocol error` and the request gets a 500. When the hook is global that is every routed page, health checks you route yourself included. Up to 3.13.170 the pair was accepted, and 3.13.172 accepts it again.
- **Upgrading:** in every `after_*` hook, change `return request, response` to `return None` (or drop the return). Changes the hook made to the response are kept.
- `before_*` hooks still accept the pair. Returning something outside their table (`True`, a string, a pair carrying a different response) is now a logged 500 as well, instead of carrying on. `Middleware.apply_hook_result()` is replaced by `apply_before_result()` and `apply_after_result()`.

### Breaking: health and readiness are system routes (ADR-0046)

- **Health and readiness are answered before everything else**: before sessions, CORS, rate limiting, your middleware and your routes. Middleware no longer runs on `/health`, `/__health`, `/ready`, `/__ready` or the configured paths. Migrate: move probe telemetry out of middleware; the request log still records probes.
- **A route of your own on an exact reserved path stops the start**, naming the path. Migrate: move it (`/healthz`, `/status`); a parameterised catch-all is fine.
- **`TINA4_HEALTH_PATH` and `TINA4_READINESS_PATH` are validated, not repaired.** A trailing slash, a parameter, a query, a space or a clash between the two stops the start naming the variable. Migrate: set a plain absolute path. Both are now read after `.env`.
- **New readiness endpoint**: `/__ready` (`TINA4_READINESS_PATH`) and `/ready`, `{status, uptime, framework, checks}` (+ `version` in debug), 200 or 503. `Readiness.register(name, check)` / `unregister` / `list` / `clear_application_checks` in `tina4_python.core.health`; a check passes only on `True`. All checks share one `TINA4_READINESS_TIMEOUT` deadline (default 5 s). An opened `Database` registers `database`; a shared rate-limit provider registers `rate_limit` (its degraded flag). Migrate: point Kubernetes `readinessProbe` at `/ready`, and `Readiness.unregister("database")` if the database is optional.
- **Readiness answers 503 from the moment graceful shutdown starts** (ADR-0047), while running requests finish; liveness stays 200.
- **Uptime is monotonic** and no longer moves with the wall clock.
- **Probes send `Cache-Control: no-store` and no `ETag`**; any response with `no-store` no longer gets the automatic ETag. OPTIONS answers 204 and other methods 405, with `Allow: GET, HEAD, OPTIONS`.
- **Every shipped Dockerfile has a `HEALTHCHECK`** on `/health` using the image's own Python. Plain `docker run` does not restart an unhealthy container.

### `@cached` and `.cache()` really cache

- `@cached(max_age=N)` and `Router.get(...).cache()` set a flag nothing read, so the route was never cached unless `ResponseCache` was also listed as middleware. Now either one puts the route behind the response cache with no middleware listed: `@cached` works above or below the route decorator, `.cache(ttl)` takes an optional TTL, and with none the TTL is `TINA4_CACHE_TTL` (default 60). It is the same `ResponseCache` with the same rules (no-store, RFC 9111 freshness, per-credential entries, never a page with a cookie-bound form token). A route that also lists `ResponseCache` runs it once.
- Upgrading: a route marked `@cached` or `.cache()` that relied on the declaration doing nothing will now serve cached responses for its TTL. Remove the declaration from any route whose GET response must be fresh on every request.

### Breaking: rate limiting settled (ADR-0049)

The limiter stays off by default, as it was in Python; what it does once on, and what it accepts, changed.

- **A token bucket replaces the sliding window.** The limit is the burst and tokens come back at limit/window a second, so a client that used its quota gets one request back every window/limit seconds instead of all of them at the end of the window. A refused request takes no token.
- **`TINA4_RATE_LIMIT=true` (or `on`, `yes`) turns it on at 240 per 60 seconds**; a positive whole number is still the limit. `TINA4_RATE_WINDOW` accepts decimals (`0.5`) and is checked even while the limiter is off.
- **`X-RateLimit-Reset` is now the Unix time the bucket is full again**, not a number of seconds. Migrate: a client that slept for `X-RateLimit-Reset` seconds sleeps for `X-RateLimit-Reset - now`, or uses `Retry-After`.
- **The 429 body is `{"error":"Too Many Requests","status":429,"retry_after":N}`** with `Retry-After: N`, `Cache-Control: no-store` and CORS for an allowed origin. A per-route `RateLimiter` refusal used `response.error(...)` before.
- **`TINA4_TRUSTED_PROXIES` is validated at startup.** A malformed entry (an empty member, a port, brackets, a zone id, a hostname, a zero-padded octet, a bad prefix) stopped being skipped with a log line: the server now refuses to start, naming it. Migrate: fix the entry. A JSON array (`["10.0.0.0/8", "fd00::/8"]`) is accepted too.
- **A malformed `X-Forwarded-For` from a trusted proxy is ignored as a whole** and the proxy's own address is the client (`request.ip`); when every hop is a trusted proxy the leftmost one is the client, and every address is canonical (IPv6 compressed lower case, IPv4-mapped unmapped). Before, the malformed text itself could become the client address.
- **New `TINA4_RATE_LIMIT_URL`**: `memory://` (default) or `redis://` / `valkey://` to share one quota between workers, through one atomic script. With limiting on, `memory://` and `WEB_CONCURRENCY` above 1 stops startup, and so does a Redis that does not answer. An outage after startup lets requests through, logs one error a minute and sets `is_degraded()`.
- `RateLimiterMiddleware` and `RateLimiter()` use the global limiter's buckets and never count one request twice; `RateLimiter(limit, window)` remains a route's own limit. `RateLimiter.configure_from_env()` and the `_requests` table are gone.

### A public form page stores no session (ADR-0119)

- `{{ form_token() }}` rendered for a visitor without a session binds the token to a signed `tina4_csrf` cookie (HttpOnly, SameSite=Lax, Path=/, Secure on HTTPS, browser-session lifetime) instead of storing a session. A visitor with a session keeps the session binding. The CSRF middleware refuses a cookie-bound token without its cookie, with a cookie whose signature does not verify, or with another visitor's cookie (403 `CSRF_INVALID`).
- A response carrying a cookie-bound token is sent `Cache-Control: no-store`, replacing any `Cache-Control` the route set, and `ResponseCache` never stores it.
- Upgrading: forms rendered before the upgrade keep working (their session was stored and lives until it expires). During a rolling upgrade, an anonymous form rendered by 3.13.171 and posted to an older instance is refused with 403.

### Breaking: one buffered response, strict JSON (ADR-0050)

The type of what a handler returns decides the response, never its contents, and every helper builds one buffered response that the framework sends once.

- **A string is plain text.** `response("<h1>Hi</h1>")` used to be sniffed as HTML; it is now `text/plain`. Migrate: `return response(html_string)` becomes `return response.html(html_string)`. `response.render(...)` is unchanged. For XML use `response.xml(...)` (the WSDL examples now do).
- **JSON is strict, and `Model.to_json()` / `DatabaseResult.to_json()` follow the same rule.** A datetime is ISO 8601 with a `T`, `Z` for UTC and a fraction only when it is not zero (`2026-12-08T10:00:00Z`; `response()` used to send `str()`, `2026-12-08 10:00:00`); bytes are base64; a UUID is its lower-case string; a Decimal is its exact string; an object with `to_dict()` is converted. A set, NaN or Infinity, an integer outside +/-(2**53-1), a non-string key, a cycle or any other object raises `ResponseSerializationError` naming the path (`$.users[2].balance`) and the client gets the production 500. Nothing is `str()`-ed any more: convert a set to a list, and send a big integer as a string.
- **Returning `None` keeps what the handler set.** A handler that sets a status, header, cookie or body and returns nothing now sends that response; it gets 204 only when it changed nothing (it used to be an empty 200).
- **`response.file(path, status=200, content_type=None, download=False, filename=None, root=None)`** streams the file in 64 KiB chunks instead of reading it whole. A directory, FIFO or missing file is 404, a `..` segment is 403, `root=` confines the path. `download_name=` is replaced by `download=True, filename=...` (RFC 6266 `Content-Disposition`, with `filename*` for a non-ASCII name). The content type comes from one shared table, not the platform `mimetypes` registry.
- **Status codes are 200-599** (`InvalidResponseStatus`); `redirect()` takes only 301, 302, 303, 307 or 308. `header()` replaces a header case-insensitively; `add_header()` appends. 204, 205 and 304 never carry a body, and HEAD gets the headers without one.
- The dev admin shows raw driver values (a MySQL `TIME`, a `timedelta`) with a display-only conversion; a response never does.
- The response cache now replays a cached entry with the content type it was stored with.

### Breaking: a bad shutdown timeout stops the boot (ADR-0047)

- **`TINA4_SHUTDOWN_TIMEOUT` must be a positive number of seconds.** `0`, a negative number, or anything that is not a plain decimal (`abc`, `30s`, `1e3`, `Infinity`) now stops the boot with a message naming the variable. It used to log a warning and drain for 30 seconds. Migrate: set a positive number (fractions are fine, `7.5`), or remove the variable for the 30-second default.
- **The timeout is the whole shutdown budget, split in two.** In-flight requests drain for `timeout - reserve`; the hooks, the database close and the final log flush then get a guaranteed reserve of `min(5s, timeout / 4)`, so a slow request can no longer eat the cleanup time. With the default 30s, requests drain for 25s. uvicorn's `timeout_graceful_shutdown` is now `ceil(drain)` (it was `round(timeout)`), and hypercorn's `graceful_timeout` is the drain.

### Added

- **`on_shutdown(callback)`** (`from tina4_python import on_shutdown`) runs a function, sync or async, when the process shuts down gracefully. Hooks run once, newest first, before Tina4 closes its own resources, so the database is still open; one that raises is logged and the next still runs. It returns a handle whose `remove()` takes the registration back, and registering once shutdown has started raises. `shutting_down()` says whether it has started. Both work on the built-in server and under uvicorn/hypercorn (from the ASGI lifespan).
- Shutdown logs the same events in all four frameworks: `shutdown_started`, `shutdown_timeout` (the drain deadline cut work off), `shutdown_resource_error` and `shutdown_completed outcome=drained|forced`.
- **`TINA4_COEP`, an opt-in Cross-Origin-Embedder-Policy header (ADR-0097).** Unset or blank sends
  no header, as before. `require-corp`, `credentialless` or `unsafe-none` is sent as written on
  every response the security headers reach (routed, static, 404); with `TINA4_COOP=same-origin`
  that makes the page cross-origin isolated, which `SharedArrayBuffer` and WASM threads need.
  Any other value sends no header and logs one warning naming it. Proven by `tests/test_coep_contract.py` on a
  real server.
- **`ormcollection_contract.json` (ADR-0064).** The shared fixture ADR-0064 owed now drives
  `tests/test_ormcollection_contract.py` against a real SQLite file and real PostgreSQL. No behaviour change: all
  four frameworks already agreed on every call.

### Changed

- A connect failure the database driver itself calls a timeout ("timeout expired", "timed out") is now reported as the Tina4 connect-timeout error naming `TINA4_DATABASE_CONNECT_TIMEOUT`, even when it arrives before the bound (libpq times itself on the wall clock). PHP already did this; the driver's error is kept as the cause.
- A database connect timeout is decided and reported on the monotonic clock only (as in PHP, Ruby and Node). It took the larger of the monotonic and wall-clock readings, so a wall-clock step (NTP, a resumed VM, WSL2, Docker Desktop) turned a fast connect failure into a "timeout" with a wrong elapsed time. `bound_was_reached` is removed; the pure `connect_timeout_failure(host, port, elapsed_monotonic, seconds)` no longer takes a wall-clock reading.
- A route parameter never carries a `..` segment: `/files/..`, `/files/%2e%2e` and `/files/a%2F..` now get 404 instead of reaching a `/files/{name}` route with `..` in the parameter (same in all four frameworks).
- New `Auth.needs_rehash(hashed)`: after the password check passes, it says whether the stored hash should be replaced with a fresh `Auth.hash_password(password)` (it is not in the `pbkdf2_sha256$iterations$salt$hash` form, or uses fewer iterations than new hashes). The generated `/api/auth/login` route now does this.
- The Api client treats a path as an absolute URL only when it starts with `http://` or `https://`; `httpbin/x` is now joined to the base URL (it was sent as the URL itself).
- **The gallery has moved to [tina4stack/tina4-demos](https://github.com/tina4stack/tina4-demos)** (ADR-0120) (the `python/` folder). If you deployed a gallery demo into `src/`, delete it; [`demos/README.md`](demos/README.md) lists the files. The package no longer ships `tina4_python/gallery/`, the dev admin no longer serves `/__dev/api/gallery` or `/__dev/api/gallery/deploy`, and the welcome page shows a short Demos section with links to the demos repository instead of the gallery cards and **Try It** buttons. The welcome page makes no request of its own.

### A swallowed cache error is logged (ADR-0024 amendment)

- A Redis/Valkey cache operation that meets a backend error still fails open (a miss, a no-op, `False`, a size of 0) and now logs `Cache <op> failed; serving fail-open (backend error swallowed)` with the error, for get, set, delete, clear and stats, on both the `redis` package and the raw transport. At most one line per operation per 60 seconds; the next one says how many were held back. A genuine miss logs nothing, and building a backend that cannot be reached logs only the "falling back to 'file'" line. Started by Schalk (SAB13711) in #428.
- The raw transport no longer drops an error reply: a rejected `SELECT` (a database index the server does not have) makes the backend unavailable, so the cache falls back to the file backend instead of running on database 0, and an error reply to the clear/stats key walk is logged instead of reading as an empty cache.

### Breaking: CORS policy validated at startup (ADR-0048)

- **`TINA4_CORS_ORIGINS=*` with `TINA4_CORS_CREDENTIALS=true` now stops the app at startup** with an error naming both settings (`CorsConfigError`; `run()` and `asgi()` exit 1, `TestClient` raises it). It used to warn and send no credentials header. Migrate: list the exact origins (`TINA4_CORS_ORIGINS=https://app.example.com`), or set `TINA4_CORS_CREDENTIALS=false` if the browser sends no cookies.
- **An invalid `TINA4_CORS_*` value stops startup** naming the setting: an origin with a path, query, userinfo or wildcard host, a scheme other than http(s), `*` beside other origins, an empty list entry (`a,,b`), a method or header name that is not a token, `*` in `TINA4_CORS_EXPOSE_HEADERS`, a credentials value other than true/false/1/0/yes/no/on/off, or a max-age that is not a whole number of seconds. A list may also be a JSON array (`["https://a.example","https://b.example"]`). A configured origin is compared as `scheme://host[:port]` lower-cased, so `https://App.Example:443/` matches the browser's `https://app.example`.
- **The policy is read once, after `.env`**, and every request uses it, including a `CorsMiddleware` registered by hand; changing the environment while the app runs changes nothing.
- **New: `Access-Control-Expose-Headers: X-Request-ID`** on an allowed cross-origin response (never on a preflight or a refusal), so browser code can read the request id. `TINA4_CORS_EXPOSE_HEADERS` changes the list.

### Added: the logger can name a wrapper's caller

- **`levels_back` on every `Log` event method** (`debug`, `info`, `warning`, `error`, `critical`; keyword-only). A logging helper passes `levels_back=1` and the `function` field (`TINA4_LOG_FUNC=true`) names the helper's caller instead of the helper. The default of 0 stamps exactly as before, a negative value counts as 0, and a depth past the top of the stack leaves `function` out. A lambda counts as a frame. The value must be an integer: `"1"`, `1.5`, `True` or `None` raises `LogArgumentError` naming `levels_back`, and nothing is written. A context field called `levels_back` is still ordinary data. Started by Schalk in #426.
- **The logger finds its own frames by module, not by function name.** An app function or facade method called `info` or `error` used to be skipped as if it were the logger: it was never stamped, and a facade that passed `levels_back=1` named one frame too high. Both are fixed.

### AutoCrud pagination bounds (PAGE-DEC-01)

- The list endpoint now clamps the low end the way it already capped the high end. `?limit=0`, a negative `?limit=` or a zero or negative `?per_page=` gives a one-row page (it used to read the whole table, past the 100-row cap), a negative `?offset=` becomes 0, and an offset past 9007199254740991 (2^53-1), sent directly or worked out from a huge `?page=`, is clamped to it instead of answering 500 (`OverflowError` on SQLite, `bigint out of range` on PostgreSQL). The envelope's `page` is worked out from the clamped offset. Thanks to Schalk (SAB13711), who wrote the clamp.
- The reported `page` is capped at 9007199254740991 as well. With the offset at that ceiling and `?limit=1`, the page worked out to 2^53, which the strict JSON encoder refuses, so `?offset=<huge>&limit=1` answered 500; it now answers 200 with `page` 9007199254740991. `DatabaseResult.to_paginate()` and `ModelCollection.to_paginate()` cap the page the same way for a direct caller.

## 3.13.170 - 2026-12-05

### Hardening and behaviour changes

- **A token always expires.** A lifetime of 0 now means the default lifetime (`TINA4_TOKEN_EXPIRES_IN`, then `TINA4_TOKEN_LIMIT`, then 60 minutes); a lifetime of 0 or less used to mint a token with no `exp`. A negative lifetime logs one warning. Every helper (`Auth().get_token`, `Auth.get_token`, `Auth.get_token_static`, module `get_token`, `refresh_token`, Frond form tokens) follows this rule; the static and module helpers used to ignore both settings. A setting that is not a positive whole number falls back to 60 with one warning (#390).
- **A failed Bearer token is a 401.** When the `Authorization: Bearer` token fails verification, the route gate answers 401 even if a body token, the session token or a live SSO session would authenticate the request (#390).
- **`FreshToken` keeps the expiry it arrived with.** For a body `formToken` the gate returns the same token instead of re-signing it with a new full lifetime (#390).
- `valid_token` returns `None` for a signed token whose payload is not a JSON object, and `validate_api_key` compares bytes, so a non-ASCII value is refused instead of raising (#390).
- A route with `@role()`/`@can()` that is also `@noauth()` keeps its guard in either order (no token is 401, the wrong role is 403). The route list and the Swagger document report such a route as needing a token (#387).
- With `TINA4_CSRF` on, a Bearer value with whitespace around it no longer exempts a write from the form-token check. The scheme is read in any case (`bearer`, `BEARER`) by the gate, `authenticate_request`, `AuthMiddleware`, `request.bearer_token()` and the form-token check (#387, #390).
- The Gallery Auth demo signs with its own demo key, so a token from its login route opens none of the application's routes (#390).
- **Password hashes:** `check_password` accepts a stored iteration count of plain ASCII digits from 1 to 5,000,000 and refuses anything else before hashing; `hash_password` raises `ValueError` outside that range. The default stays 260000 (#394).
- A JSON body with an unpaired surrogate escape (`\ud800` alone) is read as malformed JSON: the route gets the raw string (#394).
- **Sessions:** a failed store read keeps the cookie's id but marks it unconfirmed, so for the rest of that request nothing is written under that id and no cookie is sent. A session id that ends in a line break is no longer well formed (#391, #393).
- **Sign-in:** the README, example app and skill references now call `request.session.regenerate()` at sign-in, so the id the browser had before signing in does not open the signed-in session. Do the same in your own sign-in routes (#393).
- **SSO:** introspection mode (the default) now checks the ID token's `iss`, `aud`/`azp`, `exp`, `iat`, `sub` and `nonce`, as `TINA4_SSO_VERIFY=jwks` does; its `sub` must match the introspected subject, and a refresh that returns an ID token is checked the same way. `iat` is required in both modes. A wrong `state` gets a 400 without cancelling the sign-in in progress (#388).
- **SSO settings have ceilings:** `TINA4_SSO_CLOCK_SKEW` at most 300 and `TINA4_SSO_JWKS_MAX_AGE` at most 86400, plain ASCII digits only; anything else fails configuration with an error naming the setting (#394).
- **`request.path` is the path the router matches:** percent-escapes decoded once, except `%2F` and `%25`, so a middleware that checks the path sees what the router sees. `request.raw_path` is the path as sent (#392).
- **Response cache:** an entry never outlives the response's own `s-maxage`/`max-age`/`Expires`, and a response that is stale on arrival is not stored (#392).

### Fixes

- **Sign-out always works.** `POST /auth/logout` is public and ends the local session even after the provider's token lifetime has passed, or with no session. `post_logout_redirect_uri` defaults to the local path on the origin of `TINA4_SSO_REDIRECT_URI` instead of a bare path. A non-ASCII `state` is a 400, not a 500 (#388).
- **Logout clears the cookie:** `destroy()` on the request's own session sends an expired cookie (#391).
- **Concurrent session saves:** the file store writes to a temporary file and renames it into place, so a reader never sees a half-written record; saves of one session in one process take turns. Across processes the later save wins (documented in CLAUDE.md) (#391).
- The MongoDB session store's built-in client fails loudly on an `ok: 0` reply, and the built-in Redis/Valkey client counts bytes, so a non-ASCII password or key prefix works (#393).
- A status set with `response.status()` is kept by a body helper called without a status (#392).
- `Api()` built without a base URL sends its Authorization header, and per-call Authorization/Cookie headers, to the URL each call names. A redirect to another origin still drops them (#392).
- A header, query string or form byte that is not valid UTF-8 reads as U+FFFD instead of ending the request with an exception (#392).
- The rate limiter sweeps idle addresses once a window instead of once a minute (#389).

### Windows

- **Port takeover:** the `netstat` holder lookup matches the local port exactly. A listener on 51230, or a connection whose far end was 5123, used to count as holding port 5123, so a free port was refused (#395).
- **Boot port probe:** the probe binds the host the server is about to bind, with the server's own options, and only binds (a listening probe accepted and dropped early clients). It used to probe 127.0.0.1, so a stale server on `TINA4_HOST` went unseen and the real bind failed with "address already in use"; this also affected Linux (#395).
- **ArangoDB connect timeout:** the adapter makes one connect attempt bounded by `TINA4_GRAPH_CONNECT_TIMEOUT` and raises `GraphConnectTimeout`. The driver's own retries held a connect to a down server for 18 to over 50 seconds (#395).
- **Dev-admin metrics:** `GET /__dev/api/metrics/file` starts `tina4 metrics` through the same spawn helper as the other dev-admin commands, so when the client is a batch file on Windows the path is not re-parsed by a shell (#395).
- **MCP import check:** the check after `file_write` now runs on Windows (it looked only for `.venv/bin/python3` and missed `\` paths), `file_write` reports `/` paths on every OS, and the module name is passed as an argument instead of being placed in the `python -c` code (#395).
- The full suite runs on Windows against the lab services, and never writes the real user home (#395).

### Behaviour changes users will notice

- **Rate-limit settings are checked at startup.** A `TINA4_RATE_LIMIT` or `TINA4_RATE_WINDOW` that is not a positive whole number raises `RateLimitConfigError` naming the setting, and `run()`/`asgi()` exit 1. `false`, `0`, `no` or `off` switches every limiter off (logged once); `0` used to refuse every request. The policy is read once, at startup. Health and readiness probes are never counted (#389).
- **SSO starts while the provider is unreachable.** One warning is logged and the app serves; the SSO routes answer `503 SSO_PROVIDER_UNAVAILABLE` and retry discovery at most once every 60 seconds. A wrong discovery document still stops startup (#394).
- **`TINA4_SESSION_TTL=0` never expires,** and the cookie now lasts for the browser session (it used to go out with `Max-Age=0`). Negative, decimal and text values use 3600 with one warning (#391).
- An invalid `TINA4_SESSION_NAME` (not an HTTP token) is replaced by `tina4_session` with one logged error (#393).
- A MongoDB session store with credentials (in `TINA4_SESSION_MONGO_URI` or the new `TINA4_SESSION_MONGO_USERNAME`/`TINA4_SESSION_MONGO_PASSWORD`) logs in through pymongo only; without pymongo each operation fails with an error naming it (#393).
- Under an ASGI server `request.path` used to be fully decoded; `%2F` and `%25` now stay encoded there (#392).
- On a request the auth gate refuses, the route's own after-hooks no longer run; the app-wide after-hooks still do (#392).

### Upgrade notes

- If your app ever minted tokens with a lifetime of 0 or less, those tokens never expire: rotate `TINA4_SECRET`.
- Behind a TLS-terminating proxy, list it in `TINA4_TRUSTED_PROXIES` (or set `TINA4_SESSION_SECURE=true`). Only a listed proxy's `X-Forwarded-Proto` counts for the session cookie's `Secure` flag, HSTS and the CORS same-origin check, and the rate limiter tells clients apart only through a listed proxy.
- A MongoDB session store with credentials needs `pymongo` installed.
- An invalid rate-limit setting now stops startup: check `TINA4_RATE_LIMIT` and `TINA4_RATE_WINDOW` before you deploy.

## 3.13.169 - 2026-12-02

### Breaking

- **A `src/` file that fails to load stops startup outside `TINA4_DEBUG`.** The process exits with status 1 and names the file, instead of serving without that module. In debug mode a file that fails is logged and skipped, as before. **Upgrade:** fix the import error, or set `TINA4_STRICT_DISCOVER=false` to restore the old behaviour (ADR-0112) (#349).
- **Database URL query options are now passed to the driver (ADR-0113).** An option the engine or driver cannot honour (for example `?encrypt=true` on pymssql) fails at connect instead of being ignored, and `?sslmode=require` now actually applies. **Upgrade:** remove an option your driver cannot honour from the URL (#346).
- **`Api` returns a body that is not valid UTF-8 as `bytes`,** not a garbled string (ADR-0109). Valid UTF-8 is still parsed as JSON, else returned as text (#345).
- **Route handler binding:** a parameter named `request`/`req` always receives the request and `response`/`res` the response, even when a path parameter has the same name. A lone `request` parameter used to receive the response. `(request, id, response)` now binds by position (#345).

### Added

- **SSO ID-token verification against the provider's JWKS.** `TINA4_SSO_VERIFY=jwks` verifies RS256 and ES256 tokens (`iss`, `aud`, `azp`, `exp`, `nbf` and `nonce`) and works with Microsoft Entra ID. New settings: `TINA4_SSO_CLOCK_SKEW` (default 60 seconds) and `TINA4_SSO_JWKS_MAX_AGE` (default 3600 seconds). A token without a `kid` is accepted only when exactly one key fits. In the default introspection mode, UserInfo is merged only when its `sub` matches the token's (ADR-0114) (#348).
- **`TINA4_DB_RECONNECT_RETRY`** (default `true`) controls whether a query is re-run after a lost connection is re-established. Connect hooks registered with `add_connect_hook` are replayed on every new connection, so session state survives a reconnect (#349).
- **`TINA4_WS_MAX_CONNECTIONS`** (default 10000) now applies to the built-in server: a connection past the limit gets 503 before the handshake, and a closed connection frees its slot (#353).
- **`TINA4_WS_MAX_FRAME_SIZE`** (default 1 MiB): a refused frame is now logged as a warning, and a 64-bit length with the top bit set on the frame header is refused (#352).
- `tina4 init` writes `uv.lock` when `uv` is on the path, and the generated Dockerfile builds with or without one (#351).

### Fixed

- **Fork safety:** a forked child (for example under `gunicorn --preload`) never uses a database connection it inherited from its parent (#355).
- **Middleware hooks:** a synchronous hook now runs in a worker thread instead of blocking the event loop, and an `async def` hook now actually runs, so one that returns `False` now denies the request (#349).
- **WebSocket server:** a route registered with `@conn.on_message` on the standalone `WebSocketServer` is no longer closed right after the handshake, and the server closes its side when a client leaves (#352).
- **`generate`:** only `route` takes a nested name (such as `reports/sales`); the other generators refuse one before writing anything, and a generate that fails part-way removes what it wrote (#350).

### Security

- A database URL's secret-valued query options (`pass`, `pwd`, `passwd`, and any name containing `password`, `secret` or `token`) are masked wherever a URL is shown (#357).
- A WebSocket connection is released when the peer closes its side, with a regression test (#354).
- An error raised after a response has started is logged and the response is ended, with a regression test (#356).

### Changed

- The scaffolded and bundled Dockerfiles pin their bases to `python:3.13-alpine3.23` and `alpine:3.23`, and `tina4 init` writes the same Dockerfile (#351).
- Single-connection transaction isolation under concurrent requests is pinned by a regression test (#347).

## 3.13.167 - 2026-11-30

### Security

- Routes match the raw request path (ASGI `raw_path`, exposed as `request.raw_path`), not the decoded one (GHSA-7vj6-vpp6-r82q, low). An encoded slash (`%2F`) can no longer cross a segment and pick a different route, and `/admin%0A` no longer matches `/admin` (patterns are anchored with `\Z`). Path parameters are decoded exactly once with `unquote` (`+` stays `+`), which also fixes parameters arriving still encoded on the built-in dev server (#339).
- The `Api` client no longer follows a redirect from https to http; it returns the 3xx with an error instead of resending the request in clear text (GHSA-9pmj-4fhx-wh27, low) (#339).
- CSRF form tokens fail closed on session binding. A form token's `session_id` must equal the id of the request's session, read through the session's own accessor. A bound token is refused when the session cannot be resolved, and an unbound token is refused on any request that has a session; both used to pass. Forms rendered with `form_token()` during a request are unaffected, including a first visit. **Upgrade:** code that posts a hand-minted `get_token({"type": "form"})` or a token rendered outside a request must render the form in the request instead (#340).

### Fixed

- `Api`: an explicit `content_type` wins (also over a stream's per-call header), else a Content-Type configured on the client, else `application/json`. The `application/json` default no longer overwrites a configured Content-Type (#341).

### Changed

- The health endpoint's production body `{"status", "uptime", "framework"}` (with `version` only under `TINA4_DEBUG=true`) is now recorded as ADR-0078 and proven on a real server in both modes. The MCP docs now say that `TINA4_API_KEY` is accepted only as the MCP transport's fallback while `TINA4_MCP_TOKEN` is unset (#342).

## 3.13.166 - 2026-11-24

### Security

- Database URL redaction never prints the password (GHSA-h2mr-m3v3-cq8c, reported by Michael Smit). A password containing `/ ? # @ %` or a space, a URL with one slash or no colon after the scheme, a URL with no host, or a non-numeric port printed the password, or part of it, in startup logs, connection errors and exception messages; a parse error also re-raised the stdlib message that quotes it. One rule now finds the password (userinfo ends at the last `@`), one parser refuses a malformed URL without echoing it and never chains the stdlib error, and every adapter, cache, queue, session, graph and backplane URL goes through them. An unencoded `@` in a path or query is refused (encode it as `%40`); `scheme:/` and `scheme//` are refused; AMQP credentials are percent-decoded, and a RabbitMQ `TINA4_QUEUE_URL` needs its `amqp://` scheme (a bare `host:port` used to be accepted); userinfo in a Kafka URL is dropped (credentials come from the SASL settings) (#334).
- A bare `any()` route keeps writes secure by default (ADR-0019). `Router.any`, `@any_method` and group `any()` registered one ANY route that was public for every method, so anonymous POST, PUT, PATCH and DELETE reached it where `Router.post` on the same path answers 401. Reads stay public; writes need a token unless the route says `.no_auth()` / `@noauth()`. An app that relied on anonymous writes to a bare `any()` route must add `.no_auth()` (#333; same in tina4-ruby#191).

### Fixed

- A failing seed file fails loud (ADR-0108). `seed_dir` swallowed a failing file and returned a shorter list; it now stops at it, logs it and raises `SeedError` naming the file, the files that ran before it and the cause. It also calls a seed module's `run(db)`, the shape `generate seeder` writes, which it never did. `tina4python seed` runs through `seed_dir` and exits 1 on a failure (#331).
- Windows: the built-in server shuts down gracefully on Ctrl+C, Ctrl+Break and a service stop (it had no handler and was killed mid-request), and `stop()` drains instead of terminating the process (#332).
- Windows: CLI and log output is UTF-8 on a pipe or redirect (the locale codepage raised `UnicodeEncodeError` on the CLI's status marks) (#332).
- Windows: a `tina4.cmd` client receives its arguments intact (cmd.exe expanded `%VAR%`, dropped `^` and ran the part after `|`), and dev-admin finds `npm`, `composer`, `bundle` and `gem` (#332).
- Windows: startup migrations take a real file lock (`msvcrt`), so concurrent workers no longer each apply every migration (#332).
- Every JSON and text file the framework reads or writes is UTF-8 on every platform (#332).
- Dev-admin's peak memory is the server's own. Without psutil it read `ru_maxrss`, which Linux starts at the parent's size at fork, so a server started by a large process reported that process's size as its peak; it now reads `VmHWM` (#334).

### Changed

- The test suite passes on Windows (#332).

## 3.13.165 - 2026-11-22

### Fixed

- Windows: the broken-import marker name drops the drive letter's colon. It kept `C:` in the filename, so NTFS wrote an alternate data stream and the `data/.broken/*.broken` listing that `/health` reads never found the marker (#328; same rule in tina4-php#372, tina4-ruby#183, tina4-nodejs#211).
- Windows: ProjectIndex keys, entry paths and the reported index path always use `/`, matching PHP; they used `\` on Windows (#328).
- `tina4python migrate:create add things` writes `<ts>_add_things.sql`, not `<ts>_add things.sql`. The CLI slugs the description the way `create_migration()`, the MCP `migration_create` tool and the other three frameworks do. A description with no letter or digit is refused with the usage message instead of writing `<ts>_.sql`; existing migration files are untouched (#329).

### Changed

- AI skills: tina4-developer-python carries `updated_for_version: 3.13.165`. Its content changed in 3.13.164 while the field still said 3.13.147, so an older install reported itself current; it now reports itself out of date.

## 3.13.164 - 2026-11-17

### Fixed

- Class-level template globals, filters and tests (`Frond.add_global` / `add_filter` / `add_test`) now reach every page `response.render` produces, whether they are registered before or after the first render; before, the response engine copied them once and a later registration never reached a page. The auto-wired `t()` accepts a params map: `{{ t('welcome', {'name': n}) }}` (it raised `takes 2 positional arguments`). Instance-level registrations stay local to their engine (#324, #326; ADR-0106, ADR-0107; parity with tina4-php, tina4-ruby, tina4-nodejs).
- `tina4python serve` no longer prints "Port N is in use; takeover is disabled outside dev mode" for a port nothing holds. Takeover was refused before anything checked for a holder; the CLI now tries the bind first, so a free port says nothing and a held port is still refused with the same message (#318, parity with tina4-php#362, tina4-ruby#173, tina4-nodejs#198).
- A configured database that cannot be reached no longer logs "Startup migrations skipped (no database configured)". The message now says the database is configured but could not connect, names the URL without its credentials, and gives the error (#319).
- `/__dev` memory figures report the process's current memory, not its peak, when psutil is not installed. Both `/__dev/api/status` and `/__dev/api/system` carried the peak resident set size, so a server that grew once kept showing its high-water mark. Measured against the kernel's own figures in a real process (#320, from #316 by a contributor).

### Security

- Optional extras no longer admit releases with published advisories: `cryptography>=50.0.0` (was `>=42.0`), `mysql-connector-python>=9.1.0` (was `>=9.0`), `pymongo>=4.18.3` (was `>=4.18.2`). The locked versions were never affected (#314).
- dnspython 2.9.1 -> 2.9.2 (GHSA-vvf4-9x63-8xvv). A new `Dependency audit` workflow checks every `uv.lock` pin against the PyPI/OSV advisory database on dependency changes and weekly; it found this one on its first run (#317).

### Changed

- AI skills: the tina4-maintainer skill is split into an always-loaded floor plus on-demand references, with a debugging procedure and a merge gate; 70+ contradictions found by a skills audit are fixed against the code; every app-builder skill now forbids patching the framework to work around a bug (report it instead); tina4-js routing defaults to history mode, as the router does (#321, #325).
- AI tool files: the default port is 7146 in `AGENTS.md`, `.cursorrules` and the generated codex context; `.cursorrules` / `copilot-instructions.md` point at `CLAUDE.md` for the full API, since `llms.txt` is now a link index (#323).
- `llms.txt` follows the llmstxt.org specification: a summary, a short quick start, and link lists to the markdown docs; stale facts corrected; a CI check keeps it conformant (#322).

## 3.13.163 - 2026-11-13

### Fixed

- A Kafka tombstone no longer stops the consumer short. 3.13.162 stopped the crash but answered a tombstone with `None`, so a single-pass drain (`consume(poll_interval=0)`, e.g. a cron consumer) read it as an empty queue and never reached the records behind it, and the raw-socket client (no confluent-kafka installed) never moved past a tombstone at all. Both clients now skip tombstones (and empty values on the raw client) and keep reading within the dequeue deadline (1 s steady state, the assign timeout on first subscribe); once past a tombstone the raw client caps the broker long-poll to the time left, and it stops rather than spins if the offset would not advance. Nothing is committed on the tombstone path: on confluent, acknowledging the next record commits past the skipped tombstones; the raw client keeps its offset in memory, as before. Verified against a live broker producing real tombstones (#309, parity with tina4-php#357, tina4-ruby#169, tina4-nodejs#194).
- `@tests` judged the coroutine an `async def` test returns instead of its result: `expect_true` always passed, `expect_equal` always failed, and an exception inside the test was never seen. `run_all()` now awaits any awaitable a test returns and judges the result, with `run_all(timeout=30.0)` cancelling and reporting a test still pending after the timeout (#307, parity with tina4-nodejs#191).
- An `async def` MCP tool or resource returned the text of a never-awaited coroutine. `tools/call` and `resources/read` now await an async handler: the async HTTP routes (and the `/__dev/mcp` endpoints) use the new `handle_message_async()` / `dispatch_http_async()` / `dispatch_sse_message_async()`, and the synchronous `handle_message()` runs an async handler to completion when no event loop is running, or returns a JSON-RPC -32603 error naming `handle_message_async()` when one is. A handler that raises becomes a -32603 error. Sync handlers are unchanged (#311, parity with tina4-nodejs#193).
- `TINA4_CORS_ORIGINS` set only in `.env` was ignored under `run()`, `asgi()` and `TestClient`, because the CORS singleton is built at import, before `.env` is loaded. It is now re-read in place after `.env` loads, so an allowed origin gets its `Access-Control-Allow-Origin` (#305).
- `/__dev` reported a 40 MB server as 0.04 MB: `ru_maxrss` is kilobytes on Linux and the BSDs but bytes on Apple's kernels, and both endpoints divided wrongly. One helper now converts it correctly per platform (#306).
- The route example in the generated AI context files (cursor, copilot, windsurf, aider, cline, codex) showed `response({{"users": []}})`, a set holding a dict that raises `TypeError` when copied into a route. It now passes a dict (#302).

## 3.13.162 - 2026-11-10

### Fixed

- Kafka tombstone (null-value) records no longer crash the consumer. A tombstone — a record whose value is `null` (Debezium deletes, log-compacted delete markers) — reached `msg.value().decode()` on the confluent path, and `None.decode()` raised `AttributeError`, which escaped `consume()` and killed the consumer thread; because the tombstone sits at the committed offset it was a poison pill that re-crashed on every restart. The consumer now skips a null-value record and continues, so a following real record is still delivered. Verified against a live broker with a real tombstone (no mocks) (#303).

## 3.13.161 - 2026-11-09

### Fixed

- TestClient now loads `.env` the way the app does (first-wins, `.env.local` then `.env`), so a test that does not boot the app still sees `TINA4_SECRET` and other variables instead of failing with a misleading error that points at `.env` (#296).
- `TestResponse` response-header lookups are now case-insensitive, matching `get_all`, so an assertion like `headers.get("Location")` finds a header emitted as `location` instead of missing it; the stored shape (lower-case keys, last value, emission order) is unchanged (#300).

## 3.13.160 - 2026-11-07

### Fixed
- The secure-by-default auth gate answered a tokenless request to a protected route with
  a raw `401 {"error": "Unauthorized"}` JSON body whatever the client's `Accept`, and a
  role/permission-guarded (RBAC) route answered a bare `403` the same way — so a browser
  that posted a form after its session expired saw raw JSON instead of the error page. Both
  now route through the shared negotiated renderer every other framework error already used
  (ERR-DEC-02): a browser gets `errors/401.twig` / `errors/403.twig`, an API client the
  `{error, code, message, status, request_id}` envelope (#342).
- A middleware `before_*`/`after_*` hook that raised answered a raw
  `500 {"error": "Internal Server Error", "status": 500}` body regardless of `Accept` and
  with no request id. `Middleware.middleware_500` now negotiates the same way —
  `errors/500.twig` for a browser, the JSON envelope with the request id for an API client —
  while keeping the exception out of the body (CWE-209) (#342).
- `401` gained its `UNAUTHORIZED` entry in the error-code-name map, so the negotiated 401
  JSON envelope carries a real code rather than `HTTP_401`.

## 3.13.159 - 2026-11-06

### Fixed
- `@template` on a plain `def` handler answered 500 ("object dict can't be used in
  'await' expression") because the wrapper always awaited the handler; it now awaits
  only an awaitable result, so a sync `def` works like the route decorators (#287).
- A route that returned a dict/list/str instead of calling `response(...)` answered an
  empty 200 with no error and no log line — the value was dropped. The return is now
  coerced through the auto-detecting `response()` callable (dict/list → JSON, str →
  HTML/text, ORM/DatabaseResult → JSON), so "return an object and it becomes JSON" is
  true. `None` still leaves a handler-written response untouched (#289).
- `generate route/service/queue/websocket/listener` co-emitted a test that asserted the
  stub still raised `NotImplementedError`, so filling the handler in correctly turned the
  project's own suite red. The generated test now asserts the handler is wired and stays
  green both as the scaffold stub and once implemented (#270).
- Startup auto-migrate (and `tina4 migrate`) applied a freshly scaffolded comment-only
  migration and recorded it passed, so the real SQL written later under the same filename
  never ran. The runner now keeps a migration pending while it still bears a `tina4:edit`
  marker and has no executable SQL; a scaffolded `CREATE TABLE` is real DDL and still
  applies (#288).
- `migrate:create create_*_view` scaffolded a runnable `CREATE TABLE <name>_view`, so
  `migrate` built a table and never the view. A `*_view` name now scaffolds commented
  `CREATE VIEW` guidance that is kept pending until written (#297).

## 3.13.158 - 2026-11-05

### Added
- Raw TCP service primitive (feature 142, ADR-0102): an in-process TCP listener with
  on_connect/on_data/on_close callbacks and a connection registry for server->device push.
- ORM chainable `skip()` / `offset()` / `take()` on the query builder.
- CodeQL static security scanning in CI.

### Changed
- Kafka queue backend commits consumer-group offsets durably, per record, and consumes
  externally-produced records (ADR-0105).
- Frond `date` filter accepts both strftime and Twig/PHP `date()` letters (ADR-0103); an
  unclosed `{% block %}` now fails loud (ADR-0104); `form.collect()` sends every selected
  option of a `<select multiple>`.

### Security
- frond.js no longer sends the signed-in bearer token to another origin or accepts a
  FreshToken from one, and no longer writes the token into a `formToken` field
  (GHSA-q2gc-fpw5-3v3c).
- The dev-reload WebSocket is gated on the raw socket peer, not only the Host header (GHSA-5v67-j89x-2v35).
- Resolves additional advisories shipped in this release; full notes in the documentation.
- The request logger logs the path only, keeping query-string secrets out of the log (GHSA-c2qv-79ww-9pfw).
- uv.lock drops the unused pillow dependency and bumps dnspython/certifi off vulnerable releases.

## 3.13.157 - 2026-11-02

### Fixed
- Frond no longer hangs when a child template's last `{% endblock %}` is
  malformed (its closing `}` missing). `_extract_blocks` pairs each block with
  its `{% endblock %}` using a depth counter, and when the inner scan found no
  closing tag it broke out without advancing - so the outer loop re-found the
  same `{% block %}` forever and the render never returned or raised. It now
  skips past the malformed open tag, the same as the already-correct
  scan-ran-off-the-end path, so a template typo renders (minus the unclosed
  block) instead of hanging the request. (tina4stack/tina4-python#271)

## 3.13.156 - 2026-11-01

### Added
- Kafka queue: `Queue.push(data, raw=True)` (and `produce(..., raw=True)`) now
  produces the value with NO Tina4 envelope (`{payload, priority, attempts}`) and
  no injected `id`, so a non-Tina4 service consuming the topic receives the exact
  top-level schema it expects (tina4-python#264). It is a Kafka-only option; the
  file/rabbitmq/mongodb backends refuse `raw=True` by name (the envelope is
  internal bookkeeping that pop/retries/dead-lettering depend on, so there is
  nothing to omit). The default `raw=False` path is unchanged. `pop()` already
  unwraps both shapes (`result.get("payload", result)`).

### Fixed
- `migrate:create` next steps named `tina4 migrate --rollback` and
  `tina4 migrate --status`, flags `migrate` does not accept — a person or model
  following the hint hit an error on the first command. They now name the
  commands that exist: `tina4 migrate:rollback` and `tina4 migrate:status`
  (tina4-python#268). Also closed two consistency gaps the report found: `migrate`
  applies both `.sql` and `.py` migrations, but `migrate:status` listed only
  `.sql` as pending and startup auto-migration only triggered on a `.sql` file —
  so a pending `.py` migration was invisible to status and never auto-applied at
  boot. `migrate()`, `get_files()`, `status()` and the startup gate now share one
  discovery helper that globs `.sql` + `.py`. (Python-only: the hint and `.py`
  migrations are python's.)
- Kafka queue: the confluent consumer hardcoded `auto.offset.reset: earliest`, so
  every NEW consumer group replayed the entire retained backlog on first start
  with no way to opt into `latest`. It now reads `TINA4_KAFKA_AUTO_OFFSET_RESET`
  (then the bare `KAFKA_AUTO_OFFSET_RESET`), defaulting to `earliest` so current
  behaviour is unchanged (tina4-python#263). Takes effect on the confluent-kafka
  consume path; the zero-dependency raw fallback always reads from the earliest
  retained offset.

## 3.13.155 - 2026-10-29

### Fixed
- CLI generator: `generate route --model`, `generate auth` and `generate crud`
  emitted `async def` handlers whose bodies call the **sync** ORM
  (`Model.where` / `find_by_id` / `create` / `save` / `delete`, or
  `Crud.to_crud`), so every request logged tina4's own ADR-0074 warning ("sync
  fetch() ran on the event loop … it blocks every other request"). They are now
  plain `def`, which Tina4 runs in a worker thread (tina4-python#261). Parity:
  PHP/Ruby are synchronous (no event loop); Node's generated handlers already
  `await` the async ORM.
- CLI generator: the co-emitted gate and auth tests baked
  `TINA4_SECRET="test-secret"` (11 bytes), which auth refuses (ADR-0079: an HMAC
  JWT secret must be ≥ 32 bytes), so the generated write test failed on a
  brand-new app. The generator now bakes `secrets.token_hex(32)` at generation
  time, as `init` does for `.env` (tina4-python#259). Parity: PHP restores a
  valid default secret for its test suite, Ruby signs with RSA keys, Node's
  generated secret is already ≥ 32 bytes.
- `serve` (debug): the test port is the main port + 1000, so a main port above
  64535 pushed it past 65535 and the bind raised `OverflowError` — which the
  AI-port bind's `except OSError` did not catch — killing the server. Ephemeral
  ports run to 65535, so a harness that grabs a free port hit this often. The
  out-of-range test port is now skipped with a warning and the main port still
  serves (tina4-python#260). Parity: this brings Python in line with PHP
  (`@stream_socket_server` → skip), Ruby (`rescue SocketError/SystemCallError`)
  and Node (`aiPortInRange` guard), whose code already handled it.

## 3.13.154 - 2026-10-23

### BREAKING
- Realtime (WebRTC): `GET /api/rtc/config` (which mints ephemeral TURN
  credentials) and the `/ws/rtc/{room}` signalling socket now require a valid
  token by default (ADR-0101, #252). They were public, with no way for an app to
  close them, so the TURN relay was an open resource. Opt out with
  `TINA4_RTC_REQUIRE_AUTH=false` (or `0`/`no`/`off`) for anonymous calling; any
  other value keeps them secured. If your app relied on the open routes, set
  that env var.

### Fixed
- Frond: a bare reference to a zero-argument callable global is now invoked and
  its return value used for both `{{ g }}` output and `{% if g %}` truthiness,
  matching Node (ADR-0085, tina4-documentation#90). `g()` still calls exactly
  once; a non-callable global and a callable that declares parameters are
  unchanged.
- CSP: the per-response nonce is no longer injected into a `script-src` /
  `style-src` directive that already carries `'unsafe-inline'` (ADR-0100,
  tina4-php#330). A browser ignores `'unsafe-inline'` once a nonce joins the same
  directive, so inline content an app deliberately allowed through `TINA4_CSP`
  was silently blocked from 3.13.143 on. The app's explicit choice now wins; the
  strict default policy is still nonced.

### Changed
- Skills: the maintainer skill gains an off-skill self-audit reflex, and four
  bundled skill descriptions were refolded to valid YAML.

## 3.13.153 - 2026-10-21

### Fixed
- Skills: restore the bundled AI skills that earlier releases dropped —
  tina4-seo and tina4-a11y (#117), and tina4-design's stop-and-wait approval
  gates (#128). No framework code change; this release re-tags the restored
  skills so the install bundle and its CDN fallback mirrors carry them again,
  and the bundle generator now refuses to ship a skill set smaller than the one
  already published.## 3.13.152 - 2026-10-20

### Fixed
- Database: the PostgreSQL adapter recovers after a dropped connection even
  when the first reconnect attempt itself fails (a failover before the new
  primary answers); it used to wedge - every statement failing until a
  restart - once a reconnect failed (#242). Reconnect-after-drop is now at
  parity across PHP, Ruby and Node.js too (#244).
- CLI: `--help` / `-h` on any command prints that command's usage and changes
  nothing. Before, handlers never looked for it and ran for real:
  `generate model --help` wrote a model named `--help`, `lint --help` installed
  ruff, `migrate --help` created `app.db`.
- CLI: an unknown option is refused with a did-you-mean (`--feilds` →
  `--fields`) instead of being silently dropped, and a value option given no
  value is refused instead of crashing (`--fields`) or being ignored (`--every`).
  `--name=value` works as well as `--name value`. `test` still hands its
  arguments to pytest unchecked.
- CLI: `generate` refuses a name that starts with `-`.
- CLI: `ai --all` installs every context file, as its help says; it opened the
  menu before.
- CLI: `generate crud <Name> --skip-model` works. `generate model` has always
  suggested it, but no generator had the option; it was silently ignored and
  would now be refused.

## 3.13.151 - 2026-10-15

### Security
- Cross-Origin-Opener-Policy joins the default security-header set (`TINA4_COOP`,
  default `same-origin-allow-popups`). It pairs with a COEP header to unlock
  `SharedArrayBuffer` and WASM threads in the browser.
- S3 storage is a zero-dependency SigV4 client (no boto3). It now fails loud on a
  missing credential, retries 429/5xx and dropped connections with capped backoff,
  honours `Retry-After`, and keeps the endpoint path prefix.
- MongoDB keeps bound values out of the parsed SQL text.
- CRUD attributes are de-raw'd, the 302 redirect is guarded, CodeQL core findings
  are cleared, and uploaded files are created owner-only (0600).

### Performance
- The dispatch pipeline no longer blocks the asyncio event loop. Session load and
  save, the WebSocket backplane publish, and realtime chat and upload I/O are
  offloaded to threads, so concurrent requests that hit a blocking session backend
  no longer serialise behind each other.

### Docs
- The README built-in feature count is corrected (55 -> 140).

## 3.13.150 — 2026-10-11

### Dev admin
- The dev dashboard's AI now talks to the `tina4 ai serve` gateway on :11435, never
  to a model directly: the proxy and the plan `flesh()` default both repoint off the
  raw model port. The proxy relays NDJSON streaming end to end.
- Split preview `/__dev/split` serves the shared `tina4-dev-admin-split.html` asset
  (device frames + live preview), and the scaffold panel is data-driven from the CLI
  generators (model, route, base, page, crud, …) with a surgical reveal of new files.
- Code Landscape metrics: bubbles settle on a world sized to the project and are free
  to spread; zoom-out works and Fit frames the whole layout (was crammed into the
  viewport). Shipped in the shared SPA bundle.

## 3.13.149 — 2026-10-10

### CRUD
- A CRUD admin page out of the box: `Crud.to_crud(request, model=Model)` renders a
  searchable, sortable, paginated admin screen and registers the model's AutoCrud routes (ADR-0094).

### Migrations
- Startup auto-migration holds a cross-process lock, so concurrent boots apply each migration
  exactly once; the SQLite/Firebird lock file now lives in the system temp dir (#277).

### Dev server
- The dev dashboard and toolbar are reachable from a Docker dev box via `TINA4_DEV_ALLOWED_PEERS`;
  a viewer the gate refuses gets no toolbar (#279).
- The database layer accepts the `pgsql://` scheme as an alias of postgres (#280).
- A configurable SMTP timeout is reported as a timeout instead of hanging the request (#278).

## 3.13.148 — 2026-10-05
### Sessions
- An anonymous request no longer stores a session or sets a session cookie when nothing was ever put in it. A request that only marked the session changed without leaving data in it (deleting a key it never had, `clear()`, `regenerate()` on an empty session) is treated the same — a record with no data is not a session. Requests that store a value, or that arrive with a cookie for an already-stored session, behave as before, so session storage no longer grows with anonymous traffic (static files, 404s, health checks). Fixed across all four frameworks.

## 3.13.147 — 2026-10-05
### Dev MCP tools (fixes tina4-php#271)
- `database_columns` reads schema metadata, so an empty table returns its columns; a missing table returns a clear `table not found` error.
- Tool argument validation returns an actionable `missing/unknown argument` error instead of a raw language error or 500; `api_method` now populates `params` and `return`.
- `route_list` entries include each route's `middleware`, so a middleware-guarded route is distinguishable from an open one.
- A new route file added while the server runs surfaces a signal instead of silence.
- Developer skill corrected: per-language hot-reload reality, and `api_method` shown with argument names.

## 3.13.146 — 2026-10-04
### AI skills
- Every skill now opens with a content list (table of contents) and a degrees-of-freedom legend (what is inviolable, what is a default, what is judgement).
- New `tina4-cli` skill documents every `tina4` command and flag and the scaffolding discipline.
- `tina4-maintainer` gains task checklists (PR review, release, installer signing, parity sweep); `tina4-design` split into focused reference files.
- Skills installer now supports one-level-nested references; `install-skills.ps1` re-signed.
### Framework
- No framework code changes - the version bump carries the skills release across all four frameworks at parity.

## 3.13.145 — 2026-10-03

The Api client no longer carries an application-configured header onto a different origin. Credentials travel under many names (`X-Api-Key`, a custom bearer header), not just `Authorization`/`Cookie`, so the cross-origin rule is now a strict keep-list: on a redirect to a different scheme/host/port, only content-negotiation and transport headers (`user-agent`, `accept`, `accept-encoding`, `accept-language`, `content-type`, `content-length`) cross; every configured or per-call header is bound to the origin it was meant for and dropped on the hop. A same-origin redirect keeps them. Proven with real two-origin servers, not mocks. No required runtime dependencies.

## 3.13.144 — 2026-10-02

HEAD responses are now locked to exactly one `Content-Length` on the wire, equal to the length the GET would have sent. A HEAD that emits two differing `Content-Length` headers is malformed (RFC 7230 s3.3.2) - lenient clients (curl, browsers) tolerate it and show 200, but a strict proxy (nginx) rejects the upstream with 502, so an app behind such an ingress broke on every HEAD (link checkers, the Facebook validator, uptime monitors) while 'it works locally'. Python already emitted a single, correct `Content-Length` (the header builder dedupes case-insensitively); this release LOCKS it with a conformance test asserted on the real ASGI header LIST, because a dict/fetch/curl collapses a duplicate and proves nothing. Companion to the tina4-php fix in the same release, where a routed HEAD shipped `Content-Length: 0`. Also internal: the serve-debug readiness harness is unified on the `Server:`-banner identity guard across all four frameworks, and a carbon-benchmark drift (a removed `scss` import) is fixed so `carbon_benchmarks.py --carbon` runs clean. No runtime behaviour change in python. The framework still has no required runtime dependencies.

## 3.13.143 — 2026-10-01

A fresh project's own styling now loads under the strict default Content-Security-Policy. The framework serves `default-src 'self'`, which a browser enforces by refusing every inline `<style>` and `<script>` -- so a new project rendered unstyled with its scripts blocked. The framework now mints one nonce per response, injects it into the `style-src` and `script-src` directives, and stamps it on every inline block it emits, de-inlining the `style=` and `on*=` attributes it used to rely on; a template that needs an inline block stamps `csp_nonce()` on it (ADR-0088, #190). A session's expiry now slides on activity: a read-only request that touched a stored session re-writes the merged record to move the deadline forward, so a request in flight next to a logout no longer loses the wrong state (ADR-0087, #189). Internally, the serve-debug readiness probe is identity-guarded so a foreign server on a reused ephemeral port can no longer be mistaken for the child under test -- a continuous-integration flake fix with no runtime change (#191). The framework still has no required runtime dependencies.

## 3.13.142 — 2026-09-30

A session that regenerates its id mid-request now re-emits the session cookie, so the browser is handed the new id instead of quietly keeping the old one -- the behaviour that defeats session fixation after a login or a privilege change, brought into parity with the other three frameworks (#253, #184). The rest of the release is internal cleanup that changes no behaviour: the last functions scoring a cyclomatic complexity of 40 or higher are gone, decomposed into named helpers across the ASGI app, the ORM save and create_table paths, the AI message translator, Frond resolution and the SQL statement splitter (#182), and duplicated logic is now shared once -- the LIMIT/OFFSET clause on the base adapter, the has_many paging loop, WebSocket room membership, rate-limit enforcement, and the queue dead-letter and retry path (#183). The canonical test env var TINA4_TEST_NATS_URL joins the shared set (ADR-0038, #186). A new `tina4 metrics --fail-on-regression` gate ratchets code quality in continuous integration: it compares against a committed baseline and fails the build when a file gets more complex or less maintainable (ADR-0002, #187). The framework still has no required runtime dependencies.

## 3.13.141 — 2026-09-29

A committed symbolic link now fails the build. Git records a symlink with mode 120000, and Windows extraction -- 7-Zip, and so Composer on Windows -- refuses those "dangerous link paths", so a single leaked link breaks every Windows install. A new guard walks the git index, rejects any such file and names it, and a continuous-integration step runs it on every push and pull request. Its test is mutation-proof: it stages a real symlink in a real temporary repository and proves the guard bites. This is a small hardening release, parity with the tina4-php fix for the same Windows-Composer breakage, where a leaked container conf.d snapshot shipped 134 absolute symlinks. tina4-python carries none today; the guard keeps it that way. The framework still has no required runtime dependencies.

## 3.13.140 — 2026-09-28

The crud generator stops double-pluralising: a `Category` resource now writes `categories` for its route and template names, not `categoriess`. SQLite path resolution is hardened -- a relative database path that would escape the project root is refused, and any missing parent directories are created 0775 (ADR-0086). The async database layer asks for the running event loop through a supported check instead of a private call, and the connection-pool default is now written down (ADR-0074). Two continuous-integration gates land: a doc-drift audit that fails the build when the packaged CLAUDE.md or the AI skills describe an API the code does not have, and generator-parity coverage that keeps the crud output honest. Alongside them the CLAUDE.md CRUD example is corrected, the web-push skill mirrors are synced to their canonical source, and the http-hardening module is un-ignored so its tests actually run (tina4-python#170). The AI-skill stale-check resolves correctly and warns on addGlobal closures (skill 90/91). The framework still has no required runtime dependencies.

## 3.13.139

Outbound requests from the Api client and Web Push are guarded against SSRF: private, loopback and link-local targets are refused unless explicitly allowed (ADR-0084). The development admin surface is hardened -- the health endpoint no longer discloses the framework version outside debug, and development binds loopback by default (ADR-0078). Production refuses to boot with a blank or short HMAC secret so tokens cannot be forged (ADR-0079). Queue reject() dead-letters immediately and size("dead") reports the dead-letter depth (ADR-0022, ADR-0023). Session table first-use is concurrency-safe across every engine. Mail encryption follows the configured TLS/STARTTLS contract (ADR-0071). Log output, driver-install hints and WSDL/mail diagnostics redact credentials and URLs. Publishing is gated behind a protected environment with release actions pinned by commit SHA, and a medium-severity API token-leak path is closed. The framework still has no required runtime dependencies.

## 3.13.138

HTTP clients strip configured-origin Authorization and Cookie credentials from off-origin initial targets across normal, upload, download and streaming paths. Forwarded Host and Proto require a trusted raw transport peer. Every development HTTP method uses the peer, Host and Origin boundary; resolved file paths and database identifiers are confined. Remote non-MCP development routes require the dedicated token while the accepted MCP transport API_KEY fallback remains supported. Development file readers validate and read one descriptor, preserving public in-project symlinks and existing size behavior.

Development credential files are owner-only and refuse symbolic or hard-linked targets.
MQTT explicitly requires TLS 1.2 or newer. Development and benchmark dependencies
are updated to patched versions; the framework still has no required runtime dependencies.

This release adopts MPL-2.0 with Code Infinity copyright and an optional separate
commercial licence. Previously published releases retain their original licences.

Security and correctness release covering Frond output escaping and sandbox boundaries,
HTTP header and request-body validation, model-field allow-lists, and secret redaction.
Explicit Content-Type headers survive response conversion, binary responses preserve
bytes, and settings loaded from .env are read when used across server entry points.

Database statement semantics, filtered totals, SQL placeholder handling and mapped-field
read-back now follow the shared contracts. MongoDB session connections are reused and
replica-set reply decoding is covered against MongoDB 8. Mail transports verify TLS
certificates and require STARTTLS when configured; broker failures and missing optional
drivers produce actionable errors. GraphQL accepts insignificant commas and limits
writes to declared fields.

Connection pools exclusively lease connections for each operation and transaction,
preventing concurrent dirty reads and writes lost to another transaction’s rollback.
Exhausted pools fail immediately instead of sharing an active connection.

The maintainer skill estimates time from measured agent durations. Release workflows
produce checksum and SPDX inventory evidence and attest the built packages before
publishing. Release Actions are pinned to immutable commits. ISO programme work remains
in progress; this release does not claim certification or conformance.

## 3.13.137

Gemini joins the Ai client as a first-class provider. Set TINA4_AI_PROVIDER=gemini with a
TINA4_AI_KEY and Ai.chat / Ai.embed reach Google Gemini through its OpenAI-compatible
endpoint, with the same normalised responses, streaming, tool-use, retries and embeddings
every other provider gets and no new dependency. Gemini rides the existing OpenAI wire
family, so the whole provider is a thin alias: the base URL, the endpoint suffix, and the
Bearer key.

Web Push turns zero-dependency on the server. The RFC 8291 crypto now runs through the
operating system's OpenSSL (libcrypto) by ctypes, so a Linux host sends push with nothing
installed; a development Mac or Windows box falls back to the cryptography package. The wire
output is identical either way, so a push signed on a laptop and one signed on the server
are the same bytes.

## 3.13.136

The AI skills learn to build to the user journeys. The tina4-architect skill now maps goals,
user journeys, and system flows with a completeness net before it scaffolds a file (a visible
map marker flags that work while it happens), the developer skills build to those journeys,
and a new tina4-design skill runs the visual-identity chain (brand guidelines plus an
interactive UI guide). Framework fixes: the bundled Swagger UI no longer answers a route miss
with a document that cannot load (#129); database adapters register lazily, so importing the
framework never loads a driver you do not use; and a guard test proves the feature surface
pulls in no third-party runtime dependency. Full notes: https://tina4.com/python/36-releases

## 3.13.135

Fix release. The dev-admin version check returns no version and a reason when it cannot
reach PyPI (set TINA4_VERSION_CHECK_URL to override the registry), so the toolbar reports
"could not check" instead of a false "up to date". Web Push pads P-256 key material to the
fixed 32-byte width so a leading-zero coordinate never yields a malformed VAPID key; Python
was already correct through its cryptography backend and now carries a guard test, and the
RS256 zero-dependency guard allows cryptography as the opt-in push extra. Full notes:
https://tina4.com/python/36-releases

## 3.13.134

Feature 140 Web Push is now available with provider-neutral subscription delivery,
native result envelopes, fail-closed configuration, and the documented optional
Python `push` extra. Developer skills now include the Web Push API and configuration
reference for all supported language stacks.

## 3.13.133

Maintainability pass, no behavior changes. Swagger.generate decomposed into cohesive
helpers (Python 64->6, PHP 83->6, Node 52->2 cyclomatic; Ruby already lean) with the
OpenAPI document byte-for-byte identical. Ruby dev-admin handle_request split from a
138-branch dispatcher into per-concern methods (CC 138->11); routes, responses, and
the localhost/auth gate unchanged. Full notes: https://tina4.com/python/36-releases

## 3.13.132

ORM reads return a ModelCollection carrying the query total (ADR-0064): where,
select, find (filter form), all, and with_trashed hand back the page of models AND
the total for the filter, so you paginate without a second query. get_total_records()
/ to_paginate() (Python, Ruby); getTotalRecords() / toPaginate() (PHP, Node). The
total reuses the count the query already ran - zero extra queries. Python's
where(..., with_count=True) tuple is removed; PHP's return type changes from a bare
array to an array-compatible ModelCollection object (toArray() escape hatch). Also:
the dev server binds dual-stack loopback so localhost works on Windows; the dev-admin
agent chat surface is removed and the dashboard no longer self-reloads; Firebird DDL
no longer reads a row count and Firebird adapters close cleanly on GC (Python); the
Valkey session handler subclasses Redis and shared fetch/execute/Frond loops are
hoisted (behaviour unchanged). Full notes: https://tina4.com/python/36-releases

## 3.13.131

AI skills for a global team: plain English, short replies, effort matched to the
task, ask-before-guess, and a grounding fallback for tools without the coder server.

## 3.13.130

AI skills discipline pass: objective on ideas (disagree when a design is weak),
claim only what was verified, and chat instead of narrate.

## 3.13.129

tina4 generate model stops silently pluralising a reserved-word table. It prints a
note and offers --table-name, so a downstream route or query does not fail with no
clue the table was renamed.

## 3.13.128

tina4 lint: one command runs the project linter (ruff, phpcs, rubocop, or eslint),
installs it as a dev dependency on demand, and falls back to a zero-dependency syntax
baseline with --no-install.

## 3.13.127

A bare TRUE or FALSE now reaches SQL Server and Firebird as 1/0 in every framework.
Node, PHP and Ruby had skipped the boolean translation on SQL Server, and Ruby on
Firebird too.

## 3.13.126

The fake-data seeder reads the column name: a products.name column fills with product
names, not person names.

## 3.13.125

Scaffolded migrations apply on every engine. tina4 generate migration wrote
SQLite-only DDL (TEXT, REAL, CREATE TABLE IF NOT EXISTS); the generators now emit
engine-correct types so a migration runs on Firebird and the rest.

## 3.13.124

The database session backend works on Firebird in all four frameworks, with a
session-engine test in each so the gap cannot reopen.

## 3.13.123

tina4 generate queue <topic> returns the generate_v1_1 envelope: edit_hints[] naming
the handler line to fill and next[] naming what to run after.

## 3.13.122

The default Content-Security-Policy (default-src 'self') no longer fails silently:
when an app relies on something the policy blocks, the framework surfaces it instead
of leaving a blank page.

## 3.13.121

Every migration surface speaks the ADR-0063 generate_v1_1 envelope - the CLI
migrate:create, the MCP migration_create, and the rest, not just tina4 generate
migration. Adds a pre-tag release guard.

## 3.13.120

Scaffolding envelope v1.1 (ADR-0063): every tina4 generate verb reports what to edit
next and what to do after, not just where files went. Introduces the tina4-architect
skill.

## 3.13.119

Version-parity bump. No Python framework code changes; the version
aligns with:

- tina4-php 3.13.119 which ships @MichaelC8E's skill-repair PR
  (tina4-php#205), @cwvermaak-codeinfinity's Messenger AUTH/STARTTLS
  negotiation fix (tina4-php#204), and my ImportHelper autoload
  non-throw fix (regression from 3.13.117 where the last-resort
  spl_autoload_register callback threw and broke class_exists()).
- tina4-ruby 3.13.119 which ships @MichaelC8E's skill-repair PR
  (tina4-ruby#44) and my CLAUDE.md footer bump.
- tina4-nodejs 3.13.119 as a version-parity bump.

Python already carried the 3.13.118 regression fix
(@MichaelC8E's tina4-python#124 fixed the _import_helper.py
pre-import defect); no further Python change is required in this
release.

## 3.13.118

Regression fix. 3.13.117 shipped an `_import_helper.py` that called
`pkgutil.walk_packages(pkg.__path__, prefix=...)` inside the finder's
`_walk()` step. `walk_packages` IMPORTS every subpackage it descends
into (recursion needs each subpackage's `__path__`, which is populated
only after import). The finder is installed from `tina4_python/__init__.py`
at import time, so on bare `import tina4_python` the finder was constructed,
which walked, which imported every optional subsystem and bound each
subpackage as an attribute on the `tina4_python` module. Two effects:

- Lazy loading was defeated. Every optional subsystem loaded on a
  bare import. `test_lazy_feature_loading.py` was going red.
- `tina4_python.realtime` resolved to the MODULE, shadowing the
  callable `__getattr__` was there to provide.
  `realtime(features=[...])` raised
  `TypeError: 'module' object is not callable`.

Fix by @MichaelC8E (#124, merged as 79c9ecdf0):

- `tina4_python/_import_helper.py`: `_walk()` now uses
  `pkgutil.iter_modules(pkg.__path__, prefix=_PREFIX)` (no recursion,
  no import) plus a filesystem walk under `pkg.__path__` for depth,
  keyed on `.py` files. No import of the tree.
- `tests/test_import_helper_does_not_import_the_tree.py`: new
  regression test that runs each check in a FRESH interpreter
  subprocess (the defect is about what a single `import tina4_python`
  does, so it cannot be observed twice in one process). Asserts the
  set of loaded modules stays small AND that `tina4_python.realtime`
  is still callable.
- `scripts/sync-tina4-skills.sh`: two holes closed. `.claude/skills`
  was the only tree compared (of three); a bare `&&` with no `else`
  let a missing sibling repo silently drop out. Both fixed. Root
  cause of eight tracked skill files carrying UTF-8-with-BOM +
  cp1252 mojibake in the `description` frontmatter (byte-identical
  across copies, invisible to diff).
- `CLAUDE.md`: stale version footer.

Result on v3: 20 failures -> 0. 5816 pass, 81 skip.

Companion in-flight: @MichaelC8E's parallel skill-repair PRs on
tina4-php (#205), tina4-ruby (#44), and tina4-nodejs (#60 merged
into 3.13.118 as 2b3f9a277). PHP + Ruby CI is queued behind the
tina4stack runner backlog; those will land in 3.13.119.

Parity: tina4-nodejs, tina4-php, tina4-ruby ship 3.13.118 as
version-parity bumps (Node carries the merged #60 skill repair too;
PHP + Ruby stay at their 3.13.117 code and only the version bumps).

## 3.13.117

Agent-experience release. Two paired features (import-hint fallback +
generate-resolution transparency) attack the same defect class: the
framework silently transforming input, then failing downstream with a
message that never names the transformation. See ADR-0062.

### Import-hint fallback (tina4_python.route -> tina4_python.core.router)

- New `tina4_python/_import_helper.py`: a last-resort `sys.meta_path`
  finder appended AFTER Python's normal resolvers. Wired at the end of
  `tina4_python/__init__.py`. Zero cost on the happy path (only asked
  when normal resolution failed). Never masks real errors from inside
  a module that DOES exist.
- Suggestions come from a `pkgutil.walk_packages` walk of the real
  installed tree, cached at install. A framework rename updates the
  hint automatically. No hand-maintained wrong-guess list.
- 5 real-subprocess tests: positive-happy, positive-package,
  negative-hint (`from tina4_python.route import get` names
  `tina4_python.core.router`), negative-no-match (browsable list),
  masking-gate (a real module with an intentional missing-third-party
  import raises the ORIGINAL error, not the hint).

### Generate-command resolution transparency

- `generate model|route|migration|middleware --json` emits a
  versioned envelope on stdout (nothing else), matching the
  `generate_v1` contract advertised in `commands --json`.
- `generate model|route|migration|middleware --dry-run` computes the
  resolution WITHOUT writing files. Composable with `--json`.
- Bare `generate model X` prints a human-readable resolution block to
  stderr naming every transformation, path and warning; files are
  written as before (existing stdout-parsing scripts unaffected).
- Reserved-word transformations are surfaced: `generate model Order`
  now prints "auto-pluralized: 'order' is a SQL reserved word" and
  the envelope names `transformations[0].kind ==
  "reserved_word_pluralize"`. The `--table X --quote` override flag
  path is parsed and named in the envelope's `override` field, but
  the quoted-identifier ORM mode it opts into is out of scope for
  this release (tracked at tina4-python#123).
- `commands --json` gains `"resolution_contract": {"version": "1",
  "envelope": "generate_v1"}` so agents can discover the contract.
- 5 real-subprocess tests covering json+dry_run, reserved-word
  transformation, bare invocation stderr block, reserved-name stderr
  block, and the manifest advertisement.

Parity: tina4-php, tina4-ruby, tina4-nodejs ship the same two
features in 3.13.117 through their language-native mechanisms
(spl_autoload_register / const_missing+require wrap / package.json
exports wildcard).

## 3.13.116

Test hardening only in Python for this release. tina4-php and
tina4-ruby port the cooperative-Service-instance stop fix that Python
already shipped in #118 (ServiceRunner.stop -> instance.stop), so those
three land together; tina4-nodejs adds it via its own port. No Python
framework code changes.

### Version-contract test hardening

- `tests/test_version_contract.py`: `_parse_cli_manifest(stdout, context)`
  helper locates the first `{` in the child's stdout before json.loads,
  and raises a diagnostic RuntimeError with a 400-char stdout slice on
  parse failure. `_cli_manifest_version()` now spawns the child with
  `PYTHONWARNINGS=ignore` and the -c snippet calls
  `warnings.simplefilter('ignore')` so a stray import-time print or a
  broken sitecustomize.py can never break the JSON decode with a bare
  `null is identical to '3.13.X'` message.
- Two named regression tests: positive (polluted stdout still parses)
  + negative (no-JSON stdout raises with context).

Parity: sibling PHP / Ruby / Node fixes landing alongside for the
same defect class.

## 3.13.115

Parity version bump. No framework code changes in Python for this
release — Python already carried the 3.13.114 tool-loop and typed-
streaming features. The bundled `tina4-developer-python` skill gains
a "Project layout" section that codifies the full-stack paradigm
(never pollute the root with source; split into `backend/` and
`frontend/` with per-side `plan/` folders; ask the backend framework
before scaffolding). See tina4-python#122.

Companion release: tina4-nodejs 3.13.115 fixes issue #56 (bundler-
renamed handler args mapped to the wrong object; every POST body
read as empty under a bundler); Node-only fix, no Python impact.

## 3.13.114

Feature: the tool loop closes - `Ai.chat` now accepts tools and
returns tool results (feature 141 / ADR-0061). The 3.13.113 typed
streaming events (`text_delta` / `tool_call` / `done` / `error`)
stop being theoretical - a real agent loop can consume them
provider-neutrally.

### `Ai.chat(tools=[...], tool_choice=...)`

- Two new keyword arguments on `Ai.chat`. `tools` is a neutral list
  of tool declarations - each `{name, description, parameters}`
  where `parameters` is a JSON Schema object. The client translates
  the list to the current provider's outbound body shape:
  OpenAI/local as `[{type: "function", function: {name, description,
  parameters}}]`; Anthropic as `[{name, description, input_schema}]`
  (only the key is renamed - the schema passes through verbatim).
- `tool_choice` accepts `"auto"`, `"none"`, `"required"`, or
  `{"name": str}`. Translated per the ADR-0061 table: OpenAI takes
  the string or `{type: "function", function: {name}}`; Anthropic
  takes `{type: "auto"}` / `{type: "any"}` / `{type: "tool", name}`.
  On Anthropic + `"none"` the `tools` field is omitted entirely
  (Anthropic has no `"none"` mode; omitting tools achieves the same
  effect).

### Tool-result and assistant-tool_call messages

- `Ai.chat` now accepts a tool-result turn in either the OpenAI form
  (`{role: "tool", tool_call_id, content}`) or the Anthropic form
  (a user turn with `{type: "tool_result", tool_use_id, content}`
  content parts). The client normalises to whichever the current
  provider expects - so the caller's agent loop stays
  provider-neutral and never has to branch on
  `TINA4_AI_PROVIDER`.
- Assistant messages carrying the previous turn's tool call are
  accepted in either form too: OpenAI's `{role: "assistant",
  tool_calls: [...]}` or Anthropic's `{role: "assistant", content:
  [{type: "tool_use", id, name, input}]}`. Both translate to the
  provider's native shape (the OpenAI `arguments` JSON string is
  parsed for Anthropic's `input` object, and Anthropic's `input`
  object is stringified for OpenAI's `arguments`).

### Validation

- Malformed tool-result parts, tool-choice values, or tool
  declarations raise `AiConfigError` before any request is sent -
  no bad wire body leaves the process.

### Contract fixture cases proven

- `ai-tools-openai-body-shape`, `ai-tools-anthropic-body-shape`,
  `ai-tools-parameters-passthrough-jsonschema`.
- `ai-tool-choice-auto`, `ai-tool-choice-none`,
  `ai-tool-choice-required`, `ai-tool-choice-named`.
- `ai-tool-result-openai-form-passthrough`,
  `ai-tool-result-anthropic-form-passthrough`,
  `ai-tool-result-openai-to-anthropic-translation`,
  `ai-tool-result-anthropic-to-openai-translation`.
- `ai-agent-loop-openai-round-trip`,
  `ai-agent-loop-anthropic-round-trip`.

All 13 additions run against a real local HTTP server over a real
socket in `tests/test_ai_client_contract.py`; the agent-loop tests
exercise the full round trip (send tools -> receive tool_call ->
send tool_result -> receive text_delta -> done) end-to-end. No
mocks, no test doubles - the no-mock rule is unaffected.

## 3.13.113

Feature: streaming primitives on Api, typed events on Ai.chat, and
multimodal content parts (feature 140 / ADR-0060). Breaking change
for the pre-1.0 `Ai.chat(stream=True)` surface.

### `Api.stream_bytes` / `stream_lines` / `stream_sse`

- Three new methods layer a byte primitive, a UTF-8 line splitter,
  and an SSE framer on top of the existing zero-dependency HTTP
  client. Each returns a Python generator; the response body is
  never buffered whole. `stream_bytes` yields transport-sized chunks
  as they arrive; `stream_lines` yields one string per LF/CRLF line
  (with a trailing line without newline delivered on EOF, and
  multibyte codepoints buffered across chunk boundaries);
  `stream_sse` yields `SseEvent(data, event, id, retry)` records
  with `data:` multi-line concatenation, blank-line boundaries,
  `:` comments dropped, and the `data: [DONE]` sentinel delivered
  as an ordinary event.
- `TINA4_API_CONNECT_TIMEOUT` (default 10s) bounds connection
  establishment; `TINA4_API_TIMEOUT` (default 60s) bounds total
  streaming duration. Both raise `ApiTimeoutError`. Closing the
  generator before EOF releases the underlying socket.
- Transport errors (dropped chunked streams, refused connections)
  raise `ApiStreamError` with the HTTP status attached when the
  failure is a non-2xx response header.

### `Ai.chat(stream=True)` yields typed `AiEvent` records

- Breaking: streaming now yields
  `AiEvent(type='text_delta'|'tool_call'|'done'|'error', ...)`
  instead of raw text strings. Migration:
  `for chunk in stream: process(chunk)` becomes
  `for event in stream:` +
  `if event.type == 'text_delta': process(event.text)`.
- Text deltas arrive per wire chunk. Tool-call fragments are
  aggregated per index/id and emitted once the `arguments` JSON
  parses cleanly (OpenAI) or the `content_block_stop` fires
  (Anthropic); malformed args raise `AiParseError`.
- Exactly one `done` event fires at the end with `finish_reason`
  and `usage`. A mid-stream failure emits one `error` event in
  place of `done` and ends the iterator; retries never occur
  after the first event is yielded.
- Implemented on top of `Api.stream_sse` — one SSE framer per
  language, no duplicate wire parser inside `ai/client.py`.

### `Ai.chat` accepts multimodal content parts

- `message.content` may now be a string OR a list of
  `{type: 'text', text}` / `{type: 'image', source}` parts, where
  `source` is a `data:<media_type>;base64,<payload>` URI or an
  `https://`/`http://` URL. Malformed parts raise `AiConfigError`
  before any request goes out.
- Provider translation is automatic: OpenAI / local get the
  `image_url` shape; Anthropic gets a `source` block with
  `type: 'base64'` or `type: 'url'`.

## 3.13.107

Feature: RBAC role and permission guards (parity across all four frameworks).
`role(...)` / `can(...)` route guards read the cryptographically-verified JWT
`roles` / `permissions` claims — OR within a guard, AND by stacking guards, with
granted-side wildcards (`posts.*`, `*`) and a legacy singular `role` claim coerced
to a list. A guarded route implies auth: no or invalid token → 401, authenticated
but unauthorised → 403; the handler never runs on a miss. Feature 138 / ADR-0058.

## 3.13.106

Bug release. `@websocket` is callable when imported from the package name.

### `@websocket` works from the package name

- `from tina4_python import websocket` is callable. The `tina4_python.websocket`
  subpackage is a callable module that forwards to `core.router.websocket`, so
  the documented landing-page form no longer raises `TypeError: 'module' object
  is not callable` and auto-discovery no longer drops the rest of that route
  file. `from tina4_python.websocket import WebSocketServer` is unchanged.
- Python-only (import machinery binds the subpackage onto the parent name).
  PHP/Ruby/Node have no same-name collision.

## 3.13.105

Bug release. Route inspection stops touching the app; Firebird's migration
ledger tolerates whatever case the driver hands back; PHP loses a colon-in-
filename that broke Windows checkouts.

### Route inspection scans, never boots

- `tina4 routes` now walks canonical route files and never executes the
  application entrypoint or starts the server. Feature 115 / ADR-0058.
- Fixes the case where `tina4 routes --override` would boot the app on the
  same port and kill whatever process was already holding it (tina4-python
  issue #104).

### Firebird migration ledger is case-agnostic

- `tina4_migration` reads and writes work regardless of the case the
  Firebird driver returns for the `migration_name` column.
- Uses the atomic sequence table pattern already in place for other engines.

### Route registration log tells the truth about @noauth / @secured

- `@noauth()` and `@secured()` emit a corrective `Route auth updated:` line
  when they flip the flag on a route that `@post` / `@get` already logged.
- Fixes tina4-python issue #103, where a public `@noauth() @post(...)` route
  logged `auth=required` at startup and misled a reader (human or AI) into
  reporting a false security bug.
- Python-only; PHP/Ruby/Node don't log an auth field at register time.

### Hot reload reaches dependent modules

- `_auto_discover` now cascades a re-import to every in-scope module that
  captured a `from X import Y` binding from the changed module, so a route
  file that did `from src.orm.Todo import Todo` picks up an added field
  without a server restart.
- Fixes tina4-python issue #102, where a newly added ORM column was silently
  dropped from `to_dict()` output after hot reload -- the DB write was
  correct, the API just lied about the shape.
- Recursive with a visited-set (transitive dependents refresh, cycles are
  safe), bounded to the discovery scope, fail-loud.

### Queue and ORM audit bugs closed

- **`Model.clear_cache()` cascades to `db.cache_clear()`.** Under both
  `TINA4_AUTO_CACHING=true` and `TINA4_DB_CACHE=true`, a manual `clear_cache()`
  used to leave the DB-layer cache holding stale rows (PY-06-22).
- **`Queue.retry()` revives every dead letter.** The no-arg form used a
  generator inside `any(...)` and short-circuited after the first success.
  Now materialised so all N dead letters revive (PY-12-04).
- **`Job.retry()` unlinks the dead-letter file.** Iterating `dead_letters()`
  and calling `.retry()` on each used to leave the failed directory carrying
  every revived job, so the next `dead_letters()` call re-reported them
  (PY-12-05).
- **MongoDB `retry_job(id)` searches the dead-letter namespace by data.id,
  deletes the DL doc, and upserts the original back to pending.** The old
  filter `{_id, self._topic, "failed"}` could never match a dead letter.
- **MongoDB `purge(status)` returns `deleted_count`, honours every status, and
  routes dead/failed/dead_letter aliases to the `.dead_letter` namespace.**
  Previously returned None and only handled `pending` — via `clear()`, which
  nuked every doc under the topic regardless of status.

### Test-harness fixes

- **SIGTERM port probe checks both interfaces.** The graceful-shutdown test
  probed only `0.0.0.0`; on macOS with the framework's default `127.0.0.1`
  listener holding the port, that bind succeeded and the pre-assertion
  concluded the port was free. Now probes both interfaces.
- **MySQL connect-timeout assertion parses the reported elapsed via regex**
  and checks it against the configured bound instead of the outer clock;
  mysql-connector's post-abort cleanup adds ~0.7s that the two stopwatches
  legitimately disagreed on.
- **AI installer tests sandbox `HOME` per-test.** `install_context()` writes
  the global skills bundle to `Path.home()/.claude/skills` by design; in the
  test suite that raced other tests and hit stale root-owned files from prior
  sudo runs. `monkeypatch.setenv("HOME", ...)` redirects the global install
  to a throwaway dir.

### Developer skills — announce and 💩

- **Announce before you act.** All four framework developer skills now
  instruct: say what you are about to do in one line before doing it —
  Plan / Next / Done. Never write more than two files between announcements.
  Never run a schema migration, install a dependency, or edit the boot file
  without a preceding "About to:" line.
- **💩 stale-skill detection.** All four framework developer skills gained
  `updated_for_version: 3.13.105` in the frontmatter and a self-check that
  compares this to the latest published skill version at
  `https://tina4.com/skills/<name>/version` (never against the project's
  framework version — the framework version is the developer's call). If a
  newer skill is available, 💩 rides beside 🤖 on every reply plus a one-time
  update instruction.

### Doc parity

- `Queue.size()`, `Queue.failed()` and `Queue.dead_letters()` gained matching
  in-source docstrings across Python, PHP, Ruby and Node: `size("failed")` /
  `size("dead")` / `size("dead_letter")` are aliases for the dead-letter
  count (== length of `dead_letters()`); `failed()` lists retryable-but-
  attempted jobs, counted under `size("pending")`, NOT `size("failed")`.

## 3.13.103

### Metrics reports what it can prove

- Require signed Tina4 client 3.8.76 for the native metrics handoff.
- Expose `has_referencing_test` as a source-reference signal. It does not claim
  that a test ran or that coverage exists.
- Fail when the native client is stale instead of falling back to a second
  framework-owned analyser.

### Frond stays stable and gets smaller

- Split expression parsing and evaluation into focused internal steps.
- Preserve public APIs and the shared 84-case expression corpus across all four
  languages.

### One client starts every project

- Lead framework skills with `tina4 init` and `tina4 serve`.
- Keep scaffolding guidance visible and separate runtime dependencies from
  language extensions.

### Release integrity

- Align source, runtime, package, lockfile, and AI-facing guide versions.
- Reject a release tag that does not match the source package version before
  any registry publish begins.

+## 3.13.101

### Breaking: metrics has one owner

- Remove the framework `metrics` command and local quick census. Use the native `tina4 metrics` CLI.
- Keep dev-admin metrics as a thin `/metrics/full` and `/metrics/file` JSON handoff to that CLI.

### App-facing AI client

- Add zero-dependency `Ai.chat`, `Ai.complete`, and `Ai.embed`.
- Support local/OpenAI-compatible, OpenAI, and Anthropic chat providers.
- Normalize chat responses, stream ordered deltas, and preserve embedding cardinality.
- Fail closed on missing hosted-provider keys, verify TLS, redact sensitive failures, and
  distinguish bounded connection and total-request timeouts.
- Retry only transient connection, HTTP 429, and HTTP 5xx failures, never a partial stream.

## 3.13.100

### Breaking: Frond instance extensions stay local

Calling `add_filter`, `add_global`, or `add_test` on a Frond instance now changes
that renderer only. Register on `Frond` itself when every later instance must
inherit the extension.

- Reject a second `{% extends %}` tag instead of replacing the first parent without warning.
- Preserve nested root blocks through a depth-aware final substitution pass.
- Bound template, fragment, and expression caches, with TTL sweeps for stale entries.
- Retry transient AI skill-download failures.
- Activate the tina4-js skill for `tina4js` and `Tina4 JS` spellings as well as `tina4-js`.
- Keep `pyproject.toml`, `uv.lock`, the packaged fallback, and the AI-facing guide on one version.

## 3.13.99

### Breaking: `request.params` is route-params-only

`request.params` used to merge the query string and the route params, so a client-supplied
`?id=` could shadow the real route parameter. Client input now lives only in `request.query`
and `request.body`; `request.params` holds route params and nothing else. `Request` gains a
mutable `user` field, a malformed JSON body returns the raw string it failed to parse, and
`header()` lookup is case-fold only (it no longer also converts `-` to `_`).

**Migration.** Replace any `request.params[...]` read of a client-supplied value with
`request.query[...]` or `request.body[...]`.

### Breaking: security headers, CSRF, and the dev server default on

`Content-Security-Policy: default-src 'self'` and the other security headers now emit by
default (relax with `TINA4_CSP`; HSTS on HTTPS via `TINA4_HSTS`). `TINA4_CSRF=true` now
actually attaches the CSRF middleware instead of being inert, and a blank `TINA4_SECRET`
fails closed instead of minting a forgeable public-default token. The dev server binds
`127.0.0.1` by default (`TINA4_HOST=0.0.0.0` to expose it), refuses a cross-origin `/__dev`
mutation, and never serves `.env` through the file endpoints.

**Migration.** Set `TINA4_CSP` if you depend on inline scripts or a third-party CDN. Set
`TINA4_HOST=0.0.0.0` if you need the dev server reachable from another machine.

### Breaking: Mongo, Firebird, and file-upload footguns closed

An unparseable/unsupported MongoDB WHERE now raises instead of silently matching every
document (a DELETE/UPDATE with no WHERE is rejected); `truncate()` on Mongo now actually
empties the collection. Firebird's `db.insert().last_id` / `db.update()`/`db.delete()`
`.affected_rows` return real values instead of `None`/`0`. A repeated multipart file field
now yields a list instead of silently dropping every upload but the last; the safe-save
helper rejects `..`/absolute filenames. Frond `{% include %}`/`{% extends %}`/`{% import %}`
now raise on a path that escapes the templates directory.

**Migration.** Add an explicit WHERE to any Mongo query relying on the old match-all
fallback, or call `truncate()`. Handle `request.files[x]` as a list when multiple files can
share a field name.

### Breaking: ORM write-path and AutoCrud parity fixes

`create_table()` injects `is_deleted` for a `soft_delete = True` model automatically. A
soft-deleted child no longer appears through relationship traversal, lazy or eager; the
phantom `on_delete=` foreign-key parameter is removed and raises a clear "read-side-only"
error. The imperative `has_many` cap changes from a silent 100 to the whole result set. A
REST list `?page` below 1 clamps to page 1; `?limit`/`?per_page` caps at 100. Loading a row
no longer re-enforces write-path constraints. AutoCrud returns `422` (was `400`) on an
invalid create/update, and never accepts `is_deleted` or a client-supplied primary key in
the write body. `seed_table`'s `seed` parameter is removed and raises on a non-default
value. The validation message vocabulary is unified; `in_list` renders a compact JSON list.

**Migration.** Seed your own `FakeData` instance instead of `seed_table(seed=...)`. Update
any code branching on the removed `on_delete=` behaviour or the old `has_many` 100-row cap.

### Breaking: response and dev-tooling fixes

Python's `403` now negotiates HTML vs JSON like `404`/`500`, and its `304` carries `ETag` +
`Last-Modified` with an RFC-7232 `If-None-Match`. The static-file `ETag` format is unified to
`W/"<size>-<mtime>"` across all four frameworks. A route group's prefix join is normalized.
The inline `@tests` descriptor builders are renamed `assert_*` -> `expect_*`
(`expect_equal`/`expect_raises`/`expect_true`/`expect_false`); `tina4 python test` now
discovers and runs them with a real exit code. `TestResponse` preserves duplicate headers.
`MySQLAdapter` no longer leaves an implicit transaction open after a plain `fetch()`, which
used to collide with a following `start_transaction()`.

**Migration.** Rename any `assert_*` descriptor call to `expect_*`. Expect every cache to
revalidate once after upgrade, since the static-file ETag format changed.

### Breaking: `rollback` is fail-safe migrations (parity note for Python readers)

PHP, Ruby, and Node's `rollback` is fail-safe now too, matching Python's existing behaviour:
a missing `.down.sql` file or a failed down script raises and leaves the `tina4_migration`
ledger row in place. No change to Python's own behaviour.

### Breaking: `Api.send()` renamed to `Api.send_request()`

The generic "pick the HTTP verb at call time" method was `send()` in Python
alone. PHP, Ruby, and Node all call it `sendRequest` / `send_request`, so Python
was the sole outlier and one concept carried two names. Python is now
`send_request` too. `send()` could never be the shared name: Ruby's `send` is
`Object#send`, the metaprogramming primitive that invokes any method by name, so
a Ruby class cannot expose an HTTP `send` without shadowing it. The Python-only
rename to `send()` made in 3.13.0 is reverted.

**Migration.** Replace `api.send(method, ...)` with `api.send_request(method,
...)` on `Api` instances. There is no alias (the primary is renamed, not
aliased). The verb methods (`get` / `post` / `put` / `patch` / `delete`),
`upload`, and `download` are unchanged.

### Breaking: Swagger `servers[0].url` defaults to `/`

The OpenAPI document's `servers[0].url` defaulted to a hard-coded
`http://localhost:7145`. It now defaults to `/`, which resolves correctly under
any port, host, or reverse proxy. The old default was measurably wrong the moment
the server bound anywhere else: a server on 7146 still advertised 7145, so Swagger
UI "Try it out" posted to the wrong place.

**Migration.** Nothing to change for the common case. To advertise an absolute
server URL, set `TINA4_SWAGGER_SERVERS` (comma-separated, still overrides) or
`SWAGGER_DEV_URL` (single URL) — both are unchanged. Only the built-in fallback
moved from `http://localhost:7145` to `/`.

### Breaking: Messenger `send()` result keys, `snippet`, and `read()` of a missing UID

Three Messenger contract changes for cross-framework parity (decisions G6, G3, G2):

- **`send()` returns `{success, message, id}` on BOTH paths.** It used to return
  `{success, error, message_id}` on a real send and additionally `dev: true` on
  the dev-capture path. `error` is renamed to `message`, `message_id` to `id`, the
  capture-only `dev` key is dropped, and `id` is now populated from a REAL
  `Message-ID` header the message actually carries (it was always empty before,
  because no `Message-ID` was ever set). On success `message` is None; on failure
  the keys are present with null values.
- **`inbox()`/`search()` `snippet` is decoded plain text.** It fetched
  `BODY.PEEK[TEXT]<0.200>` and returned the RAW first 200 bytes — base64 for a
  base64-encoded part (`Ym9keSBvZiBQMw==`). It is now transfer-decoded,
  tag-stripped, whitespace-collapsed, and truncated to 200 characters of readable
  text.
- **`read()` of a non-existent UID returns `None`, not `{}`.** An empty dict is
  falsy but `result is None` gets it wrong, and it serialised to `{}` where the
  other three frameworks carry `null`.

New, non-breaking: `imap_username` / `imap_password` (read from
`TINA4_MAIL_IMAP_USERNAME` / `_PASSWORD`, falling back to the SMTP creds — IMAP no
longer silently authenticates to the SMTP account) and an `imap_encryption`
constructor parameter (explicit beats env, ADR-0041).

**Migration.** Callers of `send()` read `result["message"]`/`result["id"]` instead
of `result["error"]`/`result["message_id"]`, and stop reading `result["dev"]`.
Callers that checked `read(uid) == {}` for "not found" check `read(uid) is None`.

### Breaking: `uid` from the Messenger IMAP reads is now a real IMAP UID

`inbox()`, `search()` and `unread()` returned an IMAP **sequence number** in the
field named `uid`, and `read()` / `markRead()` / `delete()` addressed messages by
that same sequence number. They now use the UID form of every command.

MEASURED against live GreenMail. Before an expunge the two numberings are
identical, which is why this survived every existing contract suite:

    send P1 P2 P3     by sequence {1:P1, 2:P2, 3:P3}   by UID {1:P1, 2:P2, 3:P3}
    expunge P1        by sequence {1:P2, 2:P3}         by UID {2:P2, 3:P3}

After that expunge P3 is sequence number 2 and UID 3. Reported for that same
message: python `'2'`, node `'2'`, php `'3'`, ruby `3`. So two of the four
frameworks were handing back sequence numbers.

**Why it matters.** A sequence number renumbers whenever ANY client expunges, so
an id stored today addresses a different message tomorrow - no error, no crash,
just the wrong message. Each framework was internally consistent (reading back by
its own reported id worked), which is exactly why four independently-written
contract suites all passed while two were wrong.

**Migration.** Any `uid` persisted by a previous version must be discarded and
re-read. Those values were never stable - an expunge by any client already
invalidated them - so there is nothing to convert. Values read from this version
onward are stable for the life of the mailbox (IMAP UIDVALIDITY aside).

### Breaking: Messenger `read()` folds attachment bytes into `attachments`, drops `attachments_data`

`read()` returned the attachment BYTES in a separate top-level `attachments_data`
key while `attachments` carried metadata only (filename, content_type, size). The
bytes are now folded INTO each attachment: `read()["attachments"][i]` is
`{filename, content_type, size, content}` where `content` is the RAW DECODED BYTES
of the part (bytes, not base64 - the same convention as
`request.files[x]["content"]`) and `size` is that byte length. The separate
`attachments_data` key is removed, so `read()` returns EXACTLY the ten canonical
keys `{uid, subject, from, to, cc, date, body_text, body_html, attachments,
headers}` and nothing else (messenger_contract `msg-read-item-shape`; ADR-0042).

This closes the cross-framework follow-up where attachment bytes were retrievable
only in Python; the other three frameworks move to the same shape (bytes in
`attachments[i]["content"]`).

**Migration.** Replace `read(uid)["attachments_data"][i]["content"]` with
`read(uid)["attachments"][i]["content"]` - the bytes are in the same `content`
field, now on the metadata item itself. Because `attachments` carries raw bytes,
`read()` is not directly JSON-serialisable (exactly as `request.files` is not):
encode `content` (e.g. base64) before serialising, or read the JSON-safe metadata
fields (`filename` / `content_type` / `size`).

### Fixed (the mapping sort spelling raised on the fallback, ADR-0036)

`collection.find({}).sort({"total": -1})` worked on a real MongoDB and raised

```
ValueError: too many values to unpack (expected 2)
```

on the SQLite fallback, because `for k, d in {"total": -1}` iterates the KEYS and
tries to unpack the string `"total"` into two names. pymongo's `Cursor.sort`
accepts a key plus a direction, a list of pairs, OR a mapping, and ADR-0025 makes
the driver the shape this fallback imitates - so all three now work here too.

  **Python is the master and Python was broken.** The alternative was mirroring a
  master defect into three frameworks to preserve parity, which produces four
  broken frameworks and calls it consistency. It is fixed here and the other
  three match this.

  NOT affected: Python's chain was already lazy and chainable on both providers.
  That is the shape PHP and Ruby were brought to by ADR-0036, not a new idea.

  MEASURED 2026-08-04 against a real MongoDB 7.0.39: 4 chain cases x 2 providers
  x 4 frameworks = 32 combinations, of which **10 failed** before this change and
  0 fail after. Pinned by the substitutability suite in all four frameworks,
  which asserts every spelling on BOTH providers, that `skip` composes, that an
  ASCENDING sort actually ascends (a direction ignored outright would pass a
  descending-only test), and that the chain is LAZY - a document inserted after
  the chain is built but before it is iterated must appear.

### Breaking (DocStore: a missing MongoDB driver now raises)

`TINA4_MONGO_URI` set with the `pymongo` package NOT installed used to return the local SQLite collection. It now
raises `DocStoreDriverMissing`, naming the provider and what is missing (ADR-0033,
applying ADR-0024 rule 3).

Re-measured 2026-08-04 at `v3` HEAD in a REAL driverless environment - no mock, no
faked import - one env produced two shapes and four messages across the family:
Python, PHP and Ruby silently returned the local SQLite store, Node threw a bare
`ERR_MODULE_NOT_FOUND`. Silent degradation here means production writes landing in a
container-local file nobody reads, which vanishes on the next deploy, with no error at
any point.

**Migration - one of two lines:**

```
pip install pymongo          # use the real provider
unset TINA4_MONGO_URI        # or use the local SQLite store, explicitly
```

Also changed: `is_serverless()` is now CONFIGURATION ONLY. It used to also return True when the driver was absent, which is
what routed the call into the local branch; without this an app branching on it would
take the local path and never reach the raise. The error message names the env var that
supplied the URI and never its VALUE, because a Mongo URI routinely carries
`user:password@` and an error string is the most-logged text a framework emits.

### Breaking: the DB query-cache key now carries DATABASE IDENTITY

CACHE CONTRACT invariant `the-cache-key-carries-database-identity` (ADR-0024).

The persistent DB query-cache key was `sha256(sql + params)` with nothing naming the
connection, so on ANY shared backend two databases cross-served each other's rows.
Two apps pointed at one Redis, or one app with a primary and an analytics connection,
silently read each other's data. Identical SQL text across tenants is the COMMON case,
so the collision was the normal outcome, not an edge case. This is a data-isolation
failure that looked like a caching optimisation.

The key is now `sha256(engine://host:port/database + NUL + sql + NUL + params)`.
Credentials are deliberately excluded: a password in a key means every rotation
cold-starts the cache, and a shared backend's key namespace is visible to every tenant
of that backend.

**Migration:** every entry already in a persistent cache becomes a MISS on upgrade,
because the key format changed. Nothing needs to be done - the cache refills from the
database on first read. Expect one cold-cache period per deployment after upgrading,
sized by `TINA4_DB_CACHE_TTL`. A cold cache is safe; cross-served rows are not. If you
want the old entries gone rather than orphaned, call `db.cache_clear()` once after
deploying. Applications not using `TINA4_DB_CACHE=true` are unaffected.

### Fixed (queue operations acted on the local file store, not the configured backend)

Every operation must act on the CONFIGURED backend. These calls appeared to succeed
while operating on the wrong data, which is the worst failure class because nothing
surfaces it. `pop_by_id` was broken in ALL FOUR frameworks.

- `pop_by_id()` returned `None` on every non-file backend - a literal
  `if not isinstance(self._backend, LiteBackend): return None`. A silent no-op,
  indistinguishable from "no such job". It now claims the document on mongodb and
  raises a named refusal on a backend that cannot address one message by id.

### Fixed (a queue method could be a fatal error instead of resolving)

Every public `Queue` method must RESOLVE on every backend the framework offers. A
method that does not exist cannot even reach a refusal, so the upgrade path is
severed rather than degraded.

- `clear()` on the mongodb backend raised `AttributeError: 'NoneType' object has no
  attribute 'delete_many'` on a brand-new Queue. It was the only one of that
  adapter's six `_collection` users that did not connect first.

### Fixed (queue priority was ignored on every backend but file)

- `push(..., priority)` is now honoured on the `mongodb` backend: priority is stored
  top-level and the dequeue sorts highest-first, ties oldest-first — the same policy
  the file backend already applied. An urgent job queued behind a backlog used to wait
  for all of it in production while prioritising correctly in development. Here Python's Mongo backend was already correct and is the reference; its brokers were
  not.
- **Breaking:** pushing with a priority to `rabbitmq` or `kafka` now RAISES, naming the
  backend and the operation, instead of silently discarding it. A RabbitMQ queue is
  FIFO: native priority needs the queue DECLARED with `x-max-priority`, and an existing
  queue cannot be redeclared with one (the broker answers PRECONDITION_FAILED), so
  switching it on would break every queue already in service. Kafka has no priority
  concept at all. Migration: use the `file` or `mongodb` backend for prioritised jobs.
  A push with priority 0 (the default) is unaffected.

### Fixed (a queue delay was silently dropped on every non-file backend)

- `push(..., delay)` is now honoured on the `mongodb` backend. It was silently DROPPED
  on every non-file backend in ALL FOUR frameworks, so a scheduled job fired immediately
  in production and on time in development. Here the Mongo adapter's `push()` accepted `delay_seconds` and never passed it to
  `enqueue()`, which always stamped `available_at` as now.
- **Breaking:** pushing with a delay to `rabbitmq` or `kafka` now RAISES, naming the
  backend and the operation, instead of silently discarding the delay. Neither broker
  has a per-message delay: RabbitMQ's delayed-message-exchange is a non-core plugin and
  the TTL + dead-letter workaround head-of-line blocks, and Kafka reads a partition in
  offset order. Migration: use the `file` or `mongodb` backend for delayed jobs, or
  schedule the push itself. A push with no delay is unaffected.

### Fixed (an unknown queue backend name silently used the file store)

- An unrecognised `TINA4_QUEUE_BACKEND` now RAISES, naming the bad value and the
  valid set, instead of falling through to the local file store. The name is also
  normalised (trimmed + lowercased), so ` RabbitMQ ` resolves.

  WHY: MEASURED 2026-08-03. A typo in `TINA4_QUEUE_BACKEND` produced a RUNNING app
  writing every job to local disk while the operator believed they were in
  RabbitMQ - jobs nothing consumes, on a container filesystem that vanishes on
  the next deploy, with no error at any point.

      python   raised, named the valid set     <- already correct
      ruby     raised, named the valid set     <- already correct
      php      SILENT FALLBACK to file
      nodejs   SILENT FALLBACK to file

  This is the same rule the SESSION backend already adopted, for the same
  reason, so two of four were simply behind.

  Pinned by `tests/test_queue_backend_validation.py`, with a negative case asserting the guard still accepts
  every documented name - without it, "make everything raise" would pass.
  Mutation-proved in both directions (guard disabled, normalisation removed).

### Fixed (array queries diverged from MongoDB, ADR-0025 clause 4)

- A query against an ARRAY field now behaves the way MongoDB behaves. The rule is
  one sentence: a condition on an array-valued field matches when ANY ELEMENT
  matches it (or the whole array equals the operand), and a negation matches when
  NO element does. Implemented over SQLite's `json_each`.

  WHY: MEASURED 2026-08-03 against a real MongoDB with an 18-case matrix. EIGHT
  behaviours diverged IDENTICALLY in all four frameworks, which is the signature
  of a contract nobody had written down:

      tags = "x" against ["x","y"]      mongo 1, fallback 0   (containment)
      tags $in ["x"]                    mongo 1, fallback 0
      nums = 1 against [1,2,3]          mongo 1, fallback 0
      nums $lt 2 against [1,2,3]        mongo 1, fallback 0
      tags $regex "^x$"                 mongo 1, fallback 0
      tags $nin ["x"]                   mongo 0, fallback 1   <- FALSE POSITIVE
      tags $ne "x"                      mongo 0, fallback 1   <- FALSE POSITIVE
      nums $gt 9 against [1,2,3]        mongo 0, fallback 1   <- FALSE POSITIVE

  The three false positives are the worst of it: the fallback returned documents
  Mongo EXCLUDES. `nums $gt 9` matched [1,2,3] because json_extract of an array
  returns its JSON TEXT and SQLite sorts any text above any number - a wrong
  answer, not a missing feature.

  Also fixed in the same pass: an object field is no longer matched by one of its
  values, and IS matched by the whole object.

  Python-only, from the same root cause: `json.dumps` defaults to ", " separators
  while SQLite returns MINIFIED json, so exact-array and whole-object equality
  never matched at all. That is why python diverged on 9 cases where the other
  three diverged on 8.

  Pinned by `tests/test_docstore_substitutability.py`, which runs a 20-case matrix against BOTH providers and
  asserts they return the SAME counts - not a hard-coded number, so the test
  cannot drift towards whatever the fallback happens to do. Mutation-proved by
  removing the array branch from equality.

### Fixed (DocStore leaked a Mongo client per call, ADR-0025)

- `get_collection()` cached the connected client instead of building a new one on every
  call. Added `close_doc_store()` to close every Mongo client and the SQLite store.

  WHY: MEASURED 2026-08-03 against a real MongoDB - 20 calls left ~39 server
  connections open, growing LINEARLY and without bound. It was invisible in
  development, because the SQLite fallback opens no connections at all: a
  resource leak that existed ONLY after the swap to the real provider, and that
  exhausts the server rather than erroring.

  The cache is keyed per URI so a reconfigure gets its own client, and it is
  guarded against the check-then-act race in which two concurrent first-callers
  both build a client and one is orphaned - the same leak, just rarer.

  Pinned by `tests/test_docstore_substitutability.py`, which drives three identical rounds plus 100 further
  calls and asserts the growth PLATEAUS. That is the distinction that matters: a
  pool legitimately opens several connections and then flattens; a leak keeps
  climbing. Mutation-proved by restoring one-client-per-call.

  NOT affected: PHP. Its ext-mongodb driver pools at the libmongoc level, so
  many Client objects sharing a URI share one pool - measured 0 growth over 60
  calls. It gets the same named test anyway, because correct-for-a-reason-we-did-
  not-choose is exactly what regresses silently.

## Unreleased

### Breaking: the rate limiter keys on the socket peer, not X-Forwarded-For

`X-Forwarded-For` is written by whoever sends it. Reading it unconditionally let
any client pick its own rate-limit bucket, and - worse - pick SOMEONE ELSE'S,
exhausting a third party's quota. Measured with `TINA4_RATE_LIMIT=3`: a rotating
`X-Forwarded-For` scored 200,200,200,200,200,200 where a fixed one correctly
scored 200,200,200,429,429,429.

`X-Forwarded-For` and `X-Real-IP` are now read ONLY when the raw socket peer is
listed in the new `TINA4_TRUSTED_PROXIES`. Within the chain the RIGHTMOST hop
that is not itself a trusted proxy wins, matching Rack and Express (a client can
prepend its own hop, so the leftmost entry is attacker-controlled even behind a
real proxy).

**Migration.** If your app runs behind a proxy, load balancer or ingress, set
`TINA4_TRUSTED_PROXIES` to that proxy's address or range. It accepts a
comma-separated mix of exact addresses and CIDR ranges, IPv4 and IPv6:

```
TINA4_TRUSTED_PROXIES=10.0.0.0/8
TINA4_TRUSTED_PROXIES=192.168.1.5, ::1, fd00::/8
```

It is EMPTY by default, which means trust nothing. If you leave it unset behind a
proxy, every client is bucketed under the proxy's address and you will
over-limit. That is deliberate: over-limiting is a degraded service, while the
previous behaviour was an open door. Direct-to-internet apps need no change.

See ADR-0019.

### Security (Breaking): middleware no longer disables a route's auth gate

Attaching middleware to a route or a route GROUP used to set
`auth_required = False`, so an ordinary logging or audit middleware on a group
silently made every `POST`/`PUT`/`PATCH`/`DELETE` inside it PUBLIC. Measured: an
unauthenticated POST to a grouped route returned 200 where the identical
ungrouped route returned 401.

Middleware is now purely additive and never changes the gate, matching
tina4-php, tina4-ruby and tina4-nodejs, which were all already correct.

**Migration.** If you relied on middleware to open a write route, mark it
explicitly with `@noauth()` (or `auth_required=False`). If you did not, you were
serving an unintentionally public endpoint and it is now closed.

### Breaking: a nested route group registers at the path it declares

`RouteGroup.group()` built a correct nested prefix and nothing ever read it, so
`Router.group("/api", lambda g: g.group("/admin", ...))` registered
`/api/stats` instead of `/api/admin/stats`. Nested prefixes now compose.

Group middleware also ran TWICE per request (merged once by the group and again
by the router), so a counter or a rate-limit bucket double-counted and would
throttle at half its configured limit. It now runs once.

**Migration.** Routes in nested groups move to the path you declared. If you had
worked around the old behaviour by flattening a prefix, remove the workaround.
### Security: a session id is opaque and can never steer a filesystem path

The session cookie value reached the file session backend as a path component.
Tina4 for Python hashes the id into the filename, so it was NOT vulnerable to
the arbitrary file write proven in PHP and the arbitrary `.json` read/overwrite
proven in Node - but it did ADOPT any attacker-supplied cookie id verbatim.

**Breaking.** `Session.start()` now adopts a supplied session id only when it
passes BOTH gates, and mints a fresh id otherwise:

1. It is a well-formed opaque identifier (`[A-Za-z0-9_-]`, up to 128
   characters). The restriction is on the ALPHABET, not on length.
2. STRICT MODE: the store already holds that session. A well-formed id the store
   has never seen is discarded, because adopting one is session fixation. This
   matches PHP's own `session.use_strict_mode=1` default, Django and Rails, and
   the behaviour Tina4 for Node already had.

A backend that is UNREACHABLE is not treated as "unknown id". Strict mode
discards an id the store does not know; an outage is not evidence of that, and
rotating on it would log every user out over a blip and orphan their stored
sessions. The documented policy stays log-loud + degrade.

`is_valid_session_id()` is exported for apps that want the same check.

Migration: `session.start("some-new-id")` no longer returns that id for a
session the store does not hold. Write the session first, or let the framework
mint the id and read it back from `session.session_id`.

**Signed-in users are NOT logged out by this release.** An earlier draft of this
entry said they were; that was wrong and is corrected here. Strict mode discards
only an id the store does NOT hold, so a live session the store already has is
resumed exactly as before. No key or filename naming changed either:
`FileSessionHandler._file` has written `sha256(session_id).hexdigest() + ".json"`
since v3 and is byte-identical in this release, and the Redis, Valkey, MongoDB
and database handlers all key on the raw id. Every id the framework has ever
minted (`secrets.token_urlsafe(32)`) is inside the accepted alphabet, so the new
well-formedness gate rejects none of them.

| session backend | live sessions after upgrade |
| --- | --- |
| file | survive - filename is still `sha256(id).json` in `data/sessions` |
| redis | survive - key is still `tina4:session:<id>` |
| valkey | survive - key is still `tina4:session:<id>` |
| mongodb | survive - `_id` is still the raw id |
| database | survive - `tina4_session.session_id` is still the raw id |
| memcached | not applicable - new session backend in this release, no prior sessions to lose |

What DOES break is an application that mints its own session ids: `start(id)`
for an id the store has never held now returns a fresh id instead of that one.
Check for `session.start(<your own value>)` before upgrading.

Upgrading Python and Ruby together: tina4-ruby's FILE backend DID change its
filename in this release, so Ruby file-backed sessions do not survive there. Its
other backends do. See the tina4-ruby changelog.

### Security: an unverified Basic credential is no longer an auth result

**Breaking:** `Auth.authenticate_request()` no longer has a `Basic` branch. It
used to decode `Authorization: Basic` and return a truthy
`{"auth_type": "basic", "username": ..., "password": ...}` without checking
those credentials against anything, so an app following the documented
`if auth is None: return 401` idiom authenticated every caller that sent a
base64 string. PHP, Ruby and Node all returned `None` there.

Migration: an app that relied on this was not authenticating anyone. Decode the
header yourself and verify the credentials against your user store with
`Auth.check_password()`, or move the endpoint to Bearer JWT.

### Breaking: the API-key auth result key is `_auth` in all four frameworks

`Auth.authenticate_request()` returns `{"_auth": "api_key"}` instead of
`{"auth_type": "api_key"}`. PHP and Node already used `_auth` and Ruby used
`api_key`, so one successful authentication read three different ways across
the family.

Migration: replace `payload["auth_type"] == "api_key"` with
`payload["_auth"] == "api_key"`.

### Security: the write-route auth gate compares the API key in constant time

`core.server._check_auth` compared the bearer token against `TINA4_API_KEY`
with a plain `==`, which returns as soon as two bytes differ and leaks the key
prefix through response timing. It now routes through
`Auth.validate_api_key()`, which uses `hmac.compare_digest`.

### Fixed: a malformed `exp` / `nbf` no longer reads as "no constraint"

RFC 7519 s2 defines `exp` and `nbf` as NumericDate. A token carrying
`"exp": true` was compared as the year 1970 (Python treats `bool` as an `int`),
and the expiry clock is now truncated to integer seconds and tested with `>=`
so the boundary is byte-identical to PHP and Ruby - RFC 7519 s4.1.4 requires
the current time to be strictly BEFORE `exp`. A token with no `exp`/`nbf` claim
at all stays unconstrained.
### Breaking: the response cache obeys RFC 9111 (Authorization and Vary)

The response cache keyed entries on method plus URL, with NO request header in
the key. It is a shared, server-side store, so on a secured GET route the first
caller's body was served to every later caller of the same URL. Measured
end-to-end on a real secured route: a valid token for `bob` returned alice's
private body with `X-Cache: HIT`. In Node, where route middleware runs before
the auth gate, an ANONYMOUS request returned 200 with alice's body.

Two RFC 9111 rules now apply, as they do in Varnish, nginx and Rails:

- Section 3 / 3.5: a response to a request carrying `Authorization` is NOT
  stored unless the response carries `Cache-Control: public`, `s-maxage` or
  `must-revalidate`.
- Section 4.1: `Vary` is honoured. The nominated request headers are recorded
  with the entry and must match on lookup; an absent field matches only an
  absent field. `Vary: *` is never stored.

**Migration.** Authenticated GETs are no longer cached by default. If a
response body is genuinely identical for every caller, opt back in per
response:

```python
response.add_header("Cache-Control", "public")
```

Only add it where the body carries nothing user-specific. Public GET caching is
unchanged. See ADR-0020 and `plan/v3/features/043-caching.md`.

### Breaking: an unknown TINA4_CACHE_BACKEND raises instead of falling back to memory

An unrecognised name silently became an in-process memory cache, so a typo
(`TINA4_CACHE_BACKEND=redsi`) produced a running app that shared nothing while the
operator believed it was Redis. It now raises, naming the bad value and the valid
set - the contract `TINA4_SESSION_BACKEND` already uses.

**Migration.** Fix the spelling. Valid: `memory`, `file`, `redis`, `valkey`,
`memcached`, `mongodb`, `database` (plus the aliases `memcache`, `mongo`, `db`).

### Breaking: a failed job on RabbitMQ or Kafka is redelivered, not dropped or reset

Two data-loss defects in the job lifecycle, both confirmed against live brokers.

On **Kafka**, `fail()` had no retry branch at all: a job failing below
`max_retries` was neither re-produced nor dead-lettered, and the consumer
position had already moved past the record, so the job simply vanished.
Completing any later job committed the offset and buried it for good. Kafka has
no per-record nack, so a retry is now a RE-PRODUCE carrying the incremented
`attempts`, followed by a commit past the original - the retry-topic shape
Confluent documents and Spring Kafka implements.

On **RabbitMQ**, `fail()` nacked with `requeue=True`. AMQP 0-9-1 s1.8.3.13
returns the body UNMODIFIED and the protocol carries no delivery counter, so
`attempts` came back as 0 on every redelivery: `attempts >= max_retries` could
never trip for `max_retries >= 2`, and a poison job spun forever with no
dead-letter escape. A retry now acknowledges the original delivery and
republishes a body carrying the new count - what Celery, Spring AMQP's
`RepublishMessageRecoverer` and laravel-queue-rabbitmq all do. The republish
happens BEFORE the ack, so a crash in between duplicates rather than loses,
which is the at-least-once contract.

**Migration.** No application code has to change, but two observable behaviours
move:

- A redelivered job now arrives with `attempts` INCREMENTED rather than reset to
  0. If you were detecting a redelivery by stashing your own counter in the
  payload, read `job.attempts` instead.
- A job that keeps failing now reaches `dead_letters()` after `max_retries`
  instead of retrying forever (RabbitMQ) or disappearing (Kafka). Drain
  `queue.dead_letters()` on these backends - on a busy topic it may have entries
  the moment you upgrade.

The file and MongoDB queue backends are unchanged. See ADR-0022.

### Breaking: one return-value contract for every middleware hook

What a `before_*` / `after_*` hook RETURNS now decides what happens next, the
same way for every hook, at every scope (global and per-route), through both
public entry points (`Middleware.run_before` / `run_after` and the dispatcher in
`core.server`):

| the hook returns | what happens |
|---|---|
| a `Response` object | SHORT-CIRCUIT. That object IS the response, at ANY status. |
| `(request, response)` | rebind both, continue |
| `False` | SHORT-CIRCUIT. Send the response as set; a still-default/empty response becomes a 403. |
| `None` | continue |

The `Response`-object rule is PRIMARY. The retained legacy path - a response
status >= 400 short-circuits even when the hook returned `None` - stays because
real middleware takes that shape (Rails decides on response state), but it can
only ever express an error. A hook that wants to redirect has no 4xx to set, so
before this change `return response.redirect("/login")` from a `before_*` hook
could not stop the handler at all.

Two of these returns were not merely unsupported, they were CRASHES. The
dispatcher did `request, response = result` for any non-`None` return, so
`return False` raised `TypeError: cannot unpack non-iterable bool object` and
returning a `Response` raised `TypeError: cannot unpack non-iterable Response
object` - a middleware saying "deny" produced a 500. The orchestrator had the
opposite bug: it silently IGNORED both, so the chain ran on and the handler
executed anyway.

`Middleware.run_before` / `run_after` also gained the exception gate the other
three frameworks' orchestrators already had: a hook that raises is logged via
`Log.error` and becomes the canonical clean 500
(`{"error": "Internal Server Error", "status": 500}`) instead of escaping to the
caller. A throwing BEFORE hook short-circuits; a throwing AFTER hook is logged
and the remaining after hooks still run.

**Migration:** a hook that returned a bare `Response` object or `False` used to
crash (dispatcher) or be ignored (orchestrator); it now short-circuits. If you
have an `after_*` hook that returns a bare `response` instead of the
`(request, response)` pair, it will now stop the remaining after hooks - return
the pair to keep them running.

### CORS denies by default, and never pairs the wildcard with credentials

**Breaking:** `TINA4_CORS_ORIGINS` defaulted to `*`, which allowed every origin
on a fresh install. It now defaults to UNSET, which denies every cross-origin
request: no `Access-Control-Allow-Origin` is sent, and the browser's own CORS
check blocks the request. Django, Rails and ASP.NET all require an explicit
policy before emitting any CORS header, and now so does Tina4.

**Migration:** name the origins your frontend runs on.

```
TINA4_CORS_ORIGINS=https://app.example.com
```

Comma-separate several. `TINA4_CORS_ORIGINS=*` restores the old allow-any
behaviour for anyone who wants it: only the DEFAULT changed, not the capability.
Non-browser clients (curl, server-to-server) never consult CORS and are
unaffected. The status code of a denied preflight is unchanged at 204.

Also in this change:

- `Access-Control-Allow-Origin: *` is never sent alongside
  `Access-Control-Allow-Credentials: true`. The Fetch Standard's CORS check
  treats `*` as a literal once the request carries credentials, so every browser
  rejects the pair. When both are configured the wildcard wins, credentials are
  dropped, and a warning names the fix.
- `Vary: Origin` is now sent whenever the allowed origin is computed from the
  request's `Origin` header, including when the origin is REJECTED. Without it a
  shared cache can store one origin's response and serve it to another
  (RFC 9110 s12.5.5). It is not sent for a constant `*`, which does not vary.
- Every rejected cross-origin request logs an actionable warning naming the
  origin, the environment variable, and the fix. Silence was the common thread
  in every defect this audit found.

See ADR-0018.

### CORS preflight responses now carry `Allow`

A CORS preflight (`OPTIONS` with an `Origin`) returned 204 with the
`Access-Control-*` headers but no `Allow`, while a bare `OPTIONS` to the same
path returned `Allow`. A preflight IS an OPTIONS response, so it now carries
`Allow` too, derived from the router's real method set (RFC 9110 s9.3.7).

This is conformance, not a deviation - see ADR-0013. The frameworks' own
OPTIONS handlers already emit `Allow` (Django's `View.options()`, Express's
router). The add-on CORS libraries omit it only because they short-circuit
ahead of the framework and skip its OPTIONS handler. Tina4 owns both paths in
one dispatcher.

`Allow` and `Access-Control-Allow-Methods` are NOT interchangeable: `Allow` is
what the RESOURCE supports, `Access-Control-Allow-Methods` is what the CORS
POLICY permits cross-origin (`TINA4_CORS_METHODS`, a static list as in every
mainstream library). A policy naming DELETE on a GET-only route is still a 405.

Non-breaking: one added response header on a 204; no existing header changes.


### Breaking: global middleware now runs before the auth gate

Dispatch order is now identical in all four frameworks:

```
pre-match globals -> match -> post-match globals -> auth gate -> route middleware -> handler
```

Python (and Ruby) previously ran the auth gate FIRST, so a global middleware
never saw a rejected request. That made a global rate limiter unable to throttle
a brute-force login, and dropped every 401 from an access log. Node and PHP
already ran the globals first; every mainstream framework does the same (Django
ships `CsrfViewMiddleware` ahead of `AuthenticationMiddleware` and enforces auth
in a view decorator after all `MIDDLEWARE`; Laravel runs the `web` group before
the `auth` route middleware; ASP.NET puts `UseAuthorization` last before the
endpoint). See ADR-0012.

**Migration:** a global middleware (registered via `Middleware.use` /
`Router.use`) now runs on requests that are about to be rejected, including
401s. If yours assumes an authenticated request, check for it - `request.user`
is only populated after the gate. A middleware that must NOT see rejected
requests should be attached to the route instead of registered globally; route
middleware still runs after the gate.

Also fixed: the pre-match pass re-ran the post-match set, so every post-match
middleware fired TWICE per request (once before matching, once after). A
middleware that increments a counter or charges a rate-limit bucket was
double-counting. Locked by `test_a_pre_match_global_does_not_run_twice`.


### Changed

- **Breaking: the metrics payload is now the native engine's shape.** `full_analysis` no
  longer returns a `violations` key. The ranked `offenders` list replaces it and
  `--fail-on` reads that same list, so one concept has one name instead of two.
  Verified before removal: zero consumers outside the tests.

- **Breaking: `file_detail` returns the engine's per-file shape.** It no longer returns
  `total_lines`, `classes`, `imports` or `warnings`, and `functions` is now a COUNT rather
  than a list. Anything reading those keys must move to the engine's fields, or call
  `full_analysis` and read `most_complex_functions` for per-function detail.

- **Breaking: the empty-class warning is gone and is not coming back.** The old
  hand-rolled analyzer flagged `class Foo {}` with no members. An empty class is usually
  CORRECT rather than a defect: marker classes, base exception types, DTO placeholders.
  Tina4 itself ships `MetricsEngineError` as exactly that, so the check flagged the
  framework's own correct code. A check that fires on correct code is noise, and noise is
  why the offenders list went unread for months. The engine's vocabulary stays the four
  things that are actionable: complexity, large file, low maintainability, untested.

- **Breaking: the column-metadata primary-key flag is `primary_key`.** Python and Ruby use `primary_key`; PHP and Node use `primaryKey`. Each follows its own
  language's paradigm because this is framework API surface, not data. Ruby also dropped a
  dead `:primary` fallback that nothing set.

- **Breaking: metrics REQUIRE the `tina4` CLI on PATH, with no fallback.** All four
  frameworks deleted their own hand-rolled analyzer, so `full_analysis`, `offenders` and
  `file_detail` now shell out to `tina4 metrics --json` (ADR-0002: one engine, so a number
  measured in one language is comparable with the same number measured in another). A
  missing or stale CLI raises and names the install command instead of quietly returning
  worse numbers; the dev-admin endpoints answer 503, or 404 for an unknown file path.
  Previously a failure fell back to the local analyzer, which is exactly how four
  frameworks came to disagree about the same file. The file census behind the dashboard
  (`quick_metrics`) stays in-process and needs no CLI: it is a glob-and-count, and the
  engine is 8x to 37x slower on that path.

- **Breaking: every ORM read path that takes a `limit` now defaults to 100 rows.**
  `select()`, `where()`, `with_trashed()`, `cached()` and a `scope()`-generated method
  defaulted to 20; they now default to 100. `all()`, `find()` and `db.fetch()` already
  capped at 100 and are unchanged. The family disagreed with itself before this: two
  methods differing only in how you spell the filter returned a fifth as many rows.
  Pagination is a default, so every read path that advertises a limit now uses the same
  number.

  Migration: pass the limit explicitly wherever you relied on the old 20, for example
  `Product.select(sql, limit=20)`. Code that already passes a limit is unaffected.

  `QueryBuilder.get()` and `fetch_all()` are deliberately UNCHANGED and stay uncapped.
  Neither takes a `limit`, so a cap there can only ever be silent, and that silent
  `LIMIT 100` was the data-loss-on-read footgun removed in 3.13.39. The rule: a path
  that advertises `limit` caps at 100, a path without one never caps.

### Added

The current tagged release is 3.13.94; everything in this section sits on `v3` untagged.
Its notes ship in the release notes linked above when it is tagged.

In-flight on a feature branch, not yet merged to `v3`:

- `feature/spatial-gis` - `PointField` (SRID-aware, WKT/EWKT/GeoJSON/WKB in, immutable
  lon-first `Point` out), engine-aware spatial DDL with a GiST index, `within_distance()`,
  `order_by_distance()`, `select_distance()`, `intersects()`, `bbox()`, and GeoJSON
  Feature/FeatureCollection output. PostGIS-first; a spatial field on an engine without
  spatial support raises rather than silently creating a wrong column.
- `feature/spatial-gis` - **Fixed** `order_by_distance()` was non-deterministic for
  equidistant rows (distance alone is not a total order and PostgreSQL's sort is not stable),
  which made keyset pagination skip and repeat rows. Now has a stable tiebreak.

### Fixed

- **`tina4 deploy docker` produced images that could not start.** Of the eight
  Dockerfile generators in the stack (four templates in the `tina4` CLI plus one
  in each framework's own CLI), exactly one was correct. Python named
  `python -m tina4_python.cli`, a package with no `__main__.py`, so the container
  died on startup; PHP ran `php index.php <addr>`, but `App::run(?host, port)`
  never reads argv so the address was dropped and production never engaged;
  Node named a path that exists only inside the tina4-nodejs monorepo and
  depended on tsx, which `npm ci --omit=dev` strips. Every generator now names a
  published entry point and requests production. Verified by scaffolding,
  generating, building and running a container for all four languages.
- **`serve` no longer kills PID 1.** The port-reclaim step read `lsof -ti`
  without validating it. Where lsof prints a different shape, a non-numeric field
  coerced to 0 or 1 -- and signalling PID 0 hits every process in the caller's
  own process group. In a container the server IS PID 1, so it killed itself
  (Node logged "Killed existing process on port 7148 (PID: 1 ...)" then exited
  143; PHP logged the same attempt and survived by luck). Reclaiming is now
  skipped inside a container, only all-digit PIDs are accepted, and PID 0, PID 1
  and the current process are never signalled.
