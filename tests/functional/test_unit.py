import csv, math, shutil
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import pytest
from conftest import CSV, mk, n, decision, FakeEmbedder
from demo_zero.db import GrievanceDB, SLAStats, InvalidStatusTransitionError, is_same_area
from demo_zero.decision import CandidateScore
from demo_zero.embeddings import EmbeddingProvider, cosine_similarity
from demo_zero.policy import scrub_pii, evaluate_policy_gate, compute_holistic_priority, assess_sla_risk, screen_sensitive_terms

rows = lambda f: list(csv.DictReader(open(CSV / f, encoding="utf-8-sig")))
# ---------- 7.1 CSV
def test_U_CSV_01_master_values_match(db):
    for r in rows("grievance_category_master.csv"):
        c = db.get_category(r["category_id"])
        assert (c["responsible_department_id"], c["sla_days"], c["default_assignee"]) == (r["responsible_department_id"], int(r["sla_days"]), r["default_assignee"])
        assert [bool(c[k]) for k in ("sensitive", "identity_hiding", "auto_resolution_allowed")] == [r[k] == "True" for k in ("sensitive", "identity_hiding", "auto_resolution_allowed")]
def test_U_CSV_02_counts_and_repeat_seed(anydb):
    assert anydb.seed_from_csvs(CSV)["cached"] == 1
    assert [anydb.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE {t[:-1] if t != 'categories' else 'category'}_id != 'SYS-TRIAGE'").fetchone()[0] for t in ("departments", "categories", "grievances")] == [20, 30, 800]
def test_U_CSV_03_force_reseed_with_missing_file_keeps_data(db, tmp_path):
    bad = tmp_path / "bad"; bad.mkdir(); shutil.copy(CSV / "department_directory.csv", bad)
    with pytest.raises(Exception): db.seed_from_csvs(bad, force=True)
    db.conn.rollback(); assert db.conn.execute("SELECT COUNT(*) FROM grievances").fetchone()[0] == 800
def test_U_CSV_04_nonpositive_sla_rejected(tmp_path):
    for f in CSV.glob("*.csv"): shutil.copy(f, tmp_path)
    p = tmp_path / "grievance_category_master.csv"; t = p.read_text("utf-8-sig"); r = t.splitlines()
    r[1] = r[1].replace(",5,False,False", ",0,False,False"); p.write_text("\n".join(r), "utf-8-sig")
    d = GrievanceDB(tmp_path / "x.db", embedder=FakeEmbedder())
    with pytest.raises(Exception): d.seed_from_csvs(tmp_path)
def test_U_CSV_05_devanagari_roundtrip(anydb):
    s = mk(anydb, text="भोकर स्टेशन रोडवरील पथदिवा बंद आहे."); assert anydb.get_grievance(s["grievance_id"])["masked_text"].startswith("भोकर")
# ---------- 7.2 privacy
@pytest.mark.parametrize("raw,leak", [("call me 9876543210", "9876543210"), ("+91 9876543210", "9876543210"), ("मोबाईल ९८७६५४३२१०", "९८७६५४३२१०"), ("a.b@example.com", "example.com"),
    ("1234 5678 9012", "5678"), ("MH-26-AB-1234", "1234"), ("My name is Ayaka Sato", "Sato"), ("माझे नाव रमेश पाटील आहे", "पाटील"), ("Flat no. B-204", "204"), ("मेरा नाम सुनीता है", "सुनीता")])
def test_U_PII_01_supported_formats(raw, leak): assert leak not in scrub_pii(raw)
@pytest.mark.parametrize("raw,leak", [("phone 98765 43210", "43210"), ("phone 98765-43210", "43210"), ("घर क्रमांक १२३ मध्ये", "१२३"), ("My neighbour Suresh Kale follows me", "Suresh")])
def test_U_PII_02_common_formats_missed(raw, leak): assert leak not in scrub_pii(raw)
@pytest.mark.parametrize("raw,keep", [("I am not getting water for three days", "not getting"), ("I am facing sewage overflow", "sewage"), ("The class room is flooded", "room is"), ("The door broken at Bhokar school", "broken"),
    ("श्रीनगर भागात पाणी नाही", "श्रीनगर"), ("House collapsed near Loha", "collapsed"), ("Water leaking near Station Road, Bhokar", "Station Road, Bhokar")])
def test_U_PII_03_meaning_preserved(raw, keep): assert keep in scrub_pii(raw)
# ---------- 7.3 priority
@pytest.mark.parametrize("a,exp", [(("LOW", "LOW", "INDIVIDUAL"), "LOW"), (("LOW", "HIGH", "INDIVIDUAL"), "HIGH"), (("MEDIUM", "MEDIUM", "LOCALITY_OR_CAMPUS"), "HIGH"), (("CRITICAL", "LOW", "INDIVIDUAL"), "CRITICAL"), (("HIGH", "CRITICAL", "LOCALITY_OR_CAMPUS"), "CRITICAL")])
def test_U_PRI_01(a, exp): assert compute_holistic_priority(*a) == exp
@pytest.mark.parametrize("t", ["women are being harassed", "sexual abuse", "someone threatened me", "छेडछाड होते", "लाच मागितली", "exposed wire", "chedchad kartat"])
def test_U_TERM_01_screen_hits(t): assert screen_sensitive_terms(t)
@pytest.mark.parametrize("t", ["a man follows girls outside the hostel every night", "officer demanded money to pass my file", "ragging in hostel", "छेड़छाड़ हो रही है", "रिश्वत मांगी"])
def test_U_TERM_02_screen_paraphrase_and_hindi(t): assert screen_sensitive_terms(t)
# ---------- 7.4 policy
CAT = dict(category_id="X1", sensitive=0, identity_hiding=0, auto_resolution_allowed=1, policy_note="note")
G = lambda s=.9, **k: [dict(dict(grievance_id="GRV-1", category_id="X1", sensitive=0, identity_hiding=0, similarity=round(s, 3), similarity_raw=s, resolution_text="Fixed."), **k)]
def gate(cat=None, prec=None, sens=(), st="OK", **k): 
    t = k.pop("term", False); return evaluate_policy_gate(dict(CAT, **(cat or {})), decision("X1", **k), G() if prec is None else prec, sensitive_precedents=list(sens), sensitive_retrieval_status=st, has_sensitive_term_hit=t)
def test_U_POL_00_eligible(): assert gate()[0] == "AUTO_RESOLVED"
RULES = dict(sensitive=(dict(cat=dict(sensitive=1)), "SENSITIVE_FLAG"), hiding=(dict(cat=dict(identity_hiding=1)), "IDENTITY_HIDING"), disabled=(dict(cat=dict(auto_resolution_allowed=0)), "AUTO_RES_DISABLED"),
  conf=(dict(conf=.5), "LOW_CONFIDENCE"), critical=(dict(urgency="CRITICAL"), "CRITICAL_OR_WIDE"), wide=(dict(scope="LOCALITY_OR_CAMPUS"), "CRITICAL_OR_WIDE"), pii=(dict(pii=.9), "PII_REVIEW"), missing=(dict(miss=.9), "MISSING_INFO"),
  term=(dict(term=True), "MULTILINGUAL_TERM"), top2=(dict(top2=[CandidateScore("X1", .8, False), CandidateScore("S", .2, True)]), "SENSITIVE_NEIGHBOR"), rag=(dict(sens=G(.9, sensitive=1)), "RAG_SENSITIVE"), noground=(dict(prec=[]), "NO_GROUNDING"),
  failed=(dict(st="FAILED"), "SENSITIVE_RETRIEVAL_FAILED"), incomplete=(dict(st="INCOMPLETE"), "SENSITIVE_RETRIEVAL_INCOMPLETE"), unknown=(dict(st="???"), "SENSITIVE_RETRIEVAL_UNAVAILABLE"))
@pytest.mark.parametrize("k", RULES)
def test_U_POL_01_each_rule_alone(k):
    kw, tag = RULES[k]; d, why, _ = gate(**kw); assert d == "HUMAN_REVIEW" and len(why) == 1 and why[0].startswith(tag)
@pytest.mark.parametrize("kw,exp", [(dict(conf=.7999), 0), (dict(conf=.80), 1), (dict(conf=.8001), 1), (dict(prec=G(.7499)), 0), (dict(prec=G(.75)), 1), (dict(prec=G(.7501)), 1), (dict(sens=G(.7999, sensitive=1)), 1), (dict(sens=G(.80, sensitive=1)), 0), (dict(sens=G(.8001, sensitive=1)), 0),
  (dict(top2=[CandidateScore("X1", .8, False), CandidateScore("S", .1499, True)]), 1), (dict(top2=[CandidateScore("X1", .8, False), CandidateScore("S", .15, True)]), 0), (dict(top2=[CandidateScore("X1", .8, False), CandidateScore("S", .1501, True)]), 0), (dict(pii=.5499), 1), (dict(pii=.55), 0), (dict(pii=.5501), 0), (dict(miss=.5499), 1), (dict(miss=.55), 0), (dict(miss=.5501), 0)])
def test_U_POL_02_boundaries(kw, exp): assert gate(**kw)[0] == ("AUTO_RESOLVED" if exp else "HUMAN_REVIEW")
def test_U_POL_03_all_rule_pairs():
    ks = list(RULES)
    for i, a in enumerate(ks):
        for b in ks[i + 1:]:
            A, B = RULES[a][0], RULES[b][0]; kw = {**A, **B}
            if "cat" in A and "cat" in B: kw["cat"] = {**A["cat"], **B["cat"]}
            assert gate(**kw)[0] == "HUMAN_REVIEW", (a, b)
def test_U_POL_04_every_master_row(db):
    for c in db.get_categories():
        d, _, _ = evaluate_policy_gate(c, decision(c["category_id"]), G(category_id=c["category_id"]))
        assert d == ("HUMAN_REVIEW" if c["sensitive"] or c["identity_hiding"] or not c["auto_resolution_allowed"] else "AUTO_RESOLVED")
# ---------- 7.5 / 7.6 retrieval
def test_U_A1_01_rank_topk_exclusions(anydb):
    d = anydb; ids = {}
    for name, s in [("good90", .90), ("good85", .85), ("good80", .80), ("disputed", .99), ("invalid", .98), ("open", .97), ("template", .96), ("othercat", .95)]:
        d.embedder.sim[name] = s; g = mk(d, "C001" if name == "othercat" else "C009", name)["grievance_id"]; ids[name] = g
        if name != "open": d.officer_update_status(g, "Resolved", "Work order WO-1 dispatched" if name == "template" else "Lamp replaced")
    d.conn.execute("UPDATE grievances SET disputed=1 WHERE grievance_id=?", (ids["disputed"],)); d.conn.execute("UPDATE grievances SET precedent_invalidated=1 WHERE grievance_id=?", (ids["invalid"],))
    r = d.find_grounding_precedents("Q", "C009", top_k=3); assert [x["grievance_id"] for x in r] == [ids["good90"], ids["good85"], ids["good80"]]
    assert abs(r[0]["similarity_raw"] - .90) < 1e-5
def test_U_A1_02_zero_eligible(db):
    db.conn.execute("UPDATE grievances SET status='Submitted' WHERE category_id='C009'"); assert db.find_grounding_precedents("Q", "C009") == []
def test_U_A2_01_hidden_behind_routine(anydb):
    d = anydb
    for i in range(30): d.embedder.sim[f"r{i}"] = .97; mk(d, "C009", f"r{i}")
    d.embedder.sim["s"] = .85; g = mk(d, "C017", "s")["grievance_id"]; d.conn.execute("UPDATE grievances SET disputed=1, precedent_invalidated=1 WHERE grievance_id=?", (g,))
    r = d.find_sensitive_precedents("Q"); assert r["status"] == "OK" and [m["grievance_id"] for m in r["matches"]] == [g] and r["matches"][0]["raw_text"].startswith("[MASKED")
def test_U_A2_02_zero_incomplete_failed(db):
    db.ensure_embeddings(); r = db.find_sensitive_precedents("Q"); assert (r["status"], r["matches"]) == ("OK", [])
    db.conn.execute("DELETE FROM grievance_embeddings WHERE grievance_id=(SELECT grievance_id FROM grievances WHERE sensitive=1 LIMIT 1)")
    assert db.find_sensitive_precedents("Q", ensure_ready=False)["status"] == "INCOMPLETE"
    db.conn.execute("DROP TABLE grievance_embeddings"); assert db.find_sensitive_precedents("Q", ensure_ready=False, query_vec=[1.0], query_model="m")["status"] == "FAILED"
# ---------- 7.7 duplicates
@pytest.mark.parametrize("tal,loc,sim,exp", [("Bhokar", "Station Road", .7999, None), ("Bhokar", "Station Road", .8001, "SAME_AREA"), ("Loha", "Station Road", .85, None), ("Loha", "Station Road", .8999, None), ("Loha", "Station Road", .9001, "CROSS_AREA"), ("", "Station Road", .85, None), ("Bhokar", "", .85, None), ("Bhokar", "station  road.", .85, "SAME_AREA")])
def test_U_DUP_01_scope_threshold(db, tal, loc, sim, exp):
    db.embedder.sim["x"] = sim; mk(db, text="x"); r = db.find_duplicate_candidate("Q", "C009", tal, loc); assert (r and r["match_scope"]) == exp
@pytest.mark.parametrize("delta,exp", [(timedelta(days=6, hours=23, minutes=59), 1), (timedelta(days=7), 1), (timedelta(days=7, seconds=2), 0), (timedelta(seconds=-5), 0)])
def test_U_DUP_02_window(anydb, delta, exp):
    anydb.embedder.sim["x"] = .95; g = mk(anydb, text="x")["grievance_id"]; ref = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    anydb.conn.execute("UPDATE grievances SET submitted_at=? WHERE grievance_id=?", ((ref - delta).isoformat(), g)); assert bool(anydb.find_duplicate_candidate("Q", "C009", "Bhokar", "Station Road", reference_date=ref.isoformat())) == bool(exp)
def test_U_DUP_03_status_and_category(db):
    db.embedder.sim["x"] = .95; g = mk(db, text="x")["grievance_id"]; f = lambda c="C009": db.find_duplicate_candidate("Q", c, "Bhokar", "Station Road")
    assert f() and not f("C001"); db.officer_update_status(g, "Resolved", "ok"); assert not f(); db.dispute_grievance(g); assert f()
def test_U_DUP_04_both_locations_missing_not_same_area(): assert not is_same_area("", "", "", "")
# ---------- 7.8 embeddings
def test_U_EMB_01_cosine_edge(): assert cosine_similarity([], []) == 0 and cosine_similarity([1], [1, 0]) == 0 and abs(cosine_similarity([1, 0], [.6, .8]) - .6) < 1e-9
def test_U_EMB_02_ngram_dim_and_empty():
    e = EmbeddingProvider(model="local"); v, m = e.embed_one_with_model("abc"); assert len(v) == 256 and m == "local-ngram-256" and abs(sum(x * x for x in v) - 1) < 1e-6 and not any(e.embed_one(""))
def test_U_EMB_03_model_isolation(db):
    db.embedder.sim["x"] = .95; mk(db, text="x"); db.embedder.model_name = "other-model"; r = db.find_duplicate_candidate("Q", "C009", "Bhokar", "Station Road", ensure_ready=False); assert r is None and db.last_duplicate_stats["skipped_missing_embedding"] == 1
# ---------- 7.9 SLA
def st(**k): return SLAStats(**dict(dict(tier="CATEGORY", sample_size=20, breach_rate=.1, p75_days=2.0), **k))
@pytest.mark.parametrize("s,rec,exp", [(st(), 0, "LOW"), (st(breach_rate=.5), 0, "MODERATE"), (st(breach_rate=.75, p75_days=7.5), 0, "HIGH"), (st(p75_days=12.0), 0, "HIGH"), (st(), 2, "LOW"), (st(), 3, "HIGH"), (st(sample_size=0), 0, "LOW"), (st(open_load_ratio=2.0), 0, "MODERATE")])
def test_U_SLA_01_tiers(s, rec, exp): a = assess_sla_risk(dict(sla_days=3), s, rec); assert a.risk_tier == exp and a.alert == (exp == "HIGH")
def test_U_SLA_02_stats_match_independent_calc(anydb):
    from datetime import date
    h = [r for r in rows("mock_grievance_history.csv") if r["category_id"] == "C008" and r["resolution_date"]]; du = sorted((date.fromisoformat(r["resolution_date"]) - date.fromisoformat(r["submission_date"])).days for r in h)
    s = anydb.compute_sla_stats("C008", "D003", 2); assert s.sample_size == len(du) and s.p75_days == du[math.ceil(.75 * len(du)) - 1] and s.breach_rate == round(sum(x > 2 for x in du) / len(du), 4)
def test_U_SLA_03_due_today_is_not_overdue(db):
    db.conn.execute("DELETE FROM grievances")  # list is capped at 200, so remove seeded overdue rows
    g = mk(db, "C009")["grievance_id"]; sla = db.get_category("C009")["sla_days"]; now = datetime.now(timezone.utc).date()
    db.conn.execute("UPDATE grievances SET submission_date=?, due_date=? WHERE grievance_id=?", ((now - timedelta(days=sla)).isoformat(), now.isoformat(), g)); assert g not in [t["grievance_id"] for t in db.list_overdue_tickets(limit=200)]
def test_U_SLA_04_recurrence_taluka_only(db):
    for i in range(3): mk(db, text=f"z{i}", loc="")
    assert db.count_recent_recurrence("C009", "Bhokar") == 3
def test_U_SLA_05_recurrence_same_name_other_taluka(db):
    for t in ("Bhokar", "Loha", "Mukhed"): mk(db, text=t, taluka=t)
    assert db.count_recent_recurrence("C009", "Station Road") == 1
def test_U_SLA_06_recurrence_not_inflated_by_one_incident(db):
    a = mk(db, text="a"); dup = dict(grievance_id=a["grievance_id"]); b = mk(db, text="b", dup=dup); mk(db, text="c", dup=dict(grievance_id=a["grievance_id"], incident_group_id=b["group_id"])); assert db.count_recent_recurrence("C009", "Station Road") == 1
def test_U_SLA_07_recurrence_ignores_old(db):
    for i in range(3): g = mk(db, text=f"o{i}")["grievance_id"]; db.conn.execute("UPDATE grievances SET submission_date='2024-01-01', submitted_at='2024-01-01T00:00:00+00:00', status='Closed' WHERE grievance_id=?", (g,))
    assert db.count_recent_recurrence("C009", "Station Road") == 0
# ---------- 7.10 lifecycle
def test_U_LIFE_01_flow_timestamps_audit(anydb):
    d = anydb; g = mk(d, dec="AUTO_RESOLVED")["grievance_id"]; r = d.get_grievance(g); assert r["status"] == "Pending Citizen Confirmation" and r["resolved_at"] is None
    r = d.dispute_grievance(g); assert (r["status"], r["review_queue"], r["resolved_at"], r["disputed"]) == ("In Progress", "HUMAN_REVIEW", None, 1)
    r = d.officer_update_status(g, "Resolved", "Lamp replaced"); assert r["resolved_at"] and r["resolution_date"]; r = d.confirm_grievance(g); assert r["status"] == "Closed" and len(r["audit_logs"]) == 4
@pytest.mark.parametrize("act", ["confirm_early", "confirm_twice", "dispute_twice", "bogus"])
def test_U_LIFE_02_invalid(db, act):
    g = mk(db, dec="AUTO_RESOLVED" if act != "confirm_early" else "HUMAN_REVIEW")["grievance_id"]
    if act == "confirm_twice": db.confirm_grievance(g)
    if act == "dispute_twice": db.dispute_grievance(g)
    k = n(db, "audit_logs", g), n(db, "work_orders", g)
    with pytest.raises((InvalidStatusTransitionError, ValueError)): {"confirm": lambda: db.confirm_grievance(g), "dispute": lambda: db.dispute_grievance(g), "bogus": lambda: db.officer_update_status(g, "Rejected", "x")}[act.split("_")[0]]()
    assert (n(db, "audit_logs", g), n(db, "work_orders", g)) == k
def test_U_LIFE_03_dispute_moves_ai_flags(db):
    g = mk(db, dec="AUTO_RESOLVED")["grievance_id"]; assert db.conn.execute("SELECT ai_auto_closed FROM grievances WHERE grievance_id=?", (g,)).fetchone()[0] == 0, "ai_auto_closed=1 stored though ticket is not closed"
