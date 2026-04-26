"""Tests for docket.cli — Click CLI commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from docket.cli import cli


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def docket_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set up a temporary DOCKET_HOME directory with config."""
    home = tmp_path / ".docket"
    home.mkdir()
    tasks_dir = home / "tasks"
    tasks_dir.mkdir()

    config = {
        "state_dir": str(home / "state.db"),
        "tasks_dir": str(tasks_dir),
        "tasks": {},
    }
    (home / "config.yaml").write_text(yaml.dump(config))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return home


class TestCLIHelp:
    def test_root_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "docket" in result.output.lower()

    def test_version(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert "0.1.0" in result.output


class TestListCommand:
    def test_lists_tasks(self, runner: CliRunner, docket_home: Path) -> None:
        # Need to set the config path for load_config.
        config_path = docket_home / "config.yaml"
        # Patch DEFAULT_CONFIG_PATH in config module.
        import docket.config as cfg_mod
        original = cfg_mod.DEFAULT_CONFIG_PATH
        cfg_mod.DEFAULT_CONFIG_PATH = config_path
        try:
            result = runner.invoke(cli, ["list"])
            # May or may not find tasks depending on entry points.
            assert result.exit_code == 0
        finally:
            cfg_mod.DEFAULT_CONFIG_PATH = original

    def test_list_json_mode(self, runner: CliRunner, docket_home: Path) -> None:
        import docket.config as cfg_mod
        original = cfg_mod.DEFAULT_CONFIG_PATH
        cfg_mod.DEFAULT_CONFIG_PATH = docket_home / "config.yaml"
        try:
            result = runner.invoke(cli, ["--json", "list"])
            assert result.exit_code == 0
        finally:
            cfg_mod.DEFAULT_CONFIG_PATH = original


class TestStatusCommand:
    def test_status_no_runs(self, runner: CliRunner, docket_home: Path) -> None:
        import docket.config as cfg_mod
        original = cfg_mod.DEFAULT_CONFIG_PATH
        cfg_mod.DEFAULT_CONFIG_PATH = docket_home / "config.yaml"
        try:
            result = runner.invoke(cli, ["status"])
            assert result.exit_code == 0
            assert "No tasks" in result.output or "[]" in result.output
        finally:
            cfg_mod.DEFAULT_CONFIG_PATH = original

    def test_status_json_no_runs(self, runner: CliRunner, docket_home: Path) -> None:
        import docket.config as cfg_mod
        original = cfg_mod.DEFAULT_CONFIG_PATH
        cfg_mod.DEFAULT_CONFIG_PATH = docket_home / "config.yaml"
        try:
            result = runner.invoke(cli, ["--json", "status"])
            assert result.exit_code == 0
        finally:
            cfg_mod.DEFAULT_CONFIG_PATH = original


class TestDescribeCommand:
    def test_describe_unknown_task(self, runner: CliRunner, docket_home: Path) -> None:
        import docket.config as cfg_mod
        original = cfg_mod.DEFAULT_CONFIG_PATH
        cfg_mod.DEFAULT_CONFIG_PATH = docket_home / "config.yaml"
        try:
            result = runner.invoke(cli, ["describe", "no-such-task"])
            assert result.exit_code != 0
        finally:
            cfg_mod.DEFAULT_CONFIG_PATH = original


class TestDoctorCommand:
    def test_doctor_runs(self, runner: CliRunner, docket_home: Path) -> None:
        import docket.config as cfg_mod
        original = cfg_mod.DEFAULT_CONFIG_PATH
        cfg_mod.DEFAULT_CONFIG_PATH = docket_home / "config.yaml"
        try:
            result = runner.invoke(cli, ["doctor"])
            # Doctor will report status even if some checks fail.
            assert result.exit_code in (0, 1)
        finally:
            cfg_mod.DEFAULT_CONFIG_PATH = original