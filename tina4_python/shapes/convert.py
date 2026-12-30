# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# tina4: ADR-0124 - the one conversion table for outside data.
"""What counts as a whole number, a number, a yes/no, a date and text.

Every rule here is a row of ``shapes_contract.json`` (feature 143), so the
four frameworks give the same answer for the same value. Each converter
returns ``(True, value)`` or ``(False, problem)``, where the problem is the
message tail after the field's path.

Python's own parsers are never handed outside text before the table has
passed it: ``int()`` reads ``"1_000"``, ``" 12 "`` and Arabic-Indic digits,
``float()`` reads ``"1e3"``, ``"nan"`` and ``"inf"``, and
``datetime.fromisoformat()`` reads a space for the ``T``.
"""
import math
import re
from datetime import datetime, timedelta, timezone

# The largest whole number JavaScript holds exactly. Past it Node could not
# give the same answer, so no framework accepts it.
WHOLE_MAX = 9007199254740991

_WHOLE_TEXT = re.compile(r"[+-]?[0-9]+", re.ASCII)
_NUMBER_TEXT = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?", re.ASCII)
_DATE_TEXT = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"(?:T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,9}))?)?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})?)?",
    re.ASCII,
)
_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)

WHOLE = "must be an integer"
NUMBER = "must be a number"
YESNO = "must be true or false"
DATE = "must be a valid date"
TEXT = "must be a string"


def _range(n: int):
    if n > WHOLE_MAX:
        return False, f"must be at most {WHOLE_MAX}"
    if n < -WHOLE_MAX:
        return False, f"must be at least {-WHOLE_MAX}"
    return True, n


def to_whole(value):
    """A whole JSON number, or plain decimal digits with an optional sign."""
    if isinstance(value, bool):
        return False, WHOLE
    if isinstance(value, int):
        return _range(value)
    if isinstance(value, float):
        # A JSON 1.0 or 1e3 reaches JavaScript as an integer, so it is judged
        # by its value here too.
        if not math.isfinite(value) or not value.is_integer():
            return False, WHOLE
        return _range(int(value))
    if isinstance(value, str) and _WHOLE_TEXT.fullmatch(value):
        digits = value.lstrip("+-").lstrip("0")
        if len(digits) > 16:
            # Don't hand int() thousands of digits (it refuses past 4300);
            # anything this long is out of range whichever way it points.
            return _range(-WHOLE_MAX - 1 if value.startswith("-") else WHOLE_MAX + 1)
        return _range(int(value))
    return False, WHOLE


def to_number(value):
    """Any finite JSON number, or plain decimal text."""
    if isinstance(value, bool):
        return False, NUMBER
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return False, NUMBER
    elif isinstance(value, str) and _NUMBER_TEXT.fullmatch(value):
        number = float(value)
    else:
        return False, NUMBER
    if not math.isfinite(number):
        return False, NUMBER
    return True, number


def to_yesno(value):
    """true/false, 1/0 and their text forms "true"/"false"/"1"/"0" - nothing else."""
    if isinstance(value, bool):
        return True, value
    if isinstance(value, (int, float)) and value in (0, 1):
        return True, value == 1
    if value in ("true", "1"):
        return True, True
    if value in ("false", "0"):
        return True, False
    return False, YESNO


def to_date(value):
    """YYYY-MM-DD, optionally with a time and an offset; no offset means UTC."""
    if not isinstance(value, str):
        return False, DATE
    m = _DATE_TEXT.fullmatch(value)
    if not m:
        return False, DATE
    year, month, day = int(m[1]), int(m[2]), int(m[3])
    hour = int(m[4] or 0)
    minute = int(m[5] or 0)
    second = int(m[6] or 0)
    micro = int((m[7] or "").ljust(6, "0")[:6] or 0)
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    if (year < 1 or not 1 <= month <= 12
            or not 1 <= day <= (_DAYS[month - 1] if month != 2 or leap else 28)
            or hour > 23 or minute > 59 or second > 59):
        return False, DATE
    offset = timedelta(0)
    zone = m[8]
    if zone and zone != "Z":
        oh, om = int(zone[1:3]), int(zone[4:6])
        if oh > 23 or om > 59:
            return False, DATE
        offset = timedelta(hours=oh, minutes=om) * (1 if zone[0] == "+" else -1)
    try:
        moment = datetime(year, month, day, hour, minute, second, micro, tzinfo=timezone.utc)
        return True, moment - offset
    except OverflowError:
        # 0001-01-01T00:30+01:00 is before the first instant a date can hold.
        return False, DATE


def to_text(value):
    """A JSON string, kept exactly as sent. A number is not text."""
    if isinstance(value, str):
        return True, value
    return False, TEXT
