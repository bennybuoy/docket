"""Tests for docket.config — YAML config loader."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from docket.config import ConfigError, get_task_config, load_config


class TestLoadConfig:
    def test_returns_defaults_when_no_file(self, tmp_path: Path) -> None:
        config = load_config(tmp_path / "nonexistent.yaml")
        assert "state_dir" in config
        assert "tasks_dir" in config
        assert config["tasks"] == {}

    def test_loads_yaml_file(self, config_file: Path) -> None:
        # config_file fixture writes state_dir and tasks_dir.
        config = load_config(config_file)
        assert "state_dir" in config
        assert "tasks_dir" in config

    def test_merges_file_over_defaults(self, config_dir: Path) -> None:
        cfg = config_dir / "config.yaml"
        cfg.write_text(yaml.dump({"tasks": {"backup": {"source": "/data"}}}))
        config = load_config(cfg)
        assert config["tasks"]["backup"]["source"] == "/data"
        # Defaults still present.
        assert "state_dir" in config

    def test_invalid_yaml_raises(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("{{invalid yaml")
        with pytest.raises(ConfigError, match="Invalid YAML"):
            load_config(bad)

    def test_non_dict_yaml_raises(self, tmp_path: Path) -> None:
        bad = tmp_path / "list.yaml"
        bad.write_text("- item1\n- item2\n")
        with pytest.raises(ConfigError, match="mapping"):
            load_config(bad)

    def test_empty_yaml_file(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.yaml"
        empty.write_text("")
        config = load_config(empty)
        assert config["tasks"] == {}

    def test_expands_tilde_in_paths(self, config_dir: Path) -> None:
        cfg = config_dir / "config.yaml"
        cfg.write_text(
            yaml.dump(
                {
                    "state_dir": "~/docket/state.db",
                    "tasks_dir": "~/docket/tasks",
                }
            )
        )
        config = load_config(cfg)
        assert "~" not in config["state_dir"]
        assert "~" not in config["tasks_dir"]

    def test_expands_env_vars_in_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DOCKET_HOME", str(tmp_path))
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            yaml.dump(
                {
                    "state_dir": "$DOCKET_HOME/state.db",
                    "tasks_dir": "$DOCKET_HOME/tasks",
                }
            )
        )
        config = load_config(cfg)
        assert str(tmp_path) in config["state_dir"]


class TestGetTaskConfig:
    def test_returns_task_config(self, sample_config: dict[str, Any]) -> None:
        tc = get_task_config(sample_config, "backup")
        assert tc["tool"] == "rclone"

    def test_returns_empty_for_missing_task(self, sample_config: dict[str, Any]) -> None:
        tc = get_task_config(sample_config, "nonexistent")
        assert tc == {}

    def test_handles_missing_tasks_key(self) -> None:
        tc = get_task_config({}, "anything")
        assert tc == {}

    def test_handles_non_dict_tasks(self) -> None:
        tc = get_task_config({"tasks": "not a dict"}, "anything")
        assert tc == {}
