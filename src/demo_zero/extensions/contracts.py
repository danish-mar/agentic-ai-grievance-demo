from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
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
    """Effective policy resolved for a (category_id, taluka) pair.

    When ``assignee`` is ``None``, callers resolve the default duty officer from ``department_id``.
    """

    category_id: str
    taluka: str
    policy_version: str = "V1"
    department_id: str | None = None
    assignee: str | None = None
    sla_days: int | None = None
    require_review: bool = False
    required_fields: tuple[str, ...] = ()
    evidence_mode: str = "officer_note"
    evidence_required: bool = False
    escalation_hours: tuple[int, int] = (24, 12)
    matched_local_rule: bool = False


@dataclass(frozen=True)
class TextCheckResult:
    """Result of adversarial / prompt-injection screening.

    ``blocked_instruction`` is kept separate from ``sanitized_text`` so raw attacker
    commands are never forwarded downstream or emitted into public traces.
    """

    allowed: bool = True
    flagged: bool = False
    risk_codes: tuple[str, ...] = ()
    sanitized_text: str | None = None
    blocked_instruction: str = ""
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
    """Returns the active category rows.

    Callers in the governance activation layer are responsible for calling
    ``decision_engine.reload_categories(cats)`` *after* the DB transaction commits.
    """

    def __call__(self) -> list[dict[str, Any]]: ...


@runtime_checkable
class CheckTextHook(Protocol):
    def __call__(self, text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult: ...


@runtime_checkable
class OnTicketSaveHook(Protocol):
    """Transactional save hook.

    Implementations share the caller's ``conn`` and must NEVER call ``commit()``,
    ``rollback()``, re-acquire the app lock, or invoke external network services.
    """

    def __call__(self, grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult: ...


@runtime_checkable
class CanCloseHook(Protocol):
    def __call__(
        self,
        grievance_id: str,
        *,
        actor: str = "HUMAN_OFFICER",
        target_status: str = "Resolved",
    ) -> ClosureGateResult: ...


@runtime_checkable
class OnTicketEventHook(Protocol):
    """Transactional lifecycle event hook.

    Implementations share the caller's ``conn`` and must NEVER call ``commit()``,
    ``rollback()``, re-acquire the app lock, or invoke external network services.
    """

    def __call__(
        self,
        event_type: str,
        grievance_id: str,
        payload: dict[str, Any],
        conn: Any = None,
    ) -> HookResult: ...


def noop_resolve_policy(category_id: str, taluka: str = "") -> PolicyResolution:
    return PolicyResolution(category_id=category_id, taluka=taluka)


def noop_reload_categories() -> list[dict[str, Any]]:
    return []


def noop_check_text(text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult:
    return TextCheckResult(allowed=True, flagged=False, sanitized_text=text, source=source)


def noop_on_ticket_save(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
    return HookResult(ok=True, handled=False, metadata={"grievance_id": grievance_id})


def noop_can_close(
    grievance_id: str,
    *,
    actor: str = "HUMAN_OFFICER",
    target_status: str = "Resolved",
) -> ClosureGateResult:
    return ClosureGateResult(allowed=True)


def noop_on_ticket_event(
    event_type: str,
    grievance_id: str,
    payload: dict[str, Any],
    conn: Any = None,
) -> HookResult:
    return HookResult(
        ok=True,
        handled=False,
        metadata={"event_type": event_type, "grievance_id": grievance_id},
    )


@dataclass
class ExtensionRegistry:
    """Single seam exposing all extension contracts with ordered multi-handler composition.

    ``on_ticket_save``, ``on_ticket_event``, and ``can_close`` execute handlers in
    deterministic registration order so multiple extensions (e.g. E03 + E05 on save,
    E03 + E04 on close) never overwrite one another.
    """

    clock: Clock = field(default_factory=SystemClock)
    resolve_policy: ResolvePolicyHook = noop_resolve_policy
    reload_categories: ReloadCategoriesHook = noop_reload_categories
    check_text: CheckTextHook = noop_check_text
    on_ticket_save_handlers: list[OnTicketSaveHook] = field(default_factory=list)
    can_close_handlers: list[CanCloseHook] = field(default_factory=list)
    on_ticket_event_handlers: list[OnTicketEventHook] = field(default_factory=list)
    registered_extensions: set[str] = field(default_factory=set)

    def mark_registered(self, ext_code: str) -> None:
        self.registered_extensions.add(ext_code.strip().upper())

    def register_on_ticket_save(self, handler: OnTicketSaveHook, *, ext_code: str | None = None) -> None:
        self.on_ticket_save_handlers.append(handler)
        if ext_code:
            self.mark_registered(ext_code)

    def register_can_close(self, handler: CanCloseHook, *, ext_code: str | None = None) -> None:
        self.can_close_handlers.append(handler)
        if ext_code:
            self.mark_registered(ext_code)

    def register_on_ticket_event(self, handler: OnTicketEventHook, *, ext_code: str | None = None) -> None:
        self.on_ticket_event_handlers.append(handler)
        if ext_code:
            self.mark_registered(ext_code)

    def run_on_ticket_save(
        self,
        grievance_id: str,
        ticket: dict[str, Any],
        conn: Any = None,
    ) -> list[HookResult]:
        """Run all save handlers in registration order; exceptions propagate to roll back the write."""
        if not self.on_ticket_save_handlers:
            return [noop_on_ticket_save(grievance_id, ticket, conn=conn)]
        return [handler(grievance_id, ticket, conn=conn) for handler in self.on_ticket_save_handlers]

    def run_on_ticket_event(
        self,
        event_type: str,
        grievance_id: str,
        payload: dict[str, Any],
        conn: Any = None,
    ) -> list[HookResult]:
        """Run all event handlers in registration order; exceptions propagate to roll back the write."""
        if not self.on_ticket_event_handlers:
            return [noop_on_ticket_event(event_type, grievance_id, payload, conn=conn)]
        return [handler(event_type, grievance_id, payload, conn=conn) for handler in self.on_ticket_event_handlers]

    def check_can_close(
        self,
        grievance_id: str,
        *,
        actor: str = "HUMAN_OFFICER",
        target_status: str = "Resolved",
    ) -> ClosureGateResult:
        """Evaluate all closure gates; denies if ANY registered handler denies."""
        if not self.can_close_handlers:
            return noop_can_close(grievance_id, actor=actor, target_status=target_status)
        allowed = True
        reasons: list[str] = []
        blocking_ids: list[str] = []
        requires_evidence = False
        for handler in self.can_close_handlers:
            res = handler(grievance_id, actor=actor, target_status=target_status)
            if not res.allowed:
                allowed = False
            reasons.extend(res.reasons)
            blocking_ids.extend(res.blocking_task_ids)
            if res.requires_evidence:
                requires_evidence = True
        return ClosureGateResult(
            allowed=allowed,
            reasons=tuple(reasons),
            blocking_task_ids=tuple(blocking_ids),
            requires_evidence=requires_evidence,
        )

    def validate_enabled_flags(self, flags: dict[str, bool]) -> None:
        """Fail fast when an enabled E01..E07 flag has no real extension registered."""
        missing = sorted(
            code.upper()
            for code, enabled in flags.items()
            if enabled and code.upper() not in self.registered_extensions
        )
        if missing:
            raise RuntimeError(
                f"Enabled extension flag(s) have no registered handler: {', '.join(missing)}"
            )
