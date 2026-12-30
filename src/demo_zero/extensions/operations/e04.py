from __future__ import annotations

import hashlib
import io
import json
import math
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

import imagehash
from PIL import Image, UnidentifiedImageError

from ..contracts import ClosureGateResult, ExtensionRegistry, HookResult
from ..migrations import ExtensionMigration, register_migration, run_extension_migrations

MAX_PHOTO_BYTES = 5 * 1024 * 1024  # 5 MB
# Two full-size photos plus the form around them.
MAX_EVIDENCE_REQUEST_BYTES = 2 * MAX_PHOTO_BYTES + 256 * 1024
# Large enough for a 64-megapixel phone camera; stops tiny files that unpack to gigabytes.
MAX_PHOTO_PIXELS = 65_000_000
ALLOWED_IMAGE_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "WEBP"})
FORMAT_TO_EXT_MIME: dict[str, tuple[str, str]] = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}
PHASH_SIMILARITY_THRESHOLD = 5
MAX_GPS_DISTANCE_METERS = 500.0


class EvidenceValidationError(ValueError):
    """Raised when uploaded evidence violates size, type, mode, or review rules."""


def _apply_e04_migration(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS evidence_submissions (
            submission_id TEXT PRIMARY KEY,
            grievance_id TEXT NOT NULL,
            evidence_mode TEXT NOT NULL,
            work_note TEXT,
            before_sha256 TEXT,
            before_phash TEXT,
            before_filename TEXT,
            before_size_bytes INTEGER,
            before_exif_json TEXT,
            after_sha256 TEXT,
            after_phash TEXT,
            after_filename TEXT,
            after_size_bytes INTEGER,
            after_exif_json TEXT,
            assessment TEXT NOT NULL,
            reasons_json TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
            reviewed_by TEXT,
            review_note TEXT,
            reviewed_at TEXT,
            submitted_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_evidence_grievance ON evidence_submissions (grievance_id)"
    )


E04_MIGRATION = ExtensionMigration(
    migration_id="operations_002_e04_evidence_submissions",
    module="operations",
    apply=_apply_e04_migration,
)
register_migration(E04_MIGRATION)


def _apply_e04_photo_paths_migration(conn: Any, is_postgres: bool) -> None:
    cols = (
        ("before_path", "TEXT"),
        ("after_path", "TEXT"),
        ("before_mime", "TEXT"),
        ("after_mime", "TEXT"),
    )
    if is_postgres:
        for col_name, col_type in cols:
            conn.execute(f"ALTER TABLE evidence_submissions ADD COLUMN IF NOT EXISTS {col_name} {col_type}")
    else:
        existing = {
            str(r["name"] if hasattr(r, "keys") else r[1])
            for r in conn.execute("PRAGMA table_info(evidence_submissions)").fetchall()
        }
        for col_name, col_type in cols:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE evidence_submissions ADD COLUMN {col_name} {col_type}")


E04_PHOTO_PATHS_MIGRATION = ExtensionMigration(
    migration_id="operations_003_e04_photo_paths",
    module="operations",
    apply=_apply_e04_photo_paths_migration,
)
register_migration(E04_PHOTO_PATHS_MIGRATION)


def _apply_e04_seq_num_migration(conn: Any, is_postgres: bool) -> None:
    if is_postgres:
        conn.execute(
            "ALTER TABLE evidence_submissions ADD COLUMN IF NOT EXISTS seq_num INTEGER NOT NULL DEFAULT 0"
        )
    else:
        existing = {
            str(r["name"] if hasattr(r, "keys") else r[1])
            for r in conn.execute("PRAGMA table_info(evidence_submissions)").fetchall()
        }
        if "seq_num" not in existing:
            conn.execute(
                "ALTER TABLE evidence_submissions ADD COLUMN seq_num INTEGER NOT NULL DEFAULT 0"
            )


E04_SEQ_NUM_MIGRATION = ExtensionMigration(
    migration_id="operations_004_e04_seq_num",
    module="operations",
    apply=_apply_e04_seq_num_migration,
)
register_migration(E04_SEQ_NUM_MIGRATION)


def _apply_e04_superseded_migration(conn: Any, is_postgres: bool) -> None:
    if is_postgres:
        conn.execute("ALTER TABLE evidence_submissions ADD COLUMN IF NOT EXISTS superseded_at TEXT")
        return
    existing = {
        str(r["name"] if hasattr(r, "keys") else r[1])
        for r in conn.execute("PRAGMA table_info(evidence_submissions)").fetchall()
    }
    if "superseded_at" not in existing:
        conn.execute("ALTER TABLE evidence_submissions ADD COLUMN superseded_at TEXT")


E04_SUPERSEDED_MIGRATION = ExtensionMigration(
    migration_id="operations_005_e04_superseded_at",
    module="operations",
    apply=_apply_e04_superseded_migration,
)
register_migration(E04_SUPERSEDED_MIGRATION)


def _rational_to_float(val: Any) -> float:
    if isinstance(val, tuple) and len(val) == 2:
        num, den = float(val[0]), float(val[1])
        return num / den if den != 0 else 0.0
    return float(val)


def _gps_dms_to_deg(dms: Any, ref: str) -> float | None:
    try:
        if not dms or len(dms) != 3:
            return None
        deg = _rational_to_float(dms[0])
        minutes = _rational_to_float(dms[1])
        sec = _rational_to_float(dms[2])
        result = deg + minutes / 60.0 + sec / 3600.0
        if str(ref).upper() in {"S", "W"}:
            result = -result
        return result
    except Exception:
        return None


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _parse_exif_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def inspect_photo_bytes(raw_bytes: bytes, filename: str = "photo") -> dict[str, Any]:
    """Validate image size/format and extract sha256, phash, and optional EXIF date/GPS."""
    if not raw_bytes:
        raise EvidenceValidationError(f"Photo file is empty: {filename}")
    if len(raw_bytes) > MAX_PHOTO_BYTES:
        raise EvidenceValidationError(
            f"Photo {filename!r} exceeds maximum allowed size ({MAX_PHOTO_BYTES // (1024 * 1024)} MB)."
        )
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise EvidenceValidationError(
                    f"Unsupported photo format {fmt or 'unknown'} for {filename!r}; allowed: JPEG, PNG, WEBP."
                )
            if img.width * img.height > MAX_PHOTO_PIXELS:
                raise EvidenceValidationError(
                    f"Photo {filename!r} has too many pixels ({img.width} x {img.height}). Please send a smaller one."
                )
            img.load()  # Reads the whole picture, so a half-uploaded file fails here.
            phash_str = str(imagehash.phash(img))
            exif_info: dict[str, Any] = {}
            try:
                exif = img.getexif()
                if exif:
                    dt_raw = exif.get(36867) or exif.get(306)  # DateTimeOriginal / DateTime
                    if dt_raw:
                        exif_info["timestamp"] = str(dt_raw).strip()
                    gps_ifd = exif.get_ifd(34853) if hasattr(exif, "get_ifd") else {}
                    if gps_ifd:
                        lat = _gps_dms_to_deg(gps_ifd.get(2), gps_ifd.get(1, "N"))
                        lon = _gps_dms_to_deg(gps_ifd.get(4), gps_ifd.get(3, "E"))
                        if lat is not None and lon is not None:
                            exif_info["lat"] = round(lat, 6)
                            exif_info["lon"] = round(lon, 6)
            except Exception:
                exif_info = {}
    except EvidenceValidationError:
        raise
    except Image.DecompressionBombError as exc:
        raise EvidenceValidationError(
            f"Photo {filename!r} has too many pixels. Please send a smaller one."
        ) from exc
    except UnidentifiedImageError as exc:
        raise EvidenceValidationError(f"{filename!r} is not a photo we can open. Use JPEG, PNG or WEBP.") from exc
    except Exception as exc:  # Pillow raises many different errors for damaged files.
        raise EvidenceValidationError(
            f"Photo {filename!r} is damaged or incomplete. Please upload it again."
        ) from exc

    return {
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "phash": phash_str,
        "format": fmt,
        "filename": filename.strip()[:120] or "photo",
        "size_bytes": len(raw_bytes),
        "exif": exif_info,
    }


def _phash_distance(h1: str | None, h2: str | None) -> int | None:
    if not h1 or not h2:
        return None
    try:
        return int(imagehash.hex_to_hash(h1) - imagehash.hex_to_hash(h2))
    except Exception:
        return None


def _format_submission(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key, out_key in (
        ("before_exif_json", "before_exif"),
        ("after_exif_json", "after_exif"),
        ("reasons_json", "reasons"),
    ):
        raw = d.get(key)
        try:
            d[out_key] = json.loads(raw) if raw else ([] if out_key == "reasons" else {})
        except (TypeError, ValueError):
            d[out_key] = [] if out_key == "reasons" else {}
    return d


class EvidenceService:
    """E04 Field Verification: before/after photo checks, officer notes, and closure gate.

    Missing metadata is ALWAYS classified as ``uncertain``, NEVER ``fraud``.
    Final approval or rejection is strictly made by a human officer.
    """

    def __init__(
        self,
        db: Any,
        registry: ExtensionRegistry | None = None,
        *,
        evidence_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.registry = registry or db.registry
        self.evidence_dir: Path | None = Path(evidence_dir) if evidence_dir else None

    def _safe_evidence_dir(self) -> Path:
        base = (self.evidence_dir or Path(__file__).resolve().parents[2] / "evidence_uploads").resolve()
        static_dir = (Path(__file__).resolve().parents[2] / "static").resolve()
        if base == static_dir or static_dir in base.parents:
            raise EvidenceValidationError("EVIDENCE_DIR must not be inside static/.")
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _write_photo_file(self, submission_id: str, side: str, raw_bytes: bytes, fmt: str) -> tuple[Path, str, str]:
        ext, mime = FORMAT_TO_EXT_MIME.get(fmt.upper(), ("bin", "application/octet-stream"))
        base = self._safe_evidence_dir()
        filename = f"{submission_id}_{side}.{ext}"
        target = (base / filename).resolve()
        if target.parent != base:
            raise EvidenceValidationError("Invalid server-generated evidence path.")
        target.write_bytes(raw_bytes)
        return target, filename, mime

    def read_photo(self, submission_id: str, side: str) -> tuple[bytes, str] | None:
        if side not in {"before", "after"}:
            return None
        row = self.db.conn.execute(
            f"SELECT {side}_path, {side}_mime FROM evidence_submissions WHERE submission_id = ?",
            (submission_id,),
        ).fetchone()
        if not row:
            return None
        rel_name = row[0]
        mime = str(row[1] or "application/octet-stream")
        if not rel_name:
            return None
        base = self._safe_evidence_dir()
        target = (base / str(rel_name)).resolve()
        if target.parent != base or not target.is_file():
            return None
        return target.read_bytes(), mime

    def _now_iso(self) -> str:
        return self.db.clock.now().isoformat(timespec="seconds")

    def _effective_policy(self, grievance_id: str) -> tuple[bool, str]:
        row = self.db.conn.execute(
            "SELECT category_id, broad_location_taluka FROM grievances WHERE grievance_id = ?",
            (grievance_id,),
        ).fetchone()
        if not row or not row["category_id"]:
            return False, "officer_note"
        pol = self.registry.resolve_policy(str(row["category_id"]), str(row["broad_location_taluka"] or ""))
        mode = str(pol.evidence_mode or "officer_note").strip().lower()
        mode = mode if mode in {"before_after", "officer_note"} else "officer_note"
        return bool(getattr(pol, "evidence_required", False)), mode

    def _effective_mode(self, grievance_id: str) -> str:
        _, mode = self._effective_policy(grievance_id)
        return mode

    def needed_evidence(self, grievance_id: str) -> str:
        """What an officer must add before closing: ``none``, ``officer_note`` or ``before_after``."""
        required, mode = self._effective_policy(grievance_id)
        return mode if required else "none"

    def list_submissions(self, grievance_id: str) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM evidence_submissions WHERE grievance_id = ? ORDER BY seq_num ASC, created_at ASC, submission_id ASC",
            (grievance_id,),
        ).fetchall()
        return [_format_submission(r) for r in rows]

    def get_submission(self, submission_id: str) -> dict[str, Any] | None:
        row = self.db.conn.execute(
            "SELECT * FROM evidence_submissions WHERE submission_id = ?",
            (submission_id,),
        ).fetchone()
        return _format_submission(row) if row else None

    def _compare_against_existing(
        self, grievance_id: str, before_meta: dict[str, Any], after_meta: dict[str, Any]
    ) -> list[str]:
        reasons: list[str] = []
        rows = self.db.conn.execute(
            """
            SELECT grievance_id, before_sha256, after_sha256, before_phash, after_phash
            FROM evidence_submissions
            WHERE grievance_id != ?
            """,
            (grievance_id,),
        ).fetchall()
        for r in rows:
            other_gid = str(r["grievance_id"])
            existing_shas = {r["before_sha256"], r["after_sha256"]} - {None, ""}
            existing_phashes = [r["before_phash"], r["after_phash"]]
            for label, meta in (("before", before_meta), ("after", after_meta)):
                if meta["sha256"] in existing_shas:
                    code = f"REUSED_EXACT_PHOTO:{label}:{other_gid}"
                    if code not in reasons:
                        reasons.append(code)
                    continue
                for eh in existing_phashes:
                    dist = _phash_distance(meta["phash"], eh)
                    if dist is not None and dist <= PHASH_SIMILARITY_THRESHOLD:
                        code = f"SIMILAR_TO_OTHER_TICKET:{label}:{other_gid}:d={dist}"
                        if code not in reasons:
                            reasons.append(code)
                        break
        return reasons

    def _resubmitted_after_photo(self, grievance_id: str, after_sha256: str) -> str | None:
        """Return the earlier submission on this ticket whose refused 'after' photo is being sent again."""
        for sub in reversed(self.list_submissions(grievance_id)):
            refused = str(sub["review_status"]).upper() == "REJECTED" or sub.get("superseded_at")
            if refused and sub["after_sha256"] == after_sha256:
                return str(sub["submission_id"])
        return None

    def submit_evidence(
        self,
        grievance_id: str,
        *,
        officer_id: str = "duty_officer",
        evidence_mode: str | None = None,
        work_note: str = "",
        before_bytes: bytes | None = None,
        before_filename: str = "before.jpg",
        after_bytes: bytes | None = None,
        after_filename: str = "after.jpg",
    ) -> dict[str, Any]:
        conn = self.db.conn
        g_row = conn.execute(
            "SELECT grievance_id FROM grievances WHERE grievance_id = ?", (grievance_id,)
        ).fetchone()
        if not g_row:
            raise EvidenceValidationError(f"Unknown grievance_id: {grievance_id}")

        ev_required, policy_mode = self._effective_policy(grievance_id)
        requested_mode = evidence_mode.strip().lower() if evidence_mode else None
        if ev_required and requested_mode and requested_mode != policy_mode:
            raise EvidenceValidationError(
                "This ticket needs before and after photos. A work note cannot replace them."
                if policy_mode == "before_after"
                else "This ticket needs a work note, not photos."
            )
        mode = policy_mode if ev_required else (requested_mode or policy_mode)
        if mode not in {"before_after", "officer_note"}:
            raise EvidenceValidationError(f"Invalid evidence_mode: {mode!r}")

        clean_note = work_note.strip()
        before_meta: dict[str, Any] | None = None
        after_meta: dict[str, Any] | None = None
        reasons: list[str] = []

        if mode == "officer_note":
            if not clean_note:
                raise EvidenceValidationError("Work note is required for officer_note evidence mode.")
            assessment = "matched"
            reasons.append("OFFICER_NOTE_PROVIDED")
        else:
            if not before_bytes or not after_bytes:
                raise EvidenceValidationError(
                    "Both 'before' and 'after' photos are required for before_after evidence mode."
                )
            before_meta = inspect_photo_bytes(before_bytes, filename=before_filename)
            after_meta = inspect_photo_bytes(after_bytes, filename=after_filename)

            suspicious_reasons: list[str] = []
            uncertain_reasons: list[str] = []

            if before_meta["sha256"] == after_meta["sha256"]:
                suspicious_reasons.append("IDENTICAL_BEFORE_AFTER")
            else:
                pair_dist = _phash_distance(before_meta["phash"], after_meta["phash"])
                if pair_dist is not None and pair_dist <= PHASH_SIMILARITY_THRESHOLD:
                    suspicious_reasons.append(f"NEAR_IDENTICAL_BEFORE_AFTER:d={pair_dist}")

            suspicious_reasons.extend(
                self._compare_against_existing(grievance_id, before_meta, after_meta)
            )
            resubmitted = self._resubmitted_after_photo(grievance_id, after_meta["sha256"])
            if resubmitted:
                suspicious_reasons.append(f"RESUBMITTED_AFTER_PHOTO:{resubmitted}")

            b_exif = before_meta["exif"]
            a_exif = after_meta["exif"]
            b_dt = _parse_exif_dt(b_exif.get("timestamp"))
            a_dt = _parse_exif_dt(a_exif.get("timestamp"))
            if b_dt and a_dt:
                if a_dt < b_dt:
                    suspicious_reasons.append("AFTER_PRECEDES_BEFORE_EXIF")
            else:
                uncertain_reasons.append("MISSING_EXIF_TIMESTAMP")

            if (
                "lat" in b_exif
                and "lon" in b_exif
                and "lat" in a_exif
                and "lon" in a_exif
            ):
                dist_m = _haversine_meters(
                    float(b_exif["lat"]),
                    float(b_exif["lon"]),
                    float(a_exif["lat"]),
                    float(a_exif["lon"]),
                )
                if dist_m > MAX_GPS_DISTANCE_METERS:
                    suspicious_reasons.append(f"GPS_MISMATCH_GT_500M:{int(dist_m)}m")
            else:
                uncertain_reasons.append("MISSING_EXIF_GPS")

            if suspicious_reasons:
                assessment = "suspicious"
                reasons = [*suspicious_reasons, *uncertain_reasons]
            elif uncertain_reasons:
                # Missing metadata MUST be 'uncertain', NEVER 'fraud'.
                assessment = "uncertain"
                reasons = uncertain_reasons
            else:
                assessment = "matched"
                reasons = ["EXIF_AND_HASH_CHECKS_MATCHED"]

        now_iso = self._now_iso()
        submission_id = f"EVD-{grievance_id}-{secrets.token_hex(3).upper()}"
        initial_review_status = "APPROVED" if mode == "officer_note" else "PENDING_REVIEW"
        written_files: list[Path] = []
        before_rel: str | None = None
        after_rel: str | None = None
        before_mime: str | None = None
        after_mime: str | None = None
        try:
            if mode == "before_after" and before_meta and after_meta and before_bytes and after_bytes:
                b_path, before_rel, before_mime = self._write_photo_file(
                    submission_id, "before", before_bytes, before_meta["format"]
                )
                written_files.append(b_path)
                a_path, after_rel, after_mime = self._write_photo_file(
                    submission_id, "after", after_bytes, after_meta["format"]
                )
                written_files.append(a_path)

            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq_num), 0) + 1 FROM evidence_submissions WHERE grievance_id = ?",
                (grievance_id,),
            ).fetchone()
            next_seq = int(seq_row[0]) if seq_row and seq_row[0] is not None else 1

            conn.execute(
                """
                INSERT INTO evidence_submissions (
                    submission_id, grievance_id, evidence_mode, work_note,
                    before_sha256, before_phash, before_filename, before_size_bytes, before_exif_json,
                    after_sha256, after_phash, after_filename, after_size_bytes, after_exif_json,
                    before_path, after_path, before_mime, after_mime, seq_num,
                    assessment, reasons_json, review_status, reviewed_by, review_note, reviewed_at,
                    submitted_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)
                """,
                (
                    submission_id,
                    grievance_id,
                    mode,
                    clean_note or None,
                    before_meta["sha256"] if before_meta else None,
                    before_meta["phash"] if before_meta else None,
                    before_meta["filename"] if before_meta else None,
                    before_meta["size_bytes"] if before_meta else None,
                    json.dumps(before_meta["exif"]) if before_meta else None,
                    after_meta["sha256"] if after_meta else None,
                    after_meta["phash"] if after_meta else None,
                    after_meta["filename"] if after_meta else None,
                    after_meta["size_bytes"] if after_meta else None,
                    json.dumps(after_meta["exif"]) if after_meta else None,
                    before_rel,
                    after_rel,
                    before_mime,
                    after_mime,
                    next_seq,
                    assessment,
                    json.dumps(reasons),
                    initial_review_status,
                    officer_id,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'AI_SYSTEM', 'e04-evidence-check', NULL, 'E04_EVIDENCE_SUBMITTED', 'E04 Field Verification', ?, ?)
                """,
                (
                    grievance_id,
                    f"[officer={officer_id}] Evidence {submission_id} mode={mode} assessment={assessment} reasons={reasons}",
                    now_iso,
                ),
            )
            conn.commit()
        except Exception:
            for fp in written_files:
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass
            conn.rollback()
            raise

        created = self.get_submission(submission_id)
        assert created is not None
        return created

    def review_submission(
        self,
        submission_id: str,
        decision: str,
        *,
        officer_id: str = "duty_officer",
        note: str = "",
    ) -> dict[str, Any]:
        conn = self.db.conn
        target = decision.strip().upper()
        if target not in {"APPROVED", "REJECTED"}:
            raise EvidenceValidationError(
                f"Invalid evidence review decision {decision!r}; expected APPROVED or REJECTED."
            )
        sub = self.get_submission(submission_id)
        if not sub:
            raise EvidenceValidationError(f"Unknown submission_id: {submission_id}")
        uploader = str(sub.get("submitted_by") or "").strip().lower()
        reviewer = officer_id.strip().lower()
        if uploader and uploader == reviewer:
            raise PermissionError("Another officer must review this evidence submission.")
        if sub.get("superseded_at"):
            raise EvidenceValidationError(
                "The citizen disputed this ticket after this evidence was sent. New evidence is needed."
            )

        now_iso = self._now_iso()
        clean_note = note.strip() or None
        try:
            conn.execute(
                """
                UPDATE evidence_submissions
                SET review_status = ?, reviewed_by = ?, review_note = ?, reviewed_at = ?
                WHERE submission_id = ?
                """,
                (target, officer_id, clean_note, now_iso, submission_id),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'E04_EVIDENCE_REVIEWED', 'E04 Field Verification', ?, ?)
                """,
                (
                    sub["grievance_id"],
                    f"[officer={officer_id}] Evidence {submission_id} reviewed: {target}"
                    + (f" ({clean_note})" if clean_note else ""),
                    now_iso,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        updated = self.get_submission(submission_id)
        assert updated is not None
        return updated

    def can_close(
        self,
        grievance_id: str,
        *,
        actor: str = "HUMAN_OFFICER",
        target_status: str = "Resolved",
    ) -> ClosureGateResult:
        _ = target_status
        if actor == "CITIZEN":
            row = self.db.conn.execute(
                "SELECT review_queue FROM grievances WHERE grievance_id = ?",
                (grievance_id,),
            ).fetchone()
            if row and str(row["review_queue"] or "").strip().upper() == "AUTO_RESOLVED":
                return ClosureGateResult(allowed=True)
        ev_required, mode = self._effective_policy(grievance_id)
        if not ev_required:
            return ClosureGateResult(allowed=True)
        matching = [s for s in self.list_submissions(grievance_id) if str(s.get("evidence_mode") or "").lower() == mode]
        subs = [s for s in matching if not s.get("superseded_at")]
        if not subs:
            needed = "2 paired photos (before_after)" if mode == "before_after" else "a work note (officer_note)"
            if matching:
                return ClosureGateResult(
                    allowed=False,
                    reasons=(f"The citizen disputed the earlier work. New evidence is needed: {needed}.",),
                    requires_evidence=True,
                )
            return ClosureGateResult(
                allowed=False,
                reasons=(f"Missing required evidence: {needed}.",),
                requires_evidence=True,
            )
        latest = subs[-1]
        status = str(latest["review_status"]).upper()
        if mode == "officer_note":
            if status == "REJECTED":
                return ClosureGateResult(
                    allowed=False,
                    reasons=(f"Latest evidence {latest['submission_id']} was REJECTED by officer.",),
                    requires_evidence=True,
                )
            return ClosureGateResult(allowed=True)
        if status == "APPROVED":
            return ClosureGateResult(allowed=True)
        if status == "REJECTED":
            return ClosureGateResult(
                allowed=False,
                reasons=(f"Latest evidence {latest['submission_id']} was REJECTED by officer.",),
                requires_evidence=True,
            )
        return ClosureGateResult(
            allowed=False,
            reasons=(
                f"Evidence {latest['submission_id']} ({latest['assessment']}) is pending human officer review.",
            ),
            requires_evidence=True,
        )

    def on_ticket_event(
        self,
        event_type: str,
        grievance_id: str,
        payload: dict[str, Any],
        conn: Any = None,
    ) -> HookResult:
        """A dispute says the work is not done, so evidence sent before it no longer counts.

        Runs inside the caller's transaction and never commits. Nothing is deleted.
        """
        if event_type != "DISPUTED" or conn is None:
            return HookResult(ok=True, handled=False)
        now_iso = str(payload.get("timestamp") or self._now_iso())
        conn.execute(
            "UPDATE evidence_submissions SET superseded_at = ? WHERE grievance_id = ? AND superseded_at IS NULL",
            (now_iso, grievance_id),
        )
        return HookResult(ok=True, handled=True, actions=("EVIDENCE_SUPERSEDED",))


def register_e04(registry: ExtensionRegistry, db: Any) -> EvidenceService:
    """Ensure E04 schema exists and register its closure gate onto the shared registry."""
    is_pg = getattr(db, "backend", "sqlite") == "postgres"
    run_extension_migrations(
        db.conn,
        is_postgres=is_pg,
        extra_migrations=[
            E04_MIGRATION,
            E04_PHOTO_PATHS_MIGRATION,
            E04_SEQ_NUM_MIGRATION,
            E04_SUPERSEDED_MIGRATION,
        ],
    )
    service = EvidenceService(db, registry=registry)
    registry.register_can_close(service.can_close, ext_code="E04")
    registry.register_on_ticket_event(service.on_ticket_event, ext_code="E04")
    return service
