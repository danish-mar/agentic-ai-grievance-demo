from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider


def _seed_and_pick(tmp_path: Path, vector_store: Any | None = None) -> tuple[GrievanceDB, dict[str, Any], dict[str, Any]]:
    csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    db = GrievanceDB(tmp_path / "d04.db", embedder=EmbeddingProvider(model="local"), vector_store=vector_store)
    db.seed_from_csvs(csv_dir, force=True)
    cat = db.get_categories()[0]
    dept = db.get_department(cat["responsible_department_id"])
    assert dept is not None
    return db, cat, dept


def test_d04_failed_save_rolls_back_and_leaves_no_ghost_ticket(tmp_path: Path) -> None:
    db, cat, dept = _seed_and_pick(tmp_path)
    try:
        gid = db.next_grievance_id()
        # Force a mid-transaction failure when save_ticket_bundle tries to insert WO-{gid}.
        db.conn.execute(
            "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, 'SEED', '{}', '2026-12-30T00:00:00+00:00')",
            (f"WO-{gid}", "CLG-00001", dept["department_id"], dept["mock_webhook_id"]),
        )
        db.conn.commit()

        with pytest.raises(Exception):
            db.save_ticket_bundle(
                grievance_id=gid,
                raw_text="Ghost ticket test complaint",
                normalized_text="Ghost ticket test complaint",
                masked_text="Ghost ticket test complaint",
                language="en",
                intake_channel="WEB_UI",
                category=cat,
                department=dept,
                taluka="Campus",
                locality="Hostel A",
                decision="HUMAN_REVIEW",
                priority="MEDIUM",
                urgency="MEDIUM",
                affected_scope="STREET_OR_BUILDING",
                sentiment="CALM",
                confidence=0.9,
                ai_summary="[AI-Assisted Estimate] Ghost test",
                policy_reasons=["LOW_CONFIDENCE"],
                precedent_ids=[],
                duplicate_match={"grievance_id": "CLG-00001", "incident_group_id": None},
                sla_risk_tier="LOW",
                sla_risk_reason="ok",
                sla_alert=False,
                resolution_text=None,
                audit_reasoning="d04 fail test",
                total_latency_ms=1.0,
            )

        # Simulate the next request committing on the shared connection.
        db.conn.commit()

        assert db.conn.execute("SELECT COUNT(*) FROM grievances WHERE grievance_id = ?", (gid,)).fetchone()[0] == 0
        assert db.conn.execute("SELECT COUNT(*) FROM incident_groups").fetchone()[0] == 0
        assert db.conn.execute("SELECT COUNT(*) FROM grievance_embeddings WHERE grievance_id = ?", (gid,)).fetchone()[0] == 0
        assert db.conn.execute("SELECT COUNT(*) FROM notifications WHERE grievance_id = ?", (gid,)).fetchone()[0] == 0
        assert db.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE grievance_id = ?", (gid,)).fetchone()[0] == 0
        assert db.conn.execute("SELECT incident_group_id FROM grievances WHERE grievance_id = 'CLG-00001'").fetchone()[0] is None
    finally:
        db.close()


def test_d04_failed_save_does_not_upsert_ghost_vector_to_qdrant(tmp_path: Path) -> None:
    upserts: list[tuple[str, int]] = []

    class _SpyVectorStore:
        def upsert_points(self, *, model: str, items: list[tuple[str, list[float], dict[str, Any]]]) -> int:
            upserts.append((model, len(items)))
            return len(items)

    db, cat, dept = _seed_and_pick(tmp_path, vector_store=_SpyVectorStore())
    try:
        gid = db.next_grievance_id()
        db.conn.execute(
            "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, 'SEED', '{}', '2026-12-30T00:00:00+00:00')",
            (f"WO-{gid}", "CLG-00001", dept["department_id"], dept["mock_webhook_id"]),
        )
        db.conn.commit()

        with pytest.raises(Exception):
            db.save_ticket_bundle(
                grievance_id=gid,
                raw_text="Ghost vector test complaint",
                normalized_text="Ghost vector test complaint",
                masked_text="Ghost vector test complaint",
                language="en",
                intake_channel="WEB_UI",
                category=cat,
                department=dept,
                taluka="Campus",
                locality="Hostel A",
                decision="HUMAN_REVIEW",
                priority="MEDIUM",
                urgency="MEDIUM",
                affected_scope="STREET_OR_BUILDING",
                sentiment="CALM",
                confidence=0.9,
                ai_summary="[AI-Assisted Estimate] Ghost vector test",
                policy_reasons=["LOW_CONFIDENCE"],
                precedent_ids=[],
                duplicate_match=None,
                sla_risk_tier="LOW",
                sla_risk_reason="ok",
                sla_alert=False,
                resolution_text=None,
                audit_reasoning="d04 vector test",
                total_latency_ms=1.0,
            )

        assert upserts == [], f"Ghost vector was upserted before DB commit: {upserts}"
    finally:
        db.close()
