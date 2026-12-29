from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import DecisionResult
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
        db_path=tmp_path / "f03_test.db",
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


class _OutageEngine:
    MODEL_NAME = "stub-outage"

    def evaluate(self, _text: str) -> DecisionResult:
        raise TimeoutError("classifier down")


def _create_unclassified(client) -> tuple[str, str]:
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": "Streetlight out near bus stand.",
            "normalized_english": "Streetlight out near bus stand.",
            "language": "en",
            "broad_location_taluka": "Bhokar",
            "broad_location_locality": "Bus Stand",
        },
    )
    assert r.status_code == 201
    data = r.get_json()
    return data["grievance_id"], data["access_token"]


@pytest.mark.parametrize("target_status", ["Pending Citizen Confirmation", "Resolved", "Closed"])
def test_f03_unclassified_ticket_cannot_be_resolved_closed_or_pending_confirmation(
    tmp_path: Path, target_status: str
) -> None:
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_OutageEngine())
    client = app.test_client()
    gid, _tok = _create_unclassified(client)

    off = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off["unclassified"] is True
    assert off["allowed_officer_transitions"] == []

    r = client.patch(
        f"/api/grievances/{gid}/status",
        headers=OFFICER_HEADER,
        json={"status": target_status, "resolution_text": "Attempted premature close."},
    )
    assert r.status_code == 409

    after = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert after["status"] == "In Progress"
    assert after["category_id"] is None
    assert after["department_id"] is None


@pytest.mark.parametrize("legacy_status", ["Resolved", "Closed", "Pending Citizen Confirmation"])
def test_f03_legacy_inconsistent_unclassified_ticket_can_be_disputed_without_crash(
    tmp_path: Path, legacy_status: str
) -> None:
    """An already-existing unclassified ticket stuck in Resolved/Closed/Pending Citizen Confirmation
    must allow citizen dispute without crashing on NULL work_orders.department_id."""
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_OutageEngine())
    client = app.test_client()
    gid, tok = _create_unclassified(client)

    db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    try:
        db.conn.execute(
            "UPDATE grievances SET status = ?, resolution_date = '2026-12-29', resolved_at = '2026-12-29T00:00:00+00:00' WHERE grievance_id = ?",
            (legacy_status, gid),
        )
        db.conn.commit()
    finally:
        db.close()

    # Officer view exposes only safe 'In Progress' reopen transition.
    off_before = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off_before["allowed_officer_transitions"] == ["In Progress"]

    r = client.post(
        f"/api/grievances/{gid}/dispute",
        headers={"X-Ticket-Token": tok},
        json={"reason": "Issue is still unresolved."},
    )
    assert r.status_code == 200
    body = r.get_json()
    assert body["status"] == "In Progress"
    assert body["disputed"] == 1
    assert body["resolution_date"] is None
    assert body["resolved_at"] is None

    off_after = client.get(f"/api/grievances/{gid}", headers=OFFICER_HEADER).get_json()
    assert off_after["review_queue"] == "HUMAN_REVIEW"
    assert any(a["action"] == "DISPUTE_REOPEN" for a in off_after["audit_logs"])
    wos = [w for w in client.get("/api/console/work-orders", headers=OFFICER_HEADER).get_json()["items"] if w["grievance_id"] == gid]
    assert wos == []


def test_f03_officer_can_resolve_after_completing_manual_triage(tmp_path: Path) -> None:
    settings = _isolated_settings(tmp_path)
    app = create_app(settings=settings, decision_engine_override=_OutageEngine())
    client = app.test_client()
    gid, _tok = _create_unclassified(client)

    cat = client.get("/api/categories").get_json()["items"][0]
    r_triage = client.patch(
        f"/api/grievances/{gid}/assign",
        headers=OFFICER_HEADER,
        json={"category_id": cat["category_id"], "department_id": cat["responsible_department_id"]},
    )
    assert r_triage.status_code == 200
    assert "Resolved" in r_triage.get_json()["allowed_officer_transitions"]

    r_res = client.patch(
        f"/api/grievances/{gid}/status",
        headers=OFFICER_HEADER,
        json={"status": "Resolved", "resolution_text": "Fixed after triage."},
    )
    assert r_res.status_code == 200
    assert r_res.get_json()["status"] == "Resolved"
