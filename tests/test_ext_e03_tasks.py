from __future__ import annotations

from pathlib import Path

import pytest

from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.embeddings import EmbeddingProvider
from demo_zero.web import create_app

OFFICER_TOKEN = "test-officer-tok"
OFFICER_HEADERS = {"X-Officer-Token": OFFICER_TOKEN}


def _resolve_csv_dir() -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    for cand in (
        repo_root.parent / "docs" / "mock_csvs",
        repo_root / "docs" / "mock_csvs",
        repo_root / "data",
    ):
        if all((cand / name).is_file() for name in REQUIRED_CSVS):
            return cand
    pytest.skip("Mock CSV pack not found.")


class _StubEngine:
    MODEL_NAME = "stub"

    def __init__(self, category_id: str, confidence: float = 0.93) -> None:
        self.category_id = category_id
        self.confidence = confidence

    def evaluate(self, complaint_input: str) -> DecisionResult:
        _ = complaint_input
        return DecisionResult(
            category_id=self.category_id,
            confidence=self.confidence,
            top2_candidates=[CandidateScore(self.category_id, self.confidence, False)],
            all_probabilities={self.category_id: self.confidence},
            urgency="MEDIUM",
            urgency_confidence=0.90,
            sentiment="CALM",
            affected_scope="INDIVIDUAL",
            missing_critical_info=False,
            missing_info_prob=0.10,
            contains_pii=False,
            contains_pii_prob=0.05,
            model="stub",
            latency_ms=1.0,
            input_tokens=20,
        )


def _settings(tmp_path: Path, *, e03: bool = True) -> Settings:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return Settings(
        xkiro_api_key="",
        xkiro_base_url="",
        xkiro_model="",
        gemini_api_key="",
        decision_backend="laya",
        laya_model=None,
        laya_device="cpu",
        laya_preload=False,
        laya_serve_url="",
        laya_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_host="",
        embedding_model="local",
        voice_stt_model="",
        officer_api_token=OFFICER_TOKEN,
        officer_tokens={"duty_officer": OFFICER_TOKEN},
        confidence_threshold=0.80,
        top2_sensitive_floor=0.15,
        rag_sim_floor=0.35,
        grounding_floor=0.35,
        dup_sim_cutoff=0.85,
        dup_cross_area_cutoff=0.92,
        pii_prob_floor=0.60,
        missing_info_threshold=0.70,
        sla_open_load_floor=0.35,
        csv_dir=_resolve_csv_dir(),
        db_path=tmp_path / "e03.db",
        database_url="",
        qdrant_url="",
        enable_ext_03_dept_dependencies=e03,
    )


def _seed_and_create_ticket(tmp_path: Path, *, e03: bool = True):
    settings = _settings(tmp_path, e03=e03)
    seed_db = GrievanceDB(settings.db_path, embedder=EmbeddingProvider(model="local"))
    seed_db.seed_from_csvs(settings.csv_dir)
    cats = seed_db.get_categories()
    dept_ids = [
        str(r["department_id"])
        for r in seed_db.conn.execute(
            "SELECT department_id FROM departments ORDER BY department_id LIMIT 3"
        ).fetchall()
    ]
    routine = next(c for c in cats if not c["sensitive"] and not c["identity_hiding"])
    seed_db.close()

    app = create_app(settings=settings, decision_engine_override=_StubEngine(routine["category_id"]))
    client = app.test_client()
    res = client.post(
        "/api/grievances",
        json={
            "raw_text": "Main pipe burst and road damaged near bus stand.",
            "normalized_english": "Main pipe burst and road damaged near bus stand.",
            "language": "en",
            "broad_location_taluka": "Nanded",
            "broad_location_locality": "Bus Stand",
        },
    )
    assert res.status_code == 201
    gid = res.get_json()["grievance_id"]
    return app, client, gid, dept_ids


def test_e03_disabled_by_default_returns_404(tmp_path: Path) -> None:
    _, client, gid, _ = _seed_and_create_ticket(tmp_path, e03=False)
    unauth = client.get(f"/api/operations/grievances/{gid}/tasks")
    assert unauth.status_code == 401
    r = client.get(f"/api/operations/grievances/{gid}/tasks", headers=OFFICER_HEADERS)
    assert r.status_code == 404


def test_e03_dependency_blocking_and_auto_unblock(tmp_path: Path) -> None:
    _, client, gid, depts = _seed_and_create_ticket(tmp_path, e03=True)
    d1, d2 = depts[0], depts[1]

    pipe_res = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Pipe repair", "department_id": d1, "required": True},
    )
    assert pipe_res.status_code == 201
    pipe = pipe_res.get_json()
    assert pipe["status"] == "OPEN"

    road_res = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={
            "title": "Road repair",
            "department_id": d2,
            "required": True,
            "depends_on": [pipe["task_id"]],
        },
    )
    assert road_res.status_code == 201
    road = road_res.get_json()
    assert road["status"] == "BLOCKED"

    # Cannot start or finish road repair while pipe repair is unfinished.
    blocked_start = client.patch(
        f"/api/operations/tasks/{road['task_id']}/status",
        headers=OFFICER_HEADERS,
        json={"status": "IN_PROGRESS"},
    )
    assert blocked_start.status_code == 409

    # Finishing pipe repair auto-unblocks road repair.
    done_pipe = client.patch(
        f"/api/operations/tasks/{pipe['task_id']}/status",
        headers=OFFICER_HEADERS,
        json={"status": "DONE"},
    )
    assert done_pipe.status_code == 200
    assert road["task_id"] in done_pipe.get_json()["unblocked_task_ids"]

    done_road = client.patch(
        f"/api/operations/tasks/{road['task_id']}/status",
        headers=OFFICER_HEADERS,
        json={"status": "DONE"},
    )
    assert done_road.status_code == 200
    assert done_road.get_json()["status"] == "DONE"


def test_e03_circular_dependencies_rejected(tmp_path: Path) -> None:
    _, client, gid, depts = _seed_and_create_ticket(tmp_path, e03=True)
    d1 = depts[0]
    a = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Task A", "department_id": d1},
    ).get_json()
    b = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Task B", "department_id": d1, "depends_on": [a["task_id"]]},
    ).get_json()
    c = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Task C", "department_id": d1, "depends_on": [b["task_id"]]},
    ).get_json()

    # Self-cycle A -> A
    r_self = client.put(
        f"/api/operations/tasks/{a['task_id']}/dependencies",
        headers=OFFICER_HEADERS,
        json={"depends_on": [a["task_id"]]},
    )
    assert r_self.status_code == 400
    assert "circular" in r_self.get_json()["error"].lower()

    # 2-cycle A -> B -> A
    r_two = client.put(
        f"/api/operations/tasks/{a['task_id']}/dependencies",
        headers=OFFICER_HEADERS,
        json={"depends_on": [b["task_id"]]},
    )
    assert r_two.status_code == 400
    assert "circular" in r_two.get_json()["error"].lower()

    # 3-cycle A -> C -> B -> A
    r_three = client.put(
        f"/api/operations/tasks/{a['task_id']}/dependencies",
        headers=OFFICER_HEADERS,
        json={"depends_on": [c["task_id"]]},
    )
    assert r_three.status_code == 400
    assert "circular" in r_three.get_json()["error"].lower()


def test_e03_can_close_blocks_officer_and_citizen_until_required_done(tmp_path: Path) -> None:
    app, client, gid, depts = _seed_and_create_ticket(tmp_path, e03=True)
    db = app.extensions["axiom_ext_ctx"].db
    d1 = depts[0]

    req_task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Required repair", "department_id": d1, "required": True},
    ).get_json()
    client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Optional cleanup", "department_id": d1, "required": False},
    )

    with pytest.raises(ValueError, match=req_task["task_id"]):
        db.officer_update_status(gid, "Resolved", "Trying to close early")

    # Citizen confirm_grievance requires Pending Citizen Confirmation or Resolved, so set it up
    db.conn.execute("UPDATE grievances SET status = 'Pending Citizen Confirmation' WHERE grievance_id = ?", (gid,))
    db.conn.commit()
    with pytest.raises(ValueError, match=req_task["task_id"]):
        db.confirm_grievance(gid)

    # Complete required task; optional task stays OPEN.
    r_done = client.patch(
        f"/api/operations/tasks/{req_task['task_id']}/status",
        headers=OFFICER_HEADERS,
        json={"status": "DONE"},
    )
    assert r_done.status_code == 200

    # Officer can now resolve (optional task does not block).
    updated = db.officer_update_status(gid, "Resolved", "Required repair verified")
    assert updated is not None
    assert updated["status"] == "Resolved"


def test_e03_aba_loop_breaker_freezes_and_escalates(tmp_path: Path) -> None:
    app, client, gid, depts = _seed_and_create_ticket(tmp_path, e03=True)
    db = app.extensions["axiom_ext_ctx"].db
    d_a, d_b = depts[0], depts[1]

    task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Drain inspection", "department_id": d_a, "required": True},
    ).get_json()

    # A -> B (no progress): allowed
    tr1 = client.post(
        f"/api/operations/tasks/{task['task_id']}/transfer",
        headers=OFFICER_HEADERS,
        json={"to_department_id": d_b, "progress_made": False, "reason": "Not our jurisdiction"},
    )
    assert tr1.status_code == 200
    assert tr1.get_json()["loop_detected"] is False
    assert tr1.get_json()["task"]["department_id"] == d_b

    # B -> A (no progress): loop detected -> FROZEN + escalated to senior_supervisor
    tr2 = client.post(
        f"/api/operations/tasks/{task['task_id']}/transfer",
        headers=OFFICER_HEADERS,
        json={"to_department_id": d_a, "progress_made": False, "reason": "Send back to dept A"},
    )
    assert tr2.status_code == 200
    body2 = tr2.get_json()
    assert body2["loop_detected"] is True
    assert body2["escalated_to"] == "senior_supervisor"
    assert body2["task"]["status"] == "FROZEN"
    assert body2["task"]["escalated_to"] == "senior_supervisor"

    # Further transfer refused while FROZEN.
    tr3 = client.post(
        f"/api/operations/tasks/{task['task_id']}/transfer",
        headers=OFFICER_HEADERS,
        json={"to_department_id": d_b, "progress_made": False},
    )
    assert tr3.status_code == 409

    # Audit log and notification recorded.
    detail = db.get_grievance(gid)
    assert any(a["action"] == "E03_LOOP_BREAKER_FROZEN" for a in detail["audit_logs"])
    assert any("frozen" in n["message"].lower() for n in detail["notifications"])


def test_e03_progress_resets_loop_breaker_streak(tmp_path: Path) -> None:
    _, client, gid, depts = _seed_and_create_ticket(tmp_path, e03=True)
    d_a, d_b = depts[0], depts[1]
    task = client.post(
        f"/api/operations/grievances/{gid}/tasks",
        headers=OFFICER_HEADERS,
        json={"title": "Valve check", "department_id": d_a},
    ).get_json()

    tr1 = client.post(
        f"/api/operations/tasks/{task['task_id']}/transfer",
        headers=OFFICER_HEADERS,
        json={"to_department_id": d_b, "progress_made": True, "reason": "Pressure tested"},
    )
    assert tr1.status_code == 200
    assert tr1.get_json()["loop_detected"] is False

    tr2 = client.post(
        f"/api/operations/tasks/{task['task_id']}/transfer",
        headers=OFFICER_HEADERS,
        json={"to_department_id": d_a, "progress_made": False, "reason": "Back for resurfacing"},
    )
    assert tr2.status_code == 200
    assert tr2.get_json()["loop_detected"] is False
    assert tr2.get_json()["task"]["status"] == "OPEN"


def test_e03_d10_reassign_emits_work_order_and_notification(tmp_path: Path) -> None:
    app, client, gid, depts = _seed_and_create_ticket(tmp_path, e03=True)
    db = app.extensions["axiom_ext_ctx"].db
    target_dept = depts[2]

    before_wos = [w for w in db.list_work_orders() if w["grievance_id"] == gid]
    before_ntfs = len(db.get_grievance(gid)["notifications"])

    r = client.patch(
        f"/api/grievances/{gid}/assign",
        headers=OFFICER_HEADERS,
        json={"department_id": target_dept, "assignee": "Field Engineer X"},
    )
    assert r.status_code == 200

    after_wos = [w for w in db.list_work_orders() if w["grievance_id"] == gid]
    assert len(after_wos) == len(before_wos) + 1
    assert any(w["event_type"] == "REASSIGNED" and w["department_id"] == target_dept for w in after_wos)
    after_ntfs = db.get_grievance(gid)["notifications"]
    assert len(after_ntfs) == before_ntfs + 1
    assert any("reassigned" in n["message"].lower() for n in after_ntfs)
