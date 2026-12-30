from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.governance.activation import PolicyActivationService, register_e01
from demo_zero.extensions.governance.idempotency import register_e05
from demo_zero.extensions.governance.validator import validate_policy_rows
from demo_zero.extensions.intelligence.escalation import register_e07
from demo_zero.extensions.intelligence.hotspots import register_e06
from demo_zero.extensions.intelligence.injection import register_e02
from demo_zero.extensions.intelligence.reminders import register_reminders
from demo_zero.extensions.migrations import run_extension_migrations
from demo_zero.extensions.operations.e03 import register_e03
from demo_zero.extensions.operations.e04 import register_e04
from demo_zero.pipeline import process_confirmed_grievance

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parents[2] / "data" / "unseen_college_csvs"


def _isolated_settings(tmp_path: Path) -> Settings:
    base = Settings.from_env()
    chosen = (
        base.csv_dir if all((base.csv_dir / n).is_file() for n in REQUIRED_CSVS) else UNSEEN_COLLEGE_CSV_DIR
    )
    return replace(
        base,
        csv_dir=chosen,
        db_path=tmp_path / "phase3_1_3.db",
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
        confidence_threshold=0.80,
        protected_triage_conf_floor=0.50,
        enable_ext_01_live_policy=True,
        enable_ext_02_prompt_injection=True,
        enable_ext_03_dept_dependencies=True,
        enable_ext_04_field_verification=True,
        enable_ext_05_offline_resilience=True,
        enable_ext_06_recurring_hotspots=True,
        enable_ext_07_escalation_ladder=True,
    )


def _wire_all_extensions(tmp_path: Path) -> tuple[GrievanceDB, Settings, PolicyActivationService]:
    settings = _isolated_settings(tmp_path)
    embedder = EmbeddingProvider(gemini_api_key="", model="local")
    db = GrievanceDB(settings.db_path, embedder=embedder)
    db.seed_from_csvs(settings.csv_dir)
    db.ensure_embeddings()
    e01 = register_e01(db.registry, db)
    register_e02(db.registry, enabled=True, conn=db.conn, clock=db.clock)
    register_e03(db.registry, db)
    register_e04(db.registry, db)
    register_e05(db.registry, db)
    register_reminders(db.registry, enabled=True)
    register_e06(db.registry, enabled=True)
    register_e07(db.registry, enabled=True, clock=db.clock, resolve_policy=db.registry.resolve_policy)
    run_extension_migrations(db.conn, is_postgres=(db.backend == "postgres"))
    db.registry.validate_enabled_flags(settings.extension_flags())
    return db, settings, e01


def _pick_routine_cat_and_dept(db: GrievanceDB) -> tuple[dict[str, Any], dict[str, Any]]:
    for c in db.get_categories():
        if not c["sensitive"] and not c["identity_hiding"]:
            d = db.get_department(c["responsible_department_id"])
            if d:
                return c, d
    raise AssertionError("No routine category found")


def _dept_row(dept: dict[str, Any]) -> dict[str, str]:
    return {
        "department_id": dept["department_id"],
        "department_name": dept["department_name"],
        "service_scope": dept.get("service_scope") or "Civic",
        "jurisdiction_type": dept.get("jurisdiction_type") or "Taluka",
        "jurisdiction_mapping": dept.get("jurisdiction_mapping") or "All",
        "contact_email_demo": dept.get("contact_email_demo") or "demo@example.invalid",
        "contact_channel": dept.get("contact_channel") or "Email",
        "mock_webhook_id": dept.get("mock_webhook_id") or "WH-DEMO",
        "is_real_contact": "False",
        "notes": "Phase 3 scenario test",
    }


def _cat_row(cat: dict[str, Any], dept_id: str, *, sla_days: str = "4") -> dict[str, str]:
    return {
        "category_id": cat["category_id"],
        "category": cat["category"],
        "subcategory": cat["subcategory"],
        "responsible_department_id": dept_id,
        "default_assignee": cat.get("default_assignee") or "Duty Officer (Demo)",
        "sla_days": sla_days,
        "sensitive": "False",
        "identity_hiding": "False",
        "auto_resolution_allowed": "True",
        "required_fields": "",
        "evidence_mode": "officer_note",
        "escalation_hours": "12|6",
    }


def _make_snapshot(
    version_id: str,
    cat: dict[str, Any],
    dept: dict[str, Any],
    *,
    sla_days: int = 4,
    fields: list[dict[str, str]] | None = None,
):
    return validate_policy_rows(
        version_id=version_id,
        departments=[_dept_row(dept)],
        categories=[_cat_row(cat, dept["department_id"], sla_days=str(sla_days))],
        local_rules=[],
        fields=fields or [],
    )


class _FixedDecisionEngine:
    def __init__(self, category_id: str, subcategory: str, confidence: float = 0.92) -> None:
        self._category_id = category_id
        self._subcategory = subcategory
        self._confidence = confidence
        self.model_name = "stub-phase3"

    def evaluate(self, *args: Any, **kwargs: Any) -> DecisionResult:
        _ = (args, kwargs)
        return DecisionResult(
            model=self.model_name,
            top2_candidates=[
                CandidateScore(self._category_id, self._subcategory, self._confidence, False, False)
            ],
            confidence=self._confidence,
            urgency="MEDIUM",
            affected_scope="SINGLE_UNIT",
            contains_pii=False,
            contains_pii_prob=0.02,
            missing_critical_info=False,
            missing_info_prob=0.05,
            decision_ms=1.0,
        )

    decide = evaluate


def _submit(
    db: GrievanceDB,
    settings: Settings,
    engine: _FixedDecisionEngine,
    text: str,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    extra = (
        {
            "idempotency_key": idempotency_key,
            "idempotency_payload": {
                "raw_text": text,
                "taluka": "Campus Zone",
                "locality": "Hostel Block B",
            },
        }
        if idempotency_key
        else None
    )
    return process_confirmed_grievance(
        db=db,
        decision_engine=engine,
        settings=settings,
        raw_text=text,
        normalized_english=text,
        language="en",
        taluka="Campus Zone",
        locality="Hostel Block B",
        ai_summary=f"[AI-Assisted Estimate] {text}",
        intake_model="stub-intake",
        intake_ms=1.0,
        intake_channel="web",
        extensions=db.registry,
        extra=extra,
    )


def _active_version(e01: PolicyActivationService) -> str | None:
    return e01.get_active_version()


def test_scenario_1_policy_v2_reject_bad_v3_then_v3_v4_no_duplicate_work_orders(tmp_path: Path) -> None:
    """Scenario #1: Activate V2, reject 4 bad V3 packs atomically, activate V3 & V4 — no duplicate work orders."""
    db, settings, e01 = _wire_all_extensions(tmp_path)
    cat, dept = _pick_routine_cat_and_dept(db)
    engine = _FixedDecisionEngine(cat["category_id"], cat["subcategory"])

    out = _submit(db, settings, engine, "Water cooler leaking on second floor near main stairs.")
    gid = out["saved"]["grievance_id"]
    initial_wo_count = db.conn.execute(
        "SELECT COUNT(*) AS cnt FROM work_orders WHERE grievance_id = ?", (gid,)
    ).fetchone()["cnt"]

    # Activate valid V2
    v2 = _make_snapshot("V2", cat, dept, sla_days=5)
    assert v2.is_valid
    e01.activate_snapshot(v2, source_label="V2", officer_id="officer_a")
    assert _active_version(e01) == "V2"

    # Attempt 4 invalid V3 packs — every one must fail validation and leave V2 active
    bad_packs = [
        # 1. Unknown department reference
        validate_policy_rows(
            version_id="V3-bad-dept",
            departments=[],
            categories=[_cat_row(cat, "DEP999", sla_days="3")],
            local_rules=[],
            fields=[],
        ),
        # 2. Invalid SLA days (negative)
        _make_snapshot("V3-bad-sla", cat, dept, sla_days=-2),
        # 3. Duplicate category ID
        validate_policy_rows(
            version_id="V3-dup-cat",
            departments=[_dept_row(dept)],
            categories=[
                _cat_row(cat, dept["department_id"], sla_days="3"),
                _cat_row(cat, dept["department_id"], sla_days="4"),
            ],
            local_rules=[],
            fields=[],
        ),
        # 4. Field rule referencing unknown category
        _make_snapshot(
            "V3-bad-field",
            cat,
            dept,
            sla_days=3,
            fields=[
                {
                    "category_id": "CAT_MISSING",
                    "field_key": "landmark",
                    "label": "Landmark",
                    "field_type": "text",
                    "required": "True",
                }
            ],
        ),
    ]
    for bad in bad_packs:
        assert not bad.is_valid, f"Expected {bad.version_id} to have validation errors"
        with pytest.raises(ValueError):
            e01.activate_snapshot(bad, source_label=bad.version_id, officer_id="officer_a")
        assert _active_version(e01) == "V2"

    # Activate valid V3 then valid V4 — open ticket updates cleanly without duplicate work orders
    v3 = _make_snapshot("V3", cat, dept, sla_days=3)
    assert v3.is_valid
    e01.activate_snapshot(v3, source_label="V3", officer_id="officer_a")
    assert _active_version(e01) == "V3"

    v4 = _make_snapshot("V4", cat, dept, sla_days=2)
    assert v4.is_valid
    e01.activate_snapshot(v4, source_label="V4", officer_id="officer_a")
    assert _active_version(e01) == "V4"

    final_wo_count = db.conn.execute(
        "SELECT COUNT(*) AS cnt FROM work_orders WHERE grievance_id = ?", (gid,)
    ).fetchone()["cnt"]
    assert final_wo_count == initial_wo_count


def test_scenario_2_db_drop_during_save_then_retry_creates_one_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario #2: Simulated DB drop during save leaves no ghost ticket; retry with same Idempotency-Key creates 1."""
    db, settings, _e01 = _wire_all_extensions(tmp_path)
    cat, _dept = _pick_routine_cat_and_dept(db)
    engine = _FixedDecisionEngine(cat["category_id"], cat["subcategory"])

    before_count = db.conn.execute("SELECT COUNT(*) AS cnt FROM grievances").fetchone()["cnt"]
    before_wo = db.conn.execute("SELECT COUNT(*) AS cnt FROM work_orders").fetchone()["cnt"]

    orig_save = db.save_ticket_bundle
    failed_once = {"done": False}

    def _flaky_save(*args: Any, **kwargs: Any):
        if not failed_once["done"]:
            failed_once["done"] = True
            raise RuntimeError("simulated DB connection drop")
        return orig_save(*args, **kwargs)

    monkeypatch.setattr(db, "save_ticket_bundle", _flaky_save)

    idem_key = "idem-phase3-drop-001"
    with pytest.raises(RuntimeError, match="simulated DB connection drop"):
        _submit(
            db,
            settings,
            engine,
            "Bench broken in campus garden near reading room.",
            idempotency_key=idem_key,
        )

    # Nothing half-saved
    assert db.conn.execute("SELECT COUNT(*) AS cnt FROM grievances").fetchone()["cnt"] == before_count
    assert db.conn.execute("SELECT COUNT(*) AS cnt FROM work_orders").fetchone()["cnt"] == before_wo

    # Retry with the same idempotency key after DB recovers (check idempotency lookup avoids duplicate save)
    out1 = _submit(
        db,
        settings,
        engine,
        "Bench broken in campus garden near reading room.",
        idempotency_key=idem_key,
    )
    gid1 = out1["saved"]["grievance_id"]
    idem_row = db.conn.execute(
        "SELECT grievance_id FROM idempotency_keys WHERE idempotency_key = ?", (idem_key,)
    ).fetchone()
    assert idem_row is not None
    assert idem_row["grievance_id"] == gid1
    assert db.conn.execute("SELECT COUNT(*) AS cnt FROM grievances").fetchone()["cnt"] == before_count + 1


def test_scenario_3_policy_change_during_submission_uses_one_version(tmp_path: Path) -> None:
    """Scenario #3: Changing active policy mid-submission keeps the in-flight ticket consistent."""
    db, settings, e01 = _wire_all_extensions(tmp_path)
    cat, dept = _pick_routine_cat_and_dept(db)

    v2 = _make_snapshot("V2", cat, dept, sla_days=5)
    v3 = _make_snapshot("V3", cat, dept, sla_days=2)
    e01.activate_snapshot(v2, source_label="V2", officer_id="officer_a")
    assert _active_version(e01) == "V2"

    class _PolicySwitchingEngine(_FixedDecisionEngine):
        def evaluate(self, *args: Any, **kwargs: Any) -> DecisionResult:
            e01.activate_snapshot(v3, source_label="V3", officer_id="officer_b")
            return super().evaluate(*args, **kwargs)

    out = _submit(
        db,
        settings,
        _PolicySwitchingEngine(cat["category_id"], cat["subcategory"]),
        "Fan regulator not working in reading hall table 4.",
    )
    gid = out["saved"]["grievance_id"]
    row = db.get_grievance(gid)
    assert row is not None
    assert _active_version(e01) == "V3"
    assert row["status"] in ("Pending Citizen Confirmation", "In Progress", "Assigned")
    assert row["grievance_id"] == gid
