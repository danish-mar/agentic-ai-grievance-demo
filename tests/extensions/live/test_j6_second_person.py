from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from conftest import StandInDecisionEngine, build_policy_payload, make_live_settings
from demo_zero.web import create_app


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


def _make_app(tmp_path: Path, *, senior_officers: tuple[str, ...] = ("meera",)):
    engine = StandInDecisionEngine()
    base = make_live_settings(tmp_path, all_on=True, database_url="")
    settings = replace(
        base,
        officer_tokens={
            "priya": "priya-token",
            "arjun": "arjun-token",
            "meera": "meera-token",
        },
        senior_officers=senior_officers,
    )
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()
    priya = {"X-Officer-Token": "priya-token"}
    arjun = {"X-Officer-Token": "arjun-token"}
    meera = {"X-Officer-Token": "meera-token"}
    resp = client.post(
        "/api/governance/policies/activate", headers=priya, json=build_policy_payload("V4")
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return app, client, engine, priya, arjun, meera


def _submit_c001(client, engine: StandInDecisionEngine) -> str:
    engine.next_category_id = "C001"
    engine.next_confidence = 0.94
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": "Pothole near market.",
            "normalized_english": "Pothole near market.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Market",
        },
    )
    assert r.status_code == 201
    return r.get_json()["grievance_id"]


def _upload_evidence(client, headers: dict[str, str], gid: str) -> str:
    r = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=headers,
        data={
            "before_photo": (io.BytesIO(_make_photo("before")), "before.png"),
            "after_photo": (io.BytesIO(_make_photo("after")), "after.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()["submission_id"]


def _create_frozen_task(client, headers: dict[str, str], gid: str) -> str:
    task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=headers,
        json={"title": "Drain check", "department_id": "D001", "required": True},
    ).get_json()
    tid = task["task_id"]
    r1 = client.post(
        f"/api/operations/tasks/{tid}/transfer",
        headers=headers,
        json={"to_department_id": "D002", "progress_made": False},
    )
    assert r1.status_code == 200
    r2 = client.post(
        f"/api/operations/tasks/{tid}/transfer",
        headers=headers,
        json={"to_department_id": "D001", "progress_made": False},
    )
    assert r2.status_code == 200 and r2.get_json()["loop_detected"] is True
    return tid


def test_uploader_cannot_approve(tmp_path: Path) -> None:
    """T1: Priya uploads evidence and tries to approve it herself -> 403, stays PENDING_REVIEW."""
    _, client, engine, priya, _, _ = _make_app(tmp_path)
    gid = _submit_c001(client, engine)
    sub_id = _upload_evidence(client, priya, gid)

    r = client.post(
        f"/api/operations/evidence/{sub_id}/review",
        headers=priya,
        json={"decision": "APPROVED", "note": "Self approve attempt."},
    )
    assert r.status_code == 403
    items = client.get(f"/api/operations/grievances/{gid}/evidence", headers=priya).get_json()["items"]
    assert items[-1]["review_status"] == "PENDING_REVIEW"


def test_other_officer_can_approve(tmp_path: Path) -> None:
    """T2: Second officer Arjun approves Priya's upload -> 200."""
    _, client, engine, priya, arjun, _ = _make_app(tmp_path)
    gid = _submit_c001(client, engine)
    sub_id = _upload_evidence(client, priya, gid)

    r = client.post(
        f"/api/operations/evidence/{sub_id}/review",
        headers=arjun,
        json={"decision": "APPROVED", "note": "Checked by Arjun."},
    )
    assert r.status_code == 200
    assert r.get_json()["review_status"] == "APPROVED"


def test_normal_officer_cannot_unfreeze(tmp_path: Path) -> None:
    """T3: Normal officer Priya cannot unfreeze a looping task -> 403, stays FROZEN."""
    _, client, engine, priya, _, _ = _make_app(tmp_path)
    gid = _submit_c001(client, engine)
    tid = _create_frozen_task(client, priya, gid)

    r = client.patch(
        f"/api/operations/tasks/{tid}/status",
        headers=priya,
        json={"status": "OPEN", "unfreeze": True},
    )
    assert r.status_code == 403
    tasks = client.get(f"/api/operations/grievances/{gid}/tasks", headers=priya).get_json()["tasks"]
    assert tasks[0]["status"] == "FROZEN"


def test_senior_officer_can_unfreeze(tmp_path: Path) -> None:
    """T4: Senior officer Meera can unfreeze a looping task -> 200."""
    _, client, engine, priya, _, meera = _make_app(tmp_path)
    gid = _submit_c001(client, engine)
    tid = _create_frozen_task(client, priya, gid)

    r = client.patch(
        f"/api/operations/tasks/{tid}/status",
        headers=meera,
        json={"status": "OPEN", "unfreeze": True},
    )
    assert r.status_code == 200
    assert r.get_json()["status"] == "OPEN"


def test_no_senior_list_is_safe(tmp_path: Path) -> None:
    """T5: Empty SENIOR_OFFICERS refuses unfreeze with 403 and clear message about the setting."""
    _, client, engine, priya, _, meera = _make_app(tmp_path, senior_officers=())
    gid = _submit_c001(client, engine)
    tid = _create_frozen_task(client, priya, gid)

    r = client.patch(
        f"/api/operations/tasks/{tid}/status",
        headers=meera,
        json={"status": "OPEN", "unfreeze": True},
    )
    assert r.status_code == 403
    assert "SENIOR_OFFICERS" in r.get_json()["error"]


def test_name_in_request_is_ignored(tmp_path: Path) -> None:
    """T6: Priya sending officer_id='meera' in JSON body is ignored -> 403."""
    _, client, engine, priya, _, _ = _make_app(tmp_path)
    gid = _submit_c001(client, engine)
    tid = _create_frozen_task(client, priya, gid)

    r = client.patch(
        f"/api/operations/tasks/{tid}/status",
        headers=priya,
        json={"status": "OPEN", "unfreeze": True, "officer_id": "meera"},
    )
    assert r.status_code == 403
