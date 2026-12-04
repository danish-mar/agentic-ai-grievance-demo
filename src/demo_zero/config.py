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


@dataclass(frozen=True)
class Settings:
    xkiro_api_key: str
    xkiro_base_url: str
    xkiro_model: str
    gemini_api_key: str
    confidence_threshold: float
    top2_sensitive_floor: float
    csv_dir: Path
    db_path: Path

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            xkiro_api_key=os.getenv("XKIRO_API_KEY", "").strip(),
            xkiro_base_url=os.getenv("XKIRO_BASE_URL", "https://api.xkiro.com/v1").strip().rstrip("/"),
            xkiro_model=os.getenv("XKIRO_MODEL", "openai/gpt-5.6-luna").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            confidence_threshold=float(os.getenv("CONFIDENCE_THRESHOLD", "0.80")),
            top2_sensitive_floor=float(os.getenv("TOP2_SENSITIVE_FLOOR", "0.15")),
            csv_dir=Path(os.getenv("CSV_DIR", str(DEFAULT_CSV_DIR))),
            db_path=Path(os.getenv("DB_PATH", str(DEFAULT_DB_PATH))),
        )

    def missing_keys(self, require_xkiro: bool = True, require_gemini: bool = True) -> list[str]:
        missing: list[str] = []
        if require_xkiro and not self.xkiro_api_key:
            missing.append("XKIRO_API_KEY")
        if require_gemini and not self.gemini_api_key:
            missing.append("GEMINI_API_KEY")
        return missing
