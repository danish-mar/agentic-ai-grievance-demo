from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import ExtensionRegistry, PolicyResolution
from demo_zero.extensions.intelligence.escalation import (
    E07_MIGRATION_ID,
    get_escalation_timeline,
    register_e07,
    register_e07_migrations,
    run_escalation_check,
)
from demo_zero.extensions.migrations import run_extension_migrations

MUNICIPAL_CSV_DIR = Path(__file__).parents[2] / "data" / "municipal_csvs"
UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parents[2] / "data" / "unseen_college_csvs"


def _csv_dir() -> Path:
    return MUNICIPAL_CSV_DIR if MUNICIPAL_CSV_DIR.is_dir() else UNSEEN_COLLEGE_CSV_DIR


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, *, hours: float = 0.0, days: float = 0.0) -> datetime:
        self._now = self._now + timedelta(hours=hours, days=days)
        return self._now


def _routine_cat_and_dept(db: GrievanceDB) -> tuple[dict[str, Any], dict[str, Any]]:
    for c in db.get_categories():
        if not c["sensitive"] and not c["identity_hiding"]:
            d = db.get_department(c["responsible_department_id"])
            if d:
                return c, d
    raise AssertionError("No routine category found")


def _save_ticket(
    db: GrievanceDB,
    gid: str,
    *,
    cat: dict[str, Any] | None,
    dept: dict[str, Any] | None,
    decision: str = "AUTO_RESOLVED",
) -> None:
    db.save_ticket_bundle(
        grievance_id=gid,
        raw_text="Streetlight off near station road.",
        normalized_text="Streetlight off near station road.",
        masked_text="Streetlight off near station road.",
        language="en",
        intake_channel="text",
        category=cat,
        department=dept,
        taluka="Bhokar",
        locality="Station Road",
        decision=decision,
        priority="MEDIUM",
        urgency="MEDIUM",
        affected_scope="INDIVIDUAL",
        sentiment="CALM",
        confidence=0.90 if cat else None,
        ai_summary="Streetlight issue.",
        policy_reasons=["TEST"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW" if cat else "UNASSESSED",
        sla_risk_reason="test",
        sla_alert=False,
        resolution_text="Fixed." if decision == "AUTO_RESOLVED" else None,
        audit_reasoning="test",
        total_latency_ms=10.0,
        model_name="stub",
    )


def test_e07_flag_off_registers_nothing_and_does_no_escalation(tmp_path: Path) -> None:
    reg = ExtensionRegistry()
    register_e07(reg, enabled=False)
    assert "E07" not in reg.registered_extensions
    db = GrievanceDB(tmp_path / "e07_off.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        assert run_escalation_check(db.conn, enabled=False) == []
    finally:
        db.close()


def test_e07_dispute_ladder_uses_v4_hours_preserves_age_and_is_idempotent(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc))

    def v4_policy(category_id: str, taluka: str = "") -> PolicyResolution:
        return PolicyResolution(
            category_id=category_id,
            taluka=taluka,
            policy_version="V4",
            escalation_hours=(12, 6),
        )

    reg = ExtensionRegistry(clock=clock, resolve_policy=v4_policy)
    register_e07(reg, enabled=True, clock=clock, resolve_policy=v4_policy)

    db = GrievanceDB(tmp_path / "e07_demo.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        db.seed_from_csvs(_csv_dir())
        run_extension_migrations(db.conn, is_postgres=False)
        m2 = run_extension_migrations(db.conn, is_postgres=False)
        assert m2 == []
        applied = {str(r[0]) for r in db.conn.execute("SELECT migration_id FROM schema_migrations").fetchall()}
        assert E07_MIGRATION_ID in applied

        cat, dept = _routine_cat_and_dept(db)
        _save_ticket(db, "GRV-E07-1", cat=cat, dept=dept, decision="AUTO_RESOLVED")
        before = db.get_grievance("GRV-E07-1")
        orig_submitted_at = before["submitted_at"]
        orig_due_date = before["due_date"]

        # 1. Citizen disputes -> Cycle 1, Level 1 (supervisor), 12h timer (V4)
        db.dispute_grievance("GRV-E07-1", reason="Still broken")
        tl1 = get_escalation_timeline(db.conn, "GRV-E07-1")
        assert len(tl1) == 1
        assert tl1[0]["level"] == 1
        assert tl1[0]["role_label"] == "supervisor"
        assert tl1[0]["policy_version"] == "V4"
        assert tl1[0]["trigger_reason"] == "DISPUTE"
        assert "[SIMULATED]" in tl1[0]["message"]

        # Repeat check before timeout adds NOTHING.
        assert run_escalation_check(db.conn, clock=clock, resolve_policy=v4_policy) == []

        # 2. Advance 12h -> Level 2 (senior officer), 6h timer
        clock.advance(hours=12)
        added2 = run_escalation_check(db.conn, clock=clock, resolve_policy=v4_policy)
        assert len(added2) == 1 and added2[0]["level"] == 2 and added2[0]["role_label"] == "senior officer"
        # Repeat check at same time adds NOTHING.
        assert run_escalation_check(db.conn, clock=clock, resolve_policy=v4_policy) == []

        # 3. Advance 6h -> Level 3 (human intervention needed), terminal
        clock.advance(hours=6)
        added3 = run_escalation_check(db.conn, clock=clock, resolve_policy=v4_policy)
        assert len(added3) == 1 and added3[0]["level"] == 3
        assert added3[0]["role_label"] == "human intervention needed"
        assert added3[0]["level_due_at"] is None

        # Further advances do NOT exceed Level 3.
        clock.advance(hours=48)
        assert run_escalation_check(db.conn, clock=clock, resolve_policy=v4_policy) == []

        # Original submitted_at and due_date MUST remain untouched.
        after = db.get_grievance("GRV-E07-1")
        assert after["submitted_at"] == orig_submitted_at
        assert after["due_date"] == orig_due_date
        assert after["escalation_level"] == 3

        # Second dispute while at top Level 3 NEVER lowers level or deletes history.
        db.officer_update_status("GRV-E07-1", "Pending Citizen Confirmation", "Retried.", officer_id="lead")
        db.dispute_grievance("GRV-E07-1", reason="Broke again")
        tl_all = get_escalation_timeline(db.conn, "GRV-E07-1")
        assert len(tl_all) == 3
        assert tl_all[-1]["level"] == 3
        assert db.get_grievance("GRV-E07-1")["escalation_level"] == 3
        assert db.get_grievance("GRV-E07-1")["submitted_at"] == orig_submitted_at
        assert db.get_grievance("GRV-E07-1")["due_date"] == orig_due_date
    finally:
        db.close()


def test_e07_missed_deadline_escalates_classified_and_skips_held_tickets(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc))
    reg = ExtensionRegistry(clock=clock)
    register_e07(reg, enabled=True, clock=clock)

    db = GrievanceDB(tmp_path / "e07_n6.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        db.seed_from_csvs(_csv_dir())
        register_e07_migrations()
        run_extension_migrations(db.conn, is_postgres=False)

        cat, dept = _routine_cat_and_dept(db)
        _save_ticket(db, "GRV-OVERDUE", cat=cat, dept=dept, decision="HUMAN_REVIEW")
        _save_ticket(db, "GRV-HELD", cat=None, dept=None, decision="HUMAN_REVIEW")

        # Before 24h triage limit: held ticket is NOT escalated yet.
        clock.advance(hours=23)
        early = run_escalation_check(db.conn, clock=clock)
        assert "GRV-HELD" not in [e["grievance_id"] for e in early]

        # Advance past 24h triage limit (30 days total): both classified and held escalate to Level 1 supervisor.
        clock.advance(days=30)
        added = run_escalation_check(db.conn, clock=clock)
        ids = [e["grievance_id"] for e in added]
        assert "GRV-OVERDUE" in ids
        overdue_ev = [e for e in added if e["grievance_id"] == "GRV-OVERDUE"][0]
        assert overdue_ev["level"] == 1
        assert overdue_ev["role_label"] == "supervisor"
        # G6: held ticket escalates to Level 1 supervisor after triage limit, with NO dept assigned.
        assert "GRV-HELD" in ids
        held_ev = [e for e in added if e["grievance_id"] == "GRV-HELD"][0]
        assert held_ev["level"] == 1
        assert held_ev["role_label"] == "supervisor"
        held_after = db.get_grievance("GRV-HELD")
        assert held_after["department_id"] is None
        assert held_after["category_id"] is None
    finally:
        db.close()
