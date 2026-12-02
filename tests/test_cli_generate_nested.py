# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`generate <what> reports/sales` (parity with tina4-nodejs#232).

Before: parent folders were never created, so a nested name died with
FileNotFoundError, a route could be left half-scaffolded, and `generate crud`
exited 1 without saying why.

Contract (identical in all four frameworks):
  - ``generate route`` takes a nested name (it is a URL path): the folders it
    needs are created and the co-emitted test is written (flattened name).
  - every other generator whose name becomes an identifier refuses a nested
    name BEFORE writing anything, with a clear message and a non-zero exit.
  - an empty, ``.`` or ``..`` segment, a backslash or a colon is refused.
  - a generate that fails part-way rolls back: the tree is exactly as before.
  - ``--dry-run`` reports a target that cannot be written instead of promising it.

Real CLI subprocesses against real temp projects; the emitted nested route
tests are run with real pytest. No mocks.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import child_pythonpath
from test_cli_generate_coemits import _cli_prefix, _run_generated_test


def _cli(project: Path, *args: str):
    env = {**os.environ, "PYTHONPATH": child_pythonpath(project), "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([*_cli_prefix(), *args], cwd=str(project), env=env,
                       capture_output=True, text=True, encoding="utf-8")
    return r.returncode, r.stdout + r.stderr, r.stdout


def _tree(project: Path) -> list[str]:
    return sorted(p.relative_to(project).as_posix() for p in project.rglob("*"))


def test_nested_route_is_written_and_its_test_passes(tmp_path):
    code, out, _ = _cli(tmp_path, "generate", "route", "reports/sales")
    assert code == 0, out
    assert (tmp_path / "src/routes/reports/sales.py").is_file()
    assert (tmp_path / "tests/test_reports_sales.py").is_file()
    src = (tmp_path / "src/routes/reports/sales.py").read_text(encoding="utf-8")
    assert '@get("/api/reports/sales")' in src          # the URL keeps its slash
    assert "def list_reports_sales(" in src             # the identifier does not
    _run_generated_test(tmp_path, "tests/test_reports_sales.py")


def test_nested_route_bound_to_a_model_passes_its_gate_test(tmp_path):
    assert _cli(tmp_path, "generate", "model", "Sale")[0] == 0
    code, out, _ = _cli(tmp_path, "generate", "route", "reports/sales", "--model", "Sale")
    assert code == 0, out
    src = (tmp_path / "src/routes/reports/sales.py").read_text(encoding="utf-8")
    assert "from src.orm.Sale import Sale" in src
    _run_generated_test(tmp_path, "tests/test_reports_sales.py")


def test_flat_route_is_unchanged(tmp_path):
    code, out, _ = _cli(tmp_path, "generate", "route", "sales")
    assert code == 0, out
    assert (tmp_path / "src/routes/sales.py").is_file()
    assert (tmp_path / "tests/test_sales.py").is_file()


REFUSED = [
    ("model", "reports/Sale"), ("crud", "reports/Sale"), ("migration", "reports/add_sale"),
    ("middleware", "reports/Sale"), ("test", "reports/sales"), ("form", "reports/Sale"),
    ("view", "reports/Sale"), ("service", "reports/Sale"), ("validator", "reports/Sale"),
    ("seeder", "reports/Sale"), ("page", "reports/about"),
]


@pytest.mark.parametrize("what,name", REFUSED, ids=[w for w, _ in REFUSED])
def test_identifier_generators_refuse_a_nested_name_and_write_nothing(tmp_path, what, name):
    before = _tree(tmp_path)
    code, out, _ = _cli(tmp_path, "generate", what, name)
    assert code != 0, out
    assert "nested names" in out and "not supported" in out and "Nothing was written" in out, out
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("bad", ["../escape", "a/../b", "a//b", "a/", "a\\b", "C:/x"])
def test_unsafe_route_names_are_refused(tmp_path, bad):
    before = _tree(tmp_path)
    code, out, _ = _cli(tmp_path, "generate", "route", bad)
    assert code != 0, out
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("what,name,rel", [
    ("queue", "reports/sale", "src/services/reports_sale_consumer.py"),
    ("websocket", "reports/sales", "src/routes/ws_reports_sales.py"),
    ("listener", "reports/sale", "src/listeners/reports_sale.py"),
])
def test_slugging_generators_still_take_a_nested_name(tmp_path, what, name, rel):
    code, out, _ = _cli(tmp_path, "generate", what, name)
    assert code == 0, out
    assert (tmp_path / rel).is_file()


def test_a_failure_part_way_leaves_nothing_behind(tmp_path):
    (tmp_path / "tests").write_text("a file where the tests folder should go")
    before = _tree(tmp_path)
    code, out, _ = _cli(tmp_path, "generate", "route", "reports/sales")
    assert code != 0, out
    assert "Nothing was written" in out, out
    assert _tree(tmp_path) == before          # no src/, no route file, no folders
    assert not (tmp_path / "src").exists()


def test_dry_run_reports_an_unwritable_target(tmp_path):
    (tmp_path / "tests").write_text("a file where the tests folder should go")
    before = _tree(tmp_path)
    code, out, _ = _cli(tmp_path, "generate", "route", "reports/sales", "--dry-run", "--json")
    assert code != 0, out
    assert _tree(tmp_path) == before


def test_dry_run_of_a_good_nested_route_lists_the_test_and_writes_nothing(tmp_path):
    before = _tree(tmp_path)
    code, out, stdout = _cli(tmp_path, "generate", "route", "reports/sales", "--dry-run", "--json")
    assert code == 0, out
    env = json.loads(stdout)
    assert "tests/test_reports_sales.py" in env["resolution"]["test_paths"]
    assert env["resolution"]["file_path"] == "src/routes/reports/sales.py"
    assert _tree(tmp_path) == before


def test_entry_point_has_no_symlink_blind_spot(tmp_path):
    """The console script calls tina4_python.cli:main unconditionally (no
    `__name__ == "__main__"` guard), so reaching it through a link to the
    package cannot silently do nothing (the npm-bin failure, tina4-nodejs#226).
    Proven with a real link: a directory junction on Windows (no privilege
    needed, resolves like a symlink), a symlink elsewhere."""
    pkg = Path(sys.modules["tina4_python"].__file__).resolve().parent
    link_root = tmp_path / "linkroot"
    link_root.mkdir()
    link = link_root / "tina4_python"
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(pkg)],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        link.symlink_to(pkg, target_is_directory=True)
    env = {**os.environ, "PYTHONPATH": str(link_root), "PYTHONIOENCODING": "utf-8"}
    try:
        r = subprocess.run([sys.executable, "-c", "import sys;from tina4_python.cli import main;sys.argv=['tina4python','help'];main()"],
                           cwd=str(tmp_path), env=env, capture_output=True, text=True, encoding="utf-8")
    finally:
        os.rmdir(link) if os.name == "nt" else link.unlink()  # drop the link, never the package
    assert r.returncode == 0, r.stderr
    assert "generate" in r.stdout


def test_name_rules_unit():
    """The pure name rules in tina4_python/cli/_writes.py."""
    from tina4_python.cli._writes import _name_problem
    assert _name_problem("route", "reports/sales") is None
    assert _name_problem("route", "/reports/sales") is None
    assert _name_problem("route", "sales") is None
    assert _name_problem("queue", "reports/sale") is None
    assert "not supported" in _name_problem("model", "reports/Sale")
    assert "empty" in _name_problem("route", "a//b")
    assert "backslash" in _name_problem("route", "a\\b")
