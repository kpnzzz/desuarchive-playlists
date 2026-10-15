"""Small dependency-free JSON Schema test harness for the checked-in schema.

The production package intentionally has no JSON Schema dependency.  This
test-only validator implements the draft-2020-12 vocabulary used by this
project's manifest schema (types, required/properties, additionalProperties,
items, const/enum, pattern, length, minimum, and uniqueItems).  Tests always
load the repository schema rather than duplicating its rules here.
"""

from __future__ import annotations

import json
import re
from typing import Any

try:
    import jsonschema as _jsonschema
except ImportError:  # The fallback below keeps the default test command offline.
    _jsonschema = None


class SchemaValidationError(AssertionError):
    """Raised when a JSON value fails the checked-in schema."""


def validate_json_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> None:
    if _jsonschema is not None:
        try:
            _jsonschema.Draft202012Validator(schema).validate(instance)
        except _jsonschema.ValidationError as exc:
            raise SchemaValidationError(str(exc)) from exc
        return

    _validate_without_dependency(instance, schema, path)


def _validate_without_dependency(instance: Any, schema: dict[str, Any], path: str) -> None:
    expected_type = schema.get("type")
    if expected_type is not None:
        allowed_types = expected_type if isinstance(expected_type, list) else [expected_type]
        if not any(_matches_type(instance, candidate) for candidate in allowed_types):
            raise SchemaValidationError(f"{path}: expected {allowed_types}, got {type(instance).__name__}")

    if "const" in schema and instance != schema["const"]:
        raise SchemaValidationError(f"{path}: expected constant {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        raise SchemaValidationError(f"{path}: value is not in enum")

    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            raise SchemaValidationError(f"{path}: string is shorter than minLength")
        pattern = schema.get("pattern")
        if pattern is not None and re.search(pattern, instance) is None:
            raise SchemaValidationError(f"{path}: string does not match pattern")

    if isinstance(instance, int) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            raise SchemaValidationError(f"{path}: number is below minimum")

    if isinstance(instance, dict):
        required = schema.get("required", [])
        missing = [name for name in required if name not in instance]
        if missing:
            raise SchemaValidationError(f"{path}: missing required properties {missing}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            unknown = sorted(set(instance) - set(properties))
            if unknown:
                raise SchemaValidationError(f"{path}: unknown properties {unknown}")
        additional_schema = schema.get("additionalProperties")
        for name, value in instance.items():
            if name in properties:
                _validate_without_dependency(value, properties[name], f"{path}.{name}")
            elif isinstance(additional_schema, dict):
                _validate_without_dependency(value, additional_schema, f"{path}.{name}")

    if isinstance(instance, list):
        if schema.get("uniqueItems"):
            encoded = [json.dumps(value, sort_keys=True, separators=(",", ":")) for value in instance]
            if len(encoded) != len(set(encoded)):
                raise SchemaValidationError(f"{path}: array items are not unique")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, value in enumerate(instance):
                _validate_without_dependency(value, item_schema, f"{path}[{index}]")


def _matches_type(value: Any, expected: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "null": value is None,
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
    }.get(expected, False)
