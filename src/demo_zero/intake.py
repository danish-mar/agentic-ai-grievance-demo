from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

from .config import Settings
from .extensions.contracts import CheckTextHook, noop_check_text
from .policy import scrub_pii

PLACEHOLDER_TRANSLATIONS = {"english", "mr", "hi", "en", "mixed", "<translated english complaint>"}
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


# Gemini rejects request deadlines under 10 s, so 10 s is the shortest usable text timeout.
TEXT_TIMEOUT_MS = 10_000
VOICE_TIMEOUT_MS = 30_000


def make_gemini_client(api_key: str, timeout_ms: int) -> Any:
    """Create a Gemini client that cannot hang; the SDK default is no timeout at all."""
    from google import genai

    return genai.Client(api_key=api_key, http_options={"timeout": timeout_ms})


def _is_retryable(exc: Exception) -> bool:
    """True for a timeout, dropped connection, rate limit (429) or server error (5xx)."""
    import httpx

    code = getattr(exc, "code", None)
    return isinstance(exc, httpx.TransportError) or code == 429 or (isinstance(code, int) and code >= 500)


def _with_retry(call: Any, *, attempts: int = 2, delay_s: float = 1.0) -> Any:
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except Exception as exc:
            if attempt == attempts or not _is_retryable(exc):
                raise
            time.sleep(delay_s)


TEXT_MAX_OUTPUT_TOKENS = 1024
VOICE_MAX_OUTPUT_TOKENS = 4096  # carries the verbatim transcript as well as the translation


class IntakeIncompleteError(RuntimeError):
    """The model reply was cut off or unreadable, so the complaint's content is not known."""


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
    pii_scrubbed_upstream: bool = False


SYSTEM_PROMPT = (
    "Translate Marathi/Hindi/Minglish/English grievance faithfully into clear English. "
    "Return compact JSON only (no markdown, no invented facts): "
    '{"n":"<translated English complaint>","l":"mr|hi|en|mixed","t":"<taluka or empty>","a":"<locality or empty>","m":[]}. '
    'Add "location" to m when both t and a are empty.'
)


def transcribe_audio_bytes(
    audio_bytes: bytes,
    mime_type: str,
    settings: Settings,
) -> tuple[str, str, float]:
    """Transcribe multilingual Marathi/Hindi/English voice note audio via Gemini Flash."""
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is required for server-side voice note transcription.")
    from google.genai import types

    client = make_gemini_client(settings.gemini_api_key, VOICE_TIMEOUT_MS)
    candidates = [settings.voice_stt_model, "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    seen: list[str] = []
    prompt = (
        "Transcribe this citizen grievance voice note verbatim in its spoken language or Romanized script "
        "(Marathi, Hindi, English, or code-mixed). Return ONLY the transcript text with no extra commentary."
    )
    last_err: Exception | None = None
    t0 = time.perf_counter()
    for model_name in candidates:
        if not model_name or model_name in seen:
            continue
        seen.append(model_name)
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=[
                    prompt,
                    types.Part.from_bytes(data=audio_bytes, mime_type=mime_type or "audio/webm"),
                ],
            )
            transcript = (resp.text or "").strip()
            if transcript:
                return transcript, model_name, round((time.perf_counter() - t0) * 1000.0, 2)
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Voice transcription failed: {last_err}")


class XKiroIntake:
    def __init__(self, settings: Settings) -> None:
        self.model = settings.xkiro_model
        self._use_native_gemini = "generativelanguage.googleapis.com" in settings.xkiro_base_url
        self.client = (
            OpenAI(
                api_key=settings.xkiro_api_key,
                base_url=settings.xkiro_base_url,
                timeout=8.0,
                max_retries=0,
            )
            if settings.xkiro_api_key
            else None
        )
        self._gemini_client = None
        gemini_key = settings.gemini_api_key or (settings.xkiro_api_key if self._use_native_gemini else "")
        if gemini_key:
            self._gemini_client = make_gemini_client(gemini_key, TEXT_TIMEOUT_MS)

    def warmup(self) -> None:
        """Pre-warm TLS/HTTP connection pool in background so first intake call avoids cold handshake."""
        try:
            if self._use_native_gemini and self._gemini_client is not None:
                from google.genai import types

                self._gemini_client.models.generate_content(
                    model=self.model,
                    contents=["Reply OK"],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        max_output_tokens=4,
                        thinking_config=types.ThinkingConfig(thinking_budget=0),
                    ),
                )
        except Exception:
            pass

    def parse(
        self,
        raw_text: str,
        known_localities: list[str] | None = None,
        *,
        check_text: CheckTextHook | None = None,
    ) -> IntakeResult:
        # Screen untrusted text via extension hook before sending to hosted LLMs, keeping blocked instructions out.
        checker = check_text or noop_check_text
        check_res = checker(raw_text, source="CITIZEN_INPUT")
        screened_text = check_res.sanitized_text if check_res.sanitized_text is not None else raw_text
        # Scrub PII locally before any hosted LLM call.
        upstream_text = scrub_pii(screened_text)
        pii_scrubbed_upstream = upstream_text != screened_text
        use_native = (
            self._use_native_gemini
            and self._gemini_client is not None
            and isinstance(self.client, OpenAI)
        )

        t0 = time.perf_counter()
        if use_native:
            from google.genai import types

            config = types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.0,
                max_output_tokens=TEXT_MAX_OUTPUT_TOKENS,
                response_mime_type="application/json",
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            )
            resp = _with_retry(
                lambda: self._gemini_client.models.generate_content(
                    model=self.model, contents=[upstream_text], config=config
                )
            )
            content = (resp.text or "").strip()
        else:
            try:
                resp = self.client.chat.completions.create(
                    model=self.model,
                    temperature=0.0,
                    max_tokens=TEXT_MAX_OUTPUT_TOKENS,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": upstream_text},
                    ],
                )
            except Exception as exc:
                # Only retry without response_format if server rejected JSON mode (HTTP 400).
                if "400" not in str(exc) and "response_format" not in str(exc):
                    raise
                resp = self.client.chat.completions.create(
                    model=self.model,
                    temperature=0.0,
                    max_tokens=TEXT_MAX_OUTPUT_TOKENS,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": upstream_text},
                    ],
                )
            content = (resp.choices[0].message.content or "").strip()
        latency_ms = (time.perf_counter() - t0) * 1000.0
        parsed = self._extract_json(content) or {}
        norm = str(parsed.get("n") or parsed.get("normalized_english") or "").strip()
        untranslated = not norm or norm.lower() in PLACEHOLDER_TRANSLATIONS
        if untranslated:
            norm = upstream_text
        lang = str(parsed.get("l") or parsed.get("language") or "unknown").strip()
        taluka = str(parsed.get("t") or parsed.get("broad_location_taluka") or "").strip()
        locality = str(parsed.get("a") or parsed.get("broad_location_locality") or "").strip()
        if not locality and known_localities:
            low = raw_text.lower()
            for area in known_localities:
                if area and area.lower() in low:
                    locality = area
                    break
        missing_raw = parsed.get("m") if "m" in parsed else parsed.get("missing_details")
        missing = [str(x) for x in (missing_raw or [])]
        if untranslated:
            # Show the citizen their own words and say what is missing instead of hiding the failure.
            missing.append("translation")
            if not (taluka or locality) and "location" not in missing:
                missing.append("location")

        return IntakeResult(
            raw_text=raw_text,
            normalized_english=norm,
            language=lang,
            broad_location_taluka=taluka,
            broad_location_locality=locality,
            ai_summary=str(parsed.get("summary") or norm).strip(),
            missing_details=missing,
            model=self.model,
            latency_ms=round(latency_ms, 2),
            pii_scrubbed_upstream=pii_scrubbed_upstream,
        )

    def _parse_audio_sarvam(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        sarvam_api_key: str,
        known_localities: list[str] | None = None,
        sarvam_model: str = "saaras:v4",
    ) -> IntakeResult:
        """Optional Sarvam AI Indic ASR fallback when Gemini STT is unavailable or hits 429."""
        import urllib.request
        import uuid as _uuid

        ext = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/m4a": "m4a"}.get(mime_type, "webm")
        boundary = f"----AxiomZero{_uuid.uuid4().hex}"
        body = bytearray()
        for field_name, val in (("model", sarvam_model or "saaras:v4"), ("mode", "translate")):
            body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"\r\n\r\n{val}\r\n".encode("utf-8"))
        body.extend(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voice.{ext}\"\r\n"
            f"Content-Type: {mime_type or 'audio/webm'}\r\n\r\n".encode("utf-8")
        )
        body.extend(audio_bytes)
        body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

        req = urllib.request.Request(
            "https://api.sarvam.ai/speech-to-text",
            data=bytes(body),
            headers={
                "api-subscription-key": sarvam_api_key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        latency_ms = (time.perf_counter() - t0) * 1000.0

        transcript = str(payload.get("transcript") or "").strip()
        safe = scrub_pii(transcript)
        lang = str(payload.get("language_code") or "indic").strip()
        locality = ""
        if known_localities:
            low = safe.lower()
            for area in known_localities:
                if area and area.lower() in low:
                    locality = area
                    break
        return IntakeResult(
            raw_text=transcript,
            normalized_english=safe,
            language=lang,
            broad_location_taluka="",
            broad_location_locality=locality,
            ai_summary=safe,
            missing_details=[] if locality else ["location"],
            model=f"sarvam:{sarvam_model or 'saaras:v4'} (voice-fallback)",
            latency_ms=round(latency_ms, 2),
            pii_scrubbed_upstream=safe != transcript,
        )

    def parse_audio(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        gemini_api_key: str,
        known_localities: list[str] | None = None,
        stt_model: str = "gemini-3.1-flash-lite",
        sarvam_api_key: str = "",
        sarvam_stt_model: str = "saaras:v4",
        check_text: CheckTextHook | None = None,
    ) -> IntakeResult:
        """Transcribe and normalize a voice note via Gemini STT with optional Sarvam Indic ASR fallback."""
        if not gemini_api_key and not sarvam_api_key:
            raise RuntimeError("GEMINI_API_KEY (or SARVAM_API_KEY fallback) is required for voice note transcription.")
        if not gemini_api_key and sarvam_api_key:
            return self._parse_audio_sarvam(
                audio_bytes=audio_bytes,
                mime_type=mime_type,
                sarvam_api_key=sarvam_api_key,
                known_localities=known_localities,
                sarvam_model=sarvam_stt_model,
            )
        from google.genai import types

        if self._gemini_client is None:
            self._gemini_client = make_gemini_client(gemini_api_key, TEXT_TIMEOUT_MS)

        prompt = (
            f"{SYSTEM_PROMPT} "
            'Also include key "x":"<verbatim spoken complaint transcript, redacting phone/email/IDs>".'
        )
        t0 = time.perf_counter()
        try:
            resp = self._gemini_client.models.generate_content(
                model=stt_model or "gemini-3.1-flash-lite",
                contents=[
                    types.Part.from_bytes(data=audio_bytes, mime_type=mime_type or "audio/webm"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    http_options=types.HttpOptions(timeout=VOICE_TIMEOUT_MS),
                    max_output_tokens=VOICE_MAX_OUTPUT_TOKENS,
                    response_mime_type="application/json",
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            parsed = self._extract_json((resp.text or "").strip())
            if not parsed or not (parsed.get("x") or parsed.get("transcript") or parsed.get("n") or parsed.get("normalized_english")):
                raise IntakeIncompleteError("voice reply was cut off or unreadable")
        except Exception:
            if sarvam_api_key:
                return self._parse_audio_sarvam(
                    audio_bytes=audio_bytes,
                    mime_type=mime_type,
                    sarvam_api_key=sarvam_api_key,
                    known_localities=known_localities,
                    sarvam_model=sarvam_stt_model,
                )
            raise
        latency_ms = (time.perf_counter() - t0) * 1000.0
        raw_transcript = str(parsed.get("x") or parsed.get("transcript") or parsed.get("n") or parsed.get("normalized_english") or "").strip()
        checker = check_text or noop_check_text
        check_res = checker(raw_transcript, source="VOICE_TRANSCRIPT")
        screened_transcript = check_res.sanitized_text if check_res.sanitized_text is not None else raw_transcript
        safe_transcript = scrub_pii(screened_transcript)
        norm_raw = str(parsed.get("n") or parsed.get("normalized_english") or screened_transcript).strip()
        norm_check = checker(norm_raw, source="VOICE_TRANSCRIPT")
        norm_screened = norm_check.sanitized_text if norm_check.sanitized_text is not None else norm_raw
        norm = scrub_pii(norm_screened)
        if norm.lower() in PLACEHOLDER_TRANSLATIONS:
            norm = safe_transcript
        lang = str(parsed.get("l") or parsed.get("language") or "unknown").strip()
        taluka = str(parsed.get("t") or parsed.get("broad_location_taluka") or "").strip()
        locality = str(parsed.get("a") or parsed.get("broad_location_locality") or "").strip()
        if not locality and known_localities:
            low = raw_transcript.lower()
            for area in known_localities:
                if area and area.lower() in low:
                    locality = area
                    break
        missing_raw = parsed.get("m") if "m" in parsed else parsed.get("missing_details")

        return IntakeResult(
            raw_text=raw_transcript,
            normalized_english=norm,
            language=lang,
            broad_location_taluka=taluka,
            broad_location_locality=locality,
            ai_summary=scrub_pii(str(parsed.get("summary") or norm).strip()),
            missing_details=[str(x) for x in (missing_raw or [])],
            model=f"{stt_model or 'gemini-3.1-flash-lite'} (voice)",
            latency_ms=round(latency_ms, 2),
            pii_scrubbed_upstream=safe_transcript != raw_transcript,
        )

    @staticmethod
    def _extract_json(text: str) -> dict | None:
        """Parse the model reply; None means it was cut off or is not a JSON object."""
        m = JSON_FENCE_RE.search(text)
        candidate = m.group(1) if m else text
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
        return None
