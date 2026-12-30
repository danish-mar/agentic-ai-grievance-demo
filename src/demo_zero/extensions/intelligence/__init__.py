"""Intelligence extensions package (E02: prompt injection, E07: escalation, E06: hotspots, reminders)."""

from .injection import (
    E02_MIGRATION_ID,
    build_e02_text_checker,
    check_text_for_injection,
    get_blocked_badge,
    get_e02_migration,
    list_security_events,
    log_security_event,
    register_e02,
    register_e02_migrations,
    render_blocked_badge_html,
)

__all__ = [
    "E02_MIGRATION_ID",
    "build_e02_text_checker",
    "check_text_for_injection",
    "get_blocked_badge",
    "get_e02_migration",
    "list_security_events",
    "log_security_event",
    "register_e02",
    "register_e02_migrations",
    "render_blocked_badge_html",
]
