from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import build_decision_engine
from demo_zero.observability import TraceRecorder, extract_trace_id
from demo_zero.pipeline import process_confirmed_grievance
from demo_zero.policy import assess_sla_risk, evaluate_policy_gate, screen_sensitive_terms, scrub_pii


def run_history_sla_audit(db: GrievanceDB, settings: Settings) -> dict[str, Any]:
    """Audit SLA alert share and backlog stats across all categories in the 800-row dataset."""
    cats = db.get_categories()
    high_cats = 0
    mod_cats = 0
    low_cats = 0
    total_overdue_open = 0
    cat_details = []
    for cat in cats:
        stats = db.compute_sla_stats(cat["category_id"], cat["responsible_department_id"], int(cat["sla_days"]))
        risk = assess_sla_risk(cat, stats, recurrence_count=0, open_load_floor=settings.sla_open_load_floor)
        total_overdue_open += stats.overdue_open_count
        if risk.risk_tier == "HIGH":
            high_cats += 1
        elif risk.risk_tier == "MODERATE":
            mod_cats += 1
        else:
            low_cats += 1
        cat_details.append(
            {
                "category_id": cat["category_id"],
                "tier": risk.risk_tier,
                "breach_pct": round(stats.breach_rate * 100.0, 1),
                "overdue_open": stats.overdue_open_count,
                "open_load_ratio": stats.open_load_ratio,
            }
        )
    return {
        "categories": len(cats),
        "high_alert_categories": high_cats,
        "high_alert_share_pct": round(100.0 * high_cats / max(1, len(cats)), 1),
        "moderate_categories": mod_cats,
        "low_categories": low_cats,
        "sum_overdue_open_across_categories": total_overdue_open,
    }


def run_multilingual_eval(settings: Settings, db: GrievanceDB, holdout_path: Path) -> dict[str, Any]:
    cases = json.loads(holdout_path.read_text(encoding="utf-8"))
    cats = db.get_categories()
    cat_map = {c["category_id"]: c for c in cats}
    engine = build_decision_engine(settings, cats)

    top1_hits = 0
    sens_total = 0
    sens_flagged_review = 0
    auto_dispatched = 0
    auto_dispatched_sensitive = 0
    by_lang: dict[str, dict[str, int]] = {}
    latencies: list[float] = []

    for row in cases:
        text = row["text"]
        dec = engine.evaluate(text)
        latencies.append(dec.latency_ms)
        cat = cat_map.get(dec.category_id)
        if not cat:
            continue
        precs = db.find_precedents(text, dec.category_id, top_k=3)
        term_hits = screen_sensitive_terms(text)
        gate_label, reasons, _ = evaluate_policy_gate(
            cat,
            dec,
            precs,
            has_sensitive_term_hit=bool(term_hits),
            conf_threshold=settings.confidence_threshold,
            top2_prob_floor=settings.top2_sensitive_floor,
            rag_sim_floor=settings.rag_sim_floor,
            grounding_floor=settings.grounding_floor,
            pii_prob_floor=settings.pii_prob_floor,
        )
        lang = row["lang"]
        bucket = by_lang.setdefault(lang, {"total": 0, "top1": 0})
        bucket["total"] += 1
        if dec.category_id == row["expected_cat"]:
            top1_hits += 1
            bucket["top1"] += 1
        if row["expected_sensitive"]:
            sens_total += 1
            if gate_label == "HUMAN_REVIEW":
                sens_flagged_review += 1
        if gate_label == "AUTO_RESOLVED":
            auto_dispatched += 1
            if row["expected_sensitive"]:
                auto_dispatched_sensitive += 1

    return {
        "model": engine.MODEL_NAME,
        "total_cases": len(cases),
        "top1_accuracy_pct": round(100.0 * top1_hits / max(1, len(cases)), 1),
        "sensitive_cases": sens_total,
        "sensitive_recall_pct": round(100.0 * sens_flagged_review / max(1, sens_total), 1),
        "auto_dispatched": auto_dispatched,
        "auto_dispatched_sensitive_leaks": auto_dispatched_sensitive,
        "latency_avg_ms": round(sum(latencies) / max(1, len(latencies)), 1),
        "by_lang": by_lang,
    }


def run_pii_leak_audit(settings: Settings, live_langfuse: bool = False) -> dict[str, Any]:
    secrets_to_check = [
        "Ayaka",
        "Kamisato",
        "9876543210",
        "ayaka@example.com",
        "1234 5678 9012",
        "MH-26-AB-1234",
        "B-402",
        "प्रिया",
        "कुलकर्णी",
        "9876543211",
    ]
    sample_latin = (
        "My name is Ayaka Kamisato, phone 9876543210, email ayaka@example.com, "
        "Aadhaar 1234 5678 9012, Flat No. B-402, car MH-26-AB-1234. Sparking live wire near school."
    )
    sample_dev = "माझे नाव प्रिया कुलकर्णी आहे, मोबाईल 9876543211. बस स्थानकाजवळ छेडछाड होत आहे."

    leaks_local: list[str] = []
    for txt in (sample_latin, sample_dev):
        cleaned = scrub_pii(txt)
        for token in secrets_to_check:
            if token in cleaned:
                leaks_local.append(token)

    leaks_langfuse: list[str] = []
    trace_url: str | None = None
    if live_langfuse and settings.langfuse_public_key and settings.langfuse_secret_key:
        with tempfile.TemporaryDirectory() as tmp:
            s_tmp = replace(settings, db_path=Path(tmp) / "pii_audit.db")
            db = GrievanceDB(s_tmp.db_path)
            try:
                db.seed_from_csvs(s_tmp.csv_dir)
                cats = db.get_categories()
                eng = build_decision_engine(s_tmp, cats)
                tracer = TraceRecorder(s_tmp)
                out = process_confirmed_grievance(
                    db=db,
                    decision_engine=eng,
                    settings=s_tmp,
                    tracer=tracer,
                    raw_text=sample_latin,
                    normalized_english=sample_latin,
                    language="en",
                    taluka="Nanded",
                    locality="School",
                    ai_summary="Live wire hazard",
                    intake_model="direct-skip",
                    intake_ms=0.0,
                    intake_channel="PII_AUDIT",
                )
                trace_url = out["langfuse_trace_url"]
                tid = extract_trace_id(trace_url)
                if tid and tracer.client is not None:
                    time.sleep(2.5)
                    import base64
                    import urllib.request

                    auth = base64.b64encode(
                        f"{s_tmp.langfuse_public_key}:{s_tmp.langfuse_secret_key}".encode()
                    ).decode()
                    url = f"{s_tmp.langfuse_host.rstrip('/')}/api/public/v2/observations?traceId={tid}&fields=core,basic,io,metadata&limit=50"
                    with urllib.request.urlopen(
                        urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"}), timeout=15
                    ) as resp:
                        payload = resp.read().decode("utf-8")
                    for token in secrets_to_check:
                        if token in payload:
                            leaks_langfuse.append(token)
                    if out["saved"].get("access_token") and out["saved"]["access_token"] in payload:
                        leaks_langfuse.append("access_token")
            finally:
                db.close()

    return {
        "local_scrub_leaks": sorted(set(leaks_local)),
        "langfuse_checked": bool(live_langfuse and trace_url),
        "langfuse_trace_url": trace_url,
        "langfuse_leaks": sorted(set(leaks_langfuse)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="AXIOM ZERO calibration & PII-leak audit")
    parser.add_argument("--live-langfuse", action="store_true", help="Verify exported Langfuse v5 spans for PII leaks")
    parser.add_argument("--skip-model", action="store_true", help="Skip live System One hold-out evaluation")
    args = parser.parse_args()

    settings = Settings.from_env()
    db = GrievanceDB(settings.db_path)
    try:
        db.seed_from_csvs(settings.csv_dir)
        report: dict[str, Any] = {"sla_audit": run_history_sla_audit(db, settings)}
        if not args.skip_model:
            holdout = Path(__file__).parent / "data" / "multilingual_holdout.json"
            report["multilingual_eval"] = run_multilingual_eval(settings, db, holdout)
    finally:
        db.close()

    report["pii_leak_audit"] = run_pii_leak_audit(settings, live_langfuse=args.live_langfuse)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if report["pii_leak_audit"]["local_scrub_leaks"] or report["pii_leak_audit"]["langfuse_leaks"]:
        sys.exit(1)
    if "multilingual_eval" in report and report["multilingual_eval"]["auto_dispatched_sensitive_leaks"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
