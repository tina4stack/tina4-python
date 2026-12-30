# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tina4 GraphQL — Zero-dependency GraphQL engine.
"""
Recursive-descent parser, schema builder, and query executor.

    from tina4_python.graphql import GraphQL

    gql = GraphQL()
    gql.schema.add_type("User", {"id": "ID", "name": "String", "email": "String"})
    gql.schema.add_query("user", {"id": "ID!"}, "User",
                          lambda root, args, ctx: get_user(args["id"]))
    result = gql.execute('{ user(id: "1") { name email } }')

Supported:
    - Queries, mutations
    - Variables, default values
    - Fragments (named and inline)
    - Aliases
    - @skip / @include directives
    - Nested selections
    - List types ([Type])
    - Non-null types (Type!)
    - ORM auto-generation
    - Error capture (resolver exceptions become GraphQL errors)
"""
import json
import os
import re
import sys
from typing import Any


# ── HTTP media type ───────────────────────────────────────────

# The only request media type the built-in route takes.
JSON_MEDIA_TYPE = "application/json"
JSON_REQUIRED_MESSAGE = "GraphQL requires a Content-Type of application/json"


def is_json_media_type(content_type) -> bool:
    """True when a Content-Type header names exactly ``application/json``.

    The media type is the part before any ``;``, trimmed, compared
    case-insensitively. A substring test is not enough: a value such as
    ``text/plain; application/json`` contains it, yet a browser treats it as
    text/plain and sends it cross-site with no CORS preflight.
    """
    return str(content_type or "").split(";", 1)[0].strip().lower() == JSON_MEDIA_TYPE


# ── Lexer ─────────────────────────────────────────────────────

class Token:
    __slots__ = ("type", "value", "pos")

    def __init__(self, type: str, value: str, pos: int = 0):
        self.type = type
        self.value = value
        self.pos = pos

    def __repr__(self):
        return f"Token({self.type}, {self.value!r})"


_TOKENS = [
    ("SPREAD", r"\.\.\."),
    ("LBRACE", r"\{"),
    ("RBRACE", r"\}"),
    ("LPAREN", r"\("),
    ("RPAREN", r"\)"),
    ("LBRACKET", r"\["),
    ("RBRACKET", r"\]"),
    ("COLON", r":"),
    ("BANG", r"!"),
    ("EQUALS", r"="),
    ("AT", r"@"),
    ("DOLLAR", r"\$"),
    ("STRING", r'"(?:[^"\\]|\\.)*"'),
    ("NUMBER", r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?"),
    ("BOOL", r"\b(?:true|false)\b"),
    ("NULL", r"\bnull\b"),
    ("NAME", r"[_a-zA-Z]\w*"),
    # Commas are insignificant (GraphQL spec 2.1.7): skipped like whitespace
    # everywhere - between arguments, fields, list items and variable defs.
    ("SKIP", r"[\s,]+"),
    ("COMMENT", r"#[^\n]*"),
]
_PATTERN = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in _TOKENS))


def tokenize(source: str) -> list[Token]:
    tokens = []
    for m in _PATTERN.finditer(source):
        kind = m.lastgroup
        if kind in ("SKIP", "COMMENT"):
            continue
        tokens.append(Token(kind, m.group(), m.start()))
    return tokens


# ── Parser ────────────────────────────────────────────────────

class ComplexityError(Exception):
    """Raised when a query's expanded selection count exceeds the node budget (F2)."""


class ParseError(Exception):
    pass


class Parser:
    """Recursive-descent GraphQL parser."""

    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0
        # F2: bound the parser's own recursion. A deeply nested query
        # ("{a{a{a...}}}") otherwise recurses here until the interpreter stack
        # overflows — BEFORE the execution-time depth guard can run. Reusing
        # TINA4_GRAPHQL_MAX_DEPTH keeps parse and execution on one bound.
        self._depth = 0
        try:
            self._max_depth = int(os.environ.get("TINA4_GRAPHQL_MAX_DEPTH", "50"))
        except (TypeError, ValueError):
            self._max_depth = 50

    def peek(self) -> Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def advance(self) -> Token:
        t = self.tokens[self.pos]
        self.pos += 1
        return t

    def expect(self, type: str, value: str = None) -> Token:
        t = self.peek()
        if not t or t.type != type or (value and t.value != value):
            expected = f"{type}({value})" if value else type
            got = f"{t.type}({t.value})" if t else "EOF"
            raise ParseError(f"Expected {expected}, got {got}")
        return self.advance()

    def match(self, type: str, value: str = None) -> Token | None:
        t = self.peek()
        if t and t.type == type and (value is None or t.value == value):
            return self.advance()
        return None

    def parse(self) -> dict:
        """Parse a full document."""
        doc = {"definitions": []}
        while self.pos < len(self.tokens):
            doc["definitions"].append(self._parse_definition())
        return doc

    def _parse_definition(self) -> dict:
        t = self.peek()
        if t and t.type == "NAME" and t.value == "fragment":
            return self._parse_fragment()
        return self._parse_operation()

    def _parse_operation(self) -> dict:
        t = self.peek()
        op_type = "query"
        name = None
        variables = []

        if t and t.type == "NAME" and t.value in ("query", "mutation", "subscription"):
            op_type = self.advance().value
            if self.peek() and self.peek().type == "NAME":
                name = self.advance().value
            if self.match("LPAREN"):
                variables = self._parse_variable_defs()
                self.expect("RPAREN")

        directives = self._parse_directives()
        selections = self._parse_selection_set()

        return {
            "kind": "operation",
            "operation": op_type,
            "name": name,
            "variables": variables,
            "directives": directives,
            "selections": selections,
        }

    def _parse_fragment(self) -> dict:
        self.expect("NAME", "fragment")
        name = self.expect("NAME").value
        self.expect("NAME", "on")
        type_name = self.expect("NAME").value
        directives = self._parse_directives()
        selections = self._parse_selection_set()
        return {
            "kind": "fragment",
            "name": name,
            "on": type_name,
            "directives": directives,
            "selections": selections,
        }

    def _parse_selection_set(self) -> list:
        self._depth += 1
        if self._max_depth > 0 and self._depth > self._max_depth:
            raise ParseError(f"Query exceeds maximum depth of {self._max_depth}")
        try:
            return self._parse_selection_set_inner()
        finally:
            self._depth -= 1

    def _parse_selection_set_inner(self) -> list:
        self.expect("LBRACE")
        selections = []
        while not self.match("RBRACE"):
            if self.match("SPREAD"):
                if self.peek() and self.peek().type == "NAME" and self.peek().value == "on":
                    self.advance()
                    type_name = self.expect("NAME").value
                    directives = self._parse_directives()
                    sels = self._parse_selection_set()
                    selections.append({
                        "kind": "inline_fragment",
                        "on": type_name,
                        "directives": directives,
                        "selections": sels,
                    })
                elif self.peek() and self.peek().type == "LBRACE":
                    directives = self._parse_directives()
                    sels = self._parse_selection_set()
                    selections.append({
                        "kind": "inline_fragment",
                        "on": None,
                        "directives": directives,
                        "selections": sels,
                    })
                else:
                    name = self.expect("NAME").value
                    directives = self._parse_directives()
                    selections.append({
                        "kind": "fragment_spread",
                        "name": name,
                        "directives": directives,
                    })
            else:
                selections.append(self._parse_field())
        return selections

    def _parse_field(self) -> dict:
        name = self.expect("NAME").value
        alias = None

        if self.match("COLON"):
            alias = name
            name = self.expect("NAME").value

        args = {}
        if self.match("LPAREN"):
            args = self._parse_arguments()
            self.expect("RPAREN")

        directives = self._parse_directives()

        selections = None
        if self.peek() and self.peek().type == "LBRACE":
            selections = self._parse_selection_set()

        return {
            "kind": "field",
            "name": name,
            "alias": alias,
            "args": args,
            "directives": directives,
            "selections": selections,
        }

    def _parse_arguments(self) -> dict:
        args = {}
        while self.peek() and self.peek().type != "RPAREN":
            name = self.expect("NAME").value
            self.expect("COLON")
            args[name] = self._parse_value()
        return args

    def _parse_value(self) -> Any:
        t = self.peek()
        if not t:
            raise ParseError("Unexpected EOF in value")

        if t.type == "STRING":
            self.advance()
            return t.value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if t.type == "NUMBER":
            self.advance()
            return float(t.value) if "." in t.value or "e" in t.value.lower() else int(t.value)
        if t.type == "BOOL":
            self.advance()
            return t.value == "true"
        if t.type == "NULL":
            self.advance()
            return None
        if t.type == "NAME":
            self.advance()
            return t.value
        if t.type == "DOLLAR":
            self.advance()
            name = self.expect("NAME").value
            return {"$var": name}
        if t.type == "LBRACKET":
            self.advance()
            items = []
            while not self.match("RBRACKET"):
                items.append(self._parse_value())
            return items
        if t.type == "LBRACE":
            self.advance()
            obj = {}
            while not self.match("RBRACE"):
                key = self.expect("NAME").value
                self.expect("COLON")
                obj[key] = self._parse_value()
            return obj

        raise ParseError(f"Unexpected token: {t}")

    def _parse_directives(self) -> list:
        directives = []
        while self.peek() and self.peek().type == "AT":
            self.advance()
            name = self.expect("NAME").value
            args = {}
            if self.match("LPAREN"):
                args = self._parse_arguments()
                self.expect("RPAREN")
            directives.append({"name": name, "args": args})
        return directives

    def _parse_variable_defs(self) -> list:
        defs = []
        while self.peek() and self.peek().type == "DOLLAR":
            self.advance()
            name = self.expect("NAME").value
            self.expect("COLON")
            type_name = self._parse_type_ref()
            default = None
            if self.match("EQUALS"):
                default = self._parse_value()
            defs.append({"name": name, "type": type_name, "default": default})
        return defs

    def _parse_type_ref(self) -> str:
        if self.match("LBRACKET"):
            inner = self._parse_type_ref()
            self.expect("RBRACKET")
            t = f"[{inner}]"
        else:
            t = self.expect("NAME").value
        if self.match("BANG"):
            t += "!"
        return t


# ── Type System ───────────────────────────────────────────────

class GraphQLType:
    """Lightweight type wrapper matching Ruby's GraphQLType."""

    SCALARS = ("String", "Int", "Float", "Boolean", "ID")

    __slots__ = ("name", "kind", "of_type")

    def __init__(self, name: str, kind: str = "object", of_type: "GraphQLType | None" = None):
        self.name = name
        self.kind = kind
        self.of_type = of_type

    @staticmethod
    def parse(type_str: str) -> "GraphQLType":
        """Parse a GraphQL type string like ``"String"``, ``"String!"``, ``"[Int!]!"``."""
        s = str(type_str).strip()
        if s.endswith("!"):
            inner = GraphQLType.parse(s[:-1])
            return GraphQLType(s, "non_null", of_type=inner)
        if s.startswith("[") and s.endswith("]"):
            inner = GraphQLType.parse(s[1:-1])
            return GraphQLType(s, "list", of_type=inner)
        if s in GraphQLType.SCALARS:
            return GraphQLType(s, "scalar")
        return GraphQLType(s, "object")


# ── Schema ────────────────────────────────────────────────────

class Schema:
    """GraphQL schema builder."""

    def __init__(self):
        self.types: dict[str, dict] = {}
        self.queries: dict[str, dict] = {}
        self.mutations: dict[str, dict] = {}

    def add_type(self, name: str, fields: dict[str, str]):
        self.types[name] = fields

    def add_query(self, name: str, args: dict, return_type: str, resolver: callable):
        self.queries[name] = {"args": args, "type": return_type, "resolve": resolver}

    def add_mutation(self, name: str, args: dict, return_type: str, resolver: callable):
        self.mutations[name] = {"args": args, "type": return_type, "resolve": resolver}

    def from_orm(self, orm_class):
        """Auto-generate type, queries, and CRUD mutations from an ORM class."""
        class_name = orm_class.__name__
        fields_meta = getattr(orm_class, "_fields", {})

        gql_fields = {}
        pk_field = None
        for fname, fobj in fields_meta.items():
            ftype = getattr(fobj, "kind", type(fobj).__name__)
            if ftype == "IntegerField":
                gql_type = "Int"
            elif ftype in ("FloatField", "NumericField"):
                gql_type = "Float"
            elif ftype == "BooleanField":
                gql_type = "Boolean"
            elif ftype in ("StringField", "TextField", "DateTimeField", "JSONField"):
                # JSONField serializes to a JSON string in the GraphQL payload.
                gql_type = "String"
            else:
                gql_type = "String"
            if getattr(fobj, "primary_key", False):
                gql_type = "ID"
                pk_field = fname
            gql_fields[fname] = gql_type

        self.add_type(class_name, gql_fields)

        singular = class_name.lower()
        self.add_query(singular, {"id": "ID!"}, class_name,
                       _make_orm_single_resolver(orm_class, pk_field))

        plural = singular + "s"
        self.add_query(plural, {"limit": "Int", "offset": "Int"}, f"[{class_name}]",
                       _make_orm_list_resolver(orm_class))

        self.add_mutation(f"create{class_name}",
                          {f: "String" for f in gql_fields if f != pk_field},
                          class_name, _make_orm_create_resolver(orm_class))

        self.add_mutation(f"update{class_name}",
                          {"id": "ID!", **{f: "String" for f in gql_fields if f != pk_field}},
                          class_name, _make_orm_update_resolver(orm_class, pk_field))

        self.add_mutation(f"delete{class_name}", {"id": "ID!"}, "Boolean",
                          _make_orm_delete_resolver(orm_class, pk_field))


def _named_type(declared) -> str:
    """The named type inside a type reference: ``"[Item!]!"`` -> ``"Item"``."""
    return str(declared or "").replace("!", "").replace("[", "").replace("]", "").strip()


def _selectable(value):
    """The value a selection set is applied to.

    A resolver may return what ``db.fetch(...)`` returns, a DatabaseResult. It is
    not a list, so the selection set was applied to the result object itself:
    every selected field came back null, and a list field came back as one
    object. A result is its rows. The class is looked up only when the database
    package is loaded, because without it no DatabaseResult can exist.
    """
    adapter = sys.modules.get("tina4_python.database.adapter")
    if adapter is not None and isinstance(value, adapter.DatabaseResult):
        return value.records
    return value


def _make_orm_single_resolver(orm_class, pk_field):
    def resolve(root, args, ctx):
        obj = orm_class()
        if obj.load(f"{orm_class.get_db_column(pk_field)} = ?", [args["id"]]):
            return obj.to_dict()
        return None
    return resolve


def _make_orm_list_resolver(orm_class):
    def resolve(root, args, ctx):
        limit = args.get("limit", 10)
        offset = args.get("offset", 0)
        records = orm_class.all(limit=limit, offset=offset)
        return [r.to_dict() for r in records]
    return resolve


def _make_orm_create_resolver(orm_class):
    def resolve(root, args, ctx):
        obj = orm_class(args)
        obj.save()
        return obj.to_dict()
    return resolve


def _make_orm_update_resolver(orm_class, pk_field):
    def resolve(root, args, ctx):
        obj = orm_class()
        if obj.load(f"{orm_class.get_db_column(pk_field)} = ?", [args["id"]]):
            for k, v in args.items():
                if k != "id":
                    setattr(obj, k, v)
            obj.save()
            return obj.to_dict()
        return None
    return resolve


def _make_orm_delete_resolver(orm_class, pk_field):
    def resolve(root, args, ctx):
        obj = orm_class()
        if obj.load(f"{orm_class.get_db_column(pk_field)} = ?", [args["id"]]):
            obj.delete()
            return True
        return False
    return resolve


# ── Executor ──────────────────────────────────────────────────

class GraphQL:
    """GraphQL engine — parse, validate, execute.

    Env vars (cross-framework parity v3.12.4):
        TINA4_GRAPHQL_AUTO_SCHEMA  When truthy (default), discovered ORM
                                   subclasses passed via auto_register()
                                   are wired into the schema. Set to false
                                   to opt out and build the schema manually.
        TINA4_GRAPHQL_ENDPOINT     Default URL path for the HTTP endpoint
                                   (default: "/graphql"). Read by .endpoint and
                                   used by register_route().
    """

    # ── Class-level resolver registry ──────────────────────────────────
    # Resolvers registered via @GraphQL.resolve("Type", "field") accumulate
    # here BEFORE any GraphQL instance is created. When __init__ runs, the
    # instance's schema copies them in. This is what makes the documented
    # decorator-based pattern work at app-startup time — modules that
    # ``@GraphQL.resolve(...)`` at import-time register before the GraphQL
    # singleton is even constructed.
    #
    # Structure: {(type_name, field_name): resolver_fn}
    # type_name is "Query", "Mutation", or any object type name.
    _class_resolvers: dict = {}

    def __init__(self):
        self.schema = Schema()
        # Default endpoint URL — env-overridable so deployments can mount
        # GraphQL at e.g. /api/graphql without changing app code.
        self.endpoint: str = os.environ.get("TINA4_GRAPHQL_ENDPOINT", "/graphql")
        # Auto-schema toggle. The flag is stored on the instance so the
        # outer app can introspect it (e.g. dev_admin shows "auto-schema:
        # off" in the GraphQL panel) and so test fixtures can flip it
        # without monkey-patching env.
        self.auto_schema: bool = str(
            os.environ.get("TINA4_GRAPHQL_AUTO_SCHEMA", "true")
        ).strip().lower() in ("true", "1", "yes", "on")
        # Maximum selection-set nesting depth. A deeply nested query (or a
        # circular fragment) would otherwise recurse without bound — a classic
        # GraphQL DoS / stack-overflow vector. Counted per selection level AND
        # per fragment spread, so circular fragments are caught too. The default
        # (50) is far beyond any legitimate query; set <= 0 to disable the guard.
        try:
            self.max_depth: int = int(os.environ.get("TINA4_GRAPHQL_MAX_DEPTH", "50"))
        except (TypeError, ValueError):
            self.max_depth = 50
        # F2: maximum number of expanded selection nodes a single query may
        # request. The depth guard bounds NESTING but not WIDTH: a fragment that
        # spreads another fragment many times (a "fragment bomb") stays shallow
        # while expanding to millions of fields, and a query with thousands of
        # aliases of one field is not deep at all. This budget bounds the
        # expanded selection tree (fragments expanded, aliases counted) so both
        # are rejected before any resolver runs. Query-structure only, so a
        # legitimate query over a large result list is unaffected. Set <= 0 to
        # disable. TINA4_GRAPHQL_MAX_NODES, default 1000.
        try:
            self.max_nodes: int = int(os.environ.get("TINA4_GRAPHQL_MAX_NODES", "1000"))
        except (TypeError, ValueError):
            self.max_nodes = 1000
        # Drain any resolvers registered via the class-level @resolve
        # decorator BEFORE this instance was constructed. The decorator
        # writes to _class_resolvers; here we attach them to the live schema.
        for (type_name, field_name), resolver in GraphQL._class_resolvers.items():
            self._attach_resolver(type_name, field_name, resolver)

    def _attach_resolver(self, type_name: str, field_name: str, resolver: callable):
        """Wire a single resolver into the live schema.

        For "Query" / "Mutation" type names, the resolver lands in the
        matching dict on the Schema. For object-type field resolvers
        (chained sub-field resolution) we stash them on the Schema in
        a parallel dict so the executor can pick them up.
        """
        if type_name == "Query":
            existing = self.schema.queries.get(field_name, {})
            existing["resolve"] = resolver
            existing.setdefault("args", {})
            existing.setdefault("type", "String")
            self.schema.queries[field_name] = existing
        elif type_name == "Mutation":
            existing = self.schema.mutations.get(field_name, {})
            existing["resolve"] = resolver
            existing.setdefault("args", {})
            existing.setdefault("type", "String")
            self.schema.mutations[field_name] = existing
        else:
            # Field resolver on an object type — stash on the schema for
            # the executor to consult during sub-field resolution.
            if not hasattr(self.schema, "field_resolvers"):
                self.schema.field_resolvers = {}
            self.schema.field_resolvers[(type_name, field_name)] = resolver

    @classmethod
    def resolve(cls, type_name: str, field_name: str):
        """Decorator: register a resolver for a GraphQL type/field.

        The standard FastAPI/Strawberry/Ariadne pattern — register
        resolvers next to their function definitions, without dict
        plumbing::

            @GraphQL.resolve("Query", "products")
            def list_products(root, args, ctx):
                return Product.find()

            @GraphQL.resolve("Mutation", "createProduct")
            def create_product(root, args, ctx):
                p = Product(args["input"]).save()
                return p.to_dict()

            @GraphQL.resolve("Product", "reviews")
            def product_reviews(product, args, ctx):
                return Review.find({"product_id": product["id"]})

        Resolvers registered at import time accumulate in a class-level
        registry so the GraphQL singleton picks them up when constructed.
        Decorators applied after the singleton exists are wired in
        immediately if there is a global default instance (set via
        ``set_default(gql)``); otherwise they stay pending in the registry
        until the next ``GraphQL()`` instantiation.
        """
        def decorator(fn):
            cls._class_resolvers[(type_name, field_name)] = fn
            # If a default instance is active, attach immediately so
            # post-startup registrations take effect without re-instantiation
            default = getattr(cls, "_default_instance", None)
            if default is not None:
                default._attach_resolver(type_name, field_name, fn)
            return fn
        return decorator

    @classmethod
    def set_default(cls, instance: "GraphQL") -> None:
        """Designate ``instance`` as the default singleton.

        Used so post-startup @resolve calls can wire into the live schema
        without callers needing to thread the GraphQL instance around.
        """
        cls._default_instance = instance

    def auto_register(self, *orm_classes) -> int:
        """Wire each ORM class into the schema via from_orm().

        No-op when TINA4_GRAPHQL_AUTO_SCHEMA is falsy. Returns the number
        of classes actually registered. Callers (dev_admin, app bootstrap)
        use this instead of looping themselves so the env-var gate is
        honoured in one place.
        """
        if not self.auto_schema:
            return 0
        count = 0
        for cls in orm_classes:
            self.schema.from_orm(cls)
            count += 1
        return count

    def execute(self, query: str, variables: dict = None, context: dict = None) -> dict:
        """Execute a GraphQL query string. Returns {"data": ..., "errors": [...]}."""
        variables = variables or {}
        context = context or {}
        errors = []

        try:
            tokens = tokenize(query)
            parser = Parser(tokens)
            doc = parser.parse()
        except (ParseError, Exception) as e:
            return {"data": None, "errors": [{"message": str(e)}]}

        fragments = {}
        operations = []
        for defn in doc["definitions"]:
            if defn["kind"] == "fragment":
                fragments[defn["name"]] = defn
            else:
                operations.append(defn)

        if not operations:
            return {"data": None, "errors": [{"message": "No operation found"}]}

        op = operations[0]

        # F2: reject an over-complex query (fragment bomb / alias explosion)
        # before any resolver runs.
        if self.max_nodes > 0:
            try:
                self._assert_complexity(op["selections"], fragments)
            except ComplexityError as e:
                return {"data": None, "errors": [{"message": str(e)}]}

        resolvers = self.schema.queries if op["operation"] == "query" else self.schema.mutations

        invalid = self._validate_operation(op["selections"], resolvers, fragments)
        if invalid:
            return {"data": None, "errors": invalid}

        for vdef in op.get("variables", []):
            if vdef["name"] not in variables and vdef["default"] is not None:
                variables[vdef["name"]] = vdef["default"]

        data = {}
        errs = self._resolve_selections_into(op["selections"], resolvers, None, variables, context, fragments, data, 1)
        errors.extend(errs)

        response = {"data": data}
        if errors:
            response["errors"] = errors
        return response

    def execute_json(self, query: str, variables: dict = None, context: dict = None) -> str:
        """Execute and return JSON string."""
        return json.dumps(self.execute(query, variables, context))

    # ── HTTP route ─────────────────────────────────────────────────────

    def register_route(self, path: str = None):
        """Serve this engine over HTTP: ``POST <path>`` (default ``self.endpoint``).

        ``path`` falls back to ``TINA4_GRAPHQL_ENDPOINT``, then ``/graphql``; a
        missing leading ``/`` is added. Same route as tina4-php's ``register()``
        and tina4-ruby's ``register_route``::

            gql = GraphQL()
            gql.schema.from_orm(Product)
            gql.register_route()                # POST /graphql
            gql.register_route("/api/graphql")  # custom path

        The route is public (no bearer token): a resolver that needs a user
        reads ``context["request"]``. Chain ``.secure()`` on the returned
        ``RouteRef`` to require a token instead.

        It takes only the ``application/json`` media type (415 for anything
        else). A browser sends a cross-site POST without a CORS preflight only
        as text/plain, form-urlencoded or multipart, so a forged cross-site
        form cannot reach a resolver. It does NOT opt out of CSRF: with
        ``TINA4_CSRF`` on, a browser POST still needs a form token or a bearer
        token.

        The body is ``{"query": ..., "variables": {...}}``; the reply is the
        ``{"data": ..., "errors": [...]}`` envelope ``execute`` returns.
        """
        from tina4_python.core.router import Router

        path = str(path or self.endpoint or "/graphql")
        if not path.startswith("/"):
            path = "/" + path
        engine = self

        async def graphql_route(request, response):
            if not is_json_media_type(request.content_type):
                return response({"data": None, "errors": [{"message": JSON_REQUIRED_MESSAGE}]}, 415)
            try:
                body = json.loads(request.raw_body or b"")
            except ValueError:
                return response({"data": None, "errors": [{"message": "Invalid JSON in request body"}]})
            if not isinstance(body, dict):
                body = {}
            variables = body.get("variables")
            result = engine.execute(
                str(body.get("query") or ""),
                variables if isinstance(variables, dict) else {},
                {"request": request},
            )
            return response(result)

        return Router.post(path, graphql_route).no_auth()

    def _assert_complexity(self, selections: list, fragments: dict) -> None:
        """Count the expanded selection nodes, aborting past ``max_nodes`` (F2).

        Fragment spreads are expanded (so a fragment bomb is counted, not the
        small unexpanded document) and every field — including each alias —
        counts once. The count is capped by ``max_nodes`` and the walk by
        ``max_depth``, so a circular fragment simply trips the budget instead of
        looping forever, and the check itself can never cost more than the
        budget. Raises {@link ComplexityError} when the budget is exceeded.
        """
        depth_cap = self.max_depth if self.max_depth > 0 else 1000
        count = 0

        def walk(sels: list, depth: int) -> None:
            nonlocal count
            if depth > depth_cap:
                return
            for sel in sels:
                count += 1
                if count > self.max_nodes:
                    raise ComplexityError(
                        f"Query exceeds maximum complexity of {self.max_nodes} nodes"
                    )
                kind = sel.get("kind")
                if kind == "fragment_spread":
                    frag = fragments.get(sel["name"])
                    if frag:
                        walk(frag["selections"], depth + 1)
                elif kind == "inline_fragment":
                    walk(sel.get("selections") or [], depth + 1)
                elif sel.get("selections"):
                    walk(sel["selections"], depth + 1)

        walk(selections, 1)

    def _validate_operation(self, selections: list, resolvers: dict, fragments: dict) -> list:
        """Check an operation's selections against the schema; the root fields are its resolvers."""
        root_fields = {name: config.get("type") for name, config in resolvers.items()}
        return self._validate_selections(selections, root_fields, None, fragments)

    def _validate_selections(self, selections: list, fields: dict, type_name: str | None,
                             fragments: dict, depth: int = 1) -> list:
        """Check every selection against the type it is made on, before any resolver runs.

        Two rules from the GraphQL spec (5.3.1 and 5.3.3). Together they keep a
        response to the fields the schema declares, whatever the resolver returns:

        * a field must be declared on its type. A resolver may return whole rows
          (``SELECT *``), and a client could otherwise name any column a row holds,
          a password hash the type leaves out included;
        * a field whose type is an object type needs a selection set. Without one
          the resolver's value was sent whole, every column included.

        ``fields`` maps the names declared on ``type_name`` to their types. The root
        passes its queries or mutations with ``type_name`` None, and an unknown root
        field is not an error here (it resolves to null, as before). A type the
        schema does not declare is not checked, and a field with a type resolver
        registered for it counts as declared.
        """
        depth_cap = self.max_depth if self.max_depth > 0 else 1000
        if depth > depth_cap:
            return []
        errors = []
        for sel in selections:
            if sel.get("kind") in ("fragment_spread", "inline_fragment"):
                errors.extend(self._validate_fragment(sel, fields, type_name, fragments, depth))
            else:
                errors.extend(self._validate_field(sel, fields, type_name, fragments, depth))
        return errors

    def _validate_fragment(self, sel: dict, fields: dict, type_name: str | None,
                           fragments: dict, depth: int) -> list:
        """Check a fragment's selections against its type condition, or the enclosing type."""
        if sel["kind"] == "fragment_spread":
            frag = fragments.get(sel["name"])
            if not frag:
                return []  # the executor reports the missing fragment
            on, sub = frag.get("on"), frag["selections"]
        else:
            on, sub = sel.get("on"), sel.get("selections") or []
        if type_name is not None and on in self.schema.types:
            return self._validate_selections(sub, self.schema.types[on], on, fragments, depth + 1)
        return self._validate_selections(sub, fields, type_name, fragments, depth + 1)

    def _validate_field(self, sel: dict, fields: dict, type_name: str | None,
                        fragments: dict, depth: int) -> list:
        """Check one field: declared on its type, with a selection set when its type is an object type."""
        name = sel["name"]
        if name == "__typename":
            return []
        if name not in fields:
            if type_name is None or (type_name, name) in getattr(self.schema, "field_resolvers", {}):
                return []
            return [{"message": f'Cannot query field "{name}" on type "{type_name}".'}]
        declared = fields[name]
        if isinstance(declared, dict):
            declared = declared.get("type")
        child = _named_type(declared)
        if child not in self.schema.types:
            return []
        if not sel.get("selections"):
            return [{"message": f'Field "{name}" of type "{declared}" must have a selection of subfields.'}]
        return self._validate_selections(sel["selections"], self.schema.types[child], child, fragments, depth + 1)

    def _resolve_selections_into(self, selections: list, resolvers: dict, parent: Any,
                                 variables: dict, context: dict, fragments: dict,
                                 target: dict, depth: int = 1) -> list:
        """Resolve a list of selections and merge results into target dict.

        Fragment spreads and inline fragments are merged (not nested).

        ``depth`` is incremented on every recursive entry (field sub-selections,
        fragment spreads, inline fragments) and checked against ``max_depth`` so
        an over-deep query or a circular fragment fails with a structured error
        instead of recursing until the interpreter stack overflows.
        """
        errors = []
        if self.max_depth > 0 and depth > self.max_depth:
            return [{"message": f"Query exceeds maximum depth of {self.max_depth}"}]
        for sel in selections:
            if not self._check_directives(sel.get("directives", []), variables, context):
                continue

            if sel["kind"] == "fragment_spread":
                frag = fragments.get(sel["name"])
                if not frag:
                    errors.append({"message": f"Fragment not found: {sel['name']}"})
                    continue
                errs = self._resolve_selections_into(
                    frag["selections"], resolvers, parent, variables, context, fragments, target, depth + 1
                )
                errors.extend(errs)
                continue

            if sel["kind"] == "inline_fragment":
                errs = self._resolve_selections_into(
                    sel["selections"], resolvers, parent, variables, context, fragments, target, depth + 1
                )
                errors.extend(errs)
                continue

            val, errs = self._resolve_field(sel, resolvers, parent, variables, context, fragments, depth)
            errors.extend(errs)
            key = sel.get("alias") or sel["name"]
            target[key] = val

        return errors

    def _resolve_field(self, sel: dict, resolvers: dict, parent: Any,
                       variables: dict, context: dict, fragments: dict, depth: int = 1) -> tuple:
        """Resolve a single field selection."""
        errors = []
        name = sel["name"]
        args = self._resolve_args(sel.get("args", {}), variables)

        value = None
        if parent is not None:
            if isinstance(parent, dict):
                value = parent.get(name)
            else:
                value = getattr(parent, name, None)
        elif name in resolvers:
            config = resolvers[name]

            # Input validation
            validation_errors = self._validate_args(args, config.get("args", {}), name)
            if validation_errors:
                return None, validation_errors

            resolver = config.get("resolve")
            if resolver:
                # Inject sub-selections into context for DataLoader/eager-loading
                ctx = dict(context)
                ctx["__selections"] = sel.get("selections", [])
                try:
                    value = resolver(None, args, ctx)
                except Exception as e:
                    # Log the real cause; only surface the detail to the client
                    # in debug mode — a resolver exception can carry internal
                    # state (DB errors, credentials) that must not leak.
                    from tina4_python.debug import Log
                    from tina4_python.debug.error_overlay import is_debug_mode
                    Log.error(f"GraphQL resolver '{name}' failed: {e}")
                    detail = str(e) if is_debug_mode() else "Internal server error"
                    errors.append({"message": detail, "path": [name]})
                    return None, errors

        value = _selectable(value)
        if not sel.get("selections"):
            return value, errors

        if isinstance(value, list):
            result = []
            for item in value:
                obj = {}
                errs = self._resolve_selections_into(
                    sel["selections"], {}, item, variables, context, fragments, obj, depth + 1
                )
                errors.extend(errs)
                result.append(obj)
            return result, errors

        if value is not None:
            obj = {}
            errs = self._resolve_selections_into(
                sel["selections"], {}, value, variables, context, fragments, obj, depth + 1
            )
            errors.extend(errs)
            return obj, errors

        return None, errors

    def _resolve_args(self, args: dict, variables: dict) -> dict:
        resolved = {}
        for k, v in args.items():
            if isinstance(v, dict) and "$var" in v:
                resolved[k] = variables.get(v["$var"])
            elif isinstance(v, list):
                resolved[k] = [
                    variables.get(i["$var"]) if isinstance(i, dict) and "$var" in i else i
                    for i in v
                ]
            else:
                resolved[k] = v
        return resolved

    def _check_directives(self, directives: list, variables: dict, context: dict = None) -> bool:
        context = context or {}
        for d in directives:
            val = d["args"].get("if")
            if isinstance(val, dict) and "$var" in val:
                val = variables.get(val["$var"], False)

            # Built-in: @skip and @include
            if d["name"] == "skip" and val:
                return False
            if d["name"] == "include" and not val:
                return False

            # Auth: @auth — requires any authenticated user
            if d["name"] == "auth" and not context.get("user"):
                return False

            # Auth: @role(role: "admin") — requires specific role
            if d["name"] == "role":
                required = d["args"].get("role")
                user = context.get("user") or {}
                actual = user.get("role") if isinstance(user, dict) else getattr(user, "role", None)
                if actual is None:
                    actual = context.get("role")
                if required is None or actual != required:
                    return False

            # Auth: @guest — only for unauthenticated
            if d["name"] == "guest" and context.get("user"):
                return False

        return True

    def _validate_args(self, args: dict, arg_configs: dict, field_name: str) -> list:
        """Validate resolved args against declared types. Returns list of errors."""
        errors = []
        for arg_name, declared_type in arg_configs.items():
            value = args.get(arg_name)
            is_non_null = declared_type.endswith("!")
            base_type = declared_type.rstrip("!").strip("[]")

            if is_non_null and (value is None or value == ""):
                errors.append({
                    "message": f"Argument '{arg_name}' on field '{field_name}' is required (type: {declared_type})",
                    "path": [field_name],
                })
                continue

            if value is None:
                continue

            # List validation
            if declared_type.lstrip("!").startswith("[") and isinstance(value, list):
                for i, item in enumerate(value):
                    if not self._coerce_value(item, base_type):
                        errors.append({
                            "message": f"Argument '{arg_name}[{i}]' on field '{field_name}' expected {base_type}, got {type(item).__name__}",
                            "path": [field_name],
                        })
                continue

            # Scalar validation
            if base_type in ("Int", "Float", "Boolean", "String", "ID"):
                if not self._coerce_value(value, base_type):
                    errors.append({
                        "message": f"Argument '{arg_name}' on field '{field_name}' expected type {base_type}, got {type(value).__name__}",
                        "path": [field_name],
                    })

        return errors

    @staticmethod
    def _coerce_value(value, type_name: str) -> bool:
        """Check if a value can be coerced to the given GraphQL scalar type."""
        if type_name in ("String", "ID"):
            return isinstance(value, (str, int, float))
        if type_name == "Int":
            if isinstance(value, bool):
                return False
            if isinstance(value, int):
                return True
            if isinstance(value, str):
                try:
                    int(value)
                    return True
                except ValueError:
                    return False
            return False
        if type_name == "Float":
            if isinstance(value, bool):
                return False
            if isinstance(value, (int, float)):
                return True
            if isinstance(value, str):
                try:
                    float(value)
                    return True
                except ValueError:
                    return False
            return False
        if type_name == "Boolean":
            return isinstance(value, (bool, int)) or value in ("true", "false", "0", "1")
        return True  # Custom types pass through


    def schema_sdl(self) -> str:
        """Return the schema as a GraphQL SDL string."""
        parts = []
        brace_open = "{"
        brace_close = "}"
        for name, fields in self.schema.types.items():
            lines = ["  " + field + ": " + ftype for field, ftype in fields.items()]
            parts.append("type " + name + " " + brace_open + "\n" + "\n".join(lines) + "\n" + brace_close + "\n")
        if self.schema.queries:
            lines = []
            for name, config in self.schema.queries.items():
                args = config.get("args", {})
                arg_parts = [k + ": " + v for k, v in args.items()]
                arg_str = "(" + ", ".join(arg_parts) + ")" if args else ""
                lines.append("  " + name + arg_str + ": " + config["type"])
            parts.append("type Query " + brace_open + "\n" + "\n".join(lines) + "\n" + brace_close + "\n")
        if self.schema.mutations:
            lines = []
            for name, config in self.schema.mutations.items():
                args = config.get("args", {})
                arg_parts = [k + ": " + v for k, v in args.items()]
                arg_str = "(" + ", ".join(arg_parts) + ")" if args else ""
                lines.append("  " + name + arg_str + ": " + config["type"])
            parts.append("type Mutation " + brace_open + "\n" + "\n".join(lines) + "\n" + brace_close + "\n")
        return "\n".join(parts)

    def introspect(self) -> dict:
        return {
            "types": self.schema.types,
            "queries": {k: {"type": v["type"], "args": v.get("args", {})}
                        for k, v in self.schema.queries.items()},
            "mutations": {k: {"type": v["type"], "args": v.get("args", {})}
                          for k, v in self.schema.mutations.items()},
        }


__all__ = ["GraphQL", "Schema", "Parser", "ParseError", "tokenize"]
