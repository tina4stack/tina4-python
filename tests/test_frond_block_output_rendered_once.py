# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Block output in an ``{% extends %}`` template is rendered exactly once.

``_render_with_blocks`` used to splice each block's RENDERED output back into
the parent template's source and then tokenize and render the whole string a
second time (nested blocks a third time). Any context value printed inside a
``{% block %}`` was therefore evaluated as template code: a display name of
``{{7*7}}`` came out as ``49``, and the same path reached Python objects in the
context (server-side template injection). HTML autoescape does not touch
braces, so it never stopped it.

Every case here renders the same value through an inheritance shape and checks
it comes out literally, exactly as it does from a template with no extends.
Real engine, real template files, no mocks.
"""

from pathlib import Path

import pytest

from tina4_python.frond import Frond

PAYLOAD = "{{7*7}}"


@pytest.fixture
def engine(tmp_path):
    Frond.clear_registry()
    (tmp_path / "base.twig").write_text("<p>{% block content %}{% endblock %}</p>")
    (tmp_path / "base_default.twig").write_text(
        "<p>{% block content %}D{{ name }}{% endblock %}</p>"
    )
    (tmp_path / "base_nested.twig").write_text(
        "<b>{% block outer %}[{% block inner %}{% endblock %}]{% endblock %}</b>"
    )
    (tmp_path / "mid.twig").write_text(
        '{% extends "base.twig" %}{% block content %}M{% block sub %}{% endblock %}{% endblock %}'
    )
    (tmp_path / "inc.twig").write_text("I{{ name }}")
    return Frond(template_dir=str(tmp_path))


def _child(engine, body, parent="base.twig"):
    Path(engine.template_dir, "child.twig").write_text('{% extends "' + parent + '" %}' + body)
    return engine.render("child.twig", {"name": PAYLOAD, "inner_ref": "{{ name }}",
                                        "secret": "LEAKED"})


def test_plain_template_prints_value_literally(engine):
    """The baseline every inheritance case must match."""
    assert engine.render_string("Hi {{ name }}", {"name": PAYLOAD}) == "Hi {{7*7}}"


@pytest.mark.parametrize("body, expected", [
    ("{% block content %}Hi {{ name }}{% endblock %}", "<p>Hi {{7*7}}</p>"),
    ("{% block content %}{{ name|raw }}{% endblock %}", "<p>{{7*7}}</p>"),
    ("{% block content %}{% autoescape false %}{{ name }}{% endautoescape %}{% endblock %}",
     "<p>{{7*7}}</p>"),
    ("{% block content %}{% set v = name %}{{ v }}{% endblock %}", "<p>{{7*7}}</p>"),
    ("{% block content %}{% for x in [name] %}{% if x %}{{ x }}{% endif %}{% endfor %}{% endblock %}",
     "<p>{{7*7}}</p>"),
    ('{% block content %}{% include "inc.twig" %}{% endblock %}', "<p>I{{7*7}}</p>"),
])
def test_block_output_is_not_evaluated_again(engine, body, expected):
    assert _child(engine, body) == expected


def test_raw_block_inside_a_block_stays_raw(engine):
    out = _child(engine, "{% block content %}{% raw %}{{ secret }}{% endraw %}{% endblock %}")
    assert out == "<p>{{ secret }}</p>"


@pytest.mark.parametrize("fn", ["parent", "super"])
def test_parent_and_super_output_rendered_once(engine, fn):
    out = _child(engine, "{% block content %}C{{ " + fn + "() }}{% endblock %}",
                 parent="base_default.twig")
    assert out == "<p>CD{{7*7}}</p>"


def test_parent_default_block_rendered_once(engine):
    assert _child(engine, "", parent="base_default.twig") == "<p>D{{7*7}}</p>"


def test_nested_inner_block_rendered_once_not_three_times(engine):
    # inner_ref is "{{ name }}": a second render turns it into {{7*7}}, a third
    # into 49. Rendered once it stays "{{ name }}".
    out = _child(engine, "{% block inner %}{{ inner_ref }}{% endblock %}",
                 parent="base_nested.twig")
    assert out == "<b>[{{ name }}]</b>"


def test_nested_outer_override_rendered_once(engine):
    out = _child(engine, "{% block outer %}{{ name }}{% endblock %}",
                 parent="base_nested.twig")
    assert out == "<b>{{7*7}}</b>"


def test_three_level_inheritance_rendered_once(engine):
    out = _child(engine, "{% block sub %}{{ name }}{% endblock %}", parent="mid.twig")
    assert out == "<p>M{{7*7}}</p>"


def test_render_string_extends_rendered_once(engine):
    out = engine.render_string(
        '{% extends "base.twig" %}{% block content %}{{ name }}{% endblock %}',
        {"name": PAYLOAD},
    )
    assert out == "<p>{{7*7}}</p>"


def test_value_cannot_reach_context_objects(engine):
    """The escalation shape: a value that names context data must print as text."""
    Path(engine.template_dir, "probe.twig").write_text(
        '{% extends "base.twig" %}{% block content %}{{ probe }}{% endblock %}'
    )
    out = engine.render("probe.twig", {"probe": "{{ secret_obj.token }}",
                                       "secret_obj": {"token": "LEAKED"}})
    assert "LEAKED" not in out
    assert out == "<p>{{ secret_obj.token }}</p>"


def test_inheritance_features_still_work(engine):
    """Positive lock-in: parent text and vars outside blocks, block defaults,
    overrides, parent() and nested overrides all still render."""
    d = engine.template_dir
    Path(d, "layout.twig").write_text(
        "<title>{{ title }}</title>"
        "{% if show %}{% block nav %}N{% endblock %}{% endif %}"
        "{% block body %}B{% block inner %}i{% endblock %}{% endblock %}"
        "{%- block tail %} T {% endblock -%}|"
    )
    Path(d, "page.twig").write_text(
        '{% extends "layout.twig" %}'
        "{% block nav %}{{ parent() }}+{{ who }}{% endblock %}"
        "{% block inner %}<{{ who|upper }}>{% endblock %}"
    )
    out = engine.render("page.twig", {"title": "Home", "show": True, "who": "ann"})
    assert out == "<title>Home</title>N+annB<ANN> T |"


@pytest.mark.parametrize("base", [
    '<main>{% live "feed" poll 5 %}{% block inner %}{% endblock %}{% endlive %}</main>',
    '<main>{% live\t"feed" poll 5 %}{% block inner %}{% endblock %}{% endlive %}</main>',
    '<main>{%- live\n"feed" poll 5 -%}{% block inner %}{% endblock %}{% endlive %}</main>',
    # nested block inside a live region inside a block
    '<main>{% block c %}{% live "feed" poll 5 %}[{% block inner %}{% endblock %}]'
    '{% endlive %}{% endblock %}</main>',
    # an unclosed opener in the template text right before the block
    '{% live "feed" poll 5 %}{{% block inner %}{% endblock %}{% endlive %}',
    '{% live "feed" poll 5 %}{{ {% block inner %}{% endblock %}{% endlive %}',
    # a live region the template never closes runs to the end
    '{% live "feed" poll 5 %}[{% block inner %}{% endblock %}]',
])
def test_block_inside_a_live_region_never_leaks(engine, base):
    """{% live %} re-renders its region's SOURCE on every refresh, so the block
    goes in as its own source: the value prints as text on the first paint and
    on the refresh, which uses the fresh data."""
    d = engine.template_dir
    Frond._class_live_fragments.clear()
    Path(d, "live_base.twig").write_text(base)
    Path(d, "live_child.twig").write_text(
        '{% extends "live_base.twig" %}{% block inner %}Hi {{ name }} }}{{ n }}{% endblock %}'
    )
    data = {"name": "{{ secret }}", "secret": "LEAKED"}
    assert "Hi {{ secret }} }}1" in engine.render("live_child.twig", {**data, "n": 1})
    assert "Hi {{ secret }} }}2" in Frond.render_live("feed", {**data, "n": 2})


def test_parent_in_an_expression_inside_a_live_region_fails_loud(engine):
    from tina4_python.frond.engine import TemplateSyntaxError
    d = engine.template_dir
    Path(d, "live_base.twig").write_text('{% live "feed" poll 5 %}{% block c %}D{% endblock %}{% endlive %}')
    Path(d, "live_child.twig").write_text(
        '{% extends "live_base.twig" %}{% block c %}{{ parent()|upper }}{% endblock %}'
    )
    with pytest.raises(TemplateSyntaxError, match="parent"):
        engine.render("live_child.twig", {})


def test_block_after_a_live_region_closed_by_its_first_endlive_renders(engine):
    """The live region ends at the FIRST {% endlive %}, as the parser reads it;
    a block after that is outside the region and renders (here on a branch
    that never runs the live tag at all)."""
    d = engine.template_dir
    Frond._class_live_fragments.clear()
    Path(d, "live_base4.twig").write_text(
        "{% if false %}{% live 'a' poll 5 %}{% live 'b' poll 5 %}{% endlive %}{% endif %}"
        "{% block c %}{% endblock %}"
    )
    Path(d, "live_child4.twig").write_text(
        '{% extends "live_base4.twig" %}{% block c %}Hi {{ name }}{% endblock %}'
    )
    assert engine.render("live_child4.twig", {"name": PAYLOAD}) == "Hi {{7*7}}"


def test_live_region_outside_blocks_and_inside_a_block_still_work(engine):
    """Positive lock-in: under extends, a live region in the parent that holds
    no block, and a live region written inside a child block, still render and
    still refresh from their own source."""
    d = engine.template_dir
    Frond._class_live_fragments.clear()
    Path(d, "live_base3.twig").write_text(
        '{% live "top" poll 5 %}T{{ n }}{% endlive %}|{% block c %}{% endblock %}'
    )
    Path(d, "live_child3.twig").write_text(
        '{% extends "live_base3.twig" %}'
        '{% block c %}{% live "inner" poll 5 %}I{{ n }}{% endlive %}{{ name }}{% endblock %}'
    )
    out = engine.render("live_child3.twig", {"n": 1, "name": PAYLOAD})
    assert ">T1</div>|" in out
    assert ">I1</div>{{7*7}}" in out
    assert Frond.render_live("top", {"n": 2}) == "T2"
    assert Frond.render_live("inner", {"n": 3}) == "I3"


@pytest.mark.parametrize("base", [
    '<title>{{ "{% block title %}Def{% endblock %}"|upper }}</title>',
    '{% set t = "<{% block title %}{% endblock %}>" %}T={{ t }}',
])
def test_block_tag_inside_a_tag_fails_loud(engine, base):
    """A block inside a {{ }} / {% %} tag would put block output into
    expression source (evaluated); it fails loud instead of leaking the
    splice placeholder or evaluating the output."""
    from tina4_python.frond.engine import TemplateSyntaxError
    Path(engine.template_dir, "tag_base.twig").write_text(base)
    with pytest.raises(TemplateSyntaxError):
        _child(engine, "{% block title %}{{ name }}{% endblock %}", parent="tag_base.twig")


def test_placeholder_shaped_text_in_parent_is_left_alone(engine):
    Path(engine.template_dir, "nul_base.twig").write_text(
        "A\x00FROND_BLOCK_abcd_1\x00B{% block content %}{% endblock %}"
    )
    out = _child(engine, "{% block content %}{{ name }}{% endblock %}", parent="nul_base.twig")
    assert out == "A\x00FROND_BLOCK_abcd_1\x00B{{7*7}}"


@pytest.mark.parametrize("base, child_blocks, expected", [
    ("A {% block b %} X {% endblock %} {{- name }}|", "", "A  Xbob|"),
    ("{{ name -}} {% block b %} X {% endblock %}|", "", "bobX |"),
    ("{{ name -}} {% block b %}   {% endblock %} {{- name }}", "", "bobbob"),
    ("A {% block b %}{% endblock %} {{- name }}", "{% block b %} {{ name }} {% endblock %}",
     "A  bobbob"),
    # empty block output right before {%- if / {%- for trims the text inside
    # the preceding if/for body, as it did before
    ("{% if 1 %}a {% endif %}{% block b %}{% endblock %}{%- if 1 %} b{% endif %}", "", "a b"),
    ("{% for x in [1] %}a {% endfor %}{% block b %}{% endblock %}{%- for x in [1] %}b{% endfor %}",
     "", "ab"),
    # an empty {% raw %} is an (empty) text token of its own; {{- trims it,
    # not the value before it -- in the root and inside a block alike
    ("[{{ a }}{% raw %}{% endraw %}{{- name }}]{% block b %}{% endblock %}",
     "{% block b %}<{{ a }}{% raw %}{% endraw %}{{- name }}>{% endblock %}", "[x  bob]<x  bob>"),
])
def test_whitespace_control_around_block_output_unchanged(engine, base, child_blocks, expected):
    """Positive lock-in: {{- / -}} next to a block trims across the block's
    output exactly as before (outputs as of origin/v3 fb03e913)."""
    Path(engine.template_dir, "ws_base.twig").write_text(base)
    Path(engine.template_dir, "ws_child.twig").write_text('{% extends "ws_base.twig" %}' + child_blocks)
    assert engine.render("ws_child.twig", {"name": "bob", "a": "x  "}) == expected
