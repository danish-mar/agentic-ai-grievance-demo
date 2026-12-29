from __future__ import annotations

import threading
import time
from typing import Any

from .config import Settings
from .db import GrievanceDB
from .decision import DecisionEngine
from .observability import TraceRecorder
from .policy import (
    assess_sla_risk,
    compute_holistic_priority,
    evaluate_policy_gate,
    screen_sensitive_terms,
    scrub_pii,
)


def process_confirmed_grievance(
    *,
    db: GrievanceDB,
    decision_engine: DecisionEngine,
    settings: Settings,
    tracer: TraceRecorder | None = None,
    db_lock: threading.Lock | None = None,
    raw_text: str,
    normalized_english: str,
    language: str,
    taluka: str,
    locality: str,
    ai_summary: str,
    intake_model: str,
    intake_ms: float,
    intake_channel: str,
) -> dict[str, Any]:
    """Run System One, RAG, duplicate/SLA checks, Policy Gate, persistence, and Langfuse tracing."""
    safe_raw = scrub_pii(raw_text)
    has_local_pii = safe_raw != raw_text

    # Avoid sending raw PII to hosted cloud System-One endpoints while preserving tone locally.
    tone_source = safe_raw if settings.decision_backend == "gemini" else raw_text
    decision_input = normalized_english
    if tone_source and tone_source.lower() != normalized_english.lower():
        decision_input = f"{normalized_english}\nOriginal user message (for tone/mood): {tone_source}"
    area_parts = [p for p in (locality, taluka) if p and p.lower() not in decision_input.lower()]
    if area_parts:
        decision_input = f"{decision_input}\nLocation: {', '.join(area_parts)}"

    dec = decision_engine.evaluate(decision_input)
    if has_local_pii and not dec.contains_pii:
        dec.contains_pii = True
        dec.contains_pii_prob = max(dec.contains_pii_prob, 0.90)
    sensitive_term_hits = sorted(
        set(screen_sensitive_terms(raw_text)) | set(screen_sensitive_terms(normalized_english))
    )

    def _run_db_and_policy() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, Any, str, str, list[str], str | None, str, float, float, float]:
        t_post0 = time.perf_counter()
        category = db.get_category(dec.category_id)
        if not category:
            raise RuntimeError(f"Unknown category_id returned by System One: {dec.category_id}")
        department = db.get_department(category["responsible_department_id"])
        if not department:
            raise RuntimeError(f"Unknown department_id: {category['responsible_department_id']}")

        # Embed once and share across Bucket A1 (grounding), A2 (sensitive), and Bucket B (duplicates).
        db.ensure_embeddings()
        q_vec, q_model = db.embedder.embed_one_with_model(normalized_english)

        grounding_precedents = db.find_grounding_precedents(
            normalized_english,
            category["category_id"],
            top_k=3,
            query_vec=q_vec,
            query_model=q_model,
            ensure_ready=False,
        )
        sensitive_res = db.find_sensitive_precedents(
            normalized_english,
            min_similarity=settings.rag_sim_floor,
            top_k=5,
            query_vec=q_vec,
            query_model=q_model,
            ensure_ready=False,
        )
        sensitive_precedents = sensitive_res["matches"]
        # Combined list preserves backward compatibility for existing callers and trace metadata.
        seen_ids = {p["grievance_id"] for p in grounding_precedents}
        precedents = list(grounding_precedents) + [
            p for p in sensitive_precedents if p["grievance_id"] not in seen_ids
        ]
        dup_match = db.find_duplicate_candidate(
            normalized_english,
            category["category_id"],
            taluka,
            locality,
            sim_cutoff=settings.dup_sim_cutoff,
            cross_area_cutoff=settings.dup_cross_area_cutoff,
            window_days=settings.dup_window_days if settings.enable_dup_time_window else None,
            query_vec=q_vec,
            query_model=q_model,
            ensure_ready=False,
        )
        sla_stats = db.compute_sla_stats(
            category["category_id"], department["department_id"], int(category["sla_days"])
        )
        recurrence = db.count_recent_recurrence(category["category_id"], locality or taluka)
        sla_risk = assess_sla_risk(
            category, sla_stats, recurrence, open_load_floor=settings.sla_open_load_floor
        )
        priority = compute_holistic_priority(
            category["default_priority"], dec.urgency, dec.affected_scope
        )
        decision_label, reasons, policy_note = evaluate_policy_gate(
            category,
            dec,
            grounding_precedents,
            sensitive_precedents=sensitive_precedents,
            sensitive_retrieval_status=sensitive_res["status"],
            sensitive_retrieval_error=sensitive_res.get("error"),
            has_sensitive_term_hit=bool(sensitive_term_hits),
            conf_threshold=settings.confidence_threshold,
            top2_prob_floor=settings.top2_sensitive_floor,
            rag_sim_floor=settings.rag_sim_floor,
            grounding_floor=settings.grounding_floor,
            pii_prob_floor=settings.pii_prob_floor,
        )
        post_ms = (time.perf_counter() - t_post0) * 1000.0

        masked = scrub_pii(normalized_english)
        if category["identity_hiding"] or dec.contains_pii:
            masked = scrub_pii(masked)

        grievance_id = db.next_grievance_id()
        resolution_text = None
        if decision_label == "AUTO_RESOLVED":
            cat_match = next(
                (
                    p
                    for p in grounding_precedents
                    if p["category_id"] == category["category_id"]
                    and p.get("resolution_text")
                    and float(p.get("similarity_raw", p.get("similarity", 0.0))) >= settings.grounding_floor
                ),
                None,
            )
            if cat_match:
                base_res = cat_match["resolution_text"].strip().rstrip(".")
                if base_res.startswith("Work order WO-"):
                    base_res = ""
                note = policy_note.strip().rstrip(".")
                if note and note.lower() in base_res.lower():
                    note = ""
                parts = [f"Work order WO-{grievance_id} dispatched;"]
                if base_res:
                    parts.append(f"suggested action from precedent {cat_match['grievance_id']}: {base_res}.")
                else:
                    parts.append(f"referenced precedent {cat_match['grievance_id']}.")
                if note:
                    parts.append(f"({note}.)")
                parts.append("Please confirm once resolved or dispute to reopen.")
                resolution_text = " ".join(parts)

        dup_stats = dict(getattr(db, "last_duplicate_stats", {}) or {})
        dup_warn = ""
        if dup_stats.get("skipped_missing_embedding", 0) > 0:
            dup_warn = (
                f"; DupScanPartial(skipped={dup_stats['skipped_missing_embedding']}"
                f"/{dup_stats.get('eligible_count', 0)}, model={dup_stats.get('query_model')})"
            )
        a2_note = (
            f"; A2Status={sensitive_res['status']}"
            f"(scored={sensitive_res['scored_count']}/{sensitive_res['eligible_count']}, "
            f"missing={sensitive_res['missing_embedding_count']}, matches={len(sensitive_precedents)})"
        )

        total_ai_ms = intake_ms + dec.latency_ms + post_ms

        t_db0 = time.perf_counter()
        saved = db.save_ticket_bundle(
            grievance_id=grievance_id,
            raw_text=raw_text,
            normalized_text=normalized_english,
            masked_text=masked,
            language=language,
            intake_channel=intake_channel,
            category=category,
            department=department,
            taluka=taluka,
            locality=locality,
            decision=decision_label,
            priority=priority,
            urgency=dec.urgency,
            affected_scope=dec.affected_scope,
            sentiment=dec.sentiment,
            confidence=dec.confidence,
            ai_summary=f"[AI-Assisted Estimate] {ai_summary}",
            policy_reasons=reasons,
            precedent_ids=[p["grievance_id"] for p in precedents],
            duplicate_match=dup_match,
            sla_risk_tier=sla_risk.risk_tier,
            sla_risk_reason=sla_risk.reason,
            sla_alert=sla_risk.alert,
            resolution_text=resolution_text,
            audit_reasoning=(
                f"Decision={decision_label}; Category={category['category_id']} ({dec.confidence:.2f}); "
                f"Top2={[f'{c.category_id}:{c.prob:.2f}' for c in dec.top2_candidates]}; "
                f"Precedents={[p['grievance_id'] for p in precedents]}; Reasons={reasons}{a2_note}{dup_warn}"
            ),
            total_latency_ms=total_ai_ms,
            model_name=dec.model,
        )
        db_ms = (time.perf_counter() - t_db0) * 1000.0
        return (
            category,
            department,
            precedents,
            dup_match,
            sla_risk,
            priority,
            decision_label,
            reasons,
            resolution_text,
            masked,
            post_ms,
            db_ms,
            total_ai_ms,
        ), saved

    if db_lock is not None:
        with db_lock:
            (
                category,
                department,
                precedents,
                dup_match,
                sla_risk,
                priority,
                decision_label,
                reasons,
                resolution_text,
                masked,
                post_ms,
                db_ms,
                total_ai_ms,
            ), saved = _run_db_and_policy()
    else:
        (
            category,
            department,
            precedents,
            dup_match,
            sla_risk,
            priority,
            decision_label,
            reasons,
            resolution_text,
            masked,
            post_ms,
            db_ms,
            total_ai_ms,
        ), saved = _run_db_and_policy()

    trace_url: str | None = None
    if tracer is not None:
        rag_sensitive_triggered = any(r.startswith("RAG_SENSITIVE_GUARD:") for r in reasons)
        trace_url = tracer.record_pipeline_trace(
            grievance_id=saved["grievance_id"],
            masked_text=masked,
            intake_model=intake_model,
            intake_ms=intake_ms,
            language=language,
            taluka=taluka,
            locality=locality,
            decision_model=dec.model,
            decision_ms=dec.latency_ms,
            category_id=category["category_id"],
            confidence=dec.confidence,
            top2=[
                {"category_id": c.category_id, "prob": round(c.prob, 4), "sensitive": c.sensitive}
                for c in dec.top2_candidates
            ],
            urgency=dec.urgency,
            sentiment=dec.sentiment,
            affected_scope=dec.affected_scope,
            precedents=precedents,
            embedding_backend=db.embedder.model_name,
            duplicate_match=dup_match,
            sla_risk_tier=sla_risk.risk_tier,
            sla_alert=sla_risk.alert,
            decision_label=decision_label,
            policy_reasons=reasons,
            work_order_id=saved["work_order_id"],
            mock_webhook_id=saved["mock_webhook_id"],
            identity_hiding=bool(category["identity_hiding"]),
            input_tokens=dec.input_tokens,
            output_tokens=0,
            intake_channel=intake_channel,
            intake_output_summary=ai_summary,
            post_ms=post_ms,
            db_ms=db_ms,
            pii_detected=bool(dec.contains_pii or has_local_pii),
            rag_sensitive_triggered=rag_sensitive_triggered,
            sensitive_term_hit_count=len(sensitive_term_hits),
        )
        if trace_url:
            if db_lock is not None:
                with db_lock:
                    db.set_trace_url(saved["grievance_id"], trace_url)
            else:
                db.set_trace_url(saved["grievance_id"], trace_url)
            saved["langfuse_trace_url"] = trace_url

    return {
        "saved": saved,
        "decision": dec,
        "category": category,
        "department": department,
        "precedents": precedents,
        "duplicate": dup_match,
        "sla": sla_risk,
        "priority": priority,
        "decision_label": decision_label,
        "reasons": reasons,
        "resolution_text": resolution_text,
        "masked_text": masked,
        "langfuse_trace_url": trace_url,
        "timings": {
            "intake_ms": round(intake_ms, 2),
            "intake_model": intake_model,
            "decision1_ms": round(dec.latency_ms, 2),
            "decision_model": dec.model,
            "input_tokens": dec.input_tokens,
            "post_ms": round(post_ms, 2),
            "db_ms": round(db_ms, 2),
            "total_ms": round(total_ai_ms + db_ms, 2),
        },
    }
