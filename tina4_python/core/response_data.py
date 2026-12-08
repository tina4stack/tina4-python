# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Strict JSON for responses and the ORM (ADR-0050, amended 2026-12-08).

One rule for every place Tina4 turns a value into JSON - ``response(data)``,
``response.json(data)``, ``Model.to_json()`` and ``DatabaseResult.to_json()`` -
so a model gives one answer whether it is returned whole or serialised by hand.

Normalised recursively, at any depth:

* None, bool and str are terminal; an int must sit inside +/-(2**53-1), the
  range a JavaScript client reads without rounding; a float must be finite;
* a dict needs string keys and keeps its insertion order; a list or tuple keeps
  its order;
* a datetime, date or time is ISO 8601: a T between date and time, an offset
  only when the value carries a zone (Z for UTC), a fraction only when it is
  non-zero, trimmed; bytes are base64; a UUID is its lower-case string; a
  Decimal is its exact string;
* anything with ``to_response_data()`` (ORM models, DatabaseResult) or the
  documented application protocol ``to_dict()`` is converted and the result
  normalised again.

Everything else raises :class:`ResponseSerializationError` naming a bounded
path such as ``$.users[2].balance`` - a set (it has no order: make it a list),
NaN or an infinity, an unsafe integer, a non-string key, a cycle, or an object
with no protocol. Nothing is ever ``str()``-ed, and the message names the type,
never the value, so the log cannot leak it.
"""
import base64
import datetime as _dt
import json
import math
import re
import uuid
from decimal import Decimal

#: The largest integer a JavaScript client reads exactly (2**53 - 1).
SAFE_INTEGER_MAX = 9007199254740991

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PATH_LIMIT = 200
_KEY_LIMIT = 40


class ResponseSerializationError(ValueError):
    """A value JSON cannot represent, found before any response state changed.

    ``path`` is the bounded JSON path of the offending position (``$`` is the
    value itself) and ``reason`` says what was wrong, by type, never by value.
    Dispatch turns it into the production 500.
    """

    def __init__(self, path: str, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"cannot serialise the response as JSON at {path}: {reason}")


def _key_path(path: str, key: str) -> str:
    if len(path) > _PATH_LIMIT:
        return path  # already bounded: the prefix names the region
    if _IDENTIFIER.fullmatch(key) and len(key) <= _KEY_LIMIT:
        return f"{path}.{key}"
    shown = key if len(key) <= _KEY_LIMIT else key[:_KEY_LIMIT] + "..."
    return f"{path}[{json.dumps(shown, ensure_ascii=True)}]"


def _zone(value) -> str:
    offset = value.utcoffset()
    if offset is None:
        return ""
    if not offset:
        return "Z"
    seconds = int(offset.total_seconds())
    sign = "-" if seconds < 0 else "+"
    hours, rest = divmod(abs(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{sign}{hours:02d}:{minutes:02d}" + (f":{secs:02d}" if secs else "")


def _clock(value) -> str:
    text = f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}"
    if value.microsecond:
        text += "." + f"{value.microsecond:06d}".rstrip("0")
    return text


def iso8601(value) -> str:
    """A datetime, date or time as the ISO 8601 text the contract fixes."""
    if isinstance(value, _dt.datetime):
        return f"{value.date().isoformat()}T{_clock(value)}{_zone(value)}"
    if isinstance(value, _dt.time):
        return _clock(value) + _zone(value)
    return value.isoformat()


def _scalar(value):
    """The JSON string for a non-native scalar, or None when it is not one."""
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return iso8601(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, uuid.UUID):
        return str(value)
    return None


def _protocol(value):
    """The bound conversion method a value offers, or None."""
    for name in ("to_response_data", "to_dict"):
        method = getattr(value, name, None)
        if callable(method):
            return method
    return None


class _Normaliser:
    """One walk over a value; ``active`` holds the containers on the current path.

    ``fallback`` is for developer DISPLAY only (to_display_data): a value JSON
    cannot hold is shown as ``fallback(value)`` instead of raising. Responses
    never pass one.
    """

    def __init__(self, fallback=None):
        self.active = set()
        self.fallback = fallback

    def _refuse(self, value, path, reason):
        if self.fallback is None:
            raise ResponseSerializationError(path, reason)
        return self.fallback(value)

    def walk(self, value, path):
        if value is None or isinstance(value, (bool, str)):
            return value
        if isinstance(value, (int, float)):
            return self._number(value, path)
        if isinstance(value, dict):
            return self._enter(value, path, self._map)
        if isinstance(value, (list, tuple)):
            return self._enter(value, path, self._list)
        return self._other(value, path)

    def _other(self, value, path):
        scalar = _scalar(value)
        if scalar is not None:
            return scalar
        if isinstance(value, Decimal):
            if not value.is_finite():
                return self._refuse(value, path, "a non-finite Decimal is not valid JSON")
            return str(value)
        if isinstance(value, (set, frozenset)):
            return self._refuse(value, path, f"a {type(value).__name__} has no order; convert it to a list")
        convert = _protocol(value)
        if convert is None:
            return self._refuse(value, path, f"unsupported type {type(value).__name__}")
        return self._enter(value, path, lambda _v, p: self.walk(convert(), p))

    def _number(self, value, path):
        if isinstance(value, float):
            if math.isfinite(value):
                return float(value)
            return self._refuse(value, path, "a non-finite float is not valid JSON")
        if -SAFE_INTEGER_MAX <= value <= SAFE_INTEGER_MAX:
            return int(value)
        return self._refuse(value, path, "integer outside the JSON safe range +/-(2**53-1); send it as a string")

    def _enter(self, value, path, convert):
        marker = id(value)
        if marker in self.active:
            raise ResponseSerializationError(path, f"a cycle back to an enclosing {type(value).__name__}")
        self.active.add(marker)
        try:
            return convert(value, path)
        finally:
            self.active.discard(marker)

    def _map(self, value, path):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                key = self._refuse(key, path, f"a map key must be a string, not {type(key).__name__}")
            out[key] = self.walk(item, _key_path(path, key))
        return out

    def _list(self, value, path):
        bounded = len(path) > _PATH_LIMIT
        return [self.walk(item, path if bounded else f"{path}[{i}]") for i, item in enumerate(value)]


def to_response_data(value):
    """Normalise ``value`` to plain JSON data, or raise ResponseSerializationError."""
    return _Normaliser().walk(value, "$")


def to_display_data(value, fallback=str):
    """Like to_response_data, but a value JSON cannot hold becomes ``fallback(value)``.

    For developer tools that DISPLAY arbitrary driver or tool values (the
    dev-admin SQL browser shows a MySQL TIME column, a timedelta). Never use it
    for a response body: there, an unrepresentable value is a bug to fix.
    """
    return _Normaliser(fallback).walk(value, "$")


def dumps(value) -> str:
    """Compact JSON text for ``value``: direct Unicode, the slash unescaped, no NaN."""
    data = to_response_data(value)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ResponseSerializationError("$", "a string holds a lone surrogate, which is not UTF-8") from None
    return text


def dumps_bytes(value) -> bytes:
    """``dumps(value)`` as the UTF-8 bytes (no BOM) a response body carries."""
    return dumps(value).encode("utf-8")
