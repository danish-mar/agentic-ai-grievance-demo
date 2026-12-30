from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from conftest import build_policy_payload


def _submit(live_app: dict[str, Any], text: str, *, taluka: str = "Degloor", answers: dict[str, Any] | None = None) -> dict[str, Any]:
    client = live_app["client"]
    payload: dict[str, Any] = {
        "raw_text": text,
        "normalized_english": text,
        "language": "en",
        "broad_location_taluka": taluka,
        "broad_location_locality": "Station Road",
    }
    if answers is not None:
        payload["answers"] = answers
    resp = client.post("/api/grievances", json=payload)
    assert resp.status_code == 201, resp.get_data(as_text=True)
    return resp.get_json()


def _db(live_app: dict[str, Any]) -> Any:
    return live_app["app"].extensions["axiom_e01_service"].db


def _fetch_ticket(live_app: dict[str, Any], gid: str) -> dict[str, Any]:
    row = _db(live_app).conn.execute(
        "SELECT grievance_id, department_id, sla_days, due_date, review_queue, status, "
        "policy_version, submitted_at, missing_fields_json "
        "FROM grievances WHERE grievance_id = ?",
        (gid,),
    ).fetchone()
    assert row is not None
    return {
        "grievance_id": row[0],
        "department_id": row[1],
        "sla_days": row[2],
        "due_date": row[3],
        "review_queue": row[4],
        "status": row[5],
        "policy_version": row[6],
        "submitted_at": row[7],
        "missing_fields": json.loads(row[8]) if row[8] else [],
    }


def test_v2_to_v4_updates_open_ticket_preserving_submitted_at(live_app: dict[str, Any]) -> None:
    live_app["activate"]("V2")
    created = _submit(live_app, "Large pothole near Degloor bus stand.", taluka="Degloor", answers={"landmark": "Bus Stand"})
    gid = created["grievance_id"]
    before = _fetch_ticket(live_app, gid)
    assert before["department_id"] == "D002"
    assert before["sla_days"] == 4
    orig_submitted = before["submitted_at"]

    # Activate V4 (adds Degloor local rule D003 SLA 2 + required field days_seen)
    live_app["activate"]("V4")
    after = _fetch_ticket(live_app, gid)
    assert after["submitted_at"] == orig_submitted
    assert after["department_id"] == "D003"
    assert after["sla_days"] == 2
    assert after["policy_version"] == "V4"
    assert "days_seen" in after["missing_fields"]

    # Audit log must record POLICY_REEVALUATED
    audits = _db(live_app).conn.execute(
        "SELECT action FROM audit_logs WHERE grievance_id = ? AND action = 'POLICY_REEVALUATED'",
        (gid,),
    ).fetchall()
    assert len(audits) == 1


def test_resolved_and_closed_tickets_are_untouched(live_app: dict[str, Any]) -> None:
    live_app["activate"]("V2")
    t1 = _submit(live_app, "Pothole fixed already on Station Road.", taluka="Degloor")
    gid = t1["grievance_id"]
    db = _db(live_app)
    db.conn.execute("UPDATE grievances SET status = 'Resolved' WHERE grievance_id = ?", (gid,))
    db.conn.commit()
    before = _fetch_ticket(live_app, gid)

    live_app["activate"]("V4")
    after = _fetch_ticket(live_app, gid)
    assert after["department_id"] == before["department_id"]
    assert after["sla_days"] == before["sla_days"]
    assert after["due_date"] == before["due_date"]
    assert after["policy_version"] == before["policy_version"]


def test_held_low_confidence_ticket_never_acquires_department(live_app: dict[str, Any]) -> None:
    live_app["activate"]("V2")
    engine = live_app["engine"]
    prev_conf = engine.next_confidence
    engine.next_confidence = 0.32  # Below 0.50 protected routing floor
    try:
        t = _submit(live_app, "Unclear vague complaint about something outside.", taluka="Degloor")
    finally:
        engine.next_confidence = prev_conf

    gid = t["grievance_id"]
    before = _fetch_ticket(live_app, gid)
    assert before["review_queue"] == "HUMAN_REVIEW"
    assert before["department_id"] is None

    # Activating V4 must NEVER assign a department to a held unclassified ticket
    live_app["activate"]("V4")
    after = _fetch_ticket(live_app, gid)
    assert after["review_queue"] == "HUMAN_REVIEW"
    assert after["department_id"] is None
    assert after["policy_version"] == "V4"


def test_missing_fields_change_writes_audit_log(live_app: dict[str, Any]) -> None:
    # Start on V2, open C001 ticket in a non-Degloor taluka (so dept stays D002)
    live_app["activate"]("V2")
    t = _submit(live_app, "Pothole outside Nanded market.", taluka="Nanded", answers={"landmark": "Market"})
    gid = t["grievance_id"]

    # Activate custom V3 that keeps dept=D002 and sla_days=4 identical, ONLY adds days_seen required field
    v3 = build_policy_payload("V4")
    v3["version_id"] = "V3-FIELDS"
    v3["local_rules"] = []
    for c in v3["categories"]:
        if c["category_id"] == "C001":
            c["sla_days"] = "4"
            c["required_fields"] = "landmark|days_seen"
    resp = live_app["client"].post("/api/governance/policies/activate", headers=live_app["officer"], json=v3)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    res = resp.get_json()
    assert res["open_tickets_updated"] >= 1

    after = _fetch_ticket(live_app, gid)
    assert after["department_id"] == "D002"
    assert after["sla_days"] == 4
    assert "days_seen" in after["missing_fields"]
    audits = _db(live_app).conn.execute(
        "SELECT action FROM audit_logs WHERE grievance_id = ? AND action = 'POLICY_REEVALUATED'",
        (gid,),
    ).fetchall()
    assert len(audits) == 1


def test_invalid_policy_activation_keeps_open_tickets_unchanged(live_app: dict[str, Any]) -> None:
    live_app["activate"]("V2")
    t = _submit(live_app, "Pothole near Degloor station.", taluka="Degloor")
    gid = t["grievance_id"]
    before = _fetch_ticket(live_app, gid)

    bad = build_policy_payload("V4")
    bad["version_id"] = "V4-BAD"
    bad["categories"][0]["responsible_department_id"] = "D999"  # Invalid dept ref
    resp = live_app["client"].post("/api/governance/policies/activate", headers=live_app["officer"], json=bad)
    assert resp.status_code == 400, resp.get_data(as_text=True)

    after = _fetch_ticket(live_app, gid)
    assert after["department_id"] == before["department_id"]
    assert after["policy_version"] == "V2"


def test_due_date_recomputed_from_original_submission_not_now(live_app: dict[str, Any]) -> None:
    live_app["activate"]("V2")
    t = _submit(live_app, "Pothole near Nanded station.", taluka="Nanded")
    gid = t["grievance_id"]
    old_dt = (datetime.now(timezone.utc) - timedelta(days=5)).replace(microsecond=0)
    db = _db(live_app)
    db.conn.execute(
        "UPDATE grievances SET submitted_at = ?, submission_date = ? WHERE grievance_id = ?",
        (old_dt.isoformat(), old_dt.date().isoformat(), gid),
    )
    db.conn.commit()

    live_app["activate"]("V4")
    after = _fetch_ticket(live_app, gid)
    expected_due = (old_dt + timedelta(days=3)).date().isoformat()
    assert after["due_date"] == expected_due
    assert after["submitted_at"] == old_dt.isoformat()
