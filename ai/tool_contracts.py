"""Validation for the JSON Schema subset used by built-in workspace tools.

No coercion: a string boolean or missing write content must never become an effect.
External MCP schemas remain owned by their servers; this is not a general schema engine.
"""
from __future__ import annotations

import math
from typing import Any


def validate_arguments(value: Any, schema: dict, location: str = "arguments") -> str:
    """Return the first actionable schema error, without echoing argument values."""
    kind = schema.get("type")
    valid = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "integer": type(value) is int,
        "number": type(value) in (int, float),
        "boolean": type(value) is bool,
    }
    if kind in valid and not valid[kind]:
        return f"{location} must be {kind}."
    if kind == "object":
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                return f"{location}.{key} is required."
        if schema.get("additionalProperties") is False and any(k not in props for k in value):
            return f"{location} contains unknown fields. Allowed fields: {', '.join(props) or '(none)'}."
        for key, child in props.items():
            if key in value:
                error = validate_arguments(value[key], child, f"{location}.{key}")
                if error:
                    return error
    elif kind == "array":
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", float("inf")):
            return f"{location} must contain {schema.get('minItems', 0)} to {schema.get('maxItems', 'unlimited')} items."
        for i, item in enumerate(value):
            error = validate_arguments(item, schema.get("items", {}), f"{location}[{i}]")
            if error:
                return error
    elif kind == "string":
        if "\x00" in value:
            return f"{location} must not contain NUL characters."
        if schema.get("minLength", 0) and not value.strip():
            return f"{location} must not be blank."
    elif kind in {"integer", "number"}:
        if isinstance(value, float) and not math.isfinite(value):
            return f"{location} must be finite."
        if "minimum" in schema and value < schema["minimum"]:
            return f"{location} must be at least {schema['minimum']}."
        if "maximum" in schema and value > schema["maximum"]:
            return f"{location} must be at most {schema['maximum']}."
    if "enum" in schema and value not in schema["enum"]:
        return f"{location} must be one of: {', '.join(map(str, schema['enum']))}."
    return ""
