from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .db import SLAStats
from .decision import DecisionResult

PHONE_RE = re.compile(r"(?:\+?91[\s-]?)?\b[6-9]\d{9}\b|\b\d{10,12}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
NAME_INTRO_RE = re.compile(
    r"\b(?:i am|i'm|my name is|name\s*[:\-]|mera naam|mazha nav)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)",
    re.I,
)

PRIORITY_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
RANK_TO_PRIORITY = {1: "LOW", 2: "MEDIUM", 3: "HIGH", 4: "CRITICAL"}


def scrub_pii(text: str) -> str:
    cleaned = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    cleaned = PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = NAME_INTRO_RE.sub(lambda m: m.group(0).replace(m.group(1), "[REDACTED_NAME]"), cleaned)
    return cleaned


def compute_holistic_priority(default_priority: str, urgency: str, affected_scope: str) -> str:
    base = PRIORITY_RANK.get(default_priority.upper(), 2)
    urg = PRIORITY_RANK.get(urgency.upper(), 2)
    score = max(base, urg)
    if affected_scope == "LOCALITY_OR_CAMPUS" and score < 4:
        score += 1
    return RANK_TO_PRIORITY[min(4, max(1, score))]


@dataclass
class SLAAssessment:
    risk_tier: str
    alert: bool
    reason: str


def assess_sla_risk(category: dict[str, Any], stats: SLAStats, recurrence_count: int) -> SLAAssessment:
    sla_days = max(1, int(category["sla_days"]))
    overrun_ratio = stats.p75_days / sla_days if stats.sample_size > 0 else 1.0
    breach_pct = stats.breach_rate * 100.0

    is_high = (
        (stats.sample_size > 0 and stats.breach_rate >= 0.75)
        or (stats.sample_size > 0 and overrun_ratio >= 2.0)
        or recurrence_count >= 3
    )
    if is_high:
        tier = "HIGH"
    elif stats.sample_size > 0 and stats.breach_rate >= 0.50:
        tier = "MODERATE"
    else:
        tier = "LOW"

    reason = (
        f"{stats.tier} P75: {stats.p75_days:.1f}d vs {sla_days}d Demo SLA "
        f"(n={stats.sample_size}, {breach_pct:.1f}% breach, recurrence={recurrence_count})"
    )
    return SLAAssessment(risk_tier=tier, alert=is_high, reason=reason)


def evaluate_policy_gate(
    category: dict[str, Any],
    decision_out: DecisionResult,
    rag_precedents: list[dict[str, Any]],
    conf_threshold: float = 0.80,
    top2_prob_floor: float = 0.15,
    rag_sim_floor: float = 0.65,
) -> tuple[str, list[str], str]:
    reasons: list[str] = []
    policy_note = category["policy_note"]

    if bool(category["sensitive"]):
        reasons.append(f"SENSITIVE_FLAG: {policy_note}")
    if bool(category["identity_hiding"]):
        reasons.append("IDENTITY_HIDING: PII masked across queue, webhooks, and logs.")
    if not bool(category["auto_resolution_allowed"]):
        reasons.append("AUTO_RES_DISABLED: Category Master disallows auto-resolution.")
    if decision_out.confidence < conf_threshold:
        reasons.append(
            f"LOW_CONFIDENCE: {decision_out.confidence:.2f} < calibrated threshold {conf_threshold:.2f}."
        )

    # Gate rank-2 sensitive check by probability floor so routine C009 isn't blocked by C010 at 0.02
    for cand in decision_out.top2_candidates[1:]:
        if cand.sensitive and cand.prob >= top2_prob_floor:
            reasons.append(
                f"SENSITIVE_NEIGHBOR_GUARD: Runner-up {cand.category_id} (prob {cand.prob:.2f}) is sensitive."
            )

    for prec in rag_precedents:
        if bool(prec.get("sensitive")) and float(prec.get("similarity", 0.0)) >= rag_sim_floor:
            reasons.append(
                f"RAG_SENSITIVE_GUARD: Similar precedent {prec['grievance_id']} "
                f"(sim {prec['similarity']:.2f}) is sensitive."
            )

    if decision_out.missing_critical_info:
        reasons.append(
            f"MISSING_INFO: Critical details incomplete (p={decision_out.missing_info_prob:.2f})."
        )

    if reasons:
        return "HUMAN_REVIEW", reasons, policy_note

    return (
        "AUTO_RESOLVED",
        [f"ROUTINE_PASS: Confidence {decision_out.confidence:.2f} >= {conf_threshold:.2f}; {policy_note}"],
        policy_note,
    )
