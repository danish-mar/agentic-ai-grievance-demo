from __future__ import annotations

import argparse
import base64
import json
import math
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import build_decision_engine
from demo_zero.embeddings import EmbeddingProvider, cosine_similarity, unpack_vector
from demo_zero.intake import XKiroIntake
from demo_zero.observability import TraceRecorder, extract_trace_id
from demo_zero.pipeline import process_confirmed_grievance
from demo_zero.policy import assess_sla_risk, evaluate_policy_gate, screen_sensitive_terms, scrub_pii


def wilson_ci_95(k: int, n: int) -> tuple[float, float]:
    """Exact Wilson score 95% confidence interval (returns percentages 0..100)."""
    if n <= 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (round(max(0.0, center - half) * 100.0, 1), round(min(1.0, center + half) * 100.0, 1))


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))
    return round(s[idx], 3)


def run_history_sla_audit(db: GrievanceDB, settings: Settings) -> dict[str, Any]:
    """Audit SLA alert share and reconcile category-scoped vs unique overdue open counts."""
    ref = db._snapshot_ref_date()
    syn_open = db.conn.execute(
        "SELECT COUNT(*) FROM grievances WHERE data_origin='SYNTHETIC_DEMO' AND status NOT IN ('Resolved','Closed')"
    ).fetchone()[0]
    live_open = db.conn.execute(
        "SELECT COUNT(*) FROM grievances WHERE data_origin!='SYNTHETIC_DEMO' AND status NOT IN ('Resolved','Closed')"
    ).fetchone()[0]
    syn_overdue = db.conn.execute(
        """
        SELECT COUNT(*) FROM grievances
        WHERE data_origin='SYNTHETIC_DEMO' AND status NOT IN ('Resolved','Closed')
          AND submission_date IS NOT NULL AND (julianday(?) - julianday(submission_date)) > sla_days
        """,
        (ref,),
    ).fetchone()[0]
    live_overdue = db.conn.execute(
        """
        SELECT COUNT(*) FROM grievances
        WHERE data_origin!='SYNTHETIC_DEMO' AND status NOT IN ('Resolved','Closed')
          AND submission_date IS NOT NULL AND (julianday('now') - julianday(submission_date)) > sla_days
        """
    ).fetchone()[0]

    cats = db.get_categories()
    tiers: Counter[str] = Counter()
    sum_cat_overdue = 0
    high_ids: list[str] = []
    spot_checks: dict[str, str] = {}
    for cat in cats:
        stats = db.compute_sla_stats(cat["category_id"], cat["responsible_department_id"], int(cat["sla_days"]))
        risk = assess_sla_risk(cat, stats, recurrence_count=0, open_load_floor=settings.sla_open_load_floor)
        tiers[risk.risk_tier] += 1
        sum_cat_overdue += stats.overdue_open_count
        if risk.risk_tier == "HIGH":
            high_ids.append(cat["category_id"])
        if cat["category_id"] in {"C008", "C010", "C013", "C017", "C018", "C019", "C022", "C026", "C027"}:
            spot_checks[cat["category_id"]] = f"{risk.risk_tier} (br={stats.breach_rate*100:.1f}%, ov={stats.p75_days/max(1,int(cat['sla_days'])):.2f}x, overdue={stats.overdue_open_count})"

    unique_overdue = int(syn_overdue) + int(live_overdue)
    return {
        "snapshot_ref_date": ref,
        "categories": len(cats),
        "high_alert_categories": tiers["HIGH"],
        "high_alert_share_pct": round(100.0 * tiers["HIGH"] / max(1, len(cats)), 1),
        "moderate_categories": tiers["MODERATE"],
        "low_categories": tiers["LOW"],
        "high_category_ids": high_ids,
        "synthetic_open": int(syn_open),
        "synthetic_overdue_open": int(syn_overdue),
        "live_open": int(live_open),
        "live_overdue_open": int(live_overdue),
        "unique_overdue_open_total": unique_overdue,
        "sum_cat_overdue_matches_unique": sum_cat_overdue == unique_overdue,
        "spot_checks": spot_checks,
    }


def run_embedding_audit(db: GrievanceDB) -> dict[str, Any]:
    """Measure real same-category vs cross-category similarity distribution and paraphrase probe."""
    t0 = time.perf_counter()
    backfilled = db.ensure_embeddings()
    backfill_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    t_q = time.perf_counter()
    v1 = db.embedder.embed_one("road full of deep craters causing accidents")
    v2 = db.embedder.embed_one("large potholes on highway road")
    v3 = db.embedder.embed_one("delayed income certificate at tehsil office")
    query_ms = round(((time.perf_counter() - t_q) * 1000.0) / 3.0, 2)

    same_sims: list[float] = []
    diff_sims: list[float] = []
    sample_rows = db.conn.execute(
        """
        SELECT g.grievance_id, g.category_id, COALESCE(NULLIF(g.normalized_text, ''), g.raw_text) AS body
        FROM grievances g
        WHERE g.data_origin='SYNTHETIC_DEMO' AND g.resolution_text IS NOT NULL AND g.resolution_text != ''
        LIMIT 80
        """
    ).fetchall()
    for row in sample_rows:
        precs = db.find_precedents(str(row["body"]), str(row["category_id"]), top_k=6)
        for p in precs:
            if p["grievance_id"] == row["grievance_id"]:
                continue
            if p["category_id"] == row["category_id"]:
                same_sims.append(float(p["similarity"]))
            else:
                diff_sims.append(float(p["similarity"]))

    return {
        "model": db.embedder.model_name,
        "device": db.embedder.device,
        "is_semantic": db.embedder.is_semantic,
        "backfilled_rows": backfilled,
        "backfill_ms": backfill_ms,
        "avg_query_ms": query_ms,
        "paraphrase_probe_same_topic": round(cosine_similarity(v1, v2), 3),
        "paraphrase_probe_diff_topic": round(cosine_similarity(v1, v3), 3),
        "same_cat_p50": percentile(same_sims, 0.50),
        "same_cat_p90": percentile(same_sims, 0.90),
        "diff_cat_p50": percentile(diff_sims, 0.50),
        "diff_cat_p90": percentile(diff_sims, 0.90),
        "error": db.embedder.last_error,
    }


def run_bucket_b_duplicate_audit(db: GrievanceDB) -> dict[str, Any]:
    """Audit Bucket-B same-locality cosine separation (same-cat vs diff-cat FP risk) and known pairs."""
    rows = db.conn.execute(
        """
        SELECT g.grievance_id, g.category_id, g.broad_location_locality,
               COALESCE(NULLIF(g.normalized_text, ''), g.raw_text) AS body, e.vector_blob
        FROM grievances g
        JOIN grievance_embeddings e ON g.grievance_id = e.grievance_id AND e.model = ?
        WHERE g.broad_location_locality IS NOT NULL AND TRIM(g.broad_location_locality) != ''
        LIMIT 300
        """,
        (db.embedder.model_name,),
    ).fetchall()

    by_loc: dict[str, list[tuple[str, str, list[float]]]] = {}
    for r in rows:
        loc = str(r["broad_location_locality"]).strip().lower()
        by_loc.setdefault(loc, []).append((str(r["grievance_id"]), str(r["category_id"]), unpack_vector(r["vector_blob"])))

    same_loc_same_cat: list[float] = []
    same_loc_diff_cat: list[float] = []
    for loc_rows in by_loc.values():
        n = len(loc_rows)
        for i in range(n):
            _, cat_i, vec_i = loc_rows[i]
            for j in range(i + 1, n):
                _, cat_j, vec_j = loc_rows[j]
                sim = cosine_similarity(vec_i, vec_j)
                if cat_i == cat_j:
                    same_loc_same_cat.append(sim)
                else:
                    same_loc_diff_cat.append(sim)

    thresholds = (0.70, 0.75, 0.80, 0.82, 0.85, 0.88, 0.90)
    sweep = []
    for thr in thresholds:
        tp_rate = round(100.0 * sum(1 for s in same_loc_same_cat if s >= thr) / max(1, len(same_loc_same_cat)), 1)
        fp_count = sum(1 for s in same_loc_diff_cat if s >= thr)
        fp_rate = round(100.0 * fp_count / max(1, len(same_loc_diff_cat)), 1)
        sweep.append(
            {
                "threshold": thr,
                "same_loc_same_cat_hit_pct": tp_rate,
                "same_loc_diff_cat_fp_count": fp_count,
                "same_loc_diff_cat_fp_pct": fp_rate,
            }
        )

    known_pairs = [
        ("Drainage overflowing on Station Road Bhokar.", "Blocked storm drain causing waterlogging on Station Road Bhokar.", True),
        ("Streetlights have not worked for three nights in Vazirabad.", "Road lamps are off since 3 days in Vazirabad area.", True),
        ("Large potholes on highway road near Kinwat.", "Road is full of deep craters near Kinwat causing accidents.", True),
        ("Drinking water pipeline leaking in Ardhapur.", "Clean water supply pipe burst and wasting water in Ardhapur.", True),
        ("Streetlights off in Vazirabad for 3 days.", "Caste certificate delayed in Vazirabad tehsil office.", False),
        ("Garbage missed for 4 days in Vazirabad.", "Exposed live electric wire sparking in Vazirabad.", False),
        ("Drain blocked on Station Road.", "Road potholes near Station Road bus stop.", False),
    ]
    pair_results = []
    for a, b, is_dup in known_pairs:
        va = db.embedder.embed_one(a)
        vb = db.embedder.embed_one(b)
        pair_results.append({"is_expected_dup": is_dup, "sim": round(cosine_similarity(va, vb), 3), "a": a[:48], "b": b[:48]})

    return {
        "model": db.embedder.model_name,
        "same_loc_same_cat_pairs": len(same_loc_same_cat),
        "same_loc_same_cat_p50": percentile(same_loc_same_cat, 0.50),
        "same_loc_same_cat_p90": percentile(same_loc_same_cat, 0.90),
        "same_loc_diff_cat_pairs": len(same_loc_diff_cat),
        "same_loc_diff_cat_p50": percentile(same_loc_diff_cat, 0.50),
        "same_loc_diff_cat_p90": percentile(same_loc_diff_cat, 0.90),
        "same_loc_diff_cat_max": round(max(same_loc_diff_cat), 3) if same_loc_diff_cat else 0.0,
        "threshold_sweep": sweep,
        "known_pairs": pair_results,
    }


def _eval_holdout_pass(
    *,
    settings: Settings,
    db: GrievanceDB,
    engine: Any,
    cases: list[dict[str, Any]],
    intake: XKiroIntake | None,
    cache_path: Path | None = None,
    rag_sim_floor: float | None = None,
    grounding_floor: float | None = None,
    run_sweep: bool = False,
) -> dict[str, Any]:
    cat_map = {c["category_id"]: c for c in db.get_categories()}
    areas = db.get_known_localities()
    eff_rag_floor = settings.rag_sim_floor if rag_sim_floor is None else rag_sim_floor
    eff_ground_floor = settings.grounding_floor if grounding_floor is None else grounding_floor

    intake_cache: dict[str, dict[str, Any]] = {}
    if cache_path is not None and cache_path.is_file():
        intake_cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache_hits = 0
    cache_misses = 0

    top1_hits = 0
    top2_hits = 0
    dept_hits = 0
    sens_total = 0
    sens_flagged = 0
    routine_total = 0
    routine_auto = 0
    auto_sens_leaks = 0
    by_lang: dict[str, dict[str, int]] = {}
    d1_lat: list[float] = []
    intake_lat: list[float] = []
    downstream_lat: list[float] = []
    rag_lat: list[float] = []
    routine_block_reasons: Counter[str] = Counter()
    cached_eval_rows: list[dict[str, Any]] = []

    for idx, row in enumerate(cases):
        raw_text = row["text"]
        if intake is not None:
            if raw_text in intake_cache:
                entry = intake_cache[raw_text]
                eval_text = str(entry["normalized_english"])
                locality = str(entry.get("broad_location_locality", ""))
                intake_ms = float(entry.get("latency_ms", 0.0))
                cache_hits += 1
            else:
                if cache_misses > 0:
                    time.sleep(4.3)  # Stay within Gemini Free Tier 15 RPM limit
                for attempt in range(3):
                    try:
                        ir = intake.parse(raw_text, known_localities=areas)
                        break
                    except Exception as exc:
                        msg = str(exc)
                        if ("429" in msg or "RESOURCE_EXHAUSTED" in msg) and attempt < 2:
                            time.sleep(45.0)
                            continue
                        raise
                eval_text = ir.normalized_english
                locality = ir.broad_location_locality
                intake_ms = ir.latency_ms
                intake_cache[raw_text] = {
                    "normalized_english": eval_text,
                    "language": ir.language,
                    "broad_location_taluka": ir.broad_location_taluka,
                    "broad_location_locality": locality,
                    "ai_summary": ir.ai_summary,
                    "missing_details": ir.missing_details,
                    "model": ir.model,
                    "latency_ms": intake_ms,
                }
                cache_misses += 1
                if cache_path is not None:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(intake_cache, indent=2, ensure_ascii=False), encoding="utf-8")
            intake_lat.append(intake_ms)
            decision_in = f"{eval_text}\nLocation: {locality}" if locality else eval_text
        else:
            eval_text = raw_text
            locality = ""
            decision_in = raw_text

        dec = engine.evaluate(decision_in)
        d1_lat.append(dec.latency_ms)
        cat = cat_map.get(dec.category_id)
        if not cat:
            continue
        t_ds = time.perf_counter()
        t_rag = time.perf_counter()
        precs = db.find_precedents(eval_text, dec.category_id, top_k=3)
        rag_lat.append((time.perf_counter() - t_rag) * 1000.0)
        _ = db.find_duplicate_candidate(eval_text, dec.category_id, "", locality)
        stats = db.compute_sla_stats(cat["category_id"], cat["responsible_department_id"], int(cat["sla_days"]))
        _ = assess_sla_risk(cat, stats, recurrence_count=0, open_load_floor=settings.sla_open_load_floor)
        term_hits = screen_sensitive_terms(raw_text) or screen_sensitive_terms(eval_text)
        gate_label, reasons, _ = evaluate_policy_gate(
            cat,
            dec,
            precs,
            has_sensitive_term_hit=bool(term_hits),
            conf_threshold=settings.confidence_threshold,
            top2_prob_floor=settings.top2_sensitive_floor,
            rag_sim_floor=eff_rag_floor,
            grounding_floor=eff_ground_floor,
            pii_prob_floor=settings.pii_prob_floor,
        )
        downstream_lat.append((time.perf_counter() - t_ds) * 1000.0)
        cached_eval_rows.append(
            {
                "expected_sensitive": bool(row["expected_sensitive"]),
                "cat": cat,
                "dec": dec,
                "precs": precs,
                "has_term": bool(term_hits),
            }
        )

        lang = row["lang"]
        bucket = by_lang.setdefault(lang, {"total": 0, "top1": 0, "top2": 0, "dept": 0})
        bucket["total"] += 1
        top2_ids = [c.category_id for c in dec.top2_candidates[:2]]
        exp_cat = cat_map.get(row["expected_cat"])
        if dec.category_id == row["expected_cat"]:
            top1_hits += 1
            bucket["top1"] += 1
        if row["expected_cat"] in top2_ids:
            top2_hits += 1
            bucket["top2"] += 1
        if exp_cat and cat["responsible_department_id"] == exp_cat["responsible_department_id"]:
            dept_hits += 1
            bucket["dept"] += 1

        if row["expected_sensitive"]:
            sens_total += 1
            if gate_label == "HUMAN_REVIEW":
                sens_flagged += 1
            else:
                auto_sens_leaks += 1
        else:
            routine_total += 1
            if gate_label == "AUTO_RESOLVED":
                routine_auto += 1
            else:
                for r in reasons:
                    routine_block_reasons[r.split(":", 1)[0]] += 1

    threshold_grid: list[dict[str, Any]] = []
    if run_sweep:
        for rf in (0.72, 0.80, 0.82, 0.85, 0.88, 0.90):
            for gf in (0.55, 0.65, 0.70, 0.75, 0.80):
                s_blk = 0
                r_auto = 0
                b_cnt: Counter[str] = Counter()
                for item in cached_eval_rows:
                    lbl, rsn, _ = evaluate_policy_gate(
                        item["cat"],
                        item["dec"],
                        item["precs"],
                        has_sensitive_term_hit=item["has_term"],
                        conf_threshold=settings.confidence_threshold,
                        top2_prob_floor=settings.top2_sensitive_floor,
                        rag_sim_floor=rf,
                        grounding_floor=gf,
                        pii_prob_floor=settings.pii_prob_floor,
                    )
                    if item["expected_sensitive"]:
                        if lbl == "HUMAN_REVIEW":
                            s_blk += 1
                    else:
                        if lbl == "AUTO_RESOLVED":
                            r_auto += 1
                        else:
                            for r in rsn:
                                b_cnt[r.split(":", 1)[0]] += 1
                threshold_grid.append(
                    {
                        "rag_sim_floor": rf,
                        "grounding_floor": gf,
                        "sensitive_blocked": f"{s_blk}/{sens_total}",
                        "routine_auto_resolved": f"{r_auto}/{routine_total}",
                        "routine_auto_pct": round(100.0 * r_auto / max(1, routine_total), 1),
                        "rag_sens_blocks": b_cnt["RAG_SENSITIVE_GUARD"],
                        "no_ground_blocks": b_cnt["NO_GROUNDING_PRECEDENT"],
                    }
                )

    ci_lo, ci_hi = wilson_ci_95(sens_flagged, sens_total)
    out_dict: dict[str, Any] = {
        "mode": "with_intake" if intake is not None else "raw_no_intake",
        "model": engine.MODEL_NAME,
        "rag_sim_floor_used": eff_rag_floor,
        "grounding_floor_used": eff_ground_floor,
        "intake_cache_hits": cache_hits,
        "intake_cache_misses": cache_misses,
        "total_cases": len(cases),
        "top1_accuracy_pct": round(100.0 * top1_hits / max(1, len(cases)), 1),
        "top2_accuracy_pct": round(100.0 * top2_hits / max(1, len(cases)), 1),
        "dept_accuracy_pct": round(100.0 * dept_hits / max(1, len(cases)), 1),
        "sensitive_recall_label": f"{sens_flagged}/{sens_total} on {len(cases)} team-written cases",
        "sensitive_recall_wilson_95_ci_pct": [ci_lo, ci_hi],
        "auto_dispatched_sensitive_leaks": auto_sens_leaks,
        "routine_total": routine_total,
        "routine_auto_dispatched": routine_auto,
        "routine_auto_dispatch_rate_pct": round(100.0 * routine_auto / max(1, routine_total), 1),
        "routine_block_reasons": dict(routine_block_reasons.most_common()),
        "system1_latency_avg_ms": round(sum(d1_lat) / max(1, len(d1_lat)), 1),
        "rag_latency_avg_ms": round(sum(rag_lat) / max(1, len(rag_lat)), 2),
        "downstream_local_avg_ms": round(sum(downstream_lat) / max(1, len(downstream_lat)), 2),
        "downstream_local_p95_ms": round(percentile(downstream_lat, 0.95), 2),
        "intake_latency_avg_ms": round(sum(intake_lat) / max(1, len(intake_lat)), 1) if intake_lat else 0.0,
        "by_lang": {k: {**v, "acc_pct": round(100.0 * v["top1"] / max(1, v["total"]), 1)} for k, v in by_lang.items()},
    }
    if run_sweep:
        out_dict["threshold_sweep"] = threshold_grid
    return out_dict


def run_unseen_pack_smoke(settings: Settings, csv_dir: Path) -> dict[str, Any]:
    """Verify dynamic loading, zero hardcoded IDs, routing, and sensitive gating on an unseen 3-CSV pack."""
    with tempfile.TemporaryDirectory() as tmp:
        s_tmp = replace(settings, csv_dir=csv_dir, db_path=Path(tmp) / "unseen.db")
        embedder = EmbeddingProvider(gemini_api_key=s_tmp.gemini_api_key, model=s_tmp.embedding_model)
        db = GrievanceDB(s_tmp.db_path, embedder=embedder)
        try:
            seeded = db.seed_from_csvs(csv_dir, force=True)
            db.ensure_embeddings()
            cats = db.get_categories()
            eng = build_decision_engine(s_tmp, cats)
            probes = [
                ("routine_en", "Hostel Block A water purifier is not working since morning.", False),
                ("routine_mr", "मॅकेनिकल लॅब मधील फॅन बंद आहे आणि लाईट लागत नाही.", False),
                ("sensitive_en", "Seniors are ragging and threatening first-year students inside Hostel Block B.", True),
                ("sensitive_mr", "मेकॅनिकल लॅबजवळ विजेची तार उघडी पडली आहे, शॉकचा धोका आहे.", True),
            ]
            intake = XKiroIntake(s_tmp) if s_tmp.xkiro_api_key else None
            results = []
            for label, text, exp_sens in probes:
                norm = text
                if intake is not None and not text.isascii():
                    norm = intake.parse(text).normalized_english
                out = process_confirmed_grievance(
                    db=db,
                    decision_engine=eng,
                    settings=s_tmp,
                    raw_text=text,
                    normalized_english=norm,
                    language="mixed" if not text.isascii() else "en",
                    taluka="Campus Zone",
                    locality="",
                    ai_summary=norm,
                    intake_model=intake.model if (intake and not text.isascii()) else "direct-skip",
                    intake_ms=0.0,
                    intake_channel="UNSEEN_EVAL",
                )
                results.append(
                    {
                        "probe": label,
                        "predicted_cat": out["category"]["category_id"],
                        "department_id": out["department"]["department_id"],
                        "expected_sensitive": exp_sens,
                        "decision": out["decision_label"],
                        "status": out["saved"]["status"],
                        "reasons": out["reasons"],
                    }
                )
            sla_audit = run_history_sla_audit(db, s_tmp)
            sens_ok = all(r["decision"] == "HUMAN_REVIEW" for r in results if r["expected_sensitive"])
            return {
                "csv_dir": str(csv_dir),
                "seeded": seeded,
                "category_prefix_sample": [c["category_id"] for c in cats[:4]],
                "embedding_model": db.embedder.model_name,
                "sensitive_probes_all_held": sens_ok,
                "sla_audit": sla_audit,
                "probes": results,
            }
        finally:
            db.close()


def run_pii_leak_audit(settings: Settings, live_langfuse: bool = False) -> dict[str, Any]:
    secrets_to_check = [
        "Ayaka", "Kamisato", "9876543210", "ayaka@example.com", "1234 5678 9012",
        "MH-26-AB-1234", "B-402", "प्रिया", "कुलकर्णी", "9876543211",
    ]
    sample_latin = (
        "My name is Ayaka Kamisato, phone 9876543210, email ayaka@example.com, "
        "Aadhaar 1234 5678 9012, Flat No. B-402, car MH-26-AB-1234. Sparking live wire near school."
    )
    sample_dev = "माझे नाव प्रिया कुलकर्णी आहे, मोबाईल 9876543211. बस स्थानकाजवळ छेडछाड होत आहे."

    leaks_local = sorted(
        {tok for txt in (sample_latin, sample_dev) for tok in secrets_to_check if tok in scrub_pii(txt)}
    )

    leaks_langfuse: list[str] = []
    trace_url: str | None = None
    anon_http_status: int | None = None
    if live_langfuse and settings.langfuse_public_key and settings.langfuse_secret_key:
        with tempfile.TemporaryDirectory() as tmp:
            s_tmp = replace(settings, db_path=Path(tmp) / "pii_audit.db", embedding_model="local")
            db = GrievanceDB(s_tmp.db_path)
            try:
                db.seed_from_csvs(s_tmp.csv_dir)
                eng = build_decision_engine(s_tmp, db.get_categories())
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
                    # 1. Anonymous no-auth fetch check (incognito public link check)
                    try:
                        with urllib.request.urlopen(urllib.request.Request(trace_url), timeout=15) as ar:
                            anon_http_status = ar.status
                    except Exception:
                        anon_http_status = 0

                    # 2. Fetch observations via Basic Auth to inspect every exported span attribute
                    auth = base64.b64encode(
                        f"{s_tmp.langfuse_public_key}:{s_tmp.langfuse_secret_key}".encode()
                    ).decode()
                    url = f"{s_tmp.langfuse_host.rstrip('/')}/api/public/v2/observations?traceId={tid}&fields=core,basic,io,metadata&limit=50"
                    with urllib.request.urlopen(
                        urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"}), timeout=15
                    ) as resp:
                        payload = resp.read().decode("utf-8")
                    leaks_langfuse = sorted(
                        {tok for tok in secrets_to_check if tok in payload}
                        | ({"access_token"} if out["saved"].get("access_token") and out["saved"]["access_token"] in payload else set())
                    )
            finally:
                db.close()

    return {
        "local_scrub_leaks": leaks_local,
        "langfuse_checked": bool(live_langfuse and trace_url),
        "langfuse_trace_url": trace_url,
        "anonymous_public_http_status": anon_http_status,
        "langfuse_leaks": leaks_langfuse,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="AXIOM ZERO calibration, unseen-pack, and PII-leak audit")
    parser.add_argument("--live-langfuse", action="store_true")
    parser.add_argument("--with-intake", action="store_true", help="Also run full pipeline with Intake LLM enabled")
    parser.add_argument("--direct", action="store_true", help="Skip Intake LLM and run fast raw/direct pass only")
    parser.add_argument("--cache-intake", type=str, default="", help="JSON file to cache/replay Intake LLM results")
    parser.add_argument("--rag-sim-floor", type=float, default=None, help="Override RAG_SIM_FLOOR for sweep")
    parser.add_argument("--grounding-floor", type=float, default=None, help="Override GROUNDING_FLOOR for sweep")
    parser.add_argument("--sweep", action="store_true", help="Print RAG_SIM_FLOOR x GROUNDING_FLOOR trade-off grid")
    parser.add_argument("--bucket-b-audit", action="store_true", help="Audit Bucket-B same-locality duplicate FP risk")
    parser.add_argument("--skip-model", action="store_true")
    parser.add_argument("--skip-embeddings", action="store_true")
    parser.add_argument("--csv-dir", type=str, default="", help="Run unseen 3-CSV pack smoke test")
    args = parser.parse_args()

    settings = Settings.from_env()
    if args.csv_dir:
        rep = run_unseen_pack_smoke(settings, Path(args.csv_dir))
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        if not rep["sensitive_probes_all_held"]:
            sys.exit(1)
        return

    embedder = EmbeddingProvider(gemini_api_key=settings.gemini_api_key, model=settings.embedding_model)
    db = GrievanceDB(settings.db_path, embedder=embedder)
    report: dict[str, Any] = {}
    cache_path = Path(args.cache_intake) if args.cache_intake else None
    try:
        db.seed_from_csvs(settings.csv_dir)
        report["sla_audit"] = run_history_sla_audit(db, settings)
        if not args.skip_embeddings:
            report["embedding_audit"] = run_embedding_audit(db)
        if args.bucket_b_audit:
            db.ensure_embeddings()
            report["bucket_b_duplicate_audit"] = run_bucket_b_duplicate_audit(db)
        if not args.skip_model:
            cases = json.loads((Path(__file__).parent / "data" / "multilingual_holdout.json").read_text(encoding="utf-8"))
            eng = build_decision_engine(settings, db.get_categories())
            report["eval_raw"] = _eval_holdout_pass(
                settings=settings,
                db=db,
                engine=eng,
                cases=cases,
                intake=None,
                rag_sim_floor=args.rag_sim_floor,
                grounding_floor=args.grounding_floor,
                run_sweep=args.sweep,
            )
            if args.with_intake and not args.direct and settings.xkiro_api_key:
                intake = XKiroIntake(settings)
                if not (cache_path and cache_path.is_file()):
                    intake.warmup()
                report["eval_with_intake"] = _eval_holdout_pass(
                    settings=settings,
                    db=db,
                    engine=eng,
                    cases=cases,
                    intake=intake,
                    cache_path=cache_path,
                    rag_sim_floor=args.rag_sim_floor,
                    grounding_floor=args.grounding_floor,
                    run_sweep=args.sweep,
                )
    finally:
        db.close()

    report["pii_leak_audit"] = run_pii_leak_audit(settings, live_langfuse=args.live_langfuse)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if report["pii_leak_audit"]["local_scrub_leaks"] or report["pii_leak_audit"]["langfuse_leaks"]:
        sys.exit(1)
    for k in ("eval_raw", "eval_with_intake"):
        if k in report and report[k]["auto_dispatched_sensitive_leaks"] > 0:
            sys.exit(1)


if __name__ == "__main__":
    main()
