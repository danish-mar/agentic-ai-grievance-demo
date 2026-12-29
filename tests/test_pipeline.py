from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from langfuse.types import MaskOtelSpansParams, OtelSpanData, OtelSpanIdentifier

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB, SLAStats
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.intake import XKiroIntake
from demo_zero.observability import extract_trace_id, mask_otel_spans, mask_value
from demo_zero.pipeline import process_confirmed_grievance
from demo_zero.policy import assess_sla_risk, evaluate_policy_gate, screen_sensitive_terms, scrub_pii
from demo_zero.web import create_app

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"


def _has_csv_pack(csv_dir: Path) -> bool:
    return all((csv_dir / name).is_file() for name in REQUIRED_CSVS)


def _is_municipal_fixture(csv_dir: Path) -> bool:
    """Identify the 20/30/800 municipal fixture by content signature, not merely filenames."""
    if not _has_csv_pack(csv_dir):
        return False
    try:
        cats = _load_pack_categories(csv_dir)
        cat_ids = {str(c.get("category_id") or "").strip() for c in cats}
        if not {"C001", "C010", "C013", "C030"}.issubset(cat_ids):
            return False
        with (csv_dir / "department_directory.csv").open("r", encoding="utf-8-sig", newline="") as f:
            dept_count = sum(1 for _ in csv.DictReader(f))
        return len(cats) == 30 and dept_count == 20
    except Exception:
        return False


def _is_municipal_pack_available() -> bool:
    return _is_municipal_fixture(Settings.from_env().csv_dir)


def _as_bool(value: str | bool | int | None) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _load_pack_categories(csv_dir: Path) -> list[dict[str, str]]:
    with (csv_dir / "grievance_category_master.csv").open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _pick_category_row(
    cats: list[dict],
    preferred_id: str,
    *,
    sensitive: bool | None = None,
    identity_hiding: bool | None = None,
    auto_resolution_allowed: bool | None = None,
    max_sla_days: int | None = None,
    exclude_ids: set[str] | None = None,
) -> dict:
    for cat in cats:
        if cat["category_id"] == preferred_id:
            return cat
    exclude = exclude_ids or set()
    for cat in cats:
        if cat["category_id"] in exclude:
            continue
        if sensitive is not None and _as_bool(cat.get("sensitive")) != sensitive:
            continue
        if identity_hiding is not None and _as_bool(cat.get("identity_hiding")) != identity_hiding:
            continue
        if auto_resolution_allowed is not None and _as_bool(cat.get("auto_resolution_allowed")) != auto_resolution_allowed:
            continue
        if max_sla_days is not None and int(cat.get("sla_days", 999)) > max_sla_days:
            continue
        return cat
    raise AssertionError(f"No matching category found (preferred={preferred_id})")


def _test_settings(tmp_path: Path) -> Settings:
    base = Settings.from_env()
    csv_dir = base.csv_dir if _has_csv_pack(base.csv_dir) else UNSEEN_COLLEGE_CSV_DIR
    return replace(
        base,
        csv_dir=csv_dir,
        xkiro_api_key="",
        gemini_api_key="",
        decision_backend="gemini",
        embedding_model="local",
        langfuse_public_key="",
        langfuse_secret_key="",
        officer_api_token="test-officer-secret",
        officer_tokens={"priya": "test-officer-secret", "arjun": "test-arjun-secret"},
        db_path=tmp_path / "test_demo.db",
        confidence_threshold=0.80,
        top2_sensitive_floor=0.15,
        rag_sim_floor=0.80,
        grounding_floor=0.75,
        dup_sim_cutoff=0.80,
        dup_cross_area_cutoff=0.90,
        pii_prob_floor=0.55,
        missing_info_threshold=0.55,
        sla_open_load_floor=2.0,
    )


def _decision(
    *,
    category_id: str,
    confidence: float = 0.95,
    top2: list[CandidateScore] | None = None,
    urgency: str = "MEDIUM",
    sentiment: str = "CALM",
    scope: str = "INDIVIDUAL",
    missing_prob: float = 0.05,
    pii_prob: float = 0.05,
) -> DecisionResult:
    return DecisionResult(
        category_id=category_id,
        confidence=confidence,
        top2_candidates=top2
        or [CandidateScore(category_id=category_id, prob=confidence, sensitive=False)],
        all_probabilities={category_id: confidence},
        urgency=urgency,
        urgency_confidence=0.95,
        sentiment=sentiment,
        affected_scope=scope,
        missing_critical_info=missing_prob >= 0.55,
        missing_info_prob=missing_prob,
        contains_pii=pii_prob >= 0.55,
        contains_pii_prob=pii_prob,
        model="stub-system-one",
        latency_ms=12.3,
        input_tokens=100,
    )


def _grounding(category_id: str, sim: float = 0.78) -> list[dict]:
    return [
        {
            "grievance_id": "GRV-00010",
            "category_id": category_id,
            "sensitive": 0,
            "similarity": sim,
            "resolution_text": "Verified service ticket processed by department desk.",
        }
    ]


def test_csv_seed_integrity(tmp_path: Path) -> None:
    """Municipal fixture-specific integrity check (20 depts / 30 cats / 800 history rows)."""
    if not _is_municipal_pack_available():
        pytest.skip("Active CSV_DIR is not the 20/30/800 municipal fixture.")
    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        seeded = db.seed_from_csvs(s.csv_dir)
        assert seeded["categories"] == 30
        assert seeded["departments"] == 20
        assert seeded["history"] == 800
    finally:
        db.close()


def test_pii_scrubbing_and_trace_masking() -> None:
    raw = (
        "My name is Ayaka Kamisato, phone 9876543210, email ayaka@example.com, "
        "Aadhaar 1234 5678 9012, Flat No. B-402, car MH-26-AB-1234 near Nanded."
    )
    cleaned = scrub_pii(raw)
    assert "Ayaka" not in cleaned
    assert "9876543210" not in cleaned
    assert "ayaka@example.com" not in cleaned
    assert "1234 5678 9012" not in cleaned
    assert "B-402" not in cleaned
    assert "MH-26-AB-1234" not in cleaned

    dev_raw = "माझे नाव प्रिया कुलकर्णी आहे, मोबाईल 9876543211."
    dev_cleaned = scrub_pii(dev_raw)
    assert "प्रिया" not in dev_cleaned
    assert "9876543211" not in dev_cleaned

    masked_obj = mask_value(
        {
            "text": raw,
            "nested": [raw],
            "api_key": "secret-123",
            "access_token": "tok-xyz",
            "x-officer-token": "off-xyz",
        }
    )
    assert "9876543210" not in masked_obj["text"]
    assert "ayaka@example.com" not in masked_obj["nested"][0]
    assert masked_obj["api_key"] == "[REDACTED_SECRET]"
    assert masked_obj["access_token"] == "[REDACTED_SECRET]"
    assert masked_obj["x-officer-token"] == "[REDACTED_SECRET]"

    span_id = OtelSpanIdentifier(trace_id="0" * 32, span_id="1" * 16)
    span_data = OtelSpanData(
        trace_id="0" * 32,
        span_id="1" * 16,
        parent_span_id=None,
        name="grievance_pipeline",
        instrumentation_scope_name="langfuse-sdk",
        instrumentation_scope_version="5.3.0",
        attributes=MappingProxyType(
            {"input": raw, "authorization": "Bearer xyz", "access_token": "tok-secret"}
        ),
        resource_attributes=MappingProxyType({}),
    )
    res = mask_otel_spans(params=MaskOtelSpansParams(spans=MappingProxyType({span_id: span_data})))
    patch = res.span_patches[span_id]
    assert patch is not None
    assert "9876543210" not in patch.set_attributes["input"]
    assert "MH-26-AB-1234" not in patch.set_attributes["input"]
    assert "authorization" in patch.delete_attributes
    assert "access_token" in patch.delete_attributes
    assert extract_trace_id("https://cloud.langfuse.com/project/p1/traces/" + ("a" * 32)) == "a" * 32


def test_xkiro_scrubs_pii_before_remote_call(tmp_path: Path) -> None:
    s = replace(_test_settings(tmp_path), xkiro_api_key="sk-test", xkiro_model="stub-model")
    intake = XKiroIntake(s)
    captured: list[str] = []

    class FakeMsg:
        content = '{"normalized_english": "Sparking wire near school.", "language": "en", "broad_location_taluka": "Nanded", "broad_location_locality": "School", "summary": "Sparking wire", "missing_details": []}'

    class FakeChoice:
        message = FakeMsg()

    class FakeResp:
        choices = [FakeChoice()]

    class FakeCompletions:
        def create(self, **kwargs):
            captured.append(kwargs["messages"][1]["content"])
            return FakeResp()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    intake.client = FakeClient()
    res = intake.parse("My name is Ayaka, phone 9876543210. Sparking wire near school.")
    assert len(captured) == 1
    assert "9876543210" not in captured[0]
    assert "Ayaka" not in captured[0]
    assert res.pii_scrubbed_upstream is True


def test_sensitive_recall_100_percent_across_master(tmp_path: Path) -> None:
    """Generic dataset portability test: every sensitive category in any compatible pack is held."""
    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        sensitive_cats = [c for c in cats if bool(c["sensitive"])]
        assert len(sensitive_cats) >= 1, f"Expected at least 1 sensitive category in {s.csv_dir}"
        for cat in sensitive_cats:
            dec = _decision(category_id=cat["category_id"], confidence=0.99)
            label, reasons, _ = evaluate_policy_gate(cat, dec, _grounding(cat["category_id"]))
            assert label == "HUMAN_REVIEW", f"Sensitive category {cat['category_id']} leaked to auto-resolve!"
            assert any(r.startswith("SENSITIVE_FLAG:") for r in reasons)
    finally:
        db.close()


def test_policy_gate_guards_and_fail_closed_checks(tmp_path: Path) -> None:
    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
        routine_id = routine_cat["category_id"]
        other_routine_cat = _pick_category_row(
            cats, "C009", sensitive=False, auto_resolution_allowed=True, exclude_ids={routine_id}
        )
        other_routine_id = other_routine_cat["category_id"]
        sens_cat = _pick_category_row(cats, "C010", sensitive=True)
        sens_id = sens_cat["category_id"]
        high_sla_cat = _pick_category_row(cats, "C008", sensitive=False, max_sla_days=2)

        # Routine high confidence WITH matching-category grounding passes
        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.92),
            _grounding(routine_id, sim=0.75),
        )
        assert label == "AUTO_RESOLVED"
        assert reasons[0].startswith("ROUTINE_PASS:")

        # Missing grounding precedent forces HUMAN_REVIEW (fail-closed)
        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95),
            [],
        )
        assert label == "HUMAN_REVIEW"
        assert any("NO_GROUNDING_PRECEDENT" in r for r in reasons)

        # CRITICAL urgency or LOCALITY_OR_CAMPUS scope forces HUMAN_REVIEW
        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95, urgency="CRITICAL"),
            _grounding(routine_id),
        )
        assert label == "HUMAN_REVIEW"
        assert any("CRITICAL_OR_WIDE_SCOPE" in r for r in reasons)

        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95, scope="LOCALITY_OR_CAMPUS"),
            _grounding(routine_id),
        )
        assert label == "HUMAN_REVIEW"
        assert any("CRITICAL_OR_WIDE_SCOPE" in r for r in reasons)

        # Independent multilingual sensitive term screen escalates even on routine class
        assert screen_sensitive_terms("Office clerk asked for laach / लाच")
        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95),
            _grounding(routine_id),
            has_sensitive_term_hit=True,
        )
        assert label == "HUMAN_REVIEW"
        assert any("MULTILINGUAL_TERM_SCREEN" in r for r in reasons)

        # High PII probability forces HUMAN_REVIEW
        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95, pii_prob=0.80),
            _grounding(routine_id),
        )
        assert label == "HUMAN_REVIEW"
        assert any("PII_REVIEW_GUARD" in r for r in reasons)

        # Runner-up sensitive neighbor >= 0.15 forces HUMAN_REVIEW
        dec_neighbor = _decision(
            category_id=other_routine_id,
            confidence=0.84,
            top2=[
                CandidateScore(other_routine_id, 0.84, False),
                CandidateScore(sens_id, 0.16, True),
            ],
        )
        label, reasons, _ = evaluate_policy_gate(other_routine_cat, dec_neighbor, _grounding(other_routine_id))
        assert label == "HUMAN_REVIEW"
        assert any("SENSITIVE_NEIGHBOR_GUARD" in r for r in reasons)

        # Cross-category RAG sensitive precedent >= 0.72 forces HUMAN_REVIEW
        label, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95),
            [{"grievance_id": "GRV-00110", "category_id": sens_id, "sensitive": 1, "similarity": 0.76}],
            rag_sim_floor=0.72,
        )
        assert label == "HUMAN_REVIEW"
        assert any("RAG_SENSITIVE_GUARD" in r for r in reasons)

        # Multi-signal anti-fatigue SLA rule: open_load alone raises MODERATE, not HIGH.
        sla_mod = assess_sla_risk(
            routine_cat,
            SLAStats(tier="CATEGORY", sample_size=15, breach_rate=0.20, p75_days=5.0, overdue_open_count=4, open_load_ratio=2.5),
            recurrence_count=0,
            open_load_floor=2.0,
        )
        assert sla_mod.risk_tier == "MODERATE"
        assert sla_mod.alert is False
        assert "dept_load=2.50x" in sla_mod.reason

        sla_high = assess_sla_risk(
            high_sla_cat,
            SLAStats(tier="CATEGORY", sample_size=18, breach_rate=0.89, p75_days=6.0, overdue_open_count=12, open_load_ratio=1.2),
            recurrence_count=0,
            open_load_floor=2.0,
        )
        assert sla_high.risk_tier == "HIGH"
        assert sla_high.alert is True

        from demo_zero.embeddings import resolve_local_hf_model
        assert resolve_local_hf_model("bge-small") == ("BAAI/bge-small-en-v1.5", 384)
    finally:
        db.close()


def test_rag_cross_category_and_dispute_and_group_fanout(tmp_path: Path) -> None:
    s = replace(_test_settings(tmp_path), grounding_floor=0.10)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
        dup_cat = _pick_category_row(
            cats, "C008", sensitive=False, auto_resolution_allowed=True, exclude_ids={routine_cat["category_id"]}
        )
        query_cat = _pick_category_row(
            cats,
            "C028",
            sensitive=False,
            exclude_ids={routine_cat["category_id"], dup_cat["category_id"]},
        )
        expected_sens_cat = _pick_category_row(cats, "C010", sensitive=True)

        precs = db.find_precedents("exposed wire sparking near school", category_id=query_cat["category_id"], top_k=3)
        assert any(
            (p["category_id"] == expected_sens_cat["category_id"] or p["sensitive"] == 1)
            for p in precs
        )

        class StubEngine:
            MODEL_NAME = "stub-system-one"

            def evaluate(self, complaint_input: str) -> DecisionResult:
                if "certificate" in complaint_input.lower():
                    return _decision(category_id=routine_cat["category_id"], confidence=0.95)
                return _decision(
                    category_id=dup_cat["category_id"],
                    confidence=0.95,
                    urgency="HIGH",
                    scope="STREET_OR_BUILDING",
                )

        # 1. Routine auto-dispatch -> Pending Citizen Confirmation (NOT Resolved) -> Confirm/Dispute
        out1 = process_confirmed_grievance(
            db=db,
            decision_engine=StubEngine(),
            settings=s,
            raw_text="My caste certificate is pending in Vazirabad.",
            normalized_english="My caste certificate is pending in Vazirabad.",
            language="en",
            taluka="Nanded",
            locality="Vazirabad",
            ai_summary="Certificate delay",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="TEST",
        )
        if out1["decision_label"] == "AUTO_RESOLVED":
            assert out1["saved"]["status"] == "Pending Citizen Confirmation"
            assert "dispatched" in (out1["resolution_text"] or "").lower()
        assert out1["saved"].get("access_token")
        assert db.verify_ticket_token(out1["saved"]["grievance_id"], out1["saved"]["access_token"]) is True
        assert db.verify_ticket_token(out1["saved"]["grievance_id"], "wrong-token") is False

        disputed = db.dispute_grievance(out1["saved"]["grievance_id"], reason="Still pending")
        assert disputed is not None
        assert disputed["status"] == "In Progress"
        assert disputed["review_queue"] == "HUMAN_REVIEW"
        assert disputed["disputed"] == 1
        assert "access_token_hash" not in disputed

        # 2. Duplicate grouping + Approve fan-out notifications
        d1 = process_confirmed_grievance(
            db=db,
            decision_engine=StubEngine(),
            settings=s,
            raw_text="Drain blocked on Station Road Bhokar.",
            normalized_english="Drain blocked on Station Road Bhokar.",
            language="en",
            taluka="Bhokar",
            locality="Station Road Bhokar",
            ai_summary="Blocked drain",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="TEST",
        )
        if d1["saved"]["status"] in {"Pending Citizen Confirmation", "Resolved", "Closed"}:
            db.dispute_grievance(d1["saved"]["grievance_id"], reason="Still blocked")
        d2 = process_confirmed_grievance(
            db=db,
            decision_engine=StubEngine(),
            settings=s,
            raw_text="Drainage overflowing near Station Road Bhokar.",
            normalized_english="Drainage overflowing near Station Road Bhokar.",
            language="en",
            taluka="Bhokar",
            locality="Station Road Bhokar",
            ai_summary="Overflowing drain",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="TEST",
        )
        assert d2["duplicate"] is not None
        grp_id = d2["saved"]["group_id"]
        assert grp_id is not None

        res_grp = db.update_group_status(grp_id, "APPROVE")
        assert res_grp == {"group_id": grp_id, "status": "APPROVED", "officer_id": "duty_officer"}
        db.officer_update_status(d2["saved"]["grievance_id"], "Resolved", "Drain cleared.")

        t1 = db.get_grievance(d1["saved"]["grievance_id"])
        t2 = db.get_grievance(d2["saved"]["grievance_id"])
        assert t1 is not None and any("Status update" in n["message"] for n in t1["notifications"])
        assert t2 is not None and any("Status update" in n["message"] for n in t2["notifications"])
        assert all(grp_id not in n["message"] for n in t1["notifications"])

        # Backlog-aware SLA stats check
        sla_stats = db.compute_sla_stats(
            dup_cat["category_id"],
            dup_cat["responsible_department_id"],
            int(dup_cat["sla_days"]),
        )
        assert sla_stats.overdue_open_count >= 0
        assert sla_stats.open_load_ratio >= 0.0
    finally:
        db.close()


def test_web_ui_endpoints_and_auth(tmp_path: Path) -> None:
    s = _test_settings(tmp_path)
    cats = _load_pack_categories(s.csv_dir)
    routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
    routine_id = routine_cat["category_id"]
    target_dept_id = routine_cat["responsible_department_id"]
    expected_cat_count = len(cats)
    officer_hdr = {"X-Officer-Token": s.officer_api_token}

    class StubEngine:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, complaint_input: str) -> DecisionResult:
            return _decision(category_id=routine_id, confidence=0.96)

    app = create_app(settings=s, decision_engine_override=StubEngine())
    client = app.test_client()

    assert client.get("/").status_code == 200
    meta = client.get("/api/meta").get_json()
    assert meta["seeded"]["categories"] == expected_cat_count
    assert meta["officer_auth_required"] is True
    assert client.get("/api/categories").status_code == 200
    assert client.get("/api/departments").status_code == 200

    # Officer endpoints reject unauthenticated requests
    assert client.get("/api/queue").status_code == 401
    assert client.get("/api/grievances").status_code == 401
    assert client.get("/api/grievances/history").status_code == 401
    assert client.get("/api/audits").status_code == 401
    assert client.get("/api/audit-logs").status_code == 401
    assert client.post("/api/bench", json={"use_intake": False}).status_code == 401
    bench_ok = client.post("/api/bench", headers=officer_hdr, json={"use_intake": False})
    assert bench_ok.status_code == 200

    draft = client.post("/api/intake/draft", json={"text": "Caste certificate delay in Vazirabad", "use_intake": False})
    assert draft.status_code == 200
    d_json = draft.get_json()

    created = client.post(
        "/api/grievances",
        json={
            "raw_text": d_json["raw_text"],
            "normalized_english": d_json["normalized_english"],
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Vazirabad",
            "ai_summary": d_json["ai_summary"],
        },
    )
    assert created.status_code == 201
    c_json = created.get_json()
    # C0.7: citizen submission response omits internal trace URL, precedent IDs, and officer fields.
    assert "langfuse_trace_url" not in c_json
    assert "precedents" not in c_json
    assert "audit_logs" not in c_json
    gid = c_json["grievance_id"]
    tok = c_json["access_token"]
    assert tok

    # Citizen endpoint requires ticket token (or officer for read)
    assert client.get(f"/api/grievances/{gid}").status_code == 401
    assert client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": "bad"}).status_code == 401
    assert client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": tok}).status_code == 200
    assert client.get(f"/api/grievances/{gid}", headers=officer_hdr).status_code == 200

    # Confirm/dispute require citizen token AND a valid lifecycle state (cannot dispute/confirm In Progress).
    assert client.post(f"/api/grievances/{gid}/dispute", json={"reason": "Not fixed"}).status_code == 401
    if c_json["status"] == "In Progress":
        assert (
            client.post(
                f"/api/grievances/{gid}/dispute",
                headers={"X-Ticket-Token": tok},
                json={"reason": "Too early"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/grievances/{gid}/confirm",
                headers={"X-Ticket-Token": tok},
            ).status_code
            == 409
        )
        resolved = client.patch(
            f"/api/grievances/{gid}/status",
            headers=officer_hdr,
            json={"status": "Resolved", "resolution_text": "Desk updated application."},
        )
        assert resolved.status_code == 200
    dispute = client.post(
        f"/api/grievances/{gid}/dispute",
        headers={"X-Ticket-Token": tok},
        json={"reason": "Not fixed"},
    )
    assert dispute.status_code == 200
    assert dispute.get_json()["disputed"] == 1

    # Officer endpoints work with named X-Officer-Token and audit records officer identity
    me = client.get("/api/officer/me", headers=officer_hdr)
    assert me.status_code == 200
    assert me.get_json()["officer_id"] == "priya"
    assert client.get("/api/queue", headers=officer_hdr).status_code == 200
    assert client.get("/api/grievances/history?limit=5", headers=officer_hdr).status_code == 200
    assert client.get("/api/audit-logs?limit=5", headers=officer_hdr).status_code == 200
    assigned = client.patch(
        f"/api/grievances/{gid}/assign",
        headers=officer_hdr,
        json={"department_id": target_dept_id, "assignee": "Senior Clerk"},
    )
    assert assigned.status_code == 200
    assigned_json = assigned.get_json()
    assert assigned_json["assignee"] == "Senior Clerk"
    assert any("[officer=priya]" in a["reasoning"] for a in assigned_json["audit_logs"])
    wo = client.post(
        "/api/work-orders",
        headers=officer_hdr,
        json={"grievance_id": gid, "department_id": target_dept_id, "event_type": "ESCALATION"},
    )
    assert wo.status_code == 201


def test_civic_console_routes_and_non_pii_summary(tmp_path: Path) -> None:
    s = _test_settings(tmp_path)
    cats = _load_pack_categories(s.csv_dir)
    routine_id = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)["category_id"]
    officer_hdr = {"X-Officer-Token": s.officer_api_token}

    class StubEngine:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, complaint_input: str) -> DecisionResult:
            return _decision(category_id=routine_id, confidence=0.96)

    app = create_app(settings=s, decision_engine_override=StubEngine())
    client = app.test_client()

    # Existing "/" serves restyled AXIOM ZERO Citizen Portal alongside "/console"
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert b"Municipal Grievance Management System" in r_home.data

    r_console = client.get("/console")
    assert r_console.status_code == 200
    assert b"AXIOM" in r_console.data

    # Seed one ticket with PII to confirm public summary contains ZERO ticket text or PII
    client.post(
        "/api/grievances",
        json={
            "raw_text": "My name is SecretCitizen, phone 9876543210. Certificate delayed.",
            "normalized_english": "Certificate delayed in Vazirabad.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Vazirabad",
            "ai_summary": "Certificate delay",
        },
    )

    summary_res = client.get("/api/console/summary")
    assert summary_res.status_code == 200
    summary_raw = summary_res.get_data(as_text=True)
    assert "SecretCitizen" not in summary_raw
    assert "9876543210" not in summary_raw
    summary = summary_res.get_json()
    for key in ("total_grievances", "age_bands", "departments", "top_breaches", "sparklines"):
        assert key in summary

    # Officer console endpoints reject unauthenticated callers
    for path in ("/api/console/groups", "/api/console/work-orders", "/api/console/overdue"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=officer_hdr).status_code == 200

    # Queue search and priority filters work
    q_res = client.get("/api/queue?search=Vazirabad&priority=MEDIUM", headers=officer_hdr)
    assert q_res.status_code == 200


def test_unseen_college_csv_pack_and_no_sla_double_count(tmp_path: Path) -> None:
    college_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    s = replace(_test_settings(tmp_path), csv_dir=college_dir)
    db = GrievanceDB(s.db_path)
    try:
        seeded = db.seed_from_csvs(college_dir, force=True)
        assert seeded["departments"] == 6
        assert seeded["categories"] == 12
        assert seeded["history"] == 60
        cats = db.get_categories()
        assert all(c["category_id"].startswith("COL") for c in cats)

        # Category-scoped overdue sum must equal unique overdue count (zero dept double-counting)
        ref = db._snapshot_ref_date()
        unique_overdue = db.conn.execute(
            "SELECT COUNT(*) FROM grievances WHERE status NOT IN ('Resolved','Closed') AND (julianday(?) - julianday(submission_date)) > sla_days",
            (ref,),
        ).fetchone()[0]
        sum_cat_overdue = sum(
            db.compute_sla_stats(c["category_id"], c["responsible_department_id"], int(c["sla_days"])).overdue_open_count
            for c in cats
        )
        assert sum_cat_overdue == int(unique_overdue)

        # Every sensitive campus category must unconditionally route to HUMAN_REVIEW
        sens_cats = [c for c in cats if bool(c["sensitive"])]
        assert len(sens_cats) == 3
        for c in sens_cats:
            label, reasons, _ = evaluate_policy_gate(
                c, _decision(category_id=c["category_id"], confidence=0.99), _grounding(c["category_id"])
            )
            assert label == "HUMAN_REVIEW"
            assert any(r.startswith("SENSITIVE_FLAG:") for r in reasons)
    finally:
        db.close()


def test_rag_sensitive_guard_fires_on_routine_category_and_no_locality_dup_bypass(tmp_path: Path) -> None:
    """Hand-made guard test: routine category with a high-similarity sensitive precedent must trigger
    RAG_SENSITIVE_GUARD, and Bucket-B must not force-match unrelated same-locality complaints."""
    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        routine_cat = _pick_category_row(cats, "C003", sensitive=False, auto_resolution_allowed=True)
        routine_id = routine_cat["category_id"]
        cat_dup = _pick_category_row(
            cats, "C009", sensitive=False, auto_resolution_allowed=True, exclude_ids={routine_id}
        )
        dup_id = cat_dup["category_id"]
        dept_dup = db.get_department(cat_dup["responsible_department_id"])
        sens_cat = _pick_category_row(cats, "C010", sensitive=True)
        assert routine_cat is not None and not routine_cat["sensitive"]
        assert cat_dup is not None and dept_dup is not None

        # Hand-made complaint worded near routine category whose nearest resolved precedent is sensitive
        sensitive_precedent = [
            {
                "grievance_id": "GRV-00110",
                "category_id": sens_cat["category_id"],
                "sensitive": 1,
                "resolution_text": "Emergency isolation executed by electrical safety team.",
                "similarity": 0.84,
            },
            {
                "grievance_id": "GRV-00012",
                "category_id": routine_id,
                "sensitive": 0,
                "resolution_text": "Pipeline valve replaced.",
                "similarity": 0.81,
            },
        ]
        lbl, reasons, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_id, confidence=0.95, urgency="LOW", scope="STREET_OR_BUILDING"),
            sensitive_precedent,
            has_sensitive_term_hit=False,
            conf_threshold=s.confidence_threshold,
            top2_prob_floor=s.top2_sensitive_floor,
            rag_sim_floor=s.rag_sim_floor,
            grounding_floor=s.grounding_floor,
            pii_prob_floor=s.pii_prob_floor,
        )
        assert lbl == "HUMAN_REVIEW"
        assert any(r.startswith("RAG_SENSITIVE_GUARD:") and "GRV-00110" in r for r in reasons)

        # Bucket-B must NOT match unrelated complaints just because locality string matches
        db.save_ticket_bundle(
            grievance_id="GRV-09901",
            raw_text="Broken streetlamp pole beside school gate.",
            normalized_text="Broken streetlamp pole beside school gate.",
            masked_text="Broken streetlamp pole beside school gate.",
            language="en",
            intake_channel="TEST",
            category=cat_dup,
            department=dept_dup,
            taluka="Nanded",
            locality="Vazirabad",
            decision="HUMAN_REVIEW",
            priority="LOW",
            urgency="LOW",
            affected_scope="STREET_OR_BUILDING",
            sentiment="CALM",
            confidence=0.90,
            ai_summary="Streetlamp issue",
            policy_reasons=["TEST"],
            precedent_ids=[],
            duplicate_match=None,
            sla_risk_tier="LOW",
            sla_risk_reason="test",
            sla_alert=False,
            resolution_text=None,
            audit_reasoning="test",
            total_latency_ms=10.0,
        )
        unrelated = db.find_duplicate_candidate(
            "Quarterly transformer billing meter calibration request.",
            dup_id,
            "Nanded",
            "Vazirabad",
            sim_cutoff=s.dup_sim_cutoff,
            cross_area_cutoff=s.dup_cross_area_cutoff,
        )
        assert unrelated is None

        # Cross-area exact duplicate matches only above stricter cross_area_cutoff
        dup_cross = db.find_duplicate_candidate(
            "Broken streetlamp pole beside school gate.",
            dup_id,
            "Bhokar",
            "Station Road",
            sim_cutoff=s.dup_sim_cutoff,
            cross_area_cutoff=s.dup_cross_area_cutoff,
        )
        assert dup_cross is not None and dup_cross["match_scope"] == "CROSS_AREA"
    finally:
        db.close()


def test_no_recursive_resolution_text_wrapping_open_or_confirmed(tmp_path: Path) -> None:
    """Submitting identical routine complaints (both while Pending Confirmation and after Confirm/Closed)
    must never nest 'Work order WO-' dispatch wrappers or repeat policy_note."""
    s = replace(_test_settings(tmp_path), grounding_floor=0.10)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
        routine_id = routine_cat["category_id"]
        policy_note = routine_cat["policy_note"].strip().rstrip(".")

        class StubRoutine:
            MODEL_NAME = "stub-system-one"

            def evaluate(self, complaint_input: str) -> DecisionResult:
                return _decision(category_id=routine_id, confidence=0.98, urgency="LOW", scope="INDIVIDUAL")

        if routine_id == "C013":
            msg = "My income certificate application at tehsil office is still pending."
        else:
            prec = db.conn.execute(
                """
                SELECT normalized_text FROM grievances
                WHERE category_id = ? AND status = 'Resolved'
                  AND resolution_text IS NOT NULL AND TRIM(resolution_text) != ''
                LIMIT 1
                """,
                (routine_id,),
            ).fetchone()
            msg = str(prec["normalized_text"]) if prec else f"{routine_cat['subcategory']} request is still pending."
        out1 = process_confirmed_grievance(
            db=db, decision_engine=StubRoutine(), settings=s,
            raw_text=msg, normalized_english=msg, language="en",
            taluka="", locality="", ai_summary=msg,
            intake_model="direct", intake_ms=0.0, intake_channel="TEST",
        )
        assert out1["decision_label"] == "AUTO_RESOLVED"
        res1 = out1["resolution_text"] or ""
        assert res1.count("Work order WO-") == 1
        assert res1.count(policy_note) == 1

        # (a) Submit identical routine complaint while first is Pending Citizen Confirmation
        out2 = process_confirmed_grievance(
            db=db, decision_engine=StubRoutine(), settings=s,
            raw_text=msg, normalized_english=msg, language="en",
            taluka="", locality="", ai_summary=msg,
            intake_model="direct", intake_ms=0.0, intake_channel="TEST",
        )
        assert out2["decision_label"] == "AUTO_RESOLVED"
        res2 = out2["resolution_text"] or ""
        assert res2.count("Work order WO-") == 1
        assert res2.count(policy_note) == 1

        # (b) Confirm first ticket (status -> Closed) and submit identical third complaint
        closed = db.confirm_grievance(out1["saved"]["grievance_id"])
        assert closed is not None and closed["status"] == "Closed"
        out3 = process_confirmed_grievance(
            db=db, decision_engine=StubRoutine(), settings=s,
            raw_text=msg, normalized_english=msg, language="en",
            taluka="", locality="", ai_summary=msg,
            intake_model="direct", intake_ms=0.0, intake_channel="TEST",
        )
        assert out3["decision_label"] == "AUTO_RESOLVED"
        res3 = out3["resolution_text"] or ""
        assert res3.count("Work order WO-") == 1
        assert res3.count(policy_note) == 1
    finally:
        db.close()


def test_web_security_hardening_uploads_limits_and_headers(tmp_path: Path) -> None:
    """Verify security headers, _safe_limit clamping, text cap, MIME allowlist incl. codecs=opus, and 413 cap."""
    import io

    s = _test_settings(tmp_path)
    cats = _load_pack_categories(s.csv_dir)
    routine_id = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)["category_id"]
    officer_hdr = {"X-Officer-Token": s.officer_api_token}

    class StubEngine:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, complaint_input: str) -> DecisionResult:
            return _decision(category_id=routine_id, confidence=0.95)

    app = create_app(settings=s, decision_engine_override=StubEngine())
    client = app.test_client()

    # Security headers present on responses + offline local Tailwind served
    r_home = client.get("/")
    assert r_home.headers.get("X-Content-Type-Options") == "nosniff"
    assert r_home.headers.get("X-Frame-Options") == "DENY"
    assert r_home.headers.get("Referrer-Policy") == "no-referrer"
    assert b"cdn.tailwindcss.com" not in r_home.data
    assert b"fonts.googleapis.com" not in r_home.data
    assert client.get("/static/tailwind.js").status_code == 200
    r_con = client.get("/console")
    assert b"cdn.tailwindcss.com" not in r_con.data
    assert b"fonts.googleapis.com" not in r_con.data

    # Bad/huge limit params do not crash or dump unbounded rows
    assert client.get("/api/audit-logs?limit=notanumber", headers=officer_hdr).status_code == 200
    assert client.get("/api/queue?limit=999999", headers=officer_hdr).status_code == 200
    assert client.get("/api/console/overdue?limit=-5", headers=officer_hdr).status_code == 200

    # Text > 2000 chars rejected cleanly
    assert client.post("/api/intake/draft", json={"text": "a" * 2001, "use_intake": False}).status_code == 400
    assert client.post("/api/grievances", json={"raw_text": "a" * 2001}).status_code == 400

    # Unsupported MIME rejected; audio/webm;codecs=opus passes MIME check (stops at missing GEMINI_API_KEY -> 400)
    r_bad_mime = client.post(
        "/api/intake/draft",
        data={"audio": (io.BytesIO(b"hello"), "evil.txt", "text/plain")},
        content_type="multipart/form-data",
    )
    assert r_bad_mime.status_code == 400
    assert "Unsupported audio type" in r_bad_mime.get_json()["error"]

    r_opus = client.post(
        "/api/intake/draft",
        data={"audio": (io.BytesIO(b"fakewebm"), "voice.webm", "audio/webm;codecs=opus")},
        content_type="multipart/form-data",
    )
    assert r_opus.status_code == 400
    assert "Unsupported audio type" not in r_opus.get_json()["error"]
    assert "GEMINI_API_KEY" in r_opus.get_json()["error"]

    # Oversized upload (> 10 MB) rejected with 413 JSON
    r_big = client.post(
        "/api/intake/draft",
        data={"audio": (io.BytesIO(b"0" * (10 * 1024 * 1024 + 1024)), "big.wav", "audio/wav")},
        content_type="multipart/form-data",
    )
    assert r_big.status_code == 413
    assert "too large" in r_big.get_json()["error"].lower()


def test_red_team_no_cross_citizen_leak_query_token_or_raw_payload(tmp_path: Path) -> None:
    """Red-team checks: no other citizen text in precedents, identity_hiding hides both raw & normalized text,
    ?token= query param rejected, ai_summary PII scrubbed, and work_orders payload sanitized."""
    s = _test_settings(tmp_path)
    cats = _load_pack_categories(s.csv_dir)
    sens_cat = _pick_category_row(cats, "C010", sensitive=True, identity_hiding=True)
    routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
    sens_id = sens_cat["category_id"]
    sens_dept_id = sens_cat["responsible_department_id"]
    routine_id = routine_cat["category_id"]
    officer_hdr = {"X-Officer-Token": s.officer_api_token}

    class StubSens:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, complaint_input: str) -> DecisionResult:
            if "wire" in complaint_input.lower():
                return _decision(category_id=sens_id, confidence=0.95)
            return _decision(category_id=routine_id, confidence=0.95)

    app = create_app(settings=s, decision_engine_override=StubSens())
    client = app.test_client()

    # 1. Submit identity-hiding ticket with PII + spoofed ai_summary containing PII
    res = client.post(
        "/api/grievances",
        json={
            "raw_text": "My name is SecretAlice, phone 9876543210. Exposed wire sparking.",
            "normalized_english": "My name is SecretAlice, phone 9876543210. Exposed wire sparking.",
            "ai_summary": "My name is SecretAlice, phone 9876543210",
            "language": "en",
        },
    )
    assert res.status_code == 201
    data = res.get_json()
    gid = data["grievance_id"]
    tok = data["access_token"]
    assert "SecretAlice" not in data["ai_summary"]
    assert "9876543210" not in data["ai_summary"]

    # 2. Citizen submission response must NOT expose precedents list, unrelated ticket IDs, or internal trace URLs
    assert "precedents" not in data
    assert "langfuse_trace_url" not in data
    assert "audit_logs" not in data
    assert "duplicate_detected" in data
    assert isinstance(data["grounding_count"], int)

    # 3. ?token= query param must be rejected (header-only X-Ticket-Token)
    assert client.get(f"/api/grievances/{gid}?token={tok}").status_code == 401

    # 4. Authenticated read on identity_hiding ticket must hide BOTH raw_text and normalized_text
    got = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": tok}).get_json()
    assert got["raw_text"] == "[IDENTITY_HIDDEN]"
    assert got["normalized_text"] == "[IDENTITY_HIDDEN]"
    assert "access_token_hash" not in got

    # 5. Work-order payload sanitizes PII & ignores arbitrary extra keys
    wo = client.post(
        "/api/work-orders",
        headers=officer_hdr,
        json={
            "grievance_id": gid,
            "department_id": sens_dept_id,
            "event_type": "ESCALATION",
            "extra_secret": "do-not-store",
            "payload": {"note": "Contact 9876543210 asap", "ssn": "1234 5678 9012"},
        },
    )
    assert wo.status_code == 201
    wo_json = wo.get_data(as_text=True)
    assert "9876543210" not in wo_json
    assert "do-not-store" not in wo_json
    assert "1234 5678 9012" not in wo_json


def test_unseen_csv_aliases_indic_lang_pan_pii_and_sarvam_fallback(tmp_path: Path, monkeypatch) -> None:
    """Finale-readiness checks: alias-safe CSV bootloader + Devanagari language detection,
    PAN/honorific/call-name PII scrubbing without mangling civic terms, and Sarvam ASR failover."""
    # 1. Alias-safe unseen CSV pack with minimal optional columns & Marathi history text
    pack = tmp_path / "alias_csvs"
    pack.mkdir()
    (pack / "department_directory.csv").write_text(
        "dept_id,department,scope\n"
        "X1,Water Cell,Campus water supply\n",
        encoding="utf-8-sig",
    )
    (pack / "grievance_category_master.csv").write_text(
        "cat_id,domain,category_name,dept_id,department,sla,priority,auto_resolve,policy\n"
        "K01,Water,Cooler fault,X1,Water Cell,2,MEDIUM,True,Inspect cooler.\n",
        encoding="utf-8-sig",
    )
    (pack / "mock_grievance_history.csv").write_text(
        "id,raw_text,cat_id,dept_id,area,status,created_at\n"
        "T-01,वसतिगृहात पाणी फिल्टर बंद आहे.,K01,X1,Hostel A,Resolved,2026-10-01\n",
        encoding="utf-8-sig",
    )
    db = GrievanceDB(tmp_path / "alias.db")
    try:
        seeded = db.seed_from_csvs(pack, force=True)
        assert seeded["departments"] == 1
        assert seeded["categories"] == 1
        assert seeded["history"] == 1
        dept = db.get_department("X1")
        assert dept is not None and dept["mock_webhook_id"] == "MOCK-WEBHOOK-X1"
        row = db.conn.execute("SELECT language, broad_location_locality FROM grievances WHERE grievance_id='T-01'").fetchone()
        assert row["language"] == "indic"
        assert row["broad_location_locality"] == "Hostel A"
    finally:
        db.close()

    # 2. Enhanced PII scrubbing (PAN, honorifics, Call Name) without breaking civic terms
    raw = "Mr. Rahul Sharma submitted PAN ABCDE1234F. Call Alice at 9876543210 near Station Road Bhokar Town."
    cleaned = scrub_pii(raw)
    assert "Rahul Sharma" not in cleaned
    assert "ABCDE1234F" not in cleaned
    assert "Alice" not in cleaned
    assert "9876543210" not in cleaned
    assert "Station Road" in cleaned
    assert "Bhokar Town" in cleaned
    # Lowercase civic phrases must NOT be falsely scrubbed
    assert scrub_pii("Please call the clerk or contact office tomorrow.") == "Please call the clerk or contact office tomorrow."

    # 3. Sarvam ASR fallback triggers cleanly when Gemini key is absent or fails
    import io
    import json as _json
    import urllib.request

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return _json.dumps({"transcript": "Water leaking in Bhokar Town phone 9876543210", "language_code": "mr-IN"}).encode("utf-8")

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: _FakeResp())
    s = _test_settings(tmp_path)
    ik = XKiroIntake(s)
    res = ik.parse_audio(
        audio_bytes=b"fake-audio",
        mime_type="audio/wav",
        gemini_api_key="",
        known_localities=["Bhokar Town"],
        sarvam_api_key="test-sarvam-key",
        sarvam_stt_model="saaras:v4",
    )
    assert res.model == "sarvam:saaras:v4 (voice-fallback)"
    assert res.broad_location_locality == "Bhokar Town"
    assert "9876543210" not in res.normalized_english
    assert res.pii_scrubbed_upstream is True


def test_dual_backend_postgres_adapter_and_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from demo_zero.db import _HybridRow, _translate_sql_placeholders, is_postgres_url

    # 1. URL detection
    assert is_postgres_url("postgresql://user:pass@localhost:5432/axiom") is True
    assert is_postgres_url("postgres://user:pass@db/axiom") is True
    assert is_postgres_url("sqlite:///demo.db") is False
    assert is_postgres_url("") is False
    assert is_postgres_url(None) is False

    # 2. Placeholder translation leaves quoted '?' untouched & escapes all '%' for psycopg
    sql = "SELECT * FROM t WHERE a = ? AND b = 'what?''s' AND c NOT LIKE 'WO-%' AND d LIKE ? AND e = 100%"
    translated = _translate_sql_placeholders(sql)
    assert translated == "SELECT * FROM t WHERE a = %s AND b = 'what?''s' AND c NOT LIKE 'WO-%%' AND d LIKE %s AND e = 100%%"

    # 3. _HybridRow supports both positional and name indexing
    row = _HybridRow(["department_id", "cnt"], ("D01", 4))
    assert row[0] == "D01"
    assert row[1] == 4
    assert row["department_id"] == "D01"
    assert dict(row) == {"department_id": "D01", "cnt": 4}

    # 4. Settings reads DATABASE_URL from env
    monkeypatch.setenv("DATABASE_URL", "postgresql://demo:demo@127.0.0.1:5432/axiom_zero")
    env_settings = Settings.from_env()
    assert env_settings.database_url == "postgresql://demo:demo@127.0.0.1:5432/axiom_zero"

    # 5. GrievanceDB initializes PostgreSQL schema cleanly through injected adapter conn
    recorded: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self.rowcount = 1
            self.description = [SimpleNamespace(name="department_id")]

        def execute(self, q: str, params: Any = ()) -> None:
            recorded.append((q, params))

        def executemany(self, q: str, seq: list[Any]) -> None:
            recorded.append((q, seq))

        def fetchone(self) -> tuple[Any, ...]:
            return ("D01",)

        def fetchall(self) -> list[tuple[Any, ...]]:
            return [("D01",)]

    class _FakePgConn:
        def __init__(self) -> None:
            self.commits = 0
            self.closed = False

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def commit(self) -> None:
            self.commits += 1

        def close(self) -> None:
            self.closed = True

    fake_conn = _FakePgConn()
    pg_db = GrievanceDB(
        tmp_path / "unused.db",
        database_url="postgresql://demo:demo@127.0.0.1:5432/axiom_zero",
        _pg_conn=fake_conn,
    )
    try:
        assert pg_db.backend == "postgres"
        assert fake_conn.commits == 1
        schema_sql = recorded[0][0]
        assert "CREATE OR REPLACE FUNCTION julianday" in schema_sql
        assert "BIGSERIAL PRIMARY KEY" in schema_sql
        assert "BYTEA NOT NULL" in schema_sql

        dept = pg_db.get_department("D01")
        assert dept == {"department_id": "D01"}
        assert "%s" in recorded[-1][0]
        assert recorded[-1][1] == ("D01",)
    finally:
        pg_db.close()
        assert fake_conn.closed is True

    # 6. Default SQLite path still works with DATABASE_URL unset
    sqlite_db = GrievanceDB(tmp_path / "default.db", database_url="")
    try:
        assert sqlite_db.backend == "sqlite"
    finally:
        sqlite_db.close()
def test_qdrant_vector_store_scoping_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo_zero.vector_store import QdrantVectorStore, collection_name_for, point_id_for

    # 1. Collection names and point IDs isolate models & dimensions
    c_bge = collection_name_for("axiom", "bge:BAAI/bge-small-en-v1.5:384", 384)
    c_ngram = collection_name_for("axiom", "local-ngram-256", 256)
    assert c_bge != c_ngram
    assert c_bge.endswith("_384")
    assert c_ngram.endswith("_256")
    assert point_id_for("GRV-001", "model-a") != point_id_for("GRV-001", "model-b")
    assert point_id_for("GRV-001", "model-a") == point_id_for("GRV-001", "model-a")

    # 2. Settings reads QDRANT_* env vars
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333/")
    monkeypatch.setenv("QDRANT_COLLECTION", "test_col")
    s_env = Settings.from_env()
    assert s_env.qdrant_url == "http://127.0.0.1:6333"
    assert s_env.qdrant_collection == "test_col"

    # 3. GrievanceDB mirrors upserts & searches via vector_store with strict model filter
    captured_search: list[dict[str, Any]] = []
    upserted: list[tuple[str, int]] = []

    class _FakeStore:
        def upsert_points(self, *, model: str, items: list[tuple[str, list[float], dict[str, Any]]]) -> int:
            upserted.append((model, len(items)))
            return len(items)

        def search(
            self,
            *,
            query_vec: list[float],
            model: str,
            top_k: int = 10,
            category_id: str | None = None,
            grievance_ids: list[str] | None = None,
        ) -> list[dict[str, Any]]:
            captured_search.append(
                {
                    "model": model,
                    "top_k": top_k,
                    "category_id": category_id,
                    "grievance_ids": grievance_ids,
                }
            )
            if grievance_ids:
                return [{"grievance_id": grievance_ids[0], "score": 0.912, "payload": {"model": model}}]
            return []

    fake_store = _FakeStore()
    db = GrievanceDB(tmp_path / "qdrant.db", vector_store=fake_store)
    try:
        csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
        db.seed_from_csvs(csv_dir, force=True)
        n = db.ensure_embeddings()
        assert n == 60
        assert upserted == [(db.embedder.model_name, 60)]
        precs = db.find_precedents("water cooler leaking", top_k=3)
        assert precs and precs[0]["similarity"] == 0.912
        assert captured_search[0]["model"] == db.embedder.model_name
        assert len(captured_search[0]["grievance_ids"]) > 0
    finally:
        db.close()

    # 4. Graceful fallback to SQLite BLOB scan if vector_store raises
    class _BrokenStore:
        def upsert_points(self, **kw: Any) -> int:
            raise OSError("qdrant down")

        def search(self, **kw: Any) -> list[dict[str, Any]]:
            raise OSError("qdrant down")

    db2 = GrievanceDB(tmp_path / "qdrant_fallback.db", vector_store=_BrokenStore())
    try:
        db2.seed_from_csvs(Path(__file__).parent / "data" / "unseen_college_csvs", force=True)
        assert db2.ensure_embeddings() == 60
        precs2 = db2.find_precedents("water cooler leaking", top_k=3)
        assert len(precs2) == 3
    finally:
        db2.close()

    # 5. Instantiate real client cleanly (no network call on init)
    client = QdrantVectorStore("http://127.0.0.1:6333", collection_prefix="demo")
    assert client.url == "http://127.0.0.1:6333"


def test_p01_bucket_b_time_window_boundaries_and_auth_message(tmp_path: Path, monkeypatch) -> None:
    """P0.1: Bucket-B enforces explicit time window, rejects invalid dates/config, keeps synthetic
    rows out, supports independent toggle, and fixes the header-only X-Ticket-Token error message."""
    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        cat = _pick_category_row(cats, "C008", sensitive=False, auto_resolution_allowed=True)
        dept = db.get_department(cat["responsible_department_id"])
        assert dept is not None
        complaint = "Water pipeline burst near Market Square."

        def _insert_open(gid: str, sub_date: str | None, *, origin: str = "LIVE_DEMO", loc: str = "Market Square") -> None:
            saved = db.save_ticket_bundle(
                grievance_id=gid,
                raw_text=complaint,
                normalized_text=complaint,
                masked_text=complaint,
                language="en",
                intake_channel="TEST",
                category=cat,
                department=dept,
                taluka="Nanded",
                locality=loc,
                decision="HUMAN_REVIEW",
                priority="HIGH",
                urgency="HIGH",
                affected_scope="STREET_OR_BUILDING",
                sentiment="URGENT",
                confidence=0.92,
                ai_summary="Pipeline burst",
                policy_reasons=["TEST"],
                precedent_ids=[],
                duplicate_match=None,
                sla_risk_tier="LOW",
                sla_risk_reason="test",
                sla_alert=False,
                resolution_text=None,
                audit_reasoning="test",
                total_latency_ms=10.0,
            )
            db.conn.execute(
                "UPDATE grievances SET submission_date = ?, submitted_at = ?, data_origin = ? WHERE grievance_id = ?",
                (sub_date, sub_date, origin, saved["grievance_id"]),
            )
            db.conn.commit()

        # 1. Ticket strictly outside 7-day window (8 days old) is excluded when window_days=7,
        #    and matched when the time window is independently disabled (window_days=None).
        _insert_open("GRV-09001", "2026-12-21")
        assert (
            db.find_duplicate_candidate(
                complaint,
                cat["category_id"],
                "Nanded",
                "Market Square",
                window_days=7,
                reference_date="2026-12-29",
            )
            is None
        )
        matched_disabled = db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Nanded",
            "Market Square",
            window_days=None,
            reference_date="2026-12-29",
        )
        assert matched_disabled is not None and matched_disabled["grievance_id"] == "GRV-09001"
        assert matched_disabled["window_days"] is None

        # 2. Exact date-only inclusive boundary (7.0 days ago) matches and attaches metadata.
        _insert_open("GRV-09002", "2026-12-22")
        hit = db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Nanded",
            "Market Square",
            window_days=7,
            reference_date="2026-12-29",
        )
        assert hit is not None and hit["grievance_id"] == "GRV-09002"
        assert hit["window_days"] == 7
        assert hit["age_days"] == 7.0

        # 3. Exact second-level ISO timestamp boundary (7d + 1s excluded, 7d - 1s included).
        db.conn.execute("DELETE FROM grievances WHERE grievance_id IN ('GRV-09001', 'GRV-09002')")
        db.conn.commit()
        _insert_open("GRV-09003", "2026-12-22T08:00:00+00:00")
        assert (
            db.find_duplicate_candidate(
                complaint,
                cat["category_id"],
                "Nanded",
                "Market Square",
                window_days=7,
                reference_date="2026-12-29T08:00:01+00:00",
            )
            is None
        )
        hit_ts = db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Nanded",
            "Market Square",
            window_days=7,
            reference_date="2026-12-29T07:59:59+00:00",
        )
        assert hit_ts is not None and hit_ts["grievance_id"] == "GRV-09003"

        # 4. Future-dated, empty, malformed, and SYNTHETIC_DEMO rows are excluded.
        db.conn.execute("DELETE FROM grievances WHERE grievance_id = 'GRV-09003'")
        db.conn.commit()
        _insert_open("GRV-09004", "2026-12-30T00:00:00+00:00")  # future relative to ref
        _insert_open("GRV-09005", "")
        _insert_open("GRV-09006", "not-a-date")
        _insert_open("GRV-09007", "2026-12-28", origin="SYNTHETIC_DEMO")
        assert (
            db.find_duplicate_candidate(
                complaint,
                cat["category_id"],
                "Nanded",
                "Market Square",
                window_days=7,
                reference_date="2026-12-29T08:00:00+00:00",
            )
            is None
        )

        # 5. Invalid window_days and invalid env configuration fail loudly.
        with pytest.raises(ValueError):
            db.find_duplicate_candidate(complaint, cat["category_id"], "Nanded", "Market Square", window_days=0)
        with pytest.raises(ValueError):
            db.find_duplicate_candidate(complaint, cat["category_id"], "Nanded", "Market Square", window_days=-2)
        with pytest.raises(ValueError):
            db.find_duplicate_candidate(
                complaint, cat["category_id"], "Nanded", "Market Square", window_days=7, reference_date="bad-ref"
            )

        monkeypatch.setenv("DUP_WINDOW_DAYS", "0")
        with pytest.raises(ValueError):
            Settings.from_env()
        monkeypatch.setenv("DUP_WINDOW_DAYS", "7")
        monkeypatch.setenv("ENABLE_DUP_TIME_WINDOW", "maybe")
        with pytest.raises(ValueError):
            Settings.from_env()
        monkeypatch.setenv("ENABLE_DUP_TIME_WINDOW", "false")
        parsed_s = Settings.from_env()
        assert parsed_s.enable_dup_time_window is False
        assert parsed_s.dup_window_days == 7
    finally:
        db.close()

    # 6. Pipeline honors enable_dup_time_window=False vs True and web 401 message is header-only.
    class StubEngine:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, complaint_input: str) -> DecisionResult:
            return _decision(category_id=cat["category_id"], confidence=0.95)

    app = create_app(settings=s, decision_engine_override=StubEngine())
    client = app.test_client()
    r_created = client.post(
        "/api/grievances",
        json={
            "raw_text": "Pipeline burst near Market Square.",
            "normalized_english": "Pipeline burst near Market Square.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Market Square",
        },
    )
    assert r_created.status_code == 201
    gid = r_created.get_json()["grievance_id"]
    r_unauth = client.get(f"/api/grievances/{gid}")
    assert r_unauth.status_code == 401
    err_msg = r_unauth.get_json()["error"]
    assert "X-Ticket-Token" in err_msg
    assert "?token=" not in err_msg


def test_c02_utc_timestamps_migration_and_pg_julianday_hardening(tmp_path: Path) -> None:
    """C0.2: UTC submitted_at/resolved_at columns backfill safely from legacy SQLite DBs,
    live/seed writes populate both legacy dates and UTC timestamps, and PG DDL hardens julianday()."""
    import sqlite3
    from types import SimpleNamespace

    from demo_zero.db import normalize_utc_iso, parse_utc_timestamp

    # 1. Timestamp normalization helper tests
    assert normalize_utc_iso("2026-12-22") == "2026-12-22T00:00:00+00:00"
    assert normalize_utc_iso("2026-12-22T08:30:00Z") == "2026-12-22T08:30:00+00:00"
    assert normalize_utc_iso("2026-12-22T14:00:00+05:30") == "2026-12-22T08:30:00+00:00"
    assert normalize_utc_iso("2026-12-22T08:30:00") == "2026-12-22T08:30:00+00:00"
    assert normalize_utc_iso("") is None
    assert normalize_utc_iso("not-a-date") is None
    assert parse_utc_timestamp(None) is None

    # 2. Legacy SQLite DB migration without submitted_at / resolved_at
    legacy_db_path = tmp_path / "legacy_no_utc.db"
    raw_conn = sqlite3.connect(str(legacy_db_path))
    raw_conn.executescript(
        """
        CREATE TABLE departments (
            department_id TEXT PRIMARY KEY, department_name TEXT NOT NULL, service_scope TEXT NOT NULL,
            jurisdiction_type TEXT NOT NULL, jurisdiction_mapping TEXT NOT NULL, contact_email_demo TEXT NOT NULL,
            contact_channel TEXT NOT NULL, mock_webhook_id TEXT NOT NULL, is_real_contact INTEGER NOT NULL DEFAULT 0, notes TEXT
        );
        CREATE TABLE categories (
            category_id TEXT PRIMARY KEY, category TEXT NOT NULL, subcategory TEXT NOT NULL,
            responsible_department_id TEXT NOT NULL, responsible_department TEXT NOT NULL, default_assignee TEXT NOT NULL,
            sla_days INTEGER NOT NULL, sensitive INTEGER NOT NULL, identity_hiding INTEGER NOT NULL,
            default_priority TEXT NOT NULL, auto_resolution_allowed INTEGER NOT NULL, policy_note TEXT NOT NULL
        );
        CREATE TABLE grievances (
            grievance_id TEXT PRIMARY KEY, raw_text TEXT NOT NULL, category_id TEXT NOT NULL,
            department_id TEXT NOT NULL, status TEXT NOT NULL, review_queue TEXT NOT NULL,
            priority TEXT NOT NULL, sla_days INTEGER NOT NULL, submission_date TEXT NOT NULL,
            resolution_date TEXT, data_origin TEXT NOT NULL DEFAULT 'SYNTHETIC_DEMO'
        );
        INSERT INTO departments VALUES ('D1','Dept','Scope','District','Map','d@x.invalid','Mock','WH-1',0,'');
        INSERT INTO categories VALUES ('C1','Cat','Sub','D1','Dept','Officer',3,0,0,'MEDIUM',1,'Note');
        INSERT INTO grievances VALUES ('G-DATE','t1','C1','D1','Resolved','HUMAN_REVIEW','LOW',3,'2026-10-01','2026-10-03','SYNTHETIC_DEMO');
        INSERT INTO grievances VALUES ('G-TZ','t2','C1','D1','Open','HUMAN_REVIEW','LOW',3,'2026-10-02T14:30:00+05:30',NULL,'LIVE_DEMO');
        INSERT INTO grievances VALUES ('G-BAD','t3','C1','D1','Open','HUMAN_REVIEW','LOW',3,'malformed-date',NULL,'LIVE_DEMO');
        """
    )
    raw_conn.commit()
    raw_conn.close()

    migrated_db = GrievanceDB(legacy_db_path)
    try:
        rows = {
            r["grievance_id"]: r
            for r in migrated_db.conn.execute(
                "SELECT grievance_id, submitted_at, resolved_at FROM grievances"
            ).fetchall()
        }
        assert rows["G-DATE"]["submitted_at"] == "2026-10-01T00:00:00+00:00"
        assert rows["G-DATE"]["resolved_at"] == "2026-10-03T00:00:00+00:00"
        assert rows["G-TZ"]["submitted_at"] == "2026-10-02T09:00:00+00:00"
        assert rows["G-TZ"]["resolved_at"] is None
        assert rows["G-BAD"]["submitted_at"] is None
        # Re-init is idempotent
        migrated_db._init_schema()
        again = migrated_db.conn.execute(
            "SELECT submitted_at FROM grievances WHERE grievance_id = 'G-TZ'"
        ).fetchone()
        assert again["submitted_at"] == "2026-10-02T09:00:00+00:00"
    finally:
        migrated_db.close()

    # 3. Seeded CSV rows and live save/resolve/confirm populate both legacy and UTC timestamps
    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        seeded_row = db.conn.execute(
            "SELECT submission_date, submitted_at FROM grievances WHERE data_origin = 'SYNTHETIC_DEMO' LIMIT 1"
        ).fetchone()
        assert seeded_row["submitted_at"] == normalize_utc_iso(seeded_row["submission_date"])

        cat = _pick_category_row(db.get_categories(), "C013", sensitive=False, auto_resolution_allowed=True)
        dept = db.get_department(cat["responsible_department_id"])
        assert dept is not None
        saved = db.save_ticket_bundle(
            grievance_id="GRV-C0201",
            raw_text="UTC test complaint",
            normalized_text="UTC test complaint",
            masked_text="UTC test complaint",
            language="en",
            intake_channel="TEST",
            category=cat,
            department=dept,
            taluka="",
            locality="",
            decision="AUTO_RESOLVED",
            priority="LOW",
            urgency="LOW",
            affected_scope="INDIVIDUAL",
            sentiment="CALM",
            confidence=0.95,
            ai_summary="UTC test",
            policy_reasons=["ROUTINE_PASS"],
            precedent_ids=[],
            duplicate_match=None,
            sla_risk_tier="LOW",
            sla_risk_reason="test",
            sla_alert=False,
            resolution_text="Pending confirmation",
            audit_reasoning="test",
            total_latency_ms=5.0,
        )
        live = db.get_grievance(saved["grievance_id"])
        assert live is not None
        assert live["submitted_at"] is not None and live["submitted_at"].endswith("+00:00")
        assert live["resolved_at"] is None
        closed = db.confirm_grievance(saved["grievance_id"])
        assert closed is not None
        assert closed["resolved_at"] is not None and closed["resolved_at"].endswith("+00:00")
        assert closed["resolution_date"] is not None

        # Reopening via dispute clears resolution_date & resolved_at while preserving audit history
        audit_count_before_dispute = len(closed["audit_logs"])
        disputed = db.dispute_grievance(saved["grievance_id"], reason="Issue returned")
        assert disputed is not None
        assert disputed["status"] == "In Progress"
        assert disputed["resolution_date"] is None
        assert disputed["resolved_at"] is None
        assert len(disputed["audit_logs"]) == audit_count_before_dispute + 1
        assert any(a["action"] == "CITIZEN_CONFIRM" for a in disputed["audit_logs"])
        assert any(a["action"] == "DISPUTE_REOPEN" for a in disputed["audit_logs"])

        # Re-resolve then reopen via officer_update_status clears timestamps while preserving audit history
        resolved_again = db.officer_update_status(saved["grievance_id"], "Resolved", "Fixed again")
        assert resolved_again is not None
        assert resolved_again["resolution_date"] is not None
        assert resolved_again["resolved_at"] is not None
        audit_count_before_reopen = len(resolved_again["audit_logs"])
        reopened = db.officer_update_status(saved["grievance_id"], "In Progress", "Reopened for inspection")
        assert reopened is not None
        assert reopened["resolution_date"] is None
        assert reopened["resolved_at"] is None
        assert len(reopened["audit_logs"]) == audit_count_before_reopen + 1
        assert any(a["action"] == "OFFICER_UPDATE" and "Resolved" in a["reasoning"] for a in reopened["audit_logs"])
    finally:
        db.close()

    # 4. PostgreSQL DDL hardens julianday() and includes UTC column migrations + backfill
    recorded: list[str] = []

    class _FakeCursor:
        rowcount = 1
        description = [SimpleNamespace(name="department_id")]

        def execute(self, q: str, params=()) -> None:
            recorded.append(q)

        def fetchone(self):
            return ("D01",)

        def fetchall(self):
            return [("D01",)]

    class _FakePgConn:
        def cursor(self):
            return _FakeCursor()

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    pg_db = GrievanceDB(
        tmp_path / "unused_c02.db",
        database_url="postgresql://demo:demo@127.0.0.1:5432/axiom_zero",
        _pg_conn=_FakePgConn(),
    )
    try:
        ddl = recorded[0]
        assert "LANGUAGE plpgsql STABLE" in ddl
        assert "EXCEPTION WHEN others THEN" in ddl
        assert "T00:00:00+00:00" in ddl
        assert "ADD COLUMN IF NOT EXISTS submitted_at TEXT" in ddl
        assert "ADD COLUMN IF NOT EXISTS resolved_at TEXT" in ddl
        assert "SET submitted_at = CASE" in ddl
        assert "SET resolved_at = CASE" in ddl
    finally:
        pg_db.close()


def test_c03_embedding_model_isolation_composite_pk_and_no_jaccard_mixing(tmp_path: Path) -> None:
    """C0.3: composite PK(grievance_id, model) migrates legacy SQLite DBs without overwriting
    primary vectors, transient fallback queries strictly filter SQL/Qdrant by returned q_model,
    mismatched Qdrant payload models are rejected, and missing vectors never fall back to Jaccard."""
    import json as _json
    import sqlite3
    from types import SimpleNamespace

    from demo_zero.embeddings import LOCAL_DIM, pack_vector
    from demo_zero.vector_store import QdrantVectorStore

    # 1. Legacy single-column PK migration on SQLite preserves rows & supports multiple models per ticket
    legacy_path = tmp_path / "legacy_emb_pk.db"
    raw = sqlite3.connect(str(legacy_path))
    raw.executescript(
        """
        CREATE TABLE grievance_embeddings (
            grievance_id TEXT PRIMARY KEY,
            model TEXT NOT NULL,
            dim INTEGER,
            vector_blob BLOB NOT NULL,
            updated_at TEXT
        );
        """
    )
    vec_primary = pack_vector([1.0, 0.0, 0.0, 0.0])
    vec_fallback = pack_vector([0.0] * LOCAL_DIM)
    raw.execute(
        "INSERT INTO grievance_embeddings VALUES ('GRV-1', 'bge:BAAI/bge-small-en-v1.5:384', 4, ?, '2026-12-01T00:00:00+00:00')",
        (vec_primary,),
    )
    raw.commit()
    raw.close()

    mig = GrievanceDB(legacy_path)
    try:
        info = mig.conn.execute("PRAGMA table_info(grievance_embeddings)").fetchall()
        pk_cols = {str(r[1]) for r in info if int(r[5]) > 0}
        assert pk_cols == {"grievance_id", "model"}
        # Insert fallback row for the SAME grievance_id -> primary vector must remain intact!
        mig.conn.execute(
            "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) "
            "VALUES ('GRV-1', 'local-ngram-256', ?, ?, '2026-12-02T00:00:00+00:00') "
            "ON CONFLICT (grievance_id, model) DO UPDATE SET dim = EXCLUDED.dim, vector_blob = EXCLUDED.vector_blob",
            (LOCAL_DIM, vec_fallback),
        )
        mig.conn.commit()
        models = {
            r[0]
            for r in mig.conn.execute(
                "SELECT model FROM grievance_embeddings WHERE grievance_id = 'GRV-1'"
            ).fetchall()
        }
        assert models == {"bge:BAAI/bge-small-en-v1.5:384", "local-ngram-256"}
        # Re-init is idempotent
        mig._init_schema()
        assert mig.conn.execute("SELECT COUNT(*) FROM grievance_embeddings").fetchone()[0] == 2
    finally:
        mig.close()

    # 2. Transient fallback: embedder advertises dense remote model, returns local-ngram-256
    class _TransientFallbackEmbedder:
        model_name = "gemini:gemini-embedding-001:768"
        local_model_name = "local-ngram-256"
        is_remote = True

        def embed_batch_with_model(self, texts: list[str]):
            return [[0.0] * LOCAL_DIM for _ in texts], "local-ngram-256"

        def embed_one_with_model(self, text: str):
            return [1.0] + [0.0] * (LOCAL_DIM - 1), "local-ngram-256"

    seen_models: list[str] = []

    class _ModelCheckingStore:
        def upsert_points(self, *, model: str, items):
            return len(items)

        def search(self, *, query_vec, model: str, top_k: int = 10, category_id=None, grievance_ids=None):
            seen_models.append(model)
            if not grievance_ids:
                return []
            # Return one valid-model hit and one poisoned wrong-model hit
            hits = [{"grievance_id": grievance_ids[0], "score": 0.99, "payload": {"model": "gemini:gemini-embedding-001:768"}}]
            if len(grievance_ids) > 1:
                hits.append({"grievance_id": grievance_ids[1], "score": 0.90, "payload": {"model": model}})
            return hits

    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path, embedder=_TransientFallbackEmbedder(), vector_store=_ModelCheckingStore())
    try:
        db.seed_from_csvs(s.csv_dir)
        cat = _pick_category_row(db.get_categories(), "C008", sensitive=False, auto_resolution_allowed=True)
        dept = db.get_department(cat["responsible_department_id"])
        assert dept is not None

        # Pre-populate ONLY a primary-model row for one candidate (no local-ngram-256 vector!)
        db.conn.execute(
            """
            INSERT INTO grievances (
                grievance_id, raw_text, normalized_text, masked_text, language, intake_channel,
                category_id, department_id, broad_location_taluka, broad_location_locality,
                status, review_queue, priority, sla_days, sensitive, identity_hiding,
                submission_date, submitted_at, data_origin
            ) VALUES ('GRV-NOVEC', 'Drain blocked near Old Bridge', 'Drain blocked near Old Bridge',
                      'Drain blocked near Old Bridge', 'en', 'TEST', ?, ?, 'Nanded', 'Old Bridge',
                      'In Progress', 'HUMAN_REVIEW', 'MEDIUM', 3, 0, 0, '2026-12-28',
                      '2026-12-28T00:00:00+00:00', 'LIVE_DEMO')
            """,
            (cat["category_id"], dept["department_id"]),
        )
        db.conn.execute(
            "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) "
            "VALUES ('GRV-NOVEC', 'gemini:gemini-embedding-001:768', 4, ?, '2026-12-28T00:00:00+00:00')",
            (vec_primary,),
        )
        db.conn.commit()

        # Bucket-B must query strictly with returned q_model ('local-ngram-256') and skip GRV-NOVEC
        # (never comparing Jaccard token overlap against cosine cutoffs!)
        db_no_backfill = GrievanceDB(s.db_path, embedder=_TransientFallbackEmbedder(), vector_store=_ModelCheckingStore())
        try:
            # Override ensure_embeddings to simulate a candidate missing the fallback-model vector
            db_no_backfill.ensure_embeddings = lambda: 0  # type: ignore[method-assign]
            dup = db_no_backfill.find_duplicate_candidate(
                "Drain blocked near Old Bridge",
                cat["category_id"],
                "Nanded",
                "Old Bridge",
                reference_date="2026-12-29T00:00:00+00:00",
            )
            assert dup is None
            assert all(m == "local-ngram-256" for m in seen_models)
        finally:
            db_no_backfill.close()

        # Bucket-A uses returned q_model ('local-ngram-256') and rejects poisoned wrong-model hit
        seen_models.clear()
        precs = db.find_precedents("water issue", top_k=3)
        assert seen_models and all(m == "local-ngram-256" for m in seen_models)
        assert precs and all(p["embedding_model"] == "local-ngram-256" for p in precs)
        assert all(p["similarity"] != 0.99 for p in precs)
    finally:
        db.close()

    # 3. QdrantVectorStore.search() defensively filters out hits with mismatched payload model
    qclient = QdrantVectorStore("http://127.0.0.1:6333", collection_prefix="iso")
    qclient._ensured.add("iso_model_a_3")
    qclient._request = lambda method, path, body=None: {  # type: ignore[method-assign]
        "result": [
            {"score": 0.95, "payload": {"grievance_id": "BAD", "model": "model-b"}},
            {"score": 0.88, "payload": {"grievance_id": "OK", "model": "model-a"}},
        ]
    }
    hits = qclient.search(query_vec=[1.0, 0.0, 0.0], model="model-a", top_k=5)
    assert [h["grievance_id"] for h in hits] == ["OK"]

    # 4. PostgreSQL DDL includes composite PK migration for grievance_embeddings
    recorded: list[str] = []

    class _FakeCursor:
        rowcount = 1
        description = [SimpleNamespace(name="department_id")]

        def execute(self, q: str, params=()) -> None:
            recorded.append(q)

        def fetchone(self):
            return ("D01",)

        def fetchall(self):
            return [("D01",)]

    class _FakePgConn:
        def cursor(self):
            return _FakeCursor()

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    pg_db = GrievanceDB(
        tmp_path / "unused_c03.db",
        database_url="postgresql://demo:demo@127.0.0.1:5432/axiom_zero",
        _pg_conn=_FakePgConn(),
    )
    try:
        ddl = recorded[0]
        assert "PRIMARY KEY (grievance_id, model)" in ddl
        assert "DROP CONSTRAINT %I" in ddl
    finally:
        pg_db.close()


def test_c04_bucket_b_excludes_resolved_taluka_isolation_and_high_volume(tmp_path: Path) -> None:
    """C0.4: Bucket-B excludes Resolved & Closed tickets, re-includes reopened tickets, prevents
    cross-taluka locality collisions, handles >50 high-volume open tickets without truncation,
    preserves independent citizen IDs + SUGGESTED group approval, and surfaces skipped missing
    fallback embeddings honestly across SQLite/PG-style SQL and Qdrant."""
    from demo_zero.db import is_same_area

    # 1. Geographic area helper prevents same-locality-different-taluka collision
    assert is_same_area("Bhokar", "Station Road", "Degloor", "Station Road") is False
    assert is_same_area("Bhokar", "Station Road", "", "Station Road") is False
    assert is_same_area("Bhokar", "Station Road", "Bhokar", "Station Road") is True
    assert is_same_area("Bhokar", "Station Road", "Bhokar", "Station Road Market") is True
    assert is_same_area("", "Hostel A", "", "Hostel A") is True
    assert is_same_area("Nanded", "", "Nanded", "") is True
    assert is_same_area("Nanded", "Vazirabad", "Nanded", "") is False

    s = _test_settings(tmp_path)
    db = GrievanceDB(s.db_path)
    try:
        db.seed_from_csvs(s.csv_dir)
        cat = _pick_category_row(db.get_categories(), "C008", sensitive=False, auto_resolution_allowed=True)
        dept = db.get_department(cat["responsible_department_id"])
        assert dept is not None
        complaint = "Water pipeline burst near Station Road."

        def _insert_ticket(
            gid: str,
            text: str,
            *,
            status: str = "In Progress",
            taluka: str = "Bhokar",
            locality: str = "Station Road",
            submitted_at: str = "2026-12-26T10:00:00+00:00",
        ) -> str:
            saved = db.save_ticket_bundle(
                grievance_id=gid,
                raw_text=text,
                normalized_text=text,
                masked_text=text,
                language="en",
                intake_channel="TEST",
                category=cat,
                department=dept,
                taluka=taluka,
                locality=locality,
                decision="HUMAN_REVIEW",
                priority="HIGH",
                urgency="HIGH",
                affected_scope="STREET_OR_BUILDING",
                sentiment="URGENT",
                confidence=0.92,
                ai_summary=text,
                policy_reasons=["TEST"],
                precedent_ids=[],
                duplicate_match=None,
                sla_risk_tier="LOW",
                sla_risk_reason="test",
                sla_alert=False,
                resolution_text="Temporary clamp applied" if status in {"Resolved", "Closed"} else None,
                audit_reasoning="test",
                total_latency_ms=8.0,
            )
            db.conn.execute(
                "UPDATE grievances SET status = ?, submission_date = ?, submitted_at = ? WHERE grievance_id = ?",
                (status, submitted_at[:10], submitted_at, gid),
            )
            db.conn.commit()
            return saved["access_token"]

        # 2. Resolved & Closed tickets are excluded; reopened ticket re-enters active duplicate search
        tok_res = _insert_ticket("GRV-RES-1", complaint, status="Resolved")
        _insert_ticket("GRV-CLS-1", complaint, status="Closed")
        assert (
            db.find_duplicate_candidate(
                complaint,
                cat["category_id"],
                "Bhokar",
                "Station Road",
                window_days=7,
                reference_date="2026-12-29T10:00:00+00:00",
            )
            is None
        )
        reopened = db.dispute_grievance("GRV-RES-1", reason="Leaking again")
        assert reopened is not None and reopened["status"] == "In Progress"
        hit_reopened = db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Bhokar",
            "Station Road",
            window_days=7,
            reference_date="2026-12-29T10:00:00+00:00",
        )
        assert hit_reopened is not None and hit_reopened["grievance_id"] == "GRV-RES-1"
        assert hit_reopened["match_scope"] == "SAME_AREA"

        # 3. Same locality name in a DIFFERENT taluka is never tagged SAME_AREA
        hit_diff_taluka = db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Degloor",
            "Station Road",
            window_days=7,
            reference_date="2026-12-29T10:00:00+00:00",
        )
        if hit_diff_taluka is not None:
            assert hit_diff_taluka["match_scope"] == "CROSS_AREA"

        # 4. High-volume (>50 open tickets newer than the genuine duplicate inside window)
        #    Insert 60 newer unrelated complaints with distinct vocabulary; GRV-RES-1 is oldest (#61).
        for i in range(60):
            _insert_ticket(
                f"GRV-VOL-{i:03d}",
                f"Unrelated meter billing query alpha{i} beta{i} gamma{i} delta{i} epsilon{i}",
                status="In Progress",
                taluka="Kinwat",
                locality=f"Zone {i}",
                submitted_at=f"2026-12-28T{(i % 24):02d}:{(i % 60):02d}:00+00:00",
            )
        hit_hv = db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Bhokar",
            "Station Road",
            window_days=7,
            reference_date="2026-12-29T10:00:00+00:00",
        )
        assert hit_hv is not None and hit_hv["grievance_id"] == "GRV-RES-1"
        assert db.last_duplicate_stats["eligible_count"] == 61
        assert db.last_duplicate_stats["scored_count"] == 61

        # 5. Grouping keeps independent citizen ID, independent access_token, and SUGGESTED status
        class _StubCat:
            MODEL_NAME = "stub"

            def evaluate(self, _text: str) -> DecisionResult:
                return _decision(category_id=cat["category_id"], confidence=0.95)

        out_dup = process_confirmed_grievance(
            db=db,
            decision_engine=_StubCat(),
            settings=replace(s, enable_dup_time_window=False),
            raw_text=complaint,
            normalized_english=complaint,
            language="en",
            taluka="Bhokar",
            locality="Station Road",
            ai_summary="Pipeline burst",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="TEST",
        )
        assert out_dup["duplicate"] is not None
        assert out_dup["saved"]["grievance_id"] != "GRV-RES-1"
        assert out_dup["saved"]["access_token"] != tok_res
        grp = db.conn.execute(
            "SELECT status FROM incident_groups WHERE group_id = ?",
            (out_dup["saved"]["group_id"],),
        ).fetchone()
        assert grp is not None and grp["status"] == "SUGGESTED"

        # 6. Missing fallback embedding surfaces honestly in last_duplicate_stats & audit_logs
        db.conn.execute(
            "DELETE FROM grievance_embeddings WHERE grievance_id = 'GRV-VOL-000' AND model = ?",
            (db.embedder.model_name,),
        )
        db.conn.commit()
        db.ensure_embeddings = lambda: 0  # type: ignore[method-assign]
        db.find_duplicate_candidate(
            complaint,
            cat["category_id"],
            "Bhokar",
            "Station Road",
            window_days=None,
            reference_date="2026-12-29T10:00:00+00:00",
        )
        assert db.last_duplicate_stats["skipped_missing_embedding"] == 1
        out_partial = process_confirmed_grievance(
            db=db,
            decision_engine=_StubCat(),
            settings=replace(s, enable_dup_time_window=False),
            raw_text=complaint,
            normalized_english=complaint,
            language="en",
            taluka="Bhokar",
            locality="Station Road",
            ai_summary="Pipeline burst partial",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="TEST",
        )
        audit_row = db.conn.execute(
            "SELECT reasoning FROM audit_logs WHERE grievance_id = ? ORDER BY log_id DESC LIMIT 1",
            (out_partial["saved"]["grievance_id"],),
        ).fetchone()
        assert audit_row is not None and "DupScanPartial(" in audit_row["reasoning"]
    finally:
        db.close()

    # 7. Qdrant high-volume search requests ALL eligible IDs (no LIMIT 50) & falls back cleanly on error
    seen_qdrant_top_k: list[int] = []

    class _HVQdrant:
        def upsert_points(self, *, model: str, items):
            return len(items)

        def search(self, *, query_vec, model: str, top_k: int = 10, category_id=None, grievance_ids=None):
            seen_qdrant_top_k.append(top_k)
            assert grievance_ids is not None and len(grievance_ids) == 61
            return [{"grievance_id": "GRV-Q-OLD", "score": 0.94, "payload": {"model": model}}]

    qdb = GrievanceDB(tmp_path / "qhv.db", vector_store=_HVQdrant())
    try:
        qdb.seed_from_csvs(s.csv_dir)
        qcat = _pick_category_row(qdb.get_categories(), "C008", sensitive=False, auto_resolution_allowed=True)
        qdept = qdb.get_department(qcat["responsible_department_id"])
        assert qdept is not None
        rows_to_add = [
            (
                "GRV-Q-OLD" if i == 0 else f"GRV-Q-{i:03d}",
                f"text {i}", f"text {i}", f"text {i}", "en", "TEST",
                qcat["category_id"], qdept["department_id"], "Bhokar", "Station Road",
                "In Progress", "HUMAN_REVIEW", "MEDIUM", 3, 0, 0,
                "2026-12-26", f"2026-12-26T00:{(i % 60):02d}:00+00:00", "LIVE_DEMO",
            )
            for i in range(61)
        ]
        qdb.conn.executemany(
            """
            INSERT INTO grievances (
                grievance_id, raw_text, normalized_text, masked_text, language, intake_channel,
                category_id, department_id, broad_location_taluka, broad_location_locality,
                status, review_queue, priority, sla_days, sensitive, identity_hiding,
                submission_date, submitted_at, data_origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_add,
        )
        qdb.conn.commit()
        qhit = qdb.find_duplicate_candidate(
            "text 0",
            qcat["category_id"],
            "Bhokar",
            "Station Road",
            window_days=7,
            reference_date="2026-12-29T10:00:00+00:00",
        )
        assert qhit is not None and qhit["grievance_id"] == "GRV-Q-OLD"
        assert seen_qdrant_top_k == [61]
    finally:
        qdb.close()


def test_c05_split_bucket_a_safety_fail_closed_and_embedding_reuse(tmp_path: Path) -> None:
    """C0.5: A1 grounding excludes disputed/invalidated/sensitive/identity-hiding/WO- templates,
    A2 sensitive search catches cross-category hits despite top-k flooding and invalidation,
    distinguishes OK(0 matches) vs INCOMPLETE vs FAILED (fail-closed), reuses one query embedding
    across A1+A2+Bucket-B, enforces exact cosine fallback when Qdrant fails, and confirms identical
    complaint text across different talukas resolves to CROSS_AREA."""
    from demo_zero.embeddings import pack_vector
    from demo_zero.vector_store import QdrantVectorStore

    s = replace(_test_settings(tmp_path), grounding_floor=0.75, rag_sim_floor=0.80)

    class _ControlledEmbedder:
        """Deterministic 4-dim vectors keyed by marker words so cosine scores are exact."""

        model_name = "test-dense-4"
        local_model_name = "local-ngram-256"
        is_remote = True

        def __init__(self) -> None:
            self.embed_one_calls: list[str] = []

        def _vec(self, text: str) -> list[float]:
            low = text.lower()
            if "exact_800" in low:
                return [0.8, 0.6, 0.0, 0.0]
            if "just_below_799" in low:
                return [0.799, (1.0 - 0.799**2) ** 0.5, 0.0, 0.0]
            if "flood_sens" in low:
                return [0.84, (1.0 - 0.84**2) ** 0.5, 0.0, 0.0]
            if "unrelated" in low:
                return [0.0, 0.0, 1.0, 0.0]
            return [1.0, 0.0, 0.0, 0.0]

        def embed_batch_with_model(self, texts: list[str]):
            return [self._vec(t) for t in texts], self.model_name

        def embed_one_with_model(self, text: str):
            self.embed_one_calls.append(text)
            return self._vec(text), self.model_name

    embedder = _ControlledEmbedder()
    db = GrievanceDB(s.db_path, embedder=embedder)
    try:
        db.seed_from_csvs(s.csv_dir)
        cats = db.get_categories()
        routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
        sens_cat = _pick_category_row(cats, "C010", sensitive=True, identity_hiding=True)
        other_dept = db.get_department(sens_cat["responsible_department_id"])
        r_dept = db.get_department(routine_cat["responsible_department_id"])
        assert other_dept is not None and r_dept is not None

        # Wipe seeded history rows so similarity scores are strictly deterministic
        db.conn.execute("DELETE FROM grievance_embeddings")
        db.conn.execute("DELETE FROM grievances")
        db.conn.commit()

        def _seed(
            gid: str,
            text: str,
            cat_row: dict,
            dept_row: dict,
            *,
            status: str = "Resolved",
            res_text: str | None = "Standard desk verification completed.",
            disputed: int = 0,
            invalidated: int = 0,
            sensitive: int | None = None,
            identity_hiding: int | None = None,
            actor: str = "HUMAN_OFFICER",
            taluka: str = "Bhokar",
            locality: str = "Station Road",
        ) -> None:
            s_flag = int(cat_row["sensitive"]) if sensitive is None else sensitive
            ih_flag = int(cat_row["identity_hiding"]) if identity_hiding is None else identity_hiding
            db.conn.execute(
                """
                INSERT INTO grievances (
                    grievance_id, raw_text, normalized_text, masked_text, language, intake_channel,
                    category_id, department_id, broad_location_taluka, broad_location_locality,
                    status, review_queue, priority, sla_days, sensitive, identity_hiding,
                    resolution_text, resolution_actor, disputed, precedent_invalidated,
                    submission_date, submitted_at, data_origin
                ) VALUES (?, ?, ?, ?, 'en', 'TEST', ?, ?, ?, ?, ?, 'HUMAN_REVIEW', 'LOW', 3, ?, ?, ?, ?, ?, ?, '2026-12-25', '2026-12-25T00:00:00+00:00', 'LIVE_DEMO')
                """,
                (
                    gid, text, text, text, cat_row["category_id"], dept_row["department_id"],
                    taluka, locality, status, s_flag, ih_flag, res_text, actor, disputed, invalidated,
                ),
            )
            vec = embedder._vec(text)
            db.conn.execute(
                "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) VALUES (?, ?, 4, ?, '2026-12-25T00:00:00+00:00')",
                (gid, embedder.model_name, pack_vector(vec)),
            )
            db.conn.commit()

        # 1. A1 exclusions: disputed, invalidated, sensitive, identity_hiding, and WO- dispatch templates
        for i in range(4):
            _seed(f"G-OK-{i}", f"valid routine {i}", routine_cat, r_dept)
        _seed("G-DISP", "valid disputed", routine_cat, r_dept, disputed=1)
        _seed("G-INV", "valid invalidated", routine_cat, r_dept, invalidated=1)
        _seed("G-WO", "valid wo template", routine_cat, r_dept, res_text="Work order WO-G-999 dispatched.")
        _seed("G-FLAG-S", "valid routine flagged sens", routine_cat, r_dept, sensitive=1)
        _seed("G-FLAG-IH", "valid routine flagged ih", routine_cat, r_dept, identity_hiding=1)

        a1 = db.find_grounding_precedents("routine query", routine_cat["category_id"], top_k=10)
        assert {p["grievance_id"] for p in a1} == {"G-OK-0", "G-OK-1", "G-OK-2", "G-OK-3"}

        # 2. Top-k flooding + invalidated/disputed/open sensitive evidence still caught by A2!
        _seed(
            "G-SENS-FLOOD",
            "flood_sens secret hazard",
            sens_cat,
            other_dept,
            status="In Progress",
            res_text=None,
            disputed=1,
            invalidated=1,
        )
        # Threshold boundary records
        _seed("G-SENS-800", "exact_800 edge", sens_cat, other_dept, sensitive=0, identity_hiding=1)
        _seed("G-SENS-799", "just_below_799 edge", sens_cat, other_dept, sensitive=1, identity_hiding=0)

        a2 = db.find_sensitive_precedents("routine query", min_similarity=0.80, top_k=5)
        assert a2["status"] == "OK"
        assert a2["missing_embedding_count"] == 0
        matched_ids = {m["grievance_id"] for m in a2["matches"]}
        assert "G-SENS-FLOOD" in matched_ids   # sim=0.84, invalidated+disputed+open still caught!
        assert "G-SENS-800" in matched_ids     # sim=0.80 exact inclusive boundary + identity_hiding!
        assert "G-SENS-799" not in matched_ids # sim=0.799 excluded!
        assert all(m["raw_text"] == "[MASKED_SENSITIVE_PRECEDENT]" for m in a2["matches"])
        assert all(m["resolution_text"] is None for m in a2["matches"])

        # 3. Full pipeline catches flooded sensitive precedent & reuses ONE query embedding (+1 for save)
        class _StubRoutine:
            MODEL_NAME = "stub"

            def evaluate(self, _text: str) -> DecisionResult:
                return _decision(category_id=routine_cat["category_id"], confidence=0.95, urgency="LOW", scope="INDIVIDUAL")

        embedder.embed_one_calls.clear()
        out = process_confirmed_grievance(
            db=db,
            decision_engine=_StubRoutine(),
            settings=s,
            raw_text="routine query",
            normalized_english="routine query",
            language="en",
            taluka="Bhokar",
            locality="Station Road",
            ai_summary="routine query",
            intake_model="direct",
            intake_ms=0.0,
            intake_channel="TEST",
        )
        assert out["decision_label"] == "HUMAN_REVIEW"
        assert any(r.startswith("RAG_SENSITIVE_GUARD:") and "G-SENS-FLOOD" in r for r in out["reasons"])
        # 1 call shared across A1 + A2 + Bucket-B, plus 1 call inside save_ticket_bundle()
        assert len(embedder.embed_one_calls) == 2

        # 4. Distinguish OK (0 matches) vs INCOMPLETE (missing embedding) vs FAILED (exception)
        a2_zero = db.find_sensitive_precedents("unrelated", min_similarity=0.80, top_k=5)
        assert a2_zero["status"] == "OK" and a2_zero["matches"] == []
        lbl_ok, _, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_cat["category_id"], confidence=0.95, urgency="LOW", scope="INDIVIDUAL"),
            a1,
            sensitive_precedents=a2_zero["matches"],
            sensitive_retrieval_status=a2_zero["status"],
        )
        assert lbl_ok == "AUTO_RESOLVED"

        # Incomplete coverage fails closed to HUMAN_REVIEW
        db.conn.execute(
            "DELETE FROM grievance_embeddings WHERE grievance_id = 'G-SENS-799' AND model = ?",
            (embedder.model_name,),
        )
        db.conn.commit()
        a2_inc = db.find_sensitive_precedents("unrelated", min_similarity=0.80, top_k=5, ensure_ready=False)
        assert a2_inc["status"] == "INCOMPLETE" and a2_inc["missing_embedding_count"] == 1
        lbl_inc, reasons_inc, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_cat["category_id"], confidence=0.95, urgency="LOW", scope="INDIVIDUAL"),
            a1,
            sensitive_precedents=a2_inc["matches"],
            sensitive_retrieval_status=a2_inc["status"],
            sensitive_retrieval_error=a2_inc["error"],
        )
        assert lbl_inc == "HUMAN_REVIEW"
        assert any(r.startswith("SENSITIVE_RETRIEVAL_INCOMPLETE:") for r in reasons_inc)

        # Retrieval failure (exception) fails closed to HUMAN_REVIEW with explicit audit reason
        def _boom(_text: str):
            raise RuntimeError("embedding backend down")

        db.embedder.embed_one_with_model = _boom  # type: ignore[method-assign]
        a2_fail = db.find_sensitive_precedents("unrelated", min_similarity=0.80, top_k=5, ensure_ready=False)
        assert a2_fail["status"] == "FAILED" and "embedding backend down" in (a2_fail["error"] or "")
        lbl_fail, reasons_fail, _ = evaluate_policy_gate(
            routine_cat,
            _decision(category_id=routine_cat["category_id"], confidence=0.95, urgency="LOW", scope="INDIVIDUAL"),
            a1,
            sensitive_precedents=[],
            sensitive_retrieval_status=a2_fail["status"],
            sensitive_retrieval_error=a2_fail["error"],
        )
        assert lbl_fail == "HUMAN_REVIEW"
        assert any(r.startswith("SENSITIVE_RETRIEVAL_FAILED:") for r in reasons_fail)

        # 5. Identical complaint text & locality across DIFFERENT talukas resolves to CROSS_AREA
        # (Seed an explicit open routine ticket; step 3's sensitive-guarded ticket is rightly held unclassified.)
        _seed("G-OPEN-BHOKAR", "valid routine 0", routine_cat, r_dept, status="In Progress")
        db.embedder = _ControlledEmbedder()
        dup_cross = db.find_duplicate_candidate(
            "valid routine 0",
            routine_cat["category_id"],
            "Degloor",
            "Station Road",
            window_days=None,
            reference_date="2026-12-29T00:00:00+00:00",
        )
        assert dup_cross is not None and dup_cross["match_scope"] == "CROSS_AREA"
    finally:
        db.close()

    # 6. Qdrant sensitive_only filter builds expected should clause & exact BLOB fallback runs on error
    q_bodies: list[dict] = []
    qclient = QdrantVectorStore("http://127.0.0.1:6333", collection_prefix="s")
    qclient._ensured.add("s_test_dense_4_4")

    def _capture(method, path, body=None):
        if body is not None:
            q_bodies.append(body)
        return {"result": []}

    qclient._request = _capture  # type: ignore[method-assign]
    qclient.search(query_vec=[1.0, 0.0, 0.0, 0.0], model="test-dense-4", top_k=5, sensitive_only=True)
    assert any("should" in clause for clause in q_bodies[0]["filter"]["must"])

    emb2 = _ControlledEmbedder()
    q_broken = QdrantVectorStore("http://127.0.0.1:6333", collection_prefix="s")

    def _raise_q(*_a, **_kw):
        raise OSError("qdrant unavailable")

    q_broken.search = _raise_q  # type: ignore[method-assign]
    qdb = GrievanceDB(tmp_path / "c05_qfb.db", embedder=emb2, vector_store=q_broken)
    try:
        qdb.seed_from_csvs(s.csv_dir)
        sc = _pick_category_row(qdb.get_categories(), "C010", sensitive=True)
        sd = qdb.get_department(sc["responsible_department_id"])
        assert sd is not None
        qdb.conn.execute("DELETE FROM grievance_embeddings")
        qdb.conn.execute("DELETE FROM grievances")
        qdb.conn.execute(
            """
            INSERT INTO grievances (
                grievance_id, raw_text, normalized_text, masked_text, language, intake_channel,
                category_id, department_id, status, review_queue, priority, sla_days,
                sensitive, identity_hiding, submission_date, submitted_at, data_origin
            ) VALUES ('G-QFB', 'flood_sens', 'flood_sens', 'flood_sens', 'en', 'TEST', ?, ?,
                      'In Progress', 'HUMAN_REVIEW', 'HIGH', 1, 1, 0, '2026-12-25', '2026-12-25T00:00:00+00:00', 'LIVE_DEMO')
            """,
            (sc["category_id"], sd["department_id"]),
        )
        qdb.conn.execute(
            "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) VALUES ('G-QFB', ?, 4, ?, '2026-12-25T00:00:00+00:00')",
            (emb2.model_name, pack_vector(emb2._vec("flood_sens"))),
        )
        qdb.conn.commit()
        res_fb = qdb.find_sensitive_precedents("routine", min_similarity=0.80, top_k=5, ensure_ready=False)
        assert res_fb["status"] == "OK"
        assert res_fb["qdrant_failed"] is True
        assert [m["grievance_id"] for m in res_fb["matches"]] == ["G-QFB"]
    finally:
        qdb.close()


def test_c06_status_transitions_actor_permissions_idempotency_and_concurrency(tmp_path: Path) -> None:
    """C0.6: enforce server-side status transitions, actor permissions, HTTP 409 on invalid/repeated
    transitions, zero duplicate work orders/notifications/audit events, concurrency-safe atomic UPDATE,
    and consistent resolution timestamps."""
    from demo_zero.db import InvalidStatusTransitionError, allowed_transitions_for

    s = _test_settings(tmp_path)
    cats = _load_pack_categories(s.csv_dir)
    sens_cat = _pick_category_row(cats, "C010", sensitive=True)
    sens_id = sens_cat["category_id"]
    officer_hdr = {"X-Officer-Token": s.officer_api_token}

    class _SensEngine:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, _text: str) -> DecisionResult:
            return _decision(category_id=sens_id, confidence=0.95)

    app = create_app(settings=s, decision_engine_override=_SensEngine())
    client = app.test_client()

    # 1. Ticket under HUMAN_REVIEW starts in 'In Progress'; citizen cannot prematurely confirm or dispute
    created = client.post(
        "/api/grievances",
        json={"raw_text": "Exposed wire sparking near lane.", "language": "en"},
    )
    assert created.status_code == 201
    gid = created.get_json()["grievance_id"]
    tok = created.get_json()["access_token"]
    assert created.get_json()["status"] == "In Progress"

    got = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": tok}).get_json()
    assert got["allowed_citizen_transitions"] == []
    assert "allowed_officer_transitions" not in got
    assert "audit_logs" not in got
    got_officer = client.get(f"/api/grievances/{gid}", headers=officer_hdr).get_json()
    assert "Resolved" in got_officer["allowed_officer_transitions"]

    assert client.post(f"/api/grievances/{gid}/confirm", headers={"X-Ticket-Token": tok}).status_code == 409
    assert (
        client.post(
            f"/api/grievances/{gid}/dispute",
            headers={"X-Ticket-Token": tok},
            json={"reason": "premature"},
        ).status_code
        == 409
    )

    # 2. Invalid status string -> 400; officer self-loop In Progress -> In Progress -> 409
    assert (
        client.patch(
            f"/api/grievances/{gid}/status",
            headers=officer_hdr,
            json={"status": "MAGIC", "resolution_text": "nope"},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/api/grievances/{gid}/status",
            headers=officer_hdr,
            json={"status": "In Progress", "resolution_text": "self-loop"},
        ).status_code
        == 409
    )

    # 3. Officer resolves ticket once -> 200 with UTC resolved_at; repeated resolve -> 409 (no duplicate audit/notif)
    r_res1 = client.patch(
        f"/api/grievances/{gid}/status",
        headers=officer_hdr,
        json={"status": "Resolved", "resolution_text": "Line isolated and repaired."},
    )
    assert r_res1.status_code == 200
    j_res1 = r_res1.get_json()
    assert j_res1["resolved_at"] is not None and j_res1["resolved_at"].endswith("+00:00")
    audits_after_res = len(j_res1["audit_logs"])
    notifs_after_res = len(j_res1["notifications"])

    r_res2 = client.patch(
        f"/api/grievances/{gid}/status",
        headers=officer_hdr,
        json={"status": "Resolved", "resolution_text": "Duplicate click."},
    )
    assert r_res2.status_code == 409

    # 4. Citizen confirms once -> Closed (200); repeated confirm -> 409 (no duplicate audit)
    r_conf1 = client.post(f"/api/grievances/{gid}/confirm", headers={"X-Ticket-Token": tok})
    assert r_conf1.status_code == 200
    j_conf1 = r_conf1.get_json()
    assert j_conf1["status"] == "Closed"
    assert j_conf1["resolved_at"] == j_res1["resolved_at"]
    assert "audit_logs" not in j_conf1
    assert len(j_conf1["notifications"]) == notifs_after_res
    assert client.post(f"/api/grievances/{gid}/confirm", headers={"X-Ticket-Token": tok}).status_code == 409
    officer_after_conf = client.get(f"/api/grievances/{gid}", headers=officer_hdr).get_json()
    assert len(officer_after_conf["audit_logs"]) == audits_after_res + 1

    # 5. Citizen disputes Closed ticket once -> In Progress (200, clears timestamps); repeated dispute -> 409 (1 REOPEN WO)
    r_disp1 = client.post(
        f"/api/grievances/{gid}/dispute",
        headers={"X-Ticket-Token": tok},
        json={"reason": "Sparking resumed"},
    )
    assert r_disp1.status_code == 200
    j_disp1 = r_disp1.get_json()
    assert j_disp1["status"] == "In Progress"
    assert j_disp1["resolution_date"] is None
    assert j_disp1["resolved_at"] is None
    assert (
        client.post(
            f"/api/grievances/{gid}/dispute",
            headers={"X-Ticket-Token": tok},
            json={"reason": "Duplicate dispute"},
        ).status_code
        == 409
    )

    # Check exact audit/work-order counts (no duplicates from rejected retries)
    audits_final = client.get("/api/audit-logs?limit=50", headers=officer_hdr).get_json()["items"]
    g_audits = [a for a in audits_final if a["grievance_id"] == gid]
    assert sum(1 for a in g_audits if a["action"] == "OFFICER_UPDATE") == 1
    assert sum(1 for a in g_audits if a["action"] == "CITIZEN_CONFIRM") == 1
    assert sum(1 for a in g_audits if a["action"] == "DISPUTE_REOPEN") == 1

    wos = client.get("/api/console/work-orders?event_type=REOPEN", headers=officer_hdr).get_json()["items"]
    assert sum(1 for w in wos if w["grievance_id"] == gid) == 1

    # 6. Simulated concurrent transition conflict (atomic WHERE status=? fails with rowcount=0)
    db = GrievanceDB(s.db_path)
    try:
        assert allowed_transitions_for("Submitted", "CITIZEN") == []
        real_conn = db.conn
        orig_execute = real_conn.execute

        class _ZeroRowCursor:
            rowcount = 0

        class _StaleConn:
            def __getattr__(self, name):
                return getattr(real_conn, name)

            def execute(self, sql, params=()):
                if "UPDATE grievances" in sql and "AND status = ?" in sql:
                    return _ZeroRowCursor()
                return orig_execute(sql, params)

        db.conn = _StaleConn()  # type: ignore[assignment]
        with pytest.raises(InvalidStatusTransitionError, match="Concurrent status change"):
            db.officer_update_status(gid, "Resolved", "Race attempt")
        # Restore real conn and verify NO extra audit log was inserted
        db.conn = real_conn
        after_race = db.get_grievance(gid)
        assert after_race is not None
        assert sum(1 for a in after_race["audit_logs"] if a["action"] == "OFFICER_UPDATE") == 1
    finally:
        db.close()


def test_c07_citizen_officer_serializers_wording_and_trace_privacy(tmp_path: Path, monkeypatch) -> None:
    """C0.7: separate citizen & officer schemas across submit/get/confirm/dispute, remove unrelated
    ticket IDs and internal trace URLs from citizen responses, enforce citizen wording 'Based on
    similar previously resolved complaints', and default LANGFUSE_PUBLIC_TRACES=false while keeping
    sanitized public demo traces available when opted in."""
    from contextlib import nullcontext

    from demo_zero.observability import TraceRecorder, redact_unrelated_ticket_refs

    # 1. Default LANGFUSE_PUBLIC_TRACES is False
    monkeypatch.delenv("LANGFUSE_PUBLIC_TRACES", raising=False)
    assert Settings.from_env().langfuse_public_traces is False
    assert (
        redact_unrelated_ticket_refs("Own GRV-00801 matched GRV-00110 in GRP-0004", own_id="GRV-00801")
        == "Own GRV-00801 matched [OTHER_TICKET] in [GROUP_REF]"
    )

    # 2. Separate schemas on submission, GET, confirm, dispute + citizen wording check
    s = replace(_test_settings(tmp_path), grounding_floor=0.10)
    cats = _load_pack_categories(s.csv_dir)
    routine_cat = _pick_category_row(cats, "C013", sensitive=False, auto_resolution_allowed=True)
    routine_id = routine_cat["category_id"]
    officer_hdr = {"X-Officer-Token": s.officer_api_token}

    class _RoutineEngine:
        MODEL_NAME = "stub-system-one"

        def evaluate(self, _text: str) -> DecisionResult:
            return _decision(category_id=routine_id, confidence=0.98, urgency="LOW", scope="INDIVIDUAL")

    app = create_app(settings=s, decision_engine_override=_RoutineEngine())
    client = app.test_client()

    r1 = client.post(
        "/api/grievances",
        json={
            "raw_text": "My income certificate application is delayed at the office.",
            "normalized_english": "My income certificate application is delayed at the office.",
            "language": "en",
            "taluka": "Nanded",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Vazirabad",
        },
    )
    assert r1.status_code == 201
    c1 = r1.get_json()
    gid1, tok1 = c1["grievance_id"], c1["access_token"]
    for forbidden in ("langfuse_trace_url", "precedents", "policy_reasons", "audit_logs", "duplicate", "work_order", "allowed_officer_transitions"):
        assert forbidden not in c1
    if c1["decision"] == "AUTO_RESOLVED":
        assert "Based on similar previously resolved complaints" in (c1["resolution_text"] or "")
        assert "verified department procedure" not in (c1["resolution_text"] or "").lower()
        assert "from precedent GRV-" not in (c1["resolution_text"] or "")
        assert "referenced precedent GRV-" not in (c1["resolution_text"] or "")

    # Duplicate submission exposes only duplicate_detected=True (no matched_id / group_id)
    r2 = client.post(
        "/api/grievances",
        json={
            "raw_text": "My income certificate application is delayed at the office.",
            "normalized_english": "My income certificate application is delayed at the office.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Vazirabad",
        },
    )
    c2 = r2.get_json()
    assert gid1 not in str(c2)
    assert "duplicate" not in c2
    assert isinstance(c2["duplicate_detected"], bool)

    # Citizen GET strips internal fields; officer GET keeps operational fields
    cit_get = client.get(f"/api/grievances/{gid1}", headers={"X-Ticket-Token": tok1}).get_json()
    for forbidden in (
        "access_token_hash", "policy_rule_applied", "retrieved_precedent_ids",
        "incident_group_id", "group_status", "assignee", "sla_risk_tier",
        "sla_risk_reason", "sla_alert", "langfuse_trace_url", "audit_logs",
        "resolution_actor", "data_origin", "confidence", "review_queue",
        "allowed_officer_transitions",
    ):
        assert forbidden not in cit_get

    off_get = client.get(f"/api/grievances/{gid1}", headers=officer_hdr).get_json()
    assert "access_token_hash" not in off_get
    for expected in ("policy_rule_applied", "retrieved_precedent_ids", "audit_logs", "sla_risk_tier", "allowed_officer_transitions"):
        assert expected in off_get

    # 3. TraceRecorder private by default & sanitized when LANGFUSE_PUBLIC_TRACES=true
    for is_public in (False, True):
        spans: list[tuple[str, dict]] = []
        public_calls: list[bool] = []

        class _FakeLangfuse:
            def start_as_current_observation(self, **kw):
                spans.append((kw.get("name", ""), kw))
                return nullcontext()

            def set_current_trace_as_public(self):
                public_calls.append(True)

            def get_current_trace_id(self):
                return "a" * 32

            def get_trace_url(self, trace_id):
                return f"https://cloud.langfuse.com/traces/{trace_id}"

            def flush(self):
                pass

        tr = TraceRecorder(replace(s, langfuse_public_traces=is_public))
        tr.client = _FakeLangfuse()
        tr.record_pipeline_trace(
            grievance_id="GRV-00900",
            masked_text="Safe text",
            intake_model="direct",
            intake_ms=0.0,
            language="en",
            taluka="Nanded",
            locality="Vazirabad",
            decision_model="stub",
            decision_ms=1.0,
            category_id=routine_id,
            confidence=0.95,
            top2=[],
            urgency="LOW",
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            precedents=[{"grievance_id": "GRV-00110", "category_id": routine_id, "similarity": 0.85, "sensitive": True}],
            embedding_backend="local-ngram-256",
            duplicate_match={"grievance_id": "GRV-00888", "group_id": "GRP-0001"},
            sla_risk_tier="LOW",
            sla_alert=False,
            decision_label="HUMAN_REVIEW",
            policy_reasons=["RAG_SENSITIVE_GUARD: Similar precedent GRV-00110 (sim 0.85) is sensitive."],
            work_order_id="WO-GRV-00900",
            mock_webhook_id="WH-1",
            identity_hiding=False,
        )
        span_map = {name: kw for name, kw in spans}
        if is_public:
            assert public_calls == [True]
            assert "GRV-00110" not in str(span_map["CaseMemoryRAG"]["output"])
            assert "GRV-00888" not in str(span_map["ClusterAndRiskEngine"]["output"])
            assert "GRP-0001" not in str(span_map["ClusterAndRiskEngine"]["output"])
            assert span_map["ClusterAndRiskEngine"]["output"]["duplicate_detected"] is True
            assert "GRV-00110" not in str(span_map["PolicyAgent"]["output"])
            assert "[OTHER_TICKET]" in str(span_map["PolicyAgent"]["output"])
        else:
            assert public_calls == []
            assert "GRV-00110" in str(span_map["CaseMemoryRAG"]["output"])


def test_d09_assign_button_has_its_own_row() -> None:
    html = (Path(__file__).parents[1] / "src/demo_zero/templates/console.html").read_text(encoding="utf-8")
    actions = html.split("document.getElementById('drActions').innerHTML = `", 1)[1].split("`;", 1)[0]
    assert "min-w-0" in actions, "the department list must be able to shrink"
    assert 'id="drAssignBtn"' in actions and "shrink-0" in actions
    assert "min-w-[200px]" not in actions


def test_d06_gemini_calls_have_a_deadline_and_retry_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from demo_zero import intake

    # Gemini answers 400 to deadlines under 10 s, so a shorter value would break every request.
    assert 10_000 <= intake.TEXT_TIMEOUT_MS <= 15_000
    assert 10_000 <= intake.VOICE_TIMEOUT_MS <= 60_000
    client = intake.make_gemini_client("dummy", intake.TEXT_TIMEOUT_MS)
    assert client._api_client._http_options.timeout == intake.TEXT_TIMEOUT_MS

    monkeypatch.setattr(intake.time, "sleep", lambda _s: None)

    class ApiError(Exception):
        def __init__(self, code: int) -> None:
            self.code = code

    def run(*outcomes):
        calls = list(outcomes)

        def call():
            item = calls.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        return intake._with_retry(call)

    assert run(httpx.ReadTimeout("slow"), "ok") == "ok"
    assert run(ApiError(429), "ok") == "ok"
    with pytest.raises(ApiError):
        run(ApiError(400), "must not be reached")
    with pytest.raises(ApiError):
        run(ApiError(503), ApiError(503), "must not be reached")


def test_d03_manual_triage_core_contract(tmp_path: Path) -> None:
    class _OutageEngine:
        MODEL_NAME = "stub-outage"

        def evaluate(self, _text: str) -> DecisionResult:
            raise TimeoutError("simulated timeout")

    settings = _test_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_OutageEngine())
    client = app.test_client()
    officer = {"X-Officer-Token": "test-officer-secret"}

    resp = client.post(
        "/api/grievances",
        json={
            "raw_text": "Streetlight out near town square.",
            "normalized_english": "Streetlight out near town square.",
            "language": "en",
            "broad_location_taluka": "TestTaluka",
            "broad_location_locality": "Town Square",
            "ai_summary": "Streetlight out.",
            "intake_model": "stub",
            "intake_ms": 2.0,
        },
    )
    assert resp.status_code == 201
    created = resp.get_json()
    gid = created["grievance_id"]
    assert created["status"] == "In Progress"
    assert created["decision"] == "HUMAN_REVIEW"
    assert created["category"] is None
    assert created["department"] is None
    assert created["due_date"] is None
    assert created["resolution_text"] is None

    wos = [w for w in client.get("/api/console/work-orders", headers=officer).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []

    cats = client.get("/api/categories").get_json()["items"]
    cat = cats[0]
    assert client.patch(f"/api/grievances/{gid}/assign", headers=officer, json={"department_id": cat["responsible_department_id"]}).status_code == 400
    done = client.patch(
        f"/api/grievances/{gid}/assign",
        headers=officer,
        json={"category_id": cat["category_id"], "department_id": cat["responsible_department_id"]},
    )
    assert done.status_code == 200
    assert done.get_json()["category_id"] == cat["category_id"]
    assert done.get_json()["sla_days"] == int(cat["sla_days"])
    assert client.patch(
        f"/api/grievances/{gid}/assign",
        headers=officer,
        json={"category_id": cat["category_id"], "department_id": cat["responsible_department_id"]},
    ).status_code == 409
    wos_after = [w for w in client.get("/api/console/work-orders", headers=officer).get_json()["items"] if w["grievance_id"] == gid]
    assert len(wos_after) == 1


def test_d01_sensitive_signal_holds_unprotected_prediction_without_dispatch(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path)
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_category_row(seed_db.get_categories(), "C008", sensitive=False)
    seed_db.close()

    class _WrongRoutineEngine:
        MODEL_NAME = "stub-d01"

        def evaluate(self, _text: str) -> DecisionResult:
            return _decision(category_id=routine["category_id"], confidence=0.18, urgency="MEDIUM", scope="INDIVIDUAL")

    app = create_app(settings=settings, decision_engine_override=_WrongRoutineEngine())
    client = app.test_client()
    officer = {"X-Officer-Token": "test-officer-secret"}
    resp = client.post(
        "/api/grievances",
        json={
            "raw_text": "Someone is sexually harassing students near the college. My name is Asha Test.",
            "normalized_english": "Someone is sexually harassing students near the college. My name is Asha Test.",
            "language": "en",
            "broad_location_taluka": "TestTaluka",
            "broad_location_locality": "College",
            "ai_summary": "Harassment complaint.",
            "intake_model": "stub",
            "intake_ms": 2.0,
        },
    )
    assert resp.status_code == 201
    gid = resp.get_json()["grievance_id"]
    off = client.get(f"/api/grievances/{gid}", headers=officer).get_json()
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]
    assert any(a["action"] == "ROUTE_PROTECTED_TRIAGE" and routine["category_id"] in a["reasoning"] for a in off["audit_logs"])
    wos = [w for w in client.get("/api/console/work-orders", headers=officer).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []


def test_d08_corrected_draft_drives_classifier_and_preserves_safety(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path)
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_category_row(seed_db.get_categories(), "C009", sensitive=False)
    seed_db.close()
    seen: list[str] = []

    class _SpyEngine:
        MODEL_NAME = "stub-d08"

        def evaluate(self, text: str) -> DecisionResult:
            seen.append(text)
            return _decision(category_id=routine["category_id"], confidence=0.92, urgency="LOW", scope="INDIVIDUAL")

    app = create_app(settings=settings, decision_engine_override=_SpyEngine())
    client = app.test_client()
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": "Streetlight is off in Loha",
            "normalized_english": "Water pipeline leaking in Loha",
            "original_normalized_english": "Streetlight is off in Loha",
            "broad_location_taluka": "Loha",
            "broad_location_locality": "Market",
            "draft_edited": True,
            "ai_summary": "Streetlight is off in Loha",
        },
    )
    assert r.status_code == 201
    assert "Water pipeline leaking" in seen[0]
    assert "Streetlight" not in seen[0]
    assert "Water pipeline leaking" in r.get_json()["ai_summary"]


def test_d07_truncated_model_reply_is_never_silent(tmp_path: Path) -> None:
    import io
    from types import SimpleNamespace as NS

    from demo_zero import web
    from demo_zero.intake import IntakeIncompleteError, XKiroIntake

    s = replace(_test_settings(tmp_path), xkiro_api_key="sk-test", xkiro_model="stub")
    intake = XKiroIntake(s)
    sent: dict = {}

    def reply(content: str):
        def create(**kwargs):
            sent.update(kwargs)
            return NS(choices=[NS(message=NS(content=content))])

        intake.client = NS(chat=NS(completions=NS(create=create)))

    original = "भोकर मधील पथदिवा बंद आहे"
    reply('{"n":"The streetlight near')
    res = intake.parse(original)
    assert res.normalized_english == original
    assert {"translation", "location"} <= set(res.missing_details)
    assert sent["max_tokens"] >= 1024

    reply('{"n":"Streetlight off","l":"mr","t":"Bhokar","a":"","m":[]}')
    assert intake.parse(original).missing_details == []

    # Voice: there is no original text to fall back to, so the caller must be told.
    intake._gemini_client = NS(models=NS(generate_content=lambda **_k: NS(text='{"n":"The water')))
    with pytest.raises(IntakeIncompleteError):
        intake.parse_audio(audio_bytes=b"x", mime_type="audio/wav", gemini_api_key="k")

    app = create_app(settings=replace(s, gemini_api_key="k", xkiro_api_key=""), decision_engine_override=NS(MODEL_NAME="stub"))
    original_init = web.XKiroIntake
    try:
        web.XKiroIntake = lambda _s: intake
        r = app.test_client().post(
            "/api/intake/draft",
            data={"audio": (io.BytesIO(b"x"), "v.wav", "audio/wav")},
            content_type="multipart/form-data",
        )
    finally:
        web.XKiroIntake = original_init
    assert r.status_code == 422 and "shorter note" in r.get_json()["error"]


def test_d07_untranslated_text_always_goes_to_an_officer(tmp_path: Path) -> None:
    from demo_zero.policy import is_untranslated

    assert is_untranslated("भोकर मधील पथदिवा बंद आहे") is True
    assert is_untranslated("Streetlight off near भोकर bus stand") is False
    assert is_untranslated("") is False
    s = _test_settings(tmp_path)
    cat = _pick_category_row(_load_pack_categories(s.csv_dir), "C013", sensitive=False, auto_resolution_allowed=True)
    cat = {**cat, "sensitive": 0, "identity_hiding": 0, "auto_resolution_allowed": 1}
    args = (cat, _decision(category_id=cat["category_id"]), _grounding(cat["category_id"]))
    assert evaluate_policy_gate(*args)[0] == "AUTO_RESOLVED"
    label, reasons, _ = evaluate_policy_gate(*args, forced_review_reasons=["UNTRANSLATED_TEXT: x"])
    assert label == "HUMAN_REVIEW" and reasons == ["UNTRANSLATED_TEXT: x"]


def test_f04_sensitive_paraphrases_and_negative_controls() -> None:
    for hit_text in (
        "a man follows girls outside the hostel every night",
        "officer demanded money to pass my file",
        "ragging in hostel",
        "छेड़छाड़ हो रही है",
        "रिश्वत मांगी",
    ):
        assert screen_sensitive_terms(hit_text), hit_text
    for safe_text in (
        "My caste certificate application is delayed by two weeks.",
        "Please follow up on my pending road repair application.",
        "Wrong amount on my municipal water bill, please review the fee.",
        "Streetlight near the girls hostel gate is off.",
    ):
        assert screen_sensitive_terms(safe_text) == [], safe_text


def test_f03_unclassified_lifecycle_guard_and_dispute_safety(tmp_path: Path) -> None:
    class _Outage:
        MODEL_NAME = "stub-outage"

        def evaluate(self, _text: str) -> DecisionResult:
            raise TimeoutError("down")

    s = _test_settings(tmp_path)
    app = create_app(settings=s, decision_engine_override=_Outage())
    client = app.test_client()
    officer = {"X-Officer-Token": "test-officer-secret"}
    created = client.post(
        "/api/grievances",
        json={"raw_text": "Lamp out.", "normalized_english": "Lamp out.", "broad_location_taluka": "Bhokar", "broad_location_locality": "Chowk"},
    ).get_json()
    gid, tok = created["grievance_id"], created["access_token"]
    assert client.patch(f"/api/grievances/{gid}/status", headers=officer, json={"status": "Resolved"}).status_code == 409

    db = GrievanceDB(s.db_path)
    db.conn.execute("UPDATE grievances SET status = 'Resolved' WHERE grievance_id = ?", (gid,))
    db.conn.commit()
    db.close()
    reopened = client.post(f"/api/grievances/{gid}/dispute", headers={"X-Ticket-Token": tok}, json={"reason": "Still broken"})
    assert reopened.status_code == 200
    assert reopened.get_json()["status"] == "In Progress"


def test_low_confidence_hold_below_50_percent_preserves_080_threshold(tmp_path: Path) -> None:
    s = _test_settings(tmp_path)
    assert s.confidence_threshold == 0.80
    assert s.protected_triage_conf_floor == 0.50
    seed_db = GrievanceDB(s.db_path)
    seed_db.seed_from_csvs(s.csv_dir)
    routine = _pick_category_row(seed_db.get_categories(), "C008", sensitive=False)
    seed_db.close()

    class _ConfEngine:
        MODEL_NAME = "stub-lowconf"

        def __init__(self, conf: float) -> None:
            self._conf = conf

        def evaluate(self, _text: str) -> DecisionResult:
            return _decision(category_id=routine["category_id"], confidence=self._conf, urgency="MEDIUM", scope="INDIVIDUAL")

    officer = {"X-Officer-Token": "test-officer-secret"}
    app_low = create_app(settings=s, decision_engine_override=_ConfEngine(0.49))
    c_low = app_low.test_client()
    r_low = c_low.post(
        "/api/grievances",
        json={"raw_text": "Pothole near bus depot.", "normalized_english": "Pothole near bus depot.", "broad_location_taluka": "Bhokar", "broad_location_locality": "Depot"},
    ).get_json()
    off_low = c_low.get(f"/api/grievances/{r_low['grievance_id']}", headers=officer).get_json()
    assert off_low["category_id"] is None and off_low["department_id"] is None
    assert "LOW_CONFIDENCE_PROTECTED_HOLD" in off_low["policy_rule_applied"]

    (tmp_path / "mid").mkdir()
    s2 = _test_settings(tmp_path / "mid")
    seed_db2 = GrievanceDB(s2.db_path)
    seed_db2.seed_from_csvs(s2.csv_dir)
    routine2 = _pick_category_row(seed_db2.get_categories(), "C008", sensitive=False)
    seed_db2.close()
    app_mid = create_app(settings=s2, decision_engine_override=_ConfEngine(0.50))
    c_mid = app_mid.test_client()
    r_mid = c_mid.post(
        "/api/grievances",
        json={"raw_text": "Pothole near bus depot.", "normalized_english": "Pothole near bus depot.", "broad_location_taluka": "Bhokar", "broad_location_locality": "Depot"},
    ).get_json()
    off_mid = c_mid.get(f"/api/grievances/{r_mid['grievance_id']}", headers=officer).get_json()
    assert off_mid["review_queue"] == "HUMAN_REVIEW"
    assert off_mid["category_id"] == routine2["category_id"]
    assert off_mid["department_id"] == routine2["responsible_department_id"]
