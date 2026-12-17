# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The readiness check registry (ADR-0046).

Readiness answers "can this instance serve its workload now". Each registered
check runs on every readiness request, all of them together, against one
deadline (``TINA4_READINESS_TIMEOUT``). ``tina4_python.core.health`` answers
the endpoint; this module owns the checks. Import ``Readiness`` from either.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import re
import threading
import time
from dataclasses import dataclass

_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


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
        if timeout is None:
            from tina4_python.core.health import current_timeout
            timeout = current_timeout()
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
