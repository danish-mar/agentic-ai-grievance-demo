"""Helpers for the functional tests. A failure not listed in known_failures.txt is a real problem."""
import csv, hashlib, math, os, uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

# Never let a developer's .env point these tests at a real database (load_dotenv keeps existing values).
os.environ["DATABASE_URL"] = ""
os.environ["QDRANT_URL"] = ""

import pytest
from demo_zero.config import Settings
from demo_zero.db import GrievanceDB
from demo_zero.decision import CandidateScore, DecisionResult
from demo_zero.policy import scrub_pii
import demo_zero.web as web

HERE = Path(__file__).parent
CSV = HERE.parent / "data" / "municipal_csvs"
PG = os.environ.get("FT_PG", "")
assert not PG or urlparse(PG).hostname in ("127.0.0.1", "localhost"), "FT_PG must be a local throwaway PostgreSQL"
assert PG or not os.environ.get("CI"), "FT_PG is required in CI, otherwise the PostgreSQL tests are silently skipped"

def _known_failures():
    """Lines look like: D-16 | test_name[param]. A leading ~ means the test may pass or fail."""
    out = {}
    for line in (HERE / "known_failures.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            defect, name = line.split(" | ", 1)
            out[name.strip()] = (defect.lstrip("~"), not defect.startswith("~"))
    return out

def pytest_collection_modifyitems(items):
    known = _known_failures()
    for item in items:
        if HERE in item.path.parents and item.name in known:
            defect, strict = known[item.name]
            item.add_marker(pytest.mark.xfail(reason=f"open defect {defect}", strict=strict))

class FakeEmbedder:
    """cos(text, 'Q...') is exactly the registered value; unregistered texts are orthogonal to Q."""
    model_name = "fake-dense"; local_model_name = "local-ngram-256"; last_error = None; _backend = "fake"; calls = 0
    def __init__(self): self.sim = {}
    def vec(self, t):
        v = [0.0] * 32
        if t.startswith("Q"): v[0] = 1.0; return v
        h = 1 + int(hashlib.md5(t.encode()).hexdigest(), 16) % 31
        c = self.sim.get(t, 0.0); v[0] = c; v[h] = math.sqrt(1 - c * c); return v
    def embed_batch_with_model(self, ts): self.calls += 1; return [self.vec(t) for t in ts], self.model_name
    def embed_one_with_model(self, t): self.calls += 1; return self.vec(t), self.model_name
    def embed_one(self, t): return self.vec(t)

def decision(cat, conf=.95, top2=None, urgency="MEDIUM", sentiment="CALM", scope="INDIVIDUAL", miss=.05, pii=.05):
    return DecisionResult(cat, conf, top2 or [CandidateScore(cat, conf, False)], {cat: conf}, urgency, .95, sentiment,
                          scope, miss >= .55, miss, pii >= .55, pii, "stub-system-one", 1.0, 10)

class Stub:
    MODEL_NAME = "stub"
    def __init__(self): self.next = decision("C009"); self.seen = []; self.fail = None
    def evaluate(self, text):
        self.seen.append(text)
        if self.fail: raise self.fail
        return self.next

@pytest.fixture(params=["sqlite", "postgres"])
def anydb(request, tmp_path):
    url = ""
    if request.param == "postgres":
        if not PG: pytest.skip("BLOCKED: no isolated PostgreSQL")
        import psycopg
        name = "ft_" + uuid.uuid4().hex[:10]
        with psycopg.connect(PG, autocommit=True) as c: c.execute(f"CREATE DATABASE {name}")
        url = PG.rsplit("/", 1)[0] + "/" + name
    e = FakeEmbedder(); d = GrievanceDB(tmp_path / "a.db", embedder=e, database_url=url); d.url = url
    d.seed_from_csvs(CSV); yield d
    try: d.close()
    except Exception: pass

@pytest.fixture
def db(tmp_path):
    d = GrievanceDB(tmp_path / "a.db", embedder=FakeEmbedder()); d.seed_from_csvs(CSV); yield d; d.close()

def mk(d, cat="C009", text="T one", taluka="Bhokar", loc="Station Road", dec="HUMAN_REVIEW", dup=None, **kw):
    c = d.get_category(cat); p = d.get_department(c["responsible_department_id"])
    a = dict(grievance_id=d.next_grievance_id(), raw_text=text, normalized_text=text, masked_text=scrub_pii(text), language="en",
        intake_channel="TEST", category=c, department=p, taluka=taluka, locality=loc, decision=dec, priority="MEDIUM", urgency="MEDIUM",
        affected_scope="INDIVIDUAL", sentiment="CALM", confidence=.9, ai_summary=scrub_pii(text), policy_reasons=["R"], precedent_ids=[],
        duplicate_match=dup, sla_risk_tier="LOW", sla_risk_reason="", sla_alert=False, resolution_text="Dispatched" if dec == "AUTO_RESOLVED" else None,
        audit_reasoning="r", total_latency_ms=1.0); a.update(kw)
    return d.save_ticket_bundle(**a)

def n(d, table, gid): return d.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE grievance_id = ?", (gid,)).fetchone()[0]

OFF = {"X-Officer-Token": "tok-priya"}
class App:
    def __init__(self, tmp, mp, csv_dir=CSV, url="", emb=None):
        self.emb = emb or FakeEmbedder(); self.stub = Stub()
        mp.setattr(web, "EmbeddingProvider", lambda **k: self.emb)
        orig = web.GrievanceDB; box = {}
        def make(*a, **k): box["db"] = orig(*a, **k); return box["db"]
        mp.setattr(web, "GrievanceDB", make)
        self.settings = replace(Settings.from_env(), csv_dir=csv_dir, xkiro_api_key="", gemini_api_key="", decision_backend="gemini", embedding_model="local",
            langfuse_public_key="", langfuse_secret_key="", officer_tokens={"priya": "tok-priya"}, officer_api_token="", db_path=tmp / "w.db", database_url=url, qdrant_url="")
        self.flask = web.create_app(self.settings, decision_engine_override=self.stub); self.c = self.flask.test_client(); self.db = box["db"]; self.ip = 0
    def post(self, text="Q light", cat="C009", taluka="Bhokar", loc="Station Road", raw=None, **kw):
        self.stub.next = decision(cat, **kw); self.ip += 1
        return self.c.post("/api/grievances", json={"raw_text": raw or text, "normalized_english": text, "broad_location_taluka": taluka, "broad_location_locality": loc},
                           environ_base={"REMOTE_ADDR": f"10.0.{self.ip//250}.{self.ip%250}"})
    def ground(self, cat="C009", sim=.95):
        """make one real seeded precedent of `cat` match any Q-text at `sim`"""
        r = self.db.conn.execute("SELECT normalized_text FROM grievances WHERE category_id=? AND status IN ('Resolved','Closed') AND resolution_text IS NOT NULL AND sensitive=0 AND identity_hiding=0 LIMIT 1", (cat,)).fetchone()
        self.emb.sim[r[0]] = sim; self.db.conn.execute("DELETE FROM grievance_embeddings"); self.db.conn.commit(); self.db.ensure_embeddings()

@pytest.fixture
def app(tmp_path, monkeypatch): return App(tmp_path, monkeypatch)
