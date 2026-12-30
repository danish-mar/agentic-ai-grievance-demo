from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """Clock hook so extensions (e.g. Ext 07 simulated SLA clock) can swap time cleanly."""

    def now(self) -> datetime: ...


class SystemClock:
    """Default wall-clock returning timezone-aware UTC timestamps."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


@dataclass(frozen=True)
class PolicyResolution:
    category_id: str
    taluka: str
    policy_version: str = "V1"
    department_id: str | None = None
    sla_days: int | None = None
    require_review: bool = False
    required_fields: tuple[str, ...] = ()
    evidence_mode: str = "officer_note"
    escalation_hours: tuple[int, int] = (24, 12)
    matched_local_rule: bool = False


@dataclass(frozen=True)
class TextCheckResult:
    allowed: bool = True
    flagged: bool = False
    risk_codes: tuple[str, ...] = ()
    sanitized_text: str | None = None
    reason: str = ""
    source: str = "CITIZEN_INPUT"


@dataclass(frozen=True)
class ClosureGateResult:
    allowed: bool = True
    reasons: tuple[str, ...] = ()
    blocking_task_ids: tuple[str, ...] = ()
    requires_evidence: bool = False


@dataclass(frozen=True)
class HookResult:
    ok: bool = True
    handled: bool = False
    actions: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ResolvePolicyHook(Protocol):
    def __call__(self, category_id: str, taluka: str = "") -> PolicyResolution: ...


@runtime_checkable
class ReloadCategoriesHook(Protocol):
    def __call__(self) -> list[dict[str, Any]]: ...


@runtime_checkable
class CheckTextHook(Protocol):
    def __call__(self, text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult: ...


@runtime_checkable
class OnTicketSaveHook(Protocol):
    def __call__(self, grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult: ...


@runtime_checkable
class CanCloseHook(Protocol):
    def __call__(self, grievance_id: str, *, actor: str = "HUMAN_OFFICER") -> ClosureGateResult: ...


@runtime_checkable
class OnTicketEventHook(Protocol):
    def __call__(self, event_type: str, grievance_id: str, payload: dict[str, Any]) -> HookResult: ...


def noop_resolve_policy(category_id: str, taluka: str = "") -> PolicyResolution:
    return PolicyResolution(category_id=category_id, taluka=taluka)


def noop_reload_categories() -> list[dict[str, Any]]:
    return []


def noop_check_text(text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult:
    return TextCheckResult(allowed=True, flagged=False, sanitized_text=text, source=source)


def noop_on_ticket_save(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
    return HookResult(ok=True, handled=False, metadata={"grievance_id": grievance_id})


def noop_can_close(grievance_id: str, *, actor: str = "HUMAN_OFFICER") -> ClosureGateResult:
    return ClosureGateResult(allowed=True)


def noop_on_ticket_event(event_type: str, grievance_id: str, payload: dict[str, Any]) -> HookResult:
    return HookResult(
        ok=True,
        handled=False,
        metadata={"event_type": event_type, "grievance_id": grievance_id},
    )


@dataclass
class ExtensionRegistry:
    """Single seam exposing all extension contracts with safe no-op defaults."""

    clock: Clock = field(default_factory=SystemClock)
    resolve_policy: ResolvePolicyHook = noop_resolve_policy
    reload_categories: ReloadCategoriesHook = noop_reload_categories
    check_text: CheckTextHook = noop_check_text
    on_ticket_save: OnTicketSaveHook = noop_on_ticket_save
    can_close: CanCloseHook = noop_can_close
    on_ticket_event: OnTicketEventHook = noop_on_ticket_event
