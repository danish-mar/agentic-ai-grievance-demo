from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from openai import OpenAI

from .config import Settings

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


@dataclass
class IntakeResult:
    raw_text: str
    normalized_english: str
    language: str
    broad_location_taluka: str
    broad_location_locality: str
    ai_summary: str
    missing_details: list[str]
    model: str
    latency_ms: float


SYSTEM_PROMPT = (
    "You are a fast grievance intake parser for Marathi, Hindi, Minglish/Hinglish, and English. "
    "Translate/normalize the complaint faithfully into clear English without inventing facts or legal claims. "
    "Return ONLY valid JSON with keys: "
    '{"normalized_english": str, "language": "mr|hi|en|mixed", '
    '"broad_location_taluka": str, "broad_location_locality": str, '
    '"summary": str, "missing_details": list[str]}. '
    "If taluka/zone or locality is not mentioned, use empty string \"\" and list \"location\" in missing_details."
)


class XKiroIntake:
    def __init__(self, settings: Settings) -> None:
        self.model = settings.xkiro_model
        self.client = OpenAI(
            api_key=settings.xkiro_api_key,
            base_url=settings.xkiro_base_url,
            timeout=30.0,
        )

    def parse(self, raw_text: str, known_localities: list[str] | None = None) -> IntakeResult:
        hint = ""
        if known_localities:
            sample = ", ".join(known_localities[:25])
            hint = f"\nKnown sample areas (for spelling alignment only, do not guess if absent): {sample}"

        t0 = time.perf_counter()
        resp = self.client.chat.completions.create(
            model=self.model,
            temperature=0.0,
            max_tokens=220,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT + hint},
                {"role": "user", "content": raw_text},
            ],
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        content = (resp.choices[0].message.content or "").strip()
        parsed = self._extract_json(content, fallback_text=raw_text)

        return IntakeResult(
            raw_text=raw_text,
            normalized_english=str(parsed.get("normalized_english") or raw_text).strip(),
            language=str(parsed.get("language") or "unknown").strip(),
            broad_location_taluka=str(parsed.get("broad_location_taluka") or "").strip(),
            broad_location_locality=str(parsed.get("broad_location_locality") or "").strip(),
            ai_summary=str(parsed.get("summary") or parsed.get("normalized_english") or raw_text).strip(),
            missing_details=[str(x) for x in (parsed.get("missing_details") or [])],
            model=self.model,
            latency_ms=round(latency_ms, 2),
        )

    @staticmethod
    def _extract_json(text: str, fallback_text: str) -> dict:
        m = JSON_FENCE_RE.search(text)
        candidate = m.group(1) if m else text
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
        return {
            "normalized_english": fallback_text,
            "language": "unknown",
            "broad_location_taluka": "",
            "broad_location_locality": "",
            "summary": fallback_text,
            "missing_details": [],
        }
