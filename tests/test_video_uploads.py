from __future__ import annotations

from dataclasses import replace
import io
from pathlib import Path
from typing import Any

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.web import create_app


UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"
OFFICER_HEADER = {"X-Officer-Token": "test-officer-secret"}


class _StubDecisionEngine:
    model_name = "stub-decision"

    def decide(self, *args: Any, **kwargs: Any) -> DecisionResult:
        _ = (args, kwargs)
        return DecisionResult(
            model=self.model_name,
            category_scores=[CandidateScore("COL01", "Water", 0.9)],
            confidence=0.9,
            urgency="Medium",
            priority="Medium",
            sentiment="Neutral",
            sensitive=False,
            identity_hiding=False,
            scope="single_building",
            decision_ms=1.0,
        )


def _has_csv_pack(csv_dir: Path) -> bool:
    return all((csv_dir / name).is_file() for name in REQUIRED_CSVS)


# Minimal valid container headers for magic-byte sniffing.
VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
VALID_MOV = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  " + b"\x00" * 64
VALID_WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04\x42\xf3\x81\x08\x42\x82\x84webm\x42\x87\x81\x04" + b"\x00" * 64
VALID_JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 32
VALID_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32
VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32


def _create_ticket(client: Any) -> tuple[str, str]:
    r = client.post(
        "/api/grievances",
        json={
            "raw_text": "Pothole near the bus stand causing traffic delays.",
            "normalized_english": "Pothole near the bus stand causing traffic delays.",
            "language": "en",
            "broad_location_taluka": "Degloor",
            "broad_location_locality": "Bus Stand",
        },
    )
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    return body["grievance_id"], body["access_token"]


@pytest.fixture
def video_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    video_dir = tmp_path / "video_uploads"
    monkeypatch.setenv("VIDEO_DIR", str(video_dir))
    monkeypatch.setenv("MAX_VIDEO_BYTES", str(2048))
    monkeypatch.setenv("OFFICER_API_TOKEN", "test-officer-secret")
    base = Settings.from_env()
    csv_dir = base.csv_dir if _has_csv_pack(base.csv_dir) else UNSEEN_COLLEGE_CSV_DIR
    settings = replace(
        base,
        csv_dir=csv_dir,
        db_path=tmp_path / "video_test.db",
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
    )
    app = create_app(settings=settings, decision_engine_override=_StubDecisionEngine())
    app.config["TESTING"] = True
    app.config["VIDEO_DIR"] = video_dir
    app.config["MAX_VIDEO_BYTES"] = 2048
    return {
        "app": app,
        "client": app.test_client(),
        "officer": OFFICER_HEADER,
        "video_dir": video_dir,
    }


def test_upload_valid_mp4_mov_webm_and_stream_delete(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    video_dir: Path = video_app["video_dir"]
    gid, tok = _create_ticket(client)
    headers = {"X-Ticket-Token": tok}

    for fname, payload, mime, fmt in (
        ("pothole.mp4", VALID_MP4, "video/mp4", "mp4"),
        ("clip.mov", VALID_MOV, "video/quicktime", "mov"),
        ("road.webm", VALID_WEBM, "video/webm", "webm"),
    ):
        r = client.post(
            f"/api/grievances/{gid}/videos",
            data={"video": (io.BytesIO(payload), fname, mime)},
            headers=headers,
            content_type="multipart/form-data",
        )
        assert r.status_code == 201, r.get_data(as_text=True)
        meta = r.get_json()
        assert meta["grievance_id"] == gid
        assert meta["format"] == fmt
        assert meta["mime_type"] == mime
        assert meta["size_bytes"] == len(payload)
        assert "stored_path" not in meta
        assert "storage_path" not in meta
        assert video_dir.exists()

    # List returns all 3 videos
    lr = client.get(f"/api/grievances/{gid}/videos", headers=headers)
    assert lr.status_code == 200
    items = lr.get_json()["items"]
    assert len(items) == 3

    # Stream returns exact bytes + nosniff header
    vid = items[0]["video_id"]
    sr = client.get(f"/api/grievances/{gid}/videos/{vid}", headers=headers)
    assert sr.status_code == 200
    assert sr.headers.get("X-Content-Type-Options") == "nosniff"
    assert sr.data in (VALID_MP4, VALID_MOV, VALID_WEBM)

    # Delete removes row and file
    dr = client.delete(f"/api/grievances/{gid}/videos/{vid}", headers=headers)
    assert dr.status_code == 200
    assert client.get(f"/api/grievances/{gid}/videos/{vid}", headers=headers).status_code == 404
    assert len(client.get(f"/api/grievances/{gid}/videos", headers=headers).get_json()["items"]) == 2


def test_video_auth_required_and_cross_ticket_blocked(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    gid1, tok1 = _create_ticket(client)
    gid2, tok2 = _create_ticket(client)

    # Unauthenticated upload blocked
    r = client.post(
        f"/api/grievances/{gid1}/videos",
        data={"video": (io.BytesIO(VALID_MP4), "a.mp4", "video/mp4")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 401

    # Valid upload on ticket 1
    r = client.post(
        f"/api/grievances/{gid1}/videos",
        data={"video": (io.BytesIO(VALID_MP4), "a.mp4", "video/mp4")},
        headers={"X-Ticket-Token": tok1},
        content_type="multipart/form-data",
    )
    assert r.status_code == 201
    vid = r.get_json()["video_id"]

    # Ticket 2 token cannot read, list, or delete ticket 1's video
    assert client.get(f"/api/grievances/{gid1}/videos", headers={"X-Ticket-Token": tok2}).status_code in (401, 403)
    assert client.get(f"/api/grievances/{gid1}/videos/{vid}", headers={"X-Ticket-Token": tok2}).status_code in (401, 403)
    assert client.delete(f"/api/grievances/{gid1}/videos/{vid}", headers={"X-Ticket-Token": tok2}).status_code in (401, 403)

    # Officer token can access
    officer = video_app["officer"]
    assert client.get(f"/api/grievances/{gid1}/videos", headers=officer).status_code == 200
    assert client.get(f"/api/grievances/{gid1}/videos/{vid}", headers=officer).status_code == 200


def test_video_rejects_bad_magic_bytes_extension_and_size(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    gid, tok = _create_ticket(client)
    headers = {"X-Ticket-Token": tok}

    # Fake mp4 containing HTML/script bytes
    r = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(b"<script>alert(1)</script>" * 5), "evil.mp4", "video/mp4")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r.status_code == 400

    # Valid mp4 magic bytes disguised as .exe
    r = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_MP4), "clip.exe", "video/mp4")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r.status_code == 400

    # Valid mp4 magic bytes but oversized (> MAX_VIDEO_BYTES = 2048)
    big = VALID_MP4 + b"\x00" * 3000
    r = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(big), "huge.mp4", "video/mp4")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r.status_code == 413

    # Empty file rejected
    r = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(b""), "empty.mp4", "video/mp4")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r.status_code == 400


def test_video_storage_outside_static_and_traversal_safe(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    video_dir: Path = video_app["video_dir"]
    gid, tok = _create_ticket(client)

    r = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_MP4), "../../etc/passwd.mp4", "video/mp4")},
        headers={"X-Ticket-Token": tok},
        content_type="multipart/form-data",
    )
    assert r.status_code == 201
    meta = r.get_json()
    assert ".." not in meta["original_filename"]
    assert "/" not in meta["original_filename"]

    static_dir = Path(video_app["app"].static_folder).resolve()
    assert not video_dir.resolve().is_relative_to(static_dir)
    stored_files = list(video_dir.iterdir())
    assert len(stored_files) == 1
    assert stored_files[0].resolve().is_relative_to(video_dir.resolve())


def test_upload_valid_photos_jpg_png_webp_and_reject_fake(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    gid, tok = _create_ticket(client)
    headers = {"X-Ticket-Token": tok}

    for fname, payload, mime, fmt in (
        ("hole.jpg", VALID_JPG, "image/jpeg", "jpg"),
        ("hole2.jpeg", VALID_JPG, "image/jpeg", "jpg"),
        ("leak.png", VALID_PNG, "image/png", "png"),
        ("road.webp", VALID_WEBP, "image/webp", "webp"),
    ):
        r = client.post(
            f"/api/grievances/{gid}/videos",
            data={"video": (io.BytesIO(payload), fname, mime)},
            headers=headers,
            content_type="multipart/form-data",
        )
        assert r.status_code == 201, r.get_data(as_text=True)
        meta = r.get_json()
        assert meta["kind"] == "photo"
        assert meta["format"] == fmt
        assert meta["mime_type"] == mime

    bad = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(b"<html>not a photo</html>"), "fake.jpg", "image/jpeg")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert bad.status_code == 400


def test_citizen_photo_visible_to_officer_and_portal_scripts_loaded(video_app: dict[str, Any]) -> None:
    """End-to-end: citizen uploads JPG -> officer lists & streams exact bytes -> delete cleans disk & DB."""
    client = video_app["client"]
    officer = video_app["officer"]
    video_dir: Path = video_app["video_dir"]
    gid, tok = _create_ticket(client)

    up = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_JPG), "evidence.jpg", "image/jpeg")},
        headers={"X-Ticket-Token": tok},
        content_type="multipart/form-data",
    )
    assert up.status_code == 201, up.get_data(as_text=True)
    meta = up.get_json()
    vid = meta["video_id"]
    assert meta["kind"] == "photo"
    assert meta["mime_type"] == "image/jpeg"
    assert meta["url"] == f"/api/grievances/{gid}/videos/{vid}"

    # Officer console fetches the list without a citizen token
    ol = client.get(f"/api/grievances/{gid}/videos", headers=officer)
    assert ol.status_code == 200
    items = ol.get_json()["items"]
    assert len(items) == 1
    assert items[0]["video_id"] == vid
    assert items[0]["kind"] == "photo"

    # Officer streams exact image bytes with nosniff
    osr = client.get(items[0]["url"], headers=officer)
    assert osr.status_code == 200
    assert osr.data == VALID_JPG
    assert osr.headers.get("X-Content-Type-Options") == "nosniff"
    assert osr.mimetype == "image/jpeg"

    # Portal and console both serve the media JS scripts
    assert b"citizen_video.js" in client.get("/").data
    assert b"officer_accounts.js" in client.get("/console").data
    assert b"installFetchAutoUploadHook" in client.get("/static/js/citizen_video.js").data
    assert b"mountConsoleCitizenMedia" in client.get("/static/js/officer_accounts.js").data

    # Delete cleans DB row and disk file
    assert client.delete(items[0]["url"], headers={"X-Ticket-Token": tok}).status_code == 200
    assert client.get(f"/api/grievances/{gid}/videos", headers=officer).get_json()["items"] == []
    assert list(video_dir.iterdir()) == []


def test_console_media_panel_is_outside_the_extension_slot(video_app: dict[str, Any]) -> None:
    # The extension loader empties and hides its slot on every render, which used to wipe the media panel.
    html = video_app["client"].get("/console").get_data(as_text=True)
    assert '<div id="drCitizenMedia"></div>' in html
    assert html.index('id="drCitizenMedia"') < html.index('id="ext-officer-ticket-slot"')
    js = video_app["client"].get("/static/js/officer_accounts.js").get_data(as_text=True)
    assert 'getElementById("drCitizenMedia")' in js


def test_multiple_media_uploads_linked_to_same_ticket(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    gid, tok = _create_ticket(client)
    headers = {"X-Ticket-Token": tok}

    uploads = [
        ("front.jpg", VALID_JPG, "image/jpeg", "photo"),
        ("side.png", VALID_PNG, "image/png", "photo"),
        ("walkthrough.mp4", VALID_MP4, "video/mp4", "video"),
    ]
    ids: list[str] = []
    for fname, payload, mime, expected_kind in uploads:
        r = client.post(
            f"/api/grievances/{gid}/videos",
            data={"video": (io.BytesIO(payload), fname, mime)},
            headers=headers,
            content_type="multipart/form-data",
        )
        assert r.status_code == 201, r.get_data(as_text=True)
        body = r.get_json()
        assert body["kind"] == expected_kind
        ids.append(body["video_id"])

    items = client.get(f"/api/grievances/{gid}/videos", headers=headers).get_json()["items"]
    assert len(items) == 3
    assert {i["video_id"] for i in items} == set(ids)

    # Removing one keeps the other two intact
    assert client.delete(f"/api/grievances/{gid}/videos/{ids[0]}", headers=headers).status_code == 200
    remaining = client.get(f"/api/grievances/{gid}/videos", headers=headers).get_json()["items"]
    assert len(remaining) == 2


def test_format_extension_mismatch_and_bad_mime_rejected(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    gid, tok = _create_ticket(client)
    headers = {"X-Ticket-Token": tok}

    # Real PNG bytes renamed to .jpg
    r1 = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_PNG), "wrong.jpg", "image/jpeg")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r1.status_code == 400

    # Real JPEG bytes renamed to .mp4
    r2 = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_JPG), "wrong.mp4", "video/mp4")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r2.status_code == 400

    # Valid PNG bytes with disallowed client MIME
    r3 = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_PNG), "ok.png", "text/html")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r3.status_code == 400


def test_missing_file_field_and_nonexistent_ticket(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    officer = video_app["officer"]
    gid, tok = _create_ticket(client)

    # Missing form field
    r = client.post(
        f"/api/grievances/{gid}/videos",
        data={},
        headers={"X-Ticket-Token": tok},
        content_type="multipart/form-data",
    )
    assert r.status_code == 400

    # Nonexistent ticket
    r404 = client.post(
        "/api/grievances/GRV-99999/videos",
        data={"video": (io.BytesIO(VALID_JPG), "a.jpg", "image/jpeg")},
        headers=officer,
        content_type="multipart/form-data",
    )
    assert r404.status_code == 404


def test_video_range_request_partial_content(video_app: dict[str, Any]) -> None:
    client = video_app["client"]
    gid, tok = _create_ticket(client)
    headers = {"X-Ticket-Token": tok}

    up = client.post(
        f"/api/grievances/{gid}/videos",
        data={"video": (io.BytesIO(VALID_MP4), "clip.mp4", "video/mp4")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert up.status_code == 201
    url = up.get_json()["url"]

    rng = client.get(url, headers={**headers, "Range": "bytes=0-15"})
    assert rng.status_code == 206
    assert rng.data == VALID_MP4[:16]
    assert rng.headers.get("Content-Range", "").startswith("bytes 0-15/")
