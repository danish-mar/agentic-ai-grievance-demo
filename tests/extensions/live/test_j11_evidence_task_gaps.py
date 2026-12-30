"""Gaps found while checking J1-J10 on the real app: evidence after a dispute, damaged photos, task order."""

from __future__ import annotations

import io
import random
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

PRIYA = {"X-Officer-Token": "priya-token"}
ARJUN = {"X-Officer-Token": "arjun-token"}
MAX_PHOTO = 5 * 1024 * 1024


def _photo(seed: int, fmt: str = "JPEG", size: int = 256) -> bytes:
    rnd = random.Random(seed)

    def colour() -> tuple[int, int, int]:
        return rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)

    img = Image.new("RGB", (size, size), colour())
    draw = ImageDraw.Draw(img)
    for _ in range(14):
        x, y = rnd.randrange(size), rnd.randrange(size)
        draw.rectangle((x, y, x + rnd.randrange(20, 120), y + rnd.randrange(20, 120)), fill=colour())
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _huge_png() -> bytes:
    """A few bytes that claim to be a 30000 x 30000 picture."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 30000, 30000, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\0" * 64)) + chunk(b"IEND", b"")


class _Desk:
    """Short helpers around the real HTTP routes."""

    def __init__(self, live_app: dict[str, Any]) -> None:
        self.app = live_app
        self.client = live_app["client"]
        self.db = live_app["app"].extensions["axiom_ext_ctx"].db
        self.count = 0

    def ticket(self, category_id: str = "C001") -> tuple[str, dict[str, str]]:
        self.count += 1
        self.app["engine"].next_category_id = category_id
        text = f"Civic complaint number {self.count} for {category_id}."
        r = self.client.post(
            "/api/grievances",
            json={
                "raw_text": text,
                "normalized_english": text,
                "language": "en",
                "broad_location_taluka": "Nanded",
                "broad_location_locality": f"Ward {self.count}",
            },
        )
        assert r.status_code == 201, r.get_data(as_text=True)
        body = r.get_json()
        return body["grievance_id"], {"X-Ticket-Token": body["access_token"]}

    def photos(self, gid: str, before: bytes, after: bytes):
        return self.client.post(
            f"/api/operations/grievances/{gid}/evidence",
            headers=PRIYA,
            data={"before_photo": (io.BytesIO(before), "b.jpg"), "after_photo": (io.BytesIO(after), "a.jpg")},
            content_type="multipart/form-data",
        )

    def note(self, gid: str, text: str = "Lamp replaced."):
        return self.client.post(f"/api/operations/grievances/{gid}/evidence", headers=PRIYA, json={"work_note": text})

    def evidence(self, gid: str) -> dict[str, Any]:
        return self.client.get(f"/api/operations/grievances/{gid}/evidence", headers=PRIYA).get_json()

    def review(self, submission_id: str, decision: str = "APPROVED"):
        return self.client.post(
            f"/api/operations/evidence/{submission_id}/review", headers=ARJUN, json={"decision": decision}
        )

    def status(self, gid: str, status: str):
        return self.client.patch(
            f"/api/grievances/{gid}/status", headers=PRIYA, json={"status": status, "resolution_text": "Work done."}
        )

    def dispute(self, gid: str, token: dict[str, str]):
        return self.client.post(f"/api/grievances/{gid}/dispute", headers=token, json={"reason": "Still broken"})

    def add_task(self, gid: str, title: str, waits_for: tuple[str, ...] = (), **extra: Any):
        body = {"title": title, "department_id": "D001", "depends_on": list(waits_for), **extra}
        return self.client.post(f"/api/operations/grievances/{gid}/tasks", headers=PRIYA, json=body)

    def task(self, gid: str, title: str, waits_for: tuple[str, ...] = ()) -> str:
        r = self.add_task(gid, title, waits_for)
        assert r.status_code == 201, r.get_data(as_text=True)
        return r.get_json()["task_id"]

    def set_task(self, task_id: str, status: str, **extra: Any):
        return self.client.patch(
            f"/api/operations/tasks/{task_id}/status", headers=PRIYA, json={"status": status, **extra}
        )

    def transfer(self, task_id: str, department_id: str, **extra: Any):
        return self.client.post(
            f"/api/operations/tasks/{task_id}/transfer",
            headers=PRIYA,
            json={"to_department_id": department_id, **extra},
        )

    def waits_for(self, task_id: str, others: list[str]):
        return self.client.put(
            f"/api/operations/tasks/{task_id}/dependencies", headers=PRIYA, json={"depends_on": others}
        )

    def task_status(self, gid: str, task_id: str) -> str:
        tasks = self.client.get(f"/api/operations/grievances/{gid}/tasks", headers=PRIYA).get_json()["tasks"]
        return next(t["status"] for t in tasks if t["task_id"] == task_id)


@pytest.fixture
def desk(live_app: dict[str, Any]) -> _Desk:
    live_app["activate"]("V4")
    return _Desk(live_app)


# --- Evidence after a dispute -------------------------------------------------


def test_disputed_photos_cannot_close_again(desk: _Desk) -> None:
    gid, token = desk.ticket("C001")
    old = desk.photos(gid, _photo(1), _photo(2)).get_json()["submission_id"]
    assert desk.review(old).status_code == 200
    assert desk.status(gid, "Pending Citizen Confirmation").status_code == 200
    assert desk.dispute(gid, token).status_code == 200

    for target in ("Resolved", "Closed"):
        refused = desk.status(gid, target)
        assert refused.status_code == 400
        assert "disputed" in refused.get_json()["error"].lower()
    # The citizen cannot be walked into closing it with the old proof either.
    assert desk.status(gid, "Pending Citizen Confirmation").status_code == 200
    assert desk.client.post(f"/api/grievances/{gid}/confirm", headers=token).status_code == 409

    new = desk.photos(gid, _photo(1), _photo(3)).get_json()["submission_id"]
    assert desk.status(gid, "Resolved").status_code == 400  # not approved yet
    assert desk.review(new).status_code == 200
    assert desk.status(gid, "Resolved").status_code == 200


def test_disputed_note_cannot_close_again(desk: _Desk) -> None:
    gid, token = desk.ticket("C009")
    assert desk.note(gid).status_code == 201
    assert desk.status(gid, "Pending Citizen Confirmation").status_code == 200
    assert desk.dispute(gid, token).status_code == 200
    assert desk.status(gid, "Resolved").status_code == 400
    assert desk.note(gid, "Went back and replaced the wiring.").status_code == 201
    assert desk.status(gid, "Resolved").status_code == 200


def test_disputed_evidence_is_kept_but_cannot_be_approved(desk: _Desk) -> None:
    gid, token = desk.ticket("C001")
    old = desk.photos(gid, _photo(1), _photo(2)).get_json()["submission_id"]
    assert desk.status(gid, "Pending Citizen Confirmation").status_code == 200
    assert desk.dispute(gid, token).status_code == 200
    items = desk.evidence(gid)["items"]
    assert [i["submission_id"] for i in items] == [old]
    assert items[0]["superseded_at"]
    assert desk.review(old).status_code == 400
    assert desk.status(gid, "Resolved").status_code == 400


def test_failed_dispute_keeps_evidence_valid(desk: _Desk) -> None:
    gid, token = desk.ticket("C009")
    assert desk.note(gid).status_code == 201
    assert desk.status(gid, "Pending Citizen Confirmation").status_code == 200

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated failure")

    desk.db.registry.on_ticket_event_handlers.append(boom)
    assert desk.dispute(gid, token).status_code >= 500
    desk.db.registry.on_ticket_event_handlers.pop()
    assert desk.evidence(gid)["items"][0]["superseded_at"] is None
    assert desk.status(gid, "Resolved").status_code == 200


def test_dispute_on_one_ticket_leaves_others_alone(desk: _Desk) -> None:
    gid_a, token_a = desk.ticket("C009")
    gid_b, _ = desk.ticket("C009")
    assert desk.note(gid_a).status_code == 201 and desk.note(gid_b).status_code == 201
    assert desk.status(gid_a, "Pending Citizen Confirmation").status_code == 200
    assert desk.dispute(gid_a, token_a).status_code == 200
    assert desk.status(gid_b, "Resolved").status_code == 200


# --- Photo handling -----------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(_photo(42)[:3000], id="cut_jpeg"),
        pytest.param(_photo(42, "PNG")[:500], id="cut_png"),
        pytest.param(_photo(42, "WEBP")[:400], id="cut_webp"),
        pytest.param(_huge_png(), id="huge_dimensions"),
        pytest.param(b"hello", id="text"),
    ],
)
@pytest.mark.parametrize("side", ["before", "after"])
def test_unreadable_photo_is_refused_clearly(desk: _Desk, bad: bytes, side: str) -> None:
    gid, _ = desk.ticket("C001")
    folder = Path(desk.app["settings"].evidence_dir)
    files_before = set(folder.glob("*"))
    good = _photo(43)
    r = desk.photos(gid, bad, good) if side == "before" else desk.photos(gid, good, bad)
    assert r.status_code == 400
    assert "photo" in r.get_json()["error"].lower()
    assert desk.evidence(gid)["items"] == []
    assert set(folder.glob("*")) == files_before


def test_two_photos_at_the_limit_are_accepted(desk: _Desk) -> None:
    """Each photo may be 5 MB, so a pair of 5 MB photos must fit in one request."""
    gid, _ = desk.ticket("C001")
    pair = [p + b"\0" * (MAX_PHOTO - len(p)) for p in (_photo(51), _photo(52))]
    assert desk.photos(gid, *pair).status_code == 201


def test_too_large_upload_talks_about_photos(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    big = _photo(51) + b"\0" * (MAX_PHOTO + 2 * 1024 * 1024)
    r = desk.photos(gid, big, big)
    assert r.status_code == 413
    message = r.get_json()["error"].lower()
    assert "photo" in message and "audio" not in message


def test_voice_upload_keeps_its_own_limit_message(desk: _Desk) -> None:
    r = desk.client.post(
        "/api/intake/draft",
        data={"audio": (io.BytesIO(b"\0" * (10 * 1024 * 1024 + 1)), "a.webm")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 413
    assert "audio" in r.get_json()["error"].lower()


def test_rejected_after_photo_sent_again_is_flagged(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    first = desk.photos(gid, _photo(31), _photo(32)).get_json()["submission_id"]
    assert desk.review(first, "REJECTED").status_code == 200
    again = desk.photos(gid, _photo(31), _photo(32)).get_json()
    assert again["assessment"] == "suspicious"
    assert any(r.startswith("RESUBMITTED_AFTER_PHOTO:") for r in again["reasons"])


def test_new_after_photo_with_same_before_is_not_flagged(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    first = desk.photos(gid, _photo(31), _photo(32)).get_json()["submission_id"]
    assert desk.review(first, "REJECTED").status_code == 200
    assert desk.photos(gid, _photo(31), _photo(33)).get_json()["assessment"] == "uncertain"


# --- What the evidence screen needs to know -----------------------------------


@pytest.mark.parametrize(("policy", "category", "needed"), [("V2", "C001", "none"), ("V4", "C009", "officer_note"), ("V4", "C001", "before_after")])
def test_reply_says_what_the_ticket_needs(desk: _Desk, policy: str, category: str, needed: str) -> None:
    desk.app["activate"](policy)
    gid, _ = desk.ticket(category)
    reply = desk.evidence(gid)
    assert reply["needed"] == needed
    assert reply["viewer"] == "priya"


def test_note_on_photo_ticket_is_refused_in_plain_words(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    r = desk.client.post(
        f"/api/operations/grievances/{gid}/evidence",
        headers=PRIYA,
        json={"evidence_mode": "officer_note", "work_note": "Done"},
    )
    assert r.status_code == 400
    message = r.get_json()["error"]
    assert "before and after photos" in message.lower() and "_" not in message


# --- Task order ---------------------------------------------------------------


def test_cancelled_task_stops_blocking_the_next(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    pipe = desk.task(gid, "Pipe repair")
    road = desk.task(gid, "Road repair", (pipe,))
    assert desk.task_status(gid, road) == "BLOCKED"
    assert desk.set_task(pipe, "CANCELLED").status_code == 200
    assert desk.task_status(gid, road) == "OPEN"
    assert desk.set_task(road, "DONE").status_code == 200
    # A task added later must not wait for the cancelled one either.
    assert desk.task_status(gid, desk.task(gid, "Clean up", (pipe,))) == "OPEN"


def test_cancelled_task_does_not_open_a_task_with_other_work_left(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    pipe, wire = desk.task(gid, "Pipe repair"), desk.task(gid, "Wire repair")
    road = desk.task(gid, "Road repair", (pipe, wire))
    assert desk.set_task(pipe, "CANCELLED").status_code == 200
    assert desk.task_status(gid, road) == "BLOCKED"


@pytest.mark.parametrize("road_state", ["OPEN", "IN_PROGRESS"])
def test_reopened_task_blocks_the_next_again(desk: _Desk, road_state: str) -> None:
    gid, _ = desk.ticket("C001")
    pipe = desk.task(gid, "Pipe repair")
    road = desk.task(gid, "Road repair", (pipe,))
    assert desk.set_task(pipe, "DONE").status_code == 200
    assert desk.set_task(road, road_state).status_code == 200
    assert desk.set_task(pipe, "OPEN").status_code == 200
    assert desk.task_status(gid, road) == "BLOCKED"
    assert desk.set_task(pipe, "DONE").status_code == 200
    assert desk.task_status(gid, road) == "OPEN"


def test_blocked_task_cannot_be_opened_by_hand(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    pipe = desk.task(gid, "Pipe repair")
    road = desk.task(gid, "Road repair", (pipe,))
    r = desk.set_task(road, "OPEN")
    assert r.status_code == 409 and "Pipe repair" in r.get_json()["error"]
    assert desk.task_status(gid, road) == "BLOCKED"


def test_finished_task_reopened_while_it_must_wait_is_blocked(desk: _Desk) -> None:
    gid, _ = desk.ticket("C001")
    pipe = desk.task(gid, "Pipe repair")
    road = desk.task(gid, "Road repair", (pipe,))
    for task_id in (pipe, road):
        assert desk.set_task(task_id, "DONE").status_code == 200
    assert desk.set_task(pipe, "OPEN").status_code == 200
    assert desk.task_status(gid, road) == "DONE"  # finished work stays finished
    assert desk.set_task(road, "OPEN").status_code == 200
    assert desk.task_status(gid, road) == "BLOCKED"


def test_messages_use_task_names(desk: _Desk) -> None:
    gid, _ = desk.ticket("C009")
    assert desk.note(gid).status_code == 201
    pipe = desk.task(gid, "Pipe repair")
    road = desk.task(gid, "Road repair", (pipe,))
    closing = desk.status(gid, "Resolved").get_json()["error"]
    assert "Pipe repair" in closing and "Road repair" in closing
    circle = desk.waits_for(pipe, [road])
    assert circle.status_code == 400
    assert "circular" in circle.get_json()["error"].lower()
    assert "Pipe repair" in circle.get_json()["error"] and "Road repair" in circle.get_json()["error"]


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_yes_no_values_must_be_real(desk: _Desk, value: Any) -> None:
    gid, _ = desk.ticket("C001")
    assert desk.add_task(gid, "Pipe repair", required=value).status_code == 400
    task_id = desk.task(gid, "Wire repair")
    # "false" read as true would switch off the transfer loop breaker.
    assert desk.transfer(task_id, "D002", progress_made=value).status_code == 400
    assert desk.set_task(task_id, "OPEN", unfreeze=value).status_code == 400
