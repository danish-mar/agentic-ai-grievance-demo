from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import ExtensionRegistry, PolicyResolution
from demo_zero.extensions.intelligence.escalation import (
    LEVEL_ROLES,
    MAX_ESCALATION_LEVEL,
    get_escalation_timeline,
    register_e07,
    run_escalation_check,
    start_dispute_escalation,
)
from demo_zero.extensions.migrations import run_extension_migrations

MUNICIPAL_CSV_DIR = Path(__file__).parents[2] / "data" / "municipal_csvs"


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, *, hours: float = 0.0, days: float = 0.0) -> datetime:
        self._now = self._now + timedelta(hours=hours, days=days)
        return self._now


def _v4_policy(category_id: str, taluka: str = "") -> PolicyResolution:
    return PolicyResolution(
        category_id=category_id,
        taluka=taluka,
        policy_version="V4",
        escalation_hours=(12, 6),
    )


def _setup(
    tmp_path: Path,
    *,
    policy_fn=_v4_policy,
) -> tuple[GrievanceDB, _MutableClock, dict[str, Any], dict[str, Any]]:
    clock = _MutableClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc))
    reg = ExtensionRegistry(clock=clock, resolve_policy=policy_fn)
    register_e07(reg, enabled=True, clock=clock, resolve_policy=policy_fn)
    db = GrievanceDB(tmp_path / "g1.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    db.seed_from_csvs(MUNICIPAL_CSV_DIR)
    run_extension_migrations(db.conn, is_postgres=False)
    for c in db.get_categories():
        if not c["sensitive"] and not c["identity_hiding"]:
            d = db.get_department(c["responsible_department_id"])
            if d:
                return db, clock, c, d
    raise AssertionError("No routine category found")


def _save_ticket(
    db: GrievanceDB,
    gid: str,
    cat: dict[str, Any],
    dept: dict[str, Any],
    *,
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
        confidence=0.90,
        ai_summary="Streetlight issue.",
        policy_reasons=["TEST"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW",
        sla_risk_reason="test",
        sla_alert=False,
        resolution_text="Dispatched." if decision == "AUTO_RESOLVED" else None,
        audit_reasoning="test",
        total_latency_ms=5.0,
        model_name="stub",
    )


def _check_one(db: GrievanceDB, gid: str, clock: _MutableClock, policy_fn=_v4_policy) -> list[dict[str, Any]]:
    return [
        e for e in run_escalation_check(db.conn, clock=clock, resolve_policy=policy_fn) if e["grievance_id"] == gid
    ]


def test_dispute_goes_to_supervisor(tmp_path: Path) -> None:
    """T1: Dispute moves Level 0 (duty officer) -> Level 1 (supervisor) with 12h timer."""
    assert LEVEL_ROLES == {
        0: "duty officer",
        1: "supervisor",
        2: "senior officer",
        3: "human intervention needed",
    }
    assert MAX_ESCALATION_LEVEL == 3
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T1", cat, dept)
        db.dispute_grievance("GRV-G1-T1", reason="Not fixed")
        tl = get_escalation_timeline(db.conn, "GRV-G1-T1")
        assert len(tl) == 1
        assert tl[0]["level"] == 1
        assert tl[0]["role_label"] == "supervisor"
        assert tl[0]["trigger_reason"] == "DISPUTE"
        expected_due = (clock.now() + timedelta(hours=12)).isoformat(timespec="seconds")
        assert tl[0]["level_due_at"] == expected_due
        assert db.get_grievance("GRV-G1-T1")["escalation_level"] == 1
    finally:
        db.close()


def test_supervisor_timeout_goes_to_senior(tmp_path: Path) -> None:
    """T2: After 12h supervisor timeout moves Level 1 -> Level 2 (senior officer) with 6h timer."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T2", cat, dept)
        db.dispute_grievance("GRV-G1-T2", reason="Not fixed")
        clock.advance(hours=11)
        assert _check_one(db, "GRV-G1-T2", clock) == []
        clock.advance(hours=1)
        added = _check_one(db, "GRV-G1-T2", clock)
        assert len(added) == 1
        assert added[0]["level"] == 2
        assert added[0]["role_label"] == "senior officer"
        assert added[0]["trigger_reason"] == "LEVEL_TIMEOUT"
        expected_due = (clock.now() + timedelta(hours=6)).isoformat(timespec="seconds")
        assert added[0]["level_due_at"] == expected_due
        assert db.get_grievance("GRV-G1-T2")["escalation_level"] == 2
    finally:
        db.close()


def test_senior_timeout_needs_human(tmp_path: Path) -> None:
    """T3: After 6h senior officer timeout moves Level 2 -> Level 3 (human intervention needed), terminal."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T3", cat, dept)
        db.dispute_grievance("GRV-G1-T3", reason="Not fixed")
        clock.advance(hours=12)
        assert len(_check_one(db, "GRV-G1-T3", clock)) == 1
        clock.advance(hours=6)
        added = _check_one(db, "GRV-G1-T3", clock)
        assert len(added) == 1
        assert added[0]["level"] == 3
        assert added[0]["role_label"] == "human intervention needed"
        assert added[0]["level_due_at"] is None
        assert db.get_grievance("GRV-G1-T3")["escalation_level"] == 3
    finally:
        db.close()


def test_top_level_stays(tmp_path: Path) -> None:
    """T4: Terminal Level 3 never advances further or creates extra events on clock jumps or disputes."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T4", cat, dept)
        db.dispute_grievance("GRV-G1-T4", reason="Still broken")
        clock.advance(hours=12)
        _check_one(db, "GRV-G1-T4", clock)
        clock.advance(hours=6)
        _check_one(db, "GRV-G1-T4", clock)
        assert db.get_grievance("GRV-G1-T4")["escalation_level"] == 3

        clock.advance(days=10)
        assert _check_one(db, "GRV-G1-T4", clock) == []
        assert start_dispute_escalation(db.conn, "GRV-G1-T4", clock=clock, resolve_policy=_v4_policy) is None
        assert len(get_escalation_timeline(db.conn, "GRV-G1-T4")) == 3
        assert db.get_grievance("GRV-G1-T4")["escalation_level"] == 3
    finally:
        db.close()


def test_same_check_twice_adds_nothing(tmp_path: Path) -> None:
    """T5: Repeating escalation check at the same clock instant is strictly idempotent."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T5", cat, dept)
        db.dispute_grievance("GRV-G1-T5", reason="Not fixed")
        clock.advance(hours=12)
        assert len(_check_one(db, "GRV-G1-T5", clock)) == 1
        assert _check_one(db, "GRV-G1-T5", clock) == []
        clock.advance(hours=6)
        assert len(_check_one(db, "GRV-G1-T5", clock)) == 1
        assert _check_one(db, "GRV-G1-T5", clock) == []
        assert len(get_escalation_timeline(db.conn, "GRV-G1-T5")) == 3
    finally:
        db.close()


def test_second_dispute_moves_up(tmp_path: Path) -> None:
    """T6: A second dispute while at Level 1 moves up to Level 2 (senior officer), max +1."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T6", cat, dept)
        db.dispute_grievance("GRV-G1-T6", reason="First dispute")
        assert db.get_grievance("GRV-G1-T6")["escalation_level"] == 1

        db.officer_update_status("GRV-G1-T6", "Pending Citizen Confirmation", "Retried.", officer_id="lead")
        db.dispute_grievance("GRV-G1-T6", reason="Second dispute")
        tl = get_escalation_timeline(db.conn, "GRV-G1-T6")
        assert len(tl) == 2
        assert tl[1]["escalation_cycle"] == 2
        assert tl[1]["level"] == 2
        assert tl[1]["role_label"] == "senior officer"
        assert tl[1]["trigger_reason"] == "DISPUTE"
        assert db.get_grievance("GRV-G1-T6")["escalation_level"] == 2
    finally:
        db.close()


def test_dispute_never_lowers_level(tmp_path: Path) -> None:
    """T7: Dispute at Level 2 moves to 3 (never lower); dispute at Level 3 stays at 3 (never lower)."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T7", cat, dept)
        db.dispute_grievance("GRV-G1-T7", reason="First")
        clock.advance(hours=12)
        _check_one(db, "GRV-G1-T7", clock)
        assert db.get_grievance("GRV-G1-T7")["escalation_level"] == 2

        db.officer_update_status("GRV-G1-T7", "Pending Citizen Confirmation", "Retried.", officer_id="lead")
        db.dispute_grievance("GRV-G1-T7", reason="Second")
        assert db.get_grievance("GRV-G1-T7")["escalation_level"] == 3

        db.officer_update_status("GRV-G1-T7", "Pending Citizen Confirmation", "Retried.", officer_id="lead")
        db.dispute_grievance("GRV-G1-T7", reason="Third")
        assert db.get_grievance("GRV-G1-T7")["escalation_level"] == 3
        levels = [e["level"] for e in get_escalation_timeline(db.conn, "GRV-G1-T7")]
        assert levels == [1, 2, 3]
        assert levels == sorted(levels)
    finally:
        db.close()


def test_missed_deadline_goes_to_supervisor(tmp_path: Path) -> None:
    """T8: Missed SLA deadline escalates Level 0 -> Level 1 (supervisor), +1 only even after 30 days."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T8", cat, dept, decision="HUMAN_REVIEW")
        clock.advance(days=30)
        added = _check_one(db, "GRV-G1-T8", clock)
        assert len(added) == 1
        assert added[0]["level"] == 1
        assert added[0]["role_label"] == "supervisor"
        assert added[0]["trigger_reason"] == "MISSED_DEADLINE"
        assert db.get_grievance("GRV-G1-T8")["escalation_level"] == 1
    finally:
        db.close()


def test_dates_never_reset(tmp_path: Path) -> None:
    """T9: Escalations across all levels never modify submitted_at or due_date."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T9", cat, dept)
        orig = db.get_grievance("GRV-G1-T9")
        orig_submitted_at = orig["submitted_at"]
        orig_due_date = orig["due_date"]

        db.dispute_grievance("GRV-G1-T9", reason="Still broken")
        clock.advance(hours=12)
        _check_one(db, "GRV-G1-T9", clock)
        clock.advance(hours=6)
        _check_one(db, "GRV-G1-T9", clock)

        after = db.get_grievance("GRV-G1-T9")
        assert after["submitted_at"] == orig_submitted_at
        assert after["due_date"] == orig_due_date
    finally:
        db.close()


def test_default_hours(tmp_path: Path) -> None:
    """T10: When policy supplies no escalation_hours, default (24, 12) applies (L1=24h, L2=12h, L3=None)."""

    def _no_hours(category_id: str, taluka: str = "") -> PolicyResolution:
        return PolicyResolution(
            category_id=category_id,
            taluka=taluka,
            policy_version="DEFAULT",
            escalation_hours=(),
        )

    db, clock, cat, dept = _setup(tmp_path, policy_fn=_no_hours)
    try:
        _save_ticket(db, "GRV-G1-T10", cat, dept)
        db.dispute_grievance("GRV-G1-T10", reason="Not fixed")
        clock.advance(hours=23)
        assert _check_one(db, "GRV-G1-T10", clock, policy_fn=_no_hours) == []
        clock.advance(hours=1)
        step2 = _check_one(db, "GRV-G1-T10", clock, policy_fn=_no_hours)
        assert len(step2) == 1 and step2[0]["level"] == 2
        clock.advance(hours=11)
        assert _check_one(db, "GRV-G1-T10", clock, policy_fn=_no_hours) == []
        clock.advance(hours=1)
        step3 = _check_one(db, "GRV-G1-T10", clock, policy_fn=_no_hours)
        assert len(step3) == 1 and step3[0]["level"] == 3 and step3[0]["level_due_at"] is None
    finally:
        db.close()


def test_closed_ticket_not_escalated(tmp_path: Path) -> None:
    """T11: Guard — Resolved or Closed tickets are never escalated by check or dispute hook."""
    db, clock, cat, dept = _setup(tmp_path)
    try:
        _save_ticket(db, "GRV-G1-T11-RES", cat, dept)
        _save_ticket(db, "GRV-G1-T11-CLS", cat, dept)
        db.conn.execute("UPDATE grievances SET status = 'Resolved' WHERE grievance_id = 'GRV-G1-T11-RES'")
        db.conn.execute("UPDATE grievances SET status = 'Closed' WHERE grievance_id = 'GRV-G1-T11-CLS'")
        db.conn.commit()

        clock.advance(days=30)
        assert _check_one(db, "GRV-G1-T11-RES", clock) == []
        assert _check_one(db, "GRV-G1-T11-CLS", clock) == []
        assert start_dispute_escalation(db.conn, "GRV-G1-T11-RES", clock=clock, resolve_policy=_v4_policy) is None
        assert start_dispute_escalation(db.conn, "GRV-G1-T11-CLS", clock=clock, resolve_policy=_v4_policy) is None
        assert get_escalation_timeline(db.conn, "GRV-G1-T11-RES") == []
        assert get_escalation_timeline(db.conn, "GRV-G1-T11-CLS") == []
    finally:
        db.close()
