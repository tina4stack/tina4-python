# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The rate-limit policy (ADR-0049): TINA4_RATE_LIMIT, TINA4_RATE_WINDOW,
TINA4_RATE_LIMIT_URL and the topology check, parsed and validated.

Every value that cannot work raises ``RateLimitConfigError`` naming the setting;
a provider URL's password never appears in the message.
"""
import os
import re
from typing import NamedTuple

from tina4_python.core.rate_limit_url import (  # noqa: F401
    DEFAULT_PREFIX,
    DEFAULT_URL,
    ProviderUrl,
    RateLimitConfigError,
    parse_url,
    redact_url,
)

DEFAULT_LIMIT = 240
DEFAULT_WINDOW = 60
SAFE_INTEGER_MAX = 9007199254740991
#: The values that switch limiting off, as for every Tina4 opt-out (ADR-0101).
OFF_VALUES = ("false", "0", "no", "off")
#: The values that switch it on at the default limit.
ON_VALUES = ("true", "on", "yes")
UNKNOWN_KEY = "ip:unknown"

class RateLimitPolicy(NamedTuple):
    #: The server's limiter runs for every request.
    enabled: bool
    #: The operator switched limiting off, so a registered limiter stands down too.
    off: bool
    limit: int
    window: float
    url: str
    #: Health and readiness paths, never counted.
    probe_paths: frozenset


def _whole(text: str) -> int:
    """A plain run of ASCII digits as an int, else 0."""
    return int(text) if text.isascii() and text.isdigit() else 0


#: TINA4_RATE_LIMIT words: (enabled, off).
_SWITCH = {"": (False, False), **{v: (False, True) for v in OFF_VALUES}, **{v: (True, False) for v in ON_VALUES}}


def _parse_limit(raw: str) -> tuple[bool, bool, int]:
    """(enabled, off, limit) from TINA4_RATE_LIMIT."""
    value = (raw or "").strip()
    if value.lower() in _SWITCH:
        return (*_SWITCH[value.lower()], DEFAULT_LIMIT)
    if 0 < _whole(value) <= SAFE_INTEGER_MAX:
        return True, False, _whole(value)
    raise RateLimitConfigError(
        f"TINA4_RATE_LIMIT={raw!r} is not valid: set it to a positive whole number of requests "
        "per window, to true to limit at 240, or to off."
    )


_WINDOW = re.compile(r"[0-9]+(\.[0-9]+)?")


def _parse_window(raw: str):
    value = (raw or "").strip()
    if value == "":
        return DEFAULT_WINDOW
    number = float(value) if value.isascii() and _WINDOW.fullmatch(value) else 0.0
    if 0 < number < float("inf"):
        return int(number) if number.is_integer() else number
    raise RateLimitConfigError(
        f"TINA4_RATE_WINDOW={raw!r} is not valid: set it to a number of seconds greater than "
        "zero, e.g. 60 or 0.5."
    )


def _probe_paths(environ) -> frozenset:
    health = environ.get("TINA4_HEALTH_PATH", "").strip() or "/__health"
    ready = environ.get("TINA4_READINESS_PATH", "").strip() or "/__ready"
    return frozenset(p.rstrip("/") or "/" for p in (health, "/__health", "/health", ready, "/__ready", "/ready"))


def parse_policy(environ=None) -> RateLimitPolicy:
    """Read the policy from the environment. Raises ``RateLimitConfigError``.

    Every setting is checked whether or not limiting is on, so a typo is found
    the day it is written, not the day someone switches the limiter on.
    """
    environ = os.environ if environ is None else environ
    enabled, off, limit = _parse_limit(environ.get("TINA4_RATE_LIMIT", ""))
    window = _parse_window(environ.get("TINA4_RATE_WINDOW", ""))
    url = parse_url(environ.get("TINA4_RATE_LIMIT_URL", ""))
    from tina4_python.core.request import TrustedProxyConfigError, parse_trusted_proxies
    try:
        parse_trusted_proxies(environ.get("TINA4_TRUSTED_PROXIES", ""))
    except TrustedProxyConfigError as exc:
        raise RateLimitConfigError(str(exc)) from None
    return RateLimitPolicy(enabled, off, limit, window, url.raw, _probe_paths(environ))


def effective_workers(environ=None) -> int:
    """How many serving processes share this policy.

    Tina4's own Python server is one process; an external server that runs
    several (uvicorn/gunicorn/hypercorn --workers) declares it in
    WEB_CONCURRENCY, the convention those servers read.
    """
    environ = os.environ if environ is None else environ
    return max(1, _whole((environ.get("WEB_CONCURRENCY", "") or "").strip()))


def validate_topology(enabled: bool, url: str, workers: int) -> None:
    """Limiting on with memory:// and several workers stops startup (ADR-0049)."""
    if enabled and parse_url(url).scheme == "memory" and workers > 1:
        raise RateLimitConfigError(
            f"TINA4_RATE_LIMIT_URL=memory:// cannot hold one quota across {workers} workers: each "
            "would count on its own and multiply the limit. Set TINA4_RATE_LIMIT_URL to a shared "
            "redis:// (or valkey://) URL, run one worker, or switch TINA4_RATE_LIMIT off."
        )
