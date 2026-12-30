"""Gemini Live Duplex 1 (Live Interactions API / WebRTC) voice call blueprint for /call."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

from flask import Blueprint, Flask, jsonify, render_template

GEMINI_LIVE_MODEL = "gemini-live-1"
GEMINI_LIVE_API_VERSION = "v1beta"
GEMINI_LIVE_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_VOICE = "Fola"
DEFAULT_LANGUAGE = "en-US"

CIVIC_CALL_SYSTEM_INSTRUCTION = (
    "You are AXIOM ZERO's helpful, calm civic grievance voice assistant. "
    "Greet the caller warmly and help them clearly describe their issue, location (zone/taluka and locality/landmark), "
    "and how long it has been happening. You understand English, Hindi, Marathi, and Minglish. "
    "Keep replies brief and conversational (1-2 sentences). "
    "Never ask for Aadhaar, PAN, bank details, or unnecessary personal information. "
    "Never promise a legal outcome or auto-reject any complaint. "
    "Once you know the issue and approximate location and the caller confirms they want to file it, "
    "call the file_grievance tool IMMEDIATELY. Never claim a ticket is filed until file_grievance returns "
    "a real grievance_id, and then read that exact grievance_id back to the caller."
)

FILE_GRIEVANCE_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "file_grievance",
    "description": (
        "Register a confirmed civic grievance ticket in AXIOM ZERO after the caller describes the issue "
        "and confirms they want to submit it. Returns the real grievance_id and status."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "complaint": {"type": "string", "description": "Clear English summary of the grievance."},
            "raw_text": {"type": "string", "description": "Original complaint text in the caller's words."},
            "taluka": {"type": "string", "description": "Zone, city, or taluka name (e.g. Campus Zone, Degloor)."},
            "locality": {"type": "string", "description": "Specific building, hostel block, street, or landmark."},
            "language": {"type": "string", "description": "Language code: en, hi, mr, or minglish."},
        },
        "required": ["complaint"],
    },
}


class LiveCallUpstreamError(RuntimeError):
    """Raised when the Gemini Live Interactions API returns an error or invalid payload."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def _default_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise LiveCallUpstreamError(
            f"Gemini Live API returned HTTP {exc.code}: {err_body}",
            status_code=502,
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise LiveCallUpstreamError(f"Gemini Live API request failed: {exc}", status_code=502) from exc


def create_live_duplex_session(
    *,
    api_key: str,
    model: str = GEMINI_LIVE_MODEL,
    voice: str = DEFAULT_VOICE,
    language: str = DEFAULT_LANGUAGE,
    post_json: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a v1beta Live Interactions session (store=false) and mint an ephemeral auth_token."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise LiveCallUpstreamError("GEMINI_API_KEY is not configured on the server.", status_code=503)

    poster = post_json or _default_post_json
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": clean_key,
    }

    interaction_body = {
        "model": model,
        "store": False,
        "system_instruction": CIVIC_CALL_SYSTEM_INSTRUCTION,
        "tools": [FILE_GRIEVANCE_TOOL],
        "generation_config": {
            "thinking_level": "low",
            "speech_config": [{"voice": voice, "language": language}],
        },
    }
    interaction = poster(f"{GEMINI_LIVE_BASE_URL}/interactions", interaction_body, headers)
    interaction_id = str(interaction.get("id") or interaction.get("interaction_id") or "").strip()
    if not interaction_id:
        raise LiveCallUpstreamError("Gemini Live API did not return an interaction id.", status_code=502)

    token_resp = poster(f"{GEMINI_LIVE_BASE_URL}/interactions/{interaction_id}/auth_tokens", {}, headers)
    auth_token = str(token_resp.get("auth_token") or token_resp.get("token") or "").strip()
    if not auth_token:
        raise LiveCallUpstreamError("Gemini Live API did not return an ephemeral auth_token.", status_code=502)

    return {
        "interactionId": interaction_id,
        "authToken": auth_token,
        "model": model,
        "apiVersion": GEMINI_LIVE_API_VERSION,
        "transport": "webrtc",
        "webrtcUrl": f"{GEMINI_LIVE_BASE_URL}/interactions/{interaction_id}:webrtc",
    }


def register_live_call_blueprint(app: Flask, *, gemini_api_key: str = "") -> None:
    """Register `/call` (Android/mobile voice prototype) and `/api/call/*` endpoints."""
    bp = Blueprint("gemini_live_call", __name__)

    def _active_key() -> str:
        return (gemini_api_key or os.getenv("GEMINI_API_KEY") or "").strip()

    @bp.get("/call")
    def call_page():
        return render_template(
            "call.html",
            live_model=GEMINI_LIVE_MODEL,
            live_configured=bool(_active_key()),
        )

    @bp.get("/api/call/status")
    def call_status():
        return jsonify(
            {
                "configured": bool(_active_key()),
                "model": GEMINI_LIVE_MODEL,
                "api_version": GEMINI_LIVE_API_VERSION,
                "transport": "webrtc",
            }
        )

    @bp.post("/api/call/session")
    def create_call_session():
        try:
            session_info = create_live_duplex_session(
                api_key=_active_key(),
                model=os.getenv("GEMINI_LIVE_MODEL", GEMINI_LIVE_MODEL).strip() or GEMINI_LIVE_MODEL,
                voice=os.getenv("GEMINI_LIVE_VOICE", DEFAULT_VOICE).strip() or DEFAULT_VOICE,
                language=os.getenv("GEMINI_LIVE_LANGUAGE", DEFAULT_LANGUAGE).strip() or DEFAULT_LANGUAGE,
            )
        except LiveCallUpstreamError as exc:
            return jsonify({"error": str(exc)}), exc.status_code
        return jsonify(session_info), 201

    app.register_blueprint(bp)
