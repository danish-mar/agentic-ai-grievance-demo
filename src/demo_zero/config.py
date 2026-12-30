from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEMO_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = DEMO_ROOT.parent
DEFAULT_CSV_DIR = REPO_ROOT / "docs" / "mock_csvs"
DEFAULT_DB_PATH = DEMO_ROOT / "demo_zero.db"
DEFAULT_EVIDENCE_DIR = DEMO_ROOT / "evidence_uploads"

load_dotenv(DEMO_ROOT / ".env")


REQUIRED_CSVS = (
    "department_directory.csv",
    "grievance_category_master.csv",
    "mock_grievance_history.csv",
)


def resolve_csv_dir(explicit_csv_dir: str | None) -> Path:
    if explicit_csv_dir:
        return Path(explicit_csv_dir)
    candidates = (
        DEFAULT_CSV_DIR,
        DEMO_ROOT / "docs" / "mock_csvs",
        REPO_ROOT,
        DEMO_ROOT,
    )
    for cand in candidates:
        if all((cand / name).is_file() for name in REQUIRED_CSVS):
            return cand
    return DEFAULT_CSV_DIR


def parse_officer_tokens(raw_tokens: str, fallback_token: str = "") -> dict[str, str]:
    """Parse OFFICER_TOKENS ('alice:tok1,bob:tok2') with fallback to single OFFICER_API_TOKEN."""
    out: dict[str, str] = {}
    if raw_tokens.strip():
        for entry in raw_tokens.split(","):
            part = entry.strip()
            if not part:
                continue
            if ":" in part:
                name, tok = part.split(":", 1)
                name = name.strip()
                tok = tok.strip()
                if name and tok:
                    out[name] = tok
            else:
                out["duty_officer"] = part
    if not out and fallback_token.strip():
        out["duty_officer"] = fallback_token.strip()
    return out


def parse_senior_officers(raw: str) -> tuple[str, ...]:
    """Parse SENIOR_OFFICERS comma-separated officer names (lowercased, deduplicated)."""
    out: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        name = part.strip().lower()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return tuple(out)


def _parse_bool_env(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = int(raw.strip())
    if val < 1:
        raise ValueError(f"{name} must be >= 1, got {val}")
    return val


@dataclass(frozen=True)
class Settings:
    xkiro_api_key: str
    xkiro_base_url: str
    xkiro_model: str
    gemini_api_key: str
    decision_backend: str
    laya_model: str | None
    laya_device: str | None
    laya_preload: bool
    laya_serve_url: str
    laya_api_key: str
    langfuse_public_key: str
    langfuse_secret_key: str
    langfuse_host: str
    embedding_model: str
    voice_stt_model: str
    officer_api_token: str
    officer_tokens: dict[str, str]
    confidence_threshold: float
    top2_sensitive_floor: float
    rag_sim_floor: float
    grounding_floor: float
    dup_sim_cutoff: float
    dup_cross_area_cutoff: float
    pii_prob_floor: float
    missing_info_threshold: float
    sla_open_load_floor: float
    csv_dir: Path
    db_path: Path
    protected_triage_conf_floor: float = 0.50
    database_url: str = ""
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    qdrant_collection: str = "axiom_grievances"
    sarvam_api_key: str = ""
    sarvam_stt_model: str = "saaras:v4"
    enable_dup_time_window: bool = True
    dup_window_days: int = 7
    langfuse_public_traces: bool = False
    enable_ext_01_live_policy: bool = False
    enable_ext_02_prompt_injection: bool = False
    enable_ext_03_dept_dependencies: bool = False
    enable_ext_04_field_verification: bool = False
    enable_ext_05_offline_resilience: bool = False
    enable_ext_06_recurring_hotspots: bool = False
    enable_ext_07_escalation_ladder: bool = False
    evidence_dir: Path = DEFAULT_EVIDENCE_DIR
    senior_officers: tuple[str, ...] = ()
    triage_limit_hours: int = 24

    @classmethod
    def from_env(cls) -> "Settings":
        explicit_backend = os.getenv("DECISION_BACKEND", "").strip().lower()
        serve_url = os.getenv("LAYA_SERVE_URL", "").strip().rstrip("/")
        if explicit_backend:
            backend = explicit_backend
        elif serve_url:
            backend = "laya"
        else:
            try:
                import laya  # noqa: F401

                backend = "laya"
            except ImportError:
                backend = "gemini"
        laya_model = os.getenv("LAYA_MODEL", "").strip() or None
        laya_device = os.getenv("LAYA_DEVICE", "").strip() or None
        laya_preload = os.getenv("LAYA_PRELOAD", "false").strip().lower() in {"1", "true", "yes"}
        explicit_csv = os.getenv("CSV_DIR", "").strip() or None
        langfuse_host = (
            os.getenv("LANGFUSE_HOST", "").strip()
            or os.getenv("LANGFUSE_BASE_URL", "").strip()
            or "https://cloud.langfuse.com"
        ).rstrip("/")
        return cls(
            xkiro_api_key=os.getenv("XKIRO_API_KEY", "").strip(),
            xkiro_base_url=os.getenv("XKIRO_BASE_URL", "https://api.xkiro.com/v1").strip().rstrip("/"),
            xkiro_model=os.getenv("XKIRO_MODEL", "openai/gpt-5.6-luna").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            decision_backend=backend,
            laya_model=laya_model,
            laya_device=laya_device,
            laya_preload=laya_preload,
            laya_serve_url=serve_url,
            laya_api_key=os.getenv("LAYA_API_KEY", "").strip(),
            langfuse_public_key=os.getenv("LANGFUSE_PUBLIC_KEY", "").strip(),
            langfuse_secret_key=os.getenv("LANGFUSE_SECRET_KEY", "").strip(),
            langfuse_host=langfuse_host,
            embedding_model=os.getenv("EMBEDDING_MODEL", "bge-small").strip(),
            voice_stt_model=os.getenv("VOICE_STT_MODEL", "gemini-3.1-flash-lite").strip(),
            sarvam_api_key=os.getenv("SARVAM_API_KEY", "").strip(),
            sarvam_stt_model=os.getenv("SARVAM_STT_MODEL", "saaras:v4").strip(),
            officer_api_token=os.getenv("OFFICER_API_TOKEN", "").strip(),
            officer_tokens=parse_officer_tokens(
                os.getenv("OFFICER_TOKENS", ""),
                os.getenv("OFFICER_API_TOKEN", ""),
            ),
            confidence_threshold=float(os.getenv("CONFIDENCE_THRESHOLD", "0.80")),
            protected_triage_conf_floor=float(os.getenv("PROTECTED_TRIAGE_CONF_FLOOR", "0.50")),
            top2_sensitive_floor=float(os.getenv("TOP2_SENSITIVE_FLOOR", "0.15")),
            rag_sim_floor=float(os.getenv("RAG_SIM_FLOOR", "0.80")),
            grounding_floor=float(os.getenv("GROUNDING_FLOOR", "0.75")),
            dup_sim_cutoff=float(os.getenv("DUP_SIM_CUTOFF", "0.80")),
            dup_cross_area_cutoff=float(os.getenv("DUP_CROSS_AREA_CUTOFF", "0.90")),
            pii_prob_floor=float(os.getenv("PII_PROB_FLOOR", "0.55")),
            missing_info_threshold=float(os.getenv("MISSING_INFO_THRESHOLD", "0.55")),
            sla_open_load_floor=float(os.getenv("SLA_OPEN_LOAD_FLOOR", "2.0")),
            csv_dir=resolve_csv_dir(explicit_csv),
            db_path=Path(os.getenv("DB_PATH", str(DEFAULT_DB_PATH))),
            database_url=os.getenv("DATABASE_URL", "").strip(),
            qdrant_url=os.getenv("QDRANT_URL", "").strip().rstrip("/"),
            qdrant_api_key=os.getenv("QDRANT_API_KEY", "").strip(),
            qdrant_collection=os.getenv("QDRANT_COLLECTION", "axiom_grievances").strip() or "axiom_grievances",
            enable_dup_time_window=_parse_bool_env("ENABLE_DUP_TIME_WINDOW", True),
            dup_window_days=_parse_positive_int_env("DUP_WINDOW_DAYS", 7),
            langfuse_public_traces=_parse_bool_env("LANGFUSE_PUBLIC_TRACES", False),
            enable_ext_01_live_policy=_parse_bool_env("ENABLE_EXT_01_LIVE_POLICY", False),
            enable_ext_02_prompt_injection=_parse_bool_env("ENABLE_EXT_02_PROMPT_INJECTION", False),
            enable_ext_03_dept_dependencies=_parse_bool_env("ENABLE_EXT_03_DEPT_DEPENDENCIES", False),
            enable_ext_04_field_verification=_parse_bool_env("ENABLE_EXT_04_FIELD_VERIFICATION", False),
            enable_ext_05_offline_resilience=_parse_bool_env("ENABLE_EXT_05_OFFLINE_RESILIENCE", False),
            enable_ext_06_recurring_hotspots=_parse_bool_env("ENABLE_EXT_06_RECURRING_HOTSPOTS", False),
            enable_ext_07_escalation_ladder=_parse_bool_env("ENABLE_EXT_07_ESCALATION_LADDER", False),
            evidence_dir=Path(os.getenv("EVIDENCE_DIR", str(DEFAULT_EVIDENCE_DIR))),
            senior_officers=parse_senior_officers(os.getenv("SENIOR_OFFICERS", "")),
            triage_limit_hours=_parse_positive_int_env("TRIAGE_LIMIT_HOURS", 24),
        )

    def extension_flags(self) -> dict[str, bool]:
        """Return per-extension on/off flags keyed by E01..E07."""
        return {
            "E01": self.enable_ext_01_live_policy,
            "E02": self.enable_ext_02_prompt_injection,
            "E03": self.enable_ext_03_dept_dependencies,
            "E04": self.enable_ext_04_field_verification,
            "E05": self.enable_ext_05_offline_resilience,
            "E06": self.enable_ext_06_recurring_hotspots,
            "E07": self.enable_ext_07_escalation_ladder,
        }

    def missing_keys(self, require_xkiro: bool = True, require_gemini: bool | None = None) -> list[str]:
        if require_gemini is None:
            require_gemini = self.decision_backend == "gemini"
        missing: list[str] = []
        if require_xkiro and not self.xkiro_api_key:
            missing.append("XKIRO_API_KEY")
        if require_gemini and not self.gemini_api_key:
            missing.append("GEMINI_API_KEY")
        return missing
