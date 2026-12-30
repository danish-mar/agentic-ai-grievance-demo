from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from demo_zero.config import Settings
from demo_zero.web import create_app


class _StubEngine:
    MODEL_NAME = "stub"

    def __init__(self) -> None:
        self.reloaded: list[int] = []

    def reload_categories(self, cats) -> None:
        self.reloaded.append(len(cats))


def _settings(tmp_path: Path, *, e01: bool) -> Settings:
    csv_dir = Path(__file__).parents[2] / "data" / "unseen_college_csvs"
    return replace(
        Settings.from_env(),
        db_path=tmp_path / "e01_http.db",
        csv_dir=csv_dir,
        database_url="",
        qdrant_url="",
        officer_api_token="officer-secret",
        officer_tokens={"duty_officer": "officer-secret"},
        enable_ext_01_live_policy=e01,
    )


def _payload(version_id: str, *, sla: str = "3", req: str = "landmark", auto_safe: str = "False") -> dict:
    return {
        "version_id": version_id,
        "departments": [{"department_id": "D001", "department_name": "Public Works"}],
        "categories": [
            {
                "category_id": "C001",
                "category": "Roads",
                "subcategory": "Potholes",
                "responsible_department_id": "D001",
                "default_assignee": "PWD Duty Officer",
                "sla_days": sla,
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": req,
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            },
            {
                "category_id": "C010",
                "category": "Safety",
                "subcategory": "Harassment",
                "responsible_department_id": "D001",
                "default_assignee": "Safety Officer",
                "sla_days": "1",
                "sensitive": "True",
                "identity_hiding": "True",
                "auto_resolution_allowed": auto_safe,
                "required_fields": "",
                "evidence_mode": "officer_note",
                "escalation_hours": "4|2",
            },
        ],
        "local_rules": [],
        "fields": [
            {"field_id": "landmark", "prompt": "Nearest landmark", "type": "text", "constraint": ""},
            {"field_id": "days_seen", "prompt": "Days seen", "type": "integer", "constraint": "1..365"},
        ],
    }


def test_e01_http_flag_off_returns_404(tmp_path: Path) -> None:
    s = _settings(tmp_path, e01=False)
    app = create_app(settings=s, decision_engine_override=_StubEngine())
    c = app.test_client()
    assert c.get("/api/governance/policies", headers={"X-Officer-Token": "officer-secret"}).status_code == 404


def test_e01_http_activate_validate_schema_supplement_and_clock(tmp_path: Path) -> None:
    s = _settings(tmp_path, e01=True)
    engine = _StubEngine()
    app = create_app(settings=s, decision_engine_override=engine)
    c = app.test_client()
    officer = {"X-Officer-Token": "officer-secret"}

    # Auth required for officer policy routes
    assert c.get("/api/governance/policies").status_code == 401
    assert c.post("/api/governance/policies/activate", json=_payload("V2")).status_code == 401

    # Activate valid V2
    r2 = c.post("/api/governance/policies/activate", headers=officer, json=_payload("V2"))
    assert r2.status_code == 200
    assert r2.get_json()["activated"] is True
    assert engine.reloaded

    # Reject unsafe V3 while V2 stays active
    bad = c.post(
        "/api/governance/policies/activate",
        headers=officer,
        json=_payload("V3", auto_safe="True"),
    )
    assert bad.status_code == 400
    assert any("cannot permit automatic closure" in e for e in bad.get_json()["validation_errors"])
    assert c.get("/api/governance/policies", headers=officer).get_json()["active_version"] == "V2"

    # Activate valid V3 & check dynamic schema
    r3 = c.post(
        "/api/governance/policies/activate",
        headers=officer,
        json=_payload("V3", sla="1", req="landmark|days_seen"),
    )
    assert r3.status_code == 200
    schema = c.get("/api/governance/intake/schema?category_id=C001&taluka=Nanded").get_json()
    assert schema["policy_version"] == "V3"
    assert schema["required_fields"] == ["landmark", "days_seen"]

    # Seed a ticket & test /supplement auth + answer merging
    ctx = app.extensions["axiom_ext_ctx"]
    saved = ctx.db.save_ticket_bundle(
        grievance_id="GRV-SUP-1",
        raw_text="Pothole near station.",
        normalized_text="Pothole near station.",
        masked_text="Pothole near station.",
        language="en",
        intake_channel="TEST",
        category=ctx.db.get_category("C001"),
        department=ctx.db.get_department("D001"),
        taluka="Nanded",
        locality="Station",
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
        audit_reasoning="test",
        total_latency_ms=5.0,
    )
    assert c.post("/api/governance/grievances/GRV-SUP-1/supplement", json={"answers": {}}).status_code == 401
    sup = c.post(
        "/api/governance/grievances/GRV-SUP-1/supplement",
        headers={"X-Ticket-Token": saved["access_token"]},
        json={"answers": {"landmark": "Railway Station", "days_seen": 4}},
    )
    assert sup.status_code == 200
    assert sup.get_json()["remaining_gaps"] == []

    # Officer clock advance & reset
    adv = c.post("/api/governance/clock/advance", headers=officer, json={"hours": 12})
    assert adv.status_code == 200
    assert adv.get_json()["offset_seconds"] >= 43200
    rst = c.post("/api/governance/clock/advance", headers=officer, json={"reset": True})
    assert rst.status_code == 200
    assert rst.get_json()["offset_seconds"] == 0.0
