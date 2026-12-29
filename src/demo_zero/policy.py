from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .db import SLAStats
from .decision import DecisionResult

PHONE_RE = re.compile(r"(?:\+?91[\s-]?)?\b[6-9]\d{9}\b|\b\d{10,12}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
AADHAAR_RE = re.compile(r"\b\d{4}[\s-]\d{4}[\s-]\d{4}\b")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
VEHICLE_RE = re.compile(r"\b[A-Z]{2}[\s-]?\d{1,2}[\s-]?[A-Z]{1,3}[\s-]?\d{4}\b", re.I)
ADDRESS_RE = re.compile(
    r"\b(?:house|flat|room|plot|door|apt)\s*(?:no\.?|number|#)?\s*[:\-]?\s*[A-Z0-9][A-Z0-9\-\/]*\b",
    re.I,
)
NAME_INTRO_RE = re.compile(
    r"\b(?:i am|i'm|my name is|name\s*[:\-]|mera naam|mazha nav|majhe nav)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)",
    re.I,
)
HONORIFIC_NAME_RE = re.compile(
    r"\b(?:[Mm]r\.?|[Mm]rs\.?|[Mm]s\.?|[Dd]r\.?|[Ss]hri|[Ss]mt\.?|[Cc]all|[Cc]ontact)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)"
)
DEVANAGARI_NAME_INTRO_RE = re.compile(
    r"(?:मेरा\s+नाम|माझे\s+नाव|माझं\s+नाव|नाम\s*[:\-]|नाव\s*[:\-]|श्री\.?|श्रीमती\.?|संपर्क\s*[:\-]?)\s*([^\s,।.!?]+(?:\s+[^\s,।.!?]+)?)",
)

# Independent escalate-only multilingual safety screen (defense-in-depth alongside System 1 + RAG).
SENSITIVE_TERMS_RE = re.compile(
    r"\b(?:harass(?:ment|ing|ed)?|molest(?:ed|ation)?|stalk(?:ing|er)?|abuse[sd]?|assault(?:ed)?|"
    r"rape|sexual|threat(?:en(?:ed|ing)?)?|suicide|self[\s-]?harm|kill\s+me|"
    r"child\s+(?:safety|abuse|labour|labor|protection)|minor\s+(?:abuse|harass)|"
    r"bribe|bribery|corrupt(?:ion)?|extort(?:ion)?|"
    r"live\s+wire|exposed\s+wire|electrocution|electric\s+shock|sparking|gas\s+leak|"
    r"chedchad|chhedchhad|laach|lach|dhamki|atmahatya|bhrashtachar|shoshan|bal[\s-]?shoshan)\b|"
    r"(?:छेडछाड|अत्याचार|धमकी|आत्महत्या|लाच|भ्रष्टाचार|शोषण|महिला\s*सुरक्षा|बाल\s*सुरक्षा|विजेची\s*तार|शॉक|गॅस\s*गळती)",
    re.I,
)

def is_untranslated(text: str) -> bool:
    """True when most letters are Devanagari, i.e. the English translation step did not happen."""
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and sum("\u0900" <= ch <= "\u097f" for ch in letters) * 2 > len(letters)


PRIORITY_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
RANK_TO_PRIORITY = {1: "LOW", 2: "MEDIUM", 3: "HIGH", 4: "CRITICAL"}


def scrub_pii(text: str) -> str:
    """Redact emails, Aadhaar/PAN IDs, phones, vehicle plates, house/plot IDs, and Latin/Devanagari names."""
    cleaned = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    cleaned = AADHAAR_RE.sub("[REDACTED_ID]", cleaned)
    cleaned = PAN_RE.sub("[REDACTED_ID]", cleaned)
    cleaned = PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = VEHICLE_RE.sub("[REDACTED_VEHICLE]", cleaned)
    cleaned = ADDRESS_RE.sub("[REDACTED_ADDRESS]", cleaned)
    cleaned = NAME_INTRO_RE.sub(lambda m: m.group(0).replace(m.group(1), "[REDACTED_NAME]"), cleaned)
    cleaned = HONORIFIC_NAME_RE.sub(lambda m: m.group(0).replace(m.group(1), "[REDACTED_NAME]"), cleaned)
    cleaned = DEVANAGARI_NAME_INTRO_RE.sub(lambda m: m.group(0).replace(m.group(1), "[REDACTED_NAME]"), cleaned)
    return cleaned


def screen_sensitive_terms(text: str) -> list[str]:
    """Deterministic multilingual sensitive-term screen; can only escalate toward HUMAN_REVIEW."""
    if not text:
        return []
    hits = sorted({m.group(0).strip().lower() for m in SENSITIVE_TERMS_RE.finditer(text)})
    return hits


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


def assess_sla_risk(
    category: dict[str, Any],
    stats: SLAStats,
    recurrence_count: int,
    open_load_floor: float = 2.0,
) -> SLAAssessment:
    sla_days = max(1, int(category["sla_days"]))
    overrun_ratio = stats.p75_days / sla_days if stats.sample_size > 0 else 1.0
    breach_pct = stats.breach_rate * 100.0
    overdue_open = getattr(stats, "overdue_open_count", 0)
    open_load = getattr(stats, "open_load_ratio", 0.0)

    # Multi-signal calibrated HIGH rule avoids alert fatigue on high-breach datasets.
    is_high = (
        (stats.sample_size > 0 and stats.breach_rate >= 0.75 and overrun_ratio >= 2.5)
        or (stats.sample_size > 0 and overrun_ratio >= 4.0)
        or recurrence_count >= 3
    )
    if is_high:
        tier = "HIGH"
    elif (
        (stats.sample_size > 0 and (stats.breach_rate >= 0.50 or overrun_ratio >= 2.0))
        or open_load >= open_load_floor
    ):
        tier = "MODERATE"
    else:
        tier = "LOW"

    reason = (
        f"{stats.tier} P75: {stats.p75_days:.1f}d vs {sla_days}d SLA "
        f"(n={stats.sample_size}, {breach_pct:.1f}% breach, overrun={overrun_ratio:.2f}x, "
        f"cat_overdue={overdue_open}, dept_load={open_load:.2f}x, recurrence={recurrence_count})"
    )
    return SLAAssessment(risk_tier=tier, alert=is_high, reason=reason)


def evaluate_policy_gate(
    category: dict[str, Any],
    decision_out: DecisionResult,
    rag_precedents: list[dict[str, Any]],
    *,
    sensitive_precedents: list[dict[str, Any]] | None = None,
    sensitive_retrieval_status: str = "OK",
    sensitive_retrieval_error: str | None = None,
    has_sensitive_term_hit: bool = False,
    forced_review_reasons: list[str] | None = None,
    conf_threshold: float = 0.80,
    top2_prob_floor: float = 0.15,
    rag_sim_floor: float = 0.80,
    grounding_floor: float = 0.75,
    pii_prob_floor: float = 0.55,
) -> tuple[str, list[str], str]:
    # Callers can add reasons to review a case, never remove one.
    reasons: list[str] = list(forced_review_reasons or [])
    policy_note = category["policy_note"]

    if bool(category["sensitive"]):
        reasons.append(f"SENSITIVE_FLAG: {policy_note}")
    if bool(category["identity_hiding"]):
        reasons.append("IDENTITY_HIDING: PII masked across queue, webhooks, and logs.")
    if not bool(category["auto_resolution_allowed"]):
        reasons.append("AUTO_RES_DISABLED: Category Master disallows auto-resolution.")
    if has_sensitive_term_hit:
        reasons.append("MULTILINGUAL_TERM_SCREEN: Independent safety screen detected sensitive terms.")
    if decision_out.urgency == "CRITICAL" or decision_out.affected_scope == "LOCALITY_OR_CAMPUS":
        reasons.append(
            f"CRITICAL_OR_WIDE_SCOPE: urgency={decision_out.urgency}, scope={decision_out.affected_scope} requires human review."
        )
    if decision_out.contains_pii or decision_out.contains_pii_prob >= pii_prob_floor:
        reasons.append(f"PII_REVIEW_GUARD: Personal identifiers detected (p={decision_out.contains_pii_prob:.2f}).")
    if decision_out.confidence < conf_threshold:
        reasons.append(
            f"LOW_CONFIDENCE: {decision_out.confidence:.2f} < calibrated threshold {conf_threshold:.2f}."
        )

    # Gate rank-2 sensitive check by probability floor so routine C009 isn't blocked by C010 at 0.02.
    for cand in decision_out.top2_candidates[1:]:
        if cand.sensitive and cand.prob >= top2_prob_floor:
            reasons.append(
                f"SENSITIVE_NEIGHBOR_GUARD: Runner-up {cand.category_id} (prob {cand.prob:.2f}) is sensitive."
            )

    # Fail closed if authoritative sensitive retrieval failed or had incomplete embedding coverage.
    if sensitive_retrieval_status == "FAILED":
        reasons.append(
            f"SENSITIVE_RETRIEVAL_FAILED: Authoritative sensitive search failed ({sensitive_retrieval_error or 'error'})."
        )
    elif sensitive_retrieval_status == "INCOMPLETE":
        reasons.append(
            f"SENSITIVE_RETRIEVAL_INCOMPLETE: Sensitive embedding coverage incomplete ({sensitive_retrieval_error or 'missing vectors'})."
        )
    elif sensitive_retrieval_status != "OK":
        reasons.append(
            f"SENSITIVE_RETRIEVAL_UNAVAILABLE: status={sensitive_retrieval_status} ({sensitive_retrieval_error or 'unavailable'})."
        )

    seen_sensitive_ids: set[str] = set()
    for prec in sensitive_precedents or ():
        sim = float(prec.get("similarity_raw", prec.get("similarity", 0.0)))
        if (bool(prec.get("sensitive")) or bool(prec.get("identity_hiding"))) and sim >= rag_sim_floor:
            gid = str(prec["grievance_id"])
            seen_sensitive_ids.add(gid)
            reasons.append(
                f"RAG_SENSITIVE_GUARD: Similar precedent {gid} (sim {sim:.2f}) is sensitive."
            )

    has_same_cat_grounding = False
    for prec in rag_precedents:
        sim = float(prec.get("similarity_raw", prec.get("similarity", 0.0)))
        gid = str(prec["grievance_id"])
        if (
            (bool(prec.get("sensitive")) or bool(prec.get("identity_hiding")))
            and sim >= rag_sim_floor
            and gid not in seen_sensitive_ids
        ):
            seen_sensitive_ids.add(gid)
            reasons.append(
                f"RAG_SENSITIVE_GUARD: Similar precedent {gid} (sim {sim:.2f}) is sensitive."
            )
        if (
            prec.get("category_id") == category["category_id"]
            and prec.get("resolution_text")
            and not bool(prec.get("sensitive"))
            and not bool(prec.get("identity_hiding"))
            and not bool(prec.get("disputed"))
            and not bool(prec.get("precedent_invalidated"))
            and not str(prec.get("resolution_text")).startswith("Work order WO-")
            and sim >= grounding_floor
        ):
            has_same_cat_grounding = True

    if not has_same_cat_grounding:
        reasons.append(
            f"NO_GROUNDING_PRECEDENT: No matching-category precedent met grounding floor {grounding_floor:.2f}."
        )

    if decision_out.missing_critical_info:
        reasons.append(
            f"MISSING_INFO: Critical details incomplete (p={decision_out.missing_info_prob:.2f})."
        )

    if reasons:
        return "HUMAN_REVIEW", reasons, policy_note

    return (
        "AUTO_RESOLVED",
        [f"ROUTINE_PASS: Grounded routine dispatch (conf={decision_out.confidence:.2f} >= {conf_threshold:.2f}); {policy_note}"],
        policy_note,
    )
