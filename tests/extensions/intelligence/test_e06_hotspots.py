from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import ExtensionRegistry
from demo_zero.extensions.fixtures import FixedClock
from demo_zero.extensions.intelligence.hotspots import (
    E06_MIGRATION_ID,
    count_distinct_repaired_incidents,
    detect_hotspots,
    list_hotspot_proposals,
    register_e06,
    register_e06_migrations,
    review_hotspot_proposal,
)
from demo_zero.extensions.migrations import run_extension_migrations

MUNICIPAL_CSV_DIR = Path(__file__).parents[2] / "data" / "municipal_csvs"
UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parents[2] / "data" / "unseen_college_csvs"


def _csv_dir() -> Path:
    return MUNICIPAL_CSV_DIR if MUNICIPAL_CSV_DIR.is_dir() else UNSEEN_COLLEGE_CSV_DIR


def _routine_cat_and_dept(db: GrievanceDB) -> tuple[dict[str, Any], dict[str, Any]]:
    for c in db.get_categories():
        if not c["sensitive"] and not c["identity_hiding"]:
            d = db.get_department(c["responsible_department_id"])
            if d:
                return c, d
    raise AssertionError("No routine category found")


def _insert_repaired(
    db: GrievanceDB,
    gid: str,
    cat: dict[str, Any],
    dept: dict[str, Any],
    *,
    taluka: str,
    locality: str,
    resolved_at: str,
    group_id: str | None = None,
    status: str = "Resolved",
    disputed: int = 0,
) -> None:
    db.save_ticket_bundle(
        grievance_id=gid,
        raw_text="Water pipe leak.",
        normalized_text="Water pipe leak.",
        masked_text="Water pipe leak.",
        language="en",
        intake_channel="text",
        category=cat,
        department=dept,
        taluka=taluka,
        locality=locality,
        decision="HUMAN_REVIEW",
        priority="MEDIUM",
        urgency="MEDIUM",
        affected_scope="INDIVIDUAL",
        sentiment="CALM",
        confidence=0.90,
        ai_summary="Leak.",
        policy_reasons=["TEST"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW",
        sla_risk_reason="test",
        sla_alert=False,
        resolution_text="Repaired.",
        audit_reasoning="test",
        total_latency_ms=5.0,
        model_name="stub",
    )
    db.conn.execute(
        """
        UPDATE grievances
        SET status = ?, resolved_at = ?, resolution_date = ?, submitted_at = ?,
            disputed = ?, incident_group_id = ?
        WHERE grievance_id = ?
        """,
        (status, resolved_at, resolved_at[:10], resolved_at, disputed, group_id, gid),
    )
    db.conn.commit()


def test_e06_flag_off_does_nothing(tmp_path: Path) -> None:
    reg = ExtensionRegistry()
    register_e06(reg, enabled=False)
    assert "E06" not in reg.registered_extensions
    db = GrievanceDB(tmp_path / "e06_off.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        assert detect_hotspots(db.conn, enabled=False) == []
    finally:
        db.close()


def test_e06_basic_demo_burst_vs_separate_repaired_incidents_and_officer_review(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc))
    reg = ExtensionRegistry(clock=clock)
    register_e06(reg, enabled=True)

    db = GrievanceDB(tmp_path / "e06_demo.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        db.seed_from_csvs(_csv_dir())
        run_extension_migrations(db.conn, is_postgres=False)
        assert run_extension_migrations(db.conn, is_postgres=False) == []
        applied = {str(r[0]) for r in db.conn.execute("SELECT migration_id FROM schema_migrations").fetchall()}
        assert E06_MIGRATION_ID in applied

        cat, dept = _routine_cat_and_dept(db)

        # 4 reports TODAY (same day burst) -> NO hotspot for Bhokar / Market Lane!
        for i in range(4):
            _insert_repaired(
                db,
                f"GRV-BURST-{i}",
                cat,
                dept,
                taluka="Bhokar",
                locality="Market Lane",
                resolved_at="2026-12-30T08:00:00+00:00",
            )
        burst_hits = [
            p
            for p in detect_hotspots(db.conn, clock=clock)
            if p["taluka"] == "Bhokar" and p["locality"] == "Market Lane"
        ]
        assert burst_hits == []

        # Same locality name in DIFFERENT taluka -> must NOT merge (D-19 taluka isolation)!
        for idx, dt in enumerate(("2026-08-01T08:00:00+00:00", "2026-09-01T08:00:00+00:00")):
            _insert_repaired(
                db,
                f"GRV-OTHER-{idx}",
                cat,
                dept,
                taluka="Kinwat",
                locality="Main Road",
                resolved_at=dt,
            )
        _insert_repaired(
            db,
            "GRV-MAIN-KINWAT-NO",
            cat,
            dept,
            taluka="Nanded",
            locality="Main Road",
            resolved_at="2026-10-01T08:00:00+00:00",
        )
        assert count_distinct_repaired_incidents(db.conn, cat["category_id"], "Kinwat", "Main Road") == 2
        kinwat_hits = [
            p
            for p in detect_hotspots(db.conn, clock=clock)
            if p["taluka"] == "Kinwat" and p["locality"] == "Main Road"
        ]
        assert kinwat_hits == []

        # 4 repaired leaks over months in one location -> 1 hotspot proposal!
        for idx, dt in enumerate(
            (
                "2026-06-01T08:00:00+00:00",
                "2026-07-05T08:00:00+00:00",
                "2026-08-20T08:00:00+00:00",
                "2026-10-10T08:00:00+00:00",
            )
        ):
            _insert_repaired(
                db,
                f"GRV-LEAK-{idx}",
                cat,
                dept,
                taluka="Nanded",
                locality="Station Road Test",
                resolved_at=dt,
            )

        proposals = [
            p
            for p in detect_hotspots(db.conn, clock=clock)
            if p["taluka"] == "Nanded" and p["locality"] == "Station Road Test"
        ]
        assert len(proposals) == 1
        p = proposals[0]
        assert p["incident_count"] == 4
        assert p["case_ids"] == ["GRV-LEAK-0", "GRV-LEAK-1", "GRV-LEAK-2", "GRV-LEAK-3"]
        assert p["incident_dates"] == ["2026-06-01", "2026-07-05", "2026-08-20", "2026-10-10"]
        assert "possible cause, needs inspection" in p["summary"].lower()
        assert p["status"] == "PROPOSED"

        # Repeating detection creates ZERO duplicates.
        assert detect_hotspots(db.conn, clock=clock) == []

        # Officer approves proposal.
        approved = review_hotspot_proposal(
            db.conn, p["proposal_id"], "APPROVED", officer_id="priya", note="Dispatch pipe crew.", clock=clock
        )
        assert approved is not None and approved["status"] == "APPROVED"
        assert approved["reviewed_by"] == "priya"
        assert len(list_hotspot_proposals(db.conn, status="APPROVED")) == 1

        # Configurable thresholds work (e.g. min_incidents=2, min_gap_days=14).
        p_cfg = [
            h
            for h in detect_hotspots(db.conn, min_incidents=2, min_gap_days=14, clock=clock)
            if h["taluka"] == "Kinwat" and h["locality"] == "Main Road"
        ]
        assert len(p_cfg) == 1
        dismissed = review_hotspot_proposal(db.conn, p_cfg[0]["proposal_id"], "DISMISSED", officer_id="priya", clock=clock)
        assert dismissed is not None and dismissed["status"] == "DISMISSED"

        with pytest.raises(ValueError, match="Invalid hotspot review decision"):
            review_hotspot_proposal(db.conn, p["proposal_id"], "MAYBE", officer_id="priya")
    finally:
        db.close()


def test_e06_recurrence_ignores_old_tickets_outside_window(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc))
    db = GrievanceDB(tmp_path / "e06_old.db", embedder=EmbeddingProvider(model="local"))
    try:
        db.seed_from_csvs(_csv_dir())
        cat, dept = _routine_cat_and_dept(db)
        _insert_repaired(
            db, "GRV-OLD", cat, dept, taluka="Loha", locality="Chowk", resolved_at="2025-01-01T08:00:00+00:00"
        )
        _insert_repaired(
            db, "GRV-NEW", cat, dept, taluka="Loha", locality="Chowk", resolved_at="2026-12-20T08:00:00+00:00"
        )
        assert (
            count_distinct_repaired_incidents(
                db.conn, cat["category_id"], "Loha", "Chowk", window_days=90, clock=clock
            )
            == 1
        )
    finally:
        db.close()
