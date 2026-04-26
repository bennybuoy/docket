"""Tests for docket.state — SQLite state store."""

from __future__ import annotations

from pathlib import Path

import pytest

from docket.state import StateError, StateStore


class TestStateStore:
    def test_record_and_get(self, state_path: Path) -> None:
        store = StateStore(state_path)
        store.record("backup", exit_code=0, summary="success", details={"files": 3})
        rec = store.get("backup")
        assert rec is not None
        assert rec["task_name"] == "backup"
        assert rec["exit_code"] == 0
        assert rec["summary"] == "success"
        assert rec["details"] == {"files": 3}
        assert not rec["dry_run"]
        store.close()

    def test_record_dry_run(self, state_path: Path) -> None:
        store = StateStore(state_path)
        store.record("backup", exit_code=2, summary="would backup", dry_run=True)
        rec = store.get("backup")
        assert rec is not None
        assert rec["dry_run"] is True
        assert rec["exit_code"] == 2
        store.close()

    def test_record_upserts(self, state_path: Path) -> None:
        store = StateStore(state_path)
        store.record("backup", exit_code=0, summary="first run")
        store.record("backup", exit_code=1, summary="second run")
        rec = store.get("backup")
        assert rec is not None
        assert rec["summary"] == "second run"
        assert rec["exit_code"] == 1
        store.close()

    def test_get_missing_task(self, state_path: Path) -> None:
        store = StateStore(state_path)
        assert store.get("nonexistent") is None
        store.close()

    def test_list_all(self, state_path: Path) -> None:
        store = StateStore(state_path)
        store.record("backup", exit_code=0, summary="ok")
        store.record("health-check", exit_code=0, summary="healthy")
        records = store.list_all()
        assert len(records) == 2
        names = {r["task_name"] for r in records}
        assert "backup" in names
        assert "health-check" in names
        store.close()

    def test_list_all_empty(self, state_path: Path) -> None:
        store = StateStore(state_path)
        assert store.list_all() == []
        store.close()

    def test_delete(self, state_path: Path) -> None:
        store = StateStore(state_path)
        store.record("backup", exit_code=0, summary="ok")
        assert store.delete("backup") is True
        assert store.get("backup") is None
        store.close()

    def test_delete_missing(self, state_path: Path) -> None:
        store = StateStore(state_path)
        assert store.delete("nonexistent") is False
        store.close()

    def test_creates_parent_directories(self, tmp_path: Path) -> None:
        db_path = tmp_path / "nested" / "dir" / "state.db"
        store = StateStore(db_path)
        store.record("test", exit_code=0, summary="created dirs")
        rec = store.get("test")
        assert rec is not None
        store.close()

    def test_record_with_details(self, state_path: Path) -> None:
        store = StateStore(state_path)
        details = {"duration_s": 42.5, "files_synced": 100}
        store.record("backup", exit_code=0, summary="synced", details=details)
        rec = store.get("backup")
        assert rec is not None
        assert rec["details"]["duration_s"] == 42.5
        assert rec["details"]["files_synced"] == 100
        store.close()

    def test_last_run_is_iso_format(self, state_path: Path) -> None:
        from datetime import datetime

        store = StateStore(state_path)
        store.record("backup", exit_code=0, summary="ok")
        rec = store.get("backup")
        assert rec is not None
        # Should parse as a valid datetime.
        dt = datetime.fromisoformat(rec["last_run"])
        assert dt.tzinfo is not None
        store.close()