from __future__ import annotations

import json
import secrets
from typing import Any

from ..contracts import ClosureGateResult, ExtensionRegistry, HookResult
from ..migrations import ExtensionMigration, register_migration, run_extension_migrations

TASK_STATUSES: frozenset[str] = frozenset(
    {"OPEN", "BLOCKED", "IN_PROGRESS", "DONE", "FROZEN", "CANCELLED"}
)
CLOSED_TASK_STATUSES: frozenset[str] = frozenset({"DONE", "CANCELLED"})
DEFAULT_SENIOR_OFFICER = "senior_supervisor"


class TaskValidationError(ValueError):
    """Raised when task creation, dependency update, or transition violates E03 rules."""


def _apply_e03_migration(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_tasks (
            task_id TEXT PRIMARY KEY,
            grievance_id TEXT NOT NULL,
            title TEXT NOT NULL,
            department_id TEXT NOT NULL,
            assignee TEXT,
            status TEXT NOT NULL DEFAULT 'OPEN',
            required INTEGER NOT NULL DEFAULT 1,
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            frozen_reason TEXT,
            escalated_to TEXT,
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_transfers (
            transfer_id TEXT PRIMARY KEY,
            task_id TEXT,
            grievance_id TEXT NOT NULL,
            from_department_id TEXT NOT NULL,
            to_department_id TEXT NOT NULL,
            from_assignee TEXT,
            to_assignee TEXT,
            progress_made INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            loop_detected INTEGER NOT NULL DEFAULT 0,
            officer_id TEXT NOT NULL DEFAULT 'duty_officer',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_tasks_grievance ON ticket_tasks (grievance_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_transfers_task ON task_transfers (task_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_transfers_grievance ON task_transfers (grievance_id)"
    )


E03_MIGRATION = ExtensionMigration(
    migration_id="operations_001_e03_tasks_and_transfers",
    module="operations",
    apply=_apply_e03_migration,
)
register_migration(E03_MIGRATION)


def _parse_deps(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except (TypeError, ValueError):
        pass
    return []


def _unmet(depends_on: list[str], tasks_by_id: dict[str, dict[str, Any]]) -> list[str]:
    """Prerequisites still to be finished. A cancelled task will never finish, so nobody waits for it."""
    return [d for d in depends_on if tasks_by_id.get(d, {}).get("status") not in CLOSED_TASK_STATUSES]


def _task_names(task_ids: list[str], tasks_by_id: dict[str, dict[str, Any]], separator: str = ", ") -> str:
    return separator.join(str(tasks_by_id.get(t, {}).get("title") or t) for t in task_ids)


def _format_task(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["depends_on"] = _parse_deps(d.get("depends_on_json"))
    d["required"] = bool(d.get("required", 1))
    return d


def _detect_cycle(graph: dict[str, list[str]], start_id: str, candidate_deps: list[str]) -> list[str] | None:
    """Return a cycle path if adding start_id -> candidate_deps creates a cycle, else None."""
    if start_id in candidate_deps:
        return [start_id, start_id]

    visited: set[str] = set()
    stack: list[tuple[str, list[str]]] = [(dep, [start_id, dep]) for dep in candidate_deps]
    while stack:
        node, path = stack.pop()
        if node == start_id:
            return path
        if node in visited:
            continue
        visited.add(node)
        for nxt in graph.get(node, []):
            if nxt == start_id:
                return [*path, nxt]
            if nxt not in visited:
                stack.append((nxt, [*path, nxt]))
    return None


class TaskService:
    """E03 Department Tasks, DAG dependencies, closure gate, and A->B->A loop breaker."""

    def __init__(self, db: Any, *, senior_officer: str = DEFAULT_SENIOR_OFFICER) -> None:
        self.db = db
        self.senior_officer = senior_officer.strip() or DEFAULT_SENIOR_OFFICER

    def _now_iso(self) -> str:
        return self.db.clock.now().isoformat(timespec="seconds")

    def _get_dept(self, department_id: str, conn: Any) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT department_id, department_name, mock_webhook_id FROM departments WHERE department_id = ?",
            (department_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_tasks(self, grievance_id: str, *, conn: Any = None) -> list[dict[str, Any]]:
        c = conn or self.db.conn
        rows = c.execute(
            "SELECT * FROM ticket_tasks WHERE grievance_id = ? ORDER BY created_at ASC, task_id ASC",
            (grievance_id,),
        ).fetchall()
        return [_format_task(r) for r in rows]

    def get_task(self, task_id: str, *, conn: Any = None) -> dict[str, Any] | None:
        c = conn or self.db.conn
        row = c.execute("SELECT * FROM ticket_tasks WHERE task_id = ?", (task_id,)).fetchone()
        return _format_task(row) if row else None

    def list_transfers(self, grievance_id: str, *, task_id: str | None = None, conn: Any = None) -> list[dict[str, Any]]:
        c = conn or self.db.conn
        if task_id:
            rows = c.execute(
                "SELECT * FROM task_transfers WHERE grievance_id = ? AND task_id = ? ORDER BY created_at ASC, transfer_id ASC",
                (grievance_id, task_id),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM task_transfers WHERE grievance_id = ? ORDER BY created_at ASC, transfer_id ASC",
                (grievance_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["progress_made"] = bool(d.get("progress_made", 0))
            d["loop_detected"] = bool(d.get("loop_detected", 0))
            out.append(d)
        return out

    def create_task(
        self,
        grievance_id: str,
        title: str,
        department_id: str,
        *,
        assignee: str = "",
        required: bool = True,
        depends_on: list[str] | None = None,
        notes: str = "",
        officer_id: str = "duty_officer",
    ) -> dict[str, Any]:
        conn = self.db.conn
        clean_title = title.strip()
        if not clean_title:
            raise TaskValidationError("Task title is required.")
        g_row = conn.execute(
            "SELECT grievance_id FROM grievances WHERE grievance_id = ?", (grievance_id,)
        ).fetchone()
        if not g_row:
            raise TaskValidationError(f"Unknown grievance_id: {grievance_id}")
        dept = self._get_dept(department_id, conn)
        if not dept:
            raise TaskValidationError(f"Unknown department_id: {department_id}")

        existing = self.list_tasks(grievance_id, conn=conn)
        existing_map = {t["task_id"]: t for t in existing}
        deps = list(dict.fromkeys(str(d).strip() for d in (depends_on or []) if str(d).strip()))
        for dep_id in deps:
            if dep_id not in existing_map:
                raise TaskValidationError(
                    f"Dependency task {dep_id!r} not found on grievance {grievance_id}."
                )

        task_id = f"TSK-{grievance_id}-{len(existing) + 1:02d}-{secrets.token_hex(2).upper()}"
        graph = {t["task_id"]: t["depends_on"] for t in existing}
        cycle = _detect_cycle(graph, task_id, deps)
        if cycle:
            raise TaskValidationError(
                f"Circular task dependency rejected: {_task_names(cycle, existing_map, ' -> ')}"
            )

        unmet = _unmet(deps, existing_map)
        status = "BLOCKED" if unmet else "OPEN"
        now_iso = self._now_iso()
        clean_assignee = assignee.strip() or f"{department_id}_officer"

        try:
            conn.execute(
                """
                INSERT INTO ticket_tasks (
                    task_id, grievance_id, title, department_id, assignee, status,
                    required, depends_on_json, frozen_reason, escalated_to, notes,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                """,
                (
                    task_id,
                    grievance_id,
                    clean_title,
                    department_id,
                    clean_assignee,
                    status,
                    1 if required else 0,
                    json.dumps(deps),
                    notes.strip() or None,
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'E03_TASK_CREATED', 'E03 Task Dependencies', ?, ?)
                """,
                (
                    grievance_id,
                    f"[officer={officer_id}] Created task {task_id} ({clean_title}) for {department_id} status={status} depends_on={deps}",
                    now_iso,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        created = self.get_task(task_id, conn=conn)
        assert created is not None
        return created

    def set_dependencies(
        self,
        task_id: str,
        depends_on: list[str],
        *,
        officer_id: str = "duty_officer",
    ) -> dict[str, Any]:
        conn = self.db.conn
        task = self.get_task(task_id, conn=conn)
        if not task:
            raise TaskValidationError(f"Unknown task_id: {task_id}")
        grievance_id = task["grievance_id"]
        siblings = self.list_tasks(grievance_id, conn=conn)
        sib_map = {t["task_id"]: t for t in siblings}

        new_deps = list(dict.fromkeys(str(d).strip() for d in depends_on if str(d).strip()))
        for dep_id in new_deps:
            if dep_id == task_id:
                raise TaskValidationError(
                    f"Circular task dependency rejected: {_task_names([task_id, task_id], sib_map, ' -> ')}"
                )
            if dep_id not in sib_map:
                raise TaskValidationError(
                    f"Dependency task {dep_id!r} not found on grievance {grievance_id}."
                )

        graph = {t["task_id"]: t["depends_on"] for t in siblings}
        cycle = _detect_cycle(graph, task_id, new_deps)
        if cycle:
            raise TaskValidationError(
                f"Circular task dependency rejected: {_task_names(cycle, sib_map, ' -> ')}"
            )

        unmet = _unmet(new_deps, sib_map)
        new_status = task["status"]
        if task["status"] in {"OPEN", "IN_PROGRESS"} and unmet:
            new_status = "BLOCKED"
        elif task["status"] == "BLOCKED" and not unmet:
            new_status = "OPEN"

        now_iso = self._now_iso()
        try:
            conn.execute(
                "UPDATE ticket_tasks SET depends_on_json = ?, status = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(new_deps), new_status, now_iso, task_id),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'E03_TASK_DEPS_UPDATED', 'E03 Task Dependencies', ?, ?)
                """,
                (
                    grievance_id,
                    f"[officer={officer_id}] Updated deps for {task_id}: depends_on={new_deps} status={new_status}",
                    now_iso,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        updated = self.get_task(task_id, conn=conn)
        assert updated is not None
        return updated

    def update_task_status(
        self,
        task_id: str,
        new_status: str,
        *,
        notes: str = "",
        officer_id: str = "duty_officer",
        unfreeze: bool = False,
        senior_officers: tuple[str, ...] | set[str] | None = None,
    ) -> dict[str, Any]:
        conn = self.db.conn
        target = new_status.strip().upper()
        if target not in TASK_STATUSES:
            raise TaskValidationError(f"Invalid task status: {new_status!r}")
        task = self.get_task(task_id, conn=conn)
        if not task:
            raise TaskValidationError(f"Unknown task_id: {task_id}")
        if task["status"] == "FROZEN" and target != "FROZEN":
            if not unfreeze:
                raise TaskValidationError(
                    f"Task {task_id} is FROZEN due to transfer loop; senior officer must unfreeze it first."
                )
            seniors = {str(n).strip().lower() for n in (senior_officers or ()) if str(n).strip()}
            if not seniors:
                raise PermissionError(
                    "Unfreezing requires SENIOR_OFFICERS to be configured."
                )
            if officer_id.strip().lower() not in seniors:
                raise PermissionError(
                    f"Only a senior officer in SENIOR_OFFICERS may unfreeze task {task_id}."
                )

        grievance_id = task["grievance_id"]
        siblings = self.list_tasks(grievance_id, conn=conn)
        sib_map = {t["task_id"]: t for t in siblings}

        unmet = _unmet(task["depends_on"], sib_map)
        if unmet and (target in {"IN_PROGRESS", "DONE"} or (target == "OPEN" and task["status"] == "BLOCKED")):
            raise TaskValidationError(
                f"\"{task['title']}\" is blocked by unfinished prerequisite(s): {_task_names(unmet, sib_map)}"
            )
        if unmet and target == "OPEN":
            # Reopened or unfrozen while an earlier task is unfinished: it still has to wait.
            target = "BLOCKED"

        now_iso = self._now_iso()
        frozen_reason = None if unfreeze and target != "FROZEN" else task.get("frozen_reason")
        merged_notes = notes.strip() if notes.strip() else task.get("notes")
        unblocked_ids: list[str] = []
        reblocked_ids: list[str] = []
        after = {**sib_map, task_id: {**task, "status": target}}

        try:
            conn.execute(
                """
                UPDATE ticket_tasks
                SET status = ?, frozen_reason = ?, notes = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (target, frozen_reason, merged_notes, now_iso, task_id),
            )
            for sib in siblings:
                if sib["task_id"] == task_id or task_id not in sib["depends_on"]:
                    continue
                must_wait = bool(_unmet(sib["depends_on"], after))
                if sib["status"] == "BLOCKED" and not must_wait:
                    sib_status, changed_ids = "OPEN", unblocked_ids
                elif sib["status"] in {"OPEN", "IN_PROGRESS"} and must_wait:
                    sib_status, changed_ids = "BLOCKED", reblocked_ids
                else:
                    continue
                conn.execute(
                    "UPDATE ticket_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                    (sib_status, now_iso, sib["task_id"]),
                )
                changed_ids.append(sib["task_id"])

            conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'E03_TASK_STATUS', 'E03 Task Dependencies', ?, ?)
                """,
                (
                    grievance_id,
                    f"[officer={officer_id}] Task {task_id}: {task['status']} -> {target}"
                    + (f" (unblocked: {', '.join(unblocked_ids)})" if unblocked_ids else "")
                    + (f" (blocked again: {', '.join(reblocked_ids)})" if reblocked_ids else ""),
                    now_iso,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        updated = self.get_task(task_id, conn=conn)
        assert updated is not None
        updated["unblocked_task_ids"] = unblocked_ids
        updated["reblocked_task_ids"] = reblocked_ids
        return updated

    def transfer_task(
        self,
        task_id: str,
        to_department_id: str,
        *,
        to_assignee: str = "",
        progress_made: bool = False,
        reason: str = "",
        officer_id: str = "duty_officer",
    ) -> dict[str, Any]:
        """Transfer a task between departments and trip the A->B->A no-progress loop breaker."""
        conn = self.db.conn
        task = self.get_task(task_id, conn=conn)
        if not task:
            raise TaskValidationError(f"Unknown task_id: {task_id}")
        if task["status"] == "FROZEN":
            raise TaskValidationError(
                f"Task {task_id} is FROZEN and escalated to {task.get('escalated_to') or self.senior_officer}."
            )
        if task["status"] in CLOSED_TASK_STATUSES:
            raise TaskValidationError(
                f"Cannot transfer {task['status']} task {task_id}."
            )
        dest_dept = self._get_dept(to_department_id, conn)
        if not dest_dept:
            raise TaskValidationError(f"Unknown department_id: {to_department_id}")

        grievance_id = task["grievance_id"]
        from_dept = task["department_id"]
        from_assignee = task.get("assignee") or ""
        new_assignee = to_assignee.strip() or f"{to_department_id}_officer"
        clean_reason = reason.strip()

        history = self.list_transfers(grievance_id, task_id=task_id, conn=conn)
        visited_no_progress: set[str] = {from_dept}
        for prev in reversed(history):
            if prev["progress_made"]:
                break
            visited_no_progress.add(prev["from_department_id"])
            visited_no_progress.add(prev["to_department_id"])

        loop_detected = (not progress_made) and (to_department_id in visited_no_progress) and (to_department_id != from_dept)
        now_iso = self._now_iso()
        transfer_id = f"TR-{task_id}-{len(history) + 1:02d}-{secrets.token_hex(2).upper()}"

        try:
            conn.execute(
                """
                INSERT INTO task_transfers (
                    transfer_id, task_id, grievance_id, from_department_id, to_department_id,
                    from_assignee, to_assignee, progress_made, reason, loop_detected,
                    officer_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transfer_id,
                    task_id,
                    grievance_id,
                    from_dept,
                    to_department_id,
                    from_assignee,
                    new_assignee,
                    1 if progress_made else 0,
                    clean_reason or None,
                    1 if loop_detected else 0,
                    officer_id,
                    now_iso,
                ),
            )
            if loop_detected:
                frozen_reason = (
                    f"Transfer loop detected ({from_dept} -> {to_department_id} revisits "
                    f"previously seen department with no progress); frozen and assigned to {self.senior_officer}."
                )
                conn.execute(
                    """
                    UPDATE ticket_tasks
                    SET status = 'FROZEN', escalated_to = ?, frozen_reason = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (self.senior_officer, frozen_reason, now_iso, task_id),
                )
                conn.execute(
                    """
                    INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                    VALUES (?, 'AI_SYSTEM', 'e03-loop-breaker', NULL, 'E03_LOOP_BREAKER_FROZEN', 'E03 Transfer Loop Breaker', ?, ?)
                    """,
                    (
                        grievance_id,
                        f"[officer={officer_id}] {frozen_reason} (task={task_id})",
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at)
                    VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)
                    """,
                    (
                        f"NTF-E03-{secrets.token_hex(4).upper()}",
                        grievance_id,
                        f"[{grievance_id}] Task {task_id} frozen due to transfer loop and escalated to {self.senior_officer}.",
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE ticket_tasks
                    SET department_id = ?, assignee = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (to_department_id, new_assignee, now_iso, task_id),
                )
                # D-10: record work order on department reassignment.
                wo_id = f"WO-{grievance_id}-REASSIGN-{secrets.token_hex(3).upper()}"
                wo_payload = json.dumps(
                    {
                        "grievance_id": grievance_id,
                        "task_id": task_id,
                        "from_department_id": from_dept,
                        "to_department_id": to_department_id,
                        "assignee": new_assignee,
                        "reason": clean_reason,
                        "officer_id": officer_id,
                    }
                )
                conn.execute(
                    """
                    INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at)
                    VALUES (?, ?, ?, ?, 'REASSIGNED', ?, ?)
                    """,
                    (wo_id, grievance_id, to_department_id, dest_dept["mock_webhook_id"], wo_payload, now_iso),
                )
                conn.execute(
                    """
                    INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                    VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'E03_TASK_TRANSFERRED', 'E03 Task Dependencies', ?, ?)
                    """,
                    (
                        grievance_id,
                        f"[officer={officer_id}] Transferred task {task_id}: {from_dept} -> {to_department_id} progress_made={bool(progress_made)}",
                        now_iso,
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        updated = self.get_task(task_id, conn=conn)
        assert updated is not None
        return {
            "task": updated,
            "transfer_id": transfer_id,
            "loop_detected": loop_detected,
            "escalated_to": self.senior_officer if loop_detected else None,
        }

    def can_close(
        self,
        grievance_id: str,
        *,
        actor: str = "HUMAN_OFFICER",
        target_status: str = "Resolved",
    ) -> ClosureGateResult:
        _ = (actor, target_status)
        tasks = self.list_tasks(grievance_id)
        blocking = [
            t for t in tasks if t["required"] and t["status"] not in CLOSED_TASK_STATUSES
        ]
        if not blocking:
            return ClosureGateResult(allowed=True)
        ids = tuple(t["task_id"] for t in blocking)
        summary = ", ".join(f"{t['title']} [{t['task_id']}] ({t['status']})" for t in blocking)
        return ClosureGateResult(
            allowed=False,
            reasons=(f"Unfinished required task(s): {summary}",),
            blocking_task_ids=ids,
        )

    def on_ticket_event(
        self,
        event_type: str,
        grievance_id: str,
        payload: dict[str, Any],
        conn: Any = None,
    ) -> HookResult:
        """Transactional hook covering D-10: emit REASSIGNED work order & notification on ASSIGNED."""
        if event_type != "ASSIGNED" or conn is None:
            return HookResult(ok=True, handled=False)
        dept_id = str(payload.get("department_id") or "").strip()
        if not dept_id:
            return HookResult(ok=True, handled=False)
        dept = self._get_dept(dept_id, conn)
        if not dept:
            return HookResult(ok=True, handled=False)
        now_iso = str(payload.get("timestamp") or self._now_iso())
        wo_id = f"WO-{grievance_id}-REASSIGN-{secrets.token_hex(3).upper()}"
        assignee = str(payload.get("assignee") or "").strip()
        wo_payload = json.dumps(
            {
                "grievance_id": grievance_id,
                "department_id": dept_id,
                "assignee": assignee,
                "officer_id": str(payload.get("officer_id") or "duty_officer"),
            }
        )
        conn.execute(
            """
            INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?, 'REASSIGNED', ?, ?)
            """,
            (wo_id, grievance_id, dept_id, dept["mock_webhook_id"], wo_payload, now_iso),
        )
        conn.execute(
            """
            INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at)
            VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)
            """,
            (
                f"NTF-REASSIGN-{secrets.token_hex(4).upper()}",
                grievance_id,
                f"[{grievance_id}] Reassigned to {dept['department_name']} ({dept_id})"
                + (f" / {assignee}." if assignee else "."),
                now_iso,
            ),
        )
        return HookResult(
            ok=True,
            handled=True,
            actions=("WORK_ORDER_REASSIGNED", "NOTIFICATION_QUEUED"),
            metadata={"work_order_id": wo_id, "department_id": dept_id},
        )


def register_e03(registry: ExtensionRegistry, db: Any) -> TaskService:
    """Ensure E03 schema exists and register closure gate + D-10 reassignment hook."""
    is_pg = getattr(db, "backend", "sqlite") == "postgres"
    run_extension_migrations(db.conn, is_postgres=is_pg, extra_migrations=[E03_MIGRATION])
    service = TaskService(db)
    registry.register_can_close(service.can_close, ext_code="E03")
    registry.register_on_ticket_event(service.on_ticket_event, ext_code="E03")
    return service
