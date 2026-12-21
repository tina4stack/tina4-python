# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 MongoDB Session Handler — MongoDB via `pymongo` or raw wire protocol.
"""
MongoDB session handler. Uses `pymongo` if available, falls back to raw
MongoDB wire protocol (OP_MSG) over TCP sockets (zero dependencies).

Environment variables:
    TINA4_SESSION_MONGO_URI        — MongoDB connection URI (default: mongodb://localhost:27017).
                                     TINA4_SESSION_MONGO_URL is accepted as a legacy alias.
    TINA4_SESSION_MONGO_DB         — database name (default: tina4)
    TINA4_SESSION_MONGO_COLLECTION — collection name (default: sessions)
    TINA4_SESSION_MONGO_USERNAME   — login user, for a server that requires one
    TINA4_SESSION_MONGO_PASSWORD   — login password
    TINA4_SESSION_TTL              — session TTL in seconds (default: 3600)

A server that requires a login needs `pymongo`: credentials (in the URI or the
USERNAME/PASSWORD pair) are only ever sent through pymongo. Without it the store
refuses every operation with an error that names the package, rather than
talking to the server without logging in.
"""
import datetime
import os
import re
import socket
import struct
import threading
import time

from tina4_python.session import SessionHandler, session_ttl

#: One pymongo client per URI for the whole process (#136). Every request builds
#: a Session and every Session a handler, so a client per handler meant a new
#: MongoClient - its own monitor threads and pool, never closed - per request:
#: MEASURED against a real MongoDB, 20 session requests took a uvicorn worker
#: from 10 to 67 threads. A MongoClient is thread-safe and pools internally, so
#: sharing one per URI is the shape pymongo expects (the same cache DocStore
#: keeps in docstore._mongo_client). The double-checked lock stops two threads
#: racing the first request from each building one and orphaning the loser.
_shared_clients: dict = {}
_shared_clients_lock = threading.Lock()


def _shared_client(url: str, username: str | None = None, password: str | None = None):
    """Return the process-wide pymongo client for ``url`` (and login), building it once."""
    key = (url, username)
    client = _shared_clients.get(key)
    if client is None:
        with _shared_clients_lock:
            client = _shared_clients.get(key)
            if client is None:
                import pymongo
                login = {"username": username, "password": password} if username else {}
                client = pymongo.MongoClient(url, **login)
                _shared_clients[key] = client
    return client


#: What the store says when it has credentials but no driver to log in with.
NEEDS_DRIVER_MESSAGE = (
    "the MongoDB session store has login credentials (in TINA4_SESSION_MONGO_URI or "
    "TINA4_SESSION_MONGO_USERNAME/TINA4_SESSION_MONGO_PASSWORD) but the pymongo package "
    "is not installed, and the built-in client cannot log in. Install it: pip install pymongo"
)


class MongoDBSessionHandler(SessionHandler):
    """MongoDB-backed session handler with TTL support.

    Uses `pymongo` when available, raw MongoDB wire protocol (OP_MSG) as fallback.
    """

    def __init__(self, **config):
        # Canonical TINA4_SESSION_MONGO_URI; TINA4_SESSION_MONGO_URL kept as a
        # back-compat alias (cross-framework parity - PHP/Ruby/Node use _URI).
        mongo_url = (config.get("url")
                     or os.environ.get("TINA4_SESSION_MONGO_URI")
                     or os.environ.get("TINA4_SESSION_MONGO_URL")
                     or "mongodb://localhost:27017")
        self._database = config.get("database", os.environ.get("TINA4_SESSION_MONGO_DB", "tina4"))
        self._collection_name = config.get("collection", os.environ.get("TINA4_SESSION_MONGO_COLLECTION", "sessions"))
        self._ttl = int(config["ttl"]) if "ttl" in config else session_ttl()

        self._pymongo_client = None
        self._collection_cache = None
        self._use_pymongo = False
        self._mongo_url = mongo_url
        self._username = config.get("username") or os.environ.get("TINA4_SESSION_MONGO_USERNAME") or None
        self._password = config.get("password") or os.environ.get("TINA4_SESSION_MONGO_PASSWORD") or None
        self._url_has_login = False

        # Raw socket state
        self._socket: socket.socket | None = None
        self._request_id = 0
        self._host = "localhost"
        self._port = 27017

        # Parse host/port from URL
        self._parse_url(mongo_url)

        # Try pymongo first
        # NO NETWORK I/O IN A CONSTRUCTOR (ADR-0021). `import pymongo` is a pure
        # import and costs nothing on the wire; pymongo.MongoClient(url) is NOT -
        # it starts topology monitoring and dials the server immediately.
        # MEASURED against a real counting TCP listener: constructing this
        # handler accepted 1 connection before the client was made lazy.
        #
        # That connect sat OUTSIDE the failure policy, so an unreachable MongoDB
        # took the app down at construction rather than degrading per request -
        # the one place the policy cannot protect being the first thing that runs.
        try:
            import pymongo  # noqa: F401 - availability probe only, opens nothing
            self._use_pymongo = True
        except ImportError:
            pass

    @property
    def _collection(self):
        """The pymongo collection, built on FIRST USE rather than at construction.

        The client behind it is the process-wide one for this URI (#136), looked
        up on every access so a handler never holds on to a client another
        handler has since closed.
        """
        client = _shared_client(self._mongo_url, self._username, self._password)
        if self._collection_cache is None or self._pymongo_client is not client:
            self._pymongo_client = client
            self._collection_cache = client[self._database][self._collection_name]
        return self._collection_cache

    def _parse_url(self, url: str):
        """Extract host and port from a MongoDB URL.

        GHSA-h2mr-m3v3-cq8c: this cut the userinfo at the FIRST `@`, so a
        password `Pq1@Rs2` made `Rs2@host` the host name every raw-socket error
        names. It uses the framework's one URL rule now (userinfo ends at the
        LAST `@`), and hands pymongo the URL with its userinfo encoded the same
        way, so pymongo neither misreads it nor quotes it in an InvalidURI.
        A bare ``host[:port]`` is still accepted.
        """
        from tina4_python.database.database_url import normalise_url, parse_url
        if not re.match(r"[A-Za-z][A-Za-z0-9+.\-]*(?::/|//)", url):
            url = f"mongodb://{url}"
        parsed = parse_url(url, "Session MongoDB URL")
        self._host = parsed.hostname or self._host
        self._port = parsed.port or self._port
        self._url_has_login = bool(parsed.username)
        self._mongo_url = normalise_url(url, "Session MongoDB URL")

    # ── SessionHandler Interface ─────────────────────────────────

    @staticmethod
    def _has_expired(doc: dict) -> bool:
        """Decide whether a stored document has expired, from the document alone.

        THE CONTRACT: an ABSENT or ZERO expiry stamp means "never expires". It is
        guarded OUT of the comparison, never fed INTO it.

        This used to read ``time.time() - doc.get("last_accessed", 0) > self._ttl``,
        which puts a missing stamp (0) into a subtraction that is then always true,
        and the failure branch calls destroy(). Proved against real MongoDB 7.0.39
        by planting ``{"_id": ..., "data": {...}}`` with no stamp: read() returned
        {} and the document was DESTROYED. It survived only because this handler's
        own write() always stamps, so any document written by another framework, an
        older version, or a direct insert was silently destroyed on first read.

        Every mainstream implementation measured treats a missing expiry as valid;
        connect-mongo whitelists it deliberately with
        ``$or: [{expires: {$exists: false}}, {expires: {$gt: now}}]``.

        :param doc: the stored session document
        :return: True only when a stamp is genuinely PRESENT and in the PAST
        """
        expires_at = doc.get("expires_at", 0) or 0
        return expires_at > 0 and expires_at < time.time()

    def read(self, session_id: str) -> dict:
        """Read session data by session ID."""
        if self._use_pymongo:
            doc = self._collection.find_one({"_id": session_id})
        else:
            self._ensure_connected()
            ns = f"{self._database}.{self._collection_name}"
            doc = self._find_one(ns, {"_id": session_id})

        if doc is None:
            return {}
        if self._has_expired(doc):
            self.destroy(session_id)
            return {}
        return doc.get("data", {})

    def write(self, session_id: str, data: dict, ttl: int = 0):
        """Write session data.

        The ttl is consumed HERE, at write time, and baked into an ABSOLUTE
        deadline, so nothing at read time needs to know what the ttl was. A
        per-call ``ttl`` wins over the handler default; previously it was accepted
        and then discarded, so ``Session(ttl=60)`` on mongo really gave 3600.
        """
        self._store(session_id, data, ttl, upsert=True)

    def update(self, session_id: str, data: dict, ttl: int = 0) -> bool:
        """The same write without the upsert: only a document that is still there."""
        return self._store(session_id, data, ttl, upsert=False)

    def _store(self, session_id: str, data: dict, ttl: int, upsert: bool) -> bool:
        now = time.time()
        effective_ttl = ttl if ttl > 0 else self._ttl
        expires_at = now + effective_ttl if effective_ttl > 0 else 0
        fields = {"data": data, "expires_at": expires_at, "last_accessed": now}
        if self._use_pymongo:
            result = self._collection.update_one(
                {"_id": session_id},
                {"$set": fields},
                upsert=upsert,
            )
            return upsert or result.matched_count > 0
        self._ensure_connected()
        ns = f"{self._database}.{self._collection_name}"
        return self._replace(ns, {"_id": session_id}, {"_id": session_id, **fields}, upsert) > 0

    def destroy(self, session_id: str):
        """Delete a session."""
        if self._use_pymongo:
            self._collection.delete_one({"_id": session_id})
        else:
            self._ensure_connected()
            ns = f"{self._database}.{self._collection_name}"
            self._delete_one(ns, {"_id": session_id})

    def gc(self, max_lifetime: int):
        """Garbage-collect expired sessions.

        Same contract as read(): only a stamp that is genuinely present and in the
        past makes a document a deletion candidate. ``expires_at > 0`` is explicit
        so a document with a zero stamp is never swept, and one with no stamp at
        all cannot match the range predicate either.

        :param max_lifetime: accepted for interface parity; expiry is absolute and
            already baked into ``expires_at`` at write time, so it is not used.
        """
        expired = {"expires_at": {"$gt": 0, "$lt": time.time()}}
        if self._use_pymongo:
            self._collection.delete_many(expired)
        else:
            self._ensure_connected()
            ns = f"{self._database}.{self._collection_name}"
            self._delete_many(ns, expired)

    def close(self):
        """Close the connection.

        The pymongo client is shared by every handler on this URI (#136), so it
        is closed AND dropped from the shared cache: the next handler to touch
        the store builds a fresh one instead of inheriting a closed client.
        """
        if self._use_pymongo:
            if self._pymongo_client:
                key = (self._mongo_url, self._username)
                with _shared_clients_lock:
                    if _shared_clients.get(key) is self._pymongo_client:
                        del _shared_clients[key]
                self._pymongo_client.close()
                self._pymongo_client = None
                self._collection_cache = None
        else:
            self._close_raw()

    # ── Raw MongoDB Wire Protocol (OP_MSG) ───────────────────────

    def _ensure_connected(self):
        # The built-in client has no login. With credentials configured it
        # refuses, loudly, instead of talking to the server without them.
        if self._url_has_login or self._username or self._password:
            raise RuntimeError(NEEDS_DRIVER_MESSAGE)
        if self._socket is None:
            self._connect_raw()

    def _connect_raw(self):
        self._socket = socket.create_connection((self._host, self._port), timeout=10)
        self._socket.settimeout(30)

    def _close_raw(self):
        if self._socket:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

    def _command(self, cmd: dict) -> dict:
        """Send an OP_MSG command and read the response."""
        self._request_id += 1
        bson_cmd = self._encode_bson(cmd)

        # OP_MSG: flagBits(4) + sectionKind(1) + BSON
        sections = struct.pack("<I", 0) + struct.pack("<B", 0) + bson_cmd

        # Header: length(4) + requestID(4) + responseTo(4) + opCode(4)
        total_length = 16 + len(sections)
        header = (
            struct.pack("<I", total_length)
            + struct.pack("<I", self._request_id)
            + struct.pack("<I", 0)
            + struct.pack("<I", 2013)  # OP_MSG
        )

        self._socket.sendall(header + sections)
        reply = self._read_response()
        # A healthy server can still refuse the command (a login it needs, a
        # name it will not accept). That answer is ok: 0, and it must fail
        # loudly: ignoring it lost every session without a word in the log.
        try:
            ok = float(reply.get("ok", 0) or 0) == 1.0
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise RuntimeError(f"MongoDB command failed: {reply.get('errmsg') or reply}")
        return reply

    def _read_response(self) -> dict:
        header_data = self._recv_exact(16)
        msg_len = struct.unpack("<I", header_data[:4])[0]
        remaining = msg_len - 16
        payload = self._recv_exact(remaining)
        # Skip flagBits(4) + sectionKind(1)
        bson_data = payload[5:]
        return self._decode_bson(bson_data)

    def _recv_exact(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self._socket.recv(n - len(data))
            if not chunk:
                raise RuntimeError("Connection closed while reading MongoDB data")
            data += chunk
        return data

    def _find_one(self, namespace: str, filter_doc: dict) -> dict | None:
        parts = namespace.split(".", 1)
        result = self._command({
            "find": parts[1],
            "filter": filter_doc,
            "limit": 1,
            "$db": parts[0],
        })
        docs = result.get("cursor", {}).get("firstBatch", [])
        return docs[0] if docs else None

    def _replace(self, namespace: str, filter_doc: dict, doc: dict, upsert: bool) -> int:
        """Replace one document; how many the server matched (or inserted)."""
        parts = namespace.split(".", 1)
        reply = self._command({
            "update": parts[1],
            "updates": [{"q": filter_doc, "u": doc, "upsert": upsert}],
            "$db": parts[0],
        })
        return int(reply.get("n") or 0)

    def _delete_one(self, namespace: str, filter_doc: dict):
        parts = namespace.split(".", 1)
        self._command({
            "delete": parts[1],
            "deletes": [{"q": filter_doc, "limit": 1}],
            "$db": parts[0],
        })

    def _delete_many(self, namespace: str, filter_doc: dict):
        parts = namespace.split(".", 1)
        self._command({
            "delete": parts[1],
            "deletes": [{"q": filter_doc, "limit": 0}],
            "$db": parts[0],
        })

    # ── Minimal BSON Encoder/Decoder ─────────────────────────────

    def _encode_bson(self, doc: dict) -> bytes:
        body = b""
        for key, value in doc.items():
            body += self._encode_bson_element(str(key), value)
        body += b"\x00"
        return struct.pack("<I", len(body) + 4) + body

    def _encode_bson_element(self, key: str, value) -> bytes:
        ckey = key.encode("utf-8") + b"\x00"

        if value is None:
            return b"\x0a" + ckey

        if isinstance(value, bool):
            return b"\x08" + ckey + (b"\x01" if value else b"\x00")

        if isinstance(value, int):
            if -2147483648 <= value <= 2147483647:
                return b"\x10" + ckey + struct.pack("<i", value)
            return b"\x12" + ckey + struct.pack("<q", value)

        if isinstance(value, float):
            return b"\x01" + ckey + struct.pack("<d", value)

        if isinstance(value, str):
            encoded = value.encode("utf-8")
            return b"\x02" + ckey + struct.pack("<I", len(encoded) + 1) + encoded + b"\x00"

        if isinstance(value, dict):
            encoded = self._encode_bson(value)
            return b"\x03" + ckey + encoded

        if isinstance(value, (list, tuple)):
            indexed = {str(i): v for i, v in enumerate(value)}
            encoded = self._encode_bson(indexed)
            return b"\x04" + ckey + encoded

        # Fallback: convert to string
        s = str(value).encode("utf-8")
        return b"\x02" + ckey + struct.pack("<I", len(s) + 1) + s + b"\x00"

    def _decode_bson(self, data: bytes) -> dict:
        pos = [0]
        return self._decode_bson_document(data, pos)

    def _decode_bson_document(self, data: bytes, pos: list) -> dict:
        doc_len = struct.unpack("<I", data[pos[0]:pos[0] + 4])[0]
        pos[0] += 4
        end = pos[0] + doc_len - 5

        doc = {}
        while pos[0] < end:
            bson_type = data[pos[0]]
            pos[0] += 1

            key_end = data.index(b"\x00", pos[0])
            key = data[pos[0]:key_end].decode("utf-8")
            pos[0] = key_end + 1

            doc[key] = self._decode_bson_value(data, pos, bson_type, end)

        pos[0] += 1  # skip terminator
        return doc

    def _decode_bson_value(self, data: bytes, pos: list, bson_type: int, end: int):
        # Every type a server reply can carry must CONSUME its bytes. A
        # replica-set member adds electionId (ObjectId), opTime / operationTime
        # / $clusterTime (Timestamp) and a BinData signature to every write
        # reply; returning None for those without advancing the cursor read the
        # value's bytes as the next key (UnicodeDecodeError on every write).
        if bson_type == 0x01:  # double
            val = struct.unpack("<d", data[pos[0]:pos[0] + 8])[0]
            pos[0] += 8
            return val

        if bson_type == 0x02:  # string
            length = struct.unpack("<I", data[pos[0]:pos[0] + 4])[0]
            pos[0] += 4
            val = data[pos[0]:pos[0] + length - 1].decode("utf-8")
            pos[0] += length
            return val

        if bson_type == 0x03:  # document
            return self._decode_bson_document(data, pos)

        if bson_type == 0x04:  # array
            doc = self._decode_bson_document(data, pos)
            return list(doc.values())

        if bson_type == 0x08:  # boolean
            val = data[pos[0]] != 0
            pos[0] += 1
            return val

        if bson_type == 0x0a:  # null
            return None

        if bson_type == 0x10:  # int32
            val = struct.unpack("<i", data[pos[0]:pos[0] + 4])[0]
            pos[0] += 4
            return val

        if bson_type == 0x12:  # int64
            val = struct.unpack("<q", data[pos[0]:pos[0] + 8])[0]
            pos[0] += 8
            return val

        if bson_type == 0x05:  # binary: int32 length + subtype byte + bytes
            length = struct.unpack("<I", data[pos[0]:pos[0] + 4])[0]
            pos[0] += 5
            val = data[pos[0]:pos[0] + length]
            pos[0] += length
            return val

        if bson_type == 0x07:  # ObjectId, as its 24-char hex string
            val = data[pos[0]:pos[0] + 12].hex()
            pos[0] += 12
            return val

        if bson_type == 0x09:  # UTC datetime, int64 milliseconds
            millis = struct.unpack("<q", data[pos[0]:pos[0] + 8])[0]
            pos[0] += 8
            return datetime.datetime.fromtimestamp(millis / 1000, datetime.timezone.utc)

        if bson_type == 0x11:  # Timestamp, uint64 (seconds << 32 | increment)
            val = struct.unpack("<Q", data[pos[0]:pos[0] + 8])[0]
            pos[0] += 8
            return val

        # An unknown type cannot be sized, so its bytes cannot be skipped. Stop
        # at the containing document's boundary rather than read them as keys.
        pos[0] = end
        return None
