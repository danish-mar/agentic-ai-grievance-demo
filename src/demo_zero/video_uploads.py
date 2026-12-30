from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from flask import Blueprint, Flask, current_app, jsonify, request, send_file

DEFAULT_MAX_VIDEO_BYTES = 10 * 1024 * 1024  # 10 MB (matches Flask MAX_CONTENT_LENGTH)
DEFAULT_VIDEO_DIR = "video_uploads"

ALLOWED_VIDEO_EXTENSIONS: frozenset[str] = frozenset({"mp4", "webm", "mov"})
ALLOWED_PHOTO_EXTENSIONS: frozenset[str] = frozenset({"jpg", "jpeg", "png", "webp"})
ALLOWED_MEDIA_EXTENSIONS: frozenset[str] = ALLOWED_VIDEO_EXTENSIONS | ALLOWED_PHOTO_EXTENSIONS
FORMAT_MIME: dict[str, str] = {
    "mp4": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}
ALLOWED_CLIENT_MIMES: dict[str, frozenset[str]] = {
    "mp4": frozenset({"video/mp4", "application/mp4", "application/octet-stream", ""}),
    "mov": frozenset({"video/quicktime", "video/mov", "video/x-quicktime", "application/octet-stream", ""}),
    "webm": frozenset({"video/webm", "application/octet-stream", ""}),
    "jpg": frozenset({"image/jpeg", "image/jpg", "image/pjpeg", "application/octet-stream", ""}),
    "png": frozenset({"image/png", "image/x-png", "application/octet-stream", ""}),
    "webp": frozenset({"image/webp", "application/octet-stream", ""}),
}
_MP4_BRANDS: frozenset[bytes] = frozenset(
    {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"M4A ", b"dash", b"MSNV", b"f4v "}
)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class VideoValidationError(ValueError):
    """Raised when an uploaded video violates format, MIME, magic-byte, or size rules."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class VideoStorage(Protocol):
    """Minimal storage adapter interface so S3/MinIO can replace local disk later."""

    def save(self, stored_filename: str, payload: bytes) -> None: ...
    def resolve_path(self, stored_filename: str) -> Path: ...
    def delete(self, stored_filename: str) -> None: ...


class LocalVideoStorage:
    """Stores videos outside static/ in VIDEO_DIR with strict path containment."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()

    def _safe_target(self, stored_filename: str) -> Path:
        name = Path(stored_filename).name
        if not name or name != stored_filename or ".." in name:
            raise VideoValidationError("Invalid storage filename.")
        target = (self.root_dir / name).resolve()
        if not target.is_relative_to(self.root_dir):
            raise VideoValidationError("Storage path escapes VIDEO_DIR.")
        return target

    def save(self, stored_filename: str, payload: bytes) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        target = self._safe_target(stored_filename)
        tmp_target = target.with_suffix(target.suffix + ".tmp")
        tmp_target.write_bytes(payload)
        os.replace(tmp_target, target)

    def resolve_path(self, stored_filename: str) -> Path:
        return self._safe_target(stored_filename)

    def delete(self, stored_filename: str) -> None:
        try:
            target = self._safe_target(stored_filename)
            if target.is_file():
                target.unlink()
        except OSError:
            pass


def _sanitize_original_filename(raw_name: str) -> str:
    base = raw_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "video"
    return cleaned[:120]


def _sniff_video_format(payload: bytes) -> str | None:
    """Inspect magic bytes to detect mp4, mov, webm, jpg, png, or webp."""
    if len(payload) < 12:
        return None
    # Photos
    if payload[:3] == b"\xff\xd8\xff":
        return "jpg"
    if payload[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "webp"
    # ISO BMFF (MP4 / MOV): size(4) + 'ftyp'(4) + major_brand(4)
    if payload[4:8] == b"ftyp":
        major = payload[8:12]
        if major == b"qt  ":
            return "mov"
        if major in _MP4_BRANDS:
            return "mp4"
        return None
    # WebM: EBML header + 'webm' DocType marker near the start
    if payload[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in payload[:64].lower():
        return "webm"
    return None


def validate_video_upload(
    *,
    filename: str,
    content_type: str,
    payload: bytes,
    max_bytes: int,
) -> tuple[str, str, str]:
    """Return (safe_original_filename, format_ext, canonical_mime) or raise VideoValidationError."""
    if not payload:
        raise VideoValidationError("Uploaded file is empty.", status_code=400)
    if len(payload) > max_bytes:
        mb = max_bytes / (1024 * 1024)
        label = f"{mb:.0f} MB" if mb >= 1 else f"{max_bytes} bytes"
        raise VideoValidationError(f"File exceeds the {label} limit.", status_code=413)

    safe_name = _sanitize_original_filename(filename)
    ext = Path(safe_name).suffix.lower().lstrip(".")
    if ext not in ALLOWED_MEDIA_EXTENSIONS:
        raise VideoValidationError(
            "Unsupported extension. Allowed: .mp4, .webm, .mov, .jpg, .jpeg, .png, .webp.",
            status_code=400,
        )
    normalized_ext = "jpg" if ext == "jpeg" else ext

    detected_fmt = _sniff_video_format(payload)
    if detected_fmt is None:
        raise VideoValidationError(
            "File content does not match a valid video (MP4/WebM/MOV) or photo (JPG/PNG/WebP) header.",
            status_code=400,
        )
    if detected_fmt != normalized_ext:
        raise VideoValidationError(
            f"File extension (.{ext}) does not match detected format ({detected_fmt}).",
            status_code=400,
        )

    normalized_mime = (content_type or "").split(";", 1)[0].strip().lower()
    if normalized_mime not in ALLOWED_CLIENT_MIMES[detected_fmt]:
        raise VideoValidationError(
            f"Unsupported MIME type '{normalized_mime}' for {detected_fmt} file.",
            status_code=400,
        )

    return safe_name, detected_fmt, FORMAT_MIME[detected_fmt]


def ensure_video_schema(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS citizen_videos (
            video_id TEXT PRIMARY KEY,
            grievance_id TEXT NOT NULL,
            original_filename TEXT NOT NULL,
            stored_filename TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            format TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            uploaded_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_citizen_videos_grievance ON citizen_videos (grievance_id)"
    )
    conn.commit()


def _serialize_video_row(row: Any) -> dict[str, Any]:
    r = dict(row)
    fmt = str(r["format"])
    return {
        "video_id": r["video_id"],
        "grievance_id": r["grievance_id"],
        "original_filename": r["original_filename"],
        "mime_type": r["mime_type"],
        "format": fmt,
        "kind": "photo" if fmt in ("jpg", "png", "webp") else "video",
        "size_bytes": int(r["size_bytes"]),
        "sha256": r["sha256"],
        "uploaded_by": r["uploaded_by"],
        "created_at": r["created_at"],
        "url": f"/api/grievances/{r['grievance_id']}/videos/{r['video_id']}",
    }


def _resolve_video_dir(app: Flask) -> Path:
    configured = app.config.get("VIDEO_DIR") or os.getenv("VIDEO_DIR") or DEFAULT_VIDEO_DIR
    video_dir = Path(configured).resolve()
    if app.static_folder:
        static_dir = Path(app.static_folder).resolve()
        if video_dir.is_relative_to(static_dir):
            raise RuntimeError("VIDEO_DIR must be outside Flask static_folder.")
    return video_dir


def _resolve_max_bytes(app: Flask) -> int:
    configured = app.config.get("MAX_VIDEO_BYTES")
    if configured is not None:
        return int(configured)
    raw = os.getenv("MAX_VIDEO_BYTES", "").strip()
    if raw:
        try:
            return max(1024, int(raw))
        except ValueError:
            pass
    return DEFAULT_MAX_VIDEO_BYTES


def register_video_blueprint(
    app: Flask,
    *,
    db: Any,
    require_ticket_or_officer: Callable[[str], Any],
) -> None:
    """Register citizen/officer video evidence endpoints linked to grievance_id."""
    ensure_video_schema(db.conn, is_postgres=(db.backend == "postgres"))
    bp = Blueprint("citizen_videos", __name__)

    def _storage() -> LocalVideoStorage:
        return LocalVideoStorage(_resolve_video_dir(current_app))

    @bp.route("/api/grievances/<grievance_id>/videos", methods=["POST"])
    def upload_video(grievance_id: str) -> Any:
        err = require_ticket_or_officer(grievance_id)
        if err is not None:
            return err
        if db.get_grievance(grievance_id) is None:
            return jsonify({"error": f"Ticket '{grievance_id}' not found."}), 404

        upload = request.files.get("video") or request.files.get("file")
        if upload is None:
            return jsonify({"error": "No video file provided (expected form field 'video')."}), 400

        max_bytes = _resolve_max_bytes(current_app)
        # Read at most max_bytes + 1 so oversized uploads fail fast without unbounded RAM use.
        payload = upload.stream.read(max_bytes + 1)
        try:
            safe_name, fmt, mime = validate_video_upload(
                filename=upload.filename or "",
                content_type=upload.mimetype or "",
                payload=payload,
                max_bytes=max_bytes,
            )
        except VideoValidationError as exc:
            return jsonify({"error": str(exc)}), exc.status_code

        video_id = f"VID-{secrets.token_hex(6).upper()}"
        stored_filename = f"{video_id}.{fmt}"
        sha256_hex = hashlib.sha256(payload).hexdigest()
        created_at = datetime.now(timezone.utc).isoformat()
        uploaded_by = "officer" if request.headers.get("X-Officer-Token") else "citizen"

        storage = _storage()
        storage.save(stored_filename, payload)
        try:
            db.conn.execute(
                """
                INSERT INTO citizen_videos (
                    video_id, grievance_id, original_filename, stored_filename,
                    mime_type, format, size_bytes, sha256, uploaded_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    grievance_id,
                    safe_name,
                    stored_filename,
                    mime,
                    fmt,
                    len(payload),
                    sha256_hex,
                    uploaded_by,
                    created_at,
                ),
            )
            db.conn.commit()
        except Exception:
            storage.delete(stored_filename)
            raise

        row = db.conn.execute(
            "SELECT * FROM citizen_videos WHERE video_id = ? AND grievance_id = ?",
            (video_id, grievance_id),
        ).fetchone()
        return jsonify(_serialize_video_row(row)), 201

    @bp.route("/api/grievances/<grievance_id>/videos", methods=["GET"])
    def list_videos(grievance_id: str) -> Any:
        err = require_ticket_or_officer(grievance_id)
        if err is not None:
            return err
        if db.get_grievance(grievance_id) is None:
            return jsonify({"error": f"Ticket '{grievance_id}' not found."}), 404
        rows = db.conn.execute(
            "SELECT * FROM citizen_videos WHERE grievance_id = ? ORDER BY created_at DESC, video_id DESC",
            (grievance_id,),
        ).fetchall()
        return jsonify({"grievance_id": grievance_id, "items": [_serialize_video_row(r) for r in rows]})

    @bp.route("/api/grievances/<grievance_id>/videos/<video_id>", methods=["GET"])
    def stream_video(grievance_id: str, video_id: str) -> Any:
        err = require_ticket_or_officer(grievance_id)
        if err is not None:
            return err
        if db.get_grievance(grievance_id) is None:
            return jsonify({"error": f"Ticket '{grievance_id}' not found."}), 404
        row = db.conn.execute(
            "SELECT * FROM citizen_videos WHERE video_id = ? AND grievance_id = ?",
            (video_id, grievance_id),
        ).fetchone()
        if not row:
            return jsonify({"error": "Video not found."}), 404
        r = dict(row)
        target = _storage().resolve_path(r["stored_filename"])
        if not target.is_file():
            return jsonify({"error": "Video file missing on storage."}), 404
        resp = send_file(target, mimetype=r["mime_type"], conditional=True, download_name=r["original_filename"])
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.route("/api/grievances/<grievance_id>/videos/<video_id>", methods=["DELETE"])
    def delete_video(grievance_id: str, video_id: str) -> Any:
        err = require_ticket_or_officer(grievance_id)
        if err is not None:
            return err
        if db.get_grievance(grievance_id) is None:
            return jsonify({"error": f"Ticket '{grievance_id}' not found."}), 404
        row = db.conn.execute(
            "SELECT stored_filename FROM citizen_videos WHERE video_id = ? AND grievance_id = ?",
            (video_id, grievance_id),
        ).fetchone()
        if not row:
            return jsonify({"error": "Video not found."}), 404
        stored_filename = dict(row)["stored_filename"]
        db.conn.execute(
            "DELETE FROM citizen_videos WHERE video_id = ? AND grievance_id = ?",
            (video_id, grievance_id),
        )
        db.conn.commit()
        _storage().delete(stored_filename)
        return jsonify({"deleted": True, "video_id": video_id, "grievance_id": grievance_id})

    app.register_blueprint(bp)
