from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from demo_zero.config import Settings
from demo_zero.extensions.http import ExtensionAppContext
from demo_zero.web import create_app


def _make_app(tmp_path: Path):
    csv_dir = Settings.from_env().csv_dir
    if not (csv_dir / "grievance_category_master.csv").is_file():
        csv_dir = Path(__file__).parent / "data" / "unseen_college_csvs"
    settings = replace(
        Settings.from_env(),
        db_path=tmp_path / "ext_routes.db",
        csv_dir=csv_dir,
        database_url="",
        qdrant_url="",
        embedding_model="local",
        officer_api_token="ext-test-officer",
        officer_tokens={"alice": "ext-test-officer"},
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    return create_app(settings=settings, decision_engine_override=SimpleNamespace(MODEL_NAME="stub"))


def test_extension_blueprints_registered_and_auth_gated(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    ctx = app.extensions["axiom_ext_ctx"]
    assert isinstance(ctx, ExtensionAppContext)
    assert ctx.db is not None and ctx.lock is not None and ctx.registry is not None

    client = app.test_client()
    hdr = {"X-Officer-Token": "ext-test-officer"}

    expected = {
        "intelligence": {"E02": False, "E06": False},
        "governance": {"E01": False, "E07": False},
        "operations": {"E03": False, "E04": False, "E05": False},
    }
    for mod, expected_flags in expected.items():
        assert client.get(f"/api/{mod}/status").status_code == 401
        assert client.get(f"/api/{mod}/panel").status_code == 401

        st = client.get(f"/api/{mod}/status", headers=hdr)
        assert st.status_code == 200
        body = st.get_json()
        assert body["module"] == mod
        assert body["flags"] == expected_flags
        assert body["has_db"] is True and body["has_lock"] is True

        pn = client.get(f"/api/{mod}/panel", headers=hdr)
        assert pn.status_code == 200
        pbody = pn.get_json()
        assert pbody["module"] == mod and pbody["active"] is False and pbody["html"] == ""


def test_ui_contains_empty_extension_slots(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    client = app.test_client()

    idx = client.get("/")
    assert idx.status_code == 200
    idx_html = idx.get_data(as_text=True)
    assert 'id="ext-citizen-form-slot"' in idx_html
    assert 'id="ext-citizen-ticket-slot"' in idx_html

    con = client.get("/console")
    assert con.status_code == 200
    con_html = con.get_data(as_text=True)
    assert 'id="ext-officer-ticket-slot"' in con_html
    for mod in ("intelligence", "governance", "operations"):
        assert f'data-view="{mod}"' in con_html
        assert f'id="view-{mod}"' in con_html
        assert f'id="ext-slot-{mod}"' in con_html
