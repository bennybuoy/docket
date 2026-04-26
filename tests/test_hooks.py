"""Tests for docket.hooks — notification hook execution."""

from __future__ import annotations

import os
from typing import Any

import pytest

from docket.hooks import Hooks


class TestSingleCommandHook:
    """A single string under on_success / on_failure."""

    def test_on_success_runs(self) -> None:
        cfg: dict[str, Any] = {"on_success": "echo hello"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 1
        cmd, ec, stdout, stderr = results[0]
        assert ec == 0
        assert "hello" in stdout

    def test_on_failure_runs(self) -> None:
        cfg: dict[str, Any] = {"on_failure": "echo oops"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_failure")
        assert len(results) == 1
        cmd, ec, stdout, stderr = results[0]
        assert ec == 0
        assert "oops" in stdout

    def test_failing_hook_still_returns(self) -> None:
        cfg: dict[str, Any] = {"on_success": "false"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 1
        cmd, ec, stdout, stderr = results[0]
        assert ec != 0


class TestListOfCommands:
    """on_success / on_failure can be a list of strings."""

    def test_list_of_commands(self) -> None:
        cfg: dict[str, Any] = {
            "on_success": [
                "echo first",
                "echo second",
            ],
        }
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 2
        assert results[0][2].strip() == "first"   # stdout of first
        assert results[1][2].strip() == "second"  # stdout of second

    def test_list_with_mixed_exit_codes(self) -> None:
        cfg: dict[str, Any] = {
            "on_failure": [
                "echo ok",
                "false",
                "echo still-runs",
            ],
        }
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_failure")
        assert len(results) == 3
        assert results[0][1] == 0
        assert results[1][1] != 0
        assert results[2][1] == 0
        # Non-blocking: later hooks still execute after a failure.
        assert "still-runs" in results[2][2]


class TestTimeout:
    """Hook commands that exceed the 30s timeout."""

    def test_timeout_returns_negative_exit_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Use a very short sleep to keep tests fast — but patch the timeout
        # down to 0.5s so a 2s sleep triggers it.
        monkeypatch.setattr(Hooks, "TIMEOUT", 0.5)
        cfg: dict[str, Any] = {"on_success": "sleep 2"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 1
        cmd, ec, stdout, stderr = results[0]
        assert ec == -1
        assert "timed out" in stderr.lower()


class TestNonExistentCommand:
    """Hook referencing a command that doesn't exist."""

    def test_nonexistent_command(self) -> None:
        cfg: dict[str, Any] = {"on_success": "no-such-command-xyz-123"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 1
        cmd, ec, stdout, stderr = results[0]
        # shell returns 127 for command not found
        assert ec == 127


class TestVariableExpansion:
    """Environment variable expansion in hook commands."""

    def test_env_var_expansion(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DOCKET_TEST_VAR", "expanded_value")
        cfg: dict[str, Any] = {"on_success": "echo $DOCKET_TEST_VAR"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 1
        cmd, ec, stdout, stderr = results[0]
        assert ec == 0
        assert "expanded_value" in stdout


class TestNoHooks:
    """When no hooks are configured."""

    def test_missing_on_success(self) -> None:
        hooks = Hooks({})
        assert hooks.run_hooks("on_success") == []

    def test_missing_on_failure(self) -> None:
        hooks = Hooks({})
        assert hooks.run_hooks("on_failure") == []

    def test_unknown_hook_type(self) -> None:
        hooks = Hooks({"on_success": "echo hi"})
        assert hooks.run_hooks("on_whatever") == []


class TestHookFailureDoesNotAffectResult:
    """Hook failures are non-blocking — they return results but don't raise."""

    def test_hook_error_returns_list(self) -> None:
        # Even a totally broken hook returns a tuple, not an exception.
        cfg: dict[str, Any] = {"on_success": "exit 42"}
        hooks = Hooks(cfg)
        results = hooks.run_hooks("on_success")
        assert len(results) == 1
        assert results[0][1] == 42