from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import ExtensionRegistry
from demo_zero.extensions.intelligence.reminders import (
    REMINDERS_MIGRATION_ID,
    list_reminders,
    register_reminders,
    run_reminder_check,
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


def _seed_pending(
    db: GrievanceDB,
    gid: str,
    cat: dict[str, Any],
    dept: dict[str, Any],
    *,
    priority: str = "MEDIUM",
    sensitive: bool = False,
    submitted_at: str,
) -> None:
    db.save_ticket_bundle(
        grievance_id=gid,
        raw_text="Issue pending confirmation.",
        normalized_text="Issue pending confirmation.",
        masked_text="Issue pending confirmation.",
        language="en",
        intake_channel="text",
        category=cat,
        department=dept,
        taluka="Bhokar",
        locality="Depot",
        decision="AUTO_RESOLVED",
        priority=priority,
        urgency=priority,
        affected_scope="INDIVIDUAL",
        sentiment="CALM",
        confidence=0.90,
        ai_summary="Issue.",
        policy_reasons=["TEST"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW",
        sla_risk_reason="test",
        sla_alert=False,
        resolution_text="Dispatched.",
        audit_reasoning="test",
        total_latency_ms=5.0,
        model_name="stub",
        sensitive_override=sensitive,
    )
    db.conn.execute(
        "UPDATE grievances SET status = 'Pending Citizen Confirmation', submitted_at = ?, resolved_at = NULL WHERE grievance_id = ?",
        (submitted_at, gid),
    )
    db.conn.commit()


def test_reminders_flag_off_does_nothing(tmp_path: Path) -> None:
    reg = ExtensionRegistry()
    register_reminders(reg, enabled=False)
    assert "E05_REMINDERS" not in reg.registered_extensions
    db = GrievanceDB(tmp_path / "rem_off.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        assert run_reminder_check(db.conn, enabled=False) == []
    finally:
        db.close()


def test_silent_citizen_gets_simulated_reminders_and_ticket_never_closes(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc))
    reg = ExtensionRegistry(clock=clock)
    register_reminders(reg, enabled=True)

    db = GrievanceDB(tmp_path / "rem_demo.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        db.seed_from_csvs(_csv_dir())
        run_extension_migrations(db.conn, is_postgres=False)
        assert run_extension_migrations(db.conn, is_postgres=False) == []
        applied = {str(r[0]) for r in db.conn.execute("SELECT migration_id FROM schema_migrations").fetchall()}
        assert REMINDERS_MIGRATION_ID in applied

        cat, dept = _routine_cat_and_dept(db)
        _seed_pending(
            db,
            "GRV-SILENT-ROUTINE",
            cat,
            dept,
            priority="MEDIUM",
            sensitive=False,
            submitted_at="2026-12-30T10:00:00+00:00",
        )
        _seed_pending(
            db,
            "GRV-SILENT-SENSITIVE",
            cat,
            dept,
            priority="HIGH",
            sensitive=True,
            submitted_at="2026-12-30T10:00:00+00:00",
        )

        # Before 24h -> no reminder yet.
        assert run_reminder_check(db.conn, clock=clock, interval_hours=24) == []

        # Advance 24h -> 1 simulated reminder each; sensitive flagged for human follow-up.
        clock.advance(hours=24)
        batch1 = run_reminder_check(db.conn, clock=clock, interval_hours=24, max_reminders=2)
        assert len(batch1) == 2
        by_id = {r["grievance_id"]: r for r in batch1}
        assert by_id["GRV-SILENT-ROUTINE"]["channel"] == "SIMULATED"
        assert "[SIMULATED]" in by_id["GRV-SILENT-ROUTINE"]["message"]
        assert by_id["GRV-SILENT-ROUTINE"]["needs_human_followup"] is False
        assert by_id["GRV-SILENT-SENSITIVE"]["needs_human_followup"] is True
        assert "human follow-up" in by_id["GRV-SILENT-SENSITIVE"]["message"].lower()

        # Repeat check at same timestamp adds ZERO duplicates.
        assert run_reminder_check(db.conn, clock=clock, interval_hours=24, max_reminders=2) == []

        # Advance 24h -> reminder #2 sent; cap=2 reached.
        clock.advance(hours=24)
        batch2 = run_reminder_check(db.conn, clock=clock, interval_hours=24, max_reminders=2)
        assert len(batch2) == 2
        assert {r["reminder_number"] for r in batch2} == {2}

        # Advance 10 days -> still capped at 2 AND tickets NEVER auto-close!
        clock.advance(days=10)
        assert run_reminder_check(db.conn, clock=clock, interval_hours=24, max_reminders=2) == []
        assert len(list_reminders(db.conn, grievance_id="GRV-SILENT-ROUTINE")) == 2
        assert db.get_grievance("GRV-SILENT-ROUTINE")["status"] == "Pending Citizen Confirmation"
        assert db.get_grievance("GRV-SILENT-SENSITIVE")["status"] == "Pending Citizen Confirmation"
    finally:
        db.close()
