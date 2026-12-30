# AXIOM ZERO — Project Rules & Engineering Conventions

These rules apply to all agents and contributors working in this repository (`agentic-ai-grievance-demo`). Align architecture changes with `../arch.md`.

## 1. Unseen Data & CSV Portability
- **Never hardcode** category IDs (`C001`–`C030`), department IDs (`D001`–`D020`), talukas, or localities in runtime logic. Everything loads dynamically from the 3 CSVs (`department_directory.csv`, `grievance_category_master.csv`, `mock_grievance_history.csv`).
- Always open supplied CSV files with `encoding="utf-8-sig"` (they start with a UTF-8 BOM).

## 2. Fail-Closed Responsible AI & Policy Gate
- Safety **never** relies on prompt compliance. All routing gates execute in pure Python (`src/demo_zero/policy.py`: `evaluate_policy_gate`).
- Never introduce an automated `REJECTED` branch or legal-liability determination.
- Routine tickets passing all guards enter `review_queue = "AUTO_RESOLVED"` with honest `status = "Pending Citizen Confirmation"` — **never** `"Resolved"` or `"Closed"` prior to citizen confirmation or officer update.
- Sensitive, identity-hiding, `CRITICAL`/wide-scope, ungrounded, missing-info, PII-flagged, or sensitive-term-screened complaints must route to `HUMAN_REVIEW`.
- Always badge AI-generated summaries with `[AI-Assisted Estimate]`.

## 3. Privacy, Security & Observability
- Run `scrub_pii()` locally **before** sending complaint text to any remote LLM or Langfuse export.
- Never print, log, commit, or emit `.env` secrets, `access_token`, or `access_token_hash` (keep them in `_SECRET_KEY_TOKENS` in `observability.py`).
- Citizen ticket routes (`GET /api/grievances/{id}`, `/confirm`, `/dispute`) require a valid per-ticket `X-Ticket-Token` / `?token=` or `X-Officer-Token`.
- Officer routes (`/api/queue`, `/api/grievances`, `/api/grievances/history`, `/assign`, `/status`, `/api/groups/{id}`, `/api/audits`, `/api/audit-logs`) require `X-Officer-Token`.
- Keep Langfuse dual masking active (`mask=mask_value` and `mask_otel_spans` returning `MaskOtelSpansResult` / `OtelSpanPatch`).

## 4. Embedding Integrity & Honest Measurements
- Store dense vectors inside SQLite (`grievance_embeddings`) and **always** filter cosine similarity queries by `e.model = active_model` so `gemini-embedding-001` and `local-ngram-256` vectors are never mixed.
- Never silently cache LLM calls to fabricate lower latency numbers. Report exact measured timings and test outcomes.

## 5. Runtime, Testing & Scope Conventions
- On Windows, start `laya-serve` (`127.0.0.1:8000`) **before** starting Flask (`127.0.0.1:5050`) so Flask attaches to `laya-serve` instead of spawning a duplicate GPU copy.
- Use `.venv\Scripts\python.exe -m pytest -v` (or `uv run --no-sync ...`) when background servers are running to avoid locking `demo-zero.exe`.
- Every change to `policy.py`, `db.py`, `observability.py`, or `web.py` auth must include corresponding assertions in `tests/test_pipeline.py` or `tests/extensions/`.
- Keep optional extensions (`WS /api/call/live`, Sarvam `saaras:v4`, FastAPI/Next.js, LangGraph checkpoints) cleanly decoupled from the core spine.
