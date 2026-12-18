# Routes & API Development (Python)

## Creating Routes

Drop a file in `src/routes/` and it's auto-discovered. No registration needed.

```python
from tina4_python import get, post, put, delete, noauth

@get("/hello")
async def hello(request, response):
    return response("Hello World")

@get("/users/{id}")
async def get_user(request, response):
    user = User.find(request.params["id"])   # int/str arg → PK lookup
    return response(user)                     # auto-converts to JSON

@post("/users")
async def create_user(request, response):
    user = User(request.body)                 # request.body auto-parsed from JSON
    user.save()
    return response(user, 201)

@put("/users/{id}")
async def update_user(request, response):
    user = User.find(request.params["id"])
    user.name = request.body["name"]
    user.save()
    return response(user)

@delete("/users/{id}")
async def delete_user(request, response):
    User.find(request.params["id"]).delete()
    return response("", 204)
```

## Write Routes Are Bearer-Gated by Default

**Tina4 is secure by default.** `GET`, `HEAD`, `OPTIONS`, and `ANY` routes are public;
**`POST` / `PUT` / `PATCH` / `DELETE` routes require a `Bearer` token** and return `401`
automatically when it's missing. So the `create_user` / `update_user` / `delete_user` handlers
above are already protected — you write nothing extra.

- **Make a write route genuinely public** with `@noauth()` (e.g. a public contact form or a
  login endpoint the caller reaches before it has a token). `@noauth()` drops the *identity*
  requirement only — when `TINA4_CSRF=true` the route is still CSRF-checked, so a public FORM
  renders `{{ form_token() }}` and still posts (see CSRF / Form Token Protection below):
  ```python
  @noauth()                         # POST is public — no identity token required
  @post("/contact")
  async def contact(request, response):
      Messenger().send(to="team@example.com", subject="New enquiry",
                       body=request.body["message"])
      return response({"status": "received"})
  ```
- **Open a server-to-server endpoint** (a webhook or payment callback that carries no browser
  session, so cannot send a form token) with `@noauth()` *and* `@no_csrf()`. `@no_csrf()` is the
  explicit opt-out from CSRF; use it only when there is genuinely no browser form behind the POST.
- **Protect a GET route** with `@secured()`.
- Never `@noauth()` a route that writes data, costs money, returns another user's data, or is an
  admin action *without* the handler authenticating another way. A 401 while building means auth
  is working — send the token, don't delete the guard.

## Smart Response Types

A handler's return value picks the representation by its type (ADR-0050); nothing is guessed
from the content:
- Return a **dict**, a **list**, an ORM model or a `DatabaseResult` → strict JSON
  (`Content-Type: application/json`)
- Return a **string** → `text/plain; charset=utf-8`, even when it looks like HTML. Use
  `response.html(...)` or `response.render(...)` for markup
- Return **bytes** → `application/octet-stream`
- Return a **number** or a **bool** → a JSON value (`return 404` is the body `404`, never a status)
- Return **nothing** → the response as the handler left it, or 204 when it never touched it
- Call `response.render("template.twig", data)` → Frond template rendering
- Call `response.redirect("/path")` → HTTP redirect
- Call `response.file("path/to/file")` → file download

## Path Parameters

Use `{name}` syntax in route paths:

```python
@get("/users/{id}/posts/{postId}")
async def user_post(request, response):
    user_id = request.params["id"]
    post_id = request.params["postId"]
```

## Query Parameters

Access via `request.params`:

```python
# GET /search?q=hello&page=2
@get("/search")
async def search(request, response):
    query = request.query.get("q", "")
    page = int(request.query.get("page", 1))
    # `request.params` is ROUTE PARAMS ONLY (e.g. `{id}` in `/api/users/{id}`),
    # not the query string. Query values live on `request.query`. Since v3.13.99
    # this split has been strict — `.params.get("q")` on a route with no `{q}`
    # param silently returns the default and never sees `?q=…`. If you want
    # both surfaces, `request.param(key, default)` reads them in order.
```

## Middleware

Apply authentication, logging, or other cross-cutting concerns. **Middleware hooks are
dispatched by method-name prefix:** static methods named `before_*` run BEFORE the route
handler, `after_*` run AFTER.

> **The prefix matters — a method named exactly `before` never runs.** The dispatcher matches
> `name.startswith("before_")` / `startswith("after_")`, so `before` (no trailing `_...`) is
> silently skipped — an auth check written as `before` is a silent auth bypass. Name it
> `before_auth`.

```python
from tina4_python import middleware
from tina4_python.auth import Auth, is_identity_payload

class AuthCheck:
    @staticmethod
    async def before_auth(request, response):        # before_* — runs before the handler
        payload = Auth.valid_token(request.bearer_token() or "")
        # valid_token checks the signature and expiry only, so it also accepts
        # a Frond form token, which any page with {{ form_token() }} hands to
        # anonymous visitors. Only an identity token is a login.
        if not is_identity_payload(payload):
            return response.json({"error": "Unauthorized"}, 401)   # a Response answers and stops
        request.user = payload
        return None                                              # nothing continues

    @staticmethod
    def after_stamp(request, response):                  # after_* — runs after the handler
        response.header("X-Served-By", "tina4")
        return None                                      # keep the response (changed in place)

@middleware(AuthCheck)
@get("/protected")
async def protected(request, response):
    return response({"secret": "data"})
```

What a hook returns decides what happens next (ADR-0045):

- `before_*`: return a `Response` to answer and stop (any status, so a redirect works too),
  `False` to refuse with a 403, or `None` to continue. Returning `(request, response)` also
  continues, but it does not swap objects: change the request and response in place. A
  response left at 400 or more after the hook stops the chain. Anything else is a logged 500.
- `after_*`: change the response in place and return `None`, or return a `Response` to replace
  it. The `(request, response)` pair also keeps it, with a logged warning (it was a 500 in
  3.13.171 only). `False` or anything else is a logged 500. Every
  `after_*` runs, whatever an earlier one returned.

A hook is a name starting with `before_` or `after_`. A middleware class with none would never
run, so the app refuses to start and names the class and its route (`MiddlewareConfigError`,
ADR-0123, 3.13.172).

Middleware is additive: it never changes a route's auth requirement. Write routes stay
Bearer-gated (open one with `@noauth()`), and GET routes stay public unless `@secured()`.

## Swagger / OpenAPI

Auto-generated at `/swagger`. Add metadata with decorators imported from `tina4_python.swagger`:

```python
from tina4_python import get
from tina4_python.swagger import description, tags, example_response

@get("/users")
@description("List all active users")
@tags(["Users"])
@example_response(200, [{"id": 1, "name": "Alice"}])
async def list_users(request, response):
    users = User.where("is_active = ?", [1])
    return response([u.to_dict() for u in users])
```

> Use `@example_response(status, data)` for a response example — `example_response(200, [...])`
> reads the first arg as the status code. (`@example(data, content_type)` from the same module is
> for a request/body example and takes the payload first.) These decorators are **not** exported
> from the top-level `tina4_python` package — import them from `tina4_python.swagger`.

## CSRF / Form Token Protection

A form token proves ORIGIN — that this write came from a form your app rendered — **not** identity.
It is not a login. Enable CSRF with `TINA4_CSRF=true`; then every write route is checked, and a
state-changing form includes `{{ form_token() }}`:

```twig
<form method="post" action="/contact">
    {{ form_token() }}
    <input type="text" name="name">
    <button type="submit">Send</button>
</form>
```

The `{{ form_token() }}` template function renders a hidden input with a secure, session-bound token.
The framework validates it on `POST` / `PUT` / `DELETE`; a missing or invalid token is rejected 403.
(The function is `form_token()` — snake_case — not `formToken()`.)

CSRF (origin) and `@noauth` (identity) are orthogonal:

- **Public form** (contact, sign-up): `@noauth()` route + `{{ form_token() }}` in the form. The
  POST needs no login AND stays CSRF-protected — the common case, and what most forms want.
- **Protected form** (the visitor is logged in): a real identity token authenticates the write
  (frond.js sends it as the `Authorization: Bearer` header). The form token alone is NOT an identity
  and a protected route will 401 without one — send the login token, do not drop `@noauth`.
- **Webhook / server-to-server** (no browser, no form): `@noauth()` + `@no_csrf()` to opt out of the
  form-token check. `@no_csrf()` is imported from `tina4_python.core.router`.

frond.js (`window.frond`) sends the bearer token as an `Authorization` header on every
`frond.request` / `frond.load` / `frond.post` / `frond.form.submit` to your own origin, once it has
one (`frond.token = jwt`, or a `FreshToken` response header). `frond.form.submit` sends the rendered
`formToken` field as is. A valid bearer token also skips the CSRF check.

## CORS

Built-in, and **deny by default** (ADR-0018). With `TINA4_CORS_ORIGINS` unset, the server sends
no `Access-Control-Allow-Origin` header, so the browser blocks every cross-origin call, in
development too. A same-origin frontend (Frond pages, islands, a SPA served by the same app) needs
nothing. A frontend on another origin (a separate dev server, another domain) needs the origin
listed in `.env`:

```env
TINA4_CORS_ORIGINS=http://localhost:5173,https://app.example.com
TINA4_CORS_CREDENTIALS=true      # only if the browser sends cookies; never together with *
```

`*` works but must be asked for, and it cannot be combined with credentials (the framework drops
credentials and warns). The other keys are `TINA4_CORS_METHODS`, `TINA4_CORS_HEADERS` and
`TINA4_CORS_MAX_AGE`. A rejected origin is logged once, naming the variable to set.

## Rate Limiting

Built-in and off by default (ADR-0049). `TINA4_RATE_LIMIT=true` turns it on at 240 requests per
60 seconds per client address; a number sets the limit (`TINA4_RATE_LIMIT=100`), and
`TINA4_RATE_WINDOW` sets the window in seconds (default 60, decimals allowed). The policy is read
once, at startup.

- It is a token bucket: the limit is the burst, and tokens come back at limit/window a second. A
  refused request takes no token.
- `TINA4_RATE_LIMIT=false` (or `0`, `no`, `off`, or unset) leaves it off; `false`/`off` also stand
  down any `RateLimiterMiddleware` you attached, and say so once in the log.
- A value that cannot work stops startup with a message naming the setting
  (`RateLimitConfigError`): the limit, the window, `TINA4_RATE_LIMIT_URL` and
  `TINA4_TRUSTED_PROXIES` are all checked.
- One process counts in memory (`TINA4_RATE_LIMIT_URL=memory://`, the default). Several workers
  share one quota through Redis or Valkey:
  `TINA4_RATE_LIMIT_URL=redis://:password@redis:6379/0?prefix=my-app`. Limiting on with
  `memory://` and `WEB_CONCURRENCY` above 1 stops startup, because each worker would count on its
  own. If Redis stops answering, requests are let through, one error is logged a minute, and
  `is_degraded()` (in `tina4_python.core.rate_limiter`) reports it until Redis is back.
- Every request counts before route matching and before the auth gate, so a 404 and a failed
  sign-in count too. To slow down sign-in guessing, rely on this global limiter: a
  `RateLimiterMiddleware` attached to one route uses the same buckets and never counts a request
  twice.
- Health and readiness probes (`TINA4_HEALTH_PATH` or `/__health`, `/health`, `/__ready`, `/ready`,
  exact paths only) and a CORS preflight are never counted.
- The client address is `request.ip`, which honours `X-Forwarded-For` only from proxies listed in
  `TINA4_TRUSTED_PROXIES` (exact addresses or CIDR ranges, as a comma list or a JSON array). A
  malformed forwarded chain is ignored and the proxy's own address is used. Behind a proxy or load
  balancer, list it there, or every client shares one limit.
- Every allowed response carries `X-RateLimit-Limit`, `X-RateLimit-Remaining` and
  `X-RateLimit-Reset` (the Unix time the bucket is full again). A refusal is a 429 with
  `Retry-After`, `Cache-Control: no-store` and the body
  `{"error":"Too Many Requests","status":429,"retry_after":17}`.
- `RateLimiter(limit, window)` attached to a route gives that route its own limit, on top of the
  global one.

**Hooks:**
- `before_rate_limit(request, response)` — called before the rate-limit check; returns modified
  request/response
- `check(ip)` — takes one token for that address and returns `(allowed, info)`
