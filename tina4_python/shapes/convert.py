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
    r"(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?",
    re.ASCII,
)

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
    if isinstance(value, str):
        return _whole_text(value)
    # A JSON 1.0 or 1e3 reaches JavaScript as an integer, so a float is judged
    # by its value too.
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return _range(int(value))
    if isinstance(value, int) and not isinstance(value, bool):
        return _range(value)
    return False, WHOLE


def _whole_text(text: str):
    if not _WHOLE_TEXT.fullmatch(text):
        return False, WHOLE
    if len(text.lstrip("+-").lstrip("0")) > 16:
        # Don't hand int() thousands of digits (it refuses past 4300);
        # anything this long is out of range whichever way it points.
        return _range(-WHOLE_MAX - 1 if text[0] == "-" else WHOLE_MAX + 1)
    return _range(int(text))


def to_number(value):
    """Any finite JSON number, or plain decimal text."""
    if isinstance(value, str):
        number = float(value) if _NUMBER_TEXT.fullmatch(value) else math.nan
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        number = _float(value)
    else:
        number = math.nan
    return (True, number) if math.isfinite(number) else (False, NUMBER)


def _float(value) -> float:
    try:
        return float(value)
    except OverflowError:
        # A JSON integer too large for a float.
        return math.nan


def to_yesno(value):
    """true/false, 1/0, their text forms "true"/"false"/"1"/"0", and "on" - the
    text a ticked HTML checkbox with no value sends (owner, 2026-12-30). Nothing
    else: "off", "yes" and "ON" are refused."""
    if isinstance(value, bool):
        return True, value
    if isinstance(value, (int, float)) and value in (0, 1):
        return True, value == 1
    if value in ("true", "1", "on"):
        return True, True
    if value in ("false", "0"):
        return True, False
    return False, YESNO


def to_date(value):
    """YYYY-MM-DD, optionally with a time and an offset; no offset means UTC.

    The pattern fixes the form and the offset's range; datetime() itself
    refuses what the calendar doesn't have (30 February, hour 24, second 60,
    year 0)."""
    m = _DATE_TEXT.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        return False, DATE
    year, month, day, hour, minute, second, fraction, zone = m.groups()
    micro = int((fraction or "0").ljust(6, "0")[:6])
    try:
        moment = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0),
                          int(second or 0), micro, tzinfo=timezone.utc)
        return True, moment - _offset(zone)
    except (ValueError, OverflowError):
        # OverflowError: 0001-01-01T00:30+01:00 is before the first instant.
        return False, DATE


def _offset(zone) -> timedelta:
    if not zone or zone == "Z":
        return timedelta(0)
    sign = 1 if zone[0] == "+" else -1
    return sign * timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))


def to_text(value):
    """A JSON string, kept exactly as sent. A number is not text."""
    if isinstance(value, str):
        return True, value
    return False, TEXT
