from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.web import create_app

_I18N_DIR = Path(__file__).resolve().parents[1] / "src" / "demo_zero" / "static" / "i18n"
_LANGS = ("en", "mr", "hi")
_VAR_RE = re.compile(r"\{(\w+)\}")


def _load_pack(lang: str) -> dict[str, str]:
    path = _I18N_DIR / f"{lang}.json"
    assert path.is_file(), f"Missing translation pack: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and data, f"{lang}.json must be a non-empty JSON object"
    return data


def test_i18n_packs_have_exact_key_parity_and_no_empty_strings() -> None:
    packs = {lang: _load_pack(lang) for lang in _LANGS}
    en_keys = set(packs["en"].keys())
    for lang in _LANGS:
        keys = set(packs[lang].keys())
        missing = sorted(en_keys - keys)
        extra = sorted(keys - en_keys)
        assert not missing, f"{lang}.json missing keys: {missing}"
        assert not extra, f"{lang}.json has extra keys: {extra}"
        for k, v in packs[lang].items():
            assert isinstance(v, str) and v.strip(), f"{lang}.json has empty value for key '{k}'"


def test_i18n_placeholder_tokens_match_across_languages() -> None:
    packs = {lang: _load_pack(lang) for lang in _LANGS}
    for key, en_val in packs["en"].items():
        expected = sorted(_VAR_RE.findall(en_val))
        for lang in ("mr", "hi"):
            actual = sorted(_VAR_RE.findall(packs[lang][key]))
            assert actual == expected, f"Placeholder mismatch for '{key}' in {lang}.json: {actual} != {expected}"


def test_i18n_static_assets_are_served(tmp_path: Path) -> None:
    csv_dir = Path(__file__).resolve().parent / "data" / "municipal_csvs"
    if not all((csv_dir / n).is_file() for n in REQUIRED_CSVS):
        pytest.fail(f"Required municipal CSV pack missing at {csv_dir}")

    settings = Settings(
        xkiro_api_key="",
        xkiro_base_url="",
        xkiro_model="",
        gemini_api_key="",
        decision_backend="laya",
        laya_model=None,
        laya_device="cpu",
        laya_preload=False,
        laya_serve_url="",
        laya_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_host="",
        embedding_model="local",
        voice_stt_model="",
        officer_api_token="test-tok",
        officer_tokens={"priya": "test-tok"},
        confidence_threshold=0.80,
        top2_sensitive_floor=0.15,
        rag_sim_floor=0.35,
        grounding_floor=0.35,
        dup_sim_cutoff=0.85,
        dup_cross_area_cutoff=0.92,
        pii_prob_floor=0.60,
        missing_info_threshold=0.70,
        sla_open_load_floor=0.35,
        csv_dir=csv_dir,
        db_path=tmp_path / "i18n.db",
        database_url="",
        qdrant_url="",
    )
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    seed_db.close()

    class _StubEngine:
        MODEL_NAME = "stub-i18n"

        def evaluate(self, _text: str):
            raise AssertionError("Not used in i18n tests")

    client = create_app(settings=settings, decision_engine_override=_StubEngine()).test_client()
    assert client.get("/static/js/i18n.js").status_code == 200
    for lang in _LANGS:
        r = client.get(f"/static/i18n/{lang}.json")
        assert r.status_code == 200, f"{lang}.json returned {r.status_code}"
        assert isinstance(r.get_json(), dict)
