# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MCP file_write imports a freshly written src/ module in the project's venv.

The check surfaces a broken import (a hallucinated framework API) in the
file_write response, so the agent sees it on its next turn. Two defects:

1. It looked only for ``.venv/bin/python3``. A Windows venv keeps its
   interpreter at ``.venv/Scripts/python.exe``, so on Windows the check never
   ran and a broken module was reported as written cleanly.
2. It ran ``python -c "import <module>"`` with the module name, derived from the
   written path, interpolated into the code. The name now travels as an
   argument to ``importlib.import_module``.

No mocks: a real venv (``python -m venv``, as a project has), the real MCP
server and its real file_write tool. Mutation proof: look only in ``bin/python3``
again and, on Windows, the broken-import case goes red; interpolate the name
into ``-c`` again and the crafted-name case writes its marker file.
"""

import json
import os
import subprocess
import sys

import pytest


@pytest.fixture(scope="module")
def project_with_venv(tmp_path_factory):
    root = tmp_path_factory.mktemp("mcp_venv_project")
    base = getattr(sys, "_base_executable", sys.executable)
    subprocess.run([base, "-m", "venv", "--without-pip", str(root / ".venv")], check=True, timeout=180)
    (root / "src" / "routes").mkdir(parents=True)
    return root


def _file_write(project, path, content):
    from tina4_python.mcp import McpServer
    from tina4_python.mcp.tools import register_dev_tools

    old_cwd = os.getcwd()
    os.chdir(project)
    try:
        server = McpServer(f"/test-import-check-{abs(hash(path))}", name="Import check")
        register_dev_tools(server)
        resp = json.loads(server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "file_write", "arguments": {"path": path, "content": content}},
        }))
    finally:
        os.chdir(old_cwd)
    assert "error" not in resp, resp
    text = resp["result"]["content"][0]["text"]
    return json.loads(text)


def test_a_broken_import_is_reported_in_the_write_result(project_with_venv):
    result = _file_write(project_with_venv, "src/routes/broken_probe.py",
                         "import tina4_definitely_not_a_module\n")
    assert result.get("written") == "src/routes/broken_probe.py", result
    assert "tina4_definitely_not_a_module" in result.get("import_error", ""), (
        f"the post-write import check did not run in the project's venv: {result}")


def test_a_clean_module_reports_no_import_error(project_with_venv):
    result = _file_write(project_with_venv, "src/routes/clean_probe.py", "VALUE = 1\n")
    assert result.get("written") == "src/routes/clean_probe.py", result
    assert "import_error" not in result, result


def test_the_module_name_is_never_run_as_code(project_with_venv):
    """Defence in depth below file_write's own path check.

    file_write refuses such a name before writing (only [A-Za-z0-9._-] per
    segment), so this drives the import check itself with a name that would
    append a second statement if it were pasted into `python -c "import ..."`.
    """
    from tina4_python.mcp.tools import _verify_python_import

    routes = project_with_venv / "src" / "routes"
    (routes / "named.py").write_text("VALUE = 1\n", encoding="utf-8")
    crafted = "named;open('marker_from_name','w').py"
    (routes / crafted).write_text("VALUE = 2\n", encoding="utf-8")

    _verify_python_import(project_with_venv, f"src/routes/{crafted}")

    assert not (project_with_venv / "marker_from_name").exists(), (
        "the module name was executed as Python by the import check")
