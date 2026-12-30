"""Independent policy-case oracle & differential checker built strictly from README.txt.

Compares an independent README.txt implementation against an external resolver function
across V2, V3, and V4 ``policy_cases.csv`` (24,000 cases total) to catch any divergence in:
- effective department_id
- due_date (calendar days added to submitted_on; demo ref date 2026-12-29)
- require_review (master protections OR local rule require_review=True)
- identity_protected (identity_hiding flag)
- missing_fields / invalid_fields (from fields.csv & answers_json)
- evidence_mode (V3+ column; default 'officer_note' for V2)
- escalation_hours (V4 column; default (24, 12) for V2/V3)
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

DEMO_REF_DATE = "2026-12-29"
DEFAULT_EVIDENCE_MODE = "officer_note"
DEFAULT_ESCALATION_HOURS: tuple[int, int] = (24, 12)


def _parse_bool(val: Any) -> bool:
    return str(val).strip().lower() == "true"


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


@dataclass(frozen=True)
class ExpectedPolicyOutcome:
    test_id: str
    policy_version: str
    department_id: str
    sla_days: int
    due_date: str
    require_review: bool
    identity_protected: bool
    missing_fields: tuple[str, ...]
    invalid_fields: tuple[str, ...]
    evidence_mode: str
    escalation_hours: tuple[int, int]
    matched_local_rule: bool


@dataclass(frozen=True)
class CaseMismatch:
    test_id: str
    policy_version: str
    field: str
    expected: Any
    actual: Any


@dataclass(frozen=True)
class CheckerReport:
    policy_version: str
    total_cases: int
    matched_cases: int
    mismatches: tuple[CaseMismatch, ...]

    @property
    def ok(self) -> bool:
        return not self.mismatches


class IndependentPolicyPack:
    """Independent loader & evaluator for a single V2/V3/V4 policy pack folder."""

    def __init__(self, pack_dir: Path, policy_version: str | None = None) -> None:
        self.pack_dir = Path(pack_dir)
        self.policy_version = policy_version or self.pack_dir.name
        self.departments: dict[str, dict[str, str]] = {
            r["department_id"].strip(): r for r in _read_csv_rows(self.pack_dir / "department_directory.csv")
        }
        self.categories: dict[str, dict[str, str]] = {
            r["category_id"].strip(): r for r in _read_csv_rows(self.pack_dir / "grievance_category_master.csv")
        }
        self.local_rules: dict[tuple[str, str], dict[str, str]] = {}
        for r in _read_csv_rows(self.pack_dir / "local_rules.csv"):
            key = (r["category_id"].strip(), r["taluka"].strip())
            if key in self.local_rules:
                raise ValueError(f"Duplicate local rule key {key} in {self.pack_dir}")
            self.local_rules[key] = r
        self.fields: dict[str, dict[str, str]] = {
            r["field_id"].strip(): r for r in _read_csv_rows(self.pack_dir / "fields.csv")
        }

    def _validate_answers(
        self, required_fields: tuple[str, ...], answers_json: str
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not required_fields:
            return (), ()
        try:
            parsed = json.loads(answers_json) if answers_json and answers_json.strip() else {}
        except (TypeError, ValueError):
            return required_fields, ()
        if not isinstance(parsed, dict):
            return required_fields, ()

        missing: list[str] = []
        invalid: list[str] = []
        for fid in required_fields:
            if fid not in parsed or parsed[fid] is None:
                missing.append(fid)
                continue
            val = parsed[fid]
            fdef = self.fields.get(fid)
            if not fdef:
                invalid.append(fid)
                continue
            ftype = fdef["type"].strip().lower()
            constraint = fdef.get("constraint", "").strip()
            if ftype == "text":
                if not isinstance(val, str) or not val.strip():
                    invalid.append(fid)
            elif ftype == "integer":
                if isinstance(val, bool) or not isinstance(val, int):
                    invalid.append(fid)
                elif ".." in constraint:
                    lo_s, hi_s = constraint.split("..", 1)
                    if not (int(lo_s) <= val <= int(hi_s)):
                        invalid.append(fid)
            elif ftype == "boolean":
                if not isinstance(val, bool):
                    invalid.append(fid)
            elif ftype == "enum":
                choices = [c.strip() for c in constraint.split("|") if c.strip()]
                if not isinstance(val, str) or val not in choices:
                    invalid.append(fid)
            else:
                invalid.append(fid)
        return tuple(missing), tuple(invalid)

    def evaluate_case(self, row: dict[str, str]) -> ExpectedPolicyOutcome:
        cat_id = row["category_id"].strip()
        taluka = row["taluka"].strip()
        submitted_on = row["submitted_on"].strip()
        answers_json = row.get("answers_json", "")
        test_id = row.get("test_id", "")

        master = self.categories[cat_id]
        dept_id = master["responsible_department_id"].strip()
        sla_days = int(master["sla_days"])
        sensitive = _parse_bool(master["sensitive"])
        identity_hiding = _parse_bool(master["identity_hiding"])
        auto_allowed = _parse_bool(master["auto_resolution_allowed"])
        require_review = bool(sensitive or identity_hiding or (not auto_allowed))

        local = self.local_rules.get((cat_id, taluka))
        matched_local = local is not None
        if local is not None:
            dept_id = local["department_id"].strip()
            sla_days = int(local["sla_days"])
            # False in local rule cannot remove master protections.
            require_review = bool(require_review or _parse_bool(local["require_review"]))

        raw_req = master.get("required_fields", "").strip()
        req_fields = tuple(f.strip() for f in raw_req.split("|") if f.strip())
        missing, invalid = self._validate_answers(req_fields, answers_json)

        raw_ev = master.get("evidence_mode", "").strip()
        evidence_mode = raw_ev if raw_ev else DEFAULT_EVIDENCE_MODE

        raw_esc = master.get("escalation_hours", "").strip()
        if raw_esc and "|" in raw_esc:
            h1_s, h2_s = raw_esc.split("|", 1)
            esc_hours = (int(h1_s), int(h2_s))
        else:
            esc_hours = DEFAULT_ESCALATION_HOURS

        due = (date.fromisoformat(submitted_on) + timedelta(days=sla_days)).isoformat()
        return ExpectedPolicyOutcome(
            test_id=test_id,
            policy_version=self.policy_version,
            department_id=dept_id,
            sla_days=sla_days,
            due_date=due,
            require_review=require_review,
            identity_protected=identity_hiding,
            missing_fields=missing,
            invalid_fields=invalid,
            evidence_mode=evidence_mode,
            escalation_hours=esc_hours,
            matched_local_rule=matched_local,
        )

    def load_policy_cases(self) -> list[dict[str, str]]:
        return _read_csv_rows(self.pack_dir / "policy_cases.csv")


def compare_pack_against_resolver(
    pack_dir: Path,
    resolve_fn: Callable[[dict[str, str]], dict[str, Any]],
    *,
    policy_version: str | None = None,
    max_mismatches: int = 50,
) -> CheckerReport:
    """Run all rows of policy_cases.csv through both the independent oracle and resolve_fn."""
    oracle = IndependentPolicyPack(pack_dir, policy_version=policy_version)
    rows = oracle.load_policy_cases()
    mismatches: list[CaseMismatch] = []
    matched = 0

    for row in rows:
        exp = oracle.evaluate_case(row)
        act = resolve_fn(row)
        case_diffs: list[CaseMismatch] = []

        checks: tuple[tuple[str, Any, Any], ...] = (
            ("department_id", exp.department_id, act.get("department_id")),
            ("due_date", exp.due_date, act.get("due_date")),
            ("require_review", exp.require_review, bool(act.get("require_review"))),
            ("identity_protected", exp.identity_protected, bool(act.get("identity_protected"))),
            ("missing_fields", tuple(sorted(exp.missing_fields)), tuple(sorted(act.get("missing_fields", ())))),
            ("invalid_fields", tuple(sorted(exp.invalid_fields)), tuple(sorted(act.get("invalid_fields", ())))),
            ("evidence_mode", exp.evidence_mode, act.get("evidence_mode")),
            ("escalation_hours", tuple(exp.escalation_hours), tuple(act.get("escalation_hours", ()))),
        )
        for field_name, exp_val, act_val in checks:
            if exp_val != act_val:
                case_diffs.append(
                    CaseMismatch(
                        test_id=exp.test_id,
                        policy_version=exp.policy_version,
                        field=field_name,
                        expected=exp_val,
                        actual=act_val,
                    )
                )

        if case_diffs:
            for d in case_diffs:
                if len(mismatches) < max_mismatches:
                    mismatches.append(d)
        else:
            matched += 1

    return CheckerReport(
        policy_version=oracle.policy_version,
        total_cases=len(rows),
        matched_cases=matched,
        mismatches=tuple(mismatches),
    )
