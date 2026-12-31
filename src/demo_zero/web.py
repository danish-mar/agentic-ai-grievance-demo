from __future__ import annotations

from collections import defaultdict, deque
import hmac
import logging
import os
import secrets
import statistics
import threading
import time
import uuid
from typing import Any

from flask import Flask, jsonify, render_template, request

from .cli import BENCH_CASES, build_direct_intake
from .config import Settings
from .db import GrievanceDB, InvalidStatusTransitionError, allowed_transitions_for
from .decision import DecisionEngine, build_decision_engine
from .embeddings import EmbeddingProvider
from .extensions import ExtensionRegistry
from .extensions.http import ExtensionAppContext, register_extension_blueprints
from .intake import IntakeIncompleteError, XKiroIntake
from .observability import TraceRecorder, mask_value, redact_unrelated_ticket_refs
from .policy import scrub_pii
from .pipeline import process_confirmed_grievance


ALLOWED_AUDIO_MIMES = {
    "audio/webm",
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/m4a",
    "audio/x-m4a",
}
MAX_TEXT_CHARS = 2000
logger = logging.getLogger(__name__)


def _safe_limit(raw: Any, default: int = 50, max_val: int = 200) -> int:
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(v, max_val))


def serialize_citizen_submission(out: dict[str, Any]) -> dict[str, Any]:
    """Citizen-facing schema for POST /api/grievances (no unrelated IDs, internal audit, or trace URLs)."""
    category = out.get("category")
    department = out.get("department")
    signals = out.get("signals") or {}
    sla = out.get("sla") or {}
    timings = out.get("timings") or {}
    own_id = str(out["grievance_id"])
    res_text = out.get("resolution_text")
    due_date = sla.get("due_date")
    return {
        "grievance_id": own_id,
        "access_token": out.get("access_token"),
        "status": out["status"],
        "decision": out["decision"],
        "triage_pending": bool(category is None or department is None),
        "category": (
            {
                "category_id": category["category_id"],
                "category": category["category"],
                "subcategory": category["subcategory"],
                "sla_days": category["sla_days"],
            }
            if category is not None
            else None
        ),
        "department": (
            {
                "department_id": department["department_id"],
                "department_name": department["department_name"],
            }
            if department is not None
            else None
        ),
        "priority": signals.get("priority"),
        "due_date": due_date,
        "sla": {
            "due_date": due_date,
        },
        "duplicate_detected": bool(out.get("duplicate")),
        "grounding_count": sum(
            1
            for p in out.get("precedents") or ()
            if not bool(p.get("sensitive")) and not bool(p.get("identity_hiding"))
        ),
        "masked_text": out["masked_text"],
        "ai_summary": out.get("ai_summary") or "",
        "resolution_text": redact_unrelated_ticket_refs(res_text, own_id=own_id) if res_text else None,
        "allowed_citizen_transitions": allowed_transitions_for(str(out["status"]), "CITIZEN"),
        "timings": {
            "intake_ms": timings.get("intake_ms", 0.0),
            "decision1_ms": timings.get("decision1_ms", 0.0),
            "decision_model": timings.get("decision_model", ""),
            "post_ms": timings.get("post_ms", 0.0),
            "db_ms": timings.get("db_ms", 0.0),
            "total_ms": timings.get("total_ms", 0.0),
        },
    }


def serialize_citizen_ticket(g: dict[str, Any]) -> dict[str, Any]:
    """Citizen-facing schema for GET/confirm/dispute (excludes officer/internal fields & unrelated IDs)."""
    own_id = str(g["grievance_id"])
    notifs = [
        {
            "notification_id": n.get("notification_id"),
            "channel": n.get("channel"),
            "message": redact_unrelated_ticket_refs(str(n.get("message") or ""), own_id=own_id),
            "created_at": n.get("created_at"),
        }
        for n in (g.get("notifications") or [])
    ]
    res_text = g.get("resolution_text")
    return {
        "grievance_id": own_id,
        "status": g["status"],
        "priority": g["priority"],
        "category_id": g["category_id"],
        "category": g.get("category"),
        "subcategory": g.get("subcategory"),
        "department_id": g["department_id"],
        "department_name": g.get("department_name"),
        "broad_location_taluka": g.get("broad_location_taluka"),
        "broad_location_locality": g.get("broad_location_locality"),
        "raw_text": g.get("raw_text"),
        "normalized_text": g.get("normalized_text"),
        "masked_text": g.get("masked_text"),
        "ai_summary": g.get("ai_summary"),
        "resolution_text": redact_unrelated_ticket_refs(res_text, own_id=own_id) if res_text else None,
        "citizen_feedback": g.get("citizen_feedback"),
        "disputed": g.get("disputed", 0),
        "sla_days": g.get("sla_days"),
        "due_date": g.get("due_date"),
        "submission_date": g.get("submission_date"),
        "submitted_at": g.get("submitted_at"),
        "resolution_date": g.get("resolution_date"),
        "resolved_at": g.get("resolved_at"),
        "notifications": notifs,
        "missing_fields_json": g.get("missing_fields_json"),
        "allowed_citizen_transitions": allowed_transitions_for(str(g["status"]), "CITIZEN"),
    }


def serialize_officer_ticket(g: dict[str, Any]) -> dict[str, Any]:
    """Officer-facing schema (X-Officer-Token only) retaining operational & audit fields."""
    out = dict(g)
    out.pop("access_token_hash", None)
    is_unclassified = bool(g.get("category_id") is None or g.get("department_id") is None)
    off_transitions = allowed_transitions_for(str(g["status"]), "HUMAN_OFFICER")
    if is_unclassified:
        off_transitions = [t for t in off_transitions if t == "In Progress"]
    out["allowed_citizen_transitions"] = allowed_transitions_for(str(g["status"]), "CITIZEN")
    out["allowed_officer_transitions"] = off_transitions
    out["unclassified"] = is_unclassified
    return out


def create_app(settings: Settings | None = None, decision_engine_override: DecisionEngine | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates")
    app.secret_key = os.getenv("FLASK_SECRET_KEY", "").strip() or secrets.token_hex(32)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

    @app.errorhandler(413)
    def too_large(_err):
        if request.path.startswith("/api/operations/"):
            return jsonify({"error": "These photos are too large. Each photo can be up to 5 MB."}), 413
        return jsonify({"error": "Audio file too large (max 10 MB)."}), 413

    @app.after_request
    def _security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp
    settings = settings or Settings.from_env()
    embedder = EmbeddingProvider(gemini_api_key=settings.gemini_api_key, model=settings.embedding_model)
    from .vector_store import QdrantVectorStore

    vector_store = (
        QdrantVectorStore(
            settings.qdrant_url,
            collection_prefix=settings.qdrant_collection,
            api_key=settings.qdrant_api_key,
        )
        if settings.qdrant_url
        else None
    )
    db = GrievanceDB(
        settings.db_path,
        embedder=embedder,
        database_url=settings.database_url,
        vector_store=vector_store,
    )
    def _should_auto_seed() -> bool:
        env_flag = os.getenv("AUTO_SEED_ON_START", "true").strip().lower()
        if env_flag in {"0", "false", "no", "off"}:
            return False
        try:
            row = db.conn.execute(
                "SELECT summary_json FROM policy_versions ORDER BY activated_at DESC, version_id DESC LIMIT 1"
            ).fetchone()
            if row and row[0]:
                summ = json.loads(str(row[0]))
                if str(summ.get("event") or "").upper() == "CLEAR_ALL":
                    return False
        except Exception:
            pass
        return True

    if _should_auto_seed():
        seeded = db.seed_from_csvs(settings.csv_dir)
        db.ensure_embeddings()
    else:
        seeded = {"departments": 0, "categories": 0, "history": 0, "skipped": 1}
    categories = db.get_categories()
    known_areas = db.get_known_localities()
    lock = threading.Lock()
    rate_lock = threading.Lock()
    _hits: dict[str, deque[float]] = defaultdict(deque)

    def _rate_ok(ip: str, limit: int = 20, window: int = 60) -> bool:
        now = time.time()
        with rate_lock:
            q = _hits[ip]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def _client_ip() -> str:
        return (request.remote_addr or "unknown").strip()

    tracer = TraceRecorder(settings)
    officer_tokens: dict[str, str] = dict(settings.officer_tokens)
    if not officer_tokens:
        gen_tok = settings.officer_api_token or secrets.token_urlsafe(16)
        officer_tokens = {"duty_officer": gen_tok}
        print(f"[auth] Generated OFFICER_API_TOKEN for duty_officer: {gen_tok}", flush=True)

    def _authenticated_officer() -> str | None:
        from flask import session

        provided = (request.headers.get("X-Officer-Token") or "").strip()
        if provided:
            for officer_id, expected in officer_tokens.items():
                if expected and hmac.compare_digest(provided, expected):
                    return officer_id
            return None
        sess_officer = str(session.get("officer_id") or "").strip()
        if sess_officer:
            if sess_officer in officer_tokens:
                return sess_officer
            store = app.extensions.get("axiom_account_store")
            if store is not None and session.get("officer_role"):
                acct = store.get_public(sess_officer)
                if acct is not None and acct.get("active"):
                    return sess_officer
        return None

    def _is_officer() -> bool:
        return _authenticated_officer() is not None

    def _require_officer():
        if _authenticated_officer() is None:
            return jsonify({"error": "Valid X-Officer-Token header required."}), 401
        return None

    def _ticket_token_from_req() -> str:
        # Header-only so secret ticket tokens never leak into HTTP access logs or browser history.
        return (request.headers.get("X-Ticket-Token") or "").strip()

    def _require_ticket_or_officer(grievance_id: str, *, allow_officer: bool = True):
        if allow_officer and _is_officer():
            return None
        tok = _ticket_token_from_req()
        with lock:
            ok = db.verify_ticket_token(grievance_id, tok)
        if not ok:
            return jsonify({"error": "Valid X-Ticket-Token header required for this ticket."}), 401
        return None

    intake_client: XKiroIntake | None = XKiroIntake(settings) if settings.xkiro_api_key else None
    if intake_client is not None:
        threading.Thread(target=intake_client.warmup, daemon=True).start()
    if getattr(embedder, "_backend", "") == "hf":
        threading.Thread(target=lambda: embedder.embed_one("warmup"), daemon=True).start()
    missing_gemini = settings.missing_keys(require_xkiro=False)
    decision_engine: DecisionEngine | None = (
        decision_engine_override
        if decision_engine_override is not None
        else (None if missing_gemini else build_decision_engine(settings, categories))
    )

    def _process_confirmed(
        *,
        raw_text: str,
        normalized_english: str,
        language: str,
        taluka: str,
        locality: str,
        ai_summary: str,
        intake_model: str,
        intake_ms: float,
        intake_channel: str,
        draft_edited: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        out = process_confirmed_grievance(
            db=db,
            decision_engine=decision_engine,
            settings=settings,
            tracer=tracer,
            db_lock=lock,
            raw_text=raw_text,
            normalized_english=normalized_english,
            language=language,
            taluka=taluka,
            locality=locality,
            ai_summary=ai_summary,
            intake_model=intake_model,
            intake_ms=intake_ms,
            intake_channel=intake_channel,
            draft_edited=draft_edited,
            extensions=db.registry,
            extra=extra,
        )
        saved = out["saved"]
        dec = out["decision"]
        category = out["category"]
        department = out["department"]
        sla_risk = out["sla"]
        dup_match = out["duplicate"]
        with lock:
            g_row = db.get_grievance(saved["grievance_id"])
            audit_logs = g_row["audit_logs"] if g_row else []

        return {
            "grievance_id": saved["grievance_id"],
            "access_token": saved.get("access_token"),
            "status": saved["status"],
            "decision": out["decision_label"],
            "category": (
                {
                    "category_id": category["category_id"],
                    "category": category["category"],
                    "subcategory": category["subcategory"],
                    "sla_days": category["sla_days"],
                    "sensitive": bool(category["sensitive"]),
                    "identity_hiding": bool(category["identity_hiding"]),
                }
                if category is not None
                else None
            ),
            "department": (
                {
                    "department_id": department["department_id"],
                    "department_name": department["department_name"],
                    "mock_webhook_id": department["mock_webhook_id"],
                }
                if department is not None
                else None
            ),
            "signals": {
                "confidence": round(dec.confidence, 4) if dec is not None else None,
                "priority": out["priority"],
                "urgency": dec.urgency if dec is not None else None,
                "sentiment": dec.sentiment if dec is not None else None,
                "affected_scope": dec.affected_scope if dec is not None else None,
                "contains_pii": dec.contains_pii if dec is not None else bool(g_row and g_row.get("identity_hiding")),
                "contains_pii_prob": round(dec.contains_pii_prob, 3) if dec is not None else None,
                "top2": (
                    [
                        {"category_id": c.category_id, "prob": round(c.prob, 4), "sensitive": c.sensitive}
                        for c in dec.top2_candidates
                    ]
                    if dec is not None
                    else []
                ),
            },
            "policy_reasons": out["reasons"],
            # Do not expose other citizens' raw_text or resolution_text to anonymous submitters.
            "precedents": [
                {
                    "grievance_id": p["grievance_id"],
                    "category_id": p["category_id"],
                    "similarity": p["similarity"],
                    "sensitive": bool(p.get("sensitive")),
                }
                for p in out["precedents"]
            ],
            "duplicate": {
                "matched_id": dup_match["grievance_id"],
                "group_id": saved["group_id"],
                "similarity": dup_match.get("similarity"),
            }
            if dup_match
            else None,
            "sla": {
                "risk_tier": sla_risk.risk_tier,
                "alert": sla_risk.alert,
                "reason": sla_risk.reason,
                "due_date": saved["due_date"],
            },
            "work_order": (
                {
                    "work_order_id": saved["work_order_id"],
                    "mock_webhook_id": saved["mock_webhook_id"],
                }
                if saved.get("work_order_id")
                else None
            ),
            "masked_text": out["masked_text"],
            "ai_summary": (g_row["ai_summary"] if g_row and g_row.get("ai_summary") else f"[AI-Assisted Estimate] {ai_summary}"),
            "audit_logs": audit_logs,
            "langfuse_trace_url": out["langfuse_trace_url"],
            "resolution_text": out["resolution_text"],
            "timings": out["timings"],
        }

    @app.get("/")
    def index():
        return render_template("index.html", extension_flags=settings.extension_flags())

    @app.get("/console")
    def console_ui():
        return render_template("console.html", extension_flags=settings.extension_flags())

    @app.get("/api/console/summary")
    def api_console_summary():
        origin = str(request.args.get("data_origin") or "").strip()
        with lock:
            summary = db.get_console_summary(data_origin=origin)
        summary["decision_backend"] = decision_engine.MODEL_NAME if decision_engine else "offline"
        summary["laya_serve_active"] = bool(decision_engine and "laya-serve" in decision_engine.MODEL_NAME)
        summary["embedding_backend"] = db.embedder.model_name
        summary["embedding_error"] = db.embedder.last_error
        summary["has_langfuse"] = tracer.enabled
        summary["intake_model"] = settings.xkiro_model if intake_client else "disabled"
        summary["officer_auth_required"] = True
        summary["version"] = "demo_zero v1.0.0"
        return jsonify(summary)

    @app.get("/api/officer/me")
    def api_officer_me():
        officer_id = _authenticated_officer()
        if officer_id is None:
            return jsonify({"error": "Valid X-Officer-Token header required."}), 401
        return jsonify({"officer_id": officer_id})

    @app.get("/api/console/groups")
    def api_console_groups():
        denied = _require_officer()
        if denied:
            return denied
        with lock:
            items = db.list_incident_groups(status=str(request.args.get("status") or "").strip())
        return jsonify({"items": items})

    @app.get("/api/console/work-orders")
    def api_console_work_orders():
        denied = _require_officer()
        if denied:
            return denied
        with lock:
            items = db.list_work_orders(
                event_type=str(request.args.get("event_type") or "").strip(),
                limit=_safe_limit(request.args.get("limit"), default=100, max_val=200),
            )
        return jsonify({"items": items})

    @app.get("/api/console/overdue")
    def api_console_overdue():
        denied = _require_officer()
        if denied:
            return denied
        with lock:
            items = db.list_overdue_tickets(
                limit=_safe_limit(request.args.get("limit"), default=60, max_val=200),
                triage_limit_hours=settings.triage_limit_hours,
                include_held=bool(settings.enable_ext_07_escalation_ladder),
            )
        return jsonify({"items": items})

    @app.get("/api/meta")
    def api_meta():
        with lock:
            breaches = db.top_breaching_categories(8)
        return jsonify(
            {
                "seeded": seeded,
                "intake_model": settings.xkiro_model if intake_client else "disabled (no XKIRO_API_KEY)",
                "decision_backend": decision_engine.MODEL_NAME if decision_engine else "missing GEMINI_API_KEY",
                "has_xkiro": intake_client is not None,
                "has_gemini": decision_engine is not None,
                "has_langfuse": tracer.enabled,
                "embedding_backend": db.embedder.model_name,
                "embedding_error": db.embedder.last_error,
                "officer_auth_required": True,
                "top_breaches": breaches,
            }
        )

    @app.get("/api/categories")
    def api_categories():
        with lock:
            return jsonify({"items": db.get_categories()})

    @app.get("/api/departments")
    def api_departments():
        with lock:
            return jsonify({"items": db.list_departments()})

    @app.post("/api/intake")
    @app.post("/api/intake/draft")
    def api_intake():
        if not _rate_ok(_client_ip(), limit=20, window=60):
            return jsonify({"error": "Rate limit exceeded. Please wait a moment and try again."}), 429
        original_raw_text: str | None = None
        if request.files and "audio" in request.files:
            audio_file = request.files["audio"]
            mime = (audio_file.mimetype or "").split(";", 1)[0].strip().lower()
            if mime not in ALLOWED_AUDIO_MIMES:
                return jsonify({"error": "Unsupported audio type."}), 400
            audio_bytes = audio_file.read()
            if not audio_bytes:
                return jsonify({"error": "Uploaded audio is empty."}), 400
            if not settings.gemini_api_key and not settings.sarvam_api_key:
                return jsonify({"error": "GEMINI_API_KEY is required for voice note transcription."}), 400
            parser = intake_client or XKiroIntake(settings)
            try:
                res = parser.parse_audio(
                    audio_bytes=audio_bytes,
                    mime_type=mime,
                    gemini_api_key=settings.gemini_api_key,
                    known_localities=known_areas,
                    stt_model=settings.voice_stt_model,
                    sarvam_api_key=settings.sarvam_api_key,
                    sarvam_stt_model=settings.sarvam_stt_model,
                )
                if len(res.raw_text) > MAX_TEXT_CHARS or len(res.normalized_english) > MAX_TEXT_CHARS:
                    raise IntakeIncompleteError("voice transcript exceeds the complaint length limit")
            except IntakeIncompleteError:
                return jsonify(
                    {"error": "The voice note was too long or unclear. Please record a shorter note or type your complaint."}
                ), 422
            except Exception as exc:
                req_id = uuid.uuid4().hex[:8]
                logger.warning("parse_audio failed req_id=%s err_type=%s", req_id, type(exc).__name__)
                return jsonify({"error": "Voice transcription failed. Please try again.", "request_id": req_id}), 502
        else:
            body = request.get_json(silent=True) or {}
            raw_text = str(body.get("text", "")).strip()
            use_intake = bool(body.get("use_intake", True))
            if not raw_text:
                return jsonify({"error": "Complaint text is required."}), 400
            if len(raw_text) > MAX_TEXT_CHARS:
                return jsonify({"error": f"Complaint text exceeds {MAX_TEXT_CHARS} characters."}), 400

            original_raw_text = raw_text
            try:
                checked_in = db.registry.check_text(raw_text, source="CITIZEN_INPUT")
                screened_in = checked_in.sanitized_text if checked_in.sanitized_text is not None else raw_text
                active_intake = app.extensions.get("axiom_intake_override") or intake_client
                if use_intake and active_intake is not None:
                    res = active_intake.parse(screened_in, known_localities=known_areas)
                else:
                    res = build_direct_intake(screened_in)
            except Exception as exc:
                req_id = uuid.uuid4().hex[:8]
                logger.warning("intake parse failed req_id=%s err_type=%s", req_id, type(exc).__name__)
                return jsonify({"error": "Intake normalization failed. Please try again.", "request_id": req_id}), 502

        return jsonify(
            {
                "raw_text": original_raw_text if original_raw_text is not None else res.raw_text,
                "normalized_english": res.normalized_english,
                "language": res.language,
                "broad_location_taluka": res.broad_location_taluka,
                "broad_location_locality": res.broad_location_locality,
                "ai_summary": res.ai_summary,
                "missing_details": res.missing_details,
                "model": res.model,
                "latency_ms": res.latency_ms,
            }
        )

    @app.post("/api/grievances")
    def api_create_grievance():
        if not _rate_ok(_client_ip(), limit=20, window=60):
            return jsonify({"error": "Rate limit exceeded. Please wait a moment and try again."}), 429
        body = request.get_json(silent=True) or {}
        raw_text = str(body.get("raw_text", "")).strip()
        normalized = str(body.get("normalized_english") or raw_text).strip()
        if not raw_text:
            return jsonify({"error": "raw_text is required."}), 400
        if len(raw_text) > MAX_TEXT_CHARS or len(normalized) > MAX_TEXT_CHARS:
            return jsonify({"error": f"Complaint text exceeds {MAX_TEXT_CHARS} characters."}), 400

        try:
            safe_intake_ms = max(0.0, min(float(body.get("intake_ms") or 0.0), 120000.0))
        except (TypeError, ValueError):
            safe_intake_ms = 0.0

        taluka = str(body.get("broad_location_taluka") or "").strip()[:80]
        locality = str(body.get("broad_location_locality") or "").strip()[:80]
        orig_norm = body.get("original_normalized_english")
        orig_taluka = body.get("original_broad_location_taluka")
        orig_locality = body.get("original_broad_location_locality")
        text_edited = isinstance(orig_norm, str) and orig_norm.strip() != normalized
        loc_edited = (
            (isinstance(orig_taluka, str) and orig_taluka.strip() != taluka)
            or (isinstance(orig_locality, str) and orig_locality.strip() != locality)
        )
        draft_edited = (body.get("draft_edited") is True) or text_edited or loc_edited

        raw_summary = str(body.get("ai_summary") or "").strip()
        if draft_edited and (text_edited or loc_edited or not raw_summary):
            summary_src = normalized
            area_bits = [p for p in (locality, taluka) if p and p.lower() not in summary_src.lower()]
            if area_bits:
                summary_src = f"{summary_src} ({', '.join(area_bits)})"
            ai_summary = scrub_pii(summary_src)[:300]
        else:
            ai_summary = scrub_pii(raw_summary or normalized)[:300]

        ext_extra: dict[str, Any] = {}
        if isinstance(body.get("answers"), dict):
            ext_extra["answers"] = body["answers"]
        idem_key = (request.headers.get("Idempotency-Key") or str(body.get("idempotency_key") or "")).strip()
        if idem_key:
            ext_extra["idempotency_key"] = idem_key
            ext_extra["idempotency_payload"] = {
                "raw_text": raw_text,
                "normalized_english": normalized,
                "broad_location_taluka": taluka,
                "broad_location_locality": locality,
                "answers": body.get("answers") if isinstance(body.get("answers"), dict) else {},
            }
            if body.get("recovery_nonce"):
                ext_extra["recovery_nonce"] = str(body["recovery_nonce"]).strip()

        e05_svc = app.extensions.get("axiom_e05_service")
        if idem_key and e05_svc is not None:
            from .extensions.governance.idempotency import IdempotencyConflictError

            try:
                with lock:
                    replayed = e05_svc.check_or_replay(idem_key, ext_extra["idempotency_payload"])
                if replayed is not None:
                    return jsonify(replayed), 200
            except IdempotencyConflictError as exc:
                return jsonify({"error": str(exc)}), 409

        try:
            out = _process_confirmed(
                raw_text=raw_text,
                normalized_english=normalized,
                language=str(body.get("language") or "unknown").strip()[:24],
                taluka=taluka,
                locality=locality,
                ai_summary=ai_summary,
                intake_model=str(body.get("intake_model") or "direct-skip").strip()[:80],
                intake_ms=safe_intake_ms,
                intake_channel="WEB_UI",
                draft_edited=draft_edited,
                extra=ext_extra or None,
            )
            return jsonify(serialize_citizen_submission(out)), 201
        except Exception as exc:
            if type(exc).__name__ == "IdempotencyConflictError":
                return jsonify({"error": str(exc)}), 409
            req_id = uuid.uuid4().hex[:8]
            logger.warning("create_grievance failed req_id=%s err_type=%s", req_id, type(exc).__name__)
            return jsonify({"error": "Failed to process grievance.", "request_id": req_id}), 500

    @app.get("/api/grievances/history")
    def api_grievance_history():
        denied = _require_officer()
        if denied:
            return denied
        with lock:
            rows = db.list_history(
                query=str(request.args.get("q") or "").strip(),
                category_id=str(request.args.get("category_id") or "").strip(),
                status=str(request.args.get("status") or "").strip(),
                limit=_safe_limit(request.args.get("limit"), default=50, max_val=200),
            )
        return jsonify({"items": rows})

    @app.get("/api/grievances")
    @app.get("/api/queue")
    def api_queue():
        denied = _require_officer()
        if denied:
            return denied
        with lock:
            rows = db.list_queue_enriched(
                _safe_limit(request.args.get("limit"), default=25, max_val=200),
                status=str(request.args.get("status") or "").strip(),
                review_queue=str(request.args.get("review_queue") or "").strip(),
                sla_alert=str(request.args.get("sla_alert") or "").strip(),
                group_id=str(request.args.get("group_id") or "").strip(),
                search=str(request.args.get("search") or "").strip(),
                priority=str(request.args.get("priority") or "").strip(),
                data_origin=str(request.args.get("data_origin") or "").strip(),
            )
        return jsonify({"items": rows})

    @app.get("/api/grievances/<grievance_id>")
    def api_get_grievance(grievance_id: str):
        gid = grievance_id.strip().upper()
        denied = _require_ticket_or_officer(gid, allow_officer=True)
        if denied:
            return denied
        with lock:
            g = db.get_grievance(gid)
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        if _is_officer():
            return jsonify(serialize_officer_ticket(g))
        return jsonify(serialize_citizen_ticket(g))

    @app.post("/api/grievances/<grievance_id>/confirm")
    def api_confirm_grievance(grievance_id: str):
        gid = grievance_id.strip().upper()
        denied = _require_ticket_or_officer(gid, allow_officer=False)
        if denied:
            return denied
        try:
            with lock:
                g = db.confirm_grievance(gid)
        except InvalidStatusTransitionError as exc:
            return jsonify({"error": str(exc)}), 409
        except ValueError:
            return jsonify({"error": "An officer still needs to finish work on this ticket."}), 409
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        tracer.score_trace(
            trace_url_or_id=g.get("langfuse_trace_url"),
            name="citizen_confirmed",
            value=1.0,
            comment="Citizen confirmed auto-resolution",
        )
        return jsonify(serialize_citizen_ticket(g))

    @app.post("/api/grievances/<grievance_id>/dispute")
    def api_dispute_grievance(grievance_id: str):
        gid = grievance_id.strip().upper()
        denied = _require_ticket_or_officer(gid, allow_officer=False)
        if denied:
            return denied
        body = request.get_json(silent=True) or {}
        reason = str(body.get("reason") or "Issue still unresolved").strip()
        try:
            with lock:
                g = db.dispute_grievance(gid, reason=reason)
        except InvalidStatusTransitionError as exc:
            return jsonify({"error": str(exc)}), 409
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        tracer.score_trace(
            trace_url_or_id=g.get("langfuse_trace_url"),
            name="citizen_confirmed",
            value=0.0,
            comment=f"Citizen disputed: {reason}",
        )
        return jsonify(serialize_citizen_ticket(g))

    @app.patch("/api/grievances/<grievance_id>/assign")
    def api_officer_assign(grievance_id: str):
        officer_id = _authenticated_officer()
        if officer_id is None:
            return jsonify({"error": "Valid X-Officer-Token header required."}), 401
        body = request.get_json(silent=True) or {}
        cat_id = str(body.get("category_id") or "").strip().upper()
        dept_id = str(body.get("department_id") or "").strip().upper()
        assignee = str(body.get("assignee") or "").strip()
        gid = grievance_id.strip().upper()
        try:
            with lock:
                if cat_id:
                    g = db.complete_manual_triage(
                        gid,
                        cat_id,
                        dept_id or None,
                        assignee,
                        officer_id=officer_id,
                    )
                else:
                    if not dept_id:
                        return jsonify({"error": "department_id is required."}), 400
                    g = db.officer_assign(gid, dept_id, assignee, officer_id=officer_id)
        except InvalidStatusTransitionError as exc:
            return jsonify({"error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not g:
            return jsonify({"error": "Ticket or department not found."}), 404
        return jsonify(serialize_officer_ticket(g))

    @app.patch("/api/grievances/<grievance_id>/status")
    def api_officer_status(grievance_id: str):
        officer_id = _authenticated_officer()
        if officer_id is None:
            return jsonify({"error": "Valid X-Officer-Token header required."}), 401
        body = request.get_json(silent=True) or {}
        status = str(body.get("status") or "Resolved").strip()
        resolution_text = str(body.get("resolution_text") or "Resolved by duty officer.").strip()
        try:
            with lock:
                g = db.officer_update_status(
                    grievance_id.strip().upper(), status, resolution_text, officer_id=officer_id
                )
        except InvalidStatusTransitionError as exc:
            return jsonify({"error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        return jsonify(serialize_officer_ticket(g))

    @app.patch("/api/groups/<group_id>")
    def api_group_action(group_id: str):
        officer_id = _authenticated_officer()
        if officer_id is None:
            return jsonify({"error": "Valid X-Officer-Token header required."}), 401
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "APPROVE").strip().upper()
        with lock:
            res = db.update_group_status(group_id.strip().upper(), action, officer_id=officer_id)
        if not res:
            return jsonify({"error": f"Group {group_id} not found."}), 404
        return jsonify(res)

    @app.post("/api/work-orders")
    def api_work_orders():
        denied = _require_officer()
        if denied:
            return denied
        body = request.get_json(silent=True) or {}
        gid = str(body.get("grievance_id") or "").strip().upper()
        dept_id = str(body.get("department_id") or "").strip().upper()
        event_type = str(body.get("event_type") or "ROUTING").strip().upper()
        if not gid or not dept_id:
            return jsonify({"error": "grievance_id and department_id are required."}), 400
        raw_payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        safe_payload = mask_value(
            {
                "grievance_id": gid,
                "department_id": dept_id,
                "event_type": event_type,
                "note": str(raw_payload.get("note") or body.get("note") or "")[:300],
            }
        )
        with lock:
            dept = db.get_department(dept_id)
            if not dept:
                return jsonify({"error": f"Department {dept_id} not found."}), 404
            wo = db.record_work_order(
                grievance_id=gid,
                department_id=dept_id,
                mock_webhook_id=dept["mock_webhook_id"],
                event_type=event_type,
                payload=safe_payload,
            )
        return jsonify(wo), 201

    @app.get("/api/audits")
    @app.get("/api/audit-logs")
    def api_audits():
        denied = _require_officer()
        if denied:
            return denied
        with lock:
            rows = db.list_recent_audits(_safe_limit(request.args.get("limit"), default=20, max_val=200))
        return jsonify({"items": rows})

    @app.post("/api/bench")
    def api_bench():
        denied = _require_officer()
        if denied:
            return denied
        body = request.get_json(silent=True) or {}
        use_intake = bool(body.get("use_intake", True)) and (intake_client is not None)
        results = []
        d1_latencies: list[float] = []
        try:
            for label, text in BENCH_CASES:
                if use_intake and intake_client is not None:
                    ir = intake_client.parse(text, known_localities=known_areas)
                else:
                    ir = build_direct_intake(text)
                out = _process_confirmed(
                    raw_text=ir.raw_text,
                    normalized_english=ir.normalized_english,
                    language=ir.language,
                    taluka=ir.broad_location_taluka,
                    locality=ir.broad_location_locality,
                    ai_summary=ir.ai_summary,
                    intake_model=ir.model,
                    intake_ms=ir.latency_ms,
                    intake_channel="BENCH_WEB",
                )
                d1_latencies.append(out["timings"]["decision1_ms"])
                results.append(
                    {
                        "label": label,
                        "grievance_id": out["grievance_id"],
                        "category_id": out["category"]["category_id"] if out["category"] is not None else None,
                        "confidence": out["signals"]["confidence"],
                        "decision": out["decision"],
                        "timings": out["timings"],
                    }
                )
        except Exception as exc:
            req_id = uuid.uuid4().hex[:8]
            logger.warning("api_bench failed req_id=%s err_type=%s", req_id, type(exc).__name__)
            return jsonify({"error": "Benchmark run failed.", "request_id": req_id}), 500

        return jsonify(
            {
                "results": results,
                "stats": {
                    "min_ms": round(min(d1_latencies), 2) if d1_latencies else 0,
                    "avg_ms": round(statistics.mean(d1_latencies), 2) if d1_latencies else 0,
                    "max_ms": round(max(d1_latencies), 2) if d1_latencies else 0,
                },
            }
        )

    # Register all enabled extensions in deterministic order (E01..E07 + reminders), then migrate & fail-fast.
    if settings.enable_ext_01_live_policy:
        from .extensions.governance.activation import register_e01

        app.extensions["axiom_e01_service"] = register_e01(
            db.registry, db, decision_engine=decision_engine
        )

    if settings.enable_ext_02_prompt_injection:
        from .extensions.intelligence.injection import register_e02

        register_e02(db.registry, enabled=True, conn=db.conn, clock=db.clock)

    if settings.enable_ext_03_dept_dependencies:
        from .extensions.operations.e03 import register_e03

        app.extensions["axiom_e03_service"] = register_e03(db.registry, db)

    if settings.enable_ext_04_field_verification:
        from .extensions.operations.e04 import register_e04

        app.extensions["axiom_e04_service"] = register_e04(db.registry, db)

    if settings.enable_ext_05_offline_resilience:
        from .extensions.governance.idempotency import register_e05
        from .extensions.intelligence.reminders import register_reminders

        app.extensions["axiom_e05_service"] = register_e05(db.registry, db)
        register_reminders(db.registry, enabled=True)

    if settings.enable_ext_06_recurring_hotspots:
        from .extensions.intelligence.hotspots import register_e06

        register_e06(db.registry, enabled=True)

    if settings.enable_ext_07_escalation_ladder:
        from .extensions.intelligence.escalation import register_e07

        register_e07(
            db.registry,
            enabled=True,
            clock=db.clock,
            resolve_policy=db.registry.resolve_policy,
        )

    from .extensions.migrations import run_extension_migrations

    run_extension_migrations(db.conn, is_postgres=(db.backend == "postgres"))
    db.registry.validate_enabled_flags(settings.extension_flags())

    ext_ctx = ExtensionAppContext(
        db=db,
        lock=lock,
        settings=settings,
        registry=db.registry,
        require_officer=_require_officer,
        authenticated_officer=_authenticated_officer,
        require_ticket_or_officer=_require_ticket_or_officer,
    )
    from .accounts import AccountStore
    from .auth import create_admin_officers_blueprint, create_auth_blueprint

    account_store = AccountStore(db)
    account_store.bootstrap_admin_from_env()
    app.extensions["axiom_account_store"] = account_store
    app.register_blueprint(
        create_auth_blueprint(
            officer_tokens=officer_tokens,
            senior_officers=settings.senior_officers,
            authenticated_officer=_authenticated_officer,
            account_store=account_store,
        )
    )
    def _refresh_reference_cache() -> None:
        fresh_cats = db.get_categories()
        if isinstance(categories, list):
            categories[:] = fresh_cats
        elif isinstance(categories, dict):
            categories.clear()
            categories.update(fresh_cats)
        fresh_areas = db.get_known_localities()
        if isinstance(known_areas, list):
            known_areas[:] = fresh_areas
        elif isinstance(known_areas, set):
            known_areas.clear()
            known_areas.update(fresh_areas)

    app.register_blueprint(
        create_admin_officers_blueprint(
            account_store=account_store,
            authenticated_officer=_authenticated_officer,
            db=db,
            csv_dir=settings.csv_dir,
            on_reseed=_refresh_reference_cache,
        )
    )
    from .exports import create_export_blueprint

    app.register_blueprint(create_export_blueprint(db=db, lock=lock, require_officer=_require_officer))
    register_extension_blueprints(app, ext_ctx)

    from .video_uploads import register_video_blueprint

    register_video_blueprint(app, db=db, require_ticket_or_officer=_require_ticket_or_officer)

    from .live_call import register_live_call_blueprint

    register_live_call_blueprint(app, gemini_api_key=settings.gemini_api_key)

    return app


def main() -> None:
    app = create_app()
    port = int(os.getenv("PORT", "5050"))
    app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    main()
