from __future__ import annotations

from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.web import create_app


def _csv_dir() -> Path:
    d = Path(__file__).resolve().parents[2] / "data" / "municipal_csvs"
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
        officer_api_token="test-officer-tok",
        officer_tokens={"priya": "test-officer-tok"},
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
        db_path=tmp_path / "j3.db",
        database_url="",
        qdrant_url="",
    )
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    seed_db.close()

    class _StubEngine:
        MODEL_NAME = "stub-j3"

        def evaluate(self, _text: str):
            raise AssertionError("Not used in J3 loader tests")

    app = create_app(settings=settings, decision_engine_override=_StubEngine())
    return app.test_client()


def test_scripts_are_served(tmp_path: Path) -> None:
    """T1: All four extension scripts return HTTP 200."""
    client = _make_client(tmp_path)
    for name in ("loader.js", "intelligence.js", "governance.js", "operations.js"):
        r = client.get(f"/static/extensions/{name}")
        assert r.status_code == 200, f"{name} returned {r.status_code}"


def test_pages_load_scripts(tmp_path: Path) -> None:
    """T2: Both / and /console load loader.js first, then the three module scripts."""
    client = _make_client(tmp_path)
    ordered = (
        "/static/extensions/loader.js",
        "/static/extensions/intelligence.js",
        "/static/extensions/governance.js",
        "/static/extensions/operations.js",
    )
    for path in ("/", "/console"):
        html = client.get(path).get_data(as_text=True)
        positions = [html.find(src) for src in ordered]
        assert all(p >= 0 for p in positions), f"{path} missing one or more scripts: {positions}"
        assert positions == sorted(positions), f"{path} loaded scripts out of order: {positions}"


def test_slots_still_exist(tmp_path: Path) -> None:
    """T3: Guard — all six extension slots exist across / and /console."""
    client = _make_client(tmp_path)
    citizen_html = client.get("/").get_data(as_text=True)
    console_html = client.get("/console").get_data(as_text=True)
    for slot in ("citizen-form", "citizen-ticket"):
        assert f'data-ext-slot="{slot}"' in citizen_html
    for slot in ("officer-ticket", "module-intelligence", "module-governance", "module-operations"):
        assert f'data-ext-slot="{slot}"' in console_html
