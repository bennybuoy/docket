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


def test_collect_secret_values_includes_default_notification_env_vars(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:telegram-secret-token")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/webhooks/secret-part")

    secrets = collect_secret_values({})
    assert "123456:telegram-secret-token" in secrets
    assert "https://discord.test/webhooks/secret-part" in secrets

    cleaned = sanitize_with_config(
        {
            "stderr": (
                "failed calling https://api.telegram.org/bot123456%3Atelegram-secret-token/send "
                "and https://discord.test/webhooks/secret-part"
            )
        },
        {},
    )
    assert "telegram-secret-token" not in cleaned["stderr"]
    assert "secret-part" not in cleaned["stderr"]


def test_core_run_task_sanitizes_hooks_payload(monkeypatch, tmp_path) -> None:
    import sys

    import yaml

    from docket import core

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "77777:hook-leak-secret")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "state_dir": str(tmp_path / "state.db"),
                "tasks_dir": str(tmp_path / "tasks"),
                "logs_dir": str(tmp_path / "logs"),
                "locks_dir": str(tmp_path / "locks"),
                "tasks": {
                    "hook-secret-test": {
                        "type": "command",
                        "command": sys.executable,
                        "args": ["-c", "print('ok')"],
                        "on_complete": "echo 77777:hook-leak-secret",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKET_CONFIG", str(cfg))

    payload = core.run_task("hook-secret-test")
    assert payload["ok"] is True
    assert payload["hooks"]
    serialized = str(payload["hooks"])
    assert "hook-leak-secret" not in serialized
    assert REDACTED in serialized
