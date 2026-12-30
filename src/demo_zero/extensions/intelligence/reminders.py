from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..contracts import Clock, ExtensionRegistry, SystemClock
from ..migrations import ExtensionMigration, register_migration

REMINDERS_MIGRATION_ID = "intelligence_004_follow_up_reminders"
DEFAULT_INTERVAL_HOURS = 24
DEFAULT_MAX_REMINDERS = 3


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
        d = date.fromisoformat(raw)
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _apply_intelligence_004_follow_up_reminders(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS follow_up_reminders (
            reminder_id TEXT PRIMARY KEY,
            grievance_id TEXT NOT NULL,
            reminder_number INTEGER NOT NULL,
            channel TEXT NOT NULL DEFAULT 'SIMULATED',
            message TEXT NOT NULL,
            needs_human_followup INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE (grievance_id, reminder_number)
        )
        """
    )


def get_reminders_migration() -> ExtensionMigration:
    return ExtensionMigration(
        migration_id=REMINDERS_MIGRATION_ID,
        module="intelligence",
        apply=_apply_intelligence_004_follow_up_reminders,
    )


def register_reminders_migrations() -> None:
    register_migration(get_reminders_migration())


def run_reminder_check(
    conn: Any,
    *,
    clock: Clock | None = None,
    interval_hours: int = DEFAULT_INTERVAL_HOURS,
    max_reminders: int = DEFAULT_MAX_REMINDERS,
    enabled: bool = True,
) -> list[dict[str, Any]]:
    """Send simulated follow-up reminders to citizens who have not replied yet.

    CRITICAL INVARIANTS:
    - Simulated messages only (no external network/SMS/email calls).
    - Flags urgent or sensitive tickets with ``needs_human_followup = 1``.
    - **Silence NEVER closes a ticket** — never modifies ``grievances.status``.
    - Never commits or rolls back; caller owns the transaction.
    """
    if not enabled:
        return []
    now = _utc_now(clock)
    now_iso = now.isoformat(timespec="seconds")
    wait_delta = timedelta(hours=max(1, int(interval_hours)))
    cap = max(1, int(max_reminders))
    created: list[dict[str, Any]] = []

    rows = conn.execute(
        """
        SELECT grievance_id, status, priority, sensitive, identity_hiding,
               resolved_at, submitted_at, submission_date, missing_fields_json
        FROM grievances
        WHERE status NOT IN ('Resolved', 'Closed')
          AND COALESCE(data_origin, 'LIVE_DEMO') != 'SYNTHETIC_DEMO'
        """
    ).fetchall()

    for r in rows:
        gid = str(r[0])
        status = str(r[1] or "")
        raw_missing = r[8]
        missing_fields: list[Any] = []
        if raw_missing:
            try:
                parsed = json.loads(str(raw_missing))
                if isinstance(parsed, list):
                    missing_fields = parsed
            except (ValueError, TypeError):
                missing_fields = []
        needs_info = bool(missing_fields)
        if not needs_info and status != "Pending Citizen Confirmation":
            continue

        priority = str(r[2] or "MEDIUM").upper()
        is_sensitive = bool(r[3]) or bool(r[4])
        needs_human = 1 if (is_sensitive or priority in {"HIGH", "CRITICAL"}) else 0

        last_row = conn.execute(
            """
            SELECT MAX(reminder_number), MAX(created_at)
            FROM follow_up_reminders WHERE grievance_id = ?
            """,
            (gid,),
        ).fetchone()
        count = int(last_row[0]) if last_row and last_row[0] is not None else 0
        if count >= cap:
            continue

        ref_dt = (
            _parse_utc(last_row[1])
            if (last_row and last_row[1])
            else (_parse_utc(r[5]) or _parse_utc(r[6]) or _parse_utc(r[7]))
        )
        if ref_dt is None or (now - ref_dt) < wait_delta:
            continue

        next_num = count + 1
        reminder_id = f"REM-{uuid.uuid4().hex[:12].upper()}"
        if needs_info:
            # Never include complaint text, phone numbers, or other PII.
            msg = (
                f"[SIMULATED] Reminder #{next_num} for ticket {gid}: missing information "
                "is required to process your complaint. Please provide the requested details. "
                "Your ticket remains open."
            )
        elif needs_human:
            msg = (
                f"[SIMULATED] Reminder #{next_num} for ticket {gid}: awaiting your reply. "
                "Your ticket remains open and has been flagged for human follow-up."
            )
        else:
            msg = (
                f"[SIMULATED] Reminder #{next_num} for ticket {gid}: please confirm whether "
                "the issue is resolved or dispute to reopen. Your ticket remains open."
            )
        cur = conn.execute(
            """
            INSERT INTO follow_up_reminders
                (reminder_id, grievance_id, reminder_number, channel, message, needs_human_followup, created_at)
            VALUES (?, ?, ?, 'SIMULATED', ?, ?, ?)
            ON CONFLICT (grievance_id, reminder_number) DO NOTHING
            """,
            (reminder_id, gid, next_num, msg, needs_human, now_iso),
        )
        if getattr(cur, "rowcount", 0) == 0:
            continue
        created.append(
            {
                "reminder_id": reminder_id,
                "grievance_id": gid,
                "reminder_number": next_num,
                "channel": "SIMULATED",
                "message": msg,
                "needs_human_followup": bool(needs_human),
                "created_at": now_iso,
            }
        )

    return created


def list_reminders(conn: Any, *, grievance_id: str | None = None) -> list[dict[str, Any]]:
    if grievance_id is not None:
        rows = conn.execute(
            """
            SELECT reminder_id, grievance_id, reminder_number, channel, message, needs_human_followup, created_at
            FROM follow_up_reminders WHERE grievance_id = ? ORDER BY reminder_number ASC
            """,
            (grievance_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT reminder_id, grievance_id, reminder_number, channel, message, needs_human_followup, created_at
            FROM follow_up_reminders ORDER BY created_at DESC, reminder_number DESC
            """
        ).fetchall()
    return [
        {
            "reminder_id": str(r[0]),
            "grievance_id": str(r[1]),
            "reminder_number": int(r[2]),
            "channel": str(r[3]),
            "message": str(r[4]),
            "needs_human_followup": bool(r[5]),
            "created_at": str(r[6]),
        }
        for r in rows
    ]


def register_reminders(registry: ExtensionRegistry, *, enabled: bool = True) -> None:
    if not enabled:
        return
    register_reminders_migrations()
    registry.mark_registered("E05_REMINDERS")
