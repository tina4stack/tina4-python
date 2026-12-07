# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tests for tina4_python.ai — AI tool installer (menu-based)
import pytest
from pathlib import Path
from tina4_python.ai import (
    AI_TOOLS,
    is_installed,
    install_selected,
    install_context,
    generate_context,
)


class TestAITools:
    def test_tools_is_list(self):
        assert isinstance(AI_TOOLS, list)
        assert len(AI_TOOLS) > 0

    def test_tools_count_matches_known_set(self):
        # 3.11.13 added Google Antigravity → 8 tools.
        # 3.13.10 removed it again: Antigravity v1.20.3+ reads AGENTS.md
        # (the cross-tool standard already covered by the Codex entry).
        # See tina4-book release notes for v3.13.10.
        assert len(AI_TOOLS) == 7

    def test_tools_have_required_keys(self):
        for tool in AI_TOOLS:
            assert "name" in tool
            assert "description" in tool
            assert "context_file" in tool

    def test_tools_include_expected_names(self):
        names = [t["name"] for t in AI_TOOLS]
        assert "claude-code" in names
        assert "cursor" in names
        assert "copilot" in names
        assert "windsurf" in names
        assert "aider" in names
        assert "cline" in names
        assert "codex" in names

    def test_antigravity_is_handled_via_codex_entry(self):
        """v3.13.10: Antigravity is intentionally NOT a separate entry —
        it reads AGENTS.md (the Codex / cross-tool standard), and that
        file is already written by the codex entry. Don't reintroduce a
        dedicated antigravity entry without checking the docs."""
        names = [t["name"] for t in AI_TOOLS]
        assert "antigravity" not in names
        codex = next(t for t in AI_TOOLS if t["name"] == "codex")
        assert codex["context_file"] == "AGENTS.md", (
            "Codex must keep writing AGENTS.md — Antigravity depends on it."
        )


class TestIsInstalled:
    def test_false_when_context_file_absent(self, tmp_path):
        tool = {"name": "cursor", "context_file": ".cursorules"}
        assert not is_installed(str(tmp_path), tool)

    def test_true_when_context_file_present(self, tmp_path):
        tool = {"name": "claude-code", "context_file": "CLAUDE.md"}
        (tmp_path / "CLAUDE.md").write_text("context")
        assert is_installed(str(tmp_path), tool)

    def test_handles_nested_path(self, tmp_path):
        tool = {"name": "copilot", "context_file": ".github/copilot-instructions.md"}
        (tmp_path / ".github").mkdir()
        (tmp_path / ".github" / "copilot-instructions.md").write_text("ctx")
        assert is_installed(str(tmp_path), tool)

    def test_false_for_copilot_without_file(self, tmp_path):
        tool = {"name": "copilot", "context_file": ".github/copilot-instructions.md"}
        (tmp_path / ".github").mkdir()  # dir exists but not the file
        assert not is_installed(str(tmp_path), tool)


class TestInstallSelected:
    def test_install_single_tool_by_number(self, tmp_path):
        created = install_selected(str(tmp_path), "2")  # cursor
        assert any(".cursorules" in f for f in created)
        assert (tmp_path / ".cursorules").exists()

    def test_install_multiple_tools(self, tmp_path):
        created = install_selected(str(tmp_path), "1,2")
        assert (tmp_path / "CLAUDE.md").exists()
        assert (tmp_path / ".cursorules").exists()

    def test_install_context_selection(self, tmp_path, monkeypatch, capsys):
        # "all" also selects the tina4-ai tools, which runs `pip install --upgrade
        # tina4-ai` with the first pip on PATH: from a developer's machine the
        # suite installed a PyPI package into the system Python (measured on
        # Windows: C:/Program Files/Python314). A PATH with no pip on it keeps the
        # test inside its sandbox and drives the installer's no-pip branch.
        monkeypatch.setenv("PATH", str(tmp_path / "no-pip-on-path"))
        install_selected(str(tmp_path), "all")
        assert "Python/pip not available" in capsys.readouterr().out
        assert (tmp_path / "CLAUDE.md").exists()
        assert (tmp_path / ".cursorules").exists()
        assert (tmp_path / ".windsurfrules").exists()
        assert (tmp_path / "CONVENTIONS.md").exists()
        assert (tmp_path / ".clinerules").exists()
        assert (tmp_path / "AGENTS.md").exists()

    def test_always_overwrites(self, tmp_path):
        (tmp_path / "CLAUDE.md").write_text("old content")
        install_selected(str(tmp_path), "1")
        content = (tmp_path / "CLAUDE.md").read_text()
        assert content != "old content"

    def test_creates_parent_directories(self, tmp_path):
        install_selected(str(tmp_path), "3")  # copilot
        assert (tmp_path / ".github" / "copilot-instructions.md").exists()

    def test_returns_list(self, tmp_path):
        result = install_selected(str(tmp_path), "4")  # windsurf
        assert isinstance(result, list)
        assert len(result) > 0

    def test_ignores_invalid_numbers(self, tmp_path):
        result = install_selected(str(tmp_path), "99")
        assert isinstance(result, list)

    def test_handles_empty_selection(self, tmp_path):
        result = install_selected(str(tmp_path), "")
        assert isinstance(result, list)


class TestInstallAll:
    def test_installs_all_context_files(self, tmp_path):
        install_context(str(tmp_path))
        assert (tmp_path / "CLAUDE.md").exists()
        assert (tmp_path / ".cursorules").exists()
        assert (tmp_path / ".windsurfrules").exists()
        assert (tmp_path / "CONVENTIONS.md").exists()
        assert (tmp_path / ".clinerules").exists()
        assert (tmp_path / "AGENTS.md").exists()
        assert (tmp_path / ".github" / "copilot-instructions.md").exists()

    def test_returns_list(self, tmp_path):
        result = install_context(str(tmp_path))
        assert isinstance(result, list)
        assert len(result) >= len(AI_TOOLS)

    def test_creates_subdirectories(self, tmp_path):
        install_context(str(tmp_path))
        assert (tmp_path / ".claude").exists()
        assert (tmp_path / ".github").exists()


class TestGenerateContext:
    def test_returns_string(self):
        ctx = generate_context()
        assert isinstance(ctx, str)
        assert len(ctx) > 0

    def test_contains_framework_info(self):
        ctx = generate_context()
        assert "Tina4" in ctx
        # Presence check (not URL-host validation): the context references the docs site.
        assert ctx.count("tina4.com") >= 1

    def test_contains_skills_table(self):
        ctx = generate_context()
        assert "Skill" in ctx

    def test_contains_feature_info(self):
        ctx = generate_context()
        assert "GraphQL" in ctx or "WebSocket" in ctx or "ORM" in ctx

    @pytest.mark.parametrize("tool", [t["name"] for t in AI_TOOLS])
    def test_route_example_passes_a_dict(self, tool):
        """The route example's response(...) argument must be a dict literal.

        A doubled brace ({{...}}) left in a plain string survives the f-string it is
        inserted into, and becomes a set holding a dict: TypeError when the copied
        route runs.
        """
        import ast
        import re

        ctx = generate_context(tool)
        calls = re.findall(r"^[ \t]+return response\((.*)\)[ \t]*$", ctx, re.M)
        assert calls, f"{tool}: no route example found"
        for call in calls:
            arg = ast.parse(call, mode="eval").body
            first = arg.elts[0] if isinstance(arg, ast.Tuple) else arg
            assert not isinstance(first, ast.Set), f"{tool}: response({call}) passes a set"


class TestGeneratedContextMatchesCode:
    """The context files `tina4 ai` writes into a user's project must state what
    the code does. Real files are generated into a temp project and read back."""

    _ROUTE_TOOLS = [t["name"] for t in AI_TOOLS if t["name"] != "claude-code"]

    def test_codex_agents_md_names_the_real_default_port(self, tmp_path, monkeypatch):
        import re
        from tina4_python.core.server import resolve_config

        monkeypatch.delenv("TINA4_PORT", raising=False)
        monkeypatch.delenv("PORT", raising=False)
        default_port = resolve_config()[1]

        install_context(str(tmp_path), tools=["codex"])
        text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")

        match = re.search(r"tina4python serve\s+# Dev server on port (\d+)", text)
        assert match, "AGENTS.md no longer documents `tina4python serve`"
        assert int(match.group(1)) == default_port
        # 7145 is the PHP port; Python must never advertise it.
        assert "port 7145" not in text

    @pytest.mark.parametrize("tool", _ROUTE_TOOLS)
    def test_route_example_puts_noauth_above_the_route(self, tool, tmp_path):
        """Every generated file states the order @noauth/@secured outermost,
        @get/@post innermost; its route example must follow that order."""
        install_context(str(tmp_path), tools=[tool])
        context_file = next(t["context_file"] for t in AI_TOOLS if t["name"] == tool)
        lines = (tmp_path / context_file).read_text(encoding="utf-8").splitlines()

        post_at = lines.index('@post("/api/users")')
        assert lines[post_at - 1] == "@noauth()", (
            f"{tool}: @noauth() must sit directly above @post, got {lines[post_at - 1]!r}"
        )
        assert "@noauth()" not in lines[post_at + 1:post_at + 2]
