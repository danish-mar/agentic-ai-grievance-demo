from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from demo_zero.config import Settings
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.web import create_app

_MUNICIPAL_CSV_DIR = Path(__file__).resolve().parents[2] / "data" / "municipal_csvs"
_FT_PG = os.environ.get("FT_PG", "").strip()
assert not _FT_PG or urlparse(_FT_PG).hostname in ("127.0.0.1", "localhost"), (
    "FT_PG must point to a local throwaway PostgreSQL instance"
)
assert _FT_PG or not os.environ.get("CI"), (
    "FT_PG is required in CI so PostgreSQL live extension tests are never silently skipped"
)


class StandInDecisionEngine:
    """Deterministic stand-in System One engine that records exact inputs it received."""

    MODEL_NAME = "stub-d1"

    def __init__(self) -> None:
        self.seen_texts: list[str] = []
        self.reloaded_categories: list[list[dict[str, Any]]] = []
        self.next_category_id: str = "C001"
        self.next_confidence: float = 0.92

    def reload_categories(self, categories: list[dict[str, Any]]) -> None:
        self.reloaded_categories.append(list(categories))

    def evaluate(self, text: str, **kwargs: Any) -> DecisionResult:
        self.seen_texts.append(text)
        cid = self.next_category_id
        conf = self.next_confidence
        return DecisionResult(
            category_id=cid,
            confidence=conf,
            top2_candidates=[CandidateScore(category_id=cid, prob=conf, sensitive=False)],
            all_probabilities={cid: conf},
            urgency="MEDIUM",
            urgency_confidence=0.90,
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.05,
            contains_pii=False,
            contains_pii_prob=0.02,
            model=self.MODEL_NAME,
            latency_ms=1.0,
            input_tokens=0,
        )

    decide = evaluate


def build_policy_payload(version_id: str) -> dict[str, Any]:
    """Return synthetic V2 / V4 / V5 policy snapshots matching TASKS_DANISH.md."""
    base_depts = [
        {"department_id": "D001", "department_name": "Public Works Department"},
        {"department_id": "D002", "department_name": "Water Supply Department"},
        {"department_id": "D003", "department_name": "Sanitation Cell"},
    ]
    base_fields = [
        {"field_id": "landmark", "prompt": "Nearest landmark", "type": "text", "constraint": ""},
        {"field_id": "days_seen", "prompt": "Days persisted", "type": "integer", "constraint": "1..365"},
    ]
    if version_id == "V2":
        return {
            "version_id": "V2",
            "departments": base_depts,
            "fields": base_fields[:1],
            "categories": [
                {
                    "category_id": "C001",
                    "category": "Roads",
                    "subcategory": "Potholes",
                    "responsible_department_id": "D002",
                    "default_assignee": "D002 Duty Officer",
                    "sla_days": "4",
                    "sensitive": "False",
                    "identity_hiding": "False",
                    "auto_resolution_allowed": "True",
                    "required_fields": "landmark",
                },
                {
                    "category_id": "C005",
                    "category": "Safety",
                    "subcategory": "Harassment",
                    "responsible_department_id": "D001",
                    "default_assignee": "Safety Officer",
                    "sla_days": "1",
                    "sensitive": "True",
                    "identity_hiding": "True",
                    "auto_resolution_allowed": "False",
                    "required_fields": "",
                },
                {
                    "category_id": "C009",
                    "category": "Lighting",
                    "subcategory": "Streetlight",
                    "responsible_department_id": "D001",
                    "default_assignee": "Lighting Officer",
                    "sla_days": "3",
                    "sensitive": "False",
                    "identity_hiding": "False",
                    "auto_resolution_allowed": "True",
                    "required_fields": "",
                },
            ],
            "local_rules": [],
        }

    c001_sla = "6" if version_id == "V5" else "3"
    return {
        "version_id": version_id,
        "departments": base_depts,
        "fields": base_fields,
        "categories": [
            {
                "category_id": "C001",
                "category": "Roads",
                "subcategory": "Potholes",
                "responsible_department_id": "D002",
                "default_assignee": "D002 Duty Officer",
                "sla_days": c001_sla,
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": "landmark|days_seen",
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            },
            {
                "category_id": "C005",
                "category": "Safety",
                "subcategory": "Harassment",
                "responsible_department_id": "D001",
                "default_assignee": "Safety Officer",
                "sla_days": "1",
                "sensitive": "True",
                "identity_hiding": "True",
                "auto_resolution_allowed": "False",
                "required_fields": "",
                "evidence_mode": "officer_note",
                "escalation_hours": "4|2",
            },
            {
                "category_id": "C009",
                "category": "Lighting",
                "subcategory": "Streetlight",
                "responsible_department_id": "D001",
                "default_assignee": "Lighting Officer",
                "sla_days": "3",
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": "",
                "evidence_mode": "officer_note",
                "escalation_hours": "24|12",
            },
        ],
        "local_rules": [
            {
                "category_id": "C001",
                "taluka": "Degloor",
                "department_id": "D003",
                "sla_days": "2",
                "require_review": "False",
            }
        ],
    }


def make_live_settings(tmp_path: Path, *, all_on: bool = True, database_url: str = "") -> Settings:
    assert _MUNICIPAL_CSV_DIR.is_dir(), f"Missing municipal CSV fixtures at {_MUNICIPAL_CSV_DIR}"
    return replace(
        Settings.from_env(),
        db_path=tmp_path / ("live_on.db" if all_on else "live_off.db"),
        csv_dir=_MUNICIPAL_CSV_DIR,
        database_url=database_url,
        qdrant_url="",
        embedding_model="local",
        gemini_api_key="",
        officer_api_token="priya-token",
        officer_tokens={
            "priya": "priya-token",
            "arjun": "arjun-token",
        },
        enable_ext_01_live_policy=all_on,
        enable_ext_02_prompt_injection=all_on,
        enable_ext_03_dept_dependencies=all_on,
        enable_ext_04_field_verification=all_on,
        enable_ext_05_offline_resilience=all_on,
        enable_ext_06_recurring_hotspots=all_on,
        enable_ext_07_escalation_ladder=all_on,
    )


@pytest.fixture(params=["sqlite", "postgres"])
def live_app(request: pytest.FixtureRequest, tmp_path: Path) -> dict[str, Any]:
    db_url = ""
    if request.param == "postgres":
        if not _FT_PG:
            pytest.skip("BLOCKED: FT_PG not set (runs live on postgres:17 in CI)")
        import psycopg

        temp_db_name = "d1b_" + uuid.uuid4().hex[:10]
        with psycopg.connect(_FT_PG, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {temp_db_name}")
        db_url = _FT_PG.rsplit("/", 1)[0] + "/" + temp_db_name

    engine = StandInDecisionEngine()
    settings = make_live_settings(tmp_path, all_on=True, database_url=db_url)
    app = create_app(settings=settings, decision_engine_override=engine)
    client = app.test_client()
    officer = {"X-Officer-Token": "priya-token"}

    def activate(version_id: str) -> dict[str, Any]:
        payload = build_policy_payload(version_id)
        resp = client.post("/api/governance/policies/activate", headers=officer, json=payload)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()

    return {
        "app": app,
        "client": client,
        "engine": engine,
        "settings": settings,
        "officer": officer,
        "activate": activate,
        "backend": request.param,
    }
