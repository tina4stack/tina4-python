# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Every Dockerfile `tina4python init` writes must use the base image's pinned
bases (python:3.13-alpine3.23 builder, alpine:3.23 runtime).

The templates used to float: `python:3.13-alpine` (whatever Alpine is current)
as builder and `alpine:3.21` as runtime, and the runtime stage copies the
builder's CPython and libpython, so the two stages could disagree on musl.
Real `init`, real files; no mocks.
"""
import re
from pathlib import Path

from tina4_python.cli import _init

ALLOWED = {"python:3.13-alpine3.23", "alpine:3.23"}


def _scaffold(tmp_path):
    target = tmp_path / "app"
    _init([str(target)])
    return target


def _froms(path: Path):
    return re.findall(r"^FROM\s+(\S+)", path.read_text(encoding="utf-8"), re.M)


def test_every_scaffolded_dockerfile_uses_the_pinned_bases(tmp_path):
    target = _scaffold(tmp_path)
    files = [target / "Dockerfile"] + sorted((target / "docker").glob("*/Dockerfile"))
    assert len(files) == 5, files  # root + python, uv, poetry, distroless
    for f in files:
        froms = _froms(f)
        assert froms, f"{f} has no FROM"
        for image in froms:
            assert image in ALLOWED, f"{f.relative_to(target)} uses {image}, not one of {sorted(ALLOWED)}"
