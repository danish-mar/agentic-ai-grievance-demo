# `demo_zero` — Terminal System-One Grievance Pipeline & Latency Demo

Minimal terminal prototype for **HackFusion 4.0** demonstrating an end-to-end grievance triage pipeline:

1. **SQLite Seeding (`src/demo_zero/db.py`):** Loads `categories` (30), `departments` (20), and `mock_grievance_history` (800) dynamically from the three CSV datasets (`../docs/mock_csvs/`, `./docs/mock_csvs/`, `../`, `./`, or `CSV_DIR`).
2. **Multilingual Intake (`src/demo_zero/intake.py`):** Uses an OpenAI-compatible LLM (**xKiro**, e.g. `qwen/qwen3.8-omni-flash:free`) to normalize Marathi, Hindi, Minglish/Hinglish, or English complaints into structured English + broad location (`taluka`, `locality`), followed by an interactive Citizen Confirmation Card (`[y/e/n]`).
3. **Zero-Output-Token System-One Classification (`src/demo_zero/decision.py`):** Evaluates 6 structured questions in a single pass across all 30 CSV categories (`category`, `urgency`, `sentiment`, `affected_scope`, `missing_critical_info`, `contains_pii`) using either:
   - **Laya (`DECISION_BACKEND=laya`, default):** Local in-process `laya.Router` or self-hosted `laya-serve` HTTP socket (`POST /v1/systemone`), using `x_jev_confidence` / `laya.jev_confidence()` so thresholds transfer directly from Jev, or
   - **Google `gemini-decision-1` (`DECISION_BACKEND=gemini`):** `v1beta` Decisions API fallback (`--backend gemini`).
4. **Deterministic Context, SLA & Policy Gate (`src/demo_zero/db.py`, `src/demo_zero/policy.py`):**
   - **Bucket-A RAG Precedents:** Unfiltered token Jaccard similarity across all resolved history rows (with `category_id` used only as a tie-breaker so cross-category sensitive precedents are never masked by flat boosts).
   - **Bucket-B Duplicate Grouping:** Matches active `LIVE_DEMO` tickets in the same category and area into `incident_groups` (`SUGGESTED`) while preserving every citizen's unique `GRV-xxxxx` ID.
   - **Tiered SLA Breach Risk & Holistic Priority:** Hierarchical `CATEGORY` (`n >= 15`) -> `DEPARTMENT` (`n >= 10`) historical P75 & breach-rate lookup + locality recurrence checks.
   - **Python Policy Gate & PII Scrubbing:** Enforces `sensitive`, `identity_hiding`, `auto_resolution_allowed`, `CONFIDENCE_THRESHOLD` (`0.80`), `TOP2_SENSITIVE_FLOOR` (`0.15`), `RAG_SENSITIVE_GUARD`, and `MISSING_INFO`, writing atomic `grievances`, `work_orders`, `notifications`, and `AI_SYSTEM` `audit_logs` rows to `demo_zero.db`.

---

## 1. Dependencies & Runtime Notes

Managed with [`uv`](https://docs.astral.sh/uv/) (`Python >= 3.12`, see `pyproject.toml` and `uv.lock`):

| Package | Purpose |
|---|---|
| `laya[serve]>=0.5.12` | Local / self-hosted System-One classifier (`laya.Router` + `laya-serve` HTTP server) |
| `torch>=2.6.0` | PyTorch runtime (`win32` resolves to `pytorch-cu128` CUDA 12.8 index in `pyproject.toml`; Linux/macOS use standard PyPI) |
| `fastapi>=0.115,<0.135` | Pinned below `0.135` (`0.134.0`) to avoid an `opentelemetry-api` `500` error on `laya-serve`'s `/health` route |
| `google-genai>=3.7.0` | Google `gemini-decision-1` (`v1beta` Decisions API) backend |
| `openai>=3.63.0` | OpenAI-compatible client for xKiro multilingual intake normalization |
| `python-dotenv>=1.2.4` | Loads `.env` configuration |
| `rich>=15.0.0` | Terminal panels, confirmation cards, and latency tables |

---

## 2. Setup on a Fresh Clone

### A. Install dependencies
```powershell
git clone <repo-url>
cd agentic-ai-grievance-demo
uv sync
```

*(Note: On Windows, `pyproject.toml` resolves `torch` from the `pytorch-cu128` CUDA 12.8 index so NVIDIA GPUs are accelerated automatically. First-time Laya inference downloads model weights from Hugging Face: `laya-multilingual` is ~647 MB and `laya` English is ~808 MB. If Hugging Face returns `401` due to an old expired local token, run `uv run hf auth logout` or `uv run hf auth login`.)*

### B. Place the 3 Mock CSV Files
Place `department_directory.csv`, `grievance_category_master.csv`, and `mock_grievance_history.csv` in any of these auto-detected paths (or set `CSV_DIR` in `.env`):
- `../docs/mock_csvs/` (default layout)
- `./docs/mock_csvs/`
- `../` or `./`

### C. Configure `.env`
Copy `.env.example` to `.env` inside `agentic-ai-grievance-demo/.env` and fill in your key(s):

```powershell
cp .env.example .env
```

Key variables:
```env
# Required for multilingual xKiro intake (skip with --direct or --no-intake)
XKIRO_API_KEY=sk-xt-...
XKIRO_BASE_URL=https://api.xkiro.com/v1
XKIRO_MODEL=qwen/qwen3.8-omni-flash:free

# System One backend: "laya" (default) or "gemini"
DECISION_BACKEND=laya
# Recommended for 4 GB GPUs: keeps a single 322M multilingual checkpoint in VRAM (~2.2 GB total)
LAYA_MODEL=multilingual
LAYA_PRELOAD=false
# Set when running laya-serve as a persistent background socket (leave blank for in-process Router)
LAYA_SERVE_URL=http://127.0.0.1:8000

# Required only when DECISION_BACKEND=gemini (or --backend gemini)
GEMINI_API_KEY=AIza...
```

---

## 3. Running with Background GPU Socket (`laya-serve`)

Running `laya-serve` in a persistent background terminal eliminates the ~8s per-process model load from disk. On an **RTX 2050 (4 GB VRAM)**, loading `multilingual` (`322M` `mmBERT-base`) alone avoids VRAM spilling and keeps warm System-One inference at **~164–330 ms**:

```powershell
# Terminal 1: Start persistent Laya GPU socket server
$env:LAYA_HOST="127.0.0.1"
$env:LAYA_PORT="8000"
$env:LAYA_DEVICE="cuda"
$env:LAYA_PRELOAD="1"
$env:LAYA_MODELS="multilingual"
$env:LAYA_MAX_LOADED="1"
uv run laya-serve
```

*(If `LAYA_SERVE_URL` is set in `.env` and `laya-serve` is not running, `demo-zero` automatically probes `/health` bypassing local system proxies and falls back cleanly to in-process `laya.Router`.)*

---

## 4. CLI Usage

```powershell
# Offline check: verify CSV -> SQLite loading & SLA breach table (no API keys needed)
uv run demo-zero --check

# Interactive terminal demo (xKiro intake + System One + confirmation card)
uv run demo-zero

# Skip xKiro intake on a single complaint
uv run demo-zero --direct "Near Narukami School in Nanded an exposed electric wire is sparking dangerously!"

# Preload Laya in-process (when not using laya-serve)
uv run demo-zero --preload

# Override System One backend per run ("laya" or "gemini")
uv run demo-zero --backend gemini --direct "Water pipeline leaking near Ardhapur Town"

# 4-scenario latency benchmark (with or without xKiro intake)
uv run demo-zero --bench
uv run demo-zero --bench --no-intake

# Force reload SQLite from the CSVs
uv run demo-zero --reseed --check
```

### Interactive Commands (`Complaint>`)
- `/bench` — run the 4-scenario benchmark
- `/direct <text>` — bypass xKiro intake and run System One directly
- `/queue` — show the top open `HUMAN_REVIEW` queue
- `/sla` — show historically breaching categories
- `/audit` — show recent `AI_SYSTEM` audit log rows
- `/reseed` — reset and re-seed SQLite from CSVs
- `/quit` — exit
