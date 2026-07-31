"""Tests for docket.state — SQLite state store."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from docket.state import StateError, StateStore


class TestStateStore:
    def test_record_and_get(self, state_path: Path) -> None:
        store = StateStore(state_path)
        run = store.record("backup", exit_code=0, summary="success", details={"files": 3})
        assert run["run_id"]
        assert run["status"] == "succeeded"
        assert run["duration_seconds"] is not None
        rec = store.get("backup")
        assert rec is not None
        assert rec["task_name"] == "backup"
        assert rec["run_id"] == run["run_id"]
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
        first = store.record("backup", exit_code=0, summary="first run")
        second = store.record("backup", exit_code=1, summary="second run")
        rec = store.get("backup")
        assert rec is not None
        assert rec["summary"] == "second run"
        assert rec["exit_code"] == 1
        assert rec["run_id"] == second["run_id"]
        assert first["run_id"] != second["run_id"]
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

    def test_record_keeps_history(self, state_path: Path) -> None:
        store = StateStore(state_path)
        first = store.record("backup", exit_code=0, summary="first")
        second = store.record("backup", exit_code=1, summary="second")

        runs = store.list_runs("backup")
        assert len(runs) == 2
        assert {r["run_id"] for r in runs} == {first["run_id"], second["run_id"]}
        assert store.get_run(first["run_id"]) == first
        store.close()

    def test_duration_stats(self, state_path: Path) -> None:
        store = StateStore(state_path)
        store.record(
            "backup",
            exit_code=0,
            summary="one",
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:10+00:00",
        )
        store.record(
            "backup",
            exit_code=0,
            summary="two",
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:20+00:00",
        )

        stats = store.duration_stats("backup")
        assert stats["sample_size"] == 2
        assert stats["median_seconds"] == 15.0
        assert stats["p90_seconds"] == 19.0
        store.close()

    def test_start_update_complete_run(self, state_path: Path) -> None:
        store = StateStore(state_path)
        started = store.start_run("backup", dry_run=False)
        assert started["status"] == "running"
        assert started["finished_at"] is None
        assert started["exit_code"] is None

        updated = store.update_run(
            started["run_id"],
            summary="running in background",
            details={"pid": 123},
        )
        assert updated["summary"] == "running in background"
        assert updated["details"] == {"pid": 123}

        completed = store.complete_run(
            started["run_id"],
            exit_code=0,
            summary="done",
            details={"files": 1},
        )
        assert completed["run_id"] == started["run_id"]
        assert completed["status"] == "succeeded"
        assert completed["summary"] == "done"
        assert completed["details"] == {"pid": 123, "files": 1}
        assert completed["duration_seconds"] is not None

        latest = store.get("backup")
        assert latest is not None
        assert latest["run_id"] == started["run_id"]
        store.close()

    def test_add_and_list_events(self, state_path: Path) -> None:
        store = StateStore(state_path)
        run = store.record("fetch-data", exit_code=0, summary="done")

        events = store.add_events(
            run["run_id"],
            [
                {"event": "start", "count": 0},
                {"event": "done", "count": 2},
            ],
        )

        assert [event["event_index"] for event in events] == [1, 2]
        assert events[0]["event_type"] == "start"
        assert events[1]["event"] == {"event": "done", "count": 2}
        assert store.list_events(run["run_id"]) == events
        assert store.list_events(run["run_id"], after_cursor=1) == [events[1]]
        store.close()

    def test_add_events_replace(self, state_path: Path) -> None:
        store = StateStore(state_path)
        run = store.record("fetch-data", exit_code=0, summary="done")

        store.add_events(run["run_id"], [{"event": "old"}])
        events = store.add_events(run["run_id"], [{"event": "new"}], replace=True)

        assert len(events) == 1
        assert events[0]["event_index"] == 1
        assert events[0]["event_type"] == "new"
        store.close()

    def test_preview_approval_and_single_use(self, state_path: Path) -> None:
        store = StateStore(state_path)
        preview = store.create_preview(
            task_name="cleanup",
            task_version="2",
            contract_version="docket.task/v1",
            policy_version="site-v3",
            policy_hash="policy-hash",
            policy_decision="approval_required",
            input_hash="input-hash",
            config_hash="config-hash",
            inputs={"path": "<redacted>"},
            effects=[{"type": "filesystem", "target": "/safe/file"}],
            preview_result={"ok": True, "dry_run": True},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        approved = store.approve_preview(preview["preview_id"], approved_by="operator:alice")
        assert approved["approved_by"] == "operator:alice"
        assert approved["approved_at"]

        used = store.mark_preview_used(preview["preview_id"], run_id="run-1")
        assert used["run_id"] == "run-1"
        assert used["used_at"]
        with pytest.raises(StateError, match="already used"):
            store.mark_preview_used(preview["preview_id"], run_id="run-2")
        store.close()

    def test_expired_or_denied_preview_cannot_be_approved(self, state_path: Path) -> None:
        store = StateStore(state_path)
        denied = store.create_preview(
            task_name="blocked",
            task_version="1",
            contract_version="docket.task/v1",
            policy_version="site-v1",
            policy_hash="policy-hash",
            policy_decision="deny",
            input_hash="input-hash",
            config_hash="config-hash",
            inputs={},
            effects=[],
            preview_result={},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        with pytest.raises(StateError, match="denied by policy"):
            store.approve_preview(denied["preview_id"], approved_by="operator:alice")
        store.close()

    def test_receipts_are_hash_chained_and_optionally_signed(self, state_path: Path) -> None:
        store = StateStore(state_path)
        first = store.append_receipt(
            run_id="run-1",
            payload={"task": {"name": "first"}, "result": {"ok": True}},
            signing_key="test-signing-key",
        )
        second = store.append_receipt(
            run_id="run-2",
            payload={"task": {"name": "second"}, "result": {"ok": True}},
            signing_key="test-signing-key",
        )

        assert second["previous_hash"] == first["receipt_hash"]
        assert store.get_receipt(first["receipt_id"]) == first
        assert store.get_receipt("run-2") == second
        assert store.verify_receipt(first["receipt_id"], signing_key="test-signing-key")["ok"]
        assert not store.verify_receipt(first["receipt_id"], signing_key="wrong-key")["ok"]
        store.close()

    def test_receipt_verification_detects_database_tampering(self, state_path: Path) -> None:
        store = StateStore(state_path)
        receipt = store.append_receipt(
            run_id="run-tamper",
            payload={"task": {"name": "original"}},
        )
        conn = store._connect()
        conn.execute(
            "UPDATE audit_receipts SET receipt = ? WHERE receipt_id = ?",
            ('{"task":{"name":"changed"}}', receipt["receipt_id"]),
        )
        conn.commit()

        verification = store.verify_receipt(receipt["receipt_id"])

        assert verification["ok"] is False
        assert verification["checks"]["content_hash"] is False
        store.close()

    def test_async_delegation_is_bound_and_single_use(self, state_path: Path) -> None:
        store = StateStore(state_path)
        run = store.start_run(
            "delegated",
            details={
                "delegation": {
                    "token_hash": "token-hash",
                    "input_hash": "input-hash",
                    "config_hash": "config-hash",
                    "authorization": {"preview_id": "preview-1"},
                }
            },
        )

        delegation = store.consume_delegation(
            run["run_id"],
            task_name="delegated",
            token_hash="token-hash",
            input_hash="input-hash",
            config_hash="config-hash",
        )

        assert delegation["authorization"] == {"preview_id": "preview-1"}
        assert delegation["token_hash"] is None
        assert delegation["consumed_at"]
        with pytest.raises(StateError, match="invalid or already consumed"):
            store.consume_delegation(
                run["run_id"],
                task_name="delegated",
                token_hash="token-hash",
                input_hash="input-hash",
                config_hash="config-hash",
            )
        store.close()
