from __future__ import annotations

from pathlib import Path

from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.pipeline import process_confirmed_grievance


class _StubEngine:
    MODEL_NAME = "stub-d02"

    def __init__(self, category_id: str) -> None:
        self._cid = category_id

    def evaluate(self, _text: str) -> DecisionResult:
        return DecisionResult(
            category_id=self._cid,
            confidence=0.95,
            top2_candidates=[CandidateScore(self._cid, 0.95, False)],
            all_probabilities={self._cid: 0.95},
            urgency="MEDIUM",
            urgency_confidence=0.90,
            sentiment="CALM",
            affected_scope="STREET_OR_BUILDING",
            missing_critical_info=False,
            missing_info_prob=0.05,
            contains_pii=False,
            contains_pii_prob=0.05,
            model=self.MODEL_NAME,
            latency_ms=1.0,
            input_tokens=10,
        )


def test_d02_group_fanout_never_leaks_officer_note_to_other_citizens(tmp_path: Path) -> None:
    csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    db = GrievanceDB(tmp_path / "d02.db", embedder=EmbeddingProvider(model="local"))
    try:
        db.seed_from_csvs(csv_dir, force=True)
        cat = db.get_categories()[0]
        dept = db.get_department(cat["responsible_department_id"])
        assert dept is not None

        t1 = db.save_ticket_bundle(
            grievance_id=db.next_grievance_id(),
            raw_text="Water cooler in Hostel A floor 2 is leaking",
            normalized_text="Water cooler in Hostel A floor 2 is leaking",
            masked_text="Water cooler in Hostel A floor 2 is leaking",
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
            ai_summary="[AI-Assisted Estimate] Leak",
            policy_reasons=["LOW_CONFIDENCE"],
            precedent_ids=[],
            duplicate_match=None,
            sla_risk_tier="LOW",
            sla_risk_reason="ok",
            sla_alert=False,
            resolution_text=None,
            audit_reasoning="d02 t1",
            total_latency_ms=1.0,
        )
        t2 = db.save_ticket_bundle(
            grievance_id=db.next_grievance_id(),
            raw_text="Water cooler in Hostel A floor 2 leaking too",
            normalized_text="Water cooler in Hostel A floor 2 leaking too",
            masked_text="Water cooler in Hostel A floor 2 leaking too",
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
            ai_summary="[AI-Assisted Estimate] Leak 2",
            policy_reasons=["LOW_CONFIDENCE"],
            precedent_ids=[],
            duplicate_match={"grievance_id": t1["grievance_id"], "incident_group_id": None},
            sla_risk_tier="LOW",
            sla_risk_reason="ok",
            sla_alert=False,
            resolution_text=None,
            audit_reasoning="d02 t2",
            total_latency_ms=1.0,
        )
        db.update_group_status(t2["group_id"], "APPROVE", officer_id="alice")

        secret_note = "Spoke with Mr. Rahul Sharma at 9876543210; internal contractor penalty applied."
        db.officer_update_status(t1["grievance_id"], "Resolved", secret_note, officer_id="alice")

        g1 = db.get_grievance(t1["grievance_id"])
        g2 = db.get_grievance(t2["grievance_id"])
        assert g1 is not None and g2 is not None

        # Citizen 1's own notification is PII-scrubbed
        g1_msgs = [n["message"] for n in g1["notifications"] if n["notification_id"].startswith("NTF-GRP-")]
        assert g1_msgs and "9876543210" not in g1_msgs[0] and "Rahul Sharma" not in g1_msgs[0]

        # Citizen 2 NEVER receives Citizen 1's officer note at all (status-only)
        g2_msgs = [n["message"] for n in g2["notifications"] if n["notification_id"].startswith("NTF-GRP-")]
        assert g2_msgs
        assert "contractor penalty" not in g2_msgs[0]
        assert "Rahul Sharma" not in g2_msgs[0]
        assert "9876543210" not in g2_msgs[0]
        assert "Resolved" in g2_msgs[0]
    finally:
        db.close()


def test_d02_auto_resolved_never_copies_precedent_officer_note(tmp_path: Path) -> None:
    csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    db = GrievanceDB(tmp_path / "d02_rag.db", embedder=EmbeddingProvider(model="local"))
    try:
        db.seed_from_csvs(csv_dir, force=True)
        cat = next(c for c in db.get_categories() if not c["sensitive"] and c["auto_resolution_allowed"])
        # Inject a unique sentinel phrase into a matching resolved precedent
        db.conn.execute(
            "UPDATE grievances SET resolution_text = ?, status = 'Resolved', resolution_actor = 'HUMAN_OFFICER' "
            "WHERE category_id = ? AND data_origin = 'SYNTHETIC_DEMO'",
            ("CONFIDENTIAL_OFFICER_NOTE_XYZ_9876543210 valve replaced.", cat["category_id"]),
        )
        db.conn.commit()
        db.ensure_embeddings()

        s = Settings(
            xkiro_api_key="",
            xkiro_base_url="",
            xkiro_model="",
            gemini_api_key="",
            decision_backend="gemini",
            laya_model=None,
            laya_device=None,
            laya_preload=False,
            laya_serve_url="",
            laya_api_key="",
            langfuse_public_key="",
            langfuse_secret_key="",
            langfuse_host="",
            embedding_model="local",
            voice_stt_model="",
            officer_api_token="tok",
            officer_tokens={"tok": "tok"},
            confidence_threshold=0.80,
            top2_sensitive_floor=0.15,
            rag_sim_floor=0.80,
            grounding_floor=0.20,
            dup_sim_cutoff=0.80,
            dup_cross_area_cutoff=0.90,
            pii_prob_floor=0.55,
            missing_info_threshold=0.55,
            sla_open_load_floor=2.0,
            csv_dir=csv_dir,
            db_path=tmp_path / "d02_rag.db",
            database_url="",
            qdrant_url="",
        )
        out = process_confirmed_grievance(
            db=db,
            decision_engine=_StubEngine(cat["category_id"]),
            settings=s,
            raw_text="Drinking water purifier not working in Hostel A",
            normalized_english="Drinking water purifier not working in Hostel A",
            language="en",
            taluka="Campus",
            locality="Hostel A",
            ai_summary="Purifier broken in Hostel A",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="WEB_UI",
        )
        assert out["decision_label"] == "AUTO_RESOLVED"
        assert out["resolution_text"] is not None
        assert "CONFIDENTIAL_OFFICER_NOTE_XYZ" not in out["resolution_text"]
        assert "9876543210" not in out["resolution_text"]
        assert "Based on similar previously resolved complaints." in out["resolution_text"]
    finally:
        db.close()
