# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""GET /__dev/api/metrics/file hands the requested path to `tina4` verbatim.

The endpoint runs `tina4 metrics --path <path>`, and the path comes from the
request. On Windows the `tina4` client can be a batch file (a `tina4.cmd` shim),
and cmd.exe re-parses a batch file's command line: spawned as a plain argv list,
a file name holding a cmd.exe metacharacter ended the argument and the rest ran
as a second command. The spawn now goes through core/batch_spawn (every argument
escaped for cmd.exe), as the delegated client commands and deps/install do.

The client here is a genuine program named `tina4` on PATH (a batch file on
Windows, a shell script elsewhere) that records the argv it received; the
endpoint does its real PATH lookup and real spawn. Mutation proof: spawn with a
plain `subprocess.run([binary, ...])` again and, on Windows, the marker file
appears and the recorded path is cut short.
"""

import os
import sys
from urllib.parse import quote

import pytest

from test_dev_admin_conformance import _dispatch


def _install_recording_tina4(bindir, record):
    """A real `tina4` on PATH that records its arguments and prints no JSON."""
    bindir.mkdir()
    if sys.platform == "win32":
        recorder = bindir / "record_tina4.py"
        recorder.write_text(
            "import sys\n"
            f"with open({str(record)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.writelines(arg + '\\n' for arg in sys.argv[1:])\n",
            encoding="utf-8",
        )
        (bindir / "tina4.cmd").write_text(f'@"{sys.executable}" "{recorder}" %*\r\n', encoding="utf-8")
    else:
        script = bindir / "tina4"
        script.write_text(f'#!/bin/sh\nfor arg in "$@"; do printf "%s\\n" "$arg" >> "{record}"; done\n')
        script.chmod(0o755)


@pytest.fixture
def project_with_tina4(tmp_path, monkeypatch):
    (tmp_path / "src" / "routes").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TINA4_DEBUG", "true")
    record = tmp_path / "tina4_argv.txt"
    bindir = tmp_path / "bin"
    _install_recording_tina4(bindir, record)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    return tmp_path, record


def test_a_hostile_file_name_reaches_tina4_verbatim_and_runs_nothing(project_with_tina4):
    project, record = project_with_tina4
    # A legal Windows file name with no space (CPython quotes an argument only
    # when it holds a space or tab, so a bare `&` is what cmd.exe acts on). In
    # cmd.exe `;` separates a command from its argument, so the tail would run
    # `md pwned_by_path.py` in the project directory.
    name = "page&md;pwned_by_path.py"
    target = project / "src" / "routes" / name
    target.write_text("x = 1\n", encoding="utf-8")

    status, body, _ = _dispatch("GET", "/__dev/api/metrics/file?path=" + quote(f"src/routes/{name}", safe="/"))

    # The recording client prints no JSON, so the endpoint reports the engine as
    # unusable (503); what matters is what reached it and what else ran.
    assert status == 503, body
    recorded = record.read_text(encoding="utf-8").splitlines()
    assert recorded[:3] == ["metrics", "--path", os.path.realpath(target)], recorded
    assert not (project / "pwned_by_path.py").exists(), "the requested file name ran a second command"
