#!/usr/bin/env python3
# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Fail a CI leg whose pytest run skipped anything, or ran nothing.

pytest's exit code cannot tell "all passed" from "all skipped" or "collected 0",
and a skip is a test nobody ran that still reports green. Every CI leg tees its
pytest output to a file and hands it here:

    python scripts/assert_no_skips.py LABEL LOG [--min-passed N]

The leg fails when the log has no pytest summary line, when the summary counts
any failed, errored, skipped, xfailed or xpassed test, or when fewer than N tests
passed (default 1). A case that cannot run in a job is deselected there with a marker
(see the markers in pyproject.toml) and selected by the job that provides what
it needs; it never skips.
"""
import argparse
import re
import sys

SUMMARY = re.compile(r"^=+ (?P<body>.*\bin [0-9.]+s\b.*?) =+$")
COUNT = re.compile(r"(\d+) (passed|failed|skipped|deselected|xfailed|xpassed|errors?|warnings?)")


def summary(text):
    """The counts on the LAST pytest summary line in the log, or None."""
    found = None
    for line in text.splitlines():
        # GitHub's log viewer prefixes nothing here, but a tee'd line may carry
        # ANSI colour codes; strip them before matching.
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        match = SUMMARY.match(line)
        if match:
            found = {kind.rstrip("s") if kind.startswith("error") else kind: int(n)
                     for n, kind in COUNT.findall(match.group("body"))}
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("label")
    parser.add_argument("log")
    parser.add_argument("--min-passed", type=int, default=1)
    args = parser.parse_args(argv)
    with open(args.log, encoding="utf-8", errors="replace") as fh:
        counts = summary(fh.read())
    if counts is None:
        print(f"::error::{args.label}: no pytest summary line in {args.log} - the leg proved nothing")
        return 1
    # failed / error too: a collection error ends the run with exit code 1, but a
    # step that tees the output must not depend on pipefail to notice it.
    problems = [f"{counts[kind]} {kind}" for kind in ("failed", "error", "skipped", "xfailed", "xpassed")
                if counts.get(kind)]
    passed = counts.get("passed", 0)
    if passed < args.min_passed:
        problems.append(f"only {passed} passed (expected at least {args.min_passed})")
    if problems:
        print(f"::error::{args.label}: " + ", ".join(problems)
              + ". Provision what the case needs, or deselect it here with a marker and run it in the job that has it.")
        return 1
    print(f"{args.label}: {passed} passed, 0 skipped, {counts.get('deselected', 0)} deselected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
