# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# tina4: ADR-0124 - shapes are declared, optional per route, never read from type hints.
"""Shapes - outside data checked and converted (feature 143).

A shape is a model with no table. It's declared with the ORM's own field
classes, plus ``ShapeField`` for a nested shape and ``ListField`` for a list::

    from tina4_python.orm import StringField, IntegerField
    from tina4_python.shapes import Shape, ListField

    class LineIn(Shape):
        product = StringField(required=True)
        quantity = IntegerField(required=True, min_value=1)

    class OrderIn(Shape):
        customer = StringField(required=True, max_length=80)
        lines = ListField(LineIn, required=True)

    order = OrderIn.read({"customer": "Ada", "lines": [{"product": "tea", "quantity": "2"}]})
    order.lines[0].quantity        # 2, a whole number
    order.to_dict()                # plain dicts and lists

``read`` returns an instance of the shape, every declared field converted, or
raises ``ShapeError`` whose ``problems`` lists every problem found as
``{"field": "lines[0].quantity", "message": "lines[0].quantity must be an integer"}``.

On a route, ``@accepts(OrderIn)`` runs the same read just before the handler.
Bad data gets the ``VALIDATION_FAILED`` 400 envelope with the problems under
``errors`` and the handler never runs; good data is ``request.data``, beside
``request.body`` which still holds what was sent.

The conversion rules are the fixture's table (``shapes_contract.json``) and
live in :mod:`tina4_python.shapes.convert`.
"""
import copy as _copy

from tina4_python.orm.fields import Field
from tina4_python.shapes import convert as _convert

__all__ = ["Shape", "ShapeError", "ShapeField", "ListField", "MAX_DEPTH"]

# Data nested deeper than this is refused before any field is read.
MAX_DEPTH = 32

_SCALAR_KINDS = {
    int: ("whole", _convert.to_whole),
    float: ("number", _convert.to_number),
    bool: ("yesno", _convert.to_yesno),
    str: ("text", _convert.to_text),
}


class ShapeError(ValueError):
    """Raised by ``Shape.read`` with every problem found, in declaration order."""

    def __init__(self, problems: list[dict]):
        self.problems = problems
        super().__init__(problems[0]["message"] if problems else "the data does not fit the shape")


class ShapeField:
    """A field holding one nested shape: ``address = ShapeField(AddressIn)``."""

    def __init__(self, shape, *, required: bool = False):
        if not (isinstance(shape, type) and issubclass(shape, Shape)):
            raise TypeError(f"ShapeField takes a Shape class, not {shape!r}")
        self.shape = shape
        self.required = required
        self.default = None


class ListField:
    """A field holding a list: ``ListField(LineIn)`` or ``ListField(StringField())``.

    The items are a shape or one of the scalar fields. A ``default`` (``[]``
    say) fills the field when it's left out, a fresh copy each time.
    """

    def __init__(self, of, *, required: bool = False, default=None):
        if isinstance(of, type) and issubclass(of, Shape):
            self.of = ShapeField(of)
        elif isinstance(of, (Field, ListField)):
            _check_field(of, "a ListField's items")
            self.of = of
        else:
            raise TypeError(f"ListField takes a Shape class or a field, not {of!r}")
        self.required = required
        self.default = default


def _scalar_kind(field: Field):
    if getattr(field, "validator", None) is not None:
        raise TypeError("validator= isn't read by a shape; shapes take no custom converters")
    from datetime import datetime
    if field.field_type is datetime:
        return "date", _convert.to_date
    if type(field) is Field or type(field).__name__ == "ForeignKeyField":
        found = _SCALAR_KINDS.get(field.field_type)
        if found:
            return found
    kind = getattr(field, "kind", None) or type(field).__name__
    raise TypeError(f"a {kind} can't be read from outside data; use a whole number, "
                    "number, yes/no, date or text field, a ShapeField or a ListField")


def _check_field(field, where: str):
    """Refuse at declaration a field a shape can't read, so none is left unchecked."""
    if isinstance(field, ShapeField):
        return
    if isinstance(field, ListField):
        return
    try:
        field._shape_kind = _scalar_kind(field)
    except TypeError as e:
        raise TypeError(f"{where}: {e}") from None


# A form sends "" for an input left blank. On these kinds that is the field
# left out - its default, or "is required" (owner, 2026-12-30). Text keeps "",
# and the converters themselves (and Validator.integer) still refuse it.
_BLANK_IS_LEFT_OUT = frozenset(("whole", "number", "date"))


def _left_blank(field, value) -> bool:
    return value == "" and getattr(field, "_shape_kind", ("",))[0] in _BLANK_IS_LEFT_OUT


def _join(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _too_deep(data, limit: int) -> bool:
    """True when a container sits more than ``limit`` levels down. Iterative,
    so a hostile body can't exhaust the stack measuring itself."""
    stack = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > limit:
            return True
        children = value.values() if isinstance(value, dict) else value
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((child, depth + 1))
    return False


def _fresh(default):
    if callable(default) and not isinstance(default, type):
        return default()
    return _copy.deepcopy(default)


class Shape:
    """Base class for a shape. Declare fields as class attributes.

    Set ``refuse_unknown = True`` to report a field the shape doesn't name
    (``"is_admin is not allowed"``) instead of dropping it quietly. The setting
    belongs to this shape; shapes nested in it keep their own.
    """

    refuse_unknown = False
    _shape_fields: dict = {}

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        fields: dict = {}
        for base in reversed(cls.__mro__[1:]):
            fields.update(getattr(base, "_shape_fields", {}) or {})
        for name, value in list(vars(cls).items()):
            if isinstance(value, (Field, ShapeField, ListField)):
                _check_field(value, f"{cls.__name__}.{name}")
                if isinstance(value, Field):
                    value.name = name
                fields[name] = value
        cls._shape_fields = fields

    # ── reading ──

    @classmethod
    def read(cls, data):
        """Return the clean data as an instance of this shape, or raise
        ``ShapeError`` with every problem."""
        if isinstance(data, (dict, list)) and _too_deep(data, MAX_DEPTH):
            raise ShapeError([{"field": "data", "message": f"data must be at most {MAX_DEPTH} levels deep"}])
        if not isinstance(data, dict):
            raise ShapeError([{"field": "data", "message": "data must be an object"}])
        problems: list[dict] = []
        clean = cls._read_object(data, "", problems)
        if problems:
            raise ShapeError(problems)
        return clean

    @classmethod
    def _read_object(cls, data: dict, prefix: str, problems: list):
        inst = cls.__new__(cls)
        for name, field in cls._shape_fields.items():
            path = _join(prefix, name)
            if name not in data or _left_blank(field, data[name]):
                if field.default is not None:
                    value = _fresh(field.default)
                else:
                    if field.required:
                        problems.append({"field": path, "message": f"{path} is required"})
                    value = None
            else:
                value = _read_value(field, data[name], path, problems)
            object.__setattr__(inst, name, value)
        if cls.refuse_unknown:
            for key in data:
                if key not in cls._shape_fields:
                    path = _join(prefix, str(key))
                    problems.append({"field": path, "message": f"{path} is not allowed"})
        return inst

    # ── the clean data ──

    def to_dict(self) -> dict:
        """The clean data as plain dicts and lists (dates stay datetimes)."""
        return {name: _plain(getattr(self, name)) for name in type(self)._shape_fields}

    def __eq__(self, other):
        return type(other) is type(self) and other.to_dict() == self.to_dict()

    def __repr__(self):
        return f"{type(self).__name__}({self.to_dict()!r})"


def _plain(value):
    if isinstance(value, Shape):
        return value.to_dict()
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _problem(problems: list, path: str, tail: str):
    problems.append({"field": path, "message": f"{path} {tail}"})


def _read_value(field, value, path: str, problems: list):
    """One field's value as sent: null, or converted and checked."""
    if value is None:
        if field.required:
            _problem(problems, path, "is required")
        return None
    return _read_item(field, value, path, problems)


def _read_item(field, value, path: str, problems: list):
    if isinstance(field, ShapeField):
        if not isinstance(value, dict):
            _problem(problems, path, "must be an object")
            return None
        return field.shape._read_object(value, path, problems)
    if isinstance(field, ListField):
        if not isinstance(value, list):
            _problem(problems, path, "must be a list")
            return None
        return [_read_item(field.of, item, f"{path}[{i}]", problems) for i, item in enumerate(value)]
    _kind, to_kind = field._shape_kind
    ok, converted = to_kind(value)
    if not ok:
        _problem(problems, path, converted)
        return None
    # The constraints speak the ORM's and the Validator's words (feature 19);
    # validate_value also reports blank required text as "is required".
    for message in field.validate_value(path, converted):
        problems.append({"field": path, "message": message})
    return converted
