from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

_NAMESPACE = uuid.UUID("7f3d9a1c-5b2e-4e8a-9c41-0d8e6f2b3a44")
_SAFE_NAME_RE = re.compile(r"[^a-z0-9]+")


def collection_name_for(base_name: str, model: str, dim: int) -> str:
    """Build a collision-free Qdrant collection name scoped to model and dimension."""
    base = _SAFE_NAME_RE.sub("_", (base_name or "axiom_grievances").lower()).strip("_") or "axiom_grievances"
    slug = _SAFE_NAME_RE.sub("_", model.lower()).strip("_") or "default"
    return f"{base}_{slug}_{int(dim)}"


def point_id_for(grievance_id: str, model: str) -> str:
    """Deterministic UUIDv5 point ID scoped by (model, grievance_id) for idempotent upserts."""
    return str(uuid.uuid5(_NAMESPACE, f"{model}:{grievance_id}"))


class QdrantVectorStore:
    """Minimal stdlib HTTP client for Qdrant with strict model-scoped filtering."""

    def __init__(
        self,
        url: str,
        *,
        collection_prefix: str = "axiom_grievances",
        api_key: str = "",
        timeout: float = 5.0,
    ) -> None:
        self.url = url.strip().rstrip("/")
        self.collection_prefix = (collection_prefix or "axiom_grievances").strip()
        self.api_key = api_key.strip()
        self.timeout = float(timeout)
        self._ensured: set[str] = set()
        host = (urllib.parse.urlparse(self.url).hostname or "").lower()
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if host in {"127.0.0.1", "localhost", "::1"}
            else urllib.request.build_opener()
        )

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["api-key"] = self.api_key
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.url}{path}", data=data, headers=headers, method=method)
        with self._opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def health(self) -> bool:
        try:
            req = urllib.request.Request(f"{self.url}/healthz", method="GET")
            if self.api_key:
                req.add_header("api-key", self.api_key)
            with self._opener.open(req, timeout=min(self.timeout, 3.0)) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    def ensure_collection(self, model: str, dim: int) -> str:
        name = collection_name_for(self.collection_prefix, model, dim)
        if name in self._ensured:
            return name
        try:
            self._request("GET", f"/collections/{name}")
            self._ensured.add(name)
            return name
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
        self._request(
            "PUT",
            f"/collections/{name}",
            {
                "vectors": {
                    "size": int(dim),
                    "distance": "Cosine",
                }
            },
        )
        # Payload indexes make model/category/safety filtering fast as collections grow.
        for field, schema in (
            ("model", "keyword"),
            ("grievance_id", "keyword"),
            ("category_id", "keyword"),
            ("sensitive", "bool"),
            ("identity_hiding", "bool"),
        ):
            try:
                self._request(
                    "PUT",
                    f"/collections/{name}/index",
                    {"field_name": field, "field_schema": schema},
                )
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
                pass
        self._ensured.add(name)
        return name

    def upsert_points(
        self,
        *,
        model: str,
        items: list[tuple[str, list[float], dict[str, Any]]],
    ) -> int:
        """Upsert (grievance_id, vector, payload) entries strictly tagged with active model."""
        if not items:
            return 0
        dim = len(items[0][1])
        name = self.ensure_collection(model, dim)
        points = []
        for grievance_id, vec, payload in items:
            meta = dict(payload)
            meta["grievance_id"] = str(grievance_id)
            meta["model"] = str(model)
            points.append(
                {
                    "id": point_id_for(grievance_id, model),
                    "vector": [float(x) for x in vec],
                    "payload": meta,
                }
            )
        # Chunk upserts so large backfills stay well below default request body caps.
        for start in range(0, len(points), 100):
            self._request("PUT", f"/collections/{name}/points?wait=true", {"points": points[start : start + 100]})
        return len(points)

    def search(
        self,
        *,
        query_vec: list[float],
        model: str,
        top_k: int = 10,
        category_id: str | None = None,
        grievance_ids: list[str] | None = None,
        sensitive_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Cosine search strictly filtered by active model (and optional category / safety / ID allowlist)."""
        if not query_vec:
            return []
        name = self.ensure_collection(model, len(query_vec))
        must: list[dict[str, Any]] = [{"key": "model", "match": {"value": str(model)}}]
        if category_id:
            must.append({"key": "category_id", "match": {"value": str(category_id)}})
        if sensitive_only:
            must.append(
                {
                    "should": [
                        {"key": "sensitive", "match": {"value": True}},
                        {"key": "identity_hiding", "match": {"value": True}},
                    ]
                }
            )
        if grievance_ids is not None:
            if not grievance_ids:
                return []
            must.append({"key": "grievance_id", "match": {"any": [str(g) for g in grievance_ids]}})
        resp = self._request(
            "POST",
            f"/collections/{name}/points/search",
            {
                "vector": [float(x) for x in query_vec],
                "limit": max(1, int(top_k)),
                "with_payload": True,
                "filter": {"must": must},
            },
        )
        out: list[dict[str, Any]] = []
        for hit in resp.get("result") or []:
            payload = hit.get("payload") or {}
            gid = payload.get("grievance_id")
            if not gid:
                continue
            # Defensive isolation: never accept a hit tagged with a different embedding model.
            if str(payload.get("model") or "") != str(model):
                continue
            score = max(0.0, min(0.999, float(hit.get("score", 0.0))))
            out.append({"grievance_id": str(gid), "score": score, "payload": payload})
        return out

    def delete_collection(self, model: str, dim: int) -> None:
        name = collection_name_for(self.collection_prefix, model, dim)
        self._ensured.discard(name)
        try:
            self._request("DELETE", f"/collections/{name}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise

    def clear_collections(self) -> list[str]:
        """Delete all Qdrant collections matching this store's collection_prefix."""
        prefix = _SAFE_NAME_RE.sub("_", (self.collection_prefix or "axiom_grievances").lower()).strip("_") or "axiom_grievances"
        deleted: list[str] = []
        resp = self._request("GET", "/collections")
        collections = ((resp.get("result") or {}).get("collections") or [])
        for entry in collections:
            name = str(entry.get("name") or "")
            if not name or not (name == prefix or name.startswith(f"{prefix}_")):
                continue
            try:
                self._request("DELETE", f"/collections/{name}")
                self._ensured.discard(name)
                deleted.append(name)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
        return deleted
