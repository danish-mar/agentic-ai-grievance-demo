from __future__ import annotations

from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.web import create_app


def _csv_dir() -> Path:
    d = Path(__file__).resolve().parent / "data" / "municipal_csvs"
    if not all((d / n).is_file() for n in REQUIRED_CSVS):
        pytest.fail(f"Required municipal CSV pack missing at {d}")
    return d


def _make_client(tmp_path: Path):
    settings = Settings(
        xkiro_api_key="",
        xkiro_base_url="",
        xkiro_model="",
        gemini_api_key="",
        decision_backend="laya",
        laya_model=None,
        laya_device="cpu",
        laya_preload=False,
        laya_serve_url="",
        laya_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_host="",
        embedding_model="local",
        voice_stt_model="",
        officer_api_token="priya-tok",
        officer_tokens={"priya": "priya-tok", "meera": "meera-tok"},
        senior_officers=frozenset({"meera"}),
        confidence_threshold=0.80,
        top2_sensitive_floor=0.15,
        rag_sim_floor=0.35,
        grounding_floor=0.35,
        dup_sim_cutoff=0.85,
        dup_cross_area_cutoff=0.92,
        pii_prob_floor=0.60,
        missing_info_threshold=0.70,
        sla_open_load_floor=0.35,
        csv_dir=_csv_dir(),
        db_path=tmp_path / "auth.db",
        database_url="",
        qdrant_url="",
    )
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    seed_db.close()

    class _StubEngine:
        MODEL_NAME = "stub-auth"

        def evaluate(self, _text: str):
            raise AssertionError("Not used in officer auth tests")

    app = create_app(settings=settings, decision_engine_override=_StubEngine())
    return app.test_client()


def test_me_signed_out_by_default(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    r = client.get("/api/auth/me")
    assert r.status_code == 200
    assert r.get_json() == {"authenticated": False, "officer_id": None, "is_senior": False}
    assert client.get("/api/queue").status_code == 401


def test_login_validation_and_invalid_credentials(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    assert client.post("/api/auth/login", json={}).status_code == 400
    assert client.post("/api/auth/login", json={"token": "   "}).status_code == 400
    assert client.post("/api/auth/login", json={"token": "wrong"}).status_code == 401
    # Officer ID does not match the supplied token
    assert client.post("/api/auth/login", json={"officer_id": "priya", "token": "meera-tok"}).status_code == 401


def test_login_cookie_session_unlocks_protected_routes_and_logout_clears(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    r = client.post("/api/auth/login", json={"token": "priya-tok"})
    assert r.status_code == 200
    assert r.get_json() == {"authenticated": True, "officer_id": "priya", "is_senior": False}

    cookie_hdr = r.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie_hdr
    assert "SameSite=Lax" in cookie_hdr

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.get_json() == {"authenticated": True, "officer_id": "priya", "is_senior": False}

    # Protected endpoint works using session cookie alone (no X-Officer-Token header)
    assert client.get("/api/queue").status_code == 200

    # Explicit invalid header still fails closed even with an active cookie session
    assert client.get("/api/queue", headers={"X-Officer-Token": "bad-tok"}).status_code == 401

    out = client.post("/api/auth/logout")
    assert out.status_code == 200
    assert out.get_json() == {"authenticated": False, "officer_id": None, "is_senior": False}
    assert client.get("/api/auth/me").get_json()["authenticated"] is False
    assert client.get("/api/queue").status_code == 401


def test_login_with_officer_id_reports_senior_flag(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    r = client.post("/api/auth/login", json={"officer_id": "meera", "token": "meera-tok"})
    assert r.status_code == 200
    assert r.get_json() == {"authenticated": True, "officer_id": "meera", "is_senior": True}


def test_header_token_auth_remains_backward_compatible(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    r = client.get("/api/auth/me", headers={"X-Officer-Token": "meera-tok"})
    assert r.status_code == 200
    assert r.get_json() == {"authenticated": True, "officer_id": "meera", "is_senior": True}
    assert client.get("/api/queue", headers={"X-Officer-Token": "priya-tok"}).status_code == 200


def test_console_serves_officer_auth_script(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    html = client.get("/console")
    assert html.status_code == 200
    assert b"/static/js/officer_auth.js" in html.data
    js = client.get("/static/js/officer_auth.js")
    assert js.status_code == 200
