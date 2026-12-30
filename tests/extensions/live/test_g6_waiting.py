from __future__ import annotations

from typing import Any

from demo_zero.config import Settings
from demo_zero.extensions.intelligence.escalation import get_escalation_timeline, run_escalation_check
from demo_zero.extensions.intelligence.reminders import list_reminders, run_reminder_check


def _create_held_ticket(live_app: dict[str, Any]) -> str:
    engine = live_app["engine"]
    prev_conf = engine.next_confidence
    engine.next_confidence = 0.30
    try:
        resp = live_app["client"].post(
            "/api/grievances",
            json={
                "raw_text": "Unclear complaint near market, call 9876543210.",
                "normalized_english": "Unclear complaint near market, call 9876543210.",
                "broad_location_taluka": "Kinwat",
                "broad_location_locality": "Market",
            },
        )
    finally:
        engine.next_confidence = prev_conf
    assert resp.status_code == 201, resp.get_data(as_text=True)
    return resp.get_json()["grievance_id"]


def _create_v4_missing_days_seen(live_app: dict[str, Any]) -> str:
    live_app["activate"]("V4")
    resp = live_app["client"].post(
        "/api/grievances",
        json={
            "raw_text": "Big pothole near Kinwat school, call 9123456789.",
            "normalized_english": "Big pothole near Kinwat school, call 9123456789.",
            "broad_location_taluka": "Kinwat",
            "broad_location_locality": "School",
            "answers": {"landmark": "Main School Gate"},
        },
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    return resp.get_json()["grievance_id"]


def test_held_ticket_overdue_after_limit(live_app: dict[str, Any]) -> None:
    """T1: Held ticket is not overdue at +23h, then appears in /api/console/overdue at +25h."""
    assert Settings.from_env().triage_limit_hours == 24
    c = live_app["client"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_held_ticket(live_app)

    db.clock.advance(hours=23)
    early = c.get("/api/console/overdue", headers=live_app["officer"]).get_json()["items"]
    assert gid not in [it["grievance_id"] for it in early]

    db.clock.advance(hours=2)
    late = c.get("/api/console/overdue", headers=live_app["officer"]).get_json()["items"]
    assert gid in [it["grievance_id"] for it in late]


def test_held_ticket_goes_to_supervisor(live_app: dict[str, Any]) -> None:
    """T2: Held ticket escalates to Level 1 supervisor after 24h, with still no dept or work order."""
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_held_ticket(live_app)

    db.clock.advance(hours=23)
    assert gid not in [e["grievance_id"] for e in run_escalation_check(db.conn, clock=db.clock)]

    db.clock.advance(hours=2)
    run_escalation_check(db.conn, clock=db.clock)
    db.conn.commit()
    tl = get_escalation_timeline(db.conn, gid)
    assert len(tl) == 1
    assert tl[0]["level"] == 1
    assert tl[0]["role_label"] == "supervisor"
    after = db.get_grievance(gid)
    assert after["department_id"] is None
    wos = db.conn.execute("SELECT COUNT(*) FROM work_orders WHERE grievance_id = ?", (gid,)).fetchone()[0]
    assert wos == 0


def test_missing_answer_reminder(live_app: dict[str, Any]) -> None:
    """T3: V4 C001 ticket missing days_seen gets 1 reminder about missing information after +25h."""
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_v4_missing_days_seen(live_app)

    db.clock.advance(hours=25)
    run_reminder_check(db.conn, clock=db.clock)
    db.conn.commit()
    rems = list_reminders(db.conn, grievance_id=gid)
    assert len(rems) == 1
    assert "missing information" in rems[0]["message"].lower()


def test_reminder_stops_after_answer(live_app: dict[str, Any]) -> None:
    """T4: Answering days_seen via /supplement stops further missing-information reminders."""
    c = live_app["client"]
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_v4_missing_days_seen(live_app)

    db.clock.advance(hours=25)
    run_reminder_check(db.conn, clock=db.clock)
    db.conn.commit()
    assert len(list_reminders(db.conn, grievance_id=gid)) == 1

    sup = c.post(
        f"/api/governance/grievances/{gid}/supplement",
        headers=live_app["officer"],
        json={"answers": {"days_seen": 5}},
    )
    assert sup.status_code == 200, sup.get_data(as_text=True)

    # Set ticket to In Progress if needed so only missing-info could trigger a reminder.
    db.conn.execute(
        "UPDATE grievances SET status = 'In Progress' WHERE grievance_id = ?", (gid,)
    )
    db.conn.commit()
    db.clock.advance(hours=25)
    run_reminder_check(db.conn, clock=db.clock)
    db.conn.commit()
    assert len(list_reminders(db.conn, grievance_id=gid)) == 1


def test_reminders_never_close(live_app: dict[str, Any]) -> None:
    """T5: Advancing +25h five times sends at most 3 reminders and leaves status unchanged."""
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_v4_missing_days_seen(live_app)
    orig_status = db.get_grievance(gid)["status"]

    for _ in range(5):
        db.clock.advance(hours=25)
        run_reminder_check(db.conn, clock=db.clock)
        db.conn.commit()

    assert len(list_reminders(db.conn, grievance_id=gid)) == 3
    assert db.get_grievance(gid)["status"] == orig_status


def test_reminder_has_no_complaint_text(live_app: dict[str, Any]) -> None:
    """T6: Reminder message contains ticket ID only — no complaint text or phone number."""
    db = live_app["app"].extensions["axiom_ext_ctx"].db
    gid = _create_v4_missing_days_seen(live_app)

    db.clock.advance(hours=25)
    run_reminder_check(db.conn, clock=db.clock)
    db.conn.commit()
    rems = list_reminders(db.conn, grievance_id=gid)
    assert len(rems) == 1
    msg = rems[0]["message"]
    assert gid in msg
    assert "pothole" not in msg.lower()
    assert "school" not in msg.lower()
    assert "9123456789" not in msg
