# `demo_zero` — Terminal JEV Pipeline & Latency Demo

Minimal terminal prototype for HackFusion 4.0:
1. Seeds **SQLite** from `../docs/mock_csvs/` (`categories`, `departments`, `mock_grievance_history`).
2. Runs **xKiro** (OpenAI-compatible LLM) to normalize messy Marathi / Hindi / Minglish / English complaints into structured intake + broad location.
3. Pipes the complaint to **Google `gemini-decision-1`** (`v1beta` Decisions API) in a single 0-output-token pass across all 30 CSV categories + urgency + sentiment + scope + completeness + PII flags.
4. Runs **RAG precedent lookup**, **duplicate grouping**, **tiered SLA risk**, and the **score-floored Python Policy Gate**, logging everything to SQLite with per-stage millisecond latency.

## 1. Setup API Keys (`.env`)

Open `demo_zero/.env` and fill in your two keys:

```env
XKIRO_API_KEY=sk-xt-...
XKIRO_BASE_URL=https://api.xkiro.com/v1
XKIRO_MODEL=openai/gpt-5.6-luna

GEMINI_API_KEY=AIza...
```

## 2. Run

```bash
cd demo_zero

# Offline check: verify CSV -> SQLite loading & SLA breach table (no API keys needed)
uv run demo-zero --check

# Interactive terminal demo
uv run demo-zero

# 4-scenario latency benchmark (xKiro + Gemini Decision 1)
uv run demo-zero --bench

# Pure Gemini Decision 1 latency benchmark (skips xKiro intake)
uv run demo-zero --bench --no-intake
```
