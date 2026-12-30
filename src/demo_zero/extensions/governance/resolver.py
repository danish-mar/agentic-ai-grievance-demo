from __future__ import annotations

import json
import re
from typing import Any

from ..contracts import PolicyResolution
from .validator import PolicySnapshot, _parse_strict_bool, parse_escalation_hours

_INT_RANGE_RE = re.compile(r"^(-?\d+)\.\.(-?\d+)$")


def _split_required_fields(expr: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in (expr or "").split("|") if item.strip())


def resolve_policy_from_snapshot(
    snapshot: PolicySnapshot,
    category_id: str | None,
    taluka: str = "",
) -> PolicyResolution:
    """Resolve effective policy strictly from an in-memory validated snapshot.

    Rules:
    - Exact ``(category_id, taluka)`` local rule overrides department and SLA days.
    - ``local_rule.require_review=True`` adds review; ``False`` NEVER clears master protections.
    - Missing ``category_id`` fails safely to ``require_review=True`` with no department.
    """
    cid = (category_id or "").strip()
    tname = (taluka or "").strip()
    if not cid:
        return PolicyResolution(
            category_id="",
            taluka=tname,
            policy_version=snapshot.version_id,
            department_id=None,
            assignee=None,
            sla_days=None,
            require_review=True,
            required_fields=(),
            evidence_mode="officer_note",
            escalation_hours=(24, 12),
            matched_local_rule=False,
        )

    cat_map = {r["category_id"]: r for r in snapshot.categories}
    dept_map = {r["department_id"]: r for r in snapshot.departments}
    rule_map = {(r["category_id"], r["taluka"]): r for r in snapshot.local_rules}

    cat = cat_map.get(cid)
    if cat is None:
        return PolicyResolution(
            category_id=cid,
            taluka=tname,
            policy_version=snapshot.version_id,
            department_id=None,
            assignee=None,
            sla_days=None,
            require_review=True,
            required_fields=(),
            evidence_mode="officer_note",
            escalation_hours=(24, 12),
            matched_local_rule=False,
        )

    sensitive = bool(_parse_strict_bool(cat.get("sensitive", "False")))
    identity_hiding = bool(_parse_strict_bool(cat.get("identity_hiding", "False")))
    auto_allowed = bool(_parse_strict_bool(cat.get("auto_resolution_allowed", "True")))
    master_review = sensitive or identity_hiding or (not auto_allowed)

    dept_id = cat.get("responsible_department_id", "")
    sla_days = int(cat.get("sla_days", "1"))
    assignee: str | None = cat.get("default_assignee") or None
    matched = False
    require_review = master_review

    local = rule_map.get((cid, tname))
    if local is not None:
        matched = True
        dept_id = local["department_id"]
        sla_days = int(local["sla_days"])
        dept = dept_map.get(dept_id)
        if dept:
            assignee = f"{dept['department_name']} - Duty Officer (Demo)"
        local_review = bool(_parse_strict_bool(local.get("require_review", "False")))
        # Local False NEVER removes master protections.
        require_review = master_review or local_review

    raw_ev_mode = (cat.get("evidence_mode", "") or "").strip().lower()
    ev_mode = raw_ev_mode or "officer_note"
    esc_hours = parse_escalation_hours(cat.get("escalation_hours", "")) or (24, 12)
    req_fields = _split_required_fields(cat.get("required_fields", ""))

    return PolicyResolution(
        category_id=cid,
        taluka=tname,
        policy_version=snapshot.version_id,
        department_id=dept_id or None,
        assignee=assignee,
        sla_days=sla_days,
        require_review=require_review,
        required_fields=req_fields,
        evidence_mode=ev_mode,
        evidence_required=bool(raw_ev_mode),
        escalation_hours=esc_hours,
        matched_local_rule=matched,
    )


def validate_answers_json(
    answers_json: str | dict[str, Any] | None,
    required_fields: tuple[str, ...] | list[str],
    field_defs: dict[str, dict[str, str]],
) -> tuple[list[str], list[str]]:
    """Validate citizen answers against active field definitions.

    Returns ``(missing_fields, invalid_fields)``.
    """
    if not required_fields:
        return ([], [])

    parsed: dict[str, Any] = {}
    if isinstance(answers_json, dict):
        parsed = answers_json
    elif isinstance(answers_json, str) and answers_json.strip():
        try:
            loaded = json.loads(answers_json)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            return (list(required_fields), [])

    missing: list[str] = []
    invalid: list[str] = []
    for fid in required_fields:
        if fid not in parsed or parsed[fid] is None:
            missing.append(fid)
            continue
        val = parsed[fid]
        fdef = field_defs.get(fid, {})
        ftype = (fdef.get("type") or fdef.get("field_type") or "text").strip().lower()
        constraint = (fdef.get("constraint") or fdef.get("constraint_expr") or "").strip()

        if ftype == "text":
            if not isinstance(val, str) or not val.strip():
                missing.append(fid)
        elif ftype == "boolean":
            if not isinstance(val, bool):
                invalid.append(fid)
        elif ftype == "integer":
            if not isinstance(val, int) or isinstance(val, bool):
                invalid.append(fid)
                continue
            m = _INT_RANGE_RE.match(constraint)
            if m and not (int(m.group(1)) <= val <= int(m.group(2))):
                invalid.append(fid)
        elif ftype == "enum":
            choices = [c.strip() for c in constraint.split("|") if c.strip()]
            if not isinstance(val, str) or val not in choices:
                invalid.append(fid)
        else:
            invalid.append(fid)

    return (missing, invalid)
