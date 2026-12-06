from __future__ import annotations

import argparse
import statistics
import time
from dataclasses import replace
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from .config import DEMO_ROOT, Settings
from .db import GrievanceDB
from .decision import DecisionEngine, build_decision_engine
from .intake import IntakeResult, XKiroIntake
from .policy import (
    assess_sla_risk,
    compute_holistic_priority,
    evaluate_policy_gate,
    scrub_pii,
)

console = Console()

BENCH_CASES = [
    (
        "Routine Certificate Delay (C013)",
        "Vazirabad madhe maza caste certificate 3 aathavdyanpasun pending ahe, office madhe koni update det nahi.",
    ),
    (
        "Sensitive Exposed Wire + PII (C010)",
        "My name is Ayaka, phone 9876543210. Near Narukami School in Nanded an exposed electric wire is sparking dangerously!",
    ),
    (
        "Blocked Drain #1 (C008 High SLA Risk)",
        "Station Road Bhokar javal nali purna jam zali ahe ani ghan pani rastavar yetay.",
    ),
    (
        "Blocked Drain #2 Duplicate (C008)",
        "Drainage line near Station Road, Bhokar is overflowing onto the street since morning.",
    ),
]


def build_direct_intake(raw_text: str) -> IntakeResult:
    return IntakeResult(
        raw_text=raw_text,
        normalized_english=raw_text,
        language="direct",
        broad_location_taluka="",
        broad_location_locality="",
        ai_summary=raw_text,
        missing_details=[],
        model="direct-skip",
        latency_ms=0.0,
    )


def run_pipeline(
    *,
    db: GrievanceDB,
    intake_client: XKiroIntake | None,
    decision_engine: DecisionEngine,
    settings: Settings,
    raw_text: str,
    use_intake: bool = True,
    interactive_confirm: bool = True,
) -> dict[str, Any] | None:
    known_areas = db.get_known_localities()

    if use_intake:
        if intake_client is None:
            raise RuntimeError("XKIRO_API_KEY is missing in demo_zero/.env")
        intake = intake_client.parse(raw_text, known_localities=known_areas)
    else:
        intake = build_direct_intake(raw_text)

    if interactive_confirm:
        draft_tbl = Table(show_header=False, box=None, padding=(0, 1))
        draft_tbl.add_row("[bold cyan]Raw Input:[/]", intake.raw_text)
        draft_tbl.add_row("[bold cyan]Normalized:[/]", intake.normalized_english)
        draft_tbl.add_row("[bold cyan]Language:[/]", intake.language)
        draft_tbl.add_row("[bold cyan]Zone / Taluka:[/]", intake.broad_location_taluka or "(not detected)")
        draft_tbl.add_row("[bold cyan]Locality:[/]", intake.broad_location_locality or "(not detected)")
        draft_tbl.add_row("[bold cyan]Missing Info:[/]", ", ".join(intake.missing_details) or "None")
        draft_tbl.add_row("[bold yellow]xKiro Intake Latency:[/]", f"{intake.latency_ms:.1f} ms ({intake.model})")
        console.print(Panel(draft_tbl, title="Citizen Confirmation Card", border_style="cyan"))

        choice = Prompt.ask("Confirm submission?", choices=["y", "e", "n"], default="y")
        if choice == "n":
            console.print("[yellow]Cancelled before ticket creation.[/]")
            return None
        if choice == "e":
            tal = Prompt.ask("Zone / Taluka", default=intake.broad_location_taluka)
            loc = Prompt.ask("Locality", default=intake.broad_location_locality)
            norm = Prompt.ask("Normalized description", default=intake.normalized_english)
            intake.broad_location_taluka = tal.strip()
            intake.broad_location_locality = loc.strip()
            intake.normalized_english = norm.strip()

    # Keep normalized meaning plus original text (when different) so System One reads user mood/tone accurately.
    decision_input = intake.normalized_english
    if intake.raw_text and intake.raw_text.lower() != intake.normalized_english.lower():
        decision_input = f"{intake.normalized_english}\nOriginal user message (for tone/mood): {intake.raw_text}"
    area_parts = [
        p
        for p in (intake.broad_location_locality, intake.broad_location_taluka)
        if p and p.lower() not in decision_input.lower()
    ]
    if area_parts:
        decision_input = f"{decision_input}\nLocation: {', '.join(area_parts)}"
    dec = decision_engine.evaluate(decision_input)
    if scrub_pii(intake.raw_text) != intake.raw_text and not dec.contains_pii:
        dec.contains_pii = True
        dec.contains_pii_prob = max(dec.contains_pii_prob, 0.90)

    t_post0 = time.perf_counter()
    category = db.get_category(dec.category_id)
    if not category:
        raise RuntimeError(f"Unknown category_id returned by Decision 1: {dec.category_id}")
    department = db.get_department(category["responsible_department_id"])
    if not department:
        raise RuntimeError(f"Unknown department_id: {category['responsible_department_id']}")

    # Bucket A (RAG Precedents) + Bucket B (Duplicate Active Tickets) + SLA
    precedents = db.find_precedents(intake.normalized_english, category["category_id"], top_k=3)
    dup_match = db.find_duplicate_candidate(
        intake.normalized_english,
        category["category_id"],
        intake.broad_location_taluka,
        intake.broad_location_locality,
    )
    sla_stats = db.compute_sla_stats(
        category["category_id"], department["department_id"], int(category["sla_days"])
    )
    recurrence = db.count_recent_recurrence(
        category["category_id"],
        intake.broad_location_locality or intake.broad_location_taluka,
    )
    sla_risk = assess_sla_risk(category, sla_stats, recurrence)
    priority = compute_holistic_priority(
        category["default_priority"], dec.urgency, dec.affected_scope
    )

    # Policy Gate (Deterministic Python)
    decision_label, reasons, policy_note = evaluate_policy_gate(
        category,
        dec,
        precedents,
        conf_threshold=settings.confidence_threshold,
        top2_prob_floor=settings.top2_sensitive_floor,
    )
    post_ms = (time.perf_counter() - t_post0) * 1000.0

    masked = scrub_pii(intake.normalized_english)
    if category["identity_hiding"] or dec.contains_pii:
        masked = scrub_pii(masked)

    resolution_text = None
    if decision_label == "AUTO_RESOLVED":
        cat_match = next(
            (p for p in precedents if p["category_id"] == category["category_id"] and p.get("resolution_text")),
            None,
        )
        base_res = (
            cat_match["resolution_text"]
            if cat_match
            else f"Service request logged in {department['department_name']}."
        )
        resolution_text = base_res if policy_note in base_res else f"{base_res} ({policy_note})"

    total_ai_ms = intake.latency_ms + dec.latency_ms + post_ms
    grievance_id = db.next_grievance_id()

    t_db0 = time.perf_counter()
    saved = db.save_ticket_bundle(
        grievance_id=grievance_id,
        raw_text=intake.raw_text,
        normalized_text=intake.normalized_english,
        masked_text=masked,
        language=intake.language,
        intake_channel="TERMINAL_CLI" if use_intake else "TERMINAL_DIRECT",
        category=category,
        department=department,
        taluka=intake.broad_location_taluka,
        locality=intake.broad_location_locality,
        decision=decision_label,
        priority=priority,
        urgency=dec.urgency,
        affected_scope=dec.affected_scope,
        sentiment=dec.sentiment,
        confidence=dec.confidence,
        ai_summary=f"[AI-Assisted Estimate] {intake.ai_summary}",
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
    total_ms = total_ai_ms + db_ms

    return {
        "saved": saved,
        "intake": intake,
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
        "timings": {
            "intake_ms": round(intake.latency_ms, 2),
            "decision1_ms": round(dec.latency_ms, 2),
            "post_ms": round(post_ms, 2),
            "db_ms": round(db_ms, 2),
            "total_ms": round(total_ms, 2),
        },
    }


def render_result(res: dict[str, Any]) -> None:
    saved = res["saved"]
    dec = res["decision"]
    cat = res["category"]
    dept = res["department"]
    sla = res["sla"]
    t = res["timings"]

    color = "green" if res["decision_label"] == "AUTO_RESOLVED" else "red"
    top2_str = ", ".join(f"{c.category_id} ({c.prob:.2f})" for c in dec.top2_candidates)
    prec_str = ", ".join(
        f"{p['grievance_id']} (sim={p['similarity']:.2f})" for p in res["precedents"]
    )
    dup_str = (
        f"{res['duplicate']['grievance_id']} -> Group {saved['group_id']} (SUGGESTED)"
        if res["duplicate"]
        else "None"
    )

    out = Table(show_header=False, box=None, padding=(0, 1))
    out.add_row("[bold]Ticket ID:[/]", f"{saved['grievance_id']}  |  Status: [bold {color}]{saved['status']} ({res['decision_label']})[/]")
    out.add_row("[bold]Category -> Dept:[/]", f"{cat['category_id']} ({cat['subcategory']}) -> {dept['department_id']} ({dept['department_name']})")
    out.add_row("[bold]Top-2 Probs:[/]", top2_str)
    out.add_row("[bold]Signals:[/]", f"Priority={res['priority']} | Urgency={dec.urgency} | Sentiment={dec.sentiment} | Scope={dec.affected_scope}")
    out.add_row("[bold]Flags:[/]", f"sensitive={bool(cat['sensitive'])} | identity_hiding={bool(cat['identity_hiding'])} | pii_detected={dec.contains_pii} ({dec.contains_pii_prob:.2f})")
    reasons_str = "; ".join(r.rstrip(".") for r in res["reasons"])
    out.add_row("[bold]Policy Gate:[/]", reasons_str)
    out.add_row("[bold]RAG Precedents:[/]", prec_str or "None")
    out.add_row("[bold]Duplicate Match:[/]", dup_str)
    out.add_row("[bold]SLA Risk:[/]", f"{sla.risk_tier} (alert={sla.alert}) — {sla.reason}")
    out.add_row("[bold]Mock Webhook:[/]", f"{saved['work_order_id']} -> {saved['mock_webhook_id']}")
    if cat["identity_hiding"]:
        out.add_row("[bold]Masked Text:[/]", res["masked_text"])
    if res["resolution_text"]:
        out.add_row("[bold green]Auto-Reply:[/]", res["resolution_text"])

    console.print(Panel(out, title=f"Pipeline Result · {saved['grievance_id']}", border_style=color))

    lat = Table(title="Latency Breakdown (ms)", show_lines=False)
    lat.add_column("Stage", style="cyan")
    lat.add_column("Model / Engine", style="magenta")
    lat.add_column("Latency (ms)", justify="right", style="bold yellow")
    lat.add_row("1. Complaint Intake", res["intake"].model, f"{t['intake_ms']:.2f}")
    tok_info = f" ({dec.input_tokens} in tok, 0 out tok)" if dec.input_tokens else " (0 out tok)"
    lat.add_row("2. System One (Decision 1)", dec.model + tok_info, f"{t['decision1_ms']:.2f}")
    lat.add_row("3. RAG + Dup + SLA + Policy", "Python + SQLite", f"{t['post_ms']:.2f}")
    lat.add_row("4. Persist + Webhook + Audit", "SQLite", f"{t['db_ms']:.2f}")
    lat.add_row("[bold]Total Pipeline[/]", "End-to-End", f"[bold]{t['total_ms']:.2f}[/]")
    console.print(lat)


def run_benchmark(
    db: GrievanceDB,
    intake_client: XKiroIntake | None,
    decision_engine: DecisionEngine,
    settings: Settings,
    use_intake: bool = True,
) -> None:
    console.print("\n[bold cyan]Running latency benchmark across 4 scenarios...[/]\n")
    summary = Table(title=f"System One Benchmark · {decision_engine.MODEL_NAME}")
    summary.add_column("Scenario")
    summary.add_column("Category", justify="center")
    summary.add_column("Conf", justify="right")
    summary.add_column("Decision")
    summary.add_column("xKiro (ms)", justify="right")
    summary.add_column("Decision-1 (ms)", justify="right", style="bold yellow")
    summary.add_column("Post+DB (ms)", justify="right")
    summary.add_column("Total (ms)", justify="right", style="bold")

    d1_latencies: list[float] = []
    for label, text in BENCH_CASES:
        res = run_pipeline(
            db=db,
            intake_client=intake_client,
            decision_engine=decision_engine,
            settings=settings,
            raw_text=text,
            use_intake=use_intake,
            interactive_confirm=False,
        )
        assert res is not None
        t = res["timings"]
        d1_latencies.append(t["decision1_ms"])
        summary.add_row(
            label,
            res["category"]["category_id"],
            f"{res['decision'].confidence:.2f}",
            res["decision_label"],
            f"{t['intake_ms']:.1f}",
            f"{t['decision1_ms']:.1f}",
            f"{t['post_ms'] + t['db_ms']:.1f}",
            f"{t['total_ms']:.1f}",
        )

    console.print(summary)
    if d1_latencies:
        console.print(
            f"[bold yellow]{decision_engine.MODEL_NAME} stats:[/] "
            f"min={min(d1_latencies):.1f} ms | "
            f"avg={statistics.mean(d1_latencies):.1f} ms | "
            f"max={max(d1_latencies):.1f} ms\n"
        )


def print_queue(db: GrievanceDB) -> None:
    rows = db.list_human_queue(10)
    tbl = Table(title="Top Open Human Queue (Live + Seeded)")
    tbl.add_column("ID")
    tbl.add_column("Cat")
    tbl.add_column("Priority")
    tbl.add_column("SLA Alert")
    tbl.add_column("Group")
    tbl.add_column("Origin")
    tbl.add_column("Text (Masked)")
    for r in rows:
        tbl.add_row(
            r["grievance_id"],
            r["category_id"],
            r["priority"],
            "YES" if r["sla_alert"] else "-",
            r["incident_group_id"] or "-",
            r["data_origin"],
            (r["masked_text"] or "")[:55],
        )
    console.print(tbl)


def print_sla(db: GrievanceDB) -> None:
    rows = db.top_breaching_categories(10)
    tbl = Table(title="Top Historically Breaching Categories (Demo SLA Values)")
    tbl.add_column("Cat")
    tbl.add_column("Subcategory")
    tbl.add_column("SLA (d)", justify="right")
    tbl.add_column("Resolved (n)", justify="right")
    tbl.add_column("Breach %", justify="right", style="bold red")
    for r in rows:
        tbl.add_row(
            r["category_id"],
            r["subcategory"],
            str(r["sla_days"]),
            str(r["n_resolved"]),
            f"{r['breach_pct']}%",
        )
    console.print(tbl)


def print_audits(db: GrievanceDB) -> None:
    rows = db.list_recent_audits(10)
    tbl = Table(title="Recent AI_SYSTEM Audit Logs")
    tbl.add_column("Ticket")
    tbl.add_column("Actor")
    tbl.add_column("Model")
    tbl.add_column("Conf", justify="right")
    tbl.add_column("Latency (ms)", justify="right")
    tbl.add_column("Action")
    for r in rows:
        tbl.add_row(
            r["grievance_id"],
            r["actor"],
            r["model"] or "-",
            f"{r['confidence']:.2f}" if r["confidence"] is not None else "-",
            f"{r['latency_ms']:.1f}" if r["latency_ms"] is not None else "-",
            r["action"],
        )
    console.print(tbl)


def main() -> None:
    parser = argparse.ArgumentParser(description="HackFusion demo_zero: xKiro + Laya / Gemini Decision 1 + SQLite")
    parser.add_argument("--bench", action="store_true", help="Run 4-scenario latency benchmark and exit")
    parser.add_argument("--direct", type=str, default=None, help="Skip xKiro intake and run System One directly on text")
    parser.add_argument("--no-intake", action="store_true", help="Skip xKiro intake during --bench")
    parser.add_argument("--backend", choices=["laya", "gemini"], default=None, help="Override DECISION_BACKEND (laya or gemini)")
    parser.add_argument("--preload", action="store_true", help="Preload Laya checkpoints into memory at startup")
    parser.add_argument("--reseed", action="store_true", help="Force reload CSVs into SQLite")
    parser.add_argument("--check", action="store_true", help="Seed SQLite from CSVs and print SLA stats (no API calls)")
    args = parser.parse_args()

    settings = Settings.from_env()
    if args.backend:
        settings = replace(settings, decision_backend=args.backend)
    if args.preload:
        settings = replace(settings, laya_preload=True)

    t0 = time.perf_counter()
    db = GrievanceDB(settings.db_path)
    try:
        seeded = db.seed_from_csvs(settings.csv_dir, force=args.reseed)
    except FileNotFoundError as exc:
        console.print(
            f"[bold red]Missing seed CSV file:[/] {exc.filename}\n"
            "Place `department_directory.csv`, `grievance_category_master.csv`, and `mock_grievance_history.csv` "
            f"in [cyan]{settings.csv_dir}[/] (or `./docs/mock_csvs/`), or set `CSV_DIR` in [cyan]{DEMO_ROOT / '.env'}[/]."
        )
        db.close()
        return
    boot_ms = (time.perf_counter() - t0) * 1000.0

    if settings.decision_backend == "laya":
        mode = settings.laya_model or "auto: english/multilingual"
        if settings.laya_serve_url:
            sys_one_label = f"laya-serve @ {settings.laya_serve_url} ({mode})"
        else:
            sys_one_label = f"Laya Router ({mode})"
    else:
        sys_one_label = "gemini-decision-1 (v1beta Decisions API)"

    console.print(
        Panel(
            f"[bold]SQLite:[/] {settings.db_path.name}  "
            f"([green]{seeded['categories']}[/] categories, [green]{seeded['departments']}[/] departments, "
            f"[green]{seeded['history']}[/] history rows loaded in [yellow]{boot_ms:.1f} ms[/])\n"
            f"[bold]Intake LLM (xKiro):[/] {settings.xkiro_model} @ {settings.xkiro_base_url}\n"
            f"[bold]System One:[/] {sys_one_label}",
            title="demo_zero · System One Latency Terminal",
            border_style="blue",
        )
    )

    if args.check:
        print_sla(db)
        db.close()
        return

    need_xkiro = not (args.direct or args.no_intake)
    missing = settings.missing_keys(require_xkiro=need_xkiro)
    if missing:
        console.print(
            f"[bold red]Missing API key(s):[/] {', '.join(missing)}\n"
            f"Add them to: [cyan]{DEMO_ROOT / '.env'}[/]\n"
            f"Tip: You can still inspect the seeded DB offline with [bold]uv run demo-zero --check[/]."
        )
        db.close()
        return

    categories = db.get_categories()
    intake_client = XKiroIntake(settings) if settings.xkiro_api_key else None
    decision_engine = build_decision_engine(settings, categories)

    try:
        if args.direct:
            res = run_pipeline(
                db=db,
                intake_client=intake_client,
                decision_engine=decision_engine,
                settings=settings,
                raw_text=args.direct,
                use_intake=False,
                interactive_confirm=False,
            )
            if res:
                render_result(res)
            return

        if args.bench:
            run_benchmark(db, intake_client, decision_engine, settings, use_intake=not args.no_intake)
            return

        console.print(
            "[dim]Type a complaint in Marathi, Hindi, Minglish, or English.\n"
            "Commands: /bench | /direct <text> | /queue | /sla | /audit | /reseed | /quit[/]\n"
        )
        while True:
            raw = Prompt.ask("[bold green]Complaint>[/]").strip()
            if not raw:
                continue
            if raw in {"/quit", "/exit", "quit", "exit"}:
                break
            if raw == "/help":
                console.print("Commands: /bench | /direct <text> | /queue | /sla | /audit | /reseed | /quit")
                continue
            if raw == "/queue":
                print_queue(db)
                continue
            if raw == "/sla":
                print_sla(db)
                continue
            if raw == "/audit":
                print_audits(db)
                continue
            if raw == "/reseed":
                info = db.seed_from_csvs(settings.csv_dir, force=True)
                console.print(f"[green]Reseeded SQLite:[/] {info}")
                continue
            if raw == "/bench":
                run_benchmark(db, intake_client, decision_engine, settings, use_intake=True)
                continue
            if raw.startswith("/direct "):
                res = run_pipeline(
                    db=db,
                    intake_client=intake_client,
                    decision_engine=decision_engine,
                    settings=settings,
                    raw_text=raw[len("/direct "):].strip(),
                    use_intake=False,
                    interactive_confirm=False,
                )
                if res:
                    render_result(res)
                continue

            res = run_pipeline(
                db=db,
                intake_client=intake_client,
                decision_engine=decision_engine,
                settings=settings,
                raw_text=raw,
                use_intake=intake_client is not None,
                interactive_confirm=True,
            )
            if res:
                render_result(res)
    finally:
        db.close()
