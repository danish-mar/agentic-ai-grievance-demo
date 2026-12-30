from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Any

from PIL import Image, ImageDraw


def _make_distinct_photo(seed: int) -> bytes:
    img = Image.new("RGB", (64, 64), color=((seed * 37) % 255, (seed * 73) % 255, (seed * 19) % 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((seed % 20, seed % 17, 40 + (seed % 15), 40 + (seed % 12)), fill=(255 - (seed * 11) % 255, 80, 120))
    draw.line((0, seed % 64, 63, (seed * 5) % 64), fill=(255, 255, 255), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FrozenClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now


def _setup_c001(live_app: dict[str, Any]) -> str:
    live_app["activate"]("V4")
    live_app["engine"].next_category_id = "C001"
    live_app["engine"].next_confidence = 0.94
    r = live_app["client"].post(
        "/api/grievances",
        json={
            "raw_text": "Pothole repair evidence ordering test.",
            "normalized_english": "Pothole repair evidence ordering test.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Market",
        },
    )
    assert r.status_code == 201
    return r.get_json()["grievance_id"]


def _upload(client, officer: dict[str, str], gid: str, idx: int) -> str:
    r = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=officer,
        data={
            "before_photo": (io.BytesIO(_make_distinct_photo(idx * 2)), f"b{idx}.png"),
            "after_photo": (io.BytesIO(_make_distinct_photo(idx * 2 + 1)), f"a{idx}.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()["submission_id"]


def test_same_second_keeps_order(live_app: dict[str, Any]) -> None:
    """T1: With frozen clock, 20 uploads are returned in exact upload order."""
    gid = _setup_c001(live_app)
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    db.clock = _FrozenClock()

    uploaded_ids = [_upload(live_app["client"], live_app["officer"], gid, i) for i in range(20)]
    listed = live_app["client"].get(
        f"/api/operations/grievances/{gid}/evidence", headers=live_app["officer"]
    ).get_json()["items"]
    assert [item["submission_id"] for item in listed] == uploaded_ids


def test_old_approval_does_not_count(live_app: dict[str, Any]) -> None:
    """T2: Approving an older upload while a newer one is pending still blocks closing."""
    gid = _setup_c001(live_app)
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    db.clock = _FrozenClock()
    arjun = {"X-Officer-Token": "arjun-token"}

    ids = [_upload(live_app["client"], live_app["officer"], gid, i) for i in range(10)]
    older_id = ids[0]
    rev = live_app["client"].post(
        f"/api/operations/evidence/{older_id}/review",
        headers=arjun,
        json={"decision": "APPROVED", "note": "Approved older upload."},
    )
    assert rev.status_code == 200

    close = live_app["client"].patch(
        f"/api/grievances/{gid}/status",
        headers=live_app["officer"],
        json={"status": "Resolved", "resolution_text": "Try closing with stale approval."},
    )
    assert close.status_code == 400


def test_latest_approval_counts(live_app: dict[str, Any]) -> None:
    """T3: Approving the newest upload allows closing the ticket."""
    gid = _setup_c001(live_app)
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    db.clock = _FrozenClock()
    arjun = {"X-Officer-Token": "arjun-token"}

    ids = [_upload(live_app["client"], live_app["officer"], gid, i) for i in range(10)]
    newest_id = ids[-1]
    rev = live_app["client"].post(
        f"/api/operations/evidence/{newest_id}/review",
        headers=arjun,
        json={"decision": "APPROVED", "note": "Approved newest upload."},
    )
    assert rev.status_code == 200

    close = live_app["client"].patch(
        f"/api/grievances/{gid}/status",
        headers=live_app["officer"],
        json={"status": "Resolved", "resolution_text": "Closed on newest approval."},
    )
    assert close.status_code == 200
    assert close.get_json()["status"] == "Resolved"
