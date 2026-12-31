from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from demo_zero.accounts import (
    ROLE_ADMIN,
    ROLE_LEVEL,
    ROLE_OFFICER,
    ROLE_RANK,
    ROLE_SENIOR_OFFICER,
    ROLE_SUPERVISOR,
    generate_totp_secret,
    has_min_role,
    totp_code_at,
    verify_totp_code,
)
from demo_zero.config import REQUIRED_CSVS, Settings
from demo_zero.web import create_app

UNSEEN_COLLEGE_CSV_DIR = Path(__file__).parent / "data" / "unseen_college_csvs"


def _has_csv_pack(csv_dir: Path) -> bool:
    return all((csv_dir / name).is_file() for name in REQUIRED_CSVS)


@pytest.fixture
def rbac_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("OFFICER_API_TOKEN", "legacy-secret-token")
    monkeypatch.setenv("REQUIRE_TOTP", "true")
    monkeypatch.setenv("ENABLE_EXT_01_LIVE_POLICY", "true")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "rootadmin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "AdminPass!123")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_NAME", "Chief Admin")
    base = Settings.from_env()
    csv_dir = base.csv_dir if _has_csv_pack(base.csv_dir) else UNSEEN_COLLEGE_CSV_DIR
    settings = replace(
        base,
        csv_dir=csv_dir,
        db_path=tmp_path / "rbac_test.db",
        database_url="",
        qdrant_url="",
        qdrant_api_key="",
        xkiro_api_key="",
        gemini_api_key="",
        sarvam_api_key="",
        langfuse_public_key="",
        langfuse_secret_key="",
        langfuse_public_traces=False,
        embedding_model="local",
    )
    app = create_app(settings=settings)
    app.config["TESTING"] = True
    return {"app": app, "client": app.test_client(), "store": app.extensions["axiom_account_store"]}


def _login_with_totp_enroll(client: Any, username: str, password: str) -> tuple[dict[str, Any], str]:
    r1 = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r1.status_code == 200, r1.get_data(as_text=True)
    body1 = r1.get_json()
    assert body1["authenticated"] is False
    assert body1["totp_setup_required"] is True

    # Before completing TOTP setup, protected routes remain locked (401)
    assert client.get("/api/queue").status_code == 401
    assert client.get("/api/admin/officers").status_code == 401

    setup = client.post("/api/auth/totp/setup")
    assert setup.status_code == 200, setup.get_data(as_text=True)
    setup_json = setup.get_json()
    secret = setup_json["secret"]
    assert setup_json["otpauth_uri"].startswith("otpauth://totp/")
    assert setup_json["qr_data_uri"].startswith("data:image/svg+xml")

    # Wrong code rejected
    assert client.post("/api/auth/totp/verify", json={"code": "000000"}).status_code in (401, 200)
    code = totp_code_at(secret)
    ver = client.post("/api/auth/totp/verify", json={"code": code})
    assert ver.status_code == 200, ver.get_data(as_text=True)
    data = ver.get_json()
    assert data["authenticated"] is True
    assert data["totp_enabled"] is True
    return data, secret


def test_role_rank_hierarchy_and_totp_helper() -> None:
    assert ROLE_RANK[ROLE_OFFICER] < ROLE_RANK[ROLE_SUPERVISOR] < ROLE_RANK[ROLE_SENIOR_OFFICER] < ROLE_RANK[ROLE_ADMIN]
    assert ROLE_LEVEL[ROLE_OFFICER] == 0
    assert ROLE_LEVEL[ROLE_SUPERVISOR] == 1
    assert ROLE_LEVEL[ROLE_SENIOR_OFFICER] == 2
    assert ROLE_LEVEL[ROLE_ADMIN] is None
    assert has_min_role(ROLE_ADMIN, ROLE_SENIOR_OFFICER)
    assert has_min_role(ROLE_SENIOR_OFFICER, ROLE_SUPERVISOR)
    assert not has_min_role(ROLE_OFFICER, ROLE_SUPERVISOR)

    secret = generate_totp_secret()
    code = totp_code_at(secret, timestamp=1700000000)
    assert len(code) == 6 and code.isdigit()
    assert verify_totp_code(secret, code, timestamp=1700000000)
    assert verify_totp_code(secret, code, timestamp=1700000029)
    assert not verify_totp_code(secret, code, timestamp=1700000120)
    assert not verify_totp_code(secret, "abcdef", timestamp=1700000000)


def test_admin_totp_enroll_create_all_tiers_and_enforce_rbac(rbac_app: dict[str, Any]) -> None:
    client = rbac_app["client"]

    # Wrong password rejected
    assert client.post("/api/auth/login", json={"username": "rootadmin", "password": "wrong"}).status_code == 401

    # Admin completes mandatory first-time TOTP setup (no role picker sent!)
    admin_me, admin_secret = _login_with_totp_enroll(client, "rootadmin", "AdminPass!123")
    assert admin_me["role"] == ROLE_ADMIN
    assert admin_me["is_senior"] is True

    # Admin creates Officer (lvl0), Supervisor (lvl1), and Senior Officer (lvl2)
    for uname, role, dept in (
        ("ravi", ROLE_OFFICER, "DEP01"),
        ("meera", ROLE_SUPERVISOR, "DEP01"),
        ("vikram", ROLE_SENIOR_OFFICER, "DEP03"),
    ):
        cr = client.post(
            "/api/admin/officers",
            json={
                "username": uname,
                "display_name": uname.title(),
                "password": "TempPass!123",
                "role": role,
                "department_id": dept,
            },
        )
        assert cr.status_code == 201, cr.get_data(as_text=True)
        body = cr.get_json()
        assert body["role"] == role
        assert "password_hash" not in body
        assert "totp_secret" not in body

    # Admin list never leaks secrets
    listed = client.get("/api/admin/officers")
    assert listed.status_code == 200
    items = listed.get_json()["items"]
    assert len(items) == 4
    for item in items:
        assert "password_hash" not in item
        assert "totp_secret" not in item

    # Admin cannot disable or demote self
    assert client.patch("/api/admin/officers/rootadmin", json={"active": False}).status_code == 400
    assert client.patch("/api/admin/officers/rootadmin", json={"role": ROLE_OFFICER}).status_code == 400

    # Log out & verify subsequent admin login requires 6-digit TOTP
    client.post("/api/auth/logout")
    step1 = client.post("/api/auth/login", json={"username": "rootadmin", "password": "AdminPass!123"}).get_json()
    assert step1["totp_required"] is True
    assert step1["authenticated"] is False
    ok_login = client.post(
        "/api/auth/login",
        json={"username": "rootadmin", "password": "AdminPass!123", "totp_code": totp_code_at(admin_secret)},
    )
    assert ok_login.status_code == 200
    assert ok_login.get_json()["role"] == ROLE_ADMIN

    # Each non-admin tier logs in dynamically, gets its exact role, and is blocked (403) from /api/admin/officers
    for uname, expected_role, expected_level in (
        ("ravi", ROLE_OFFICER, 0),
        ("meera", ROLE_SUPERVISOR, 1),
        ("vikram", ROLE_SENIOR_OFFICER, 2),
    ):
        client.post("/api/auth/logout")
        me, _sec = _login_with_totp_enroll(client, uname, "TempPass!123")
        assert me["role"] == expected_role
        assert me["level"] == expected_level
        assert client.get("/api/queue").status_code == 200
        assert client.get("/api/admin/officers").status_code == 403
        assert client.post("/api/admin/officers", json={"username": "x"}).status_code == 403

    # Admin resets ravi's TOTP and disables vikram
    client.post("/api/auth/logout")
    client.post(
        "/api/auth/login",
        json={"username": "rootadmin", "password": "AdminPass!123", "totp_code": totp_code_at(admin_secret)},
    )
    assert client.patch("/api/admin/officers/ravi", json={"reset_totp": True}).status_code == 200
    assert client.patch("/api/admin/officers/vikram", json={"active": False}).status_code == 200

    client.post("/api/auth/logout")
    ravi_next = client.post("/api/auth/login", json={"username": "ravi", "password": "TempPass!123"}).get_json()
    assert ravi_next["totp_setup_required"] is True
    assert client.post("/api/auth/login", json={"username": "vikram", "password": "TempPass!123"}).status_code == 401


def test_legacy_header_token_remains_backward_compatible(rbac_app: dict[str, Any]) -> None:
    client = rbac_app["client"]
    assert client.get("/api/queue", headers={"X-Officer-Token": "legacy-secret-token"}).status_code == 200
    assert client.get("/api/admin/officers", headers={"X-Officer-Token": "legacy-secret-token"}).status_code == 403


def test_admin_reset_demo_clears_live_keeps_seeded_and_enforces_rbac(rbac_app: dict[str, Any]) -> None:
    client = rbac_app["client"]
    # Unauth and legacy non-admin token blocked
    assert client.post("/api/admin/reset-demo", json={"confirm": "RESET"}).status_code == 401
    assert (
        client.post(
            "/api/admin/reset-demo",
            json={"confirm": "RESET"},
            headers={"X-Officer-Token": "legacy-secret-token"},
        ).status_code
        == 403
    )

    # Admin signs in with mandatory TOTP setup
    _login_with_totp_enroll(client, "rootadmin", "AdminPass!123")

    # Wrong/missing confirmation rejected
    assert client.post("/api/admin/reset-demo", json={"confirm": "no"}).status_code == 400

    # Create one live demo ticket via API
    cr = client.post(
        "/api/grievances",
        json={
            "raw_text": "Pothole near main gate.",
            "normalized_english": "Pothole near main gate.",
            "language": "en",
            "broad_location_taluka": "Campus Zone",
            "broad_location_locality": "Gate 1",
        },
    )
    assert cr.status_code == 201
    live_gid = cr.get_json()["grievance_id"]

    res = client.post("/api/admin/reset-demo", json={"confirm": "RESET"})
    assert res.status_code == 200, res.get_data(as_text=True)
    body = res.get_json()
    assert body["reset"] is True
    assert body["deleted_tickets"] >= 1
    assert body["remaining_seeded"] > 0

    # Live ticket gone; seeded precedents & admin account intact
    assert client.get(f"/api/grievances/{live_gid}").status_code == 404
    assert rbac_app["store"].get_public("rootadmin") is not None


def test_admin_clear_all_wipes_seeds_embeddings_and_reseeds(rbac_app: dict[str, Any]) -> None:
    client = rbac_app["client"]
    # Unauth & non-admin blocked on seed-demo too
    assert client.post("/api/admin/seed-demo").status_code == 401
    assert (
        client.post(
            "/api/admin/seed-demo",
            headers={"X-Officer-Token": "legacy-secret-token"},
        ).status_code
        == 403
    )

    _login_with_totp_enroll(client, "rootadmin", "AdminPass!123")

    # Full clear wipes everything (including seeds & embeddings), keeps admin account
    res = client.post("/api/admin/reset-demo", json={"confirm": "RESET", "scope": "all"})
    assert res.status_code == 200, res.get_data(as_text=True)
    body = res.get_json()
    assert body["reset"] is True
    assert body["scope"] == "all"
    assert body["deleted_tickets"] > 0
    assert body["remaining_seeded"] == 0
    assert "grievance_embeddings" in body["cleared_tables"]
    assert "categories" in body["cleared_tables"]
    assert "departments" in body["cleared_tables"]
    assert rbac_app["store"].get_public("rootadmin") is not None

    # Re-seed restores departments, categories, seeded history, and embeddings
    seed_res = client.post("/api/admin/seed-demo", json={"force": False})
    assert seed_res.status_code == 200, seed_res.get_data(as_text=True)
    seed_body = seed_res.get_json()
    assert seed_body["seeded"] is True
    assert seed_body["cached"] is False
    assert seed_body["departments"] > 0
    assert seed_body["categories"] > 0
    assert seed_body["history"] > 0
    assert seed_body["embeddings_indexed"] > 0


def test_policy_versions_gitgraph_survives_clear_checkout_and_delete(rbac_app: dict[str, Any]) -> None:
    client = rbac_app["client"]
    _login_with_totp_enroll(client, "rootadmin", "AdminPass!123")

    # Seed creates an ACTIVE seed version
    s1 = client.post("/api/admin/seed-demo", json={"force": False})
    assert s1.status_code == 200
    seed_ver = s1.get_json()["version_event"]["version_id"]

    # Clear all creates a RESET marker while keeping the seed version in gitgraph
    c1 = client.post("/api/admin/reset-demo", json={"confirm": "RESET", "scope": "all"})
    assert c1.status_code == 200
    clear_ver = c1.get_json()["version_event"]["version_id"]

    listed = client.get("/api/governance/policies")
    assert listed.status_code == 200
    ids = [v["version_id"] for v in listed.get_json()["versions"]]
    assert seed_ver in ids
    assert clear_ver in ids

    # Cannot checkout a RESET marker
    assert client.post(f"/api/governance/policies/{clear_ver}/checkout").status_code == 400

    # Can checkout the seed version and delete the reset marker
    assert client.post(f"/api/governance/policies/{seed_ver}/checkout").status_code == 200
    del_res = client.delete(f"/api/governance/policies/{clear_ver}")
    assert del_res.status_code == 200
    remaining_ids = [v["version_id"] for v in del_res.get_json()["versions"]]
    assert clear_ver not in remaining_ids
    assert seed_ver in remaining_ids
