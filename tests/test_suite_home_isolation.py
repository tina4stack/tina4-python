# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The suite never writes into the real user home.

tina4_python.ai.install_skills() writes the skills into the project AND into
Path.home()/.claude/skills. A full run on a developer's Windows machine
(2026-12-04) rewrote that developer's real ~/.claude/skills: the only guard was a
per-test HOME override, and Path.home() on Windows reads USERPROFILE, not HOME.

tests/conftest.py now gives the whole session, and every child, a throwaway
home. These tests pin that: the in-process home, a child process's home, and the
exact directory install_skills() writes to by default all resolve inside the
session home and never to the real one.

Mutation proof (measured on Windows): point SESSION_HOME at the real home, or
drop the USERPROFILE line (the original bug: HOME alone), and all three go red.
Dropping the HOME line turns them red on POSIX, where Path.home() reads HOME.
"""

import subprocess
import sys
from pathlib import Path

from conftest import REAL_USER_HOME, SESSION_HOME


def _session_home() -> Path:
    """The throwaway home conftest created; never the real one."""
    assert SESSION_HOME.resolve() != Path(REAL_USER_HOME).resolve()
    return SESSION_HOME


def test_the_session_home_is_not_the_real_home():
    home = Path.home()
    assert home == _session_home()
    assert home.resolve() != Path(REAL_USER_HOME).resolve()
    assert home.name.startswith("tina4-test-home-"), f"Path.home() is {home}, not the session home"


def test_a_child_process_resolves_the_session_home():
    out = subprocess.run(
        [sys.executable, "-c", "from pathlib import Path; print(Path.home())"],
        capture_output=True, text=True, timeout=60, check=True,
    ).stdout.strip()
    assert Path(out).resolve() == _session_home().resolve()
    assert Path(out).resolve() != Path(REAL_USER_HOME).resolve()


def test_install_skills_writes_its_global_copy_into_the_session_home(tmp_path, monkeypatch):
    """A real install_skills() call with its default targets (project + global).

    The ref does not exist, so every fetch is a 404 and no file is written, but
    install_skills() creates each skill's directory in BOTH targets before it
    fetches: the global one is observable without overwriting anything.
    """
    from tina4_python.ai import _SKILLS, install_skills

    monkeypatch.setenv("TINA4_SKILLS_REF", "tina4-test-home-isolation-no-such-ref")
    installed = install_skills(root=str(tmp_path / "proj"))

    assert installed == []
    global_skills = _session_home() / ".claude" / "skills"
    for skill in _SKILLS:
        assert (tmp_path / "proj" / ".claude" / "skills" / skill / "references").is_dir()
        assert (global_skills / skill / "references").is_dir(), (
            f"the global install of {skill} did not land in the session home {global_skills}")
