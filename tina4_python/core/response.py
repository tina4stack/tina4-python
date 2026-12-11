# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 Response — Clean response builder.
"""
Fluent response API. Every route handler receives a response object.

One buffered builder per request (ADR-0050). Helpers select the
representation, status and fields and return the same builder; nothing writes
to the socket until the framework's finaliser commits it.

Automatic selection — the type of the value decides, never its contents:

    return response({"users": []})                    # JSON, 200
    return response({"created": True}, HTTP_CREATED)  # JSON with status
    return response("Not found", HTTP_NOT_FOUND)      # text/plain with status
    return response(b"\\x00\\xff")                      # application/octet-stream
    return None                                       # 204 if the handler touched nothing

A string is ALWAYS text/plain, even when it looks like markup. HTML is explicit:

    return response.html("<h1>Hello</h1>")
    return response.render("page.twig", {"title": "Home"})

Explicit methods for everything else:

    return response.json(data)
    return response.redirect("/login")
    return response.file("report.pdf", download=True)
"""
import gzip
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import quote

from tina4_python.core.response_data import ResponseSerializationError, dumps_bytes

__all__ = [
    "MIME_TYPES", "InvalidResponseStatus", "Response", "ResponseSerializationError",
    "error_response", "get_framework_frond", "get_frond", "set_frond", "unsafe_header_reason",
]


# ---------------------------------------------------------------------------
# Header and cookie safety (ADR-0068)
# ---------------------------------------------------------------------------
# A header name is an RFC 9110 token. A value may carry anything except CR, LF
# and NUL: those end the header line early on the wire, so a value built from
# user input could start a header the application never set. The value is
# REFUSED, never stripped: a quietly repaired header hides the bug that made it.
# The wording matches Node, whose http.setHeader already throws on these.
_HTTP_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_UNSAFE_IN_HEADER = re.compile(r"[\r\n\x00]")
# A cookie value or attribute also ends at ";" - one more attribute otherwise.
_UNSAFE_IN_COOKIE = re.compile(r"[\r\n\x00;]")


def unsafe_header_reason(name, value) -> str | None:
    """The ADR-0068 message for a header that must not be written, else None."""
    if not isinstance(name, str) or not _HTTP_TOKEN.fullmatch(name):
        return f"Header name must be a valid HTTP token [{json.dumps(str(name))}]"
    if _UNSAFE_IN_HEADER.search(value):
        return f"Invalid character in header content [{json.dumps(name)}]"
    return None


def _checked_header_value(name, value) -> str:
    """Return the value as a string, or raise ValueError naming the header."""
    value = value if isinstance(value, str) else str(value)
    reason = unsafe_header_reason(name, value)
    if reason:
        raise ValueError(reason)
    return value


# ---------------------------------------------------------------------------
# Global Frond template engine registry
# ---------------------------------------------------------------------------
_global_frond = None
_framework_frond = None


def get_frond():
    """Return the global Frond engine, creating a default if needed."""
    global _global_frond
    if _global_frond is None:
        from tina4_python.frond.engine import Frond
        _global_frond = Frond("src/templates")
    return _global_frond


def get_framework_frond():
    """Return the singleton Frond engine for built-in framework templates."""
    global _framework_frond
    framework_dir = Path(__file__).resolve().parent.parent / "templates"
    if _framework_frond is None and framework_dir.is_dir():
        from tina4_python.frond.engine import Frond
        _framework_frond = Frond(str(framework_dir))
    # Sync custom filters/globals from the user engine
    if _framework_frond is not None:
        user_engine = get_frond()
        # Instance filters only: class filters already reach every engine.
        for name, fn in user_engine._local_filters.items():
            _framework_frond.add_filter(name, fn)
        # Only the user engine's own (instance) globals: class globals are
        # already live on every engine, so copying them would freeze them.
        _framework_frond._globals.maps[0].update(user_engine._globals.maps[0])
    return _framework_frond


def set_frond(engine):
    """Register a pre-configured Frond engine for response.render().

    Call this at startup after registering custom filters and globals:

        from tina4_python.frond import Frond
        from tina4_python.core.response import set_frond

        engine = Frond("src/templates")
        engine.add_filter("money", my_money_filter)
        engine.add_global("APP_VERSION", "1.0")
        set_frond(engine)
    """
    global _global_frond
    _global_frond = engine


# ---------------------------------------------------------------------------
# Representation rules (ADR-0050)
# ---------------------------------------------------------------------------

class InvalidResponseStatus(ValueError):
    """A status outside 200-599, or not an integer, given to the builder."""


#: The shared extension table (response_types_contract.json). The operating
#: system's MIME database never decides: four ports must send the same type.
MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
}

_OCTET_STREAM = "application/octet-stream"
_JSON = "application/json"
_TEXT = "text/plain; charset=utf-8"
_HTML = "text/html; charset=utf-8"
_XML = "application/xml; charset=utf-8"

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
#: Statuses that carry no content (RFC 9110 s15.3.5, s15.3.6, s15.4.5).
_BODYLESS = frozenset({204, 205, 304})
#: Representation metadata a 304 must not carry (RFC 9110 s15.4.5).
_NOT_ON_304 = frozenset({"content-type", "content-length", "content-encoding",
                         "content-language", "content-range", "content-disposition"})
#: A Location may not carry a control, any whitespace, or a character that ends
#: a URI in HTML or header contexts.
_UNSAFE_IN_LOCATION = re.compile(r'[\x00-\x20\x7f"<>\\]')
#: A download filename is one basename: no separator, no control.
_UNSAFE_IN_FILENAME = re.compile(r"[/\\\x00-\x1f\x7f]")
#: RFC 5987 attr-char beyond quote()'s own always-safe set.
_ATTR_CHAR_EXTRA = "!#$&+^`|"


def _checked_status(code) -> int:
    """The status when it is an integer from 200 to 599, else InvalidResponseStatus."""
    if isinstance(code, bool) or not isinstance(code, int) or not 200 <= code <= 599:
        raise InvalidResponseStatus(
            f"A response status must be an integer from 200 to 599, not {code!r}")
    return int(code)


def _content_bytes(helper: str, content) -> bytes:
    """A helper's str/bytes content as bytes; any other object is a TypeError."""
    if isinstance(content, str):
        return content.encode("utf-8")
    if isinstance(content, (bytes, bytearray, memoryview)):
        return bytes(content)
    raise TypeError(
        f"{helper}() takes a str or bytes, not {type(content).__name__} - "
        f"convert it yourself so the body is exactly what you meant")


def _is_json_type(content_type: str) -> bool:
    media = content_type.split(";", 1)[0].strip().lower()
    return media == _JSON or media.endswith("+json")


def _auto_body(data) -> tuple[bytes, str]:
    """Automatic selection by type: str is text, bytes are octet-stream, and
    everything else is strict JSON (which raises for what JSON cannot hold).
    There is no markup sniff and no integer-as-status."""
    if isinstance(data, str):
        return data.encode("utf-8"), _TEXT
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data), _OCTET_STREAM
    return dumps_bytes(data), _JSON


def _explicit_body(data, content_type: str) -> bytes:
    """The body for an explicit content type. Structured data goes out only
    under a JSON type: the media type may never lie about the body."""
    if data is None:
        return b""
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if _is_json_type(content_type):
        return dumps_bytes(data)
    raise TypeError(
        f"response() cannot send a {type(data).__name__} as {content_type}: "
        f"use response.json(...) for structured data, or pass str/bytes")


def _redirect_location(url) -> str:
    """One validated, ASCII Location value, or ValueError before anything changes."""
    if not isinstance(url, str) or not url:
        raise ValueError("redirect() needs a non-empty location")
    _checked_header_value("Location", url)  # CR/LF/NUL: the ADR-0068 refusal
    if url != url.strip() or _UNSAFE_IN_LOCATION.search(url):
        raise ValueError(
            "A redirect location may not hold whitespace, a control character or any of \" < > \\")
    return "".join(ch if ord(ch) < 128 else quote(ch, safe="") for ch in url)


def _check_filename(name) -> str:
    if not isinstance(name, str):
        raise TypeError("A download filename must be a string")
    _checked_header_value("Content-Disposition", name)  # CR/LF/NUL: the ADR-0068 refusal
    if not name or name in (".", "..") or _UNSAFE_IN_FILENAME.search(name):
        raise ValueError("A download filename must be one basename with no separator or control")
    return name


def _attachment(name: str) -> str:
    """RFC 6266 attachment: a quoted ASCII fallback, plus filename* when needed."""
    _check_filename(name)
    fallback = "".join(ch if ord(ch) < 128 else "_" for ch in name)
    fallback = fallback.replace("\\", "\\\\").replace('"', '\\"')
    value = f'attachment; filename="{fallback}"'
    if not name.isascii():
        value += "; filename*=UTF-8''" + quote(name, safe=_ATTR_CHAR_EXTRA)
    return value


def mime_type_for(name: str) -> str:
    """The shared table's type for a file name, else application/octet-stream."""
    return MIME_TYPES.get(Path(name).suffix.lower(), _OCTET_STREAM)


def _resolve_for_file(path, root) -> Path | None:
    """The resolved path to open, or None when it must be refused (403).

    Without ``root`` an application-chosen path is served as given (ADR-0012).
    With it, the resolved file - symlinks followed - must stay inside root.
    """
    raw = Path(path)
    try:
        if root is None:
            return raw.resolve()
        base = Path(root).resolve()
        resolved = (raw if raw.is_absolute() else base / raw).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if base.parent == base or resolved == base or base in resolved.parents:
        return resolved
    return None


def _open_regular(path: Path):
    """Open once and keep it only if it is a readable regular file.

    O_NONBLOCK keeps a FIFO from blocking the open; a directory, FIFO, socket,
    device, missing or unreadable target returns None (404).
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            return open(fd, "rb", buffering=0), info.st_size
    except OSError:
        pass
    os.close(fd)
    return None


class Response:
    """The request's one buffered response builder (ADR-0050)."""

    __slots__ = (
        "status_code", "content", "content_type",
        "_headers", "_cookies", "_is_streaming", "_stream_source",
        "_content_type_from_header", "csp_nonce", "_file", "_file_size",
    )

    def __init__(self):
        self.status_code: int = 200
        self.content: bytes = b""
        #: The selected media type; None means "no representation" (a redirect).
        self.content_type: str | None = _HTML
        self._headers: list[tuple[str, str]] = []
        self._cookies: list[str] = []
        self._is_streaming: bool = False
        self._stream_source = None
        # True once the route set Content-Type with header(); response(data)
        # then keeps it instead of detecting one (ADR-0072, #144).
        self._content_type_from_header: bool = False
        # An opened regular file selected by file(): the transport streams it.
        self._file = None
        self._file_size: int = 0
        # Per-response CSP nonce. server.handle() mints one per request and also
        # publishes it on the request contextvar (tina4_python.core.csp) so the
        # framework's inline <style>/<script> and the Frond csp_nonce() global
        # all stamp the SAME value the security middleware names in the header.
        from tina4_python.core.csp import generate_nonce
        self.csp_nonce: str = generate_nonce()

    # ── Internal state ──────────────────────────────────────────────────────

    def _represent(self, content: bytes, content_type, status=None) -> "Response":
        """Select one buffered representation: the only place a body is set."""
        if status is not None:
            self.status_code = status
        self._drop_file()
        self._is_streaming = False
        self._stream_source = None
        self.content = content
        self.content_type = content_type
        return self

    def _drop_file(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
        self._file = None
        self._file_size = 0

    def _state(self) -> tuple:
        """Everything a handler can change, for "did it touch the response?"."""
        return (self.status_code, self.content, self.content_type, tuple(self._headers),
                tuple(self._cookies), self._is_streaming, self._stream_source, self._file,
                self._content_type_from_header)

    def _restore(self, state: tuple) -> None:
        """Put back a state taken with _state() - a failed handler's changes go."""
        if self._file is not state[7]:
            self._drop_file()
        (self.status_code, self.content, self.content_type, headers, cookies,
         self._is_streaming, self._stream_source, self._file,
         self._content_type_from_header) = state
        self._headers = list(headers)
        self._cookies = list(cookies)

    def _buffer_small_file(self, limit: int) -> bool:
        """Read a selected file of at most ``limit`` bytes into the body."""
        if self._file is None or self._file_size > limit:
            return False
        handle = self._file
        self._file = None
        try:
            self.content = handle.read()
        finally:
            handle.close()
        self._file_size = 0
        return True

    def _set_field(self, name: str, value: str) -> None:
        """Replace every field of that name, in any case, with one."""
        lower = name.lower()
        self._headers = [(n, v) for n, v in self._headers if n.lower() != lower]
        self._headers.append((name, value))

    # ── Automatic selection ─────────────────────────────────────────────────

    def __call__(self, data=None, status_code: int = None, content_type: str = None,
                 headers: dict | None = None) -> "Response":
        """Select the representation from the value's TYPE (ADR-0050).

            return response({"key": "value"})                       # JSON
            return response({"ok": True}, HTTP_CREATED)              # JSON with status
            return response("plain text")                            # text/plain, always
            return response(b"...")                                  # application/octet-stream
            return response(data, HTTP_OK, APPLICATION_JSON)         # explicit type
            return response(data, headers={"X-Tenant": "acme"})      # one-shot headers

        A map, list, ORM model, DatabaseResult, boolean or number is strict
        JSON; a value JSON cannot hold raises ResponseSerializationError. A
        string is never sniffed: use ``response.html()`` for HTML. With no
        ``status_code`` the current status is kept. Everything is validated
        before anything changes.
        """
        if data is self:
            return self
        if status_code is not None:
            _checked_status(status_code)
        checked_headers = [(name, _checked_header_value(name, value))
                           for name, value in (headers or {}).items()]
        if content_type is not None:
            content_type = _checked_header_value("Content-Type", content_type)
            body = _explicit_body(data, content_type)
        elif data is None:
            body, content_type = b"", self.content_type
        else:
            body, content_type = _auto_body(data)
            if self._content_type_from_header:
                content_type = self.content_type
        for name, value in checked_headers:
            self.header(name, value)
        return self._represent(body, content_type, status_code)

    def send(self, data=None, status_code: int = None, content_type: str = None) -> "Response":
        """Automatic selection under the neutral name; never writes anything."""
        if data is None and status_code is None and content_type is None:
            return self
        return self(data, status_code, content_type)

    # ── Status and fields ───────────────────────────────────────────────────

    def status(self, code: int) -> "Response":
        """Set the status (chainable). Raises InvalidResponseStatus outside 200-599."""
        self.status_code = _checked_status(code)
        return self

    def header(self, name: str, value: str) -> "Response":
        """Set a header, replacing any field of that name in any case (chainable).

        Raises ValueError when the name is not an HTTP token or the value
        contains CR, LF or NUL (ADR-0068). ``Content-Type`` is the response's
        one content type, and ``response(data)`` keeps it instead of detecting
        one (ADR-0072, #144). ``Set-Cookie`` accumulates. Use add_header() to
        append a second field of a list-valued header.
        """
        checked_value = _checked_header_value(name, value)
        lower = name.lower()
        if lower == "content-type":
            self.content_type = checked_value
            self._content_type_from_header = True
        elif lower == "set-cookie":
            # Accumulates, as a field in _headers (where the response cache's
            # private-response guard and the session layer look for it).
            self._headers.append((name, checked_value))
        else:
            self._set_field(name, checked_value)
        return self

    def add_header(self, name: str, value: str) -> "Response":
        """Append a header field, keeping any already set (chainable)."""
        checked_value = _checked_header_value(name, value)
        if name.lower() == "content-type":
            return self.header(name, checked_value)
        self._headers.append((name, checked_value))
        return self

    def cookie(self, name: str, value: str, options=None, *,
               path: str = None, max_age: int = None, http_only: bool = None,
               secure: bool = None, same_site: str = None) -> "Response":
        """Set a cookie (chainable). Two equivalent forms:

            # Kwarg form (original)
            response.cookie("session", token, max_age=3600, http_only=True)

            # Dict-options form (when config comes from a settings object)
            COOKIE_OPTS = {"max_age": 3600, "http_only": True, "secure": True}
            response.cookie("session", token, COOKIE_OPTS)

        When ``options`` is a dict, its values become the defaults; any
        explicit kwarg passed afterwards overrides individual entries. Each
        cookie is its own Set-Cookie field.

        Raises ValueError when the name is not an HTTP token, or when the value
        or an attribute contains CR, LF, NUL or ";" (ADR-0068).
        """
        if not isinstance(name, str) or not _HTTP_TOKEN.fullmatch(name):
            raise ValueError(f"Cookie name must be a valid HTTP token [{json.dumps(str(name))}]")
        # Defaults
        _path = "/"
        _max_age = 3600
        _http_only = True
        _secure = False
        _same_site = "Lax"

        # Dict-options form
        if isinstance(options, dict):
            _path      = options.get("path", _path)
            _max_age   = options.get("max_age", _max_age)
            _http_only = options.get("http_only", _http_only)
            _secure    = options.get("secure", _secure)
            _same_site = options.get("same_site", _same_site)

        # Explicit kwargs win over dict
        if path      is not None: _path = path
        if max_age   is not None: _max_age = max_age
        if http_only is not None: _http_only = http_only
        if secure    is not None: _secure = secure
        if same_site is not None: _same_site = same_site

        for part in (value, _path, _max_age, _same_site):
            if _UNSAFE_IN_COOKIE.search(str(part)):
                raise ValueError(f"Invalid character in cookie content [{json.dumps(name)}]")

        parts = [f"{name}={value}", f"Path={_path}", f"Max-Age={_max_age}",
                 f"SameSite={_same_site}"]
        if _http_only:
            parts.append("HttpOnly")
        if _secure:
            parts.append("Secure")
        self._cookies.append("; ".join(parts))
        return self

    # ── Explicit representations ────────────────────────────────────────────

    def stream(self, source, content_type: str = "text/event-stream") -> "Response":
        """Stream response from an async generator or sync iterable.

        Usage (SSE):
            @get("/events")
            async def events(request, response):
                async def generate():
                    for i in range(5):
                        yield f"data: message {i}\\n\\n"
                        await asyncio.sleep(1)
                return response.stream(generate())

        Usage (custom content type):
            return response.stream(generate(), "application/octet-stream")
        """
        checked = _checked_header_value("Content-Type", content_type)
        self._represent(b"", checked)
        self._is_streaming = True
        self._stream_source = source
        if content_type == "text/event-stream":
            self._set_field("Cache-Control", "no-cache")
            self._set_field("Connection", "keep-alive")
            self._set_field("X-Accel-Buffering", "no")
        return self

    def json(self, data, status_code: int = None) -> "Response":
        """Strict JSON (application/json). ``json(None)`` is the body ``null``.

        Raises ResponseSerializationError, naming the path, for a value JSON
        cannot hold - before the response changes at all.
        """
        status = _checked_status(status_code) if status_code is not None else None
        return self._represent(dumps_bytes(data), _JSON, status)

    def html(self, content: str, status_code: int = None) -> "Response":
        """HTML (text/html; charset=utf-8). Takes a str or bytes, never an object."""
        status = _checked_status(status_code) if status_code is not None else None
        return self._represent(_content_bytes("html", content), _HTML, status)

    def text(self, content: str, status_code: int = None) -> "Response":
        """Plain text (text/plain; charset=utf-8). Takes a str or bytes."""
        status = _checked_status(status_code) if status_code is not None else None
        return self._represent(_content_bytes("text", content), _TEXT, status)

    def xml(self, content: str, status_code: int = None) -> "Response":
        """XML (application/xml; charset=utf-8). Takes a str or bytes; never parsed."""
        status = _checked_status(status_code) if status_code is not None else None
        return self._represent(_content_bytes("xml", content), _XML, status)

    def binary(self, data: bytes, status_code: int | None = None,
               content_type: str | None = None) -> "Response":
        """Bytes unchanged, as the validated type or application/octet-stream."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"binary() takes bytes, not {type(data).__name__}")
        status = _checked_status(status_code) if status_code is not None else None
        media = _checked_header_value("Content-Type", content_type) if content_type else _OCTET_STREAM
        return self._represent(bytes(data), media, status)

    def error(self, code: str, message: str, status_code: int = 400) -> "Response":
        """Standard error envelope: {error, code, message, status}, in that order.

        Usage:
            return response.error("VALIDATION_FAILED", "Email is required", 400)
        """
        return self.json(error_response(code, message, status_code), status_code)

    def redirect(self, url: str, status_code: int = 302) -> "Response":
        """Redirect: 301, 302, 303, 307 or 308, one validated Location, no body.

        The location must be a non-empty URI reference with no surrounding
        whitespace or control character; non-ASCII is percent-encoded. Cookies
        and unrelated fields set before it are kept.
        """
        if status_code not in _REDIRECT_STATUSES or isinstance(status_code, bool):
            raise InvalidResponseStatus(
                f"A redirect status must be 301, 302, 303, 307 or 308, not {status_code!r}")
        location = _redirect_location(url)
        self._represent(b"", None, status_code)
        self._set_field("location", location)
        return self

    def file(self, path, status: int = 200, content_type: str | None = None, download: bool = False,
             filename: str | None = None, root: str | None = None) -> "Response":
        """Serve a readable regular file, streamed - never loaded whole.

        ``..`` anywhere in ``path`` is ALWAYS 403 before anything opens. With
        ``root`` the resolved file, symlinks followed, must stay inside root
        (else 403); without it an application-chosen path - absolute paths
        included - is served as given, as Express, Rails and Flask do
        (ADR-0012). A directory, FIFO, socket, device, missing or unreadable
        target is 404 "File not found".

        The type is the validated ``content_type`` or the shared extension
        table, else application/octet-stream. ``download=True`` adds an RFC 6266
        attachment named after the file, or after ``filename`` - one basename,
        no separator or control, with ``filename*`` when it is not ASCII.

        SECURITY. The reported exploit was the natural spelling

            response.file("downloads/" + name)      name = "../secret.env"

        It resolves to <project>/secret.env - still INSIDE the project, so
        containment alone does NOT stop it; the ``..`` refusal does. Measured
        before that fix: ``response.file("../../../../../../etc/passwd")``
        returned 200 with 9344 bytes of /etc/passwd.
        """
        status = _checked_status(status)
        media = _checked_header_value("Content-Type", content_type) if content_type else None
        if filename is not None:
            _check_filename(filename)
        if ".." in Path(path).parts:
            return self._file_refused(403, "Forbidden")
        resolved = _resolve_for_file(path, root)
        if resolved is None:
            return self._file_refused(403, "Forbidden")
        opened = _open_regular(resolved)
        if opened is None:
            return self._file_refused(404, "File not found")
        handle, size = opened
        try:
            disposition = _attachment(filename or resolved.name) if download else None
        except ValueError:
            handle.close()
            raise
        self._represent(b"", media or mime_type_for(resolved.name), status)
        self._file, self._file_size = handle, size
        if disposition is not None:
            self._set_field("content-disposition", disposition)
        return self

    def _file_refused(self, status: int, reason: str) -> "Response":
        # Refused before reading a byte, and the same body whatever the cause,
        # so the reply never tells "blocked" from "absent" by its content.
        return self._represent(reason.encode(), _TEXT, status)

    def render(self, template: str, data: dict = None, status_code: int = None) -> "Response":
        """Render a Frond/Twig template with data.

        Uses the global Frond engine (registered via set_frond()) so that
        custom filters and globals are available in all templates.
        Falls back to framework templates if not found in user dir.

        The optional ``status_code`` lets error-page handlers render the
        page and set the response status in one call::

            return response.render("errors/404.twig", {}, 404)
            return response.render("errors/500.twig", {"err": str(e)}, 500)
        """
        engine = get_frond()

        # Try user templates first (the global engine's directory)
        try:
            return self.html(engine.render(template, data or {}), status_code)
        except FileNotFoundError:
            pass
        except Exception as e:
            return self.html(f"<pre>Template error: {e}</pre>", 500)

        # Fallback: framework templates (singleton, filters/globals synced)
        fw_engine = get_framework_frond()
        if fw_engine is not None:
            try:
                return self.html(fw_engine.render(template, data or {}), status_code)
            except FileNotFoundError:
                pass
            except Exception as e:
                return self.html(f"<pre>Template error: {e}</pre>", 500)

        return self.html(f"<pre>Template not found: {template}</pre>", 404)

    # ── Finalisation ────────────────────────────────────────────────────────

    def _bodyless_headers(self) -> list[tuple[bytes, bytes]]:
        """204/205 drop the representation; 304 keeps validators and cache
        fields only. Neither carries Content-Type or Content-Length."""
        self.content = b""
        self._drop_file()
        dropped = _NOT_ON_304 if self.status_code == 304 else {"content-type", "content-length"}
        headers = [(name.encode(), value.encode()) for name, value in self._headers
                   if name.lower() not in dropped]
        headers.extend((b"set-cookie", cookie.encode()) for cookie in self._cookies)
        return headers

    def build_headers(self, accept_encoding: str = "") -> list[tuple[bytes, bytes]]:
        """Build final ASGI headers with compression and ETag."""
        if self.status_code in _BODYLESS:
            return self._bodyless_headers()
        self._encode_and_tag(accept_encoding)
        headers = [(b"content-length", self._content_length().encode())]
        if self.content_type is not None:
            headers.insert(0, (b"content-type", self.content_type.encode()))
        for name, value in self._headers:
            if name.lower() != "content-length":
                headers.append((name.encode(), value.encode()))
        for cookie_str in self._cookies:
            headers.append((b"set-cookie", cookie_str.encode()))
        return headers

    def _encode_and_tag(self, accept_encoding: str) -> None:
        """Gzip a large compressible buffered body, then tag it with an ETag."""
        should_compress = (
            len(self.content) > 1024
            and "gzip" in accept_encoding
            and _is_compressible(self.content_type or "")
        )

        if should_compress:
            self.content = gzip.compress(self.content, compresslevel=6)
            self._headers.append(("content-encoding", "gzip"))
            self._headers.append(("vary", "Accept-Encoding"))

        # ETag — a strong content hash over the FINAL (post-compression) bytes,
        # UNLESS a validator is already set. A static-file response (_try_static
        # in server.py) pins its own weak size+mtime ETag BEFORE build_headers
        # runs (CE-DEC-02: one static-ETag format shared with PHP/Ruby/Node), so
        # this never overwrites it with a content hash.
        # A no-store response gets no validator either: nothing may keep it, so
        # nothing can revalidate it, and a health probe answered 304 from an
        # old ETag is a healthy answer for the wrong moment (ADR-0046).
        has_etag = any(name.lower() == "etag" for name, _ in self._headers)
        no_store = any(name.lower() == "cache-control" and "no-store" in value.lower()
                       for name, value in self._headers)
        if self.content and self.status_code == 200 and not has_etag and not no_store:
            etag = hashlib.md5(self.content).hexdigest()[:16]
            self._headers.append(("etag", f'"{etag}"'))

    def _content_length(self) -> str:
        """One Content-Length only: the body's own, a streamed file's size, or -
        for an empty body carrying an explicit one - the length a HEAD answer
        reports for the GET it stands for (see _stage_head_strip)."""
        if self._file is not None:
            return str(self._file_size)
        explicit_length = next((value for name, value in self._headers
                                if name.lower() == "content-length"), None)
        if explicit_length is not None and not self.content:
            return explicit_length
        return str(len(self.content))


def error_response(code: str, message: str, status: int = 400) -> dict:
    """Build a standard error response envelope.

    Usage:
        return response(error_response("VALIDATION_FAILED", "Email is required", 400), 400)
    """
    return {
        "error": True,
        "code": code,
        "message": message,
        "status": status,
    }


def _is_compressible(content_type: str) -> bool:
    """Check if content type benefits from compression."""
    compressible = (
        "text/", "application/json", "application/xml",
        "application/javascript", "image/svg",
    )
    return any(ct in content_type for ct in compressible)
