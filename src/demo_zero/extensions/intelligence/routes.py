from __future__ import annotations

from typing import Any

from flask import Blueprint, jsonify, request

from .escalation import get_escalation_timeline
from .hotspots import detect_hotspots, list_hotspot_proposals, review_hotspot_proposal
from .injection import get_blocked_badge, list_security_events
from .reminders import list_reminders


def run_time_checks(db: Any, registry: Any, flags: dict[str, bool]) -> dict[str, int]:
    """Run escalation (E07) and simulated reminder (E05) checks inside caller's transaction.

    Never commits or rolls back; caller owns the atomic clock + checks transaction.
    """
    from . import escalation as _e07
    from . import reminders as _e05

    esc_count = 0
    rem_count = 0
    clock = getattr(registry, "clock", None) or getattr(db, "clock", None)
    if flags.get("E07", False):
        esc_created = _e07.run_escalation_check(
            db.conn,
            clock=clock,
            resolve_policy=getattr(registry, "resolve_policy", None),
            enabled=True,
        )
        esc_count = len(esc_created)
    if flags.get("E05", False):
        rem_created = _e05.run_reminder_check(
            db.conn,
            clock=clock,
            enabled=True,
        )
        rem_count = len(rem_created)
    return {"escalations": esc_count, "reminders": rem_count}


def register_routes(bp: Blueprint) -> None:
    """Register the six officer-only intelligence routes (E02, E05, E06, E07)."""
    from ..http import get_extension_context

    def _guard(flag_code: str) -> tuple[Any, Any]:
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return None, denied
        if not ctx.flags.get(flag_code, False):
            return None, (jsonify({"error": f"{flag_code} extension is disabled."}), 404)
        return ctx, None

    @bp.get("/grievances/<grievance_id>/security-events")
    def get_security_events_route(grievance_id: str):
        ctx, err = _guard("E02")
        if err:
            return err
        with ctx.lock:
            events = list_security_events(ctx.db.conn, grievance_id=grievance_id)
            badge = get_blocked_badge(ctx.db.conn, grievance_id)
        return jsonify({"grievance_id": grievance_id, "events": events, "badge": badge}), 200

    @bp.post("/hotspots/detect")
    def detect_hotspots_route():
        ctx, err = _guard("E06")
        if err:
            return err
        with ctx.lock:
            created = detect_hotspots(ctx.db.conn, clock=ctx.db.clock, enabled=True)
            ctx.db.conn.commit()
            all_proposals = list_hotspot_proposals(ctx.db.conn)
        return jsonify({"created": created, "count": len(created), "hotspots": all_proposals}), 200

    @bp.get("/hotspots")
    def list_hotspots_route():
        ctx, err = _guard("E06")
        if err:
            return err
        status = str(request.args.get("status") or "").strip().upper() or None
        with ctx.lock:
            proposals = list_hotspot_proposals(ctx.db.conn, status=status)
        return jsonify({"hotspots": proposals, "count": len(proposals)}), 200

    @bp.post("/hotspots/<proposal_id>/review")
    def review_hotspot_route(proposal_id: str):
        ctx, err = _guard("E06")
        if err:
            return err
        body = request.get_json(silent=True) or {}
        decision = str(body.get("decision") or "").strip()
        note = str(body.get("note") or "")
        officer_id = ctx.authenticated_officer() or "officer"
        try:
            with ctx.lock:
                updated = review_hotspot_proposal(
                    ctx.db.conn,
                    proposal_id,
                    decision,
                    officer_id=officer_id,
                    note=note,
                    clock=ctx.db.clock,
                )
                if updated is not None:
                    ctx.db.conn.commit()
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if updated is None:
            return jsonify({"error": "Hotspot proposal not found."}), 404
        return jsonify(updated), 200

    @bp.get("/grievances/<grievance_id>/escalations")
    def get_escalations_route(grievance_id: str):
        ctx, err = _guard("E07")
        if err:
            return err
        with ctx.lock:
            events = get_escalation_timeline(ctx.db.conn, grievance_id)
        return jsonify({"grievance_id": grievance_id, "escalations": events}), 200

    @bp.get("/grievances/<grievance_id>/reminders")
    def get_reminders_route(grievance_id: str):
        ctx, err = _guard("E05")
        if err:
            return err
        with ctx.lock:
            reminders = list_reminders(ctx.db.conn, grievance_id=grievance_id)
        return jsonify({"grievance_id": grievance_id, "reminders": reminders}), 200
