# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Name rules and transactional writes for `tina4python generate`."""
import os
import shutil
from pathlib import Path

# ── Name rules + transactional writes ─────────────────────────────────
#
# A generate that fails part-way must leave NOTHING behind (a route half
# scaffolded with its test never arriving is worse than no route), so every
# write below goes through _mkdirs / _write_text / _copy_file, which record what
# this run created; _rollback_writes() undoes it.

_NESTED_NAME_GENERATORS = {"route"}      # the name IS a URL path
_SLUGGING_GENERATORS = {"queue", "websocket", "listener"}  # already flatten to a slug

_written: dict = {"files": [], "dirs": []}


def _nested_problem(what: str, name: str, body: str) -> str | None:
    """The reason a name containing '/' is unusable for ``what``, or None."""
    if what not in _NESTED_NAME_GENERATORS:
        return (f"nested names ('{name}') are not supported for 'generate {what}': use a flat name. "
                "Only 'generate route' takes a nested name (reports/sales -> /api/reports/sales)")
    if any(seg in ("", ".", "..") for seg in body.split("/")):
        return f"'{name}' has an empty, '.' or '..' segment"
    return None


def _name_problem(what: str, name: str):
    """Why ``name`` can't be used for ``generate <what>``, or None. Checked
    BEFORE anything is written. A model/middleware/service/... name becomes a
    class or function identifier, so a nested name has no valid spelling there;
    a route name is a URL path and nests."""
    if not name or what in _SLUGGING_GENERATORS:
        return None
    body = name[1:] if what in _NESTED_NAME_GENERATORS and name.startswith("/") else name
    if "\\" in body or ":" in body:
        return f"'{name}' has a backslash or colon; use '/' to nest (route only)"
    return _nested_problem(what, name, body) if "/" in body else None


def _begin_writes() -> None:
    _written["files"] = []
    _written["dirs"] = []


def _rollback_writes() -> None:
    """Undo this run's writes: files first, then the folders it created (deepest first)."""
    for f in reversed(_written["files"]):
        try:
            Path(f).unlink()
        except OSError:
            pass
    for d in sorted(_written["dirs"], key=lambda x: len(str(x)), reverse=True):
        try:
            Path(d).rmdir()
        except OSError:
            pass  # not empty / already gone: leave it
    _begin_writes()


def _missing_dirs(d: Path) -> list:
    """Every missing folder from ``d`` up to the first one that exists, deepest first."""
    missing = []
    d = Path(os.path.abspath(d))
    while not d.exists():
        missing.append(d)
        if d.parent == d:
            break
        d = d.parent
    return missing


def _assert_writable(path, root=None) -> None:
    """Refuse a target that cannot be written, before writing: a path that leaves
    the project, or one whose nearest existing ancestor is a file."""
    root = Path(os.path.abspath(root or os.getcwd()))
    target = Path(os.path.abspath(path))
    try:
        target.relative_to(root)
    except ValueError:
        raise OSError(f"refusing to write outside the project: {path}")
    missing = _missing_dirs(target.parent)
    anchor = missing[-1].parent if missing else target.parent
    if anchor.exists() and not anchor.is_dir():
        raise OSError(f"cannot create {path}: {anchor} is a file, not a folder")


def _mkdirs(d) -> None:
    d = Path(d)
    missing = _missing_dirs(d)
    if missing:
        _assert_writable(d / "x")
        d.mkdir(parents=True, exist_ok=True)
        _written["dirs"].extend(missing)


def _write_text(path, content: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    _assert_writable(path)
    _mkdirs(path.parent)  # a nested name's parent folders
    existed = path.exists()
    path.write_text(content, encoding=encoding)
    if not existed:
        _written["files"].append(os.path.abspath(path))


def _copy_file(src, dest) -> None:
    dest = Path(dest)
    _assert_writable(dest)
    _mkdirs(dest.parent)
    shutil.copyfile(src, dest)
    _written["files"].append(os.path.abspath(dest))


def _flat(route_path: str) -> str:
    """A nested route name as one identifier / file stem: reports/sales -> reports_sales."""
    return route_path.replace("/", "_")
