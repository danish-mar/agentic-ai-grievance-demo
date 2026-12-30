from __future__ import annotations

import io
from typing import Any

from PIL import Image, ImageDraw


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


def _submit_ticket(live_app: dict[str, Any], category_id: str, taluka: str = "Nanded") -> str:
    live_app["engine"].next_category_id = category_id
    live_app["engine"].next_confidence = 0.94
    r = live_app["client"].post(
        "/api/grievances",
        json={
            "raw_text": f"Civic complaint for {category_id} in {taluka}.",
            "normalized_english": f"Civic complaint for {category_id} in {taluka}.",
            "language": "en",
            "broad_location_taluka": taluka,
            "broad_location_locality": "Market",
        },
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()["grievance_id"]


def test_note_cannot_replace_photos(live_app: dict[str, Any]) -> None:
    """T1: Under V4 C001 (before_after), submitting officer_note returns 400 and saves nothing."""
    live_app["activate"]("V4")
    gid = _submit_ticket(live_app, "C001")
    client = live_app["client"]
    officer = live_app["officer"]

    r = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=officer,
        json={"evidence_mode": "officer_note", "work_note": "Done."},
    )
    assert r.status_code == 400
    listed = client.get(f"/api/operations/grievances/{gid}/evidence", headers=officer).get_json()["items"]
    assert listed == []

    close = client.patch(
        f"/api/grievances/{gid}/status",
        headers=officer,
        json={"status": "Resolved", "resolution_text": "Attempt close."},
    )
    assert close.status_code == 400


def test_photo_ticket_closes_after_approval(live_app: dict[str, Any]) -> None:
    """T2: Under V4 C001, two photos are refused until approved by an officer, then ticket closes."""
    live_app["activate"]("V4")
    gid = _submit_ticket(live_app, "C001")
    client = live_app["client"]
    officer = live_app["officer"]

    ev = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=officer,
        data={
            "before_photo": (io.BytesIO(_make_photo("before")), "before.png"),
            "after_photo": (io.BytesIO(_make_photo("after")), "after.png"),
        },
        content_type="multipart/form-data",
    )
    assert ev.status_code == 201
    sub_id = ev.get_json()["submission_id"]

    # Unapproved photos cannot close.
    blocked = client.patch(
        f"/api/grievances/{gid}/status",
        headers=officer,
        json={"status": "Resolved", "resolution_text": "Unapproved attempt."},
    )
    assert blocked.status_code == 400

    # Second officer approves -> closes cleanly.
    rev = client.post(
        f"/api/operations/evidence/{sub_id}/review",
        headers={"X-Officer-Token": "arjun-token"},
        json={"decision": "APPROVED", "note": "Verified."},
    )
    assert rev.status_code == 200
    closed = client.patch(
        f"/api/grievances/{gid}/status",
        headers=officer,
        json={"status": "Resolved", "resolution_text": "Repair complete."},
    )
    assert closed.status_code == 200
    assert closed.get_json()["status"] == "Resolved"


def test_note_ticket_closes_with_note(live_app: dict[str, Any]) -> None:
    """T3: Under V4 C009 (officer_note), a work note closes with NO second approval needed."""
    live_app["activate"]("V4")
    gid = _submit_ticket(live_app, "C009")
    client = live_app["client"]
    officer = live_app["officer"]

    ev = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=officer,
        json={"work_note": "Replaced faulty streetlight bulb."},
    )
    assert ev.status_code == 201

    closed = client.patch(
        f"/api/grievances/{gid}/status",
        headers=officer,
        json={"status": "Resolved", "resolution_text": "Fixed."},
    )
    assert closed.status_code == 200
    assert closed.get_json()["status"] == "Resolved"


def test_empty_note_refused(live_app: dict[str, Any]) -> None:
    """T4: Under V4 C009 (officer_note), whitespace-only work note returns 400."""
    live_app["activate"]("V4")
    gid = _submit_ticket(live_app, "C009")
    r = live_app["client"].post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=live_app["officer"],
        json={"work_note": "    "},
    )
    assert r.status_code == 400


def test_v2_needs_no_evidence(live_app: dict[str, Any]) -> None:
    """T5: Under V2 C001 (evidence_required=False), closing requires no evidence."""
    live_app["activate"]("V2")
    gid = _submit_ticket(live_app, "C001")
    r = live_app["client"].patch(
        f"/api/grievances/{gid}/status",
        headers=live_app["officer"],
        json={"status": "Resolved", "resolution_text": "Resolved under V2."},
    )
    assert r.status_code == 200
    assert r.get_json()["status"] == "Resolved"


def test_policy_change_applies_to_open_ticket(live_app: dict[str, Any]) -> None:
    """T6: Ticket opened under V2 becomes blocked after activating V4, asking for two photos."""
    live_app["activate"]("V2")
    gid = _submit_ticket(live_app, "C001")
    live_app["activate"]("V4")

    r = live_app["client"].patch(
        f"/api/grievances/{gid}/status",
        headers=live_app["officer"],
        json={"status": "Resolved", "resolution_text": "Try close after V4."},
    )
    assert r.status_code == 400
    msg = r.get_json()["error"].lower()
    assert "photo" in msg or "before_after" in msg
