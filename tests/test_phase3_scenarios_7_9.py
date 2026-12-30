from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import HookResult
from demo_zero.extensions.governance.activation import PolicyActivationService
from demo_zero.extensions.governance.idempotency import register_e05
from demo_zero.extensions.governance.validator import validate_policy_rows
from demo_zero.web import create_app

OFFICER_TOKEN = "test-officer-tok"
OFFICER_HEADERS = {"X-Officer-Token": OFFICER_TOKEN}
REVIEWER_TOKEN = "test-reviewer-tok"
REVIEWER_HEADERS = {"X-Officer-Token": REVIEWER_TOKEN}


def _resolve_csv_dir() -> Path:
    csv_dir = Path(__file__).resolve().parent / "data" / "municipal_csvs"
    if not all((csv_dir / name).is_file() for name in REQUIRED_CSVS):
        pytest.fail(f"Required municipal CSV pack missing at {csv_dir}")
    return csv_dir


class _StubEngine:
    MODEL_NAME = "stub-p3"

    def __init__(self, category_id: str) -> None:
        self.category_id = category_id

    def evaluate(self, _text: str) -> DecisionResult:
        return DecisionResult(
            category_id=self.category_id,
            confidence=0.94,
            top2_candidates=[CandidateScore(self.category_id, 0.94, False)],
            all_probabilities={self.category_id: 0.94},
            urgency="MEDIUM",
            urgency_confidence=0.9,
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub-p3",
            latency_ms=1.0,
            input_tokens=20,
        )


def _all_flags_settings(tmp_path: Path) -> Settings:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return Settings(
        xkiro_api_key="",
        xkiro_base_url="",
        xkiro_model="",
        gemini_api_key="",
        decision_backend="laya",
        laya_model=None,
        laya_device="cpu",
        laya_preload=False,
        laya_serve_url="",
        laya_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_host="",
        embedding_model="local",
        voice_stt_model="",
        officer_api_token=OFFICER_TOKEN,
        officer_tokens={"duty_officer": OFFICER_TOKEN, "reviewer_officer": REVIEWER_TOKEN},
        confidence_threshold=0.80,
        top2_sensitive_floor=0.15,
        rag_sim_floor=0.35,
        grounding_floor=0.35,
        dup_sim_cutoff=0.85,
        dup_cross_area_cutoff=0.92,
        pii_prob_floor=0.60,
        missing_info_threshold=0.70,
        sla_open_load_floor=0.35,
        csv_dir=_resolve_csv_dir(),
        db_path=tmp_path / "p3_7_9.db",
        database_url="",
        qdrant_url="",
        enable_ext_01_live_policy=True,
        enable_ext_02_prompt_injection=True,
        enable_ext_03_dept_dependencies=True,
        enable_ext_04_field_verification=True,
        enable_ext_05_offline_resilience=True,
        enable_ext_06_recurring_hotspots=True,
        enable_ext_07_escalation_ladder=True,
    )


def _make_photo(kind: str) -> bytes:
    img = Image.new("RGB", (64, 64), color=(235, 235, 235))
    draw = ImageDraw.Draw(img)
    if kind == "before":
        draw.ellipse((10, 14, 54, 50), fill=(35, 35, 35))
        draw.line((0, 62, 64, 8), fill=(110, 60, 20), width=4)
    else:
        for y in range(0, 64, 8):
            draw.rectangle((0, y, 64, y + 4), fill=(175, 215, 175))
        draw.rectangle((6, 6, 58, 58), outline=(25, 125, 45), width=5)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _boot_all_flags(tmp_path: Path):
    settings = _all_flags_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    cats = seed_db.get_categories()
    routine = next(c for c in cats if not c["sensitive"] and not c["identity_hiding"])
    dept = seed_db.get_department(routine["responsible_department_id"])
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"]))
    client = app.test_client()
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": "Major pipe leak broke road surface near bus depot.",
            "normalized_english": "Major pipe leak broke road surface near bus depot.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Bus Depot",
        },
    )
    assert r.status_code == 201
    gid = r.get_json()["grievance_id"]
    return app, client, gid, routine, dept


def test_scenario_7_close_refused_for_officer_and_citizen_with_task_or_missing_photo(tmp_path: Path) -> None:
    """Scenario #7: unfinished required task or missing/unreviewed photo blocks BOTH officer & citizen."""
    app, client, gid, cat, dept = _boot_all_flags(tmp_path)
    db = app.extensions["axiom_ext_ctx"].db
    svc = app.extensions["axiom_e01_service"]
    v4_snap = validate_policy_rows(
        version_id="V4",
        departments=[
            {
                "department_id": dept["department_id"],
                "department_name": dept["department_name"],
                "service_scope": dept.get("service_scope") or "Civic",
                "jurisdiction_type": dept.get("jurisdiction_type") or "District-wide",
                "jurisdiction_mapping": dept.get("jurisdiction_mapping") or "All",
                "contact_email_demo": dept.get("contact_email_demo") or "demo@example.invalid",
                "contact_channel": dept.get("contact_channel") or "Mock",
                "mock_webhook_id": dept.get("mock_webhook_id") or "MOCK-WH",
                "is_real_contact": "False",
                "notes": "Scenario 7 V4",
            }
        ],
        categories=[
            {
                "category_id": cat["category_id"],
                "category": cat["category"],
                "subcategory": cat["subcategory"],
                "responsible_department_id": dept["department_id"],
                "default_assignee": cat.get("default_assignee") or "Duty Officer",
                "sla_days": "3",
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": "",
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            }
        ],
        local_rules=[],
        fields=[],
    )
    assert v4_snap.is_valid, [e.format() for e in v4_snap.errors]
    svc.activate_snapshot(v4_snap, source_label="scenario-7", officer_id="duty_officer")

    task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Pipe repair", "department_id": dept["department_id"], "required": True},
    ).get_json()

    # Both officer and citizen are refused while task is OPEN and evidence is missing.
    with pytest.raises(ValueError) as off_err:
        db.officer_update_status(gid, "Resolved", "Early close attempt")
    assert task["task_id"] in str(off_err.value)
    assert "evidence" in str(off_err.value).lower()

    db.conn.execute(
        "UPDATE grievances SET status = 'Pending Citizen Confirmation' WHERE grievance_id = ?",
        (gid,),
    )
    db.conn.commit()
    with pytest.raises(ValueError) as cit_err:
        db.confirm_grievance(gid)
    assert task["task_id"] in str(cit_err.value)

    # Finish task -> officer is still blocked because evidence is missing.
    assert (
        client.patch(
            f"/api/operations/tasks/{task['task_id']}/status",
            headers=OFFICER_HEADERS,
            json={"status": "DONE"},
        ).status_code
        == 200
    )
    with pytest.raises(ValueError, match="Missing required evidence"):
        db.officer_update_status(gid, "Resolved", "Task done but no photo")

    # Upload before/after photo pair -> missing EXIF is 'uncertain' (never 'fraud') and pending review.
    ev = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(_make_photo("before")), "before.png"),
            "after_photo": (io.BytesIO(_make_photo("after")), "after.png"),
        },
        content_type="multipart/form-data",
    )
    assert ev.status_code == 201
    sub = ev.get_json()
    assert sub["assessment"] == "uncertain"
    assert "fraud" not in str(sub).lower()

    with pytest.raises(ValueError, match="pending human officer review"):
        db.officer_update_status(gid, "Resolved", "Unreviewed photo")

    # Approve evidence -> citizen confirm succeeds cleanly!
    rev = client.post(
        f"/api/operations/evidence/{sub['submission_id']}/review",
        headers=REVIEWER_HEADERS,
        json={"decision": "APPROVED", "note": "Field repair confirmed."},
    )
    assert rev.status_code == 200
    closed = db.confirm_grievance(gid)
    assert closed is not None and closed["status"] == "Closed"


def test_scenario_8_policy_change_preserves_finished_tasks_and_evidence(tmp_path: Path) -> None:
    """Scenario #8: activating a new policy snapshot preserves finished tasks & approved evidence."""
    app, client, gid, cat, dept = _boot_all_flags(tmp_path)
    db = app.extensions["axiom_ext_ctx"].db

    task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Mainline patch", "department_id": dept["department_id"], "required": True},
    ).get_json()
    assert (
        client.patch(
            f"/api/operations/tasks/{task['task_id']}/status",
            headers=OFFICER_HEADERS,
            json={"status": "DONE"},
        ).status_code
        == 200
    )
    ev = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(_make_photo("before")), "b.png"),
            "after_photo": (io.BytesIO(_make_photo("after")), "a.png"),
        },
        content_type="multipart/form-data",
    ).get_json()
    assert (
        client.post(
            f"/api/operations/evidence/{ev['submission_id']}/review",
            headers=REVIEWER_HEADERS,
            json={"decision": "APPROVED", "note": "Approved before policy change."},
        ).status_code
        == 200
    )

    # Activate a new V4 snapshot changing SLA, evidence_mode, and escalation_hours.
    svc = PolicyActivationService(db)
    v4_snap = validate_policy_rows(
        version_id="V4",
        departments=[
            {
                "department_id": dept["department_id"],
                "department_name": dept["department_name"],
                "service_scope": dept.get("service_scope") or "Civic",
                "jurisdiction_type": dept.get("jurisdiction_type") or "District-wide",
                "jurisdiction_mapping": dept.get("jurisdiction_mapping") or "All",
                "contact_email_demo": dept.get("contact_email_demo") or "demo@example.invalid",
                "contact_channel": dept.get("contact_channel") or "Mock",
                "mock_webhook_id": dept.get("mock_webhook_id") or "MOCK-WH",
                "is_real_contact": "False",
                "notes": "Scenario 8 V4",
            }
        ],
        categories=[
            {
                "category_id": cat["category_id"],
                "category": cat["category"],
                "subcategory": cat["subcategory"],
                "responsible_department_id": dept["department_id"],
                "default_assignee": cat.get("default_assignee") or "Duty Officer",
                "sla_days": "2",
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": "",
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            }
        ],
        local_rules=[],
        fields=[],
    )
    assert v4_snap.is_valid, [e.format() for e in v4_snap.errors]
    svc.activate_snapshot(v4_snap, source_label="scenario-8", officer_id="duty_officer")

    tasks_after = client.get(
        f"/api/operations/grievances/{gid}/tasks", headers=OFFICER_HEADERS
    ).get_json()["tasks"]
    assert any(t["task_id"] == task["task_id"] and t["status"] == "DONE" for t in tasks_after)

    ev_after = client.get(
        f"/api/operations/grievances/{gid}/evidence", headers=OFFICER_HEADERS
    ).get_json()["items"]
    assert any(e["submission_id"] == ev["submission_id"] and e["review_status"] == "APPROVED" for e in ev_after)


def test_scenario_9_offline_retry_idempotency_and_ui_slots(tmp_path: Path) -> None:
    """Scenario #9: flaky offline/reconnect retries create exactly 1 ticket & 1 work order; UI slots render."""
    app, client, _, cat, dept = _boot_all_flags(tmp_path)
    db = app.extensions["axiom_ext_ctx"].db

    # Verify both Citizen Portal and Officer Console HTML include extension slots.
    citizen_html = client.get("/").get_data(as_text=True)
    assert "ext-citizen-form-slot" in citizen_html
    assert "ext-citizen-ticket-slot" in citizen_html
    console_html = client.get("/console").get_data(as_text=True)
    assert "ext-officer-ticket-slot" in console_html

    # Simulate 3 identical offline-reconnect retries using E05 DraftIdempotencyService.
    idem_svc = register_e05(db.registry, db)
    payload = {"raw_text": "Offline retry water leak report.", "taluka": "Nanded"}
    idem_key = "offline-key-001"

    def _create_once() -> dict:
        replay = idem_svc.check_or_replay(idem_key, payload)
        if replay is not None:
            return replay
        gid = db.next_grievance_id()

        def _inject(_grievance_id: str, ticket: dict, conn=None) -> HookResult:
            _ = conn
            ticket["idempotency_key"] = idem_key
            ticket["idempotency_payload"] = payload
            ticket["recovery_nonce"] = "nonce-offline-1"
            return HookResult(ok=True, handled=False)

        orig = list(db.registry.on_ticket_save_handlers)
        db.registry.on_ticket_save_handlers = [_inject, *orig]
        try:
            saved = db.save_ticket_bundle(
                grievance_id=gid,
                raw_text=payload["raw_text"],
                normalized_text=payload["raw_text"],
                masked_text=payload["raw_text"],
                language="en",
                intake_channel="TEXT",
                category=cat,
                department=dept,
                taluka=payload["taluka"],
                locality="Center",
                decision="AUTO_RESOLVED",
                priority="MEDIUM",
                urgency="MEDIUM",
                affected_scope="INDIVIDUAL",
                sentiment="CALM",
                confidence=0.91,
                ai_summary="Offline retry water leak.",
                policy_reasons=["ROUTINE"],
                precedent_ids=[],
                duplicate_match=None,
                sla_risk_tier="LOW",
                sla_risk_reason="ok",
                sla_alert=False,
                resolution_text="Dispatched.",
                audit_reasoning="idempotent test",
                total_latency_ms=2.0,
                model_name="stub-p3",
            )
            return {"grievance_id": gid, "status": saved["status"]}
        finally:
            db.registry.on_ticket_save_handlers = orig

    r1 = _create_once()
    r2 = _create_once()
    r3 = _create_once()
    assert r1["grievance_id"] == r2["grievance_id"] == r3["grievance_id"]
    wos = [w for w in db.list_work_orders() if w["grievance_id"] == r1["grievance_id"]]
    assert len(wos) == 1
