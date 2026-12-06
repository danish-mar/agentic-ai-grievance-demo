from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


TOKEN_RE = re.compile(r"[a-z0-9]+")
STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "in", "on", "at", "near",
    "for", "to", "of", "and", "or", "has", "have", "not", "been", "with",
    "from", "by", "this", "that", "there", "please", "issue", "concern",
}


def tokenize(text: str) -> set[str]:
    return {t for t in TOKEN_RE.findall(text.lower()) if len(t) > 2 and t not in STOPWORDS}


def parse_bool(val: str | bool | int) -> int:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int):
        return 1 if val else 0
    return 1 if str(val).strip().lower() in {"true", "1", "yes"} else 0


@dataclass
class SLAStats:
    tier: str          # CATEGORY | DEPARTMENT | DEFAULT
    sample_size: int
    breach_rate: float
    p75_days: float


class GrievanceDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS departments (
                department_id TEXT PRIMARY KEY,
                department_name TEXT NOT NULL,
                service_scope TEXT NOT NULL,
                jurisdiction_type TEXT NOT NULL,
                jurisdiction_mapping TEXT NOT NULL,
                contact_email_demo TEXT NOT NULL,
                contact_channel TEXT NOT NULL,
                mock_webhook_id TEXT NOT NULL,
                is_real_contact INTEGER NOT NULL DEFAULT 0,
                notes TEXT
            );

            CREATE TABLE IF NOT EXISTS categories (
                category_id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                subcategory TEXT NOT NULL,
                responsible_department_id TEXT NOT NULL,
                responsible_department TEXT NOT NULL,
                default_assignee TEXT NOT NULL,
                sla_days INTEGER NOT NULL,
                sensitive INTEGER NOT NULL,
                identity_hiding INTEGER NOT NULL,
                default_priority TEXT NOT NULL,
                auto_resolution_allowed INTEGER NOT NULL,
                policy_note TEXT NOT NULL,
                FOREIGN KEY (responsible_department_id) REFERENCES departments(department_id)
            );

            CREATE TABLE IF NOT EXISTS incident_groups (
                group_id TEXT PRIMARY KEY,
                category_id TEXT NOT NULL,
                broad_locality TEXT,
                status TEXT NOT NULL DEFAULT 'SUGGESTED',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS grievances (
                grievance_id TEXT PRIMARY KEY,
                raw_text TEXT NOT NULL,
                normalized_text TEXT,
                masked_text TEXT,
                language TEXT,
                intake_channel TEXT NOT NULL DEFAULT 'TERMINAL_CLI',
                category_id TEXT NOT NULL,
                department_id TEXT NOT NULL,
                assignee TEXT,
                broad_location_taluka TEXT,
                broad_location_locality TEXT,
                status TEXT NOT NULL,
                review_queue TEXT NOT NULL,
                priority TEXT NOT NULL,
                urgency TEXT,
                affected_scope TEXT,
                sentiment TEXT,
                confidence REAL,
                ai_summary TEXT,
                policy_rule_applied TEXT,
                retrieved_precedent_ids TEXT,
                incident_group_id TEXT,
                sla_days INTEGER NOT NULL,
                due_date TEXT,
                sla_risk_tier TEXT,
                sla_risk_reason TEXT,
                sla_alert INTEGER NOT NULL DEFAULT 0,
                sensitive INTEGER NOT NULL DEFAULT 0,
                identity_hiding INTEGER NOT NULL DEFAULT 0,
                resolution_text TEXT,
                resolution_actor TEXT,
                ai_auto_closed INTEGER NOT NULL DEFAULT 0,
                citizen_feedback TEXT,
                disputed INTEGER NOT NULL DEFAULT 0,
                submission_date TEXT NOT NULL,
                resolution_date TEXT,
                data_origin TEXT NOT NULL DEFAULT 'LIVE_DEMO',
                FOREIGN KEY (category_id) REFERENCES categories(category_id),
                FOREIGN KEY (department_id) REFERENCES departments(department_id)
            );

            CREATE TABLE IF NOT EXISTS work_orders (
                work_order_id TEXT PRIMARY KEY,
                grievance_id TEXT NOT NULL,
                department_id TEXT NOT NULL,
                mock_webhook_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notifications (
                notification_id TEXT PRIMARY KEY,
                grievance_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                grievance_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                model TEXT,
                confidence REAL,
                action TEXT NOT NULL,
                policy_rule TEXT,
                reasoning TEXT NOT NULL,
                latency_ms REAL,
                timestamp TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def seed_from_csvs(self, csv_dir: Path, force: bool = False) -> dict[str, int]:
        dept_count = self.conn.execute("SELECT COUNT(*) FROM departments").fetchone()[0]
        cat_count = self.conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        hist_count = self.conn.execute("SELECT COUNT(*) FROM grievances WHERE data_origin='SYNTHETIC_DEMO'").fetchone()[0]

        if not force and dept_count > 0 and cat_count > 0 and hist_count > 0:
            return {"departments": dept_count, "categories": cat_count, "history": hist_count, "cached": 1}

        if force:
            self.conn.executescript(
                "DELETE FROM audit_logs; DELETE FROM notifications; DELETE FROM work_orders; "
                "DELETE FROM grievances; DELETE FROM incident_groups; DELETE FROM categories; DELETE FROM departments;"
            )

        dept_csv = csv_dir / "department_directory.csv"
        cat_csv = csv_dir / "grievance_category_master.csv"
        hist_csv = csv_dir / "mock_grievance_history.csv"

        with dept_csv.open("r", encoding="utf-8-sig", newline="") as f:
            depts = list(csv.DictReader(f))
        self.conn.executemany(
            """
            INSERT OR REPLACE INTO departments (
                department_id, department_name, service_scope, jurisdiction_type,
                jurisdiction_mapping, contact_email_demo, contact_channel,
                mock_webhook_id, is_real_contact, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["department_id"].strip(),
                    r["department_name"].strip(),
                    r["service_scope"].strip(),
                    r["jurisdiction_type"].strip(),
                    r["jurisdiction_mapping"].strip(),
                    r["contact_email_demo"].strip(),
                    r["contact_channel"].strip(),
                    r["mock_webhook_id"].strip(),
                    parse_bool(r["is_real_contact"]),
                    r.get("notes", "").strip(),
                )
                for r in depts
            ],
        )

        with cat_csv.open("r", encoding="utf-8-sig", newline="") as f:
            cats = list(csv.DictReader(f))
        self.conn.executemany(
            """
            INSERT OR REPLACE INTO categories (
                category_id, category, subcategory, responsible_department_id,
                responsible_department, default_assignee, sla_days, sensitive,
                identity_hiding, default_priority, auto_resolution_allowed, policy_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["category_id"].strip(),
                    r["category"].strip(),
                    r["subcategory"].strip(),
                    r["responsible_department_id"].strip(),
                    r["responsible_department"].strip(),
                    r["default_assignee"].strip(),
                    int(r["sla_days"]),
                    parse_bool(r["sensitive"]),
                    parse_bool(r["identity_hiding"]),
                    r["default_priority"].strip(),
                    parse_bool(r["auto_resolution_allowed"]),
                    r["policy_note"].strip(),
                )
                for r in cats
            ],
        )

        with hist_csv.open("r", encoding="utf-8-sig", newline="") as f:
            hist = list(csv.DictReader(f))
        self.conn.executemany(
            """
            INSERT OR REPLACE INTO grievances (
                grievance_id, raw_text, normalized_text, masked_text, language,
                intake_channel, category_id, department_id, broad_location_taluka,
                broad_location_locality, status, review_queue, priority, sla_days,
                sensitive, identity_hiding, resolution_text, resolution_actor,
                ai_auto_closed, citizen_feedback, submission_date, resolution_date, data_origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["grievance_id"].strip(),
                    r["complaint_text"].strip(),
                    r["complaint_text"].strip(),
                    r["complaint_text"].strip(),
                    "en",
                    "SEED_HISTORY",
                    r["category_id"].strip(),
                    r["department_id"].strip(),
                    r["broad_location_taluka"].strip(),
                    r["broad_location_locality"].strip(),
                    r["status"].strip(),
                    "AUTO_RESOLVED" if parse_bool(r["ai_auto_closed"]) else "HUMAN_REVIEW",
                    r["priority"].strip(),
                    int(r["sla_days"]),
                    parse_bool(r["sensitive"]),
                    parse_bool(r["identity_hiding"]),
                    r["resolution_text"].strip() or None,
                    r["resolution_actor"].strip() or None,
                    parse_bool(r["ai_auto_closed"]),
                    r["citizen_feedback"].strip() or None,
                    r["submission_date"].strip(),
                    r["resolution_date"].strip() or None,
                    r.get("data_origin", "SYNTHETIC_DEMO").strip(),
                )
                for r in hist
            ],
        )

        self.conn.commit()
        return {"departments": len(depts), "categories": len(cats), "history": len(hist), "cached": 0}

    def get_categories(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM categories ORDER BY category_id").fetchall()
        return [dict(r) for r in rows]

    def get_category(self, category_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM categories WHERE category_id = ?", (category_id,)).fetchone()
        return dict(row) if row else None

    def get_department(self, department_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM departments WHERE department_id = ?", (department_id,)).fetchone()
        return dict(row) if row else None

    def get_known_localities(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT broad_location_locality FROM grievances WHERE broad_location_locality IS NOT NULL "
            "UNION SELECT DISTINCT broad_location_taluka FROM grievances WHERE broad_location_taluka IS NOT NULL"
        ).fetchall()
        return sorted({r[0] for r in rows if r[0]})

    def find_precedents(self, query_text: str, category_id: str | None = None, top_k: int = 3) -> list[dict[str, Any]]:
        """Unfiltered Bucket-A similarity lookup across all resolved history rows."""
        q_tokens = tokenize(query_text)
        rows = self.conn.execute(
            """
            SELECT grievance_id, raw_text, category_id, resolution_text, sensitive, broad_location_taluka
            FROM grievances
            WHERE resolution_text IS NOT NULL AND resolution_text != ''
            """
        ).fetchall()

        scored: list[tuple[float, int, dict[str, Any]]] = []
        for row in rows:
            d = dict(row)
            r_tokens = tokenize(d["raw_text"])
            if not q_tokens or not r_tokens:
                jaccard = 0.0
            else:
                jaccard = len(q_tokens & r_tokens) / len(q_tokens | r_tokens)
            sim = min(0.99, jaccard)
            d["similarity"] = round(sim, 3)
            # Only break exact similarity ties in favor of the predicted category; never inflate similarity.
            cat_tie = 1 if (category_id and d["category_id"] == category_id) else 0
            scored.append((sim, cat_tie, d))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [item[2] for item in scored[:top_k]]

    def find_duplicate_candidate(
        self,
        query_text: str,
        category_id: str,
        taluka: str,
        locality: str,
        sim_cutoff: float = 0.42,
    ) -> dict[str, Any] | None:
        """Bucket-B lookup over live/recent open complaints in the same zone/locality."""
        q_tokens = tokenize(query_text)
        rows = self.conn.execute(
            """
            SELECT grievance_id, raw_text, normalized_text, category_id, broad_location_taluka,
                   broad_location_locality, incident_group_id, submission_date
            FROM grievances
            WHERE data_origin = 'LIVE_DEMO'
              AND status != 'Closed'
              AND category_id = ?
            ORDER BY submission_date DESC
            LIMIT 50
            """,
            (category_id,),
        ).fetchall()

        area_q = (locality or taluka).strip().lower()
        for row in rows:
            d = dict(row)
            area_r = (d["broad_location_locality"] or d["broad_location_taluka"] or "").strip().lower()
            if area_q and area_r and area_q != area_r and area_q not in area_r and area_r not in area_q:
                continue
            r_tokens = tokenize(d["normalized_text"] or d["raw_text"])
            sim = (len(q_tokens & r_tokens) / len(q_tokens | r_tokens)) if (q_tokens and r_tokens) else 0.0
            if sim >= sim_cutoff or (area_q and area_q == area_r):
                d["similarity"] = round(max(sim, 0.78 if area_q and area_q == area_r else sim), 3)
                return d
        return None

    def compute_sla_stats(self, category_id: str, department_id: str, sla_days: int) -> SLAStats:
        """Hierarchical fallback: Category >= 15 resolved -> Department >= 10 resolved."""
        cat_rows = self.conn.execute(
            """
            SELECT julianday(resolution_date) - julianday(submission_date) AS dur, sla_days
            FROM grievances
            WHERE category_id = ? AND resolution_date IS NOT NULL AND submission_date IS NOT NULL
            """,
            (category_id,),
        ).fetchall()

        if len(cat_rows) >= 15:
            return self._summarize_durations("CATEGORY", cat_rows)

        dept_rows = self.conn.execute(
            """
            SELECT julianday(resolution_date) - julianday(submission_date) AS dur, sla_days
            FROM grievances
            WHERE department_id = ? AND resolution_date IS NOT NULL AND submission_date IS NOT NULL
            """,
            (department_id,),
        ).fetchall()

        if len(dept_rows) >= 10:
            return self._summarize_durations("DEPARTMENT", dept_rows)

        if cat_rows:
            return self._summarize_durations("CATEGORY_SMALL_N", cat_rows)
        return SLAStats(tier="DEFAULT", sample_size=0, breach_rate=0.0, p75_days=float(sla_days))

    @staticmethod
    def _summarize_durations(tier: str, rows: list[sqlite3.Row]) -> SLAStats:
        durs = sorted(max(0.0, float(r["dur"])) for r in rows if r["dur"] is not None)
        if not durs:
            return SLAStats(tier=tier, sample_size=0, breach_rate=0.0, p75_days=0.0)
        breaches = sum(1 for r in rows if r["dur"] is not None and float(r["dur"]) > float(r["sla_days"]))
        idx = min(len(durs) - 1, math.ceil(0.75 * len(durs)) - 1)
        return SLAStats(
            tier=tier,
            sample_size=len(durs),
            breach_rate=round(breaches / len(durs), 4),
            p75_days=round(durs[idx], 1),
        )

    def count_recent_recurrence(self, category_id: str, locality: str) -> int:
        if not locality:
            return 0
        row = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE category_id = ?
              AND LOWER(COALESCE(broad_location_locality, broad_location_taluka, '')) = LOWER(?)
              AND data_origin = 'LIVE_DEMO'
            """,
            (category_id, locality),
        ).fetchone()
        return int(row[0])

    def next_grievance_id(self) -> str:
        row = self.conn.execute("SELECT COUNT(*) FROM grievances").fetchone()
        return f"GRV-{int(row[0]) + 1:05d}"

    def next_group_id(self) -> str:
        row = self.conn.execute("SELECT COUNT(*) FROM incident_groups").fetchone()
        return f"GRP-{int(row[0]) + 1:04d}"

    def save_ticket_bundle(
        self,
        *,
        grievance_id: str,
        raw_text: str,
        normalized_text: str,
        masked_text: str,
        language: str,
        intake_channel: str,
        category: dict[str, Any],
        department: dict[str, Any],
        taluka: str,
        locality: str,
        decision: str,
        priority: str,
        urgency: str,
        affected_scope: str,
        sentiment: str,
        confidence: float,
        ai_summary: str,
        policy_reasons: list[str],
        precedent_ids: list[str],
        duplicate_match: dict[str, Any] | None,
        sla_risk_tier: str,
        sla_risk_reason: str,
        sla_alert: bool,
        resolution_text: str | None,
        audit_reasoning: str,
        total_latency_ms: float,
        model_name: str = "gemini-decision-1",
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat(timespec="seconds")
        due_iso = (now + timedelta(days=int(category["sla_days"]))).date().isoformat()
        is_auto = decision == "AUTO_RESOLVED"
        status = "Resolved" if is_auto else "In Progress"

        group_id: str | None = None
        if duplicate_match:
            group_id = duplicate_match.get("incident_group_id")
            if not group_id:
                group_id = self.next_group_id()
                self.conn.execute(
                    "INSERT INTO incident_groups (group_id, category_id, broad_locality, status, created_at) VALUES (?, ?, ?, 'SUGGESTED', ?)",
                    (group_id, category["category_id"], locality or taluka, now_iso),
                )
                self.conn.execute(
                    "UPDATE grievances SET incident_group_id = ? WHERE grievance_id = ?",
                    (group_id, duplicate_match["grievance_id"]),
                )

        self.conn.execute(
            """
            INSERT INTO grievances (
                grievance_id, raw_text, normalized_text, masked_text, language, intake_channel,
                category_id, department_id, assignee, broad_location_taluka, broad_location_locality,
                status, review_queue, priority, urgency, affected_scope, sentiment, confidence,
                ai_summary, policy_rule_applied, retrieved_precedent_ids, incident_group_id,
                sla_days, due_date, sla_risk_tier, sla_risk_reason, sla_alert, sensitive, identity_hiding,
                resolution_text, resolution_actor, ai_auto_closed, submission_date, resolution_date, data_origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'LIVE_DEMO')
            """,
            (
                grievance_id,
                "[IDENTITY_HIDDEN]" if category["identity_hiding"] else raw_text,
                normalized_text if not category["identity_hiding"] else masked_text,
                masked_text,
                language,
                intake_channel,
                category["category_id"],
                department["department_id"],
                category["default_assignee"],
                taluka,
                locality,
                status,
                decision,
                priority,
                urgency,
                affected_scope,
                sentiment,
                confidence,
                ai_summary,
                " | ".join(policy_reasons),
                json.dumps(precedent_ids),
                group_id,
                int(category["sla_days"]),
                due_iso,
                sla_risk_tier,
                sla_risk_reason,
                1 if sla_alert else 0,
                int(category["sensitive"]),
                int(category["identity_hiding"]),
                resolution_text,
                "AI_SYSTEM" if is_auto else "NOT_RESOLVED",
                1 if is_auto else 0,
                now.date().isoformat(),
                now.date().isoformat() if is_auto else None,
            ),
        )

        event_type = "AUTO_RESOLVE" if is_auto else ("ESCALATION" if sla_alert else "ROUTING")
        wo_id = f"WO-{grievance_id}"
        self.conn.execute(
            "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                wo_id,
                grievance_id,
                department["department_id"],
                department["mock_webhook_id"],
                event_type,
                json.dumps(
                    {
                        "grievance_id": grievance_id,
                        "category_id": category["category_id"],
                        "department_id": department["department_id"],
                        "priority": priority,
                        "sla_alert": sla_alert,
                        "summary": masked_text if category["identity_hiding"] else ai_summary,
                    }
                ),
                now_iso,
            ),
        )

        notif_msg = (
            f"[{grievance_id}] Auto-resolved: {resolution_text}"
            if is_auto
            else f"[{grievance_id}] Routed to {department['department_name']} for human review."
        )
        self.conn.execute(
            "INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at) VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)",
            (f"NTF-{grievance_id}", grievance_id, notif_msg, now_iso),
        )

        self.conn.execute(
            """
            INSERT INTO audit_logs (
                grievance_id, actor, model, confidence, action, policy_rule, reasoning, latency_ms, timestamp
            ) VALUES (?, 'AI_SYSTEM', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                grievance_id,
                model_name,
                confidence,
                "AUTO_RESOLVE" if is_auto else "ROUTE_HUMAN_REVIEW",
                " | ".join(policy_reasons),
                audit_reasoning,
                round(total_latency_ms, 2),
                now_iso,
            ),
        )
        self.conn.commit()

        return {
            "grievance_id": grievance_id,
            "status": status,
            "decision": decision,
            "group_id": group_id,
            "work_order_id": wo_id,
            "mock_webhook_id": department["mock_webhook_id"],
            "due_date": due_iso,
        }

    def list_human_queue(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT grievance_id, category_id, department_id, priority, status, sla_alert,
                   sla_risk_reason, incident_group_id, sensitive, identity_hiding, masked_text, data_origin
            FROM grievances
            WHERE status IN ('Submitted', 'In Progress')
            ORDER BY CASE data_origin WHEN 'LIVE_DEMO' THEN 0 ELSE 1 END,
                     sla_alert DESC, sensitive DESC, submission_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_audits(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM audit_logs ORDER BY log_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def top_breaching_categories(self, limit: int = 8) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT c.category_id, c.subcategory, c.sla_days,
                   COUNT(*) AS n_resolved,
                   ROUND(100.0 * SUM(CASE WHEN (julianday(g.resolution_date) - julianday(g.submission_date)) > c.sla_days THEN 1 ELSE 0 END) / COUNT(*), 1) AS breach_pct
            FROM grievances g
            JOIN categories c ON g.category_id = c.category_id
            WHERE g.resolution_date IS NOT NULL
            GROUP BY c.category_id
            ORDER BY breach_pct DESC, n_resolved DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_grievance(self, grievance_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT g.*, c.category, c.subcategory, d.department_name, d.mock_webhook_id,
                   ig.status AS group_status
            FROM grievances g
            JOIN categories c ON g.category_id = c.category_id
            JOIN departments d ON g.department_id = d.department_id
            LEFT JOIN incident_groups ig ON g.incident_group_id = ig.group_id
            WHERE g.grievance_id = ?
            """,
            (grievance_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        if d.get("identity_hiding"):
            d["raw_text"] = "[IDENTITY_HIDDEN]"
        notifs = self.conn.execute(
            "SELECT * FROM notifications WHERE grievance_id = ? ORDER BY created_at DESC",
            (grievance_id,),
        ).fetchall()
        audits = self.conn.execute(
            "SELECT * FROM audit_logs WHERE grievance_id = ? ORDER BY log_id DESC",
            (grievance_id,),
        ).fetchall()
        d["notifications"] = [dict(n) for n in notifs]
        d["audit_logs"] = [dict(a) for a in audits]
        return d

    def confirm_grievance(self, grievance_id: str) -> dict[str, Any] | None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cur = self.conn.execute(
            "UPDATE grievances SET status = 'Closed', citizen_feedback = 'Confirmed by citizen' WHERE grievance_id = ?",
            (grievance_id,),
        )
        if cur.rowcount == 0:
            return None
        self.conn.execute(
            """
            INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
            VALUES (?, 'CITIZEN', NULL, NULL, 'CITIZEN_CONFIRM', 'Citizen Confirmation Loop', 'Citizen confirmed resolution.', ?)
            """,
            (grievance_id, now_iso),
        )
        self.conn.commit()
        return self.get_grievance(grievance_id)

    def dispute_grievance(self, grievance_id: str, reason: str = "Citizen disputed auto-resolution") -> dict[str, Any] | None:
        row = self.get_grievance(grievance_id)
        if not row:
            return None
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.conn.execute(
            """
            UPDATE grievances
            SET status = 'In Progress', review_queue = 'HUMAN_REVIEW', disputed = 1,
                ai_auto_closed = 0, citizen_feedback = ?
            WHERE grievance_id = ?
            """,
            (f"Disputed: {reason}", grievance_id),
        )
        self.conn.execute(
            "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, 'REOPEN', ?, ?)",
            (
                f"WO-REOPEN-{grievance_id}-{int(datetime.now(timezone.utc).timestamp())}",
                grievance_id,
                row["department_id"],
                row["mock_webhook_id"],
                json.dumps({"grievance_id": grievance_id, "event": "DISPUTE_REOPEN", "reason": reason}),
                now_iso,
            ),
        )
        self.conn.execute(
            """
            INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
            VALUES (?, 'CITIZEN', NULL, NULL, 'DISPUTE_REOPEN', 'Dispute Loop', ?, ?)
            """,
            (grievance_id, f"Reopened to HUMAN_REVIEW: {reason}", now_iso),
        )
        self.conn.commit()
        return self.get_grievance(grievance_id)

    def list_queue_enriched(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT g.grievance_id, g.category_id, c.subcategory, g.department_id, d.department_name,
                   g.priority, g.urgency, g.sentiment, g.confidence, g.status, g.review_queue,
                   g.ai_summary, g.policy_rule_applied, g.sla_alert, g.sla_risk_tier, g.sla_risk_reason,
                   g.incident_group_id, ig.status AS group_status, g.sensitive, g.identity_hiding,
                   g.masked_text, g.disputed, g.broad_location_taluka, g.broad_location_locality, g.data_origin
            FROM grievances g
            JOIN categories c ON g.category_id = c.category_id
            JOIN departments d ON g.department_id = d.department_id
            LEFT JOIN incident_groups ig ON g.incident_group_id = ig.group_id
            WHERE g.status IN ('Submitted', 'In Progress')
            ORDER BY CASE g.data_origin WHEN 'LIVE_DEMO' THEN 0 ELSE 1 END,
                     g.disputed DESC, g.sla_alert DESC, g.sensitive DESC, g.submission_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def officer_update_status(self, grievance_id: str, status: str, resolution_text: str) -> dict[str, Any] | None:
        row = self.get_grievance(grievance_id)
        if not row:
            return None
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat(timespec="seconds")
        res_date = now.date().isoformat() if status in {"Resolved", "Closed"} else None
        self.conn.execute(
            """
            UPDATE grievances
            SET status = ?, resolution_text = ?, resolution_actor = 'HUMAN_OFFICER',
                resolution_date = COALESCE(?, resolution_date)
            WHERE grievance_id = ?
            """,
            (status, resolution_text, res_date, grievance_id),
        )
        self.conn.execute(
            """
            INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
            VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'OFFICER_UPDATE', 'Human Officer Review', ?, ?)
            """,
            (grievance_id, f"Officer updated status to {status}: {resolution_text}", now_iso),
        )

        # Fan-out notifications to all linked tickets if part of an APPROVED duplicate group
        if row.get("incident_group_id") and row.get("group_status") == "APPROVED":
            linked = self.conn.execute(
                "SELECT grievance_id FROM grievances WHERE incident_group_id = ?",
                (row["incident_group_id"],),
            ).fetchall()
            for idx, lr in enumerate(linked):
                gid = lr["grievance_id"]
                self.conn.execute(
                    "INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at) VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)",
                    (
                        f"NTF-GRP-{gid}-{int(now.timestamp())}-{idx}",
                        gid,
                        f"[{gid}] Group {row['incident_group_id']} update ({status}): {resolution_text}",
                        now_iso,
                    ),
                )
        self.conn.commit()
        return self.get_grievance(grievance_id)

    def update_group_status(self, group_id: str, action: str) -> dict[str, Any] | None:
        status = "APPROVED" if action.upper() == "APPROVE" else "SPLIT"
        cur = self.conn.execute(
            "UPDATE incident_groups SET status = ? WHERE group_id = ?",
            (status, group_id),
        )
        if cur.rowcount == 0:
            return None
        if status == "SPLIT":
            self.conn.execute("UPDATE grievances SET incident_group_id = NULL WHERE incident_group_id = ?", (group_id,))
        self.conn.commit()
        return {"group_id": group_id, "status": status}
