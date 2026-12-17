# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""TINA4_RATE_LIMIT_URL (ADR-0049): ``memory://`` or
``redis://[[user]:password@]host[:port][/db][?prefix=name]`` (``valkey://`` too).

A URL that cannot work raises ``RateLimitConfigError`` naming the setting; its
password never appears in the message (``redact_url``).
"""
import re
from typing import NamedTuple
from urllib.parse import parse_qs, unquote

DEFAULT_URL = "memory://"
DEFAULT_PREFIX = "tina4:rl"


class RateLimitConfigError(ValueError):
    """A rate-limit or trusted-proxy setting holds a value that cannot work."""


class ProviderUrl(NamedTuple):
    scheme: str
    host: str
    port: int
    db: int
    username: str | None
    password: str | None
    prefix: str
    raw: str


def redact_url(raw: str) -> str:
    """The URL with any password replaced by ***, safe for a log line."""
    return re.sub(r"(://[^/@]*?:)[^/@]*@", r"\1***@", raw or "")


def _url_error(text: str, reason: str) -> "RateLimitConfigError":
    return RateLimitConfigError(
        f"TINA4_RATE_LIMIT_URL={redact_url(text)!r} is not valid: {reason}. Use memory:// for "
        "one process, or redis://[[user]:password@]host[:port][/db][?prefix=name] (valkey:// too)."
    )


def _split_userinfo(userinfo: str) -> tuple:
    """(username, password) from ``user:password``, ``:password`` or a lone ``password``."""
    if not userinfo:
        return None, None
    user, colon, secret = userinfo.partition(":")
    if not colon:
        # redis://secret@host is the password form many clients accept.
        return None, unquote(user)
    return unquote(user) or None, unquote(secret)


def _split_hostport(text: str, hostport: str) -> tuple:
    """(host, port text) from ``host``, ``host:port`` or ``[v6]:port``."""
    if not hostport.startswith("["):
        host, colon, port = hostport.rpartition(":")
        return (host, port) if colon else (hostport, "")
    close = hostport.find("]")
    if close == -1:
        raise _url_error(text, "the host is malformed")
    return hostport[1:close], hostport[close + 1:].lstrip(":")


def _check_parts(text: str, host: str, port_text: str, db_text: str) -> None:
    if not host:
        raise _url_error(text, "it has no host")
    if port_text and not (port_text.isascii() and port_text.isdigit() and 0 < int(port_text) < 65536):
        raise _url_error(text, f"the port {port_text!r} is not a number from 1 to 65535")
    if db_text and not (db_text.isascii() and db_text.isdigit()):
        raise _url_error(text, f"the database {db_text!r} is not a number")


def _provider_url(text: str, scheme: str, rest: str) -> ProviderUrl:
    rest, _, query = rest.partition("?")
    authority, _, path = rest.partition("/")
    userinfo, at, hostport = authority.rpartition("@")
    username, password = _split_userinfo(userinfo if at else "")
    host, port_text = _split_hostport(text, hostport if at else authority)
    db_text = path.strip("/")
    _check_parts(text, host, port_text, db_text)
    prefix = (parse_qs(query).get("prefix") or [""])[0] or DEFAULT_PREFIX
    return ProviderUrl(scheme, host, int(port_text or 6379), int(db_text or 0),
                       username, password, prefix, text)


def parse_url(raw: str) -> ProviderUrl:
    """Parse TINA4_RATE_LIMIT_URL. Raises ``RateLimitConfigError``."""
    text = (raw or "").strip()
    if text == "" or text == DEFAULT_URL:
        return ProviderUrl("memory", "", 0, 0, None, None, DEFAULT_PREFIX, DEFAULT_URL)
    match = re.fullmatch(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?P<rest>.*)", text)
    if not match:
        raise _url_error(text, "it has no scheme")
    scheme = match.group("scheme").lower()
    if scheme not in ("redis", "valkey"):
        raise _url_error(text, f"{scheme}:// is not a rate-limit provider")
    return _provider_url(text, scheme, match.group("rest"))
