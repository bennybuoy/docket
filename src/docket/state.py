"""SQLite state store — tracks last run time, exit code, and summary per task."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS task_runs (
    task_name   TEXT PRIMARY KEY,
    last_run    TEXT NOT NULL,
    exit_code   INTEGER NOT NULL,
    summary     TEXT NOT NULL,
    details     TEXT DEFAULT '{}',
    dry_run     INTEGER NOT NULL DEFAULT 0
)
"""


class StateError(Exception):
    """Raised when the state store cannot be initialised or queried."""


class StateStore:
    """Tiny SQLite-backed store for per-task run history.

    Only the *latest* run is kept per task (upsert semantics).
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._db_path))
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(CREATE_TABLE_SQL)
            self._conn.commit()
        except sqlite3.Error as exc:
            raise StateError(f"Cannot open state database {self._db_path}: {exc}") from exc
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> StateStore:
        self._connect()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def record(
        self,
        task_name: str,
        exit_code: int,
        summary: str,
        details: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> None:
        """Persist the outcome of a task run, replacing any prior record."""
        conn = self._connect()
        now = datetime.now(timezone.utc).isoformat()
        details_json = json.dumps(details or {})
        conn.execute(
            """
            INSERT INTO task_runs (task_name, last_run, exit_code, summary, details, dry_run)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_name) DO UPDATE SET
                last_run = excluded.last_run,
                exit_code = excluded.exit_code,
                summary = excluded.summary,
                details = excluded.details,
                dry_run = excluded.dry_run
            """,
            (task_name, now, exit_code, summary, details_json, int(dry_run)),
        )
        conn.commit()

    def get(self, task_name: str) -> dict[str, Any] | None:
        """Return the latest run record for *task_name*, or ``None``."""
        conn = self._connect()
        row = conn.execute(
            "SELECT task_name, last_run, exit_code, summary, details, dry_run "
            "FROM task_runs WHERE task_name = ?",
            (task_name,),
        ).fetchone()
        if row is None:
            return None
        return {
            "task_name": row["task_name"],
            "last_run": row["last_run"],
            "exit_code": row["exit_code"],
            "summary": row["summary"],
            "details": json.loads(row["details"]),
            "dry_run": bool(row["dry_run"]),
        }

    def list_all(self) -> list[dict[str, Any]]:
        """Return all stored task run records."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT task_name, last_run, exit_code, summary, details, dry_run "
            "FROM task_runs ORDER BY task_name"
        ).fetchall()
        return [
            {
                "task_name": r["task_name"],
                "last_run": r["last_run"],
                "exit_code": r["exit_code"],
                "summary": r["summary"],
                "details": json.loads(r["details"]),
                "dry_run": bool(r["dry_run"]),
            }
            for r in rows
        ]

    def delete(self, task_name: str) -> bool:
        """Delete a task's run record.  Returns True if a row was removed."""
        conn = self._connect()
        cursor = conn.execute("DELETE FROM task_runs WHERE task_name = ?", (task_name,))
        conn.commit()
        return cursor.rowcount > 0
