from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from conftest import build_policy_payload

from demo_zero.policy import screen_sensitive_terms

_REPO_ROOT = Path(__file__).resolve().parents[3]
_INDEX_HTML = _REPO_ROOT / "src" / "demo_zero" / "templates" / "index.html"
_OPS_JS = _REPO_ROOT / "src" / "demo_zero" / "static" / "extensions" / "operations.js"
_GOV_JS = _REPO_ROOT / "src" / "demo_zero" / "static" / "extensions" / "governance.js"


# ---------------------------------------------------------------------------
# TASK 2: serialize_citizen_ticket returns missing_fields_json (no officer leak)
# ---------------------------------------------------------------------------
def test_task2_citizen_ticket_exposes_missing_fields_json_and_clears_after_supplement(
    live_app: dict[str, Any],
) -> None:
    client = live_app["client"]
    officer = live_app["officer"]

    # Build V4 payload with 3 required fields on C001 (landmark, access_blocked, days_seen)
    v4 = build_policy_payload("V4")
    v4["fields"].append(
        {"field_id": "access_blocked", "prompt": "Is road access blocked?", "type": "boolean", "constraint": ""}
    )
    for cat in v4["categories"]:
        if cat["category_id"] == "C001":
            cat["required_fields"] = "landmark|access_blocked|days_seen"

    act = client.post("/api/governance/policies/activate", headers=officer, json=v4)
    assert act.status_code == 200, act.get_data(as_text=True)

    # Submit C001 pothole complaint with no answers
    sub = client.post(
        "/api/grievances",
        json={
            "raw_text": "Large pothole near Degloor bus stand.",
            "normalized_english": "Large pothole near Degloor bus stand.",
            "language": "en",
            "broad_location_taluka": "Degloor",
            "broad_location_locality": "Bus Stand",
        },
    )
    assert sub.status_code == 201, sub.get_data(as_text=True)
    created = sub.get_json()
    gid = created["grievance_id"]
    token = created["access_token"]

    # Citizen GET must expose missing_fields_json and NO officer-only fields
    get_res = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": token})
    assert get_res.status_code == 200, get_res.get_data(as_text=True)
    body = get_res.get_json()
    assert "missing_fields_json" in body
    missing = json.loads(body["missing_fields_json"])
    assert sorted(missing) == ["access_blocked", "days_seen", "landmark"]

    for forbidden in ("access_token_hash", "audit_logs", "policy_reasons", "policy_rule_applied", "review_queue", "assignee"):
        assert forbidden not in body, f"Officer-only field leaked: {forbidden}"

    # Submit valid answers; missing_fields_json must clear to []
    sup = client.post(
        f"/api/governance/grievances/{gid}/supplement",
        headers={"X-Ticket-Token": token},
        json={"answers": {"landmark": "Bus Stand Gate", "access_blocked": True, "days_seen": 4}},
    )
    assert sup.status_code == 200, sup.get_data(as_text=True)

    after_res = client.get(f"/api/grievances/{gid}", headers={"X-Ticket-Token": token})
    assert after_res.status_code == 200
    after_missing = json.loads(after_res.get_json()["missing_fields_json"])
    assert after_missing == []


# ---------------------------------------------------------------------------
# TASK 4: SENSITIVE_TERMS_RE covers threatens, harasses, touching a person
# ---------------------------------------------------------------------------
def test_task4_sensitive_terms_cover_threatens_harasses_and_touching_person(
    live_app: dict[str, Any],
) -> None:
    must_match = [
        "My supervisor touches me and threatens me at work",
        "My supervisor touches me at work",
        "My supervisor threatens me at work",
        "My manager harasses me",
    ]
    must_not_match = [
        "Pothole on the road",
        "A loose wire touches the wall",
    ]

    for sentence in must_match:
        hits = screen_sensitive_terms(sentence)
        assert hits, f"Expected sensitive hit for: {sentence!r}"

        sub = live_app["client"].post(
            "/api/grievances",
            json={
                "raw_text": sentence,
                "normalized_english": sentence,
                "language": "en",
                "broad_location_taluka": "Degloor",
                "broad_location_locality": "Market",
            },
        )
        assert sub.status_code == 201, sub.get_data(as_text=True)
        assert sub.get_json()["decision"] == "HUMAN_REVIEW", sentence

    for normal in must_not_match:
        assert not screen_sensitive_terms(normal), f"Unexpected false positive for: {normal!r}"


# ---------------------------------------------------------------------------
# TASK 5: Offline draft slot on first screen + Operations module message
# ---------------------------------------------------------------------------
def test_task5_citizen_form_outside_confirm_card_and_operations_message() -> None:
    index_src = _INDEX_HTML.read_text(encoding="utf-8")
    confirm_start = index_src.index('id="confirmCard"')
    confirm_end = index_src.index("</section>", confirm_start)
    slot_pos = index_src.index('data-ext-slot="citizen-form"')
    assert not (confirm_start < slot_pos < confirm_end), (
        "citizen-form slot must be outside #confirmCard so drafts work offline on the first screen"
    )

    ops_src = _OPS_JS.read_text(encoding="utf-8")
    assert '"module-operations"' in ops_src, "operations.js must register a module-operations handler"
    assert "inside each ticket" in ops_src.lower(), "module-operations should explain tasks & evidence live inside each ticket"

    gov_src = _GOV_JS.read_text(encoding="utf-8")
    assert "window.ticketTokens" in gov_src or "saveTicketToken" in gov_src, (
        "governance.js must update the shared in-memory ticketTokens map"
    )
    assert "language:" in gov_src and '"en"' not in gov_src.split("recovery_nonce")[0].split("POST")[ -1], (
        "Safe Retry should pass the citizen's actual language instead of hardcoding 'en'"
    )
