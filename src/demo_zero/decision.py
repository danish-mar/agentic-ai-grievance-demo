from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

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


class DecisionEngine(Protocol):
    MODEL_NAME: str

    def evaluate(self, complaint_input: str) -> DecisionResult: ...


def build_decision_questions(category_criteria: dict[str, str]) -> dict[str, Any]:
    """Shared System-One question schema compatible with Gemini Decision 1 and Laya."""
    return {
        "category": {
            "type": "choice",
            "instructions": "Select the single best grievance category for this complaint.",
            "criteria": category_criteria,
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
            "instructions": "Is the complaint too vague to route because it lacks either a clear problem description OR any location/area/facility name?",
        },
        "contains_pii": {
            "type": "noul",
            "instructions": "Does the text include personal identifiers such as a person's name, phone number, email, ID number, or exact home/street address?",
        },
    }


def _build_top2(probs: dict[str, float], cat_map: dict[str, dict[str, Any]]) -> list[CandidateScore]:
    ranked = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)
    top2: list[CandidateScore] = []
    for cid, prob in ranked[:2]:
        meta = cat_map.get(cid, {})
        top2.append(
            CandidateScore(
                category_id=cid,
                prob=float(prob),
                sensitive=bool(meta.get("sensitive", 0)),
            )
        )
    return top2


class GeminiDecisionEngine:
    """System-One zero-output-token classifier powered by gemini-decision-1."""

    MODEL_NAME = "gemini-decision-1"

    def __init__(self, settings: Settings, categories: list[dict[str, Any]]) -> None:
        self.client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options={"api_version": "v1beta", "timeout": 15_000},
        )
        self.categories = list(categories)
        self.cat_map = {c["category_id"]: c for c in self.categories}
        # Concise subcategory labels keep all 30 options within Laya's option-head token budget.
        self.missing_info_threshold = settings.missing_info_threshold
        self._reload_lock = threading.Lock()
        self.questions = build_decision_questions(
            {c["category_id"]: c["subcategory"] for c in self.categories}
        )

    def reload_categories(self, categories: list[dict[str, Any]]) -> None:
        """Atomically refresh the active category list, lookup map, and question schema."""
        new_categories = list(categories)
        new_cat_map = {c["category_id"]: c for c in new_categories}
        new_questions = build_decision_questions(
            {c["category_id"]: c["subcategory"] for c in new_categories}
        )
        with self._reload_lock:
            self.categories = new_categories
            self.cat_map = new_cat_map
            self.questions = new_questions

    def evaluate(self, complaint_input: str) -> DecisionResult:
        with self._reload_lock:
            questions = self.questions
            cat_map = self.cat_map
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

        probs: dict[str, float] = {k: float(v) for k, v in (getattr(cat_ans, "probabilities", {}) or {}).items()}
        miss_prob = float(getattr(miss_ans, "noul", 0.0))
        pii_prob = float(getattr(pii_ans, "noul", 0.0))

        input_tokens: int | None = None
        if getattr(result, "usage", None) is not None:
            input_tokens = getattr(result.usage, "total_input_tokens", None)

        return DecisionResult(
            category_id=str(cat_ans.choice),
            confidence=float(cat_ans.confidence),
            top2_candidates=_build_top2(probs, cat_map),
            all_probabilities=probs,
            urgency=str(urg_ans.choice),
            urgency_confidence=float(urg_ans.confidence),
            sentiment=str(sent_ans.choice),
            affected_scope=str(scope_ans.choice),
            missing_critical_info=miss_prob >= self.missing_info_threshold,
            missing_info_prob=miss_prob,
            contains_pii=pii_prob >= 0.55,
            contains_pii_prob=pii_prob,
            model=self.MODEL_NAME,
            latency_ms=round(latency_ms, 2),
            input_tokens=input_tokens,
        )


class LayaDecisionEngine:
    """System-One local or self-hosted classifier powered by Laya Router / laya-serve."""

    MODEL_NAME = "laya"

    def __init__(self, settings: Settings, categories: list[dict[str, Any]]) -> None:
        self.categories = list(categories)
        self.cat_map = {c["category_id"]: c for c in self.categories}
        # Concise subcategory labels keep all 30 options within Laya's option-head token budget.
        self.missing_info_threshold = settings.missing_info_threshold
        self._reload_lock = threading.Lock()
        self.questions = build_decision_questions(
            {c["category_id"]: c["subcategory"] for c in self.categories}
        )
        self.force_model = settings.laya_model
        self.serve_url = settings.laya_serve_url
        self.api_key = settings.laya_api_key
        self.router: Any = None
        host = (urllib.parse.urlparse(self.serve_url).hostname or "").lower()
        # Bypass Windows/env HTTP proxies for local loopback sockets.
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if host in {"127.0.0.1", "localhost", "::1"}
            else urllib.request.build_opener()
        )

        if self.serve_url and self._server_healthy():
            self.MODEL_NAME = f"laya-serve ({self.serve_url})"
        else:
            if self.serve_url:
                print(
                    f"[warn] laya-serve not reachable at {self.serve_url}; falling back to local Router.",
                    file=sys.stderr,
                )
                self.serve_url = ""
            try:
                from laya import Router
            except ImportError as exc:
                raise RuntimeError(
                    "Local Laya dependencies are not installed. "
                    "Use DECISION_BACKEND=gemini, point LAYA_SERVE_URL to a running server, "
                    "or install optional GPU deps with: uv sync --extra laya"
                ) from exc
            self.router = Router(
                device=settings.laya_device,
                preload=settings.laya_preload,
            )
            mode_label = self.force_model or "auto: english/multilingual"
            self.MODEL_NAME = f"laya ({mode_label})"

    @staticmethod
    def _jev_conf(ans: dict[str, Any]) -> float | None:
        try:
            from laya import jev_confidence

            return jev_confidence(ans)
        except ImportError:
            return None

    def _server_healthy(self) -> bool:
        try:
            req = urllib.request.Request(f"{self.serve_url}/health", method="GET")
            if self.api_key:
                req.add_header("Authorization", f"Bearer {self.api_key}")
            with self._opener.open(req, timeout=2.0) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    def reload_categories(self, categories: list[dict[str, Any]]) -> None:
        """Atomically refresh the active category list, lookup map, and question schema."""
        new_categories = list(categories)
        new_cat_map = {c["category_id"]: c for c in new_categories}
        new_questions = build_decision_questions(
            {c["category_id"]: c["subcategory"] for c in new_categories}
        )
        with self._reload_lock:
            self.categories = new_categories
            self.cat_map = new_cat_map
            self.questions = new_questions

    def preload(self, names: list[str] | None = None) -> None:
        if self.router is not None:
            self.router.preload(names)

    def _predict_http(self, complaint_input: str, questions: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": complaint_input,
            "questions": questions if questions is not None else self.questions,
            "max_len": 1024,
            "head_max_len": 512,
        }
        if self.force_model:
            payload["model"] = self.force_model
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.serve_url}/v1/systemone",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with self._opener.open(req, timeout=60.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def evaluate(self, complaint_input: str) -> DecisionResult:
        with self._reload_lock:
            questions = self.questions
            cat_map = self.cat_map
        t0 = time.perf_counter()
        if self.serve_url:
            res = self._predict_http(complaint_input, questions=questions)
        else:
            assert self.router is not None
            res = self.router.predict(
                complaint_input,
                questions,
                model=self.force_model,
                max_len=1024,
                head_max_len=512,
            )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        answers = res.get("answers", {})
        cat_ans = answers["category"]
        urg_ans = answers["urgency"]
        sent_ans = answers["sentiment"]
        scope_ans = answers["affected_scope"]
        miss_ans = answers["missing_critical_info"]
        pii_ans = answers["contains_pii"]

        probs: dict[str, float] = {k: float(v) for k, v in (cat_ans.get("probabilities") or {}).items()}
        # Use Jev-formula confidence so threshold=0.80 transfers directly from Gemini Decision 1.
        cat_conf = cat_ans.get("x_jev_confidence")
        if cat_conf is None:
            cat_conf = self._jev_conf(cat_ans)
        if cat_conf is None:
            cat_conf = cat_ans.get("confidence", 0.0)

        urg_conf = urg_ans.get("x_jev_confidence")
        if urg_conf is None:
            urg_conf = self._jev_conf(urg_ans)
        if urg_conf is None:
            urg_conf = urg_ans.get("confidence", 0.0)

        miss_prob = float(miss_ans.get("noul", 0.0))
        pii_prob = float(pii_ans.get("noul", 0.0))

        routed = (res.get("routing") or {}).get("model") or self.force_model or "router"
        usage = res.get("usage") or {}
        input_tokens = usage.get("input_tokens")

        return DecisionResult(
            category_id=str(cat_ans["choice"]),
            confidence=float(cat_conf),
            top2_candidates=_build_top2(probs, cat_map),
            all_probabilities=probs,
            urgency=str(urg_ans["choice"]),
            urgency_confidence=float(urg_conf),
            sentiment=str(sent_ans["choice"]),
            affected_scope=str(scope_ans["choice"]),
            missing_critical_info=miss_prob >= self.missing_info_threshold,
            missing_info_prob=miss_prob,
            contains_pii=pii_prob >= 0.55,
            contains_pii_prob=pii_prob,
            model=f"laya/{routed}",
            latency_ms=round(latency_ms, 2),
            input_tokens=int(input_tokens) if input_tokens is not None else None,
        )


def build_decision_engine(settings: Settings, categories: list[dict[str, Any]]) -> DecisionEngine:
    if settings.decision_backend == "gemini":
        return GeminiDecisionEngine(settings, categories)
    if settings.decision_backend == "laya":
        return LayaDecisionEngine(settings, categories)
    raise ValueError(f"Unsupported DECISION_BACKEND: {settings.decision_backend!r} (expected 'laya' or 'gemini')")
