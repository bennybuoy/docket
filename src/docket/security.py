"""Fail-closed sanitization for agent-facing Docket data."""

from __future__ import annotations

import os
import re
import urllib.parse
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "<redacted>"
DEFAULT_SECRET_ENV_VARS = (
    "TELEGRAM_BOT_TOKEN",
    "DISCORD_WEBHOOK_URL",
)

SECRET_KEY_SUBSTRINGS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "webhook_url",
    "authorization",
    "auth_key",
    "credentials",
    "private_key",
)
SECRET_CONTAINER_KEYS = {"env", "headers"}

_TEXT_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\b(?:gh[oprsu]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{16,})\b"),
    re.compile(
        r"(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)"
        r"(\s*[:=]\s*)([^\s,;]+)"
    ),
)


def _secret_key(key: str) -> bool:
    lower = key.lower()
    return any(part in lower for part in SECRET_KEY_SUBSTRINGS)


def collect_secret_values(config: Any) -> set[str]:
    """Collect configured secret values and referenced secret environment values."""
    values: set[str] = set()

    def visit(value: Any, key: str | None = None) -> None:
        lower = key.lower() if isinstance(key, str) else ""
        if lower in SECRET_CONTAINER_KEYS and isinstance(value, Mapping):
            for item in value.values():
                if isinstance(item, str) and len(item) >= 4:
                    values.add(item)
            return
        if lower in {"required_env", "required_credentials"} and isinstance(value, list):
            for name in value:
                if isinstance(name, str):
                    env_value = os.environ.get(name)
                    if env_value and len(env_value) >= 4:
                        values.add(env_value)
            return
        if lower.endswith("_env") and isinstance(value, str):
            env_value = os.environ.get(value)
            if env_value and len(env_value) >= 4:
                values.add(env_value)
            return
        if isinstance(key, str) and _secret_key(key) and isinstance(value, str):
            if len(value) >= 4:
                values.add(value)
            return
        if isinstance(value, Mapping):
            for child_key, child in value.items():
                visit(child, str(child_key))
        elif isinstance(value, list):
            for child in value:
                visit(child, key)

    visit(config)
    for env_name in DEFAULT_SECRET_ENV_VARS:
        env_value = os.environ.get(env_name)
        if env_value and len(env_value) >= 4:
            values.add(env_value)
    return values


def _sanitize_text(text: str, secret_values: Iterable[str]) -> str:
    cleaned = text
    expanded: set[str] = set()
    for secret in secret_values:
        if len(secret) >= 4:
            expanded.add(secret)
            quoted = urllib.parse.quote(secret)
            if len(quoted) >= 4:
                expanded.add(quoted)
    for secret in sorted(expanded, key=len, reverse=True):
        cleaned = cleaned.replace(secret, REDACTED)
    cleaned = _TEXT_PATTERNS[0].sub("Bearer <redacted>", cleaned)
    cleaned = _TEXT_PATTERNS[1].sub(REDACTED, cleaned)
    cleaned = _TEXT_PATTERNS[2].sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", cleaned
    )
    return cleaned


def sanitize(value: Any, *, secret_values: Iterable[str] = (), key: str | None = None) -> Any:
    """Recursively redact secret-shaped fields and secret material in strings."""
    lower = key.lower() if isinstance(key, str) else ""
    if lower in SECRET_CONTAINER_KEYS:
        if isinstance(value, Mapping):
            return {str(child_key): REDACTED for child_key in value}
        return REDACTED if value else value
    if (
        isinstance(key, str)
        and _secret_key(key)
        and not lower.endswith("_env")
        and lower != "required_credentials"
    ):
        return REDACTED if value else value
    if lower in {"properties", "$defs", "definitions"} and isinstance(value, Mapping):
        # JSON Schema member names describe fields and are not secret values.
        return {
            str(child_key): sanitize(child, secret_values=secret_values)
            for child_key, child in value.items()
        }
    if isinstance(value, Mapping):
        return {
            str(child_key): sanitize(child, secret_values=secret_values, key=str(child_key))
            for child_key, child in value.items()
        }
    if isinstance(value, list):
        return [sanitize(child, secret_values=secret_values, key=key) for child in value]
    if isinstance(value, tuple):
        return [sanitize(child, secret_values=secret_values, key=key) for child in value]
    if isinstance(value, str):
        return _sanitize_text(value, secret_values)
    return value


def sanitize_with_config(value: Any, config: Any) -> Any:
    """Sanitize *value* using secrets discovered from *config*."""
    return sanitize(value, secret_values=collect_secret_values(config))
