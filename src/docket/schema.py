"""Shared schema validation for static task config and typed invocations."""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError as JSONSchemaDefinitionError


class SchemaError(Exception):
    """Raised when task-specific config does not match a task schema."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "schema_violation",
        path: list[str | int] | None = None,
        validator: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.path = path or []
        self.validator = validator

    def payload(self, *, task_name: str, contract_version: str) -> dict[str, Any]:
        """Return a stable error envelope without embedding rejected values."""
        return {
            "ok": False,
            "status": "rejected",
            "error": {
                "code": self.code,
                "message": str(self),
                "path": self.path,
                "validator": self.validator,
            },
            "task": task_name,
            "contract_version": contract_version,
            "exit_code": 1,
        }


TYPE_CHECKS = {
    "string": lambda value: isinstance(value, str),
    "str": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "int": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "float": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "bool": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "list": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
    "dict": lambda value: isinstance(value, dict),
}


def validate_task_schema(
    task_name: str,
    config: dict[str, Any],
    schema: dict[str, Any] | None,
) -> None:
    """Validate *config* against a task class' optional schema.

    The schema intentionally stays small and JSON-like:

    ``{"key": {"type": "string", "required": True, "enum": ["a", "b"]}}``
    """
    if not schema:
        return
    if not isinstance(schema, dict):
        raise SchemaError(f"Task '{task_name}' schema must be a mapping")

    for key, spec in schema.items():
        if not isinstance(key, str) or not key:
            raise SchemaError(f"Task '{task_name}' schema keys must be non-empty strings")
        if not isinstance(spec, dict):
            raise SchemaError(f"Task '{task_name}' schema for '{key}' must be a mapping")

        required = bool(spec.get("required", False))
        if key not in config:
            if required:
                raise SchemaError(f"Task '{task_name}' missing required config key '{key}'")
            continue

        value = config[key]
        expected_type = spec.get("type")
        if expected_type is not None:
            if not isinstance(expected_type, str) or expected_type not in TYPE_CHECKS:
                raise SchemaError(
                    f"Task '{task_name}' schema for '{key}' has unsupported type "
                    f"'{expected_type}'"
                )
            if not TYPE_CHECKS[expected_type](value):
                raise SchemaError(
                    f"Task '{task_name}' config key '{key}' must be {expected_type}"
                )

        if "enum" in spec:
            choices = spec["enum"]
            if not isinstance(choices, list):
                raise SchemaError(f"Task '{task_name}' schema for '{key}' enum must be a list")
            if value not in choices:
                allowed = ", ".join(str(choice) for choice in choices)
                raise SchemaError(
                    f"Task '{task_name}' config key '{key}' must be one of: {allowed}"
                )


def _validation_message(
    task_name: str,
    kind: str,
    path: list[str | int],
    validator: str | None,
) -> str:
    location = ".".join(str(part) for part in path) or "$"
    rule = f" ({validator})" if validator else ""
    return f"Task '{task_name}' {kind} failed schema validation at {location}{rule}"


def validate_json_schema(
    task_name: str,
    value: Any,
    schema: dict[str, Any] | None,
    *,
    kind: str,
) -> None:
    """Validate a value with JSON Schema 2020-12 and return stable failures."""
    if not schema:
        return
    check_json_schema(task_name, schema, kind=kind)
    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda error: [str(part) for part in error.absolute_path],
    )
    if not errors:
        return
    error = errors[0]
    path = list(error.absolute_path)
    validator = str(error.validator) if error.validator else None
    raise SchemaError(
        _validation_message(task_name, kind, path, validator),
        code=f"{kind}_schema_violation",
        path=path,
        validator=validator,
    )


def check_json_schema(
    task_name: str,
    schema: dict[str, Any] | None,
    *,
    kind: str,
) -> None:
    """Validate a task's JSON Schema definition without validating an instance."""
    if not schema:
        return
    try:
        Draft202012Validator.check_schema(schema)
    except JSONSchemaDefinitionError as exc:
        raise SchemaError(
            f"Task '{task_name}' has an invalid {kind} schema",
            code=f"invalid_{kind}_schema",
            path=list(exc.path),
            validator=str(exc.validator) if exc.validator else None,
        ) from exc


def apply_schema_defaults(value: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with declared object-property defaults applied recursively."""
    result = dict(value)
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return result
    for key, child_schema in properties.items():
        if not isinstance(child_schema, dict):
            continue
        if key not in result and "default" in child_schema:
            result[key] = child_schema["default"]
        elif isinstance(result.get(key), dict):
            result[key] = apply_schema_defaults(result[key], child_schema)
    return result


def prepare_invocation_inputs(
    task_name: str,
    inputs: dict[str, Any] | None,
    schema: dict[str, Any] | None,
) -> dict[str, Any]:
    """Validate invocation inputs and apply schema defaults through one path."""
    value: Any = {} if inputs is None else inputs
    if not isinstance(value, dict):
        raise SchemaError(
            f"Task '{task_name}' invocation inputs must be a JSON object",
            code="input_schema_violation",
            validator="type",
        )
    if value and not schema:
        raise SchemaError(
            f"Task '{task_name}' does not declare invocation inputs",
            code="input_schema_violation",
            validator="additionalProperties",
        )
    prepared = apply_schema_defaults(value, schema or {})
    validate_json_schema(task_name, prepared, schema, kind="input")
    return prepared
