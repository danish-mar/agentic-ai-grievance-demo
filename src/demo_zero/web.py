from __future__ import annotations

import os
import statistics
import threading
import time
from typing import Any

from flask import Flask, jsonify, render_template, request

from .cli import BENCH_CASES, build_direct_intake
from .config import Settings
from .db import GrievanceDB
from .decision import DecisionEngine, build_decision_engine
from .intake import XKiroIntake
from .policy import (
    assess_sla_risk,
    compute_holistic_priority,
    evaluate_policy_gate,
    scrub_pii,
)


def create_app() -> Flask:
    app = Flask(__name__, template_folder="templates")
    settings = Settings.from_env()
    db = GrievanceDB(settings.db_path)
    seeded = db.seed_from_csvs(settings.csv_dir)
    categories = db.get_categories()
    known_areas = db.get_known_localities()
    lock = threading.Lock()

    intake_client: XKiroIntake | None = XKiroIntake(settings) if settings.xkiro_api_key else None
    missing_gemini = settings.missing_keys(require_xkiro=False)
    decision_engine: DecisionEngine | None = (
        None if missing_gemini else build_decision_engine(settings, categories)
    )

    def _process_confirmed(
        *,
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
        if decision_engine is None:
            raise RuntimeError("GEMINI_API_KEY is missing in .env for gemini-decision-1.")

        decision_input = normalized_english
        if raw_text and raw_text.lower() != normalized_english.lower():
            decision_input = f"{normalized_english}\nOriginal user message (for tone/mood): {raw_text}"
        area_parts = [p for p in (locality, taluka) if p and p.lower() not in decision_input.lower()]
        if area_parts:
            decision_input = f"{decision_input}\nLocation: {', '.join(area_parts)}"

        dec = decision_engine.evaluate(decision_input)
        if scrub_pii(raw_text) != raw_text and not dec.contains_pii:
            dec.contains_pii = True
            dec.contains_pii_prob = max(dec.contains_pii_prob, 0.90)

        t_post0 = time.perf_counter()
        with lock:
            category = db.get_category(dec.category_id)
            if not category:
                raise RuntimeError(f"Unknown category_id: {dec.category_id}")
            department = db.get_department(category["responsible_department_id"])
            if not department:
                raise RuntimeError(f"Unknown department_id: {category['responsible_department_id']}")

            precedents = db.find_precedents(normalized_english, category["category_id"], top_k=3)
            dup_match = db.find_duplicate_candidate(
                normalized_english, category["category_id"], taluka, locality
            )
            sla_stats = db.compute_sla_stats(
                category["category_id"], department["department_id"], int(category["sla_days"])
            )
            recurrence = db.count_recent_recurrence(category["category_id"], locality or taluka)
            sla_risk = assess_sla_risk(category, sla_stats, recurrence)
            priority = compute_holistic_priority(
                category["default_priority"], dec.urgency, dec.affected_scope
            )
            decision_label, reasons, policy_note = evaluate_policy_gate(
                category,
                dec,
                precedents,
                conf_threshold=settings.confidence_threshold,
                top2_prob_floor=settings.top2_sensitive_floor,
            )
            post_ms = (time.perf_counter() - t_post0) * 1000.0

            masked = scrub_pii(normalized_english)
            if category["identity_hiding"] or dec.contains_pii:
                masked = scrub_pii(masked)

            resolution_text = None
            if decision_label == "AUTO_RESOLVED":
                cat_match = next(
                    (
                        p
                        for p in precedents
                        if p["category_id"] == category["category_id"] and p.get("resolution_text")
                    ),
                    None,
                )
                base_res = (
                    cat_match["resolution_text"]
                    if cat_match
                    else f"Service request logged in {department['department_name']}."
                )
                resolution_text = base_res if policy_note in base_res else f"{base_res} ({policy_note})"

            total_ai_ms = intake_ms + dec.latency_ms + post_ms
            grievance_id = db.next_grievance_id()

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
                    f"Precedents={[p['grievance_id'] for p in precedents]}; Reasons={reasons}"
                ),
                total_latency_ms=total_ai_ms,
                model_name=dec.model,
            )
            db_ms = (time.perf_counter() - t_db0) * 1000.0

        return {
            "grievance_id": saved["grievance_id"],
            "status": saved["status"],
            "decision": decision_label,
            "category": {
                "category_id": category["category_id"],
                "category": category["category"],
                "subcategory": category["subcategory"],
                "sla_days": category["sla_days"],
                "sensitive": bool(category["sensitive"]),
                "identity_hiding": bool(category["identity_hiding"]),
            },
            "department": {
                "department_id": department["department_id"],
                "department_name": department["department_name"],
                "mock_webhook_id": department["mock_webhook_id"],
            },
            "signals": {
                "confidence": round(dec.confidence, 4),
                "priority": priority,
                "urgency": dec.urgency,
                "sentiment": dec.sentiment,
                "affected_scope": dec.affected_scope,
                "contains_pii": dec.contains_pii,
                "contains_pii_prob": round(dec.contains_pii_prob, 3),
                "top2": [
                    {"category_id": c.category_id, "prob": round(c.prob, 4), "sensitive": c.sensitive}
                    for c in dec.top2_candidates
                ],
            },
            "policy_reasons": reasons,
            "precedents": precedents,
            "duplicate": {
                "matched_id": dup_match["grievance_id"],
                "group_id": saved["group_id"],
                "similarity": dup_match.get("similarity"),
            }
            if dup_match
            else None,
            "sla": {
                "risk_tier": sla_risk.risk_tier,
                "alert": sla_risk.alert,
                "reason": sla_risk.reason,
                "due_date": saved["due_date"],
            },
            "work_order": {
                "work_order_id": saved["work_order_id"],
                "mock_webhook_id": saved["mock_webhook_id"],
            },
            "masked_text": masked,
            "ai_summary": f"[AI-Assisted Estimate] {ai_summary}",
            "audit_logs": db.get_grievance(saved["grievance_id"])["audit_logs"],
            "resolution_text": resolution_text,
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

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/meta")
    def api_meta():
        with lock:
            breaches = db.top_breaching_categories(8)
        return jsonify(
            {
                "seeded": seeded,
                "intake_model": settings.xkiro_model if intake_client else "disabled (no XKIRO_API_KEY)",
                "decision_backend": decision_engine.MODEL_NAME if decision_engine else "missing GEMINI_API_KEY",
                "has_xkiro": intake_client is not None,
                "has_gemini": decision_engine is not None,
                "top_breaches": breaches,
            }
        )

    @app.post("/api/intake")
    def api_intake():
        body = request.get_json(silent=True) or {}
        raw_text = str(body.get("text", "")).strip()
        use_intake = bool(body.get("use_intake", True))
        if not raw_text:
            return jsonify({"error": "Complaint text is required."}), 400

        if use_intake and intake_client is not None:
            res = intake_client.parse(raw_text, known_localities=known_areas)
        else:
            res = build_direct_intake(raw_text)

        return jsonify(
            {
                "raw_text": res.raw_text,
                "normalized_english": res.normalized_english,
                "language": res.language,
                "broad_location_taluka": res.broad_location_taluka,
                "broad_location_locality": res.broad_location_locality,
                "ai_summary": res.ai_summary,
                "missing_details": res.missing_details,
                "model": res.model,
                "latency_ms": res.latency_ms,
            }
        )

    @app.post("/api/grievances")
    def api_create_grievance():
        body = request.get_json(silent=True) or {}
        raw_text = str(body.get("raw_text", "")).strip()
        normalized = str(body.get("normalized_english") or raw_text).strip()
        if not raw_text:
            return jsonify({"error": "raw_text is required."}), 400

        try:
            out = _process_confirmed(
                raw_text=raw_text,
                normalized_english=normalized,
                language=str(body.get("language") or "unknown"),
                taluka=str(body.get("broad_location_taluka") or "").strip(),
                locality=str(body.get("broad_location_locality") or "").strip(),
                ai_summary=str(body.get("ai_summary") or normalized),
                intake_model=str(body.get("intake_model") or "direct-skip"),
                intake_ms=float(body.get("intake_ms") or 0.0),
                intake_channel="WEB_UI",
            )
            return jsonify(out), 201
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @app.get("/api/grievances/<grievance_id>")
    def api_get_grievance(grievance_id: str):
        with lock:
            g = db.get_grievance(grievance_id.strip().upper())
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        return jsonify(g)

    @app.post("/api/grievances/<grievance_id>/confirm")
    def api_confirm_grievance(grievance_id: str):
        with lock:
            g = db.confirm_grievance(grievance_id.strip().upper())
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        return jsonify(g)

    @app.post("/api/grievances/<grievance_id>/dispute")
    def api_dispute_grievance(grievance_id: str):
        body = request.get_json(silent=True) or {}
        reason = str(body.get("reason") or "Issue still unresolved").strip()
        with lock:
            g = db.dispute_grievance(grievance_id.strip().upper(), reason=reason)
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        return jsonify(g)

    @app.get("/api/queue")
    def api_queue():
        with lock:
            rows = db.list_queue_enriched(25)
        return jsonify({"items": rows})

    @app.patch("/api/grievances/<grievance_id>/status")
    def api_officer_status(grievance_id: str):
        body = request.get_json(silent=True) or {}
        status = str(body.get("status") or "Resolved").strip()
        resolution_text = str(body.get("resolution_text") or "Resolved by duty officer.").strip()
        with lock:
            g = db.officer_update_status(grievance_id.strip().upper(), status, resolution_text)
        if not g:
            return jsonify({"error": f"Ticket {grievance_id} not found."}), 404
        return jsonify(g)

    @app.patch("/api/groups/<group_id>")
    def api_group_action(group_id: str):
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "APPROVE").strip().upper()
        with lock:
            res = db.update_group_status(group_id.strip().upper(), action)
        if not res:
            return jsonify({"error": f"Group {group_id} not found."}), 404
        return jsonify(res)

    @app.get("/api/audits")
    def api_audits():
        with lock:
            rows = db.list_recent_audits(20)
        return jsonify({"items": rows})

    @app.post("/api/bench")
    def api_bench():
        body = request.get_json(silent=True) or {}
        use_intake = bool(body.get("use_intake", True)) and (intake_client is not None)
        results = []
        d1_latencies: list[float] = []
        try:
            for label, text in BENCH_CASES:
                if use_intake and intake_client is not None:
                    ir = intake_client.parse(text, known_localities=known_areas)
                else:
                    ir = build_direct_intake(text)
                out = _process_confirmed(
                    raw_text=ir.raw_text,
                    normalized_english=ir.normalized_english,
                    language=ir.language,
                    taluka=ir.broad_location_taluka,
                    locality=ir.broad_location_locality,
                    ai_summary=ir.ai_summary,
                    intake_model=ir.model,
                    intake_ms=ir.latency_ms,
                    intake_channel="BENCH_WEB",
                )
                d1_latencies.append(out["timings"]["decision1_ms"])
                results.append(
                    {
                        "label": label,
                        "grievance_id": out["grievance_id"],
                        "category_id": out["category"]["category_id"],
                        "confidence": out["signals"]["confidence"],
                        "decision": out["decision"],
                        "timings": out["timings"],
                    }
                )
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

        return jsonify(
            {
                "results": results,
                "stats": {
                    "min_ms": round(min(d1_latencies), 2) if d1_latencies else 0,
                    "avg_ms": round(statistics.mean(d1_latencies), 2) if d1_latencies else 0,
                    "max_ms": round(max(d1_latencies), 2) if d1_latencies else 0,
                },
            }
        )

    return app


def main() -> None:
    app = create_app()
    port = int(os.getenv("PORT", "5050"))
    app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    main()
