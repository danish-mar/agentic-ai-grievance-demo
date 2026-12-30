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
from demo_zero.web import create_app

OFFICER_TOKEN = "test-officer-tok"
OFFICER_HEADERS = {"X-Officer-Token": OFFICER_TOKEN}
REVIEWER_TOKEN = "test-reviewer-tok"
REVIEWER_HEADERS = {"X-Officer-Token": REVIEWER_TOKEN}


def _resolve_csv_dir() -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    for cand in (
        repo_root / "tests" / "data" / "municipal_csvs",
        repo_root.parent / "docs" / "mock_csvs",
        repo_root / "docs" / "mock_csvs",
        repo_root / "data",
    ):
        if all((cand / name).is_file() for name in REQUIRED_CSVS):
            return cand
    pytest.fail("Mock CSV pack not found.")


class _StubEngine:
    MODEL_NAME = "stub-j1"

    def __init__(self, category_id: str, confidence: float = 0.94) -> None:
        self.category_id = category_id
        self.confidence = confidence

    def evaluate(self, _text: str) -> DecisionResult:
        return DecisionResult(
            category_id=self.category_id,
            confidence=self.confidence,
            top2_candidates=[CandidateScore(self.category_id, self.confidence, False)],
            all_probabilities={self.category_id: self.confidence},
            urgency="MEDIUM",
            urgency_confidence=0.9,
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.1,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub-j1",
            latency_ms=1.0,
            input_tokens=20,
        )


def _settings(tmp_path: Path) -> Settings:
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
        officer_tokens={"priya": OFFICER_TOKEN, "arjun": REVIEWER_TOKEN},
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
        db_path=tmp_path / "j1.db",
        database_url="",
        qdrant_url="",
        enable_ext_03_dept_dependencies=True,
        enable_ext_04_field_verification=True,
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


def _create_app_and_ticket(tmp_path: Path, *, sensitive: bool = False):
    settings = _settings(tmp_path)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    cats = seed_db.get_categories()
    chosen = (
        next(c for c in cats if c["sensitive"])
        if sensitive
        else next(c for c in cats if not c["sensitive"] and not c["identity_hiding"])
    )
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(chosen["category_id"]))
    client = app.test_client()
    text = (
        "Harassment complaint near bus stop."
        if sensitive
        else "Minor pothole near station gate."
    )
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": text,
            "normalized_english": text,
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Station Gate",
        },
    )
    assert r.status_code == 201
    body = r.get_json()
    return app, client, body["grievance_id"], body["access_token"], chosen


def _confirm_headers(token: str) -> dict[str, str]:
    return {"X-Ticket-Token": token}


def test_citizen_confirms_auto_ticket(tmp_path: Path) -> None:
    """T1: AUTO_RESOLVED ticket needs no evidence when citizen confirms."""
    app, client, gid, token, _ = _create_app_and_ticket(tmp_path, sensitive=False)
    db = app.extensions["axiom_ext_ctx"].db
    db.conn.execute(
        "UPDATE grievances SET status = 'Pending Citizen Confirmation', review_queue = 'AUTO_RESOLVED' WHERE grievance_id = ?",
        (gid,),
    )
    db.conn.commit()

    r = client.post(f"/api/grievances/{gid}/confirm", headers=_confirm_headers(token))
    assert r.status_code == 200
    assert r.get_json()["status"] == "Closed"


def test_unfinished_task_gives_409(tmp_path: Path) -> None:
    """T2: unfinished required task blocks citizen confirm with HTTP 409 and plain message."""
    app, client, gid, token, cat = _create_app_and_ticket(tmp_path, sensitive=False)
    db = app.extensions["axiom_ext_ctx"].db
    db.conn.execute(
        "UPDATE grievances SET status = 'Pending Citizen Confirmation', review_queue = 'AUTO_RESOLVED' WHERE grievance_id = ?",
        (gid,),
    )
    db.conn.commit()

    t_res = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Pipe repair", "department_id": cat["responsible_department_id"], "required": True},
    )
    assert t_res.status_code == 201

    r = client.post(f"/api/grievances/{gid}/confirm", headers=_confirm_headers(token))
    assert r.status_code == 409
    assert r.get_json()["error"] == "An officer still needs to finish work on this ticket."
    assert db.get_grievance(gid)["status"] == "Pending Citizen Confirmation"


def test_officer_ticket_needs_evidence(tmp_path: Path) -> None:
    """T3: human-reviewed ticket without evidence returns 409 on citizen confirm."""
    app, client, gid, token, _ = _create_app_and_ticket(tmp_path, sensitive=True)
    app.extensions["axiom_ext_ctx"].registry.resolve_policy = lambda cid, taluka="": PolicyResolution(
        category_id=cid,
        taluka=taluka,
        policy_version="V4",
        evidence_mode="before_after",
        evidence_required=True,
    )
    db = app.extensions["axiom_ext_ctx"].db

    off = client.patch(
        f"/api/grievances/{gid}/status",
        headers=OFFICER_HEADERS,
        json={"status": "Pending Citizen Confirmation", "resolution_text": "Handled by officer."},
    )
    assert off.status_code == 200

    r = client.post(f"/api/grievances/{gid}/confirm", headers=_confirm_headers(token))
    assert r.status_code == 409
    assert r.get_json()["error"] == "An officer still needs to finish work on this ticket."
    assert db.get_grievance(gid)["status"] == "Pending Citizen Confirmation"


def test_officer_ticket_with_evidence_closes(tmp_path: Path) -> None:
    """T4: human-reviewed ticket with approved evidence closes cleanly on citizen confirm."""
    app, client, gid, token, _ = _create_app_and_ticket(tmp_path, sensitive=True)
    off = client.patch(
        f"/api/grievances/{gid}/status",
        headers=OFFICER_HEADERS,
        json={"status": "Pending Citizen Confirmation", "resolution_text": "Handled by officer."},
    )
    assert off.status_code == 200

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
    sub_id = ev.get_json()["submission_id"]
    rev = client.post(
        f"/api/operations/evidence/{sub_id}/review",
        headers=REVIEWER_HEADERS,
        json={"decision": "APPROVED", "note": "Verified."},
    )
    assert rev.status_code == 200

    r = client.post(f"/api/grievances/{gid}/confirm", headers=_confirm_headers(token))
    assert r.status_code == 200
    assert r.get_json()["status"] == "Closed"


def test_citizen_message_has_no_ids(tmp_path: Path) -> None:
    """T5: citizen 409 message never leaks TSK- or EVD- IDs."""
    app, client, gid, token, cat = _create_app_and_ticket(tmp_path, sensitive=False)
    db = app.extensions["axiom_ext_ctx"].db
    db.conn.execute(
        "UPDATE grievances SET status = 'Pending Citizen Confirmation', review_queue = 'AUTO_RESOLVED' WHERE grievance_id = ?",
        (gid,),
    )
    db.conn.commit()
    client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Pipe repair", "department_id": cat["responsible_department_id"], "required": True},
    )

    r = client.post(f"/api/grievances/{gid}/confirm", headers=_confirm_headers(token))
    assert r.status_code == 409
    msg = r.get_json()["error"]
    assert "TSK-" not in msg
    assert "EVD-" not in msg


def test_officer_sees_full_reason(tmp_path: Path) -> None:
    """T6: Guard — officer closing with an unfinished task gets 400 naming the task ID."""
    _, client, gid, _, cat = _create_app_and_ticket(tmp_path, sensitive=False)
    task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Required job", "department_id": cat["responsible_department_id"], "required": True},
    ).get_json()

    r = client.patch(
        f"/api/grievances/{gid}/status",
        headers=OFFICER_HEADERS,
        json={"status": "Resolved", "resolution_text": "Attempt early close."},
    )
    assert r.status_code == 400
    assert task["task_id"] in r.get_json()["error"]


def test_wrong_token_refused(tmp_path: Path) -> None:
    """T7: Guard — confirm with another ticket's token is refused and ticket is unchanged."""
    app, client, gid, _, _ = _create_app_and_ticket(tmp_path, sensitive=False)
    r2 = client.post(
        "/api/grievances",
        json={
            "raw_text": "Another streetlight out.",
            "normalized_english": "Another streetlight out.",
            "language": "en",
            "broad_location_taluka": "Bhokar",
            "broad_location_locality": "Market",
        },
    )
    other_token = r2.get_json()["access_token"]
    db = app.extensions["axiom_ext_ctx"].db
    db.conn.execute(
        "UPDATE grievances SET status = 'Pending Citizen Confirmation', review_queue = 'AUTO_RESOLVED' WHERE grievance_id = ?",
        (gid,),
    )
    db.conn.commit()

    r = client.post(f"/api/grievances/{gid}/confirm", headers=_confirm_headers(other_token))
    assert r.status_code in {401, 403}
    assert db.get_grievance(gid)["status"] == "Pending Citizen Confirmation"
