"""Notification hooks — run shell commands on task success or failure."""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Any

logger = logging.getLogger("docket.hooks")


class Hooks:
    """Execute notification hooks (shell commands) after task runs.

    Hooks are configured per-task under ``on_success`` / ``on_failure`` keys
    in ``~/.docket/config.yaml``.  Each hook can be a single shell command
    string or a list of strings.

    Hook execution is *non-blocking*: a failing hook never changes the
    task's own result.  All results are captured and returned for
    debugging / JSON reporting.
    """

    TIMEOUT = 30  # seconds per command

    def __init__(self, task_config: dict[str, Any]) -> None:
        self._on_success = task_config.get("on_success")
        self._on_failure = task_config.get("on_failure")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_hooks(self, hook_type: str, result: Any = None) -> list[tuple[str, int, str, str]]:
        """Run hooks for the given *hook_type* (``"on_success"`` or ``"on_failure"``).

        Returns a list of ``(command, exit_code, stdout, stderr)`` tuples,
        one per hook command that was executed.
        """
        commands = self._get_commands(hook_type)
        if not commands:
            return []

        logger.info("Running %d %s hook(s)", len(commands), hook_type)
        outcomes: list[tuple[str, int, str, str]] = []

        for cmd in commands:
            outcomes.append(self._run_one(cmd))

        return outcomes

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _get_commands(self, hook_type: str) -> list[str]:
        """Return the list of commands for *hook_type*, normalising single
        string vs. list-of-strings.
        """
        raw: str | list[str] | None
        if hook_type == "on_success":
            raw = self._on_success
        elif hook_type == "on_failure":
            raw = self._on_failure
        else:
            logger.warning("Unknown hook type: %s", hook_type)
            return []

        if raw is None:
            return []
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, list):
            return [str(c) for c in raw]
        logger.warning(
            "Hook value for %s must be str or list, got %s", hook_type, type(raw).__name__
        )
        return []

    @staticmethod
    def _run_one(command: str) -> tuple[str, int, str, str]:
        """Execute a single shell command with a timeout.

        Returns ``(command, exit_code, stdout, stderr)``.
        On timeout, exit_code is ``-1`` and stderr includes a message.
        On other errors (command not found, etc.), exit_code is the OS
        error number or ``-2``.
        """
        # Security note: we use shell=True to allow pipes/redirects in hook
        # commands. Environment variable expansion is intentional (e.g. $TASK_NAME)
        # but means that commands sourcing from untrusted YAML are effectively
        # arbitrary shell execution. Hook commands should only come from config
        # files the operator controls.
        expanded = os.path.expandvars(command)
        try:
            proc = subprocess.run(
                expanded,
                shell=True,
                capture_output=True,
                text=True,
                timeout=Hooks.TIMEOUT,
            )
            exit_code = proc.returncode
            stdout = proc.stdout
            stderr = proc.stderr

            if exit_code == 0:
                logger.info("Hook succeeded: %s", command)
            else:
                logger.warning("Hook exited %d: %s", exit_code, command)

        except subprocess.TimeoutExpired:
            exit_code = -1
            stdout = ""
            stderr = f"Hook timed out after {Hooks.TIMEOUT}s"
            logger.error("Hook timed out: %s", command)

        except Exception as exc:  # noqa: BLE001 — broad catch is intentional
            exit_code = -2
            stdout = ""
            stderr = str(exc)
            logger.error("Hook error: %s — %s", command, exc)

        return (command, exit_code, stdout.strip(), stderr.strip())
