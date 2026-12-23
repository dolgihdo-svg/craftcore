"""Schema-driven validation of the Codex `thread/read` `Thread` structure
(docs/decisions/chat-console-unified-governed-execution-adr.md SS13.3).

The rollout-backed history is the durability proof of a Codex `native_console`
turn, so a malformed provider response must never verify. Instead of
hand-picking fields, the WHOLE `Thread` (every Turn and every ThreadItem
variant) is validated against the protocol schema the pinned Codex CLI
generates for itself (`codex app-server generate-json-schema --experimental`):
`codex_thread_history_schema.json` holds exactly the definitions reachable from
`Thread` (59 of the bundle's definitions), stamped with the CLI version; a test
regenerates the schema from the installed CLI and fails on any drift.

This is a deliberately small validator for the JSON-Schema subset those
definitions use: `$ref`, `type` (string or list), `properties`, `required`,
`items`, `enum`, `oneOf`, `anyOf`, `allOf`, `additionalProperties`, `minimum`,
`minLength`, and boolean schemas. Not enforced (annotations / out of contract): `format` (numeric
width hints such as int64), `default`, `title`, `description`. Unknown object
properties are allowed unless the schema says `additionalProperties: false`
(forward-compatible with additive provider fields); unknown ThreadItem
discriminators are rejected because no `oneOf` branch accepts them.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).with_name("codex_thread_history_schema.json")
MAX_DEPTH = 64


class SchemaViolation(Exception):
    def __init__(self, path: str, detail: str) -> None:
        super().__init__(f"{path or '$'}: {detail}")
        self.path = path
        self.detail = detail


@lru_cache(maxsize=1)
def load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text())


def _type_ok(value: Any, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    raise SchemaViolation("", f"schema uses the unsupported type {name!r}")


def _check(value: Any, schema: dict[str, Any] | bool, defs: dict[str, Any], path: str, depth: int) -> None:
    if schema is True:  # boolean schema: any JSON value (schema-less provider payloads)
        return
    if schema is False:
        raise SchemaViolation(path, "no value is permitted here")
    if depth > MAX_DEPTH:
        raise SchemaViolation(path, "nesting is too deep")
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        if name not in defs:
            raise SchemaViolation(path, f"schema reference {name!r} is not part of the pinned schema")
        _check(value, defs[name], defs, path, depth + 1)
    for sub in schema.get("allOf", ()):
        _check(value, sub, defs, path, depth + 1)
    if "anyOf" in schema:
        if not any(_matches(value, sub, defs, path, depth) for sub in schema["anyOf"]):
            raise SchemaViolation(path, "matches none of the permitted shapes")
    if "oneOf" in schema:
        matched = sum(1 for sub in schema["oneOf"] if _matches(value, sub, defs, path, depth))
        if matched != 1:
            raise SchemaViolation(path, f"matches {matched} of the permitted variants (exactly one is required)")
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, name) for name in names):
            raise SchemaViolation(path, f"expected {'/'.join(names)}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaViolation(path, f"{value!r} is not one of {schema['enum']!r}")
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        raise SchemaViolation(path, "string is shorter than the minimum length")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value < schema.get("minimum", value):
        raise SchemaViolation(path, f"{value!r} is below the minimum {schema['minimum']!r}")
    if isinstance(value, dict):
        for name in schema.get("required", ()):
            if name not in value:
                raise SchemaViolation(path, f"required field {name!r} is missing")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in properties:
                _check(item, properties[name], defs, f"{path}.{name}", depth + 1)
            elif extra is False:
                raise SchemaViolation(path, f"unexpected field {name!r}")
            elif isinstance(extra, dict):
                _check(item, extra, defs, f"{path}.{name}", depth + 1)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            _check(item, schema["items"], defs, f"{path}[{index}]", depth + 1)


def _matches(value: Any, schema: dict[str, Any], defs: dict[str, Any], path: str, depth: int) -> bool:
    try:
        _check(value, schema, defs, path, depth + 1)
    except SchemaViolation:
        return False
    return True


def validate_definition(value: Any, name: str, *, path: str = "") -> None:
    """Raise `SchemaViolation` unless `value` is a valid instance of the named
    definition of the pinned schema."""
    defs = load_schema()["definitions"]
    _check(value, {"$ref": f"#/definitions/{name}"}, defs, path, 0)


def validate_thread(thread: Any) -> None:
    validate_definition(thread, load_schema()["root"], path="thread")
