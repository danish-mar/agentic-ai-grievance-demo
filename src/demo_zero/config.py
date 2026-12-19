from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEMO_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = DEMO_ROOT.parent
DEFAULT_CSV_DIR = REPO_ROOT / "docs" / "mock_csvs"
DEFAULT_DB_PATH = DEMO_ROOT / "demo_zero.db"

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
    confidence_threshold: float
    top2_sensitive_floor: float
    rag_sim_floor: float
    grounding_floor: float
    pii_prob_floor: float
    missing_info_threshold: float
    sla_open_load_floor: float
    csv_dir: Path
    db_path: Path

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
            embedding_model=os.getenv("EMBEDDING_MODEL", "gemini-embedding-001").strip(),
            voice_stt_model=os.getenv("VOICE_STT_MODEL", "gemini-3.1-flash-lite").strip(),
            officer_api_token=os.getenv("OFFICER_API_TOKEN", "").strip(),
            confidence_threshold=float(os.getenv("CONFIDENCE_THRESHOLD", "0.80")),
            top2_sensitive_floor=float(os.getenv("TOP2_SENSITIVE_FLOOR", "0.15")),
            rag_sim_floor=float(os.getenv("RAG_SIM_FLOOR", "0.72")),
            grounding_floor=float(os.getenv("GROUNDING_FLOOR", "0.55")),
            pii_prob_floor=float(os.getenv("PII_PROB_FLOOR", "0.55")),
            missing_info_threshold=float(os.getenv("MISSING_INFO_THRESHOLD", "0.55")),
            sla_open_load_floor=float(os.getenv("SLA_OPEN_LOAD_FLOOR", "2.0")),
            csv_dir=resolve_csv_dir(explicit_csv),
            db_path=Path(os.getenv("DB_PATH", str(DEFAULT_DB_PATH))),
        )

    def missing_keys(self, require_xkiro: bool = True, require_gemini: bool | None = None) -> list[str]:
        if require_gemini is None:
            require_gemini = self.decision_backend == "gemini"
        missing: list[str] = []
        if require_xkiro and not self.xkiro_api_key:
            missing.append("XKIRO_API_KEY")
        if require_gemini and not self.gemini_api_key:
            missing.append("GEMINI_API_KEY")
        return missing
