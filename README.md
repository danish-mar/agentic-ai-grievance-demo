# AXIOM ZERO (`demo_zero`) — Policy-Gated Multilingual Agentic Grievance Officer

HackFusion 4.0 grievance redressal system featuring a **Rich Terminal CLI (`demo-zero`)** and a **Flask + Tailwind Web Dashboard (`demo-zero-web`)**, aligned with `../arch.md` and repository rules in [AGENTS.md](AGENTS.md).

## Core Capabilities

1. **Dynamic 3-CSV Bootloader & Atomic SQLite BLOB Vector Store ([db.py](src/demo_zero/db.py), [embeddings.py](src/demo_zero/embeddings.py)):**
   - Opens `department_directory.csv` (`20`), `grievance_category_master.csv` (`30`), and `mock_grievance_history.csv` (`800`) using `utf-8-sig` (resolved dynamically from `CSV_DIR`, `../docs/mock_csvs/`, `./docs/mock_csvs/`, `../`, or `./`).
   - Persists `8` relational SQLite tables including `grievance_embeddings` (`model`, `dim`, `vector_blob`, `updated_at`) and filters cosine queries strictly by `e.model = active_model` so `gemini-embedding-001` and `local-ngram-256` vectors never mix.
   - Fast-fails cleanly on Gemini Free Tier `429` limits (`100` embed requests/min); set `EMBEDDING_MODEL=local` for instant offline operation.

2. **Pre-LLM PII Scrubbing + Multilingual Text & Voice Intake ([intake.py](src/demo_zero/intake.py), [policy.py](src/demo_zero/policy.py)):**
   - Redacts emails, Aadhaar/12-digit IDs, phone numbers, Indian vehicle plates (`MH-XX-XX-XXXX`), flat/house/plot IDs, and both **Latin & Devanagari** name introducers locally before any remote call.
   - Translates/normalizes Marathi, Hindi, Minglish/Hinglish, and English via native `google.genai` **`gemini-3.1-flash-lite`** (`thinking_budget=0`, compact JSON output schema `n/l/t/a/m`) with single-pass voice note transcription (`POST /api/intake/draft`) and TLS `warmup()`.

3. **System-One Classifier (`0` output tokens) ([decision.py](src/demo_zero/decision.py)):**
   - Evaluates `category`, `urgency`, `sentiment`, `affected_scope`, `missing_critical_info`, and `contains_pii` in a single forward pass via:
     - **Primary:** Local CUDA GPU **`laya/multilingual`** via persistent `laya-serve` (`http://127.0.0.1:8000`, `~184–248 ms` measured warm on RTX 2050).
     - **Fallback:** Google **`gemini-decision-1`** (`v1beta` Decisions API via `--backend gemini`).

4. **Fail-Closed Policy Gate, Honest Auto-Dispatch & Backlog-Aware SLA ([policy.py](src/demo_zero/policy.py), [pipeline.py](src/demo_zero/pipeline.py)):**
   - Pure-Python `evaluate_policy_gate()` enforces `SENSITIVE_FLAG`, `IDENTITY_HIDING`, `AUTO_RES_DISABLED`, `MULTILINGUAL_TERM_SCREEN` (independent escalate-only keyword guard), `CRITICAL_OR_WIDE_SCOPE`, `PII_REVIEW_GUARD`, `LOW_CONFIDENCE (< 0.80)`, `SENSITIVE_NEIGHBOR_GUARD (>= 0.15)`, `RAG_SENSITIVE_GUARD (>= 0.72)`, `NO_GROUNDING_PRECEDENT (>= 0.55)`, and `MISSING_INFO (>= 0.55)` — with **zero** `REJECTED` paths.
   - Routine cases passing all guards keep `review_queue = "AUTO_RESOLVED"` with honest initial **`status = "Pending Citizen Confirmation"`** and grounded dispatch notes (moving to `Closed` only after citizen confirmation).
   - `compute_sla_stats()` anchors static historical CSV overdue ages and `open_load_ratio` to the dataset snapshot date (`MAX(COALESCE(resolution_date, submission_date))`), falling back `CATEGORY (n>=15) -> DEPARTMENT (n>=10)`.

5. **Token-Gated Access Control, Duplicates & Langfuse v5 Observability ([web.py](src/demo_zero/web.py), [observability.py](src/demo_zero/observability.py)):**
   - Mints a per-ticket **`access_token`** (SHA-256 stored as `access_token_hash`, required via `X-Ticket-Token` or `?token=` on `GET /api/grievances/<id>`, `/confirm`, and `/dispute`), paired with a standalone **Track Ticket by ID** panel in the UI.
   - Protects officer routes (`/api/queue`, `/api/grievances`, `/api/grievances/history`, `/assign`, `/status`, `/api/groups/<id>`, `/api/work-orders`, `/api/audits`, `/api/audit-logs`) with **`X-Officer-Token`** (auto-generated and printed at startup if `OFFICER_API_TOKEN` is blank in `.env`).
   - Records public, PII-scrubbed **Langfuse v5** traces (`mask_value` + `mask_otel_spans` returning `OtelSpanPatch`, secret/token key stripping, token `usage_details`, clickable trace URLs, and `citizen_confirmed` scores `1.0` / `0.0` on Confirm/Dispute).

---

## 1. Setup on a Fresh Clone

Requires [`uv`](https://docs.astral.sh/uv/) and `Python >= 3.12`:

```powershell
git clone <repo-url>
cd agentic-ai-grievance-demo

# Core install (Gemini fallback + Flask Web UI + Langfuse v5 + RAG)
uv sync

# Full local GPU Laya install (laya[serve], torch cu128 on Windows, fastapi < 0.135)
uv sync --extra laya
```

Place `department_directory.csv`, `grievance_category_master.csv`, and `mock_grievance_history.csv` in `../docs/mock_csvs/` (or `./docs/mock_csvs/` / `CSV_DIR`), then copy `.env.example` to `.env`:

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

### Step 2: Start Web Dashboard (`demo-zero-web`)
```powershell
uv run --no-sync demo-zero-web
# Open http://127.0.0.1:5050
# Note the printed OFFICER_API_TOKEN (or pin it in .env) to unlock Tab 3: Queue & Audit
```

### CLI Commands (`demo-zero`)
```powershell
uv run --no-sync demo-zero --check
uv run --no-sync demo-zero
uv run --no-sync demo-zero --direct "Near Narukami School in Nanded an exposed electric wire is sparking dangerously!"
uv run --no-sync demo-zero --backend gemini --direct "Water pipeline leaking near Ardhapur Town"
uv run --no-sync demo-zero --bench --no-intake
uv run --no-sync demo-zero --reseed --check
```

---

## 3. REST API Summary

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /api/meta`, `/api/categories`, `/api/departments` | Public | Seed counts, backend status, bottlenecks, CSV master tables |
| `POST /api/intake`, `/api/intake/draft` | Public | Text or voice-note normalization (`audio` multipart) |
| `POST /api/grievances` | Public | Creates ticket; returns `{grievance_id, access_token, langfuse_trace_url}` |
| `GET /api/grievances/<id>` | `X-Ticket-Token` or `X-Officer-Token` | Track ticket status, notifications, audit log, trace URL |
| `POST /api/grievances/<id>/confirm`, `/dispute` | `X-Ticket-Token` | Citizen confirm (`Closed`, score `1.0`) or dispute (`HUMAN_REVIEW`, score `0.0`) |
| `GET /api/queue`, `/api/grievances`, `/api/grievances/history` | `X-Officer-Token` | Filterable officer queue & seeded historical search |
| `PATCH /api/grievances/<id>/assign`, `/status` | `X-Officer-Token` | Reassign or resolve (`APPROVED` groups fan out citizen notifications) |
| `PATCH /api/groups/<group_id>` | `X-Officer-Token` | `APPROVE` or `SPLIT` provisional duplicate group |
| `POST /api/work-orders`, `GET /api/audits`, `/api/audit-logs` | `X-Officer-Token` | Work-order dispatch webhook & dual-actor audit log |

---

## 4. Verification & Measured Results

```powershell
# Unit & integration suite (7 tests)
.venv\Scripts\python.exe -m pytest -v

# SLA audit + 36-case multilingual hold-out + live Langfuse PII-leak audit
.venv\Scripts\python.exe tests\eval_calibration.py --live-langfuse
```

Latest verified metrics (2026-12-19):
- **`pytest -v`:** `7 passed in 3.24s`
- **System One (`laya-serve`, CUDA `multilingual`):** `184.1 ms` avg across 36 eval cases (`223.4–248.3 ms` warm direct)
- **Intake (`gemini-3.1-flash-lite`, compact JSON, `thinking_budget=0`):** `1313–1471 ms` warm (`40–49` output tokens); `3.8–5.4s` cold first call
- **Sensitive Recall (36-case EN/MR/HI/mixed hold-out):** `100.0%` (`14/14`), `0` auto-dispatched sensitive leaks
- **Raw Multilingual Top-1 (without Intake LLM):** `44.4%` (`en: 9/12`, `mixed: 5/12`, `hi: 2/6`, `mr: 0/6`) — validating System 2 Intake normalization for non-English inputs
- **PII Leak Audit (local + live Langfuse v5 exported spans):** `0` local leaks, `0` Langfuse leaks
