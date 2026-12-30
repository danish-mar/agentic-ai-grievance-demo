from __future__ import annotations

from typing import Any

from flask import Blueprint


def run_time_checks(db: Any, registry: Any, flags: dict[str, bool]) -> dict[str, int]:
    """Run escalation (E07) and simulated reminder (E05) checks inside caller's transaction.

    Never commits or rolls back; caller owns the atomic clock + checks transaction.
    """
    from . import escalation as _e07
    from . import reminders as _e05

    esc_count = 0
    rem_count = 0
    clock = getattr(registry, "clock", None) or getattr(db, "clock", None)
    if flags.get("E07", False):
        esc_created = _e07.run_escalation_check(
            db.conn,
            clock=clock,
            resolve_policy=getattr(registry, "resolve_policy", None),
            enabled=True,
        )
        esc_count = len(esc_created)
    if flags.get("E05", False):
        rem_created = _e05.run_reminder_check(
            db.conn,
            clock=clock,
            enabled=True,
        )
        rem_count = len(rem_created)
    return {"escalations": esc_count, "reminders": rem_count}


def register_routes(bp: Blueprint) -> None:
    """Placeholder registration hook for intelligence routes (expanded in G2)."""
    return None
