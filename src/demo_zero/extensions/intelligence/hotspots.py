from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..contracts import Clock, ExtensionRegistry, SystemClock
from ..migrations import ExtensionMigration, register_migration

E06_MIGRATION_ID = "intelligence_003_hotspot_proposals"
DEFAULT_MIN_INCIDENTS = 3
DEFAULT_MIN_GAP_DAYS = 14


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


def _norm_area(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def _apply_intelligence_003_hotspot_proposals(conn: Any, is_postgres: bool) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hotspot_proposals (
            proposal_id TEXT PRIMARY KEY,
            category_id TEXT NOT NULL,
            taluka TEXT NOT NULL,
            locality TEXT NOT NULL,
            incident_count INTEGER NOT NULL,
            case_ids_json TEXT NOT NULL,
            incident_dates_json TEXT NOT NULL,
            summary TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PROPOSED',
            reviewed_by TEXT,
            review_note TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (category_id, taluka, locality, case_ids_json)
        )
        """
    )


def get_e06_migration() -> ExtensionMigration:
    return ExtensionMigration(
        migration_id=E06_MIGRATION_ID,
        module="intelligence",
        apply=_apply_intelligence_003_hotspot_proposals,
    )


def register_e06_migrations() -> None:
    register_migration(get_e06_migration())


def _select_separate_incidents(
    records: list[dict[str, Any]],
    *,
    min_gap_days: int,
) -> list[dict[str, Any]]:
    """Collapse duplicate bursts (by incident_group_id) and enforce >= min_gap_days spacing."""
    # First collapse multiple reports of the same incident group into one representative (earliest date).
    grouped: dict[str, dict[str, Any]] = {}
    singles: list[dict[str, Any]] = []
    for rec in sorted(records, key=lambda r: (r["event_dt"], r["grievance_id"])):
        grp = rec.get("incident_group_id")
        if grp:
            key = str(grp)
            if key not in grouped:
                grouped[key] = rec
        else:
            singles.append(rec)

    candidates = sorted([*grouped.values(), *singles], key=lambda r: (r["event_dt"], r["grievance_id"]))
    selected: list[dict[str, Any]] = []
    gap = timedelta(days=max(0, int(min_gap_days)))
    for rec in candidates:
        if not selected:
            selected.append(rec)
            continue
        if rec["event_dt"] - selected[-1]["event_dt"] >= gap:
            selected.append(rec)
    return selected


def count_distinct_repaired_incidents(
    conn: Any,
    category_id: str,
    taluka: str,
    locality: str,
    *,
    min_gap_days: int = DEFAULT_MIN_GAP_DAYS,
    window_days: int | None = None,
    clock: Clock | None = None,
) -> int:
    """Count distinct already-repaired incidents in one (category, taluka, locality) (D-19 safe).

    - Isolates strictly by taluka + locality so identical locality names in different talukas never mix.
    - Excludes unresolved, disputed, and held tickets.
    - Collapses same-incident duplicate groups and ignores tickets older than window_days.
    """
    t_norm = _norm_area(taluka)
    l_norm = _norm_area(locality)
    if not category_id or not t_norm or not l_norm:
        return 0
    cutoff: datetime | None = None
    if window_days is not None:
        cutoff = _utc_now(clock) - timedelta(days=max(1, int(window_days)))

    rows = conn.execute(
        """
        SELECT grievance_id, broad_location_taluka, broad_location_locality,
               incident_group_id, resolved_at, resolution_date, submitted_at, submission_date
        FROM grievances
        WHERE category_id = ?
          AND department_id IS NOT NULL
          AND status IN ('Resolved', 'Closed')
          AND COALESCE(disputed, 0) = 0
        """,
        (category_id,),
    ).fetchall()
    eligible: list[dict[str, Any]] = []
    for r in rows:
        if _norm_area(r[1]) != t_norm or _norm_area(r[2]) != l_norm:
            continue
        ev_dt = _parse_utc(r[4]) or _parse_utc(r[5]) or _parse_utc(r[6]) or _parse_utc(r[7])
        if ev_dt is None:
            continue
        if cutoff is not None and ev_dt < cutoff:
            continue
        eligible.append(
            {
                "grievance_id": str(r[0]),
                "incident_group_id": str(r[3]) if r[3] is not None else None,
                "event_dt": ev_dt,
            }
        )
    return len(_select_separate_incidents(eligible, min_gap_days=min_gap_days))


def detect_hotspots(
    conn: Any,
    *,
    min_incidents: int = DEFAULT_MIN_INCIDENTS,
    min_gap_days: int = DEFAULT_MIN_GAP_DAYS,
    clock: Clock | None = None,
    enabled: bool = True,
) -> list[dict[str, Any]]:
    """Detect chronic recurring hotspots from already-repaired separate incidents.

    Multiple reports of one incident (same incident_group_id or within min_gap_days)
    count as one. Never commits or rolls back; caller owns the transaction.
    """
    if not enabled:
        return []
    req_count = max(2, int(min_incidents))
    gap_days = max(0, int(min_gap_days))
    now_iso = _utc_now(clock).isoformat(timespec="seconds")

    rows = conn.execute(
        """
        SELECT grievance_id, category_id, broad_location_taluka, broad_location_locality,
               incident_group_id, resolved_at, resolution_date, submitted_at, submission_date
        FROM grievances
        WHERE category_id IS NOT NULL
          AND department_id IS NOT NULL
          AND status IN ('Resolved', 'Closed')
          AND COALESCE(disputed, 0) = 0
        """
    ).fetchall()

    buckets: dict[tuple[str, str, str], tuple[str, str, list[dict[str, Any]]]] = {}
    for r in rows:
        gid = str(r[0])
        cat_id = str(r[1])
        taluka_raw = str(r[2] or "").strip()
        locality_raw = str(r[3] or "").strip()
        t_norm = _norm_area(taluka_raw)
        l_norm = _norm_area(locality_raw)
        if not t_norm or not l_norm:
            continue
        ev_dt = _parse_utc(r[5]) or _parse_utc(r[6]) or _parse_utc(r[7]) or _parse_utc(r[8])
        if ev_dt is None:
            continue
        key = (cat_id, t_norm, l_norm)
        if key not in buckets:
            buckets[key] = (taluka_raw, locality_raw, [])
        buckets[key][2].append(
            {
                "grievance_id": gid,
                "incident_group_id": str(r[4]) if r[4] is not None else None,
                "event_dt": ev_dt,
            }
        )

    created: list[dict[str, Any]] = []
    for (cat_id, _t_norm, _l_norm), (taluka_raw, locality_raw, records) in sorted(buckets.items()):
        distinct = _select_separate_incidents(records, min_gap_days=gap_days)
        if len(distinct) < req_count:
            continue
        case_ids = [rec["grievance_id"] for rec in distinct]
        dates = [rec["event_dt"].date().isoformat() for rec in distinct]
        case_ids_json = json.dumps(case_ids)
        dates_json = json.dumps(dates)
        proposal_id = f"HS-{uuid.uuid4().hex[:12].upper()}"
        summary = (
            f"{len(case_ids)} separate repaired incidents in {locality_raw}, {taluka_raw} "
            f"(>= {gap_days}d apart): possible cause, needs inspection."
        )
        cur = conn.execute(
            """
            INSERT INTO hotspot_proposals
                (proposal_id, category_id, taluka, locality, incident_count,
                 case_ids_json, incident_dates_json, summary, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PROPOSED', ?, ?)
            ON CONFLICT (category_id, taluka, locality, case_ids_json) DO NOTHING
            """,
            (
                proposal_id,
                cat_id,
                taluka_raw,
                locality_raw,
                len(case_ids),
                case_ids_json,
                dates_json,
                summary,
                now_iso,
                now_iso,
            ),
        )
        if getattr(cur, "rowcount", 0) == 0:
            continue
        created.append(
            {
                "proposal_id": proposal_id,
                "category_id": cat_id,
                "taluka": taluka_raw,
                "locality": locality_raw,
                "incident_count": len(case_ids),
                "case_ids": case_ids,
                "incident_dates": dates,
                "summary": summary,
                "status": "PROPOSED",
                "reviewed_by": None,
                "review_note": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
        )
    return created


def list_hotspot_proposals(conn: Any, *, status: str | None = None) -> list[dict[str, Any]]:
    if status:
        rows = conn.execute(
            """
            SELECT proposal_id, category_id, taluka, locality, incident_count,
                   case_ids_json, incident_dates_json, summary, status,
                   reviewed_by, review_note, created_at, updated_at
            FROM hotspot_proposals WHERE status = ? ORDER BY created_at DESC, proposal_id DESC
            """,
            (status,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT proposal_id, category_id, taluka, locality, incident_count,
                   case_ids_json, incident_dates_json, summary, status,
                   reviewed_by, review_note, created_at, updated_at
            FROM hotspot_proposals ORDER BY created_at DESC, proposal_id DESC
            """
        ).fetchall()
    return [
        {
            "proposal_id": str(r[0]),
            "category_id": str(r[1]),
            "taluka": str(r[2]),
            "locality": str(r[3]),
            "incident_count": int(r[4]),
            "case_ids": json.loads(str(r[5])),
            "incident_dates": json.loads(str(r[6])),
            "summary": str(r[7]),
            "status": str(r[8]),
            "reviewed_by": str(r[9]) if r[9] is not None else None,
            "review_note": str(r[10]) if r[10] is not None else None,
            "created_at": str(r[11]),
            "updated_at": str(r[12]),
        }
        for r in rows
    ]


def review_hotspot_proposal(
    conn: Any,
    proposal_id: str,
    decision: str,
    *,
    officer_id: str,
    note: str = "",
    clock: Clock | None = None,
) -> dict[str, Any] | None:
    """Officer approves or dismisses a hotspot proposal. Never commits or rolls back."""
    target = decision.strip().upper()
    if target not in {"APPROVED", "DISMISSED"}:
        raise ValueError(f"Invalid hotspot review decision: {decision!r} (expected APPROVED or DISMISSED)")
    now_iso = _utc_now(clock).isoformat(timespec="seconds")
    cur = conn.execute(
        """
        UPDATE hotspot_proposals
        SET status = ?, reviewed_by = ?, review_note = ?, updated_at = ?
        WHERE proposal_id = ?
        """,
        (target, officer_id, note.strip(), now_iso, proposal_id),
    )
    if getattr(cur, "rowcount", 0) == 0:
        return None
    matches = [p for p in list_hotspot_proposals(conn) if p["proposal_id"] == proposal_id]
    return matches[0] if matches else None


def register_e06(registry: ExtensionRegistry, *, enabled: bool = True) -> None:
    if not enabled:
        return
    register_e06_migrations()
    registry.mark_registered("E06")
