# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The token bucket and the in-process store (ADR-0049).

``bucket_step`` follows rate_limit_contract.json's operation order exactly, so
the four frameworks round identically on IEEE-754 doubles.
"""
import math
import threading
import time
from typing import NamedTuple


class ProviderUnavailable(RuntimeError):
    """The shared provider did not answer."""


class RateLimitDecision(NamedTuple):
    allowed: bool
    limit: int
    remaining: int
    #: Absolute Unix seconds at which the bucket is full again.
    reset: int
    #: Seconds until the next whole token; 0 when allowed, at least 1 when not.
    retry_after: int


def bucket_step(state, limit, window, mono_now: float, epoch_now: float):
    """One consume on one bucket: ``(new_state, RateLimitDecision)``.

    ``state`` is ``(tokens, updated)`` or None for a full bucket. The clocks
    are arguments: the coordinator passes the real ones, the contract replays
    its recorded ones. The operation order is the contract's, so the four
    frameworks round identically.
    """
    if state is None:
        tokens, updated = float(limit), mono_now
    else:
        tokens, updated = state
    elapsed = mono_now - updated
    if elapsed < 0:
        elapsed = 0.0
    tokens = min(float(limit), tokens + elapsed * limit / window)
    allowed = tokens >= 1
    if allowed:
        tokens = tokens - 1
    full_in = (limit - tokens) * window / limit
    retry = 0 if allowed else max(1, math.ceil((1 - tokens) * window / limit))
    decision = RateLimitDecision(allowed, int(limit), math.floor(tokens),
                                 math.ceil(epoch_now + full_in), retry)
    return (tokens, mono_now), decision


class MemoryStore:
    """One process's buckets. Thread-safe; O(1) per key; idle keys are swept."""

    scheme = "memory"

    def __init__(self):
        self._buckets: dict[str, tuple[float, float, float]] = {}
        self._lock = threading.Lock()
        self._next_sweep = 0.0

    def consume(self, key: str, limit, window, mono_now: float | None = None,
                epoch_now: float | None = None) -> RateLimitDecision:
        mono_now = time.monotonic() if mono_now is None else mono_now
        epoch_now = time.time() if epoch_now is None else epoch_now
        with self._lock:
            if mono_now >= self._next_sweep:
                self._sweep(mono_now)
                self._next_sweep = mono_now + float(window)
            held = self._buckets.get(key)
            state, decision = bucket_step(held[:2] if held else None, limit, window, mono_now, epoch_now)
            full_at = state[1] + (limit - state[0]) * window / limit
            self._buckets[key] = (state[0], state[1], full_at)
            return decision

    def _sweep(self, mono_now: float) -> None:
        """Drop every bucket that has refilled: a full bucket carries no state."""
        for key in [k for k, (_, _, full_at) in self._buckets.items() if full_at <= mono_now]:
            del self._buckets[key]

    def reset(self, key: str | None = None) -> bool:
        with self._lock:
            if key is None:
                had = bool(self._buckets)
                self._buckets.clear()
                return had
            return self._buckets.pop(key, None) is not None

    def size(self) -> int:
        with self._lock:
            return len(self._buckets)

    def ping(self) -> None:
        return None

    def close(self) -> None:
        self.reset()
