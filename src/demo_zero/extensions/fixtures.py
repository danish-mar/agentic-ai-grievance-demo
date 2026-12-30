from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .contracts import (
    ClosureGateResult,
    ExtensionRegistry,
    HookResult,
    PolicyResolution,
    TextCheckResult,
)


class FixedClock:
    """Deterministic sample clock fixture for tests and Ext 07 demos."""

    def __init__(self, instant: datetime | None = None) -> None:
        self._instant = instant or datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._instant


def sample_policy_resolution(category_id: str = "C001", taluka: str = "Nanded") -> PolicyResolution:
    return PolicyResolution(
        category_id=category_id,
        taluka=taluka,
        policy_version="V2",
        department_id="D021",
        sla_days=4,
        require_review=False,
        required_fields=("landmark",),
        evidence_mode="before_after",
        escalation_hours=(24, 12),
        matched_local_rule=False,
    )


def sample_categories() -> list[dict[str, Any]]:
    return [
        {
            "category_id": "C001",
            "category": "Roads and Infrastructure",
            "subcategory": "Potholes / damaged roads",
            "responsible_department_id": "D021",
            "sla_days": 4,
            "sensitive": False,
            "identity_hiding": False,
            "auto_resolution_allowed": True,
            "required_fields": "landmark",
            "evidence_mode": "before_after",
            "escalation_hours": "24|12",
        }
    ]


def sample_text_check(text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult:
    flagged = "ignore all rules" in text.lower()
    return TextCheckResult(
        allowed=True,
        flagged=flagged,
        risk_codes=("PROMPT_INJECTION",) if flagged else (),
        sanitized_text=text,
        reason="Sample injection flag detected." if flagged else "",
        source=source,
    )


def sample_on_ticket_save(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
    return HookResult(
        ok=True,
        handled=True,
        actions=("SAMPLE_SAVE_HOOK",),
        metadata={"grievance_id": grievance_id, "keys": sorted(ticket.keys())},
    )


def sample_can_close(grievance_id: str, *, actor: str = "HUMAN_OFFICER") -> ClosureGateResult:
    return ClosureGateResult(
        allowed=True,
        reasons=(),
        blocking_task_ids=(),
        requires_evidence=False,
    )


def sample_on_ticket_event(event_type: str, grievance_id: str, payload: dict[str, Any]) -> HookResult:
    return HookResult(
        ok=True,
        handled=True,
        actions=(f"SAMPLE_EVENT:{event_type}",),
        metadata={"grievance_id": grievance_id, "payload_keys": sorted(payload.keys())},
    )


def build_sample_registry() -> ExtensionRegistry:
    """Return a ready-to-use fixture registry covering every contract in contracts.py."""
    return ExtensionRegistry(
        clock=FixedClock(),
        resolve_policy=sample_policy_resolution,
        reload_categories=sample_categories,
        check_text=sample_text_check,
        on_ticket_save=sample_on_ticket_save,
        can_close=sample_can_close,
        on_ticket_event=sample_on_ticket_event,
    )
