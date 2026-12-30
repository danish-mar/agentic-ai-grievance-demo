from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.exports import sanitize_csv_cell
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
        officer_tokens={"priya": "priya-tok"},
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
        db_path=tmp_path / "export.db",
        database_url="",
        qdrant_url="",
    )
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    seed_db.close()

    class _StubEngine:
        MODEL_NAME = "stub-export"

        def evaluate(self, _text: str):
            raise AssertionError("Not used in CSV export tests")

    app = create_app(settings=settings, decision_engine_override=_StubEngine())
    return app.test_client()


_ENDPOINTS = (
    ("/api/export/grievances.csv", "grievances.csv", "grievance_id"),
    ("/api/export/groups.csv", "incident_groups.csv", "group_id"),
    ("/api/export/sla.csv", "sla_overdue.csv", "days_overdue"),
    ("/api/export/workorders.csv", "work_orders.csv", "event_type"),
    ("/api/export/departments.csv", "departments.csv", "department_id"),
    ("/api/export/audit.csv", "audit_trail.csv", "actor"),
)


def test_sanitize_csv_cell_prevents_formula_injection() -> None:
    assert sanitize_csv_cell("=HYPERLINK('http://x')") == "'=HYPERLINK('http://x')"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-2") == "'-2"
    assert sanitize_csv_cell("@SUM(A1)") == "'@SUM(A1)"
    assert sanitize_csv_cell("\tbad") == "'\tbad"
    assert sanitize_csv_cell("\rbad") == "'\rbad"
    assert sanitize_csv_cell({"a": 1}) == '{"a": 1}'
    assert sanitize_csv_cell(["x", "y"]) == '["x", "y"]'
    assert sanitize_csv_cell(None) == ""
    assert sanitize_csv_cell("Normal Marathi पाणी") == "Normal Marathi पाणी"


def test_exports_require_officer_auth(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    for url, _fname, _col in _ENDPOINTS:
        assert client.get(url).status_code == 401


def test_all_export_endpoints_return_valid_utf8_bom_csv(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    headers = {"X-Officer-Token": "priya-tok"}
    for url, fname, expected_col in _ENDPOINTS:
        r = client.get(url, headers=headers)
        assert r.status_code == 200, f"{url} returned {r.status_code}"
        assert r.mimetype == "text/csv"
        assert f'filename="{fname}"' in r.headers.get("Content-Disposition", "")
        text = r.data.decode("utf-8")
        assert text.startswith("\ufeff"), f"{url} missing UTF-8 BOM"
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
        assert len(rows) >= 1
        assert expected_col in rows[0]


def test_departments_csv_contains_seeded_rows(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    r = client.get("/api/export/departments.csv", headers={"X-Officer-Token": "priya-tok"})
    rows = list(csv.reader(io.StringIO(r.data.decode("utf-8").lstrip("\ufeff"))))
    assert len(rows) > 1


def test_console_serves_csv_export_script(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    html = client.get("/console")
    assert html.status_code == 200
    assert b"/static/js/csv_export.js" in html.data
    assert client.get("/static/js/csv_export.js").status_code == 200
