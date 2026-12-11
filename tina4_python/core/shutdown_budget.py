# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The shutdown budget and the registration handle (ADR-0047).

``TINA4_SHUTDOWN_TIMEOUT`` is the TOTAL budget. It splits into a bounded drain
and a guaranteed cleanup reserve of ``min(5s, timeout / 4)``. A bad, zero or
negative value is a ``ShutdownConfigError`` naming the variable, which stops
the boot. The coordinator lives in ``tina4_python.core.shutdown``.
"""
from __future__ import annotations

import math
import os
import re
from typing import Any, NamedTuple

ENV_NAME = "TINA4_SHUTDOWN_TIMEOUT"
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESERVE_SECONDS = 5.0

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
