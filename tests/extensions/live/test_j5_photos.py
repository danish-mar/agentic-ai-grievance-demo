from __future__ import annotations

import io
from pathlib import Path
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


def _submit_c001_v4(live_app: dict[str, Any]) -> tuple[str, str]:
    live_app["activate"]("V4")
    live_app["engine"].next_category_id = "C001"
    live_app["engine"].next_confidence = 0.94
    r = live_app["client"].post(
        "/api/grievances",
        json={
            "raw_text": "Pothole near station road.",
            "normalized_english": "Pothole near station road.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Station Road",
        },
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    b = r.get_json()
    return b["grievance_id"], b["access_token"]


def _upload_pair(
    client, officer: dict[str, str], gid: str, b_bytes: bytes, a_bytes: bytes, b_name: str = "before.png", a_name: str = "after.png"
) -> dict[str, Any]:
    r = client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=officer,
        data={
            "before_photo": (io.BytesIO(b_bytes), b_name),
            "after_photo": (io.BytesIO(a_bytes), a_name),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()


def test_officer_sees_both_photos(live_app: dict[str, Any]) -> None:
    """T1: Upload two photos, fetch both as officer, get identical bytes with image content type."""
    gid, _ = _submit_c001_v4(live_app)
    b_bytes = _make_photo("before")
    a_bytes = _make_photo("after")
    sub = _upload_pair(live_app["client"], live_app["officer"], gid, b_bytes, a_bytes)
    sub_id = sub["submission_id"]

    r_b = live_app["client"].get(
        f"/api/operations/evidence/{sub_id}/photo/before", headers=live_app["officer"]
    )
    r_a = live_app["client"].get(
        f"/api/operations/evidence/{sub_id}/photo/after", headers=live_app["officer"]
    )
    assert r_b.status_code == 200
    assert r_a.status_code == 200
    assert r_b.content_type.startswith("image/")
    assert r_a.content_type.startswith("image/")
    assert r_b.data == b_bytes
    assert r_a.data == a_bytes


def test_photo_needs_officer(live_app: dict[str, Any]) -> None:
    """T2: Photo route returns 401 with no token and with a citizen ticket token."""
    gid, cit_token = _submit_c001_v4(live_app)
    sub = _upload_pair(live_app["client"], live_app["officer"], gid, _make_photo("before"), _make_photo("after"))
    url = f"/api/operations/evidence/{sub['submission_id']}/photo/before"

    assert live_app["client"].get(url).status_code == 401
    assert live_app["client"].get(url, headers={"X-Ticket-Token": cit_token}).status_code == 401


def test_evil_file_name_is_safe(live_app: dict[str, Any]) -> None:
    """T3: Traversal filename '../../evil.png' works and writes nothing outside EVIDENCE_DIR."""
    gid, _ = _submit_c001_v4(live_app)
    ev_dir = Path(live_app["settings"].evidence_dir).resolve()
    sub = _upload_pair(
        live_app["client"],
        live_app["officer"],
        gid,
        _make_photo("before"),
        _make_photo("after"),
        b_name="../../evil.png",
        a_name="../bad.png",
    )
    assert sub["submission_id"]
    assert not (ev_dir.parent.parent / "evil.png").exists()
    assert not (ev_dir.parent / "bad.png").exists()
    # Every stored file must live directly inside EVIDENCE_DIR with no traversal.
    stored = list(ev_dir.iterdir())
    assert len(stored) >= 2
    for p in stored:
        assert p.resolve().parent == ev_dir
        assert "evil" not in p.name
        assert "bad" not in p.name


def test_failed_save_leaves_no_file(live_app: dict[str, Any], monkeypatch) -> None:
    """T4: If DB insert fails during evidence upload, neither DB row nor photo files remain."""
    gid, _ = _submit_c001_v4(live_app)
    app = live_app["app"]
    db = app.extensions["axiom_ext_ctx"].db
    ev_dir = Path(live_app["settings"].evidence_dir)
    before_files = set(ev_dir.iterdir()) if ev_dir.exists() else set()

    orig_execute = db.conn.execute

    class _FailInsertConn:
        def execute(self, sql: str, params=()):
            if "INSERT INTO evidence_submissions" in sql:
                raise RuntimeError("Simulated DB insert failure")
            return orig_execute(sql, params)

        def __getattr__(self, name: str):
            return getattr(db.conn, name)

    monkeypatch.setattr(db, "conn", _FailInsertConn())
    r = live_app["client"].post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=live_app["officer"],
        data={
            "before_photo": (io.BytesIO(_make_photo("before")), "before.png"),
            "after_photo": (io.BytesIO(_make_photo("after")), "after.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 500
    monkeypatch.setattr(db, "conn", orig_execute.__self__ if hasattr(orig_execute, "__self__") else db.conn)

    after_files = set(ev_dir.iterdir()) if ev_dir.exists() else set()
    assert after_files == before_files
    assert db.conn.execute("SELECT COUNT(*) FROM evidence_submissions WHERE grievance_id = ?", (gid,)).fetchone()[0] == 0


def test_bad_photo_requests(live_app: dict[str, Any]) -> None:
    """T5: Unknown submission ID and invalid side ('other') both return 404."""
    gid, _ = _submit_c001_v4(live_app)
    sub = _upload_pair(live_app["client"], live_app["officer"], gid, _make_photo("before"), _make_photo("after"))

    assert (
        live_app["client"].get(
            "/api/operations/evidence/EVD-DOES-NOT-EXIST/photo/before",
            headers=live_app["officer"],
        ).status_code
        == 404
    )
    assert (
        live_app["client"].get(
            f"/api/operations/evidence/{sub['submission_id']}/photo/other",
            headers=live_app["officer"],
        ).status_code
        == 404
    )


def test_old_evidence_without_file(live_app: dict[str, Any]) -> None:
    """T6: Pre-J5 evidence row with no saved file path returns 404 with clear message (not 500)."""
    gid, _ = _submit_c001_v4(live_app)
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    db.conn.execute(
        """
        INSERT INTO evidence_submissions (
            submission_id, grievance_id, evidence_mode, work_note,
            assessment, reasons_json, review_status, submitted_by, created_at
        ) VALUES ('EVD-OLD-001', ?, 'before_after', NULL, 'uncertain', '[]', 'PENDING_REVIEW', 'priya', '2026-12-29T00:00:00+00:00')
        """,
        (gid,),
    )
    db.conn.commit()

    r = live_app["client"].get(
        "/api/operations/evidence/EVD-OLD-001/photo/before",
        headers=live_app["officer"],
    )
    assert r.status_code == 404
    assert r.get_json().get("error")
