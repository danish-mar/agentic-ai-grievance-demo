from __future__ import annotations

import hashlib
import math
import re
import struct
import threading
import time
from typing import Sequence

TOKEN_RE = re.compile(r"[a-z0-9]+")
LOCAL_DIM = 256

LOCAL_HF_ALIASES: dict[str, tuple[str, int]] = {
    "bge-small": ("BAAI/bge-small-en-v1.5", 384),
    "bge-small-en": ("BAAI/bge-small-en-v1.5", 384),
    "baai/bge-small-en-v1.5": ("BAAI/bge-small-en-v1.5", 384),
    "minilm": ("sentence-transformers/all-MiniLM-L6-v2", 384),
    "sentence-transformers/all-minilm-l6-v2": ("sentence-transformers/all-MiniLM-L6-v2", 384),
}


def pack_vector(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def l2_normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    return [v / norm for v in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    return max(0.0, min(0.999, sum(x * y for x, y in zip(a, b))))


def _local_ngram_embed(text: str, dim: int = LOCAL_DIM) -> list[float]:
    """Deterministic offline hashed word + char-trigram lexical vector fallback."""
    vec = [0.0] * dim
    low = text.lower().strip()
    if not low:
        return vec
    tokens = TOKEN_RE.findall(low)
    features: list[tuple[str, float]] = [(f"w:{t}", 1.5) for t in tokens if len(t) > 1]
    padded = f" {low} "
    for i in range(max(0, len(padded) - 2)):
        features.append((f"c:{padded[i:i+3]}", 0.5))
    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest[:4], "little")
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[h % dim] += sign * weight
    return l2_normalize(vec)


def resolve_local_hf_model(model: str) -> tuple[str, int] | None:
    low = model.strip().lower()
    if low in LOCAL_HF_ALIASES:
        return LOCAL_HF_ALIASES[low]
    if low.startswith(("baai/", "sentence-transformers/")):
        return (model.strip(), 384)
    return None


class EmbeddingProvider:
    """Produces normalized embeddings via local CUDA/CPU HF transformers (BGE/MiniLM), Gemini API, or offline n-gram fallback."""

    def __init__(self, gemini_api_key: str = "", model: str = "bge-small", dim: int = 768) -> None:
        self.gemini_api_key = gemini_api_key.strip()
        self.requested_model = model.strip() or "bge-small"
        self.local_model_name = f"local-ngram-{LOCAL_DIM}"
        self._client = None
        self._hf_lock = threading.Lock()
        self._hf_repo: str | None = None
        self._hf_tokenizer = None
        self._hf_model = None
        self._hf_device: str = "cpu"
        self._hf_failed = False
        self._cache: dict[str, list[float]] = {}
        self.last_error: str | None = None

        hf_spec = resolve_local_hf_model(self.requested_model)
        if self.requested_model.lower() == "local":
            self.dim = LOCAL_DIM
            self.model_name = self.local_model_name
            self._backend = "ngram"
        elif hf_spec is not None:
            self._hf_repo, self.dim = hf_spec
            self.model_name = f"bge:{self._hf_repo}:{self.dim}" if "bge" in self._hf_repo.lower() else f"hf:{self._hf_repo}:{self.dim}"
            self._backend = "hf"
        elif self.gemini_api_key:
            self.dim = dim
            try:
                from google import genai

                self._client = genai.Client(api_key=self.gemini_api_key, http_options={"timeout": 15_000})
                self.model_name = f"gemini:{self.requested_model}:{self.dim}"
                self._backend = "gemini"
            except Exception as exc:
                self._client = None
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.dim = LOCAL_DIM
                self.model_name = self.local_model_name
                self._backend = "ngram"
        else:
            self.dim = LOCAL_DIM
            self.model_name = self.local_model_name
            self._backend = "ngram"

    @property
    def is_remote(self) -> bool:
        """True when using genuine dense semantic vectors (local HF BGE/MiniLM or remote Gemini)."""
        return self._backend in {"hf", "gemini"} and self.model_name != self.local_model_name

    @property
    def is_semantic(self) -> bool:
        return self.is_remote

    @property
    def device(self) -> str:
        if self._backend == "hf":
            return self._hf_device
        return "api" if self._backend == "gemini" else "cpu"

    def _ensure_hf_loaded(self) -> bool:
        if self._hf_model is not None:
            return True
        if self._hf_failed or not self._hf_repo:
            return False
        with self._hf_lock:
            if self._hf_model is not None:
                return True
            if self._hf_failed:
                return False
            try:
                import torch
                from transformers import AutoModel, AutoTokenizer

                try:
                    tok = AutoTokenizer.from_pretrained(self._hf_repo, local_files_only=True)
                    mdl = AutoModel.from_pretrained(self._hf_repo, local_files_only=True)
                except Exception:
                    tok = AutoTokenizer.from_pretrained(self._hf_repo)
                    mdl = AutoModel.from_pretrained(self._hf_repo)
                dev = "cuda" if torch.cuda.is_available() else "cpu"
                try:
                    mdl = mdl.to(dev)
                except Exception:
                    dev = "cpu"
                    mdl = mdl.to("cpu")
                mdl.eval()
                self._hf_tokenizer = tok
                self._hf_model = mdl
                self._hf_device = dev
                self.dim = int(getattr(mdl.config, "hidden_size", self.dim))
                prefix = "bge" if "bge" in self._hf_repo.lower() else "hf"
                self.model_name = f"{prefix}:{self._hf_repo}:{self.dim}"
                self.last_error = None
                return True
            except Exception as exc:
                self._hf_failed = True
                self.last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                self.model_name = self.local_model_name
                self._backend = "ngram"
                return False

    def _embed_hf_batch(self, texts: list[str]) -> list[list[float]]:
        import torch

        assert self._hf_tokenizer is not None and self._hf_model is not None
        use_cls = "bge" in (self._hf_repo or "").lower()
        out: list[list[float]] = []
        batch_size = 64
        with torch.inference_mode():
            for start in range(0, len(texts), batch_size):
                chunk = [t if t.strip() else "empty" for t in texts[start : start + batch_size]]
                encoded = self._hf_tokenizer(
                    chunk,
                    padding=True,
                    truncation=True,
                    max_length=256,
                    return_tensors="pt",
                ).to(self._hf_device)
                model_out = self._hf_model(**encoded)
                hidden = model_out.last_hidden_state
                if use_cls:
                    pooled = hidden[:, 0]
                else:
                    mask = encoded["attention_mask"].unsqueeze(-1).expand(hidden.size()).float()
                    pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
                normed = torch.nn.functional.normalize(pooled, p=2, dim=1)
                for row in normed.detach().cpu().tolist():
                    out.append(row)
        return out

    def embed_batch_with_model(self, texts: list[str]) -> tuple[list[list[float]], str]:
        """Return vectors alongside the exact model tag that generated them (never mixes models)."""
        if not texts:
            return [], self.model_name

        if self._backend == "hf":
            if self._ensure_hf_loaded():
                try:
                    return self._embed_hf_batch(texts), self.model_name
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
            return [_local_ngram_embed(t) for t in texts], self.local_model_name

        if self._backend == "gemini" and self._client is not None:
            from google.genai import types

            out: list[list[float]] = []
            try:
                for start in range(0, len(texts), 80):
                    chunk = [t if t.strip() else "empty" for t in texts[start : start + 80]]
                    last_exc: Exception | None = None
                    for attempt in range(2):
                        try:
                            resp = self._client.models.embed_content(
                                model=self.requested_model,
                                contents=chunk,
                                config=types.EmbedContentConfig(output_dimensionality=self.dim),
                            )
                            for emb in resp.embeddings:
                                out.append(l2_normalize(list(emb.values)))
                            last_exc = None
                            break
                        except Exception as exc:
                            last_exc = exc
                            msg = str(exc)
                            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                                break
                            if attempt == 0:
                                time.sleep(0.5)
                    if last_exc is not None:
                        raise last_exc
                if len(out) == len(texts):
                    self.last_error = None
                    self.model_name = f"gemini:{self.requested_model}:{self.dim}"
                    return out, self.model_name
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                    self.last_error = "Gemini embedding Free Tier quota (100 req/min) exceeded; using local-ngram-256 fallback."
                else:
                    self.last_error = f"{type(exc).__name__}: {msg[:180]}"

        return [_local_ngram_embed(t) for t in texts], self.local_model_name

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        vecs, _ = self.embed_batch_with_model(texts)
        return vecs

    def embed_one_with_model(self, text: str) -> tuple[list[float], str]:
        target = self.model_name
        cached = self._cache.get(f"{target}:{text}")
        if cached is not None:
            return cached, target

        vecs, used_model = self.embed_batch_with_model([text])
        vec = vecs[0]
        if len(self._cache) >= 512:
            self._cache.clear()
        self._cache[f"{used_model}:{text}"] = vec
        return vec, used_model

    def embed_one(self, text: str) -> list[float]:
        vec, _ = self.embed_one_with_model(text)
        return vec
