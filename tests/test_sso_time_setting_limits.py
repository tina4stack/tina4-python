# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# TINA4_SSO_CLOCK_SKEW and TINA4_SSO_JWKS_MAX_AGE, the same rule in all four
# frameworks: plain ASCII digits (surrounding blanks allowed), at most 300 and
# 86400 seconds. Anything else fails configuration with an error naming the
# variable. A huge leeway used to be accepted and switched the ID token's
# expiry check off. Configuration only: nothing here contacts a provider.
import os

import pytest

from tina4_python.sso import Sso, SsoError

BASE = dict(issuer="http://127.0.0.1:9", client_id="app", client_secret="s",
            redirect_uri="http://127.0.0.1:7148/auth/callback")
SETTINGS = [("TINA4_SSO_CLOCK_SKEW", "clock_skew", 300), ("TINA4_SSO_JWKS_MAX_AGE", "jwks_max_age", 86400)]


@pytest.fixture(autouse=True)
def _clean_env():
    saved = {name: os.environ.pop(name, None) for name, _, _ in SETTINGS}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def test_the_ceilings_are_300_and_86400():
    assert (Sso.MAX_CLOCK_SKEW, Sso.MAX_JWKS_MAX_AGE) == (300, 86400)


@pytest.mark.parametrize("name,option,ceiling", SETTINGS)
@pytest.mark.parametrize("value", ["{ceiling+1}", "99999999999999999999", "-1", "+60", "6_0", "60s", "1e3",
                                   "６０", "٦٠", "", " 60", "60 ", " 45 "])
def test_a_setting_that_is_not_plain_digits_within_its_ceiling_fails_configuration(name, option, ceiling, value):
    value = str(ceiling + 1) if value == "{ceiling+1}" else value
    os.environ[name] = value
    with pytest.raises(SsoError, match=name):
        Sso(**BASE)
    os.environ.pop(name)
    with pytest.raises(SsoError, match=name):
        Sso(**BASE, **{option: value})


@pytest.mark.parametrize("name,option,ceiling", SETTINGS)
def test_an_argument_above_the_ceiling_fails_configuration(name, option, ceiling):
    with pytest.raises(SsoError, match=name):
        Sso(**BASE, **{option: ceiling + 1})


@pytest.mark.parametrize("name,option,ceiling", SETTINGS)
@pytest.mark.parametrize("text,expected", [("0", 0), ("45", 45), ("{ceiling}", None)])
def test_plain_digits_within_the_ceiling_are_accepted(name, option, ceiling, text, expected):
    if text == "{ceiling}":
        text, expected = str(ceiling), ceiling
    os.environ[name] = text
    assert getattr(Sso(**BASE), option) == expected
    os.environ.pop(name)
    assert getattr(Sso(**BASE, **{option: expected}), option) == expected


def test_the_defaults_are_unchanged():
    sso = Sso(**BASE)
    assert (sso.clock_skew, sso.jwks_max_age) == (60, 3600)
