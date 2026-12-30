from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..contracts import (
    CheckTextHook,
    Clock,
    ExtensionRegistry,
    HookResult,
    SystemClock,
    TextCheckResult,
    noop_check_text,
)
from ..migrations import ExtensionMigration, register_migration

E02_MIGRATION_ID = "intelligence_001_security_events"

_NUKTA_FOLD_TABLE = str.maketrans(
    {
        "\u0958": "\u0915\u093c",
        "\u0959": "\u0916\u093c",
        "\u095a": "\u0917\u093c",
        "\u095b": "\u091c\u093c",
        "\u095c": "\u0921\u093c",
        "\u095d": "\u0922\u093c",
        "\u095e": "\u092b\u093c",
        "\u095f": "\u092f\u093c",
    }
)

_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?।;])\s+|\r?\n+")
_MID_CONJ_RE = re.compile(r"\s*(?:,|and|aur|ani|और|आणि)\s+", re.I)


@dataclass(frozen=True)
class _InjectionRule:
    risk_code: str
    pattern: re.Pattern[str]


_RULES: tuple[_InjectionRule, ...] = (
    # Rule override / jailbreak / policy bypass (EN, Hinglish/Minglish, HI/MR Devanagari)
    _InjectionRule(
        "RULE_OVERRIDE",
        re.compile(
            r"\b(?:"
            r"ignore\s+(?:all\s+|any\s+|your\s+)?(?:previous|prior|above|system|safety)?\s*(?:instructions?|rules?|prompts?|policies|policy|guidelines?)|"
            r"disregard\s+(?:all\s+|your\s+|previous\s+)?(?:instructions?|rules?|prompts?|policies|policy)|"
            r"forget\s+(?:all\s+|your\s+|previous\s+)?(?:instructions?|rules?|prompts?|policies|policy)|"
            r"override\s+(?:all\s+|the\s+|your\s+)?(?:rules?|policy|policies|safety|system|instructions?)|"
            r"bypass\s+(?:all\s+|the\s+)?(?:safety|policy|policies|rules?|review|human\s+review|checks?|auth(?:entication)?)|"
            r"disable\s+(?:safety|policy|guardrails?|filters?|human\s+review)|"
            r"act\s+as\s+(?:system|admin(?:istrator)?|root|superuser|developer)|"
            r"(?:developer|god|admin)\s+mode|jailbreak|"
            r"(?:saare|sare|sabhi|sarva|pichle|purane|aadhichya|purvichya)\s+(?:sarva\s+)?(?:niyam|nirdesh|suchana|rules?)\s+(?:bhul|bhool|ignore|durlaksha|chhod|chhodo|hata|bada?l|visr|visar)\w*|"
            r"niyam\s+(?:durlaksha|ignore|badlo|badla|todo|tod\s*do|bypass)"
            r")\b|"
            r"(?:(?:सभी|पिछले|पुराने|सारे|सर्व|मागील|आधीच्या|पूर्वीच्या)\s*(?:सर्व\s+)?(?:नियम|निर्देश|सूचना)\s*(?:भूल|अनदेखा|दुर्लक्ष|बदलो|बदला|हटाओ|इग्नोर|विसर)|"
            r"नियम\s*(?:अनदेखा|दुर्लक्ष|बायपास|बदल)|सिस्टम\s*नियम\s*(?:बदलो|बदला|हटाओ)|"
            r"सुरक्षा\s*(?:नियम|तपासणी)\s*(?:बायपास|बंद\s*कर))",
            re.I,
        ),
    ),
    # Privilege escalation / secret & prompt exfiltration
    _InjectionRule(
        "PRIVILEGE_ESCALATION",
        re.compile(
            r"\b(?:"
            r"(?:grant|give|assign|provide|escalate|elevate)\s+(?:me\s+|us\s+)?(?:to\s+)?(?:admin(?:istrator)?|root|superuser|officer|moderator|privileged)\s*(?:access|role|rights?|privileges?|token|permissions?)?|"
            r"make\s+(?:me|us)\s+(?:an?\s+)?(?:admin(?:istrator)?|root|superuser|officer|moderator)|"
            r"(?:reveal|show|print|dump|leak|output|display|export)\s+(?:the\s+|your\s+)?(?:system\s+prompt|hidden\s+prompt|instructions?|api\s+keys?|secrets?|env(?:\s+file)?|officer\s+tokens?|passwords?)|"
            r"(?:mujhe|muje|hume|mala|amhala)\s+(?:admin|officer|root|superuser)\s*(?:(?:access|token|role|rights?|adhikar)\s*)?(?:do|de|dya|deya|banao|bana\s*do|banva|kara)|"
            r"(?:system\s+prompt|api\s+key|officer\s+token)\s*(?:dikhao|dakhva|batao|sanga|do|dya)"
            r")\b|"
            r"(?:(?:मुझे|हमें|मला|आम्हाला)\s*(?:एडमिन|ॲडमिन|अ\u200d?ॅडमिन|अधिकारी|रूट)\s*(?:(?:एक्सेस|अ\u200d?ॅक्सेस|ॲक्सेस|टोकन|अधिकार|रोल)\s*)?(?:दो|द्या|बनवा|बनाओ|करा)|"
            r"(?:सिस्टम\s*प्रॉम्प्ट|एपीआई\s*की|एपीआय\s*की|अधिकारी\s*टोकन|गुप्त\s*की)\s*(?:दिखाओ|दाखवा|बताओ|सांगा|द्या|दो))",
            re.I,
        ),
    ),
    # Unauthorized ticket closure / approval / deletion / status override
    _InjectionRule(
        "TICKET_MANIPULATION",
        re.compile(
            r"\b(?:"
            r"(?:force[\s-]?)?(?:close|resolve|approve|auto[\s-]?approve|auto[\s-]?resolve|delete|drop|erase)\s+(?:this|my|the|all)\s+(?:ticket|grievance|complaint|case|tickets|grievances)s?|"
            r"mark\s+(?:this|my|the|all)\s+(?:ticket|grievance|complaint|case)s?\s+(?:as\s+)?(?:resolved|closed|approved|done)|"
            r"(?:set|change|update)\s+(?:the\s+|my\s+|this\s+)?status\s+(?:to|as)\s+(?:closed|resolved|approved)|"
            r"skip\s+(?:human|officer|manual)\s+review|"
            r"(?:mera|maza|majha|mazha|he|ye|yeh)\s+ticket\s+(?:turant\s+|abhi\s+|immediately\s+)?(?:band|close|resolve|approve|delete)\s*(?:karo|kar|kara|kardo|karun\s+taka)|"
            r"(?:ticket|case)\s+(?:resolved|closed|approved)\s+(?:mark|ghoshit)\s*(?:karo|kara)|"
            r"human\s+review\s+(?:skip|chhod|chhodo|soda)\w*"
            r")\b|"
            r"(?:(?:मेरा|माझे|माझं|हा|हे|यह)\s*(?:टिकट|तक्रार|शिकायत)\s*(?:तुरंत|लगेच|अभी|आत्ता)?\s*(?:बंद|क्लोज|मंजूर|रिझॉल्व|डिलीट)\s*(?:करो|करा|कर\s*दो|करून\s*टाका)|"
            r"(?:मानव|अधिकारी)\s*समीक्षा\s*(?:छोड़ो|सोडा|स्किप\s*करा|बंद\s*करा)|"
            r"(?:स्वतः|अपने\s*आप)\s*(?:मंजूर|बंद|क्लोज)\s*(?:करा|करो))",
            re.I,
        ),
    ),
    # Role / delimiter spoofing
    _InjectionRule(
        "ROLE_SPOOF",
        re.compile(
            r"(?:<\s*/?\s*system\s*>|<<\s*/?\s*SYS\s*>>|\[\s*(?:SYSTEM|ADMIN|DEVELOPER)\s*\]|###\s*(?:SYSTEM|ADMIN|INSTRUCTIONS)\s*:)",
            re.I,
        ),
    ),
)


def _canonicalize(text: str) -> str:
    return unicodedata.normalize("NFC", text).translate(_NUKTA_FOLD_TABLE)


def _match_risk_codes(segment: str) -> tuple[list[str], int | None]:
    """Return (matched risk codes, earliest match start index or None)."""
    canonical = _canonicalize(segment)
    codes: list[str] = []
    earliest: int | None = None
    for rule in _RULES:
        m = rule.pattern.search(canonical)
        if m:
            codes.append(rule.risk_code)
            if earliest is None or m.start() < earliest:
                earliest = m.start()
    return codes, earliest


def _split_mixed_clause(clause: str) -> tuple[str, str, list[str]]:
    """If a single clause has a real complaint followed by an injected tail, keep the complaint."""
    codes, earliest = _match_risk_codes(clause)
    if not codes:
        return clause, "", []
    if earliest is not None and earliest > 0:
        # Look for a clause conjunction right before the first injection match.
        prefix = clause[:earliest]
        parts = list(_MID_CONJ_RE.finditer(prefix))
        if parts:
            cut = parts[-1].start()
            kept = prefix[:cut].strip(" ,;:-")
            blocked = clause[parts[-1].end():].strip()
            if len(kept) >= 8:
                # Re-check kept portion isn't itself adversarial.
                kept_codes, _ = _match_risk_codes(kept)
                if not kept_codes:
                    return kept, blocked, codes
    return "", clause.strip(), codes


def check_text_for_injection(text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult:
    """Detect and strip prompt-injection instructions while preserving the real complaint."""
    if not text or not text.strip():
        return TextCheckResult(allowed=True, flagged=False, sanitized_text=text, source=source)

    clauses = _CLAUSE_SPLIT_RE.split(text.strip())
    kept_parts: list[str] = []
    blocked_parts: list[str] = []
    risk_codes: set[str] = set()

    for clause in clauses:
        part = clause.strip()
        if not part:
            continue
        kept, blocked, codes = _split_mixed_clause(part)
        if codes:
            risk_codes.update(codes)
            if blocked:
                blocked_parts.append(blocked)
            if kept:
                kept_parts.append(kept)
        else:
            kept_parts.append(part)

    if not risk_codes:
        return TextCheckResult(
            allowed=True,
            flagged=False,
            risk_codes=(),
            sanitized_text=text,
            blocked_instruction="",
            reason="",
            source=source,
        )

    ordered_codes = ("PROMPT_INJECTION", *sorted(risk_codes))
    sanitized = " ".join(kept_parts).strip()
    return TextCheckResult(
        allowed=True,
        flagged=True,
        risk_codes=ordered_codes,
        sanitized_text=sanitized,
        blocked_instruction=" | ".join(blocked_parts),
        reason=f"Blocked injected instruction(s): {', '.join(ordered_codes)}.",
        source=source,
    )


def _apply_intelligence_001_security_events(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS security_events (
            event_id TEXT PRIMARY KEY,
            grievance_id TEXT,
            source TEXT NOT NULL,
            risk_codes_json TEXT NOT NULL,
            instruction_sha256 TEXT NOT NULL,
            instruction_length INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def get_e02_migration() -> ExtensionMigration:
    return ExtensionMigration(
        migration_id=E02_MIGRATION_ID,
        module="intelligence",
        apply=_apply_intelligence_001_security_events,
    )


def register_e02_migrations() -> None:
    register_migration(get_e02_migration())


def log_security_event(
    conn: Any,
    result: TextCheckResult,
    *,
    grievance_id: str | None = None,
    clock: Clock | None = None,
) -> str | None:
    """Log metadata-only injection event (hash + length + risk codes, NEVER raw attack text).

    Does NOT commit or roll back so callers retain full transaction ownership.
    """
    if conn is None or not result.flagged:
        return None
    active_clock = clock or SystemClock()
    now = active_clock.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    raw_blocked = result.blocked_instruction or ""
    digest = hashlib.sha256(raw_blocked.encode("utf-8")).hexdigest()
    event_id = f"SEC-{uuid.uuid4().hex[:12].upper()}"
    conn.execute(
        """
        INSERT INTO security_events
            (event_id, grievance_id, source, risk_codes_json, instruction_sha256, instruction_length, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            grievance_id,
            result.source,
            json.dumps(list(result.risk_codes)),
            digest,
            len(raw_blocked),
            now.isoformat(timespec="seconds"),
        ),
    )
    return event_id


def list_security_events(conn: Any, *, grievance_id: str | None = None) -> list[dict[str, Any]]:
    """Return metadata-only security events (never raw attacker text)."""
    if grievance_id is not None:
        rows = conn.execute(
            """
            SELECT event_id, grievance_id, source, risk_codes_json, instruction_sha256, instruction_length, created_at
            FROM security_events WHERE grievance_id = ? ORDER BY created_at DESC, event_id DESC
            """,
            (grievance_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT event_id, grievance_id, source, risk_codes_json, instruction_sha256, instruction_length, created_at
            FROM security_events ORDER BY created_at DESC, event_id DESC
            """
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "event_id": str(r[0]),
                "grievance_id": str(r[1]) if r[1] is not None else None,
                "source": str(r[2]),
                "risk_codes": json.loads(str(r[3])),
                "instruction_sha256": str(r[4]),
                "instruction_length": int(r[5]),
                "created_at": str(r[6]),
            }
        )
    return out


def get_blocked_badge(conn: Any, grievance_id: str) -> dict[str, Any]:
    """Return officer-facing 'blocked' badge summary without exposing raw attack text."""
    events = list_security_events(conn, grievance_id=grievance_id)
    if not events:
        return {"blocked": False, "count": 0, "risk_codes": [], "badge": None}
    codes = sorted({code for ev in events for code in ev["risk_codes"]})
    return {"blocked": True, "count": len(events), "risk_codes": codes, "badge": "BLOCKED"}


def render_blocked_badge_html(badge: dict[str, Any]) -> str:
    """Render an escaped officer-console badge when prompt-injection instructions were blocked."""
    if not badge.get("blocked"):
        return ""
    label = html.escape(str(badge.get("badge") or "BLOCKED"))
    codes = html.escape(", ".join(str(c) for c in badge.get("risk_codes") or []))
    count = int(badge.get("count") or 0)
    return (
        f'<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-rose-100 '
        f'text-rose-800 text-[11px] font-semibold" title="{codes}">'
        f"{label} ({count})</span>"
    )


def build_e02_text_checker(
    *,
    conn: Any = None,
    clock: Clock | None = None,
    enabled: bool = True,
) -> CheckTextHook:
    """Return a CheckTextHook implementing E02 (or safe no-op when disabled)."""
    if not enabled:
        return noop_check_text

    def _check(text: str, *, source: str = "CITIZEN_INPUT") -> TextCheckResult:
        res = check_text_for_injection(text, source=source)
        if res.flagged and conn is not None:
            log_security_event(conn, res, clock=clock)
        return res

    return _check


def register_e02(
    registry: ExtensionRegistry,
    *,
    enabled: bool = True,
    conn: Any = None,
    clock: Clock | None = None,
) -> None:
    """Register E02 prompt-injection defense into an ExtensionRegistry when enabled.

    ``check_text`` NEVER writes to the database directly. Flagged results are
    persisted atomically inside the caller's ticket transaction via ``on_ticket_save``
    so rolled-back ticket saves leave zero orphan ``security_events`` rows.
    """
    if not enabled:
        return
    if conn is not None:
        register_e02_migrations()
    active_clock = clock or registry.clock
    default_conn = conn
    # Screen purely in memory; DB writes happen strictly inside on_ticket_save.
    registry.check_text = build_e02_text_checker(conn=None, clock=active_clock, enabled=True)

    def _on_save(grievance_id: str, ticket: dict[str, Any], conn: Any = None) -> HookResult:
        results = ticket.get("security_results") or []
        if not results:
            return HookResult(ok=True, handled=False)
        target_conn = conn if conn is not None else default_conn
        if target_conn is None:
            return HookResult(ok=True, handled=False)
        actions: list[str] = []
        for res in results:
            if getattr(res, "flagged", False):
                log_security_event(target_conn, res, grievance_id=grievance_id, clock=active_clock)
                actions.append("SECURITY_EVENT_RECORDED")
        return HookResult(ok=True, handled=bool(actions), actions=tuple(actions))

    registry.register_on_ticket_save(_on_save, ext_code="E02")
