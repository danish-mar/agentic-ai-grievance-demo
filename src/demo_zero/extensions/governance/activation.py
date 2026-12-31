from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..contracts import ExtensionRegistry, PolicyResolution
from ..migrations import run_extension_migrations
from .migrations import register_governance_migrations
from .resolver import resolve_policy_from_snapshot, validate_answers_json
from .validator import PolicySnapshot, _parse_strict_bool, validate_policy_snapshot

_TERMINAL_STATUSES = ("Resolved", "Closed")


def _parse_orig_date(submitted_at: str | None, submission_date: str | None, fallback: datetime) -> datetime:
    for raw in (submitted_at, submission_date):
        if raw and str(raw).strip():
            s = str(raw).strip()
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            except ValueError:
                continue
    return fallback


@dataclass(frozen=True)
class ActivationResult:
    version_id: str
    activated: bool
    already_active: bool
    departments_upserted: int
    categories_upserted: int
    local_rules_count: int
    fields_count: int
    open_tickets_reevaluated: int
    open_tickets_updated: int
    held_tickets_preserved: int
    reloaded_categories: bool


class PolicyActivationService:
    """Atomic, idempotent E01 policy snapshot activation and open-ticket re-evaluation.

    Never calls ``seed_from_csvs(force=True)``, never deletes tickets/work orders/audit logs,
    and never imports ``policy_cases.csv``.
    """

    def __init__(self, db: Any, *, decision_engine: Any | None = None) -> None:
        self.db = db
        self.decision_engine = decision_engine
        register_governance_migrations()
        run_extension_migrations(self.db.conn, is_postgres=(self.db.backend == "postgres"))

    def get_active_version(self) -> str | None:
        row = self.db.conn.execute(
            "SELECT version_id FROM policy_versions WHERE status = 'ACTIVE' ORDER BY activated_at DESC LIMIT 1"
        ).fetchone()
        return str(row[0]) if row else None

    def list_versions(self) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT version_id, status, source_label, activated_at, summary_json "
            "FROM policy_versions ORDER BY activated_at DESC, version_id DESC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            summary: dict[str, Any] = {}
            if r[4]:
                try:
                    summary = json.loads(str(r[4]))
                except json.JSONDecodeError:
                    summary = {}
            out.append(
                {
                    "version_id": str(r[0]),
                    "status": str(r[1]),
                    "source_label": str(r[2] or ""),
                    "activated_at": str(r[3]),
                    "summary": summary,
                }
            )
        return out

    def record_event_version(
        self,
        *,
        version_id: str,
        status: str,
        source_label: str,
        summary: dict[str, Any],
        make_active: bool = False,
    ) -> dict[str, Any]:
        """Log a seed/reset/clear event in policy_versions so the gitgraph survives wipes."""
        from datetime import datetime, timezone

        parent = self.get_active_version()
        payload = dict(summary)
        if parent and "parent_version" not in payload:
            payload["parent_version"] = parent
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        if make_active:
            self.db.conn.execute(
                "UPDATE policy_versions SET status = 'SUPERSEDED' WHERE status = 'ACTIVE'"
            )
            status = "ACTIVE"
        self.db.conn.execute(
            "INSERT INTO policy_versions (version_id, status, source_label, activated_at, summary_json) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (version_id) DO UPDATE SET status = EXCLUDED.status, "
            "source_label = EXCLUDED.source_label, activated_at = EXCLUDED.activated_at, "
            "summary_json = EXCLUDED.summary_json",
            (version_id, status, source_label, now_iso, json.dumps(payload)),
        )
        self.db.conn.commit()
        return {
            "version_id": version_id,
            "status": status,
            "source_label": source_label,
            "activated_at": now_iso,
            "summary": payload,
        }

    def checkout_version(self, version_id: str) -> dict[str, Any]:
        """Switch the active policy version pointer to an existing non-reset version."""
        vid = version_id.strip()
        row = self.db.conn.execute(
            "SELECT version_id, status, source_label, activated_at, summary_json "
            "FROM policy_versions WHERE version_id = ?",
            (vid,),
        ).fetchone()
        if not row:
            raise LookupError(f"Policy version '{vid}' not found.")
        status = str(row[1] or "").upper()
        summary: dict[str, Any] = {}
        if row[4]:
            try:
                summary = json.loads(str(row[4]))
            except json.JSONDecodeError:
                summary = {}
        if status == "RESET" or str(summary.get("event") or "").upper() in {"RESET_LIVE", "CLEAR_ALL"}:
            raise ValueError(f"Cannot switch to reset marker '{vid}'.")
        self.db.conn.execute(
            "UPDATE policy_versions SET status = 'SUPERSEDED' WHERE status = 'ACTIVE'"
        )
        self.db.conn.execute(
            "UPDATE policy_versions SET status = 'ACTIVE' WHERE version_id = ?",
            (vid,),
        )
        self.db.conn.commit()
        return {
            "active_version": vid,
            "previous_status": status,
            "versions": self.list_versions(),
        }

    def delete_version(self, version_id: str) -> dict[str, Any]:
        """Delete a version entry and its child policy rows; promote latest valid version if active."""
        vid = version_id.strip()
        row = self.db.conn.execute(
            "SELECT version_id, status FROM policy_versions WHERE version_id = ?",
            (vid,),
        ).fetchone()
        if not row:
            raise LookupError(f"Policy version '{vid}' not found.")
        was_active = str(row[1] or "").upper() == "ACTIVE"
        for tbl in ("policy_local_rules", "policy_field_definitions", "policy_category_meta"):
            self.db.conn.execute(f"DELETE FROM {tbl} WHERE version_id = ?", (vid,))
        self.db.conn.execute("DELETE FROM policy_versions WHERE version_id = ?", (vid,))
        new_active: str | None = None
        if was_active:
            cand = self.db.conn.execute(
                "SELECT version_id, status, summary_json FROM policy_versions "
                "ORDER BY activated_at DESC, version_id DESC"
            ).fetchall()
            for c in cand:
                st = str(c[1] or "").upper()
                summ: dict[str, Any] = {}
                if c[2]:
                    try:
                        summ = json.loads(str(c[2]))
                    except json.JSONDecodeError:
                        summ = {}
                if st == "RESET" or str(summ.get("event") or "").upper() in {"RESET_LIVE", "CLEAR_ALL"}:
                    continue
                new_active = str(c[0])
                self.db.conn.execute(
                    "UPDATE policy_versions SET status = 'ACTIVE' WHERE version_id = ?",
                    (new_active,),
                )
                break
        else:
            new_active = self.get_active_version()
        self.db.conn.commit()
        return {
            "deleted": vid,
            "active_version": new_active,
            "versions": self.list_versions(),
        }

    def load_active_snapshot(self) -> PolicySnapshot | None:
        vid = self.get_active_version()
        if not vid:
            return None
        depts = [dict(r) for r in self.db.conn.execute("SELECT * FROM departments").fetchall()]
        cats_raw = [dict(r) for r in self.db.conn.execute("SELECT * FROM categories").fetchall()]
        meta_rows = self.db.conn.execute(
            "SELECT category_id, required_fields, evidence_mode, escalation_hours "
            "FROM policy_category_meta WHERE version_id = ?",
            (vid,),
        ).fetchall()
        meta_map = {
            str(r[0]): {
                "required_fields": str(r[1] or ""),
                "evidence_mode": str(r[2] or ""),
                "escalation_hours": str(r[3] or "24|12"),
            }
            for r in meta_rows
        }
        categories: list[dict[str, str]] = []
        for c in cats_raw:
            cid = str(c["category_id"])
            meta = meta_map.get(cid, {})
            categories.append(
                {
                    "category_id": cid,
                    "category": str(c.get("category") or ""),
                    "subcategory": str(c.get("subcategory") or ""),
                    "responsible_department_id": str(c.get("responsible_department_id") or ""),
                    "default_assignee": str(c.get("default_assignee") or ""),
                    "sla_days": str(c.get("sla_days") or "1"),
                    "sensitive": "True" if int(c.get("sensitive") or 0) else "False",
                    "identity_hiding": "True" if int(c.get("identity_hiding") or 0) else "False",
                    "auto_resolution_allowed": "True" if int(c.get("auto_resolution_allowed") or 0) else "False",
                    "required_fields": meta.get("required_fields", ""),
                    "evidence_mode": meta.get("evidence_mode", ""),
                    "escalation_hours": meta.get("escalation_hours", "24|12"),
                }
            )
        rules_raw = self.db.conn.execute(
            "SELECT category_id, taluka, department_id, sla_days, require_review "
            "FROM policy_local_rules WHERE version_id = ?",
            (vid,),
        ).fetchall()
        local_rules = [
            {
                "category_id": str(r[0]),
                "taluka": str(r[1]),
                "department_id": str(r[2]),
                "sla_days": str(r[3]),
                "require_review": "True" if int(r[4] or 0) else "False",
            }
            for r in rules_raw
        ]
        fields_raw = self.db.conn.execute(
            "SELECT field_id, prompt, field_type, constraint_expr "
            "FROM policy_field_definitions WHERE version_id = ?",
            (vid,),
        ).fetchall()
        fields = [
            {
                "field_id": str(r[0]),
                "prompt": str(r[1]),
                "type": str(r[2]),
                "constraint": str(r[3] or ""),
            }
            for r in fields_raw
        ]
        return PolicySnapshot(
            version_id=vid,
            departments=[
                {
                    "department_id": str(d["department_id"]),
                    "department_name": str(d.get("department_name") or ""),
                }
                for d in depts
            ],
            categories=categories,
            local_rules=local_rules,
            fields=fields,
        )

    def resolve_policy(self, category_id: str, taluka: str = "") -> PolicyResolution:
        snap = self.load_active_snapshot()
        if snap is not None:
            return resolve_policy_from_snapshot(snap, category_id, taluka)
        cat = self.db.get_category(category_id) if category_id else None
        if not cat:
            return PolicyResolution(category_id=category_id, taluka=taluka, require_review=True)
        master_review = bool(
            int(cat.get("sensitive") or 0)
            or int(cat.get("identity_hiding") or 0)
            or not int(cat.get("auto_resolution_allowed") or 0)
        )
        return PolicyResolution(
            category_id=str(cat["category_id"]),
            taluka=taluka,
            policy_version="V1",
            department_id=str(cat.get("responsible_department_id") or "") or None,
            assignee=str(cat.get("default_assignee") or "") or None,
            sla_days=int(cat.get("sla_days") or 1),
            require_review=master_review,
        )

    def activate_folder(
        self,
        version_dir: Path,
        *,
        version_id: str | None = None,
        decision_engine: Any | None = None,
        officer_id: str = "policy_admin",
    ) -> ActivationResult:
        snapshot = validate_policy_snapshot(version_dir, version_id=version_id)
        return self.activate_snapshot(
            snapshot,
            source_label=str(version_dir.name),
            decision_engine=decision_engine,
            officer_id=officer_id,
        )

    def activate_snapshot(
        self,
        snapshot: PolicySnapshot,
        *,
        source_label: str = "",
        decision_engine: Any | None = None,
        officer_id: str = "policy_admin",
    ) -> ActivationResult:
        if not snapshot.is_valid:
            details = "; ".join(e.format() for e in snapshot.errors[:10])
            raise ValueError(f"Policy snapshot '{snapshot.version_id}' failed validation: {details}")

        if self.get_active_version() == snapshot.version_id:
            return ActivationResult(
                version_id=snapshot.version_id,
                activated=False,
                already_active=True,
                departments_upserted=0,
                categories_upserted=0,
                local_rules_count=len(snapshot.local_rules),
                fields_count=len(snapshot.fields),
                open_tickets_reevaluated=0,
                open_tickets_updated=0,
                held_tickets_preserved=0,
                reloaded_categories=False,
            )

        now = self.db.clock.now()
        now_iso = now.isoformat(timespec="seconds")
        field_defs = {f["field_id"]: f for f in snapshot.fields}
        open_reevaluated = 0
        open_updated = 0
        held_preserved = 0

        try:
            # 1. Upsert departments (never delete existing rows or tickets)
            for d in snapshot.departments:
                self.db.conn.execute(
                    """
                    INSERT INTO departments (
                        department_id, department_name, service_scope, jurisdiction_type,
                        jurisdiction_mapping, contact_email_demo, contact_channel,
                        mock_webhook_id, is_real_contact, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (department_id) DO UPDATE SET
                        department_name = EXCLUDED.department_name,
                        service_scope = EXCLUDED.service_scope,
                        jurisdiction_type = EXCLUDED.jurisdiction_type,
                        jurisdiction_mapping = EXCLUDED.jurisdiction_mapping,
                        contact_email_demo = EXCLUDED.contact_email_demo,
                        contact_channel = EXCLUDED.contact_channel,
                        mock_webhook_id = EXCLUDED.mock_webhook_id,
                        is_real_contact = EXCLUDED.is_real_contact,
                        notes = EXCLUDED.notes
                    """,
                    (
                        d["department_id"],
                        d.get("department_name", ""),
                        d.get("service_scope", ""),
                        d.get("jurisdiction_type", ""),
                        d.get("jurisdiction_mapping", ""),
                        d.get("contact_email_demo", ""),
                        d.get("contact_channel", ""),
                        d.get("mock_webhook_id", ""),
                        1 if _parse_strict_bool(d.get("is_real_contact", "False")) else 0,
                        d.get("notes", ""),
                    ),
                )

            # 2. Upsert categories (never delete historical categories so FKs remain intact)
            dept_names = {d["department_id"]: d.get("department_name", "") for d in snapshot.departments}
            for c in snapshot.categories:
                rdid = c["responsible_department_id"]
                self.db.conn.execute(
                    """
                    INSERT INTO categories (
                        category_id, category, subcategory, responsible_department_id,
                        responsible_department, default_assignee, sla_days, sensitive,
                        identity_hiding, default_priority, auto_resolution_allowed, policy_note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (category_id) DO UPDATE SET
                        category = EXCLUDED.category,
                        subcategory = EXCLUDED.subcategory,
                        responsible_department_id = EXCLUDED.responsible_department_id,
                        responsible_department = EXCLUDED.responsible_department,
                        default_assignee = EXCLUDED.default_assignee,
                        sla_days = EXCLUDED.sla_days,
                        sensitive = EXCLUDED.sensitive,
                        identity_hiding = EXCLUDED.identity_hiding,
                        default_priority = EXCLUDED.default_priority,
                        auto_resolution_allowed = EXCLUDED.auto_resolution_allowed,
                        policy_note = EXCLUDED.policy_note
                    """,
                    (
                        c["category_id"],
                        c.get("category", ""),
                        c.get("subcategory", ""),
                        rdid,
                        c.get("responsible_department") or dept_names.get(rdid, ""),
                        c.get("default_assignee", ""),
                        int(c["sla_days"]),
                        1 if _parse_strict_bool(c.get("sensitive", "False")) else 0,
                        1 if _parse_strict_bool(c.get("identity_hiding", "False")) else 0,
                        c.get("default_priority", "MEDIUM"),
                        1 if _parse_strict_bool(c.get("auto_resolution_allowed", "False")) else 0,
                        c.get("policy_note", ""),
                    ),
                )

            # 3. Record version & replace snapshot-scoped extension tables
            self.db.conn.execute("UPDATE policy_versions SET status = 'SUPERSEDED' WHERE status = 'ACTIVE'")
            self.db.conn.execute("DELETE FROM policy_local_rules WHERE version_id = ?", (snapshot.version_id,))
            self.db.conn.execute(
                "DELETE FROM policy_field_definitions WHERE version_id = ?", (snapshot.version_id,)
            )
            self.db.conn.execute("DELETE FROM policy_category_meta WHERE version_id = ?", (snapshot.version_id,))

            for r in snapshot.local_rules:
                self.db.conn.execute(
                    "INSERT INTO policy_local_rules (version_id, category_id, taluka, department_id, sla_days, require_review) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        snapshot.version_id,
                        r["category_id"],
                        r["taluka"],
                        r["department_id"],
                        int(r["sla_days"]),
                        1 if _parse_strict_bool(r.get("require_review", "False")) else 0,
                    ),
                )
            for f in snapshot.fields:
                self.db.conn.execute(
                    "INSERT INTO policy_field_definitions (version_id, field_id, prompt, field_type, constraint_expr) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        snapshot.version_id,
                        f["field_id"],
                        f.get("prompt", ""),
                        f["type"].lower(),
                        f.get("constraint", ""),
                    ),
                )
            for c in snapshot.categories:
                self.db.conn.execute(
                    "INSERT INTO policy_category_meta (version_id, category_id, required_fields, evidence_mode, escalation_hours) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        snapshot.version_id,
                        c["category_id"],
                        c.get("required_fields", ""),
                        (c.get("evidence_mode") or "").strip().lower(),
                        (c.get("escalation_hours") or "24|12").strip(),
                    ),
                )

            # 4. Re-evaluate open tickets (never touch Resolved/Closed; keep held tickets held)
            open_rows = self.db.conn.execute(
                "SELECT grievance_id, category_id, department_id, assignee, sla_days, due_date, "
                "review_queue, broad_location_taluka, submission_date, submitted_at, answers_json, "
                "missing_fields_json "
                "FROM grievances WHERE status NOT IN (?, ?)",
                _TERMINAL_STATUSES,
            ).fetchall()

            for row in open_rows:
                open_reevaluated += 1
                gid = str(row[0])
                cid = str(row[1]) if row[1] is not None else None
                old_dept = str(row[2]) if row[2] is not None else None
                old_assignee = str(row[3]) if row[3] is not None else None
                old_sla = int(row[4]) if row[4] is not None else None
                old_due = str(row[5]) if row[5] is not None else None
                old_queue = str(row[6])
                taluka = str(row[7] or "")
                sub_date = str(row[8]) if row[8] is not None else None
                sub_at = str(row[9]) if row[9] is not None else None
                answers_raw = str(row[10]) if row[10] is not None else None
                old_gaps_raw = str(row[11]) if row[11] is not None else "[]"

                if not cid or (old_queue == "HUMAN_REVIEW" and old_dept is None):
                    held_preserved += 1
                    self.db.conn.execute(
                        "UPDATE grievances SET policy_version = ? WHERE grievance_id = ?",
                        (snapshot.version_id, gid),
                    )
                    continue

                pol = resolve_policy_from_snapshot(snapshot, cid, taluka)
                if pol.department_id is None or pol.sla_days is None:
                    held_preserved += 1
                    self.db.conn.execute(
                        "UPDATE grievances SET policy_version = ? WHERE grievance_id = ?",
                        (snapshot.version_id, gid),
                    )
                    continue

                orig_dt = _parse_orig_date(sub_at, sub_date, now)
                new_due = (orig_dt + timedelta(days=pol.sla_days)).date().isoformat()
                missing, invalid = validate_answers_json(answers_raw, pol.required_fields, field_defs)
                gaps = sorted(set(missing + invalid))
                gaps_json = json.dumps(gaps)
                new_queue = "HUMAN_REVIEW" if pol.require_review else old_queue

                self.db.conn.execute(
                    """
                    UPDATE grievances
                    SET department_id = ?, assignee = ?, sla_days = ?, due_date = ?,
                        review_queue = ?, policy_version = ?, missing_fields_json = ?
                    WHERE grievance_id = ?
                    """,
                    (
                        pol.department_id,
                        pol.assignee or old_assignee,
                        pol.sla_days,
                        new_due,
                        new_queue,
                        snapshot.version_id,
                        gaps_json,
                        gid,
                    ),
                )

                try:
                    old_gaps_norm = json.dumps(sorted(set(json.loads(old_gaps_raw))))
                except Exception:
                    old_gaps_norm = old_gaps_raw
                changed = (
                    pol.department_id != old_dept
                    or pol.sla_days != old_sla
                    or new_due != old_due
                    or new_queue != old_queue
                    or gaps_json != old_gaps_norm
                )
                if changed:
                    open_updated += 1
                    self.db.conn.execute(
                        """
                        INSERT INTO audit_logs (
                            grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp
                        ) VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'POLICY_REEVALUATED', ?, ?, ?)
                        """,
                        (
                            gid,
                            f"Live Policy {snapshot.version_id}",
                            (
                                f"[officer={officer_id}] Re-evaluated under {snapshot.version_id}: "
                                f"dept={old_dept}->{pol.department_id}, sla={old_sla}->{pol.sla_days}, "
                                f"due={old_due}->{new_due}, gaps={len(gaps)}"
                            ),
                            now_iso,
                        ),
                    )

            summary = {
                "departments": len(snapshot.departments),
                "categories": len(snapshot.categories),
                "local_rules": len(snapshot.local_rules),
                "fields": len(snapshot.fields),
                "open_reevaluated": open_reevaluated,
                "open_updated": open_updated,
                "held_preserved": held_preserved,
            }
            self.db.conn.execute(
                """
                INSERT INTO policy_versions (version_id, status, source_label, activated_at, summary_json)
                VALUES (?, 'ACTIVE', ?, ?, ?)
                ON CONFLICT (version_id) DO UPDATE SET
                    status = 'ACTIVE',
                    source_label = EXCLUDED.source_label,
                    activated_at = EXCLUDED.activated_at,
                    summary_json = EXCLUDED.summary_json
                """,
                (snapshot.version_id, source_label or snapshot.version_id, now_iso, json.dumps(summary)),
            )

            self.db.registry.run_on_ticket_event(
                "POLICY_CHANGED",
                "",
                {"version_id": snapshot.version_id, "summary": summary, "timestamp": now_iso},
                conn=self.db.conn,
            )
            self.db.conn.commit()
        except Exception:
            self.db.conn.rollback()
            raise

        # Post-commit zero-restart classifier reload
        reloaded = False
        engine = decision_engine or self.decision_engine
        if engine is not None and hasattr(engine, "reload_categories"):
            active_cats = self.db.get_categories()
            engine.reload_categories(active_cats)
            reloaded = True

        return ActivationResult(
            version_id=snapshot.version_id,
            activated=True,
            already_active=False,
            departments_upserted=len(snapshot.departments),
            categories_upserted=len(snapshot.categories),
            local_rules_count=len(snapshot.local_rules),
            fields_count=len(snapshot.fields),
            open_tickets_reevaluated=open_reevaluated,
            open_tickets_updated=open_updated,
            held_tickets_preserved=held_preserved,
            reloaded_categories=reloaded,
        )

    def get_intake_schema(self, category_id: str, taluka: str = "") -> dict[str, Any]:
        snap = self.load_active_snapshot()
        if snap is None:
            return {"policy_version": "V1", "required_fields": [], "fields": [], "evidence_mode": "officer_note"}
        pol = resolve_policy_from_snapshot(snap, category_id, taluka)
        fmap = {f["field_id"]: f for f in snap.fields}
        field_list = [fmap[fid] for fid in pol.required_fields if fid in fmap]
        return {
            "policy_version": pol.policy_version,
            "category_id": category_id,
            "taluka": taluka,
            "required_fields": list(pol.required_fields),
            "fields": field_list,
            "evidence_mode": pol.evidence_mode,
            "escalation_hours": list(pol.escalation_hours),
        }

    def submit_supplement_answers(
        self, grievance_id: str, new_answers: dict[str, Any]
    ) -> dict[str, Any] | None:
        row = self.db.conn.execute(
            "SELECT category_id, broad_location_taluka, answers_json FROM grievances WHERE grievance_id = ?",
            (grievance_id,),
        ).fetchone()
        if not row:
            return None
        cid = str(row[0]) if row[0] is not None else ""
        taluka = str(row[1] or "")
        existing: dict[str, Any] = {}
        if row[2]:
            try:
                loaded = json.loads(str(row[2]))
                if isinstance(loaded, dict):
                    existing = loaded
            except json.JSONDecodeError:
                existing = {}
        merged = {**existing, **new_answers}
        merged_json = json.dumps(merged)

        snap = self.load_active_snapshot()
        missing: list[str] = []
        invalid: list[str] = []
        if snap is not None and cid:
            pol = resolve_policy_from_snapshot(snap, cid, taluka)
            fmap = {f["field_id"]: f for f in snap.fields}
            missing, invalid = validate_answers_json(merged, pol.required_fields, fmap)
        gaps = sorted(set(missing + invalid))
        try:
            self.db.conn.execute(
                "UPDATE grievances SET answers_json = ?, missing_fields_json = ? WHERE grievance_id = ?",
                (merged_json, json.dumps(gaps), grievance_id),
            )
            self.db.conn.commit()
        except Exception:
            self.db.conn.rollback()
            raise
        return {
            "grievance_id": grievance_id,
            "answers": merged,
            "missing_fields": missing,
            "invalid_fields": invalid,
            "remaining_gaps": gaps,
        }


def register_e01(
    registry: ExtensionRegistry,
    db: Any,
    *,
    decision_engine: Any | None = None,
) -> PolicyActivationService:
    """Register E01 live policy hooks onto the shared ExtensionRegistry."""
    svc = PolicyActivationService(db, decision_engine=decision_engine)
    registry.resolve_policy = svc.resolve_policy
    registry.reload_categories = lambda: db.get_categories()
    registry.mark_registered("E01")
    return svc
