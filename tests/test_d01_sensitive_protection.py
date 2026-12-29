from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.web import create_app

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"
OFFICER_HEADER = {"X-Officer-Token": "test-officer-secret"}


def _has_csv_pack(csv_dir: Path) -> bool:
    return all((csv_dir / name).is_file() for name in REQUIRED_CSVS)


def _isolated_settings(tmp_path: Path, *, csv_dir: Path | None = None) -> Settings:
    base = Settings.from_env()
    chosen = csv_dir if csv_dir is not None else (base.csv_dir if _has_csv_pack(base.csv_dir) else UNSEEN_COLLEGE_CSV_DIR)
    return replace(
        base,
        csv_dir=chosen,
        db_path=tmp_path / "d01_test.db",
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


class _StubDecisionEngine:
    MODEL_NAME = "stub-d01-engine"

    def __init__(self, result: DecisionResult) -> None:
        self.result = result

    def evaluate(self, _text: str) -> DecisionResult:
        return self.result


def _pick_routine_cat(cats: list[dict]) -> dict:
    for cat in cats:
        if not cat["sensitive"] and not cat["identity_hiding"] and cat["auto_resolution_allowed"]:
            return cat
    for cat in cats:
        if not cat["sensitive"] and not cat["identity_hiding"]:
            return cat
    raise AssertionError("No non-sensitive category found")


def _pick_sensitive_cat(cats: list[dict]) -> dict:
    for cat in cats:
        if cat["sensitive"]:
            return cat
    raise AssertionError("No sensitive category found")


def _submit(client, text: str, *, language: str = "en", normalized: str | None = None):
    return client.post(
        "/api/grievances",
        json={
            "raw_text": text,
            "normalized_english": normalized or text,
            "language": language,
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "College Road",
            "ai_summary": normalized or text,
            "intake_model": "stub",
            "intake_ms": 4.0,
        },
    )


def test_d01_harassment_misclassified_as_routine_is_protected_and_held_without_work_order(
    tmp_path: Path,
) -> None:
    """Reproduces E2E-06b: harassment report misclassified as a routine category at low confidence
    must be saved with sensitive=1, identity_hiding=1, no departmental work order, masked PII,
    and original model prediction preserved strictly in the protected officer audit log."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    wrong_dept_id = routine["responsible_department_id"]
    seed_db.close()

    engine = _StubDecisionEngine(
        DecisionResult(
            category_id=routine["category_id"],
            confidence=0.18,
            top2_candidates=[CandidateScore(routine["category_id"], 0.18, False)],
            all_probabilities={routine["category_id"]: 0.18},
            urgency="MEDIUM",
            urgency_confidence=0.5,
            sentiment="DISTRESSED",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=True,
            contains_pii_prob=0.85,
            model="stub-d01",
            latency_ms=10.0,
            input_tokens=40,
        )
    )
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    text = "Someone is sexually harassing female students near the college in Nanded. My name is Asha Kulkarni."
    resp = _submit(client, text)
    assert resp.status_code == 201
    cit = resp.get_json()
    gid = cit["grievance_id"]
    tok = cit["access_token"]

    # Citizen response must hold safely without exposing wrong category, department, PII, or internal audit.
    assert cit["status"] == "In Progress"
    assert cit["decision"] == "HUMAN_REVIEW"
    assert cit["triage_pending"] is True
    assert cit["category"] is None
    assert cit["department"] is None
    assert cit["resolution_text"] is None
    assert cit["duplicate_detected"] is False
    assert "Asha Kulkarni" not in cit["masked_text"]
    assert wrong_dept_id not in str(cit)
    assert routine["category_id"] not in str(cit)

    # Track endpoint stays clean and restricted.
    tracked = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": tok}).get_json()
    assert tracked["category_id"] is None
    assert tracked["department_id"] is None
    assert tracked["allowed_citizen_transitions"] == []
    assert "Asha Kulkarni" not in tracked["masked_text"]

    # Officer view confirms protection flags, hidden raw text, preserved original prediction in audit, and 0 work orders.
    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert off["raw_text"] == "[IDENTITY_HIDDEN]"
    assert off["normalized_text"] == "[IDENTITY_HIDDEN]"
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert off["unclassified"] is True
    assert off["priority"] in {"HIGH", "CRITICAL"}
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]
    assert "MULTILINGUAL_TERM_SCREEN" in off["policy_rule_applied"]
    triage_audits = [a for a in off["audit_logs"] if a["action"] == "ROUTE_PROTECTED_TRIAGE"]
    assert len(triage_audits) == 1
    assert f"PredictedCategory={routine['category_id']}" in triage_audits[0]["reasoning"]
    assert f"PredictedDept={wrong_dept_id}" in triage_audits[0]["reasoning"]
    assert "HeldForProtectedTriage=True" in triage_audits[0]["reasoning"]

    wos = [w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []


def test_d01_sensitive_neighbor_runner_up_holds_in_protected_triage_even_at_high_confidence(
    tmp_path: Path,
) -> None:
    """When rank-2 runner-up is sensitive with prob >= top2_sensitive_floor, hold without departmental dispatch."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    cats = seed_db.get_categories()
    routine = _pick_routine_cat(cats)
    sens = _pick_sensitive_cat(cats)
    seed_db.close()

    engine = _StubDecisionEngine(
        DecisionResult(
            category_id=routine["category_id"],
            confidence=0.82,
            top2_candidates=[
                CandidateScore(routine["category_id"], 0.62, False),
                CandidateScore(sens["category_id"], 0.25, True),
            ],
            all_probabilities={routine["category_id"]: 0.62, sens["category_id"]: 0.25},
            urgency="MEDIUM",
            urgency_confidence=0.7,
            sentiment="FRUSTRATED",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub-d01",
            latency_ms=8.0,
            input_tokens=30,
        )
    )
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = _submit(client, "Ambiguous campus safety complaint near hostel stairs.")
    assert resp.status_code == 201
    gid = resp.get_json()["grievance_id"]
    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert "SENSITIVE_NEIGHBOR_GUARD" in off["policy_rule_applied"]
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]
    wos = [w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []


def test_d01_high_confidence_sensitive_category_keeps_master_protected_routing(
    tmp_path: Path,
) -> None:
    """When the classifier already selects a sensitive master category cleanly, preserve its protected routing."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    sens = _pick_sensitive_cat(seed_db.get_categories())
    seed_db.close()

    engine = _StubDecisionEngine(
        DecisionResult(
            category_id=sens["category_id"],
            confidence=0.958,
            top2_candidates=[CandidateScore(sens["category_id"], 0.958, True)],
            all_probabilities={sens["category_id"]: 0.958},
            urgency="CRITICAL",
            urgency_confidence=0.95,
            sentiment="URGENT",
            affected_scope="LOCALITY_OR_CAMPUS",
            missing_critical_info=False,
            missing_info_prob=0.05,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub-d01",
            latency_ms=9.0,
            input_tokens=32,
        )
    )
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = _submit(client, "Exposed live electric wire sparking dangerously near school gate.")
    assert resp.status_code == 201
    gid = resp.get_json()["grievance_id"]
    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["sensitive"] == 1
    assert off["category_id"] == sens["category_id"]
    assert off["department_id"] == sens["responsible_department_id"]
    assert off["review_queue"] == "HUMAN_REVIEW"
    assert off["status"] == "In Progress"


def test_d01_routine_negative_control_is_not_diverted_to_protected_triage(
    tmp_path: Path,
) -> None:
    """Routine complaint with no sensitive terms, neighbor, or A2 hit must NOT trigger protected triage."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    engine = _StubDecisionEngine(
        DecisionResult(
            category_id=routine["category_id"],
            confidence=0.93,
            top2_candidates=[CandidateScore(routine["category_id"], 0.93, False)],
            all_probabilities={routine["category_id"]: 0.93},
            urgency="LOW",
            urgency_confidence=0.9,
            sentiment="CALM",
            affected_scope="STREET_OR_BUILDING",
            missing_critical_info=False,
            missing_info_prob=0.05,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub-d01",
            latency_ms=7.0,
            input_tokens=28,
        )
    )
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = _submit(client, "The streetlight near Gandhi Chowk has not been working for three days.")
    assert resp.status_code == 201
    gid = resp.get_json()["grievance_id"]
    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["category_id"] == routine["category_id"]
    assert off["department_id"] == routine["responsible_department_id"]
    assert off["sensitive"] == 0
    assert off["identity_hiding"] == 0
    assert "PROTECTED_TRIAGE_HOLD" not in (off["policy_rule_applied"] or "")


@pytest.mark.parametrize("csv_dir", [None, UNSEEN_COLLEGE_CSV_DIR])
def test_d01_officer_completion_never_downgrades_protected_flags(
    tmp_path: Path, csv_dir: Path | None
) -> None:
    """Completing manual triage on a held sensitive case with any category must keep sensitive=1 and identity_hiding=1."""
    settings = _isolated_settings(tmp_path, csv_dir=csv_dir)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    engine = _StubDecisionEngine(
        DecisionResult(
            category_id=routine["category_id"],
            confidence=0.22,
            top2_candidates=[CandidateScore(routine["category_id"], 0.22, False)],
            all_probabilities={routine["category_id"]: 0.22},
            urgency="HIGH",
            urgency_confidence=0.6,
            sentiment="DISTRESSED",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.1,
            model="stub-d01",
            latency_ms=8.0,
            input_tokens=30,
        )
    )
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = _submit(client, "Officer demanded a bribe and threatened to block my application.")
    assert resp.status_code == 201
    gid = resp.get_json()["grievance_id"]

    completed = client.patch(
        f"/api/grievances/{gid}/assign",
        headers=OFFICER_HEADER,
        json={"category_id": routine["category_id"], "department_id": routine["responsible_department_id"]},
    )
    assert completed.status_code == 200
    body = completed.get_json()
    assert body["sensitive"] == 1
    assert body["identity_hiding"] == 1
    assert body["raw_text"] == "[IDENTITY_HIDDEN]"
