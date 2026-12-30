from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.extensions.contracts import ClosureGateResult, ExtensionRegistry, HookResult
from demo_zero.extensions.migrations import (
    OPTIONAL_GRIEVANCE_COLUMNS,
    ExtensionMigration,
    run_extension_migrations,
)


def _csv_dir() -> Path:
    csv_dir = Settings.from_env().csv_dir
    if not (csv_dir / "grievance_category_master.csv").is_file():
        return Path(__file__).parents[1] / "data" / "unseen_college_csvs"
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


def _save_sample(
    db: GrievanceDB,
    gid: str,
    *,
    cat: dict[str, Any] | None = None,
    dept: dict[str, Any] | None = None,
    decision: str = "AUTO_RESOLVED",
    manual_triage: bool = False,
) -> dict[str, Any]:
    return db.save_ticket_bundle(
        grievance_id=gid,
        raw_text="Broken streetlight near park.",
        normalized_text="Broken streetlight near park.",
        masked_text="Broken streetlight near park.",
        language="en",
        intake_channel="TEST",
        category=cat,
        department=dept,
        taluka="Nanded",
        locality="Park",
        decision=decision,
        priority="MEDIUM",
        urgency="MEDIUM",
        affected_scope="INDIVIDUAL",
        sentiment="CALM",
        confidence=0.95,
        ai_summary="Streetlight out.",
        policy_reasons=["ROUTINE_PASS"],
        precedent_ids=[],
        duplicate_match=None,
        sla_risk_tier="LOW",
        sla_risk_reason="ok",
        sla_alert=False,
        resolution_text="Work order dispatched.",
        audit_reasoning="test",
        total_latency_ms=5.0,
    )


def test_optional_grievance_columns_and_idempotent_migrations(tmp_path: Path) -> None:
    db = GrievanceDB(tmp_path / "p03_mig.db", embedder=EmbeddingProvider(model="local"))
    try:
        cols = {str(r[1]) for r in db.conn.execute("PRAGMA table_info(grievances)").fetchall()}
        for col_name, _, _ in OPTIONAL_GRIEVANCE_COLUMNS:
            assert col_name in cols

        # Running migrations a second time is a strict no-op.
        newly = run_extension_migrations(db.conn, is_postgres=False)
        assert newly == []

        # Extra module migrations execute in deterministic MODULE_ORDER.
        order: list[str] = []
        extras = [
            ExtensionMigration(
                migration_id="ops_test_001",
                module="operations",
                apply=lambda conn, is_pg: order.append("operations"),
            ),
            ExtensionMigration(
                migration_id="gov_test_001",
                module="governance",
                apply=lambda conn, is_pg: order.append("governance"),
            ),
            ExtensionMigration(
                migration_id="int_test_001",
                module="intelligence",
                apply=lambda conn, is_pg: order.append("intelligence"),
            ),
        ]
        applied = run_extension_migrations(db.conn, is_postgres=False, extra_migrations=extras)
        assert applied == ["gov_test_001", "int_test_001", "ops_test_001"]
        assert order == ["governance", "intelligence", "operations"]
        assert run_extension_migrations(db.conn, is_postgres=False, extra_migrations=extras) == []
    finally:
        db.close()


def test_shared_db_clock_persists_offset_and_stamps_tickets(tmp_path: Path) -> None:
    db_path = tmp_path / "p03_clock.db"
    db1 = GrievanceDB(db_path, embedder=EmbeddingProvider(model="local"))
    try:
        db1.seed_from_csvs(_csv_dir())
        real_now = datetime.now(timezone.utc)
        advanced = db1.clock.advance(days=5)
        assert 4.9 < (advanced - real_now).total_seconds() / 86400.0 < 5.1
    finally:
        db1.close()

    # Reopen a brand-new GrievanceDB instance — offset persists from the database.
    db2 = GrievanceDB(db_path, embedder=EmbeddingProvider(model="local"))
    try:
        reopened_now = db2.clock.now()
        real_now = datetime.now(timezone.utc)
        assert 4.9 < (reopened_now - real_now).total_seconds() / 86400.0 < 5.1

        cat, dept = _routine_cat_and_dept(db2)
        _save_sample(db2, "GRV-CLK-01", cat=cat, dept=dept)
        saved = db2.get_grievance("GRV-CLK-01")
        assert saved is not None
        stamped = datetime.fromisoformat(str(saved["submitted_at"]).replace("Z", "+00:00"))
        assert abs((stamped - reopened_now).total_seconds()) < 10.0
        assert saved["escalation_level"] == 0

        reset_now = db2.clock.reset()
        assert abs((reset_now - datetime.now(timezone.utc)).total_seconds()) < 5.0
    finally:
        db2.close()


def test_on_ticket_save_failure_rolls_back_ticket(tmp_path: Path) -> None:
    reg = ExtensionRegistry()
    seen: list[str] = []

    def _fail_save(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
        seen.append(grievance_id)
        assert conn is not None
        raise RuntimeError("boom inside on_ticket_save")

    reg.register_on_ticket_save(_fail_save, ext_code="E05")
    db = GrievanceDB(tmp_path / "p03_rb.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        db.seed_from_csvs(_csv_dir())
        cat, dept = _routine_cat_and_dept(db)
        with pytest.raises(RuntimeError, match="boom inside on_ticket_save"):
            _save_sample(db, "GRV-RB-HOOK-01", cat=cat, dept=dept)

        assert seen == ["GRV-RB-HOOK-01"]
        assert not db.conn.in_transaction
        assert db.get_grievance("GRV-RB-HOOK-01") is None
        wo_cnt = db.conn.execute(
            "SELECT COUNT(*) FROM work_orders WHERE grievance_id = 'GRV-RB-HOOK-01'"
        ).fetchone()[0]
        audit_cnt = db.conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE grievance_id = 'GRV-RB-HOOK-01'"
        ).fetchone()[0]
        assert wo_cnt == 0
        assert audit_cnt == 0
    finally:
        db.close()


def test_lifecycle_event_hooks_and_can_close_gate(tmp_path: Path) -> None:
    reg = ExtensionRegistry()
    events: list[tuple[str, str]] = []
    block_close = True

    def _record_event(
        event_type: str, grievance_id: str, payload: dict[str, Any], conn: Any = None
    ) -> HookResult:
        assert conn is not None
        events.append((event_type, grievance_id))
        return HookResult(ok=True, handled=True)

    def _gate(
        grievance_id: str, *, actor: str = "HUMAN_OFFICER", target_status: str = "Resolved"
    ) -> ClosureGateResult:
        if block_close:
            return ClosureGateResult(allowed=False, reasons=(f"pending task for {actor}->{target_status}",))
        return ClosureGateResult(allowed=True)

    reg.register_on_ticket_event(_record_event, ext_code="E07")
    reg.register_can_close(_gate, ext_code="E03")

    db = GrievanceDB(tmp_path / "p03_hooks.db", embedder=EmbeddingProvider(model="local"), registry=reg)
    try:
        db.seed_from_csvs(_csv_dir())
        cat, dept = _routine_cat_and_dept(db)
        other_dept = next(d for d in db.list_departments() if d["department_id"] != dept["department_id"])

        # 1. CREATED + ASSIGNED + can_close blocking confirm & officer resolve
        _save_sample(db, "GRV-EV-01", cat=cat, dept=dept)
        db.officer_assign("GRV-EV-01", other_dept["department_id"], "Officer X", officer_id="lead")

        with pytest.raises(ValueError, match="pending task for CITIZEN->Closed"):
            db.confirm_grievance("GRV-EV-01")
        with pytest.raises(ValueError, match="pending task for HUMAN_OFFICER->Resolved"):
            db.officer_update_status("GRV-EV-01", "Resolved", "Done.", officer_id="lead")
        assert db.get_grievance("GRV-EV-01")["status"] == "Pending Citizen Confirmation"

        # 2. DISPUTED
        db.dispute_grievance("GRV-EV-01", reason="Still dark")

        # 3. Allow close -> STATUS_CHANGED fires
        block_close = False
        updated = db.officer_update_status("GRV-EV-01", "Resolved", "Replaced bulb.", officer_id="lead")
        assert updated is not None and updated["status"] == "Resolved"

        # 4. Unclassified ticket -> TRIAGED fires on manual triage completion
        _save_sample(db, "GRV-EV-02", cat=None, dept=None, decision="HUMAN_REVIEW", manual_triage=True)
        db.complete_manual_triage("GRV-EV-02", cat["category_id"], officer_id="lead")

        assert ("CREATED", "GRV-EV-01") in events
        assert ("ASSIGNED", "GRV-EV-01") in events
        assert ("DISPUTED", "GRV-EV-01") in events
        assert ("STATUS_CHANGED", "GRV-EV-01") in events
        assert ("CREATED", "GRV-EV-02") in events
        assert ("TRIAGED", "GRV-EV-02") in events
    finally:
        db.close()
