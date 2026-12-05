# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Auth.needs_rehash: after check_password accepts a password, a stored hash that
# is not in the current pbkdf2_sha256$iterations$salt$hash form, or that uses
# fewer iterations than new hashes, is replaced with hash_password(password).
# Real PBKDF2, no test doubles. Case names match tina4-php, tina4-ruby and
# tina4-nodejs (which also verifies the older ":" form).
from tina4_python.auth import Auth


def test_a_new_hash_uses_the_dollar_form():
    hashed = Auth.hash_password("secret12")
    assert hashed.startswith("pbkdf2_sha256$260000$")
    assert ":" not in hashed


def test_a_current_hash_needs_no_rehash():
    assert Auth.needs_rehash(Auth.hash_password("secret12")) is False


def test_a_hash_with_fewer_iterations_needs_a_rehash():
    weaker = Auth.hash_password("secret12", iterations=1000)
    assert Auth.check_password("secret12", weaker)
    assert Auth.needs_rehash(weaker) is True
    assert Auth.needs_rehash(weaker, iterations=1000) is False


def test_a_hash_that_is_not_in_the_current_form_needs_a_rehash():
    current = Auth.hash_password("secret12")
    for stored in (current.replace("$", ":"), "", "plain-text", "md5$1$a$b",
                   "pbkdf2_sha256$x$salt$hash", "pbkdf2_sha256$260000$$hash"):
        assert Auth.needs_rehash(stored) is True, stored
