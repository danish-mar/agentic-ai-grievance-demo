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


def _seed_grouped_db(tmp_path: Path, group_id: str = "GRP-RB-01") -> tuple[GrievanceDB, str, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    csv_dir = Settings.from_env().csv_dir
    if not (csv_dir / "grievance_category_master.csv").is_file():
        csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    db = GrievanceDB(tmp_path / "group_rb.db", embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(csv_dir)
    cats = db.get_categories()
    routine_cat = next(c for c in cats if not c["sensitive"] and not c["identity_hiding"] and c["auto_resolution_allowed"])
    dept = db.get_department(routine_cat["responsible_department_id"])
    assert dept is not None

    saved = db.save_ticket_bundle(
        grievance_id="GRV-GRP-01",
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
        resolution_text="Work order WO-GRV-GRP-01 dispatched.",
        audit_reasoning="seed",
        total_latency_ms=10.0,
    )
    db.conn.execute(
        "INSERT INTO incident_groups (group_id, category_id, broad_locality, status, created_at) "
        "VALUES (?, ?, 'Lane 4', 'SUGGESTED', '2026-12-29T00:00:00+00:00')",
        (group_id, routine_cat["category_id"]),
    )
    db.conn.execute(
        "UPDATE grievances SET incident_group_id = ? WHERE grievance_id = ?",
        (group_id, saved["grievance_id"]),
    )
    db.conn.commit()
    return db, saved["grievance_id"], group_id


def test_group_approve_rolls_back_and_does_not_persist_on_next_save(tmp_path: Path) -> None:
    db, gid, group_id = _seed_grouped_db(tmp_path, "GRP-RB-APPROVE")
    try:
        before = db.get_grievance(gid)
        assert before is not None
        real_conn = db.conn
        proxy = _FailOnSqlConn(real_conn, "INSERT INTO audit_logs")
        db.conn = proxy  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="injected failure"):
            db.update_group_status(group_id, "APPROVE", officer_id="alice")
        assert proxy.rollback_calls == 1
        assert not real_conn.in_transaction
        db.conn = real_conn

        # A subsequent unrelated save that commits must NOT persist the failed APPROVE.
        ok_next = db.officer_update_status(gid, "In Progress", "Checking pole.", officer_id="alice")
        assert ok_next is not None and ok_next["status"] == "In Progress"

        grp_row = db.conn.execute(
            "SELECT status FROM incident_groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        assert grp_row is not None and grp_row["status"] == "SUGGESTED"
        group_audits = [a for a in ok_next["audit_logs"] if a["action"] == "GROUP_APPROVED"]
        assert group_audits == []

        # Clean retry succeeds on the same connection.
        res = db.update_group_status(group_id, "APPROVE", officer_id="alice")
        assert res is not None and res["status"] == "APPROVED"
    finally:
        db.close()


@pytest.mark.parametrize("fail_target", ["UPDATE grievances", "INSERT INTO audit_logs"])
def test_group_split_rolls_back_and_does_not_persist_on_next_save(
    tmp_path: Path, fail_target: str
) -> None:
    db, gid, group_id = _seed_grouped_db(tmp_path / fail_target.replace(" ", "_"), "GRP-RB-SPLIT")
    try:
        real_conn = db.conn
        proxy = _FailOnSqlConn(real_conn, fail_target)
        db.conn = proxy  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="injected failure"):
            db.update_group_status(group_id, "SPLIT", officer_id="bob")
        assert proxy.rollback_calls == 1
        assert not real_conn.in_transaction
        db.conn = real_conn

        # A subsequent unrelated save that commits must NOT persist the failed SPLIT or unlink.
        ok_next = db.officer_update_status(gid, "In Progress", "Inspecting group.", officer_id="bob")
        assert ok_next is not None and ok_next["status"] == "In Progress"

        grp_row = db.conn.execute(
            "SELECT status FROM incident_groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        assert grp_row is not None and grp_row["status"] == "SUGGESTED"
        assert ok_next["incident_group_id"] == group_id
        group_audits = [a for a in ok_next["audit_logs"] if a["action"] == "GROUP_SPLIT"]
        assert group_audits == []

        # Clean retry succeeds on the same connection.
        res = db.update_group_status(group_id, "SPLIT", officer_id="bob")
        assert res is not None and res["status"] == "SPLIT"
        after = db.get_grievance(gid)
        assert after is not None and after["incident_group_id"] is None
    finally:
        db.close()
