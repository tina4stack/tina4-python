# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Health and readiness: the system-route tier (ADR-0046).

Liveness (``/__health`` + ``/health``) and readiness (``/__ready`` + ``/ready``)
are SYSTEM routes. The dispatcher answers them before CORS, rate limiting,
session loading, every application middleware and application route matching,
so no application code can turn a probe into a 503 or shadow it with a
catch-all. Only framework transport touches them: the request id, the security
headers and the request log.

Liveness answers "can this process serve at all": 200 whenever it runs.
Readiness answers "can this instance serve its workload now": it runs every
registered check against one deadline (``TINA4_READINESS_TIMEOUT``) and answers
503 if any failed. Liveness restarts a pod; readiness only withdraws traffic.

The contract is ``health_contract.json`` version 3 in tina4-documentation.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import math
import os
import re
import threading
import time
from dataclasses import dataclass

HEALTH_DEFAULT = "/__health"
HEALTH_ALIAS = "/health"
READY_DEFAULT = "/__ready"
READY_ALIAS = "/ready"
TIMEOUT_DEFAULT = 5.0

_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")
_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")

#: The methods a system route answers itself, in Allow-header order.
ALLOW = "GET, HEAD, OPTIONS"


class SystemRouteError(RuntimeError):
    """A system-route setting that cannot work. Raised at startup, which stops the boot."""


# ── Paths ─────────────────────────────────────────────────────────────────


def validate_path(variable: str, value: str) -> str:
    """Return ``value`` if it is a valid literal system path, else raise.

    Absolute, exactly one leading '/', one or more segments of
    ``[A-Za-z0-9._~-]`` and none of them '.' or '..'. Nothing is trimmed or
    repaired: a value that needs repair is a typo, and a probe pointed at a
    path nobody serves fails quietly in production.
    """
    segments = value[1:].split("/") if value.startswith("/") else None
    if segments is None or any(not _SEGMENT.match(s) or s in (".", "..") for s in segments):
        raise SystemRouteError(
            f"{variable}={value!r} is not a valid system path: use an absolute path "
            f"such as /__health, made of letters, digits and . _ ~ - between single "
            f"slashes, with no trailing slash, spaces, parameters or query"
        )
    return value


@dataclass(frozen=True)
class SystemPaths:
    """The resolved system paths for one server instance."""

    health: str
    ready: str

    @property
    def health_paths(self) -> frozenset:
        return frozenset((self.health, HEALTH_ALIAS))

    @property
    def ready_paths(self) -> frozenset:
        return frozenset((self.ready, READY_ALIAS))

    @property
    def all(self) -> frozenset:
        return self.health_paths | self.ready_paths


def resolve_paths(environ=None) -> SystemPaths:
    """Read and validate both paths. An unset or empty variable selects the default."""
    environ = os.environ if environ is None else environ
    raw_health = environ.get("TINA4_HEALTH_PATH", "")
    raw_ready = environ.get("TINA4_READINESS_PATH", "")
    health = validate_path("TINA4_HEALTH_PATH", raw_health) if raw_health else HEALTH_DEFAULT
    ready = validate_path("TINA4_READINESS_PATH", raw_ready) if raw_ready else READY_DEFAULT
    paths = SystemPaths(health, ready)
    if paths.health_paths & paths.ready_paths:
        clash = min(paths.health_paths & paths.ready_paths)
        raise SystemRouteError(
            f"TINA4_HEALTH_PATH and TINA4_READINESS_PATH both claim {clash}: liveness "
            f"(/health, {health}) and readiness (/ready, {ready}) must not share a path"
        )
    return paths


def resolve_timeout(environ=None) -> float:
    """``TINA4_READINESS_TIMEOUT`` in seconds: a finite number above zero, default 5."""
    environ = os.environ if environ is None else environ
    raw = environ.get("TINA4_READINESS_TIMEOUT", "")
    if raw == "":
        return TIMEOUT_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise SystemRouteError(
            f"TINA4_READINESS_TIMEOUT={raw!r} is not valid: set it to a number of "
            f"seconds greater than zero, such as 5"
        )
    return value


_paths: SystemPaths | None = None
_timeout: float | None = None


def configure(environ=None) -> SystemPaths:
    """Resolve the system paths and the readiness deadline once, at server bootstrap.

    Called after dotenv is loaded, so a .env value is honoured and the OS still
    wins. The result is fixed for the server instance: changing the environment
    later does not move a probe. Raises ``SystemRouteError``.
    """
    global _paths, _timeout
    paths = resolve_paths(environ)
    timeout = resolve_timeout(environ)
    _paths, _timeout = paths, timeout
    return paths


def current_paths() -> SystemPaths:
    """The paths fixed at bootstrap; before bootstrap (a test calling ``handle()``
    directly) they are read from the environment each time, without being kept."""
    return _paths if _paths is not None else resolve_paths()


def current_timeout() -> float:
    return _timeout if _timeout is not None else resolve_timeout()


def reset() -> None:
    """Forget the bootstrap snapshot (for tests that boot more than once in-process)."""
    global _paths, _timeout
    _paths = None
    _timeout = None


def is_system_path(path: str) -> bool:
    """Whether ``path`` is a health or readiness route.

    The one predicate the rest of the framework asks: the rate limiter never
    counts a system path and CORS never decorates one (ADR-0046 system tier).
    """
    try:
        return path in current_paths().all
    except SystemRouteError:
        return False


def reserved_conflicts(routes) -> list[str]:
    """The application routes that claim an exact reserved path, as 'METHOD /path'.

    Any method: the system tier answers every method on its paths (405 for the
    ones it refuses), so an application route there could never run. A
    parameterised route is not a conflict; the exact system route wins.
    """
    reserved = current_paths().all
    return [f"{route.get('method', '?')} {route.get('path')}"
            for route in routes if route.get("path") in reserved]


# ── Uptime ────────────────────────────────────────────────────────────────

# Seeded at import so a dispatcher reached before bootstrap reports a sane
# number; bootstrap re-stamps it once, before the server accepts traffic.
_started: float = time.monotonic()


def mark_started() -> None:
    """Capture this server instance's monotonic start point."""
    global _started
    _started = time.monotonic()


def uptime() -> float:
    """Seconds since the instance started, on the monotonic clock.

    The wall clock jumps when NTP corrects it or an operator sets it, which made
    uptime go backwards; a monotonic clock cannot.
    """
    return round(max(0.0, time.monotonic() - _started), 2)


# ── Readiness registry ────────────────────────────────────────────────────


@dataclass
class _Check:
    check: object
    owner: str


class Readiness:
    """The readiness check registry.

    A check is a zero-argument callable (sync or async) that returns ``True``
    when the dependency can serve. ``False``, a raise, or any other value (a
    malformed result) is an error. A check must be cheap and side-effect free,
    and a SYNC application check should bound its own blocking calls: the
    endpoint answers at the deadline either way, but a thread stuck in a driver
    call stays stuck until the driver returns.

        from tina4_python.core.health import Readiness

        Readiness.register("payments", lambda: payments_client.ping())
        Readiness.unregister("database")   # downgrade an optional dependency
    """

    _checks: dict[str, _Check] = {}
    _downgraded: set[str] = set()
    _lock = threading.Lock()
    _inflight: dict[str, concurrent.futures.Future] = {}
    _executor: concurrent.futures.ThreadPoolExecutor | None = None

    @classmethod
    def register(cls, name: str, check) -> None:
        """Register an application check. A duplicate or invalid name raises."""
        cls._add(name, check, "application")

    @classmethod
    def _register_framework(cls, name: str, check) -> None:
        """Register a framework-owned check once, unless the app downgraded it."""
        with cls._lock:
            if name in cls._checks or name in cls._downgraded:
                return
        try:
            cls._add(name, check, "framework")
        except ValueError:
            pass  # registered concurrently; the first one stands

    @classmethod
    def _add(cls, name, check, owner: str) -> None:
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError(
                f"readiness check name {name!r} is not valid: use lowercase letters, "
                f"digits, '_' and '-', starting with a letter"
            )
        if not callable(check):
            raise TypeError(f"readiness check {name!r} must be callable")
        with cls._lock:
            if name in cls._checks:
                raise ValueError(f"readiness check {name!r} is already registered")
            cls._checks[name] = _Check(check, owner)

    @classmethod
    def unregister(cls, name: str) -> bool:
        """Remove a check. Removing a framework check downgrades that dependency:
        it is not registered again, so its outage no longer withdraws traffic."""
        with cls._lock:
            entry = cls._checks.pop(name, None)
            if entry is not None and entry.owner == "framework":
                cls._downgraded.add(name)
            return entry is not None

    @classmethod
    def list(cls) -> list[dict]:
        """``[{"name", "owner"}]`` sorted by name. Never the check itself."""
        with cls._lock:
            return [{"name": name, "owner": cls._checks[name].owner} for name in sorted(cls._checks)]

    @classmethod
    def clear_application_checks(cls) -> None:
        """Remove every application check; framework checks stay."""
        with cls._lock:
            cls._checks = {n: c for n, c in cls._checks.items() if c.owner == "framework"}

    @classmethod
    def _reset(cls) -> None:
        """Forget everything, framework checks and downgrades included (tests)."""
        with cls._lock:
            cls._checks = {}
            cls._downgraded = set()

    @classmethod
    def _pool(cls) -> concurrent.futures.ThreadPoolExecutor:
        with cls._lock:
            if cls._executor is None:
                cls._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=16, thread_name_prefix="tina4-readiness")
            return cls._executor

    @classmethod
    async def run(cls, timeout: float | None = None) -> tuple[bool, dict]:
        """Run every check together against ONE deadline.

        Returns ``(ready, checks)`` where checks maps each name, in sorted
        order, to ``{"status": "ok"|"error", "latency_ms": int}``. Nothing about
        WHY a check failed is returned: exception text can carry a host or a
        credential, and the probe is unauthenticated.
        """
        timeout = current_timeout() if timeout is None else timeout
        with cls._lock:
            entries = sorted(cls._checks.items())
        deadline = time.monotonic() + timeout
        results = await asyncio.gather(*(cls._run_one(name, entry, deadline) for name, entry in entries))
        checks = {name: result for (name, _), result in zip(entries, results)}
        return all(r["status"] == "ok" for r in results), checks

    @classmethod
    async def _run_one(cls, name: str, entry: _Check, deadline: float) -> dict:
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(cls._invoke(name, entry.check), max(0.0, deadline - started))
            ok = result is True
        except BaseException as error:  # every failure is just "error" on the wire
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            ok = False
        latency = round((time.monotonic() - started) * 1000)
        return {"status": "ok" if ok else "error", "latency_ms": max(0, latency)}

    @classmethod
    async def _invoke(cls, name: str, check):
        """Await an async check; run a sync one on the readiness pool.

        A sync check still running from an earlier request is JOINED, not
        started again: a dependency that hangs would otherwise pin one more
        thread per probe until the pool is exhausted.
        """
        if inspect.iscoroutinefunction(check):
            return await check()
        with cls._lock:
            future = cls._inflight.get(name)
            if future is None or future.done():
                future = None
        if future is None:
            future = cls._pool().submit(check)
            with cls._lock:
                cls._inflight[name] = future
        result = await asyncio.wrap_future(future)
        if inspect.isawaitable(result):
            result = await result
        return result


# ── Handlers ──────────────────────────────────────────────────────────────


def _is_debug() -> bool:
    return os.environ.get("TINA4_DEBUG", "false").strip().lower() in ("true", "1", "yes")


def liveness_body(version: str) -> dict:
    """``{status, uptime, framework}``, plus ``version`` in debug only (ADR-0078)."""
    body = {"status": "ok", "uptime": uptime(), "framework": "tina4-python"}
    if _is_debug():
        body["version"] = version
    return body


def _draining() -> bool:
    """True once a graceful shutdown has begun (ADR-0047)."""
    from tina4_python.core.shutdown import shutting_down
    return shutting_down()


async def readiness_body(version: str) -> tuple[int, dict]:
    """The readiness answer. A draining instance is not ready, whatever its checks
    would say: the orchestrator must stop sending it traffic the moment shutdown
    starts, while in-flight requests finish (ADR-0047). Its checks are not run."""
    if _draining():
        ready, checks = False, {}
    else:
        ready, checks = await Readiness.run()
    body = {"status": "ok" if ready else "error", "uptime": uptime(),
            "framework": "tina4-python", "checks": checks}
    if _is_debug():
        body["version"] = version
    return (200 if ready else 503), body


def system_path_of(request) -> str | None:
    """The system path ``request`` addresses, or None.

    The configured paths are strict literals; the REQUEST path is matched the
    way the router matches it, so ``/health/`` still reaches ``/health``.
    """
    path = (request.path or "").rstrip("/") or "/"
    return path if is_system_path(path) else None


async def answer(request, response, version: str):
    """Answer a system-route request, or return None when the path is not one.

    GET and HEAD carry ``Cache-Control: no-store`` and no validator: a cached or
    revalidated probe answer is a healthy answer for the wrong moment. OPTIONS
    answers 204 with Allow; anything else answers 405 and never falls through
    to an application route.
    """
    path = system_path_of(request)
    if path is None:
        return None
    paths = current_paths()
    method = request.method.upper()
    response.header("Allow", ALLOW)
    if method == "OPTIONS":
        return response.status(204)
    if method not in ("GET", "HEAD"):
        return response.status(405).json({
            "error": "Method Not Allowed", "path": path, "method": request.method,
            "allow": ALLOW.split(", "), "status": 405,
        })
    if path in paths.health_paths:
        status, body = 200, liveness_body(version)
    else:
        status, body = await readiness_body(version)
    response.status(status).json(body)
    response.header("Cache-Control", "no-store")
    return response
