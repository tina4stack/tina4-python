# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Stored password hashes: the iteration count, the same rule in all four
# frameworks (real PBKDF2, no doubles):
#
#   * The count is plain ASCII digits and a whole number from 1 to
#     Auth.MAX_PASSWORD_ITERATIONS (5,000,000). Anything else - a sign, a
#     blank, an underscore, other scripts' digits, trailing text, a count above
#     the ceiling - is refused before any hashing work, so a stored value can
#     never make one check run for minutes.
#   * hash_password refuses to write a count outside the same range, so the
#     framework never writes a hash it will not read back.
#
# The spelling list below is the shared one: the PHP, Ruby and Node suites
# carry the same values.
import hashlib

import pytest

from tina4_python.auth import Auth

PASSWORD = "secret123"
SALT = "abcd"
CEILING = 5_000_000


def _stored(count_text: str, iterations: int) -> str:
    """A stored hash whose count field reads count_text and whose digest is the
    real PBKDF2 of PASSWORD at `iterations` (computed with the standard library,
    not with the code under test)."""
    digest = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), SALT.encode(), iterations).hex()
    return f"pbkdf2_sha256${count_text}${SALT}${digest}"


REFUSED_SPELLINGS = [
    "+1000", " 1000", "1000 ", "1000\n", "1_000",
    "１０００",  # full-width digits
    "١٠٠٠",  # Arabic-Indic digits
    "1000abc", "0x3e8", "1e3", "0", "-5", "abc", "",
    "2147483647", "99999999999999999999",
]


def test_the_ceiling_is_five_million():
    assert Auth.MAX_PASSWORD_ITERATIONS == CEILING


@pytest.mark.parametrize("spelling", REFUSED_SPELLINGS)
def test_an_iteration_count_that_is_not_plain_digits_in_range_is_refused(spelling):
    assert Auth.check_password(PASSWORD, _stored(spelling, 1000)) is False


@pytest.mark.parametrize("spelling", ["1000", "01000"])
def test_a_plain_digit_count_still_verifies(spelling):
    assert Auth.check_password(PASSWORD, _stored(spelling, 1000)) is True


def test_a_count_at_the_ceiling_still_verifies():
    assert Auth.check_password(PASSWORD, _stored(str(CEILING), CEILING)) is True


def test_a_count_above_the_ceiling_is_refused_even_with_the_right_digest():
    assert Auth.check_password(PASSWORD, _stored(str(CEILING + 1), CEILING + 1)) is False


@pytest.mark.parametrize("iterations", [0, -1, CEILING + 1])
def test_hash_password_refuses_a_count_outside_the_range(iterations):
    with pytest.raises(ValueError, match="iterations must be a whole number from 1 to 5000000"):
        Auth.hash_password(PASSWORD, salt=SALT, iterations=iterations)


def test_hash_password_still_writes_the_default_count():
    hashed = Auth.hash_password(PASSWORD)
    assert hashed.split("$")[1] == "260000"
    assert Auth.check_password(PASSWORD, hashed) is True
