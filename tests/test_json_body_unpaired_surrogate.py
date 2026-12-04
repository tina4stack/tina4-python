# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# A JSON body whose text escapes half of a surrogate pair (\ud800 with no low
# half, or a lone \udc00) holds no valid text, so it is read as malformed JSON:
# request.body is the raw string, as for any other body that does not parse.
# The same cases run in all four frameworks. Before, the value reached the
# route and a sign-up route calling hash_password answered 500.
# Real dispatch through TestClient.
import pytest

from tina4_python.auth import Auth
from tina4_python.core.router import Router
from tina4_python.test_client import TestClient


async def _signup(request, response):
    body = request.body
    if not isinstance(body, dict):
        return response({"parsed": False, "raw": body}, 400)
    return response({"parsed": True, "body": body,
                     "hash": Auth.hash_password(str(body.get("password", "")), iterations=1000)[:13]})


@pytest.fixture(autouse=True)
def _routes():
    Router.add("POST", "/__json/signup", _signup, auth_required=False)
    yield


def _post(text):
    return TestClient().post("/__json/signup", body=text, headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("text", [
    '{"password":"\\ud800"}',
    '{"password":"a\\udfffb"}',
    '{"password":"\\ud800\\u0041"}',
    '{"\\ud800":"key"}',
    '{"a":[{"b":"\\udbff"}]}',
], ids=["lone high", "lone low", "high then not low", "in a key", "nested"])
def test_a_json_body_with_an_unpaired_surrogate_is_read_as_malformed(text):
    r = _post(text)
    assert r.status == 400
    assert r.json() == {"parsed": False, "raw": text}


@pytest.mark.parametrize("text,expected", [
    ('{"password":"\\ud83d\\ude00"}', {"password": "\U0001F600"}),
    ('{"password":"\\\\ud800"}', {"password": "\\ud800"}),
    ('{"password":"ok"}', {"password": "ok"}),
], ids=["a full pair", "an escaped backslash", "plain"])
def test_a_json_body_with_valid_text_still_parses(text, expected):
    r = _post(text)
    assert r.status == 200
    assert r.json()["parsed"] is True
    assert r.json()["body"] == expected
