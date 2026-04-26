"""YAML config loader with defaults and validation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_DIR = Path.home() / ".docket"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
DEFAULT_STATE_PATH = DEFAULT_CONFIG_DIR / "state.db"
DEFAULT_TASKS_DIR = DEFAULT_CONFIG_DIR / "tasks"


class ConfigError(Exception):
    """Raised when the config file is invalid or cannot be loaded."""


def _default_config() -> dict[str, Any]:
    """Return the default config structure."""
    return {
        "state_dir": str(DEFAULT_STATE_PATH),
        "tasks_dir": str(DEFAULT_TASKS_DIR),
        "tasks": {},
    }


def _expand_path(value: str) -> str:
    """Expand ~ and environment variables in a path string."""
    return os.path.expanduser(os.path.expandvars(value))


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Load and merge config from a YAML file with defaults.

    If ``path`` is None, falls back to ``~/.docket/config.yaml``.
    Missing files are not errors — defaults are returned and the
    config file is not created automatically.

    Returns:
        A merged config dict with all defaults filled in.
    """
    if path is None:
        path = DEFAULT_CONFIG_PATH

    merged = _default_config()

    if path.exists():
        try:
            with open(path) as f:
                file_config = yaml.safe_load(f)
        except yaml.YAMLError as exc:
            raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
        except OSError as exc:
            raise ConfigError(f"Cannot read {path}: {exc}") from exc

        if file_config is None:
            file_config = {}
        if not isinstance(file_config, dict):
            raise ConfigError(f"Config must be a mapping, got {type(file_config).__name__}")

        # Merge top-level keys (tasks dict is deep-merged).
        tasks_defaults = merged.pop("tasks", {})
        tasks_file = file_config.pop("tasks", {})
        merged.update(file_config)
        merged["tasks"] = {**tasks_defaults, **tasks_file}

    # Expand paths.
    for key in ("state_dir", "tasks_dir"):
        if key in merged and isinstance(merged[key], str):
            merged[key] = _expand_path(merged[key])

    # Ensure tasks_dir path object exists as a string.
    merged.setdefault("tasks_dir", str(DEFAULT_TASKS_DIR))
    merged.setdefault("state_dir", str(DEFAULT_STATE_PATH))

    return merged


def get_task_config(config: dict[str, Any], task_name: str) -> dict[str, Any]:
    """Extract the config dict for a specific task.

    Returns an empty dict if the task has no configuration.
    """
    tasks = config.get("tasks", {})
    if not isinstance(tasks, dict):
        return {}
    return tasks.get(task_name, {})
