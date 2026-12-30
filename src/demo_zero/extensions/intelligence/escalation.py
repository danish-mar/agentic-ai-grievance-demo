from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..contracts import (
    Clock,
    ExtensionRegistry,
    HookResult,
    PolicyResolution,
    ResolvePolicyHook,
    SystemClock,
    noop_resolve_policy,
)
from ..migrations import ExtensionMigration, register_migration

E07_MIGRATION_ID = "intelligence_002_escalation_events"

LEVEL_ROLES: dict[int, str] = {
    0: "duty officer",
    1: "supervisor",
    2: "senior officer",
    3: "human intervention needed",
}
MAX_ESCALATION_LEVEL = 3
DEFAULT_ESCALATION_HOURS: tuple[int, int] = (24, 12)


def _utc_now(clock: Clock | None) -> datetime:
    now = (clock or SystemClock()).now()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        # Treat date-only due_date as end-of-day UTC so "due today" is not prematurely overdue.
        d = date.fromisoformat(raw)
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_hours(hours: tuple[int, ...] | list[int] | None) -> tuple[int, int]:
    if not hours:
        return DEFAULT_ESCALATION_HOURS
    h1 = max(1, int(hours[0]))
    h2 = max(1, int(hours[1])) if len(hours) >= 2 else h1
    return h1, h2


def _hours_for_level(level: int, escalation_hours: tuple[int, int]) -> int | None:
    h1, h2 = _normalize_hours(escalation_hours)
    if level == 1:
        return h1
    if level == 2:
        return h2
    return None


def _build_message(
    grievance_id: str,
    level: int,
    role_label: str,
    trigger_reason: str,
    policy_version: str,
    level_due_at: str | None,
) -> str:
    due_part = f" Next check due {level_due_at}." if level_due_at else " Terminal level — manual review required."
    return (
        f"[SIMULATED] Ticket {grievance_id} escalated to Level {level} ({role_label}) "
        f"due to {trigger_reason} (policy {policy_version}).{due_part}"
    )


def _apply_intelligence_002_escalation_events(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS escalation_events (
            event_id TEXT PRIMARY KEY,
            grievance_id TEXT NOT NULL,
            escalation_cycle INTEGER NOT NULL,
            level INTEGER NOT NULL,
            role_label TEXT NOT NULL,
            trigger_reason TEXT NOT NULL,
            policy_version TEXT,
            level_due_at TEXT,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (grievance_id, escalation_cycle, level)
        )
        """
    )


def get_e07_migration() -> ExtensionMigration:
    return ExtensionMigration(
        migration_id=E07_MIGRATION_ID,
        module="intelligence",
        apply=_apply_intelligence_002_escalation_events,
    )


def register_e07_migrations() -> None:
    register_migration(get_e07_migration())


def _insert_escalation_event(
    conn: Any,
    *,
    grievance_id: str,
    escalation_cycle: int,
    level: int,
    trigger_reason: str,
    policy: PolicyResolution,
    now: datetime,
) -> dict[str, Any] | None:
    """Insert a unique escalation step idempotently without touching submitted_at or due_date."""
    if level < 1 or level > MAX_ESCALATION_LEVEL:
        return None
    role_label = LEVEL_ROLES[level]
    step_hours = _hours_for_level(level, _normalize_hours(policy.escalation_hours))
    level_due_at = (
        (now + timedelta(hours=step_hours)).isoformat(timespec="seconds")
        if step_hours is not None
        else None
    )
    now_iso = now.isoformat(timespec="seconds")
    event_id = f"ESC-{uuid.uuid4().hex[:12].upper()}"
    message = _build_message(
        grievance_id, level, role_label, trigger_reason, policy.policy_version, level_due_at
    )
    cur = conn.execute(
        """
        INSERT INTO escalation_events
            (event_id, grievance_id, escalation_cycle, level, role_label, trigger_reason,
             policy_version, level_due_at, message, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (grievance_id, escalation_cycle, level) DO NOTHING
        """,
        (
            event_id,
            grievance_id,
            int(escalation_cycle),
            int(level),
            role_label,
            trigger_reason,
            policy.policy_version,
            level_due_at,
            message,
            now_iso,
        ),
    )
    if getattr(cur, "rowcount", 0) == 0:
        return None

    # Update ONLY extension escalation fields monotonically; NEVER reset submitted_at or erase due_date.
    conn.execute(
        "UPDATE grievances SET escalation_level = ?, level_due_at = ? "
        "WHERE grievance_id = ? AND COALESCE(escalation_level, 0) < ?",
        (int(level), level_due_at, grievance_id, int(level)),
    )
    return {
        "event_id": event_id,
        "grievance_id": grievance_id,
        "escalation_cycle": int(escalation_cycle),
        "level": int(level),
        "role_label": role_label,
        "trigger_reason": trigger_reason,
        "policy_version": policy.policy_version,
        "level_due_at": level_due_at,
        "message": message,
        "created_at": now_iso,
    }


def _max_cycle(conn: Any, grievance_id: str) -> int:
    row = conn.execute(
        "SELECT MAX(escalation_cycle) FROM escalation_events WHERE grievance_id = ?",
        (grievance_id,),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def start_dispute_escalation(
    conn: Any,
    grievance_id: str,
    *,
    clock: Clock | None = None,
    resolve_policy: ResolvePolicyHook | None = None,
) -> dict[str, Any] | None:
    """Start or advance escalation monotonically when a ticket is disputed.

    Level 0 (duty officer) -> 1 (supervisor) -> 2 (senior officer) -> 3 (human intervention needed).
    Never lowers escalation_level, skips Resolved/Closed tickets, moves at most +1 level,
    and never commits, rolls back, or overwrites submitted_at / due_date.
    """
    row = conn.execute(
        "SELECT category_id, broad_location_taluka, status, escalation_level "
        "FROM grievances WHERE grievance_id = ?",
        (grievance_id,),
    ).fetchone()
    if not row:
        return None
    status = str(row[2] or "")
    if status in ("Resolved", "Closed"):
        return None
    current_level = max(0, int(row[3] or 0))
    if current_level >= MAX_ESCALATION_LEVEL:
        return None
    next_level = current_level + 1
    cat_id = str(row[0]) if row[0] is not None else ""
    taluka = str(row[1] or "")
    policy = (resolve_policy or noop_resolve_policy)(cat_id, taluka)
    cycle = _max_cycle(conn, grievance_id) + 1
    return _insert_escalation_event(
        conn,
        grievance_id=grievance_id,
        escalation_cycle=cycle,
        level=next_level,
        trigger_reason="DISPUTE",
        policy=policy,
        now=_utc_now(clock),
    )


DEFAULT_TRIAGE_LIMIT_HOURS = 24


def run_escalation_check(
    conn: Any,
    *,
    clock: Clock | None = None,
    resolve_policy: ResolvePolicyHook | None = None,
    enabled: bool = True,
    triage_limit_hours: int = DEFAULT_TRIAGE_LIMIT_HOURS,
) -> list[dict[str, Any]]:
    """Evaluate active tickets idempotently and advance due escalation steps.

    - Skips Resolved / Closed tickets.
    - Escalates held / unclassified tickets (category_id IS NULL or department_id IS NULL)
      only after ``triage_limit_hours`` from ``submitted_at``, without assigning any dept/WO.
    - Repeating at the same clock instant creates zero duplicate rows.
    - Never commits or rolls back; caller owns the transaction.
    """
    if not enabled:
        return []
    now = _utc_now(clock)
    resolver = resolve_policy or noop_resolve_policy
    triage_delta = timedelta(hours=max(1, int(triage_limit_hours)))
    created: list[dict[str, Any]] = []

    rows = conn.execute(
        """
        SELECT grievance_id, category_id, department_id, broad_location_taluka,
               status, due_date, escalation_level, level_due_at, submitted_at, submission_date
        FROM grievances
        WHERE status NOT IN ('Resolved', 'Closed')
        """
    ).fetchall()

    for r in rows:
        gid = str(r[0])
        is_held = r[1] is None or r[2] is None
        cat_id = str(r[1]) if r[1] is not None else ""
        taluka = str(r[3] or "")
        due_dt = _parse_utc(r[5])
        esc_level = int(r[6] or 0)
        level_due_dt = _parse_utc(r[7])
        submitted_dt = _parse_utc(r[8]) or _parse_utc(r[9])
        policy = resolver(cat_id, taluka) if not is_held else noop_resolve_policy("", taluka)

        if esc_level == 0:
            if is_held:
                if submitted_dt is not None and (now - submitted_dt) >= triage_delta:
                    cycle = _max_cycle(conn, gid) + 1
                    ev = _insert_escalation_event(
                        conn,
                        grievance_id=gid,
                        escalation_cycle=cycle,
                        level=1,
                        trigger_reason="TRIAGE_TIMEOUT",
                        policy=policy,
                        now=now,
                    )
                    if ev is not None:
                        created.append(ev)
            elif due_dt is not None and due_dt < now:
                cycle = _max_cycle(conn, gid) + 1
                ev = _insert_escalation_event(
                    conn,
                    grievance_id=gid,
                    escalation_cycle=cycle,
                    level=1,
                    trigger_reason="MISSED_DEADLINE",
                    policy=policy,
                    now=now,
                )
                if ev is not None:
                    created.append(ev)
        elif esc_level < MAX_ESCALATION_LEVEL and level_due_dt is not None and level_due_dt <= now:
            cycle = max(1, _max_cycle(conn, gid))
            ev = _insert_escalation_event(
                conn,
                grievance_id=gid,
                escalation_cycle=cycle,
                level=esc_level + 1,
                trigger_reason="LEVEL_TIMEOUT",
                policy=policy,
                now=now,
            )
            if ev is not None:
                created.append(ev)

    return created


def get_escalation_timeline(conn: Any, grievance_id: str) -> list[dict[str, Any]]:
    """Return the ordered escalation timeline for a ticket across all dispute cycles."""
    rows = conn.execute(
        """
        SELECT event_id, grievance_id, escalation_cycle, level, role_label,
               trigger_reason, policy_version, level_due_at, message, created_at
        FROM escalation_events
        WHERE grievance_id = ?
        ORDER BY escalation_cycle ASC, level ASC
        """,
        (grievance_id,),
    ).fetchall()
    return [
        {
            "event_id": str(r[0]),
            "grievance_id": str(r[1]),
            "escalation_cycle": int(r[2]),
            "level": int(r[3]),
            "role_label": str(r[4]),
            "trigger_reason": str(r[5]),
            "policy_version": str(r[6]) if r[6] is not None else None,
            "level_due_at": str(r[7]) if r[7] is not None else None,
            "message": str(r[8]),
            "created_at": str(r[9]),
        }
        for r in rows
    ]


def build_e07_event_handler(
    *,
    clock: Clock | None = None,
    resolve_policy: ResolvePolicyHook | None = None,
):
    """Return a transactional OnTicketEventHook that starts escalation on DISPUTED."""

    def _handle(
        event_type: str,
        grievance_id: str,
        payload: dict[str, Any],
        conn: Any = None,
    ) -> HookResult:
        if conn is None or event_type != "DISPUTED":
            return HookResult(ok=True, handled=False, metadata={"event_type": event_type})
        ev = start_dispute_escalation(
            conn,
            grievance_id,
            clock=clock,
            resolve_policy=resolve_policy,
        )
        if ev is None:
            return HookResult(ok=True, handled=False, metadata={"event_type": event_type})
        return HookResult(
            ok=True,
            handled=True,
            actions=("ESCALATION_STARTED",),
            metadata={"event_id": ev["event_id"], "level": ev["level"], "cycle": ev["escalation_cycle"]},
        )

    return _handle


def register_e07(
    registry: ExtensionRegistry,
    *,
    enabled: bool = True,
    clock: Clock | None = None,
    resolve_policy: ResolvePolicyHook | None = None,
) -> None:
    """Register E07 escalation ladder hooks into ExtensionRegistry when enabled."""
    if not enabled:
        return
    register_e07_migrations()
    registry.register_on_ticket_event(
        build_e07_event_handler(
            clock=clock or registry.clock,
            resolve_policy=resolve_policy or registry.resolve_policy,
        ),
        ext_code="E07",
    )
