from __future__ import annotations

import hashlib
import math
import re
import struct
import time
from typing import Sequence

TOKEN_RE = re.compile(r"[a-z0-9]+")
LOCAL_DIM = 256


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
    """Deterministic offline hashed word + char-trigram dense vector fallback."""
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


class EmbeddingProvider:
    """Produces dense normalized embeddings via Gemini Embedding API with bounded retry and offline fallback."""

    def __init__(self, gemini_api_key: str = "", model: str = "gemini-embedding-001", dim: int = 768) -> None:
        self.gemini_api_key = gemini_api_key.strip()
        self.requested_model = model
        self.dim = dim
        self._client = None
        self._cache: dict[str, list[float]] = {}
        self.last_error: str | None = None
        self.local_model_name = f"local-ngram-{LOCAL_DIM}"
        if self.gemini_api_key and model.lower() != "local":
            try:
                from google import genai

                self._client = genai.Client(api_key=self.gemini_api_key)
                self.model_name = f"gemini:{model}:{dim}"
            except Exception as exc:
                self._client = None
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.model_name = self.local_model_name
        else:
            self.model_name = self.local_model_name

    @property
    def is_remote(self) -> bool:
        return self._client is not None and self.model_name != self.local_model_name

    def embed_batch_with_model(self, texts: list[str]) -> tuple[list[list[float]], str]:
        """Return vectors alongside the exact model tag that generated them (never mixes models)."""
        if not texts:
            return [], self.model_name
        if self._client is not None:
            from google.genai import types

            out: list[list[float]] = []
            try:
                for start in range(0, len(texts), 100):
                    chunk = [t if t.strip() else "empty" for t in texts[start : start + 100]]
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
        if self._client is not None:
            target = f"gemini:{self.requested_model}:{self.dim}"
            cached = self._cache.get(f"{target}:{text}")
            if cached is not None:
                return cached, target
        else:
            cached = self._cache.get(f"{self.local_model_name}:{text}")
            if cached is not None:
                return cached, self.local_model_name

        vecs, used_model = self.embed_batch_with_model([text])
        vec = vecs[0]
        if len(self._cache) >= 256:
            self._cache.clear()
        self._cache[f"{used_model}:{text}"] = vec
        return vec, used_model

    def embed_one(self, text: str) -> list[float]:
        vec, _ = self.embed_one_with_model(text)
        return vec
