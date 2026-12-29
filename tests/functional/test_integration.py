import json, threading, urllib.error, shutil
from dataclasses import replace
import pytest
from conftest import CSV, App, OFF, PG, mk, n, decision, FakeEmbedder, Stub
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore
from demo_zero.intake import XKiroIntake
from demo_zero.observability import TraceRecorder
from demo_zero.pipeline import process_confirmed_grievance

J = lambda r: r.get_json()
def tick(app, r): return app.c.get(f"/api/grievances/{r['grievance_id']}", headers={"X-Ticket-Token": r["access_token"]})
# INT-01
def test_INT_01a_context_reaches_classifier(app):
    app.post("Streetlight is off", raw="पथदिवा बंद आहे"); s = app.stub.seen[-1]; assert all(x in s for x in ("Streetlight is off", "पथदिवा", "Station Road", "Bhokar"))
def _intake(content):
    x = XKiroIntake.__new__(XKiroIntake); x.model = "m"; x._use_native_gemini = False; x._gemini_client = None
    from types import SimpleNamespace as NS
    x.client = NS(chat=NS(completions=NS(create=lambda **k: (setattr(x, "sent", k), NS(choices=[NS(message=NS(content=content))]))[1]))); return x
def test_INT_01b_pii_not_sent_and_parsed():
    x = _intake('{"n":"Light off","l":"mr","t":"Bhokar","a":"Station Road","m":[]}'); r = x.parse("light off 9876543210"); assert "9876543210" not in json.dumps(x.sent["messages"]) and (r.broad_location_taluka, r.normalized_english) == ("Bhokar", "Light off")
def test_INT_01c_truncated_llm_json_is_flagged():
    r = _intake('{"n":"The streetlight near').parse("भोकर मधील पथदिवा बंद आहे"); assert r.normalized_english != "भोकर मधील पथदिवा बंद आहे" or r.missing_details, "truncated output silently returned untranslated with nothing flagged"
# INT-02
def test_INT_02_routing_every_category(app):
    for c in sorted(app.db.get_categories(), key=lambda r: bool(r["sensitive"])):
        o = J(app.post(f"Q route {c['category_id']}", cat=c["category_id"])); g = app.db.get_grievance(o["grievance_id"])
        assert (g["department_id"], g["assignee"], g["sla_days"]) == (c["responsible_department_id"], c["default_assignee"], c["sla_days"])
def test_INT_02b_invalid_category_keeps_complaint(app):
    r = app.post(cat="C999"); assert r.status_code == 201, f"HTTP {r.status_code}: complaint not saved for manual triage"
# INT-03/04
def test_INT_03_embedding_reused(app): app.ground(); app.emb.calls = 0; app.post(); assert app.emb.calls <= 2
def test_INT_04a_grounded_auto(app): app.ground(); o = J(app.post()); assert (o["decision"], o["status"]) == ("AUTO_RESOLVED", "Pending Citizen Confirmation")
def test_INT_04b_ungrounded_review(app): assert J(app.post())["decision"] == "HUMAN_REVIEW"
@pytest.mark.parametrize("how", ["sensitive", "FAILED", "INCOMPLETE"])
def test_INT_04c_sensitive_evidence_blocks(app, how, monkeypatch):
    app.ground()
    if how == "sensitive":
        t = app.db.conn.execute("SELECT normalized_text FROM grievances WHERE sensitive=1 LIMIT 1").fetchone()[0]; app.emb.sim[t] = .9; app.db.conn.execute("DELETE FROM grievance_embeddings"); app.db.ensure_embeddings()
    else: monkeypatch.setattr(app.db, "find_sensitive_precedents", lambda *a, **k: dict(status=how, matches=[], error="x", scored_count=0, eligible_count=1, missing_embedding_count=1))
    assert J(app.post())["decision"] == "HUMAN_REVIEW"
def test_INT_04d_grounding_cannot_override_sensitive(app): app.ground(); assert all(J(app.post(cat=c["category_id"]))["decision"] == "HUMAN_REVIEW" for c in app.db.get_categories() if c["sensitive"])
# INT-05
def three(app):
    a = J(app.post("Q one")); b = J(app.post("Q two")); g = app.db.get_grievance(b["grievance_id"])["incident_group_id"]; return a, b, g
def test_INT_05a_group_suggested_unique(app):
    a, b, g = three(app); assert a["grievance_id"] != b["grievance_id"] and a["access_token"] != b["access_token"]; it = J(app.c.get("/api/console/groups", headers=OFF))["items"][0]; assert it["status"] == "SUGGESTED" and set(it["member_ids"]) == {a["grievance_id"], b["grievance_id"]}
def test_INT_05b_new_member_of_approved_group_needs_review(app):
    a, b, g = three(app); app.c.patch(f"/api/groups/{g}", json={"action": "APPROVE"}, headers=OFF); c = J(app.post("Q three", taluka="Loha")); r = app.db.get_grievance(c["grievance_id"])
    assert not (r["incident_group_id"] == g and r["group_status"] == "APPROVED"), "cross-taluka newcomer silently joined APPROVED group"
def test_INT_05c_fanout_consistent_status(app):
    a, b, g = three(app); app.c.patch(f"/api/groups/{g}", json={"action": "APPROVE"}, headers=OFF); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved", "resolution_text": "Lamp fixed"}, headers=OFF)
    t = J(tick(app, b)); told = any("Resolved" in m["message"] for m in t["notifications"]); assert told; assert t["status"] == "Resolved", f"citizen B told Resolved but ticket status is {t['status']}"
def test_INT_05d_fanout_no_pii_leak(app):
    a, b, g = three(app); app.c.patch(f"/api/groups/{g}", json={"action": "APPROVE"}, headers=OFF); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved", "resolution_text": "Met resident on 9876543210"}, headers=OFF)
    assert "9876543210" not in json.dumps(J(tick(app, b)))
def test_INT_05e_split_and_no_fanout(app):
    a, b, g = three(app); app.c.patch(f"/api/groups/{g}", json={"action": "SPLIT"}, headers=OFF); k = n(app.db, "notifications", b["grievance_id"]); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved"}, headers=OFF); assert n(app.db, "notifications", b["grievance_id"]) == k and app.db.get_grievance(b["grievance_id"])
def test_INT_05f_unknown_group_action_rejected(app):
    a, b, g = three(app); r = app.c.patch(f"/api/groups/{g}", json={"action": "APROVE"}, headers=OFF); assert r.status_code == 400, f"HTTP {r.status_code} -> {J(r)}"
def test_INT_05g_dispute_grouped_leaves_peer(app):
    a, b, g = three(app); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved"}, headers=OFF); app.c.post(f"/api/grievances/{a['grievance_id']}/dispute", json={}, headers={"X-Ticket-Token": a["access_token"]}); assert app.db.get_grievance(b["grievance_id"])["disputed"] == 0
# INT-06
@pytest.mark.parametrize("auto", [True, False])
def test_INT_06a_side_effects_once(app, auto):
    if auto: app.ground()
    g = J(app.post())["grievance_id"]; assert [n(app.db, t, g) for t in ("work_orders", "notifications", "audit_logs")] == [1, 1, 1]
def test_INT_06b_officer_resolution_notifies_citizen(app):
    a = J(app.post()); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved", "resolution_text": "Lamp fixed"}, headers=OFF); assert len(J(tick(app, a))["notifications"]) == 2, "no notification for ungrouped resolution"
def test_INT_06c_reassign_dispatches_and_notifies(app):
    a = J(app.post()); app.c.patch(f"/api/grievances/{a['grievance_id']}/assign", json={"department_id": "D002"}, headers=OFF); assert app.db.conn.execute("SELECT COUNT(*) FROM work_orders WHERE grievance_id=? AND department_id='D002'", (a["grievance_id"],)).fetchone()[0] == 1
def test_INT_06d_reassign_updates_assignee(app):
    a = J(app.post()); g = J(app.c.patch(f"/api/grievances/{a['grievance_id']}/assign", json={"department_id": "D002"}, headers=OFF)); assert "Water" in g["assignee"], f"dept D002 but assignee {g['assignee']}"
def test_INT_06e_dispute_notifies(app):
    app.ground(); a = J(app.post()); r = app.c.post(f"/api/grievances/{a['grievance_id']}/dispute", json={}, headers={"X-Ticket-Token": a["access_token"]}); assert n(app.db, "work_orders", a["grievance_id"]) == 2; assert len(J(r)["notifications"]) == 2, "no reopen acknowledgement"
def test_INT_06f_empty_status_body_rejected(app):
    a = J(app.post()); r = app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={}, headers=OFF); assert r.status_code == 400, f"empty body changed status to {J(r).get('status')}"
def test_INT_06g_work_order_unknown_ticket(app): assert app.c.post("/api/work-orders", json={"grievance_id": "GRV-99999", "department_id": "D001"}, headers=OFF).status_code == 404
def test_INT_06h_high_risk_escalates(app):
    a = J(app.post(cat="C012")); g = app.db.get_grievance(a["grievance_id"]); assert g["sla_alert"] == 1 and app.db.list_work_orders(event_type="ESCALATION")[0]["grievance_id"] == a["grievance_id"]
def test_INT_06i_open_case_near_deadline_gets_alert_later(app):
    a = J(app.post(cat="C009")); gid = a["grievance_id"]; app.db.conn.execute("UPDATE grievances SET sla_alert=0, sla_risk_tier='LOW', submission_date=date('now','-20 day'), submitted_at=datetime('now','-20 day') WHERE grievance_id=?", (gid,)); app.db.conn.commit()
    for u in ("/api/queue", "/api/console/summary", "/api/console/overdue"): app.c.get(u, headers=OFF)
    assert app.db.get_grievance(gid)["sla_alert"] == 1, "nothing re-evaluates open cases: 20 days old, still LOW / no alert"
# INT-07
def _pg():
    import psycopg, uuid
    if not PG: pytest.skip("BLOCKED")
    nme = "ft_" + uuid.uuid4().hex[:10]
    with psycopg.connect(PG, autocommit=True) as c: c.execute(f"CREATE DATABASE {nme}")
    return PG.rsplit("/", 1)[0] + "/" + nme
def test_INT_07a_failed_write_leaves_nothing(app):
    app.db.conn.execute("CREATE TRIGGER boom BEFORE INSERT ON audit_logs WHEN NEW.actor='AI_SYSTEM' BEGIN SELECT RAISE(ABORT,'disk'); END"); app.db.conn.commit(); r = app.post(); assert r.status_code == 500
    app.db.conn.execute("DROP TRIGGER boom"); app.post("Later one"); k = app.db.conn.execute("SELECT COUNT(*) FROM grievances WHERE data_origin='LIVE_DEMO'").fetchone()[0]; assert k == 1, f"{k} tickets persisted; failed submission was committed by the next request"
def test_INT_07b_pg_recovers_after_failed_statement(tmp_path, monkeypatch):
    a = App(tmp_path, monkeypatch, url=_pg()); assert a.post().status_code == 201; o = a.db.find_duplicate_candidate; monkeypatch.setattr(a.db, "find_duplicate_candidate", lambda *x, **k: a.db.conn.execute("SELECT * FROM no_such_table"))
    assert a.post().status_code == 500; monkeypatch.setattr(a.db, "find_duplicate_candidate", o); r = a.c.get("/api/categories"); assert r.status_code == 200, "every DB endpoint returns 500 until restart after one SQL error"
def test_INT_07c_pg_recovers_after_disconnect(tmp_path, monkeypatch):
    a = App(tmp_path, monkeypatch, url=_pg()); assert a.c.get("/api/categories").status_code == 200; import psycopg
    with psycopg.connect(PG, autocommit=True) as c: c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (a.settings.database_url.rsplit("/", 1)[1],))
    a.c.get("/api/categories"); assert a.c.get("/api/categories").status_code == 200, "no reconnect after DB connection drop"
def test_INT_07d_pg_full_flow(tmp_path, monkeypatch):
    a = App(tmp_path, monkeypatch, url=_pg()); a.ground(); o = J(a.post()); assert o["decision"] == "AUTO_RESOLVED"; h = {"X-Ticket-Token": o["access_token"]}; u = f"/api/grievances/{o['grievance_id']}"
    assert J(a.c.post(u + "/dispute", json={}, headers=h))["status"] == "In Progress"; assert J(a.c.patch(u + "/status", json={"status": "Resolved"}, headers=OFF))["status"] == "Resolved"; assert J(a.c.post(u + "/confirm", headers=h))["status"] == "Closed"; assert a.c.get("/api/console/summary").status_code == 200
def test_INT_07e_restart_preserves(tmp_path, monkeypatch):
    a = App(tmp_path, monkeypatch); o = J(a.post()); a.db.close(); b = App(tmp_path, monkeypatch); assert J(tick(b, o))["status"] == o["status"] and b.db.conn.execute("SELECT COUNT(*) FROM grievances").fetchone()[0] == 801
def test_INT_07f_concurrent_creation(app):
    out = []; app.stub.next = decision("C009")
    def go(i): out.append(app.flask.test_client().post("/api/grievances", json={"raw_text": f"c{i}"}, environ_base={"REMOTE_ADDR": f"9.9.9.{i}"}).get_json().get("grievance_id"))
    T = [threading.Thread(target=go, args=(i,)) for i in range(8)]; [t.start() for t in T]; [t.join() for t in T]; assert len(set(out)) == 8 and None not in out
def test_INT_07g_two_processes_same_db(tmp_path):
    a = GrievanceDB(tmp_path / "p.db", embedder=FakeEmbedder()); a.seed_from_csvs(CSV); b = GrievanceDB(tmp_path / "p.db", embedder=FakeEmbedder()); i, j = a.next_grievance_id(), b.next_grievance_id(); assert i != j, f"web and CLI both allocate {i}"
def test_INT_07h_resubmission_idempotent(app):
    h = {"Idempotency-Key": "k-1"}; b = {"raw_text": "same"}; r = [J(app.c.post("/api/grievances", json=b, headers=h))["grievance_id"] for _ in range(2)]; assert r[0] == r[1], "retry creates a second ticket (MISSING optional idempotency)"
def test_INT_07i_confirm_vs_officer_conflict(app):
    app.ground(); a = J(app.post()); h = {"X-Ticket-Token": a["access_token"]}; u = f"/api/grievances/{a['grievance_id']}"; assert app.c.post(u + "/confirm", headers=h).status_code == 200; assert app.c.patch(u + "/status", json={"status": "Resolved"}, headers=OFF).status_code == 409 and app.c.post(u + "/confirm", headers=h).status_code == 409
# INT-08/09
def test_INT_08_officer_view_has_required_fields(app):
    app.ground(); a = J(app.post()); q = J(app.c.get("/api/queue", headers=OFF))["items"][0]; assert all(k in q for k in ("ai_summary", "sentiment", "confidence", "policy_rule_applied", "incident_group_id", "sla_alert"))
def test_INT_09a_tokens(app):
    a = J(app.post("Q a")); b = J(app.post("Zed")); u = f"/api/grievances/{a['grievance_id']}"; c = app.c; assert [c.get(u).status_code, c.get(u, headers={"X-Ticket-Token": "bad"}).status_code, c.get(u, headers={"X-Ticket-Token": b["access_token"]}).status_code, c.get(u + "?token=" + a["access_token"]).status_code, tick(app, a).status_code] == [401, 401, 401, 401, 200]
@pytest.mark.parametrize("m,u", [("get", "/api/queue"), ("get", "/api/grievances"), ("get", "/api/grievances/history"), ("get", "/api/console/groups"), ("get", "/api/console/work-orders"), ("get", "/api/console/overdue"), ("get", "/api/audits"), ("get", "/api/audit-logs"), ("patch", "/api/grievances/GRV-00001/status"), ("patch", "/api/grievances/GRV-00001/assign"), ("patch", "/api/groups/GRP-0001"), ("post", "/api/work-orders"), ("post", "/api/bench")])
def test_INT_09b_officer_routes_401(app, m, u): assert getattr(app.c, m)(u, json={}).status_code == 401 if m != "get" else app.c.get(u).status_code == 401
def test_INT_09c_citizen_response_clean(app):
    app.ground(); a = app.post("Q a"); b = app.post("Q b"); s = json.dumps(J(b)) + json.dumps(J(tick(app, J(b)))); assert J(a)["grievance_id"] not in s and "langfuse" not in s and "GRP-" not in s and "audit_logs" not in s and "tok-priya" not in s and "access_token_hash" not in s
def test_INT_09d_precedent_officer_text_not_leaked(app):
    a = J(app.post("Q first", taluka="Loha")); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved", "resolution_text": "Repaired; owner Ramesh Patil 9876543210"}, headers=OFF)
    b = J(app.post("Q second")); assert b["decision"] == "AUTO_RESOLVED"; assert "9876543210" not in b["resolution_text"] and "Ramesh" not in b["resolution_text"], b["resolution_text"]
def test_INT_09e_identity_hidden_name_masked_for_officer(app):
    a = J(app.post("My neighbour Suresh Kale follows me home", cat="C017")); g = app.c.get(f"/api/grievances/{a['grievance_id']}", headers=OFF).get_data(as_text=True); assert "Suresh" not in g
def test_INT_09f_dispute_reason_scrubbed(app):
    app.ground(); a = J(app.post()); app.c.post(f"/api/grievances/{a['grievance_id']}/dispute", json={"reason": "call 9876543210"}, headers={"X-Ticket-Token": a["access_token"]}); s = json.dumps(app.db.list_recent_audits(5)) + json.dumps(app.db.list_work_orders()); assert "9876543210" not in s
def test_INT_09g_raw_pii_not_stored(app):
    a = J(app.post("Light off", raw="Light off call 9876543210")); assert "9876543210" not in app.db.conn.execute("SELECT raw_text FROM grievances WHERE grievance_id=?", (a["grievance_id"],)).fetchone()[0], "raw phone number stored unmasked at rest"
# INT-10
def test_INT_10a_audit_complete(app):
    app.ground(); a = J(app.post()); l = app.db.get_grievance(a["grievance_id"])["audit_logs"][0]; assert l["actor"] == "AI_SYSTEM" and l["model"] and l["confidence"] and l["timestamp"] and l["policy_rule"] and "Precedents=['GRV" in l["reasoning"] and "Decision=" in l["reasoning"] and l["action"] == "AUTO_DISPATCH"
def test_INT_10b_actors_distinct(app):
    app.ground(); a = J(app.post()); app.c.post(f"/api/grievances/{a['grievance_id']}/dispute", json={}, headers={"X-Ticket-Token": a["access_token"]}); app.c.patch(f"/api/grievances/{a['grievance_id']}/status", json={"status": "Resolved"}, headers=OFF); assert [x["actor"] for x in app.db.get_grievance(a["grievance_id"])["audit_logs"]] == ["HUMAN_OFFICER", "CITIZEN", "AI_SYSTEM"]
class FakeLF:
    def __init__(s): s.spans = []; s.t = 0
    def start_as_current_observation(s, **k):
        import contextlib, time
        @contextlib.contextmanager
        def cm(): t = time.perf_counter(); s.spans.append(k); yield; k["dur_ms"] = (time.perf_counter() - t) * 1e3
        return cm()
    def get_current_trace_id(s): return "a" * 32
    def get_trace_url(s, trace_id): return "http://x/" + trace_id
    def flush(s): pass
def _traced(app, slow=0):
    import time; t = TraceRecorder(app.settings); t.client = FakeLF(); st = Stub(); st.next = decision("C009"); ev = st.evaluate
    st.evaluate = lambda x: (time.sleep(slow), ev(x))[1]
    process_confirmed_grievance(db=app.db, decision_engine=st, settings=app.settings, tracer=t, raw_text="Q 9876543210", normalized_english="Q light", language="en", taluka="Bhokar", locality="Station Road", ai_summary="Q", intake_model="m", intake_ms=1, intake_channel="TEST"); return t.client.spans
def test_INT_10c_spans_present_masked(app):
    s = _traced(app); assert {"IntakeAgent", "SystemOneClassifier", "CaseMemoryRAG", "ClusterAndRiskEngine", "PolicyAgent", "ActionDispatcher"} <= {x["name"] for x in s} and "9876543210" not in json.dumps(s, default=str)
def test_INT_10d_span_duration_reflects_execution(app):
    s = [x for x in _traced(app, .05) if x["name"] == "SystemOneClassifier"][0]; assert s["dur_ms"] >= 40, f"classifier took 50 ms, span lasts {s['dur_ms']:.2f} ms (spans written after the run)"
# INT-11
def test_INT_11a_classifier_down_complaint_not_lost(app):
    app.stub.fail = urllib.error.URLError("refused"); r = app.post(); k = app.db.conn.execute("SELECT COUNT(*) FROM grievances WHERE data_origin='LIVE_DEMO'").fetchone()[0]; assert k == 1, f"HTTP {r.status_code}, {k} tickets saved for manual review"
def test_INT_11b_qdrant_down(app):
    from demo_zero.vector_store import QdrantVectorStore
    app.ground(); app.db.vector_store = QdrantVectorStore("http://127.0.0.1:9", timeout=.3); assert app.post().status_code == 201 and app.db.last_grounding_stats["qdrant_failed"]
def test_INT_11c_embedding_fallback_safe(tmp_path, monkeypatch):
    from demo_zero.embeddings import EmbeddingProvider
    e = EmbeddingProvider(model="baai/does-not-exist"); e._hf_failed = True; a = App(tmp_path, monkeypatch, emb=e); r = a.post("My certificate is delayed", cat="C013"); assert r.status_code == 201 and J(r)["decision"] == "HUMAN_REVIEW"
def test_INT_11d_tracing_down(app):
    t = TraceRecorder(app.settings)
    class B:
        def __getattr__(s, k): raise RuntimeError("down")
    t.client = B(); app.stub.next = decision("C009"); o = process_confirmed_grievance(db=app.db, decision_engine=app.stub, settings=app.settings, tracer=t, raw_text="Q", normalized_english="Q", language="en", taluka="", locality="", ai_summary="Q", intake_model="m", intake_ms=1, intake_channel="T"); assert o["saved"]["grievance_id"] and o["langfuse_trace_url"] is None
# errors
@pytest.mark.parametrize("b,code", [({"raw_text": ""}, 400), ({"raw_text": "   "}, 400), ({"raw_text": "x" * 2001}, 400), (["x"], 400), ({"raw_text": "x", "intake_ms": "abc"}, 201)])
def test_INT_12_input_validation(app, b, code): assert app.c.post("/api/grievances", json=b).status_code == code
def test_INT_14_college_pack(tmp_path, monkeypatch):
    import demo_zero, pathlib
    p = pathlib.Path(demo_zero.__file__).parents[2] / "tests/data/unseen_college_csvs"; a = App(tmp_path, monkeypatch, csv_dir=p)
    for c in sorted(a.db.get_categories(), key=lambda r: bool(r["sensitive"])):
        o = J(a.post(f"Q t {c['category_id']}", cat=c["category_id"])); assert o["department"]["department_id"] == c["responsible_department_id"]
        if c["sensitive"]: assert o["decision"] == "HUMAN_REVIEW"
