# AXIOM ZERO (`demo_zero`) — Policy-Gated Multilingual Agentic Grievance Officer

HackFusion 4.0 grievance redressal system featuring a **Rich Terminal CLI (`demo-zero`)**, a **Citizen Intake Portal (`/` — Flask + Tailwind)**, and a **Municipal Operations Console (`/console`)**, aligned with `../arch.md` and repository rules in [AGENTS.md](AGENTS.md).

## Core Capabilities

1. **Dynamic 3-CSV Bootloader & Atomic SQLite BLOB Vector Store ([db.py](src/demo_zero/db.py), [embeddings.py](src/demo_zero/embeddings.py)):**
   - Opens `department_directory.csv` (`20`), `grievance_category_master.csv` (`30`), and `mock_grievance_history.csv` (`800`) using `utf-8-sig` (resolved dynamically from `CSV_DIR`, `../docs/mock_csvs/`, `./docs/mock_csvs/`, `../`, or `./`). Works with unseen district or college CSV packs with zero hardcoded IDs.
   - Persists `8` relational SQLite tables including `grievance_embeddings` (`model`, `dim`, `vector_blob`, `updated_at`) and filters cosine queries strictly by `e.model = active_model` so vectors from different models never mix.
   - **Primary Embedder:** Local CUDA/CPU **`BAAI/bge-small-en-v1.5`** (`384`-dim via `transformers` + `torch`, `~136.4 MiB` VRAM, `~22–38 ms` warm query, zero `429` limits; prefers `local_files_only=True`). Optional `gemini-embedding-001` (`768`-dim) and deterministic offline `local-ngram-256` fallback.

2. **Pre-LLM PII Scrubbing + Multilingual Text & Voice Intake ([intake.py](src/demo_zero/intake.py), [policy.py](src/demo_zero/policy.py)):**
   - Redacts emails, Aadhaar/12-digit IDs, phone numbers, Indian vehicle plates (`MH-XX-XX-XXXX`), flat/house/plot IDs, and **Latin + Devanagari** name introducers locally before any remote call.
   - Translates/normalizes Marathi, Hindi, Minglish/Hinglish, and English via native `google.genai` **`gemini-3.1-flash-lite`** (`thinking_budget=0`, compact JSON schema `n/l/t/a/m`) with single-pass voice note transcription (`POST /api/intake/draft`). **Intake normalization is required for non-English accuracy** (raw Marathi `0/6`, raw Hindi `2/6` vs. `4/6` each with Intake ON).

3. **System-One Classifier (`0` output tokens) ([decision.py](src/demo_zero/decision.py)):**
   - Evaluates `category`, `urgency`, `sentiment`, `affected_scope`, `missing_critical_info`, and `contains_pii` in a single forward pass via:
     - **Primary:** Local CUDA GPU **`laya/multilingual`** (`322M`) via persistent `laya-serve` (`http://127.0.0.1:8000`).
     - **Fallback:** Google **`gemini-decision-1`** (`v1beta` Decisions API via `--backend gemini`).

4. **Fail-Closed Policy Gate, Honest Auto-Dispatch & Backlog-Aware SLA ([policy.py](src/demo_zero/policy.py), [pipeline.py](src/demo_zero/pipeline.py)):**
   - Orchestrated by a **typed Python agent pipeline** with named Langfuse v5 OTel spans *(not LangGraph)*.
   - Pure-Python `evaluate_policy_gate()` enforces `SENSITIVE_FLAG`, `IDENTITY_HIDING`, `AUTO_RES_DISABLED`, `MULTILINGUAL_TERM_SCREEN` (escalate-only), `CRITICAL_OR_WIDE_SCOPE`, `PII_REVIEW_GUARD`, `LOW_CONFIDENCE (< 0.80)`, `SENSITIVE_NEIGHBOR_GUARD (>= 0.15)`, `RAG_SENSITIVE_GUARD (>= 0.80)`, `NO_GROUNDING_PRECEDENT (>= 0.75)`, and `MISSING_INFO (>= 0.55)` — with **zero** `REJECTED` paths.
   - Routine cases passing all guards enter **`status = "Pending Citizen Confirmation"`** with precedent-grounded dispatch notes (closing only after citizen confirmation).
   - Bucket-B duplicate clustering uses **pure semantic cosine similarity** (`DUP_SIM_CUTOFF=0.80` same-locality, `DUP_CROSS_AREA_CUTOFF=0.90` cross-area — no locality-only bypass).
   - `compute_sla_stats()` uses resolved-only turnaround baselines (`CATEGORY n>=15 -> DEPARTMENT n>=10`), strictly category-scoped `overdue_open_count` (zero double-counting), and a multi-signal anti-fatigue `HIGH` rule (`5/30` categories = `16.7%` on the mock pack; thresholds set from history data).

5. **Per-Officer Auth, Ticket Tokens & Masked Langfuse v5 Observability ([web.py](src/demo_zero/web.py), [observability.py](src/demo_zero/observability.py)):**
   - Per-ticket `access_token` (SHA-256 hashed in SQLite; header-only **`X-Ticket-Token`** on `GET /api/grievances/<id>`, `/confirm`, `/dispute` — `?token=` rejected so tokens never leak in URL logs).
   - Security hardening: `MAX_CONTENT_LENGTH=10 MB`, semicolon-split audio MIME allowlist, `2,000`-char text cap, per-IP rate limiting (`429`), `_safe_limit()` clamping, `nosniff`/`DENY`/`no-referrer` headers, sanitized `work_orders` payloads, stripped precedent text in public `POST /api/grievances`, and local offline Tailwind (`src/demo_zero/static/tailwind.js`, zero CDN calls).
   - Named per-officer tokens via **`OFFICER_TOKENS`** (`name:token,...`, stored strictly in untracked `.env`; falls back to `OFFICER_API_TOKEN` or auto-generated session token). Records `[officer=<id>]` in `audit_logs.reasoning` on assign/status/group actions.
   - Records public, PII-scrubbed **Langfuse v5** traces (`mask_value` + `mask_otel_spans` returning `OtelSpanPatch`, token/secret stripping, `usage_details`, clickable trace URLs, and `citizen_confirmed` scores `1.0` / `0.0`).

---

## Speed & Latency (Measured vs. Typical Agentic Chains)

A typical agentic grievance bot chains 3–4 generative LLM calls (intake, classification, policy reasoning, action), each generating tokens over a network round trip, with self-reported confidence and prompt-driven policy. We keep LLMs out of the decision path: Gemini only translates and drafts (`~968 ms` avg with `gemini-3.1-flash-lite`, which the citizen reviews). Classification is one zero-output-token forward pass of a 322M-parameter encoder scoring all 30 categories plus urgency, sentiment, scope, missing-info, and PII flags with real probabilities in **`174–190 ms`** warm on a laptop RTX 2050 (cloud fallback `651–1,470 ms`). Retrieval with local **`BAAI/bge-small-en-v1.5`** (`384`-dim), duplicate clustering, SLA risk, and the Policy Gate add **`~36–43 ms` avg** (`p95: 54–57 ms`), so **classification to policy decision runs 100% locally in `~217–230 ms`** (and **`~1.18 s`** including intake).

---

## 1. Setup on a Fresh Clone

Requires [`uv`](https://docs.astral.sh/uv/) and `Python >= 3.12`:

```powershell
git clone <repo-url>
cd agentic-ai-grievance-demo

# Core install (Gemini fallback + Flask Web UI + Langfuse v5 + RAG)
uv sync

# Full local GPU Laya + local BGE-small embeddings (torch cu128 on Windows, fastapi < 0.135)
uv sync --extra laya
```

Place `department_directory.csv`, `grievance_category_master.csv`, and `mock_grievance_history.csv` in `../docs/mock_csvs/` (or `./docs/mock_csvs/` / `CSV_DIR`), then copy `.env.example` to `.env` and fill in your keys and `OFFICER_TOKENS` (never commit `.env`):

```powershell
cp .env.example .env
```

---

## 2. Running the System (Startup Order Matters)

### Step 1: Start Persistent Laya GPU Server (`laya-serve`)
Start `laya-serve` **before** Flask so Flask attaches to `:8000` instead of loading a duplicate model on the GPU:

```powershell
$env:LAYA_HOST="127.0.0.1"
$env:LAYA_PORT="8000"
$env:LAYA_DEVICE="cuda"
$env:LAYA_PRELOAD="1"
$env:LAYA_MODELS="multilingual"
$env:LAYA_MAX_LOADED="1"
uv run --no-sync laya-serve
```

### Step 2: Start Web Server (`demo-zero-web`)
```powershell
$env:USE_TF="0"
uv run --no-sync demo-zero-web
# Citizen Portal:           http://127.0.0.1:5050/
# Civic Operations Console: http://127.0.0.1:5050/console  (unlock with a named token from OFFICER_TOKENS in .env)
```

### CLI Commands (`demo-zero`)
```powershell
uv run --no-sync demo-zero --check
uv run --no-sync demo-zero --direct "Near Narukami School in Nanded an exposed electric wire is sparking dangerously!"
uv run --no-sync demo-zero --backend gemini --direct "Water pipeline leaking near Ardhapur Town"
uv run --no-sync demo-zero --bench --no-intake
```

---

## 3. REST API Summary

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /api/meta`, `/api/categories`, `/api/departments`, `/api/console/summary` | Public (non-PII) | Seed counts, backend status, aggregate console KPIs |
| `POST /api/intake`, `/api/intake/draft` | Public | Text or voice-note normalization (`audio` multipart) |
| `POST /api/grievances` | Public | Creates ticket; returns `{grievance_id, access_token, langfuse_trace_url}` |
| `GET /api/grievances/<id>` | `X-Ticket-Token` or `X-Officer-Token` | Track ticket status, notifications, audit log, trace URL |
| `POST /api/grievances/<id>/confirm`, `/dispute` | `X-Ticket-Token` | Confirm (`Closed`, score `1.0`) or dispute (`HUMAN_REVIEW`, score `0.0`) |
| `GET /api/officer/me` | `X-Officer-Token` | Returns authenticated `officer_id` |
| `GET /api/queue`, `/api/grievances`, `/api/grievances/history`, `/api/console/{groups,work-orders,overdue}` | `X-Officer-Token` | Filterable officer queues, SLA backlog & seeded history |
| `PATCH /api/grievances/<id>/assign`, `/status` | `X-Officer-Token` | Reassign or resolve (`APPROVED` groups fan out citizen notifications; logs `[officer=<id>]`) |
| `PATCH /api/groups/<group_id>` | `X-Officer-Token` | `APPROVE` or `SPLIT` provisional duplicate group (logs `[officer=<id>]`) |
| `POST /api/work-orders`, `GET /api/audits`, `/api/audit-logs` | `X-Officer-Token` | Work-order dispatch webhook & multi-actor audit log |

---

## 4. Verification & Measured Results (2026-12-19)

```powershell
# Unit & integration suite (13 tests incl. red-team security, recursive reply, RAG_SENSITIVE_GUARD & Bucket-B tests)
.venv\Scripts\python.exe -m pytest -v

# Calibrated hold-out + SLA reconciliation + fresh live Langfuse PII-leak audit (replays cached intake)
.venv\Scripts\python.exe tests\eval_calibration.py --with-intake --cache-intake tests\.intake_cache.json --live-langfuse

# Unseen college 3-CSV pack smoke test (COL01-COL12, DEP01-DEP06, 60 rows incl. MR/HI/Minglish)
.venv\Scripts\python.exe tests\eval_calibration.py --csv-dir tests\data\unseen_college_csvs
```

- **`pytest -v`:** **`13 passed in 13.05s`** (includes recursive `resolution_text` open+closed regression, `/api/bench` auth, audio MIME `;codecs=opus` + 10 MB `413` + security headers + offline `/static/tailwind.js`, red-team cross-citizen precedent masking + header-only `X-Ticket-Token` + sanitized `work_orders`, hand-made `RAG_SENSITIVE_GUARD`, Bucket-B bypass removal, and unseen college CSV pack check).
- **Calibrated Thresholds (on 36 team-written cases — not claimed as generalization):** `RAG_SIM_FLOOR=0.80`, `GROUNDING_FLOOR=0.75`, `DUP_SIM_CUTOFF=0.80`, `DUP_CROSS_AREA_CUTOFF=0.90`.
- **Hold-Out Accuracy (`eval_with_intake` / `NORM_PLUS_LOCATION`, cached 36/36):** Top-1 **`63.9%` (23/36)** | Top-2 **`80.6%` (29/36)** | Department **`72.2%` (26/36)** (`en: 7/12`, `mixed: 8/12`, `mr: 4/6`, `hi: 4/6`; raw no-intake: Top-1 `44.4%`, `en: 9/12`, `mixed: 5/12`, `mr: 0/6`, `hi: 2/6`). `PIPELINE_STYLE (norm+orig+loc)` scored Top-1 **`69.4%` (25/36)** | Top-2 **`80.6%`**.
- **Sensitive Cases Blocked:** No sensitive case auto-dispatched on our 36-case team-written hold-out (**`14/14`**, Wilson 95% CI: **`[78.5%, 100.0%]`**).
- **Routine Auto-Resolve Rate (Conservative):** **`4/22` (`18.2%`)** with Intake ON (`0/22` raw); top blockers: `CRITICAL_OR_WIDE_SCOPE: 14`, `LOW_CONFIDENCE: 9`, `NO_GROUNDING_PRECEDENT: 7` (System 1 zero-shot over-predicts `CRITICAL` urgency on `9/22` routine cases).
- **Unseen College 3-CSV Pack:** `6` depts, `12` `COL*` categories, `60` rows, `sum_cat_overdue_matches_unique: true` (`11 == 11`), `3/12` (`25.0%`) `HIGH` SLA alerts, `sensitive_probes_all_held: true` (both sensitive probes also fired `RAG_SENSITIVE_GUARD` under `bge-small`: `0.95` and `0.81`).
- **SLA Alert Audit (Cleanly Reseeded Municipal Mock Pack):** **`5/30` (`16.7%`) `HIGH`** (`C012`, `C017`, `C018`, `C026`, `C027`), `22` `MODERATE`, `3` `LOW`; overdue reconciled cleanly after reseed (**`304` synthetic + `0` live = `304` unique** across `800` seeded rows + real `WEB_UI` submissions).
- **Clean Public Langfuse v5 Demo Traces (all verified anonymous `HTTP 200`, zero leaks):**
  - Scenario 1 (Routine `AUTO_RESOLVED` `GRV-00801`, `wo_count=1`): [trace cd656094](https://cloud.langfuse.com/project/cmxgd5690055wad0kzd4ja1ol/traces/cd656094d34477438d240de789a115fb)
  - Scenario 2 (Sensitive + PII scrubbed `GRV-00802`, `langfuse_pii_leaks: []`): [trace d9f5e1f4](https://cloud.langfuse.com/project/cmxgd5690055wad0kzd4ja1ol/traces/d9f5e1f4ca254b68b837fd4a2fe3d81e)
  - Scenario 3 (Duplicate `GRV-00803` `sim=0.959` → `GRP-0001` + `HIGH` SLA `GRV-00805`): [trace 8101f139](https://cloud.langfuse.com/project/cmxgd5690055wad0kzd4ja1ol/traces/8101f1397ea2e99515c90ebd02cf7ad4)
- **Voice Pipeline Smoke Test (5 synthetic Windows SAPI English TTS clips — smoke test only, not human vernacular ASR evidence):** `1,376–2,102 ms` (avg `1,731.2 ms`), `0` phone leaks.
