from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any

from ..contracts import ExtensionRegistry, HookResult
from ..migrations import ExtensionMigration, register_migration, run_extension_migrations


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a different request payload."""


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def canonical_payload_hash(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 hash of a JSON-serializable submission payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return _sha256_hex(canonical)


def _apply_governance_002_e05(conn: Any, is_postgres: bool) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS grievance_drafts (
            draft_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE,
            payload_json TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'DRAFT',
            grievance_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            idempotency_key TEXT PRIMARY KEY,
            request_hash TEXT NOT NULL,
            grievance_id TEXT NOT NULL,
            access_token_hash TEXT,
            recovery_nonce_hash TEXT,
            response_summary_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def register_e05_migrations() -> None:
    register_migration(
        ExtensionMigration(
            migration_id="governance_002_e05_drafts_idempotency",
            module="governance",
            apply=_apply_governance_002_e05,
        )
    )


class DraftIdempotencyService:
    """E05 offline draft storage, transactional idempotency keys & lost-reply recovery.

    Security invariant: NEVER stores plaintext citizen ``access_token`` values in
    ``idempotency_keys`` or ``grievance_drafts``.
    """

    def __init__(self, db: Any) -> None:
        self.db = db
        register_e05_migrations()
        run_extension_migrations(self.db.conn, is_postgres=(self.db.backend == "postgres"))

    def save_draft(
        self,
        draft_id: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        did = draft_id.strip()
        if not did:
            raise ValueError("draft_id is required.")
        idem_key = (idempotency_key or did).strip()
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        payload_hash = canonical_payload_hash(payload)
        now_iso = self.db.clock.now().isoformat(timespec="seconds")
        try:
            self.db.conn.execute(
                """
                INSERT INTO grievance_drafts (
                    draft_id, idempotency_key, payload_json, payload_hash, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'DRAFT', ?, ?)
                ON CONFLICT (draft_id) DO UPDATE SET
                    idempotency_key = EXCLUDED.idempotency_key,
                    payload_json = EXCLUDED.payload_json,
                    payload_hash = EXCLUDED.payload_hash,
                    updated_at = EXCLUDED.updated_at
                """,
                (did, idem_key, payload_json, payload_hash, now_iso, now_iso),
            )
            self.db.conn.commit()
        except Exception:
            self.db.conn.rollback()
            raise
        return self.get_draft(did) or {}

    def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        row = self.db.conn.execute(
            "SELECT draft_id, idempotency_key, payload_json, payload_hash, status, grievance_id, created_at, updated_at "
            "FROM grievance_drafts WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "draft_id": str(row[0]),
            "idempotency_key": str(row[1] or ""),
            "payload": json.loads(str(row[2])),
            "payload_hash": str(row[3]),
            "status": str(row[4]),
            "grievance_id": str(row[5]) if row[5] is not None else None,
            "created_at": str(row[6]),
            "updated_at": str(row[7]),
        }

    def check_or_replay(self, idempotency_key: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Return replay summary for identical retry, raise on payload mismatch, or None if new."""
        key = idempotency_key.strip()
        if not key:
            return None
        req_hash = canonical_payload_hash(payload)
        row = self.db.conn.execute(
            "SELECT request_hash, grievance_id, response_summary_json "
            "FROM idempotency_keys WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        stored_hash = str(row[0])
        if not hmac.compare_digest(stored_hash, req_hash):
            raise IdempotencyConflictError(
                f"Idempotency key '{key}' was already used with a different request payload."
            )
        summary = json.loads(str(row[2]))
        return {
            **summary,
            "grievance_id": str(row[1]),
            "idempotency_key": key,
            "replayed": True,
        }

    def on_ticket_save(self, grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
        """Transactional hook: persist idempotency key inside the ticket save transaction.

        Never calls commit(), rollback(), acquires locks, or makes network calls.
        """
        key = str(ticket.get("idempotency_key") or "").strip()
        if not key:
            return HookResult(ok=True, handled=False)
        target_conn = conn if conn is not None else self.db.conn
        req_payload = ticket.get("idempotency_payload")
        if isinstance(req_payload, dict):
            req_hash = canonical_payload_hash(req_payload)
        else:
            req_hash = str(ticket.get("request_hash") or canonical_payload_hash({"grievance_id": grievance_id}))

        existing = target_conn.execute(
            "SELECT request_hash, grievance_id FROM idempotency_keys WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if existing:
            if not hmac.compare_digest(str(existing[0]), req_hash):
                raise IdempotencyConflictError(
                    f"Idempotency key '{key}' was already used with a different request payload."
                )
            return HookResult(ok=True, handled=True, actions=("IDEMPOTENCY_REPLAY",))

        # Never persist plaintext tokens — only SHA-256 hashes.
        access_token_hash = ticket.get("access_token_hash")
        recovery_nonce = str(ticket.get("recovery_nonce") or "").strip()
        recovery_nonce_hash = _sha256_hex(recovery_nonce) if recovery_nonce else None
        now_iso = str(ticket.get("submitted_at") or self.db.clock.now().isoformat(timespec="seconds"))
        summary = {
            "grievance_id": grievance_id,
            "status": ticket.get("status"),
            "review_queue": ticket.get("review_queue"),
            "department_id": ticket.get("department_id"),
            "due_date": ticket.get("due_date"),
        }
        target_conn.execute(
            """
            INSERT INTO idempotency_keys (
                idempotency_key, request_hash, grievance_id, access_token_hash,
                recovery_nonce_hash, response_summary_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key,
                req_hash,
                grievance_id,
                str(access_token_hash) if access_token_hash else None,
                recovery_nonce_hash,
                json.dumps(summary),
                now_iso,
            ),
        )
        target_conn.execute(
            """
            UPDATE grievance_drafts
            SET status = 'SUBMITTED', grievance_id = ?, updated_at = ?
            WHERE idempotency_key = ?
            """,
            (grievance_id, now_iso, key),
        )
        return HookResult(ok=True, handled=True, actions=("IDEMPOTENCY_RECORDED",))

    def recover_ticket_access(self, idempotency_key: str, recovery_nonce: str) -> dict[str, Any] | None:
        """Rotate and return a fresh ticket access token after a lost reply.

        Requires matching client-held ``recovery_nonce`` against the stored hash.
        """
        key = idempotency_key.strip()
        nonce = recovery_nonce.strip()
        if not key or not nonce:
            return None
        row = self.db.conn.execute(
            "SELECT grievance_id, recovery_nonce_hash FROM idempotency_keys WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if not row or not row[1]:
            return None
        if not hmac.compare_digest(str(row[1]), _sha256_hex(nonce)):
            return None

        gid = str(row[0])
        new_token = secrets.token_urlsafe(24)
        new_hash = _sha256_hex(new_token)
        try:
            self.db.conn.execute(
                "UPDATE grievances SET access_token_hash = ? WHERE grievance_id = ?",
                (new_hash, gid),
            )
            self.db.conn.execute(
                "UPDATE idempotency_keys SET access_token_hash = ? WHERE idempotency_key = ?",
                (new_hash, key),
            )
            self.db.conn.commit()
        except Exception:
            self.db.conn.rollback()
            raise
        return {"grievance_id": gid, "access_token": new_token}


def register_e05(registry: ExtensionRegistry, db: Any) -> DraftIdempotencyService:
    """Register E05 transactional save hook onto the shared ExtensionRegistry."""
    svc = DraftIdempotencyService(db)
    registry.register_on_ticket_save(svc.on_ticket_save, ext_code="E05")
    return svc
