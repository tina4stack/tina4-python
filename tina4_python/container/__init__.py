# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Container — Lightweight dependency injection.
# Copyright 2007 - present Tina4
# License: MIT https://opensource.org/licenses/MIT
"""
Lightweight dependency injection container.

    from tina4_python.container import Container

    container = Container()
    container.register("mailer", lambda: MailService())
    container.singleton("db", lambda: Database("sqlite3:app.db"))

    mailer = container.get("mailer")   # new instance each call
    db     = container.get("db")       # same instance every call

Thread-safe. Factories are plain callables (no arguments), and a factory may
resolve its own dependencies from the same container::

    container.register("repo", lambda: UserRepo(container.get("db")))

A circular dependency (``a`` needs ``b``, ``b`` needs ``a``) raises
``RecursionError``, the way the PHP, Ruby and Node containers overflow the stack.
"""
import threading


class Container:
    """
    Lightweight DI container with transient and singleton registrations.

    - ``register(name, factory)``  — each ``get()`` calls the factory anew.
    - ``singleton(name, factory)`` — first ``get()`` calls the factory;
      subsequent calls return the memoised instance.
    - ``get(name)``                — resolve a dependency by name.
    - ``has(name)``                — check if a name is registered.
    - ``reset()``                  — clear cached singletons; keep factories.
    - ``reset_all()``              — clear both singletons AND factories.
    """

    def __init__(self):
        # Re-entrant: get() holds the lock while a factory runs, so a singleton
        # is built exactly once however many threads ask for it, and a factory
        # that calls get() for its own dependency re-enters on the same thread.
        # A plain Lock hung that nested get() forever.
        self._lock = threading.RLock()
        self._factories: dict[str, dict] = {}

    def register(self, name: str, factory: callable) -> None:
        """Register a transient factory (called on every ``get()``)."""
        if not callable(factory):
            raise TypeError(f"factory for '{name}' must be callable")
        with self._lock:
            self._factories[name] = {
                "factory": factory,
                "singleton": False,
                "instance": None,
            }

    def singleton(self, name: str, factory: callable) -> None:
        """Register a singleton factory (called once, then memoised)."""
        if not callable(factory):
            raise TypeError(f"factory for '{name}' must be callable")
        with self._lock:
            self._factories[name] = {
                "factory": factory,
                "singleton": True,
                "instance": None,
            }

    def get(self, name: str):
        """
        Resolve a dependency by name.

        Raises ``KeyError`` if the name has not been registered.
        """
        with self._lock:
            entry = self._factories.get(name)
            if entry is None:
                raise KeyError(f"service not registered: {name}")

            if entry["singleton"]:
                if entry["instance"] is None:
                    entry["instance"] = entry["factory"]()
                return entry["instance"]

            return entry["factory"]()

    def has(self, name: str) -> bool:
        """Return ``True`` if *name* has been registered."""
        with self._lock:
            return name in self._factories

    def reset(self) -> None:
        """Clear cached singleton instances; keep factory registrations.

        Common test-fixture pattern: reset to drop cached state between
        tests while keeping the DI graph wired. Transient registrations
        are unaffected (they have no cache to clear).

        For the old behaviour (clear everything including factories) use
        ``reset_all()``.
        """
        with self._lock:
            for entry in self._factories.values():
                if entry.get("singleton"):
                    entry["instance"] = None

    def reset_all(self) -> None:
        """Clear ALL registrations — both factories and cached singletons.

        Tear-down for end-of-suite / process-shutdown scenarios.
        """
        with self._lock:
            self._factories.clear()
