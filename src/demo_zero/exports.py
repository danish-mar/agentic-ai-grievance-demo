"""Officer-authenticated CSV export blueprint across Operations Console pages."""
from __future__ import annotations

import csv
import io
import json
import threading
from collections.abc import Callable
from typing import Any

from flask import Blueprint, Response, jsonify, request

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: Any) -> str:
    """Flatten nested values and guard against CSV formula injection."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    if text and text[0] in _FORMULA_PREFIXES:
        return "'" + text
    return text


def rows_to_csv_response(rows: list[dict[str, Any]], columns: list[str], filename: str) -> Response:
    """Render rows as a UTF-8 BOM CSV attachment so Excel displays HI/MR text cleanly."""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([sanitize_csv_cell(row.get(col)) for col in columns])
    resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _safe_limit(raw: str | None, default: int = 1000, max_limit: int = 5000) -> int:
    try:
        n = int(raw or default)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, max_limit))


def create_export_blueprint(
    *,
    db: Any,
    lock: threading.Lock,
    require_officer: Callable[[], Any],
) -> Blueprint:
    """Create `/api/export/*.csv` endpoints for all core Officer Console pages."""
    bp = Blueprint("csv_exports", __name__, url_prefix="/api/export")

    @bp.get("/grievances.csv")
    def export_grievances():
        denied = require_officer()
        if denied is not None:
            return denied
        limit = _safe_limit(request.args.get("limit"), default=1000)
        with lock:
            rows = db.list_queue_enriched(
                limit=limit,
                status=(request.args.get("status") or "").strip(),
                review_queue=(request.args.get("review_queue") or "").strip(),
                sla_alert=(request.args.get("sla_alert") or "").strip(),
                group_id=(request.args.get("group_id") or "").strip(),
                search=(request.args.get("search") or "").strip(),
                priority=(request.args.get("priority") or "").strip(),
                data_origin=(request.args.get("data_origin") or "").strip(),
            )
        cols = [
            "grievance_id",
            "status",
            "priority",
            "review_queue",
            "category_id",
            "category",
            "department_id",
            "department_name",
            "assignee",
            "broad_location_taluka",
            "broad_location_locality",
            "urgency",
            "sentiment",
            "sensitive",
            "identity_hiding",
            "confidence",
            "sla_days",
            "due_date",
            "sla_alert",
            "sla_risk_reason",
            "policy_rule_applied",
            "data_origin",
            "submitted_date",
            "masked_text",
        ]
        return rows_to_csv_response(rows, cols, "grievances.csv")

    @bp.get("/groups.csv")
    def export_groups():
        denied = require_officer()
        if denied is not None:
            return denied
        status = (request.args.get("status") or "").strip()
        with lock:
            rows = db.list_incident_groups(status=status)
        cols = [
            "group_id",
            "status",
            "category_id",
            "department_id",
            "taluka",
            "locality",
            "ticket_count",
            "member_ids",
            "created_at",
            "updated_at",
            "summary",
        ]
        return rows_to_csv_response(rows, cols, "incident_groups.csv")

    @bp.get("/sla.csv")
    def export_sla():
        denied = require_officer()
        if denied is not None:
            return denied
        limit = _safe_limit(request.args.get("limit"), default=500)
        include_held = (request.args.get("include_held") or "").strip().lower() in {"1", "true", "yes"}
        with lock:
            rows = db.list_overdue_tickets(limit=limit, include_held=include_held)
        if not isinstance(rows, list):
            return jsonify({"error": "Unexpected SLA export payload."}), 500
        cols = [
            "grievance_id",
            "status",
            "priority",
            "category_id",
            "department_id",
            "department_name",
            "assignee",
            "broad_location_taluka",
            "due_date",
            "days_overdue",
            "sla_days",
            "sla_risk_reason",
            "review_queue",
        ]
        return rows_to_csv_response(rows, cols, "sla_overdue.csv")

    @bp.get("/workorders.csv")
    def export_workorders():
        denied = require_officer()
        if denied is not None:
            return denied
        event_type = (request.args.get("event_type") or "").strip()
        limit = _safe_limit(request.args.get("limit"), default=500)
        with lock:
            rows = db.list_work_orders(event_type=event_type, limit=limit)
        cols = [
            "id",
            "grievance_id",
            "event_type",
            "department_id",
            "target_webhook",
            "status",
            "created_at",
            "payload",
        ]
        return rows_to_csv_response(rows, cols, "work_orders.csv")

    @bp.get("/departments.csv")
    def export_departments():
        denied = require_officer()
        if denied is not None:
            return denied
        with lock:
            rows = db.list_departments()
        cols = [
            "department_id",
            "department_name",
            "service_scope",
            "jurisdiction_type",
            "jurisdiction_talukas",
            "contact_channel",
            "webhook_id",
            "escalation_email",
        ]
        return rows_to_csv_response(rows, cols, "departments.csv")

    @bp.get("/audit.csv")
    def export_audit():
        denied = require_officer()
        if denied is not None:
            return denied
        limit = _safe_limit(request.args.get("limit"), default=500)
        with lock:
            rows = db.list_recent_audits(limit=limit)
        cols = [
            "id",
            "grievance_id",
            "actor",
            "action",
            "model",
            "confidence",
            "timestamp",
            "reasoning",
        ]
        return rows_to_csv_response(rows, cols, "audit_trail.csv")

    return bp
