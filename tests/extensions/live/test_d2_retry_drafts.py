from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import StandInDecisionEngine, make_live_settings

from demo_zero.web import create_app


def _ticket_payload(text: str = "Streetlight near school gate is broken.", **extra: Any) -> dict[str, Any]:
    return {
        "raw_text": text,
        "normalized_english": text,
        "language": "en",
        "broad_location_taluka": "Degloor",
        "broad_location_locality": "Station Road",
        **extra,
    }


def _count_tickets(app: Any, where: str = "WHERE grievance_id NOT LIKE 'HIST-%'") -> int:
    db = app.extensions["axiom_db"] if "axiom_db" in app.extensions else None
    if db is None:
        # Use officer queue or internal DB via e05 service
        svc = app.extensions["axiom_e05_service"]
        db = svc.db
    row = db.conn.execute(f"SELECT COUNT(*) FROM grievances {where}").fetchone()
    return int(row[0])


def test_retry_same_key_returns_same_ticket_and_no_duplicate(live_app: dict[str, Any]) -> None:
    client = live_app["client"]
    app = live_app["app"]
    headers = {"Idempotency-Key": "d2-idem-retry-1"}
    payload = _ticket_payload()

    before = _count_tickets(app)
    r1 = client.post("/api/grievances", headers=headers, json=payload)
    assert r1.status_code == 201, r1.get_data(as_text=True)
    d1 = r1.get_json()
    gid = d1["grievance_id"]
    first_token = d1["access_token"]
    assert first_token

    # Second and third retries with identical key + payload replay the same ticket
    r2 = client.post("/api/grievances", headers=headers, json=payload)
    r3 = client.post("/api/grievances", headers=headers, json=payload)
    assert r2.status_code == 200, r2.get_data(as_text=True)
    assert r3.status_code == 200, r3.get_data(as_text=True)

    d2 = r2.get_json()
    d3 = r3.get_json()
    assert d2["grievance_id"] == gid
    assert d3["grievance_id"] == gid
    assert d2.get("replayed") is True
    assert d3.get("replayed") is True
    # Security invariant: never leak plaintext access_token on replay
    assert "access_token" not in d2
    assert "access_token" not in d3

    after = _count_tickets(app)
    assert after == before + 1

    # Verify DB never stores plaintext access_token in idempotency_keys
    db = app.extensions["axiom_e05_service"].db
    row = db.conn.execute(
        "SELECT access_token_hash, response_summary_json FROM idempotency_keys WHERE idempotency_key = ?",
        ("d2-idem-retry-1",),
    ).fetchone()
    assert row is not None
    assert first_token not in str(row[0] or "")
    assert first_token not in str(row[1] or "")


def test_retry_different_payload_returns_409(live_app: dict[str, Any]) -> None:
    client = live_app["client"]
    headers = {"Idempotency-Key": "d2-idem-conflict-1"}

    r1 = client.post("/api/grievances", headers=headers, json=_ticket_payload("Water pipe burst near bus stand."))
    assert r1.status_code == 201, r1.get_data(as_text=True)

    r2 = client.post("/api/grievances", headers=headers, json=_ticket_payload("Different complaint about garbage."))
    assert r2.status_code == 409, r2.get_data(as_text=True)
    body = r2.get_json()
    assert "error" in body


def test_draft_save_get_and_submit_links_ticket(live_app: dict[str, Any]) -> None:
    client = live_app["client"]
    draft_payload = _ticket_payload("Drainage overflowing near Ward 4 temple.")

    save_resp = client.post(
        "/api/governance/drafts",
        json={
            "draft_id": "draft-d2-001",
            "idempotency_key": "d2-idem-draft-001",
            "payload": draft_payload,
        },
    )
    assert save_resp.status_code == 201, save_resp.get_data(as_text=True)
    saved = save_resp.get_json()
    assert saved["draft_id"] == "draft-d2-001"
    assert saved["status"] == "DRAFT"
    assert saved["grievance_id"] is None

    get_resp = client.get("/api/governance/drafts/draft-d2-001")
    assert get_resp.status_code == 200, get_resp.get_data(as_text=True)
    fetched = get_resp.get_json()
    assert fetched["draft_id"] == "draft-d2-001"
    assert fetched["status"] == "DRAFT"
    assert fetched["payload"]["raw_text"] == draft_payload["raw_text"]

    # Missing draft returns 404
    missing = client.get("/api/governance/drafts/no-such-draft")
    assert missing.status_code == 404

    # Submitting with the same idempotency key transitions the draft to SUBMITTED
    sub = client.post(
        "/api/grievances",
        headers={"Idempotency-Key": "d2-idem-draft-001"},
        json=draft_payload,
    )
    assert sub.status_code == 201, sub.get_data(as_text=True)
    gid = sub.get_json()["grievance_id"]

    after = client.get("/api/governance/drafts/draft-d2-001")
    assert after.status_code == 200
    after_data = after.get_json()
    assert after_data["status"] == "SUBMITTED"
    assert after_data["grievance_id"] == gid


def test_recover_ticket_access_rotates_token(live_app: dict[str, Any]) -> None:
    client = live_app["client"]
    idem_key = "d2-idem-recover-001"
    nonce = "client-secret-nonce-xyz"
    payload = _ticket_payload("Broken manhole cover on Main Road.", recovery_nonce=nonce)

    r1 = client.post("/api/grievances", headers={"Idempotency-Key": idem_key}, json=payload)
    assert r1.status_code == 201, r1.get_data(as_text=True)
    d1 = r1.get_json()
    gid = d1["grievance_id"]
    old_token = d1["access_token"]

    # Old token works initially
    check_old = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": old_token})
    assert check_old.status_code == 200

    # Wrong nonce must be rejected
    bad = client.post(
        "/api/governance/recover",
        json={"idempotency_key": idem_key, "recovery_nonce": "wrong-nonce"},
    )
    assert bad.status_code == 403, bad.get_data(as_text=True)

    # Right nonce rotates token and returns fresh access_token
    rec = client.post(
        "/api/governance/recover",
        json={"idempotency_key": idem_key, "recovery_nonce": nonce},
    )
    assert rec.status_code == 200, rec.get_data(as_text=True)
    rec_data = rec.get_json()
    new_token = rec_data["access_token"]
    assert rec_data["grievance_id"] == gid
    assert new_token and new_token != old_token

    # New token works; old token is now revoked
    check_new = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": new_token})
    assert check_new.status_code == 200
    check_revoked = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": old_token})
    assert check_revoked.status_code in (401, 403)


def test_e05_routes_404_when_flag_off(tmp_path: Path) -> None:
    sub_dir = tmp_path / "off"
    sub_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(
        settings=make_live_settings(sub_dir, all_on=False),
        decision_engine_override=StandInDecisionEngine(),
    )
    client = app.test_client()

    assert client.post("/api/governance/drafts", json={"draft_id": "d1", "payload": {}}).status_code == 404
    assert client.get("/api/governance/drafts/d1").status_code == 404
    assert client.post("/api/governance/recover", json={"idempotency_key": "k", "recovery_nonce": "n"}).status_code == 404
