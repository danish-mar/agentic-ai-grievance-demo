from __future__ import annotations

from typing import Any

from flask import Blueprint, current_app, jsonify, request


def register_routes(bp: Blueprint) -> None:
    """Register E05 offline drafts & lost-reply token recovery routes."""
    from ..http import get_extension_context

    def _e05_service_or_error() -> tuple[Any, Any]:
        ctx = get_extension_context()
        if not ctx.flags.get("E05", False):
            return None, (jsonify({"error": "E05 offline resilience extension is disabled."}), 404)
        svc = current_app.extensions.get("axiom_e05_service")
        if svc is None:
            return None, (jsonify({"error": "E05 draft service is not initialized."}), 503)
        return svc, None

    @bp.post("/drafts")
    def save_governance_draft():
        svc, err = _e05_service_or_error()
        if err:
            return err
        ctx = get_extension_context()
        body = request.get_json(silent=True) or {}
        draft_id = str(body.get("draft_id") or "").strip()
        payload = body.get("payload")
        if not draft_id:
            return jsonify({"error": "draft_id is required."}), 400
        if not isinstance(payload, dict):
            return jsonify({"error": "payload must be a JSON object."}), 400
        idem_key = str(body.get("idempotency_key") or "").strip() or None
        try:
            with ctx.lock:
                saved = svc.save_draft(draft_id, payload, idempotency_key=idem_key)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(saved), 201

    @bp.get("/drafts/<draft_id>")
    def get_governance_draft(draft_id: str):
        svc, err = _e05_service_or_error()
        if err:
            return err
        ctx = get_extension_context()
        with ctx.lock:
            draft = svc.get_draft(draft_id)
        if draft is None:
            return jsonify({"error": "Draft not found."}), 404
        return jsonify(draft), 200

    @bp.post("/recover")
    def recover_governance_ticket_access():
        svc, err = _e05_service_or_error()
        if err:
            return err
        ctx = get_extension_context()
        body = request.get_json(silent=True) or {}
        idem_key = str(body.get("idempotency_key") or "").strip()
        recovery_nonce = str(body.get("recovery_nonce") or "").strip()
        if not idem_key or not recovery_nonce:
            return jsonify({"error": "idempotency_key and recovery_nonce are required."}), 400
        with ctx.lock:
            recovered = svc.recover_ticket_access(idem_key, recovery_nonce)
        if recovered is None:
            return jsonify({"error": "Invalid idempotency_key or recovery_nonce."}), 403
        return jsonify(recovered), 200
