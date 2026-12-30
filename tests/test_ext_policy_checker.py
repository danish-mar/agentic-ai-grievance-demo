from __future__ import annotations

import csv
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from demo_zero.extensions.governance.resolver import (
    resolve_policy_from_snapshot,
    validate_answers_json,
)
from demo_zero.extensions.governance.validator import validate_policy_snapshot
from demo_zero.extensions.operations.policy_checker import (
    DEMO_REF_DATE,
    IndependentPolicyPack,
    compare_pack_against_resolver,
)


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def _make_mini_pack(pack_dir: Path) -> Path:
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(
        pack_dir / "department_directory.csv",
        [
            "department_id",
            "department_name",
            "service_scope",
            "jurisdiction_type",
            "jurisdiction_mapping",
            "contact_email_demo",
            "contact_channel",
            "mock_webhook_id",
            "is_real_contact",
            "notes",
        ],
        [
            {
                "department_id": "D001",
                "department_name": "Public Works",
                "service_scope": "Roads",
                "jurisdiction_type": "District-wide",
                "jurisdiction_mapping": "All",
                "contact_email_demo": "pwd@example.invalid",
                "contact_channel": "Mock",
                "mock_webhook_id": "MOCK-D001",
                "is_real_contact": "False",
                "notes": "Synthetic",
            },
            {
                "department_id": "D021",
                "department_name": "Road Cell",
                "service_scope": "Roads",
                "jurisdiction_type": "District-wide",
                "jurisdiction_mapping": "All",
                "contact_email_demo": "road@example.invalid",
                "contact_channel": "Mock",
                "mock_webhook_id": "MOCK-D021",
                "is_real_contact": "False",
                "notes": "Synthetic",
            },
        ],
    )
    _write_csv(
        pack_dir / "grievance_category_master.csv",
        [
            "category_id",
            "category",
            "subcategory",
            "responsible_department_id",
            "responsible_department",
            "default_assignee",
            "sla_days",
            "sensitive",
            "identity_hiding",
            "default_priority",
            "auto_resolution_allowed",
            "policy_note",
            "required_fields",
            "evidence_mode",
            "escalation_hours",
        ],
        [
            {
                "category_id": "C001",
                "category": "Roads",
                "subcategory": "Pothole",
                "responsible_department_id": "D021",
                "responsible_department": "Road Cell",
                "default_assignee": "Road Cell - Duty Officer",
                "sla_days": "3",
                "sensitive": "False",
                "identity_hiding": "False",
                "default_priority": "HIGH",
                "auto_resolution_allowed": "True",
                "policy_note": "Routine",
                "required_fields": "landmark|affected_sites|impact|access_blocked",
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            },
            {
                "category_id": "C010",
                "category": "Safety",
                "subcategory": "Harassment",
                "responsible_department_id": "D001",
                "responsible_department": "Public Works",
                "default_assignee": "Public Works - Duty Officer",
                "sla_days": "2",
                "sensitive": "True",
                "identity_hiding": "True",
                "default_priority": "HIGH",
                "auto_resolution_allowed": "False",
                "policy_note": "Protected",
                "required_fields": "landmark",
                "evidence_mode": "officer_note",
                "escalation_hours": "6|3",
            },
        ],
    )
    _write_csv(
        pack_dir / "local_rules.csv",
        ["category_id", "taluka", "department_id", "sla_days", "require_review"],
        [
            {"category_id": "C001", "taluka": "Bhokar", "department_id": "D001", "sla_days": "2", "require_review": "True"},
            {"category_id": "C010", "taluka": "Bhokar", "department_id": "D021", "sla_days": "1", "require_review": "False"},
        ],
    )
    _write_csv(
        pack_dir / "fields.csv",
        ["field_id", "prompt", "type", "constraint"],
        [
            {"field_id": "landmark", "prompt": "Landmark", "type": "text", "constraint": ""},
            {"field_id": "affected_sites", "prompt": "Count", "type": "integer", "constraint": "1..100"},
            {"field_id": "impact", "prompt": "Impact", "type": "enum", "constraint": "single|street|area"},
            {"field_id": "access_blocked", "prompt": "Blocked?", "type": "boolean", "constraint": ""},
        ],
    )
    _write_csv(
        pack_dir / "policy_cases.csv",
        ["test_id", "state", "submitted_on", "category_id", "taluka", "locality", "complaint_text", "answers_json"],
        [
            {
                "test_id": "T-1",
                "state": "NEW",
                "submitted_on": DEMO_REF_DATE,
                "category_id": "C001",
                "taluka": "Bhokar",
                "locality": "Town",
                "complaint_text": "Pothole",
                "answers_json": '{"landmark":"Station","affected_sites":5,"impact":"street","access_blocked":true}',
            },
            {
                "test_id": "T-2",
                "state": "OPEN",
                "submitted_on": "2026-12-20",
                "category_id": "C010",
                "taluka": "Bhokar",
                "locality": "Town",
                "complaint_text": "Protected case",
                "answers_json": '{"landmark":"College gate"}',
            },
            {
                "test_id": "T-3",
                "state": "NEW",
                "submitted_on": DEMO_REF_DATE,
                "category_id": "C001",
                "taluka": "Nanded",
                "locality": "Center",
                "complaint_text": "Bad answers",
                "answers_json": '{"affected_sites":true,"impact":"unknown"}',
            },
        ],
    )
    return pack_dir


def test_independent_oracle_matches_governance_resolver_on_mini_pack(tmp_path: Path) -> None:
    pack_dir = _make_mini_pack(tmp_path / "V4")
    snap = validate_policy_snapshot(pack_dir, version_id="V4")
    field_defs = {r["field_id"]: r for r in snap.fields}
    cat_map = {r["category_id"]: r for r in snap.categories}

    def run_resolver(row: dict[str, str]) -> dict:
        pol = resolve_policy_from_snapshot(snap, row["category_id"], row["taluka"])
        missing, invalid = validate_answers_json(row.get("answers_json", ""), pol.required_fields, field_defs)
        due = (date.fromisoformat(row["submitted_on"]) + timedelta(days=int(pol.sla_days))).isoformat()
        id_prot = str(cat_map[row["category_id"]].get("identity_hiding", "")).strip().lower() == "true"
        return {
            "department_id": pol.department_id,
            "due_date": due,
            "require_review": pol.require_review,
            "identity_protected": id_prot,
            "missing_fields": missing,
            "invalid_fields": invalid,
            "evidence_mode": pol.evidence_mode,
            "escalation_hours": pol.escalation_hours,
        }

    report = compare_pack_against_resolver(pack_dir, run_resolver, policy_version="V4")
    assert report.ok, f"Unexpected mismatches: {report.mismatches}"
    assert report.matched_cases == 3
    assert report.total_cases == 3

    oracle = IndependentPolicyPack(pack_dir, policy_version="V4")
    # Local rule False must never drop master protections on C010.
    t2 = oracle.evaluate_case(oracle.load_policy_cases()[1])
    assert t2.require_review is True
    assert t2.identity_protected is True
    assert t2.department_id == "D021"
    assert t2.due_date == "2026-12-21"


def test_real_policy_packs_24k_when_present() -> None:
    env_dir = os.getenv("POLICY_PACKS_DIR", "").strip()
    if not env_dir:
        pytest.skip("POLICY_PACKS_DIR not set; 24,000-case pack check is run locally against external zip.")
    base = Path(env_dir)
    for ver in ("V2", "V3", "V4"):
        pack_dir = base / ver
        assert pack_dir.is_dir(), f"Missing {pack_dir}"
        snap = validate_policy_snapshot(pack_dir, version_id=ver)
        field_defs = {r["field_id"]: r for r in snap.fields}
        cat_map = {r["category_id"]: r for r in snap.categories}

        def run_resolver(row: dict[str, str], _s=snap, _f=field_defs, _c=cat_map) -> dict:
            pol = resolve_policy_from_snapshot(_s, row["category_id"], row["taluka"])
            missing, invalid = validate_answers_json(row.get("answers_json", ""), pol.required_fields, _f)
            due = (date.fromisoformat(row["submitted_on"].strip()) + timedelta(days=int(pol.sla_days))).isoformat()
            id_prot = str(_c[row["category_id"].strip()].get("identity_hiding", "")).strip().lower() == "true"
            return {
                "department_id": pol.department_id,
                "due_date": due,
                "require_review": pol.require_review,
                "identity_protected": id_prot,
                "missing_fields": missing,
                "invalid_fields": invalid,
                "evidence_mode": pol.evidence_mode,
                "escalation_hours": pol.escalation_hours,
            }

        report = compare_pack_against_resolver(pack_dir, run_resolver, policy_version=ver, max_mismatches=2000)
        assert report.total_cases == 8000
        # Verify zero policy-routing/SLA/review/privacy/evidence/escalation diffs across all 8,000 cases.
        non_text_empty_diffs = [
            m for m in report.mismatches if m.field not in {"missing_fields", "invalid_fields"}
        ]
        assert non_text_empty_diffs == [], f"{ver} policy diffs found: {non_text_empty_diffs[:10]}"
