# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Server — ASGI server with graceful shutdown and health check.
"""
Zero-dependency ASGI application + built-in dev server.

    from tina4_python.core import run
    run()  # Starts on localhost:7146
"""
import json
import os
import re
import sys
import signal
import asyncio
import contextvars
import importlib
import inspect
import threading
import time
import uuid
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path

from tina4_python.core.request import (
    Request,
    PayloadTooLarge,
    _resolve_limit,
    max_upload_size,
    scope_raw_path,
)
from tina4_python.core.response import Response, _is_compressible, unsafe_header_reason
from tina4_python.core.router import Router
from tina4_python.core.middleware import (
    CorsMiddleware, RateLimiter, SecurityHeadersMiddleware, resolve_cors_policy,
)
from tina4_python.debug import Log, set_request_id, get_request_id, sanitize_request_id, clear_request_id
from tina4_python import __version__

# Middleware singletons — created once on import
_cors = CorsMiddleware()
# The global limiter (ADR-0049): the dispatcher's stage delegates to the one
# coordinator in core/rate_limiter.py. Kept as a module name for code that
# resets it; importing never reads (or rejects) the environment.


class _GlobalLimiterHandle:
    """``server._rate_limiter``: the global policy's limiter, built on first use."""

    def __getattr__(self, name):
        return getattr(RateLimiter._shared(), name)

    @staticmethod
    def reset() -> None:
        """Empty the global buckets, without reading (or rejecting) the environment."""
        from tina4_python.core import rate_limiter
        if rate_limiter._coordinator is not None:
            rate_limiter._coordinator.store.reset()


_rate_limiter = _GlobalLimiterHandle()


def _refresh_rate_limit_from_env() -> None:
    """Read and check the rate-limit policy once, at startup (run(), asgi(), TestClient).

    Raises ``RateLimitConfigError`` naming the setting when TINA4_RATE_LIMIT,
    TINA4_RATE_WINDOW, TINA4_RATE_LIMIT_URL or TINA4_TRUSTED_PROXIES holds a
    value that cannot work, when memory:// would be shared by several workers,
    or when the shared provider does not answer.
    """
    from tina4_python.core.rate_limiter import load_policy
    load_policy()


def _refresh_cors_from_env() -> None:
    """Resolve the one CORS policy and put it into the CORS singleton (ADR-0048).

    ``_cors`` is built at import, before any entry point loads ``.env``, so
    every entry point that loads ``.env`` (``run()``/``asgi()`` via
    ``_bootstrap_application``, and ``TestClient``) calls this afterwards. The
    six TINA4_CORS_* settings are validated here: a value that cannot work
    raises ``CorsConfigError`` naming the setting, so the server never starts
    with it. Nothing reads the environment for CORS after this.

    The instance is updated in place, so a reference held elsewhere stays
    current. Only a plain ``CorsMiddleware`` that is exactly as it was built
    is touched; anything else is left as it is: a subclass, or an instance
    changed by hand. The settings are validated either way.
    """
    policy = resolve_cors_policy()
    if type(_cors) is not CorsMiddleware:
        return
    as_built = getattr(_cors, "_as_built", None)
    if as_built is None or {k: v for k, v in vars(_cors).items() if k != "_as_built"} != as_built:
        return
    _cors.__dict__.update(vars(CorsMiddleware(policy)))


# ContextVar to signal that the current request is being served on the AI dev port
_ai_port_ctx: contextvars.ContextVar[bool] = contextvars.ContextVar("_ai_port_ctx", default=False)

# Uptime lives in tina4_python.core.health on a MONOTONIC clock (ADR-0046).

# ── Background tasks registry ────────────────────────────────────────────
_background_tasks: list["BackgroundTask"] = []
# The registry is read from the event loop and written from user code (which may
# be on another thread), and stop() is a search-then-delete — not atomic under
# the GIL. One lock guards every mutation.
_background_lock = threading.Lock()


class BackgroundTask:
    """Handle for one registered background task.

    Returned by :func:`background`. Call :meth:`stop` to end the task AND remove
    it from the registry — a stopped task is never left behind, so
    :func:`background_task_count` always reports what is actually running.

    Mirrors Node's ``background()`` handle (``handle.stop()``) and Ruby's
    ``Tina4::Background.stop_task(task)``.
    """

    __slots__ = ("callback", "interval", "stopped", "_runner")

    def __init__(self, callback, interval: float):
        self.callback = callback
        self.interval = float(interval)
        self.stopped = False
        # The asyncio.Task ticking this callback, once the server loop has
        # started it. None while the task is registered but not yet running.
        self._runner = None

    def stop(self) -> bool:
        """Stop this task and deregister it.

        Works whether or not the server is running: before start it simply
        leaves the registry, and once ticking it also cancels its runner.

        Idempotent — a second call is a safe no-op.

        Returns:
            True if this call removed the task, False if it was already gone.
        """
        removed = False
        with _background_lock:
            # Identity, not equality: only THIS handle goes, never a sibling
            # that happens to hold the same callback and interval.
            for index, registered in enumerate(_background_tasks):
                if registered is self:
                    del _background_tasks[index]
                    removed = True
                    break

        self.stopped = True
        runner, self._runner = self._runner, None
        if runner is not None and not runner.done():
            runner.cancel()
        return removed


def background(callback, interval: float = 1.0) -> BackgroundTask:
    """Register a background task that runs periodically in the server event loop.

    Matches PHP's $app->background(fn, interval) pattern.

    Args:
        callback: Function to call (sync or async, no arguments).
        interval: Seconds between invocations (default: 1.0).

    Returns:
        A BackgroundTask handle — call ``.stop()`` to end and deregister it.
    """
    task = BackgroundTask(callback, interval)
    with _background_lock:
        _background_tasks.append(task)
    return task


def background_task_count() -> int:
    """Number of REGISTERED background tasks (stopped ones are already gone)."""
    with _background_lock:
        return len(_background_tasks)


def stop_all_background_tasks() -> int:
    """Stop and deregister every background task. Returns how many were stopped.

    Each task deregisters itself, so there is no blanket ``clear()``: clearing
    would also drop a task registered while this was running, leaving it ticking
    but invisible in the registry.
    """
    with _background_lock:
        snapshot = list(_background_tasks)
    return sum(1 for task in snapshot if task.stop())


# ── Graceful shutdown (ADR-0047) ─────────────────────────────────────────
# The budget, the six-state coordinator and the LIFO hooks live in
# tina4_python.core.shutdown. TINA4_SHUTDOWN_TIMEOUT is the TOTAL budget: the
# drain gets timeout - reserve, cleanup a guaranteed min(5s, timeout/4). A bad,
# zero or negative value stops the boot (see _bootstrap_application).
from tina4_python.core.shutdown import (  # noqa: E402
    DEFAULT_TIMEOUT_SECONDS as DEFAULT_SHUTDOWN_TIMEOUT,
    ShutdownConfigError,
    coordinator as _shutdown_coordinator,
    drain_whole_seconds,
    resolve_budget,
)


def _close_bound_databases() -> int:
    """Close every ORM-bound database connection. Returns how many were closed.

    Shutdown must hand the connections back rather than let the OS reap them —
    a pooled server that never closes leaves the DB counting phantom clients
    until its own idle timeout. Mirrors Ruby's ``Tina4::Shutdown``. A close
    failure is logged and never fatal: the process is going away regardless.
    """
    from tina4_python.orm import model as orm_model

    unique = []
    for db in [orm_model._database, *orm_model._databases.values()]:
        # Identity, not equality — a Database has no __eq__ and two handles to
        # the same file are still two connections to close.
        if db is not None and not any(db is seen for seen in unique):
            unique.append(db)

    closed = 0
    for db in unique:
        try:
            db.close()
            closed += 1
        except Exception as exc:  # noqa: BLE001 — shutdown must not fail here
            Log.error(f"Error closing database on shutdown: {exc}")
    if closed:
        Log.info(f"Database connections closed ({closed})")
    return closed


def _close_logging() -> None:
    """The last framework resource to close: the final record, then the sinks.

    Graceful shutdown owns the final call to reset() (Decision 24 / LOG-I02):
    flush and close owned sinks AFTER the shutdown records, exactly once.
    """
    Log.info("Server stopped.")
    Log.reset()


def _register_framework_closeables(executor=None) -> None:
    """Hand the framework's own resources to the coordinator (ADR-0047).

    They close in reverse registration order after the application hooks, so
    a hook still has its database; logging is pinned last so every step before
    it can still log.
    """
    _shutdown_coordinator.register_closeable("logging", _close_logging, logging=True)
    _shutdown_coordinator.register_closeable("databases", _close_bound_databases)
    if executor is not None:
        _shutdown_coordinator.register_closeable(
            "background-executor", lambda: executor.shutdown(wait=False, cancel_futures=True))


def _start_background_tasks(executor, shutdown) -> list:
    """Start an asyncio runner for every registered task. Called once by _serve.

    Each runner is bound to its handle so ``BackgroundTask.stop()`` can cancel a
    task that is already ticking, not merely deregister one that never started.
    """
    with _background_lock:
        # Never iterate the live list — a concurrent stop() mutates it.
        snapshot = list(_background_tasks)

    runners = []
    for task in snapshot:
        if task.stopped:
            continue  # stopped between registration and server start
        runner = asyncio.create_task(
            background_tick_loop(task.callback, task.interval, executor, shutdown)
        )
        task._runner = runner
        # A stop() that landed while the runner was being created must still win,
        # or the task would tick on with nothing holding a reference to cancel it.
        if task.stopped:
            runner.cancel()
            continue
        runners.append(runner)
    return runners


def _spin_up_background_tasks(shutdown):
    """Build the shared thread-pool executor and start every registered task.

    Returns ``(executor, runners)`` so the caller can cancel the runners and
    shut the pool down on stop. This is the ONE place background tasks are
    started, called by BOTH the built-in dev server (``_serve``) AND the
    production ASGI lifespan (``app``) — so ``background()`` actually runs under
    uvicorn/hypercorn/granian, not only the built-in loop. Before this, the
    lifespan started nothing, so a task scheduled via ``background()`` was a
    SILENT NO-OP in the common production deployment (BG-PY-PROD-NOOP).

    ``max_workers`` is one per registered task (floor 2) — sound only because a
    task never overlaps itself (see ``background_tick_loop``), so the pool
    cannot be starved by a slow sync callback.
    """
    import concurrent.futures

    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(background_task_count(), 2),
        thread_name_prefix="tina4_bg",
    )
    runners = _start_background_tasks(executor, shutdown)
    return executor, runners


async def background_tick_loop(callback, interval: float, executor, shutdown):
    """Run one registered background task on its interval until shutdown.

    A task NEVER overlaps itself: each run is awaited to completion before the
    interval sleep and the next tick. That is the only sound reading of an
    interval scheduler, and it is what makes the one-worker-per-task pool sizing
    in `_serve` safe.

    Args:
        callback: The registered callable (sync or async, no arguments).
        interval: Seconds to sleep between runs.
        executor: ThreadPoolExecutor used for sync callbacks.
        shutdown: asyncio.Event that ends the loop when set.
    """
    timeout = max(interval * 2, 5.0)
    loop = asyncio.get_running_loop()
    while not shutdown.is_set():
        try:
            if asyncio.iscoroutinefunction(callback):
                # A coroutine IS cancellable, so the timeout really interrupts it.
                await asyncio.wait_for(callback(), timeout=timeout)
            else:
                # Run sync callback in a thread pool — never blocks the event loop.
                #
                # A callable already running in a ThreadPoolExecutor CANNOT be
                # cancelled: Future.cancel() returns False once it has started and
                # there is no way to interrupt the thread. So this must NOT use
                # wait_for() — that abandons the wrapper future while the thread
                # keeps running, and the next tick then starts a SECOND copy
                # alongside the first (silent double-execution of a slow sweep,
                # with every later tick piling on another). Wait for the run to
                # finish and only WARN about the overrun.
                fut = loop.run_in_executor(executor, callback)
                done, _pending = await asyncio.wait({fut}, timeout=timeout)
                if not done:
                    Log.warning(
                        f"Background task is still running after {timeout:.1f}s. "
                        f"The next run is deferred until it finishes (a running sync "
                        f"task cannot be interrupted). Use non-blocking calls "
                        f"(e.g. queue.pop() instead of queue.consume())."
                    )
                await fut  # never overlap; re-raises the callback's error
        except asyncio.TimeoutError:
            Log.warning(
                f"Background task exceeded {timeout:.1f}s timeout and was interrupted. "
                f"Use non-blocking calls (e.g. queue.pop() instead of queue.consume())."
            )
        except Exception as e:
            Log.error(f"Background task error: {e}")
        await asyncio.sleep(interval)


# module_name → source-file mtime at the last (re)import. Drives the
# changed-file detection in ``_auto_discover``: a file whose mtime is newer
# than the recorded value is re-executed in place, so editing an existing
# route hot-reloads on /__dev/api/reload without a server restart. Files we
# have never imported are absent from the map.
_discovered_mtimes: dict[str, float] = {}


def _cascade_reload_dependents(reloaded: str, root_pkg: str, visited: set[str]) -> None:
    """After re-importing ``reloaded``, re-import any other in-scope module that
    still holds a stale ``from <reloaded> import Foo`` reference.

    Fixes https://github.com/tina4stack/tina4-python/issues/102 (hot reload
    does not re-register ORM field metadata). Root cause: ``_auto_discover``
    reloads the CHANGED module (say ``src.orm.Todo``) by ``del sys.modules[.]``
    + ``importlib.import_module(.)``, which builds a fresh class object. But a
    route module that did ``from src.orm.Todo import Todo`` at ITS first import
    captured a reference to the OLD class, and unless that module ALSO
    re-executes, its ``Todo(...)`` call still uses the old class -- with the
    old ``_fields`` -- so a newly added column is silently absent from
    ``to_dict()`` output. The DATA is written to the DB correctly (the ORM
    knows the field via the new class), and the API just lies about it.

    Detection: for every in-scope module already in ``sys.modules``, walk its
    namespace and look for any attribute whose ``__module__`` matches the
    reloaded module's name. That's the fingerprint of a ``from X import Y``
    binding into an unchanged file. Re-import that file so its ``from`` binds
    to the fresh class. Recurse (a dependent may itself be depended on).

    Bounded to the discovery scope (``root_pkg`` and its subpackages) so we
    never delete a framework or third-party module. ``visited`` breaks cycles
    and prevents re-doing a module we already refreshed in this cascade.
    """
    # Snapshot: mutating sys.modules during the walk would break iteration.
    for other_name in list(sys.modules):
        if other_name in visited:
            continue
        if other_name == reloaded:
            continue
        if other_name != root_pkg and not other_name.startswith(root_pkg + "."):
            continue
        other = sys.modules.get(other_name)
        if other is None or not hasattr(other, "__dict__"):
            continue
        # Any attribute whose __module__ names the reloaded module is a
        # ``from X import Y`` binding into this file -- it is stale.
        try:
            attrs = vars(other)
        except Exception:
            continue
        stale = False
        for attr_name, attr in attrs.items():
            if attr_name.startswith("__"):
                continue
            if getattr(attr, "__module__", None) == reloaded:
                stale = True
                break
        if not stale:
            continue
        try:
            from tina4_python.core.router import Router
            Router.remove_routes_for_module(other_name)
            del sys.modules[other_name]
            importlib.import_module(other_name)
            # Record so the next mtime tick sees this reload as authoritative.
            try:
                other_path = getattr(sys.modules[other_name], "__file__", None)
                if other_path:
                    _discovered_mtimes[other_name] = Path(other_path).stat().st_mtime
            except OSError:
                pass
            visited.add(other_name)
            Log.info(f"Cascaded reload of dependent module: {other_name}")
            # A module that imported from `reloaded` may itself be imported
            # from by yet another module. Cascade the same detection on THIS
            # module now that its class objects are fresh.
            _cascade_reload_dependents(other_name, root_pkg, visited)
        except Exception as exc:
            Log.error(f"Cascade reload failed for {other_name}: {exc}")


class DiscoveryError(RuntimeError):
    """A module under ``src/`` failed to import during a STRICT discovery pass.

    Raised by the boot pass outside debug (ADR-0112, #336). ``file`` is the
    module's path; the original exception is chained as ``__cause__``.
    """

    def __init__(self, file: Path, error: BaseException):
        self.file = str(file)
        super().__init__(
            f"Refusing to start: {file} failed to import "
            f"({type(error).__name__}: {error}). A production boot stops on a module "
            f"that cannot load, so the app never serves without it. Fix the module, "
            f"or set TINA4_STRICT_DISCOVER=false to serve without it (ADR-0112)."
        )


def _strict_discover() -> bool:
    """Whether the BOOT discovery pass stops on the first module that fails.

    ADR-0112: strict outside debug, lenient in debug (a typo must not kill the
    dev server). ``TINA4_STRICT_DISCOVER`` set to any value overrides that
    default in either direction.
    """
    raw = os.environ.get("TINA4_STRICT_DISCOVER", "").strip()
    if raw:
        from tina4_python.dotenv import is_truthy
        return is_truthy(raw)
    return not _is_dev_mode()


def _auto_discover(root_dir: str = "src", strict: bool = False):
    """Auto-import all .py files in ``root_dir`` to trigger route decorators.

    Idempotent and re-runnable so re-discovery on /__dev/api/reload is cheap:

    * **New** module (not in ``sys.modules``) → import it, record its mtime.
    * **Changed** module (in ``sys.modules`` and its source mtime is newer than
      the recorded value) → re-execute it (``del sys.modules`` + re-import) so
      edits to an existing route take effect. The Router replaces same-(method,
      path) registrations, so the re-imported handler wins instead of being
      shadowed by the stale one.
    * **Unchanged** module → skipped (keeps the re-runnable property cheap).

    Only modules discovered under ``root_dir`` are ever re-imported — framework
    (``tina4_python.*``) and third-party modules are never deleted/re-imported,
    which would be catastrophic for shared singletons and class identity.

    An import failure is logged and recorded as a ``data/.broken/discover_*``
    marker. ``/health`` does NOT read those markers: it is a liveness probe and
    a restart cannot fix a module that fails to import (ADR-0016). With
    ``strict=True`` - the boot pass outside debug, ADR-0112 - the first failure
    also raises :class:`DiscoveryError`, so a production start stops instead of
    serving without the module. Re-discovery passes (dev reload) stay lenient.
    """
    root = Path(root_dir).resolve()
    if not root.is_dir():
        return

    # Drop importlib's cached directory listings before importing anything.
    #
    # importlib caches the contents of each directory it has scanned and only
    # re-reads one when it believes the directory changed. A file created shortly
    # after that cache was warmed is therefore INVISIBLE to import_module, which
    # raises ModuleNotFoundError for a file that plainly exists on disk. The
    # failure is swallowed by the except below (recorded to data/.broken/), so the
    # visible symptom is simply a route that never registers.
    #
    # That is exactly "drop a new route file and hit reload": the first
    # _auto_discover warms the cache for src/routes, the user adds a file, and the
    # re-discover cannot see it -- so the route stays missing until a full
    # restart, which is the very gotcha this function exists to remove.
    #
    # MEASURED through this function on the lab host (Python 3.12.3, ext4), 300
    # iterations of write-file -> discover -> write-sibling -> discover:
    #   without this call: 150/300 iterations failed to register the new route
    #   with    this call:   0/300
    # It is not a rare race. It also explains the intermittent failure of
    # tests/test_auto_discover.py::test_auto_discover_picks_up_new_files_on_reload,
    # whose captured log showed "Failed to load .../second.py: No module named
    # 'src.routes.second'".
    #
    # Cost is one cache clear per discover (not per file), so the re-runnable and
    # cheap properties of this function are unaffected.
    importlib.invalidate_caches()

    # The package prefix every discovered module shares (e.g. "src"). The
    # del+reimport path is gated on this so we can never evict a framework or
    # third-party module from sys.modules even if a name somehow collides.
    try:
        root_pkg = root.relative_to(Path.cwd()).parts[0]
    except (ValueError, IndexError):
        root_pkg = root.name

    # Folders to skip — non-Python sub-trees inside src/.
    skip = {"public", "templates", "scss", "locales", "icons"}
    # Routes folder is special-cased so the user gets a clear warning when
    # it exists but contains zero discoverable Python files.
    routes_dir = root / "routes"
    found_route_files = 0

    for py_file in sorted(root.rglob("*.py")):
        # Only filter on parts INSIDE src/, not the absolute path. Previously
        # `py_file.parts` included every ancestor, so a project living under
        # something like /Users/me/_archive/myapp would silently skip every
        # file. Compute the relative parts first and filter on those.
        try:
            rel_to_root = py_file.relative_to(root)
        except ValueError:
            continue

        rel_parts = rel_to_root.parts
        if any(part.startswith("_") for part in rel_parts):
            continue
        if any(s in rel_parts for s in skip):
            continue

        if routes_dir in py_file.parents:
            found_route_files += 1

        try:
            rel = py_file.relative_to(Path.cwd()).with_suffix("")
            module_name = ".".join(rel.parts)
            try:
                current_mtime = py_file.stat().st_mtime
            except OSError:
                current_mtime = 0.0

            if module_name not in sys.modules:
                # New module — import and remember its mtime.
                importlib.import_module(module_name)
                _discovered_mtimes[module_name] = current_mtime
                Log.debug(f"Loaded: {module_name}")
            elif module_name not in _discovered_mtimes:
                # Already in sys.modules but NEVER recorded by discovery — it was
                # imported TRANSITIVELY (e.g. `from src.x import y` pulled it in
                # before the walk reached its file). Record its current mtime as
                # the baseline WITHOUT re-importing. Re-importing here would
                # del+re-add a fresh module object, while the earlier importer
                # keeps the STALE one — module-level singletons would silently
                # diverge (issue #53). We only ever reload a module WE loaded.
                _discovered_mtimes[module_name] = current_mtime
            elif current_mtime > _discovered_mtimes[module_name]:
                # Changed since WE loaded it — re-execute so edits to an existing
                # route take effect in-process. Scope guard: only ever evict a
                # module that lives under our discovery package. Deleting a
                # tina4_python.* / third-party module would break shared
                # singletons and class identity — never do that here.
                if module_name == root_pkg or module_name.startswith(root_pkg + "."):
                    # Purge this module's OLD routes first. Re-importing only
                    # OVERWRITES an identical (method, path), so a renamed or
                    # deleted endpoint would otherwise keep serving its stale
                    # handler until a full restart. The decorators below
                    # re-register whatever the file declares NOW.
                    from tina4_python.core.router import Router
                    dropped = Router.remove_routes_for_module(module_name)
                    del sys.modules[module_name]
                    importlib.import_module(module_name)
                    _discovered_mtimes[module_name] = current_mtime
                    Log.info(
                        f"Reloaded changed module: {module_name}"
                        + (f" (dropped {dropped} stale route(s))" if dropped else "")
                    )
                    # Cascade to any in-scope module that captured a
                    # ``from <module_name> import Foo`` binding at ITS first
                    # import -- that binding still points at the OLD class
                    # object we just replaced, so the dependent silently uses
                    # stale field metadata / stale globals until it too
                    # re-executes. See _cascade_reload_dependents above and
                    # issue #102.
                    _cascade_reload_dependents(module_name, root_pkg, {module_name})
                else:
                    # Out-of-scope module changed — record mtime so we don't
                    # keep re-evaluating it, but do not re-import it.
                    _discovered_mtimes[module_name] = current_mtime
            # Unchanged module → skip (keeps re-discovery cheap/idempotent).
        except Exception as e:
            Log.error(f"Failed to load {py_file}: {e}")
            _record_broken_import(py_file, e)
            if strict:
                raise DiscoveryError(py_file, e) from e

    # User-friendly hint: routes folder has Python files but the router is
    # still empty. They almost certainly forgot the @get/@post decorator.
    if found_route_files > 0:
        try:
            from tina4_python.core.router import Router
            if not Router.get_routes():
                Log.warning(
                    f"Auto-discover found {found_route_files} .py file(s) in "
                    f"{routes_dir} but no routes registered. Did you forget "
                    f"@get / @post / @put / @delete on your handler?"
                )
        except Exception:
            pass


def discover_routes(root_dir: str = "src/routes"):
    """Discover application routes without booting the application server."""
    _auto_discover(root_dir)
    from tina4_python.core.router import Router
    return Router.get_routes()


def _record_broken_import(py_file: Path, error: Exception) -> None:
    """Write a ``data/.broken/discover_*.broken`` marker for a module that
    failed to import. A diagnostic record only: ``/health`` does not read it
    (ADR-0016), and outside debug the boot pass refuses to start instead
    (ADR-0112)."""
    try:
        broken_dir = Path("data/.broken")
        broken_dir.mkdir(parents=True, exist_ok=True)
        import json
        # ":" too: an absolute Windows path starts with a drive letter, and on
        # NTFS a colon in a file name writes an alternate data stream instead of
        # a file, so the *.broken glob below would never see the marker.
        slug = str(py_file).replace("/", "_").replace("\\", "_").replace(":", "_")
        (broken_dir / f"discover_{slug}.broken").write_text(json.dumps({
            "type": "auto_discover_failure",
            "file": str(py_file),
            "error": f"{type(error).__name__}: {error}",
        }), encoding="utf-8")
    except Exception:
        # If even the .broken write fails we already logged the original error.
        pass


def _ensure_folders():
    """Create project folders if missing (auto-repair).

    Note: ``migrations/`` lives at the project root (matches the CLI's
    ``migrations`` default and the documented project structure), never
    under ``src/``. Don't add ``src/migrations`` here — it creates an
    empty directory that the migration runner ignores and confuses users.
    """
    folders = [
        "src/routes", "src/orm", "src/seeds",
        "src/templates", "src/templates/errors",
        "src/public", "src/public/js", "src/public/css", "src/public/icons",
        "src/locales",
        "migrations",
        "data", "data/.broken", "logs", "secrets", "tests",
    ]
    for folder in folders:
        Path(folder).mkdir(parents=True, exist_ok=True)

    _clear_stale_broken_sentinels()


def _clear_stale_broken_sentinels() -> None:
    """Drop ``.broken`` sentinels left by a PREVIOUS run.

    A sentinel records an error that happened in a process that no longer
    exists, so reporting it on this process's health is simply wrong -- and
    because nothing ever removed them the set grew without bound and a single
    historical error was reported forever, across restarts. The health body
    describes THIS run.
    """
    broken_dir = Path("data/.broken")
    if not broken_dir.is_dir():
        return
    for sentinel in broken_dir.glob("*.broken"):
        try:
            sentinel.unlink()
        except OSError as error:  # pragma: no cover - unreadable dir is not fatal
            Log.warning(f"health: could not clear stale sentinel {sentinel.name}: {error}")


def _auto_wire_i18n():
    """Auto-register t() as a Frond global if locale files exist.

    Convention: if src/locales/ contains .json files, create an I18n
    instance and register its .t() method as the Frond global ``t``.
    Reads TINA4_LOCALE and TINA4_LOCALE_DIR from the environment.
    """
    locale_dir = Path(os.environ.get("TINA4_LOCALE_DIR", "src/locales"))
    if not locale_dir.is_dir():
        return
    json_files = list(locale_dir.glob("*.json"))
    if not json_files:
        return

    try:
        from tina4_python.i18n import I18n
        from tina4_python.frond import Frond

        i18n = I18n(
            locale_dir=str(locale_dir),
            default_locale=os.environ.get("TINA4_LOCALE", "en"),
        )

        # Templates call t("key") or t("key", {"name": n}): Frond passes a
        # params map positionally, and I18n.t takes keyword placeholders, so
        # the template global accepts both shapes and merges them.
        def _template_t(key, params=None, **kwargs):
            return i18n.t(key, **{**(params or {}), **kwargs})

        # Only register if t() hasn't been explicitly set by the user. A class
        # registration reaches every engine, response.render's included,
        # whenever it is made.
        if "t" not in Frond._class_globals:
            Frond.add_global("t", _template_t)
            Log.info(f"i18n: auto-registered t() with {len(json_files)} locale(s)")
    except Exception as e:
        Log.error(f"i18n: auto-wire failed: {e}")


async def _health_handler(request: Request, response: Response) -> Response:
    """The liveness body, answered directly (ADR-0016, ADR-0046, ADR-0078).

    Liveness answers exactly one question: can this process serve at all? It
    reports 200 whenever it runs and never reads ``data/.broken``: a route
    error is not a reason to restart the container. Dependency health belongs
    on readiness (``/__ready``), which withdraws traffic without a restart.

    Health and readiness are no longer application routes. They are SYSTEM
    routes answered by ``_answer_system_route`` before CORS, rate limiting,
    sessions, middleware and route matching - see ``tina4_python.core.health``.
    """
    from tina4_python.core import health
    return response.status(200).json(health.liveness_body(__version__))


# Frond live blocks: re-render a registered {% live %} fragment on demand.
# Always on (production too) - the poll/sse client fetches this; auth re-applies
# through the normal middleware chain on every refresh.
from tina4_python.frond import live_endpoint as _live_endpoint
Router.add("GET", "/__frond/live/{name}", _live_endpoint)


def _render_error_page(status_code: int, path: str, request_id: str, error_message: str = "") -> str | None:
    """Render a styled error page using Frond engine.

    Search order for templates:
    1. src/templates/errors/{code}.twig  (user override)
    2. tina4_python/templates/errors/{code}.twig  (framework default)

    Returns rendered HTML string, or None if no template found.
    """
    from tina4_python.core.response import get_frond, get_framework_frond

    template_name = f"errors/{status_code}.twig"
    data = {
        "path": path,
        "request_id": request_id,
        "error_message": error_message,
        "status_code": status_code,
    }

    # 1. Try user override (singleton engine with custom filters/globals)
    try:
        return get_frond().render(template_name, data)
    except (FileNotFoundError, Exception):
        pass

    # 2. Try framework default (singleton, filters/globals synced)
    fw_engine = get_framework_frond()
    if fw_engine is not None:
        try:
            return fw_engine.render(template_name, data)
        except Exception:
            pass

    return None


_ERROR_CODE_NAMES = {
    401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED", 500: "INTERNAL_SERVER_ERROR",
}
_ERROR_MESSAGES = {
    401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
    405: "Method Not Allowed", 500: "Internal Server Error",
}


def _json_error_body(status_code: int, request_id: str, message: str | None = None) -> dict:
    """The ONE JSON error envelope for a negotiated 403/404/500 (ERR-DEC-02).

    Reuses the existing ``error_response()`` envelope (``error: true, code,
    message, status``) already shared by CSRF and app-level
    ``response.error()`` calls, plus ``request_id`` for correlation
    (feature 43, ERR-404-REQUESTID) -- the SAME shape PHP/Ruby/Node build.
    """
    from tina4_python.core.response import error_response

    code = _ERROR_CODE_NAMES.get(status_code, f"HTTP_{status_code}")
    body = error_response(code, message or _ERROR_MESSAGES.get(status_code, "Error"), status_code)
    body["request_id"] = request_id
    return body


_template_cache: dict[str, str] | None = None


# Auto-routing scans this single subdirectory of src/templates/. Only files
# in src/templates/pages/ become URLs — everything else (partials, layouts,
# base.twig, errors, components, macros) is never URL-exposed and remains
# renderable only via {% include %} / {% extends %} / response.render().
#
# Convention adapted from Next.js' pages/ directory and Nuxt's pages/ folder.
# Explicit, secure by default, no skip lists to maintain.
_TEMPLATE_PAGES_DIR = "pages"


def _is_dev_mode() -> bool:
    """True when ``TINA4_DEBUG`` is one of the truthy values (true|1|yes).

    Centralised so every dev-mode gate (landing page, dev toolbar, error
    overlay, dev admin) reads the same flag the same way.
    """
    return os.environ.get("TINA4_DEBUG", "false").strip().lower() in ("true", "1", "yes")


# RFC 7231 / RFC 9110 status reason phrases. We use this to write a correct
# HTTP status line in the dev server's HTTP/1.1 → ASGI bridge — previously
# the bridge wrote "HTTP/1.1 404 OK" regardless of code, which is malformed.
_HTTP_REASON_PHRASES: dict[int, str] = {
    100: "Continue", 101: "Switching Protocols",
    200: "OK", 201: "Created", 202: "Accepted", 204: "No Content",
    206: "Partial Content",
    301: "Moved Permanently", 302: "Found", 303: "See Other",
    304: "Not Modified", 307: "Temporary Redirect", 308: "Permanent Redirect",
    400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
    404: "Not Found", 405: "Method Not Allowed", 406: "Not Acceptable",
    408: "Request Timeout",
    409: "Conflict", 410: "Gone", 413: "Content Too Large",
    415: "Unsupported Media Type", 422: "Unprocessable Content",
    429: "Too Many Requests", 431: "Request Header Fields Too Large",
    500: "Internal Server Error", 501: "Not Implemented",
    502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout",
}


def _http_reason(status: int) -> str:
    """Return the canonical HTTP reason phrase for ``status``.

    Falls back to a sensible label when an exotic status is used. Never
    returns an empty string — the HTTP/1.1 status line requires a phrase.
    """
    return _HTTP_REASON_PHRASES.get(int(status), "OK" if 200 <= status < 300 else "Error")


def _template_auto_routing_enabled() -> bool:
    """Honour TINA4_TEMPLATE_ROUTING=off|false|0|no as an explicit kill switch.

    Default: enabled. Drop a file in src/templates/pages/ and it serves at
    the matching URL — the zero-config Tina4 convention. Operators who want
    explicit-only routing can set TINA4_TEMPLATE_ROUTING=off and every URL
    must be registered via @get / @post (or be a static file).
    """
    val = os.environ.get("TINA4_TEMPLATE_ROUTING", "on").strip().lower()
    return val not in ("off", "false", "0", "no", "disabled")


def _resolve_template(path: str) -> str | None:
    """Resolve a URL path to a template file in src/templates/pages/.

    Only files inside ``src/templates/pages/`` auto-route from a URL.
    Anything in ``src/templates/`` outside ``pages/`` (partials, layouts,
    base.twig, errors, components) is never served standalone.

    Dev mode: checks filesystem every time for live changes.
    Production: uses a cached lookup built once at startup.

    The whole feature can be turned off with ``TINA4_TEMPLATE_ROUTING=off``.
    """
    if not _template_auto_routing_enabled():
        return None

    clean_path = path.strip("/") or "index"
    is_dev = os.environ.get("TINA4_DEBUG", "false").lower() in ("true", "1", "yes")

    if is_dev:
        # Skip underscore-prefixed files even within pages/ — they're private
        # by Hugo/Jekyll convention (helpers, fragments) and shouldn't auto-serve.
        if any(seg.startswith("_") for seg in clean_path.split("/")):
            return None
        # ADR-0082: a URL segment of "." or ".." (or a backslash) could walk out
        # of pages/ - the only directory that auto-routes. Refuse it outright.
        if "\\" in clean_path or any(seg in ("", ".", "..") for seg in clean_path.split("/")):
            return None
        pages_dir = Path("src/templates") / _TEMPLATE_PAGES_DIR
        for ext in (".twig", ".html"):
            candidate_rel = f"{_TEMPLATE_PAGES_DIR}/{clean_path}{ext}"
            if (pages_dir / (clean_path + ext)).is_file():
                return candidate_rel
        return None

    global _template_cache
    if _template_cache is None:
        _build_template_cache()
    return _template_cache.get(clean_path)


def _build_template_cache() -> None:
    """Scan src/templates/pages/ once and build url_path -> template_file lookup.
    Only files under ``pages/`` are eligible — partials, layouts, base.twig,
    errors etc remain renderable via explicit response.render() but never
    auto-serve from a URL.
    """
    global _template_cache
    _template_cache = {}
    pages_dir = Path("src/templates") / _TEMPLATE_PAGES_DIR
    if not pages_dir.is_dir():
        return
    for f in pages_dir.rglob("*"):
        if not f.is_file() or f.suffix not in (".twig", ".html"):
            continue
        # Skip private files even within pages/ (e.g. pages/_helper.twig)
        rel_inside_pages = f.relative_to(pages_dir)
        if any(p.startswith("_") for p in rel_inside_pages.parts):
            continue
        rel = str(f.relative_to(Path("src/templates"))).replace("\\", "/")
        url_path = str(rel_inside_pages).replace("\\", "/").rsplit(".", 1)[0]
        if url_path not in _template_cache:
            _template_cache[url_path] = rel


# ADR-0120: the demos live in their own repository. The landing page links to
# them and makes no request of its own.
DEMOS_REPO_URL = "https://github.com/tina4stack/tina4-demos"
DEMOS_URL = DEMOS_REPO_URL + "/tree/main/python"


def _render_landing_page() -> str:
    """Render the built-in Tina4 welcome page shown when no / route exists."""
    port = os.environ.get("PORT", "7146")
    from tina4_python.core.csp import current_csp_nonce
    nonce = current_csp_nonce()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tina4Python</title>
<style nonce="{nonce}">
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#0f172a;color:#e2e8f0;min-height:100vh;display:flex;flex-direction:column;align-items:center;position:relative}}
.bg-watermark{{position:fixed;bottom:-5%;right:-5%;width:45%;opacity:0.04;pointer-events:none;z-index:0}}
.hero{{text-align:center;z-index:1;padding:3rem 2rem 2rem}}
.logo{{width:120px;height:120px;margin-bottom:1.5rem}}
h1{{font-size:3rem;font-weight:700;margin-bottom:0.25rem;letter-spacing:-1px}}
.tagline{{color:#64748b;font-size:1.1rem;margin-bottom:2rem}}
.actions{{display:flex;gap:0.75rem;justify-content:center;flex-wrap:wrap;margin-bottom:2.5rem}}
.btn{{padding:0.6rem 1.5rem;border-radius:0.5rem;font-size:0.9rem;font-weight:600;cursor:pointer;text-decoration:none;transition:all 0.15s;border:1px solid #334155;color:#94a3b8;background:transparent;min-width:140px;text-align:center;display:inline-block}}
.btn:hover{{border-color:#64748b;color:#e2e8f0}}
.btn-primary{{background:#3572A5;color:#fff;border-color:#3572A5}}
.btn-primary:hover{{opacity:0.9;transform:translateY(-1px)}}
.status{{display:flex;gap:2rem;justify-content:center;align-items:center;color:#64748b;font-size:0.85rem;margin-bottom:1.5rem}}
.status .dot{{width:8px;height:8px;border-radius:50%;background:#22c55e;display:inline-block;margin-right:0.4rem}}
.footer{{color:#334155;font-size:0.8rem;letter-spacing:0.5px}}
.section{{z-index:1;width:100%;max-width:800px;padding:0 2rem;margin-bottom:2.5rem}}
.card{{background:#1e293b;border-radius:0.75rem;padding:2rem;border:1px solid #334155}}
.card h2{{font-size:1.4rem;font-weight:600;margin-bottom:1.25rem;color:#e2e8f0}}
.code-block{{background:#0f172a;border-radius:0.5rem;padding:1.25rem;overflow-x:auto;font-family:'SF Mono',SFMono-Regular,Consolas,'Liberation Mono',Menlo,monospace;font-size:0.85rem;line-height:1.6;color:#4ade80;border:1px solid #1e293b}}
.demos p{{color:#94a3b8;font-size:0.9rem;line-height:1.6;margin-bottom:1rem}}
.demos code{{color:#4ade80}}
.demo-links{{display:flex;gap:0.75rem;flex-wrap:wrap}}
@keyframes wiggle{{0%{{transform:rotate(0deg)}}15%{{transform:rotate(14deg)}}30%{{transform:rotate(-10deg)}}45%{{transform:rotate(8deg)}}60%{{transform:rotate(-4deg)}}75%{{transform:rotate(2deg)}}100%{{transform:rotate(0deg)}}}}
.star-wiggle{{display:inline-block;transform-origin:center}}
.tok-comment{{color:#64748b}}
.tok-kw{{color:#c084fc}}
.tok-str{{color:#4ade80}}
.tok-fn{{color:#38bdf8}}
.tok-dec{{color:#fbbf24}}
</style>
</head>
<body>
<img src="/images/tina4-logo-icon.webp" class="bg-watermark" alt="">
<div class="hero">
    <img src="/images/tina4-logo-icon.webp" class="logo" alt="Tina4">
    <h1>Tina4Python</h1>
    <p class="tagline">The Intelligent Native Application 4ramework</p>
    <div class="actions">
        <a href="https://tina4.com/python" class="btn" target="_blank">Website</a>
        <a href="/__dev" class="btn">Dev Admin</a>
        <a href="#demos" class="btn">Demos</a>
        <a href="https://github.com/tina4stack/tina4-python" class="btn" target="_blank">GitHub</a>
        <a href="https://github.com/tina4stack/tina4-python/stargazers" class="btn" target="_blank"><span class="star-wiggle">&#9734;</span> Star</a>
    </div>
    <div class="status">
        <span><span class="dot"></span>Server running</span>
        <span>Port {port}</span>
        <span>v{__version__}</span>
    </div>
    <p class="footer">Zero dependencies &middot; Convention over configuration</p>
</div>
<div class="section">
    <div class="card">
        <h2>Getting Started</h2>
        <pre class="code-block"><code><span class="tok-comment"># app.py</span>
<span class="tok-kw">from</span> tina4_python.core <span class="tok-kw">import</span> run
<span class="tok-kw">from</span> tina4_python.core.router <span class="tok-kw">import</span> get

<span class="tok-dec">@get</span>(<span class="tok-str">"/hello"</span>)
<span class="tok-kw">async def</span> <span class="tok-fn">hello</span>(request, response):
    <span class="tok-kw">return</span> response({{"message": <span class="tok-str">"Hello World!"</span>}})

run()  <span class="tok-comment"># starts on port 7146</span></code></pre>
    </div>
</div>
<div class="section demos">
    <div class="card">
        <h2 id="demos">Demos</h2>
        <p>Working example apps (REST API, ORM, Auth, Queue, Templates, Database and the error overlay) live in their own repository. Each one is a standalone app you clone and run with <code>tina4 serve</code>.</p>
        <div class="demo-links">
            <a href="{DEMOS_URL}" class="btn btn-primary" target="_blank" rel="noopener">Python demos</a>
            <a href="{DEMOS_REPO_URL}" class="btn" target="_blank" rel="noopener">All demos</a>
        </div>
    </div>
</div>
<script nonce="{nonce}">
(function(){{
    var star=document.querySelector('.star-wiggle');
    if(!star)return;
    function doWiggle(){{
        star.style.animation='wiggle 1.2s ease-in-out';
        star.addEventListener('animationend',function onEnd(){{
            star.removeEventListener('animationend',onEnd);
            star.style.animation='none';
            var delay=3000+Math.random()*15000;
            setTimeout(doWiggle,delay);
        }});
    }}
    setTimeout(doWiggle,3000);
}})();
</script>
</body>
</html>"""


# ── WebSocket support ──────────────────────────────────────────
from tina4_python.websocket import CLOSE_GOING_AWAY, RoomMemberMixin, WebSocketConnection, WebSocketManager

_ws_manager = WebSocketManager()


async def _dev_reload_ws(connection, event, data):
    """WebSocket handler for the dev-reload channel (/__dev_reload).

    Connections are kept open and held by ``_ws_manager`` on the
    ``/__dev_reload`` path so ``POST /__dev/api/reload`` can broadcast an
    instant reload to every browser. The framework never pushes anything from
    the client side — incoming frames are ignored; the open socket is the
    whole point. This restores the documented WebSocket-primary DevReload
    design (the dashboard SPA and the injected dev-toolbar both connect here).
    """
    return


_dev_reload_ws_registered = [False]


def _register_dev_reload_ws() -> None:
    """Register the /__dev_reload WebSocket route once (debug mode only)."""
    if _dev_reload_ws_registered[0]:
        return
    Router.websocket("/__dev_reload", _dev_reload_ws)
    _dev_reload_ws_registered[0] = True


def _dev_socket_host_ok(headers: dict, remote_ip: str) -> bool:
    """Host allow-list and raw-peer gate for the /__dev_reload socket (ADR-0082):
    the same two rules the /__dev HTTP gate applies, so neither a rebound DNS
    name nor a remote peer that claims ``Host: localhost`` can open it."""
    from tina4_python.dev_admin import dev_host_allowed, dev_peer_allowed
    return dev_host_allowed(headers) and dev_peer_allowed(remote_ip)


async def _handle_asgi_websocket(scope: dict, receive, send):
    """Handle ASGI WebSocket connections, dispatching to registered routes."""
    path = scope.get("path", "/")

    route, params = Router.match_ws(scope_raw_path(scope))
    if route is None:
        # No matching WebSocket route — reject
        await send({"type": "websocket.close", "code": 4004})
        return

    # Origin allow-list (opt-in via TINA4_WS_ALLOWED_ORIGINS). Unset = allow all
    # so existing deployments are unaffected. Shared with the standalone server
    # via websocket.origin_allowed().
    from tina4_python.websocket import origin_allowed, ws_authorized
    _ws_headers = {k.decode("utf-8", errors="replace").lower(): v.decode("utf-8", errors="replace")
                   for k, v in scope.get("headers", [])}
    _ws_client = scope.get("client")
    if path.startswith("/__dev") and not _dev_socket_host_ok(
            _ws_headers, _ws_client[0] if _ws_client else ""):
        await send({"type": "websocket.close", "code": 1008})
        return
    if not origin_allowed(_ws_headers):
        # 1008 = policy violation (per ASGI/RFC 6455 close codes)
        await send({"type": "websocket.close", "code": 1008})
        return

    # Per-route auth: a @secured() WS route requires a valid JWT on the upgrade
    # (Authorization header, "bearer" subprotocol, or ?token=). Public by default.
    _ws_subproto = _ws_headers.get("sec-websocket-protocol", "")
    _ws_payload, _ws_ok = ws_authorized(
        route, _ws_headers, scope.get("query_string", b"").decode("utf-8", errors="replace"), _ws_subproto)
    if not _ws_ok:
        await send({"type": "websocket.close", "code": 1008})
        return

    # Accept the connection (echo the bearer subprotocol if the client offered it)
    msg = await receive()
    if msg["type"] != "websocket.connect":
        return
    _accept = {"type": "websocket.accept"}
    if any(p.strip().lower() == "bearer" for p in _ws_subproto.split(",")):
        _accept["subprotocol"] = "bearer"
    await send(_accept)

    handler = route["handler"]

    # Create a lightweight connection wrapper for ASGI WebSocket
    conn = _AsgiWebSocketConnection(scope, receive, send, path, params, _ws_manager)
    conn.auth = _ws_payload
    _ws_manager.add(conn)

    # Fire "open" event — this may set conn._on_message / conn._on_close
    # via WebSocketServer's decorator-style handler
    try:
        await handler(conn, "open", None)
    except Exception as e:
        Log.error(f"WebSocket open handler error: {e}")

    # Message loop — prefer decorator-style handlers if set during open
    try:
        while True:
            msg = await receive()
            if msg["type"] == "websocket.receive":
                data = msg.get("text") or (msg.get("bytes", b"").decode("utf-8", errors="replace") if msg.get("bytes") else "")
                try:
                    if conn._on_message:
                        result = conn._on_message(data)
                        if asyncio.iscoroutine(result):
                            await result
                    else:
                        await handler(conn, "message", data)
                except Exception as e:
                    Log.error(f"WebSocket message handler error: {e}")
            elif msg["type"] == "websocket.disconnect":
                break
    except Exception:
        pass
    finally:
        # Fire "close" event — prefer decorator-style if set
        try:
            if conn._on_close:
                result = conn._on_close()
                if asyncio.iscoroutine(result):
                    await result
            else:
                await handler(conn, "close", None)
        except Exception as e:
            Log.error(f"WebSocket close handler error: {e}")
        # Clean up rooms
        for room_name in list(conn._rooms):
            _ws_manager._leave_room(conn.id, room_name)
        conn._rooms.clear()
        _ws_manager.remove(conn)


class _AsgiWebSocketConnection(RoomMemberMixin):
    """WebSocket connection wrapper for ASGI servers (uvicorn, etc.).

    Supports both Router's (conn, event, data) style and WebSocketServer's
    decorator style (@conn.on_message / @conn.on_close).
    """

    def __init__(self, scope, receive, send, path, params, manager):
        self.id = str(uuid.uuid4())[:8]
        self.path = path
        self.params = params
        self.auth = None   # verified JWT payload on a @secured WS route, else None
        self.headers = {
            k.decode("utf-8", errors="replace"): v.decode("utf-8", errors="replace")
            for k, v in scope.get("headers", [])
        }
        self._scope = scope
        self._receive = receive
        self._send = send
        self._manager = manager
        self._closed = False
        self._on_message = None
        self._on_close = None
        self._on_error = None
        self._rooms: set = set()

        client = scope.get("client", ("unknown", 0))
        self.ip = client[0] if client else "unknown"
        import time
        self.connected_at = time.time()

    @property
    def closed(self) -> bool:
        return self._closed

    # rooms / join_room / leave_room / broadcast_to_room come from
    # RoomMemberMixin — transport-agnostic, shared with WebSocketConnection.

    def on_message(self, handler):
        """Register a message handler (decorator style)."""
        self._on_message = handler

    def on_close(self, handler):
        """Register a close handler (decorator style)."""
        self._on_close = handler

    def on_error(self, handler):
        """Register an error handler (decorator style)."""
        self._on_error = handler

    async def send(self, message: str | bytes):
        """Send a text or binary message."""
        if self._closed:
            return
        try:
            if isinstance(message, bytes):
                await self._send({"type": "websocket.send", "bytes": message})
            else:
                await self._send({"type": "websocket.send", "text": str(message)})
        except Exception:
            self._closed = True

    async def send_json(self, data):
        """Send data as JSON."""
        import json
        await self.send(json.dumps(data))

    async def broadcast(self, message: str | bytes, exclude_self: bool = False):
        """Broadcast to all connections on the same path."""
        await self._manager.broadcast(self.path, message,
                                      exclude=self.id if exclude_self else None)

    async def broadcast_to(self, path: str, message: str | bytes):
        """Broadcast to all connections on a different path."""
        await self._manager.broadcast(path, message)

    async def close(self, code: int = 1000, reason: str = ""):
        """Close the WebSocket connection."""
        if self._closed:
            return
        self._closed = True
        try:
            await self._send({"type": "websocket.close", "code": code})
        except Exception:
            pass


async def _handle_dev_websocket(reader, writer, headers, path, query_string: str = ""):
    """Handle WebSocket upgrade in the built-in dev server, dispatching to registered routes."""
    route, params = Router.match_ws(path)
    if route is None:
        writer.write(b"HTTP/1.1 404 Not Found\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    from tina4_python.websocket import at_connection_cap, compute_accept_key, origin_allowed, ws_authorized

    ws_key = headers.get("sec-websocket-key")
    if not ws_key:
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    # ADR-0082: the dev reload socket answers only a loopback / TINA4_HOST Host,
    # from a peer the /__dev HTTP gate would also let in.
    _peer = writer.get_extra_info("peername")
    if path.startswith("/__dev") and not _dev_socket_host_ok(
            headers, _peer[0] if _peer else ""):
        writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    # Origin allow-list (opt-in via TINA4_WS_ALLOWED_ORIGINS). Unset = allow all.
    if not origin_allowed(headers):
        writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    # Per-route auth: a @secured() WS route needs a valid JWT on the upgrade
    # (Authorization header, "bearer" subprotocol, or ?token=). Public by default.
    # (This mirrors the ASGI path — the built-in server used to skip it, which
    # both left secured WS routes unauthenticated AND left conn.auth unset.)
    _ws_subproto = headers.get("sec-websocket-protocol", "")
    _ws_payload, _ws_ok = ws_authorized(route, headers, query_string, _ws_subproto)
    if not _ws_ok:
        writer.write(b"HTTP/1.1 401 Unauthorized\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    # Connection cap (TINA4_WS_MAX_CONNECTIONS, default 10000), the same check
    # as the standalone WebSocketServer: past it the upgrade is answered 503
    # before the handshake; a connection that closes frees its slot.
    if at_connection_cap(_ws_manager):
        writer.write(b"HTTP/1.1 503 Service Unavailable\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    # Send upgrade response. Echo the `bearer` subprotocol when the client
    # offered it (a browser sends the JWT as `Sec-WebSocket-Protocol: bearer,
    # <jwt>` since it can't set an Authorization header); a browser fails the
    # handshake if the server doesn't select one of the offered subprotocols.
    accept = compute_accept_key(ws_key)
    _proto_header = ""
    if any(p.strip().lower() == "bearer" for p in _ws_subproto.split(",")):
        _proto_header = "Sec-WebSocket-Protocol: bearer\r\n"
    response_data = (
        f"HTTP/1.1 101 Switching Protocols\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        f"{_proto_header}\r\n"
    )
    writer.write(response_data.encode())
    await writer.drain()

    ws = WebSocketConnection(reader, writer, path, headers, params)
    ws.auth = _ws_payload
    _ws_manager.add(ws)

    handler = route["handler"]

    # Fire "open" event — this may set ws._on_message / ws._on_close
    # via WebSocketServer's decorator-style handler
    try:
        await handler(ws, "open", None)
    except Exception as e:
        Log.error(f"WebSocket open handler error: {e}")

    # If the open handler set decorator-style callbacks, use those directly.
    # Otherwise fall back to calling handler(ws, "message/close", data).
    decorator_on_message = ws._on_message
    decorator_on_close = ws._on_close

    if not decorator_on_message:
        async def on_message(message):
            try:
                await handler(ws, "message", message)
            except Exception as e:
                Log.error(f"WebSocket message handler error: {e}")
        ws._on_message = on_message

    if not decorator_on_close:
        original_on_close = ws._on_close

        async def on_close():
            try:
                await handler(ws, "close", None)
            except Exception as e:
                Log.error(f"WebSocket close handler error: {e}")
            _ws_manager.remove(ws)

        ws._on_close = on_close
    else:
        # Wrap the decorator close handler to also clean up the manager
        _user_on_close = decorator_on_close

        async def on_close_with_cleanup():
            try:
                result = _user_on_close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:
                Log.error(f"WebSocket close handler error: {e}")
            _ws_manager.remove(ws)

        ws._on_close = on_close_with_cleanup

    # Enter the frame loop
    await ws._run()

    # Ensure cleanup if _run exits without triggering on_close
    if not ws._closed:
        ws._closed = True
        try:
            if decorator_on_close:
                result = decorator_on_close()
                if asyncio.iscoroutine(result):
                    await result
            else:
                await handler(ws, "close", None)
        except Exception:
            pass
        _ws_manager.remove(ws)
        try:
            ws.writer.close()
        except Exception:
            pass



def _init_session(request: Request) -> None:
    """Auto-start session from cookie. Modifies request.session in place.

    Session creation is skipped for WebSocket upgrade requests — they don't send
    cookies and would create orphaned session files that are never cleaned up.
    A session is only created when:
      - A session cookie is already present (resume existing session), OR
      - The request is a normal HTTP request (not a WebSocket upgrade)

    The incoming cookie is read by the SAME configured name the write side emits
    (``TINA4_SESSION_NAME``, default ``tina4_session``) via
    ``session.session_cookie_name()`` — otherwise a renamed cookie would be
    written but never read back and the session would silently never resume.
    """
    if request.session is not None:
        return

    # Skip session creation for WebSocket upgrade requests.
    # WebSocket clients don't send cookies so sess.start(None) would create a
    # new orphaned file every connection that is never cleaned up.
    upgrade = request.headers.get("upgrade", "").lower()
    if upgrade == "websocket":
        return

    try:
        from tina4_python.session import Session, session_cookie_name
        cookie_header = request.headers.get("cookie", "")
        sid_match = None
        cookie_prefix = session_cookie_name() + "="
        for part in cookie_header.split(";"):
            part = part.strip()
            if part.startswith(cookie_prefix):
                sid_match = part.split("=", 1)[1]
                break

        # Only create a new session for HTTP requests that don't already have one.
        # This prevents a new empty session file being written on every anonymous request.
        if sid_match is None:
            # Lazy session: attach a Session object but don't persist until the route
            # explicitly writes to it. The session file is only created on first save().
            sess = Session()
            sess.start(None)
            sess._is_new = True  # flag for _finalize_response to skip saving if unused
        else:
            sess = Session()
            sess.start(sid_match)
            # The cookie the browser holds: if this request ends that session,
            # the response tells the browser to drop it (_stage_session_save).
            sess._incoming_cookie = sid_match

        request.session = sess
        # Probabilistic garbage collection (1% of requests)
        import random
        if random.randint(1, 100) == 1:
            sess.gc()
    except Exception as session_error:
        # LOG LOUD, THEN DEGRADE (ADR-0021). This was a bare `except Exception:
        # pass` whose comment claimed it covered a missing session module, while
        # it actually swallowed EVERYTHING: a handler that could not construct
        # (the database backend connects and issues DDL in its constructor), the
        # deliberate ValueError for an unknown TINA4_SESSION_BACKEND, and every
        # TINA4_SESSION_STRICT re-raise. request.session simply became None and
        # nothing was written anywhere, so the operator saw users mysteriously
        # logged out with no signal at all.
        #
        # An EMPTY session never reaches here. Session.start() returns an empty
        # dict for a session the store has never heard of, which is an ordinary
        # outcome and not an error - logging that would fill the log with noise
        # on every new visitor and bury the real outage.
        from tina4_python.debug import Log
        from tina4_python.session import session_strict_mode
        Log.error(
            f"Session unavailable for this request "
            f"({type(session_error).__name__}): {session_error}"
        )
        if session_strict_mode():
            raise
        request.session = None


def _handle_rate_limit(request: Request, response: Response) -> Response | None:
    """Take one token for this client. Returns the canonical 429, else None.

    Runs when TINA4_RATE_LIMIT turns limiting on (it is off by default,
    ADR-0049). Health and readiness probes are never counted, and a valid CORS
    preflight has already been answered by the stage before this one. The
    decision is kept on the request so the response stage writes the rate
    headers last, where a route cannot overwrite them.
    """
    from tina4_python.core.rate_limiter import current_policy, decide, write_denied
    policy = current_policy()
    if not policy.enabled:
        return None
    decision = decide(request)
    if decision is None or decision.allowed:
        return None
    write_denied(response, decision, request.method.upper() == "HEAD")
    _cors.apply(request, response)
    return response


async def _handle_dev_admin(request: Request, response: Response) -> Response:
    """Serve the /__dev dashboard and API routes."""
    from tina4_python.dev_admin import get_api_handlers, _dev_request_denial, split_view_html
    # ADR-0082: ONE gate for every /__dev request, reads and writes alike -
    # Host allow-list (DNS rebinding), same-origin (CSRF and cross-site reads)
    # and loopback peer. Scoped to /__dev and the dev-admin routes outside it
    # (the AI proxy and service probes) so the deliberately cross-origin
    # /__feedback widget is unaffected.
    if request.path.startswith("/__dev") or request.path in _DEV_EXTRA_PATHS:
        _denial = _dev_request_denial(request)
        if _denial is not None:
            response.status(_denial[0]).json({"ok": False, "error": _denial[1]})
            _cors.apply(request, response)
            return response
    if request.path in ("/__dev/split", "/__dev/split/"):
        # Detached split view: dashboard/editor LEFT, live app preview RIGHT.
        # A plain page (no toolbar, no reload) hosting two iframes that each
        # keep their own reload behaviour - so the editor stays put while the
        # preview updates on a change.
        response.html(split_view_html())
        response.header("cache-control", "no-store, must-revalidate")
        response.header("pragma", "no-cache")
    elif request.path in ("/__dev/", "/__dev", "/__dev/v2", "/__dev/v2/"):
        # Unified SPA dev admin. The bundle derives its WS URL from
        # `location.host` directly, so no environment shim is needed —
        # the framework serves /__dev_reload on its own port and the
        # SPA reaches it as `ws://<page-host>/__dev_reload`.
        response.html("""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>Tina4 Dev Admin</title></head>
<body><div id="app" data-framework="python" data-color="#3b82f6"></div>
<script src="/js/tina4-dev-admin.min.js"></script></body></html>""")
        # Never cache the dev admin shell — otherwise old HTML can
        # keep loading stale widget references / outdated bundle URLs
        # after we ship UX changes, leaving the user staring at
        # phantoms that no longer exist server-side.
        response.header("cache-control", "no-store, must-revalidate")
        response.header("pragma", "no-cache")
    else:
        handlers = get_api_handlers()
        handler_info = handlers.get(request.path)
        if not handler_info:
            # Fallback: longest-prefix wildcard match. Routes registered
            # with a trailing "/*" (e.g. "/__dev/api/threads/*") catch
            # everything under that namespace — used for parameterised
            # resources like /threads/{id} that don't fit exact-match.
            best_prefix = ""
            for key, info in handlers.items():
                if key.endswith("/*"):
                    prefix = key[:-1]  # keep the trailing slash
                    if request.path.startswith(prefix) and len(prefix) > len(best_prefix):
                        best_prefix = prefix
                        handler_info = info
        # Allow "*" as a method wildcard for handlers that switch on
        # request.method themselves (REST resources with GET+POST+PATCH
        # on the same path).
        method_ok = (
            handler_info is not None
            and (handler_info[0] == "*" or request.method == handler_info[0])
        )
        if method_ok:
            try:
                def _resp(data, code=200, content_type=None):
                    # content_type overrides the auto-detected MIME —
                    # lets handlers stream binary with an explicit
                    # Content-Type (e.g. /__dev/api/file/raw).
                    if content_type is not None:
                        response.status(code)
                        response.content_type = content_type
                        response.content = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
                    elif isinstance(data, (bytes, bytearray)):
                        response.status(code)
                        response.content_type = "application/octet-stream"
                        response.content = data
                    elif isinstance(data, str):
                        response.status(code).html(data)
                    else:
                        response.status(code).json(data)
                    return data
                _resp.render = response.render
                # Expose .stream() so handlers can return an SSE/chunked
                # response — used by the dev_admin supervisor proxy to
                # forward the agent server's text/event-stream live
                # (instead of buffering the whole multi-agent run).
                _resp.stream = response.stream
                # Expose .header() so handlers can set custom headers
                # (e.g. Cache-Control on the feedback widget bundle).
                _resp.header = response.header
                # Expose .binary() so a proxy handler can forward an upstream
                # body as-is - bytes, status and content type untouched - via
                # the validated builder (the AI proxy).
                _resp.binary = response.binary
                import inspect
                _tsig = inspect.signature(handler_info[1])
                _tpcount = len(_tsig.parameters)
                _tparams = list(_tsig.parameters.values())
                if _tpcount == 0:
                    await handler_info[1]()
                elif _tpcount == 1:
                    _tann = _tparams[0].annotation
                    if _tann is Request or (isinstance(_tann, str) and _tann in ("Request", "request")):
                        await handler_info[1](request)
                    else:
                        await handler_info[1](_resp)
                else:
                    await handler_info[1](request, _resp)
            except Exception as e:
                response.status(500).json({"error": str(e)})
        else:
            response.status(404).json({"error": "Not found"})
    _cors.apply(request, response)
    return response


def _handle_swagger(request: Request, response: Response) -> Response | None:
    """Serve /swagger UI and /swagger/openapi.json. Returns Response or None.

    Self-gated on swagger.is_enabled() (TINA4_SWAGGER_ENABLED, else TINA4_DEBUG)
    so the documented production on/off switch is actually honoured — before
    v3.13.40 the dispatch gated only on TINA4_DEBUG and this env var was dead.
    """
    from tina4_python.swagger import is_enabled as _swagger_enabled
    if not _swagger_enabled():
        return None
    if request.path in ("/swagger", "/swagger/"):
        # The UI assets load from a CDN by default (keeps the framework
        # zero-dependency — no vendored ~1.4MB swagger-ui-dist). Air-gapped
        # deployments point TINA4_SWAGGER_UI_CDN at a self-hosted mirror.
        _cdn = os.environ.get(
            "TINA4_SWAGGER_UI_CDN", "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5"
        ).rstrip("/")
        swagger_html = (
            '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">'
            '<title>API Documentation</title>'
            f'<link rel="stylesheet" href="{_cdn}/swagger-ui.css">'
            '</head><body><div id="swagger-ui"></div>'
            f'<script src="{_cdn}/swagger-ui-bundle.js"></script>'
            f'<script nonce="{response.csp_nonce}">SwaggerUIBundle({{ url: "/swagger/openapi.json", dom_id: "#swagger-ui" }});</script>'
            '</body></html>'
        )
        response.html(swagger_html)
        _cors.apply(request, response)
        return response
    if request.path == "/swagger/openapi.json":
        from tina4_python.swagger import Swagger as _SwaggerGen
        _swagger = _SwaggerGen()
        _spec = _swagger.generate(Router.get_routes())
        response.json(_spec)
        _cors.apply(request, response)
        return response
    return None


def _route_needs_auth(route: dict, request: Request) -> bool:
    """Whether this request must carry a token on this route.

    A bare ANY route is public for reads and secured for writes (ADR-0019);
    every other route says so with auth_required. A role or permission guard
    always needs a token, whatever order @noauth()/.no_auth() was applied in.
    """
    if route.get("auth_required") or route.get("required_roles") or route.get("required_perms"):
        return True
    return bool(route.get("auth_write_methods")) and \
        str(request.method).upper() not in ("GET", "HEAD", "OPTIONS")


def _check_auth(request: Request, response: Response, route: dict) -> bool:
    """Validate auth on a route. Returns True if handler should be skipped.

    Token slots in order: Bearer header, body formToken, session (a live SSO
    identity, then the session token). A Bearer token that fails verification
    is always a 401, even when the body, the session or a live SSO session
    would authenticate the request: a credential that is presented and fails
    is never skipped in favour of another. The body slot is the one carve-out
    (ADR-0079 s1.3): it carries Frond form tokens, so a body token that is a
    valid form token, or that fails verification (an expired or invalid form
    token), does not end the search; the gate moves on as if no body token
    had been sent.

    TINA4_API_KEY is accepted in the Bearer slot only. It attaches no user, so
    a route with a role or permission guard still refuses it.
    """
    if not _route_needs_auth(route, request):
        return False
    from tina4_python.auth import Auth, is_identity_payload, bearer_token_from_header
    _auth_ok = False
    _failed = False

    def _judge(token):
        """'ok' (identity, request.user set), 'skip' (valid form token) or 'fail'."""
        try:
            _payload = Auth.valid_token_static(token)
        except Exception:
            return "fail"
        if _payload is None:
            return "fail"
        if not is_identity_payload(_payload):
            return "skip"
        # Stash the authenticated payload on the request (REQ-PY-NO-USER,
        # 3.13.99) — a handler/downstream middleware reads it back via
        # request.user.
        request.user = _payload
        return "ok"

    _token = bearer_token_from_header(request.headers.get("authorization", ""))
    if _token:
        # The API-key check goes through validate_api_key, which compares
        # bytes with hmac.compare_digest. A plain `==` on a secret returns as
        # soon as two bytes differ, so response timing leaks the key prefix.
        if Auth.validate_api_key(_token):
            _auth_ok = True
        else:
            _verdict = _judge(_token)
            _auth_ok = _verdict == "ok"
            _failed = _verdict == "fail"
    # Then formToken in the request body (frond.js puts the auth token it
    # received as a FreshToken here; a Frond form token is skipped)
    if not _auth_ok and not _failed:
        _body = getattr(request, "body", None) or {}
        _form_token = _body.get("formToken", "") if isinstance(_body, dict) else ""
        if _form_token and isinstance(_form_token, str):
            # A failed body token is skipped, not refused (ADR-0079 s1.3).
            _auth_ok = _judge(_form_token) == "ok"
            if _auth_ok:
                # Hand the same token back as FreshToken so frond.js can send it
                # in the Authorization header from now on. It is NOT re-signed
                # with a new lifetime: renewal here would let one token be kept
                # alive for ever, so it keeps the expiry it arrived with.
                response.add_header("FreshToken", _form_token)
    # Fall back to session token (for @secured() GET routes after login)
    if not _auth_ok and not _failed:
        _session = getattr(request, "session", None)
        if _session:
            # A provider-verified OIDC identity is handed into the SAME auth
            # gate as JWT, while it is still live (ADR-0079 s5). Provider
            # credentials stay in the reserved Session value and never enter
            # request.user.
            from tina4_python.sso import live_session_identity
            _sso_identity = live_session_identity(_session.get("_tina4_sso"))
            if _sso_identity is not None:
                _auth_ok = True
                request.user = _sso_identity
            _session_token = _session.get("token") if _session else ""
            if not _auth_ok and _session_token:
                try:
                    _payload = Auth.valid_token_static(_session_token)
                    if is_identity_payload(_payload):
                        _auth_ok = True
                        request.user = _payload
                except Exception:
                    pass
    if not _auth_ok:
        # ERR-DEC-02: a browser gets errors/401.twig, an API client the JSON
        # envelope -- the same negotiation every other framework error uses
        # (#342). Was an unconditional JSON body that handed a signed-out form
        # POST raw JSON instead of the sign-in page.
        _render_negotiated_error(
            request, response, 401, _resolve_request_id(request),
            "Valid authorization token required",
        )
        return True
    # ── RBAC guards (Feature 138): authorization AFTER authentication ──
    # Auth passed (401 already ruled out above). If the route carries role/
    # permission guards, the verified payload (request.user) must satisfy them,
    # else 403 — authenticated but forbidden. An API-key auth leaves request.user
    # unset, so it carries no roles and is correctly forbidden from a guarded route.
    _req_roles = route.get("required_roles") or []
    _req_perms = route.get("required_perms") or []
    if _req_roles or _req_perms:
        from tina4_python.core.router import rbac_authorized
        if not rbac_authorized(getattr(request, "user", None), _req_roles, _req_perms):
            # ERR-DEC-02 negotiation (#342): HTML page for a browser, JSON
            # envelope for an API client, both carrying request_id.
            _render_negotiated_error(
                request, response, 403, _resolve_request_id(request),
                "You do not have permission to access this resource",
            )
            return True
    return False


def _is_function_middleware(mw) -> bool:
    """A function-style middleware is a non-class callable that takes 3+ args.

    Class-based middleware uses ``before_*`` / ``after_*`` method-name
    dispatch. Function-based middleware uses Express/FastAPI-style
    ``async def mw(request, response, next_handler)`` with a continuation
    callable that invokes the next layer (or the route handler).
    Documented in chapter 10 for 8+ examples; before tina4-book#141
    PY-10-01 the framework silently ignored the function bodies.
    """
    import inspect
    if isinstance(mw, type):
        return False  # Class — class-based before_*/after_* dispatch
    if not callable(mw):
        return False
    try:
        sig = inspect.signature(mw)
        # The third (or later) parameter is the next_handler continuation.
        return len(sig.parameters) >= 3
    except (TypeError, ValueError):
        return False


def _middleware_method_names(mw_inst, prefix: str) -> list:
    """Prefixed method names on a middleware instance in DEFINITION order.

    Delegates to ``Middleware._discover_methods`` so the dispatch path and
    the ``Middleware`` orchestrator share ONE ordering rule: cross-class =
    registration order (the caller loops ``route["middleware"]`` in order),
    within-class = source-definition order (never ``dir()`` alphabetical).
    """
    from tina4_python.core.middleware import Middleware
    return Middleware._discover_methods(mw_inst, prefix)


def _effective_middleware(route: dict, include_globals: bool = True) -> list:
    """Resolve the middleware that actually runs for a route.

    Global middleware (registered via ``Middleware.use`` / ``Router.use``) runs
    on EVERY route, BEFORE the route's own middleware, in registration order.
    The list is deduped (by class) so a class that is both global and attached
    to the route runs once. This is the fix for issue #55 — globals were
    registered into ``Middleware._global_middleware`` but the dispatcher only
    ever iterated ``route["middleware"]``, so global middleware never ran.
    Mirrors the PHP/Ruby/Node dispatchers, which already fold globals in.
    """
    from tina4_python.core.middleware import Middleware
    resolved = []
    seen = set()
    # POST-match globals only: anything flagged ``pre_match`` already ran in
    # handle() before the route was looked up, and must not run twice.
    #
    # ``include_globals=False`` selects the route's OWN middleware only. The
    # dispatcher needs both halves separately because the auth gate sits
    # between them, and the pre-match pass passes its own list here - without
    # the switch that pass would prepend the post-match globals and run them a
    # second time.
    _globals = list(Middleware.post_match_middleware()) if include_globals else []
    for mw in _globals + list(route.get("middleware", [])):
        key = mw if isinstance(mw, type) else type(mw)
        if key not in seen:
            seen.add(key)
            resolved.append(mw)
    return resolved


def _is_async_callable(fn) -> bool:
    """True for an ``async def`` function, or a callable object whose
    ``__call__`` is one (``iscoroutinefunction`` reports False for those)."""
    return inspect.iscoroutinefunction(fn) or (
        not inspect.isfunction(fn)
        and not inspect.ismethod(fn)
        and inspect.iscoroutinefunction(getattr(fn, "__call__", None))
    )


async def _run_sync_off_loop(fn, *args):
    """Run a sync callable in a worker thread, KEEPING its ContextVar writes.

    ``asyncio.to_thread`` runs the call in a COPY of the context and throws the
    copy away, so a ContextVar a hook sets (a tenant id, a current user) would
    vanish before the handler runs. Hooks used to run on the loop, in the
    request task's own context, where such a write reached the handler and the
    after hooks - so the writes made in the copy are applied back here.
    """
    ctx = contextvars.copy_context()
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, ctx.run, fn, *args)
    for var, value in ctx.items():
        try:
            if var.get() is value:
                continue
        except LookupError:
            pass
        var.set(value)
    return result


async def _call_hook_off_loop(method, request, response):
    """Call one before_/after_ hook the way a route handler is called (#338).

    * ``async def`` hook -> awaited on the loop. It was never awaited before:
      the coroutine object was read as "continue", so its result was lost.
    * a sync hook the APPLICATION registered -> a worker thread, exactly like a
      plain ``def`` handler (#262 / ADR-0074), so a hook doing blocking I/O (a
      DB lookup, a JWKS fetch) stalls its own request, not every request.
    * the framework's own hooks (CORS, CSRF, security headers, rate limit, the
      request log) -> inline. They never block, and a thread hop per built-in
      hook would tax every request for nothing.
    """
    if _is_async_callable(method):
        result = method(request, response)
    elif getattr(method, "__module__", "").startswith("tina4_python."):
        result = method(request, response)
    else:
        result = await _run_sync_off_loop(method, request, response)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _call_hook_inline(method, request, response):
    """Call a hook on the calling thread - the synchronous entry points."""
    result = method(request, response)
    if inspect.isawaitable(result):
        result = await result
    return result


def _drive_sync(coro):
    """Run a middleware pass to completion without an event loop.

    The synchronous ``_run_before_middleware`` / ``_run_after_middleware``
    (generated middleware tests call them) share ONE implementation with the
    dispatcher's async pass. With ``_call_hook_inline`` that pass only
    suspends when an ``async def`` hook really awaits I/O, which needs a loop.
    """
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise RuntimeError(
        "An async middleware hook awaited I/O in a synchronous middleware call. "
        "Run it through the server's dispatcher (or await "
        "_run_before_middleware_async / _run_after_middleware_async)."
    )


async def _before_pass(request: Request, response: Response, route: dict,
                       include_globals: bool, call) -> tuple[Request, Response, bool]:
    """Run class-based before_* middleware methods. Returns (request, response, skip_handler).

    Function-style ``async def mw(req, resp, next_handler)`` middleware is
    skipped here — it's handled by ``_invoke_handler_with_middleware``
    which wraps the route handler with each function's continuation.

    Ordering (v3.13.38): middleware classes run in REGISTRATION order (the
    order of ``route["middleware"]``); within a class, ``before_*`` methods
    run in DEFINITION order, not ``dir()`` alphabetical order.

    Return-value contract: the BEFORE table, ``Middleware.apply_before_result``
    (ADR-0045 as amended): a Response object answers at any status, ``False``
    stops (403 if the response is still default), ``None`` and the framework's
    own ``(request, response)`` pair continue without rebinding, and after
    either a response at 400 or more stops - a fail-closed rule. Anything else
    is a logged protocol error and a clean 500. One implementation, shared with
    the ``Middleware`` orchestrator, so the two entry points cannot drift.

    Resilience (M2): each method call is wrapped — a method that THROWS is
    logged and converted to a clean 500, and the handler is skipped.

    ``call`` decides WHERE each hook runs (#338): ``_call_hook_off_loop`` for
    the dispatcher, ``_call_hook_inline`` for the synchronous entry point.
    """
    from tina4_python.core.middleware import Middleware
    skip = False
    for _mw_cls in _effective_middleware(route, include_globals):
        if _is_function_middleware(_mw_cls):
            continue  # Handled by the continuation wrapper instead
        _mw_inst = _mw_cls() if isinstance(_mw_cls, type) else _mw_cls
        if not Middleware.has_hooks(_mw_inst):
            # The boot refuses one of these (ADR-0123). One that arrived later, or
            # through an entry point without a boot, must not open the route.
            response = Middleware.middleware_500(
                response, _mw_inst, "before_*", Middleware.hookless_error(_mw_cls), request)
            skip = True
            break
        for _attr_name in _middleware_method_names(_mw_inst, "before_"):
            _mw_method = getattr(_mw_inst, _attr_name)
            try:
                _mw_result = await call(_mw_method, request, response)
            except Exception as _err:
                response = Middleware.middleware_500(response, _mw_inst, _attr_name, _err, request)
                skip = True
                break
            response, skip = Middleware.apply_before_result(
                _mw_result, request, response, _mw_inst, _attr_name)
            if skip:
                break
        if skip:
            break
    return request, response, skip


async def _after_pass(request: Request, response: Response, route: dict,
                      include_globals: bool, call) -> tuple[Request, Response]:
    """Run class-based after_* middleware methods.

    Function-style middleware that wraps the handler (with next_handler)
    handles its own "after" code on the return path — no separate pass
    needed for it here.

    Ordering (v3.13.38): same rule as before_* — registration order across
    classes, definition order within a class.

    4xx short-circuit rule (M2): after_* ALWAYS run, even when a before_*
    short-circuited with status >= 400 (the handler was skipped). This lets
    after-middleware add headers / logging on error responses too. All four
    frameworks follow this same rule. There is deliberately no >= 400 legacy
    path here — that would stop the after chain on every error response.

    Return-value contract: the AFTER table, ``Middleware.apply_after_result``
    (ADR-0045): a Response replaces the current one, ``None`` keeps it, so does
    the framework's own pair (with a logged warning), and anything else
    (``False`` included) is a logged protocol error and a clean 500. The after
    chain never stops on a return value.

    Resilience (M2): each after_* call is wrapped — a method that THROWS is
    logged and converted to a clean 500; remaining after_* still run.
    """
    from tina4_python.core.middleware import Middleware
    for _mw_cls in _effective_middleware(route, include_globals):
        if _is_function_middleware(_mw_cls):
            continue
        _mw_inst = _mw_cls() if isinstance(_mw_cls, type) else _mw_cls
        for _attr_name in _middleware_method_names(_mw_inst, "after_"):
            _mw_method = getattr(_mw_inst, _attr_name)
            try:
                _mw_result = await call(_mw_method, request, response)
            except Exception as _err:
                response = Middleware.middleware_500(response, _mw_inst, _attr_name, _err, request)
                continue
            response = Middleware.apply_after_result(
                _mw_result, request, response, _mw_inst, _attr_name)
    return request, response


async def _run_before_middleware_async(request: Request, response: Response, route: dict,
                                       include_globals: bool = True) -> tuple[Request, Response, bool]:
    """The dispatcher's before pass: blocking hooks run off the loop (#338)."""
    return await _before_pass(request, response, route, include_globals, _call_hook_off_loop)


async def _run_after_middleware_async(request: Request, response: Response, route: dict,
                                      include_globals: bool = True) -> tuple[Request, Response]:
    """The dispatcher's after pass: blocking hooks run off the loop (#338)."""
    return await _after_pass(request, response, route, include_globals, _call_hook_off_loop)


def _run_before_middleware(request: Request, response: Response, route: dict, include_globals: bool = True) -> tuple[Request, Response, bool]:
    """Synchronous before pass, for callers without an event loop (generated
    middleware tests). Same contract as ``_before_pass``; hooks run inline."""
    return _drive_sync(_before_pass(request, response, route, include_globals, _call_hook_inline))


def _run_after_middleware(request: Request, response: Response, route: dict, include_globals: bool = True) -> tuple[Request, Response]:
    """Synchronous after pass, for callers without an event loop. Same
    contract as ``_after_pass``; hooks run inline."""
    return _drive_sync(_after_pass(request, response, route, include_globals, _call_hook_inline))


def _make_mw_continuation(mw, inner_next):
    """Build a `next_handler` continuation for a function-style middleware.

    Captures `mw` and the next layer (`inner_next`) in a closure. When
    invoked, calls `mw(req, resp, next_handler=inner_next)`. The
    middleware is responsible for awaiting `inner_next(req, resp)` if it
    wants the chain to continue — otherwise it short-circuits.
    """
    async def wrapper(req, resp):
        return await mw(req, resp, inner_next)
    return wrapper


def _coerce_handler_result(result, response: Response, before: tuple | None = None) -> Response:
    """Turn a handler's return value into a Response (ADR-0050).

    By type, in order: a ``Response`` is used unchanged; ``None`` sends the
    response as the handler left it, and only a response the handler never
    touched (``before`` is its state from just before the call) becomes 204 -
    so a forgotten ``return`` after ``response.json(...)`` never drops the
    body; anything else goes through automatic selection (``response(result)``:
    map/list/model/DatabaseResult/bool/number -> strict JSON, str -> text/plain,
    bytes -> octet-stream, anything else -> ResponseSerializationError).

    Before #289 every non-``Response`` return was silently dropped, so
    ``return {"open": 3}`` answered an empty 200 with no error and no log line.
    """
    if isinstance(result, Response):
        return result
    if result is None:
        if before is not None and response._state() == before:
            response.status_code = 204
        return response
    return response(result)


async def _invoke_handler_with_middleware(request: Request, response: Response, route: dict, params: dict) -> Response:
    """Invoke the route handler, wrapping with any function-style middleware.

    Function-style middleware (``async def mw(req, resp, next_handler)``)
    forms a Russian-doll continuation chain — the first declared
    middleware is the outermost layer; it calls ``next_handler`` to
    descend, and the route handler is the innermost. Class-based
    middleware is dispatched separately by ``_run_before_middleware`` /
    ``_run_after_middleware`` and does not go through this wrapper.
    """
    fn_middlewares = [
        mw for mw in route.get("middleware", [])
        if _is_function_middleware(mw)
    ]

    if not fn_middlewares:
        return await _invoke_handler(request, response, route, params)

    # Build the chain from the inside out: innermost wraps the handler
    # first, then each outer layer wraps that. The result is a callable
    # `next_handler` that, when invoked, runs the whole chain.
    async def call_route_handler(req, resp):
        return await _invoke_handler(req, resp, route, params)

    next_handler = call_route_handler
    for mw in reversed(fn_middlewares):
        next_handler = _make_mw_continuation(mw, next_handler)

    result = await next_handler(request, response)
    return _coerce_handler_result(result, response)


_REQUEST_ARG_NAMES = ("request", "req")
_RESPONSE_ARG_NAMES = ("response", "res")


def _handler_args(handler, request, response, params: dict) -> tuple[list, dict]:
    """Bind a route handler's parameters, POSITION BY POSITION.

    Returns ``(args, kwargs)`` for the call. Each parameter is resolved by its
    own name and annotation:

      1. ``request``/``req`` (or a ``Request`` annotation) gets the request and
         ``response``/``res`` (or a ``Response`` annotation) gets the response,
         even when a path parameter has the same name: a route
         ``/items/{request}`` must not hand the URL segment to the handler's
         request argument (parity with tina4-nodejs#233). That segment is still
         in ``request.params``;
      2. otherwise a path parameter of that name gets its value;
      3. the parameters left after the path parameters are the framework's
         slots. One alone gets the response. With two or more, an unclaimed
         one in the first slot gets the request and in the second the
         response; a later unclaimed one keeps its default (AutoCRUD's
         ``_cls=model_class``) or, without one, gets the response.

    Each value lands at its parameter's own position, so a path parameter
    declared between the two, ``(request, id, response)``, binds correctly.
    Once a parameter is left to its default, later values go by keyword.
    """
    import inspect
    _params = list(inspect.signature(handler).parameters.values())

    _values: dict[int, object] = {}
    _slots: list[int] = []  # params not bound to a path parameter, in order
    for i, p in enumerate(_params):
        if p.kind is p.VAR_KEYWORD:
            continue
        _ann = p.annotation
        if p.name in _REQUEST_ARG_NAMES or _ann is Request or _ann in ("Request", "request"):
            _values[i] = request
            _slots.append(i)
        elif p.name in _RESPONSE_ARG_NAMES or _ann is Response or _ann == "Response":
            _values[i] = response
            _slots.append(i)
        elif p.name in params and p.kind is not p.VAR_POSITIONAL:
            _values[i] = params[p.name]
        else:
            _slots.append(i)

    for position, i in enumerate(_slots):
        if i in _values:
            continue
        if len(_slots) == 1:
            _values[i] = response
        elif position == 0:
            _values[i] = request
        elif position == 1 or _params[i].default is _params[i].empty:
            _values[i] = response
        # else: a later slot with a default keeps it

    _args: list = []
    _kwargs: dict = {}
    _positional = True
    for i, p in enumerate(_params):
        if i not in _values:
            _positional = False
            continue
        if p.kind in (p.POSITIONAL_ONLY, p.VAR_POSITIONAL) or (
                _positional and p.kind is p.POSITIONAL_OR_KEYWORD):
            _args.append(_values[i])
        else:
            _kwargs[p.name] = _values[i]
    return _args, _kwargs


def _read_shape(shape, request: Request, response: Response) -> Response | None:
    """Put the clean data on ``request.data``, or answer the route's 400.

    The answer is the existing envelope - VALIDATION_FAILED, its message the
    first problem's - with every problem added under ``errors``.
    """
    from tina4_python.shapes import ShapeError
    from tina4_python.core.response import error_response
    try:
        request.data = shape.read(request.body)
        return None
    except ShapeError as e:
        envelope = error_response("VALIDATION_FAILED", e.problems[0]["message"], 400)
        envelope["errors"] = e.problems
        return response.json(envelope, 400)


async def _invoke_handler(request: Request, response: Response, route: dict, params: dict) -> Response:
    """Call the route handler with the correct arguments."""
    import inspect
    # tina4: ADR-0124 - a route with a shape reads its body here, after auth and
    # the before-middleware, so bad data never reaches the handler. A route
    # without one carries no "accepts" key and takes no new step at all.
    shape = route.get("accepts")
    if shape is not None:
        refused = _read_shape(shape, request, response)
        if refused is not None:
            return refused
    _args, _kwargs = _handler_args(route["handler"], request, response, params)

    # A SYNC HANDLER RUNS IN A THREAD, AN ASYNC ONE RUNS ON THE LOOP.
    #
    # This used to `await` the handler unconditionally, which had two costs.
    # A plain `def` handler died with "object Response can't be used in 'await'
    # expression" - a message naming neither the handler nor the rule - even
    # though Flask, Django and FastAPI all accept a sync view, so `def` is the
    # first thing a Python developer writes. And there was nowhere for blocking
    # work to go: asyncio runs ONE loop, so anything that blocks it stops every
    # other in-flight request. Measured on 3.13.94 with time.sleep(10) in a
    # route, a trivial route took 9.004s instead of milliseconds.
    #
    # Threading the sync path fixes both at once, and is what Starlette and
    # FastAPI already do. It is also Python's answer to the same problem PHP
    # solved by forking per request: PHP has no threads, Python does.
    #
    # The check happens BEFORE the call, deliberately. Calling first and then
    # asking whether the result is awaitable would already have run the sync
    # handler on the loop, which is the thing being avoided.
    #
    # A callable OBJECT with an async __call__ reports False from
    # iscoroutinefunction(), so its __call__ is checked too - otherwise such a
    # handler would be sent to a thread and its coroutine never awaited.
    _handler = route["handler"]
    _is_async = _is_async_callable(_handler)

    # tina4: ADR-0074 - name the route for the debug warning a sync DB call on
    # the event loop raises. Set per request in this task's own context.
    from tina4_python.database.connection import current_route
    current_route.set(f"{route.get('method', request.method)} {route.get('path', request.path)}")

    before = response._state()
    if _is_async:
        result = await _handler(*_args, **_kwargs)
    else:
        result = await asyncio.to_thread(_handler, *_args, **_kwargs)

    return _coerce_handler_result(result, response, before)


def _handle_route_error(
    error: Exception, request: Request, response: Response,
    request_id: str, is_dev: bool,
) -> Response:
    """Format an error response for a failed route handler.

    Two contracts (v3.13.7):

    1. Fire ``tina4.request.error`` before rendering, so observers
       (centralised logging, APM, Sentry) see the failure even though
       the framework caught it. Payload is a single dict ``{exception,
       request}`` — the canonical shape mirrored by PHP/Ruby/Node.
       Listener exceptions are swallowed so a broken listener can't
       break the 500 page.

    2. In non-debug mode, never put the stack trace in the response
       body (CWE-209). The trace is still available via ``Log.error``
       above and the dev-admin ``BrokenTracker`` in dev mode. The
       framework's own 500.twig now guards the trace block with
       ``{% if error_message %}``.
    """
    Log.error(f"Route error: {type(error).__name__}: {error}", path=request.path)
    _write_broken(request, error)

    try:
        from tina4_python.core.events import emit as _emit
        _emit("tina4.request.error", {"exception": error, "request": request})
    except Exception as listener_err:
        try:
            Log.warning(
                f"Listener for tina4.request.error raised: "
                f"{type(listener_err).__name__}: {listener_err}"
            )
        except Exception:
            pass

    if is_dev:
        try:
            import traceback as _tb
            from tina4_python.dev_admin import BrokenTracker
            BrokenTracker.record(
                type(error).__name__, str(error), _tb.format_exc(),
                {"method": request.method, "path": request.path},
            )
        except Exception:
            pass
        # OVERLAY-DEC-03: guard the dev-overlay render. The call site sits INSIDE
        # this catch, so if the overlay itself throws (a malformed frame, a
        # source-read edge, an unrenderable request value) it would double-fault
        # out of dispatch. Wrap it and fall back to the same safe production page,
        # so a broken overlay still yields a bounded 500 — never a crashed handler.
        try:
            from tina4_python.debug.error_overlay import render_error_overlay
            overlay_html = render_error_overlay(error, request)
            response.status(500).html(overlay_html)
        except Exception as overlay_err:
            try:
                Log.warning(
                    f"Error overlay render failed, serving the safe page: "
                    f"{type(overlay_err).__name__}: {overlay_err}"
                )
            except Exception:
                pass
            _render_negotiated_500(request, response, request_id)
    else:
        # Production: NO traceback in the body. The trace is logged via
        # Log.error above; clients only see the generic page + request_id.
        _render_negotiated_500(request, response, request_id)
    return response


def _render_negotiated_error(request: Request, response: Response, status_code: int,
                             request_id: str, message: str | None = None) -> None:
    """HTML-vs-JSON negotiated error on Accept (ERR-DEC-02), for any status code.

    One implementation of the negotiation contract so every framework error
    looks the same: a browser (Accept not JSON) gets ``errors/{code}.twig`` --
    the app override first, then the framework default -- carrying
    ``request_id``; an API client gets the one JSON envelope (``error, code,
    message, status, request_id``). When no HTML template is found it falls back
    to the JSON envelope rather than an empty page.

    ``message`` overrides the envelope's default wording -- the 401 gate and the
    RBAC 403 keep their specific text this way. For a 500 it MUST stay the
    generic ``"Internal Server Error"`` (CWE-209 -- the real exception never
    reaches the client), so callers pass no message there.
    """
    # The error replaces the representation, not the response: the old body's
    # Content-Disposition goes, every other field set so far (a cookie, the
    # request id, security and CORS headers) stays. Same rule in all four.
    response._drop_representation_fields()
    _wants_json = getattr(request, "wants_json", None) if request is not None else None
    if callable(_wants_json) and _wants_json():

        response.status(status_code).json(_json_error_body(status_code, request_id, message))
        return
    html = _render_error_page(status_code, getattr(request, "path", "") or "", request_id, "")
    if html:
        response.status(status_code).html(html)
    else:
        response.status(status_code).json(_json_error_body(status_code, request_id, message))


def _render_negotiated_500(request: Request, response: Response, request_id: str) -> None:
    """The safe production 500: HTML-vs-JSON negotiated on Accept (ERR-DEC-02).

    Thin wrapper over :func:`_render_negotiated_error` with no ``message`` so the
    JSON client's ``message`` field stays the generic ``"Internal Server Error"``
    (CWE-209 -- never the real exception).
    """
    _render_negotiated_error(request, response, 500, request_id)


def _handle_no_route(request: Request, response: Response, request_id: str) -> Response:
    """Serve static files, templates, landing page, or 404.

    Lookup order at any URL with no registered route:
      1. Static file (public/, src/public/, framework public/, with /
         resolving to index.html so SPAs Just Work)
      2. Auto-routed template from src/templates/pages/ (gated by
         TINA4_TEMPLATE_ROUTING)
      3. Framework landing page — only at "/", and only in dev
         (``TINA4_DEBUG=true``). Production never shows it, so the
         framework version and dev-admin link never leak to real
         users.
      4. 404
    """
    static = _try_static(request.path)
    if static:
        return static
    tpl_file = _resolve_template(request.path)
    if tpl_file:
        from tina4_python.core.response import get_frond
        html = get_frond().render(tpl_file, {})
        response.html(html)
    elif request.path == "/" and _is_dev_mode():
        response.html(_render_landing_page())
    elif request.wants_json():
        # ERR-DEC-02: a JSON API client gets the JSON error body directly --
        # no need to even try the HTML template. ERR-404-REQUESTID: the id
        # rides in the body now too (the response header already carries it
        # unconditionally, feature 43).
        response.status(404).json(_json_error_body(404, request_id))
    else:
        html = _render_error_page(404, request.path, request_id)
        if html:
            response.status(404).html(html)
        else:
            response.status(404).json(_json_error_body(404, request_id))
    return response


def _request_logging_enabled(is_dev: bool) -> bool:
    """Whether to emit a per-request log line (v3.13.14).

    ``TINA4_LOG_REQUESTS`` is the explicit control (true/false). When unset,
    request logging follows dev mode: on under ``TINA4_DEBUG``, off in
    production (so prod doesn't pay the per-request logging cost unless the
    operator opts in). Same contract across all four frameworks.
    """
    from tina4_python.dotenv import is_truthy
    val = os.environ.get("TINA4_LOG_REQUESTS")
    if val is not None and val != "":
        return is_truthy(val)
    return is_dev


# ── The dispatch pipeline ────────────────────────────────────────────
#
# ``handle`` was one 190-line function at cyclomatic complexity 27 against a
# ceiling of 10, on the path of every request. Its concerns are named and
# ordered as DATA below, so the pipeline can be read, tested and compared
# across the four frameworks without reading an implementation.
#
# Two groups, because the function genuinely has two:
#
#   _PRE_MATCH_STAGES   run in order until one RETURNS a Response. That
#                       response is sent AS IS - it does NOT go through the
#                       HEAD strip or ``_finalize_response``. That is existing
#                       behaviour, not a new shortcut: every one of these
#                       branches used a bare ``return`` today.
#   then                match -> dispatch -> HEAD strip -> finalize.
#
# Ordering is BEHAVIOUR, not taste: the CORS preflight answers before rate
# limiting (a browser preflight must not be throttled into a CORS error), dev
# routes beat the router, and the pre-match middleware runs before matching so
# its headers outlive a 401 (ADR-0012).
#
# Same shape as tina4-ruby/lib/tina4/dispatch_pipeline.rb and
# tina4-nodejs/packages/core/src/dispatchPipeline.ts.
def _routing_path(request: Request) -> str:
    """The path the router matches: the raw (still-encoded) path when the
    server sent one, else the decoded ``path``. See ``scope_raw_path``."""
    return request.raw_path or request.path


class DispatchContext:
    """Per-request state shared between stages.

    Exists so a stage can be called with nothing but a context - the
    alternative is stages reading each other's locals, which is the coupling
    the extraction removes. ``request`` and ``response`` are REBOUND by
    middleware, so they live here rather than being passed by value.
    """

    __slots__ = ("request", "response", "request_id", "is_dev", "req_start", "route")

    def __init__(self, request: Request, response: Response, request_id: str):
        self.request = request
        self.response = response
        self.request_id = request_id
        self.is_dev = False
        self.req_start = 0.0
        self.route = None


async def _stage_system_route(ctx: DispatchContext) -> Response | None:
    """Answer health and readiness with framework transport only (ADR-0046).

    FIRST, before the session load, CORS, rate limiting, every middleware and
    route matching: no application code can turn a probe into a 503 or shadow
    it. The request id, the security headers and the request log are the only
    things that touch a system route, and none of them can change its status.
    """
    from tina4_python.core import health
    if health.system_path_of(ctx.request) is None:
        return None
    import time as _time
    from tina4_python.debug.error_overlay import is_debug_mode
    ctx.req_start = _time.perf_counter()
    ctx.is_dev = is_debug_mode()
    await health.answer(ctx.request, ctx.response, __version__)
    _apply_security_headers(ctx.request, ctx.response)
    _strip_head_body(ctx)
    await asyncio.to_thread(_log_request, ctx)
    return ctx.response


async def _stage_load_session(ctx: DispatchContext) -> None:
    """Load the session, off the event loop.

    Session LOAD reads the backend (Redis/Valkey/memcached/MongoDB do a
    blocking socket round-trip; the file backend a blocking file read).
    Offload it so it does not freeze the loop - the handler was threaded for
    the same reason (ADR-0074), but only the handler was. The Session and its
    backend connection are request-local, so a worker thread adds no
    cross-request sharing. A system route never gets here.
    """
    from tina4_python.frond.engine import set_request_session
    await asyncio.to_thread(_init_session, ctx.request)
    # form_token() binds each token to this request's session (CSRF).
    set_request_session(ctx.request.session)
    return None


async def _stage_cors_preflight(ctx: DispatchContext) -> Response | None:
    """Answer a CORS preflight.

    The response also carries the resource's REAL method set as ``Allow``
    (RFC 9110 s9.3.7): a preflight IS an OPTIONS response, so it answers the
    same question a bare OPTIONS does, on top of the CORS policy headers.

    This is CONFORMANCE, not a deviation. The frameworks' own OPTIONS handlers
    already do it - Django's ``View.options()`` sets Allow from
    ``_allowed_methods()``, Express's router auto-answers OPTIONS with Allow.
    The add-on CORS libraries (cors npm, django-cors-headers, rack-cors,
    stack-cors, ASP.NET CORS) omit it, but that is a LAYERING artifact: each
    sits ahead of the framework, so short-circuiting the preflight also skips
    the framework's OPTIONS handler and the header it would have produced.
    Tina4 owns both paths in one dispatcher. See ADR-0013.

    ``Allow`` and ``Access-Control-Allow-Methods`` are NOT interchangeable:
    Allow is what the resource supports, ACAM is what the CORS policy permits
    cross-origin. A policy allowing DELETE on a GET-only route still 405s. An
    unknown path yields "" - the same shape the bare-OPTIONS branch uses - so a
    client can tell "nothing here" from "not told".
    """
    if not _cors.is_preflight(ctx.request):
        return None

    _cors.apply(ctx.request, ctx.response)
    ctx.response.header("Allow", ", ".join(Router.methods_allowed_for_path(_routing_path(ctx.request))))
    ctx.response.status(204)
    return ctx.response


async def _stage_rate_limit(ctx: DispatchContext) -> Response | None:
    """Reject the request when it is over the configured rate limit.

    The 429 answers before any middleware runs, so it takes the security
    headers here: a refusal is still a page that can be framed or sniffed.
    """
    from tina4_python.core.rate_limiter import current_policy, coordinator
    if current_policy().enabled and coordinator().store.scheme != "memory":
        # A shared provider is a network round trip: keep it off the event loop.
        refused = await asyncio.to_thread(_handle_rate_limit, ctx.request, ctx.response)
    else:
        refused = _handle_rate_limit(ctx.request, ctx.response)
    if refused is not None:
        _apply_security_headers(ctx.request, refused)
    return refused


async def _stage_start_timer(ctx: DispatchContext) -> None:
    """Start the request clock and resolve dev mode, for the stages that need them.

    Deliberately AFTER the preflight and rate-limit stages: neither of those
    reaches ``_finalize_response``, so neither is timed today.
    """
    import time as _time
    # OVERLAY-DEC-04: unify the debug gate on the overlay module's
    # ``is_debug_mode()`` so the error-overlay gate (via ``ctx.is_dev`` ->
    # ``_handle_route_error``) has ONE definition, instead of the server
    # recomputing ``is_truthy(TINA4_DEBUG)`` separately. Same value today.
    from tina4_python.debug.error_overlay import is_debug_mode

    ctx.req_start = _time.perf_counter()
    ctx.is_dev = is_debug_mode()
    return None


async def _stage_trailing_slash_redirect(ctx: DispatchContext) -> Response | None:
    """301 ``/foo/`` to ``/foo`` when TINA4_TRAILING_SLASH_REDIRECT is on.

    The root ``/`` is skipped so the homepage still works. Cross-framework
    parity v3.12.4.
    """
    from tina4_python.dotenv import is_truthy

    if not is_truthy(os.environ.get("TINA4_TRAILING_SLASH_REDIRECT", "")):
        return None
    # The target is built from the path as sent, so it keeps its
    # percent-encoding (request.path is the decoded form the router matches).
    sent = ctx.request.raw_path or ctx.request.path
    if len(sent) <= 1 or not sent.endswith("/"):
        return None

    # Collapse any leading run of "/" or "\" so the redirect target stays a
    # same-origin absolute path. Without this, a request for "//evil.com/"
    # normalises to "//evil.com", which a browser treats as the
    # protocol-relative absolute URL of another host — a trailing-slash
    # convenience must never double as an open redirect (security F3).
    canonical = "/" + sent.rstrip("/").lstrip("/\\")
    return ctx.response.status(301).header("location", canonical)


async def _stage_dev_admin(ctx: DispatchContext) -> Response | None:
    """Dev admin, service-health probes and the feedback widget's routes.

    Also catches /ai/api/chat (the SPA's ollama proxy) and the bare
    /ai /vision /embed /image /rag probes that drive the "SERVICES" dots in the
    dev-admin UI. The /__feedback/* routes live OUTSIDE /__dev because the
    widget is for whitelisted END USERS of the shipped app - they should not
    see any /__dev URL in their network tab.
    """
    if not ctx.is_dev:
        return None

    path = ctx.request.path
    if not (path.startswith("/__dev") or path.startswith("/__feedback")
            or path in _DEV_EXTRA_PATHS):
        return None

    return await _handle_dev_admin(ctx.request, ctx.response)


async def _stage_swagger(ctx: DispatchContext) -> Response | None:
    """Swagger UI and the OpenAPI document.

    ``_handle_swagger`` self-gates on ``swagger.is_enabled()``
    (TINA4_SWAGGER_ENABLED, else TINA4_DEBUG), so it is called on any GET: that
    honours an explicit prod-enable AND an explicit dev-disable, both of which
    the old ``_is_dev``-only gate silently ignored.
    """
    if ctx.request.method != "GET":
        return None
    return _handle_swagger(ctx.request, ctx.response)


async def _stage_reset_request_caches(ctx: DispatchContext) -> None:
    """Clear the request-scoped query cache.

    Identical SELECTs are deduped within this request but never served across
    requests (zero cross-request staleness). No-op when TINA4_DB_CACHE=true
    (persistent mode) or when caching is disabled.
    """
    try:
        from tina4_python.database.connection import Database as _Db
        _Db.reset_request_caches()
    except Exception:
        pass
    return None


async def _stage_global_middleware_pre(ctx: DispatchContext) -> Response | None:
    """PRE-MATCH global middleware.

    Runs before a route is even looked up, so CORS and anything else that must
    survive a short-circuit can set headers that outlive a 401/403. Opt in with
    ``pre_match = True``.
    """
    from tina4_python.core.middleware import Middleware as _Mw

    pre = _Mw.pre_match_middleware()
    if not pre:
        return None

    pre_route = {"middleware": pre, "handler": None}
    ctx.request, ctx.response, skip = await _run_before_middleware_async(
        ctx.request, ctx.response, pre_route, include_globals=False
    )
    if not skip:
        return None

    # An after hook may REPLACE the response (ADR-0045), so keep what it returns.
    ctx.request, ctx.response = await _run_after_middleware_async(
        ctx.request, ctx.response, pre_route, include_globals=False)
    # A pre-match refusal answers before the response stages run.
    _apply_security_headers(ctx.request, ctx.response)
    return ctx.response


#: Stages that run before route matching, in order. The first to return a
#: Response answers the request AS IS - no HEAD strip, no finalize.
_PRE_MATCH_STAGES = (
    _stage_system_route,
    _stage_load_session,
    _stage_cors_preflight,
    _stage_rate_limit,
    _stage_start_timer,
    _stage_trailing_slash_redirect,
    _stage_dev_admin,
    _stage_swagger,
    _stage_reset_request_caches,
    _stage_global_middleware_pre,
)

#: Dev-admin paths that live outside /__dev.
_DEV_EXTRA_PATHS = {"/ai/api/chat", "/ai", "/vision", "/embed", "/image", "/rag"}



def _Mw_pre() -> list:
    """The pre-match global middleware, for the after pass.

    A tiny indirection so the dispatch stage does not import Middleware at
    module scope - the rest of this file resolves it lazily too, to keep the
    import graph acyclic.
    """
    from tina4_python.core.middleware import Middleware

    return Middleware.pre_match_middleware()


async def _stage_dispatch_route(ctx: DispatchContext) -> None:
    """Match a route and run it, or fall through to 405 / 404.

    Order inside a matched route, and it is BEHAVIOUR (ADR-0012):
    POST-MATCH globals -> auth gate -> the route's OWN middleware -> handler.

    The globals run BEFORE the gate so a rate limiter can throttle a
    brute-force login and an access log records the 401 - neither is possible
    if they only run on authenticated requests. That is what every mainstream
    framework does: Django ships CsrfViewMiddleware ahead of
    AuthenticationMiddleware and enforces auth in a view decorator after all
    MIDDLEWARE, Laravel runs the `web` group before the `auth` route
    middleware, ASP.NET puts UseAuthorization last before the endpoint.

    The route's OWN middleware stays AFTER the gate, so middleware attached to
    a secured route never processes an unauthenticated request.
    """
    route, params = Router.match(ctx.request.method, _routing_path(ctx.request))
    ctx.route = route

    if not route:
        # Nothing claimed the path. The fallback chain is NOT called from here -
        # it is _FALLBACK_STAGES, walked by handle(). Ordering lives in the
        # lists, never in a call from one stage to another.
        return None

    ctx.request._route_params = params
    ctx.request.attach_route_params()
    # Expose the matched handler so before_* middleware (e.g. CsrfMiddleware)
    # can read handler metadata such as _noauth.
    ctx.request._handler = route.get("handler")

    # tina4: ADR-0074 - name the route BEFORE the first hook runs, so a sync DB
    # call a middleware makes on the loop is reported against this request,
    # not as "a coroutine outside a request" (#338).
    from tina4_python.database.connection import current_route
    current_route.set(f"{route.get('method', ctx.request.method)} {route.get('path', ctx.request.path)}")

    handler_state = None
    try:
        ctx.request, ctx.response, skip = await _run_before_middleware_async(
            ctx.request, ctx.response, {"middleware": [], "handler": route.get("handler")}
        )
        if not skip:
            skip = _check_auth(ctx.request, ctx.response, route)
        # Whether the route's OWN middleware was entered. When a global hook
        # or the auth gate stopped the request first, none of its before-hooks
        # ran, so none of its after-hooks may run either: an after-hook
        # releases what its before-hook acquired.
        route_entered = not skip
        if not skip:
            ctx.request, ctx.response, skip = await _run_before_middleware_async(
                ctx.request, ctx.response, route, include_globals=False
            )
        if not skip:
            handler_state = ctx.response._state()
            ctx.response = await _invoke_handler_with_middleware(
                ctx.request, ctx.response, route, params
            )
        # The AFTER pass runs over EVERY global middleware - both phases - plus
        # the route's own, not just the post-match group.
        #
        # The response phase must cover everything the request phase entered.
        # Running only the post-match group meant a ``pre_match`` middleware's
        # after_* NEVER ran on a successful request: measured 0 runs in 5
        # requests. An acquire/release pair leaked one slot per request,
        # unbounded; a timer started in before_* was never stopped; an access
        # log saw the request and never the response - the very hole ADR-0012
        # moved the globals ahead of the auth gate to close.
        #
        # Worse, it inverted: the pre-match after_* DID run when the pre-match
        # pass short-circuited, so it fired on the error path and not the happy
        # one.
        #
        # Django unwinds its single MIDDLEWARE list in reverse, Laravel runs the
        # response/terminate phase for global, group AND route middleware, Rails
        # runs every declared after_action. Ruby and PHP already did this.
        # Splitting the BEFORE pass by dependency (ADR-0012) says nothing about
        # the after pass: an after hook adds headers or logging and needs no
        # route metadata either way.
        #
        # No double-run: when the pre-match pass short-circuits, handle()
        # returns before ever reaching this.
        _after_route = {
            "middleware": list(_Mw_pre()) + (list(route.get("middleware", [])) if route_entered else []),
            "handler": route.get("handler"),
        }
        ctx.request, ctx.response = await _run_after_middleware_async(ctx.request, ctx.response, _after_route)
    except Exception as e:
        # One buffered builder (ADR-0050): what the failed handler set - a
        # header, a cookie, half a body - is discarded, never committed with
        # the 500. State set before the handler (rate limit, request id) stays.
        if handler_state is not None:
            ctx.response._restore(handler_state)
        ctx.response = _handle_route_error(
            e, ctx.request, ctx.response, ctx.request_id, ctx.is_dev
        )
    return None


def _stage_method_not_allowed(ctx: DispatchContext) -> bool:
    """RFC 9110 conformance, before falling through to 404 / static / template.

    Checks whether the PATH is known to the router under any OTHER method:
      - OPTIONS -> 204 No Content with Allow listing the methods (s9.3.7)
      - any other method (PUT on a GET-only route, TRACE, CONNECT) -> 405 with
        the Allow header (s15.5.6 + s10.2.1)

    Returns True when it answered, so ``_stage_not_found`` is skipped.
    """
    allowed = Router.methods_allowed_for_path(_routing_path(ctx.request))
    if not allowed:
        return False

    allow_header = ", ".join(allowed)
    ctx.response.header("Allow", allow_header)
    if ctx.request.method.upper() == "OPTIONS":
        ctx.response.status(204)
        return True

    ctx.response.status(405).json({
        "error": "Method Not Allowed",
        "path": ctx.request.path,
        "method": ctx.request.method,
        "allow": allowed,
        "status": 405,
    })
    return True


def _stage_not_found(ctx: DispatchContext) -> bool:
    """Nothing claimed the path: static, template, then 404.

    Terminal - it always answers, so it is last in ``_FALLBACK_STAGES``.
    """
    ctx.response = _handle_no_route(ctx.request, ctx.response, ctx.request_id)
    return True


def _apply_security_headers(request: Request, response: Response) -> None:
    """Add every security header the attached middleware would set and ``response`` lacks.

    Only MISSING headers are added, so a value a route or middleware set on
    purpose - a looser frame policy for an embeddable widget, say - is kept.
    A no-op unless ``SecurityHeadersMiddleware`` (or a subclass) is attached.
    """
    from tina4_python.core.middleware import Middleware, SecurityHeadersMiddleware
    for middleware in Middleware.get_global():
        if not (isinstance(middleware, type) and issubclass(middleware, SecurityHeadersMiddleware)):
            continue
        wanted = Response()
        middleware().before_security(request, wanted)
        present = {name.lower() for name, _ in response._headers}
        for name, value in wanted._headers:
            if name.lower() not in present:
                response.header(name, value)


def _stage_rate_limit_headers(ctx: DispatchContext) -> None:
    """Write the global limiter's X-RateLimit-* fields last (ADR-0049).

    They are framework-owned while the limiter is on: whatever a route or
    middleware set under those names is replaced with the decision taken for
    this request.
    """
    from tina4_python.core.rate_limiter import apply_headers
    decision = getattr(ctx.request, "_tina4_rate_decision", None)
    if decision is not None and decision.allowed:
        apply_headers(ctx.response, decision)
    return None


def _stage_security_headers(ctx: DispatchContext) -> None:
    """Every routed or fallback response carries the security headers.

    ``SecurityHeadersMiddleware`` sets them in a ``before_*`` hook, and that
    was the only place they came from, which missed two families of response:

    * anything no route produced (#137) - a static file, the SPA
      ``index.html`` that ``/`` resolves to, an auto-routed template, a 405 or
      a 404 - because global middleware only runs inside a matched route;
    * a REFUSAL by an earlier hook. Global middleware runs in registration
      order, CSRF is attached before the security headers, and a refusing hook
      skips every hook after it: the CSRF 403 went out with no CSP, no
      ``nosniff`` and no frame protection.

    Filling in what is missing here covers both without reordering anyone's
    middleware. The pre-match refusals (rate limit, pre-match middleware)
    return before this stage and apply the same helper themselves.
    """
    _apply_security_headers(ctx.request, ctx.response)
    return None


def _stage_apply_cors(ctx: DispatchContext) -> None:
    """Apply the CORS policy headers to the finished response."""
    _cors.apply(ctx.request, ctx.response)
    return None


def _stage_dev_toolbar_inject(ctx: DispatchContext) -> None:
    """Inject the dev toolbar into an HTML response, in dev mode only.

    Best-effort: a toolbar that fails to render must never break the response
    it was decorating, so the whole thing is guarded.
    """
    if (
        not ctx.is_dev 
        or not ctx.response.content_type 
        or ctx.response.status_code == 204
    ):
        return None
    if "text/html" not in ctx.response.content_type:
        return None
    if ctx.request.path.startswith("/__dev"):
        return None
    # Do not inject the toolbar for a viewer the /__dev gate would refuse (#279):
    # otherwise the page carries toolbar markup whose stylesheet and script 403.
    from tina4_python.dev_admin import dev_toolbar_allowed
    if not dev_toolbar_allowed(ctx.request):
        return None

    try:
        from tina4_python.dev_admin import render_dev_toolbar
        toolbar = render_dev_toolbar(
            ctx.request.method, ctx.request.path,
            ctx.route["path"] if ctx.route else "-",
            ctx.request_id, len(Router.get_routes()),
        ).encode()
        body = ctx.response.content
        ctx.response.content = (
            body.replace(b"</body>", toolbar + b"\n</body>", 1)
            if b"</body>" in body else body + toolbar
        )
    except Exception:
        pass
    return None


def _stage_dev_inspector_capture(ctx: DispatchContext) -> None:
    """Record the request for the /__dev dashboard, in dev mode only.

    Runs AFTER the toolbar injection so ``body_size`` reports what actually
    went on the wire, not the pre-injection body.
    """
    if not ctx.is_dev:
        return None
    try:
        import time as _time
        from tina4_python.dev_admin import RequestInspector
        RequestInspector.capture(
            ctx.request.method, ctx.request.path, ctx.response.status_code,
            (_time.perf_counter() - ctx.req_start) * 1000,
            body_size=len(ctx.response.content) if ctx.response.content else 0,
            ip=ctx.request.ip,
        )
    except Exception:
        pass
    return None


def _log_request(ctx: DispatchContext) -> None:
    """The per-request log line; shared by the request-log stage and the system tier."""
    if not _request_logging_enabled(ctx.is_dev):
        return
    try:
        import time as _time
        elapsed_ms = round((_time.perf_counter() - ctx.req_start) * 1000, 3)
        Log.info(
            f"{ctx.request.method} {ctx.request.path} -> "
            f"{ctx.response.status_code} ({elapsed_ms}ms)"
        )
    except Exception:
        pass


def _stage_request_log(ctx: DispatchContext) -> None:
    """Emit the per-request log line (v3.13.14).

    The dev dashboard's RequestInspector above only feeds the /__dev UI - it
    never reached stdout, so ``tina4 serve`` printed the startup banner then
    went silent even as requests flowed. This lands on stdout (docker logs /
    k8s) like every other log. On by default in dev; opt in in production via
    TINA4_LOG_REQUESTS, to avoid the per-request overhead.
    """
    _log_request(ctx)
    return None


def _session_needs_cookie(session) -> bool:
    """Whether the response must carry this session's cookie.

    A fresh session (only an id: minted for this request and holding no data,
    e.g. the replacement for a cookie the store does not know) was not stored,
    so a cookie for it would name nothing: the next request could not resume it
    and would be handed another one.
    """
    sid = getattr(session, "session_id", None) or getattr(session, "id", None)
    if not sid:
        return False
    # Only a session the store holds: one whose write failed (an outage) would
    # replace the cookie the browser holds with an id that names nothing.
    is_stored = getattr(session, "is_stored", None)
    if callable(is_stored):
        return is_stored()
    is_fresh = getattr(session, "is_fresh", None)
    return not (callable(is_fresh) and is_fresh())


def _session_ended_in_browser(session) -> bool:
    """Whether the request brought a session cookie and called destroy() on that
    session. A session save() found ended by another request is forgotten with
    no cookie (ADR-0087)."""
    destroyed = getattr(session, "is_destroyed", None)
    if not (callable(destroyed) and destroyed()):
        return False
    sid = getattr(session, "session_id", None)
    # A session whose id was kept through a failed store read gets no cookie at
    # all, not even an expiring one (ADR-0021 s6).
    unconfirmed = getattr(session, "is_unconfirmed", None)
    if callable(unconfirmed) and unconfirmed():
        return False
    return not sid and bool(getattr(session, "_incoming_cookie", None)) and hasattr(session, "clear_cookie_header")


def _stage_session_save(ctx: DispatchContext) -> None:
    """Persist the session and set its cookie.

    A brand-new session the route never wrote to is NOT saved - that is what
    stops empty orphaned session files accumulating on disk.

    "Empty" is decided on the RAW data (``len(session)``), never on ``all()``:
    ``all()`` is the user-facing view and hides the reserved SSO keys, so a new
    session holding only ``Sso.login()``'s pending state looked empty and went
    out with no cookie - the provider's callback then arrived without it and
    the first-visit sign-in failed (#135).
    """
    if ctx.request.session is None:
        return None
    session = ctx.request.session
    try:
        if not (getattr(session, "_is_new", False) and len(session) == 0):
            session.save()
            if _session_needs_cookie(session):
                # Route through the single cookie-builder so every
                # TINA4_SESSION_* knob (Secure/HttpOnly/SameSite) and the
                # proxy-aware Secure detection actually take effect. Do NOT
                # hand-write a second Set-Cookie here - that bypass is what made
                # TINA4_SESSION_SECURE a silent no-op (#95).
                ctx.response.header(
                    "set-cookie", session.cookie_header(request=ctx.request)
                )
            elif _session_ended_in_browser(session):
                # The request called destroy() on the session its cookie named:
                # an expired cookie, so the browser stops presenting the dead id.
                ctx.response.header(
                    "set-cookie", session.clear_cookie_header(request=ctx.request)
                )
        # Probabilistic GC (~1% of requests). INSIDE the try and AFTER the save,
        # exactly as before: a session that failed to save does not then get
        # garbage collected. It runs for a new-and-empty session too, which is
        # why it sits outside the save branch rather than in it.
        import random
        if random.randint(1, 100) == 1:
            session.gc()
    except Exception as session_error:
        # Same policy as the read side above: loud, then degrade. Session.save()
        # already logs a backend write failure and returns False without raising,
        # so anything arriving here is a failure OUTSIDE that policy (cookie
        # construction, gc, a strict-mode re-raise) and was previously silent.
        from tina4_python.debug import Log
        from tina4_python.session import session_strict_mode
        Log.error(
            f"Session could not be finalised for this response "
            f"({type(session_error).__name__}): {session_error}"
        )
        if session_strict_mode():
            raise
    return None


def _strip_head_body(ctx: DispatchContext) -> None:
    """Empty a HEAD response's body, keeping the Content-Length the GET would send."""
    if ctx.request.method.upper() != "HEAD":
        return

    body = ctx.response.content if ctx.response.content is not None else b""
    if isinstance(body, str):
        body = body.encode("utf-8")
    if body:
        ctx.response.header("Content-Length", str(len(body)))
        ctx.response.content = b""


def _stage_csrf_cookie(ctx: DispatchContext) -> None:
    """Set the signed CSRF cookie a cookie-bound form token needs, and mark the
    response as never cacheable (ADR-0119). Runs after every after-hook, so a
    Cache-Control a route or middleware set cannot reopen the page to caches."""
    from tina4_python.auth import _resolve_secret
    from tina4_python.core import csrf_cookie
    csrf_cookie.apply(ctx.request, ctx.response, _resolve_secret())
    return None


def _stage_head_strip(ctx: DispatchContext) -> None:
    """RFC 9110 s9.3.2: a HEAD response MUST NOT include content.

    Strips the body unconditionally - even for an explicit ``Router.head()``
    handler that accidentally returned one - and records what Content-Length
    the GET would have sent, because cache validators, link checkers and
    monitoring probes size their estimates from it.

    Python strips LATE, at the single return point; Node wraps write/end EARLY
    because it streams and has no single exit. ADR-0011 keeps the OUTCOME
    shared and the mechanism idiomatic per runtime.
    """
    _strip_head_body(ctx)
    return None


#: Match a route and run it. ``_stage_dispatch_route`` leaves ``ctx.route``
#: None when nothing claimed the path, and the fallback chain below answers.
_POST_MATCH_STAGES = (
    _stage_dispatch_route,
)

#: Walked ONLY when no route matched, in order, until one answers True.
#: ADR-0010 (routes beat files) is why this runs AFTER matching: a file dropped
#: into src/public/ by a build step must never shadow a reviewed route.
_FALLBACK_STAGES = (
    _stage_method_not_allowed,
    _stage_not_found,
)

#: Run over the finished Response on the way out, in order.
#:
#: Order is BEHAVIOUR: the inspector runs AFTER the toolbar injection so its
#: body_size reports what went on the wire, and ``_stage_head_strip`` is LAST
#: because the toolbar injection would otherwise put 8.5KB of markup back into
#: an already-stripped HEAD response - the body removed and then restored. A
#: run without TINA4_DEBUG could not see that. Stripping last also makes
#: Content-Length report the body AFTER injection, which is exactly what the
#: equivalent GET would send (RFC 9110 s9.3.2).
_RESPONSE_STAGES = (
    _stage_rate_limit_headers,
    _stage_security_headers,
    _stage_apply_cors,
    _stage_dev_toolbar_inject,
    _stage_dev_inspector_capture,
    _stage_request_log,
    _stage_csrf_cookie,
    _stage_session_save,
    _stage_head_strip,
)

#: Response stages that do BLOCKING I/O and must run off the event loop (via
#: asyncio.to_thread in the dispatch runner), so one request's session write or
#: log write never freezes the loop for every other in-flight request. The rest
#: of _RESPONSE_STAGES is CPU-only and stays on the loop. See the LOAD offload in
#: handle() and the handler threading in _invoke_handler (ADR-0074).
_OFFLOAD_RESPONSE_STAGES = frozenset({_stage_request_log, _stage_session_save})


async def _run_response_stage(stage, ctx: "DispatchContext") -> None:
    """Run one response stage, OFF the event loop if it does blocking I/O.

    Session SAVE (backend write) and the request-log file write block; offload
    those to a worker thread so one request's I/O never freezes the loop for the
    rest. The CPU-only stages (headers, CORS, toolbar, HEAD strip) stay on the
    loop. ctx is request-local, so running a stage in a thread is safe. The
    branch lives HERE, not in handle(), so the dispatch runner stays flat
    (test_dispatch_pipeline::test_the_god_function_does_not_come_back).
    """
    if stage in _OFFLOAD_RESPONSE_STAGES:
        await asyncio.to_thread(stage, ctx)
    else:
        stage(ctx)


def _resolve_request_id(request: Request) -> str:
    """Honour a well-formed inbound X-Request-ID (sanitized), else generate one.

    sanitize_request_id rejects a CR/LF-bearing, over-long or illegal-charset
    value outright, so an attacker-controlled header can never inject a second
    response header or forge a log line (RID-PY-INJECTION). Pulled out of
    ``handle()`` on its own (feature 43 added this fallback after the dispatch
    extraction's branch-count ceiling was set): it has to run BEFORE
    ``DispatchContext`` exists, so it cannot become a stage, but it can still
    live outside the runner like every other decision the extraction moved out
    - see test_dispatch_pipeline.py::test_the_god_function_does_not_come_back.
    """
    return sanitize_request_id(request.headers.get("x-request-id")) or str(uuid.uuid4())[:8]


async def handle(request: Request) -> Response:
    """Dispatch a pre-built Request through the Tina4 router and return a Response.

    Handles session setup, CORS, rate limiting, routing, auth, middleware,
    dev toolbar injection, and session saving. The caller is responsible
    for sending the response over the wire. Useful for testing and embedding.

    Every branch this used to hold now lives in a named stage. The only control
    flow left here is "walk a list, stop when a stage answers" - four times,
    over ``_PRE_MATCH_STAGES``, ``_POST_MATCH_STAGES``, ``_FALLBACK_STAGES``
    and ``_RESPONSE_STAGES``.
    """
    request_id = _resolve_request_id(request)
    set_request_id(request_id)
    # One CSP nonce per request, published on the contextvar so the inline HTML
    # body and the security middleware's CSP header name the same value. Cleared
    # in finally, exactly like the request id (overlapping requests never share).
    from tina4_python.core.csp import generate_nonce, set_current_nonce, clear_current_nonce
    request_nonce = generate_nonce()
    set_current_nonce(request_nonce)
    from tina4_python.frond.engine import set_request_session, reset_request_session
    from tina4_python.core import csrf_cookie
    session_token = set_request_session(None)
    csrf_cookie_token = csrf_cookie.begin_request(request)
    try:
        response = Response()
        response.csp_nonce = request_nonce
        response.header("x-request-id", request_id)

        ctx = DispatchContext(request, response, request_id)

        for stage in _PRE_MATCH_STAGES:
            answered = await stage(ctx)
            if answered is not None:
                # Sent AS IS: these branches bypass the HEAD strip and finalize,
                # exactly as they did when each was a bare `return`.
                return answered

        for stage in _POST_MATCH_STAGES:
            await stage(ctx)

        if ctx.route is None:
            for stage in _FALLBACK_STAGES:
                if stage(ctx):
                    break

        for stage in _RESPONSE_STAGES:
            await _run_response_stage(stage, ctx)

        return ctx.response
    finally:
        # The request pipeline installs the id before its first log and
        # clears it in `finally` after its last (Decision 12 / LOG-Q03), so an
        # overlapping request can never observe a stale id from a request that
        # already finished. The CSP nonce has the same lifetime.
        clear_request_id()
        clear_current_nonce()
        reset_request_session(session_token)
        csrf_cookie.end_request(csrf_cookie_token)

def asgi(root_dir: str = "src"):
    """Build the ASGI application, with routes discovered.

    Point any ASGI server at this - uvicorn, hypercorn, granian, daphne - when
    you want that server's process model instead of ``tina4 serve``:

        # asgi.py
        from tina4_python.core.server import asgi
        app = asgi()

        $ uvicorn asgi:app --workers 4

    THE DISCOVERY IS THE POINT. Pointing a server straight at ``app`` below
    starts a working ASGI application with NO ROUTES REGISTERED, because
    discovery happens inside ``run()`` and nothing else calls it. Measured: the
    bare app answers /hello with a 404 page, and the same app behind this
    function answers 200. That failure is quiet - the server boots, the health
    page renders, and every application route 404s - so the framework supplies
    the bootstrap rather than leaving each user to find ``_auto_discover``,
    which is private and has no business in a deployment file.

    It runs the SAME ``_bootstrap_application()`` as ``run()`` - env,
    logging, discovery, configured SSO routes, security middleware and
    migrations - so the two entry points cannot drift (#134: asgi() once
    shipped no security headers and never enforced ``TINA4_CSRF=true``).


    :param root_dir: Directory to discover routes from. Defaults to ``src``.
    :return: The ASGI 3 callable.
    """
    _bootstrap_application(root_dir)
    return app


def _attach_security_middleware() -> None:
    """Attach the middleware EVERY serving entry point must carry.

    Shared by ``run()`` and ``asgi()`` so the two bootstraps cannot drift again
    (#134). Both attaches are idempotent (``Middleware.use`` de-dupes).

    CSRF is attached when TINA4_CSRF is enabled (OFF by default - a default app
    has no CSRF gate; TINA4_CSRF=true gates every write route).

    Security headers are registered UNCONDITIONALLY (secure-by-default,
    SECHDR-DEC-01). Unlike CSRF this needs no opt-in - a default app ships
    X-Frame-Options/X-Content-Type-Options/CSP/etc. with no code change. HSTS
    stays HTTPS-only.
    """
    from tina4_python.core.middleware import attach_csrf_from_env, attach_security_headers
    if attach_csrf_from_env():
        Log.info("CSRF protection enabled (TINA4_CSRF) — CsrfMiddleware attached")
    attach_security_headers()


def _load_project_env() -> None:
    """Load .env (real env > .env.local > .env) and apply what was read at import.

    Shared by run() and asgi() so both boots honour the same settings in the
    same order (ADR-0072).
    """
    from tina4_python.dotenv import load_env
    load_env(override=False)



def _transport_rejection(status: int, message: str,
                         close: bool = True) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """Headers and body for a request the server refuses before any route runs.

    One shape for every early refusal (ADR-0068): a compact JSON body, the
    framing headers, and the same security headers a routed response carries
    (SECHDR-DEC-01). No HSTS - the request's scheme is not known yet.

    ``close`` adds ``Connection: close`` for the built-in server, which closes
    after every rejection. Under an ASGI server the connection is that server's
    business: telling uvicorn to close makes it drop the socket while the
    client is still sending, and the client never reads the 413.
    """
    body = json.dumps({"error": message}, separators=(",", ":")).encode()
    carrier = Response()
    SecurityHeadersMiddleware.before_security(None, carrier)
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    if close:
        headers.append((b"connection", b"close"))
    headers += [(name.encode(), value.encode()) for name, value in carrier._headers]
    return headers, body


def _body_too_large_message(size: int, limit: int, source: str = "TINA4_MAX_UPLOAD_SIZE") -> str:
    return f"Request body ({size} bytes) exceeds {source} ({limit} bytes)"


def _body_limit_for(method: str, path: str) -> tuple[int, str]:
    """The body cap for a request, and the name to report it under.

    The route's own ``max_body_size`` when it sets one, else the global
    TINA4_MAX_UPLOAD_SIZE. ``path`` is the raw (still-encoded) path, the same
    one the dispatcher routes on, so both agree on which route this is.
    """
    route_limit = Router.body_limit(method, path)
    if route_limit is None:
        return max_upload_size(), "TINA4_MAX_UPLOAD_SIZE"
    return route_limit, "the route's max_body_size"


class _BodyLimit:
    """The body cap for one ASGI request, looked up only if a body arrives.

    The route lookup is a second walk of the route table, so a request that
    carries no body (most GETs) skips it and keeps the global cap, which it can
    never reach. ``resolve()`` runs the lookup once, before the first body byte
    is counted; ``current()`` is whatever applies now.
    """

    __slots__ = ("_resolved", "method", "path")

    def __init__(self, method: str, path: str):
        self.method = method
        self.path = path
        self._resolved = None

    def resolve(self) -> tuple[int, str]:
        if self._resolved is None:
            self._resolved = _body_limit_for(self.method, self.path)
        return self._resolved

    def current(self) -> tuple[int, str]:
        return self._resolved or (max_upload_size(), "TINA4_MAX_UPLOAD_SIZE")


def _carries_body(content_lengths: list[str], transfer_encodings: list[str]) -> bool:
    """Whether an HTTP/1.1 request head announces a body.

    Without Transfer-Encoding or a non-zero Content-Length there is none
    (RFC 9112 s6.3), so the built-in server need not look the route up.
    """
    return bool(transfer_encodings) or any(value.strip() != "0" for value in content_lengths)



async def _send_payload_too_large(send, received: int, limit: int,
                                  source: str = "TINA4_MAX_UPLOAD_SIZE") -> None:
    """Answer 413 for a body over TINA4_MAX_UPLOAD_SIZE on the ASGI path.

    Written straight to the ASGI `send` rather than routed through the normal
    response path: the request never became a Request object, so there is no
    route, no middleware and no session to run it through. Same bytes as the
    built-in server's refusal.
    """
    headers, body = _transport_rejection(
        413, _body_too_large_message(received, limit, source), close=False)
    await send({"type": "http.response.start", "status": 413, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


# ---------------------------------------------------------------------------
# Built-in server: read one request without ever holding more than the limits
# allow (ADR-0068). The server used to readexactly() whatever Content-Length the
# client declared, before TINA4_MAX_UPLOAD_SIZE was checked anywhere.
# ---------------------------------------------------------------------------

_READ_SIZE = 65536
_ASCII_DIGITS = re.compile(r"[0-9]+")
_HEX_DIGITS = re.compile(rb"[0-9A-Fa-f]+")
_BARE_CR_LF_NUL = re.compile(rb"[\r\n\x00]")


class _RequestRejected(Exception):
    """A request the built-in server answers itself, before any route runs."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class _ConnectionDone(Exception):
    """The peer went away, or never said anything - there is nothing to answer."""


def _declared_body_length(content_lengths: list[str], transfer_encodings: list[str],
                          body_limit: int,
                          limit_source: str = "TINA4_MAX_UPLOAD_SIZE") -> int | None:
    """The declared body length, or None for a chunked body.

    Refuses framing the server cannot read unambiguously, and a declared length
    over the cap before a single body byte is read.
    """
    if transfer_encodings:
        codings = [c.strip().lower() for value in transfer_encodings
                   for c in value.split(",") if c.strip()]
        if content_lengths or codings != ["chunked"]:
            raise _RequestRejected(400, "Invalid Transfer-Encoding")
        return None
    if not content_lengths:
        return 0
    # One Content-Length, ASCII digits only. A second one is refused even when
    # it agrees (ADR-0068): two framing headers are how request smuggling
    # starts, and llhttp (Node) refuses the pair the same way.
    if len(content_lengths) != 1 or not _ASCII_DIGITS.fullmatch(content_lengths[0]):
        raise _RequestRejected(400, "Invalid Content-Length")
    declared = int(content_lengths[0])
    if declared > body_limit:
        raise _RequestRejected(413, _body_too_large_message(declared, body_limit, limit_source))
    return declared


class _BoundedRequestReader:
    """Reads the head and body of one request in reads of at most 64KiB.

    The head may not pass header_limit bytes (431), the body may not pass
    body_limit bytes (413), and a client silent for idle_timeout seconds
    partway through a request gets 408.
    """

    def __init__(self, reader, header_limit: int, body_limit: int, idle_timeout):
        self.reader = reader
        self.header_limit = header_limit
        self.body_limit = body_limit
        self.body_limit_source = "TINA4_MAX_UPLOAD_SIZE"
        self.idle_timeout = idle_timeout
        self.buffer = bytearray()
        self.received_any = False

    async def _fill(self, want: int = _READ_SIZE) -> None:
        try:
            data = await asyncio.wait_for(self.reader.read(min(want, _READ_SIZE)),
                                          self.idle_timeout)
        except asyncio.TimeoutError:
            if self.received_any:
                raise _RequestRejected(408, "Request timed out before it was complete")
            raise _ConnectionDone()
        except (ConnectionError, OSError):
            raise _ConnectionDone()
        if not data:
            raise _ConnectionDone()
        self.received_any = True
        self.buffer += data

    async def _take(self, count: int) -> bytes:
        while len(self.buffer) < count:
            await self._fill(count - len(self.buffer))
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    async def _line(self, limit: int, status: int, message: str) -> bytes:
        while True:
            end = self.buffer.find(b"\r\n")
            if end != -1:
                if end > limit:
                    raise _RequestRejected(status, message)
                line = bytes(self.buffer[:end])
                del self.buffer[:end + 2]
                return line
            if len(self.buffer) > limit:
                raise _RequestRejected(status, message)
            await self._fill()

    async def read_head(self) -> bytes:
        """The request line and headers, without the blank line that ends them."""
        too_large = (431, f"Request header fields exceed TINA4_MAX_REQUEST_HEADER "
                          f"({self.header_limit} bytes)")
        while True:
            end = self.buffer.find(b"\r\n\r\n")
            if end != -1:
                if end + 4 > self.header_limit:
                    raise _RequestRejected(*too_large)
                head = bytes(self.buffer[:end])
                del self.buffer[:end + 4]
                return head
            if len(self.buffer) > self.header_limit:
                raise _RequestRejected(*too_large)
            await self._fill()

    async def read_body(self, declared: int | None) -> bytes:
        if declared is not None:
            return await self._take(declared)  # declared <= body_limit, checked already
        chunks = []
        received = 0
        bad_framing = (400, "Invalid Transfer-Encoding")
        while True:
            size_text = (await self._line(self.header_limit, *bad_framing)).split(b";", 1)[0].strip()
            if not _HEX_DIGITS.fullmatch(size_text):
                raise _RequestRejected(*bad_framing)
            size = int(size_text, 16)
            if size == 0:
                break
            received += size
            if received > self.body_limit:
                raise _RequestRejected(413, _body_too_large_message(
                    received, self.body_limit, self.body_limit_source))
            chunks.append(await self._take(size))
            if await self._take(2) != b"\r\n":
                raise _RequestRejected(*bad_framing)
        while await self._line(self.header_limit, *bad_framing):
            pass  # trailer fields are read and discarded
        return b"".join(chunks)


def _first_unsafe_header(headers) -> str | None:
    """The ADR-0068 reason for the first header that must not be written, else None."""
    for name, value in headers:
        name_text = name.decode("latin-1") if isinstance(name, bytes) else str(name)
        value_text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
        reason = unsafe_header_reason(name_text, value_text)
        if reason:
            return reason
    return None


async def _refuse_unsafe_headers(send, headers) -> bool:
    """ASGI path: answer 500 in the ADR-0068 shape instead of an unsafe header.

    The ASGI server would refuse the header itself (h11 under uvicorn raises and
    drops the connection), but then the client gets no answer at all. True when
    the refusal was sent.
    """
    reason = _first_unsafe_header(headers)
    if reason is None:
        return False
    Log.error(f"Refused to write a response header: {reason}")
    rejection_headers, body = _transport_rejection(500, "Invalid response header", close=False)
    await send({"type": "http.response.start", "status": 500, "headers": rejection_headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})
    return True


def _response_head(status: int, headers) -> bytes | None:
    """The status line and header block, or None when a header is unsafe to write.

    Defence in depth behind Response.header() (ADR-0068): anything that appended
    to the header list directly still cannot put CR, LF or NUL on the wire.
    """
    reason = _first_unsafe_header(headers)
    if reason:
        Log.error(f"Refused to write a response header: {reason}")
        return None
    lines = [f"HTTP/1.1 {status} {_http_reason(status)}\r\n".encode()]
    for name, value in headers:
        name_bytes = name if isinstance(name, bytes) else str(name).encode()
        value_bytes = value if isinstance(value, bytes) else str(value).encode()
        lines.append(name_bytes + b": " + value_bytes + b"\r\n")
    lines.append(b"\r\n")
    return b"".join(lines)


def _rejection_bytes(status: int, message: str) -> bytes:
    headers, body = _transport_rejection(status, message)
    return _response_head(status, headers) + body


async def _answer_and_linger(reader, writer, status: int, message: str) -> None:
    """Write a transport rejection, then drain what the client is still sending.

    Closing with unread bytes in the kernel buffer sends a reset, and the client
    may lose the answer before reading it. So half-close, discard input for up
    to two seconds (memory stays flat - nothing is kept), then close.
    """
    loop = asyncio.get_running_loop()
    try:
        writer.write(_rejection_bytes(status, message))
        await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
        deadline = loop.time() + 2
        while (remaining := deadline - loop.time()) > 0:
            if not await asyncio.wait_for(reader.read(_READ_SIZE), remaining):
                break
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass


def _strip_weak_etag_prefix(tag: str) -> str:
    """Strip an optional leading ``W/`` weak-validator prefix (RFC 7232 S2.3)."""
    tag = tag.strip()
    return tag[2:] if tag.startswith("W/") else tag


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """Match an ``If-None-Match`` header value against ``etag``.

    RFC 7232 S3.2 weak comparison: an optional ``W/`` prefix is ignored on
    both sides, the header may carry a comma-separated candidate list, and
    ``*`` matches any current representation. This used to be an exact
    full-string compare (CE-INM-SEMANTICS) — out of step with the RFC-7232
    matching PHP/Ruby/Node already use for their conditional-GET paths.
    """
    if not etag:
        return False
    target = _strip_weak_etag_prefix(etag)
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate == "*" or _strip_weak_etag_prefix(candidate) == target:
            return True
    return False


async def app(scope: dict, receive, send):
    """ASGI entry point — compatible with uvicorn, hypercorn, granian."""
    if scope["type"] == "lifespan":
        await _handle_lifespan(receive, send)
        return

    if scope["type"] == "websocket":
        await _handle_asgi_websocket(scope, receive, send)
        return

    if scope["type"] != "http":
        return

    body_limit = _BodyLimit(scope.get("method", "GET"), scope_raw_path(scope))
    body = await _read_bounded_body(scope, receive, send, body_limit)
    if body is None:
        return  # over the limit — a 413 was already sent

    # Build request and dispatch. from_scope ALSO refuses on a declared
    # content-length over the limit, which the reader never sees when the
    # client lies about the length or sends nothing.
    upload_limit, limit_source = body_limit.current()
    try:
        request = Request.from_scope(scope, body, upload_limit, limit_source)
    except PayloadTooLarge:
        await _send_payload_too_large(send, len(body), upload_limit, limit_source)
        return
    response = await handle(request)

    # Streaming responses bypass ETag/compression — send immediately.
    if getattr(response, "_is_streaming", False):
        await _send_stream_response(send, response, receive)
        return

    await _send_buffered_response(request, response, send)


async def _wait_for_client_to_close(reader) -> None:
    """Return when the client closes (EOF) or drops (reset) its side of the
    socket. Whatever else it sends is discarded."""
    try:
        while await reader.read(65536):
            pass
    except (ConnectionError, OSError):
        pass


async def _handle_lifespan(receive, send):
    """ASGI lifespan: ONE call carries BOTH events, so this loops (returning
    after the first would make shutdown unreachable). Startup spins up the
    registered background tasks on the PRODUCTION server's event loop — without
    this, background() was a SILENT NO-OP under uvicorn/hypercorn/granian
    (BG-PY-PROD-NOOP). Shutdown stops those tasks and closes ORM-bound
    connections: uvicorn re-raises the signal as run() returns, so a `finally`
    in the starter is unreachable and this is the only production shutdown hook."""
    lifespan_shutdown = None
    lifespan_executor = None
    lifespan_runners = []
    while True:
        msg = await receive()
        if msg["type"] == "lifespan.startup":
            from tina4_python.core import health as _health
            _health.mark_started()
            lifespan_shutdown = asyncio.Event()
            lifespan_executor, lifespan_runners = _spin_up_background_tasks(
                lifespan_shutdown
            )
            _register_framework_closeables(lifespan_executor)
            _shutdown_coordinator.mark_running()
            # Raw TCP services (feature 142) start on the production server's
            # loop too — without this a tcp_service would be a silent no-op
            # under uvicorn/hypercorn/granian, exactly as background() once was.
            from tina4_python import tcp as _tcp_services
            await _tcp_services.start_all(os.environ.get("HOST", "0.0.0.0"))
            await send({"type": "lifespan.startup.complete"})
        elif msg["type"] == "lifespan.shutdown":
            # The production server owns the signal and has already drained
            # HTTP inside ceil(drain) (see _find_production_server), so the
            # coordinator starts here with the drain spent: the hooks and the
            # resource close get the cleanup reserve (ADR-0047).
            budget = _shutdown_coordinator._budget()
            _shutdown_coordinator.begin("lifespan", elapsed=budget.drain_seconds)
            _shutdown_coordinator.enter_draining()
            if lifespan_shutdown is not None:
                lifespan_shutdown.set()
            for runner in lifespan_runners:
                runner.cancel()
            from tina4_python import tcp as _tcp_services
            _tcp_services.stop_accepting_all()
            await _tcp_services.drain_all()
            await _shutdown_coordinator.run_cleanup_async()
            await send({"type": "lifespan.shutdown.complete"})
            return
        else:
            return


async def _read_bounded_body(scope, receive, send, body_limit: _BodyLimit):
    """Read the request body, bounded by the upload limit. Returns the body
    bytes, or None when a 413 was already sent (the caller then returns).

    Refuses on the DECLARED content-length before reading a byte (a client
    announcing 32MB against a 1MB limit gets its answer immediately, like a
    reverse proxy), then caps the ACTUAL bytes per chunk. A list + one join is
    linear; `body += chunk` on immutable bytes is O(N^2) — a 40MB upload once
    took the server from 51MB RSS to 1213MB. Read per request, not at import:
    .env is loaded after this module (#143).

    ``body_limit`` carries the request's method and path. The route's own cap
    (ADR-0121) is looked up when a body is announced or its first byte
    arrives, before any of it is counted; a request with no body never pays
    for the lookup."""
    declared = 0
    for _name, _value in scope.get("headers", []):
        if _name.lower() == b"content-length":
            try:
                declared = int(_value)
            except (TypeError, ValueError):
                declared = 0
            break
    if declared > 0:
        upload_limit, limit_source = body_limit.resolve()
        if declared > upload_limit:
            await _send_payload_too_large(send, declared, upload_limit, limit_source)
            return None

    chunks = []
    received = 0
    too_large = False
    while True:
        msg = await receive()
        chunk = msg.get("body", b"")
        if chunk and not too_large:
            # Already resolved when a length was declared; without one
            # (chunked, or HTTP/2) the first byte is where the cap matters.
            upload_limit, limit_source = body_limit.resolve()
            received += len(chunk)
            if received > upload_limit:
                # Stop accumulating but keep draining: an ASGI server expects
                # the request stream consumed, and abandoning it mid-body can
                # wedge the connection.
                too_large = True
                chunks = []
            else:
                chunks.append(chunk)
        if not msg.get("more_body", False):
            break

    if too_large:
        # 413, not 500: an oversized upload once answered "Internal Server
        # Error", telling the caller to retry the request that will fail again.
        await _send_payload_too_large(send, received, upload_limit, limit_source)
        return None
    return b"".join(chunks)


class _StreamClientGone(Exception):
    """A streamed response's write failed because the client has gone."""


async def _send_stream_response(send, response, receive=None):
    """A streaming response: send the headers, stream the source chunks, then a
    final empty body. Bypasses ETag/compression.

    The client can leave at any moment (a closed tab, a dropped network). The
    server says so through ``receive()`` - after the body, ASGI's receive waits
    and then answers ``http.disconnect`` - or by a write failing. Either way the
    source is stopped and closed, so its ``finally`` runs at once, including a
    generator that is idle waiting for its next event. A client leaving is
    normal: it is logged at DEBUG, never as a source error.
    """
    stream_headers = [(b"content-type", response.content_type.encode())]
    for name, value in response._headers:
        stream_headers.append((name.lower().encode(), value.encode()))
    for cookie_str in response._cookies:
        stream_headers.append((b"set-cookie", cookie_str.encode()))
    if await _refuse_unsafe_headers(send, stream_headers):
        return
    await send({"type": "http.response.start", "status": response.status_code, "headers": stream_headers})

    source = response._stream_source
    pump = asyncio.ensure_future(_pump_stream(send, source))
    watch = asyncio.ensure_future(_wait_for_disconnect(receive))
    ended = False
    try:
        done, _ = await asyncio.wait({pump, watch}, return_when=asyncio.FIRST_COMPLETED)
        ended = pump in done and pump.result()
    finally:
        # Every way out - the source ran out, the client left, or the server
        # cancelled the request (cancellation is re-raised, never swallowed) -
        # stops both tasks and closes the source.
        pump.cancel()
        watch.cancel()
        await asyncio.gather(pump, watch, return_exceptions=True)
        await _close_stream_source(source)

    if not ended:
        Log.debug("SSE/stream client disconnected")
        return
    try:
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    except OSError as exc:
        Log.debug(f"SSE/stream client disconnected: {type(exc).__name__}: {exc}")


async def _pump_stream(send, source) -> bool:
    """Send every chunk of the source. True when it ran out (or raised, which is
    logged), False when a write failed because the client has gone."""

    async def deliver(chunk):
        if isinstance(chunk, str):
            chunk = chunk.encode()
        try:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        except OSError as exc:
            raise _StreamClientGone() from exc
        # Yield to the loop after every chunk. A send() can return without
        # suspending (uvicorn's does for a client that has gone), so a source
        # that never awaits would otherwise spin here forever, starving the
        # loop - and the watcher that would notice the client left.
        await asyncio.sleep(0)

    try:
        if hasattr(source, "__aiter__"):
            async for chunk in source:
                await deliver(chunk)
        elif hasattr(source, "__iter__"):
            for chunk in source:
                await deliver(chunk)
    except _StreamClientGone:
        return False
    except Exception as exc:
        # The generator itself raised mid-stream. Log and stop cleanly - fall
        # through to the final empty-body send rather than crashing the worker.
        Log.error(f"SSE/stream source error: {exc}")
    return True


async def _wait_for_disconnect(receive) -> None:
    """Return once the server reports the client has gone.

    After the request body, an ASGI receive() blocks until it can answer
    http.disconnect. A server that answers anything else cannot tell us, so this
    waits until it is cancelled and a failed write is the only signal left.
    """
    if receive is not None:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return
    await asyncio.get_running_loop().create_future()


async def _close_stream_source(source) -> None:
    """Close the source best-effort, so its ``finally`` runs now. A source that
    already ran out (or raised) is closed already, and closing it is a no-op."""
    try:
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            await aclose()
            return
        close = getattr(source, "close", None)
        if close is not None:
            close()
    except Exception as exc:  # noqa: BLE001 - cleanup must never fail the request
        Log.debug(f"SSE/stream source close failed: {type(exc).__name__}: {exc}")


#: A file response is buffered only when compression needs the bytes: the
#: client takes gzip, the type compresses, and the file is at most this big.
#: Everything else streams, so Content-Length never lies and memory stays flat.
_COMPRESS_FILE_LIMIT = 1024 * 1024
#: One read from a served file. The transport waits for the client between
#: reads (backpressure), so a slow reader holds one chunk, not the file.
_FILE_CHUNK = 64 * 1024
_NO_CONTENT_STATUSES = frozenset({204, 205, 304})


async def _stream_file(response, send) -> None:
    """Send the response's opened regular file in bounded chunks."""
    handle, remaining = response._file, response._file_size
    if remaining == 0:
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return
    while remaining > 0:
        chunk = await asyncio.to_thread(handle.read, min(_FILE_CHUNK, remaining))
        if not chunk:
            # The file shrank after Content-Length went out: end short, which
            # makes the server close the connection rather than lie.
            Log.error("response.file(): the file shrank while it was being sent")
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        remaining -= len(chunk)
        await send({"type": "http.response.body", "body": chunk, "more_body": remaining > 0})


async def _send_body(request, response, send) -> None:
    """The one body commit: nothing for HEAD or a bodyless status, a streamed
    file, or the buffered bytes."""
    if request.method.upper() == "HEAD" or response.status_code in _NO_CONTENT_STATUSES:
        await send({"type": "http.response.body", "body": b""})
    elif response._file is not None:
        await _stream_file(response, send)
    else:
        await send({"type": "http.response.body", "body": response.content})


async def _send_buffered_response(request, response, send):
    """Commit a non-streaming response once, closing any file it selected."""
    try:
        await _commit_response(request, response, send)
    finally:
        response._drop_file()


async def _commit_response(request, response, send):
    """Feedback-widget injection, then the ETag / Last-Modified conditional-GET
    check (304), then the headers and body."""
    _inject_feedback_widget(request, response)
    accept_encoding = request.headers.get("accept-encoding", "")
    if (response._file is not None and "gzip" in accept_encoding
            and _is_compressible(response.content_type or "")):
        await asyncio.to_thread(response._buffer_small_file, _COMPRESS_FILE_LIMIT)
    headers = response.build_headers(accept_encoding)
    if await _refuse_unsafe_headers(send, headers):
        return
    validator_headers = _validator_headers(headers)
    if _is_not_modified(request, dict(validator_headers)):
        # A 304 MUST echo the validators it would have carried on 200 (RFC 9110
        # 15.4.5) so an intermediary cache can refresh freshness from the empty
        # body. CE-PY-304-DROPS-VALIDATORS: this used to send an EMPTY header list.
        await send({"type": "http.response.start", "status": 304, "headers": validator_headers})
        await send({"type": "http.response.body", "body": b""})
        return
    await send({"type": "http.response.start", "status": response.status_code, "headers": headers})
    await _send_body(request, response, send)


def _validator_headers(headers) -> list[tuple[bytes, bytes]]:
    """The ETag and Last-Modified a 200 would carry (the last of each), in that order."""
    found = {}
    for name, value in headers:
        if name in (b"etag", b"last-modified"):
            found[name] = value
    return [(name, found[name]) for name in (b"etag", b"last-modified") if found.get(name)]


def _is_not_modified(request, validators: dict) -> bool:
    """The conditional-GET decision. If-None-Match takes precedence over
    If-Modified-Since (RFC 9110 13.1.3); If-Modified-Since only answers 304 for
    a response carrying a Last-Modified (static assets), and never on garbage."""
    etag = validators.get(b"etag", b"").decode()
    if_none_match = request.headers.get("if-none-match", "")
    if if_none_match:
        return _etag_matches(if_none_match, etag)
    if_modified_since = request.headers.get("if-modified-since", "")
    last_modified = validators.get(b"last-modified", b"").decode()
    if not (if_modified_since and last_modified):
        return False
    try:
        return parsedate_to_datetime(last_modified) <= parsedate_to_datetime(if_modified_since)
    except (TypeError, ValueError):
        return False


def _inject_feedback_widget(request, response) -> None:
    """Customer feedback widget injection — adds the widget <script> to HTML
    responses for whitelisted users. No-op when the feature is off, the user
    isn't whitelisted, or the body isn't HTML. Done BEFORE the header build so
    the injected bytes are in the ETag hash + Content-Length."""
    try:
        if (
            response.content
            and isinstance(response.content, (bytes, bytearray))
            and "text/html" in (response.content_type or "").lower()
        ):
            from tina4_python.dev_admin import inject_feedback_widget
            response.content = inject_feedback_widget(request, bytes(response.content))
    except Exception:
        pass  # Injection is best-effort — never break the response.


def _has_hidden_segment(path: str) -> bool:
    """Whether any '/'-segment of ``path`` is hidden (begins with a dot).

    Refuses a dotfile (``.env``, ``.git/config``, ``.htpasswd``); a ``..`` segment
    also begins with a dot, so this doubles as a belt on traversal.
    """
    return any(seg.startswith(".") for seg in path.split("/") if seg)


def _confined_static_path(base_dir: Path, relative: str) -> Path | None:
    """Resolve ``relative`` under ``base_dir``, confined the way PHP's reference
    guard is (ADR-0050): return the REAL path only when it is a regular file whose
    resolved location stays under the resolved base dir (so a symlink or a
    sibling-prefix escape is refused) and names no dotfile segment. Else ``None``.

    ``Path.resolve`` follows symlinks and ``relative_to`` is separator-aware, so a
    symlink pointing outside, a ``publicsecret`` sibling-prefix and a ``..`` escape
    all fail containment — a bare lexical ``..`` check would miss the symlink.
    """
    try:
        real_dir = base_dir.resolve(strict=True)
        real_path = (base_dir / relative).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not real_path.is_file():
        return None
    try:
        rel = real_path.relative_to(real_dir)
    except ValueError:
        return None  # escapes the public root (symlink, sibling-prefix or ..)
    if _has_hidden_segment(rel.as_posix()):
        return None  # a symlink pointing AT a dotfile inside the public dir
    return real_path


def _try_static(path: str) -> Response | None:
    """Serve static files. Searches multiple directories.

    Search order (first match wins), unified across the four frameworks
    (ST-SEARCHDIR-DIVERGE):
    1. TINA4_PUBLIC_DIR env var (if set)
    2. public/           (simple, IDE-friendly)
    3. src/public/       (nested convention)
    4. tina4_python/public/  (framework built-in assets, always last)

    Every candidate is confined under its search dir with a realpath +
    trailing-separator check and a dotfile block (ADR-0050), so a ``..`` escape, a
    symlink pointing outside the public dir, a sibling-prefix dir and a dotfile
    (``.env``/``.git``) are all refused.

    Index resolution: when ``path`` is ``/`` or ends with ``/``, the lookup
    appends ``index.html`` so a Vite/SPA build with ``src/public/index.html``
    serves at the matching URL — no custom ``@get("/")`` route needed.
    """
    clean = path.lstrip("/")

    # Security: refuse an up-level segment or a dotfile before touching the
    # filesystem (defense in depth; the realpath confinement below is what
    # actually stops a symlink escape).
    if _has_hidden_segment(clean):
        return None

    # The framework ships the Swagger UI as STATIC assets under
    # tina4_python/public/swagger/. Static serving is independent of the gated
    # /swagger routes, so without this check the UI stays reachable in production
    # via '/swagger/', '/swagger/index.html' or '/swagger/oauth2-redirect.html'
    # even when swagger is disabled -- silently bypassing TINA4_SWAGGER_ENABLED /
    # TINA4_DEBUG. (A bare '/swagger' already 404s because index resolution below
    # only fires for '' or a trailing slash, which is why this leak hid.)
    # Checked BEFORE index resolution so the trailing-slash form is caught too.
    if clean == "swagger" or clean.startswith("swagger/"):
        from tina4_python.swagger import is_enabled as _swagger_enabled
        if not _swagger_enabled():
            return None

    # Index resolution: '/' or '/foo/' -> append 'index.html' so SPA builds
    # in src/public/ Just Work without a custom root route.
    if clean == "" or clean.endswith("/"):
        clean = clean + "index.html"

    search_dirs: list[Path] = []
    custom = os.environ.get("TINA4_PUBLIC_DIR")
    if custom:
        search_dirs.append(Path(custom))
    search_dirs.append(Path("public"))
    search_dirs.append(Path("src/public"))
    # Framework built-in assets (tina4.min.js, frond.min.js, tina4.min.css, tina4-dev-admin.min.js, etc.)
    search_dirs.append(Path(__file__).resolve().parent.parent / "public")

    for base_dir in search_dirs:
        real_path = _confined_static_path(base_dir, clean)
        if real_path is None:
            continue
        resp = Response()
        resp.file(str(real_path))
        stat = real_path.stat()
        # Static assets may be cached but must be revalidated on every use, so
        # a redeployed file reaches the browser on the next load without a
        # manual hard refresh. The ETag is a cheap weak size+mtime validator
        # (CE-DEC-02) — the SAME pinned format PHP/Ruby/Node use for a static
        # file, so a client behind a reverse proxy sees an identical validator
        # regardless of backend language. It is set here, before
        # build_headers() runs, so build_headers() never overwrites it with
        # its strong content-hash ETag (that one is for dynamic responses).
        # Last-Modified is added too (the pipeline honours If-Modified-Since
        # -> 304) so both validators match the other frameworks.
        resp.header("cache-control", "no-cache, must-revalidate")
        resp.header("etag", f'W/"{stat.st_size}-{int(stat.st_mtime)}"')
        resp.header("last-modified", formatdate(stat.st_mtime, usegmt=True))
        return resp
    return None


def _write_broken(request: Request, error: Exception):
    """Write a .broken file for the health check."""
    import json
    import traceback
    from datetime import datetime, timezone

    broken_dir = Path("data/.broken")
    broken_dir.mkdir(parents=True, exist_ok=True)

    error_type = type(error).__name__
    ts = datetime.now(timezone.utc)
    filename = f"{ts.strftime('%Y-%m-%dT%H%M%S')}_{error_type}.broken"

    # Deduplicate — update existing if same error type + location
    tb_lines = traceback.format_exception(type(error), error, error.__traceback__)
    location = tb_lines[-2].strip() if len(tb_lines) >= 2 else "unknown"

    for existing in broken_dir.glob("*.broken"):
        if error_type in existing.name:
            try:
                data = json.loads(existing.read_text(encoding="utf-8"))
                data["last_seen"] = ts.isoformat()
                data["occurrence_count"] = data.get("occurrence_count", 1) + 1
                existing.write_text(json.dumps(data, indent=2), encoding="utf-8")
                return
            except Exception:
                pass

    data = {
        "timestamp": ts.isoformat(),
        # The canonical, already-sanitized id for THIS request (set by dispatch),
        # not the raw inbound header — so the stored .broken record can never
        # carry an attacker-injected value and matches the logs + response header.
        "request_id": get_request_id() or "",
        "error_type": error_type,
        "message": str(error),
        "location": location,
        "stack_trace": "".join(tb_lines),
        "request": {
            "method": request.method,
            "path": request.path,
            "ip": request.ip,
        },
        "first_seen": ts.isoformat(),
        "last_seen": ts.isoformat(),
        "occurrence_count": 1,
        "resolved": False,
    }

    (broken_dir / filename).write_text(json.dumps(data, indent=2), encoding="utf-8")


def _find_production_server():
    """Check for production ASGI servers, return (name, start_func) or None.

    Priority order: uvicorn > hypercorn > granian.
    Returns None if no production server is installed.
    """
    try:
        import uvicorn
        def _start_uvicorn(host, port, asgi_app):
            # uvicorn bounds only the drain, and its knob is whole seconds: it
            # gets ceil(drain), and the hooks + resource close run after it in
            # the lifespan shutdown, inside the reserve (ADR-0047).
            uvicorn.run(asgi_app, host=host, port=port, log_level="info",
                        timeout_graceful_shutdown=drain_whole_seconds(resolve_budget()))
        return "uvicorn", _start_uvicorn
    except ImportError:
        pass
    try:
        import hypercorn.asyncio
        import hypercorn.config
        def _start_hypercorn(host, port, asgi_app):
            import asyncio
            cfg = hypercorn.config.Config()
            cfg.bind = [f"{host}:{port}"]
            cfg.graceful_timeout = resolve_budget().drain_seconds
            asyncio.run(hypercorn.asyncio.serve(asgi_app, cfg))
        return "hypercorn", _start_hypercorn
    except ImportError:
        pass
    try:
        import granian
        def _start_granian(host, port, asgi_app):
            from granian import Granian
            Log.warning(
                "granian has no request-drain deadline, so TINA4_SHUTDOWN_TIMEOUT "
                "is NOT honoured on this path (workers_kill_timeout is when to kill "
                "a worker, not how long to drain)"
            )
            g = Granian("tina4_python.core.server:app", address=host, port=port, interface="asgi")
            g.serve()
        return "granian", _start_granian
    except ImportError:
        pass
    return None


def _kill_port(port: int) -> None:
    """Reclaim *port* from a stale Tina4 dev server via the shared, guarded path.

    This is the runtime bind-failure fallback. It used to SIGTERM whatever held
    the port with NONE of the CLI's guards -- no identity check, no container
    guard, no PID-safety filter -- so a foreign holder (another dev server, a
    database) was killed on any bind failure. It now routes through the SAME
    identity-checked helper the CLI uses (TAKEOVER-DEC-02), so only a
    PID-file-confirmed Tina4 dev server is ever signalled.

    Raises RuntimeError when the port is held by a non-Tina4 process (or takeover
    is opted out / disabled outside dev), so the bind fails loudly with a clear
    message instead of killing an innocent process.
    """
    from tina4_python.core.port_takeover import (
        take_over_port, is_dev, no_takeover_opted_out,
    )

    result = take_over_port(port, dev=is_dev(), no_takeover=no_takeover_opted_out())
    if result.reclaimed:
        print(f"  {result.message}")
        return
    if result.refused:
        raise RuntimeError(result.message)
    # NOTHING / SKIPPED_CONTAINER: nothing to reclaim -- let the real bind decide.


def _find_available_port(start: int, host: str = "127.0.0.1") -> int:
    """Check if *start* is available on *host*; if not, reclaim it and return *start*.

    The auto-increment behaviour is intentionally removed — the server always
    claims the requested port.  If killing fails a RuntimeError is raised.

    The probe binds the address the server is about to bind, with the server's
    own socket options (port_takeover._bindable). It used to bind 127.0.0.1
    with SO_REUSEADDR whatever the host, so a stale server on TINA4_HOST went
    unseen and the real bind died with "address already in use"; on Windows,
    where a specific-address bind succeeds beside a wildcard listener, every
    0.0.0.0 server missed its takeover that way.
    """
    from tina4_python.core.port_takeover import _bindable
    if not _bindable(host, start):
        _kill_port(start)
    return start


#: ADR-0070: a CI runner sets one of these. It counts as set when its value,
#: trimmed and lower-cased, is non-empty and not "false", "0", "no" or "off"
#: (so CI=true and CI=woodpecker are CI; CI=no is not).
_CI_ENVIRONMENT_VARIABLES = ("CI", "CONTINUOUS_INTEGRATION", "GITHUB_ACTIONS", "GITLAB_CI",
                             "BUILDKITE", "JENKINS_URL", "TF_BUILD", "TEAMCITY_VERSION")
_CI_NOT_SET_VALUES = ("false", "0", "no", "off")


def _should_open_browser(is_debug: bool, no_browser: bool) -> bool:
    """ADR-0070: open a browser only in debug, with no veto from the flag,
    TINA4_NO_BROWSER or a CI variable."""
    from tina4_python.dotenv import is_truthy
    if not is_debug or no_browser or is_truthy(os.environ.get("TINA4_NO_BROWSER", "")):
        return False
    for name in _CI_ENVIRONMENT_VARIABLES:
        value = os.environ.get(name, "").strip().lower()
        if value and value not in _CI_NOT_SET_VALUES:
            return False
    return True


def _open_browser(url: str):
    """Open *url* in the default browser after a short delay."""
    import webbrowser
    import threading
    threading.Timer(2.0, webbrowser.open, args=[url]).start()


def resolve_config(cli_host: str | None = None, cli_port: int | None = None) -> tuple[str, int]:
    """Resolve host/port with priority: CLI flag > ENV var > default.

    Args:
        cli_host: Host from CLI flag (--host or positional), or None.
        cli_port: Port from CLI flag (--port or positional), or None.

    Returns:
        (host, port) tuple with resolved values.
    """
    # DEVADMIN-DEC-02: in dev/serve mode the dashboard exposes an unauthenticated
    # file/SQL/RCE surface, so the DEFAULT bind is loopback, not 0.0.0.0. Only the
    # default changes: production is unaffected (it passes an explicit host - the
    # Docker CMD `app.py 0.0.0.0:PORT`, or uvicorn --host - which wins here, and
    # prod does not set TINA4_DEBUG), and a developer who WANTS network exposure
    # sets TINA4_HOST=0.0.0.0 to override deliberately.
    from tina4_python.dotenv import is_truthy
    default_host = "127.0.0.1" if is_truthy(os.environ.get("TINA4_DEBUG", "")) else "0.0.0.0"
    default_port = 7146

    # Host: CLI flag > TINA4_HOST env > HOST env > default.
    # TINA4_HOST takes precedence over the legacy plain HOST so a stray
    # OS-level HOST (common on shared CI runners) can't silently override
    # the framework's bind address. See cross-framework v3.12.4 plan.
    if cli_host is not None:
        host = cli_host
    else:
        host = os.environ.get("TINA4_HOST") or os.environ.get("HOST", default_host)

    # Port: CLI flag > TINA4_PORT > PORT (deprecated) > default.
    #
    # This used to read PORT and nothing else, so TINA4_PORT - the name the CLI
    # documents and prefers, and the one every .env sets - was IGNORED on the
    # one path that binds the socket. An operator setting it saw the server
    # come up on the default port with no complaint. It cost two benchmark runs
    # in one afternoon before anyone read this function.
    #
    # Bare PORT is deprecated: it is a name anything can set, and a stray
    # OS-level PORT on a shared runner should never outrank the framework's own
    # variable. It is still honoured so no deployment breaks, and warns so the
    # migration actually happens. Removal is 3.14.
    if cli_port is not None:
        port = cli_port
    else:
        tina4_port = os.environ.get("TINA4_PORT")
        legacy_port = os.environ.get("PORT")
        if tina4_port and tina4_port.isdigit():
            port = int(tina4_port)
        elif legacy_port and legacy_port.isdigit():
            port = int(legacy_port)
            _warn_deprecated_port(port)
        else:
            port = default_port

    return host, port


def loopback_bind_hosts(host: str) -> list[str]:
    """Sibling loopback addresses to ALSO listen on, so ``localhost`` reaches
    the dev server whether the OS resolves it to IPv4 (127.0.0.1) or IPv6 (::1).

    Windows resolves ``localhost`` to ``::1`` FIRST, so a server bound only to
    127.0.0.1 — or 0.0.0.0, the IPv4 wildcard, which does NOT cover IPv6 —
    refused the browser with ERR_CONNECTION_REFUSED even though it was serving.
    Binding both loopback families closes that gap.

    Returns only the families a direct bind of ``host`` does not already cover.
    A host that is neither loopback nor a wildcard yields an empty list — an
    explicit LAN address is left exactly as asked. The host is normalised
    (whitespace and IPv6 brackets stripped, lower-cased) so ``" [::1] "`` maps
    the same as ``"::1"``. Addresses are returned WITHOUT brackets: Python's
    asyncio/socket layer takes a bare ``"::1"``.

    Mirrors PHP ``Server::loopbackBindHosts`` (which returns bracketed forms
    because PHP's stream_socket_server needs them).

    Args:
        host: The host the main socket binds.

    Returns:
        Extra bind addresses (possibly empty).
    """
    normalized = host.strip().strip("[]").lower()

    return {
        "localhost": ["127.0.0.1", "::1"],
        "127.0.0.1": ["::1"],
        "0.0.0.0": ["::1"],
        "::1": ["127.0.0.1"],
        "::": ["127.0.0.1"],
    }.get(normalized, [])


async def _bind_loopback_siblings(handler, host: str, port: int) -> list:
    """Best-effort listeners on the sibling loopback family (see
    :func:`loopback_bind_hosts`), serving the SAME ``handler`` as the primary.

    Each sibling bind is wrapped: a family the primary socket already answers
    (EADDRINUSE), or one this host cannot provide (EADDRNOTAVAIL / EAFNOSUPPORT),
    raises ``OSError`` and is skipped. A sibling failure NEVER fails startup —
    the primary bind owns that. Returns the asyncio servers that bound (possibly
    empty); the caller closes them alongside the primary.
    """
    servers = []
    for sibling_host in loopback_bind_hosts(host):
        try:
            servers.append(await asyncio.start_server(handler, sibling_host, port))
        except OSError as sibling_error:
            Log.debug(
                f"Loopback sibling {sibling_host}:{port} not bound "
                f"({type(sibling_error).__name__}: {sibling_error}) — skipping"
            )
    return servers


_PORT_DEPRECATION_WARNED = False


def _warn_deprecated_port(port: int) -> None:
    """Warn ONCE that bare PORT was used instead of TINA4_PORT.

    Once, because resolve_config can be called more than once per process and
    a warning repeated on every call is a warning people filter out.
    """
    global _PORT_DEPRECATION_WARNED
    if _PORT_DEPRECATION_WARNED:
        return
    _PORT_DEPRECATION_WARNED = True
    Log.warning(
        f"PORT is deprecated and will be removed in 3.14 - use TINA4_PORT "
        f"instead (binding port {port} from PORT)"
    )


def banner_surface_lines(
    port: int, *, swagger_enabled: bool, dev_admin_enabled: bool
) -> tuple[str, str]:
    """Build the startup banner's optional surface lines (issue #99).

    Only advertise a surface that is actually REACHABLE. In production, or with
    ``TINA4_DEBUG`` off, ``/swagger`` and ``/__dev`` return 404 -- printing them
    anyway both misleads an operator into believing a dev surface is exposed and
    sends a developer to a dead link.

    Kept as a pure function of (port, two booleans) so the contract is unit
    testable without booting a server and grepping stdout. Parity: PHP
    ``App::bannerSurfaceLines``, Ruby ``Tina4.banner_surface_lines``, Node
    ``bannerSurfaceLines``.

    :return: ``(swagger_line, dashboard_line)`` -- each either empty, or a
             newline followed by the banner row, ready to interpolate.
    """
    swagger_line = (
        f"\n  Swagger:   http://localhost:{port}/swagger" if swagger_enabled else ""
    )
    dashboard_line = (
        f"\n  Dashboard: http://localhost:{port}/__dev" if dev_admin_enabled else ""
    )
    return swagger_line, dashboard_line


def _print_banner(host: str, port: int, server_name: str = "asyncio", ai_port: int | None = None):
    """Print the Tina4 Slant ASCII banner to stdout (not through the logger)."""
    from tina4_python.dotenv import is_truthy

    is_debug = is_truthy(os.environ.get("TINA4_DEBUG", ""))
    log_level = os.environ.get("TINA4_LOG_LEVEL", "error").upper()
    display = "localhost" if host in ("0.0.0.0", "::") else host

    # Blue color for Python, only when stdout is a TTY
    color = "\033[34m" if sys.stdout.isatty() else ""
    reset = "\033[0m" if sys.stdout.isatty() else ""

    ai_port_line = f"\n  Test Port: http://{display}:{ai_port} (stable — no hot-reload)" if ai_port else ""

    # Only advertise a surface that is actually reachable (issue #99).
    from tina4_python.swagger import is_enabled as _swagger_enabled
    swagger_line, dashboard_line = banner_surface_lines(
        port, swagger_enabled=_swagger_enabled(), dev_admin_enabled=is_debug
    )

    banner = f"""{color}
  ______ _             __ __
 /_  __/(_)___  ____ _/ // /
  / /  / / __ \\/ __ `/ // /_
 / /  / / / / / /_/ /__  __/
/_/  /_/_/ /_/\\__,_/  /_/
{reset}
  Tina4 Python v{__version__} — The Intelligent Native Application 4ramework

  Server:    http://{display}:{port} ({server_name}){swagger_line}{dashboard_line}
  Debug:     {"ON" if is_debug else "OFF"} (Log level: {log_level}){ai_port_line}
"""
    print(banner)


# Legacy env var names that v3.12 has retired. If any of these are set in
# the environment we refuse to boot — silently ignoring them would cause
# auth/db/mail to fall back to defaults with no warning. Each maps to its
# new TINA4_-prefixed canonical name (or DROPPED for deleted features).
_LEGACY_ENV_VARS: dict[str, str] = {
    "DATABASE_URL":           "TINA4_DATABASE_URL",
    "DATABASE_USERNAME":      "TINA4_DATABASE_USERNAME",
    "DATABASE_PASSWORD":      "TINA4_DATABASE_PASSWORD",
    "DB_URL":                 "TINA4_DATABASE_URL",
    "SECRET":                 "TINA4_SECRET",
    "API_KEY":                "TINA4_API_KEY",
    "JWT_ALGORITHM":          "TINA4_JWT_ALGORITHM",
    "SMTP_HOST":              "TINA4_MAIL_HOST",
    "SMTP_PORT":              "TINA4_MAIL_PORT",
    "SMTP_USERNAME":          "TINA4_MAIL_USERNAME",
    "SMTP_PASSWORD":          "TINA4_MAIL_PASSWORD",
    "SMTP_FROM":              "TINA4_MAIL_FROM",
    "SMTP_FROM_NAME":         "TINA4_MAIL_FROM_NAME",
    "IMAP_HOST":              "TINA4_MAIL_IMAP_HOST",
    "IMAP_PORT":              "TINA4_MAIL_IMAP_PORT",
    "IMAP_USER":              "TINA4_MAIL_IMAP_USERNAME",
    "IMAP_PASS":              "TINA4_MAIL_IMAP_PASSWORD",
    "HOST_NAME":              "TINA4_HOST_NAME",
    "SWAGGER_TITLE":          "TINA4_SWAGGER_TITLE",
    "SWAGGER_DESCRIPTION":    "TINA4_SWAGGER_DESCRIPTION",
    "SWAGGER_VERSION":        "TINA4_SWAGGER_VERSION",
    "ORM_PLURAL_TABLE_NAMES": "TINA4_ORM_PLURAL_TABLE_NAMES",
}


def _check_legacy_env_vars() -> None:
    """Refuse to boot if pre-3.12 un-prefixed env vars are still set.

    Tina4 v3.12 hard-renamed every framework-specific env var to use the
    ``TINA4_`` prefix. Booting silently with a legacy ``DATABASE_URL`` or
    ``SECRET`` would let auth, DB, or mail fall back to insecure defaults
    while the user thought their config was being read. Better to die
    loudly with a list of names to fix.

    Bypass with ``TINA4_ALLOW_LEGACY_ENV=true`` in CI / migration scripts
    that genuinely need both names set during a transition window.
    """
    if os.environ.get("TINA4_ALLOW_LEGACY_ENV", "").lower() in ("true", "1", "yes"):
        return
    found = sorted(name for name in _LEGACY_ENV_VARS if name in os.environ)
    if not found:
        return
    msg = ["", "─" * 72,
           "Tina4 v3.12 requires TINA4_ prefix on all framework env vars.",
           "Your environment still has these legacy names:",
           ""]
    for old in found:
        new = _LEGACY_ENV_VARS[old]
        msg.append(f"    {old:<28}  →  {new}")
    msg.extend(["",
                "Note: these may come from a .env file loaded by dotenv, not just",
                "the runtime environment — check your image / build context (a .env",
                "baked into a Docker image is loaded at startup) as well as k8s/CI env.",
                "",
                "FIX: run `tina4 env --migrate` to rewrite your .env automatically",
                "(it renames every legacy name to its TINA4_ form in place).",
                "Or rename manually. See https://tina4.com/release/3.12.0",
                "Set TINA4_ALLOW_LEGACY_ENV=true to bypass during migration.",
                "─" * 72, ""])
    print("\n".join(msg), file=sys.stderr)
    sys.exit(2)


_URL_USERINFO = re.compile(r"://[^/\s@]*@")


def _strip_url_credentials(text: str) -> str:
    """``text`` with every URL's ``user:pass@`` removed - safe for a boot log."""
    from tina4_python.database.database_url import redact_url
    return _URL_USERINFO.sub("://", redact_url(text))


def _auto_migrate_on_startup(migration_folder: str = "migrations") -> None:
    """Apply pending DB migrations on startup — NON-BREAKING.

    When a ``migrations/`` folder exists (with at least one ``.sql`` file) and
    ``TINA4_AUTO_MIGRATE`` is not disabled, pending migrations are applied during
    boot so the schema is current with no manual ``tina4 migrate`` step. A
    failure here is logged LOUD and the service STILL starts — a bad migration
    must never take the backend down. (The explicit ``tina4 migrate`` CLI stays
    fail-fast so CI still gets a non-zero exit.)

    Disable with ``TINA4_AUTO_MIGRATE=false`` — e.g. multi-instance production
    that migrates as a separate deploy step (concurrent first-apply can race).
    """
    from pathlib import Path
    from tina4_python.dotenv import is_truthy

    from tina4_python.migration.runner import _migration_source_files

    folder = Path(migration_folder)
    # Both .sql AND .py migrations count — the runner applies both, so a .py-only
    # migrations folder must still trigger startup auto-migration (#268). Reuse
    # the one discovery helper so this gate and the runner never disagree.
    if not folder.is_dir() or not _migration_source_files(folder):
        return  # no migrations → nothing to do (silent)
    if not is_truthy(os.environ.get("TINA4_AUTO_MIGRATE", "true")):
        Log.debug("TINA4_AUTO_MIGRATE is off — skipping startup migrations")
        return

    configured_url = os.environ.get("TINA4_DATABASE_URL", "").strip()
    try:
        from tina4_python.database import Database
        db = Database()  # resolves TINA4_DATABASE_URL (framework default if unset)
    except Exception as exc:
        # Only an unset TINA4_DATABASE_URL is "no database configured". A set
        # but unreachable one must say so, or the operator chases a missing
        # setting that is in fact present (review of tina4-ruby#172).
        if configured_url:
            Log.debug(
                "Startup migrations skipped (database configured but could not "
                f"connect to {_strip_url_credentials(configured_url)}): "
                f"{_strip_url_credentials(str(exc))}"
            )
        else:
            Log.debug(
                "Startup migrations skipped (no database configured): "
                f"{_strip_url_credentials(str(exc))}"
            )
        return

    try:
        from tina4_python.migration import migrate
        applied = migrate(db)
        if applied:
            Log.info(f"Applied {len(applied)} pending migration(s) on startup")
    except Exception as exc:
        Log.error(
            f"Startup auto-migration failed: {exc} — the service is starting "
            "anyway. Run `tina4 migrate` to retry."
        )
    finally:
        try:
            db.close()  # transient migration connection — don't leak it at boot
        except Exception:
            pass


def _bootstrap_application(root_dir: str = "src") -> None:
    """Build the application: everything run() does apart from serving it.

    ONE boot sequence for both entry points. ``run()`` calls it before its
    own server loop and ``asgi()`` calls it before handing ``app`` to uvicorn
    / hypercorn / granian. It used to be written out inside ``run()`` alone,
    and ``asgi()`` drifted: no security headers or CSRF (#134), and no
    configured SSO routes - ``/auth/login`` was a 404 under uvicorn. Anything
    that shapes the application belongs HERE, never in one entry point.

    Not here, because they are about serving, not the application: the
    ``tina4 serve`` launch gate, host/port resolution, the pidfile, the banner
    and the server loop itself.
    """
    # Refuse to boot with v3.11 / v2 era un-prefixed env vars set.
    _check_legacy_env_vars()

    # Ensure CWD is on sys.path so auto-discovered modules can be imported
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    # Load env so vars are available for logger init. ONE call - load_env()
    # applies real-env > .env.local > .env itself (see the note above). A
    # previously-generated dev secret in .env.local is still picked up when no
    # real value is set, and TINA4_ENV_FILE still names the .env while
    # .env.local beside it keeps applying.
    _load_project_env()

    # Fail-safe dev secret: if TINA4_SECRET is blank AND we are in dev (not CI,
    # not prod), mint a per-machine random secret, persist it to .env.local
    # (gitignored), and set it in the process env for this run. In CI/prod this
    # emits an actionable warning instead. Runs after env load, before auth is
    # used. Never crashes boot — file-write failures fall back to in-memory.
    from tina4_python.auth import ensure_dev_secret, require_boot_secret, InsecureSecretError
    ensure_dev_secret()

    # Refuse to serve with a secret anyone can reproduce: blank outside dev, or
    # set but shorter than 32 bytes in any mode (ADR-0079 s2). Printed, not
    # logged, because the logger is not configured yet and this is the one
    # message the operator must see.
    try:
        require_boot_secret()
    except InsecureSecretError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)

    # Init logger. Bootstrap invents NO explicit defaults (LOG-I01 / Decision
    # 17): call configure() with no arguments so level/format/output all
    # resolve purely from TINA4_LOG_* env + the framework default, exactly
    # like any other first-use caller. Passing computed values here as
    # explicit arguments would leak them into the "argument" precedence tier
    # and make an operator's env unable to override the framework's own guess.
    Log.configure()

    # The rate-limit policy is read once, here. A value that cannot work stops
    # the boot with a message naming the setting, like the secret check above.
    from tina4_python.core.rate_limiter import RateLimitConfigError
    try:
        _refresh_rate_limit_from_env()
    except RateLimitConfigError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)

    # The health and readiness paths and the readiness deadline are resolved
    # once, here, after .env (ADR-0046). An invalid or colliding value stops the
    # boot: a probe pointed at a path nobody serves fails quietly in production.
    from tina4_python.core import health as _health
    try:
        _health.configure()
    except _health.SystemRouteError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)
    _health.mark_started()

    # The CORS policy likewise: resolved once, now that .env is loaded, and
    # validated - '*' with credentials or any value that cannot work stops the
    # boot naming the setting (ADR-0048).
    from tina4_python.core.middleware import CorsConfigError
    try:
        _refresh_cors_from_env()
    except CorsConfigError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)

    # The shutdown budget is read once, here, and a value that cannot be one
    # stops the boot naming TINA4_SHUTDOWN_TIMEOUT (ADR-0047). It used to warn
    # and drain for 30s instead, so a typo silently changed the behaviour.
    try:
        _shutdown_coordinator.budget = resolve_budget()
    except ShutdownConfigError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)

    # Install a top-level exception hook so uncaught exceptions bubbling
    # out of anything (a route handler, a background task, the event
    # loop itself on startup) land in logs/error.log. Without this,
    # an uncaught exception surfaces only via Python's default stderr
    # writer and never touches Log — the same gap PHP had before its
    # set_exception_handler fix. Chains to the previous hook so any
    # debugger / IDE hook already in place still fires.
    import sys as _sys
    import traceback as _traceback
    _prior_excepthook = _sys.excepthook

    def _tina4_excepthook(exc_type, exc_value, exc_tb):
        # KeyboardInterrupt is a user-initiated Ctrl+C, not an error —
        # defer to the prior hook (which prints a clean traceback).
        if issubclass(exc_type, KeyboardInterrupt):
            _prior_excepthook(exc_type, exc_value, exc_tb)
            return
        try:
            trace_text = "".join(_traceback.format_exception(exc_type, exc_value, exc_tb))
            Log.error(
                f"Uncaught {exc_type.__name__}: {exc_value}",
                trace=trace_text,
            )
        except Exception:
            # If logging itself fails (disk full, permissions, logger
            # not initialised yet), fall through to the prior hook so
            # the user still sees something in stderr.
            pass
        _prior_excepthook(exc_type, exc_value, exc_tb)

    # asgi() may bootstrap more than once in one process (tests, reloaders):
    # install the hook once, or every uncaught error is logged once per boot.
    _tina4_excepthook._tina4 = True
    if not getattr(_prior_excepthook, "_tina4", False):
        _sys.excepthook = _tina4_excepthook

    # Ensure folders
    _ensure_folders()

    # Auto-wire i18n → Frond global t() if locale files exist
    _auto_wire_i18n()

    # Auto-discover routes. Outside debug this pass is strict (ADR-0112,
    # #336): a module that fails to import stops the boot, exactly like the
    # insecure-secret refusal above, instead of serving without it - an
    # import-time guard or the middleware it registers would otherwise be
    # silently missing while /health answers 200.
    try:
        _auto_discover(root_dir, strict=_strict_discover())
    except DiscoveryError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)
    # Configuration-first OIDC: canonical routes appear only when configured,
    # after app discovery so collisions fail loudly rather than overwrite.
    from tina4_python.sso import Sso as _Sso
    _Sso.mount_configured()
    # A route on an exact health/readiness path could never run: the system
    # tier answers those paths first (ADR-0046). Refuse it at boot instead.
    conflicts = _health.reserved_conflicts(Router.get_routes())
    if conflicts:
        print(f"\n  These routes claim a reserved health/readiness path and can never run: "
              f"{', '.join(conflicts)}. Move them to another path.\n", file=sys.stderr)
        sys.exit(1)
    # A middleware without a hook would never run: a guard that guards nothing.
    # Refuse it at boot instead (ADR-0123).
    from tina4_python.core.middleware import Middleware, MiddlewareConfigError
    try:
        Middleware.assert_hooks(Router.get_routes())
    except MiddlewareConfigError as exc:
        print(f"\n  {exc}\n", file=sys.stderr)
        sys.exit(1)
    route_count = len(Router.get_routes())
    Log.info(f"Discovered {route_count} routes")

    # Security headers + CSRF - the same attach asgi() performs (#134).
    _attach_security_middleware()

    # Apply pending DB migrations on startup (non-breaking — see helper).
    _auto_migrate_on_startup()

    # File watching is handled by the Rust CLI (tina4 serve). In debug mode the
    # framework receives POST /__dev/api/reload and pushes an instant reload over
    # the /__dev_reload WebSocket; the mtime counter is the polling fallback.
    from tina4_python.dotenv import is_truthy as _is_truthy
    if _is_truthy(os.environ.get("TINA4_DEBUG", "")):
        _register_dev_reload_ws()


def run(host: str | None = None, port: int | None = None, no_browser: bool = False, no_reload: bool = False):
    """Start the Tina4 dev server.

    Discovers routes from src/, starts ASGI server, handles shutdown.

    Args:
        host: Bind address. Falls back to HOST env var, then 0.0.0.0.
        port: Bind port. Falls back to PORT env var, then 7146.
        no_browser: If True, do not open browser on startup.
        no_reload: If True, disable the file watcher / live-reload.
    """
    # ── Require tina4 CLI ─────────────────────────────────────────
    # The framework must be launched via `tina4 serve`, not `python app.py`.
    # The tina4 CLI passes --managed when spawning the server process.
    # Users can bypass this by adding TINA4_OVERRIDE_CLIENT=true to .env
    is_managed = "--managed" in sys.argv
    if not is_managed and os.environ.get("TINA4_OVERRIDE_CLIENT") != "true":
        # Load .env early so TINA4_OVERRIDE_CLIENT can be read.
        # ONE call: load_env() with no argument treats the cwd as the ROOT and
        # applies real-env > .env.local > .env itself. It used to be two calls
        # here and two more below, and a caller who got the order or the
        # override flag wrong let a stray gitignored .env.local clobber an
        # explicitly-set real env var. The rule now lives in one place.
        from tina4_python.dotenv import load_env
        load_env(override=False)
        if os.environ.get("TINA4_OVERRIDE_CLIENT") != "true":
            print()
            print("=" * 60)
            print()
            print("  Tina4 must be started with the tina4 CLI:")
            print()
            print("    tina4 serve              (development)")
            print("    tina4 serve --production (production)")
            print()
            print("  Install: cargo install tina4")
            print("  Docs:    https://tina4.com")
            print()
            print("  To run directly, add to .env:")
            print("    TINA4_OVERRIDE_CLIENT=true")
            print()
            print("=" * 60)
            print()
            sys.exit(1)

    if no_reload:
        os.environ["TINA4_NO_RELOAD"] = "true"

    # Everything that builds the application - env, logging, discovery, SSO,
    # security middleware, migrations - is the bootstrap asgi() runs too.
    _bootstrap_application("src")

    # Resolve host/port (CLI arg > ENV > default)
    host, port = resolve_config(cli_host=host, cli_port=port)

    # Claim the requested port — reclaim it only from a stale Tina4 dev server
    port = _find_available_port(port, host)

    # Record THIS process as the Tina4 dev server on this port, so a later
    # `tina4 serve` can identify it as reclaimable (the identity signal behind
    # TAKEOVER-DEC-01). Removed on clean exit; a fresh bind overwrites a stale one.
    from tina4_python.core.port_takeover import write_pidfile, remove_pidfile
    write_pidfile(port)
    import atexit
    atexit.register(remove_pidfile, port)

    # Detect production server (unless TINA4_DEBUG is true)
    from tina4_python.dotenv import is_truthy
    is_debug = is_truthy(os.environ.get("TINA4_DEBUG", ""))

    # File watching is handled by the Rust CLI (tina4 serve). The framework
    # only needs to receive POST /__dev/api/reload, re-import the changed
    # module in-process, and push an instant reload over the /__dev_reload
    # WebSocket. The mtime counter at /__dev/api/mtime is the polling
    # fallback for when that socket is down. No internal watcher.

    # TINA4_DEFAULT_WEBSERVER=TRUE pins Tina4's own built-in webserver, so an
    # operator (or CI) can exercise it deterministically without also turning on
    # debug mode and everything that comes with it. Unset/FALSE is unchanged:
    # a production ASGI server is used when one is installed.
    use_builtin_webserver = is_truthy(os.environ.get("TINA4_DEFAULT_WEBSERVER", ""))

    prod = None
    if not is_debug and not use_builtin_webserver:
        prod = _find_production_server()

    server_name = prod[0] if prod else "asyncio"

    # Determine AI dev port (port+1) when debug is on and not suppressed
    _no_ai_port = os.environ.get("TINA4_NO_AI_PORT", "").lower() in ("true", "1", "yes")
    _ai_port = (port + 1000) if (is_debug and not _no_ai_port) else None
    # The test port is port + 1000, so a main port above 64535 pushes it past the
    # 65535 ceiling and the bind raises OverflowError (not OSError, so the bind's
    # own guard below misses it) and the server dies. Ephemeral ports run to 65535,
    # so a harness that grabs a free port hits this often. Skip the test port in
    # that range, with a word, instead of crashing (tina4-python#260).
    if _ai_port is not None and _ai_port > 65535:
        Log.warning(
            f"Test port {_ai_port} (main port {port} + 1000) is above the maximum 65535 — "
            f"skipping it. Use a main port at or below 64535, or set TINA4_NO_AI_PORT=true."
        )
        _ai_port = None

    # Banner — printed directly to stdout, not through the logger.
    # TINA4_SUPPRESS=true silences the startup banner (useful in CI / Docker
    # logs where the ASCII art is just noise). Cross-framework parity v3.12.4.
    from tina4_python.dotenv import is_truthy as _is_truthy
    if not _is_truthy(os.environ.get("TINA4_SUPPRESS", "")):
        _print_banner(host, port, server_name, ai_port=_ai_port)

    display = "localhost" if host in ("0.0.0.0", "::") else host
    Log.info(f"Server started http://{display}:{port} ({server_name})")
    if _ai_port:
        Log.info(f"Test port: http://{display}:{_ai_port} (stable — no hot-reload)")

    # Open a browser only for a developer at a keyboard: debug on, no
    # TINA4_NO_BROWSER, no --no-browser, and not under CI. A test server or a
    # production boot must never open a tab on the machine it runs on.
    if _should_open_browser(is_debug, no_browser):
        _open_browser(f"http://{display}:{port}")

    # Use production server if available
    if prod:
        name, starter = prod
        Log.info(f"Production server: {name}")
        # Databases are closed from the ASGI lifespan.shutdown handler in app(),
        # NOT here: uvicorn re-raises the signal as it returns, so the process
        # dies inside starter() and any cleanup after this call is unreachable.
        try:
            starter(host, port, app)
        except KeyboardInterrupt:
            pass
        return

    # Fall back to built-in asyncio dev server
    Log.info("Development server: asyncio")

    # Graceful shutdown
    shutdown = asyncio.Event()

    def _signal_handler(reason="signal", *_):
        # The coordinator enters QUIESCING exactly once; a second signal while
        # the first shutdown is under way changes nothing (ADR-0047).
        if _shutdown_coordinator.begin(str(reason)):
            shutdown.set()

    # Run ASGI server
    async def _serve():
        from asyncio import start_server

        header_limit = _resolve_limit("TINA4_MAX_REQUEST_HEADER", 65536)
        idle_timeout = _resolve_limit("TINA4_REQUEST_TIMEOUT", 30, zero_allowed=True) or None

        async def _handle_connection(reader, writer):
            """Minimal HTTP/1.1 → ASGI bridge for dev server.

            HTTP/1.1 connections stay open for the next request (pipelined or
            not) until either side says close; one reader carries any bytes
            already received for the next request.
            """
            request_reader = _BoundedRequestReader(
                reader, header_limit, max_upload_size(), idle_timeout)
            try:
                while await _serve_one_request(reader, writer, request_reader):
                    # Silence between requests is an idle keep-alive, not a
                    # stalled request: it closes quietly, without a 408.
                    request_reader.received_any = bool(request_reader.buffer)
            finally:
                # Every path out closes the socket - including the ones that
                # used to raise past this handler and leak it.
                if not writer.is_closing():
                    writer.close()

        async def _serve_one_request(reader, writer, request_reader) -> bool:
            """Serve one request. True when the connection stays open for the next."""
            try:
                raw = await request_reader.read_head()
                # A bare CR, LF or NUL means the head does not split the way
                # the client's other hops would split it. Refuse it.
                if _BARE_CR_LF_NUL.search(raw.replace(b"\r\n", b"")):
                    raise _RequestRejected(400, "Malformed request head")

                lines = raw.decode(errors="replace").split("\r\n")
                # Parse request line
                parts = lines[0].split(" ", 2)
                if len(parts) < 2:
                    return False

                method = parts[0]
                raw_path = parts[1]
                path, _, qs = raw_path.partition("?")

                # Parse headers
                headers = []
                content_lengths = []
                transfer_encodings = []
                for line in lines[1:]:
                    if ":" in line:
                        name, _, value = line.partition(":")
                        name = name.strip().lower()
                        value = value.strip()
                        headers.append([name.encode(), value.encode()])
                        if name == "content-length":
                            content_lengths.append(value)
                        elif name == "transfer-encoding":
                            transfer_encodings.append(value)

                # Check for WebSocket upgrade before reading body
                _header_dict = {k.decode(): v.decode() for k, v in headers}
                if _header_dict.get("upgrade", "").lower() == "websocket":
                    if hasattr(writer, "_tina4_ai_port") and path == "/__dev_reload":
                        writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                        await writer.drain()
                        return False
                    await _handle_dev_websocket(reader, writer, _header_dict, path, qs)
                    return False

                # HTTP/1.1 is persistent unless the client says close; an
                # HTTP/1.0 client gets one answer and a close.
                version = parts[2].strip() if len(parts) > 2 else "HTTP/1.0"
                keep_alive = (version == "HTTP/1.1"
                              and "close" not in _header_dict.get("connection", "").lower())

                # The cap is enforced BEFORE and WHILE the body is read, never
                # after: a declared length over it is refused unread, and every
                # read is bounded. The head is in, so the route - and its own
                # max_body_size - is known before a body byte is read. A head
                # that announces no body skips the route lookup.
                if _carries_body(content_lengths, transfer_encodings):
                    upload_limit, limit_source = _body_limit_for(method, path)
                else:
                    upload_limit, limit_source = max_upload_size(), "TINA4_MAX_UPLOAD_SIZE"
                request_reader.body_limit = upload_limit
                request_reader.body_limit_source = limit_source
                declared = _declared_body_length(
                    content_lengths, transfer_encodings, upload_limit, limit_source)
                body = await request_reader.read_body(declared)
            except _RequestRejected as rejected:
                await _answer_and_linger(reader, writer, rejected.status, rejected.message)
                return False
            except _ConnectionDone:
                return False

            # Build ASGI scope
            addr = writer.get_extra_info("peername") or ("127.0.0.1", 0)
            scope = {
                "type": "http",
                "method": method,
                "path": path,
                # The path exactly as the request line carried it, still
                # percent-encoded - what ASGI servers put in raw_path, and what
                # Request.from_scope decodes once for both the router and
                # every middleware.
                "raw_path": path.encode(),
                "query_string": qs.encode(),
                "headers": headers,
                "server": (host, port),
                "client": addr,
            }

            # Capture response
            resp_status = 200
            resp_headers = []
            resp_body = b""

            body_delivered = False

            async def receive():
                # ASGI: the body once, then wait until the client goes. Only a
                # streamed response asks a second time, and a streamed response
                # closes the connection when it ends, so nothing read here
                # belonged to a later request.
                nonlocal body_delivered
                if not body_delivered:
                    body_delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await _wait_for_client_to_close(reader)
                return {"type": "http.disconnect"}

            _headers_sent = False
            _refused = False

            async def send(msg):
                nonlocal resp_status, resp_headers, resp_body, _headers_sent, _refused
                if _refused:
                    return
                if msg["type"] == "http.response.start":
                    resp_status = msg["status"]
                    resp_headers = msg.get("headers", [])
                elif msg["type"] == "http.response.body":
                    chunk = msg.get("body", b"")
                    more = msg.get("more_body", False)

                    if more or _headers_sent:
                        # Streaming mode — flush headers on first chunk, then write each chunk immediately
                        if not _headers_sent:
                            _headers_sent = True
                            head = _response_head(resp_status, resp_headers)
                            if head is None:
                                _refused = True
                                writer.write(_rejection_bytes(500, "Invalid response header"))
                                await writer.drain()
                                writer.close()
                                return
                            writer.write(head)
                            await writer.drain()

                        if chunk:
                            writer.write(chunk)
                            await writer.drain()

                        if not more:
                            writer.close()
                    else:
                        # Buffered mode — accumulate body
                        resp_body = chunk

            await app(scope, receive, send)

            # A streamed response ends by closing the connection.
            if _headers_sent or _refused:
                return False

            # The next request can only follow on this socket when the client
            # asked to keep it, the answer says where its body ends, and the
            # answer itself did not ask to close.
            names = {bytes(name).lower(): bytes(value).lower() for name, value in resp_headers}
            framed = b"content-length" in names or resp_status in (204, 304)
            if not framed or names.get(b"connection") == b"close":
                keep_alive = False
            if not keep_alive and b"connection" not in names:
                resp_headers = [*resp_headers, (b"connection", b"close")]

            head = _response_head(resp_status, resp_headers)
            if head is None:
                writer.write(_rejection_bytes(500, "Invalid response header"))
                keep_alive = False
            else:
                writer.write(head + resp_body)
            await writer.drain()
            return keep_alive

        server = await start_server(_handle_connection, host, port)

        # ALSO listen on the sibling loopback family, best-effort, on the same
        # main port. `localhost` resolves to ::1 (IPv6) first on Windows, so a
        # server bound only to 127.0.0.1 (or the IPv4 wildcard 0.0.0.0) refused
        # the browser with ERR_CONNECTION_REFUSED. Each sibling bind is caught
        # and skipped on OSError — a family already answered by the primary, or
        # unavailable here, never fails startup. The primary bind above is
        # unchanged and owns the fail-closed behaviour.
        loopback_servers = await _bind_loopback_siblings(_handle_connection, host, port)

        # Test port (port + 1000) — stable, no live-reload WebSocket
        ai_server = None
        if _ai_port:
            try:
                async def _handle_ai_connection(reader, writer):
                    _ai_port_ctx.set(True)
                    writer._tina4_ai_port = True
                    await _handle_connection(reader, writer)

                ai_server = await start_server(_handle_ai_connection, host, _ai_port)
            except OSError:
                Log.warning(f"AI port {_ai_port} in use — skipping")

        # Arm the shutdown signal handlers BEFORE we begin accepting raw-TCP
        # connections (below). Binding a port that accepts work before graceful
        # shutdown is wired leaves a window in which a signal kills the process
        # ungracefully instead of draining — a device that connects the instant
        # the port opens lands squarely in it (feature 142's SIGTERM-drain
        # contract). Mirrors Node/PHP/Ruby arming handlers before accept.
        _arm_shutdown_signals(asyncio.get_running_loop(), _signal_handler)

        # Raw TCP services (feature 142, ADR-0102 D1) fold into THIS accept loop
        # — same process as HTTP, so a device gateway and its dashboard share
        # config, logging, ORM and queue. Started AFTER the handlers above, so a
        # device connecting the instant the port opens can never catch the
        # process without a graceful-shutdown handler. Each binds its own port; a
        # worker that finds the port already bound skips silently (single-owner).
        from tina4_python import tcp as _tcp_services
        await _tcp_services.start_all(host)

        # Start registered background tasks as asyncio tasks. Sync callbacks run
        # in a thread pool so they CANNOT block the event loop. The SAME helper
        # runs under the production ASGI lifespan (see app()), so a background()
        # task behaves identically on the built-in and production servers.
        _executor, bg_tasks = _spin_up_background_tasks(shutdown)
        _register_framework_closeables(_executor)
        _shutdown_coordinator.mark_running()

        await shutdown.wait()

        # The whole teardown tail is EXCEPTION-SAFE: a throw in ANY step must
        # degrade to a stderr line and STILL let a handled SIGTERM/SIGINT exit 0
        # - it may never fatal the process (a strict log sink that fails to
        # write raises from every Log call). This mirrors PHP Server::cleanup()
        # and Ruby's teardown. The production uvicorn/hypercorn path never
        # reaches it: there the ASGI lifespan runs the same cleanup.
        try:
            coordinator = _shutdown_coordinator
            coordinator.begin("shutdown")  # already begun by the signal handler

            # 1. QUIESCING: stop accepting FIRST. A connection that arrives
            #    after the signal gets a clean CONNECTION REFUSED - not a 503,
            #    not a TCP reset.
            live_servers = [
                s for s in (ai_server, server, *loopback_servers) if s is not None
            ]
            for live_server in live_servers:
                live_server.close()
            # Raw TCP listeners stop accepting at the same moment as HTTP.
            _tcp_services.stop_accepting_all()
            # No new background work is scheduled.
            for t in bg_tasks:
                t.cancel()

            # 2. DRAINING: what is already in flight finishes, bounded by the
            #    DRAIN deadline (timeout minus the cleanup reserve), measured
            #    from the signal. wait_closed() on its own waits forever.
            coordinator.enter_draining()
            remaining = max(coordinator.drain_deadline() - time.monotonic(), 0.0)
            try:
                async with asyncio.timeout(remaining):
                    # A live WebSocket never drains by itself - tell it we are
                    # going away (RFC 6455 close code 1001). A dead peer must
                    # not turn a clean exit 0 into a crash on the way out.
                    try:
                        await _ws_manager.disconnect_all(
                            code=CLOSE_GOING_AWAY, reason="server shutting down")
                    except Exception as exc:  # noqa: BLE001 - never fail the exit
                        Log.error(f"Error closing WebSocket connections on shutdown: {exc}")
                    # Raw TCP services drain their live device connections
                    # (firing on_close) alongside the HTTP drain.
                    try:
                        await _tcp_services.drain_all()
                    except Exception as exc:  # noqa: BLE001 - never fail the exit
                        Log.error(f"Error draining TCP services on shutdown: {exc}")
                    for live_server in live_servers:
                        await live_server.wait_closed()
            except TimeoutError:
                coordinator.drain_timed_out(
                    f"TINA4_SHUTDOWN_TIMEOUT={coordinator.budget.timeout_seconds:g}s "
                    f"drain_seconds={coordinator.budget.drain_seconds:g} - forcing the "
                    f"remaining connections closed")
                for live_server in live_servers:
                    # Python 3.13+. On 3.12 the tasks are cancelled by
                    # asyncio.run's own teardown instead, which still gets us out.
                    abort_clients = getattr(live_server, "abort_clients", None)
                    if abort_clients is not None:
                        abort_clients()

            # 3. CLEANUP inside the guaranteed reserve: application hooks LIFO
            #    while the database is still open, then the framework's own
            #    resources, logging last. 4. STOPPED.
            await coordinator.run_cleanup_async()
        except Exception as teardown_error:  # noqa: BLE001 - a handled signal MUST exit 0
            # Degrade to a best-effort stderr line and fall through to a clean
            # exit - never re-raise, which would fatal a handled signal.
            try:
                print(
                    f"tina4: shutdown teardown degraded ({teardown_error!r}) - "
                    f"exiting 0",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass

    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass


def _arm_shutdown_signals(loop, handler) -> None:
    """Route every shutdown signal this OS can deliver to ``handler`` on ``loop``.

    POSIX: SIGINT and SIGTERM through the loop's own signal handling.

    Windows: the event loop has no add_signal_handler (it raises
    NotImplementedError), and swallowing that left the built-in server with NO
    graceful shutdown at all - Ctrl+C, Ctrl+Break and a service manager's stop
    all killed it mid-request. The C runtime still delivers SIGINT (Ctrl+C),
    SIGBREAK (Ctrl+Break / CTRL_BREAK_EVENT, what a console or service manager
    sends a process group) and SIGTERM (raised in-process by stop()), and the
    proactor loop's wakeup fd wakes it for each, so a plain signal handler that
    hands off to the loop runs the same drain as POSIX.
    """
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handler, sig.name)
        return

    def _on_signal(signum, _frame):
        loop.call_soon_threadsafe(handler, signal.Signals(signum).name)

    for name in ("SIGINT", "SIGBREAK", "SIGTERM"):
        try:
            signal.signal(getattr(signal, name), _on_signal)
        except ValueError:
            # Not the main thread: signals cannot be trapped here at all, the
            # same limit add_signal_handler has on POSIX.
            pass


# ── Module-level server reference for start()/stop() ────────────────────
_server_handle: dict | None = None


def start(host: str | None = None, port: int | None = None, no_browser: bool = True, no_reload: bool = False):
    """Start the Tina4 HTTP server.

    Thin wrapper around run() for cross-framework parity with PHP and Ruby.
    """
    run(host=host, port=port, no_browser=no_browser, no_reload=no_reload)


def stop():
    """Stop the running Tina4 server gracefully.

    Sends SIGTERM to the current process which triggers the asyncio
    shutdown event inside run(). Safe to call from signal handlers or
    separate threads.
    """
    if sys.platform == "win32":
        # os.kill(pid, SIGTERM) is TerminateProcess on Windows: an instant kill
        # that no handler sees. Raising it in-process reaches the handler armed
        # by _arm_shutdown_signals instead, so stop() drains there too.
        signal.raise_signal(signal.SIGTERM)
    else:
        os.kill(os.getpid(), signal.SIGTERM)
