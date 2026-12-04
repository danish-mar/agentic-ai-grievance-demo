from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from google import genai

from .config import Settings


@dataclass
class CandidateScore:
    category_id: str
    prob: float
    sensitive: bool


@dataclass
class DecisionResult:
    category_id: str
    confidence: float
    top2_candidates: list[CandidateScore]
    all_probabilities: dict[str, float]
    urgency: str
    urgency_confidence: float
    sentiment: str
    affected_scope: str
    missing_critical_info: bool
    missing_info_prob: float
    contains_pii: bool
    contains_pii_prob: float
    model: str
    latency_ms: float
    input_tokens: int | None


class GeminiDecisionEngine:
    """System-One zero-output-token classifier powered by gemini-decision-1."""

    MODEL_NAME = "gemini-decision-1"

    def __init__(self, settings: Settings, categories: list[dict[str, Any]]) -> None:
        self.client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options={"api_version": "v1beta"},
        )
        self.categories = categories
        self.cat_map = {c["category_id"]: c for c in categories}
        self.category_criteria = {
            c["category_id"]: f"{c['category']} — {c['subcategory']}"
            for c in categories
        }

    def evaluate(self, complaint_input: str) -> DecisionResult:
        questions: dict[str, Any] = {
            "category": {
                "type": "choice",
                "instructions": "Select the single best grievance category for this complaint.",
                "criteria": self.category_criteria,
            },
            "urgency": {
                "type": "choice",
                "instructions": "How urgent is this grievance based on immediate safety or disruption?",
                "criteria": {
                    "LOW": "Non-urgent administrative delay or routine maintenance.",
                    "MEDIUM": "Service disruption or inconvenience without immediate danger.",
                    "HIGH": "Severe civic/campus disruption, health/water risk, or repeated failure.",
                    "CRITICAL": "Immediate danger to life, exposed live electrical hazard, safety threat, harassment, or child protection.",
                },
            },
            "sentiment": {
                "type": "choice",
                "instructions": "What is the emotional tone of the complainant?",
                "criteria": {
                    "CALM": "Neutral, informational reporting.",
                    "FRUSTRATED": "Annoyed, dissatisfied, or complaining about repeated delays.",
                    "DISTRESSED": "Fearful, vulnerable, or seeking confidential protection/help.",
                    "URGENT": "Alarmed or pleading for immediate emergency intervention.",
                },
            },
            "affected_scope": {
                "type": "choice",
                "instructions": "Who appears affected by this issue?",
                "criteria": {
                    "INDIVIDUAL": "Affects one person or household.",
                    "STREET_OR_BUILDING": "Affects a lane, building, hostel block, or facility.",
                    "LOCALITY_OR_CAMPUS": "Affects a wider neighborhood, ward, village, or campus.",
                },
            },
            "missing_critical_info": {
                "type": "noul",
                "instructions": "Does the complaint lack essential details needed to locate or act on it (such as missing area/location or unclear problem)?",
            },
            "contains_pii": {
                "type": "noul",
                "instructions": "Does the text include personal identifiers such as a person's name, phone number, email, ID number, or exact home/street address?",
            },
        }

        t0 = time.perf_counter()
        result = self.client.decisions.create(
            model=self.MODEL_NAME,
            input=complaint_input,
            questions=questions,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        answers = result.answers or {}
        cat_ans = answers["category"]
        urg_ans = answers["urgency"]
        sent_ans = answers["sentiment"]
        scope_ans = answers["affected_scope"]
        miss_ans = answers["missing_critical_info"]
        pii_ans = answers["contains_pii"]

        probs: dict[str, float] = dict(getattr(cat_ans, "probabilities", {}) or {})
        ranked = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)
        top2: list[CandidateScore] = []
        for cid, prob in ranked[:2]:
            meta = self.cat_map.get(cid, {})
            top2.append(
                CandidateScore(
                    category_id=cid,
                    prob=float(prob),
                    sensitive=bool(meta.get("sensitive", 0)),
                )
            )

        miss_prob = float(getattr(miss_ans, "noul", 0.0))
        pii_prob = float(getattr(pii_ans, "noul", 0.0))

        input_tokens: int | None = None
        if getattr(result, "usage", None) is not None:
            input_tokens = getattr(result.usage, "total_input_tokens", None)

        return DecisionResult(
            category_id=str(cat_ans.choice),
            confidence=float(cat_ans.confidence),
            top2_candidates=top2,
            all_probabilities=probs,
            urgency=str(urg_ans.choice),
            urgency_confidence=float(urg_ans.confidence),
            sentiment=str(sent_ans.choice),
            affected_scope=str(scope_ans.choice),
            missing_critical_info=miss_prob >= 0.55,
            missing_info_prob=miss_prob,
            contains_pii=pii_prob >= 0.55,
            contains_pii_prob=pii_prob,
            model=self.MODEL_NAME,
            latency_ms=round(latency_ms, 2),
            input_tokens=input_tokens,
        )
