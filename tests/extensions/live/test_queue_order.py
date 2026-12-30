from __future__ import annotations

from typing import Any


def test_queue_returns_most_recent_live_ticket_first(live_app: dict[str, Any]) -> None:
    client = live_app["client"]
    officer = live_app["officer"]

    r1 = client.post(
        "/api/grievances",
        json={
            "raw_text": "Streetlight out near school gate.",
            "normalized_english": "Streetlight out near school gate.",
            "language": "en",
            "broad_location_taluka": "Degloor",
            "broad_location_locality": "School Road",
        },
    )
    assert r1.status_code == 201, r1.get_data(as_text=True)
    gid1 = r1.get_json()["grievance_id"]

    r2 = client.post(
        "/api/grievances",
        json={
            "raw_text": "Bench broken near municipal garden.",
            "normalized_english": "Bench broken near municipal garden.",
            "language": "en",
            "broad_location_taluka": "Degloor",
            "broad_location_locality": "Garden Road",
        },
    )
    assert r2.status_code == 201, r2.get_data(as_text=True)
    gid2 = r2.get_json()["grievance_id"]

    q = client.get("/api/queue?limit=5", headers=officer)
    assert q.status_code == 200, q.get_data(as_text=True)
    ids = [row["grievance_id"] for row in q.get_json()["items"]]
    assert ids[0] == gid2
    assert ids[1] == gid1
