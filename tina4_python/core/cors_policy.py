# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The one CORS policy a server runs with (ADR-0048).

The six TINA4_CORS_* settings are read once, at startup, after ``.env`` is
loaded (``_bootstrap_application`` and ``TestClient`` call
``resolve_cors_policy`` through ``server._refresh_cors_from_env``). A value that
cannot work raises ``CorsConfigError`` naming the setting, so the server never
starts with a policy the operator did not ask for; '*' with credentials names
both settings.

An unset key, or one whose value is empty, takes its default. A list takes a
comma-separated string or a JSON array of strings; every entry is trimmed and
an empty entry is an error, never dropped. Origins are stored as
``scheme://host[:port]`` lower-cased with the default port dropped.

Zero dependencies - stdlib only.
"""
import json
import os
import re
from typing import NamedTuple

_DEFAULTS = {
    "TINA4_CORS_METHODS": ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"),
    "TINA4_CORS_HEADERS": ("Content-Type", "Authorization", "X-Request-ID"),
    "TINA4_CORS_EXPOSE_HEADERS": ("X-Request-ID",),
}
_MAX_AGE_LIMIT = 9007199254740991  # the largest integer every runtime holds exactly
_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")
# RFC 9110 s5.6.2: a method or a field name is a token.
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
# An http(s) origin: scheme, a host with no userinfo/wildcard, an optional
# port, and nothing after it but an optional '/'.
_ORIGIN = re.compile(r"^(https?)://([^/:?#@*\s\[\]]+|\[[^\]]+\])(?::([0-9]{1,5}))?/?$", re.IGNORECASE)


class CorsConfigError(ValueError):
    """A TINA4_CORS_* setting holds a value that cannot work (ADR-0048)."""


class CorsPolicy(NamedTuple):
    """The resolved, validated policy."""
    origins: tuple = ()
    methods: tuple = _DEFAULTS["TINA4_CORS_METHODS"]
    headers: tuple = _DEFAULTS["TINA4_CORS_HEADERS"]
    expose_headers: tuple = _DEFAULTS["TINA4_CORS_EXPOSE_HEADERS"]
    credentials: bool = False
    max_age: int = 86400


def _raw(environ, key: str):
    value = environ.get(key)
    return None if value is None or value.strip() == "" else value


def _json_list(key: str, raw: str) -> list:
    try:
        items = json.loads(raw.strip())
    except ValueError:
        items = None
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise CorsConfigError(f"{key}={raw!r} is not valid: a list in [...] must be a JSON array of strings.")
    return items


def _setting_list(key: str, raw: str) -> list:
    items = _json_list(key, raw) if raw.strip().startswith("[") else raw.strip().split(",")
    values = [item.strip() for item in items]
    if "" in values:
        raise CorsConfigError(f"{key}={raw!r} is not valid: it has an empty entry. Remove the extra comma.")
    return values


def _origin(entry: str):
    """``scheme://host[:port]`` for a configured origin, '*' or 'null', or None."""
    if entry in ("*", "null"):
        return entry
    match = _ORIGIN.match(entry)
    if not match:
        return None
    scheme, host, port = match.group(1).lower(), match.group(2).lower(), match.group(3)
    default = "80" if scheme == "http" else "443"
    if port is None or port.lstrip("0") == default:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{int(port)}"


def _origins(environ) -> tuple:
    raw = _raw(environ, "TINA4_CORS_ORIGINS")
    origins = []
    for entry in _setting_list("TINA4_CORS_ORIGINS", raw) if raw is not None else []:
        origin = _origin(entry)
        if origin is None:
            raise CorsConfigError(
                f"TINA4_CORS_ORIGINS entry {entry!r} is not an origin: write it as scheme://host[:port] "
                f"(http or https, no path, query or wildcard host), or null, or '*' on its own.")
        if origin not in origins:
            origins.append(origin)
    if "*" in origins and len(origins) > 1:
        raise CorsConfigError(
            f"TINA4_CORS_ORIGINS={raw!r} is not valid: '*' allows every origin and must be the only "
            f"entry. List the origins, or use '*' alone.")
    return tuple(origins)


def _tokens(environ, key: str, what: str) -> tuple:
    raw = _raw(environ, key)
    if raw is None:
        return _DEFAULTS[key]
    unique = {}
    for item in _setting_list(key, raw):
        if not _TOKEN.match(item) or (key == "TINA4_CORS_EXPOSE_HEADERS" and item == "*"):
            raise CorsConfigError(f"{key} entry {item!r} is not {what}.")
        unique.setdefault(item.lower(), item)
    return tuple(unique.values())


def _credentials(environ) -> bool:
    raw = _raw(environ, "TINA4_CORS_CREDENTIALS")
    if raw is None:
        return False
    flag = raw.strip().lower()
    if flag not in _TRUE + _FALSE:
        raise CorsConfigError(f"TINA4_CORS_CREDENTIALS={raw!r} is not valid: set it to true or false.")
    return flag in _TRUE


def _max_age(environ) -> int:
    raw = _raw(environ, "TINA4_CORS_MAX_AGE")
    if raw is None:
        return 86400
    digits = raw.strip()
    if not (digits.isascii() and digits.isdigit()) or int(digits) > _MAX_AGE_LIMIT:
        raise CorsConfigError(
            f"TINA4_CORS_MAX_AGE={raw!r} is not valid: set it to a whole number of seconds, 0 or more.")
    return int(digits)


def resolve_cors_policy(environ=None) -> CorsPolicy:
    """Read and validate the six TINA4_CORS_* settings. Raises ``CorsConfigError``."""
    environ = os.environ if environ is None else environ
    origins = _origins(environ)
    credentials = _credentials(environ)
    if credentials and origins == ("*",):
        raise CorsConfigError(
            "TINA4_CORS_ORIGINS='*' with TINA4_CORS_CREDENTIALS=true cannot work: the Fetch Standard "
            "refuses Access-Control-Allow-Origin: * on a credentialed request. List the exact origins "
            "instead, e.g. TINA4_CORS_ORIGINS=https://app.example.com, or set TINA4_CORS_CREDENTIALS=false.")
    return CorsPolicy(
        origins,
        _tokens(environ, "TINA4_CORS_METHODS", "an HTTP method name"),
        _tokens(environ, "TINA4_CORS_HEADERS", "a header name"),
        _tokens(environ, "TINA4_CORS_EXPOSE_HEADERS", "a header name ('*' is not accepted here)"),
        credentials,
        _max_age(environ),
    )
