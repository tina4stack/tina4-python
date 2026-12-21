# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Block output is text, never template code (fixtures/frond_block_output_contract.json,
the same file in all four frameworks). Real engine, real template files."""

import json
from pathlib import Path

import pytest

from tina4_python.frond import Frond

CONTRACT = json.loads((Path(__file__).parent / "fixtures" / "frond_block_output_contract.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda case: case["name"])
def test_block_output_is_text_never_template_code(case, tmp_path):
    for name, source in case["templates"].items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    engine = Frond(template_dir=str(tmp_path))
    for attempt in ("first", "cached"):
        output = engine.render(case["render"], case["data"])
        if "expected" in case:
            assert output == case["expected"], attempt
        else:
            assert case["contains"] in output, f"{attempt}: {output}"
    if "refresh" in case:
        refresh = case["refresh"]
        assert Frond.render_live(refresh["fragment"], refresh["data"]) == refresh["expected"]
