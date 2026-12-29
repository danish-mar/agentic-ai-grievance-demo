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


def _isolated_settings(tmp_path: Path, *, csv_dir: Path | None = None) -> Settings:
    base = Settings.from_env()
    chosen = csv_dir if csv_dir is not None else (
        base.csv_dir if all((base.csv_dir / n).is_file() for n in REQUIRED_CSVS) else UNSEEN_COLLEGE_CSV_DIR
    )
    return replace(
        base,
        csv_dir=chosen,
        db_path=tmp_path / "d08_test.db",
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


class _RecordingEngine:
    MODEL_NAME = "stub-d08-engine"

    def __init__(self, category_id: str) -> None:
        self.category_id = category_id
        self.seen_inputs: list[str] = []

    def evaluate(self, complaint_input: str) -> DecisionResult:
        self.seen_inputs.append(complaint_input)
        return DecisionResult(
            category_id=self.category_id,
            confidence=0.92,
            top2_candidates=[CandidateScore(self.category_id, 0.92, False)],
            all_probabilities={self.category_id: 0.92},
            urgency="MEDIUM",
            urgency_confidence=0.8,
            sentiment="CALM",
            affected_scope="STREET_OR_BUILDING",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model=self.MODEL_NAME,
            latency_ms=5.0,
            input_tokens=20,
        )


def _pick_routine_cat(cats: list[dict]) -> dict:
    for c in cats:
        if not c["sensitive"] and not c["identity_hiding"]:
            return c
    return cats[0]


def test_d08_edited_draft_excludes_stale_raw_text_and_rebuilds_summary(tmp_path: Path) -> None:
    """Reproduces E2E-EDIT: when citizen corrects Loha streetlight draft to a leaking water pipeline,
    classifier input, RAG query, and summary must reflect the correction without stale streetlight text."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    engine = _RecordingEngine(routine["category_id"])
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = client.post(
        "/api/grievances",
        json={
            "raw_text": "Streetlight is off near the market in Loha",
            "normalized_english": "Water pipeline is leaking near the market in Loha",
            "original_normalized_english": "Streetlight is off near the market in Loha",
            "language": "en",
            "broad_location_taluka": "Loha",
            "original_broad_location_taluka": "Loha",
            "broad_location_locality": "Market",
            "original_broad_location_locality": "Market",
            "draft_edited": True,
            "ai_summary": "Streetlight is off near the market in Loha",
            "intake_model": "stub",
            "intake_ms": 3.0,
        },
    )
    assert resp.status_code == 201
    out = resp.get_json()

    assert len(engine.seen_inputs) == 1
    assert "Water pipeline is leaking" in engine.seen_inputs[0]
    assert "Streetlight" not in engine.seen_inputs[0]
    assert "Original user message" not in engine.seen_inputs[0]
    assert "Water pipeline is leaking" in out["ai_summary"]
    assert "Streetlight" not in out["ai_summary"]

    off = client.get(f"/api/grievances/{out['grievance_id']}", headers=OFFICER_HEADER).get_json()
    assert any("DraftEdited=True" in a["reasoning"] for a in off["audit_logs"])


def test_d08_location_only_edit_updates_location_and_summary(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    engine = _RecordingEngine(routine["category_id"])
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = client.post(
        "/api/grievances",
        json={
            "raw_text": "Garbage pile near bus stand",
            "normalized_english": "Garbage pile near bus stand",
            "original_normalized_english": "Garbage pile near bus stand",
            "language": "en",
            "broad_location_taluka": "Kinwat",
            "original_broad_location_taluka": "Bhokar",
            "broad_location_locality": "Station Chowk",
            "original_broad_location_locality": "Main Market",
            "draft_edited": True,
            "ai_summary": "Garbage pile near Main Market, Bhokar",
            "intake_model": "stub",
            "intake_ms": 2.0,
        },
    )
    assert resp.status_code == 201
    out = resp.get_json()
    assert "Kinwat" in engine.seen_inputs[0]
    assert "Station Chowk" in engine.seen_inputs[0]
    assert "Bhokar" not in engine.seen_inputs[0]
    assert "Kinwat" in out["ai_summary"]
    assert "Bhokar" not in out["ai_summary"]

    off = client.get(f"/api/grievances/{out['grievance_id']}", headers=OFFICER_HEADER).get_json()
    assert off["broad_location_taluka"] == "Kinwat"
    assert off["broad_location_locality"] == "Station Chowk"


def test_d08_unedited_multilingual_draft_still_preserves_original_tone_context(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    engine = _RecordingEngine(routine["category_id"])
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = client.post(
        "/api/grievances",
        json={
            "raw_text": "पथदिवा बंद आहे",
            "normalized_english": "Streetlight is off",
            "language": "mr",
            "broad_location_taluka": "Bhokar",
            "broad_location_locality": "Station Road",
            "ai_summary": "Streetlight is off in Bhokar",
            "intake_model": "stub",
            "intake_ms": 3.0,
        },
    )
    assert resp.status_code == 201
    assert "Streetlight is off" in engine.seen_inputs[0]
    assert "पथदिवा बंद आहे" in engine.seen_inputs[0]
    assert "Bhokar" in engine.seen_inputs[0]


def test_d08_safety_screen_still_catches_sensitive_raw_text_after_edit(tmp_path: Path) -> None:
    """Citizen editing a harassment complaint to look routine must NOT bypass sensitive screening."""
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    engine = _RecordingEngine(routine["category_id"])
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()

    resp = client.post(
        "/api/grievances",
        json={
            "raw_text": "Officer demanded a bribe and threatened me at tehsil office.",
            "normalized_english": "Streetlight is off near tehsil office.",
            "original_normalized_english": "Officer demanded a bribe and threatened me at tehsil office.",
            "language": "en",
            "broad_location_taluka": "Bhokar",
            "broad_location_locality": "Tehsil Office",
            "draft_edited": True,
            "intake_model": "stub",
            "intake_ms": 3.0,
        },
    )
    assert resp.status_code == 201
    out = resp.get_json()
    assert out["decision"] == "HUMAN_REVIEW"
    assert out["category"] is None
    assert out["department"] is None

    off = client.get(f"/api/grievances/{out['grievance_id']}", headers=OFFICER_HEADER).get_json()
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert "MULTILINGUAL_TERM_SCREEN" in off["policy_rule_applied"]
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]


def test_d08_index_html_tracks_original_draft_and_rebuilds_summary() -> None:
    html = (Path(__file__).parents[1] / "src/demo_zero/templates/index.html").read_text(encoding="utf-8")
    assert "_orig_norm" in html
    assert "draft_edited: draftEdited" in html
    assert "original_normalized_english: origNorm" in html
    assert "original_broad_location_taluka: origTaluka" in html
    assert "original_broad_location_locality: origLocality" in html
