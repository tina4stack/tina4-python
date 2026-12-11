# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 ORM — SQL-first, zero dependencies.
"""
Active Record ORM with SQL-first paradigm.

    from tina4_python.orm import ORM, Field

    class User(ORM):
        table_name = "users"
        id = Field(int, primary_key=True)
        name = Field(str)
        email = Field(str)

    # SQL-first — you write the SQL, ORM maps results
    users = User.select("SELECT * FROM users WHERE active = ?", [1])
    user = User.find_by_id(1)
    user.name = "Updated"
    user.save()
"""
from tina4_python.orm.fields import (
    Field,
    IntegerField, StringField, BooleanField, FloatField,
    DateTimeField, TextField, BlobField, NumericField, DecimalField, JSONField,
    PointField, ForeignKeyField,
    IntField, StrField, BoolField,  # short aliases
    has_many, has_one, belongs_to,  # relationship descriptors
)
from tina4_python.orm.point import Point
from tina4_python.orm.collection import ModelCollection
from tina4_python.orm.model import ORM, ForeignKeyNotSupportedError, bind_database, feature_collection

__all__ = [
    "ORM", "bind_database", "ForeignKeyNotSupportedError",
    "ModelCollection",
    "Field",
    # Verbose (preferred)
    "IntegerField", "StringField", "BooleanField", "FloatField",
    "DateTimeField", "TextField", "BlobField", "NumericField", "DecimalField", "JSONField",
    "PointField", "ForeignKeyField",
    # Short aliases (backwards compat)
    "IntField", "StrField", "BoolField",
    # Relationships
    "has_many", "has_one", "belongs_to",
    # Spatial
    "Point", "feature_collection",
]
