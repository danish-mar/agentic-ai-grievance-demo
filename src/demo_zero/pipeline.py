from __future__ import annotations

import json
import math
import threading
import time
import urllib.error
from typing import Any

from .config import Settings
from .db import GrievanceDB
from .decision import DecisionEngine, DecisionResult
from .extensions.contracts import ExtensionRegistry
from .observability import TraceRecorder
from .policy import (
    SLAAssessment,
    assess_sla_risk,
    compute_holistic_priority,
    evaluate_policy_gate,
    is_untranslated,
    screen_sensitive_terms,
    scrub_pii,
)


def _provider_exception_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [
        TimeoutError,
        ConnectionError,
        OSError,
        urllib.error.URLError,
        RuntimeError,
    ]
    try:
        from google.genai.errors import APIError

        types.append(APIError)
    except Exception:
        pass
    return tuple(types)


_PROVIDER_ERRORS = _provider_exception_types()
_MALFORMED_ERRORS = (KeyError, ValueError, TypeError, AttributeError, json.JSONDecodeError)
_SENSITIVE_GUARD_PREFIXES = (
    "MULTILINGUAL_TERM_SCREEN:",
    "SENSITIVE_NEIGHBOR_GUARD:",
    "RAG_SENSITIVE_GUARD:",
    "SENSITIVE_RETRIEVAL_FAILED:",
    "SENSITIVE_RETRIEVAL_INCOMPLETE:",
    "SENSITIVE_RETRIEVAL_UNAVAILABLE:",
)


def _validate_decision_result(dec: Any) -> str | None:
    """Return an error summary if System One returned a malformed DecisionResult, else None."""
    if dec is None:
        return "empty_result"
    cid = getattr(dec, "category_id", None)
    if not isinstance(cid, str) or not cid.strip():
        return "invalid_category_id_type"
    conf = getattr(dec, "confidence", None)
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(float(conf)):
        return "invalid_confidence"
    conf_val = float(conf)
    if conf_val < 0.0 or conf_val > 1.0:
        return "confidence_out_of_range"
    for field in ("urgency", "sentiment", "affected_scope"):
        val = getattr(dec, field, None)
        if not isinstance(val, str) or not val.strip():
            return f"invalid_{field}"
    if getattr(dec, "top2_candidates", None) is None:
        return "missing_top2_candidates"
    return None


def process_confirmed_grievance(
    *,
    db: GrievanceDB,
    decision_engine: DecisionEngine | None,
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
    draft_edited: bool = False,
    extensions: ExtensionRegistry | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run System One, RAG, duplicate/SLA checks, Policy Gate, persistence, and Langfuse tracing."""
    ext = extensions or ExtensionRegistry()
    save_extra: dict[str, Any] = dict(extra) if extra else {}
    # Screen untrusted citizen text via extension hook before any AI call; keep blocked instructions out.
    raw_check = ext.check_text(raw_text, source="CITIZEN_INPUT")
    norm_check = ext.check_text(normalized_english, source="CITIZEN_INPUT")
    summary_check = ext.check_text(ai_summary, source="CITIZEN_INPUT") if ai_summary else norm_check
    # Dedupe so one submission containing the attack across fields saves exactly one event.
    flagged_checks = [r for r in (raw_check, norm_check, summary_check) if r.flagged]
    if len(flagged_checks) > 1:
        from dataclasses import replace as _dc_replace

        merged_codes = tuple(sorted({c for r in flagged_checks for c in r.risk_codes}))
        merged_blocked = " | ".join(dict.fromkeys(r.blocked_instruction for r in flagged_checks if r.blocked_instruction))
        save_extra["security_results"] = [
            _dc_replace(flagged_checks[0], risk_codes=merged_codes, blocked_instruction=merged_blocked)
        ]
    else:
        save_extra["security_results"] = flagged_checks
    screened_raw = raw_check.sanitized_text if raw_check.sanitized_text is not None else raw_text
    screened_norm = norm_check.sanitized_text if norm_check.sanitized_text is not None else normalized_english
    screened_summary = (
        summary_check.sanitized_text if summary_check.sanitized_text is not None else ai_summary
    )
    input_risk_codes = tuple(
        sorted(set(raw_check.risk_codes) | set(norm_check.risk_codes) | set(summary_check.risk_codes))
    )
    input_text_flagged = bool(raw_check.flagged or norm_check.flagged or summary_check.flagged)
    safe_raw = scrub_pii(screened_raw)
    safe_norm = scrub_pii(screened_norm)
    safe_summary = scrub_pii(screened_summary)
    if summary_check.flagged and not safe_summary.strip():
        safe_summary = safe_norm or "Input withheld pending officer review."
    has_local_pii = (safe_raw != screened_raw) or (safe_norm != screened_norm)

    # Avoid sending raw PII to hosted cloud System-One endpoints while preserving tone locally.
    # D-08 fix: when the citizen explicitly edited the draft, classify ONLY the corrected text
    # and location so stale pre-edit wording in raw_text cannot override their correction.
    tone_source = safe_raw if settings.decision_backend == "gemini" else screened_raw
    decision_input = screened_norm
    if not draft_edited and tone_source and tone_source.lower() != screened_norm.lower():
        decision_input = f"{screened_norm}\nOriginal user message (for tone/mood): {tone_source}"
    area_parts = [p for p in (locality, taluka) if p and p.lower() not in decision_input.lower()]
    if area_parts:
        decision_input = f"{decision_input}\nLocation: {', '.join(area_parts)}"
    draft_audit_note = "; DraftEdited=True" if draft_edited else ""

    sensitive_term_hits = sorted(
        set(screen_sensitive_terms(raw_text)) | set(screen_sensitive_terms(normalized_english))
    )

    forced_review_reasons: list[str] = []
    if is_untranslated(screened_norm):
        forced_review_reasons.append("UNTRANSLATED_TEXT: English translation is missing; an officer must read the original.")
    if input_text_flagged:
        code_str = ",".join(input_risk_codes) if input_risk_codes else "FLAGGED"
        forced_review_reasons.append(f"TEXT_CHECK_FLAGGED: Input screening flagged risk_codes={code_str}.")

    dec: DecisionResult | None = None
    fallback_reason: str | None = None
    fallback_code: str | None = None
    model_label = "unavailable"
    decision_ms = 0.0
    triage_detail = ""

    if decision_engine is None:
        fallback_code = "MANUAL_TRIAGE_CONFIG_MISSING"
        fallback_reason = (
            "MANUAL_TRIAGE_CONFIG_MISSING: Decision engine is not configured; queued for manual officer triage."
        )
        model_label = "unavailable:missing_engine"
        triage_detail = "decision_engine_none"
    else:
        t_dec0 = time.perf_counter()
        try:
            candidate = decision_engine.evaluate(decision_input)
        except _MALFORMED_ERRORS as exc:
            decision_ms = (time.perf_counter() - t_dec0) * 1000.0
            err_type = type(exc).__name__
            fallback_code = "CLASSIFIER_MALFORMED_RESPONSE"
            fallback_reason = (
                f"CLASSIFIER_MALFORMED_RESPONSE: System One returned unusable output ({err_type}); queued for manual officer triage."
            )
            model_label = str(getattr(decision_engine, "MODEL_NAME", "unavailable"))
            triage_detail = err_type
        except _PROVIDER_ERRORS as exc:
            decision_ms = (time.perf_counter() - t_dec0) * 1000.0
            err_type = type(exc).__name__
            fallback_code = "CLASSIFIER_PROVIDER_FAILURE"
            fallback_reason = (
                f"CLASSIFIER_PROVIDER_FAILURE: System One unavailable ({err_type}); queued for manual officer triage."
            )
            model_label = str(getattr(decision_engine, "MODEL_NAME", "unavailable"))
            triage_detail = err_type
        else:
            decision_ms = (time.perf_counter() - t_dec0) * 1000.0
            shape_err = _validate_decision_result(candidate)
            if shape_err is not None:
                fallback_code = "CLASSIFIER_MALFORMED_RESPONSE"
                fallback_reason = (
                    f"CLASSIFIER_MALFORMED_RESPONSE: Invalid System One response ({shape_err}); queued for manual officer triage."
                )
                model_label = str(getattr(candidate, "model", None) or getattr(decision_engine, "MODEL_NAME", "unavailable"))
                triage_detail = shape_err
            else:
                dec = candidate
                decision_ms = float(dec.latency_ms) if dec.latency_ms else decision_ms
                model_label = dec.model
                if has_local_pii and not dec.contains_pii:
                    dec.contains_pii = True
                    dec.contains_pii_prob = max(dec.contains_pii_prob, 0.90)

    def _run_db_and_policy() -> tuple[
        tuple[
            dict[str, Any] | None,
            dict[str, Any] | None,
            list[dict[str, Any]],
            dict[str, Any] | None,
            SLAAssessment,
            str,
            str,
            list[str],
            str | None,
            str,
            float,
            float,
            float,
            DecisionResult | None,
            bool,
        ],
        dict[str, Any],
    ]:
        nonlocal fallback_code, fallback_reason, triage_detail
        t_post0 = time.perf_counter()
        active_dec = dec
        category: dict[str, Any] | None = None
        department: dict[str, Any] | None = None

        if active_dec is not None:
            category = db.get_category(active_dec.category_id)
            if not category:
                triage_detail = f"unknown_category_id={active_dec.category_id}"
                fallback_code = "INVALID_CATEGORY_MAPPING"
                fallback_reason = (
                    "INVALID_CATEGORY_MAPPING: Predicted category is not present in master configuration; queued for manual officer triage."
                )
                active_dec = None
            else:
                pol = ext.resolve_policy(category["category_id"], taluka)
                effective_dept_id = pol.department_id or category["responsible_department_id"]
                department = db.get_department(effective_dept_id)
                if not department:
                    triage_detail = f"unknown_department_id={effective_dept_id}"
                    fallback_code = "INVALID_DEPARTMENT_MAPPING"
                    fallback_reason = (
                        "INVALID_DEPARTMENT_MAPPING: Responsible department is not present in master configuration; queued for manual officer triage."
                    )
                    category = None
                    active_dec = None
                else:
                    effective_cat = dict(category)
                    if pol.department_id:
                        effective_cat["responsible_department_id"] = pol.department_id
                    if pol.sla_days is not None:
                        effective_cat["sla_days"] = int(pol.sla_days)
                    if pol.assignee:
                        effective_cat["default_assignee"] = pol.assignee
                    category = effective_cat
                    if pol.policy_version:
                        save_extra["policy_version"] = pol.policy_version
                    if pol.required_fields:
                        raw_answers = save_extra.get("answers")
                        answers_dict = raw_answers if isinstance(raw_answers, dict) else {}
                        missing_list = [
                            fid for fid in pol.required_fields
                            if fid not in answers_dict or answers_dict[fid] is None or str(answers_dict[fid]).strip() == ""
                        ]
                        save_extra["missing_fields"] = missing_list
                    if pol.require_review:
                        forced_review_reasons.append(
                            f"POLICY_REQUIRE_REVIEW: Policy {pol.policy_version} requires human review."
                        )

        if active_dec is None or category is None or department is None:
            # Manual-triage fallback: keep local PII scrubbing, multilingual term screen, and A2 safety retrieval.
            masked = scrub_pii(normalized_english)
            sensitive_res: dict[str, Any]
            try:
                db.ensure_embeddings()
                q_vec, q_model = db.embedder.embed_one_with_model(normalized_english)
                sensitive_res = db.find_sensitive_precedents(
                    normalized_english,
                    min_similarity=settings.rag_sim_floor,
                    top_k=5,
                    query_vec=q_vec,
                    query_model=q_model,
                    ensure_ready=False,
                )
            except Exception as exc:
                sensitive_res = {
                    "status": "FAILED",
                    "matches": [],
                    "query_model": None,
                    "eligible_count": 0,
                    "scored_count": 0,
                    "missing_embedding_count": 0,
                    "error": type(exc).__name__,
                }

            sensitive_precedents = sensitive_res["matches"]
            reasons: list[str] = [fallback_reason or "CLASSIFIER_PROVIDER_FAILURE: Queued for manual officer triage."]
            has_a2_hit = False
            for prec in sensitive_precedents:
                sim = float(prec.get("similarity_raw", prec.get("similarity", 0.0)))
                if (bool(prec.get("sensitive")) or bool(prec.get("identity_hiding"))) and sim >= settings.rag_sim_floor:
                    has_a2_hit = True
                    reasons.append(
                        f"RAG_SENSITIVE_GUARD: Similar precedent {prec['grievance_id']} (sim {sim:.2f}) is sensitive."
                    )
            if sensitive_term_hits:
                reasons.append("MULTILINGUAL_TERM_SCREEN: Independent safety screen detected sensitive terms.")
            if has_local_pii:
                reasons.append("PII_REVIEW_GUARD: Personal identifiers detected locally.")
            if sensitive_res["status"] == "FAILED":
                reasons.append(
                    f"SENSITIVE_RETRIEVAL_FAILED: Authoritative sensitive search failed ({sensitive_res.get('error') or 'error'})."
                )
            elif sensitive_res["status"] == "INCOMPLETE":
                reasons.append(
                    f"SENSITIVE_RETRIEVAL_INCOMPLETE: Sensitive embedding coverage incomplete ({sensitive_res.get('error') or 'missing vectors'})."
                )

            # Conservative protection on unclassified tickets until an officer reviews and classifies them.
            conservative_sensitive = bool(sensitive_term_hits or has_a2_hit)
            conservative_identity_hiding = bool(
                has_local_pii or conservative_sensitive or sensitive_res["status"] != "OK"
            )
            priority = "HIGH" if conservative_sensitive else "MEDIUM"
            sla_risk = SLAAssessment(
                risk_tier="UNASSESSED",
                alert=conservative_sensitive,
                reason="Pending manual category classification.",
            )
            post_ms = (time.perf_counter() - t_post0) * 1000.0
            total_ai_ms = intake_ms + decision_ms + post_ms
            grievance_id = db.next_grievance_id()
            a2_note = (
                f"; A2Status={sensitive_res['status']}"
                f"(scored={sensitive_res['scored_count']}/{sensitive_res['eligible_count']}, "
                f"missing={sensitive_res['missing_embedding_count']}, matches={len(sensitive_precedents)})"
            )

            t_db0 = time.perf_counter()
            saved = db.save_ticket_bundle(
                grievance_id=grievance_id,
                raw_text=raw_text,
                normalized_text=screened_norm,
                masked_text=masked,
                language=language,
                intake_channel=intake_channel,
                category=None,
                department=None,
                taluka=taluka,
                locality=locality,
                decision="HUMAN_REVIEW",
                priority=priority,
                urgency=None,
                affected_scope=None,
                sentiment=None,
                confidence=None,
                ai_summary=f"[AI-Assisted Estimate] {safe_summary}",
                policy_reasons=reasons,
                precedent_ids=[p["grievance_id"] for p in sensitive_precedents],
                duplicate_match=None,
                sla_risk_tier=sla_risk.risk_tier,
                sla_risk_reason=sla_risk.reason,
                sla_alert=sla_risk.alert,
                resolution_text=None,
                audit_reasoning=(
                    f"Decision=HUMAN_REVIEW; ManualTriage={fallback_code or 'UNKNOWN'}"
                    f"({triage_detail or 'n/a'}); Precedents={[p['grievance_id'] for p in sensitive_precedents]}; "
                    f"Reasons={reasons}{a2_note}{draft_audit_note}"
                ),
                total_latency_ms=total_ai_ms,
                model_name=model_label,
                sensitive_override=conservative_sensitive,
                identity_hiding_override=conservative_identity_hiding,
                audit_action="ROUTE_MANUAL_TRIAGE",
                extra=save_extra,
            )
            db_ms = (time.perf_counter() - t_db0) * 1000.0
            return (
                None,
                None,
                sensitive_precedents,
                None,
                sla_risk,
                priority,
                "HUMAN_REVIEW",
                reasons,
                None,
                masked,
                post_ms,
                db_ms,
                total_ai_ms,
                None,
                True,
            ), saved

        def _sanitize_precedents(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for p in items:
                p_copy = dict(p)
                for field_name in ("resolution_text", "normalized_text"):
                    raw_val = p_copy.get(field_name)
                    if raw_val:
                        chk = ext.check_text(str(raw_val), source="RETRIEVED_PRECEDENT")
                        if chk.sanitized_text is not None:
                            p_copy[field_name] = chk.sanitized_text
                        if chk.flagged:
                            code_str = ",".join(chk.risk_codes) if chk.risk_codes else "FLAGGED"
                            msg = f"TEXT_CHECK_FLAGGED: Retrieved precedent flagged risk_codes={code_str}."
                            if msg not in forced_review_reasons:
                                forced_review_reasons.append(msg)
                out.append(p_copy)
            return out

        # Embed once and share across Bucket A1 (grounding), A2 (sensitive), and Bucket B (duplicates).
        db.ensure_embeddings()
        q_vec, q_model = db.embedder.embed_one_with_model(screened_norm)

        grounding_precedents = _sanitize_precedents(
            db.find_grounding_precedents(
                screened_norm,
                category["category_id"],
                top_k=3,
                query_vec=q_vec,
                query_model=q_model,
                ensure_ready=False,
            )
        )
        sensitive_res = db.find_sensitive_precedents(
            screened_norm,
            min_similarity=settings.rag_sim_floor,
            top_k=5,
            query_vec=q_vec,
            query_model=q_model,
            ensure_ready=False,
        )
        sensitive_precedents = _sanitize_precedents(sensitive_res["matches"])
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
            category["default_priority"], active_dec.urgency, active_dec.affected_scope
        )
        decision_label, reasons, policy_note = evaluate_policy_gate(
            category,
            active_dec,
            grounding_precedents,
            sensitive_precedents=sensitive_precedents,
            sensitive_retrieval_status=sensitive_res["status"],
            sensitive_retrieval_error=sensitive_res.get("error"),
            has_sensitive_term_hit=bool(sensitive_term_hits),
            forced_review_reasons=forced_review_reasons,
            conf_threshold=settings.confidence_threshold,
            top2_prob_floor=settings.top2_sensitive_floor,
            rag_sim_floor=settings.rag_sim_floor,
            grounding_floor=settings.grounding_floor,
            pii_prob_floor=settings.pii_prob_floor,
        )
        post_ms = (time.perf_counter() - t_post0) * 1000.0

        # D-01 sensitive protection + low-confidence hold: if an independent sensitive/unverified-safety
        # signal fires OR AI confidence is below the separate protective routing floor (default 0.50,
        # without changing the 0.80 auto-resolve threshold) while the predicted category is NOT already
        # marked sensitive or identity_hiding, hold the complaint in D-03's protected manual-triage
        # queue with zero departmental dispatch.
        cat_is_protected = bool(category["sensitive"]) or bool(category["identity_hiding"])
        has_external_sensitive_signal = any(
            r.startswith(_SENSITIVE_GUARD_PREFIXES) for r in reasons
        )
        low_confidence_hold = float(active_dec.confidence) < float(settings.protected_triage_conf_floor)
        hold_for_protected_triage = (has_external_sensitive_signal or low_confidence_hold) and not cat_is_protected

        if hold_for_protected_triage:
            orig_cat_id = category["category_id"]
            orig_dept_id = department["department_id"]
            orig_conf = active_dec.confidence
            orig_top2 = [f"{c.category_id}:{c.prob:.2f}" for c in active_dec.top2_candidates]
            hold_headers: list[str] = []
            if has_external_sensitive_signal:
                hold_headers.append(
                    "PROTECTED_TRIAGE_HOLD: Sensitive or unverified-safety signal conflicted with a non-sensitive predicted category; held without departmental dispatch until officer review."
                )
            if low_confidence_hold:
                hold_headers.append(
                    f"LOW_CONFIDENCE_PROTECTED_HOLD: AI confidence {orig_conf:.2f} < protective threshold {settings.protected_triage_conf_floor:.2f}; held without departmental dispatch until officer review."
                )
            reasons = [*hold_headers, *reasons]
            fallback_code = "PROTECTED_TRIAGE_HOLD" if has_external_sensitive_signal else "LOW_CONFIDENCE_PROTECTED_HOLD"
            # Leftover fix 1: low-confidence hold stays held with zero dispatch,
            # but marks sensitive=1 ONLY when a real safety signal fired.
            hold_sensitive = bool(has_external_sensitive_signal)
            hold_identity_hiding = bool(has_external_sensitive_signal or has_local_pii)
            if hold_sensitive:
                priority = "HIGH" if priority in {"LOW", "MEDIUM"} else priority
            sla_risk = SLAAssessment(
                risk_tier="UNASSESSED",
                alert=hold_sensitive,
                reason=(
                    "Pending protected manual category classification."
                    if hold_sensitive
                    else "Pending manual category classification (low confidence)."
                ),
            )
            masked = scrub_pii(screened_norm)
            grievance_id = db.next_grievance_id()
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
            total_ai_ms = intake_ms + active_dec.latency_ms + post_ms
            t_db0 = time.perf_counter()
            saved = db.save_ticket_bundle(
                grievance_id=grievance_id,
                raw_text=raw_text,
                normalized_text=screened_norm,
                masked_text=masked,
                language=language,
                intake_channel=intake_channel,
                category=None,
                department=None,
                taluka=taluka,
                locality=locality,
                decision="HUMAN_REVIEW",
                priority=priority,
                urgency=None,
                affected_scope=None,
                sentiment=None,
                confidence=None,
                ai_summary=f"[AI-Assisted Estimate] {safe_summary}",
                policy_reasons=reasons,
                precedent_ids=[p["grievance_id"] for p in sensitive_precedents],
                duplicate_match=None,
                sla_risk_tier=sla_risk.risk_tier,
                sla_risk_reason=sla_risk.reason,
                sla_alert=hold_sensitive,
                resolution_text=None,
                audit_reasoning=(
                    f"Decision=HUMAN_REVIEW; HeldForProtectedTriage=True; "
                    f"PredictedCategory={orig_cat_id} ({orig_conf:.2f}); PredictedDept={orig_dept_id}; "
                    f"Top2={orig_top2}; Precedents={[p['grievance_id'] for p in sensitive_precedents]}; "
                    f"Reasons={reasons}{a2_note}{dup_warn}{draft_audit_note}"
                ),
                total_latency_ms=total_ai_ms,
                model_name=active_dec.model,
                sensitive_override=hold_sensitive,
                identity_hiding_override=hold_identity_hiding,
                audit_action="ROUTE_PROTECTED_TRIAGE",
                extra=save_extra,
            )
            db_ms = (time.perf_counter() - t_db0) * 1000.0
            return (
                None,
                None,
                sensitive_precedents,
                None,
                sla_risk,
                priority,
                "HUMAN_REVIEW",
                reasons,
                None,
                masked,
                post_ms,
                db_ms,
                total_ai_ms,
                None,
                True,
            ), saved

        masked = scrub_pii(screened_norm)
        if category["identity_hiding"] or active_dec.contains_pii:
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
                note = policy_note.strip().rstrip(".")
                # D-02 privacy fix: never copy another ticket's free-text officer note to a new citizen.
                parts = [
                    f"Work order WO-{grievance_id} dispatched;",
                    "Based on similar previously resolved complaints.",
                ]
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

        total_ai_ms = intake_ms + active_dec.latency_ms + post_ms

        t_db0 = time.perf_counter()
        saved = db.save_ticket_bundle(
            grievance_id=grievance_id,
            raw_text=raw_text,
            normalized_text=screened_norm,
            masked_text=masked,
            language=language,
            intake_channel=intake_channel,
            category=category,
            department=department,
            taluka=taluka,
            locality=locality,
            decision=decision_label,
            priority=priority,
            urgency=active_dec.urgency,
            affected_scope=active_dec.affected_scope,
            sentiment=active_dec.sentiment,
            confidence=active_dec.confidence,
            ai_summary=f"[AI-Assisted Estimate] {safe_summary}",
            policy_reasons=reasons,
            precedent_ids=[p["grievance_id"] for p in precedents],
            duplicate_match=dup_match,
            sla_risk_tier=sla_risk.risk_tier,
            sla_risk_reason=sla_risk.reason,
            sla_alert=sla_risk.alert,
            resolution_text=resolution_text,
            audit_reasoning=(
                f"Decision={decision_label}; Category={category['category_id']} ({active_dec.confidence:.2f}); "
                f"Top2={[f'{c.category_id}:{c.prob:.2f}' for c in active_dec.top2_candidates]}; "
                f"Precedents={[p['grievance_id'] for p in precedents]}; Reasons={reasons}{a2_note}{dup_warn}{draft_audit_note}"
            ),
            total_latency_ms=total_ai_ms,
            model_name=active_dec.model,
            extra=save_extra,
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
            active_dec,
            False,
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
                final_dec,
                manual_triage,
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
            final_dec,
            manual_triage,
        ), saved = _run_db_and_policy()

    trace_url: str | None = None
    if tracer is not None:
        rag_sensitive_triggered = any(r.startswith("RAG_SENSITIVE_GUARD:") for r in reasons)
        is_id_hidden = (
            bool(category["identity_hiding"])
            if category is not None
            else bool(saved.get("identity_hiding") or has_local_pii)
        )
        trace_url = tracer.record_pipeline_trace(
            grievance_id=saved["grievance_id"],
            masked_text=masked,
            intake_model=intake_model,
            intake_ms=intake_ms,
            language=language,
            taluka=taluka,
            locality=locality,
            decision_model=final_dec.model if final_dec is not None else model_label,
            decision_ms=final_dec.latency_ms if final_dec is not None else decision_ms,
            category_id=category["category_id"] if category is not None else None,
            confidence=final_dec.confidence if final_dec is not None else None,
            top2=(
                [
                    {"category_id": c.category_id, "prob": round(c.prob, 4), "sensitive": c.sensitive}
                    for c in final_dec.top2_candidates
                ]
                if final_dec is not None
                else []
            ),
            urgency=final_dec.urgency if final_dec is not None else None,
            sentiment=final_dec.sentiment if final_dec is not None else None,
            affected_scope=final_dec.affected_scope if final_dec is not None else None,
            precedents=precedents,
            embedding_backend=db.embedder.model_name,
            duplicate_match=dup_match,
            sla_risk_tier=sla_risk.risk_tier,
            sla_alert=sla_risk.alert,
            decision_label=decision_label,
            policy_reasons=reasons,
            work_order_id=saved["work_order_id"],
            mock_webhook_id=saved["mock_webhook_id"],
            identity_hiding=is_id_hidden,
            input_tokens=final_dec.input_tokens if final_dec is not None else 0,
            output_tokens=0,
            intake_channel=intake_channel,
            intake_output_summary=safe_summary,
            post_ms=post_ms,
            db_ms=db_ms,
            pii_detected=bool((final_dec.contains_pii if final_dec is not None else False) or has_local_pii),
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
        "decision": final_dec,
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
        "manual_triage": manual_triage,
        "manual_triage_reason": fallback_code,
        "timings": {
            "intake_ms": round(intake_ms, 2),
            "intake_model": intake_model,
            "decision1_ms": round(final_dec.latency_ms if final_dec is not None else decision_ms, 2),
            "decision_model": final_dec.model if final_dec is not None else model_label,
            "input_tokens": final_dec.input_tokens if final_dec is not None else None,
            "post_ms": round(post_ms, 2),
            "db_ms": round(db_ms, 2),
            "total_ms": round(total_ai_ms + db_ms, 2),
        },
    }
