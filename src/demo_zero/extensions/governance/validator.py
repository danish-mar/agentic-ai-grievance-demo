from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REQUIRED_POLICY_FILES: tuple[str, ...] = (
    "department_directory.csv",
    "grievance_category_master.csv",
    "local_rules.csv",
    "fields.csv",
)

ALLOWED_FIELD_TYPES: frozenset[str] = frozenset({"text", "integer", "boolean", "enum"})
ALLOWED_EVIDENCE_MODES: frozenset[str] = frozenset({"before_after", "officer_note"})
_INT_RANGE_RE = re.compile(r"^(-?\d+)\.\.(-?\d+)$")


@dataclass(frozen=True)
class ValidationError:
    file: str
    row: int
    field: str
    reason: str

    def format(self) -> str:
        return f"{self.file} row {self.row} [{self.field}]: {self.reason}"


@dataclass
class PolicySnapshot:
    version_id: str
    departments: list[dict[str, str]]
    categories: list[dict[str, str]]
    local_rules: list[dict[str, str]]
    fields: list[dict[str, str]]
    errors: list[ValidationError] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.errors


def _read_csv_bom(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return [
            {str(k).strip(): str(v if v is not None else "").strip() for k, v in row.items() if k is not None}
            for row in reader
        ]


def _parse_strict_bool(val: str) -> bool | None:
    low = val.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return None


def _parse_pos_int(val: str) -> int | None:
    try:
        num = int(val.strip())
    except ValueError:
        return None
    return num if num > 0 else None


def parse_escalation_hours(expr: str) -> tuple[int, int] | None:
    parts = [p.strip() for p in expr.strip().split("|")]
    if len(parts) != 2:
        return None
    h1, h2 = _parse_pos_int(parts[0]), _parse_pos_int(parts[1])
    if h1 is None or h2 is None:
        return None
    return (h1, h2)


def validate_policy_rows(
    *,
    version_id: str,
    departments: list[dict[str, str]],
    categories: list[dict[str, str]],
    local_rules: list[dict[str, str]],
    fields: list[dict[str, str]],
) -> PolicySnapshot:
    """Validate a complete 4-file policy snapshot atomically; never exposes citizen data."""
    errors: list[ValidationError] = []

    # 1. departments
    dept_ids: set[str] = set()
    for idx, row in enumerate(departments, start=2):
        did = row.get("department_id", "")
        if not did:
            errors.append(ValidationError("department_directory.csv", idx, "department_id", "Missing department_id"))
            continue
        if did in dept_ids:
            errors.append(
                ValidationError("department_directory.csv", idx, "department_id", f"Duplicate department_id '{did}'")
            )
            continue
        dept_ids.add(did)

    # 2. fields (validate before category required_fields references)
    field_ids: set[str] = set()
    for idx, row in enumerate(fields, start=2):
        fid = row.get("field_id", "")
        if not fid:
            errors.append(ValidationError("fields.csv", idx, "field_id", "Missing field_id"))
            continue
        if fid in field_ids:
            errors.append(ValidationError("fields.csv", idx, "field_id", f"Duplicate field_id '{fid}'"))
            continue
        field_ids.add(fid)

        ftype = row.get("type", "").lower()
        constraint = row.get("constraint", "")
        if ftype not in ALLOWED_FIELD_TYPES:
            errors.append(ValidationError("fields.csv", idx, "type", f"Invalid field type '{ftype}'"))
            continue
        if ftype == "integer":
            m = _INT_RANGE_RE.match(constraint)
            if not m or int(m.group(1)) > int(m.group(2)):
                errors.append(
                    ValidationError("fields.csv", idx, "constraint", f"Invalid integer range '{constraint}'")
                )
        elif ftype == "enum":
            choices = [c.strip() for c in constraint.split("|") if c.strip()]
            if not choices:
                errors.append(
                    ValidationError("fields.csv", idx, "constraint", "Enum field requires non-empty choices")
                )

    # 3. grievance_category_master
    cat_ids: set[str] = set()
    for idx, row in enumerate(categories, start=2):
        cid = row.get("category_id", "")
        if not cid:
            errors.append(
                ValidationError("grievance_category_master.csv", idx, "category_id", "Missing category_id")
            )
            continue
        if cid in cat_ids:
            errors.append(
                ValidationError(
                    "grievance_category_master.csv", idx, "category_id", f"Duplicate category_id '{cid}'"
                )
            )
            continue
        cat_ids.add(cid)

        rdid = row.get("responsible_department_id", "")
        if rdid not in dept_ids:
            errors.append(
                ValidationError(
                    "grievance_category_master.csv",
                    idx,
                    "responsible_department_id",
                    f"Unknown department_id '{rdid}'",
                )
            )

        sla = _parse_pos_int(row.get("sla_days", ""))
        if sla is None:
            errors.append(
                ValidationError(
                    "grievance_category_master.csv",
                    idx,
                    "sla_days",
                    f"SLA days must be a positive integer, got '{row.get('sla_days', '')}'",
                )
            )

        sensitive = _parse_strict_bool(row.get("sensitive", ""))
        identity_hiding = _parse_strict_bool(row.get("identity_hiding", ""))
        auto_allowed = _parse_strict_bool(row.get("auto_resolution_allowed", ""))
        for col_name, parsed in (
            ("sensitive", sensitive),
            ("identity_hiding", identity_hiding),
            ("auto_resolution_allowed", auto_allowed),
        ):
            if parsed is None:
                errors.append(
                    ValidationError(
                        "grievance_category_master.csv",
                        idx,
                        col_name,
                        f"Expected True/False, got '{row.get(col_name, '')}'",
                    )
                )

        if (sensitive or identity_hiding) and auto_allowed:
            errors.append(
                ValidationError(
                    "grievance_category_master.csv",
                    idx,
                    "auto_resolution_allowed",
                    f"Protected category '{cid}' cannot permit automatic closure",
                )
            )

        req_expr = row.get("required_fields", "")
        if req_expr:
            for rf in [item.strip() for item in req_expr.split("|") if item.strip()]:
                if rf not in field_ids:
                    errors.append(
                        ValidationError(
                            "grievance_category_master.csv",
                            idx,
                            "required_fields",
                            f"Unknown field_id '{rf}'",
                        )
                    )

        if "evidence_mode" in row:
            ev_mode = row.get("evidence_mode", "").lower()
            if ev_mode and ev_mode not in ALLOWED_EVIDENCE_MODES:
                errors.append(
                    ValidationError(
                        "grievance_category_master.csv",
                        idx,
                        "evidence_mode",
                        f"Invalid evidence_mode '{ev_mode}'",
                    )
                )

        if "escalation_hours" in row:
            esc_expr = row.get("escalation_hours", "")
            if esc_expr and parse_escalation_hours(esc_expr) is None:
                errors.append(
                    ValidationError(
                        "grievance_category_master.csv",
                        idx,
                        "escalation_hours",
                        f"Invalid escalation_hours '{esc_expr}' (expected h1|h2 positive ints)",
                    )
                )

    # 4. local_rules
    seen_pairs: set[tuple[str, str]] = set()
    for idx, row in enumerate(local_rules, start=2):
        cid = row.get("category_id", "")
        taluka = row.get("taluka", "")
        did = row.get("department_id", "")
        pair = (cid, taluka)
        if not cid or not taluka:
            errors.append(
                ValidationError("local_rules.csv", idx, "category_id/taluka", "Missing category_id or taluka")
            )
            continue
        if pair in seen_pairs:
            errors.append(
                ValidationError("local_rules.csv", idx, "category_id/taluka", f"Duplicate rule for {pair}")
            )
            continue
        seen_pairs.add(pair)

        if cid not in cat_ids:
            errors.append(ValidationError("local_rules.csv", idx, "category_id", f"Unknown category_id '{cid}'"))
        if did not in dept_ids:
            errors.append(
                ValidationError("local_rules.csv", idx, "department_id", f"Unknown department_id '{did}'")
            )
        if _parse_pos_int(row.get("sla_days", "")) is None:
            errors.append(
                ValidationError(
                    "local_rules.csv",
                    idx,
                    "sla_days",
                    f"SLA days must be a positive integer, got '{row.get('sla_days', '')}'",
                )
            )
        if _parse_strict_bool(row.get("require_review", "")) is None:
            errors.append(
                ValidationError(
                    "local_rules.csv",
                    idx,
                    "require_review",
                    f"Expected True/False, got '{row.get('require_review', '')}'",
                )
            )

    return PolicySnapshot(
        version_id=version_id,
        departments=departments,
        categories=categories,
        local_rules=local_rules,
        fields=fields,
        errors=errors,
    )


def validate_policy_snapshot(version_dir: Path, *, version_id: str | None = None) -> PolicySnapshot:
    """Load and validate the 4 configuration CSVs from a snapshot folder (ignores policy_cases.csv)."""
    vid = (version_id or version_dir.name).strip()
    missing_files = [fn for fn in REQUIRED_POLICY_FILES if not (version_dir / fn).is_file()]
    if missing_files:
        return PolicySnapshot(
            version_id=vid,
            departments=[],
            categories=[],
            local_rules=[],
            fields=[],
            errors=[
                ValidationError(fn, 0, "file", f"Missing required policy file '{fn}'")
                for fn in missing_files
            ],
        )

    return validate_policy_rows(
        version_id=vid,
        departments=_read_csv_bom(version_dir / "department_directory.csv"),
        categories=_read_csv_bom(version_dir / "grievance_category_master.csv"),
        local_rules=_read_csv_bom(version_dir / "local_rules.csv"),
        fields=_read_csv_bom(version_dir / "fields.csv"),
    )
