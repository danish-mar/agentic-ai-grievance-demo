"""Officer console session authentication & ADMIN RBAC blueprint."""
from __future__ import annotations

import hmac
import os
from collections.abc import Callable
from typing import Any

from flask import Blueprint, jsonify, request, session

from .accounts import (
    ROLE_ADMIN,
    ROLE_LEVEL,
    ROLE_RANK,
    ROLE_SENIOR_OFFICER,
    AccountStore,
    has_min_role,
)

SESSION_OFFICER_KEY = "officer_id"
SESSION_ROLE_KEY = "officer_role"
SESSION_PENDING_TOTP_KEY = "pending_totp_user"


def create_auth_blueprint(
    *,
    officer_tokens: dict[str, str],
    senior_officers: set[str] | frozenset[str],
    authenticated_officer: Callable[[], str | None],
    account_store: AccountStore | None = None,
) -> Blueprint:
    """Create `/api/auth/*` backed by signed HttpOnly session cookies.

    Supports:
    - Dynamic account login (username + password + mandatory TOTP, no role picker)
    - Legacy token login (`OFFICER_TOKENS` / `X-Officer-Token`) for backward compatibility
    """
    bp = Blueprint("officer_auth", __name__, url_prefix="/api/auth")
    senior_set = {str(s).strip() for s in (senior_officers or ()) if str(s).strip()}

    def _is_senior(officer_id: str | None, role: str | None = None) -> bool:
        if role and has_min_role(role, ROLE_SENIOR_OFFICER):
            return True
        return bool(officer_id and officer_id in senior_set)

    def _complete_account_session(pub: dict[str, Any]) -> dict[str, Any]:
        uname = pub["username"]
        role = pub["role"]
        session.clear()
        session[SESSION_OFFICER_KEY] = uname
        session[SESSION_ROLE_KEY] = role
        session.permanent = False
        return {
            "authenticated": True,
            "officer_id": uname,
            "display_name": pub["display_name"],
            "role": role,
            "level": pub["level"],
            "rank": pub["rank"],
            "department_id": pub["department_id"],
            "totp_enabled": pub["totp_enabled"],
            "is_senior": _is_senior(uname, role),
        }

    @bp.post("/login")
    def login():
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid JSON body."}), 400

        username_raw = str(body.get("username") or body.get("officer_id") or "").strip()
        password = body.get("password")
        totp_code = str(body.get("totp_code") or "").strip()

        # Dynamic account authentication (username + password -> auto-resolved role + TOTP)
        if password is not None and str(password) != "":
            if account_store is None:
                return jsonify({"error": "Account authentication is not enabled."}), 501
            if not username_raw:
                return jsonify({"error": "Username is required."}), 400
            raw = account_store.verify_password(username_raw, str(password))
            if raw is None:
                return jsonify({"error": "Invalid username or password."}), 401
            uname = str(raw["username"])

            require_totp = os.getenv("REQUIRE_TOTP", "true").strip().lower() not in {"0", "false", "no", "off"}
            if not require_totp:
                pub = account_store.get_public(uname)
                assert pub is not None
                return jsonify(_complete_account_session(pub))

            if not bool(raw.get("totp_enabled")):
                session.clear()
                session[SESSION_PENDING_TOTP_KEY] = uname
                return jsonify(
                    {
                        "authenticated": False,
                        "totp_setup_required": True,
                        "username": uname,
                    }
                )

            if not totp_code:
                session.clear()
                session[SESSION_PENDING_TOTP_KEY] = uname
                return jsonify(
                    {
                        "authenticated": False,
                        "totp_required": True,
                        "username": uname,
                    }
                )

            if not account_store.verify_account_totp(uname, totp_code):
                return jsonify({"error": "Invalid 6-digit authenticator code."}), 401
            pub = account_store.get_public(uname)
            assert pub is not None
            return jsonify(_complete_account_session(pub))

        # Legacy token-based login (backward-compatible with existing tests & API callers)
        token = str(body.get("token") or "").strip()
        if not token:
            return jsonify({"error": "Password or access token is required."}), 400

        matched_officer: str | None = None
        if username_raw:
            expected = officer_tokens.get(username_raw)
            if expected and hmac.compare_digest(token, expected):
                matched_officer = username_raw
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

    @bp.post("/totp/setup")
    def totp_setup():
        if account_store is None:
            return jsonify({"error": "Account authentication is not enabled."}), 501
        pending = str(session.get(SESSION_PENDING_TOTP_KEY) or "").strip()
        if not pending:
            return jsonify({"error": "Sign in with username and password first."}), 401
        raw = account_store.get_raw(pending)
        if not raw or not bool(raw.get("active")):
            session.clear()
            return jsonify({"error": "Account unavailable."}), 401
        if bool(raw.get("totp_enabled")):
            return jsonify({"error": "Authenticator is already configured for this account."}), 409
        secret, otpauth_uri = account_store.begin_totp_setup(pending)
        import segno

        qr_data_uri = segno.make(otpauth_uri, error="m").svg_data_uri(scale=5, border=2, dark="#0f1f30", light="#ffffff")
        return jsonify(
            {
                "username": pending,
                "secret": secret,
                "otpauth_uri": otpauth_uri,
                "qr_data_uri": qr_data_uri,
            }
        )

    @bp.post("/totp/verify")
    def totp_verify():
        if account_store is None:
            return jsonify({"error": "Account authentication is not enabled."}), 501
        pending = str(session.get(SESSION_PENDING_TOTP_KEY) or "").strip()
        if not pending:
            return jsonify({"error": "Sign in with username and password first."}), 401
        body = request.get_json(silent=True) or {}
        code = str(body.get("code") or body.get("totp_code") or "").strip()
        raw = account_store.get_raw(pending)
        if not raw or not bool(raw.get("active")):
            session.clear()
            return jsonify({"error": "Account unavailable."}), 401

        if bool(raw.get("totp_enabled")):
            ok = account_store.verify_account_totp(pending, code)
        else:
            ok = account_store.confirm_totp_setup(pending, code)
        if not ok:
            return jsonify({"error": "Invalid 6-digit authenticator code."}), 401

        pub = account_store.get_public(pending)
        assert pub is not None
        return jsonify(_complete_account_session(pub))

    @bp.post("/logout")
    def logout():
        session.clear()
        return jsonify({"authenticated": False, "officer_id": None, "is_senior": False})

    @bp.get("/me")
    def me():
        oid = authenticated_officer()
        if not oid:
            return jsonify({"authenticated": False, "officer_id": None, "is_senior": False})
        pub = account_store.get_public(oid) if account_store is not None else None
        if pub is not None and session.get(SESSION_ROLE_KEY):
            return jsonify(
                {
                    "authenticated": True,
                    "officer_id": pub["username"],
                    "display_name": pub["display_name"],
                    "role": pub["role"],
                    "level": pub["level"],
                    "rank": pub["rank"],
                    "department_id": pub["department_id"],
                    "totp_enabled": pub["totp_enabled"],
                    "is_senior": _is_senior(pub["username"], pub["role"]),
                }
            )
        return jsonify({"authenticated": True, "officer_id": oid, "is_senior": _is_senior(oid)})

    return bp


def create_admin_officers_blueprint(
    *,
    account_store: AccountStore,
    authenticated_officer: Callable[[], str | None],
) -> Blueprint:
    """ADMIN-only `/api/admin/officers` RBAC blueprint."""
    bp = Blueprint("admin_officers", __name__, url_prefix="/api/admin/officers")

    def _require_admin() -> tuple[dict[str, Any] | None, Any]:
        oid = authenticated_officer()
        if not oid:
            return None, (jsonify({"error": "Authentication required."}), 401)
        pub = account_store.get_public(oid)
        if not pub or not pub["active"]:
            return None, (jsonify({"error": "Admin account required."}), 403)
        if not has_min_role(pub["role"], ROLE_ADMIN):
            return None, (jsonify({"error": "Forbidden: ADMIN role required."}), 403)
        return pub, None

    @bp.get("")
    def list_officers():
        _admin, err = _require_admin()
        if err is not None:
            return err
        return jsonify({"items": account_store.list_public()})

    @bp.post("")
    def create_officer():
        _admin, err = _require_admin()
        if err is not None:
            return err
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid JSON body."}), 400
        try:
            created = account_store.create_account(
                username=str(body.get("username") or ""),
                display_name=str(body.get("display_name") or ""),
                password=str(body.get("password") or ""),
                role=str(body.get("role") or ""),
                department_id=body.get("department_id"),
            )
        except ValueError as exc:
            status = 409 if "already exists" in str(exc) else 400
            return jsonify({"error": str(exc)}), status
        return jsonify(created), 201

    @bp.patch("/<username>")
    def update_officer(username: str):
        admin, err = _require_admin()
        if err is not None:
            return err
        assert admin is not None
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid JSON body."}), 400

        target = username.strip().lower()
        if target == admin["username"]:
            if body.get("active") is False:
                return jsonify({"error": "Admins cannot disable their own account."}), 400
            if body.get("role") is not None and str(body.get("role")).strip().upper() != ROLE_ADMIN:
                return jsonify({"error": "Admins cannot demote their own account."}), 400

        dept_val: Any = body["department_id"] if "department_id" in body else ...
        try:
            updated = account_store.update_account(
                target,
                display_name=body.get("display_name"),
                role=body.get("role"),
                department_id=dept_val,
                active=body.get("active") if "active" in body else None,
                reset_password=body.get("reset_password"),
                reset_totp=bool(body.get("reset_totp", False)),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if updated is None:
            return jsonify({"error": "Account not found."}), 404
        return jsonify(updated)

    return bp
