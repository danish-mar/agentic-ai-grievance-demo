from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.live_call import (
    GEMINI_LIVE_API_VERSION,
    GEMINI_LIVE_BASE_URL,
    GEMINI_LIVE_MODEL,
    LiveCallUpstreamError,
    create_live_duplex_session,
)
from demo_zero.web import create_app

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"


def _has_csv_pack(csv_dir: Path) -> bool:
    return all((csv_dir / name).is_file() for name in REQUIRED_CSVS)


def _make_client(tmp_path: Path, *, gemini_key: str = "") -> Any:
    base = Settings.from_env()
    csv_dir = base.csv_dir if _has_csv_pack(base.csv_dir) else UNSEEN_COLLEGE_CSV_DIR
    settings = replace(
        base,
        csv_dir=csv_dir,
        db_path=tmp_path / "live_call.db",
        database_url="",
        qdrant_url="",
        qdrant_api_key="",
        xkiro_api_key="",
        gemini_api_key=gemini_key,
        sarvam_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_public_traces=False,
        embedding_model="local",
    )
    app = create_app(settings=settings)
    app.config["TESTING"] = True
    return app.test_client()


def test_create_live_duplex_session_uses_v1beta_store_false_and_ephemeral_token() -> None:
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def fake_post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        calls.append((url, payload, headers))
        if url.endswith("/interactions"):
            return {"id": "int_abc123"}
        if url.endswith("/interactions/int_abc123/auth_tokens"):
            return {"auth_token": "auth_tokens/ephemeral_xyz"}
        raise AssertionError(f"Unexpected URL: {url}")

    out = create_live_duplex_session(api_key="super-secret-gemini-key", post_json=fake_post)

    assert out["interactionId"] == "int_abc123"
    assert out["authToken"] == "auth_tokens/ephemeral_xyz"
    assert out["model"] == GEMINI_LIVE_MODEL == "gemini-live-1"
    assert out["apiVersion"] == GEMINI_LIVE_API_VERSION == "v1beta"
    assert out["transport"] == "webrtc"
    assert out["webrtcUrl"] == f"{GEMINI_LIVE_BASE_URL}/interactions/int_abc123:webrtc"
    assert "super-secret-gemini-key" not in str(out)

    assert calls[0][0] == f"{GEMINI_LIVE_BASE_URL}/interactions"
    assert calls[0][1]["model"] == "gemini-live-1"
    assert calls[0][1]["store"] is False
    tools = calls[0][1].get("tools") or []
    assert any(t.get("type") == "function" and t.get("name") == "file_grievance" for t in tools)
    assert any(t.get("type") == "function" and t.get("name") == "check_ticket_status" for t in tools)
    assert calls[1][0] == f"{GEMINI_LIVE_BASE_URL}/interactions/int_abc123/auth_tokens"


def test_create_live_duplex_session_missing_key_raises_503() -> None:
    with pytest.raises(LiveCallUpstreamError) as exc_info:
        create_live_duplex_session(api_key="")
    assert exc_info.value.status_code == 503


def test_call_routes_render_status_and_fail_cleanly_without_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    client = _make_client(tmp_path, gemini_key="")

    page = client.get("/call")
    assert page.status_code == 200
    assert b"gemini-live-1" in page.data
    assert b"citizen_call.js" in page.data

    st = client.get("/api/call/status")
    assert st.status_code == 200
    assert st.get_json() == {
        "configured": False,
        "model": "gemini-live-1",
        "api_version": "v1beta",
        "transport": "webrtc",
    }

    sess = client.post("/api/call/session")
    assert sess.status_code == 503


def test_call_session_endpoint_never_leaks_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_key = "AIza-SECRET-DO-NOT-LEAK"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)
    monkeypatch.setattr(
        "demo_zero.live_call._default_post_json",
        lambda url, payload, headers, timeout=15.0: (
            {"id": "int_live_99"}
            if url.endswith("/interactions")
            else {"auth_token": "auth_tokens/short_lived_tok"}
        ),
    )
    client = _make_client(tmp_path, gemini_key=secret_key)
    r = client.post("/api/call/session")
    assert r.status_code == 201
    raw = r.get_data(as_text=True)
    assert secret_key not in raw
    assert r.get_json()["authToken"] == "auth_tokens/short_lived_tok"
    assert r.get_json()["model"] == "gemini-live-1"


def test_call_ringtone_endpoint_and_vaani_prompt(tmp_path: Path) -> None:
    from demo_zero.live_call import CIVIC_CALL_SYSTEM_INSTRUCTION

    assert "Vaani" in CIVIC_CALL_SYSTEM_INSTRUCTION
    assert "112" in CIVIC_CALL_SYSTEM_INSTRUCTION
    assert "14416" in CIVIC_CALL_SYSTEM_INSTRUCTION

    client = _make_client(tmp_path)
    rt = client.get("/api/call/ringtone")
    assert rt.status_code == 200
    assert rt.mimetype == "audio/mpeg"
    assert len(rt.data) > 100_000
