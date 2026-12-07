# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Token time claims beyond the integer range, the same cases in all four
# frameworks: the number is compared as it is, never cast into another number.
# A far-future nbf keeps the token not-yet-valid, a far-future exp keeps it
# valid, and a claim that is not a finite number is refused (401, never 500).
# Real HMAC tokens signed with the application secret, through the real gate.
import base64
import hashlib
import hmac
import os
import time

import pytest

from tina4_python.auth import Auth
from tina4_python.core.router import Router
from tina4_python.test_client import TestClient


async def _ok(request, response):
    return response({"ok": True})


@pytest.fixture(autouse=True)
def _routes():
    Router.add("GET", "/__claims/secure", _ok).secure()
    yield


def _sign(payload_json: str) -> str:
    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    signing_input = b64(b'{"alg":"HS256","typ":"JWT"}') + "." + b64(payload_json.encode())
    sig = hmac.new(os.environ["TINA4_SECRET"].encode(), signing_input.encode(), hashlib.sha256).digest()
    return signing_input + "." + b64(sig)


def _later():
    return int(time.time()) + 600


CASES = [
    # (name, payload, accepted)
    ("nbf just past the integer range", lambda: '{"sub":"u","exp":%d,"nbf":9300000000000000000}' % _later(), False),
    ("nbf 1e20", lambda: '{"sub":"u","exp":%d,"nbf":1e20}' % _later(), False),
    ("nbf infinite", lambda: '{"sub":"u","exp":%d,"nbf":1e400}' % _later(), False),
    ("exp just past the integer range", lambda: '{"sub":"u","exp":9300000000000000000}', True),
    ("exp 1e20", lambda: '{"sub":"u","exp":1e20}', True),
    ("exp a 20 digit integer", lambda: '{"sub":"u","exp":99999999999999999999}', True),
    ("exp infinite", lambda: '{"sub":"u","exp":1e400}', False),
    ("exp negative infinite", lambda: '{"sub":"u","exp":-1e400}', False),
]


@pytest.mark.parametrize("name,payload,accepted", CASES, ids=[c[0] for c in CASES])
def test_a_time_claim_beyond_the_integer_range_is_compared_as_it_is(name, payload, accepted):
    token = _sign(payload())
    assert (Auth.valid_token_static(token) is not None) is accepted
    status = TestClient().get("/__claims/secure", headers={"Authorization": "Bearer " + token}).status
    assert status == (200 if accepted else 401)
