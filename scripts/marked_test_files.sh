#!/usr/bin/env bash
# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Print the test files holding at least one case that matches a marker
# expression:   bash scripts/marked_test_files.sh "firebird"
#
# A CI job that runs ONE marker on a runner without the other services cannot
# collect all of tests/: a module that skips at import for a missing service
# reports a skip (or, under TINA4_REQUIRE_SERVICES, a collection error) even
# though none of its cases are selected. So the job collects once to find the
# files that hold its cases, then runs only those. Fails when nothing matches,
# so a marker that silently vanished cannot pass as an empty, green run.
set -u
expr="$1"
files=$( (uv run pytest tests/ -m "$expr" --collect-only -q -p no:cacheprovider 2>/dev/null || true) \
  | grep '::' | cut -d: -f1 | sort -u | tr '\n' ' ')
if [ -z "${files// /}" ]; then
  echo "::error::no test case matches the marker expression '$expr'" >&2
  exit 1
fi
echo "$files"
