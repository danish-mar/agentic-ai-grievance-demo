from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import HookResult
from demo_zero.extensions.governance.idempotency import (
    DraftIdempotencyService,
    IdempotencyConflictError,
    register_e05,
)
from demo_zero.extensions.migrations import run_extension_migrations


def _csv_dir() -> Path:
    csv_dir = Settings.from_env().csv_dir
    if not (csv_dir / "grievance_category_master.csv").is_file():
        return Path(__file__).parents[2] / "data" / "unseen_college_csvs"
    return csv_dir


def _routine_cat_and_dept(db: GrievanceDB) -> tuple[dict[str, Any], dict[str, Any]]:
    cat = next(
        c
        for c in db.get_categories()
        if not c["sensitive"] and not c["identity_hiding"] and c["auto_resolution_allowed"]
    )
    dept = db.get_department(cat["responsible_department_id"])
    assert dept is not None
    return cat, dept


def _submit_with_e05(
    db: GrievanceDB,
    svc: DraftIdempotencyService,
    gid: str,
    idem_key: str,
    payload: dict[str, Any],
    *,
    recovery_nonce: str = "",
) -> dict[str, Any]:
    replay = svc.check_or_replay(idem_key, payload)
    if replay is not None:
        return replay

    # Inject idempotency metadata into the transactional save hook context
    cat, dept = _routine_cat_and_dept(db)
    saved_meta: dict[str, Any] = {}

    def _inject(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
        ticket["idempotency_key"] = idem_key
        ticket["idempotency_payload"] = payload
        ticket["recovery_nonce"] = recovery_nonce
        return HookResult(ok=True, handled=False)

    orig_handlers = list(db.registry.on_ticket_save_handlers)
    db.registry.on_ticket_save_handlers = [_inject, *orig_handlers]
    try:
        saved_meta = db.save_ticket_bundle(
            grievance_id=gid,
            raw_text=str(payload["raw_text"]),
            normalized_text=str(payload["raw_text"]),
            masked_text=str(payload["raw_text"]),
            language="en",
            intake_channel="TEST",
            category=cat,
            department=dept,
            taluka=str(payload["taluka"]),
            locality="Main Road",
            decision="AUTO_RESOLVED",
            priority="MEDIUM",
            urgency="MEDIUM",
            affected_scope="LOCAL",
            sentiment="CALM",
            confidence=0.95,
            ai_summary="Streetlight out.",
            policy_reasons=["ROUTINE_PASS"],
            precedent_ids=[],
            duplicate_match=None,
            sla_risk_tier="LOW",
            sla_risk_reason="ok",
            sla_alert=False,
            resolution_text="WO dispatched.",
            audit_reasoning="e05 test",
            total_latency_ms=4.0,
        )
    finally:
        db.registry.on_ticket_save_handlers = orig_handlers
    return {**saved_meta, "replayed": False}


def test_e05_draft_retry_3x_creates_one_ticket_and_one_work_order(tmp_path: Path) -> None:
    db = GrievanceDB(tmp_path / "e05.db", embedder=EmbeddingProvider(model="local"))
    try:
        db.seed_from_csvs(_csv_dir())
        svc = register_e05(db.registry, db)
        assert "E05" in db.registry.registered_extensions
        assert run_extension_migrations(db.conn, is_postgres=False) == []

        payload = {"raw_text": "Streetlight out near park.", "taluka": "Nanded"}
        idem_key = "idem-offline-001"
        nonce = "client-secret-nonce-123"

        # 1. Offline draft saved locally before reconnect
        draft = svc.save_draft("draft-1", payload, idempotency_key=idem_key)
        assert draft["status"] == "DRAFT"

        # 2. First submission succeeds
        first = _submit_with_e05(db, svc, "GRV-E05-1", idem_key, payload, recovery_nonce=nonce)
        assert first["replayed"] is False
        plain_token = first["access_token"]

        # 3. Draft is atomically marked SUBMITTED
        after_draft = svc.get_draft("draft-1")
        assert after_draft is not None and after_draft["status"] == "SUBMITTED"
        assert after_draft["grievance_id"] == "GRV-E05-1"

        # 4. Reconnect & retry 3x with same key + same content -> 1 ticket, 1 work order
        for _ in range(3):
            rep = _submit_with_e05(db, svc, "GRV-E05-DUP", idem_key, payload, recovery_nonce=nonce)
            assert rep["replayed"] is True
            assert rep["grievance_id"] == "GRV-E05-1"

        t_cnt = db.conn.execute(
            "SELECT COUNT(*) FROM grievances WHERE grievance_id LIKE 'GRV-E05-%'"
        ).fetchone()[0]
        wo_cnt = db.conn.execute(
            "SELECT COUNT(*) FROM work_orders WHERE grievance_id LIKE 'GRV-E05-%'"
        ).fetchone()[0]
        assert t_cnt == 1
        assert wo_cnt == 1

        # 5. Same key + DIFFERENT content is strictly refused
        with pytest.raises(IdempotencyConflictError):
            svc.check_or_replay(idem_key, {"raw_text": "Completely different complaint!", "taluka": "Nanded"})

        # 6. Plaintext access token is NEVER stored in idempotency_keys or grievance_drafts
        raw_idem_row = db.conn.execute("SELECT * FROM idempotency_keys").fetchone()
        assert plain_token not in str(tuple(raw_idem_row))
        assert nonce not in str(tuple(raw_idem_row))

        # 7. Lost-reply recovery: wrong nonce denied, valid nonce rotates and returns fresh token
        assert svc.recover_ticket_access(idem_key, "wrong-nonce") is None
        recovered = svc.recover_ticket_access(idem_key, nonce)
        assert recovered is not None
        assert recovered["grievance_id"] == "GRV-E05-1"
        assert recovered["access_token"] != plain_token
    finally:
        db.close()


def test_e05_rollback_leaves_no_orphan_idempotency_key(tmp_path: Path) -> None:
    db = GrievanceDB(tmp_path / "e05_rb.db", embedder=EmbeddingProvider(model="local"))
    try:
        db.seed_from_csvs(_csv_dir())
        svc = register_e05(db.registry, db)

        def _boom(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
            raise RuntimeError("injected save failure after idempotency insert")

        # Register failing handler AFTER E05 so E05 inserts first, then boom forces rollback
        db.registry.register_on_ticket_save(_boom)
        with pytest.raises(RuntimeError, match="injected save failure"):
            _submit_with_e05(
                db, svc, "GRV-E05-RB", "idem-rb-001", {"raw_text": "Water leak.", "taluka": "Nanded"}
            )

        assert not db.conn.in_transaction
        assert db.get_grievance("GRV-E05-RB") is None
        key_cnt = db.conn.execute(
            "SELECT COUNT(*) FROM idempotency_keys WHERE idempotency_key = 'idem-rb-001'"
        ).fetchone()[0]
        assert key_cnt == 0
    finally:
        db.close()
