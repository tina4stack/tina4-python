<!-- TINA4-OPERATING-RULES: keep at the very top; CLAUDE.md is re-injected every turn and after compaction, so these always apply even when the skill text is dropped. -->
# OPERATING RULES — ALWAYS APPLY (read first)

**Before doing anything in this repo, invoke the `tina4-maintainer` skill** (Skill tool: `tina4-maintainer`, or the directory-scoped variant `tina4-python:tina4-maintainer`). For UI/frontend work also load `tina4-js`. Re-invoke after any context compaction.

Even if the skill text is not currently loaded, these are non-negotiable:
- Marker: begin every reply with the robot emoji while doing Tina4 work.
- No-mock tests: real dependencies only, positive AND negative cases; a mock/stub/fake is never verification.
- Parity: Python is the reference. A fix in any of Python/PHP/Ruby/Node lands in all four with equivalent tests — sweep before you close.
- Plan-driven: track work in `plan/<task>.md` (Scope / Parity / Tests / Bugs / Commits).
- Verify before claiming: re-run the FULL suite green yourself on CI or the lab at the exact HEAD — never trust an unrun green.
- Dashboard reporting: status as tables, terse.
- Stay on skill: check every move against this floor as you work; the moment you - or work you are reviewing - drift, warn in one line (name the rule + the correction) and steer back the same turn. Warn, do not block.

The full discipline lives in `.claude/skills/tina4-maintainer/SKILL.md`; this block is the always-on floor.

# Tina4 Python

Version 3.13.173 - Lightweight Python web framework. See https://tina4.com for full documentation.

## Build & Test

- Package manager: `uv`
- Python: >=3.12
- Install: `uv sync`
- Install for the FULL test suite: `uv sync --extra test` — the declared client set
  for every live service the suite touches (PostgreSQL, MySQL, MSSQL, Firebird,
  MongoDB, ODBC, Redis, Memcached, **Kafka via confluent-kafka, RabbitMQ via
  pika**; S3/MinIO needs no client, `S3Storage` is zero-dependency). Use this on any machine that runs the real-service
  tests. Note `uv sync --extra X` PRUNES packages outside the named extras, so prefer
  `--extra test` over `--all-extras` when you want exactly the test set. `pyodbc`
  additionally needs the SYSTEM unixODBC library (`libodbc.so.2`, e.g.
  `apt-get install unixodbc`) — the wheel installs without it but cannot import.
  That pruning is not theoretical: boto3 was declared in no extra at all, was
  present only because someone had installed it by hand, and the first
  `uv sync --extra test` removed it — taking the two real-MinIO S3 tests with it
  while the suite still reported green. Anything the suite imports must be
  declared here, or it is one sync away from disappearing.
- Run all tests: `.venv/bin/python -m pytest tests/`
- Run single test: `.venv/bin/python -m pytest tests/test_file.py::TestClass::test_method`
- Coverage: `.venv/bin/python -m pytest tests/ --cov=tina4_python`
- Start server: `tina4 serve` (development) or `tina4 serve --production` (production)
- CLI: `tina4python` (entry point defined in pyproject.toml)

**IMPORTANT:** Never run `python app.py` directly. Always use `tina4 serve`. The `tina4` Rust CLI handles SCSS compilation, file watching, and server management. To bypass this requirement (e.g. Docker), set `TINA4_OVERRIDE_CLIENT=true` in `.env`.

## Code Principles

- **DRY** — Never duplicate logic. Centralise shared code in `src/app/` helpers, Twig filters, or base classes. If a pattern exists anywhere, use it everywhere
- **Separation of Concerns** — One route resource per file in `src/routes/`, one ORM model per file in `src/orm/`, shared helpers in `src/app/`
- **No inline styles** on any element — use tina4-css classes (e.g. `.form-input`, `.form-control`) or SCSS in `src/scss/`
- **No hardcoded hex colors** — always use CSS variables (`var(--text)`, `var(--border)`, `var(--primary)`, etc.) or SCSS variables
- **Shared CSS only** — Never define UI patterns in local `<style>` blocks. All shared styles go in a project SCSS file (e.g. `src/scss/default.scss`)
- **Use built-in features** — Never reinvent what the framework provides (Queue, Api, Auth, ORM, etc.)
- **Template inheritance** — Every page extends `base.twig`, reusable UI in `partials/`
- **Migrations for all schema changes** — Never execute DDL outside migration files
- **Constants file** — No magic strings or numbers in routes. Put constants in `src/app/constants.py`
- **Service layer pattern** — For complex business logic, create `class FooService` in `src/app/` with a module-level singleton. Routes should be thin wrappers
- **Parity across all frameworks** — Every new feature, fix, or optimization must be implemented with equivalent logic AND tests in all 4 Tina4 frameworks (Python, PHP, Ruby, Node.js). Never ship to one without shipping to all.
- **NO mock testing. Mocks are not acceptable in any circumstances.** A test double (mock, stub, fake, spy, monkeypatch, or any in-test object standing in for a real collaborator) may never substitute for a real dependency, under any justification. There is no "supplement" exception and no "hard to reproduce" exception. Any test that touches a dependency (a DB engine, MongoDB, Redis/Valkey/Memcached, RabbitMQ/Kafka, an HTTP/SMTP service, the filesystem, a socket) must exercise the REAL service; if a failure mode is hard to trigger, reproduce it for real, never simulate it. "Verified"/"green" requires a real run; a passing mock test is not verification. CI provisions the services; use them and add any that is missing. The only tests that need no live dependency are pure functions with no dependency and no double; that is not a mock test. (The Node MongoDB queue re-delivered every completed job for two releases because its queue tests were mock-based and never ran against a real Mongo.)
- **Routes return `response()`** — Always use `response()` not `response.json()`. This is the Tina4 convention
- **Error handling in routes** — Wrap route logic in `try/except`, log with `Debug.error()`, return `response()` with appropriate status
- **All links and references** should point to https://tina4.com
- **Pull requests only (ADR-0073)** — Never push directly to `v3` or `main` (or `v2`); work on a feature branch, open a PR, wait for the required checks, then merge. Never force-push or move a tag. A tag publishes, merging never does
- Linting: `ruff`
- Async mode: `asyncio_mode = auto` (pytest-asyncio)

### Firebird-Specific Rules

When using Firebird as the database engine:

- **No triggers, no foreign keys** in migrations — use generators for auto-increment IDs. `ForeignKeyField(constraint=True)` raises `ForeignKeyNotSupportedError` from `create_table()` on Firebird; the default foreign key index is still created
- **ID generation** — Use generators: `generate_next_id(db, "GEN_FOO_ID", "FOO")` pattern
- **Pagination** — Use `ROWS {skip+1} TO {skip+per_page}` syntax (not LIMIT/OFFSET)
- **BLOB handling** — `fetch()` and `fetch_one()` auto-convert memoryview BLOB columns to bytes (PostgreSQL, Firebird). Values are raw bytes, not base64
- **No `TEXT` type** — Use `VARCHAR(n)` or `BLOB SUB_TYPE TEXT`
- **No `REAL`/`FLOAT`** — Use `DOUBLE PRECISION`
- **No `IF NOT EXISTS`** for `ALTER TABLE ADD` — framework handles idempotency automatically

## Development Mode (DevReload)

Set `TINA4_DEBUG=true` in `.env` to enable:

- **Live-reload** — Browser auto-refreshes when `.py`, `.twig`, `.html`, `.js` files change. For `.py` files, the change is also re-imported in-process: new files register and **changed existing files hot-reload their handlers live** (mtime-tracked, `src/` only), so the refreshed page serves fresh code without a server restart
- **CSS hot-reload** — SCSS/CSS changes refresh stylesheets without full page reload
- **SCSS auto-compile** — `.scss` files in `src/scss/` compiled to `src/public/css/` on save
- **Error overlay** — Runtime errors display a rich, syntax-highlighted overlay in the browser

### How DevReload works

The `tina4` Rust CLI is the sole file watcher for the Tina4 stack — there is no framework-side watcher (removed in 3.11.x). The flow is:

1. Rust CLI (`tina4 serve`) watches `src/`, `migrations/`, `.env`. Noise is filtered (Access/Metadata events, `__pycache__`, `.git`, `node_modules`, `logs`, `.log`/`.db*`/`.swp`/`.pyc` files) and a real mtime check defeats overlayfs spurious events.
2. On a real change, the CLI POSTs `/__dev/api/reload` to the running framework.
3. The framework re-runs auto-discover (registers new `src/` files and re-imports changed ones in-process — `src/` modules only, framework modules never; a file that fails is logged and skipped, never fatal on a reload), bumps its in-memory reload counter, then (a) broadcasts `{type: 'reload'}` over WebSocket at `/__dev_reload`, and (b) exposes the counter at `GET /__dev/api/mtime` for the polling fallback.
4. The browser's dev toolbar JS listens on the WS (primary) and polls `/__dev/api/mtime` every 3s (fallback). On a change it reloads the page, or swaps the stylesheet if the change was CSS.

No configuration needed. If you're running without the Rust CLI (e.g. Docker), set `TINA4_OVERRIDE_CLIENT=true` — in that mode there is no automatic reload.

## Project Structure

```
tina4_python/          # Core framework package
  HtmlElement.py, Testing.py ...
  core/                # HTTP engine (router, server, request, response, middleware)
    router.py          # Route registration (get, post, put, delete, noauth, secured, cached, template)
    server.py          # Server bootstrap (run, resolve_config)
    request.py         # Request object
    response.py        # Response object
    middleware.py       # CorsMiddleware, RateLimiter
    cache.py           # Core cache utilities
    constants.py       # HTTP constants
    events.py          # Event system (on, emit, once, off)
  auth/               # JWT auth, password hashing (Auth class)
  database/            # Multi-driver database abstraction
    connection.py      # Database class (URL-based connection)
    adapter.py         # DatabaseAdapter, DatabaseResult, SQLTranslator
    sqlite.py, postgres.py, mysql.py, mssql.py, firebird.py, odbc.py
  orm/                 # Active Record ORM (ORM, Field, bind_database)
    model.py           # ORM base class
    fields.py          # IntegerField, StringField, etc.
  frond/               # Template engine (Frond — replaces Template)
    engine.py          # Frond class (render, add_filter, add_global, add_test)
  api/                 # HTTP client (Api class — zero deps)
  queue/               # File-backed job queue by default (Queue, Job; LiteBackend = JSON files on disk)
  swagger/             # OpenAPI 3.0.3 generator (Swagger, description, tags, example)
  migration/           # SQL-file migrations (migrate, create_migration, rollback)
    runner.py          # Migration runner
  session/             # Pluggable sessions (Session, FileSessionHandler, DatabaseSessionHandler)
  websocket/           # RFC 6455 WebSocket server (WebSocketServer, WebSocketConnection)
  graphql/             # Zero-dep GraphQL engine (GraphQL, Schema)
  wsdl/                # SOAP 1.1 / WSDL server (WSDL, wsdl_operation)
  crud/                # Auto-CRUD REST endpoint generator (AutoCrud)
  seeder/              # Fake data generation (FakeData, seed_table)
  i18n/                # Internationalization (I18n class)
  ai/                  # AI coding assistant detection & context
  cache/               # In-memory response cache middleware
  container/           # Lightweight dependency injection container
  debug/               # Structured logging (Log) + error overlay
    error_overlay.py   # Rich HTML error overlay for dev mode
  service/             # Service layer utilities
  messenger/           # Messaging integration
  dotenv/              # .env file loader
  cli/                 # CLI commands
  templates/           # Built-in framework templates (Twig)
  public/              # Built-in static assets
  scss/                # Built-in SCSS
src/                   # User application code
  routes/              # Auto-discovered route files (one per resource)
  orm/                 # ORM model definitions (one per model)
  app/                 # Shared helpers and service classes
  templates/           # User Twig templates
  scss/                # User SCSS → auto-compiled to src/public/css/
  public/              # User static assets served at /
  seeds/               # Seeder files (auto-discovered)
tests/                 # pytest test files (271 test modules)
benchmarks/            # Performance benchmarks
migrations/            # Database migration SQL files
```

**A `src/` module that fails to import stops a production boot (ADR-0112, #336).** Outside
`TINA4_DEBUG`, the boot discovery pass exits with code 1 and names the file and the cause,
so an import-time guard in `src/app/` can never fail open. In debug the file is logged and
skipped (a `data/.broken/discover_*.broken` marker is written), and a dev-reload pass is
never fatal. `TINA4_STRICT_DISCOVER=true|false` overrides the default either way.

## Key Method Stubs

### Router — Route registration (decorators)

```python
from tina4_python.core.router import get, post, put, patch, delete, any_method, noauth, secured, cached, max_body_size, middleware, template

@get(path: str | list)           # Public by default
@post(path: str | list)          # Auth required by default
@put(path: str | list)           # Auth required by default
@patch(path: str | list)         # Auth required by default
@delete(path: str | list)        # Auth required by default
@any_method(path: str | list)    # All methods
# Wildcard routes: @get("/api/files/*")  — * matches all remaining path segments
@noauth()                        # Make write route public
@secured()                       # Protect a GET route
@cached(max_age: int = 60)        # Response-cache this GET route for max_age seconds (no middleware needed; above or below @get)
@max_body_size(limit: int)       # Per-route body cap in bytes (replaces TINA4_MAX_UPLOAD_SIZE; applies before the auth gate)
@middleware(middleware_class, specific_methods: list | None = None)
@template(twig_file: str)        # Auto-render dict return through Frond template
```

**Decorator order** (outermost → innermost): `@noauth`/`@secured` → `@description`/`@tags` → `@get`/`@post`

### Database — Multi-driver abstraction

```python
from tina4_python.database import Database

db = Database(url: str, username="", password="", pool=None)
# pool: None -> TINA4_DB_POOL (default 10); 0 -> one connection. Every operation
# BORROWS a connection exclusively and returns it (ADR-0074); a transaction keeps
# its connection until commit()/rollback(). sqlite :memory: is always one connection.

db.fetch(sql, params=None, limit=100, offset=0) -> DatabaseResult  # records, count, limit, offset
db.fetch_one(sql, params=None) -> dict | None
db.execute(sql, params=None) -> True | DatabaseResult  # True for a write that returns no rows; a DatabaseResult (same type as fetch()) for any statement that returns rows - SELECT, WITH ... SELECT, RETURNING/OUTPUT, CALL/EXEC with a result set; RAISES on SQL error (never returns False — cause on get_error()). Wrap in try/except, don't test the return.
db.execute_many(sql, params=None) -> DatabaseResult
db.insert(table_name, data: dict | list) -> DatabaseResult
db.update(table_name, data: dict, filter=None, params=None) -> DatabaseResult
db.delete(table_name, filter: dict | str | list, params=None) -> DatabaseResult
db.truncate(table_name) -> DatabaseResult   # remove every row, explicitly
db.primary_key(table_name) -> list[str]     # introspected PK columns (cached); [] if none
                                            # A LIST — a key may span several columns, and
                                            # EVERY one goes into a keyed write's WHERE.
db.get_last_id() -> int | str | None  # Last insert ID from execute/insert
db.get_error() -> str | None          # Last execute() error message
db.start_transaction()
db.commit()
db.rollback()
db.table_exists(table_name) -> bool
db.get_tables() -> list[str]
db.get_columns(table_name) -> list[dict]
db.get_next_id(table, pk_column="id", generator_name=None) -> int  # Race-safe sequence
db.cache_stats() -> dict
db.cache_clear()
db.pool -> ConnectionPool  # .size, .active_count, .in_use_count, .idle_count
db.checkout() -> adapter / db.checkin(adapter)  # borrow one connection for raw driver work
with db.transaction(): ...  # commit on success, roll back on any exception
```

**Async API (ADR-0074)** — every operation above has an awaitable twin named
`<operation>_async`: `fetch_async`, `fetch_one_async`, `fetch_all_async`, `execute_async`,
`execute_many_async`, `insert_async`, `update_async`, `delete_async`, `truncate_async`,
`start_transaction_async`, `commit_async`, `rollback_async`, `table_exists_async`,
`get_tables_async`, `get_columns_async`, `primary_key_async`, `get_next_id_async`, plus
`run_async(callable, *args)` (runs any sync callable on one borrowed connection) and
`async with db.transaction_async():`. Each one borrows a connection on the event loop and
runs the SAME sync method on the pool's worker thread - same results, same errors.

**The rule:** an `async def` route uses the async API; a plain `def` route may use the
sync API (Tina4 runs `def` routes in a worker thread). A sync DB call inside `async def`
blocks every other request until the query returns - debug mode logs one warning per
route naming both fixes.

```python
@get("/api/users/{id:int}")
async def get_user(id, request, response):          # async route -> async API
    return response(await db.fetch_one_async("SELECT * FROM users WHERE id = ?", [id]))

@get("/api/report")
def report(request, response):                      # def route -> sync API is fine
    return response(db.fetch("SELECT * FROM big_view", limit=50).to_paginate())

@post("/api/orders")
async def create_order(request, response):
    async with db.transaction_async():               # one connection, this task only
        await db.insert_async("orders", request.body)
        await db.update_async("stock", {"qty": 4}, "sku = ?", [request.body["sku"]])
    return response({"ok": True}, 201)
```

Pool env: `TINA4_DB_POOL` (default 10), `TINA4_DB_POOL_TIMEOUT` (seconds a borrow may
wait, default 30). An exhausted pool raises `DatabasePoolExhausted` (a `TimeoutError`)
naming both.

**Reconnect (ADR-0110, #337).** A PostgreSQL connection the server drops is replaced,
and the pool's connect hooks (`db.pool.add_connect_hook(fn)`) run again on the new
connection before any statement. Session state set any other way (`SET`,
`set_config(..., false)` per request) does NOT survive. The statement that hit the drop
is re-run once when nothing was pending; `TINA4_DB_RECONNECT_RETRY=false` turns that
re-run off (the connection still heals; the caller gets the error and restores its
state). Apps that keep per-request session state (row-level security) should set it.

**`tina4_sequences` table** — Auto-created by `get_next_id()` on first use for SQLite, MySQL, and MSSQL. Stores the current sequence value per table. Do not modify this table manually.

### ORM — Active Record base class

```python
from tina4_python.orm import ORM, bind_database, Field, IntegerField, StringField, ForeignKeyField

class MyModel(ORM):
    id = IntegerField(primary_key=True, auto_increment=True)
    name = StringField()
    # _db = "analytics"   # optional: bind this model to a named connection
    # ForeignKeyField(to=Other) auto-wires belongs_to on this class
    # AND has_many on the referenced class (default key: ClassName.lower() + "s")
    # author_id = ForeignKeyField(to=Author, related_name="posts")
    # create_table() indexes every ForeignKeyField column as idx_<table>_<column>
    # (index=False opts out). The constraint is opt-in (ADR-0122):
    # ForeignKeyField(to=Author, constraint=True, on_delete="cascade") emits
    # FOREIGN KEY ... REFERENCES ... ON DELETE CASCADE on PostgreSQL/MySQL/MSSQL/
    # SQLite and raises ForeignKeyNotSupportedError on Firebird. on_delete without
    # constraint=True raises (read-side-only). Create parents before children.

# Instance methods
model = MyModel(data: dict | str = None, **kwargs)  # dict, JSON object string, or kwargs
# MyModel('{"id": 1, "name": "Alice"}')  -> parsed JSON object into one record
# Passing a list/array raises a clear TypeError (map over the list for many records)
model.save() -> self | False          # Returns self on success (fluent), False on failure
model.delete() -> None                # Soft-delete if enabled, else hard delete
model.force_delete() -> None          # Hard delete (bypasses soft-delete)
model.restore() -> None               # Restore soft-deleted record
model.load(sql, params=None, include=None) -> bool  # selectOne into self; True if found
model.validate() -> list[str]         # Validate fields; empty list = valid
model.to_dict(include=None) -> dict   # Convert to dict (optionally with relationships)
model.to_assoc(include=None) -> dict  # Alias for to_dict()
model.to_json(include=None) -> str    # Convert to JSON string
model.to_array() -> list              # Convert to flat list of values
model.to_list() -> list               # Alias for to_array()
model.to_object() -> dict             # Alias for to_dict()
model.has_one(related_class, foreign_key=None)    # Imperative relationship query
model.has_many(related_class, foreign_key=None)   # Imperative relationship query
model.belongs_to(related_class, foreign_key=None) # Imperative relationship query

# Class methods — also callable on instances: MyModel().all()
MyModel.find(pk_value, include=None) -> MyModel | None
MyModel.find_by_id(pk_value, include=None) -> MyModel | None
MyModel.find_or_fail(pk_value) -> MyModel          # Raises ValueError if not found
MyModel.exists(pk_value) -> bool                   # True if record with that PK exists
MyModel.create(data=None, **kwargs) -> MyModel     # Create + save in one call
MyModel.all(limit=100, offset=0, include=None) -> ModelCollection
MyModel.select(sql, params=None, limit=100, offset=0, include=None) -> ModelCollection
MyModel.select_one(sql, params=None, include=None) -> MyModel | None
MyModel.where(filter_sql, params=None, limit=100, offset=0, include=None, order_by=None) -> ModelCollection
MyModel.with_trashed(filter_sql="1=1", params=None, limit=100, offset=0) -> ModelCollection
MyModel.count(conditions=None, params=None) -> int
MyModel.create_table() -> bool
MyModel.query() -> QueryBuilder
MyModel.scope(name, filter_sql, params=None)  # Registers a reusable named method on the class
MyModel.cached(sql, params=None, ttl=60, limit=100, offset=0) -> list[MyModel]

# Async twins (ADR-0074) - same arguments and results, for async def routes:
# await model.save_async() / load_async() / delete_async() / force_delete_async() / restore_async()
# await MyModel.find_by_id_async(pk) / find_async() / find_or_fail_async() / exists_async()
# await MyModel.all_async() / where_async() / select_async() / select_one_async()
# await MyModel.with_trashed_async() / count_async() / create_async() / create_table_async()
# await MyModel.query().where("x = ?", [1]).get_async()  # also first_async/count_async/exists_async

bind_database(db: Database, name: str = None) -> None
```

**`ModelCollection` (ADR-0064)** — `where` / `select` / `find` (filter form) / `all` /
`with_trashed` return a `ModelCollection`. It IS a `list` (iterate, index, `len`,
slice, JSON all unchanged), and it also carries the total rows matching the query's
filter, independent of `limit`/`offset`:

```python
rows = User.where("active = ?", [1], limit=20)   # a page of <=20 models
rows.get_total_records()   # e.g. 250 — the whole matching set, ignores limit/offset
rows.to_paginate()         # {records, total, page, per_page, total_pages, limit, offset}
```

The total is free (it reuses the `DatabaseResult.count` the query already computes).
The accessor is a METHOD, not `.count`, because `list.count()` already exists. The old
Python-only `where(..., with_count=True)` tuple is removed — use `rows.get_total_records()`.
Uniform across all four frameworks: PHP/Node `getTotalRecords()` / `toPaginate()`.

**Database binding:**

- **`.env` default (no call needed)** — models auto-bind to `TINA4_DATABASE_URL` when set, so most apps need no binding call at all.
- **`bind_database(db)`** — override the default explicitly with a `Database` instance (assigns it to all ORM subclasses that don't pick a named connection).
- **`bind_database(db, name="analytics")` + `_db = "analytics"`** — register a named/secondary connection, then point a model at it by setting `_db = "analytics"` on the class. A missing named connection raises a clear error.

```python
bind_database(Database("sqlite:///app.db"))                          # override default
bind_database(Database("postgres://…/analytics", "u", "p"), name="analytics")  # named

class Visit(ORM):
    _db = "analytics"   # this model uses the analytics connection
```

Soft-delete: Set `soft_delete = True` on the model class. Uses the `is_deleted` column (INTEGER, 0/1). `delete()` sets `is_deleted = 1`, `force_delete()` removes the row, `restore()` sets `is_deleted = 0`. (There is no `deleted_at` column — the flag is `is_deleted`.)

### File Uploads

Multipart file uploads are available via `request.files` (dict keyed by field name). Each file is a dict:

```python
# request.files["avatar"] =>
{
    "filename": "photo.png",
    "type": "image/png",
    "content": b"...",       # raw bytes — NOT base64
    "size": 102400
}
```

```python
@post("/api/upload")
async def upload(request, response):
    file = request.files.get("avatar")
    if not file:
        return response.json({"error": "No file"}, 400)
    with open(f"src/public/uploads/{file['filename']}", "wb") as f:
        f.write(file["content"])  # raw bytes, write directly
    return response.json({"ok": True})
```

Max upload size: `TINA4_MAX_UPLOAD_SIZE` env var (default 10MB). It is the body cap for every
route; a route can set its own with `@max_body_size(bytes)` (above or below the route decorator),
`.max_body_size(bytes)` on a `RouteRef`, or the `max_body_size=` route option, lower or higher
(ADR-0121). Keep the global value small and raise it only on upload routes:

```python
@max_body_size(150 * 1024 * 1024)
@post("/api/files")
async def upload(request, response): ...
```

The route is matched from the request head, so the cap is enforced while the body is read,
before middleware and the auth gate; a body over it gets 413 and is never buffered. The 413 names
the cap that refused it: `... exceeds the route's max_body_size (<limit> bytes)` on a route with
its own limit, `... exceeds TINA4_MAX_UPLOAD_SIZE (<limit> bytes)` everywhere else, including a
path that matches no route. The value must be a whole number of 0 or more (0 means the route
takes no body); anything else raises `ValueError` when the route is registered. Stacked route
decorators on one handler (`@post('/a')` over `@put('/b')`) all get the limit, whichever side of
them `@max_body_size` sits.

**The limit applies before the auth gate (ADR-0121 s8).** It is decided from the head, before the
dispatcher runs, so a secured route that raises its cap will take that many bytes from a client
with no token before it answers 401. A route that needs the stricter order keeps the raised cap
off: raise it on a public upload route, or keep a secured route on the global cap.

### Auth — JWT tokens and password hashing

```python
from tina4_python.auth import Auth, get_token, valid_token, get_payload

# expires_in is in MINUTES. Omitted: TINA4_TOKEN_EXPIRES_IN, then TINA4_TOKEN_LIMIT,
# then 60 (the same rule for every helper and for Frond form tokens). Every token
# carries exp: a lifetime of 0 means that default, and a negative one falls back to it (one warning).
token = get_token({"user_id": 1}, expires_in=60)       # 60 minutes
payload = valid_token(token)                            # dict | None (only a JSON object payload; a form token too - gate on is_identity_payload)
payload = get_payload(token)                            # decode without verifying
Auth.hash_password("secret") -> str                     # PBKDF2-SHA256, 260000 iterations, $ delimiter
Auth.check_password("secret", hashed) -> bool           # timing-safe; a stored count must be plain digits 1..Auth.MAX_PASSWORD_ITERATIONS (5000000), else False
Auth.needs_rehash(hashed, iterations=260000) -> bool  # True when not pbkdf2_sha256$iter$salt$hash or fewer iterations: after check_password passes, store Auth.hash_password(password)
                                                        # hash_password raises ValueError for iterations outside 1..5000000
Auth.validate_api_key(provided, expected=None) -> bool  # reads TINA4_API_KEY from env
Auth.authenticate_request(headers) -> dict | None       # Bearer JWT (scheme in any case), falls back to API key; refuses form tokens
```

### Session — Multi-backend session management

```python
from tina4_python.session import Session

session.start(session_id=None) -> str       # Returns session ID
session.get(key, default=None)              # Get value
session.set(key, value)                     # Set value
session.delete(key)                         # Remove key
session.has(key) -> bool                    # Check existence
session.all() -> dict                       # All data (excludes internals)
session.clear()                             # Wipe data
session.destroy()                           # Destroy session entirely
session.regenerate() -> str                 # New ID, returns it - call it at sign-in
session.flash(key, value=None)              # Dual-mode: set with value, get+remove without
session.get_flash(key, default=None)        # Explicit getter alias for flash()
session.save()                              # Persist to backend (lazy — called if dirty)
session.cookie_header(name="tina4_session") -> str  # Set-Cookie header value
session.gc()                                # Garbage collection
```

Backends: file (default), redis, valkey, mongodb, memcached, database. Set via `TINA4_SESSION_BACKEND` env var.

**An unrecognised backend name RAISES at startup**, naming the bad value and the valid ones. It used to fall through to the file backend silently, so a typo in `TINA4_SESSION_BACKEND` produced a running app writing sessions to local disk while the operator believed they were in Redis. The name is normalised (trimmed + lowercased), so ` Redis ` resolves; unset or blank still means file. Aliases: `filesystem`, `mongo`, `memcache`, `db`.

**Backend-failure policy (all 4 frameworks): log-loud + degrade.** If a backend (Redis/Valkey/Mongo/DB) becomes unreachable mid-request, the session layer logs an error and degrades rather than crashing the whole app or losing data silently: a read failure yields an empty session (the request still serves), and `save()` returns `False` (best-effort, dirty flag retained for retry) — both are logged via `Log.error`. A genuinely empty session (no data yet) is NOT an error and is never logged. Set `TINA4_SESSION_STRICT=true` to re-raise instead (the same escape hatch as the `strict` flag on events/seeding) when a failed persist should surface loudly.

**Sign-in calls `session.regenerate()`** right after the credentials check and before the identity is stored (and on any privilege change), so the id the browser had before signing in stops working. Every sign-in example must show it.

**`TINA4_SESSION_NAME` must be an HTTP token** (ADR-0068). Any other value (`=`, `;`, a space, a line break) is logged once as `Cookie name must be a valid HTTP token [...]` and `tina4_session` is used instead. Blank means the default.

**MongoDB logins go through pymongo.** Credentials in `TINA4_SESSION_MONGO_URI` or `TINA4_SESSION_MONGO_USERNAME` / `TINA4_SESSION_MONGO_PASSWORD` are only ever sent by pymongo; without it every operation fails with an error naming the package. The built-in client fails loudly on any reply that is not `ok: 1`.

**A public form page stores no session (ADR-0119).** Rendering `{{ form_token() }}` for a visitor without a session sets the signed `tina4_csrf` cookie (HttpOnly, SameSite=Lax, Path=/, Secure on HTTPS, browser-session lifetime) and binds the token to it; nothing is written to the session store. A visitor with a session keeps the session binding. A response carrying a cookie-bound token is sent `Cache-Control: no-store` and the response cache never stores it.

**Session cookie (all 4 frameworks).** Every response for a stored session sends the cookie again, so its lifetime slides with the stored deadline (`TINA4_SESSION_TTL` seconds of inactivity; `0` = never expires, sent with no Max-Age so the browser keeps it until it closes; a value that is not a whole number of 0 or more uses 3600 and logs a warning). `destroy()` sends an expired cookie. When the store fails to answer the read, the cookie's id is kept (ADR-0021: an outage never rotates ids) but the session is marked unconfirmed: nothing is written under that id and no cookie of any kind is sent for that request, so the browser keeps its cookie and resumes once the store answers. `Secure` follows the real connection, or `X-Forwarded-Proto` only from a proxy listed in `TINA4_TRUSTED_PROXIES`; behind a TLS proxy that is not listed, set `TINA4_SESSION_SECURE=true`. Two saves of one session at the same instant in one process both keep their changes; across processes the record is always whole, but the later save can drop the earlier one's change (last writer wins).

### DocStore — pymongo-style document store (zero-config SQLite fallback)

`get_collection(name)` returns a Mongo-style collection. When a Mongo URI is configured (and `pymongo` is installed) it is a real `pymongo` collection; otherwise it is a `SqliteCollection` backed by a local SQLite file using JSON1. The call sites are identical either way — only the backend differs — so you develop against a zero-dependency local store and switch to MongoDB in production by setting one env var.

```python
from tina4_python.docstore import get_collection, ObjectId, is_serverless

orders = get_collection("orders")
res = orders.insert_one({"customer_id": 1, "total": 9.99, "status": "new"})
orders.find_one({"_id": res.inserted_id})
orders.update_one({"_id": res.inserted_id}, {"$set": {"status": "shipped"}})
for doc in orders.find({"total": {"$gt": 5}}).sort("total", -1).limit(10):
    ...
orders.count_documents({"status": "shipped"})
is_serverless()   # True when running on the SQLite fallback
```

Filter operators: equality, `$in`, `$nin`, `$gt`, `$gte`, `$lt`, `$lte`, `$ne`, `$exists`, `$regex`, implicit AND, `$or`, `$and`, and dotted nested keys (`addr.city`). Updates: `$set`, `$unset`, `$inc`, replace, upsert. Cursors: `sort`, `limit`, `skip`, projection. Values round-trip (datetime to/from ISO-8601, `ObjectId` to/from 24-hex) and stay queryable via `json_extract`. Non-goals: aggregation pipelines, `$elemMatch`, geo queries.

Selection and configuration:
- `TINA4_MONGO_URI` — app-wide Mongo URI. Falls back to `TINA4_SESSION_MONGO_URI`, then the legacy `TINA4_SESSION_MONGO_URL`. When one is set and the driver is present, `get_collection` returns a real Mongo collection.
- `TINA4_DOC_STORE_PATH` — SQLite file for the fallback store (default `data/tina4_docstore.db`).

**One client per URI, and a way to close it.** `get_collection` caches the `MongoClient` rather than building a new one per call — before 3.13.95 it constructed one on EVERY call and never closed it, so 20 calls left ~39 server connections open and the count grew without bound (invisible locally, because the SQLite fallback opens no connections at all). `close_doc_store()` closes every Mongo client and the SQLite store.

### Request extras

```python
request.query -> dict      # Query string params only (separate from route params)
request.path -> str        # The path the router matches: every %XX decoded once except %2F and %25
                           # ("/%61dmin" -> "/admin"), so a middleware guarding by path reads what the router matches
request.raw_path -> str    # The path exactly as sent, still percent-encoded
request.cookies -> dict    # Parsed from Cookie header
request.content_type -> str
response.stream(generator, content_type="text/event-stream")  # SSE/streaming response
```

**`response()` auto-serializes domain objects.** Return an ORM model, a list of models, or a `DatabaseResult` straight from a route — no manual `to_dict()` / `to_json()` needed. A single model becomes a JSON object; a list of models or a `DatabaseResult` becomes a JSON array. The TYPE of the value decides, never its contents (ADR-0050): a dict, list or object is strict JSON, a `str` is always `text/plain` (no markup sniffing - use `response.html(...)` or `response.render(...)` for HTML), `bytes` are `application/octet-stream`, and a handler returning `None` gets 204 only when it touched nothing. JSON matches `Model.to_json()`: ISO 8601 datetimes, base64 bytes, UUID and Decimal as strings; a set, NaN, an integer beyond +/-(2**53-1) or an unknown object raises `ResponseSerializationError` naming the `$.path`.

```python
return response(User.find(1))     # single model -> JSON object
return response(User.all())       # list of models -> JSON array
return response(db.fetch("SELECT * FROM users"))  # DatabaseResult -> JSON array
```

### QueryBuilder — Fluent query construction

Use `QueryBuilder` for complex queries with JOINs, aggregates, GROUP BY. Always prefer over raw `db.fetch()`.

```python
from tina4_python.query_builder import QueryBuilder

# JOINs
orders = QueryBuilder.from_table("orders o") \
    .select("o.*", "c.name as customer_name") \
    .join("customers c", "o.customer_id = c.id") \
    .where("o.status = ?", ["pending"]) \
    .order_by("o.created_at DESC") \
    .limit(20) \
    .get()                     # -> DatabaseResult

# LEFT JOIN
products = QueryBuilder.from_table("products p") \
    .select("p.*", "c.name as category_name") \
    .left_join("categories c", "p.category_id = c.id") \
    .get()

# Aggregates
total = QueryBuilder.from_table("orders") \
    .select("coalesce(sum(total), 0) as total") \
    .where("status != ?", ["cancelled"]) \
    .first()["total"]          # -> single row dict

# From ORM model
results = User.query().where("age > ?", [18]).order_by("name").get()

# Methods: from_table(), select(), where(), or_where(), join(), left_join(),
#          group_by(), having(), order_by(), limit(), offset(), skip(), take(),
#          get(), first(), count(), exists(), to_sql(), to_mongo()
#          (skip()/take() are the Mongo/Eloquent aliases of offset()/limit())
```

NoSQL support: `to_mongo()` generates MongoDB query documents from the same fluent API.

### Frond — Template engine (replaces Template)

```python
from tina4_python.frond import Frond

engine = Frond()
engine.render(template_or_file_name: str, data: dict = None) -> str
engine.render_string(source: str, data: dict = None) -> str
Frond.add_filter(name: str, func: callable)
Frond.add_global(name: str, value: any)
Frond.add_test(name: str, func: callable)
engine.sandbox(allowed_filters=["upper"], allowed_tags=["if"], allowed_vars=["x"])
```

- **SafeString**: Custom filters can return `SafeString(value)` to bypass auto-HTML-escaping.
- **Fragment caching**: `{% cache "key" 300 %}...{% endcache %}` -- caches rendered block content for TTL seconds.
- **Raw blocks**: `{% raw %}...{% endraw %}` -- output literal template syntax without parsing.
- **Sandbox mode**: Restrict template capabilities via `engine.sandbox(allowed_filters=, allowed_tags=, allowed_vars=)`.

### Seeder — Fake data generation

```python
from tina4_python.seeder import FakeData, seed_table

fake = FakeData(seed: int | None = None)
fake.name() -> str
fake.email() -> str
fake.phone() -> str
fake.sentence(words=8) -> str
fake.integer(min_val=0, max_val=10000) -> int
fake.decimal(min_val=0.0, max_val=1000.0, decimals=2) -> float
fake.date() -> str
fake.datetime_iso() -> str
fake.uuid() -> str
fake.url() -> str
fake.address() -> str
fake.paragraph() -> str
fake.text() -> str
fake.boolean() -> bool
fake.word() -> str

seed_table(db, table_name, count=10, field_map=None, overrides=None) -> int

# Run every seed file in a folder in name order (skips _*.py); calls a module's
# run(db). The first file that raises stops the run and raises SeedError naming
# it (.seed_file, .completed); `tina4python seed` then exits 1 (ADR-0108).
fake.seed_dir(seed_folder="seeds", db=None) -> list[str]
```

### Api — External HTTP client

```python
from tina4_python.api import Api

api = Api(base_url="", auth_header="", ignore_ssl=False, timeout=30,
          bearer_token=None, username=None, password=None, headers=None,
          verify_ssl=None, max_retries=0, retry_backoff=0.5,
          transport=None, cookies=False)
api.get(path="", params=None) -> dict
api.post(path="", body=None, content_type="application/json") -> dict
api.put(path="", body=None, content_type="application/json") -> dict
api.patch(path="", body=None, content_type="application/json") -> dict
api.delete(path="", body=None) -> dict
api.send_request(method="", path="", body=None, content_type="application/json") -> dict
api.upload(path="", file_path=None, field_name="file", extra_fields=None,
           headers=None, file_bytes=None, filename=None) -> dict
api.download(path="", dest_path=None, params=None) -> dict
api.add_headers(headers: dict)
api.set_basic_auth(username, password)
api.set_bearer_token(token)
# get/post/put/patch/delete/send_request/upload return:
#   {"http_code": 200, "body": {...}, "headers": {...}, "error": None}
# download returns (no "body" key, the body went to disk):
#   {"http_code": 200, "headers": {...}, "error": None, "path": "/tmp/out.pdf"}
```

- **Multipart upload** (`upload`): POSTs a `multipart/form-data` body from a file on
  disk (`file_path`) OR from in-memory bytes (`file_bytes` + `filename`), so no temp
  file is ever needed. `field_name` is the file's form field (default `file`),
  `extra_fields` become extra text parts, `headers` are extra per-call headers. The
  part Content-Type is guessed from the filename (fallback `application/octet-stream`).
  A missing file or no source given returns a clean error dict (`http_code` None,
  `error` set); it never raises.
- **Streaming download** (`download`): streams the GET body to `dest_path` in 64KB
  chunks, so a multi-megabyte response never lands in memory whole. Returns
  `{"http_code", "headers", "error", "path"}` with no `body` key; `path` is None and
  no file is written on any error (missing `dest_path`, HTTP error status, or a
  transport failure).
- **Transport seam** (`transport=`): an injectable callable
  `transport(method, url, headers, body, timeout)` returning the standard result dict,
  that fully REPLACES the network call so APPLICATION developers can unit-test code
  that calls an `Api`. Default None means the real urllib path. Tina4's own suite
  NEVER injects a fake transport (the no-mock rule stands); framework tests always hit
  a real local server.
- **Cookie jar** (`cookies=True`): opt-in, off by default. Keeps a per-client,
  in-memory jar: parses `Set-Cookie` (leading `name=value` only, last write wins) and
  replays the accumulated `Cookie` header on later requests. Not persisted; scoped to
  the instance.
- **Redirect safety:** every verb and `download` follows redirects, but the
  `Authorization` AND `Cookie` headers are stripped on a cross-origin hop (a different
  scheme/host/port), so a bearer token or session cookie never leaks to a host you did
  not authenticate to; same-origin redirects keep them.
```

### Queue — File-backed job queue (LiteBackend default; RabbitMQ / Kafka / MongoDB optional)

```python
from tina4_python.queue import Queue

queue = Queue(topic="tasks", max_retries=3)
# visibility_timeout (seconds): a popped job is reserved this long; if the
# consumer dies before complete()/fail() the next pop() reclaims it
# (at-least-once delivery). Default 300; env TINA4_QUEUE_VISIBILITY_TIMEOUT; <= 0 disables.
queue = Queue(topic="tasks", visibility_timeout=300)
queue.push(data: dict, priority=0, delay_seconds=0, raw=False) -> int
# raw=True is Kafka-only: produce the value with NO envelope and no injected id,
# for a non-Tina4 consumer (TINA4_KAFKA_AUTO_OFFSET_RESET controls where a new
# consumer group starts: earliest default, or latest). file/rabbitmq/mongodb
# refuse raw=True by name.
queue.pop() -> Job | None
queue.size(status="pending") -> int
# size() status vocabulary: "pending" (waiting for pop -- includes retryable-
# but-attempted); "reserved" (in-flight); "completed"; "failed"/"dead"/
# "dead_letter" are ALIASES for the dead-letter count (matches len(dead_letters()));
# retryable-but-attempted jobs are listed by failed() but count under "pending".
queue.purge(status="completed") -> int
queue.retry_failed() -> int
queue.failed() -> list[dict]           # retryable-but-attempted (0 < attempts < max_retries) -- live in pending queue
queue.dead_letters() -> list[Job]      # terminal failures (attempts >= max_retries) -- same set counted by size("failed"/"dead"/"dead_letter")
queue.produce(topic, data, priority=0, delay_seconds=0)  # Push to a specific topic
queue.consume(topic=None, job_id=None, poll_interval=1.0)   # Long-running generator; sleeps when empty. poll_interval=0 for single-pass drain.
queue.close() -> None   # Release the backend connection. No-op on the file backend, idempotent, discard the queue afterwards.

# Job methods
job.complete()                  # Mark as completed
job.fail(error="")              # Mark as failed
job.reject(reason="")           # Alias for fail()
job.retry(delay_seconds=0)      # Re-queue with optional delay
```

### Migration

```python
from tina4_python.migration import migrate, create_migration, rollback

migrate(db)                              # Run all pending migrations
create_migration("add users table")      # Create new .sql file
rollback(db)                             # Rollback last batch
```

**Auto-run on startup (`TINA4_AUTO_MIGRATE`, default on).** When a `migrations/`
folder exists, `tina4 serve` applies pending migrations during boot — no manual
`tina4 migrate` step. It is **non-breaking**: a failed migration is logged
(`Log.error`) and the service still starts (a bad migration must never take the
backend down). Concurrent startup migrations are serialized by a run-wide lock
in the migration runner (PostgreSQL/MySQL/MSSQL advisory lock; an OS file lock
for SQLite/Firebird), so several workers/instances booting at once each apply
every migration exactly once (#277) — the lock serializes per-DB (advisory) or
per-host (file lock). Set `TINA4_AUTO_MIGRATE=false` to disable; a cross-HOST
fleet that boots simultaneously should set it off and run one `tina4 migrate` per
deploy. The explicit `tina4 migrate` CLI is unaffected and stays **fail-fast**
(non-zero exit on failure) for CI.

### Events — Decoupled communication

```python
from tina4_python.core.events import on, emit, once, off, emit_async

# Register a listener (decorator)
@on("user.created")
def send_welcome_email(user):
    print(f"Welcome {user['name']}!")

# Register with priority (higher = runs first)
@on("user.created", priority=10)
def audit_signup(user):
    log_event("signup", user)

# Fire an event synchronously
results = emit("user.created", {"name": "Alice", "email": "alice@example.com"})

# One-shot listener (auto-removes after first fire)
@once("app.ready")
def on_ready():
    print("App started!")

# Async listeners
@on("order.placed")
async def process_order(order):
    await send_notification(order)

results = await emit_async("order.placed", order_data)

# Remove listeners
off("user.created", send_welcome_email)  # remove specific
off("user.created")                       # remove all for event
```

### Background Tasks — Periodic background work in the server event loop

Register callbacks that run periodically in the asyncio event loop. No threads, no separate processes — tasks run cooperatively alongside HTTP request handling.

```python
from tina4_python.core.server import background

# Process queue jobs every 2 seconds
queue = container.get("queue")
background(lambda: process_orders(queue), interval=2.0)

# Health check every 30 seconds
async def check_health():
    api = Api("https://api.example.com")
    result = api.get("/health")
    if result["error"]:
        Log.warning("Health check failed")

background(check_health, interval=30.0)
```

**Never use `threading.Thread` for periodic work.** Use `background()` instead — it integrates with the server lifecycle, handles errors gracefully, supports both sync and async callbacks, and cancels cleanly on shutdown.

```python
background(callback: callable, interval: float = 1.0) -> BackgroundTask
background_task_count() -> int          # currently-REGISTERED tasks
stop_all_background_tasks() -> int      # stop + deregister all; returns how many

# The returned handle stops ONE task and DEREGISTERS it — a stopped task never
# stays in the registry, so background_task_count() always reflects what is
# actually running. Works before the server starts (drops the registration) and
# while it runs (also cancels the ticking task). Idempotent: a second stop() is a
# safe no-op returning False. Mirrors Ruby's Tina4::Background.stop_task(task)
# and Node's handle.stop().
task = background(check_health, interval=30.0)
task.stop()   # -> True the first time, False thereafter
```

### AI Integration — AI assistant context scaffolding

Detect AI coding tools in a project and install framework-aware context files.

```python
from tina4_python.ai import detect_ai, install_context, status_report

# Detect which AI tools are present
tools = detect_ai()
# [{"name": "claude-code", "description": "Claude Code (Anthropic CLI)", "installed": True}, ...]

# Install context files for all detected tools
created_files = install_context()       # all known tools (default)
created_files = install_context(tools=["claude-code", "cursor"])  # specific tools

# Human-readable detection report
print(status_report())
```

Supports: Claude Code, Cursor, GitHub Copilot, Windsurf, Aider, Cline, OpenAI Codex CLI.

### Response Cache — In-memory GET response caching

LRU cache middleware for GET responses with configurable TTL.

The cache never keeps an entry longer than the response's own freshness lifetime (RFC 9111 s4.2.1:
`s-maxage`, then `max-age`, then `Expires`), and does not store a response that is stale on arrival
(`max-age=0`, `s-maxage=0`, `Expires: 0` or any invalid `Expires`), whatever `public` or `must-revalidate` says.
A response to a request carrying `Authorization` is still stored only with `public`, `s-maxage` or
`must-revalidate` (ADR-0020).

```python
from tina4_python.cache import ResponseCache, cache_stats, clear_cache

# As middleware on a route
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

# Check cache stats
stats = cache_stats()  # {"hits": 42, "misses": 7, "size": 15}

# Flush all cached entries
clear_cache()
```

Environment variables:
- `TINA4_CACHE_BACKEND` — backend for the response/KV cache. One of `memory` (default), `file`, `redis`, `valkey`, `memcached`, `mongodb`, `database`.
- `TINA4_CACHE_URL` — connection string for `redis`/`valkey`/`memcached`/`mongodb`, OR a SQL URL for `database` (falls back to `TINA4_DATABASE_URL`).
- `TINA4_CACHE_USERNAME` / `TINA4_CACHE_PASSWORD` — credentials (mirrors `TINA4_DATABASE_USERNAME`/`_PASSWORD`); may also be embedded in `TINA4_CACHE_URL` (`redis://user:pass@host`, `redis://:pass@host`, `mongodb://user:pass@host`). memcached is unauthenticated.
- `TINA4_CACHE_TTL` — default TTL in seconds (default: 60)
- `TINA4_CACHE_MAX_ENTRIES` — max cached entries (default: 1000)
- `TINA4_CACHE_DIR` — directory for the `file` backend (default: `data/cache`)

**Graceful fallback**: if a configured backend's driver is missing or the service/credentials are unreachable or wrong, the cache logs a warning and falls back to the **file** backend — a real persistent cache, never a silent no-op. Once running, a Redis/Valkey operation (get, set, delete, clear, stats) that meets a backend error stays fail-open and logs `Cache <op> failed; serving fail-open (backend error swallowed)`, at most once per operation per 60 seconds, the next line counting the ones held back (ADR-0024).

### DI Container — Lightweight dependency injection

Thread-safe container with transient and singleton registrations.

```python
from tina4_python.container import Container

container = Container()

# Transient — new instance on every get()
container.register("mailer", lambda: MailService())

# Singleton — created once, memoised
container.singleton("db", lambda: Database("sqlite:///app.db"))

# Resolve
mailer = container.get("mailer")   # new instance each call
db     = container.get("db")       # same instance every call

# Check registration
container.has("db")       # True
container.has("missing")  # False

# Clear all registrations
container.reset()
```

### Error Overlay — Rich debug error pages

Renders a syntax-highlighted HTML error page with stack trace, source context, request details, and environment info when an unhandled exception occurs.

```python
from tina4_python.debug.error_overlay import render_error_overlay, is_debug_mode

try:
    handler(request, response)
except Exception as exc:
    if is_debug_mode():
        html = render_error_overlay(exc, request)   # dev only
```

- Activated when `TINA4_DEBUG` is `true`; the caller gates it on `is_debug_mode()`
- Dev-only: the production 500 is NOT rendered here — the server dispatch renders `errors/500.twig` with an empty `error_message` (CWE-209), so the exception detail stays in the server log only
- Sensitive request fields (Authorization / Cookie / Set-Cookie headers and password-like body/param keys) are redacted even in the overlay, the frame count is capped, and the caller guards the render, so a broken overlay or a recursive stack still yields a bounded, safe 500
- Shows: exception type/message, full stack trace with source code, request details, environment info

### HtmlElement — Programmatic HTML builder

Build HTML without string concatenation. Supports all HTML tags, void tags, builder pattern, and auto-escaping.

```python
from tina4_python.HtmlElement import HTMLElement, add_html_helpers

# Direct construction
el = HTMLElement("div", {"class": "card"}, ["Hello"])
str(el)  # <div class="card">Hello</div>

# Builder pattern via __call__
page = HTMLElement("div")(
    HTMLElement("h1")("Title"),
    HTMLElement("p")("Content"),
)

# Dict arguments merge as attributes
el = HTMLElement("a")({"href": "/home", "class": "link"}, "Home")

# Void tags render correctly (no closing tag)
HTMLElement("br")       # <br>
HTMLElement("img", {"src": "logo.png"})  # <img src="logo.png">

# Helper functions — injects _div(), _p(), _a(), _span(), etc. into namespace
add_html_helpers(globals())
html = _div({"class": "card"},
    _h1("Title"),
    _p({"class": "text-muted"}, "Description"),
    _a({"href": "/more"}, "Read more"),
)
```

### Inline Testing — Decorator-based test assertions

Attach test assertions directly to functions. Tests run via CLI or programmatically.

```python
from tina4_python.Testing import tests, expect_equal, expect_raises, expect_true, expect_false

@tests(
    expect_equal((5, 3), 8),
    expect_equal((0, 0), 0),
    expect_raises(ValueError, (None,)),
    expect_true((1, 1)),
)
def add(a, b=None):
    if b is None:
        raise ValueError("b required")
    return a + b

# Run all decorated tests
from tina4_python.Testing import run_all
results = run_all(quiet=False, failfast=False)
# {"passed": 3, "failed": 0, "errors": 0, "details": [...]}
```

Available builders: `expect_equal(args, expected)`, `expect_raises(exception_class, args)`, `expect_true(args)`, `expect_false(args)`. They are DESCRIPTORS (they record an expectation for the runner), deliberately named apart from the xUnit `assert_*` in `tina4_python.test` so the two surfaces never collide.

Run from CLI:
```bash
uv run tina4python test   # Discovers @tests in src/**/*.py
```

## Key Architecture

- Routes auto-discovered from `src/routes/`
- ORM: subclass `ORM`; columns are field objects from `tina4_python.orm` (`StringField`, `IntegerField`, `FloatField`, `BooleanField`, `DateTimeField`, `ForeignKeyField(to=...)`) — NOT `FieldTypes`
- Templates use Jinja2/Twig syntax
- Zero external dependencies — stdlib only for all core features
- Routes via `tina4_python.core.router` (get, post, put, delete, noauth, secured, cached, max_body_size, template)
- Server via `tina4_python.core.server` (run, resolve_config)
- Database via `tina4_python.database` (URL-based: sqlite:///, postgresql://, mysql://, etc.)
- ORM via `tina4_python.orm` (ORM, Field, bind_database)
- Template engine via `tina4_python.frond` (Frond — Jinja2/Twig-compatible, replaces Template)
- JWT auth via `tina4_python.auth` (zero-dep HMAC-SHA256, password hashing via PBKDF2)
- Queue via `tina4_python.queue` (file-backed by default, zero deps)
- WebSocket via `tina4_python.websocket` (RFC 6455, asyncio-based). WebSocket backplane for scaling broadcast across instances via Redis or NATS pub/sub — **wired for real**: each `broadcast`/`broadcast_all`/`broadcast_to_room` delivers to LOCAL connections first (resilient — a dead/slow client is logged + pruned, never aborting the rest), then publishes an envelope `{src,kind,exclude,room,path,+text|b64}` to the shared channel `tina4:ws`; a sibling instance's backplane listener relays it to its own LOCAL connections only (origin guard drops the instance's own echo by `src`; the relay never re-publishes — no cluster loop). Lazily started on first broadcast (best-effort — a backplane failure logs + degrades to local-only, never crashes a broadcast). Configured via `TINA4_WS_BACKPLANE` (`redis` or `nats`) and `TINA4_WS_BACKPLANE_URL`. **Security**: origin allow-list via `TINA4_WS_ALLOWED_ORIGINS` (comma-separated; empty/unset = allow all — non-breaking; set = reject mismatched/missing Origin 403 on every upgrade path). **Idle reaper**: `TINA4_WS_IDLE_TIMEOUT` (seconds; 0/unset = disabled) closes connections idle past the timeout. (Per-route WS auth is a deliberate follow-up — the origin allow-list is the shipped control.) Rooms API: `ws.join_room(name)`, `ws.leave_room(name)`, `ws.rooms`, `ws.broadcast_to_room(name, msg)`, `mgr.room_count(name)`, `mgr.get_room_connections(name)`, `mgr.broadcast_to_room(name, msg, exclude=None)`. SSE/`response.stream()` hardened: a client disconnect cancels the generator cleanly and a generator error mid-stream is logged + ends cleanly (worker never crashes).
- API client via `tina4_python.api` (urllib-based, zero deps)
- Swagger via `tina4_python.swagger` (OpenAPI 3.0.3 generator)
- GraphQL via `tina4_python.graphql` (recursive-descent parser, ORM auto-generation)
- WSDL/SOAP via `tina4_python.wsdl` (SOAP 1.1 with auto WSDL generation)
- Migrations via `tina4_python.migration` (SQL-file-based with tracking)
- Sessions via `tina4_python.session` (File, Database backends). `TINA4_SESSION_SAMESITE` env var controls SameSite attribute (default: Lax)
- Auto-CRUD via `tina4_python.crud` (AutoCrud — REST from ORM models)
- Seeder via `tina4_python.seeder` (FakeData, seed_table)
- i18n via `tina4_python.i18n` (I18n — JSON-based translations)
- Background tasks via `background()` — cooperative periodic callbacks in the asyncio event loop (no threads)
- Event system via `tina4_python.core.events` (observer pattern, async support)
- AI context scaffolding via `tina4_python.ai` (Claude, Cursor, Copilot, etc.)
- Response caching via `tina4_python.cache` (LRU, TTL, middleware)
- DI container via `tina4_python.container` (transient + singleton)
- Structured logging via `tina4_python.debug` (Log — rotation, JSON/human output)
- Debug error overlay via `tina4_python.debug.error_overlay`
- Inline testing via `tina4_python.Testing` (decorator-based assertions)
- HTML builder via `tina4_python.HtmlElement` (programmatic HTML generation)
- Messenger via `tina4_python.messenger` (.env driven, SMTP/IMAP)
- Realtime collaboration via `tina4_python.realtime` — call `realtime(features=[...])` in `app.py` before `run()` to mount a zero-dependency control plane. Features: `calls` (WebRTC signalling relay + self-describing ICE config; media is peer-to-peer mesh, Tina4 relays only the offer/answer/ICE handshake), `chat` (framework-owned ORM channels/messages, secured chat WebSocket with presence/typing/read receipts, history endpoint), `files` (uploads through a pluggable `StorageBackend`). Paths are convention-based, overridable via `prefix`, and the client discovers resolved paths from the config endpoint so client and server cannot drift. Env: `TINA4_RTC_BACKEND`, `TINA4_RTC_STUN_URLS`, `TINA4_RTC_TURN_URL`, `TINA4_RTC_TURN_SECRET`, `TINA4_RTC_TURN_TTL`
- File storage via `tina4_python.realtime.storage` — `TINA4_STORAGE_BACKEND` selects `local` (default, zero-dependency filesystem, `TINA4_STORAGE_DIR`) or `s3` (opt-in S3/MinIO, zero-dependency — Tina4's own stdlib SigV4 client, no driver to install; configured by `TINA4_STORAGE_URL`/`_KEY`/`_SECRET`/`_BUCKET`/`_REGION`). `S3Storage` issues presigned GET URLs so large blobs stream straight from object storage instead of through the app; `LocalStorage` returns `None` for `url()` and is served by the permissioned download route. An `s3` backend that cannot be built (for example, no `TINA4_STORAGE_BUCKET`) logs why and falls back to local — a real persistent store, never a silent no-op
- SQL Translation via `tina4_python.database.adapter` (cross-engine SQL portability + query cache)
- CLI scaffolding: `tina4 generate model/route/migration/middleware`. `tina4python` is the Python package's own CLI; the `tina4` client forwards `generate` to it.
- Production server auto-detection: `tina4python serve --production` (auto-installs uvicorn)
- Frond pre-compilation for 2.8x template render improvement (clear_cache method)
- DB query caching: request-scoped auto cache **off by default — opt-in via `TINA4_AUTO_CACHING=true`** (TTL `TINA4_AUTO_CACHING_TTL=5`) dedupes identical reads within a request and flushes on any write. It ships OFF because a request-scoped cache can hand back pre-write state in a read-after-write (e.g. `SELECT MAX(id)` right before an `INSERT` in the same request → duplicate keys / stale grids); turn it on per-app for read-heavy endpoints. Persistent cross-request cache is also opt-in via `TINA4_DB_CACHE=true` (TTL `TINA4_DB_CACHE_TTL=30`). The persistent DB cache routes through the same unified backend set via `TINA4_DB_CACHE_BACKEND` (memory/file/redis/valkey/memcached/mongodb/database) + `TINA4_DB_CACHE_URL`, so multiple instances share one cache with global write-invalidation. `cache_stats()` reports `mode` (request/persistent/off) and `backend`, `cache_clear()`
- ORM relationships: `has_many`, `has_one`, `belongs_to` with eager loading (`include=`)
- Queue backends: file (default), RabbitMQ, Kafka, MongoDB — configured via env vars. **Reservation/visibility timeout** (file + MongoDB): a popped job is reserved for `TINA4_QUEUE_VISIBILITY_TIMEOUT` seconds (default 300; `Queue(visibility_timeout=)`; `<= 0` disables) — if the consumer dies before `complete()`/`fail()`, the next `pop()` reclaims it (incrementing `attempts`, dead-lettering past `max_retries`), so a crashed/evicted consumer never strands a job. RabbitMQ/Kafka delegate redelivery to the broker.
- Cache backends: unified set across response/KV and persistent DB cache — `memory` (default), `file`, `redis`, `valkey`, `memcached`, `mongodb`, `database` — selected via `TINA4_CACHE_BACKEND` (+ `TINA4_CACHE_URL`/credentials); falls back to the file backend if a backend is unreachable
- Session backends: file, Redis, Valkey, MongoDB, database
- QueryBuilder with NoSQL/MongoDB support (`to_mongo()`)
- WebSocket backplane (Redis/NATS pub/sub) for horizontal scaling — wired into the live broadcast path with origin-guard + local-first delivery (see the WebSocket bullet); WS origin allow-list + idle reaper
- SameSite=Lax default on session cookies (`TINA4_SESSION_SAMESITE`)
- `tina4 deploy docker` generates Dockerfile and .dockerignore
- Demos: none ship with the framework. They live in tina4stack/tina4-demos (`python/` folder), and the welcome page links to them (see `demos/README.md`)
- Race-safe `get_next_id()` with atomic sequence table (`tina4_sequences`) for SQLite/MySQL/MSSQL; PostgreSQL auto-creates sequences; Firebird creates `GEN_<TABLE>_ID` on first use seeded from `MAX(pk)`, so a table that already holds rows never gets back an id it has
- Frond template engine optimizations: pre-compiled regexes, lazy loop context (copy-on-write), filter chain caching, path split caching, inline common filters (11-15% speedup)
- SSE/Streaming via `response.stream()` — Server-Sent Events support for real-time data push. Pass an async generator; framework handles chunked transfer encoding, `text/event-stream` content type, and connection keep-alive
- MCP server (`tina4_python.mcp`): built-in dev tools auto-start when MCP is a capability of the deployment. Developer API: `McpServer`, `@mcp_tool`, `@mcp_resource`. JSON-RPC 2.0 over SSE. **Security is a two-layer gate (v3.13.40):** `is_enabled()` is a pure capability gate (explicit `TINA4_MCP` wins, else `TINA4_DEBUG`; host-independent), and `is_request_allowed(remote_ip, has_valid_token)` authorises each request on the RAW socket peer (`request.remote_ip`, never X-Forwarded-For): loopback always; a remote caller needs `TINA4_MCP_REMOTE=true` AND a token matching `TINA4_MCP_TOKEN` (sent as Authorization Bearer / X-MCP-Token). When `TINA4_MCP_TOKEN` is unset the MCP transport alone keeps its documented `TINA4_API_KEY` fallback (ADR-0082 s4); the other `/__dev` routes never accept the API key (ADR-0078). With no token configured at all, remote is always denied. Every `/__dev` request (reads too), the MCP endpoints and the `/__dev_reload` socket also require a loopback Host (`localhost`, `127.0.0.1`, `[::1]` or `TINA4_HOST`) and refuse `Sec-Fetch-Site: same-site`/`cross-site` (ADR-0078). `/health` omits `version` outside debug. All MCP surfaces (REST shim, JSON-RPC, SSE) 404 a disallowed caller. `database_query` is SELECT/WITH-only and rejects stacked statements; the file tools are sandboxed to the project root. `is_localhost()` is informational only, not the gate. **`TINA4_DEV_ALLOWED_PEERS`** (opt-in, default none) is a comma-separated IP/CIDR allow-list of RAW socket peers (v4/v6, never a forwarded header) admitted to `/__dev` - the documented way to reach the dashboard from a Docker dev box whose requests arrive from the container-network gateway, e.g. `172.16.0.0/12` (#279). `/__dev/toolbar.css` and `/__dev/toolbar.js` are static and always load; a viewer the gate would refuse gets no toolbar injected
- Tests: 6,088 passing, 0 failures, **0 skipped** — measured 2026-09-17 on the lab (Ubuntu 24.04.4 LTS x86_64, Python 3.13.13, live services, `TINA4_REQUIRE_SERVICES=1`, 604s, run as root). **Firebird is NOT excluded.** The lab provisions a live Firebird 5 (`firebirdsql/firebird:5` on :3050, `TINA4_TEST_FIREBIRD_URL`) and those tests run. What IS deliberate is that GitHub's main `test` job does not provision Firebird: it DESELECTS every Firebird case (the `firebird` marker, applied in `tests/conftest.py`) and the dedicated `firebird` job runs exactly those, so CI runs each one and no CI job reports a skip (every leg is checked by `scripts/assert_no_skips.py`). Those are two different things and this line used to conflate them into "excluded by design", which read as "the Firebird tests do not run" — they do. **Nothing skips any more.** Reaching 0 skips now also needs the graph engines (Neo4j, Memgraph, ArangoDB, Ultipa, wired via `TINA4_TEST_NEO4J_URL`/`_MEMGRAPH_URL`/`_ARANGO_URL`/`_ULTIPA_URL` + the `graph` extra) and the lab Keycloak OIDC realm (`TINA4_REQUIRE_OIDC=1`), both added after the August baseline; without them `test_graph.py` (Feature 139) and the real OIDC contract test skip. The last skip was `tests/test_session_backend_failure.py` `[needs:no-dac-override]`: the suite runs as root, root holds `CAP_DAC_OVERRIDE`, so a write went straight through a 0400 file and no real `EACCES` was reachable — and as root the second `save()` returned `True`, so that skip was hiding a FAILING assertion, not merely an unrunnable one. The test now stops being root for the length of the failing write (`os.seteuid` to `nobody`; the saved uid stays 0, so a `finally` always restores it) and the kernel raises the genuine errno-13 the test asserts. Two parts of that are load-bearing: the log directory is handed to the same uid, because dropping the uid otherwise denies `Log.error` as well and the EACCES under test goes unrecorded (`_LogWriter.write` swallows `OSError` unless `TINA4_LOG_STRICT`); and the fixture root is its own 0755 `mkdtemp` rather than `tmp_path`, whose 0700 root-owned parents make every denial a directory traversal, which would pass for the wrong reason. Re-measure with `.venv/bin/python -m pytest tests/ -q` and quote the summary line, never the exit code
- Version: 3.13.173

## Links

- Website: https://tina4.com
- GitHub: https://github.com/tina4stack/tina4-python

## Tina4 Maintainer Skill
Always read and follow the instructions in .claude/skills/tina4-maintainer/SKILL.md when working on this codebase. Read its referenced files in .claude/skills/tina4-maintainer/references/ as needed for specific subsystems.

## Tina4 Developer Skill
Always read and follow the instructions in .claude/skills/tina4-developer-python/SKILL.md when building applications with this framework. Read its referenced files in .claude/skills/tina4-developer-python/references/ as needed.

## Tina4-js Frontend Skill
Always read and follow the instructions in .claude/skills/tina4-js/SKILL.md when working with tina4-js frontend code. Read its referenced files in .claude/skills/tina4-js/references/ as needed.

## The Uniform Plan (cross-framework audit + consolidations)

Tina4 is one framework in four languages, so the feature-by-feature audit and the
contract-fixture consolidations live in ONE framework-agnostic place, not per
repo: **`tina4-documentation/plan/v3/`** (the `tina4-documentation` repo, `main`
branch). Cite plan docs by repo-prefixed path.

- `plan/v3/98-feature-audit.md` - the master audit tracker: audit every feature,
  pick the best implementation (ADR-0004 "best implementation prevails"), park a
  plan. Planning first; implementation follows per feature.
- `plan/v3/features/NNN-*.md` - one parked plan per feature: the chosen pattern,
  the methodology, and the tests to write.
- `plan/v3/fixtures/*_contract.json` + `plan/v3/CONTRACT-MAP.md` - the executable
  consolidations. The SAME bytes drive the contract runners in all four
  frameworks, mapped feature -> fixture -> ADR -> proven/owed.
- `plan/v3/DECISIONS.md` + `plan/v3/decisions/` - the ADR log. Consult it before
  changing any cross-framework contract, and supersede an ADR explicitly rather
  than silently. `MASTER-SPEC.md` is the feature source-of-truth, but its NUMBERS
  are stale; the fixtures, `CONTRACT-MAP.md`, and
  `scripts/audit-contract-fixtures.py` carry current truth.

This repo's own `plan/` holds LANGUAGE-SPECIFIC task plans (`PARITY.md`,
`SCAFFOLDING.md`, `TESTS.md`, `AI-CONTEXT.md`, and per-task files). The
CROSS-framework audit and consolidation work is the central plan above.

**To advance a feature (the update loop):** pick the next feature from the parity
backlog -> MEASURE all four side by side (assume no parity; no mocks, real
services on the lab) -> DECIDE the best implementation, writing or superseding an
ADR when the contract changes -> write the executable
`fixtures/<feature>_contract.json` and fix the divergences in ALL FOUR with named
positive and negative regressions -> flip owed->proven, run
`scripts/audit-contract-fixtures.py`, and update the `CONTRACT-MAP.md` row from
those counts -> verify yourself at HEAD on the lab -> ship `feature/release<ver>`
-> `v3` -> tag. Pushing plan edits into tina4-documentation is a MERGE, never a
rebase (the subtree graft + the PDF-sync bot).

## First Principle: Documentation Matches Code Reality

**This rule overrides everything else in this file.**

Every command, env var, method, class, or feature mentioned in any
documentation file (`*.md` in this repo, or any tina4-book chapter,
or `tina4-documentation/docs/`) MUST exist in code. No exceptions.
No "we'll build it later" entries. No Laravel/Rails-style commands
that look right but don't exist. No env vars that the framework
doesn't actually read.

When you add a doc reference, add the implementation in the same PR.
When you remove a feature, remove every doc reference in the same PR.
When you find drift, fix it both ways: build the real thing OR delete
the doc.

The `tina4-documentation/scripts/audit-truth.py` script is the source
of truth. It runs as a CI gate (`audit-truth.yml`) on every PR — the
build fails on CLI drift. Run it locally before pushing if you've
touched docs:

```bash
cd /path/to/tina4-documentation
python3 scripts/audit-truth.py --strict
```

If you're unsure whether something exists, run `tina4 <command> --help`
or grep the framework source. Don't guess.
