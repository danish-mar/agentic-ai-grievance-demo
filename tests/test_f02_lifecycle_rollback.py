from __future__ import annotations

from pathlib import Path

import pytest

from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider


class _FailOnSqlConn:
    """Thin proxy around a real sqlite3.Connection that raises on a target SQL substring."""

    def __init__(self, real_conn, fail_substring: str) -> None:
        self._real = real_conn
        self._fail_substring = fail_substring
        self.rollback_calls = 0

    def execute(self, sql: str, *args, **kwargs):
        if self._fail_substring in sql:
            raise RuntimeError(f"injected failure on: {self._fail_substring}")
        return self._real.execute(sql, *args, **kwargs)

    def rollback(self) -> None:
        self.rollback_calls += 1
        self._real.rollback()

    def __getattr__(self, name: str):
        return getattr(self._real, name)


def _seed_db(tmp_path: Path) -> tuple[GrievanceDB, str, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    csv_dir = Settings.from_env().csv_dir
    if not (csv_dir / "grievance_category_master.csv").is_file():
        csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    db = GrievanceDB(tmp_path / "f02.db", embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(csv_dir)
    cats = db.get_categories()
    routine_cat = next(c for c in cats if not c["sensitive"] and not c["identity_hiding"] and c["auto_resolution_allowed"])
    dept = db.get_department(routine_cat["responsible_department_id"])
    assert dept is not None
    other_dept = next(d for d in db.list_departments() if d["department_id"] != dept["department_id"])

    saved = db.save_ticket_bundle(
        grievance_id="GRV-F02-01",
        raw_text="Broken streetlight on lane 4.",
        normalized_text="Broken streetlight on lane 4.",
        masked_text="Broken streetlight on lane 4.",
        language="en",
        intake_channel="TEST",
        category=routine_cat,
        department=dept,
        taluka="Nanded",
        locality="Lane 4",
        decision="AUTO_RESOLVED",
        priority="MEDIUM",
        urgency="MEDIUM",
        affected_scope="INDIVIDUAL",
        sentiment="CALM",
        confidence=0.95,
        ai_summary="Streetlight issue.",
        policy_reasons=["ROUTINE_PASS"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW",
        sla_risk_reason="ok",
        sla_alert=False,
        resolution_text="Work order WO-GRV-F02-01 dispatched.",
        audit_reasoning="seed",
        total_latency_ms=10.0,
    )
    return db, saved["grievance_id"], other_dept["department_id"]


def test_f02_officer_assign_rolls_back_on_audit_failure(tmp_path: Path) -> None:
    db, gid, other_dept_id = _seed_db(tmp_path)
    try:
        before = db.get_grievance(gid)
        assert before is not None
        real_conn = db.conn
        proxy = _FailOnSqlConn(real_conn, "INSERT INTO audit_logs")
        db.conn = proxy  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="injected failure"):
            db.officer_assign(gid, other_dept_id, "New Officer", officer_id="alice")
        assert proxy.rollback_calls == 1
        assert not real_conn.in_transaction
        db.conn = real_conn
        after = db.get_grievance(gid)
        assert after is not None
        assert after["department_id"] == before["department_id"]
        assert after["assignee"] == before["assignee"]
        assert len(after["audit_logs"]) == len(before["audit_logs"])
    finally:
        db.close()


def test_f02_confirm_grievance_rolls_back_on_audit_failure(tmp_path: Path) -> None:
    db, gid, _ = _seed_db(tmp_path)
    try:
        before = db.get_grievance(gid)
        assert before is not None
        real_conn = db.conn
        proxy = _FailOnSqlConn(real_conn, "INSERT INTO audit_logs")
        db.conn = proxy  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="injected failure"):
            db.confirm_grievance(gid)
        assert proxy.rollback_calls == 1
        assert not real_conn.in_transaction
        db.conn = real_conn
        after = db.get_grievance(gid)
        assert after is not None
        assert after["status"] == before["status"] == "Pending Citizen Confirmation"
        assert after["resolved_at"] is None
        assert len(after["audit_logs"]) == len(before["audit_logs"])
    finally:
        db.close()


def test_f02_dispute_grievance_rolls_back_on_work_order_or_audit_failure(tmp_path: Path) -> None:
    for target in ("INSERT INTO work_orders", "INSERT INTO audit_logs"):
        db, gid, _ = _seed_db(tmp_path / target.replace(" ", "_"))
        try:
            before = db.get_grievance(gid)
            assert before is not None
            wo_before = db.conn.execute("SELECT COUNT(*) FROM work_orders WHERE grievance_id = ?", (gid,)).fetchone()[0]
            real_conn = db.conn
            proxy = _FailOnSqlConn(real_conn, target)
            db.conn = proxy  # type: ignore[assignment]
            with pytest.raises(RuntimeError, match="injected failure"):
                db.dispute_grievance(gid, reason="still broken")
            assert proxy.rollback_calls == 1
            assert not real_conn.in_transaction
            db.conn = real_conn
            after = db.get_grievance(gid)
            assert after is not None
            assert after["status"] == before["status"] == "Pending Citizen Confirmation"
            assert after["disputed"] == 0
            wo_after = db.conn.execute("SELECT COUNT(*) FROM work_orders WHERE grievance_id = ?", (gid,)).fetchone()[0]
            assert wo_after == wo_before
        finally:
            db.close()


def test_f02_officer_update_status_rolls_back_on_audit_or_fanout_failure(tmp_path: Path) -> None:
    db, gid, _ = _seed_db(tmp_path)
    try:
        # Attach to an APPROVED incident group so fan-out notification INSERT executes.
        db.conn.execute(
            "INSERT INTO incident_groups (group_id, category_id, broad_locality, status, created_at) VALUES ('GRP-F02', 'C001', 'Lane 4', 'APPROVED', '2026-12-29T00:00:00+00:00')"
        )
        db.conn.execute("UPDATE grievances SET incident_group_id = 'GRP-F02' WHERE grievance_id = ?", (gid,))
        db.conn.commit()
        before = db.get_grievance(gid)
        assert before is not None

        for target in ("INSERT INTO audit_logs", "INSERT INTO notifications"):
            real_conn = db.conn
            proxy = _FailOnSqlConn(real_conn, target)
            db.conn = proxy  # type: ignore[assignment]
            with pytest.raises(RuntimeError, match="injected failure"):
                db.officer_update_status(gid, "Resolved", "Fixed it.", officer_id="bob")
            assert proxy.rollback_calls == 1
            assert not real_conn.in_transaction
            db.conn = real_conn
            after = db.get_grievance(gid)
            assert after is not None
            assert after["status"] == before["status"]
            assert after["resolution_text"] == before["resolution_text"]
            assert len(after["notifications"]) == len(before["notifications"])
            assert len(after["audit_logs"]) == len(before["audit_logs"])

        # Subsequent clean update on the same connection succeeds.
        ok = db.officer_update_status(gid, "Resolved", "Fixed after recovery.", officer_id="bob")
        assert ok is not None and ok["status"] == "Resolved"
    finally:
        db.close()
