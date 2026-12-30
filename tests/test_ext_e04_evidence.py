from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import PolicyResolution
from demo_zero.extensions.operations.e04 import MAX_PHOTO_BYTES
from demo_zero.web import create_app


def _enable_evidence_policy(app, mode: str) -> None:
    app.extensions["axiom_ext_ctx"].registry.resolve_policy = lambda cid, taluka="": PolicyResolution(
        category_id=cid,
        taluka=taluka,
        policy_version="V4",
        evidence_mode=mode,
        evidence_required=True,
    )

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
    MODEL_NAME = "stub"

    def __init__(self, category_id: str) -> None:
        self.category_id = category_id

    def evaluate(self, _text: str) -> DecisionResult:
        return DecisionResult(
            category_id=self.category_id,
            confidence=0.93,
            top2_candidates=[CandidateScore(self.category_id, 0.93, False)],
            all_probabilities={self.category_id: 0.93},
            urgency="MEDIUM",
            urgency_confidence=0.9,
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub",
            latency_ms=1.0,
            input_tokens=20,
        )


def _settings(tmp_path: Path, *, e04: bool = True) -> Settings:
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
        db_path=tmp_path / "e04.db",
        database_url="",
        qdrant_url="",
        enable_ext_04_field_verification=e04,
    )


def _make_photo(pattern: str, fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", (64, 64), color=(240, 240, 240))
    draw = ImageDraw.Draw(img)
    if pattern == "pothole":
        draw.ellipse((12, 16, 52, 48), fill=(30, 30, 30))
        draw.line((0, 60, 64, 10), fill=(120, 60, 20), width=4)
    elif pattern == "repaired":
        for y in range(0, 64, 8):
            draw.rectangle((0, y, 64, y + 4), fill=(180, 210, 180))
        draw.rectangle((8, 8, 56, 56), outline=(20, 120, 40), width=5)
    elif pattern == "slightly_tweaked_pothole":
        draw.ellipse((12, 16, 52, 48), fill=(32, 32, 32))
        draw.line((0, 60, 64, 10), fill=(122, 62, 22), width=4)
        draw.point((1, 1), fill=(255, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _create_app_and_ticket(tmp_path: Path, *, e04: bool = True):
    settings = _settings(tmp_path, e04=e04)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    routine = next(c for c in seed_db.get_categories() if not c["sensitive"] and not c["identity_hiding"])
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"]))
    client = app.test_client()
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": "Pothole near station gate.",
            "normalized_english": "Pothole near station gate.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Station Gate",
        },
    )
    assert r.status_code == 201
    return app, client, r.get_json()["grievance_id"]


def test_e04_disabled_and_auth_guards(tmp_path: Path) -> None:
    _, client, gid = _create_app_and_ticket(tmp_path, e04=False)
    assert client.get(f"/api/operations/grievances/{gid}/evidence").status_code == 401
    assert client.get(f"/api/operations/grievances/{gid}/evidence", headers=OFFICER_HEADERS).status_code == 404


def test_e04_good_pair_missing_exif_is_uncertain_never_fraud_and_gates_closure(tmp_path: Path) -> None:
    app, client, gid = _create_app_and_ticket(tmp_path, e04=True)
    _enable_evidence_policy(app, "before_after")
    db = app.extensions["axiom_ext_ctx"].db

    # Missing evidence blocks closure.
    with pytest.raises(ValueError, match="Missing required evidence"):
        db.officer_update_status(gid, "Resolved", "No proof yet")

    before_bytes = _make_photo("pothole")
    after_bytes = _make_photo("repaired")
    r = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(before_bytes), "before.png"),
            "after_photo": (io.BytesIO(after_bytes), "after.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201
    sub = r.get_json()
    assert sub["assessment"] == "uncertain"
    assert "fraud" not in str(sub).lower()
    assert sub["review_status"] == "PENDING_REVIEW"

    # Pending review still blocks closure until human officer decides.
    with pytest.raises(ValueError, match="pending human officer review"):
        db.officer_update_status(gid, "Resolved", "Unreviewed")

    # Officer approves -> closure allowed!
    rev = client.post(
        f"/api/operations/evidence/{sub['submission_id']}/review",
        headers=REVIEWER_HEADERS,
        json={"decision": "APPROVED", "note": "Verified on field call."},
    )
    assert rev.status_code == 200
    assert rev.get_json()["review_status"] == "APPROVED"

    closed = db.officer_update_status(gid, "Resolved", "Repair verified")
    assert closed is not None and closed["status"] == "Resolved"


def test_e04_reused_and_similar_photos_flagged_suspicious(tmp_path: Path) -> None:
    _, client, gid1 = _create_app_and_ticket(tmp_path, e04=True)
    r2 = client.post(
        "/api/grievances",
        json={
            "raw_text": "Second pothole on college road.",
            "normalized_english": "Second pothole on college road.",
            "language": "en",
            "broad_location_taluka": "Bhokar",
            "broad_location_locality": "College Road",
        },
    )
    gid2 = r2.get_json()["grievance_id"]

    p1 = _make_photo("pothole")
    p2 = _make_photo("repaired")
    p1_tweaked = _make_photo("slightly_tweaked_pothole")

    # Same before/after on ticket 1 -> suspicious
    same = client.post(
        f"/api/operations/grievances/{gid1}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(p1), "b.png"),
            "after_photo": (io.BytesIO(p1), "a.png"),
        },
        content_type="multipart/form-data",
    )
    assert same.status_code == 201
    assert same.get_json()["assessment"] == "suspicious"
    assert "IDENTICAL_BEFORE_AFTER" in same.get_json()["reasons"]

    # Reusing ticket 1's photo on ticket 2 (exact + similar) -> suspicious
    reused = client.post(
        f"/api/operations/grievances/{gid2}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(p1_tweaked), "b2.png"),
            "after_photo": (io.BytesIO(p2), "a2.png"),
        },
        content_type="multipart/form-data",
    )
    assert reused.status_code == 201
    assert reused.get_json()["assessment"] == "suspicious"
    assert any("SIMILAR_TO_OTHER_TICKET" in x for x in reused.get_json()["reasons"])


def test_e04_rejects_oversized_and_invalid_files(tmp_path: Path) -> None:
    _, client, gid = _create_app_and_ticket(tmp_path, e04=True)

    bad_fmt = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(b"not an image"), "evil.png"),
            "after_photo": (io.BytesIO(_make_photo("repaired")), "a.png"),
        },
        content_type="multipart/form-data",
    )
    assert bad_fmt.status_code == 400

    too_big = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        data={
            "evidence_mode": "before_after",
            "before_photo": (io.BytesIO(b"x" * (MAX_PHOTO_BYTES + 1)), "big.png"),
            "after_photo": (io.BytesIO(_make_photo("repaired")), "a.png"),
        },
        content_type="multipart/form-data",
    )
    assert too_big.status_code == 400


def test_e04_officer_note_and_rejected_review_gate(tmp_path: Path) -> None:
    app, client, gid = _create_app_and_ticket(tmp_path, e04=True)
    _enable_evidence_policy(app, "officer_note")
    db = app.extensions["axiom_ext_ctx"].db

    empty_note = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        json={"evidence_mode": "officer_note", "work_note": "   "},
    )
    assert empty_note.status_code == 400

    ok_note = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=OFFICER_HEADERS,
        json={"evidence_mode": "officer_note", "work_note": "Patched potholes and cleared debris."},
    )
    assert ok_note.status_code == 201
    sub = ok_note.get_json()
    assert sub["assessment"] == "matched"

    rej = client.post(
        f"/api/operations/evidence/{sub['submission_id']}/review",
        headers=REVIEWER_HEADERS,
        json={"decision": "REJECTED", "note": "Need clearer details."},
    )
    assert rej.status_code == 200
    with pytest.raises(ValueError, match="REJECTED"):
        db.officer_update_status(gid, "Resolved", "Trying after reject")
