"""SQLite state store for latest task state and immutable run history."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS task_runs (
    task_name   TEXT PRIMARY KEY,
    run_id      TEXT,
    started_at  TEXT,
    last_run    TEXT NOT NULL,
    duration_seconds REAL,
    exit_code   INTEGER NOT NULL,
    summary     TEXT NOT NULL,
    details     TEXT DEFAULT '{}',
    dry_run     INTEGER NOT NULL DEFAULT 0
)
"""

CREATE_HISTORY_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS task_run_history (
    run_id      TEXT PRIMARY KEY,
    task_name   TEXT NOT NULL,
    status      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    duration_seconds REAL,
    exit_code   INTEGER,
    summary     TEXT NOT NULL DEFAULT '',
    details     TEXT DEFAULT '{}',
    dry_run     INTEGER NOT NULL DEFAULT 0
)
"""

CREATE_HISTORY_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_task_run_history_task_started
ON task_run_history (task_name, started_at DESC)
"""

CREATE_EVENTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS task_run_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    task_name   TEXT NOT NULL,
    event_index INTEGER NOT NULL,
    timestamp   TEXT NOT NULL,
    event_type  TEXT,
    event       TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES task_run_history(run_id)
)
"""

CREATE_EVENTS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_task_run_events_run_index
ON task_run_events (run_id, event_index)
"""

CREATE_PREVIEWS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS task_previews (
    preview_id       TEXT PRIMARY KEY,
    task_name        TEXT NOT NULL,
    task_version     TEXT NOT NULL,
    contract_version TEXT NOT NULL,
    policy_version   TEXT NOT NULL,
    policy_hash      TEXT NOT NULL,
    policy_decision  TEXT NOT NULL,
    input_hash       TEXT NOT NULL,
    config_hash      TEXT NOT NULL,
    inputs           TEXT NOT NULL,
    effects          TEXT NOT NULL,
    preview_result   TEXT NOT NULL,
    requester        TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL,
    expires_at       TEXT NOT NULL,
    approved_at      TEXT,
    approved_by      TEXT,
    approval_kind    TEXT,
    approval_reason  TEXT,
    approval_expires_at TEXT,
    approval_contract_version TEXT,
    approval_scope_hash TEXT,
    approval_signature_algorithm TEXT,
    approval_signature TEXT,
    approval_payload TEXT,
    used_at          TEXT,
    run_id           TEXT
)
"""

CREATE_RECEIPTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS audit_receipts (
    sequence            INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id          TEXT NOT NULL UNIQUE,
    run_id              TEXT NOT NULL UNIQUE,
    previous_hash       TEXT,
    receipt_hash        TEXT NOT NULL UNIQUE,
    signature_algorithm TEXT,
    signature           TEXT,
    created_at          TEXT NOT NULL,
    receipt             TEXT NOT NULL
)
"""


class StateError(Exception):
    """Raised when the state store cannot be initialised or queried."""


class StateStore:
    """SQLite-backed store for latest task state and full run history."""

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
            self._conn.execute(CREATE_HISTORY_TABLE_SQL)
            self._conn.execute(CREATE_HISTORY_INDEX_SQL)
            self._conn.execute(CREATE_EVENTS_TABLE_SQL)
            self._conn.execute(CREATE_EVENTS_INDEX_SQL)
            self._conn.execute(CREATE_PREVIEWS_TABLE_SQL)
            self._conn.execute(CREATE_RECEIPTS_TABLE_SQL)
            self._migrate_latest_table()
            self._migrate_previews_table()
            self._conn.commit()
        except sqlite3.Error as exc:
            raise StateError(f"Cannot open state database {self._db_path}: {exc}") from exc
        return self._conn

    def _migrate_latest_table(self) -> None:
        """Add latest-table columns introduced after the initial schema."""
        assert self._conn is not None
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(task_runs)").fetchall()
        }
        migrations = {
            "run_id": "ALTER TABLE task_runs ADD COLUMN run_id TEXT",
            "started_at": "ALTER TABLE task_runs ADD COLUMN started_at TEXT",
            "duration_seconds": "ALTER TABLE task_runs ADD COLUMN duration_seconds REAL",
        }
        for column, sql in migrations.items():
            if column not in columns:
                self._conn.execute(sql)

    def _migrate_previews_table(self) -> None:
        """Add delegated-approval columns without invalidating old previews."""
        assert self._conn is not None
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(task_previews)").fetchall()
        }
        migrations = {
            "requester": (
                "ALTER TABLE task_previews ADD COLUMN requester TEXT NOT NULL DEFAULT '{}'"
            ),
            "approval_kind": "ALTER TABLE task_previews ADD COLUMN approval_kind TEXT",
            "approval_reason": "ALTER TABLE task_previews ADD COLUMN approval_reason TEXT",
            "approval_expires_at": (
                "ALTER TABLE task_previews ADD COLUMN approval_expires_at TEXT"
            ),
            "approval_contract_version": (
                "ALTER TABLE task_previews ADD COLUMN approval_contract_version TEXT"
            ),
            "approval_scope_hash": (
                "ALTER TABLE task_previews ADD COLUMN approval_scope_hash TEXT"
            ),
            "approval_signature_algorithm": (
                "ALTER TABLE task_previews ADD COLUMN approval_signature_algorithm TEXT"
            ),
            "approval_signature": (
                "ALTER TABLE task_previews ADD COLUMN approval_signature TEXT"
            ),
            "approval_payload": "ALTER TABLE task_previews ADD COLUMN approval_payload TEXT",
        }
        for column, sql in migrations.items():
            if column not in columns:
                self._conn.execute(sql)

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
        *,
        started_at: datetime | str | None = None,
        finished_at: datetime | str | None = None,
        status: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist a task run and update the latest state for the task."""
        conn = self._connect()
        finished_dt = _coerce_datetime(finished_at) or datetime.now(timezone.utc)
        started_dt = _coerce_datetime(started_at) or finished_dt
        duration_seconds = max((finished_dt - started_dt).total_seconds(), 0.0)
        finished = finished_dt.isoformat()
        started = started_dt.isoformat()
        run_id = run_id or _new_run_id(finished_dt)
        run_status = status or ("succeeded" if exit_code in (0, 2) else "failed")
        details_json = json.dumps(details or {})

        conn.execute(
            """
            INSERT INTO task_runs (
                task_name, run_id, started_at, last_run, duration_seconds,
                exit_code, summary, details, dry_run
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_name) DO UPDATE SET
                run_id = excluded.run_id,
                started_at = excluded.started_at,
                last_run = excluded.last_run,
                duration_seconds = excluded.duration_seconds,
                exit_code = excluded.exit_code,
                summary = excluded.summary,
                details = excluded.details,
                dry_run = excluded.dry_run
            """,
            (
                task_name,
                run_id,
                started,
                finished,
                duration_seconds,
                exit_code,
                summary,
                details_json,
                int(dry_run),
            ),
        )
        conn.execute(
            """
            INSERT INTO task_run_history (
                run_id, task_name, status, started_at, finished_at, duration_seconds,
                exit_code, summary, details, dry_run
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                task_name = excluded.task_name,
                status = excluded.status,
                started_at = excluded.started_at,
                finished_at = excluded.finished_at,
                duration_seconds = excluded.duration_seconds,
                exit_code = excluded.exit_code,
                summary = excluded.summary,
                details = excluded.details,
                dry_run = excluded.dry_run
            """,
            (
                run_id,
                task_name,
                run_status,
                started,
                finished,
                duration_seconds,
                exit_code,
                summary,
                details_json,
                int(dry_run),
            ),
        )
        conn.commit()

        rec = self.get_run(run_id)
        assert rec is not None
        return rec

    def start_run(
        self,
        task_name: str,
        *,
        summary: str = "Task started",
        details: dict[str, Any] | None = None,
        dry_run: bool = False,
        started_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Create a running history record without updating latest task state."""
        conn = self._connect()
        started_dt = _coerce_datetime(started_at) or datetime.now(timezone.utc)
        started = started_dt.isoformat()
        run_id = _new_run_id(started_dt)
        conn.execute(
            """
            INSERT INTO task_run_history (
                run_id, task_name, status, started_at, finished_at, duration_seconds,
                exit_code, summary, details, dry_run
            )
            VALUES (?, ?, 'running', ?, NULL, NULL, NULL, ?, ?, ?)
            """,
            (
                run_id,
                task_name,
                started,
                summary,
                json.dumps(details or {}),
                int(dry_run),
            ),
        )
        conn.commit()
        rec = self.get_run(run_id)
        assert rec is not None
        return rec

    def complete_run(
        self,
        run_id: str,
        *,
        exit_code: int,
        summary: str,
        details: dict[str, Any] | None = None,
        dry_run: bool | None = None,
        status: str | None = None,
        finished_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Complete an existing running run and update latest task state."""
        existing = self.get_run(run_id)
        if existing is None:
            raise StateError(f"Unknown run_id: {run_id}")
        merged_details = {**existing["details"], **(details or {})}
        return self.record(
            task_name=existing["task_name"],
            exit_code=exit_code,
            summary=summary,
            details=merged_details,
            dry_run=existing["dry_run"] if dry_run is None else dry_run,
            started_at=existing["started_at"],
            finished_at=finished_at,
            status=status,
            run_id=run_id,
        )

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        summary: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update a non-terminal run record without touching latest task state."""
        existing = self.get_run(run_id)
        if existing is None:
            raise StateError(f"Unknown run_id: {run_id}")

        next_status = status or existing["status"]
        next_summary = summary if summary is not None else existing["summary"]
        next_details = details if details is not None else existing["details"]
        conn = self._connect()
        conn.execute(
            """
            UPDATE task_run_history
            SET status = ?, summary = ?, details = ?
            WHERE run_id = ?
            """,
            (next_status, next_summary, json.dumps(next_details), run_id),
        )
        conn.commit()
        rec = self.get_run(run_id)
        assert rec is not None
        return rec

    def consume_delegation(
        self,
        run_id: str,
        *,
        task_name: str,
        token_hash: str,
        input_hash: str,
        config_hash: str,
    ) -> dict[str, Any]:
        """Atomically consume an exact async-child execution delegation."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT task_name, status, details FROM task_run_history WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise StateError(f"Unknown delegated run_id: {run_id}")
            details = _json_loads(row["details"])
            delegation = details.get("delegation")
            valid = (
                row["task_name"] == task_name
                and row["status"] == "running"
                and isinstance(delegation, dict)
                and isinstance(delegation.get("token_hash"), str)
                and hmac.compare_digest(delegation["token_hash"], token_hash)
                and delegation.get("input_hash") == input_hash
                and delegation.get("config_hash") == config_hash
                and not delegation.get("consumed_at")
            )
            if not valid:
                raise StateError("Async execution delegation is invalid or already consumed")
            delegation["token_hash"] = None
            delegation["consumed_at"] = datetime.now(timezone.utc).isoformat()
            details["delegation"] = delegation
            conn.execute(
                "UPDATE task_run_history SET details = ? WHERE run_id = ?",
                (json.dumps(details), run_id),
            )
            conn.commit()
            return delegation
        except StateError:
            conn.rollback()
            raise
        except sqlite3.Error as exc:
            conn.rollback()
            raise StateError(f"Cannot consume async delegation: {exc}") from exc

    def get(self, task_name: str) -> dict[str, Any] | None:
        """Return the latest run record for *task_name*, or ``None``."""
        conn = self._connect()
        row = conn.execute(
            "SELECT task_name, run_id, started_at, last_run, duration_seconds, "
            "exit_code, summary, details, dry_run "
            "FROM task_runs WHERE task_name = ?",
            (task_name,),
        ).fetchone()
        if row is None:
            return None
        return _latest_row_to_dict(row)

    def list_all(self) -> list[dict[str, Any]]:
        """Return all latest task run records."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT task_name, run_id, started_at, last_run, duration_seconds, "
            "exit_code, summary, details, dry_run "
            "FROM task_runs ORDER BY task_name"
        ).fetchall()
        return [_latest_row_to_dict(r) for r in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Return one historical run by ID."""
        conn = self._connect()
        row = conn.execute(
            """
            SELECT run_id, task_name, status, started_at, finished_at,
                   duration_seconds, exit_code, summary, details, dry_run
            FROM task_run_history
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        return _history_row_to_dict(row)

    def list_runs(self, task_name: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent historical runs, newest first."""
        conn = self._connect()
        safe_limit = max(1, min(int(limit), 500))
        if task_name:
            rows = conn.execute(
                """
                SELECT run_id, task_name, status, started_at, finished_at,
                       duration_seconds, exit_code, summary, details, dry_run
                FROM task_run_history
                WHERE task_name = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (task_name, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT run_id, task_name, status, started_at, finished_at,
                       duration_seconds, exit_code, summary, details, dry_run
                FROM task_run_history
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [_history_row_to_dict(r) for r in rows]

    def duration_stats(self, task_name: str, limit: int = 20) -> dict[str, Any]:
        """Return simple historical duration stats for successful real runs."""
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT duration_seconds
            FROM task_run_history
            WHERE task_name = ?
              AND status = 'succeeded'
              AND dry_run = 0
              AND duration_seconds IS NOT NULL
            ORDER BY started_at DESC
            LIMIT ?
            """,
            (task_name, max(1, min(int(limit), 500))),
        ).fetchall()
        durations = sorted(float(r["duration_seconds"]) for r in rows)
        if not durations:
            return {"sample_size": 0}
        return {
            "sample_size": len(durations),
            "median_seconds": _percentile(durations, 0.5),
            "p90_seconds": _percentile(durations, 0.9),
            "average_seconds": round(sum(durations) / len(durations), 3),
        }

    def add_events(
        self,
        run_id: str,
        events: list[dict[str, Any]],
        *,
        replace: bool = False,
    ) -> list[dict[str, Any]]:
        """Append structured JSONL-style events for a historical run."""
        if not events:
            return []
        run = self.get_run(run_id)
        if run is None:
            raise StateError(f"Unknown run_id: {run_id}")

        conn = self._connect()
        if replace:
            conn.execute("DELETE FROM task_run_events WHERE run_id = ?", (run_id,))
            next_index = 1
        else:
            row = conn.execute(
                "SELECT COALESCE(MAX(event_index), 0) AS max_index "
                "FROM task_run_events WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            next_index = int(row["max_index"]) + 1

        timestamp = datetime.now(timezone.utc).isoformat()
        rows = []
        for offset, event in enumerate(events):
            event_index = next_index + offset
            event_type = event.get("event") or event.get("type") or event.get("status")
            rows.append(
                (
                    run_id,
                    run["task_name"],
                    event_index,
                    str(event.get("timestamp", timestamp)),
                    str(event_type) if event_type is not None else None,
                    json.dumps(event),
                )
            )
        conn.executemany(
            """
            INSERT INTO task_run_events (
                run_id, task_name, event_index, timestamp, event_type, event
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        return self.list_events(run_id)

    def list_events(
        self,
        run_id: str,
        limit: int = 500,
        *,
        after_cursor: int = 0,
    ) -> list[dict[str, Any]]:
        """Return events after a resumable event-index cursor."""
        conn = self._connect()
        safe_limit = max(1, min(int(limit), 5000))
        rows = conn.execute(
            """
            SELECT run_id, task_name, event_index, timestamp, event_type, event
            FROM task_run_events
            WHERE run_id = ? AND event_index > ?
            ORDER BY event_index
            LIMIT ?
            """,
            (run_id, max(0, int(after_cursor)), safe_limit),
        ).fetchall()
        return [_event_row_to_dict(row) for row in rows]

    def delete(self, task_name: str) -> bool:
        """Delete a task's latest run record. Returns True if a row was removed."""
        conn = self._connect()
        cursor = conn.execute("DELETE FROM task_runs WHERE task_name = ?", (task_name,))
        conn.commit()
        return cursor.rowcount > 0

    def create_preview(
        self,
        *,
        task_name: str,
        task_version: str,
        contract_version: str,
        policy_version: str,
        policy_hash: str,
        policy_decision: str,
        input_hash: str,
        config_hash: str,
        inputs: dict[str, Any],
        effects: list[dict[str, Any]],
        preview_result: dict[str, Any],
        requester: dict[str, Any] | None = None,
        expires_at: datetime | str,
    ) -> dict[str, Any]:
        """Create and return an approval-bound preview record."""
        conn = self._connect()
        created = datetime.now(timezone.utc)
        expiry = _coerce_datetime(expires_at)
        if expiry is None or expiry <= created:
            raise StateError("Preview expiry must be in the future")
        preview_id = f"preview-{uuid.uuid4().hex}"
        conn.execute(
            """
            INSERT INTO task_previews (
                preview_id, task_name, task_version, contract_version,
                policy_version, policy_hash, policy_decision, input_hash,
                config_hash, inputs, effects, preview_result, requester,
                created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                preview_id,
                task_name,
                task_version,
                contract_version,
                policy_version,
                policy_hash,
                policy_decision,
                input_hash,
                config_hash,
                json.dumps(inputs),
                json.dumps(effects),
                json.dumps(preview_result),
                json.dumps(requester or {}),
                created.isoformat(),
                expiry.isoformat(),
            ),
        )
        conn.commit()
        preview = self.get_preview(preview_id)
        assert preview is not None
        return preview

    def get_preview(self, preview_id: str) -> dict[str, Any] | None:
        """Return one preview and its approval/consumption state."""
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM task_previews WHERE preview_id = ?",
            (preview_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        for key in ("inputs", "effects", "preview_result", "requester"):
            result[key] = json.loads(result[key] or "{}")
        if result.get("approval_payload"):
            result["approval_payload"] = json.loads(result["approval_payload"])
        result["expired"] = _coerce_datetime(result["expires_at"]) <= datetime.now(timezone.utc)
        return result

    def approve_preview(self, preview_id: str, *, approved_by: str) -> dict[str, Any]:
        """Approve an unexpired, non-denied preview."""
        preview = self.get_preview(preview_id)
        if preview is None:
            raise StateError(f"Unknown preview_id: {preview_id}")
        if preview["expired"]:
            raise StateError(f"Preview '{preview_id}' has expired")
        if preview["policy_decision"] == "deny":
            raise StateError(f"Preview '{preview_id}' was denied by policy")
        if preview["used_at"]:
            raise StateError(f"Preview '{preview_id}' has already been used")
        if not approved_by.strip():
            raise StateError("approved_by must be non-empty")
        conn = self._connect()
        cursor = conn.execute(
            """
            UPDATE task_previews
            SET approved_at = ?, approved_by = ?, approval_kind = 'operator'
            WHERE preview_id = ? AND approved_at IS NULL AND used_at IS NULL
            """,
            (datetime.now(timezone.utc).isoformat(), approved_by, preview_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise StateError(f"Preview '{preview_id}' is already approved or used")
        conn.commit()
        approved = self.get_preview(preview_id)
        assert approved is not None
        return approved

    def approve_preview_as_agent(
        self,
        preview_id: str,
        *,
        approved_by: str,
        approval: dict[str, Any],
    ) -> dict[str, Any]:
        """Atomically store a signed delegated approval."""
        preview = self.get_preview(preview_id)
        if preview is None:
            raise StateError(f"Unknown preview_id: {preview_id}")
        if preview["expired"]:
            raise StateError(f"Preview '{preview_id}' has expired")
        if preview["policy_decision"] == "deny":
            raise StateError(f"Preview '{preview_id}' was denied by policy")
        if preview["used_at"]:
            raise StateError(f"Preview '{preview_id}' has already been used")
        payload = approval["payload"]
        conn = self._connect()
        cursor = conn.execute(
            """
            UPDATE task_previews
            SET approved_at = ?, approved_by = ?, approval_kind = 'agent',
                approval_reason = ?, approval_expires_at = ?,
                approval_contract_version = ?, approval_scope_hash = ?,
                approval_signature_algorithm = ?, approval_signature = ?,
                approval_payload = ?
            WHERE preview_id = ? AND approved_at IS NULL AND used_at IS NULL
            """,
            (
                payload["approved_at"],
                approved_by,
                payload["reason"],
                payload["expires_at"],
                payload["approval_contract_version"],
                payload["scope_hash"],
                approval["signature_algorithm"],
                approval["signature"],
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                preview_id,
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise StateError(f"Preview '{preview_id}' is already approved or used")
        conn.commit()
        approved = self.get_preview(preview_id)
        assert approved is not None
        return approved

    def mark_preview_used(self, preview_id: str, *, run_id: str | None = None) -> dict[str, Any]:
        """Atomically consume a preview once execution has been accepted."""
        conn = self._connect()
        cursor = conn.execute(
            """
            UPDATE task_previews
            SET used_at = ?, run_id = ?
            WHERE preview_id = ? AND used_at IS NULL
            """,
            (datetime.now(timezone.utc).isoformat(), run_id, preview_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise StateError(f"Preview '{preview_id}' is missing or already used")
        conn.commit()
        used = self.get_preview(preview_id)
        assert used is not None
        return used

    def append_receipt(
        self,
        *,
        run_id: str,
        payload: dict[str, Any],
        signing_key: str | None = None,
    ) -> dict[str, Any]:
        """Append one immutable hash-chained receipt for a completed run."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT receipt FROM audit_receipts WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is not None:
                conn.rollback()
                loaded = json.loads(existing["receipt"])
                return loaded
            previous = conn.execute(
                "SELECT sequence, receipt_hash FROM audit_receipts ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            sequence = int(previous["sequence"]) + 1 if previous else 1
            previous_hash = str(previous["receipt_hash"]) if previous else None
            receipt_id = f"receipt-{uuid.uuid4().hex}"
            created_at = datetime.now(timezone.utc).isoformat()
            receipt = {
                "receipt_contract_version": "docket.receipt/v1",
                "receipt_id": receipt_id,
                "sequence": sequence,
                "run_id": run_id,
                "previous_hash": previous_hash,
                "created_at": created_at,
                **payload,
            }
            canonical = json.dumps(
                receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            receipt_hash = hashlib.sha256(canonical).hexdigest()
            algorithm = "hmac-sha256" if signing_key else None
            signature = (
                hmac.new(signing_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
                if signing_key
                else None
            )
            stored = {
                **receipt,
                "receipt_hash": receipt_hash,
                "signature_algorithm": algorithm,
                "signature": signature,
            }
            conn.execute(
                """
                INSERT INTO audit_receipts (
                    sequence, receipt_id, run_id, previous_hash, receipt_hash,
                    signature_algorithm, signature, created_at, receipt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sequence,
                    receipt_id,
                    run_id,
                    previous_hash,
                    receipt_hash,
                    algorithm,
                    signature,
                    created_at,
                    json.dumps(stored),
                ),
            )
            conn.commit()
            return stored
        except sqlite3.Error as exc:
            conn.rollback()
            raise StateError(f"Cannot append receipt: {exc}") from exc

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        """Return a receipt by receipt ID or run ID."""
        conn = self._connect()
        row = conn.execute(
            "SELECT receipt FROM audit_receipts WHERE receipt_id = ? OR run_id = ?",
            (receipt_id, receipt_id),
        ).fetchone()
        return json.loads(row["receipt"]) if row else None

    def verify_receipt(
        self,
        receipt_id: str,
        *,
        signing_key: str | None = None,
    ) -> dict[str, Any]:
        """Verify content hash, chain predecessor, and optional HMAC signature."""
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM audit_receipts WHERE receipt_id = ? OR run_id = ?",
            (receipt_id, receipt_id),
        ).fetchone()
        if row is None:
            raise StateError(f"Unknown receipt or run ID: {receipt_id}")
        stored = json.loads(row["receipt"])
        unsigned = {
            key: value
            for key, value in stored.items()
            if key not in {"receipt_hash", "signature_algorithm", "signature"}
        }
        canonical = json.dumps(
            unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        expected_hash = hashlib.sha256(canonical).hexdigest()
        checks: dict[str, bool] = {
            "content_hash": hmac.compare_digest(expected_hash, str(row["receipt_hash"])),
            "stored_hash": stored.get("receipt_hash") == row["receipt_hash"],
        }
        if row["previous_hash"] is None:
            checks["chain"] = int(row["sequence"]) == 1
        else:
            previous = conn.execute(
                "SELECT receipt_hash FROM audit_receipts WHERE sequence = ?",
                (int(row["sequence"]) - 1,),
            ).fetchone()
            checks["chain"] = (
                previous is not None
                and previous["receipt_hash"] == row["previous_hash"]
                and stored.get("previous_hash") == row["previous_hash"]
            )
        if row["signature_algorithm"]:
            if signing_key:
                expected_signature = hmac.new(
                    signing_key.encode("utf-8"), canonical, hashlib.sha256
                ).hexdigest()
                checks["signature"] = hmac.compare_digest(
                    expected_signature, str(row["signature"])
                )
            else:
                checks["signature"] = False
        return {
            "ok": all(checks.values()),
            "receipt_id": row["receipt_id"],
            "run_id": row["run_id"],
            "checks": checks,
            "receipt_hash": row["receipt_hash"],
            "signature_algorithm": row["signature_algorithm"],
        }


def _new_run_id(dt: datetime) -> str:
    stamp = dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def _coerce_datetime(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _json_loads(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    loaded = json.loads(value)
    return loaded if isinstance(loaded, dict) else {"value": loaded}


def _latest_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_name": row["task_name"],
        "run_id": row["run_id"],
        "started_at": row["started_at"],
        "last_run": row["last_run"],
        "duration_seconds": row["duration_seconds"],
        "exit_code": row["exit_code"],
        "summary": row["summary"],
        "details": _json_loads(row["details"]),
        "dry_run": bool(row["dry_run"]),
    }


def _history_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    details = _json_loads(row["details"])
    delegation = details.get("delegation")
    if isinstance(delegation, dict):
        delegation = {key: value for key, value in delegation.items() if key != "token_hash"}
        details["delegation"] = delegation
    return {
        "run_id": row["run_id"],
        "task_name": row["task_name"],
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "duration_seconds": row["duration_seconds"],
        "exit_code": row["exit_code"],
        "summary": row["summary"],
        "details": details,
        "dry_run": bool(row["dry_run"]),
    }


def _event_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "run_id": row["run_id"],
        "task_name": row["task_name"],
        "event_index": row["event_index"],
        "timestamp": row["timestamp"],
        "event_type": row["event_type"],
        "event": _json_loads(row["event"]),
    }


def _percentile(values: list[float], percentile: float) -> float:
    if len(values) == 1:
        return round(values[0], 3)
    index = (len(values) - 1) * percentile
    lower = int(index)
    upper = min(lower + 1, len(values) - 1)
    weight = index - lower
    result = values[lower] * (1 - weight) + values[upper] * weight
    return round(result, 3)
