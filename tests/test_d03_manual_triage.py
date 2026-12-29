from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock

import pytest

from demo_zero.cli import IntakeResult, render_result
from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB, InvalidStatusTransitionError
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.observability import TraceRecorder
from demo_zero.pipeline import process_confirmed_grievance
from demo_zero.web import create_app

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"
OFFICER_HEADER = {"X-Officer-Token": "test-officer-secret"}


def _has_csv_pack(csv_dir: Path) -> bool:
    return all((csv_dir / name).is_file() for name in REQUIRED_CSVS)


def _isolated_settings(tmp_path: Path, *, csv_dir: Path | None = None) -> Settings:
    base = Settings.from_env()
    chosen_csv = csv_dir if csv_dir is not None else (base.csv_dir if _has_csv_pack(base.csv_dir) else UNSEEN_COLLEGE_CSV_DIR)
    return replace(
        base,
        csv_dir=chosen_csv,
        db_path=tmp_path / "d03_test.db",
        database_url="",
        qdrant_url="",
        qdrant_api_key="",
        xkiro_api_key="",
        gemini_api_key="",
        sarvam_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_public_traces=False,
        embedding_model="local",
        decision_backend="gemini",
        officer_api_token="test-officer-secret",
        officer_tokens={"priya": "test-officer-secret"},
    )


class _FailingEngine:
    MODEL_NAME = "stub-failing-engine"

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def evaluate(self, _complaint_input: str) -> DecisionResult:
        raise self.exc


class _MalformedResultEngine:
    MODEL_NAME = "stub-malformed-engine"

    def __init__(self, payload) -> None:
        self.payload = payload

    def evaluate(self, _complaint_input: str):
        return self.payload


class _FixedCategoryEngine:
    MODEL_NAME = "stub-fixed-engine"

    def __init__(self, category_id: str, confidence: float = 0.91) -> None:
        self.category_id = category_id
        self.confidence = confidence

    def evaluate(self, _complaint_input: str) -> DecisionResult:
        return DecisionResult(
            category_id=self.category_id,
            confidence=self.confidence,
            top2_candidates=[CandidateScore(self.category_id, self.confidence, False)],
            all_probabilities={self.category_id: self.confidence},
            urgency="MEDIUM",
            urgency_confidence=0.8,
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model=self.MODEL_NAME,
            latency_ms=12.0,
            input_tokens=42,
        )


def _submit_payload(
    raw_text: str,
    *,
    normalized_english: str | None = None,
    taluka: str = "TestTalukaA",
    locality: str = "Main Market",
    language: str = "en",
) -> dict:
    return {
        "raw_text": raw_text,
        "normalized_english": normalized_english or raw_text,
        "language": language,
        "broad_location_taluka": taluka,
        "broad_location_locality": locality,
        "ai_summary": normalized_english or raw_text,
        "intake_model": "stub-intake",
        "intake_ms": 5.0,
    }


def _pick_routine_category(db: GrievanceDB) -> dict:
    cats = db.get_categories()
    for cat in cats:
        if not cat["sensitive"] and not cat["identity_hiding"]:
            return cat
    return cats[0]


def _pick_sensitive_category(db: GrievanceDB) -> dict:
    cats = db.get_categories()
    for cat in cats:
        if cat["sensitive"] or cat["identity_hiding"]:
            return cat
    return cats[-1]


def _pick_other_department(db: GrievanceDB, exclude_dept_id: str) -> dict:
    for dept in db.list_departments():
        if dept["department_id"] != exclude_dept_id:
            return dept
    raise AssertionError("Dataset must have at least two departments")


def test_sqlite_legacy_not_null_migration_is_idempotent_and_preserves_integrity(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    db_path = settings.db_path
    # Build a legacy SQLite DB where category_id, department_id, and sla_days are NOT NULL.
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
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
            default_priority TEXT NOT NULL, auto_resolution_allowed INTEGER NOT NULL, policy_note TEXT NOT NULL,
            FOREIGN KEY (responsible_department_id) REFERENCES departments(department_id)
        );
        CREATE TABLE grievances (
            grievance_id TEXT PRIMARY KEY, access_token_hash TEXT, raw_text TEXT NOT NULL, normalized_text TEXT,
            masked_text TEXT, language TEXT, intake_channel TEXT NOT NULL DEFAULT 'TERMINAL_CLI',
            category_id TEXT NOT NULL, department_id TEXT NOT NULL, assignee TEXT,
            broad_location_taluka TEXT, broad_location_locality TEXT, status TEXT NOT NULL,
            review_queue TEXT NOT NULL, priority TEXT NOT NULL, urgency TEXT, affected_scope TEXT,
            sentiment TEXT, confidence REAL, ai_summary TEXT, policy_rule_applied TEXT,
            retrieved_precedent_ids TEXT, incident_group_id TEXT, sla_days INTEGER NOT NULL,
            due_date TEXT, sla_risk_tier TEXT, sla_risk_reason TEXT, sla_alert INTEGER NOT NULL DEFAULT 0,
            sensitive INTEGER NOT NULL DEFAULT 0, identity_hiding INTEGER NOT NULL DEFAULT 0,
            resolution_text TEXT, resolution_actor TEXT, ai_auto_closed INTEGER NOT NULL DEFAULT 0,
            citizen_feedback TEXT, disputed INTEGER NOT NULL DEFAULT 0, langfuse_trace_url TEXT,
            submission_date TEXT NOT NULL, resolution_date TEXT, data_origin TEXT NOT NULL DEFAULT 'LIVE_DEMO',
            FOREIGN KEY (category_id) REFERENCES categories(category_id),
            FOREIGN KEY (department_id) REFERENCES departments(department_id)
        );
        CREATE INDEX idx_grievances_status_custom ON grievances(status);
        INSERT INTO departments VALUES ('D_MIG', 'Test Dept', 'Scope', 'DISTRICT', 'All', 'd@example.test', 'EMAIL', 'WH-1', 0, '');
        INSERT INTO categories VALUES ('C_MIG', 'General', 'Sub', 'D_MIG', 'Test Dept', 'Officer A', 5, 0, 0, 'MEDIUM', 1, 'Note');
        INSERT INTO grievances (
            grievance_id, raw_text, normalized_text, masked_text, category_id, department_id,
            status, review_queue, priority, sla_days, submission_date, data_origin
        ) VALUES (
            'GRV-LEGACY-1', 'Existing row', 'Existing row', 'Existing row', 'C_MIG', 'D_MIG',
            'In Progress', 'HUMAN_REVIEW', 'MEDIUM', 5, '2026-01-10', 'LIVE_DEMO'
        );
        """
    )
    conn.commit()
    conn.close()

    # Run migration twice to prove idempotency.
    db1 = GrievanceDB(db_path, embedder=EmbeddingProvider(model="local"))
    db1.close()
    db2 = GrievanceDB(db_path, embedder=EmbeddingProvider(model="local"))
    try:
        cols = {str(r[1]): int(r[3]) for r in db2.conn.execute("PRAGMA table_info(grievances)").fetchall()}
        assert cols["category_id"] == 0
        assert cols["department_id"] == 0
        assert cols["sla_days"] == 0

        existing = db2.get_grievance("GRV-LEGACY-1")
        assert existing is not None
        assert existing["category_id"] == "C_MIG"
        assert existing["department_id"] == "D_MIG"
        assert existing["sla_days"] == 5

        indexes = {
            str(r[0])
            for r in db2.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'grievances'"
            ).fetchall()
        }
        assert "idx_grievances_status_custom" in indexes
        assert db2.conn.execute("PRAGMA foreign_key_check").fetchall() == []

        # Non-null FK constraints must still reject bogus values.
        with pytest.raises(sqlite3.IntegrityError):
            db2.conn.execute(
                """
                INSERT INTO grievances (
                    grievance_id, raw_text, category_id, department_id, status, review_queue, priority, sla_days, submission_date
                ) VALUES ('GRV-BAD-FK', 'bad', 'NO_SUCH_CAT', 'NO_SUCH_DEPT', 'In Progress', 'HUMAN_REVIEW', 'MEDIUM', 3, '2026-01-10')
                """
            )
    finally:
        db2.close()


@pytest.mark.parametrize(
    ("engine", "expected_code"),
    [
        (_FailingEngine(TimeoutError("secret-provider-timeout-token")), "CLASSIFIER_PROVIDER_FAILURE"),
        (_FailingEngine(ConnectionError("upstream socket down")), "CLASSIFIER_PROVIDER_FAILURE"),
        (_FailingEngine(KeyError("category")), "CLASSIFIER_MALFORMED_RESPONSE"),
        (_MalformedResultEngine(DecisionResult("", 0.5, [], {}, "MEDIUM", 0.5, "CALM", "INDIVIDUAL", False, 0.1, False, 0.1, "stub", 1.0, 0)), "CLASSIFIER_MALFORMED_RESPONSE"),
        (_MalformedResultEngine(DecisionResult("X", 1.5, [], {}, "MEDIUM", 0.5, "CALM", "INDIVIDUAL", False, 0.1, False, 0.1, "stub", 1.0, 0)), "CLASSIFIER_MALFORMED_RESPONSE"),
        (None, "MANUAL_TRIAGE_CONFIG_MISSING"),
        (_FixedCategoryEngine("NON_EXISTENT_CAT_999"), "INVALID_CATEGORY_MAPPING"),
    ],
)
def test_manual_triage_fallback_contract_for_all_failure_modes(tmp_path: Path, engine, expected_code: str) -> None:
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = client.post(
        "/api/grievances",
        json=_submit_payload("Garbage has not been collected near the main market lane for five days."),
    )
    assert resp.status_code == 201
    data = resp.get_json()
    gid = data["grievance_id"]
    token = data["access_token"]
    assert data["status"] == "In Progress"
    assert data["decision"] == "HUMAN_REVIEW"
    assert data["triage_pending"] is True
    assert data["category"] is None
    assert data["department"] is None
    assert data["due_date"] is None
    assert data["resolution_text"] is None
    assert data["duplicate_detected"] is False
    assert data["allowed_citizen_transitions"] == []
    assert "secret-provider-timeout-token" not in str(data)
    assert "langfuse_trace_url" not in data

    # Citizen tracking works and excludes internal fields.
    track = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": token})
    assert track.status_code == 200
    t_cit = track.get_json()
    assert t_cit["status"] == "In Progress"
    assert t_cit["category_id"] is None
    assert t_cit["department_id"] is None
    assert t_cit["sla_days"] is None
    assert t_cit["resolution_text"] is None
    assert len(t_cit["notifications"]) == 1
    assert "manual officer triage" in t_cit["notifications"][0]["message"].lower()
    assert "audit_logs" not in t_cit
    assert "langfuse_trace_url" not in t_cit

    # Officer ticket + queue view expose the unclassified record with exact reason code and ZERO work orders.
    off_resp = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER)
    assert off_resp.status_code == 200
    t_off = off_resp.get_json()
    assert t_off["unclassified"] is True
    assert t_off["assignee"] is None
    assert t_off["confidence"] is None
    assert expected_code in (t_off["policy_rule_applied"] or "")
    assert any(a["action"] == "ROUTE_MANUAL_TRIAGE" for a in t_off["audit_logs"])

    queue = client.get("/api/queue?review_queue=HUMAN_REVIEW&search=market", headers=OFFICER_HEADER)
    assert queue.status_code == 200
    assert any(row["grievance_id"] == gid for row in queue.get_json()["items"])

    wos = client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"]
    assert not any(w["grievance_id"] == gid for w in wos)


def test_invalid_department_mapping_routes_to_manual_triage(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(settings.csv_dir)
    cat = _pick_routine_category(db)

    orig_get_dept = db.get_department
    db.get_department = lambda did: None if did == cat["responsible_department_id"] else orig_get_dept(did)  # type: ignore[method-assign]
    try:
        out = process_confirmed_grievance(
            db=db,
            decision_engine=_FixedCategoryEngine(cat["category_id"]),
            settings=settings,
            raw_text="Broken footpath near clinic.",
            normalized_english="Broken footpath near clinic.",
            language="en",
            taluka="TestTalukaA",
            locality="Clinic",
            ai_summary="Broken footpath near clinic.",
            intake_model="stub",
            intake_ms=1.0,
            intake_channel="WEB_UI",
        )
        assert out["manual_triage"] is True
        assert out["manual_triage_reason"] == "INVALID_DEPARTMENT_MAPPING"
        assert out["category"] is None
        assert out["department"] is None
        assert out["saved"]["work_order_id"] is None
    finally:
        db.close()


@pytest.mark.parametrize(
    ("raw_text", "normalized", "lang"),
    [
        ("Clerk demanded a bribe to issue my certificate and threatened to delay it.", "Clerk demanded a bribe to issue my certificate and threatened to delay it.", "en"),
        ("माझ्या प्रमाणपत्रासाठी अधिकारी लाच मागत आहे आणि धमकी देत आहे.", "An officer is demanding a bribe for my certificate and threatening me.", "mr"),
    ],
)
def test_sensitive_and_pii_protections_hold_during_classifier_outage(
    tmp_path: Path, raw_text: str, normalized: str, lang: str
) -> None:
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_FailingEngine(TimeoutError("down")))
    client = app.test_client()

    pii_raw = f"My name is Test Citizen, phone 9876543210, email citizen@example.test. {raw_text}"
    pii_norm = f"My name is Test Citizen, phone 9876543210, email citizen@example.test. {normalized}"
    resp = client.post("/api/grievances", json=_submit_payload(pii_raw, normalized_english=pii_norm, language=lang))
    assert resp.status_code == 201
    data = resp.get_json()
    for secret in ("9876543210", "citizen@example.test", "Test Citizen"):
        assert secret not in data["masked_text"]

    off = client.get(f"/api/grievances/{data['grievance_id']}", headers=OFFICER_HEADER).get_json()
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert off["raw_text"] == "[IDENTITY_HIDDEN]"
    assert "MULTILINGUAL_TERM_SCREEN" in off["policy_rule_applied"]
    assert "PII_REVIEW_GUARD" in off["policy_rule_applied"]


def test_a2_and_embedding_failures_do_not_block_manual_triage_persistence(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(settings.csv_dir)
    try:
        db.find_sensitive_precedents = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("a2 down"))  # type: ignore[method-assign]
        db.embedder.embed_one_with_model = lambda _text: (_ for _ in ()).throw(RuntimeError("embed down"))  # type: ignore[method-assign]

        out = process_confirmed_grievance(
            db=db,
            decision_engine=_FailingEngine(TimeoutError("classifier down")),
            settings=settings,
            raw_text="Streetlight outage near hostel gate.",
            normalized_english="Streetlight outage near hostel gate.",
            language="en",
            taluka="TestTalukaA",
            locality="Hostel Gate",
            ai_summary="Streetlight outage near hostel gate.",
            intake_model="stub",
            intake_ms=1.0,
            intake_channel="WEB_UI",
        )
        saved = db.get_grievance(out["saved"]["grievance_id"])
        assert saved is not None
        assert saved["status"] == "In Progress"
        assert saved["review_queue"] == "HUMAN_REVIEW"
        assert saved["identity_hiding"] == 1
        assert "SENSITIVE_RETRIEVAL_FAILED" in saved["policy_rule_applied"]
        assert out["saved"]["work_order_id"] is None
    finally:
        db.close()


def test_unclassified_tickets_do_not_pollute_duplicates_grounding_or_sla(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(settings.csv_dir)
    cat = _pick_routine_category(db)
    try:
        uncl = process_confirmed_grievance(
            db=db,
            decision_engine=_FailingEngine(TimeoutError("down")),
            settings=settings,
            raw_text="Water pipe burst near park gate.",
            normalized_english="Water pipe burst near park gate.",
            language="en",
            taluka="TestTalukaA",
            locality="Park Gate",
            ai_summary="Water pipe burst near park gate.",
            intake_model="stub",
            intake_ms=1.0,
            intake_channel="WEB_UI",
        )
        # Backdate the unclassified ticket so it would look overdue if sla_days NULL weren't guarded.
        db.conn.execute(
            "UPDATE grievances SET submission_date = '2020-01-01', submitted_at = '2020-01-01T00:00:00+00:00' WHERE grievance_id = ?",
            (uncl["saved"]["grievance_id"],),
        )
        db.conn.commit()

        assert db.find_duplicate_candidate(
            "Water pipe burst near park gate.",
            cat["category_id"],
            "TestTalukaA",
            "Park Gate",
        ) is None
        assert db.count_recent_recurrence(cat["category_id"], "Park Gate") == 0
        assert all(r["grievance_id"] != uncl["saved"]["grievance_id"] for r in db.list_overdue_tickets(limit=200))
        summary = db.get_console_summary()
        assert summary["live_overdue_open"] == 0
    finally:
        db.close()


def test_database_failure_propagates_without_false_success_or_partial_rows(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_FailingEngine(TimeoutError("down")))
    client = app.test_client()

    # Force a DB write failure on audit_logs insert via a SQLite trigger.
    conn = sqlite3.connect(str(settings.db_path))
    conn.execute(
        """
        CREATE TRIGGER fail_audit_insert
        BEFORE INSERT ON audit_logs
        BEGIN
            SELECT RAISE(ABORT, 'simulated db outage');
        END;
        """
    )
    conn.commit()
    conn.close()

    resp = client.post("/api/grievances", json=_submit_payload("Open manhole near school crossing."))
    assert resp.status_code in {500, 503}

    conn = sqlite3.connect(str(settings.db_path))
    try:
        live_rows = conn.execute("SELECT COUNT(*) FROM grievances WHERE data_origin = 'LIVE_DEMO'").fetchone()[0]
        wo_rows = conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0]
        ntf_rows = conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
        assert live_rows == 0
        assert wo_rows == 0
        assert ntf_rows == 0
    finally:
        conn.close()


def test_officer_manual_triage_completion_validates_preserves_sla_origin_and_emits_single_work_order(
    tmp_path: Path,
) -> None:
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_FailingEngine(TimeoutError("down")))
    client = app.test_client()

    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    try:
        cat = _pick_routine_category(db)
        sens_cat = _pick_sensitive_category(db)
        wrong_dept = _pick_other_department(db, cat["responsible_department_id"])

        created = client.post(
            "/api/grievances",
            json=_submit_payload("Clerk demanded a bribe near reading room."),
        ).get_json()
        gid = created["grievance_id"]

        # Backdate submission timestamp to verify deadline uses original submission time.
        orig_ts = "2026-06-01T10:00:00+00:00"
        expected_due = (datetime.fromisoformat(orig_ts) + timedelta(days=int(cat["sla_days"]))).date().isoformat()
        db.conn.execute(
            "UPDATE grievances SET submitted_at = ?, submission_date = '2026-06-01' WHERE grievance_id = ?",
            (orig_ts, gid),
        )
        db.conn.commit()

        # Department-only assign on an unclassified ticket must be rejected (400).
        r_no_cat = client.patch(
            f"/api/grievances/{gid}/assign",
            headers=OFFICER_HEADER,
            json={"department_id": cat["responsible_department_id"]},
        )
        assert r_no_cat.status_code == 400

        # Mismatched category + department must be rejected (400).
        r_mismatch = client.patch(
            f"/api/grievances/{gid}/assign",
            headers=OFFICER_HEADER,
            json={"category_id": cat["category_id"], "department_id": wrong_dept["department_id"]},
        )
        assert r_mismatch.status_code == 400

        # Unknown category must be rejected (400).
        r_bad_cat = client.patch(
            f"/api/grievances/{gid}/assign",
            headers=OFFICER_HEADER,
            json={"category_id": "NO_SUCH_CAT"},
        )
        assert r_bad_cat.status_code == 400

        # Valid completion succeeds once, preserves existing sensitive/identity_hiding flags, and sets due_date from orig_ts.
        r_ok = client.patch(
            f"/api/grievances/{gid}/assign",
            headers=OFFICER_HEADER,
            json={"category_id": cat["category_id"], "department_id": cat["responsible_department_id"]},
        )
        assert r_ok.status_code == 200
        done = r_ok.get_json()
        assert done["grievance_id"] == gid
        assert done["unclassified"] is False
        assert done["category_id"] == cat["category_id"]
        assert done["department_id"] == cat["responsible_department_id"]
        assert done["sla_days"] == int(cat["sla_days"])
        assert done["due_date"] == expected_due
        assert done["sensitive"] == 1
        assert done["identity_hiding"] == 1
        assert any(a["action"] == "ROUTE_MANUAL_TRIAGE" for a in done["audit_logs"])
        assert any(a["action"] == "MANUAL_TRIAGE_COMPLETE" for a in done["audit_logs"])

        wos = [
            w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"]
            if w["grievance_id"] == gid
        ]
        assert len(wos) == 1
        assert wos[0]["event_type"] == "MANUAL_TRIAGE_ROUTING"

        # Repeated manual triage completion must fail with 409 without duplicate work orders.
        r_dup = client.patch(
            f"/api/grievances/{gid}/assign",
            headers=OFFICER_HEADER,
            json={"category_id": sens_cat["category_id"], "department_id": sens_cat["responsible_department_id"]},
        )
        assert r_dup.status_code == 409
        wos_after = [
            w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"]
            if w["grievance_id"] == gid
        ]
        assert len(wos_after) == 1
    finally:
        db.close()


def test_unseen_college_pack_manual_triage_cli_and_tracer_null_safety(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path, csv_dir=UNSEEN_COLLEGE_CSV_DIR)
    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(settings.csv_dir)
    try:
        out = process_confirmed_grievance(
            db=db,
            decision_engine=_FailingEngine(TimeoutError("college outage")),
            settings=settings,
            raw_text="Wi-Fi router in the seminar hall is unreachable.",
            normalized_english="Wi-Fi router in the seminar hall is unreachable.",
            language="en",
            taluka="Campus North",
            locality="Seminar Hall",
            ai_summary="Wi-Fi router unreachable.",
            intake_model="stub",
            intake_ms=3.0,
            intake_channel="TERMINAL_CLI",
        )
        out["intake"] = IntakeResult(
            raw_text="Wi-Fi router in the seminar hall is unreachable.",
            normalized_english="Wi-Fi router in the seminar hall is unreachable.",
            language="en",
            broad_location_taluka="Campus North",
            broad_location_locality="Seminar Hall",
            ai_summary="Wi-Fi router unreachable.",
            missing_details="",
            model="stub",
            latency_ms=3.0,
        )
        # Must render without raising TypeError on None category/department/decision.
        render_result(out)

        # Null-safe Langfuse tracer invocation.
        tracer = TraceRecorder(settings)
        tracer.client = MagicMock()
        tracer.client.get_current_trace_id.return_value = "trace-d03-null"
        tracer.client.get_trace_url.return_value = "https://cloud.langfuse.test/trace-d03-null"
        tracer.record_pipeline_trace(
            grievance_id=out["saved"]["grievance_id"],
            masked_text=out["masked_text"],
            intake_model="stub",
            intake_ms=3.0,
            language="en",
            taluka="Campus North",
            locality="Seminar Hall",
            decision_model="stub-failing-engine",
            decision_ms=1.0,
            category_id=None,
            confidence=None,
            top2=[],
            urgency=None,
            sentiment=None,
            affected_scope=None,
            precedents=[],
            embedding_backend="local",
            duplicate_match=None,
            sla_risk_tier="UNASSESSED",
            sla_alert=False,
            decision_label="HUMAN_REVIEW",
            policy_reasons=out["reasons"],
            work_order_id=None,
            mock_webhook_id=None,
            identity_hiding=False,
        )
    finally:
        db.close()


def test_unrelated_programming_and_db_errors_are_not_swallowed(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(settings.csv_dir)
    try:
        with pytest.raises(ZeroDivisionError):
            process_confirmed_grievance(
                db=db,
                decision_engine=_FailingEngine(ZeroDivisionError("unexpected bug")),
                settings=settings,
                raw_text="Road pothole near station.",
                normalized_english="Road pothole near station.",
                language="en",
                taluka="TestTalukaA",
                locality="Station",
                ai_summary="Road pothole.",
                intake_model="stub",
                intake_ms=1.0,
                intake_channel="WEB_UI",
            )
        with pytest.raises(sqlite3.OperationalError):
            process_confirmed_grievance(
                db=db,
                decision_engine=_FailingEngine(sqlite3.OperationalError("simulated sqlite failure")),
                settings=settings,
                raw_text="Road pothole near station.",
                normalized_english="Road pothole near station.",
                language="en",
                taluka="TestTalukaA",
                locality="Station",
                ai_summary="Road pothole.",
                intake_model="stub",
                intake_ms=1.0,
                intake_channel="WEB_UI",
            )
    finally:
        db.close()


def test_concurrent_manual_triage_completion_emits_single_work_order_and_isolates_tickets(
    tmp_path: Path,
) -> None:
    import threading

    settings = _isolated_settings(tmp_path)
    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    db.seed_from_csvs(settings.csv_dir)
    cat = _pick_routine_category(db)
    t1 = process_confirmed_grievance(
        db=db,
        decision_engine=_FailingEngine(TimeoutError("down")),
        settings=settings,
        raw_text="First unclassified ticket.",
        normalized_english="First unclassified ticket.",
        language="en",
        taluka="TestTalukaA",
        locality="Zone 1",
        ai_summary="First unclassified.",
        intake_model="stub",
        intake_ms=1.0,
        intake_channel="WEB_UI",
    )["saved"]["grievance_id"]
    t2 = process_confirmed_grievance(
        db=db,
        decision_engine=_FailingEngine(TimeoutError("down")),
        settings=settings,
        raw_text="Second unclassified ticket.",
        normalized_english="Second unclassified ticket.",
        language="en",
        taluka="TestTalukaA",
        locality="Zone 2",
        ai_summary="Second unclassified.",
        intake_model="stub",
        intake_ms=1.0,
        intake_channel="WEB_UI",
    )["saved"]["grievance_id"]
    db.close()

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def _worker(officer_name: str) -> None:
        wdb = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
        wdb.conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            barrier.wait(timeout=5.0)
            wdb.complete_manual_triage(
                t1,
                cat["category_id"],
                cat["responsible_department_id"],
                officer_id=officer_name,
            )
            with lock:
                results.append("ok")
        except InvalidStatusTransitionError:
            with lock:
                results.append("conflict")
        finally:
            wdb.close()

    th1 = threading.Thread(target=_worker, args=("officer_1",))
    th2 = threading.Thread(target=_worker, args=("officer_2",))
    th1.start()
    th2.start()
    th1.join(timeout=10.0)
    th2.join(timeout=10.0)

    assert sorted(results) == ["conflict", "ok"]
    check_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    try:
        wo_rows = check_db.conn.execute(
            "SELECT COUNT(*) FROM work_orders WHERE grievance_id = ?", (t1,)
        ).fetchone()[0]
        assert wo_rows == 1
        other = check_db.get_grievance(t2)
        assert other is not None
        assert other["category_id"] is None
        assert other["department_id"] is None
    finally:
        check_db.close()


def test_missing_embedding_on_manual_triage_recovers_for_subsequent_a2_retrieval(
    tmp_path: Path,
) -> None:
    settings = _isolated_settings(tmp_path)
    embedder = EmbeddingProvider(model="local")
    db = GrievanceDB(settings.db_path, embedder=embedder)
    db.seed_from_csvs(settings.csv_dir)
    captured_payloads: list[dict] = []

    class _FakeQdrant:
        def upsert_points(self, *, model: str, items: list) -> None:
            for _gid, _vec, payload in items:
                captured_payloads.append({"model": model, **payload})

        def search(self, **_kw) -> list[dict]:
            return []

    orig_embed_one = embedder.embed_one_with_model
    try:
        embedder.embed_one_with_model = lambda _t: (_ for _ in ()).throw(RuntimeError("embed temp down"))  # type: ignore[method-assign]
        out = process_confirmed_grievance(
            db=db,
            decision_engine=_FailingEngine(TimeoutError("down")),
            settings=settings,
            raw_text="Officer demanded a bribe and threatened me at tehsil office.",
            normalized_english="Officer demanded a bribe and threatened me at tehsil office.",
            language="en",
            taluka="TestTalukaA",
            locality="Tehsil Office",
            ai_summary="Bribe demand.",
            intake_model="stub",
            intake_ms=1.0,
            intake_channel="WEB_UI",
        )
        gid = out["saved"]["grievance_id"]
        # Immediately while embedder is down, A2 must fail-closed as INCOMPLETE (not silently OK).
        embedder.embed_one_with_model = orig_embed_one  # type: ignore[method-assign]
        res_before = db.find_sensitive_precedents(
            "Officer demanded a bribe and threatened me at tehsil office.",
            min_similarity=0.80,
            ensure_ready=False,
        )
        assert res_before["status"] == "INCOMPLETE"
        assert res_before["missing_embedding_count"] >= 1

        # Once embedder recovers, ensure_embeddings backfills it safely (category_id == "" not "None")
        # and A2 returns OK and matches the sensitive manual-triage record.
        db.vector_store = _FakeQdrant()
        backfilled = db.ensure_embeddings()
        assert backfilled >= 1
        assert any(p["category_id"] == "" and p["sensitive"] is True for p in captured_payloads)
        assert all(p["category_id"] != "None" for p in captured_payloads)

        res_after = db.find_sensitive_precedents(
            "Officer demanded a bribe and threatened me at tehsil office.",
            min_similarity=0.80,
            ensure_ready=False,
        )
        assert res_after["status"] == "OK"
        assert any(m["grievance_id"] == gid for m in res_after["matches"])
    finally:
        db.close()
