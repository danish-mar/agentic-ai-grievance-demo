"""Officer console session authentication blueprint (Login / Sign Out / WhoAmI)."""
from __future__ import annotations

import hmac
from collections.abc import Callable

from flask import Blueprint, jsonify, request, session

SESSION_OFFICER_KEY = "officer_id"


def create_auth_blueprint(
    *,
    officer_tokens: dict[str, str],
    senior_officers: set[str] | frozenset[str],
    authenticated_officer: Callable[[], str | None],
) -> Blueprint:
    """Create the `/api/auth/*` blueprint backed by signed HttpOnly session cookies.

    Reuses the existing `OFFICER_TOKENS` and `SENIOR_OFFICERS` configuration with zero
    breaking changes to header-based (`X-Officer-Token`) API callers.
    """
    bp = Blueprint("officer_auth", __name__, url_prefix="/api/auth")
    senior_set = {str(s).strip() for s in (senior_officers or ()) if str(s).strip()}

    def _is_senior(officer_id: str | None) -> bool:
        return bool(officer_id and officer_id in senior_set)

    @bp.post("/login")
    def login():
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid JSON body."}), 400

        officer_id_raw = str(body.get("officer_id") or "").strip()
        token = str(body.get("token") or "").strip()
        if not token:
            return jsonify({"error": "Access token is required."}), 400

        matched_officer: str | None = None
        if officer_id_raw:
            expected = officer_tokens.get(officer_id_raw)
            if expected and hmac.compare_digest(token, expected):
                matched_officer = officer_id_raw
        else:
            for oid, expected in officer_tokens.items():
                if expected and hmac.compare_digest(token, expected):
                    matched_officer = oid
                    break

        if not matched_officer:
            return jsonify({"error": "Invalid officer credentials."}), 401

        session.clear()
        session[SESSION_OFFICER_KEY] = matched_officer
        session.permanent = False
        return jsonify(
            {
                "authenticated": True,
                "officer_id": matched_officer,
                "is_senior": _is_senior(matched_officer),
            }
        )

    @bp.post("/logout")
    def logout():
        session.clear()
        return jsonify({"authenticated": False, "officer_id": None, "is_senior": False})

    @bp.get("/me")
    def me():
        oid = authenticated_officer()
        return jsonify(
            {
                "authenticated": oid is not None,
                "officer_id": oid,
                "is_senior": _is_senior(oid),
            }
        )

    return bp
