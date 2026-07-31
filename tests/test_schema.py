"""Tests for task-specific config schema validation."""

from __future__ import annotations

import pytest

from docket.schema import (
    SchemaError,
    prepare_invocation_inputs,
    validate_json_schema,
    validate_task_schema,
)


def test_accepts_valid_schema_config() -> None:
    validate_task_schema(
        "vitals",
        {"time_of_day": "morning", "count": 2},
        {
            "time_of_day": {
                "type": "string",
                "required": True,
                "enum": ["morning", "midday", "evening"],
            },
            "count": {"type": "integer"},
        },
    )


def test_rejects_missing_required_key() -> None:
    with pytest.raises(SchemaError, match="missing required"):
        validate_task_schema("vitals", {}, {"time_of_day": {"type": "string", "required": True}})


def test_rejects_wrong_type() -> None:
    with pytest.raises(SchemaError, match="must be string"):
        validate_task_schema("vitals", {"time_of_day": 1}, {"time_of_day": {"type": "string"}})


def test_rejects_unknown_enum_value() -> None:
    with pytest.raises(SchemaError, match="must be one of"):
        validate_task_schema(
            "vitals",
            {"time_of_day": "night"},
            {"time_of_day": {"type": "string", "enum": ["morning", "evening"]}},
        )


def test_invocation_inputs_use_json_schema_and_apply_defaults() -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "target": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "default": 10},
        },
        "required": ["target"],
        "additionalProperties": False,
    }

    assert prepare_invocation_inputs("typed", {"target": "safe"}, schema) == {
        "target": "safe",
        "limit": 10,
    }


def test_invocation_schema_failure_has_stable_non_value_error() -> None:
    schema = {
        "type": "object",
        "properties": {"token": {"type": "integer"}},
        "additionalProperties": False,
    }

    with pytest.raises(SchemaError) as exc_info:
        prepare_invocation_inputs("typed", {"token": "do-not-echo-this"}, schema)

    error = exc_info.value
    assert error.code == "input_schema_violation"
    assert error.path == ["token"]
    assert error.validator == "type"
    assert "do-not-echo-this" not in str(error)


def test_nonempty_inputs_are_rejected_without_declared_schema() -> None:
    with pytest.raises(SchemaError, match="does not declare"):
        prepare_invocation_inputs("legacy", {"anything": True}, {})


def test_output_schema_uses_same_validator() -> None:
    with pytest.raises(SchemaError) as exc_info:
        validate_json_schema(
            "typed",
            {"count": "wrong"},
            {
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                "required": ["count"],
            },
            kind="output",
        )

    assert exc_info.value.code == "output_schema_violation"
