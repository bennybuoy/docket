"""Tests for fail-closed agent-facing sanitization."""

from __future__ import annotations

from docket.security import REDACTED, collect_secret_values, sanitize, sanitize_with_config


def test_sanitize_redacts_nested_secret_containers_and_fields() -> None:
    payload = {
        "env": {"PUBLIC_NAME": "visible-name", "API_TOKEN": "token-value"},
        "nested": {
            "headers": {"X-Trace": "visible-trace", "Authorization": "Bearer abc"},
            "password": "hunter2",
            "token_env": "SERVICE_TOKEN",
        },
    }

    result = sanitize(payload)

    assert result["env"] == {"PUBLIC_NAME": REDACTED, "API_TOKEN": REDACTED}
    assert result["nested"]["headers"] == {
        "X-Trace": REDACTED,
        "Authorization": REDACTED,
    }
    assert result["nested"]["password"] == REDACTED
    assert result["nested"]["token_env"] == "SERVICE_TOKEN"


def test_sanitize_redacts_known_values_and_secret_text_patterns() -> None:
    payload = {
        "summary": (
            "failed with known-value and Bearer abc.def and "
            "token=plain-text and ghp_abcdefghijklmnopqrstuvwxyz"
        )
    }

    result = sanitize(payload, secret_values={"known-value"})

    summary = result["summary"]
    assert "known-value" not in summary
    assert "abc.def" not in summary
    assert "plain-text" not in summary
    assert "ghp_" not in summary
    assert REDACTED in summary


def test_collect_secret_values_resolves_referenced_environment(monkeypatch) -> None:
    monkeypatch.setenv("SERVICE_TOKEN", "resolved-secret")
    monkeypatch.setenv("SECOND_SECRET", "required-secret")
    config = {
        "tasks": {
            "example": {
                "token_env": "SERVICE_TOKEN",
                "required_env": ["SECOND_SECRET"],
                "env": {"DIRECT": "direct-secret"},
            }
        }
    }

    assert collect_secret_values(config) == {
        "resolved-secret",
        "required-secret",
        "direct-secret",
    }


def test_sanitize_with_config_removes_configured_secret_from_arbitrary_text(monkeypatch) -> None:
    monkeypatch.setenv("SERVICE_TOKEN", "configured-secret")
    config = {"tasks": {"example": {"token_env": "SERVICE_TOKEN"}}}

    result = sanitize_with_config(
        {"error": "subprocess echoed configured-secret"},
        config,
    )

    assert result == {"error": "subprocess echoed <redacted>"}


def test_sanitize_preserves_json_schema_property_names() -> None:
    schema = {
        "type": "object",
        "properties": {
            "token": {"type": "string"},
            "password": {"type": "string"},
        },
    }

    assert sanitize(schema) == schema
