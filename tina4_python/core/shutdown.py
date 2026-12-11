# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Graceful shutdown: one budget, one state machine, LIFO hooks (ADR-0047).

``TINA4_SHUTDOWN_TIMEOUT`` is the TOTAL budget, counted on a monotonic clock
from the moment shutdown starts. It is split into a bounded drain and a
guaranteed cleanup reserve of ``min(5s, timeout / 4)``, so a slow request can
never eat the time the hooks, the database close and the final log flush need.

A bad, zero or negative value is a configuration error: it stops the boot and
names the variable. ADR-0017 used to warn and drain for 30s instead, which
turned a typo into a silent change of behaviour.

One coordinator per process walks the six states

    STARTING -> RUNNING -> QUIESCING -> DRAINING -> CLEANUP -> STOPPED

exactly once. The server owns the listeners and the drain; the coordinator
owns the order of what happens around them:

* application hooks (``on_shutdown``) run in reverse registration order,
  BEFORE any framework resource closes, so a hook can still use the database;
* framework resources close in reverse registration order, logging last, so
  every step before it can still log;
* a hook or resource that raises is logged and the next one still runs.

The shared contract lives in tina4-documentation
``plan/v3/fixtures/shutdown_contract.json``; ``tests/test_shutdown_contract.py``
is the Python runner.
"""
from __future__ import annotations

import asyncio
import inspect
import math
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any, NamedTuple

ENV_NAME = "TINA4_SHUTDOWN_TIMEOUT"
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESERVE_SECONDS = 5.0

STATES = ("STARTING", "RUNNING", "QUIESCING", "DRAINING", "CLEANUP", "STOPPED")

# Plain decimal seconds, nothing else: the same grammar in all four frameworks.
# Each language's own float parser accepts a different superset (exponents,
# underscores, Infinity, a leading +), so none of them is used to decide.
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_UNSET = object()


class ShutdownConfigError(ValueError):
    """TINA4_SHUTDOWN_TIMEOUT holds a value that cannot be a shutdown budget."""


class ShutdownBudget(NamedTuple):
    timeout_seconds: float
    reserve_seconds: float
    drain_seconds: float


def resolve_budget(raw: Any = _UNSET) -> ShutdownBudget:
    """Split TINA4_SHUTDOWN_TIMEOUT into the drain and the cleanup reserve.

    ``raw`` defaults to the environment. Unset or blank selects 30 seconds.
    Raises ``ShutdownConfigError`` naming the variable for anything that is not
    a plain positive decimal number of seconds.
    """
    if raw is _UNSET:
        raw = os.environ.get(ENV_NAME)
    text = "" if raw is None else str(raw).strip(" \t\r\n")
    if text == "":
        timeout = DEFAULT_TIMEOUT_SECONDS
    else:
        if not _DECIMAL.fullmatch(text) or float(text) <= 0:
            raise ShutdownConfigError(
                f"{ENV_NAME}={raw!r} is not valid: set it to a positive number of "
                f"seconds (for example 30 or 7.5), or leave it unset for "
                f"{DEFAULT_TIMEOUT_SECONDS:g}."
            )
        timeout = float(text)
    reserve = min(MAX_RESERVE_SECONDS, timeout / 4)
    return ShutdownBudget(timeout, reserve, timeout - reserve)


def drain_whole_seconds(budget: ShutdownBudget) -> int:
    """The drain for a server whose graceful-timeout knob takes whole seconds.

    Rounded UP: rounding down would hand uvicorn less grace than the operator
    asked for, and rounding a sub-second drain down would mean no grace at all.
    """
    return max(1, math.ceil(budget.drain_seconds))


class ShutdownHandle:
    """One registration. ``remove()`` takes back exactly that registration."""

    __slots__ = ("_entry", "_owner")

    def __init__(self, owner: list, entry: dict):
        self._owner = owner
        self._entry = entry

    def remove(self) -> None:
        # Identity, not equality: the same callback registered twice is two
        # registrations, and removing one must leave the other.
        for index, entry in enumerate(self._owner):
            if entry is self._entry:
                del self._owner[index]
                return


class ShutdownCoordinator:
    """The single lifecycle owner of one process (ADR-0047)."""

    def __init__(self, budget: ShutdownBudget | None = None, log=None):
        self.budget = budget
        self.state = "STARTING"
        self.history = ["STARTING"]
        self.reason: str | None = None
        self.started_at: float | None = None
        self.outcome = "drained"
        self._hooks: list = []
        self._closeables: list = []
        self._lock = threading.Lock()
        self._log = log

    # ── state ───────────────────────────────────────────────────────────

    def _enter(self, state: str) -> None:
        self.state = state
        self.history.append(state)

    def mark_running(self) -> None:
        if self.state == "STARTING":
            self._enter("RUNNING")

    def shutting_down(self) -> bool:
        return self.state not in ("STARTING", "RUNNING")

    def _budget(self) -> ShutdownBudget:
        if self.budget is None:
            self.budget = resolve_budget()
        return self.budget

    def drain_deadline(self) -> float:
        """Monotonic time the drain must end by."""
        return (self.started_at or time.monotonic()) + self._budget().drain_seconds

    def deadline(self) -> float:
        """Monotonic time the whole shutdown must end by."""
        return (self.started_at or time.monotonic()) + self._budget().timeout_seconds

    # ── registration ────────────────────────────────────────────────────

    def on_shutdown(self, callback: Callable[[], Any]) -> ShutdownHandle:
        """Register an application hook; runs LIFO before framework resources."""
        if not callable(callback):
            raise TypeError("on_shutdown() needs a callable")
        if self.shutting_down():
            raise RuntimeError("on_shutdown() cannot register a hook once shutdown has begun")
        entry = {"name": getattr(callback, "__name__", "hook"), "call": callback}
        self._hooks.append(entry)
        return ShutdownHandle(self._hooks, entry)

    def register_closeable(self, name: str, close: Callable[[], Any], logging: bool = False) -> ShutdownHandle:
        """Register a framework-owned resource; ``logging=True`` pins it last."""
        entry = {"name": name, "call": close, "logging": logging}
        self._closeables.append(entry)
        return ShutdownHandle(self._closeables, entry)

    # ── the phases ──────────────────────────────────────────────────────

    def begin(self, reason: str = "application", elapsed: float = 0.0) -> bool:
        """Enter QUIESCING. True only for the request that started shutdown.

        ``elapsed`` is budget already spent before Tina4 heard about the
        shutdown: a production server that owns the signal drains first and
        only then hands over, so its drain counts against the same budget.
        """
        with self._lock:
            if self.shutting_down() or self.state == "STOPPED":
                return False
            self.reason = reason
            self.started_at = time.monotonic() - elapsed
            self._enter("QUIESCING")
        budget = self._budget()
        self._info(f"shutdown_started reason={reason} pid={os.getpid()} "
                   f"timeout_seconds={budget.timeout_seconds:g} drain_seconds={budget.drain_seconds:g} "
                   f"reserve_seconds={budget.reserve_seconds:g}")
        return True

    def enter_draining(self) -> None:
        if self.state == "QUIESCING":
            self._enter("DRAINING")

    def drain_timed_out(self, remaining: str = "") -> None:
        """Record that the drain deadline passed with work still in flight."""
        self.outcome = "forced"
        elapsed = int((time.monotonic() - (self.started_at or time.monotonic())) * 1000)
        self._warn(f"shutdown_timeout elapsed_ms={elapsed} {remaining}".rstrip())

    def _ordered_cleanup(self) -> list:
        hooks = list(reversed(self._hooks))
        closeables = [c for c in reversed(self._closeables) if not c["logging"]]
        logging = [c for c in reversed(self._closeables) if c["logging"]]
        return [("hook", h) for h in hooks] + [("resource", c) for c in closeables] + [("logging", c) for c in logging]

    def _cleanup_steps(self):
        if self.state in ("QUIESCING", "DRAINING"):
            self._enter("CLEANUP")
        return self._ordered_cleanup()

    def _report_failure(self, kind: str, entry: dict, exc: BaseException) -> None:
        self._error(f"shutdown_resource_error {kind}={entry['name']} error={type(exc).__name__}: {exc}")

    def _complete(self, closed: int) -> None:
        elapsed = int((time.monotonic() - (self.started_at or time.monotonic())) * 1000)
        self._info(f"shutdown_completed elapsed_ms={elapsed} outcome={self.outcome} resources_closed={closed}")

    def _finish(self) -> None:
        if self.state != "STOPPED":
            self._enter("STOPPED")

    async def run_cleanup_async(self) -> None:
        """CLEANUP -> STOPPED on a running event loop.

        An async hook is awaited, bounded by what is left of the whole budget
        (at least the reserve after a forced drain). A hook still running then
        is abandoned with a shutdown_timeout line; the rest still run.
        """
        steps = self._cleanup_steps()
        closed = 0
        for kind, entry in steps:
            if kind == "logging":
                self._complete(closed)
            try:
                result = entry["call"]()
                if inspect.isawaitable(result):
                    remaining = max(self.deadline() - time.monotonic(), 0.05)
                    await asyncio.wait_for(result, timeout=remaining)
                if kind != "hook":
                    closed += 1
            except TimeoutError:
                self._warn(f"shutdown_timeout {kind}={entry['name']} did not finish inside the cleanup reserve")
            except Exception as exc:  # noqa: BLE001 - the next step must still run
                self._report_failure(kind, entry, exc)
        if not any(kind == "logging" for kind, _ in steps):
            self._complete(closed)
        self._finish()

    def run_cleanup(self) -> None:
        """CLEANUP -> STOPPED from synchronous code (no event loop running here)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.run_cleanup_async())
            return
        # Called from inside a running loop's thread: run the async cleanup on a
        # private loop in a helper thread and wait for it.
        worker = threading.Thread(target=lambda: asyncio.run(self.run_cleanup_async()), daemon=True)
        worker.start()
        worker.join()

    def shutdown(self, reason: str = "application") -> bool:
        """The whole lifecycle for a process with nothing to drain.

        Returns False (and does nothing) when shutdown already started.
        """
        if not self.begin(reason):
            return False
        self.enter_draining()
        self.run_cleanup()
        return True

    # ── logging (never fatal: a broken sink must not stop the shutdown) ─

    def _logger(self):
        if self._log is not None:
            return self._log
        from tina4_python.debug import Log
        return Log

    def _info(self, message: str) -> None:
        try:
            self._logger().info(message)
        except Exception:  # noqa: BLE001, S110 - a broken log sink must not stop shutdown
            pass

    def _warn(self, message: str) -> None:
        try:
            self._logger().warning(message)
        except Exception:  # noqa: BLE001, S110 - a broken log sink must not stop shutdown
            pass

    def _error(self, message: str) -> None:
        try:
            self._logger().error(message)
        except Exception:  # noqa: BLE001, S110 - a broken log sink must not stop shutdown
            pass


#: The process's own coordinator: what the server drives and on_shutdown() feeds.
coordinator = ShutdownCoordinator()


def on_shutdown(callback: Callable[[], Any]) -> ShutdownHandle:
    """Run ``callback`` when this process shuts down gracefully.

    Hooks run once, newest first, before Tina4 closes its own resources (the
    database is still open). Sync or async. Returns a handle whose
    ``remove()`` takes the registration back.
    """
    return coordinator.on_shutdown(callback)


def shutting_down() -> bool:
    """True once this process has begun its graceful shutdown."""
    return coordinator.shutting_down()
