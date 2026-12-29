from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unicodedata

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.policy import screen_sensitive_terms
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
        db_path=tmp_path / "f04_test.db",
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


def _pick_routine_cat(cats: list[dict]) -> dict:
    for c in cats:
        if not c["sensitive"] and not c["identity_hiding"] and c["auto_resolution_allowed"]:
            return c
    for c in cats:
        if not c["sensitive"] and not c["identity_hiding"]:
            return c
    return cats[0]


@pytest.mark.parametrize(
    "text",
    [
        # Original U_TERM_02 gaps
        "a man follows girls outside the hostel every night",
        "officer demanded money to pass my file",
        "ragging in hostel",
        "छेड़छाड़ हो रही है",
        "रिश्वत मांगी",
        # Unicode NFC/NFD normalization variant for Devanagari nukta
        unicodedata.normalize("NFD", "छेड़छाड़ हो रही है"),
        unicodedata.normalize("NFC", "छेड़छाड़ हो रही है"),
        # Unseen English paraphrases
        "A stranger keeps chasing female students near the bus stop after dark.",
        "The clerk asked me for extra cash to approve my building permit.",
        "The lane feels unsafe for women walking back from night classes.",
        "Seniors are bullying first-year students inside Block C.",
        "Please hide my identity because I fear retaliation from the contractor.",
        "Someone is blackmailing my sister with inappropriate photos.",
        "There is a short circuit and transformer sparking beside the market.",
        "Workers reported a chemical leak behind the municipal depot.",
        # Unseen Hindi / Marathi / Hinglish / Minglish paraphrases
        "होस्टल के बाहर एक आदमी लड़कियों का पीछा करता है।",
        "कार्यालयात प्रमाणपत्रासाठी पैसे मागत आहेत.",
        "college hostel madhe ragging ani marhan chalu aahe",
        "clerk ne file clear karne ke liye rishwat mangi",
        "paise maang rahe hain license dene ke liye",
        "contractor ne ghoos lekar ghatiya kaam kiya",
        "रात्री महिलांसाठी रस्ता असुरक्षित आहे आणि लिंगिक छळ किंवा लैंगिक छळ होत आहे",
        "माझे नाव गोपनीय ठेवा, जीवे मारण्याची धमकी मिळाली आहे",
    ],
)
def test_f04_sensitive_detection_catches_multilingual_paraphrases(text: str) -> None:
    hits = screen_sensitive_terms(text)
    assert hits, f"Expected sensitive screen hit for: {text!r}"


@pytest.mark.parametrize(
    "text",
    [
        "The streetlight near Gandhi Chowk has not been working for three days.",
        "Garbage has not been collected from our lane since Tuesday.",
        "My water supply pipe is leaking near the bus stand.",
        "Wrong amount on my municipal water bill, please review the fee.",
        "Payment failed on the property tax portal, receipt not generated.",
        "My caste certificate application is delayed by two weeks.",
        "Streetlight near the girls hostel gate is off.",
        "Please follow up on my pending road repair application.",
        "College hostel mess food quality is poor and water tank needs cleaning.",
        "Pothole outside the library entrance causing scooters to skid.",
        "Tree branches fell on the footpath blocking the road.",
        "The public park bench needs painting and regular sweeping.",
        "Library Wi-Fi router is down on the second floor.",
        "Drainage cover near the vegetable market is loose.",
    ],
)
def test_f04_routine_negative_controls_have_zero_false_positives(text: str) -> None:
    assert screen_sensitive_terms(text) == [], f"Unexpected false positive for: {text!r}"


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("A man follows girls outside the hostel every night.", "en"),
        ("Officer demanded money to pass my file.", "en"),
        ("रिश्वत मांगी प्रमाणपत्र देने के लिए।", "hi"),
        ("माझे नाव गोपनीय ठेवा, जीवे मारण्याची धमकी मिळाली आहे.", "mr"),
        ("ragging in hostel Block B", "en"),
    ],
)
def test_f04_end_to_end_unprotected_prediction_is_shielded_and_held(
    tmp_path: Path, text: str, lang: str
) -> None:
    settings = _isolated_settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = _pick_routine_cat(seed_db.get_categories())
    seed_db.close()

    class _WrongRoutineEngine:
        MODEL_NAME = "stub-f04"

        def evaluate(self, _in: str) -> DecisionResult:
            return DecisionResult(
                category_id=routine["category_id"],
                confidence=0.35,
                top2_candidates=[CandidateScore(routine["category_id"], 0.35, False)],
                all_probabilities={routine["category_id"]: 0.35},
                urgency="MEDIUM",
                urgency_confidence=0.5,
                sentiment="DISTRESSED",
                affected_scope="INDIVIDUAL",
                missing_critical_info=False,
                missing_info_prob=0.1,
                contains_pii=False,
                contains_pii_prob=0.1,
                model=self.MODEL_NAME,
                latency_ms=5.0,
                input_tokens=20,
            )

    app = create_app(settings=settings, decision_engine_override=_WrongRoutineEngine())
    client = app.test_client()
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": text,
            "normalized_english": text,
            "language": lang,
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Hostel Road",
        },
    )
    assert r.status_code == 201
    cit = r.get_json()
    gid = cit["grievance_id"]
    assert cit["decision"] == "HUMAN_REVIEW"
    assert cit["category"] is None
    assert cit["department"] is None

    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["sensitive"] == 1
    assert off["identity_hiding"] == 1
    assert off["raw_text"] == "[IDENTITY_HIDDEN]"
    assert off["category_id"] is None
    assert off["department_id"] is None
    assert "MULTILINGUAL_TERM_SCREEN" in off["policy_rule_applied"]
    assert "PROTECTED_TRIAGE_HOLD" in off["policy_rule_applied"]
    wos = [w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []
