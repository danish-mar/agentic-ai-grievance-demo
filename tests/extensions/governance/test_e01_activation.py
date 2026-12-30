from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.governance.activation import PolicyActivationService, register_e01
from demo_zero.extensions.governance.validator import validate_policy_rows

_POLICY_PACK_ROOT = Path(__file__).resolve().parents[4] / "docs" / "policy_updates"


def _make_snapshot(version_id: str, *, sla_c001: str, dept_c001_nanded: str, req_fields: str):
    return validate_policy_rows(
        version_id=version_id,
        departments=[
            {"department_id": "D001", "department_name": "Public Works"},
            {"department_id": "D021", "department_name": "Road Inspection Cell"},
        ],
        categories=[
            {
                "category_id": "C001",
                "category": "Roads",
                "subcategory": "Potholes",
                "responsible_department_id": "D021",
                "default_assignee": "Road Cell Duty Officer",
                "sla_days": "4",
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": req_fields,
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            },
        ],
        local_rules=[
            {
                "category_id": "C001",
                "taluka": "Nanded",
                "department_id": dept_c001_nanded,
                "sla_days": sla_c001,
                "require_review": "False",
            }
        ],
        fields=[
            {"field_id": "landmark", "prompt": "Landmark", "type": "text", "constraint": ""},
            {"field_id": "days_seen", "prompt": "Days seen", "type": "integer", "constraint": "1..365"},
        ],
    )


def _seed_v1_ticket(db: GrievanceDB, gid: str, cat: dict[str, Any], dept: dict[str, Any]) -> None:
    db.save_ticket_bundle(
        grievance_id=gid,
        raw_text="Big pothole on main road.",
        normalized_text="Big pothole on main road.",
        masked_text="Big pothole on main road.",
        language="en",
        intake_channel="TEST",
        category=cat,
        department=dept,
        taluka="Nanded",
        locality="Main Road",
        decision="AUTO_RESOLVED",
        priority="HIGH",
        urgency="HIGH",
        affected_scope="LOCAL",
        sentiment="CALM",
        confidence=0.95,
        ai_summary="Pothole.",
        policy_reasons=["ROUTINE_PASS"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW",
        sla_risk_reason="ok",
        sla_alert=False,
        resolution_text="WO dispatched.",
        audit_reasoning="seed",
        total_latency_ms=5.0,
    )


def test_atomic_activation_reevaluates_open_tickets_idempotently(tmp_path: Path) -> None:
    reloaded: list[int] = []

    class _FakeEngine:
        def reload_categories(self, cats: list[dict[str, Any]]) -> None:
            reloaded.append(len(cats))

    db = GrievanceDB(tmp_path / "e01_act.db", embedder=EmbeddingProvider(model="local"))
    try:
        engine = _FakeEngine()
        svc = register_e01(db.registry, db, decision_engine=engine)
        assert "E01" in db.registry.registered_extensions

        # Activate V2
        v2 = _make_snapshot("V2", sla_c001="3", dept_c001_nanded="D021", req_fields="landmark")
        res2 = svc.activate_snapshot(v2)
        assert res2.activated is True
        assert res2.reloaded_categories is True
        assert reloaded == [1]

        cat = db.get_category("C001")
        dept = db.get_department("D021")
        assert cat is not None and dept is not None
        _seed_v1_ticket(db, "GRV-OPEN-1", cat, dept)
        _seed_v1_ticket(db, "GRV-HELD-1", None, None)  # unclassified stays held
        orig_ticket = db.get_grievance("GRV-OPEN-1")
        orig_sub = orig_ticket["submitted_at"]
        wo_before = db.conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0]

        # Activate V3 -> dept changes D021 -> D001, sla 3 -> 1, due date computed from ORIGINAL submitted_at
        v3 = _make_snapshot("V3", sla_c001="1", dept_c001_nanded="D001", req_fields="landmark|days_seen")
        res3 = svc.activate_snapshot(v3)
        assert res3.activated is True
        assert res3.open_tickets_updated == 1
        assert res3.held_tickets_preserved == 1

        after = db.get_grievance("GRV-OPEN-1")
        assert after["department_id"] == "D001"
        assert after["sla_days"] == 1
        assert after["policy_version"] == "V3"
        assert after["submitted_at"] == orig_sub  # age NEVER reset
        assert json.loads(after["missing_fields_json"]) == ["days_seen", "landmark"]

        held = db.get_grievance("GRV-HELD-1")
        assert held["category_id"] is None
        assert held["department_id"] is None
        assert held["review_queue"] == "HUMAN_REVIEW"
        assert held["policy_version"] == "V3"

        # NO duplicate work orders created on re-evaluation
        wo_after = db.conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0]
        assert wo_after == wo_before

        # Repeat activation of V3 is a strict idempotent no-op
        res3_dup = svc.activate_snapshot(v3)
        assert res3_dup.already_active is True
        assert res3_dup.activated is False
        assert res3_dup.open_tickets_updated == 0

        # Citizen supplements missing answers
        sup = svc.submit_supplement_answers("GRV-OPEN-1", {"landmark": "Bus Stand", "days_seen": 5})
        assert sup is not None and sup["remaining_gaps"] == []

        # Schema endpoint reflects active version
        schema = svc.get_intake_schema("C001", "Nanded")
        assert schema["policy_version"] == "V3"
        assert schema["required_fields"] == ["landmark", "days_seen"]
    finally:
        db.close()


@pytest.mark.skipif(not _POLICY_PACK_ROOT.is_dir(), reason="Local policy pack not present in CI")
def test_real_v2_reject_invalid_v3_then_activate_v3_and_v4(tmp_path: Path) -> None:
    db = GrievanceDB(tmp_path / "e01_real.db", embedder=EmbeddingProvider(model="local"))
    try:
        svc = PolicyActivationService(db)
        assert svc.activate_folder(_POLICY_PACK_ROOT / "V2").activated is True
        assert svc.get_active_version() == "V2"

        # Reject bad V3 while V2 stays active
        bad_dir = tmp_path / "bad_v3"
        shutil.copytree(_POLICY_PACK_ROOT / "V3", bad_dir)
        shutil.copyfile(_POLICY_PACK_ROOT / "invalid_V3" / "unsafe_closure.csv", bad_dir / "grievance_category_master.csv")
        with pytest.raises(ValueError, match="cannot permit automatic closure"):
            svc.activate_folder(bad_dir, version_id="V3")
        assert svc.get_active_version() == "V2"

        # Activate valid V3 then V4 cleanly
        assert svc.activate_folder(_POLICY_PACK_ROOT / "V3").activated is True
        assert svc.activate_folder(_POLICY_PACK_ROOT / "V4").activated is True
        assert svc.get_active_version() == "V4"
        assert len(svc.list_versions()) == 3
        pol = svc.resolve_policy("C001", "Degloor")
        assert pol.policy_version == "V4"
        assert pol.department_id == "D001"
        assert pol.sla_days == 2
        assert pol.escalation_hours == (12, 6)
    finally:
        db.close()
