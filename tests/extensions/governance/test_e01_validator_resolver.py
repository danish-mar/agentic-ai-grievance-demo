from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.governance.migrations import register_governance_migrations
from demo_zero.extensions.governance.resolver import (
    resolve_policy_from_snapshot,
    validate_answers_json,
)
from demo_zero.extensions.governance.validator import (
    validate_policy_rows,
    validate_policy_snapshot,
)
from demo_zero.extensions.migrations import run_extension_migrations

_POLICY_PACK_ROOT = Path(__file__).resolve().parents[4] / "docs" / "policy_updates"


def _synthetic_base() -> dict[str, list[dict[str, str]]]:
    return {
        "departments": [
            {"department_id": "D001", "department_name": "Public Works"},
            {"department_id": "D021", "department_name": "Road Inspection Cell"},
        ],
        "fields": [
            {"field_id": "landmark", "prompt": "Nearest landmark", "type": "text", "constraint": ""},
            {"field_id": "sites", "prompt": "Affected sites", "type": "integer", "constraint": "1..100"},
            {"field_id": "blocked", "prompt": "Access blocked?", "type": "boolean", "constraint": ""},
            {"field_id": "band", "prompt": "Time band", "type": "enum", "constraint": "morning|night"},
        ],
        "categories": [
            {
                "category_id": "C001",
                "category": "Roads",
                "subcategory": "Potholes",
                "responsible_department_id": "D021",
                "default_assignee": "Road Cell Duty Officer",
                "sla_days": "4",
                "sensitive": "False",
                "identity_hiding": "False",
                "auto_resolution_allowed": "True",
                "required_fields": "landmark|sites",
                "evidence_mode": "before_after",
                "escalation_hours": "12|6",
            },
            {
                "category_id": "C010",
                "category": "Safety",
                "subcategory": "Harassment",
                "responsible_department_id": "D001",
                "default_assignee": "Safety Officer",
                "sla_days": "2",
                "sensitive": "True",
                "identity_hiding": "True",
                "auto_resolution_allowed": "False",
                "required_fields": "",
                "evidence_mode": "officer_note",
                "escalation_hours": "4|2",
            },
        ],
        "local_rules": [
            {
                "category_id": "C001",
                "taluka": "Nanded",
                "department_id": "D001",
                "sla_days": "2",
                "require_review": "True",
            },
            {
                "category_id": "C010",
                "taluka": "Nanded",
                "department_id": "D001",
                "sla_days": "1",
                "require_review": "False",
            },
        ],
    }


def test_validator_rejects_duplicates_bad_refs_unsafe_closure_and_bad_types() -> None:
    base = _synthetic_base()
    ok = validate_policy_rows(version_id="V4", **base)
    assert ok.is_valid, [e.format() for e in ok.errors]

    # Duplicate category_id
    bad_dup = _synthetic_base()
    bad_dup["categories"].append(dict(bad_dup["categories"][0]))
    res_dup = validate_policy_rows(version_id="V3", **bad_dup)
    assert not res_dup.is_valid
    assert any("Duplicate category_id 'C001'" in e.format() and e.row == 4 for e in res_dup.errors)

    # Unknown department_id
    bad_dept = _synthetic_base()
    bad_dept["categories"][0]["responsible_department_id"] = "D999"
    res_dept = validate_policy_rows(version_id="V3", **bad_dept)
    assert not res_dept.is_valid
    assert any("Unknown department_id 'D999'" in e.format() for e in res_dept.errors)

    # Unknown required field
    bad_field = _synthetic_base()
    bad_field["categories"][0]["required_fields"] = "landmark|ghost_field"
    res_field = validate_policy_rows(version_id="V3", **bad_field)
    assert not res_field.is_valid
    assert any("Unknown field_id 'ghost_field'" in e.format() for e in res_field.errors)

    # Unsafe closure on protected category
    bad_safe = _synthetic_base()
    bad_safe["categories"][1]["auto_resolution_allowed"] = "True"
    res_safe = validate_policy_rows(version_id="V3", **bad_safe)
    assert not res_safe.is_valid
    assert any("cannot permit automatic closure" in e.format() for e in res_safe.errors)

    # Non-positive SLA and invalid field type
    bad_misc = _synthetic_base()
    bad_misc["categories"][0]["sla_days"] = "0"
    bad_misc["fields"][0]["type"] = "matrix"
    res_misc = validate_policy_rows(version_id="V3", **bad_misc)
    assert not res_misc.is_valid
    assert any("positive integer" in e.format() for e in res_misc.errors)
    assert any("Invalid field type 'matrix'" in e.format() for e in res_misc.errors)


def test_resolver_local_override_preserves_master_protection_and_defaults() -> None:
    snap = validate_policy_rows(version_id="V4", **_synthetic_base())
    assert snap.is_valid

    # Exact (C001, Nanded) overrides dept, SLA, assignee, and adds review=True
    r1 = resolve_policy_from_snapshot(snap, "C001", "Nanded")
    assert r1.policy_version == "V4"
    assert r1.department_id == "D001"
    assert r1.assignee == "Public Works - Duty Officer (Demo)"
    assert r1.sla_days == 2
    assert r1.require_review is True
    assert r1.matched_local_rule is True
    assert r1.evidence_mode == "before_after"
    assert r1.escalation_hours == (12, 6)
    assert r1.required_fields == ("landmark", "sites")

    # No local rule -> master defaults
    r2 = resolve_policy_from_snapshot(snap, "C001", "Kinwat")
    assert r2.department_id == "D021"
    assert r2.sla_days == 4
    assert r2.require_review is False
    assert r2.matched_local_rule is False

    # local_rule require_review=False NEVER clears master protection
    r3 = resolve_policy_from_snapshot(snap, "C010", "Nanded")
    assert r3.require_review is True
    assert r3.sla_days == 1
    assert r3.matched_local_rule is True

    # Missing / unknown category fails safe to manual review
    r_none = resolve_policy_from_snapshot(snap, None, "Nanded")
    assert r_none.department_id is None
    assert r_none.require_review is True


def test_validate_answers_json_all_four_types() -> None:
    fdefs = {f["field_id"]: f for f in _synthetic_base()["fields"]}
    req = ("landmark", "sites", "blocked", "band")

    missing, invalid = validate_answers_json(
        {"landmark": "Bus Stand", "sites": 12, "blocked": True, "band": "night"}, req, fdefs
    )
    assert missing == [] and invalid == []

    missing2, invalid2 = validate_answers_json(
        {"landmark": "   ", "sites": True, "blocked": "yes", "band": "dawn"}, req, fdefs
    )
    assert missing2 == ["landmark"]
    assert set(invalid2) == {"sites", "blocked", "band"}

    missing3, invalid3 = validate_answers_json('{"sites": 101}', ("sites", "landmark"), fdefs)
    assert missing3 == ["landmark"]
    assert invalid3 == ["sites"]


def test_governance_migrations_idempotent(tmp_path: Path) -> None:
    register_governance_migrations()
    db = GrievanceDB(tmp_path / "gov_mig.db", embedder=EmbeddingProvider(model="local"))
    try:
        tables = {
            str(r[0])
            for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "policy_versions",
            "policy_local_rules",
            "policy_field_definitions",
            "policy_category_meta",
        }.issubset(tables)
        assert run_extension_migrations(db.conn, is_postgres=False) == []
    finally:
        db.close()


@pytest.mark.skipif(not _POLICY_PACK_ROOT.is_dir(), reason="Local policy pack not present in CI")
def test_supplied_v2_v3_v4_valid_and_all_four_invalid_v3_rejected(tmp_path: Path) -> None:
    for ver in ("V2", "V3", "V4"):
        snap = validate_policy_snapshot(_POLICY_PACK_ROOT / ver)
        assert snap.is_valid, [e.format() for e in snap.errors]

    invalid_dir = _POLICY_PACK_ROOT / "invalid_V3"
    expected_keywords = {
        "duplicate_id.csv": "Duplicate category_id",
        "unknown_department.csv": "Unknown department_id",
        "unknown_field.csv": "Unknown field_id",
        "unsafe_closure.csv": "cannot permit automatic closure",
    }
    for bad_name, needle in expected_keywords.items():
        copy_dir = tmp_path / bad_name.replace(".csv", "")
        shutil.copytree(_POLICY_PACK_ROOT / "V3", copy_dir)
        shutil.copyfile(invalid_dir / bad_name, copy_dir / "grievance_category_master.csv")
        bad_snap = validate_policy_snapshot(copy_dir, version_id="V3")
        assert not bad_snap.is_valid, f"Expected {bad_name} to be rejected"
        assert any(needle in e.format() for e in bad_snap.errors), [e.format() for e in bad_snap.errors]
