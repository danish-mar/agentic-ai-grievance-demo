from __future__ import annotations

from typing import Any

import pytest


def _create_c001_ticket(live_app: dict[str, Any], *, gid_hint: str = "") -> str:
    _ = gid_hint
    c = live_app["client"]
    live_app["activate"]("V4")
    resp = c.post(
        "/api/grievances",
        json={
            "raw_text": "Large pothole near Kinwat depot.",
            "normalized_english": "Large pothole near Kinwat depot.",
            "broad_location_taluka": "Kinwat",
            "broad_location_locality": "Depot",
            "answers": {"landmark": "Depot Gate", "days_seen": 3},
        },
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    gid = resp.get_json()["grievance_id"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    current = db.get_grievance(gid)
    if current and current["status"] != "Pending Citizen Confirmation":
        db.officer_update_status(gid, "Pending Citizen Confirmation", "Repaired.", officer_id="priya")
    return gid


def test_clock_moves_escalation(live_app: dict[str, Any]) -> None:
    """T1: Activate V4, dispute a C001 ticket, advance +12h then +6h -> levels 1, 2, 3."""
    c = live_app["client"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_c001_ticket(live_app)
    db.dispute_grievance(gid, reason="Still broken")
    assert db.get_grievance(gid)["escalation_level"] == 1

    r12 = c.post("/api/governance/clock/advance", headers=live_app["officer"], json={"hours": 12})
    assert r12.status_code == 200, r12.get_data(as_text=True)
    assert db.get_grievance(gid)["escalation_level"] == 2

    r6 = c.post("/api/governance/clock/advance", headers=live_app["officer"], json={"hours": 6})
    assert r6.status_code == 200, r6.get_data(as_text=True)
    assert db.get_grievance(gid)["escalation_level"] == 3


def test_clock_sends_reminder(live_app: dict[str, Any]) -> None:
    """T2: Ticket waiting for citizen gets 1 simulated reminder after +25h; status unchanged."""
    c = live_app["client"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_c001_ticket(live_app)
    assert db.get_grievance(gid)["status"] == "Pending Citizen Confirmation"

    r = c.post("/api/governance/clock/advance", headers=live_app["officer"], json={"hours": 25})
    assert r.status_code == 200, r.get_data(as_text=True)
    rems = db.conn.execute(
        "SELECT channel FROM follow_up_reminders WHERE grievance_id = ?", (gid,)
    ).fetchall()
    assert len(rems) == 1
    assert str(rems[0][0]) == "SIMULATED"
    assert db.get_grievance(gid)["status"] == "Pending Citizen Confirmation"


def test_clock_reply_has_counts(live_app: dict[str, Any]) -> None:
    """T3: Clock advance reply includes exact escalations and reminders counts."""
    c = live_app["client"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid_esc = _create_c001_ticket(live_app)
    gid_rem = _create_c001_ticket(live_app)
    db.dispute_grievance(gid_esc, reason="Not fixed")
    assert db.get_grievance(gid_rem)["status"] == "Pending Citizen Confirmation"

    # Wait 12h: gid_esc escalates L1->L2 (and reminders=0 since <24h).
    r12 = c.post("/api/governance/clock/advance", headers=live_app["officer"], json={"hours": 12})
    assert r12.status_code == 200, r12.get_data(as_text=True)
    b12 = r12.get_json()
    assert b12["escalations"] >= 1
    assert b12["reminders"] == 0

    # Wait +13h (total 25h): gid_esc escalates L2->L3 and gid_rem gets 1 reminder.
    r13 = c.post("/api/governance/clock/advance", headers=live_app["officer"], json={"hours": 13})
    assert r13.status_code == 200, r13.get_data(as_text=True)
    b13 = r13.get_json()
    assert b13["escalations"] >= 1
    assert b13["reminders"] >= 1


def test_failed_check_does_not_move_clock(live_app: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """T4: If reminder check fails, clock offset, escalation levels, and reminders roll back."""
    import demo_zero.extensions.intelligence.reminders as reminders_mod

    c = live_app["client"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_c001_ticket(live_app)
    db.dispute_grievance(gid, reason="Still broken")
    before_offset = db.clock.get_offset_seconds()
    before_level = db.get_grievance(gid)["escalation_level"]
    before_rems = db.conn.execute("SELECT COUNT(*) FROM follow_up_reminders").fetchone()[0]

    def _boom(*args: Any, **kwargs: Any):
        raise RuntimeError("simulated reminder failure")

    monkeypatch.setattr(reminders_mod, "run_reminder_check", _boom)
    app = live_app["app"]
    app.config["PROPAGATE_EXCEPTIONS"] = False
    client = app.test_client()
    resp = client.post("/api/governance/clock/advance", headers=live_app["officer"], json={"hours": 25})
    assert resp.status_code >= 500

    assert db.clock.get_offset_seconds() == before_offset
    assert db.get_grievance(gid)["escalation_level"] == before_level
    after_rems = db.conn.execute("SELECT COUNT(*) FROM follow_up_reminders").fetchone()[0]
    assert after_rems == before_rems
