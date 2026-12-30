# Tina4 Python — Developer Guidelines

This file helps AI assistants and new developers understand how to build with tina4_python.

## What is Tina4?

Tina4 Python is a lightweight, batteries-included web framework that prioritises convention over configuration. It provides routing, templating (Twig/Jinja2), ORM, database migrations, session management, JWT authentication, Swagger/OpenAPI generation, CRUD scaffolding, queues, WebSockets, WSDL/SOAP support, and SCSS compilation — all out of the box with zero boilerplate.

**Official documentation:** https://tina4.com/python — consult this for detailed guides, examples, and API reference beyond what is covered here.

**Key philosophy:** Tina4 already provides solutions for most common web application needs. Always use the framework's built-in features before writing custom implementations. If you're about to write something from scratch (a queue system, an HTTP client, auth logic, etc.), stop and check if Tina4 already has it — it almost certainly does.

---

## IMPORTANT: Coding Principles for AI Assistants

When building with Tina4, follow these principles strictly:

### 1. DRY — Never Copy-Paste Code

Every piece of repeated logic must be centralised. If two routes format a date, create a Twig filter or a helper function in `app.py` — do NOT duplicate the logic.

**Bad — duplicated formatting in every route:**
```python
@get("/api/orders")
async def list_orders(request, response):
    orders = [o.to_dict() for o in Order.select()]
    for o in orders:
        o["total"] = f"${abs(float(o['total'])):,.2f}"  # duplicated
    return response(orders)

@get("/api/invoices")
async def list_invoices(request, response):
    invoices = [i.to_dict() for i in Invoice.select()]
    for i in invoices:
        i["amount"] = f"${abs(float(i['amount'])):,.2f}"  # duplicated!
    return response(invoices)
```

**Good — centralised in app.py as a Twig filter:**
```python
# app.py
from tina4_python.frond import Frond

def _money_filter(value):
    try:
        val = float(value or 0)
        sign = "-" if val < 0 else ""
        return f"{sign}{abs(val):,.2f}"
    except (ValueError, TypeError):
        return "0.00"

Frond.add_filter("money", _money_filter)
```
Then in templates: `{{ order.total | money }}`

### 2. Use Template Inheritance — Always

Every HTML page must extend a base template. Never produce standalone HTML files with repeated `<head>`, nav bars, or footers.

- Create `src/templates/base.twig` with the full page shell
- Create partial templates for reusable UI components (nav, sidebar, cards)
- Use `{% block %}` for page-specific content
- Use `{% include %}` for reusable partials

### 3. Always Add Placeholders to Form Inputs

**Every** `<input>`, `<textarea>`, and `<select>` element must have a meaningful `placeholder` attribute that tells the user what to enter. Inputs without placeholders look incomplete and hurt usability.

**Bad — no placeholders:**
```twig
<input type="text" name="email" class="form-control">
<input type="text" name="phone" class="form-control">
```

**Good — descriptive placeholders:**
```twig
<input type="email" name="email" class="form-control" placeholder="you@example.com">
<input type="tel" name="phone" class="form-control" placeholder="+27 82 123 4567">
```

Rules:
- Use realistic example values as placeholders (e.g. `placeholder="you@example.com"`) rather than repeating the label (e.g. `placeholder="Email"`)
- Use the correct `type` attribute (`email`, `tel`, `url`, `number`, `date`, etc.) — never use `type="text"` for structured data
- Always include `<label>` elements alongside inputs for accessibility

### 4. No Inline Styles — Use SCSS/CSS Classes

Never use `style="..."` attributes in Twig templates. All styling must live in SCSS files under `src/scss/` (compiled to `src/public/css/`) or in external CSS. Inline styles are unmaintainable, cannot be overridden cleanly, and bypass the framework's SCSS workflow.

**Bad — inline styles:**
```twig
<div style="background: #2c3e50; padding: 20px; border-radius: 8px;">
    <h1 style="color: white; font-size: 2rem;">Dashboard</h1>
</div>
```

**Good — use CSS classes:**
```twig
<div class="dashboard-header">
    <h1 class="dashboard-title">Dashboard</h1>
</div>
```
```scss
// src/scss/dashboard.scss
.dashboard-header {
    background: $primary;
    padding: 1.25rem;
    border-radius: 0.5rem;
}

.dashboard-title {
    color: $white;
    font-size: 2rem;
}
```

Rules:
- Use Tina4 CSS utility classes (e.g. `mt-4`, `text-center`, `d-flex`) for spacing, alignment, and layout instead of inline styles — Tina4 CSS ships built-in, no external CDN needed
- Use SCSS variables for colours, spacing, and font sizes — never hardcode hex values in templates
- One SCSS file per page or component (e.g. `dashboard.scss`, `user-card.scss`)
- Prefer semantic class names (`.product-card`, `.nav-sidebar`) over generic ones (`.box`, `.wrapper`)

### 5. Centralise Configuration in app.py

`app.py` is the single entry point. Register all custom filters, global functions, middleware classes, and ORM setup here — before `run()`.

```python
# app.py
from tina4_python.core import run
from tina4_python.orm import bind_database
from tina4_python.frond import Frond
from tina4_python.database import Database

# 1. Database & ORM
db = Database("sqlite:///app.db")
bind_database(db)

# 2. Custom Twig filters
Frond.add_filter("money", lambda v: f"{float(v or 0):,.2f}")
Frond.add_filter("initials", lambda name: "".join(w[0].upper() for w in name.split() if w))

# 3. Custom Twig globals (available in every template)
Frond.add_global("APP_NAME", "My Application")
Frond.add_global("APP_VERSION", "1.0.0")

if __name__ == "__main__":
    run()
```

### 6. Use the Api Class for External HTTP Calls

Never use raw `requests` or `urllib` directly. Use the built-in `Api` class — it handles auth headers, JSON serialisation, error handling, and SSL consistently.

### 7. Use Queues for Long-Running Work

Route handlers must respond fast. Any operation that takes more than a second (sending emails, generating reports, calling slow external APIs, processing files) must be pushed to a Queue and consumed via `queue.consume()`.

**Bad — blocking the request:**
```python
@post("/api/reports")
async def generate_report(request, response):
    data = fetch_all_data()      # 10 seconds
    pdf = render_pdf(data)        # 5 seconds
    send_email(pdf)               # 3 seconds
    return response({"ok": True}) # User waited 18 seconds!
```

**Good — queue it:**
```python
@post("/api/reports")
async def generate_report(request, response):
    queue = Queue(topic="reports")
    queue.push({"user_id": request.body["user_id"], "type": "monthly"})
    return response({"status": "queued"})
```

### 8. One Responsibility Per File

- One route resource per file in `src/routes/` (e.g., `users.py`, `products.py`)
- One ORM model per file in `src/orm/` (filename matches class name)
- Shared helpers go in `src/app/` (utility modules, service classes)

### 9. Always Use Migrations for Database Changes

**Every** schema change — creating tables, adding columns, modifying indexes, inserting seed data — **must** go through a migration file. Never execute raw DDL in route handlers, app.py, or one-off scripts. Migrations are the single source of truth for the database schema and ensure changes are repeatable, versioned, and safe across environments.

**Bad — creating tables directly in code:**
```python
# app.py
db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT)")
```

**Good — create a migration:**
```bash
uv run tina4python migrate:create "create users table"
```
```sql
-- migrations/000001_create_users_table.sql
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL
);
```
```bash
uv run tina4python migrate
```

Rules:
- One logical change per migration file (don't mix unrelated schema changes)
- Never modify an existing migration that has already been run — create a new one
- Use `ORM.create_table()` only for rapid prototyping; production schemas must use migrations
- When adding ORM models, always create a corresponding migration for the table
- Run `uv run tina4python migrate` after creating migration files to apply them

### 10. Use Tina4 Built-in Features — Never Reinvent

Tina4 provides a full toolkit. Before writing custom code, check if the framework already solves the problem. **Never** build your own version of something Tina4 already provides.

| Need | Use this — don't build your own |
|------|--------------------------------|
| Background jobs / async work | `Queue` from `tina4_python.queue` (use `queue.push()`, `queue.consume()`) |
| HTTP calls to external APIs | `Api` from `tina4_python.api` |
| JWT tokens & auth | `Auth` from `tina4_python.auth` (get_token, valid_token, get_payload) |
| Password hashing | `Auth.hash_password()` / `Auth.check_password()` from `tina4_python.auth` |
| Session management | `Session` from `tina4_python.session` |
| Database queries & CRUD | `Database` from `tina4_python.database` |
| ORM models | `ORM` from `tina4_python.orm` |
| Template rendering | `Frond` from `tina4_python.frond` or `response.render()` |
| Form token validation | `{{ form_token() }}` in templates + built-in middleware |
| Auto-CRUD REST endpoints | `AutoCrud` from `tina4_python.crud` |
| Swagger/OpenAPI docs | `@description()`, `@tags()`, `@example()` from `tina4_python.swagger` |
| GraphQL API | `GraphQL` from `tina4_python.graphql` |
| SOAP/WSDL services | `WSDL` from `tina4_python.wsdl` |
| Database migrations | `migrate`, `create_migration` from `tina4_python.migration` |
| WebSockets | `WebSocketServer` from `tina4_python.websocket`. Backplane via Redis pub/sub (`TINA4_WS_BACKPLANE`, `TINA4_WS_BACKPLANE_URL`) |
| SCSS compilation | Drop `.scss` in `src/scss/` — auto-compiled |
| Static file serving | Put files in `src/public/` — auto-served |
| Translations / i18n | `I18n` from `tina4_python.i18n` |
| HTML generation in code | `HTMLElement` from `tina4_python.HtmlElement` |
| Inline testing | `@tests`, `expect_equal`, `expect_raises` from `tina4_python.Testing` |
| Event system | `on`, `emit`, `once`, `off` from `tina4_python.core.events` |
| AI assistant context | `detect_ai`, `install_context` from `tina4_python.ai` |
| Response caching | `ResponseCache`, `cache_stats`, `clear_cache` from `tina4_python.cache` |
| Dependency injection | `Container` from `tina4_python.container` |
| Structured logging | `Log` from `tina4_python.debug` |
| Error overlay (dev) | `render_error_overlay`, `is_debug_mode` from `tina4_python.debug.error_overlay` |
| Periodic background work | `background()` from `tina4_python.core.server` |

**Bad — writing a custom queue:**
```python
import threading, queue
task_queue = queue.Queue()  # Don't do this!
```

**Good — use Tina4's Queue:**
```python
from tina4_python.queue import Queue
Queue(topic="tasks").push({"action": "send_email"})
```

### 11. Key tina4_python Gotchas

1. **Database import**: Use `from tina4_python.database import Database` (NOT `from tina4_python import Database`)
2. **noauth/secured import**: Use `from tina4_python.core.router import noauth, secured` (there is NO `tina4_python.Decorators` module). `tina4_python.swagger` does **not** export `noauth` (importing it raises `ImportError`). The real docs-only trap is **`@security()`** (from `tina4_python.swagger`): it sets OpenAPI metadata only and does NOT gate a route — use `@secured()`/`@noauth()` for actual auth.
2b. **Decorator ordering**: Route decorators (`@get`, `@post`, etc.) must be the **innermost** (closest to the function). Swagger/meta decorators (`@description`, `@tags`, `@noauth`, `@secured`) go above. Correct: `@noauth()` → `@description(...)` → `@post(...)` → `def handler`. Wrong: `@post(...)` → `@description(...)` → `def handler` (will crash).
3. **Frond template syntax** (Frond is Jinja2-*like*, not Jinja2 — note the differences):
    - **Ternary operator supported**: Both `{{ x ? 'a' : 'b' }}` and `{{ 'a' if x else 'b' }}` work
    - **elif or elseif**: Frond accepts **both** `{% elif %}` and `{% elseif %}`
    - **Unescaped output**: Both `{{ var | safe }}` and `{{ var | raw }}` work for unescaped output
    - **format filter**: Use `{{ "%.2f" | format(value) }}` for number formatting
    - **e() filter has NO arguments**: Use `{{ var|e }}` NOT `{{ var|e('js') }}` — Jinja2's `|e` is HTML-only with no mode parameter (that's PHP Twig syntax)
    - **JS string escaping**: Use `{{ var|replace("'", "\\'") }}` to escape single quotes for inline JS onclick handlers
    - **`|e`/`|escape` are HTML-only**: a mode arg like `|e('js')` is **ignored** by Frond (not an error) — for inline-JS escaping use `{{ var|replace("'", "\\'") }}`
    - **Ternary inline**: Use `{{ 's' if count != 1 else '' }}` NOT `{{ count != 1 ? 's' : '' }}`
    - **Default values**: Use `{{ var|default('fallback') }}` — works on undefined and None
    - **Chaining filters**: `{{ var|default('')|replace("'", "\\'") }}` — left to right
    - **Loop variables**: `loop.index` (1-based), `loop.index0` (0-based), `loop.first`, `loop.last`, `loop.length`
    - **Whitespace control**: `{%- -%}` and `{{- -}}` trim surrounding whitespace
    - **String concatenation**: Use `~` operator: `{{ "hello " ~ name }}` NOT `{{ "hello " + name }}`
    - **include with context**: `{% include "partial.twig" %}` inherits parent context automatically
    - **Macro imports**: `{% from "macros/forms.twig" import field_group %}` — macros do NOT inherit parent context, pass variables explicitly
4. **DatabaseResult**: `dba.fetch()` returns a `DatabaseResult` object, NOT a plain list
    - Use `.records` to get list of dicts: `result.records`
    - Use `.count` for total row count; `len(result)` also works
    - Iteration works: `for row in result` or `list(result)`
    - Index/slice access works: `result[0]`, `result[1:3]`
    - Other methods: `.to_json()`, `.to_array()`, `.to_csv()`, `.to_paginate()`
4. **fetch_one()**: Returns a plain dict (or None), NOT a DatabaseResult
5. **Dict access**: All query results use dict access `row["column"]` not attribute access `row.column`
6. **Connection strings**: v3 uses standard URL format: `driver://host:port/database` with separate `username` and `password` parameters. Example: `Database("firebird://localhost:3050//path/to/db", "SYSDBA", "masterkey")`. Environment variable: `TINA4_DATABASE_URL`.
7. **Running the app**: use the `tina4` CLI — `tina4 serve`. The framework **refuses to boot via a plain `python app.py`** (it must be launched by the CLI; `TINA4_OVERRIDE_CLIENT=true` only for embedding). Port/name are CLI args.
8. **SCSS**: Files in `src/scss/` are auto-compiled to `src/public/css/` on startup
12. **Background tasks**: Use `background(fn, interval)` from `tina4_python.core.server` — never use `threading.Thread` for periodic work. The `background()` function runs tasks cooperatively in the asyncio event loop with proper shutdown handling. It returns a `BackgroundTask` handle: call `handle.stop()` to end ONE task and deregister it (idempotent; returns `False` if already stopped). `background_task_count()` reports how many are registered and `stop_all_background_tasks()` clears them all — a stopped task is never left in the registry.


---

## Project Structure

```
project/
├── app.py                  # Entry point — filters, ORM, run()
├── .env                    # Environment variables
├── migrations/             # SQL migration files (000001_description.sql)
├── src/
│   ├── __init__.py         # Runs on import (optional, for legacy manual imports)
│   ├── app/                # Shared helpers and service classes
│   ├── routes/             # Route handlers (one file per resource)
│   ├── orm/                # ORM model classes (one file per model)
│   ├── templates/          # Twig/Jinja2 templates
│   ├── public/             # Static files served at / (css/, js/, images/)
│   └── scss/               # SCSS files — auto-compiled to src/public/css/
└── secrets/                # Auto-generated RSA keys for JWT (do not commit)

tina4_python/               # Core framework package (v3.0.0)
├── core/                   # HTTP engine (zero deps — asyncio + stdlib only)
│   ├── router.py           # Route registration (get, post, put, delete, noauth, secured, cached, template)
│   ├── server.py           # Server bootstrap (run, resolve_config)
│   ├── request.py          # Request object
│   ├── response.py         # Response object
│   ├── middleware.py        # CorsMiddleware, RateLimiter
│   ├── cache.py            # Core cache utilities
│   ├── constants.py        # HTTP constants
│   └── events.py           # Event system (on, emit, once, off, emit_async)
├── auth/                   # JWT auth, password hashing (Auth class — zero deps)
├── database/               # Multi-driver database abstraction
│   ├── connection.py       # Database class (URL-based connection)
│   ├── adapter.py          # DatabaseAdapter, DatabaseResult, SQLTranslator
│   ├── sqlite.py, postgres.py, mysql.py, mssql.py, firebird.py, odbc.py
├── orm/                    # Active Record ORM (ORM, Field, bind_database)
│   ├── model.py            # ORM base class
│   └── fields.py           # IntegerField, StringField, etc.
├── frond/                  # Template engine (Frond — Jinja2/Twig-compatible)
│   └── engine.py           # Frond class (render, add_filter, add_global, add_test)
├── api/                    # HTTP client (Api — urllib, zero deps)
├── queue/                  # Database-backed job queue (Queue, Job)
├── swagger/                # OpenAPI 3.0.3 generator (Swagger, description, tags, example)
├── migration/              # SQL-file migrations (migrate, create_migration, rollback)
│   └── runner.py           # Migration runner
├── session/                # Pluggable sessions (Session, FileSessionHandler, DatabaseSessionHandler)
├── websocket/              # RFC 6455 WebSocket server (WebSocketServer, WebSocketConnection, backplane)
├── graphql/                # Zero-dep GraphQL engine (GraphQL, Schema)
├── wsdl/                   # SOAP 1.1 / WSDL server (WSDL, wsdl_operation)
├── crud/                   # Auto-CRUD REST endpoint generator (AutoCrud)
├── seeder/                 # Fake data generation (FakeData, seed_table)
├── i18n/                   # Internationalization (I18n — JSON-based translations)
├── ai/                     # AI coding assistant detection & context
├── cache/                  # In-memory response cache middleware
│   └── __init__.py         # ResponseCache, cache_stats, clear_cache
├── container/              # Lightweight dependency injection container
│   └── __init__.py         # Container (register, singleton, get, has, reset)
├── debug/                  # Structured logging (Log) + error overlay
│   └── error_overlay.py    # Rich HTML error overlay for dev mode
├── service/                # Service layer utilities
├── messenger/              # Messaging integration
├── dotenv/                 # .env file loader
├── cli/                    # CLI commands
├── HtmlElement.py          # Programmatic HTML builder (HTMLElement, add_html_helpers)
├── Testing.py              # Inline testing framework (tests, expect_equal, run_all)
├── templates/              # Built-in framework templates (Twig)
├── public/                 # Built-in static assets
└── scss/                   # Built-in SCSS
```

## Starting the Server

**IMPORTANT:** Always use `tina4 serve` to start Tina4 projects. Never run `python app.py` directly — the framework will refuse to start without the tina4 CLI. The CLI handles SCSS compilation, file watching, and server lifecycle.

```python
# app.py
from tina4_python.core import run

if __name__ == "__main__":
    run()
```

`run()` automatically discovers and imports all Python files in `src/` — no manual imports needed. Route decorators (`@get`, `@post`, etc.) register themselves on import. Configure host/port via environment variables or `resolve_config()`.

### Running the Server

```bash
tina4 serve                                 # Start dev server (SCSS watch + live reload)
tina4 serve --production                    # Start with production server (auto-installs uvicorn)
tina4 serve --no-browser                    # Don't open browser on startup
```

To run without the tina4 CLI (e.g. in Docker or CI), add `TINA4_OVERRIDE_CLIENT=true` to your `.env` file.

### Package Manager

```bash
uv add tina4-python                         # Add dependency
tina4 serve                                 # Start dev server
tina4 serve --production                    # Production server
tina4 init python .                         # Scaffold project structure
tina4 migrate                               # Run pending SQL migrations
tina4 generate model <name>                 # Generate ORM model scaffold
tina4 generate route <name>                 # Generate route scaffold
tina4 generate migration <desc>             # Generate migration file
tina4 generate middleware <name>            # Generate middleware scaffold
```

## Development Mode (DevReload)

Set `TINA4_DEBUG=true` in `.env` to enable development features:

- **Live-reload** — Browser auto-refreshes when `.py`, `.twig`, `.html`, or `.js` files change
- **CSS hot-reload** — SCSS/CSS changes refresh stylesheets without full page reload
- **SCSS auto-compile** — `.scss` files in `src/scss/` are compiled to `src/public/css/` on save
- **Error overlay** — Runtime errors display a rich, syntax-highlighted overlay in the browser
- **Route re-discovery & hot-reload** — `POST /__dev/api/reload` re-runs auto-discover. New files in `src/routes/`, `src/orm/`, or `src/app/` register without a server restart, AND changed `.py` files under `src/` are re-imported in-process (mtime-tracked) so editing an existing route hot-reloads its handler live — no restart needed. The Router replaces a re-registered `(method, path)` in place, so the fresh handler wins instead of being shadowed by the stale one. Only `src/` modules are ever re-imported; framework (`tina4_python.*`) modules are never touched. Honest caveat: a symbol imported BY NAME into another *unchanged* module (e.g. `from src.orm.User import User` inside a route file that itself didn't change) or an ORM class identity captured across modules may still need a restart — the edited file re-executes, but a different module that grabbed the old reference earlier keeps it until it too re-imports.

### How DevReload works (WebSocket-primary)

DevReload is **WebSocket-primary** — the reload is instant, not polled:

1. The `tina4` Rust CLI watches `src/`, `migrations/`, `.env` and, on a real change, POSTs `/__dev/api/reload` to the **running** server. The CLI does **not** restart the worker process.
2. The server re-runs auto-discover — registering new `src/` files and re-importing changed ones **in-process** (mtime-tracked, `src/` only; framework modules never), so the worker keeps the same PID — then bumps its reload counter.
3. The server **broadcasts** a JSON message `{type, file, mtime}` to every browser connected on the `/__dev_reload` WebSocket (`type` is `"css"` for stylesheet changes, else `"reload"`). The dev-toolbar client and the dev-admin dashboard both connect here and act on it instantly: CSS changes swap `<link rel=stylesheet>` hrefs with a cache-bust query; everything else does a full `location.reload()`.
4. **Poll is fallback only.** The injected toolbar client stops polling the moment the socket connects, and only restarts the `/__dev/api/mtime` poll (every 3 s) when the socket drops — reconnecting after ~2 s. In normal operation there is no polling.

The `/__dev_reload` WebSocket route is registered automatically when `TINA4_DEBUG=true`. No configuration needed. Running without the Rust CLI (e.g. Docker, `TINA4_OVERRIDE_CLIENT=true`) means no automatic reload.

## Routing

Routes are auto-discovered from `src/routes/`. Each file defines handlers with decorators.

```python
from tina4_python.core.router import get, post, put, delete, patch

@get("/api/users")
async def list_users(request, response):
    return response({"users": []})

@get("/api/users/{id:int}")
async def get_user(id, request, response):
    return response({"id": id})

@post("/api/users")
async def create_user(request, response):
    data = request.body  # Already parsed as dict for JSON
    return response({"created": True}, 201)
```

### Path parameter types
- `{id}` — string
- `{id:int}` — integer (auto-converted)
- `{price:float}` — float
- `{path:path}` — greedy, matches remaining path segments

### Auth defaults
- **GET** routes are public
- **POST/PUT/PATCH/DELETE** require `Authorization: Bearer <token>`
- Use `@noauth()` to make a write route public
- Use `@secured()` to protect a GET route
- Make sure you use formToken filter in forms when you need to POST data.

```python
from tina4_python.core.router import post, get, noauth, secured

@noauth()
@description("Public webhook")
@post("/api/webhook")
async def public_webhook(request, response):
    return response({"ok": True})

@secured()
@get("/api/admin/stats")
async def protected_get(request, response):
    return response({"secret": True})
```

**Decorator order** (outermost → innermost): `@noauth`/`@secured` → `@description`/`@tags`/`@example` → `@get`/`@post`/`@put`/`@delete`

### Request body limit per route

`TINA4_MAX_UPLOAD_SIZE` (default 10MB) caps every request body. A route can set its own cap in
bytes, lower or higher, with `@max_body_size(n)` (above or below the route decorator),
`.max_body_size(n)` on the route chain, or the `max_body_size=` route option. Keep the global value
small and raise it only on upload routes:

```python
from tina4_python.core.router import post, noauth, max_body_size

@max_body_size(150 * 1024 * 1024)
@noauth()
@post("/api/files")
async def upload(request, response):
    return response({"bytes": len(request.raw_body)})
```

A body over the route's cap gets a 413 before it is read. The limit is decided from the request
head, before the auth gate runs, so a secured route that raises its cap will take that many bytes
from a client with no token before it answers 401. Keep a raised cap on public upload routes, or
leave secured routes on the global cap.

## Request Object

```python
request.body        # Parsed request body (dict for JSON, dict for form data)
request.params      # ROUTE params ONLY (the {id} segments) — never query/body
request.query       # Query string parameters (dict) — read ?q=, ?page= here
request.headers     # HTTP headers (dict, lowercase keys)
request.files       # Uploaded files (dict, values are base64-encoded dicts)
request.url         # Request URL path
request.session     # Session object — use .get(key) and .set(key, value)
```

## Response Object

```python
return response({"data": []})              # JSON - the TYPE decides, never the contents
return response(User.find(1))              # ORM model -> JSON object
return response(User.all())                # list of models -> JSON array
return response(db.fetch("SELECT * FROM users"))  # DatabaseResult -> JSON array
return response("Not found", 404)          # str -> text/plain, always (even "<h1>...")
return response(b"\x00\xff")               # bytes -> application/octet-stream
return None                                # 204 only if the handler touched nothing
return response.html("<h1>Hello</h1>")     # HTML is explicit
return response.render("page.twig", data)  # Render Twig template (HTML)
return response.xml(service.handle())      # XML
return response.redirect("/login")         # 302 (also 301/303/307/308)
return response.file("doc.pdf", download=True)  # Stream a file (attachment)
return response.stream(generator)          # SSE/streaming response (text/event-stream)
```

One buffered builder per request (ADR-0050). Every helper - `json`, `html`, `text`, `xml`, `binary`, `render`, `redirect`, `file`, `status`, `header`, `cookie` - sets state on the same `response` and returns it; nothing reaches the socket until the handler returns, so `after_*` middleware can still change anything.

- **A string is always `text/plain`.** There is no markup sniffing: `response("<h1>Hi</h1>")` sends the markup as text. Use `response.html(...)` or `response.render(...)`.
- **JSON is strict.** `response(data)`, `response.json(data)`, `Model.to_json()` and `DatabaseResult.to_json()` share one rule: a datetime is ISO 8601 (`2026-12-08T10:00:00Z`, a fraction only when non-zero), bytes are base64, a UUID is its lower-case string, a Decimal is its exact string, an object with `to_dict()` is converted. A set, NaN/Infinity, an integer outside +/-(2**53-1), a non-string key, a cycle or an unknown object raises `ResponseSerializationError` naming the path (`$.users[2].balance`) - nothing is `str()`-ed - and the client gets the production 500.
- **Returning `None`** sends the response as the handler left it; it is 204 only when the handler changed nothing at all.
- **Status** must be 200-599 (`InvalidResponseStatus`). `header()` replaces a header case-insensitively; `add_header()` appends.
- **`file(path, status=200, content_type=None, download=False, filename=None, root=None)`** streams a regular file in 64 KiB chunks; a directory, FIFO or missing file is 404, a `..` segment is 403, and `root=` confines the path. `download=True` sends `Content-Disposition: attachment` (RFC 6266, `filename*` for non-ASCII names).
- 204, 205 and 304 never carry a body; HEAD gets the headers without one.

Add custom headers by calling `add_header` on the `response` object in your handler:
```python
response.add_header("X-Custom", "value")
```

## Sessions

TINA4_TOKEN_LIMIT is used to set the session time, default 60 minutes

### Session Backends

Set `TINA4_SESSION_BACKEND` to choose a backend:

The value is the backend NAME, not a class name, and it is normalised (trimmed and
lowercased), so " Redis " resolves. An UNRECOGNISED value raises `ValueError` at
startup, naming the bad value and the valid ones -- it used to fall back to the
file backend silently, which turned a typo into sessions quietly written to local
disk. Unset or blank still means file.

| Value | Backend | Required package |
|---------|---------|-----------------|
| `file` (default) | File system | none |
| `redis` | Redis | `redis` |
| `valkey` | Valkey | `valkey` |
| `mongodb` | MongoDB | `pymongo` |
| `database` | Your ORM DB | none |

#### MongoDB session env vars

```bash
TINA4_SESSION_BACKEND=mongodb                        # backend NAME, not a class name
TINA4_SESSION_MONGO_URI=mongodb://localhost:27017     # connection URI
TINA4_SESSION_MONGO_DB=tina4_sessions                 # default database
TINA4_SESSION_MONGO_COLLECTION=sessions   # default collection
TINA4_SESSION_SAMESITE=Lax               # SameSite attribute for session cookies (default: Lax)
```

### Authentication & Security
- Use `Auth.hash_password()` from `tina4_python.auth` to hash passwords — never use hashlib directly.
- Use `Auth.check_password(password, hash)` from `tina4_python.auth` to verify passwords.

## Templates (Twig)

Templates use Jinja2/Twig syntax and live in `src/templates/`.

### REQUIRED: Base template pattern

Every project must have a `src/templates/base.twig`. All pages extend it.

```twig
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>{% block title %}{{ APP_NAME }}{% endblock %}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link rel="stylesheet" href="/css/tina4.min.css">
    <link rel="stylesheet" href="/css/default.css">
    {% block stylesheets %}{% endblock %}
</head>
<body>
{% block nav %}{% include "partials/nav.twig" ignore missing %}{% endblock %}
{% block content %}{% endblock %}
{% block javascripts %}
<script src="/js/tina4.min.js"></script>
<script src="/js/frond.min.js"></script>
{% endblock %}
</body>
</html>
```

Extend it in every page:
```twig
{% extends "base.twig" %}
{% block title %}Dashboard — {{ APP_NAME }}{% endblock %}
{% block content %}
<div class="container mt-4">
    <h1>{{ title }}</h1>
    {% for item in items %}
        {% include "partials/item-card.twig" %}
    {% endfor %}
</div>
{% endblock %}
```

### Partials for reusable UI

Create `src/templates/partials/` for repeated components:
```twig
{# partials/item-card.twig #}
<div class="card mb-3">
    <div class="card-body">
        <h5>{{ item.name }}</h5>
        <p>{{ item.description }}</p>
        <span class="badge bg-primary">{{ item.price | money }}</span>
    </div>
</div>
```

### Custom Filters

Register in `app.py` before `run()`:

```python
from tina4_python.frond import Frond

# Formatting
Frond.add_filter("money", lambda v: f"{float(v or 0):,.2f}")
Frond.add_filter("truncate", lambda s, n=50: (s[:n] + "...") if len(s) > n else s)

# Use in templates:
# {{ price | money }}         → "1,234.56"
# {{ description | truncate(100) }}
```

### Custom Global Functions

```python
Frond.add_global("APP_NAME", "My App")
Frond.add_global("current_year", lambda: datetime.now().year)

# Use in templates:
# {{ APP_NAME }}
# {{ current_year() }}
```

### Custom Tests

```python
Frond.add_test("positive", lambda x: x > 0)

# Use in templates:
# {% if balance is positive %}...{% endif %}
```

### Built-in Twig features
- Variables: `{{ name }}`
- Loops: `{% for item in items %}...{% endfor %}`
- Conditions: `{% if condition %}...{% endif %}`
- Filters: `{{ value | upper }}`, `{{ date | datetime_format("%Y-%m-%d") }}`
- Encoding: `{{ data | json_encode }}`, `{{ text | base64encode }}`
- Labels: `{{ "user_email" | nice_label }}` → "User Email"
- Form tokens: `{{ form_token() }}` or `{{ ("Page" ~ RANDOM()) | form_token }}`
- CSP nonce: `{{ csp_nonce() }}` — the current response's Content-Security-Policy nonce
- Includes: `{% include "partials/nav.twig" %}`
- Inheritance: `{% extends "base.twig" %}` / `{% block content %}{% endblock %}`

### Inline `<style>` / `<script>` under the default CSP — use `csp_nonce()`

Tina4 serves a strict default Content-Security-Policy (`default-src 'self'`).
A browser refuses any inline `<style>` or `<script>` under that policy unless
the element carries a nonce the CSP header also names. The framework mints one
nonce per response, injects `'nonce-<X>'` into `style-src` and `script-src`, and
exposes the value as the Frond global `csp_nonce()` (and as `response.csp_nonce`
in a route). So a template that needs an inline block stamps the nonce on it:

```twig
<style nonce="{{ csp_nonce() }}">.badge{color:var(--primary)}</style>
<script nonce="{{ csp_nonce() }}">console.log("ready");</script>
```

Two rules the nonce does NOT cover, so prefer classes and `addEventListener`:
- **No `style="..."` attributes** — a nonce covers a `<style>` ELEMENT, never a
  style attribute. Move inline styles into a nonce'd `<style>` block or SCSS.
- **No inline `onclick=` / `on*=` handlers** — a nonce does not cover event
  handler attributes either. Bind them in a nonce'd `<script>` with
  `addEventListener`.

An external `<script src="...">` or `<link rel="stylesheet">` needs no nonce
(same-origin `'self'` already allows it).

### The @template() decorator

Auto-renders a dict return value through a template. **Stack `@template` BELOW the route decorator** — route decorators capture the current function when applied, so `@template` above `@get` is never reached by the router:

```python
from tina4_python.core.router import get, template

@get("/dashboard")
@template("pages/dashboard.twig")
async def dashboard(request, response):
    return {"title": "Dashboard", "stats": get_stats()}
```

## Frontend — Tina4 CSS + frond.min.js

The framework includes Tina4 CSS (~24KB, Bootstrap-compatible class names) and `frond.min.js` for AJAX calls and WebSocket reconnection. No external CDN dependencies — everything ships built-in.

### frond.min.js functions

```javascript
// Load HTML into an element
loadPage("/api/partial", "targetElementId");

// POST a form (auto-collects inputs, handles file uploads and tokens)
saveForm("formId", "/api/endpoint", "messageElementId", function(result) {
    console.log(result);
});

// Low-level request
sendRequest("/api/data", {key: "value"}, "POST", function(data, status) {
    console.log(data);
});

// GET a route and process the HTML
getRoute("/api/partial", function(html) {
    console.log(html);
});

// Post data to a URL, render response into element
postUrl("/api/save", {name: "Alice"}, "resultDiv");

// Show an alert message
showMessage("Record saved successfully!");
```

### Token handling
`frond.min.js` automatically:
- Sends `Authorization: Bearer` header with the current `formToken`
- Updates the token from the `FreshToken` response header
- Refreshes token values in forms before submission

## Api Class — External HTTP Calls

Use `Api` for all outbound HTTP requests. Never use raw `requests` directly.

```python
from tina4_python.api import Api

# Setup
api = Api("https://api.example.com", auth_header="Bearer sk-abc123")

# GET
result = api.get("/users")
if result["error"] is None:
    users = result["body"]  # Auto-parsed JSON

# POST with JSON body
result = api.post(
    "/users",
    body={"name": "Alice", "email": "alice@example.com"}
)

# With custom headers
api.add_headers({"X-Tenant": "acme-corp"})

# With basic auth instead of bearer
api = Api("https://api.example.com")
api.set_basic_auth("client_id", "client_secret")

# Disable SSL verification (dev only)
api = Api("https://self-signed.local", ignore_ssl=True)

# Opt-in automatic retry with exponential backoff (default off: max_retries=0).
# Retries a transport error or a retryable status (429/5xx); 4xx is never retried.
api = Api("https://api.example.com", max_retries=3, retry_backoff=0.5)
```

**Redirect safety:** the client follows redirects, but the `Authorization` header is **stripped on a cross-origin hop** (different scheme/host/port) — so a bearer token is never leaked to a host you didn't authenticate against. Same-origin redirects keep the header.

### Return format
Every request method (`get()`, `post()`, `put()`, `patch()`, `delete()`, `send()`) returns:
```python
{
    "http_code": 200,       # HTTP status (or None on network error)
    "body": {...},           # Auto-parsed JSON, or raw text
    "headers": {...},        # Response headers
    "error": None            # None on success, error message on failure
}
```

### When to use Api
- Calling third-party REST APIs (payment gateways, CRMs, etc.)
- Microservice-to-microservice communication
- OAuth token exchanges
- Webhook delivery

## Database

```python
from tina4_python.database import Database

db = Database("sqlite:///app.db")                                       # SQLite (relative path)
db = Database("sqlite:////absolute/path/app.db")                          # SQLite (absolute path)
db = Database("postgresql://localhost:5432/mydb", "user", "password")     # PostgreSQL
db = Database("mysql://localhost:3306/mydb", "user", "password")          # MySQL
db = Database("firebird://localhost:3050//path/to/db", "SYSDBA", "masterkey")  # Firebird
db = Database("mssql://localhost:1433/mydb", "sa", "password")            # MSSQL
db = Database()                                                           # Uses TINA4_DATABASE_URL env var
```

### MongoDB support

MongoDB uses the same SQL API as all other engines. The `SQLToMongo` module translates SQL to MongoDB queries transparently:

```python
db = Database("pymongo:localhost/27017:mydb")

# All standard operations work — SQL is translated to MongoDB internally
db.execute("CREATE TABLE users (id INTEGER)")  # creates collection
db.insert("users", {"id": 1, "name": "Alice", "email": "alice@test.com"})
result = db.fetch("SELECT * FROM users WHERE name = ?", ["Alice"])
db.execute("UPDATE users SET name = ? WHERE id = ?", ["Bob", 1])
db.execute("DELETE FROM users WHERE id = ?", [1])

# WHERE operators: =, !=, <>, >, >=, <, <=, LIKE, IN, NOT IN, IS NULL, IS NOT NULL, BETWEEN, AND, OR
# Pagination, search, fetch_one, table_exists, get_next_id all work
# RETURNING is emulated (returns affected documents)
```

**Limitations**: MongoDB is document-based — JOINs are not supported. Use embedded documents or application-level joins instead. Migrations (`CREATE TABLE`) map to collection creation (column definitions are ignored — MongoDB is schema-less).

### CRUD operations

```python
# Insert
db.insert("users", {"name": "Alice", "email": "alice@example.com"})

# Insert multiple
db.insert("users", [{"name": "Bob"}, {"name": "Eve"}])

# Update (the primary key in the data IS the filter — introspected, not assumed)
db.update("users", {"id": 1, "name": "Alice Updated"})

# Update many rows — the filter must be explicit
db.update("users", {"active": 0}, "last_login < ?", ["2025-01-01"])

# Delete (dict filter or string + params, both accepted)
db.delete("users", {"id": 1})
db.delete("users", "age < ?", [18])

# Empty a table — explicit, never accidental
db.truncate("users")

# Raw query
result = db.fetch("SELECT * FROM users WHERE age > ?", [18])
for row in result.records:
    print(row["name"])

# Single row
row = db.fetch_one("SELECT * FROM users WHERE id = ?", [1])

# Result methods
result.to_json()       # JSON string
result.to_array()      # List of dicts
result.to_paginate()   # Dict: records, total, page, per_page, total_pages, limit, offset (takes no args; ADR-0043)
result.to_csv()        # CSV string

# Transactions
db.start_transaction()
try:
    db.insert("orders", {"total": 100})
    db.commit()
except:
    db.rollback()
```

**NEVER use `db.execute("COMMIT")` or `db.execute("ROLLBACK")` or `db.execute("BEGIN")`.**
Always use the proper methods: `db.commit()`, `db.rollback()`, `db.start_transaction()`. Raw SQL transaction commands bypass the framework's connection and transaction state management, leading to unpredictable behaviour and connection leaks.

## ORM

Define models in `src/orm/` (one class per file, filename matches class name).

```python
# src/orm/User.py
from tina4_python import ORM, IntegerField, StringField

class User(ORM):
    id    = IntegerField(primary_key=True, auto_increment=True)
    name  = StringField()
    email = StringField()
```

**Binding the database:**

- **`.env` default (no call needed)** — models auto-bind to `TINA4_DATABASE_URL` when it is set, so most apps need no binding call at all.
- **`bind_database(db)`** — override the default explicitly; assigns the connection to all ORM subclasses that don't select a named one.
- **`bind_database(db, name="analytics")` + `_db = "analytics"`** — register a named/secondary connection and point a model at it. A missing named connection raises a clear error.

```python
from tina4_python.orm import bind_database
from tina4_python.database import Database

# Most apps: nothing to do — the .env default (TINA4_DATABASE_URL) is auto-bound.

# Override the default explicitly:
bind_database(Database("sqlite:///app.db"))  # Assigns DB to all ORM subclasses

# Register a NAMED connection and point a model at it:
bind_database(Database("postgres://…/analytics", "u", "p"), name="analytics")

class Visit(ORM):
    _db = "analytics"   # this model uses the analytics connection
```

### ORM operations

The constructor accepts a dict, a JSON object string, or keyword args. Passing a list/array raises a clear `TypeError` (map over the list to build many records).

```python
# Create
user = User({"name": "Alice", "email": "alice@example.com"})    # dict
user = User('{"name": "Alice", "email": "alice@example.com"}')  # JSON object string
user = User(name="Alice", email="alice@example.com")            # keyword args
user.save()

# Load — alias for select_one (class method, returns instance or None)
user = User.load("SELECT * FROM users WHERE email = ?", ["alice@example.com"])
if user:
    print(user.name)

# Find by primary key
user = User.find(1)
if user:
    print(user.name)

# Update
user.name = "Alice Wonder"
user.save()

# Delete
user.delete()

# Query (WHERE fragment -> use where(); select() takes FULL SQL, not a fragment)
result = User.where("name = ?", params=["Alice"], limit=10)

# Convert to dict
user.to_dict()

# NoSQL support: to_mongo() lives on QueryBuilder and generates MongoDB query documents from the same fluent API
User.query().where("name = ?", ["Alice"]).to_mongo()
```

### Available field types
`IntegerField`, `StringField`, `TextField`, `DateTimeField`, `NumericField`, `BlobField`, `BooleanField`, `FloatField`, `JSONField`, `ForeignKeyField`

`JSONField()` stores a `dict`/`list` as JSON. You work with a plain Python object; the ORM serializes to a JSON string on save and parses it back on load, so `model.field` is always a `dict`/`list`. Engine-aware column: `JSONB` (PostgreSQL), `JSON` (MySQL), `NVARCHAR(MAX)` (MSSQL), `TEXT` (SQLite), `BLOB SUB_TYPE TEXT` (Firebird). Use it for a JSON column inside a relational row; use DocStore for whole-document storage with Mongo-style queries.

Import from `tina4_python` or `tina4_python.orm.fields`.

### ForeignKeyField — Auto-Wired Relationships

Declaring a column with `ForeignKeyField(to=OtherModel)` auto-wires both sides of the relationship. No manual `has_many`/`belongs_to` calls are required — the ORM metaclass processes `ForeignKeyField` at class creation and injects the descriptors on both the declaring and referenced models.

```python
from tina4_python.orm import ORM, IntegerField, StringField, ForeignKeyField

class Author(ORM):
    id = IntegerField(primary_key=True, auto_increment=True)
    name = StringField()

class Post(ORM):
    id = IntegerField(primary_key=True, auto_increment=True)
    title = StringField()
    author_id = ForeignKeyField(to=Author, related_name="posts")

# Auto-wired:
post = Post.find_by_id(1)
print(post.author.name)       # belongs_to
for p in Author.find_by_id(1).posts:
    print(p.title)             # has_many
```

The has-many name on the referenced model defaults to the declaring class name lowercased + `s`. Override with `related_name="..."`.

**Index by default, constraint opt-in (ADR-0122).** When `create_table()` or a migration from
`tina4 generate model` builds the table, every `ForeignKeyField` column gets an index named
`idx_<table>_<column>` on every engine; `index=False` leaves it out. No `REFERENCES` / `ON DELETE`
is written unless the field opts in:

```python
class Comment(ORM):
    id = IntegerField(primary_key=True, auto_increment=True)
    post_id = ForeignKeyField(to=Post, constraint=True, on_delete="cascade")
```

`on_delete` is `"cascade"`, `"set null"`, `"restrict"` or `"no action"` (default), and is only
accepted with `constraint=True`. The constraint is emitted on PostgreSQL, MySQL, MSSQL and SQLite;
Firebird raises `ForeignKeyNotSupportedError`. Create the referenced table first, or
`create_table()` returns `False` naming it. The generator form is
`--fields "post_id:fk:Post"` (index only) or `"post_id:fk:Post:cascade"` (index + constraint).
Existing tables are not changed: add `CREATE INDEX idx_<table>_<column> ON <table> (<column>);`
in a migration.

## Migrations

**CRITICAL:** All database schema changes must go through migrations (see [Principle 9](#9-always-use-migrations-for-database-changes)). Never create or alter tables outside of migration files.

```bash
uv run tina4python migrate:create "create users table"   # Creates migrations/000001_create_users_table.sql
uv run tina4python migrate                                 # Runs all pending migrations
```

Or run on startup:
```python
from tina4_python.migration import migrate
migrate(db)
```

When adding a new ORM model, always create a matching migration:
```bash
# 1. Create the ORM model in src/orm/Product.py
# 2. Create the migration
uv run tina4python migrate:create "create products table"
# 3. Write the DDL in the generated .sql file
# 4. Run the migration
uv run tina4python migrate
```

### How migrations work internally

- SQL files live in `migrations/` folder, named `NNNNNN_description.sql` (6-digit sequence)
- Files are executed in **numeric-prefix order** (`9_` before `10_`) and split on the `;` delimiter. A file without a numeric/timestamp prefix logs a warning — its order is undefined
- State is tracked in the `tina4_migration` table (auto-created per engine, canonical columns `id, migration_name VARCHAR(500) NOT NULL UNIQUE, description VARCHAR(500), batch INTEGER NOT NULL DEFAULT 1, executed_at VARCHAR(50) NOT NULL, passed INTEGER NOT NULL DEFAULT 1` — identical across all four frameworks). A migration is **applied** when a row exists for it with `passed = 1` (the applied-read is `WHERE passed = 1`). `migrate()` writes **only `passed = 1` rows**: on a failure the file's transaction is rolled back and **no row is written** for it (it is NOT recorded as `passed=0`), and `migrate()` raises. The public `record_migration(name, batch, passed=...)` API can write a `passed=0` row; any `passed=0` row (including one carried over from a v2 table) is treated as **not applied**, so it is reported pending. A leftover `passed=0` row (a prior failure or a v2 carry-over) **re-applies cleanly**: on the next `migrate()` the success path deletes any existing row for that `migration_name` before writing the fresh `passed=1` row, so the migration runs again instead of colliding on the unique `migration_name` — the bookkeeping table holds at most one row per migration with its latest state. The v2->v3 upgrade logs a warning naming any `passed=0` rows so you know which ones will re-run.
- **Each migration FILE is wrapped in its own transaction**: on a failure the file rolls back and `migrate()` **raises** (it does not write `passed=0`, delete anything, or `sys.exit`). Already-applied files stay applied — fix the bad file and re-run. The explicit `tina4 migrate` CLI surfaces the raise as a non-zero exit; startup auto-migration logs it and the service still boots (see TINA4_AUTO_MIGRATE above).
- **Atomicity caveat:** per-file transactions are truly atomic on engines with **transactional DDL (PostgreSQL, and SQLite)**. SQLite's DDL is transactional too (autocommit is off inside `start_transaction()`), so a multi-statement migration that fails midway on SQLite rolls back cleanly, including any `CREATE TABLE` that already ran in the same file — proven by `tests/test_migration.py::TestMigratePositive::test_partial_failure_rolls_back`. MySQL and Firebird **auto-commit DDL**, so the same failure on those two engines leaves earlier statements applied — keep one logical change per file there. CREATE TABLE / ALTER-ADD are made idempotent on Firebird/MSSQL (existence-checked) so a re-run doesn't error.

### Engine-specific DDL patterns

Each database engine has different syntax for auto-increment primary keys, column types, and DDL features. **Always use the correct syntax for your target engine:**

```sql
-- SQLite
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT,
    age INTEGER,
    active INTEGER DEFAULT 1
);

-- PostgreSQL
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    email VARCHAR(200),
    age INTEGER,
    active INTEGER DEFAULT 1
);

-- MySQL / MariaDB
CREATE TABLE IF NOT EXISTS users (
    id INTEGER NOT NULL AUTO_INCREMENT,
    name VARCHAR(200) NOT NULL,
    email VARCHAR(200),
    age INTEGER,
    active INTEGER DEFAULT 1,
    PRIMARY KEY(id)
);

-- MSSQL (no IF NOT EXISTS — use table_exists check or handle errors)
CREATE TABLE users (
    id INTEGER IDENTITY(1,1) NOT NULL,
    name VARCHAR(200) NOT NULL,
    email VARCHAR(200),
    age INTEGER,
    active INTEGER DEFAULT 1,
    PRIMARY KEY(id)
);

-- Firebird (no IF NOT EXISTS, no AUTOINCREMENT — use generators/sequences for auto-IDs)
CREATE TABLE users (
    id INTEGER NOT NULL,
    name VARCHAR(200) NOT NULL,
    email VARCHAR(200),
    age INTEGER,
    active INTEGER DEFAULT 1,
    PRIMARY KEY(id)
);
```

### Firebird idempotency

Firebird does **not** support `IF NOT EXISTS` for `ALTER TABLE ... ADD` statements. The framework handles this automatically — when running on Firebird, it checks `RDB$RELATION_FIELDS` before executing `ALTER TABLE ... ADD <column>` and skips if the column already exists. No special handling is needed in your migration SQL files.

### Common migration mistakes to avoid

1. **Don't use the wrong auto-increment syntax** — `AUTOINCREMENT` (SQLite), `SERIAL` (PostgreSQL), `AUTO_INCREMENT` (MySQL), `IDENTITY(1,1)` (MSSQL) are all different and not interchangeable
2. **Don't put `BEGIN`/`COMMIT`/`ROLLBACK` in migration SQL** — the framework handles transactions automatically
3. **Don't use `IF NOT EXISTS` on Firebird or MSSQL** — they don't support it (Firebird ALTER TABLE ADD is handled automatically; for CREATE TABLE, check `table_exists()` or handle the error)
4. **Don't modify a migration file that has already run** — create a new migration instead
5. **Don't mix unrelated schema changes** — one logical change per migration file
6. **Don't use `TEXT` on Firebird** — use `VARCHAR(n)` or `BLOB SUB_TYPE TEXT` instead
7. **Don't use `REAL`/`FLOAT` on Firebird** — use `DOUBLE PRECISION` instead
8. **Don't forget to handle `DEFAULT` clause differences** — MSSQL puts `DEFAULT` after `NOT NULL`, Firebird puts it before
9. **Don't create ORM models without a corresponding migration** — the schema must exist before the ORM can use it
10. **Don't use database-specific functions** (e.g. `NOW()`, `GETDATE()`, `CURRENT_TIMESTAMP`) without checking engine compatibility

## Middleware

Middleware methods are classified by name prefix:
- `before_*` — runs before the route handler (auth checks, validation)
- `after_*` — runs after the route handler (logging, header injection)
- Other names — run as general middleware

```python
from tina4_python.core.router import get, post, middleware

class AuthMiddleware:
    @staticmethod
    def before_auth(request, response):
        """Block unauthenticated requests."""
        if "authorization" not in request.headers:
            return response("Unauthorized", 401)   # a Response answers and stops
        return None                                # nothing continues

    @staticmethod
    def after_headers(request, response):
        """Add custom headers to every response."""
        response.add_header("X-Powered-By", "Tina4")
        return None   # change in place and return nothing, or return a Response to replace it

@middleware(AuthMiddleware)
@get("/api/protected")
async def protected(request, response):
    return response({"secret": True})
```

### Middleware lifecycle

```
Request → before_* methods → any-methods → Route Handler → any-methods → after_* methods → Response
```

What a hook returns decides what happens next (ADR-0045):

- `before_*`: a Response answers and stops; `False` refuses with a 403; nothing continues.
  A response left at 400 or more also stops the chain. Anything else is a logged 500.
- `after_*`: a Response replaces the response; nothing keeps it, and so does the
  `(request, response)` pair, with one logged warning per hook. Anything else (`False`)
  is a logged 500. Every after hook always runs.

A middleware class without a `before_*` or `after_*` hook stops the boot with
`MiddlewareConfigError` (ADR-0123): it would never run. `before` alone is not a hook name.

### Reuse middleware across routes

Define middleware classes in `src/app/middleware.py` and import where needed:
```python
# src/app/middleware.py
class AdminOnly:
    @staticmethod
    def before_check_admin(request, response):
        if request.headers.get("x-role") != "admin":
            return response("Forbidden", 403)
        return None

# src/routes/admin.py
from src.app.middleware import AdminOnly

@middleware(AdminOnly)
@get("/admin/dashboard")
async def admin_dashboard(request, response):
    return response.render("admin/dashboard.twig")
```

## Queues — Background Processing

**Rule: Any operation that takes more than ~1 second must use a queue.**

Supports: file (default, zero-config), RabbitMQ, Kafka, MongoDB.

### Producing — enqueue work from a route

```python
from tina4_python.queue import Queue

@post("/api/reports/generate")
async def request_report(request, response):
    queue = Queue(topic="reports")
    queue.push({
        "user_id": request.body["user_id"],
        "report_type": "monthly",
    })
    return response({"status": "queued"})
```

### Consuming — process work in a background worker

```python
# worker.py (run separately: python worker.py)
from tina4_python.queue import Queue
from tina4_python.database import Database

db = Database("sqlite:///app.db")
queue = Queue(topic="reports")

for job in queue.consume("reports"):
    data = job.data
    report = generate_report(data["user_id"], data["report_type"])
    send_email(data["user_id"], report)
    job.complete()
```

### Poll once for available jobs

```python
queue = Queue(topic="logs")
for job in queue.consume():
    process(job.data)
    job.complete()
```

### Queue management

```python
queue = Queue(topic="tasks", max_retries=3)

# Reservation / visibility timeout (seconds): a popped job is reserved this long;
# if the consumer dies before complete()/fail() the next pop() reclaims it
# (at-least-once delivery). Default 300; env TINA4_QUEUE_VISIBILITY_TIMEOUT; <= 0 disables.
queue = Queue(topic="tasks", visibility_timeout=300)

# Check queue size
queue.size()                    # pending jobs
queue.size("reserved")          # currently reserved (in-flight) jobs

# Retry failed jobs (under max_retries limit)
queue.retry_failed()

# Get dead letters (exceeded max_retries)
dead = queue.dead_letters()

# Purge completed jobs
queue.purge("completed")
```

**At-least-once delivery (file + MongoDB backends).** A popped job is held as a
reservation for `visibility_timeout` seconds. If the consumer crashes, OOMs, or
is evicted before calling `job.complete()` / `job.fail()`, the next `pop()`
reclaims the abandoned reservation: it increments `attempts` and re-enqueues the
job, or dead-letters it once it has hit `max_retries`. A dead consumer therefore
never strands a job. RabbitMQ and Kafka delegate redelivery to the broker (the
framework timeout does not apply there).

### When to use queues
- Sending emails or SMS
- Generating PDFs/reports
- Calling slow external APIs
- Processing uploaded files (image resize, CSV import)
- Any operation the user should not wait for

## WSDL / SOAP Services

Tina4 includes zero-config SOAP 1.1 support with automatic WSDL generation.

**Security:** SOAP requests containing a `<!DOCTYPE>` (DTD) are rejected with a `Client` fault before parsing — SOAP 1.1 forbids DTDs, and this closes the XML entity-expansion (billion-laughs) and external-entity (XXE) attack surface. An operation that raises returns a `Server` fault whose `<faultstring>` is the real cause **only** in debug mode (`TINA4_DEBUG`); in production it is a generic "Internal server error" and the real cause is written to the log — so a resolver exception never leaks internal state to a SOAP client.

```python
from typing import List, Optional
from tina4_python.wsdl import WSDL, wsdl_operation
from tina4_python.core.router import get, post

class Calculator(WSDL):
    @wsdl_operation({"Result": int})
    def Add(self, a: int, b: int):
        return {"Result": a + b}

    @wsdl_operation({"Total": int, "Average": float, "Error": Optional[str]})
    def SumList(self, Numbers: List[int]):
        if not Numbers:
            return {"Total": 0, "Average": 0.0, "Error": "Empty list"}
        return {"Total": sum(Numbers), "Average": sum(Numbers) / len(Numbers), "Error": None}

@get("/calculator")
@post("/calculator")
async def calculator_endpoint(request, response):
    service = Calculator(request)
    return response.xml(service.handle())
```

- `GET /calculator?wsdl` returns the WSDL definition
- `POST /calculator` with SOAP XML invokes operations
- Type annotations on method parameters control auto-conversion
- `@wsdl_operation()` declares the response schema for WSDL generation
- Supports `List[T]`, `Optional[T]`, and primitives (`str`, `int`, `float`, `bool`)

### Lifecycle hooks

```python
class SecureService(WSDL):
    def on_request(self, request):
        """Validate or log before method invocation."""
        pass

    def on_result(self, result):
        """Transform or audit after method returns."""
        return result
```

## GraphQL

Tina4 includes a zero-dependency GraphQL engine with a recursive-descent parser, schema builder, query executor, and ORM auto-generation.

```python
from tina4_python.graphql import GraphQL

# Auto-generate from ORM
gql = GraphQL()
gql.schema.from_orm(User)
gql.schema.from_orm(Product)
gql.register_route()            # serve it: POST /graphql
```

`from_orm()` creates: type, single query (`user(id: ID)`), list query (`users(limit, offset)`), create/update/delete mutations.

### Serving it over HTTP

`gql.register_route(path=None)` registers the built-in route, the same one tina4-php's `register()`
and tina4-ruby's `register_route` serve. Use it instead of writing your own `@post` route.

- **Path:** the argument, else `TINA4_GRAPHQL_ENDPOINT`, else `/graphql` (a missing leading `/` is added).
- **Public:** no bearer token needed. A resolver that needs a user reads `ctx["request"]`. The call
  returns the `RouteRef`, so `gql.register_route().secure()` requires a token instead.
- **JSON only:** the media type (before any `;`, trimmed, any case) must be exactly `application/json`.
  Anything else gets 415 with `{"data": null, "errors": [{"message": "GraphQL requires a Content-Type of application/json"}]}`.
- **CSRF still applies:** with `TINA4_CSRF=true` a browser POST needs a form token or a bearer token.
- **Envelope:** `{"query", "variables"}` in; `{"data": ..., "errors": [...]}` out, as `execute` returns it.
  Malformed JSON gets `Invalid JSON in request body`.
- POST only: there is no GET handler and no GraphiQL page.

### Manual schema

```python
gql.schema.add_type("Widget", {"id": "ID", "name": "String", "price": "Float"})
gql.schema.add_query(
    "widget",
    args={"id": "ID"},
    return_type="Widget",
    resolver=lambda root, args, ctx: {"id": args["id"], "name": "Cog", "price": 5.0},
)
gql.schema.add_mutation(
    "deleteWidget",
    args={"id": "ID!"},
    return_type="Boolean",
    resolver=lambda root, args, ctx: True,
)
```

### Programmatic usage (no HTTP)

```python
result = gql.execute('{ users(limit: 3) { id name } }', variables={}, context={})
# {"data": {"users": [...]}}
```

Supports: queries, mutations, variables, fragments, aliases, `@skip`/`@include` directives, nested selections, list types, inline fragments. Resolver exceptions are captured as GraphQL errors — the message is the real cause only in debug mode (`TINA4_DEBUG`); in production it is a generic "Internal server error" (the real cause is logged) so a resolver exception never leaks internal state. **Depth guard:** selection-set nesting is bounded by `TINA4_GRAPHQL_MAX_DEPTH` (default `50`; set `<= 0` to disable). An over-deep query or a circular fragment fails with a `"Query exceeds maximum depth of N"` error instead of overflowing the stack. **Selections are validated** before any resolver runs (GraphQL spec 5.3.1, 5.3.3): a field its declared type does not declare fails with `Cannot query field "x" on type "T".`, and an object-typed field with no selection set fails with `Field "x" of type "T" must have a selection of subfields.`, so a resolver returning whole rows never sends a column the type leaves out. A resolver may return `db.fetch(...)`; its rows are projected like a list.

| ORM Field | GraphQL Type |
|-----------|-------------|
| IntegerField | Int |
| NumericField | Float |
| StringField/TextField | String |
| DateTimeField | String |
| Primary key | ID |

## Internationalization (i18n)

Tina4 v3 supports translations via JSON files in `src/locales/`.

Set the language in `.env`:
```bash
TINA4_LOCALE=en             # Default locale
TINA4_LOCALE_DIR=src/locales  # Directory for translation files
```

### Using I18n

```python
from tina4_python.i18n import I18n

i18n = I18n(locale_dir="src/locales", default_locale="en")
_ = i18n.t

_("greeting")                    # "Hello" (from src/locales/en.json)
i18n.locale = "fr"
_("greeting")                    # "Bonjour" (from src/locales/fr.json)

# Interpolation with {placeholder} format
_("welcome", name="Alice")      # "Welcome, Alice!"

# Nested keys (dot notation)
_("errors.not_found")            # "Page not found"
```

### Locale file format

```json
// src/locales/en.json
{
  "greeting": "Hello",
  "welcome": "Welcome, {name}!",
  "errors": {
    "not_found": "Page not found"
  }
}
```

### Fallback behaviour

If a key is missing in the current locale, it falls back to the default locale. If missing there too, the key itself is returned — no crash.

### Available locales

```python
i18n.available_locales()  # ["en", "fr", "de"]  (based on .json files in locale_dir)
```

## HTML Element Builder

Build HTML programmatically without string concatenation:

```python
from tina4_python.HtmlElement import HTMLElement, add_html_helpers

# Direct usage
el = HTMLElement("div", {"class": "card"}, ["Hello"])
print(el)  # <div class="card">Hello</div>

# Builder pattern
el = HTMLElement("div")(HTMLElement("p")("Text"))

# Helper functions — injects _div(), _p(), _a(), _span(), etc.
add_html_helpers(globals())
html = _div({"class": "card"}, _p("Hello"))
```

Supports all HTML tags, void tags (`<br>`, `<img>`, `<input>`, etc.), and auto-escaping.

## Inline Testing

Tina4 includes a decorator-based test framework for inline test cases:

```python
from tina4_python.Testing import tests, expect_equal, expect_raises

@tests(
    expect_equal((5, 3), 8),
    expect_raises(ValueError, (None,))
)
def add(a, b=None):
    if b is None:
        raise ValueError("b required")
    return a + b
```

Run all decorated tests:
```bash
uv run tina4python test                     # Discovers @tests in src/**/*.py, real exit code
```

Or programmatically:
```python
from tina4_python.Testing import run_all
run_all(quiet=False, failfast=False)
```

## Events — Decoupled Communication

Zero-dependency observer pattern for event-driven architecture. Fire events anywhere, handle them elsewhere.

```python
from tina4_python.core.events import on, emit, once, off, emit_async, clear, listeners, events

# Register a listener (decorator)
@on("user.created")
def send_welcome_email(user):
    print(f"Welcome {user['name']}!")

# Register with priority (higher = runs first)
@on("user.created", priority=10)
def log_signup(user):
    print(f"New signup: {user['email']}")

# Register directly (not as decorator)
on("order.placed", my_handler)

# One-shot listener — auto-removes after first fire
@once("app.ready")
def on_ready():
    print("App started!")

# Fire an event synchronously
results = emit("user.created", {"name": "Alice", "email": "alice@example.com"})

# Fire with async listener support
await emit_async("order.placed", order_data)

# Remove a specific listener
off("user.created", send_welcome_email)

# Remove all listeners for an event
off("user.created")

# Introspection
listeners("user.created")   # list of listener functions (priority-ordered)
events()                     # list of all registered event names
clear()                      # remove all listeners for all events
```

## AI Integration — Assistant Detection & Context

Detect AI coding tools in a project and install Tina4-aware context files so any assistant understands the framework.

```python
from tina4_python.ai import detect_ai, detect_ai_names, install_context, install_selected, status_report

# Detect which AI tools are present
tools = detect_ai(".")
# [{"name": "claude-code", "description": "Claude Code (Anthropic CLI)", "installed": True}, ...]

# Just the names of detected tools
names = detect_ai_names(".")   # ["claude-code", "cursor"]

# Install context for ALL known AI tools (tools=None default)
created = install_context(".")
# ["CLAUDE.md", ".cursorules"]

# Install context for specific tools only
created = install_context(".", tools=["claude-code", "cursor"])

# Or select by CSV/"all" string
created = install_selected(".", "all")

# Human-readable status report
print(status_report("."))
```

Supported tools: Claude Code, Cursor, GitHub Copilot, Windsurf, Aider, Cline, OpenAI Codex CLI.

## Response Cache — In-Memory GET Caching

LRU in-memory cache middleware for GET responses. Thread-safe with automatic TTL expiry.

```python
from tina4_python.cache import ResponseCache, cache_stats, clear_cache
from tina4_python.core.router import get, middleware, cached

# Apply as middleware on a route
@middleware(ResponseCache)
@get("/api/products")
async def products(request, response):
    return response(expensive_query())

# Per-route cache with its own TTL: no middleware needed, above or below @get.
# Router.get(path, handler).cache() / .cache(120) does the same.
@cached(max_age=120)
@get("/api/slow")
async def slow(request, response):
    return response(very_slow_query())

# Custom cache instance with options
cache = ResponseCache(ttl=300, max_entries=500, status_codes=[200, 201])

# Stats and management
stats = cache_stats()          # {"hits": 42, "misses": 10, "size": 35}
clear_cache()                  # flush all entries and reset stats
```

### Environment variables

```bash
TINA4_CACHE_BACKEND=memory      # memory (default) | file | redis | valkey | memcached | mongodb | database
TINA4_CACHE_URL=                # connection for redis/valkey/memcached/mongodb, OR a SQL URL for database (falls back to TINA4_DATABASE_URL)
TINA4_CACHE_USERNAME=           # credentials (mirrors TINA4_DATABASE_USERNAME); may also be embedded in TINA4_CACHE_URL
TINA4_CACHE_PASSWORD=           # e.g. redis://user:pass@host, redis://:pass@host, mongodb://user:pass@host. memcached is unauthenticated
TINA4_CACHE_TTL=60              # Default TTL in seconds (default: 60)
TINA4_CACHE_MAX_ENTRIES=1000    # Max cached entries (default: 1000)
TINA4_CACHE_DIR=data/cache      # Directory for the file backend (default: data/cache)
```

The response/KV cache supports seven backends, selected by `TINA4_CACHE_BACKEND`. **Graceful fallback**: if a configured backend's driver is missing or the service/credentials are unreachable or wrong, the cache logs a warning and falls back to the **file** backend — a real persistent cache, never a silent no-op. Once running, a Redis/Valkey operation (get, set, delete, clear, stats) that meets a backend error stays fail-open and logs `Cache <op> failed; serving fail-open (backend error swallowed)`, at most once per operation per 60 seconds, the next line counting the ones held back (ADR-0024).

## DI Container — Dependency Injection

Lightweight, thread-safe dependency injection container with transient and singleton registrations.

```python
from tina4_python.container import Container

container = Container()

# Transient — new instance on every get()
container.register("mailer", lambda: MailService())

# Singleton — created once, memoised
container.singleton("db", lambda: Database("sqlite:///app.db"))

# Resolve
mailer = container.get("mailer")   # new MailService() each time
db     = container.get("db")       # same Database instance every time

# Check registration
container.has("mailer")            # True
container.has("redis")             # False

# Clear all registrations
container.reset()

# Raises KeyError if not registered
container.get("unknown")           # KeyError: service not registered: unknown
```

## Error Overlay — Debug Error Pages

Rich, syntax-highlighted HTML error overlay for development mode. Shows stack traces with source code context, request details, and environment info.

```python
from tina4_python.debug.error_overlay import render_error_overlay, is_debug_mode

# Dev only — the caller gates the overlay on is_debug_mode()
if is_debug_mode():    # True when TINA4_DEBUG is true
    html = render_error_overlay(exception, request)
```

The error overlay is dev-only (gated on `is_debug_mode()`/`TINA4_DEBUG`). The production 500 is NOT rendered here — the server dispatch renders `errors/500.twig` with an empty `error_message` (CWE-209), so the exception detail stays in the server log only. Sensitive request fields (Authorization / Cookie / Set-Cookie headers and password-like body/param keys) are redacted even in the overlay, the frame count is capped, and the caller guards the render.

## HtmlElement — Programmatic HTML Builder

Build HTML in Python without string concatenation. Supports all standard tags, void elements, attribute escaping, and a builder pattern.

```python
from tina4_python.HtmlElement import HTMLElement, add_html_helpers

# Direct construction
el = HTMLElement("div", {"class": "card"}, ["Hello"])
str(el)   # <div class="card">Hello</div>

# Builder pattern — call an element to add children
el = HTMLElement("div")(HTMLElement("p")("Text"))

# Nested elements
card = HTMLElement("div", {"class": "card"})(
    HTMLElement("h3")("Title"),
    HTMLElement("p")("Body text"),
)

# Helper functions — injects _div(), _p(), _a(), _span(), etc. into scope
add_html_helpers(globals())
html = _div({"class": "card"}, _p("Hello"), _a({"href": "/"}, "Home"))

# Void tags auto-close correctly
HTMLElement("br")          # <br>
HTMLElement("img", {"src": "/logo.png"})  # <img src="/logo.png">
```

## Inline Testing — Decorator-Based Tests

Attach test assertions directly to functions with the `@tests` decorator. Tests are registered globally and run via CLI or programmatically.

```python
from tina4_python.Testing import tests, expect_equal, expect_raises, expect_true, expect_false, run_all

@tests(
    expect_equal((5, 3), 8),           # add(5, 3) == 8
    expect_equal((0, 0), 0),           # add(0, 0) == 0
    expect_raises(ValueError, (None,)), # add(None) raises ValueError
    expect_true((1, 1)),               # add(1, 1) is truthy
    expect_false((0, 0)),              # add(0, 0) is falsy
)
def add(a, b=None):
    if b is None:
        raise ValueError("b required")
    return a + b
```

### Running tests

```bash
uv run tina4python test                  # Discovers @tests in src/**/*.py
```

```python
# Programmatic execution
results = run_all(quiet=False, failfast=False)
# {"passed": 5, "failed": 0, "errors": 0, "details": [...]}
```

## Swagger / OpenAPI

Routes with decorators appear at `/swagger`:

```python
from tina4_python.swagger import description, tags, example, example_response

@post("/api/users")
@description("Create a new user")
@tags(["users"])
@example({"name": "Alice", "email": "alice@example.com"})
@example_response({"id": 1, "name": "Alice"})
async def create_user(request, response):
    return response(User(request.body).save())
```

## Environment Variables

Key `.env` settings:

```bash
# Authentication
TINA4_SECRET=your-jwt-secret      # JWT signing. In DEV (TINA4_DEBUG truthy, not CI/prod) a blank value auto-generates a per-machine secret saved to gitignored .env.local; in CI/prod a blank value warns actionably (set it with `openssl rand -hex 32`)
TINA4_API_KEY=your-api-key        # Static bearer token for API auth: opens a secured route with no user attached, so role/permission guards refuse it
TINA4_TOKEN_EXPIRES_IN=60         # Token lifetime in minutes (default: 60; TINA4_TOKEN_LIMIT is the older name). Not a positive whole number -> 60

# Database
TINA4_DATABASE_URL=sqlite:///app.db     # Connection URL (driver://host:port/database)
TINA4_DATABASE_USERNAME=                 # DB username (for PostgreSQL, MySQL, etc.)
TINA4_DATABASE_PASSWORD=                 # DB password
TINA4_DATABASE_CONNECT_TIMEOUT=10        # Seconds a database connect may block (default 10). Set <= 0 to wait
                                         # indefinitely (the old behaviour); a non-numeric value warns and uses 10.
                                         # On expiry the error names the host, port, elapsed seconds and this variable.
                                         # Applies to postgres/mysql/mssql/odbc/firebird, and to mongodb's deferred
                                         # connect. SQLite is exempt: it opens a local file, there is no peer to hang on

# Framework
TINA4_DEBUG=true                  # Enable dev mode (toolbar, live reload, error overlay)
TINA4_LOG_LEVEL=INFO              # Log verbosity: ALL, DEBUG, INFO, WARNING, ERROR, CRITICAL (default: INFO)
TINA4_LOCALE=en                   # Language for framework messages (en, fr, af, zh, ja, es)
TINA4_DEFAULT_WEBSERVER=FALSE     # TRUE pins Tina4's built-in asyncio webserver even when a production ASGI server (uvicorn/hypercorn/granian) is installed. Unset/FALSE: a production server is used when one is importable and TINA4_DEBUG is off
TINA4_SHUTDOWN_TIMEOUT=30         # Total shutdown budget in seconds on SIGTERM/SIGINT (default 30, ADR-0047): requests drain for timeout - min(5, timeout/4), then on_shutdown hooks (LIFO, database still open) and resource close get the reserve. uvicorn gets ceil(drain) as timeout_graceful_shutdown, hypercorn the drain as graceful_timeout; granian has no drain deadline, so it is not honoured there (logged at startup). 0, a negative or a malformed value stops the boot naming the variable
TINA4_OVERRIDE_CLIENT=false       # Set to true to allow running without tina4 CLI (e.g. Docker)
HOST_NAME=localhost:7145

# Sessions
TINA4_SESSION_BACKEND=file                # file, redis, valkey, mongodb, memcached, database (an unknown value RAISES; unset/blank = file)
TINA4_SESSION_SAMESITE=Lax               # SameSite attribute for session cookies (default: Lax)

# Swagger/OpenAPI
TINA4_SWAGGER_ENABLED=            # on/off for /swagger UI + /swagger/openapi.json. Explicit true/false wins; unset falls back to TINA4_DEBUG. Set false to DISABLE swagger in any environment; true to expose it in production
TINA4_SWAGGER_TITLE=Tina4 API     # API title (default: "Tina4 API")
TINA4_SWAGGER_VERSION=1.0.0       # API version
TINA4_SWAGGER_DESCRIPTION=        # API description
TINA4_SWAGGER_CONTACT_TEAM=       # Contact name (legacy SWAGGER_CONTACT_TEAM still read as fallback)
TINA4_SWAGGER_CONTACT_URL=        # Contact URL  (legacy SWAGGER_CONTACT_URL  still read as fallback)
TINA4_SWAGGER_CONTACT_EMAIL=      # Contact email
TINA4_SWAGGER_LICENSE=            # SPDX license name (e.g. MIT) for info.license
TINA4_SWAGGER_SERVERS=            # comma-separated server URLs for the OpenAPI servers[] block; falls back to SWAGGER_DEV_URL
TINA4_SWAGGER_UI_CDN=             # base URL for the Swagger UI assets (default jsdelivr); point at a self-hosted mirror for air-gapped use
SWAGGER_DEV_URL=http://localhost:7145  # single dev-server URL (used when TINA4_SWAGGER_SERVERS is unset)
TINA4_SWAGGER_OPENAPI=3.0.3       # OpenAPI version: 3.0.3 (default) or 3.1 (-> emits 3.1.0)
TINA4_SWAGGER_BEARER_FORMAT=JWT   # bearerFormat on the built-in bearerAuth scheme (e.g. opaque for sk_live_ keys)
TINA4_SWAGGER_API_KEY_NAME=       # if set, emit an apiKeyAuth scheme with this header/query name (e.g. X-Api-Key)
TINA4_SWAGGER_API_KEY_IN=header   # where the apiKey lives: header (default) | query | cookie
TINA4_SWAGGER_DEFAULT_SCHEME=bearerAuth  # scheme secured routes use when no @security is set
TINA4_SWAGGER_INCLUDE=            # comma-separated path prefixes to include (allow-list; only these documented)
TINA4_SWAGGER_EXCLUDE=            # comma-separated path prefixes to drop (/swagger + /__dev are always excluded)
```

**Per-route security + reusable schemas (v3.13.42).** Configure named security
schemes (configurable `bearerFormat`, an optional `apiKey` scheme, or register
arbitrary schemes incl. `oauth2` with scopes via `Swagger.add_security_scheme(name, def)`),
then declare them per route with `@security`:

```python
from tina4_python.swagger import security, request_schema, response_schema, Swagger

@security("oauth2", scopes=["read:users"])   # scopes kept only for oauth2/openIdConnect
@get("/api/v1/users")
async def list_users(request, response): ...

@security("public")                          # explicitly public (overrides write-secure-by-default)
@post("/api/v1/webhook")
async def webhook(request, response): ...

# Reusable component schemas referenced by $ref (beyond ORM-model auto-schemas):
Swagger.add_schema("CreateUser", {"type": "object", "properties": {"email": {"type": "string"}}})
@request_schema("CreateUser")
@response_schema("User", status=200)
@post("/api/v1/users")
async def create_user(request, response): ...
```

The spec is OpenAPI 3.0.3. ORM models registered via AutoCrud become reusable
`components.schemas` referenced by `$ref`, and secured routes emit a `bearerAuth`
security requirement. Set `TINA4_SWAGGER_ENABLED=false` to turn the endpoints off
anywhere (the production on/off switch, wired for real in 3.13.40).

### Debug levels
- `ALL` / `DEBUG` — most verbose; every level on the console
- `INFO` — standard logging (default)
- `WARNING` — warnings, errors, and critical
- `ERROR` — errors and critical
- `CRITICAL` — critical only (highest severity; `Log.critical()` always logs)

## CORS

Built-in, and it DENIES by default (ADR-0018). Set `TINA4_CORS_ORIGINS` to the specific origins you want to allow (comma-separated, e.g. `https://app.example.com`). With it unset no `Access-Control-Allow-Origin` is sent and the browser blocks the cross-origin request. A same-origin request (its `Origin` equals the request's own scheme://host[:port], default ports 80/443 ignored) needs no CORS headers and is never warned about; a disallowed cross-origin request logs one warning naming that origin to add. The six `TINA4_CORS_*` settings are read once at startup, after `.env`, and validated (ADR-0048): `TINA4_CORS_ORIGINS=*` with `TINA4_CORS_CREDENTIALS=true` (the Fetch Standard forbids the pair) or any value that cannot work stops startup with `CorsConfigError` naming the setting. An allowed response carries `Access-Control-Expose-Headers` (`TINA4_CORS_EXPOSE_HEADERS`, default `X-Request-ID`). OPTIONS pre-flight is handled automatically.

## SCSS Workflow

Place `.scss` files in `src/scss/`. They auto-compile to `src/public/css/` on save (when DevReload is active).

```
src/scss/default.scss  →  src/public/css/default.css
src/scss/admin.scss    →  src/public/css/admin.css
```

Link in your base template:
```twig
<link rel="stylesheet" href="/css/default.css">
```

Changes to SCSS files trigger CSS-only hot-reload (no full page refresh).

## CLI Snippets & Scaffolding

The `tina4python` CLI generates boilerplate so you don't write it from scratch.

### Project scaffolding

```bash
uv run tina4python init my-project    # Creates app.py, pyproject.toml, Dockerfile, CLAUDE.md
uv run tina4python start              # Start server on default port 7145
uv run tina4python start 8080         # Start on custom port
```

### CRUD Generator

Generate a complete REST CRUD interface (list, get, create, update, delete) for any ORM model.
Flag the model with `auto_crud = True` and the routes register themselves at import time:

```python
from tina4_python.orm import ORM, IntegerField, StringField

class User(ORM):
    auto_crud = True                       # auto-registers CRUD routes for this model
    id    = IntegerField(primary_key=True, auto_increment=True)
    name  = StringField()
    email = StringField()
```

Or register models explicitly (or discover a whole directory):

```python
from tina4_python.crud import AutoCrud
from src.orm.user import User

AutoCrud.register(User)                    # routes under /api/user
AutoCrud.register(User, prefix="/api/v2")  # or a custom prefix
AutoCrud.discover("src/orm", prefix="/api")  # every ORM model in a directory
```

This auto-generates per model:
- `GET /api/{table}` — paginated list (returns the `to_paginate()` envelope)
- `GET /api/{table}/{id}` — one record by primary key
- `POST /api/{table}` — create
- `PUT /api/{table}/{id}` — update
- `DELETE /api/{table}/{id}` — delete

Write routes are secure by default (they require a valid token); pass `public=True`
to `register` / `discover` to open them.
Read routes are public by default; pass `secure_reads=True` to `register` / `discover`
to require a token on the list and get-by-id routes as well (route lists and Swagger
show them as secured).

### ORM Table Creation

Generate and execute `CREATE TABLE` from your ORM models:

```python
class Product(ORM):
    id    = IntegerField(primary_key=True, auto_increment=True)
    name  = StringField()
    price = NumericField()

Product().create_table()  # Generates + executes DDL for your database
```

### Migration Files

```bash
uv run tina4python migrate:create "add users table"
# Creates: migrations/000001_add_users_table.sql

uv run tina4python migrate
# Runs all pending .sql files in order
```

### When to use each

| Need | Use |
|------|-----|
| Auto REST CRUD for a model | `auto_crud = True` / `AutoCrud.register()` |
| Schema-first database design | Migration files |
| Code-first database design | `ORM.create_table()` |
| New project from scratch | `tina4python init` |

## Common Patterns

### REST API with ORM

```python
@get("/api/products")
async def list_products(request, response):
    return response(Product.select(limit=100))

@post("/api/products")
async def create_product(request, response):
    product = Product(request.body)
    product.save()
    return response(product.to_dict(), 201)
```

### Form submission with AJAX

```twig
<form id="userForm">
    {{ form_token() }}
    <input name="name" class="form-control" required>
    <button type="button" onclick="saveForm('userForm', '/api/users', 'message')">Save</button>
</form>
<div id="message"></div>
```

### File upload handling

```python
import base64, os

@post("/api/upload")
async def upload(request, response):
    uploaded = request.files.get("file")
    if uploaded is None:
        return response({"error": "No file"}, 400)
    file_list = uploaded if isinstance(uploaded, list) else [uploaded]
    for f in file_list:
        content = base64.b64decode(f["content"])
        with open(os.path.join("src/public/uploads", f["filename"]), "wb") as fh:
            fh.write(content)
    return response({"uploaded": len(file_list)})
```

### External API integration with error handling

```python
from tina4_python.api import Api

# Centralise API client setup in app.py or src/app/services.py
payment_api = Api(
    "https://api.stripe.com/v1",
    auth_header="Bearer sk_live_xxx"
)

@post("/api/charge")
async def charge(request, response):
    result = payment_api.send_request(
        "/charges",
        request_type="POST",
        body={"amount": request.body["amount"], "currency": "usd"}
    )
    if result["error"]:
        return response({"error": "Payment failed"}, 502)
    return response(result["body"])
```

### Background email with queue

```python
# In route — fast response
@post("/api/invite")
async def invite(request, response):
    queue = Queue(topic="emails")
    queue.push({
        "to": request.body["email"],
        "template": "invite",
        "data": {"name": request.body["name"]}
    })
    return response({"sent": True})

# In worker — separate process
queue = Queue(topic="emails")
for job in queue.consume("emails"):
    email = job.data
    html = Frond().render(f"emails/{email['template']}.twig", email["data"])
    # ... send via SMTP
    job.complete()
```

### Full page with template inheritance

```python
# src/routes/dashboard.py
from tina4_python.core.router import get, template

@get("/dashboard")
@template("pages/dashboard.twig")
async def dashboard(request, response):
    stats = db.fetch("SELECT count(*) as total FROM orders").to_array()
    return {"title": "Dashboard", "stats": stats}
```

```twig
{# src/templates/pages/dashboard.twig #}
{% extends "base.twig" %}
{% block title %}Dashboard{% endblock %}
{% block content %}
<div class="container mt-4">
    <h1>{{ title }}</h1>
    <div class="row">
        {% for stat in stats %}
            {% include "partials/stat-card.twig" %}
        {% endfor %}
    </div>
</div>
{% endblock %}
```

## v3 Features Summary

- **140 cataloged features**, zero third-party dependencies
- **3,887 tests** passing across all modules
- **Production server auto-detect**: `tina4python serve --production` auto-installs uvicorn
- **`tina4python generate`**: model, route, migration, middleware scaffolding
- **Database**: 5 engines (SQLite, PostgreSQL, MySQL, MSSQL, Firebird), DB query caching — request-scoped auto cache **off by default — opt-in via `TINA4_AUTO_CACHING=true`** (TTL `TINA4_AUTO_CACHING_TTL=5`s) dedupes identical reads within a request and flushes on writes; it ships OFF because a request-scoped cache can return pre-write state in a read-after-write (`SELECT MAX(id)` before an `INSERT` → duplicate keys), so opt in per read-heavy endpoint. Persistent cross-request cache also opt-in via `TINA4_DB_CACHE=true` (TTL `TINA4_DB_CACHE_TTL=30`s) routed through the unified backend set via `TINA4_DB_CACHE_BACKEND` (memory/file/redis/valkey/memcached/mongodb/database) + `TINA4_DB_CACHE_URL` so instances share one cache with global write-invalidation; `cache_stats()` reports `mode` (request/persistent/off) and `backend`, `cache_clear()`
- **Sessions**: 4 backends (file, Redis/Valkey, MongoDB, database)
- **Queue**: file/RabbitMQ/Kafka/MongoDB backends, configured via env vars
- **Cache**: unified backend set — memory (default), file, redis, valkey, memcached, mongodb, database — via `TINA4_CACHE_BACKEND` (+ `TINA4_CACHE_URL`/credentials); file-backend fallback if a backend is unreachable
- **Messenger**: .env driven SMTP/IMAP
- **ORM relationships**: `has_many`, `has_one`, `belongs_to` with eager loading (`include=`)
- **Frond pre-compilation**: 2.8x template render improvement, `Frond.clear_cache()`
- **QueryBuilder** with NoSQL/MongoDB support (`to_mongo()`)
- **WebSocket backplane** (Redis pub/sub) for horizontal scaling
- **SameSite=Lax** default on session cookies (`TINA4_SESSION_SAMESITE`)
- **`tina4 init`** generates Dockerfile and .dockerignore
- **Demos**: none ship with the framework. They live in https://github.com/tina4stack/tina4-demos (`python/` folder); the welcome page links to them
- **SSE/Streaming**: `response.stream()` for Server-Sent Events — pass an async generator, framework handles chunked transfer encoding and keep-alive
