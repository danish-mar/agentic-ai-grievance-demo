from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.web import create_app

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"
OFFICER_HEADER = {"X-Officer-Token": "test-officer-secret"}


def _isolated_settings(tmp_path: Path) -> Settings:
    base = Settings.from_env()
    chosen = (
        base.csv_dir if all((base.csv_dir / n).is_file() for n in REQUIRED_CSVS) else UNSEEN_COLLEGE_CSV_DIR
    )
    return replace(
        base,
        csv_dir=chosen,
        db_path=tmp_path / "lowconf_test.db",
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
    )


def _pick_routine_cat(cats: list[dict]) -> dict:
    for c in cats:
        if not c["sensitive"] and not c["identity_hiding"]:
            return c
    raise AssertionError("No routine category found")


class _StubEngine:
    MODEL_NAME = "stub-lowconf"

    def __init__(self, category_id: str, confidence: float) -> None:
        self._res = DecisionResult(
            category_id=category_id,
            confidence=confidence,
            top2_candidates=[CandidateScore(category_id, confidence, False)],
            all_probabilities={category_id: confidence},
            urgency="MEDIUM",
            urgency_confidence=0.6,
            sentiment="NEUTRAL",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub-lowconf",
            latency_ms=5.0,
            input_tokens=30,
        )

    def evaluate(self, _text: str) -> DecisionResult:
        return self._res


def _submit(client, text: str):
    return client.post(
        "/api/grievances",
        json={
            "raw_text": text,
            "normalized_english": text,
            "language": "en",
            "broad_location_taluka": "Bhokar",
            "broad_location_locality": "Bus Stand",
        },
    )


def test_default_thresholds_keep_080_and_add_050_protective_floor(monkeypatch) -> None:
    monkeypatch.delenv("CONFIDENCE_THRESHOLD", raising=False)
    monkeypatch.delenv("PROTECTED_TRIAGE_CONF_FLOOR", raising=False)
    s = Settings.from_env()
    assert s.confidence_threshold == 0.80
    assert s.protected_triage_conf_floor == 0.50


def test_below_50_percent_ordinary_complaint_held_without_sensitive_flag(tmp_path: Path) -> None:
    """Leftover fix 1: an ordinary low-confidence (<50%) complaint stays held without
    departmental dispatch, but is NOT falsely marked sensitive=1 when no safety signal fired."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"], 0.49))
    client = app.test_client()
    r = _submit(client, "Water supply timing issue near market lane.")
    assert r.status_code == 201
    cit = r.get_json()
    gid = cit["grievance_id"]

    assert cit["decision"] == "HUMAN_REVIEW"
    assert cit["triage_pending"] is True
    assert cit["category"] is None
    assert cit["department"] is None

    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert off["sensitive"] == 0
    assert off["identity_hiding"] == 0
    assert "LOW_CONFIDENCE_PROTECTED_HOLD" in off["policy_rule_applied"]
    assert any(a["action"] == "ROUTE_PROTECTED_TRIAGE" and routine["category_id"] in a["reasoning"] for a in off["audit_logs"])
    wos = [w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []


def test_below_50_percent_real_safety_phrase_held_and_marked_sensitive(tmp_path: Path) -> None:
    """Leftover fix 2: 'touching girls inappropriately' now fires the safety screen
    and MUST stay held with sensitive=1 and identity_hiding=1."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"], 0.49))
    client = app.test_client()
    r = _submit(client, "A man is touching girls inappropriately on the bus.")
    assert r.status_code == 201
    gid = r.get_json()["grievance_id"]

    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]
    assert "LOW_CONFIDENCE_PROTECTED_HOLD" in off["policy_rule_applied"]
    wos = [w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []


def test_50_to_79_percent_confidence_stays_normal_human_review_with_routing(tmp_path: Path) -> None:
    for conf in (0.50, 0.79):
        sub_dir = tmp_path / f"conf_{int(conf * 100)}"
        sub_dir.mkdir()
        settings = _isolated_settings(sub_dir)
        seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
        seed_db.seed_from_csvs(settings.csv_dir)
        routine = _pick_routine_cat(seed_db.get_categories())
        seed_db.close()

        app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"], conf))
        client = app.test_client()
        r = _submit(client, "Water pipeline leak near market lane.")
        assert r.status_code == 201
        gid = r.get_json()["grievance_id"]

        off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
        assert off["review_queue"] == "HUMAN_REVIEW"
        assert off["category_id"] == routine["category_id"]
        assert off["department_id"] == routine["responsible_department_id"]
        assert "LOW_CONFIDENCE_PROTECTED_HOLD" not in off["policy_rule_applied"]


def test_high_confidence_with_sensitive_signal_stays_protected(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"], 0.95))
    client = app.test_client()
    r = _submit(client, "Someone is harassing students near the bus stop.")
    assert r.status_code == 201
    gid = r.get_json()["grievance_id"]

    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]
    assert "LOW_CONFIDENCE_PROTECTED_HOLD" not in off["policy_rule_applied"]
