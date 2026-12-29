from __future__ import annotations

import os
import re
from typing import Any

from .config import Settings
from .policy import scrub_pii

_SECRET_KEY_TOKENS = (
    "api_key",
    "secret",
    "authorization",
    "password",
    "token",
    "cookie",
    "access_token",
    "access_token_hash",
    "x-officer-token",
    "x-ticket-token",
)
_TRACE_ID_RE = re.compile(r"([0-9a-f]{32})(?:$|[/?#])", re.IGNORECASE)
_GRV_ID_RE = re.compile(r"\bGRV-[A-Z0-9-]+\b", re.IGNORECASE)
_GRP_ID_RE = re.compile(r"\bGRP-[A-Z0-9-]+\b", re.IGNORECASE)


def redact_unrelated_ticket_refs(text: str, *, own_id: str | None = None) -> str:
    """Replace unrelated GRV-*/GRP-* references while optionally preserving the ticket's own ID."""
    if not text:
        return ""
    own_norm = own_id.strip().upper() if own_id else ""

    def _sub_grv(match: re.Match[str]) -> str:
        val = match.group(0)
        if own_norm and val.upper() == own_norm:
            return val
        return "[OTHER_TICKET]"

    cleaned = _GRV_ID_RE.sub(_sub_grv, str(text))
    cleaned = _GRP_ID_RE.sub("[GROUP_REF]", cleaned)
    return cleaned


def extract_trace_id(trace_url_or_id: str | None) -> str | None:
    """Extract a 32-char hex Langfuse trace ID from a trace URL or raw trace ID."""
    if not trace_url_or_id:
        return None
    val = str(trace_url_or_id).strip()
    if re.fullmatch(r"[0-9a-f]{32}", val, re.IGNORECASE):
        return val.lower()
    match = _TRACE_ID_RE.search(val)
    return match.group(1).lower() if match else None


def mask_value(data: Any) -> Any:
    """Recursively scrub PII and secrets from strings/lists/dicts before trace export."""
    try:
        if isinstance(data, str):
            return scrub_pii(data)
        if isinstance(data, dict):
            out: dict[Any, Any] = {}
            for k, v in data.items():
                key_low = str(k).lower()
                if any(tok in key_low for tok in _SECRET_KEY_TOKENS):
                    out[k] = "[REDACTED_SECRET]"
                else:
                    out[k] = mask_value(v)
            return out
        if isinstance(data, list):
            return [mask_value(v) for v in data]
        if isinstance(data, tuple):
            return tuple(mask_value(v) for v in data)
        return data
    except Exception:
        return "[MASK_ERROR]"


def mask_otel_spans(*, params: Any) -> Any:
    """Scrub PII and secrets from exported OpenTelemetry spans using Langfuse SDK v5 contract."""
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches: dict[Any, Any] = {}
    spans = getattr(params, "spans", {}) or {}
    for identifier, span in spans.items():
        attrs = getattr(span, "attributes", None) or {}
        set_attrs: dict[str, Any] = {}
        delete_attrs: list[str] = []

        for key, val in attrs.items():
            key_low = str(key).lower()
            if any(tok in key_low for tok in _SECRET_KEY_TOKENS):
                delete_attrs.append(str(key))
                continue
            try:
                if isinstance(val, str):
                    cleaned = scrub_pii(val)
                    if cleaned != val:
                        set_attrs[str(key)] = cleaned
                elif isinstance(val, (list, tuple)) and all(isinstance(x, str) for x in val):
                    cleaned_seq = [scrub_pii(x) for x in val]
                    if cleaned_seq != list(val):
                        set_attrs[str(key)] = cleaned_seq
            except Exception:
                delete_attrs.append(str(key))

        if set_attrs or delete_attrs:
            patches[identifier] = OtelSpanPatch(
                set_attributes=set_attrs,
                delete_attributes=delete_attrs,
            )

    return MaskOtelSpansResult(span_patches=patches)


class TraceRecorder:
    """Wraps Langfuse v5 public trace recording with PII-safe span masking and offline fallback."""

    def __init__(self, settings: Settings) -> None:
        self.enabled = bool(settings.langfuse_public_key and settings.langfuse_secret_key)
        self.public_traces = bool(getattr(settings, "langfuse_public_traces", False))
        self.environment = os.getenv("LANGFUSE_TRACING_ENVIRONMENT", "demo").strip() or "demo"
        self.release = os.getenv("LANGFUSE_RELEASE", "demo-zero-v1").strip() or "demo-zero-v1"
        self.client: Any = None
        if self.enabled:
            try:
                from langfuse import Langfuse

                self.client = Langfuse(
                    public_key=settings.langfuse_public_key,
                    secret_key=settings.langfuse_secret_key,
                    base_url=settings.langfuse_host,
                    environment=self.environment,
                    release=self.release,
                    mask=mask_value,
                    mask_otel_spans=mask_otel_spans,
                )
            except Exception:
                self.client = None
                self.enabled = False

    def record_pipeline_trace(
        self,
        *,
        grievance_id: str,
        masked_text: str,
        intake_model: str,
        intake_ms: float,
        language: str,
        taluka: str,
        locality: str,
        decision_model: str,
        decision_ms: float,
        category_id: str | None,
        confidence: float | None,
        top2: list[dict[str, Any]],
        urgency: str | None,
        sentiment: str | None,
        affected_scope: str | None,
        precedents: list[dict[str, Any]],
        embedding_backend: str,
        duplicate_match: dict[str, Any] | None,
        sla_risk_tier: str,
        sla_alert: bool,
        decision_label: str,
        policy_reasons: list[str],
        work_order_id: str | None,
        mock_webhook_id: str | None,
        identity_hiding: bool,
        input_tokens: int = 0,
        output_tokens: int = 0,
        intake_channel: str = "TEXT",
        intake_output_summary: str = "",
        post_ms: float = 0.0,
        db_ms: float = 0.0,
        pii_detected: bool = False,
        rag_sensitive_triggered: bool = False,
        sensitive_term_hit_count: int = 0,
    ) -> str | None:
        """Create one public, PII-scrubbed Langfuse trace with named agent spans and return its URL."""
        if self.client is None:
            return None

        safe_input = mask_value(
            {
                "grievance_id": grievance_id,
                "text": masked_text,
                "language": language,
                "intake_channel": intake_channel,
                "broad_location_taluka": taluka,
                "broad_location_locality": locality,
                "identity_hiding": identity_hiding,
            }
        )
        safe_output = mask_value(
            {
                "decision": decision_label,
                "category_id": category_id,
                "confidence": round(confidence, 4) if confidence is not None else None,
                "sla_risk_tier": sla_risk_tier,
                "sla_alert": sla_alert,
                "work_order_id": work_order_id,
                "mock_webhook_id": mock_webhook_id,
            }
        )
        safe_summary = scrub_pii(intake_output_summary) if intake_output_summary else ""
        cat_tag = category_id or "UNCLASSIFIED"
        tags = [
            f"lang:{language}",
            f"channel:{intake_channel}",
            f"decision:{decision_label}",
            f"category:{cat_tag}",
        ]

        try:
            from langfuse import propagate_attributes

            with propagate_attributes(
                trace_name="grievance-routing",
                session_id=grievance_id,
                tags=tags,
                metadata={
                    "grievance_id": grievance_id,
                    "category_id": category_id,
                    "decision": decision_label,
                    "sla_risk_tier": sla_risk_tier,
                },
                version=self.release,
            ):
                with self.client.start_as_current_observation(
                    name="grievance_pipeline",
                    as_type="agent",
                    input=safe_input,
                    output=safe_output,
                    metadata={
                        "grievance_id": grievance_id,
                        "identity_hiding": identity_hiding,
                        "pii_detected": pii_detected,
                        "intake_ms": round(intake_ms, 2),
                        "decision_ms": round(decision_ms, 2),
                        "post_ms": round(post_ms, 2),
                        "db_ms": round(db_ms, 2),
                    },
                ):
                    if self.public_traces:
                        self.client.set_current_trace_as_public()
                    trace_id = self.client.get_current_trace_id()

                    with self.client.start_as_current_observation(
                        name="IntakeAgent",
                        as_type="agent",
                        input={"channel": intake_channel, "text": masked_text},
                        output={
                            "normalized_english": masked_text,
                            "language": language,
                            "broad_location_taluka": taluka,
                            "broad_location_locality": locality,
                            "summary": safe_summary,
                        },
                        metadata={
                            "intake_model": intake_model,
                            "latency_ms": round(intake_ms, 2),
                            "pii_scrubbed_upstream": True,
                        },
                    ):
                        if intake_model and intake_model != "direct-skip":
                            with self.client.start_as_current_observation(
                                name="IntakeParserLLM",
                                as_type="generation",
                                model=intake_model,
                                input={"text": masked_text, "channel": intake_channel},
                                output={
                                    "normalized_english": masked_text,
                                    "language": language,
                                    "taluka": taluka,
                                    "locality": locality,
                                },
                                metadata={"latency_ms": round(intake_ms, 2)},
                            ):
                                pass

                    with self.client.start_as_current_observation(
                        name="SystemOneClassifier",
                        as_type="generation",
                        model=decision_model,
                        model_parameters={
                            "backend": "laya-serve" if "laya" in decision_model else "gemini-decisions"
                        },
                        usage_details={
                            "input": max(0, int(input_tokens)),
                            "output": max(0, int(output_tokens)),
                            "total": max(0, int(input_tokens) + int(output_tokens)),
                        },
                        input={"text": masked_text, "taluka": taluka, "locality": locality},
                        output={
                            "category_id": category_id,
                            "confidence": round(confidence, 4) if confidence is not None else None,
                            "top2": top2,
                            "urgency": urgency,
                            "sentiment": sentiment,
                            "affected_scope": affected_scope,
                        },
                        metadata={"latency_ms": round(decision_ms, 2)},
                    ):
                        pass

                    with self.client.start_as_current_observation(
                        name="CaseMemoryRAG",
                        as_type="retriever",
                        input={
                            "query": masked_text,
                            "embedding_backend": embedding_backend,
                            "top_k": 3,
                        },
                        output={
                            "precedents": (
                                [
                                    {
                                        "category_id": p["category_id"],
                                        "similarity": p.get("similarity"),
                                        "sensitive": bool(p.get("sensitive")),
                                    }
                                    for p in precedents
                                ]
                                if self.public_traces
                                else [
                                    {
                                        "grievance_id": p["grievance_id"],
                                        "category_id": p["category_id"],
                                        "similarity": p.get("similarity"),
                                        "sensitive": bool(p.get("sensitive")),
                                    }
                                    for p in precedents
                                ]
                            ),
                            "rag_sensitive_triggered": rag_sensitive_triggered,
                        },
                        metadata={
                            "precedent_count": len(precedents),
                            "embedding_backend": embedding_backend,
                            "public_sanitized": self.public_traces,
                        },
                    ):
                        with self.client.start_as_current_observation(
                            name="QueryEmbedding",
                            as_type="embedding",
                            model=embedding_backend,
                            input=masked_text,
                            output={"precedent_count": len(precedents)},
                        ):
                            pass

                    with self.client.start_as_current_observation(
                        name="ClusterAndRiskEngine",
                        as_type="span",
                        input={"category_id": category_id, "taluka": taluka, "locality": locality},
                        output=(
                            {
                                "duplicate_detected": bool(duplicate_match),
                                "has_group": bool(duplicate_match and duplicate_match.get("group_id")),
                                "sla_risk_tier": sla_risk_tier,
                                "sla_alert": sla_alert,
                            }
                            if self.public_traces
                            else {
                                "duplicate_id": duplicate_match["grievance_id"] if duplicate_match else None,
                                "group_id": duplicate_match.get("group_id") if duplicate_match else None,
                                "sla_risk_tier": sla_risk_tier,
                                "sla_alert": sla_alert,
                            }
                        ),
                        metadata={"post_ms": round(post_ms, 2)},
                    ):
                        pass

                    safe_policy_reasons = (
                        [redact_unrelated_ticket_refs(r, own_id=grievance_id) for r in policy_reasons]
                        if self.public_traces
                        else policy_reasons
                    )
                    with self.client.start_as_current_observation(
                        name="PolicyAgent",
                        as_type="guardrail",
                        level="WARNING" if decision_label == "HUMAN_REVIEW" else "DEFAULT",
                        input={
                            "category_id": category_id,
                            "confidence": round(confidence, 4) if confidence is not None else None,
                            "pii_detected": pii_detected,
                            "identity_hiding": identity_hiding,
                            "top2": top2,
                        },
                        output={
                            "decision": decision_label,
                            "reasons": mask_value(safe_policy_reasons),
                        },
                        metadata={"sensitive_term_hit_count": sensitive_term_hit_count},
                    ):
                        pass

                    with self.client.start_as_current_observation(
                        name="ActionDispatcher",
                        as_type="tool",
                        input={"grievance_id": grievance_id, "decision": decision_label},
                        output={
                            "work_order_id": work_order_id,
                            "mock_webhook_id": mock_webhook_id,
                        },
                        metadata={"db_ms": round(db_ms, 2)},
                    ):
                        pass

            self.client.flush()
            return self.client.get_trace_url(trace_id=trace_id) if trace_id else None
        except Exception:
            return None

    def score_trace(
        self,
        *,
        trace_url_or_id: str | None,
        name: str,
        value: float,
        comment: str = "",
    ) -> bool:
        """Record a numeric/boolean citizen feedback score on an existing Langfuse trace."""
        if self.client is None:
            return False
        trace_id = extract_trace_id(trace_url_or_id)
        if not trace_id:
            return False
        try:
            self.client.create_score(
                trace_id=trace_id,
                name=name,
                value=float(value),
                data_type="NUMERIC",
                comment=scrub_pii(comment) if comment else None,
            )
            self.client.flush()
            return True
        except Exception:
            return False
