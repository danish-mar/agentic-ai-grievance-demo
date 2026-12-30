from __future__ import annotations

import csv
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .embeddings import EmbeddingProvider, cosine_similarity, pack_vector, unpack_vector
from .extensions.clock import DBClock
from .extensions.contracts import ExtensionRegistry
from .extensions.migrations import run_extension_migrations


TOKEN_RE = re.compile(r"[a-z0-9]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "in", "on", "at", "near",
    "for", "to", "of", "and", "or", "has", "have", "not", "been", "with",
    "from", "by", "this", "that", "there", "please", "issue", "concern",
}


def tokenize(text: str) -> set[str]:
    return {t for t in TOKEN_RE.findall(text.lower()) if len(t) > 2 and t not in STOPWORDS}


def parse_bool(val: str | bool | int) -> int:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int):
        return 1 if val else 0
    return 1 if str(val).strip().lower() in {"true", "1", "yes"} else 0


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_utc_timestamp(value: str | None) -> datetime | None:
    """Parse date-only (YYYY-MM-DD) or ISO-8601 datetime strings into UTC datetime; return None if invalid."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if _DATE_ONLY_RE.match(raw):
            return datetime.fromisoformat(f"{raw}T00:00:00+00:00")
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def normalize_utc_iso(value: str | None) -> str | None:
    """Normalize a date or ISO datetime string to canonical UTC ISO-8601 (+00:00)."""
    dt = parse_utc_timestamp(value)
    return dt.isoformat(timespec="seconds") if dt is not None else None


_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9\s]+")


def normalize_area(text: str | None) -> str:
    """Normalize a locality or taluka label for conservative area comparison."""
    if not text:
        return ""
    return " ".join(_NON_ALNUM_SPACE_RE.sub(" ", str(text).lower()).split())


def is_same_area(
    taluka_a: str | None,
    locality_a: str | None,
    taluka_b: str | None,
    locality_b: str | None,
) -> bool:
    """Return True only when two grievances refer to the same area without cross-taluka collision."""
    ta = normalize_area(taluka_a)
    tb = normalize_area(taluka_b)
    la = normalize_area(locality_a)
    lb = normalize_area(locality_b)

    # Explicit taluka mismatch or one-sided missing taluka must never be treated as SAME_AREA.
    if ta and tb and ta != tb:
        return False
    if bool(ta) != bool(tb):
        return False

    if la and lb:
        if la == lb:
            return True
        toks_a = set(la.split())
        toks_b = set(lb.split())
        smaller, larger = (toks_a, toks_b) if len(toks_a) <= len(toks_b) else (toks_b, toks_a)
        return len(smaller) >= 2 and smaller.issubset(larger)

    if not la and not lb:
        return bool(ta and tb and ta == tb)

    # One side gives a specific locality and the other only gives a broader taluka.
    return False


@dataclass
class SLAStats:
    tier: str          # CATEGORY | DEPARTMENT | CATEGORY_SMALL_N | DEFAULT
    sample_size: int
    breach_rate: float
    p75_days: float
    overdue_open_count: int = 0
    open_load_ratio: float = 0.0


class InvalidStatusTransitionError(ValueError):
    """Raised when a grievance status transition violates lifecycle, actor, or concurrency rules."""


VALID_STATUSES = frozenset(
    {
        "Submitted",
        "In Progress",
        "Pending Citizen Confirmation",
        "Resolved",
        "Closed",
    }
)

ALLOWED_STATUS_TRANSITIONS: dict[tuple[str, str], frozenset[str]] = {
    # Citizens may confirm ONLY tickets awaiting sign-off (never Submitted or In Progress human-review).
    ("Pending Citizen Confirmation", "CITIZEN"): frozenset({"Closed", "In Progress"}),
    ("Resolved", "CITIZEN"): frozenset({"Closed", "In Progress"}),
    ("Closed", "CITIZEN"): frozenset({"In Progress"}),
    # Officers control operational workflow; no self-loop transitions prevent duplicate audit/notify spam.
    ("Submitted", "HUMAN_OFFICER"): frozenset({"In Progress", "Pending Citizen Confirmation", "Resolved", "Closed"}),
    ("In Progress", "HUMAN_OFFICER"): frozenset({"Pending Citizen Confirmation", "Resolved", "Closed"}),
    ("Pending Citizen Confirmation", "HUMAN_OFFICER"): frozenset({"In Progress", "Resolved", "Closed"}),
    ("Resolved", "HUMAN_OFFICER"): frozenset({"In Progress", "Closed"}),
    ("Closed", "HUMAN_OFFICER"): frozenset({"In Progress"}),
    # Reserved for P1.1 Decision Recall.
    ("Pending Citizen Confirmation", "SYSTEM_RECALL"): frozenset({"In Progress"}),
}


def allowed_transitions_for(current_status: str, actor: str) -> list[str]:
    """Return sorted target statuses permitted for (current_status, actor)."""
    return sorted(ALLOWED_STATUS_TRANSITIONS.get((current_status, actor), frozenset()))


def validate_status_transition(current_status: str, target_status: str, actor: str) -> None:
    """Validate that actor may move a grievance from current_status to target_status."""
    if target_status not in VALID_STATUSES:
        raise ValueError(f"Invalid status: {target_status!r} (expected one of {sorted(VALID_STATUSES)})")
    allowed = ALLOWED_STATUS_TRANSITIONS.get((current_status, actor), frozenset())
    if target_status not in allowed:
        raise InvalidStatusTransitionError(
            f"Transition {current_status!r} -> {target_status!r} is not allowed for actor {actor!r}."
        )


def is_postgres_url(url: str | None) -> bool:
    """Return True when url targets PostgreSQL."""
    if not url:
        return False
    low = url.strip().lower()
    return low.startswith("postgresql://") or low.startswith("postgres://")


def _translate_sql_placeholders(sql: str) -> str:
    """Convert SQLite '?' placeholders to psycopg '%s' outside single-quoted literals."""
    out: list[str] = []
    in_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "%":
            out.append("%%")
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class _HybridRow(dict):
    """Row wrapper supporting both positional (row[0]) and column-name (row['col']) access."""

    def __init__(self, columns: list[str], values: tuple[Any, ...] | list[Any]) -> None:
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class _PostgresCursorAdapter:
    def __init__(self, cur: Any) -> None:
        self._cur = cur
        self.rowcount = cur.rowcount
        self._columns = [d.name for d in (cur.description or [])]

    def _wrap(self, row: Any) -> _HybridRow | None:
        if row is None:
            return None
        if isinstance(row, _HybridRow):
            return row
        if isinstance(row, dict):
            return _HybridRow(list(row.keys()), list(row.values()))
        return _HybridRow(self._columns, row)

    def fetchone(self) -> _HybridRow | None:
        return self._wrap(self._cur.fetchone())

    def fetchall(self) -> list[_HybridRow]:
        return [self._wrap(r) for r in self._cur.fetchall() if r is not None]


class _PostgresConnAdapter:
    """Thin psycopg v3 connection adapter with safe rollback, reconnect, and tx-integrity guards (D-05 / F-01)."""

    _tx_dirty: bool = False

    def __init__(self, database_url: str, conn: Any | None = None) -> None:
        self.database_url = database_url
        self._injected_conn = conn is not None
        self._tx_dirty = False
        self._conn = conn if conn is not None else self._connect()

    def _connect(self) -> Any:
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL targets PostgreSQL, but 'psycopg' is not installed. "
                "Install the optional extra with: uv sync --extra postgres"
            ) from exc
        return psycopg.connect(
            self.database_url,
            connect_timeout=10,
            options="-c idle_in_transaction_session_timeout=30000",
        )

    @staticmethod
    def _is_read_only_sql(sql: str) -> bool:
        head = sql.lstrip().split(None, 1)
        if not head:
            return True
        return head[0].upper() in {"SELECT", "SHOW", "EXPLAIN"}

    def _is_conn_dead(self) -> bool:
        return bool(getattr(self._conn, "closed", False) or getattr(self._conn, "broken", False))

    def _is_connection_error(self, exc: BaseException) -> bool:
        if self._is_conn_dead():
            return True
        name = type(exc).__name__
        return name in {"OperationalError", "InterfaceError", "AdminShutdown"}

    def _is_in_failed_tx(self) -> bool:
        info = getattr(self._conn, "info", None)
        tx_status = getattr(info, "transaction_status", None)
        # psycopg.pq.TransactionStatus.INERROR == 3
        return tx_status is not None and int(tx_status) == 3

    def _reconnect(self) -> None:
        if self._injected_conn:
            return
        try:
            self._conn.close()
        except Exception:
            pass
        self._tx_dirty = False
        self._conn = self._connect()

    def _prepare(self) -> None:
        if self._is_conn_dead():
            was_dirty = self._tx_dirty
            self._tx_dirty = False
            self._reconnect()
            if was_dirty:
                # F-01: Never transparently continue a partially lost write transaction.
                raise ConnectionError(
                    "PostgreSQL connection lost mid-transaction; aborted without replaying partial writes."
                )
        elif self._is_in_failed_tx():
            self.rollback()

    def _handle_error(self, exc: BaseException, *, is_read: bool) -> bool:
        """Recover connection state after an error. Retry ONLY safe idle read-only queries."""
        if self._is_connection_error(exc):
            was_dirty = self._tx_dirty
            self._tx_dirty = False
            if not self._injected_conn:
                self._reconnect()
                # F-01: Never silently replay a write or any statement inside a dirty transaction.
                return bool(is_read and not was_dirty)
            return False
        self.rollback()
        return False

    def execute(self, sql: str, params: Any = ()) -> _PostgresCursorAdapter:
        translated = _translate_sql_placeholders(sql)
        bound = tuple(params) if params is not None else ()
        is_read = self._is_read_only_sql(translated)
        self._prepare()
        for attempt in range(2):
            try:
                cur = self._conn.cursor()
                cur.execute(translated, bound)
                if not is_read:
                    self._tx_dirty = True
                return _PostgresCursorAdapter(cur)
            except Exception as exc:
                should_retry = attempt == 0 and self._handle_error(exc, is_read=is_read)
                if not should_retry:
                    raise
        raise RuntimeError("Unreachable execute retry state")

    def executemany(self, sql: str, seq_of_params: list[tuple[Any, ...]]) -> None:
        translated = _translate_sql_placeholders(sql)
        self._prepare()
        try:
            cur = self._conn.cursor()
            cur.executemany(translated, seq_of_params)
            self._tx_dirty = True
        except Exception as exc:
            self._handle_error(exc, is_read=False)
            raise

    def executescript(self, script: str) -> None:
        self._prepare()
        try:
            cur = self._conn.cursor()
            cur.execute(script)
            self._tx_dirty = True
        except Exception as exc:
            self._handle_error(exc, is_read=False)
            raise

    def commit(self) -> None:
        if self._is_conn_dead():
            self._tx_dirty = False
            if not self._injected_conn:
                self._reconnect()
            # F-01: Never acknowledge an unconfirmed commit on a dead connection.
            raise ConnectionError(
                "PostgreSQL connection lost before commit could be confirmed."
            )
        try:
            self._conn.commit()
            self._tx_dirty = False
        except Exception as exc:
            # F-01: Ambiguous commit outcome — never retry or swallow; reset handle for next request.
            self._tx_dirty = False
            if self._is_connection_error(exc):
                if not self._injected_conn:
                    self._reconnect()
            else:
                self.rollback()
            raise

    def rollback(self) -> None:
        self._tx_dirty = False
        if self._is_conn_dead():
            return
        try:
            self._conn.rollback()
        except Exception:
            pass

    def close(self) -> None:
        self._tx_dirty = False
        try:
            self._conn.close()
        except Exception:
            pass


class GrievanceDB:
    def __init__(
        self,
        db_path: Path,
        embedder: EmbeddingProvider | None = None,
        *,
        database_url: str = "",
        vector_store: Any | None = None,
        registry: ExtensionRegistry | None = None,
        _pg_conn: Any | None = None,
    ) -> None:
        self.db_path = db_path
        self.database_url = database_url.strip()
        self.embedder = embedder or EmbeddingProvider(model="local")
        self.vector_store = vector_store
        self.last_duplicate_stats: dict[str, Any] = {}
        self.last_grounding_stats: dict[str, Any] = {}
        self.last_sensitive_stats: dict[str, Any] = {}
        if is_postgres_url(self.database_url):
            self.backend = "postgres"
            self.conn: Any = _PostgresConnAdapter(self.database_url, conn=_pg_conn)
        else:
            self.backend = "sqlite"
            self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON;")
        self.clock = DBClock(self.conn)
        self.registry: ExtensionRegistry = (
            registry if registry is not None else ExtensionRegistry(clock=self.clock)
        )
        if isinstance(self.registry.clock, DBClock):
            self.registry.clock.bind(self.conn)
            self.clock = self.registry.clock
        self._init_schema()

    def _now(self) -> datetime:
        """Return current UTC time from the shared extension clock (DB-persisted demo offset)."""
        now = self.registry.clock.now()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        if self.backend == "postgres":
            self.conn.executescript(
                r"""
                CREATE OR REPLACE FUNCTION julianday(val TEXT)
                RETURNS DOUBLE PRECISION
                LANGUAGE plpgsql STABLE AS $$
                BEGIN
                    IF val IS NULL OR BTRIM(val) = '' THEN
                        RETURN NULL;
                    ELSIF LOWER(BTRIM(val)) = 'now' THEN
                        RETURN EXTRACT(EPOCH FROM NOW()) / 86400.0 + 2440587.5;
                    ELSIF BTRIM(val) ~ '^\d{4}-\d{2}-\d{2}$' THEN
                        RETURN EXTRACT(EPOCH FROM ((BTRIM(val) || 'T00:00:00+00:00')::timestamptz)) / 86400.0 + 2440587.5;
                    END IF;
                    RETURN EXTRACT(EPOCH FROM (BTRIM(val)::timestamptz)) / 86400.0 + 2440587.5;
                EXCEPTION WHEN others THEN
                    RETURN NULL;
                END;
                $$;

                CREATE TABLE IF NOT EXISTS departments (
                    department_id TEXT PRIMARY KEY,
                    department_name TEXT NOT NULL,
                    service_scope TEXT NOT NULL,
                    jurisdiction_type TEXT NOT NULL,
                    jurisdiction_mapping TEXT NOT NULL,
                    contact_email_demo TEXT NOT NULL,
                    contact_channel TEXT NOT NULL,
                    mock_webhook_id TEXT NOT NULL,
                    is_real_contact INTEGER NOT NULL DEFAULT 0,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS categories (
                    category_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    subcategory TEXT NOT NULL,
                    responsible_department_id TEXT NOT NULL REFERENCES departments(department_id),
                    responsible_department TEXT NOT NULL,
                    default_assignee TEXT NOT NULL,
                    sla_days INTEGER NOT NULL,
                    sensitive INTEGER NOT NULL,
                    identity_hiding INTEGER NOT NULL,
                    default_priority TEXT NOT NULL,
                    auto_resolution_allowed INTEGER NOT NULL,
                    policy_note TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS incident_groups (
                    group_id TEXT PRIMARY KEY,
                    category_id TEXT NOT NULL,
                    broad_locality TEXT,
                    status TEXT NOT NULL DEFAULT 'SUGGESTED',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS grievances (
                    grievance_id TEXT PRIMARY KEY,
                    access_token_hash TEXT,
                    raw_text TEXT NOT NULL,
                    normalized_text TEXT,
                    masked_text TEXT,
                    language TEXT,
                    intake_channel TEXT NOT NULL DEFAULT 'TERMINAL_CLI',
                    category_id TEXT REFERENCES categories(category_id),
                    department_id TEXT REFERENCES departments(department_id),
                    assignee TEXT,
                    broad_location_taluka TEXT,
                    broad_location_locality TEXT,
                    status TEXT NOT NULL,
                    review_queue TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    urgency TEXT,
                    affected_scope TEXT,
                    sentiment TEXT,
                    confidence DOUBLE PRECISION,
                    ai_summary TEXT,
                    policy_rule_applied TEXT,
                    retrieved_precedent_ids TEXT,
                    incident_group_id TEXT,
                    sla_days INTEGER,
                    due_date TEXT,
                    sla_risk_tier TEXT,
                    sla_risk_reason TEXT,
                    sla_alert INTEGER NOT NULL DEFAULT 0,
                    sensitive INTEGER NOT NULL DEFAULT 0,
                    identity_hiding INTEGER NOT NULL DEFAULT 0,
                    resolution_text TEXT,
                    resolution_actor TEXT,
                    ai_auto_closed INTEGER NOT NULL DEFAULT 0,
                    citizen_feedback TEXT,
                    disputed INTEGER NOT NULL DEFAULT 0,
                    precedent_invalidated INTEGER NOT NULL DEFAULT 0,
                    langfuse_trace_url TEXT,
                    submission_date TEXT NOT NULL,
                    resolution_date TEXT,
                    submitted_at TEXT,
                    resolved_at TEXT,
                    data_origin TEXT NOT NULL DEFAULT 'LIVE_DEMO',
                    policy_version TEXT,
                    answers_json TEXT,
                    missing_fields_json TEXT,
                    escalation_level INTEGER NOT NULL DEFAULT 0,
                    level_due_at TEXT
                );

                CREATE TABLE IF NOT EXISTS work_orders (
                    work_order_id TEXT PRIMARY KEY,
                    grievance_id TEXT NOT NULL,
                    department_id TEXT NOT NULL,
                    mock_webhook_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    notification_id TEXT PRIMARY KEY,
                    grievance_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    log_id BIGSERIAL PRIMARY KEY,
                    grievance_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    model TEXT,
                    confidence DOUBLE PRECISION,
                    action TEXT NOT NULL,
                    policy_rule TEXT,
                    reasoning TEXT NOT NULL,
                    latency_ms DOUBLE PRECISION,
                    timestamp TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS grievance_embeddings (
                    grievance_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    dim INTEGER,
                    vector_blob BYTEA NOT NULL,
                    updated_at TEXT,
                    PRIMARY KEY (grievance_id, model)
                );

                ALTER TABLE grievances ADD COLUMN IF NOT EXISTS langfuse_trace_url TEXT;
                ALTER TABLE grievances ADD COLUMN IF NOT EXISTS access_token_hash TEXT;
                ALTER TABLE grievances ADD COLUMN IF NOT EXISTS submitted_at TEXT;
                ALTER TABLE grievances ADD COLUMN IF NOT EXISTS resolved_at TEXT;
                ALTER TABLE grievances ADD COLUMN IF NOT EXISTS precedent_invalidated INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE grievances ALTER COLUMN category_id DROP NOT NULL;
                ALTER TABLE grievances ALTER COLUMN department_id DROP NOT NULL;
                ALTER TABLE grievances ALTER COLUMN sla_days DROP NOT NULL;
                ALTER TABLE grievance_embeddings ADD COLUMN IF NOT EXISTS dim INTEGER;
                ALTER TABLE grievance_embeddings ADD COLUMN IF NOT EXISTS updated_at TEXT;

                DO $$
                DECLARE
                    pk_name TEXT;
                    pk_cols INTEGER;
                BEGIN
                    SELECT c.conname, array_length(c.conkey, 1)
                      INTO pk_name, pk_cols
                    FROM pg_constraint c
                    JOIN pg_class t ON c.conrelid = t.oid
                    JOIN pg_namespace n ON t.relnamespace = n.oid
                    WHERE t.relname = 'grievance_embeddings'
                      AND n.nspname = current_schema()
                      AND c.contype = 'p';
                    IF pk_name IS NOT NULL AND COALESCE(pk_cols, 0) < 2 THEN
                        EXECUTE format('ALTER TABLE grievance_embeddings DROP CONSTRAINT %I', pk_name);
                        ALTER TABLE grievance_embeddings ADD PRIMARY KEY (grievance_id, model);
                    END IF;
                END $$;

                UPDATE grievances
                SET submitted_at = CASE
                    WHEN BTRIM(submission_date) ~ '^\d{4}-\d{2}-\d{2}$' THEN BTRIM(submission_date) || 'T00:00:00+00:00'
                    WHEN julianday(submission_date) IS NOT NULL THEN TO_CHAR((BTRIM(submission_date)::timestamptz) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"')
                    ELSE NULL
                END
                WHERE (submitted_at IS NULL OR BTRIM(submitted_at) = '')
                  AND submission_date IS NOT NULL AND BTRIM(submission_date) != '';

                UPDATE grievances
                SET resolved_at = CASE
                    WHEN BTRIM(resolution_date) ~ '^\d{4}-\d{2}-\d{2}$' THEN BTRIM(resolution_date) || 'T00:00:00+00:00'
                    WHEN julianday(resolution_date) IS NOT NULL THEN TO_CHAR((BTRIM(resolution_date)::timestamptz) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"')
                    ELSE NULL
                END
                WHERE (resolved_at IS NULL OR BTRIM(resolved_at) = '')
                  AND resolution_date IS NOT NULL AND BTRIM(resolution_date) != '';
                """
            )
            run_extension_migrations(self.conn, is_postgres=True, commit=False)
            self.conn.commit()
            return

        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS departments (
                department_id TEXT PRIMARY KEY,
                department_name TEXT NOT NULL,
                service_scope TEXT NOT NULL,
                jurisdiction_type TEXT NOT NULL,
                jurisdiction_mapping TEXT NOT NULL,
                contact_email_demo TEXT NOT NULL,
                contact_channel TEXT NOT NULL,
                mock_webhook_id TEXT NOT NULL,
                is_real_contact INTEGER NOT NULL DEFAULT 0,
                notes TEXT
            );

            CREATE TABLE IF NOT EXISTS categories (
                category_id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                subcategory TEXT NOT NULL,
                responsible_department_id TEXT NOT NULL,
                responsible_department TEXT NOT NULL,
                default_assignee TEXT NOT NULL,
                sla_days INTEGER NOT NULL,
                sensitive INTEGER NOT NULL,
                identity_hiding INTEGER NOT NULL,
                default_priority TEXT NOT NULL,
                auto_resolution_allowed INTEGER NOT NULL,
                policy_note TEXT NOT NULL,
                FOREIGN KEY (responsible_department_id) REFERENCES departments(department_id)
            );

            CREATE TABLE IF NOT EXISTS incident_groups (
                group_id TEXT PRIMARY KEY,
                category_id TEXT NOT NULL,
                broad_locality TEXT,
                status TEXT NOT NULL DEFAULT 'SUGGESTED',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS grievances (
                grievance_id TEXT PRIMARY KEY,
                access_token_hash TEXT,
                raw_text TEXT NOT NULL,
                normalized_text TEXT,
                masked_text TEXT,
                language TEXT,
                intake_channel TEXT NOT NULL DEFAULT 'TERMINAL_CLI',
                category_id TEXT,
                department_id TEXT,
                assignee TEXT,
                broad_location_taluka TEXT,
                broad_location_locality TEXT,
                status TEXT NOT NULL,
                review_queue TEXT NOT NULL,
                priority TEXT NOT NULL,
                urgency TEXT,
                affected_scope TEXT,
                sentiment TEXT,
                confidence REAL,
                ai_summary TEXT,
                policy_rule_applied TEXT,
                retrieved_precedent_ids TEXT,
                incident_group_id TEXT,
                sla_days INTEGER,
                due_date TEXT,
                sla_risk_tier TEXT,
                sla_risk_reason TEXT,
                sla_alert INTEGER NOT NULL DEFAULT 0,
                sensitive INTEGER NOT NULL DEFAULT 0,
                identity_hiding INTEGER NOT NULL DEFAULT 0,
                resolution_text TEXT,
                resolution_actor TEXT,
                ai_auto_closed INTEGER NOT NULL DEFAULT 0,
                citizen_feedback TEXT,
                disputed INTEGER NOT NULL DEFAULT 0,
                precedent_invalidated INTEGER NOT NULL DEFAULT 0,
                langfuse_trace_url TEXT,
                submission_date TEXT NOT NULL,
                resolution_date TEXT,
                submitted_at TEXT,
                resolved_at TEXT,
                data_origin TEXT NOT NULL DEFAULT 'LIVE_DEMO',
                policy_version TEXT,
                answers_json TEXT,
                missing_fields_json TEXT,
                escalation_level INTEGER NOT NULL DEFAULT 0,
                level_due_at TEXT,
                FOREIGN KEY (category_id) REFERENCES categories(category_id),
                FOREIGN KEY (department_id) REFERENCES departments(department_id)
            );

            CREATE TABLE IF NOT EXISTS work_orders (
                work_order_id TEXT PRIMARY KEY,
                grievance_id TEXT NOT NULL,
                department_id TEXT NOT NULL,
                mock_webhook_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notifications (
                notification_id TEXT PRIMARY KEY,
                grievance_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                grievance_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                model TEXT,
                confidence REAL,
                action TEXT NOT NULL,
                policy_rule TEXT,
                reasoning TEXT NOT NULL,
                latency_ms REAL,
                timestamp TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS grievance_embeddings (
                grievance_id TEXT NOT NULL,
                model TEXT NOT NULL,
                dim INTEGER,
                vector_blob BLOB NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (grievance_id, model)
            );
            """
        )
        # Safe migrations for existing demo_zero.db files.
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(grievances)").fetchall()}
        if "langfuse_trace_url" not in cols:
            self.conn.execute("ALTER TABLE grievances ADD COLUMN langfuse_trace_url TEXT")
        if "access_token_hash" not in cols:
            self.conn.execute("ALTER TABLE grievances ADD COLUMN access_token_hash TEXT")
        if "submitted_at" not in cols:
            self.conn.execute("ALTER TABLE grievances ADD COLUMN submitted_at TEXT")
        if "resolved_at" not in cols:
            self.conn.execute("ALTER TABLE grievances ADD COLUMN resolved_at TEXT")
        if "precedent_invalidated" not in cols:
            self.conn.execute("ALTER TABLE grievances ADD COLUMN precedent_invalidated INTEGER NOT NULL DEFAULT 0")
        emb_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(grievance_embeddings)").fetchall()}
        if "dim" not in emb_cols:
            self.conn.execute("ALTER TABLE grievance_embeddings ADD COLUMN dim INTEGER")
        if "updated_at" not in emb_cols:
            self.conn.execute("ALTER TABLE grievance_embeddings ADD COLUMN updated_at TEXT")
        self._migrate_embeddings_pk_sqlite()
        self._migrate_grievances_nullable_sqlite()
        self._backfill_utc_timestamps_sqlite()
        run_extension_migrations(self.conn, is_postgres=False, commit=False)
        self.conn.commit()

    def _migrate_grievances_nullable_sqlite(self) -> None:
        """Idempotently allow NULL category_id/department_id/sla_days while preserving FKs, data, and indexes."""
        info = self.conn.execute("PRAGMA table_info(grievances)").fetchall()
        notnull_by_col = {str(r[1]): int(r[3]) for r in info}
        if (
            notnull_by_col.get("category_id", 0) == 0
            and notnull_by_col.get("department_id", 0) == 0
            and notnull_by_col.get("sla_days", 0) == 0
        ):
            return

        # Capture existing non-autoindex indexes on grievances so they survive the table rebuild.
        saved_indexes = [
            str(r[0])
            for r in self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'grievances' AND sql IS NOT NULL"
            ).fetchall()
        ]
        col_names = [str(r[1]) for r in info]
        cols_csv = ", ".join(col_names)

        # Preserve any extra columns present in older/custom DBs without silently dropping data.
        known_defs = {
            "grievance_id": "grievance_id TEXT PRIMARY KEY",
            "access_token_hash": "access_token_hash TEXT",
            "raw_text": "raw_text TEXT NOT NULL",
            "normalized_text": "normalized_text TEXT",
            "masked_text": "masked_text TEXT",
            "language": "language TEXT",
            "intake_channel": "intake_channel TEXT NOT NULL DEFAULT 'TERMINAL_CLI'",
            "category_id": "category_id TEXT",
            "department_id": "department_id TEXT",
            "assignee": "assignee TEXT",
            "broad_location_taluka": "broad_location_taluka TEXT",
            "broad_location_locality": "broad_location_locality TEXT",
            "status": "status TEXT NOT NULL",
            "review_queue": "review_queue TEXT NOT NULL",
            "priority": "priority TEXT NOT NULL",
            "urgency": "urgency TEXT",
            "affected_scope": "affected_scope TEXT",
            "sentiment": "sentiment TEXT",
            "confidence": "confidence REAL",
            "ai_summary": "ai_summary TEXT",
            "policy_rule_applied": "policy_rule_applied TEXT",
            "retrieved_precedent_ids": "retrieved_precedent_ids TEXT",
            "incident_group_id": "incident_group_id TEXT",
            "sla_days": "sla_days INTEGER",
            "due_date": "due_date TEXT",
            "sla_risk_tier": "sla_risk_tier TEXT",
            "sla_risk_reason": "sla_risk_reason TEXT",
            "sla_alert": "sla_alert INTEGER NOT NULL DEFAULT 0",
            "sensitive": "sensitive INTEGER NOT NULL DEFAULT 0",
            "identity_hiding": "identity_hiding INTEGER NOT NULL DEFAULT 0",
            "resolution_text": "resolution_text TEXT",
            "resolution_actor": "resolution_actor TEXT",
            "ai_auto_closed": "ai_auto_closed INTEGER NOT NULL DEFAULT 0",
            "citizen_feedback": "citizen_feedback TEXT",
            "disputed": "disputed INTEGER NOT NULL DEFAULT 0",
            "precedent_invalidated": "precedent_invalidated INTEGER NOT NULL DEFAULT 0",
            "langfuse_trace_url": "langfuse_trace_url TEXT",
            "submission_date": "submission_date TEXT NOT NULL",
            "resolution_date": "resolution_date TEXT",
            "submitted_at": "submitted_at TEXT",
            "resolved_at": "resolved_at TEXT",
            "data_origin": "data_origin TEXT NOT NULL DEFAULT 'LIVE_DEMO'",
        }
        col_defs: list[str] = []
        for r in info:
            name = str(r[1])
            if name in known_defs:
                col_defs.append(known_defs[name])
            else:
                ctype = str(r[2] or "TEXT")
                nn = " NOT NULL" if int(r[3]) else ""
                dflt = f" DEFAULT {r[4]}" if r[4] is not None else ""
                col_defs.append(f"{name} {ctype}{nn}{dflt}")
        col_defs.append("FOREIGN KEY (category_id) REFERENCES categories(category_id)")
        col_defs.append("FOREIGN KEY (department_id) REFERENCES departments(department_id)")

        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            self.conn.execute("BEGIN")
            self.conn.execute("DROP TABLE IF EXISTS grievances_v2")
            self.conn.execute(f"CREATE TABLE grievances_v2 ({', '.join(col_defs)})")
            self.conn.execute(
                f"INSERT INTO grievances_v2 ({cols_csv}) SELECT {cols_csv} FROM grievances"
            )
            self.conn.execute("DROP TABLE grievances")
            self.conn.execute("ALTER TABLE grievances_v2 RENAME TO grievances")
            for idx_sql in saved_indexes:
                self.conn.execute(idx_sql)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON;")

    def _migrate_embeddings_pk_sqlite(self) -> None:
        """Upgrade legacy single-column PK(grievance_id) to composite PK(grievance_id, model)."""
        info = self.conn.execute("PRAGMA table_info(grievance_embeddings)").fetchall()
        pk_cols = {str(r[1]) for r in info if int(r[5]) > 0}
        if pk_cols == {"grievance_id", "model"}:
            return
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS grievance_embeddings_v2 (
                grievance_id TEXT NOT NULL,
                model TEXT NOT NULL,
                dim INTEGER,
                vector_blob BLOB NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (grievance_id, model)
            );
            INSERT OR REPLACE INTO grievance_embeddings_v2 (grievance_id, model, dim, vector_blob, updated_at)
            SELECT grievance_id, model, dim, vector_blob, updated_at FROM grievance_embeddings;
            DROP TABLE grievance_embeddings;
            ALTER TABLE grievance_embeddings_v2 RENAME TO grievance_embeddings;
            """
        )

    def _backfill_utc_timestamps_sqlite(self) -> None:
        """Idempotently populate UTC submitted_at/resolved_at from legacy date columns in SQLite."""
        sub_rows = self.conn.execute(
            """
            SELECT grievance_id, submission_date
            FROM grievances
            WHERE (submitted_at IS NULL OR TRIM(submitted_at) = '')
              AND submission_date IS NOT NULL AND TRIM(submission_date) != ''
            """
        ).fetchall()
        sub_updates = [
            (iso, r["grievance_id"])
            for r in sub_rows
            if (iso := normalize_utc_iso(r["submission_date"])) is not None
        ]
        if sub_updates:
            self.conn.executemany(
                "UPDATE grievances SET submitted_at = ? WHERE grievance_id = ?",
                sub_updates,
            )

        res_rows = self.conn.execute(
            """
            SELECT grievance_id, resolution_date
            FROM grievances
            WHERE (resolved_at IS NULL OR TRIM(resolved_at) = '')
              AND resolution_date IS NOT NULL AND TRIM(resolution_date) != ''
            """
        ).fetchall()
        res_updates = [
            (iso, r["grievance_id"])
            for r in res_rows
            if (iso := normalize_utc_iso(r["resolution_date"])) is not None
        ]
        if res_updates:
            self.conn.executemany(
                "UPDATE grievances SET resolved_at = ? WHERE grievance_id = ?",
                res_updates,
            )

    def seed_from_csvs(self, csv_dir: Path, force: bool = False) -> dict[str, int]:
        dept_count = self.conn.execute("SELECT COUNT(*) FROM departments").fetchone()[0]
        cat_count = self.conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        hist_count = self.conn.execute("SELECT COUNT(*) FROM grievances WHERE data_origin='SYNTHETIC_DEMO'").fetchone()[0]

        if not force and dept_count > 0 and cat_count > 0 and hist_count > 0:
            return {"departments": dept_count, "categories": cat_count, "history": hist_count, "cached": 1}

        if force:
            self.conn.executescript(
                "DELETE FROM grievance_embeddings; DELETE FROM audit_logs; DELETE FROM notifications; "
                "DELETE FROM work_orders; DELETE FROM grievances; DELETE FROM incident_groups; "
                "DELETE FROM categories; DELETE FROM departments;"
            )

        dept_csv = csv_dir / "department_directory.csv"
        cat_csv = csv_dir / "grievance_category_master.csv"
        hist_csv = csv_dir / "mock_grievance_history.csv"

        def _pick(row: dict[str, Any], *keys: str, default: str = "") -> str:
            for k in keys:
                if k in row and row[k] is not None:
                    val = str(row[k]).strip()
                    if val != "":
                        return val
            return default

        def _detect_lang(text: str, explicit: str = "") -> str:
            if explicit:
                return explicit.lower()
            if any("\u0900" <= ch <= "\u097f" for ch in text):
                return "indic"
            return "en"

        with dept_csv.open("r", encoding="utf-8-sig", newline="") as f:
            depts = list(csv.DictReader(f))
        self.conn.executemany(
            """
            INSERT INTO departments (
                department_id, department_name, service_scope, jurisdiction_type,
                jurisdiction_mapping, contact_email_demo, contact_channel,
                mock_webhook_id, is_real_contact, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (department_id) DO UPDATE SET
                department_name = EXCLUDED.department_name,
                service_scope = EXCLUDED.service_scope,
                jurisdiction_type = EXCLUDED.jurisdiction_type,
                jurisdiction_mapping = EXCLUDED.jurisdiction_mapping,
                contact_email_demo = EXCLUDED.contact_email_demo,
                contact_channel = EXCLUDED.contact_channel,
                mock_webhook_id = EXCLUDED.mock_webhook_id,
                is_real_contact = EXCLUDED.is_real_contact,
                notes = EXCLUDED.notes
            """,
            [
                (
                    _pick(r, "department_id", "dept_id"),
                    _pick(r, "department_name", "department", "name"),
                    _pick(r, "service_scope", "scope"),
                    _pick(r, "jurisdiction_type", default="District"),
                    _pick(r, "jurisdiction_mapping", "jurisdiction"),
                    _pick(r, "contact_email_demo", "contact_email", "email"),
                    _pick(r, "contact_channel", "channel", default="Mock webhook"),
                    _pick(
                        r,
                        "mock_webhook_id",
                        "webhook_id",
                        default=f"MOCK-WEBHOOK-{_pick(r, 'department_id', 'dept_id')}",
                    ),
                    parse_bool(_pick(r, "is_real_contact", default="False")),
                    _pick(r, "notes"),
                )
                for r in depts
            ],
        )

        with cat_csv.open("r", encoding="utf-8-sig", newline="") as f:
            cats = list(csv.DictReader(f))
        self.conn.executemany(
            """
            INSERT INTO categories (
                category_id, category, subcategory, responsible_department_id,
                responsible_department, default_assignee, sla_days, sensitive,
                identity_hiding, default_priority, auto_resolution_allowed, policy_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (category_id) DO UPDATE SET
                category = EXCLUDED.category,
                subcategory = EXCLUDED.subcategory,
                responsible_department_id = EXCLUDED.responsible_department_id,
                responsible_department = EXCLUDED.responsible_department,
                default_assignee = EXCLUDED.default_assignee,
                sla_days = EXCLUDED.sla_days,
                sensitive = EXCLUDED.sensitive,
                identity_hiding = EXCLUDED.identity_hiding,
                default_priority = EXCLUDED.default_priority,
                auto_resolution_allowed = EXCLUDED.auto_resolution_allowed,
                policy_note = EXCLUDED.policy_note
            """,
            [
                (
                    _pick(r, "category_id", "cat_id"),
                    _pick(r, "category", "domain"),
                    _pick(r, "subcategory", "category_name", "name"),
                    _pick(r, "responsible_department_id", "department_id", "dept_id"),
                    _pick(r, "responsible_department", "department_name", "department"),
                    _pick(r, "default_assignee", "assignee", default="Duty Officer"),
                    max(1, int(_pick(r, "sla_days", "sla", default="3"))),
                    parse_bool(_pick(r, "sensitive", default="False")),
                    parse_bool(_pick(r, "identity_hiding", "hide_identity", default="False")),
                    _pick(r, "default_priority", "priority", default="MEDIUM").upper(),
                    parse_bool(_pick(r, "auto_resolution_allowed", "auto_resolve", default="False")),
                    _pick(r, "policy_note", "policy", default="Follow configured department policy."),
                )
                for r in cats
            ],
        )

        with hist_csv.open("r", encoding="utf-8-sig", newline="") as f:
            hist = list(csv.DictReader(f))
        self.conn.executemany(
            """
            INSERT INTO grievances (
                grievance_id, raw_text, normalized_text, masked_text, language,
                intake_channel, category_id, department_id, broad_location_taluka,
                broad_location_locality, status, review_queue, priority, sla_days,
                sensitive, identity_hiding, resolution_text, resolution_actor,
                ai_auto_closed, citizen_feedback, submission_date, resolution_date,
                submitted_at, resolved_at, data_origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (grievance_id) DO UPDATE SET
                raw_text = EXCLUDED.raw_text,
                normalized_text = EXCLUDED.normalized_text,
                masked_text = EXCLUDED.masked_text,
                language = EXCLUDED.language,
                intake_channel = EXCLUDED.intake_channel,
                category_id = EXCLUDED.category_id,
                department_id = EXCLUDED.department_id,
                broad_location_taluka = EXCLUDED.broad_location_taluka,
                broad_location_locality = EXCLUDED.broad_location_locality,
                status = EXCLUDED.status,
                review_queue = EXCLUDED.review_queue,
                priority = EXCLUDED.priority,
                sla_days = EXCLUDED.sla_days,
                sensitive = EXCLUDED.sensitive,
                identity_hiding = EXCLUDED.identity_hiding,
                resolution_text = EXCLUDED.resolution_text,
                resolution_actor = EXCLUDED.resolution_actor,
                ai_auto_closed = EXCLUDED.ai_auto_closed,
                citizen_feedback = EXCLUDED.citizen_feedback,
                submission_date = EXCLUDED.submission_date,
                resolution_date = EXCLUDED.resolution_date,
                submitted_at = EXCLUDED.submitted_at,
                resolved_at = EXCLUDED.resolved_at,
                data_origin = EXCLUDED.data_origin
            """,
            [
                (
                    _pick(r, "grievance_id", "ticket_id", "id"),
                    _pick(r, "complaint_text", "raw_text", "description", "text"),
                    _pick(r, "normalized_text", "complaint_text", "raw_text", "description", "text"),
                    _pick(r, "masked_text", "complaint_text", "raw_text", "description", "text"),
                    _detect_lang(
                        _pick(r, "complaint_text", "raw_text", "description", "text"),
                        _pick(r, "language"),
                    ),
                    _pick(r, "intake_channel", default="SEED_HISTORY"),
                    _pick(r, "category_id", "cat_id"),
                    _pick(r, "department_id", "dept_id"),
                    _pick(r, "broad_location_taluka", "taluka", "zone"),
                    _pick(r, "broad_location_locality", "locality", "area", "ward"),
                    _pick(r, "status", default="Submitted"),
                    _pick(
                        r,
                        "review_queue",
                        default="AUTO_RESOLVED" if parse_bool(_pick(r, "ai_auto_closed", default="False")) else "HUMAN_REVIEW",
                    ),
                    _pick(r, "priority", default="MEDIUM").upper(),
                    max(1, int(_pick(r, "sla_days", "sla", default="3"))),
                    parse_bool(_pick(r, "sensitive", default="False")),
                    parse_bool(_pick(r, "identity_hiding", "hide_identity", default="False")),
                    _pick(r, "resolution_text", "resolution") or None,
                    _pick(r, "resolution_actor", "actor") or None,
                    parse_bool(_pick(r, "ai_auto_closed", default="False")),
                    _pick(r, "citizen_feedback", "feedback") or None,
                    _pick(r, "submission_date", "created_at"),
                    _pick(r, "resolution_date", "closed_at") or None,
                    normalize_utc_iso(_pick(r, "submitted_at", "submission_date", "created_at")),
                    normalize_utc_iso(_pick(r, "resolved_at", "resolution_date", "closed_at") or None),
                    _pick(r, "data_origin", default="SYNTHETIC_DEMO"),
                )
                for r in hist
            ],
        )

        self.conn.commit()
        return {"departments": len(depts), "categories": len(cats), "history": len(hist), "cached": 0}

    def get_categories(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM categories ORDER BY category_id").fetchall()
        return [dict(r) for r in rows]

    def get_category(self, category_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM categories WHERE category_id = ?", (category_id,)).fetchone()
        return dict(row) if row else None

    def get_department(self, department_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM departments WHERE department_id = ?", (department_id,)).fetchone()
        return dict(row) if row else None

    def get_known_localities(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT broad_location_locality FROM grievances WHERE broad_location_locality IS NOT NULL "
            "UNION SELECT DISTINCT broad_location_taluka FROM grievances WHERE broad_location_taluka IS NOT NULL"
        ).fetchall()
        return sorted({r[0] for r in rows if r[0]})

    def ensure_embeddings(self) -> int:
        """Backfill cached vector embeddings for any grievance missing an entry for the active model."""
        rows = self.conn.execute(
            """
            SELECT g.grievance_id, g.category_id, g.sensitive, g.identity_hiding, g.data_origin,
                   COALESCE(NULLIF(g.normalized_text, ''), g.raw_text) AS body
            FROM grievances g
            LEFT JOIN grievance_embeddings e
              ON g.grievance_id = e.grievance_id AND e.model = ?
            WHERE e.grievance_id IS NULL
            """,
            (self.embedder.model_name,),
        ).fetchall()
        if not rows:
            return 0
        texts = [str(r["body"] or "") for r in rows]
        vecs, used_model = self.embedder.embed_batch_with_model(texts)
        now_iso = self._now().isoformat(timespec="seconds")
        self.conn.executemany(
            "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (grievance_id, model) DO UPDATE SET dim = EXCLUDED.dim, "
            "vector_blob = EXCLUDED.vector_blob, updated_at = EXCLUDED.updated_at",
            [
                (r["grievance_id"], used_model, len(vec), pack_vector(vec), now_iso)
                for r, vec in zip(rows, vecs)
            ],
        )
        self.conn.commit()
        if self.vector_store is not None:
            try:
                self.vector_store.upsert_points(
                    model=used_model,
                    items=[
                        (
                            str(r["grievance_id"]),
                            vec,
                            {
                                "category_id": str(r["category_id"]) if r["category_id"] is not None else "",
                                "sensitive": bool(r["sensitive"]),
                                "identity_hiding": bool(r["identity_hiding"]),
                                "data_origin": str(r["data_origin"]),
                            },
                        )
                        for r, vec in zip(rows, vecs)
                    ],
                )
            except Exception:
                pass
        return len(rows)

    def _resolve_query_embedding(
        self,
        query_text: str,
        *,
        query_vec: list[float] | None = None,
        query_model: str | None = None,
        ensure_ready: bool = True,
    ) -> tuple[list[float], str]:
        if ensure_ready:
            self.ensure_embeddings()
        if query_vec is not None and query_model:
            return query_vec, query_model
        return self.embedder.embed_one_with_model(query_text)

    def find_grounding_precedents(
        self,
        query_text: str,
        category_id: str | None = None,
        top_k: int = 3,
        *,
        query_vec: list[float] | None = None,
        query_model: str | None = None,
        ensure_ready: bool = True,
    ) -> list[dict[str, Any]]:
        """Bucket A1: retrieve valid, same-category resolved precedents strictly for routine grounding.

        Excludes disputed, invalidated, sensitive, identity-hiding, and AI-generated dispatch templates.
        """
        q_vec, q_model = self._resolve_query_embedding(
            query_text, query_vec=query_vec, query_model=query_model, ensure_ready=ensure_ready
        )
        cat_clause = "AND g.category_id = ?" if category_id else ""
        params: list[Any] = [q_model]
        if category_id:
            params.append(category_id)
        rows = self.conn.execute(
            f"""
            SELECT g.grievance_id,
                   COALESCE(NULLIF(g.masked_text, ''), '[REDACTED]') AS raw_text,
                   g.category_id, g.resolution_text, g.sensitive, g.identity_hiding,
                   g.broad_location_taluka, e.vector_blob
            FROM grievances g
            JOIN grievance_embeddings e ON g.grievance_id = e.grievance_id AND e.model = ?
            WHERE g.resolution_text IS NOT NULL AND TRIM(g.resolution_text) != ''
              AND g.status IN ('Resolved', 'Closed')
              AND (g.data_origin = 'SYNTHETIC_DEMO' OR g.resolution_actor = 'HUMAN_OFFICER')
              AND g.resolution_text NOT LIKE 'Work order WO-%'
              AND COALESCE(g.disputed, 0) = 0
              AND COALESCE(g.precedent_invalidated, 0) = 0
              AND COALESCE(g.sensitive, 0) = 0
              AND COALESCE(g.identity_hiding, 0) = 0
              {cat_clause}
            """,
            tuple(params),
        ).fetchall()

        scored: list[tuple[float, dict[str, Any]]] = []
        row_map = {str(row["grievance_id"]): row for row in rows}
        used_qdrant = False
        qdrant_failed = False
        if self.vector_store is not None and row_map:
            try:
                hits = self.vector_store.search(
                    query_vec=q_vec,
                    model=q_model,
                    top_k=len(row_map),
                    category_id=category_id,
                    grievance_ids=list(row_map.keys()),
                )
                for hit in hits:
                    payload = hit.get("payload") or {}
                    if str(payload.get("model") or "") != q_model:
                        continue
                    row = row_map.get(hit["grievance_id"])
                    if row is None:
                        continue
                    d = dict(row)
                    d.pop("vector_blob", None)
                    sim = float(hit["score"])
                    d["similarity"] = round(sim, 3)
                    d["similarity_raw"] = sim
                    d["embedding_model"] = q_model
                    scored.append((sim, d))
                if scored:
                    used_qdrant = True
            except Exception:
                scored.clear()
                qdrant_failed = True

        if not used_qdrant:
            for row in rows:
                d = dict(row)
                blob = d.pop("vector_blob")
                sim = cosine_similarity(q_vec, unpack_vector(blob))
                d["similarity"] = round(sim, 3)
                d["similarity_raw"] = sim
                d["embedding_model"] = q_model
                scored.append((sim, d))

        scored.sort(key=lambda x: x[0], reverse=True)
        self.last_grounding_stats = {
            "query_model": q_model,
            "category_id": category_id,
            "eligible_count": len(rows),
            "scored_count": len(scored),
            "used_qdrant": used_qdrant,
            "qdrant_failed": qdrant_failed,
        }
        return [item[1] for item in scored[:top_k]]

    def find_sensitive_precedents(
        self,
        query_text: str,
        *,
        min_similarity: float = 0.80,
        top_k: int = 5,
        query_vec: list[float] | None = None,
        query_model: str | None = None,
        ensure_ready: bool = True,
    ) -> dict[str, Any]:
        """Bucket A2: independent cross-category sensitive safety retrieval.

        Searches ALL sensitive/identity-hiding records regardless of status, disputed, or
        precedent_invalidated flags so top-k truncation or resolution invalidation can never hide
        safety hits. Explicitly distinguishes OK (0 matches) from INCOMPLETE and FAILED searches.
        """
        try:
            q_vec, q_model = self._resolve_query_embedding(
                query_text, query_vec=query_vec, query_model=query_model, ensure_ready=ensure_ready
            )
            rows = self.conn.execute(
                """
                SELECT g.grievance_id,
                       '[MASKED_SENSITIVE_PRECEDENT]' AS raw_text,
                       g.category_id, NULL AS resolution_text, g.sensitive, g.identity_hiding,
                       g.broad_location_taluka, e.vector_blob
                FROM grievances g
                LEFT JOIN grievance_embeddings e ON g.grievance_id = e.grievance_id AND e.model = ?
                WHERE COALESCE(g.sensitive, 0) = 1 OR COALESCE(g.identity_hiding, 0) = 1
                """,
                (q_model,),
            ).fetchall()
        except Exception as exc:
            result = {
                "status": "FAILED",
                "matches": [],
                "query_model": query_model,
                "eligible_count": 0,
                "scored_count": 0,
                "missing_embedding_count": 0,
                "used_qdrant": False,
                "qdrant_failed": False,
                "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            }
            self.last_sensitive_stats = dict(result)
            return result

        embedded_rows = [r for r in rows if r["vector_blob"] is not None]
        missing_embedding_count = len(rows) - len(embedded_rows)
        row_map = {str(r["grievance_id"]): r for r in embedded_rows}

        qdrant_scores: dict[str, float] = {}
        used_qdrant = False
        qdrant_failed = False
        if self.vector_store is not None and row_map:
            try:
                search_kwargs: dict[str, Any] = {
                    "query_vec": q_vec,
                    "model": q_model,
                    "top_k": len(row_map),
                    "grievance_ids": list(row_map.keys()),
                }
                from .vector_store import QdrantVectorStore

                if isinstance(self.vector_store, QdrantVectorStore):
                    search_kwargs["sensitive_only"] = True
                hits = self.vector_store.search(**search_kwargs)
                qdrant_scores = {
                    h["grievance_id"]: float(h["score"])
                    for h in hits
                    if str((h.get("payload") or {}).get("model") or "") == q_model
                    and h["grievance_id"] in row_map
                }
                used_qdrant = True
            except Exception:
                qdrant_scores = {}
                qdrant_failed = True

        scored: list[tuple[float, dict[str, Any]]] = []
        for row in embedded_rows:
            d = dict(row)
            blob = d.pop("vector_blob")
            gid = str(d["grievance_id"])
            if used_qdrant and gid in qdrant_scores:
                sim = qdrant_scores[gid]
            else:
                # Exact local cosine verification when Qdrant failed or omitted a candidate.
                sim = cosine_similarity(q_vec, unpack_vector(blob))
            if sim >= min_similarity:
                d["similarity"] = round(sim, 3)
                d["similarity_raw"] = sim
                d["embedding_model"] = q_model
                scored.append((sim, d))

        scored.sort(key=lambda x: x[0], reverse=True)
        status = "INCOMPLETE" if missing_embedding_count > 0 else "OK"
        error_msg = (
            f"{missing_embedding_count}/{len(rows)} sensitive record(s) missing embedding for model {q_model}"
            if missing_embedding_count > 0
            else None
        )
        result = {
            "status": status,
            "matches": [item[1] for item in scored[:top_k]],
            "query_model": q_model,
            "eligible_count": len(rows),
            "scored_count": len(embedded_rows),
            "missing_embedding_count": missing_embedding_count,
            "used_qdrant": used_qdrant,
            "qdrant_failed": qdrant_failed,
            "error": error_msg,
        }
        self.last_sensitive_stats = {k: v for k, v in result.items() if k != "matches"}
        return result

    def find_precedents(self, query_text: str, category_id: str | None = None, top_k: int = 3) -> list[dict[str, Any]]:
        """Backward-compatible wrapper combining independent A1 (grounding) and A2 (sensitive) queries."""
        q_vec, q_model = self._resolve_query_embedding(query_text, ensure_ready=True)
        grounding = self.find_grounding_precedents(
            query_text,
            category_id=category_id,
            top_k=top_k,
            query_vec=q_vec,
            query_model=q_model,
            ensure_ready=False,
        )
        sensitive_res = self.find_sensitive_precedents(
            query_text,
            min_similarity=0.0,
            top_k=max(top_k, 3),
            query_vec=q_vec,
            query_model=q_model,
            ensure_ready=False,
        )
        combined: dict[str, dict[str, Any]] = {}
        for item in (*grounding, *sensitive_res["matches"]):
            gid = str(item["grievance_id"])
            if gid not in combined or float(item.get("similarity_raw", item.get("similarity", 0.0))) > float(
                combined[gid].get("similarity_raw", combined[gid].get("similarity", 0.0))
            ):
                combined[gid] = item
        ranked = sorted(
            combined.values(),
            key=lambda d: (
                float(d.get("similarity_raw", d.get("similarity", 0.0))),
                1 if (category_id and d.get("category_id") == category_id) else 0,
            ),
            reverse=True,
        )
        return ranked[:top_k]

    def find_duplicate_candidate(
        self,
        query_text: str,
        category_id: str,
        taluka: str,
        locality: str,
        sim_cutoff: float = 0.80,
        cross_area_cutoff: float = 0.90,
        window_days: int | None = 7,
        reference_date: str | None = None,
        *,
        query_vec: list[float] | None = None,
        query_model: str | None = None,
        ensure_ready: bool = True,
    ) -> dict[str, Any] | None:
        """Bucket-B dense vector lookup over active open live complaints within an explicit UTC window.

        Applies all eligibility filters (origin, active status excluding Resolved/Closed, category,
        and rolling UTC window) before scoring all eligible candidates so high-volume queues cannot
        hide genuine duplicates behind an arbitrary LIMIT.

        Cross-area behaviour: identical locality names or complaint text in different talukas are
        NEVER labelled SAME_AREA (explicit taluka mismatches and one-sided missing talukas resolve
        to CROSS_AREA). A CROSS_AREA match is only returned when cosine similarity meets the stricter
        cross_area_cutoff (default 0.90 dense / 0.85 offline), and always remains a SUGGESTED group
        pending human officer confirmation.
        """
        if window_days is not None and window_days < 1:
            raise ValueError(f"window_days must be >= 1 or None, got {window_days!r}")
        if reference_date is not None and reference_date.strip():
            ref_str = reference_date.strip()
            # Validate ISO date/datetime up front so boundary checks never fail silently.
            datetime.fromisoformat(ref_str.replace("Z", "+00:00"))
        else:
            ref_str = self._now().isoformat(timespec="seconds")

        q_vec, q_model = self._resolve_query_embedding(
            query_text, query_vec=query_vec, query_model=query_model, ensure_ready=ensure_ready
        )
        is_dense_query = q_model != self.embedder.local_model_name
        ts_expr = "COALESCE(NULLIF(TRIM(g.submitted_at), ''), g.submission_date)"
        if window_days is not None:
            rows = self.conn.execute(
                f"""
                SELECT g.grievance_id, g.raw_text, g.normalized_text, g.category_id, g.broad_location_taluka,
                       g.broad_location_locality, g.incident_group_id, g.submission_date, g.submitted_at, e.vector_blob,
                       (julianday(?) - julianday({ts_expr})) AS age_days
                FROM grievances g
                LEFT JOIN grievance_embeddings e ON g.grievance_id = e.grievance_id AND e.model = ?
                WHERE g.data_origin = 'LIVE_DEMO'
                  AND g.status NOT IN ('Resolved', 'Closed')
                  AND g.category_id = ?
                  AND {ts_expr} IS NOT NULL
                  AND TRIM({ts_expr}) != ''
                  AND julianday({ts_expr}) IS NOT NULL
                  AND (julianday(?) - julianday({ts_expr})) >= 0
                  AND (julianday(?) - julianday({ts_expr})) <= ?
                ORDER BY {ts_expr} DESC
                """,
                (ref_str, q_model, category_id, ref_str, ref_str, float(window_days)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                f"""
                SELECT g.grievance_id, g.raw_text, g.normalized_text, g.category_id, g.broad_location_taluka,
                       g.broad_location_locality, g.incident_group_id, g.submission_date, g.submitted_at, e.vector_blob,
                       CASE
                         WHEN {ts_expr} IS NOT NULL AND julianday({ts_expr}) IS NOT NULL
                         THEN (julianday(?) - julianday({ts_expr}))
                         ELSE NULL
                       END AS age_days
                FROM grievances g
                LEFT JOIN grievance_embeddings e ON g.grievance_id = e.grievance_id AND e.model = ?
                WHERE g.data_origin = 'LIVE_DEMO'
                  AND g.status NOT IN ('Resolved', 'Closed')
                  AND g.category_id = ?
                ORDER BY {ts_expr} DESC
                """,
                (ref_str, q_model, category_id),
            ).fetchall()

        qdrant_scores: dict[str, float] = {}
        qdrant_failed = False
        if self.vector_store is not None and rows:
            try:
                hits = self.vector_store.search(
                    query_vec=q_vec,
                    model=q_model,
                    top_k=len(rows),
                    category_id=category_id,
                    grievance_ids=[str(r["grievance_id"]) for r in rows],
                )
                qdrant_scores = {
                    h["grievance_id"]: float(h["score"])
                    for h in hits
                    if str((h.get("payload") or {}).get("model") or "") == q_model
                }
            except Exception:
                qdrant_scores = {}
                qdrant_failed = True

        best: dict[str, Any] | None = None
        best_sim = -1.0
        scored_count = 0
        skipped_missing_embedding = 0
        for row in rows:
            d = dict(row)
            blob = d.pop("vector_blob", None)
            same_area = is_same_area(
                taluka,
                locality,
                d.get("broad_location_taluka"),
                d.get("broad_location_locality"),
            )
            gid = str(d["grievance_id"])
            if gid in qdrant_scores:
                sim = qdrant_scores[gid]
            elif blob is not None:
                sim = cosine_similarity(q_vec, unpack_vector(blob))
            else:
                # Never mix Jaccard token overlap against cosine similarity thresholds.
                skipped_missing_embedding += 1
                continue
            scored_count += 1
            if same_area:
                effective_cutoff = sim_cutoff if is_dense_query else 0.45
            else:
                effective_cutoff = cross_area_cutoff if is_dense_query else 0.85
            if sim >= effective_cutoff and sim > best_sim:
                d["similarity"] = round(sim, 3)
                d["embedding_model"] = q_model
                d["match_scope"] = "SAME_AREA" if same_area else "CROSS_AREA"
                d["window_days"] = window_days
                raw_age = d.get("age_days")
                d["age_days"] = round(max(0.0, float(raw_age)), 3) if raw_age is not None else None
                best = d
                best_sim = sim

        self.last_duplicate_stats = {
            "query_model": q_model,
            "window_days": window_days,
            "eligible_count": len(rows),
            "scored_count": scored_count,
            "skipped_missing_embedding": skipped_missing_embedding,
            "qdrant_failed": qdrant_failed,
        }
        return best

    def _snapshot_ref_date(self) -> str:
        """Anchor static CSV history SLA checks to the dataset's latest date so stale seeds don't all look overdue."""
        row = self.conn.execute(
            "SELECT MAX(COALESCE(resolution_date, submission_date)) FROM grievances WHERE data_origin = 'SYNTHETIC_DEMO'"
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        row = self.conn.execute(
            "SELECT MAX(COALESCE(resolution_date, submission_date)) FROM grievances"
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        return self._now().date().isoformat()

    def compute_sla_stats(self, category_id: str, department_id: str, sla_days: int) -> SLAStats:
        """Hierarchical resolved-only baseline (Category n>=15 -> Dept n>=10) with category-scoped overdue count."""
        ref_date = self._snapshot_ref_date()

        # Resolved-only turnaround baseline prevents stale open rows from blowing P75 > 30 days.
        cat_rows = self.conn.execute(
            """
            SELECT julianday(resolution_date) - julianday(submission_date) AS dur, sla_days
            FROM grievances
            WHERE category_id = ? AND resolution_date IS NOT NULL AND submission_date IS NOT NULL
            """,
            (category_id,),
        ).fetchall()

        # Strictly category-scoped overdue open count so summing across categories never double-counts.
        cat_overdue_open = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE category_id = ? AND status NOT IN ('Resolved', 'Closed') AND submission_date IS NOT NULL
              AND ((CASE WHEN data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(submission_date)) > sla_days
            """,
            (category_id, ref_date),
        ).fetchone()[0]

        dept_open = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE department_id = ? AND status NOT IN ('Resolved', 'Closed')
              AND (data_origin != 'SYNTHETIC_DEMO' OR julianday(?) - julianday(submission_date) <= 90)
            """,
            (department_id, ref_date),
        ).fetchone()[0]
        dept_resolved_window = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE department_id = ? AND resolution_date IS NOT NULL
              AND (
                (data_origin = 'SYNTHETIC_DEMO' AND julianday(?) - julianday(resolution_date) BETWEEN 0 AND 90)
                OR (data_origin != 'SYNTHETIC_DEMO' AND julianday('now') - julianday(resolution_date) <= 30)
              )
            """,
            (department_id, ref_date),
        ).fetchone()[0]
        open_load_ratio = round(float(dept_open) / max(1, int(dept_resolved_window)), 2)

        if len(cat_rows) >= 15:
            return self._summarize_durations("CATEGORY", cat_rows, int(cat_overdue_open), open_load_ratio)

        dept_rows = self.conn.execute(
            """
            SELECT julianday(resolution_date) - julianday(submission_date) AS dur, sla_days
            FROM grievances
            WHERE department_id = ? AND resolution_date IS NOT NULL AND submission_date IS NOT NULL
            """,
            (department_id,),
        ).fetchall()

        if len(dept_rows) >= 10:
            return self._summarize_durations("DEPARTMENT", dept_rows, int(cat_overdue_open), open_load_ratio)

        if cat_rows:
            return self._summarize_durations("CATEGORY_SMALL_N", cat_rows, int(cat_overdue_open), open_load_ratio)
        return SLAStats(
            tier="DEFAULT",
            sample_size=0,
            breach_rate=0.0,
            p75_days=float(sla_days),
            overdue_open_count=int(cat_overdue_open),
            open_load_ratio=open_load_ratio,
        )

    @staticmethod
    def _summarize_durations(
        tier: str,
        rows: list[sqlite3.Row],
        overdue_open_count: int = 0,
        open_load_ratio: float = 0.0,
    ) -> SLAStats:
        durs = sorted(max(0.0, float(r["dur"])) for r in rows if r["dur"] is not None)
        if not durs:
            return SLAStats(
                tier=tier,
                sample_size=0,
                breach_rate=0.0,
                p75_days=0.0,
                overdue_open_count=overdue_open_count,
                open_load_ratio=open_load_ratio,
            )
        breaches = sum(1 for r in rows if r["dur"] is not None and float(r["dur"]) > float(r["sla_days"]))
        idx = min(len(durs) - 1, math.ceil(0.75 * len(durs)) - 1)
        return SLAStats(
            tier=tier,
            sample_size=len(durs),
            breach_rate=round(breaches / len(durs), 4),
            p75_days=round(durs[idx], 1),
            overdue_open_count=overdue_open_count,
            open_load_ratio=open_load_ratio,
        )

    def count_recent_recurrence(self, category_id: str, locality: str) -> int:
        if not locality:
            return 0
        row = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE category_id = ?
              AND LOWER(COALESCE(broad_location_locality, broad_location_taluka, '')) = LOWER(?)
              AND data_origin = 'LIVE_DEMO'
            """,
            (category_id, locality),
        ).fetchone()
        return int(row[0])

    def next_grievance_id(self) -> str:
        row = self.conn.execute("SELECT COUNT(*) FROM grievances").fetchone()
        return f"GRV-{int(row[0]) + 1:05d}"

    def next_group_id(self) -> str:
        row = self.conn.execute("SELECT COUNT(*) FROM incident_groups").fetchone()
        return f"GRP-{int(row[0]) + 1:04d}"

    def save_ticket_bundle(
        self,
        *,
        grievance_id: str,
        raw_text: str,
        normalized_text: str,
        masked_text: str,
        language: str,
        intake_channel: str,
        category: dict[str, Any] | None,
        department: dict[str, Any] | None,
        taluka: str,
        locality: str,
        decision: str,
        priority: str,
        urgency: str | None,
        affected_scope: str | None,
        sentiment: str | None,
        confidence: float | None,
        ai_summary: str,
        policy_reasons: list[str],
        precedent_ids: list[str],
        duplicate_match: dict[str, Any] | None,
        sla_risk_tier: str,
        sla_risk_reason: str,
        sla_alert: bool,
        resolution_text: str | None,
        audit_reasoning: str,
        total_latency_ms: float,
        model_name: str = "gemini-decision-1",
        langfuse_trace_url: str | None = None,
        sensitive_override: bool = False,
        identity_hiding_override: bool = False,
        audit_action: str | None = None,
        notification_message: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ext_extra = dict(extra) if extra else {}
        policy_version_val = ext_extra.get("policy_version")
        answers_json_val = ext_extra.get("answers_json")
        if answers_json_val is None and isinstance(ext_extra.get("answers"), dict):
            answers_json_val = json.dumps(ext_extra["answers"])
        missing_fields_json_val = ext_extra.get("missing_fields_json")
        if missing_fields_json_val is None and isinstance(ext_extra.get("missing_fields"), list):
            missing_fields_json_val = json.dumps(ext_extra["missing_fields"])
        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        is_unclassified = category is None or department is None
        if is_unclassified:
            cat_id = None
            dept_id = None
            assignee = None
            sla_days: int | None = None
            due_iso: str | None = None
            effective_decision = "HUMAN_REVIEW"
            is_auto = False
            status = "In Progress"
            effective_confidence: float | None = None
            effective_resolution: str | None = None
            effective_dup = None
            effective_sensitive = 1 if (sensitive_override or (category and category.get("sensitive"))) else 0
            effective_identity_hiding = (
                1 if (identity_hiding_override or (category and category.get("identity_hiding"))) else 0
            )
        else:
            cat_id = category["category_id"]
            dept_id = department["department_id"]
            assignee = category["default_assignee"]
            sla_days = int(category["sla_days"])
            due_iso = (now + timedelta(days=sla_days)).date().isoformat()
            effective_decision = decision
            is_auto = decision == "AUTO_RESOLVED"
            # Honest Rule-04 status: never mark Resolved before citizen confirmation or field completion.
            status = "Pending Citizen Confirmation" if is_auto else "In Progress"
            effective_confidence = confidence
            effective_resolution = resolution_text
            effective_dup = duplicate_match
            effective_sensitive = 1 if (sensitive_override or int(category["sensitive"])) else 0
            effective_identity_hiding = 1 if (identity_hiding_override or int(category["identity_hiding"])) else 0

        access_token = secrets.token_urlsafe(18)
        access_token_hash = hash_token(access_token)

        group_id: str | None = None
        event_type = None if is_unclassified else ("AUTO_DISPATCH" if is_auto else ("ESCALATION" if sla_alert else "ROUTING"))
        wo_id: str | None = None if is_unclassified else f"WO-{grievance_id}"
        mock_webhook_id: str | None = None if is_unclassified else department["mock_webhook_id"]
        vec: list[float] | None = None
        used_model: str | None = None
        try:
            if effective_dup:
                group_id = effective_dup.get("incident_group_id")
                if not group_id:
                    group_id = self.next_group_id()
                    self.conn.execute(
                        "INSERT INTO incident_groups (group_id, category_id, broad_locality, status, created_at) VALUES (?, ?, ?, 'SUGGESTED', ?)",
                        (group_id, cat_id, locality or taluka, now_iso),
                    )
                    self.conn.execute(
                        "UPDATE grievances SET incident_group_id = ? WHERE grievance_id = ?",
                        (group_id, effective_dup["grievance_id"]),
                    )

            self.conn.execute(
                """
                INSERT INTO grievances (
                    grievance_id, access_token_hash, raw_text, normalized_text, masked_text, language, intake_channel,
                    category_id, department_id, assignee, broad_location_taluka, broad_location_locality,
                    status, review_queue, priority, urgency, affected_scope, sentiment, confidence,
                    ai_summary, policy_rule_applied, retrieved_precedent_ids, incident_group_id,
                    sla_days, due_date, sla_risk_tier, sla_risk_reason, sla_alert, sensitive, identity_hiding,
                    resolution_text, resolution_actor, ai_auto_closed, langfuse_trace_url,
                    submission_date, resolution_date, submitted_at, resolved_at, data_origin,
                    policy_version, answers_json, missing_fields_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'LIVE_DEMO', ?, ?, ?)
                """,
                (
                    grievance_id,
                    access_token_hash,
                    "[IDENTITY_HIDDEN]" if effective_identity_hiding else raw_text,
                    normalized_text if not effective_identity_hiding else masked_text,
                    masked_text,
                    language,
                    intake_channel,
                    cat_id,
                    dept_id,
                    assignee,
                    taluka,
                    locality,
                    status,
                    effective_decision,
                    priority,
                    urgency,
                    affected_scope,
                    sentiment,
                    effective_confidence,
                    ai_summary,
                    " | ".join(policy_reasons),
                    json.dumps(precedent_ids),
                    group_id,
                    sla_days,
                    due_iso,
                    sla_risk_tier,
                    sla_risk_reason,
                    1 if sla_alert else 0,
                    effective_sensitive,
                    effective_identity_hiding,
                    effective_resolution,
                    "AI_SYSTEM" if is_auto else "NOT_RESOLVED",
                    1 if is_auto else 0,
                    langfuse_trace_url,
                    now.date().isoformat(),
                    None,
                    now_iso,
                    None,
                    policy_version_val,
                    answers_json_val,
                    missing_fields_json_val,
                ),
            )

            # Cache Bucket-B embedding immediately so subsequent duplicate checks find classified tickets.
            # For unclassified manual-triage tickets, optional embedding failure must never abort persistence.
            embed_text = masked_text if effective_identity_hiding else normalized_text
            if is_unclassified:
                self.conn.execute("SAVEPOINT d03_embed_sp")
                try:
                    vec, used_model = self.embedder.embed_one_with_model(embed_text)
                    self.conn.execute(
                        "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT (grievance_id, model) DO UPDATE SET dim = EXCLUDED.dim, "
                        "vector_blob = EXCLUDED.vector_blob, updated_at = EXCLUDED.updated_at",
                        (grievance_id, used_model, len(vec), pack_vector(vec), now_iso),
                    )
                    self.conn.execute("RELEASE SAVEPOINT d03_embed_sp")
                except Exception:
                    self.conn.execute("ROLLBACK TO SAVEPOINT d03_embed_sp")
                    self.conn.execute("RELEASE SAVEPOINT d03_embed_sp")
                    vec, used_model = None, None
            else:
                vec, used_model = self.embedder.embed_one_with_model(embed_text)
                self.conn.execute(
                    "INSERT INTO grievance_embeddings (grievance_id, model, dim, vector_blob, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (grievance_id, model) DO UPDATE SET dim = EXCLUDED.dim, "
                    "vector_blob = EXCLUDED.vector_blob, updated_at = EXCLUDED.updated_at",
                    (grievance_id, used_model, len(vec), pack_vector(vec), now_iso),
                )

            if not is_unclassified and wo_id and mock_webhook_id and event_type:
                self.conn.execute(
                    "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        wo_id,
                        grievance_id,
                        dept_id,
                        mock_webhook_id,
                        event_type,
                        json.dumps(
                            {
                                "grievance_id": grievance_id,
                                "category_id": cat_id,
                                "department_id": dept_id,
                                "priority": priority,
                                "sla_alert": sla_alert,
                                "summary": masked_text if effective_identity_hiding else ai_summary,
                            }
                        ),
                        now_iso,
                    ),
                )

            if notification_message:
                notif_msg = notification_message
            elif is_unclassified:
                notif_msg = f"[{grievance_id}] Received and queued for manual officer triage."
            elif is_auto:
                notif_msg = f"[{grievance_id}] {effective_resolution}"
            else:
                notif_msg = f"[{grievance_id}] Routed to {department['department_name']} for human review."
            self.conn.execute(
                "INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at) VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)",
                (f"NTF-{grievance_id}", grievance_id, notif_msg, now_iso),
            )

            final_audit_action = audit_action or (
                "ROUTE_MANUAL_TRIAGE" if is_unclassified else ("AUTO_DISPATCH" if is_auto else "ROUTE_HUMAN_REVIEW")
            )
            self.conn.execute(
                """
                INSERT INTO audit_logs (
                    grievance_id, actor, model, confidence, action, policy_rule, reasoning, latency_ms, timestamp
                ) VALUES (?, 'AI_SYSTEM', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grievance_id,
                    model_name,
                    effective_confidence,
                    final_audit_action,
                    " | ".join(policy_reasons),
                    audit_reasoning,
                    round(total_latency_ms, 2),
                    now_iso,
                ),
            )
            save_context: dict[str, Any] = {
                "grievance_id": grievance_id,
                "category_id": cat_id,
                "department_id": dept_id,
                "status": status,
                "review_queue": effective_decision,
                "priority": priority,
                "taluka": taluka,
                "locality": locality,
                "sensitive": bool(effective_sensitive),
                "identity_hiding": bool(effective_identity_hiding),
                "submitted_at": now_iso,
                "due_date": due_iso,
                "is_unclassified": is_unclassified,
                "access_token_hash": access_token_hash,
                **{k: v for k, v in ext_extra.items() if k not in ("grievance_id", "access_token_hash")},
            }
            self.registry.run_on_ticket_save(grievance_id, save_context, conn=self.conn)
            self.registry.run_on_ticket_event("CREATED", grievance_id, save_context, conn=self.conn)
            self.conn.commit()
        except Exception:
            # D-04 rollback fix: never leave half-written ghost tickets or poisoned PG transactions.
            self.conn.rollback()
            raise

        # D-04 fix: mirror vector to Qdrant ONLY after the relational transaction commits.
        # Unclassified tickets are only mirrored when sensitive/identity_hiding so A2 can find them safely.
        if (
            self.vector_store is not None
            and vec is not None
            and used_model is not None
            and (not is_unclassified or effective_sensitive or effective_identity_hiding)
        ):
            try:
                self.vector_store.upsert_points(
                    model=used_model,
                    items=[
                        (
                            grievance_id,
                            vec,
                            {
                                "category_id": str(cat_id) if cat_id is not None else "",
                                "sensitive": bool(effective_sensitive),
                                "identity_hiding": bool(effective_identity_hiding),
                                "data_origin": "LIVE_DEMO",
                            },
                        )
                    ],
                )
            except Exception:
                pass

        return {
            "grievance_id": grievance_id,
            "access_token": access_token,
            "status": status,
            "decision": effective_decision,
            "group_id": group_id,
            "work_order_id": wo_id,
            "mock_webhook_id": mock_webhook_id,
            "due_date": due_iso,
            "langfuse_trace_url": langfuse_trace_url,
        }

    def set_trace_url(self, grievance_id: str, trace_url: str | None) -> None:
        if not trace_url:
            return
        self.conn.execute(
            "UPDATE grievances SET langfuse_trace_url = ? WHERE grievance_id = ?",
            (trace_url, grievance_id),
        )
        self.conn.commit()

    def list_human_queue(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT grievance_id, category_id, department_id, priority, status, sla_alert,
                   sla_risk_reason, incident_group_id, sensitive, identity_hiding, masked_text, data_origin
            FROM grievances
            WHERE status IN ('Submitted', 'In Progress')
            ORDER BY CASE data_origin WHEN 'LIVE_DEMO' THEN 0 ELSE 1 END,
                     sla_alert DESC, sensitive DESC, submission_date DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_audits(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM audit_logs ORDER BY log_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def top_breaching_categories(self, limit: int = 8) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT c.category_id, c.subcategory, c.sla_days,
                   COUNT(*) AS n_resolved,
                   ROUND(100.0 * SUM(CASE WHEN (julianday(g.resolution_date) - julianday(g.submission_date)) > c.sla_days THEN 1 ELSE 0 END) / COUNT(*), 1) AS breach_pct
            FROM grievances g
            JOIN categories c ON g.category_id = c.category_id
            WHERE g.resolution_date IS NOT NULL
            GROUP BY c.category_id, c.subcategory, c.sla_days
            ORDER BY breach_pct DESC, n_resolved DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_grievance(self, grievance_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT g.*, c.category, c.subcategory, d.department_name, d.mock_webhook_id,
                   ig.status AS group_status
            FROM grievances g
            LEFT JOIN categories c ON g.category_id = c.category_id
            LEFT JOIN departments d ON g.department_id = d.department_id
            LEFT JOIN incident_groups ig ON g.incident_group_id = ig.group_id
            WHERE g.grievance_id = ?
            """,
            (grievance_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d.pop("access_token_hash", None)
        if d.get("identity_hiding"):
            d["raw_text"] = "[IDENTITY_HIDDEN]"
            d["normalized_text"] = "[IDENTITY_HIDDEN]"
        else:
            from .policy import scrub_pii

            if d.get("raw_text"):
                d["raw_text"] = scrub_pii(str(d["raw_text"]))
            if d.get("normalized_text"):
                d["normalized_text"] = scrub_pii(str(d["normalized_text"]))
        notifs = self.conn.execute(
            "SELECT * FROM notifications WHERE grievance_id = ? ORDER BY created_at DESC",
            (grievance_id,),
        ).fetchall()
        audits = self.conn.execute(
            "SELECT * FROM audit_logs WHERE grievance_id = ? ORDER BY log_id DESC",
            (grievance_id,),
        ).fetchall()
        d["notifications"] = [dict(n) for n in notifs]
        d["audit_logs"] = [dict(a) for a in audits]
        return d

    def verify_ticket_token(self, grievance_id: str, token: str | None) -> bool:
        if not token:
            return False
        row = self.conn.execute(
            "SELECT access_token_hash FROM grievances WHERE grievance_id = ?",
            (grievance_id,),
        ).fetchone()
        if not row or not row["access_token_hash"]:
            return False
        return hmac.compare_digest(str(row["access_token_hash"]), hash_token(token.strip()))

    def list_departments(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM departments ORDER BY department_id").fetchall()
        return [dict(r) for r in rows]

    def list_history(
        self,
        *,
        query: str = "",
        category_id: str = "",
        status: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["data_origin = 'SYNTHETIC_DEMO'"]
        params: list[Any] = []
        if category_id:
            clauses.append("category_id = ?")
            params.append(category_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if query:
            clauses.append("(LOWER(raw_text) LIKE ? OR LOWER(masked_text) LIKE ?)")
            like = f"%{query.lower()}%"
            params.extend([like, like])
        params.append(max(1, min(limit, 200)))
        rows = self.conn.execute(
            f"""
            SELECT grievance_id, category_id, department_id, broad_location_taluka, broad_location_locality,
                   status, priority, masked_text, resolution_text, sensitive, submission_date, resolution_date
            FROM grievances
            WHERE {' AND '.join(clauses)}
            ORDER BY grievance_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def record_work_order(
        self,
        *,
        grievance_id: str,
        department_id: str,
        mock_webhook_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        now_iso = self._now().isoformat(timespec="seconds")
        wo_id = f"WO-{event_type}-{grievance_id}-{int(self._now().timestamp())}"
        self.conn.execute(
            "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (wo_id, grievance_id, department_id, mock_webhook_id, event_type, json.dumps(payload), now_iso),
        )
        self.conn.commit()
        return {
            "work_order_id": wo_id,
            "grievance_id": grievance_id,
            "department_id": department_id,
            "mock_webhook_id": mock_webhook_id,
            "event_type": event_type,
            "created_at": now_iso,
        }

    def officer_assign(
        self,
        grievance_id: str,
        department_id: str,
        assignee: str,
        *,
        officer_id: str = "duty_officer",
    ) -> dict[str, Any] | None:
        row = self.get_grievance(grievance_id)
        if not row:
            return None
        if row.get("category_id") is None or row.get("department_id") is None:
            raise ValueError(
                "category_id is required to complete manual triage for an unclassified ticket."
            )
        dept = self.get_department(department_id)
        if not dept:
            return None
        now_iso = self._now().isoformat(timespec="seconds")
        new_assignee = assignee.strip() or row.get("assignee") or officer_id
        try:
            self.conn.execute(
                "UPDATE grievances SET department_id = ?, assignee = ? WHERE grievance_id = ?",
                (department_id, new_assignee, grievance_id),
            )
            self.conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'ASSIGN', 'Officer Reassignment', ?, ?)
                """,
                (
                    grievance_id,
                    f"[officer={officer_id}] Reassigned to {department_id} ({dept['department_name']}) / {new_assignee}",
                    now_iso,
                ),
            )
            self.registry.run_on_ticket_event(
                "ASSIGNED",
                grievance_id,
                {
                    "grievance_id": grievance_id,
                    "department_id": department_id,
                    "assignee": new_assignee,
                    "officer_id": officer_id,
                    "timestamp": now_iso,
                },
                conn=self.conn,
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_grievance(grievance_id)

    def complete_manual_triage(
        self,
        grievance_id: str,
        category_id: str,
        department_id: str | None = None,
        assignee: str = "",
        *,
        officer_id: str = "duty_officer",
    ) -> dict[str, Any] | None:
        """Atomically classify an unclassified manual-triage ticket and issue its initial work order once."""
        row = self.get_grievance(grievance_id)
        if not row:
            return None
        if row.get("category_id") is not None and row.get("department_id") is not None:
            raise InvalidStatusTransitionError(
                f"Ticket {grievance_id} is already classified; manual triage completion applies only to unclassified tickets."
            )

        cat = self.get_category(category_id)
        if not cat:
            raise ValueError(f"Unknown category_id: {category_id}")
        expected_dept_id = str(cat["responsible_department_id"])
        requested_dept_id = (department_id or expected_dept_id).strip().upper()
        if requested_dept_id != expected_dept_id:
            raise ValueError(
                f"Department {requested_dept_id} does not match responsible department {expected_dept_id} for category {category_id}."
            )
        dept = self.get_department(expected_dept_id)
        if not dept:
            raise ValueError(f"Responsible department {expected_dept_id} not found for category {category_id}.")

        sla_days = int(cat["sla_days"])
        orig_dt = (
            parse_utc_timestamp(row.get("submitted_at"))
            or parse_utc_timestamp(row.get("submission_date"))
            or self._now()
        )
        due_date = (orig_dt + timedelta(days=sla_days)).date().isoformat()
        new_assignee = assignee.strip() or cat.get("default_assignee") or officer_id
        effective_sensitive = max(int(row.get("sensitive") or 0), int(cat["sensitive"]))
        effective_identity_hiding = max(int(row.get("identity_hiding") or 0), int(cat["identity_hiding"]))
        now_iso = self._now().isoformat(timespec="seconds")
        wo_id = f"WO-{grievance_id}"

        try:
            cur = self.conn.execute(
                """
                UPDATE grievances
                SET category_id = ?, department_id = ?, assignee = ?, sla_days = ?, due_date = ?,
                    sensitive = ?, identity_hiding = ?,
                    raw_text = CASE WHEN ? = 1 THEN '[IDENTITY_HIDDEN]' ELSE raw_text END,
                    normalized_text = CASE WHEN ? = 1 THEN masked_text ELSE normalized_text END
                WHERE grievance_id = ? AND (category_id IS NULL OR department_id IS NULL)
                """,
                (
                    cat["category_id"],
                    dept["department_id"],
                    new_assignee,
                    sla_days,
                    due_date,
                    effective_sensitive,
                    effective_identity_hiding,
                    effective_identity_hiding,
                    effective_identity_hiding,
                    grievance_id,
                ),
            )
            if cur.rowcount == 0:
                self.conn.rollback()
                raise InvalidStatusTransitionError(
                    f"Concurrent triage completion on {grievance_id}; request rejected."
                )

            existing_wo = self.conn.execute(
                "SELECT 1 FROM work_orders WHERE work_order_id = ? OR grievance_id = ? LIMIT 1",
                (wo_id, grievance_id),
            ).fetchone()
            if not existing_wo:
                self.conn.execute(
                    "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        wo_id,
                        grievance_id,
                        dept["department_id"],
                        dept["mock_webhook_id"],
                        "MANUAL_TRIAGE_ROUTING",
                        json.dumps(
                            {
                                "grievance_id": grievance_id,
                                "category_id": cat["category_id"],
                                "department_id": dept["department_id"],
                                "priority": row.get("priority"),
                                "sla_alert": bool(row.get("sla_alert")),
                                "summary": row.get("masked_text") if effective_identity_hiding else row.get("ai_summary"),
                            }
                        ),
                        now_iso,
                    ),
                )

            self.conn.execute(
                "INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at) VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)",
                (
                    f"NTF-TRIAGE-{grievance_id}",
                    grievance_id,
                    f"[{grievance_id}] Classified and routed to {dept['department_name']} for human review.",
                    now_iso,
                ),
            )
            self.conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'MANUAL_TRIAGE_COMPLETE', 'Officer Manual Triage', ?, ?)
                """,
                (
                    grievance_id,
                    (
                        f"[officer={officer_id}] Completed manual triage: "
                        f"category={cat['category_id']}, department={dept['department_id']} ({dept['department_name']}), "
                        f"assignee={new_assignee}, sla_days={sla_days}, due_date={due_date}, "
                        f"sensitive={effective_sensitive}, identity_hiding={effective_identity_hiding}"
                    ),
                    now_iso,
                ),
            )
            self.registry.run_on_ticket_event(
                "TRIAGED",
                grievance_id,
                {
                    "grievance_id": grievance_id,
                    "category_id": cat["category_id"],
                    "department_id": dept["department_id"],
                    "assignee": new_assignee,
                    "sla_days": sla_days,
                    "due_date": due_date,
                    "officer_id": officer_id,
                    "timestamp": now_iso,
                },
                conn=self.conn,
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_grievance(grievance_id)

    def confirm_grievance(self, grievance_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT status FROM grievances WHERE grievance_id = ?",
            (grievance_id,),
        ).fetchone()
        if not row:
            return None
        current_status = str(row["status"])
        validate_status_transition(current_status, "Closed", "CITIZEN")
        gate = self.registry.check_can_close(grievance_id, actor="CITIZEN", target_status="Closed")
        if not gate.allowed:
            reason_msg = "; ".join(gate.reasons) or "closure blocked by extension policy"
            raise ValueError(f"Cannot close ticket {grievance_id}: {reason_msg}")

        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        try:
            cur = self.conn.execute(
                """
                UPDATE grievances
                SET status = 'Closed', citizen_feedback = 'Confirmed by citizen',
                    resolution_date = COALESCE(resolution_date, ?),
                    resolved_at = COALESCE(resolved_at, ?)
                WHERE grievance_id = ? AND status = ?
                """,
                (now.date().isoformat(), now_iso, grievance_id, current_status),
            )
            if cur.rowcount == 0:
                raise InvalidStatusTransitionError(
                    f"Concurrent status change on {grievance_id}; confirmation rejected."
                )
            self.conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'CITIZEN', NULL, NULL, 'CITIZEN_CONFIRM', 'Citizen Confirmation Loop', 'Citizen confirmed resolution.', ?)
                """,
                (grievance_id, now_iso),
            )
            self.registry.run_on_ticket_event(
                "STATUS_CHANGED",
                grievance_id,
                {
                    "grievance_id": grievance_id,
                    "from_status": current_status,
                    "to_status": "Closed",
                    "actor": "CITIZEN",
                    "timestamp": now_iso,
                },
                conn=self.conn,
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_grievance(grievance_id)

    def dispute_grievance(self, grievance_id: str, reason: str = "Citizen disputed auto-resolution") -> dict[str, Any] | None:
        row = self.get_grievance(grievance_id)
        if not row:
            return None
        current_status = str(row["status"])
        validate_status_transition(current_status, "In Progress", "CITIZEN")

        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        try:
            cur = self.conn.execute(
                """
                UPDATE grievances
                SET status = 'In Progress', review_queue = 'HUMAN_REVIEW', disputed = 1,
                    ai_auto_closed = 0, citizen_feedback = ?,
                    resolution_date = NULL, resolved_at = NULL
                WHERE grievance_id = ? AND status = ?
                """,
                (f"Disputed: {reason}", grievance_id, current_status),
            )
            if cur.rowcount == 0:
                raise InvalidStatusTransitionError(
                    f"Concurrent status change on {grievance_id}; dispute rejected."
                )
            if row.get("department_id") and row.get("mock_webhook_id"):
                self.conn.execute(
                    "INSERT INTO work_orders (work_order_id, grievance_id, department_id, mock_webhook_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, 'REOPEN', ?, ?)",
                    (
                        f"WO-REOPEN-{grievance_id}-{int(now.timestamp())}-{secrets.token_hex(2)}",
                        grievance_id,
                        row["department_id"],
                        row["mock_webhook_id"],
                        json.dumps({"grievance_id": grievance_id, "event": "DISPUTE_REOPEN", "reason": reason}),
                        now_iso,
                    ),
                )
            reopen_note = (
                f"Reopened to HUMAN_REVIEW: {reason}"
                if row.get("department_id") and row.get("mock_webhook_id")
                else f"Reopened unclassified ticket to HUMAN_REVIEW (no departmental work order): {reason}"
            )
            self.conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'CITIZEN', NULL, NULL, 'DISPUTE_REOPEN', 'Dispute Loop', ?, ?)
                """,
                (grievance_id, reopen_note, now_iso),
            )
            self.registry.run_on_ticket_event(
                "DISPUTED",
                grievance_id,
                {
                    "grievance_id": grievance_id,
                    "from_status": current_status,
                    "to_status": "In Progress",
                    "reason": reason,
                    "timestamp": now_iso,
                },
                conn=self.conn,
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_grievance(grievance_id)

    def list_queue_enriched(
        self,
        limit: int = 25,
        *,
        status: str = "",
        review_queue: str = "",
        sla_alert: str = "",
        group_id: str = "",
        search: str = "",
        priority: str = "",
        data_origin: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status == "ALL":
            pass
        elif status:
            clauses.append("g.status = ?")
            params.append(status)
        else:
            clauses.append("g.status IN ('Submitted', 'In Progress', 'Pending Citizen Confirmation')")
        if review_queue:
            clauses.append("g.review_queue = ?")
            params.append(review_queue)
        if sla_alert.lower() in {"1", "true", "yes"}:
            clauses.append("g.sla_alert = 1")
        if group_id:
            clauses.append("g.incident_group_id = ?")
            params.append(group_id)
        if priority:
            clauses.append("UPPER(g.priority) = ?")
            params.append(priority.upper())
        if data_origin:
            clauses.append("g.data_origin = ?")
            params.append(data_origin)
        if search:
            like = f"%{search.lower()}%"
            clauses.append(
                "(LOWER(g.grievance_id) LIKE ? OR LOWER(COALESCE(c.subcategory, '')) LIKE ? OR LOWER(COALESCE(d.department_name, '')) LIKE ? "
                "OR LOWER(COALESCE(g.broad_location_locality, '')) LIKE ? OR LOWER(COALESCE(g.broad_location_taluka, '')) LIKE ? "
                "OR LOWER(COALESCE(g.masked_text, '')) LIKE ?)"
            )
            params.extend([like, like, like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        rows = self.conn.execute(
            f"""
            SELECT g.grievance_id, g.category_id, c.subcategory, g.department_id, d.department_name,
                   g.assignee, g.priority, g.urgency, g.sentiment, g.confidence, g.status, g.review_queue,
                   g.ai_summary, g.policy_rule_applied, g.sla_alert, g.sla_risk_tier, g.sla_risk_reason,
                   g.incident_group_id, ig.status AS group_status, g.sensitive, g.identity_hiding,
                   g.masked_text, g.disputed, g.langfuse_trace_url, g.broad_location_taluka,
                   g.broad_location_locality, g.data_origin, g.submission_date, g.submitted_at, g.resolved_at, g.due_date, g.sla_days
            FROM grievances g
            LEFT JOIN categories c ON g.category_id = c.category_id
            LEFT JOIN departments d ON g.department_id = d.department_id
            LEFT JOIN incident_groups ig ON g.incident_group_id = ig.group_id
            {where_sql}
            ORDER BY CASE g.data_origin WHEN 'LIVE_DEMO' THEN 0 ELSE 1 END,
                     g.disputed DESC,
                     g.sla_alert DESC,
                     g.sensitive DESC,
                     COALESCE(g.submitted_at, g.submission_date) DESC,
                     g.grievance_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def officer_update_status(
        self,
        grievance_id: str,
        status: str,
        resolution_text: str,
        *,
        officer_id: str = "duty_officer",
    ) -> dict[str, Any] | None:
        row = self.get_grievance(grievance_id)
        if not row:
            return None
        current_status = str(row["status"])
        validate_status_transition(current_status, status, "HUMAN_OFFICER")
        is_unclassified = row.get("category_id") is None or row.get("department_id") is None
        if is_unclassified and status in {"Pending Citizen Confirmation", "Resolved", "Closed"}:
            raise InvalidStatusTransitionError(
                f"Cannot move unclassified ticket {grievance_id} to {status!r}; complete manual triage first."
            )
        if status in {"Resolved", "Closed"}:
            gate = self.registry.check_can_close(
                grievance_id, actor="HUMAN_OFFICER", target_status=status
            )
            if not gate.allowed:
                reason_msg = "; ".join(gate.reasons) or "closure blocked by extension policy"
                raise ValueError(f"Cannot close ticket {grievance_id}: {reason_msg}")

        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        try:
            if status in {"Resolved", "Closed"}:
                cur = self.conn.execute(
                    """
                    UPDATE grievances
                    SET status = ?, resolution_text = ?, resolution_actor = 'HUMAN_OFFICER',
                        resolution_date = COALESCE(?, resolution_date),
                        resolved_at = COALESCE(?, resolved_at)
                    WHERE grievance_id = ? AND status = ?
                    """,
                    (status, resolution_text, now.date().isoformat(), now_iso, grievance_id, current_status),
                )
            else:
                # Reopening clears authoritative resolution timestamps while preserving historical audit_logs.
                cur = self.conn.execute(
                    """
                    UPDATE grievances
                    SET status = ?, resolution_text = ?, resolution_actor = 'HUMAN_OFFICER',
                        resolution_date = NULL, resolved_at = NULL
                    WHERE grievance_id = ? AND status = ?
                    """,
                    (status, resolution_text, grievance_id, current_status),
                )
            if cur.rowcount == 0:
                raise InvalidStatusTransitionError(
                    f"Concurrent status change on {grievance_id}; officer update rejected."
                )
            self.conn.execute(
                """
                INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                VALUES (?, 'HUMAN_OFFICER', NULL, NULL, 'OFFICER_UPDATE', 'Human Officer Review', ?, ?)
                """,
                (grievance_id, f"[officer={officer_id}] Updated status to {status}: {resolution_text}", now_iso),
            )

            # Fan-out notifications to all linked tickets if part of an APPROVED duplicate group
            if row.get("incident_group_id") and row.get("group_status") == "APPROVED":
                linked = self.conn.execute(
                    "SELECT grievance_id FROM grievances WHERE incident_group_id = ?",
                    (row["incident_group_id"],),
                ).fetchall()
                from .policy import scrub_pii

                safe_own_note = scrub_pii(resolution_text) if resolution_text else ""
                for idx, lr in enumerate(linked):
                    gid = lr["grievance_id"]
                    if gid == grievance_id:
                        msg = f"[{gid}] Status update ({status}): {safe_own_note}" if safe_own_note else f"[{gid}] Status update ({status})."
                    else:
                        # D-02 privacy fix: never leak one ticket's officer note to other citizens in the group.
                        msg = f"[{gid}] Status update ({status})."
                    self.conn.execute(
                        "INSERT INTO notifications (notification_id, grievance_id, channel, message, created_at) VALUES (?, ?, 'WHATSAPP_SIM', ?, ?)",
                        (
                            f"NTF-GRP-{gid}-{int(now.timestamp())}-{idx}-{secrets.token_hex(2)}",
                            gid,
                            msg,
                            now_iso,
                        ),
                    )
            self.registry.run_on_ticket_event(
                "STATUS_CHANGED",
                grievance_id,
                {
                    "grievance_id": grievance_id,
                    "from_status": current_status,
                    "to_status": status,
                    "actor": "HUMAN_OFFICER",
                    "officer_id": officer_id,
                    "timestamp": now_iso,
                },
                conn=self.conn,
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_grievance(grievance_id)

    def update_group_status(
        self,
        group_id: str,
        action: str,
        *,
        officer_id: str = "duty_officer",
    ) -> dict[str, Any] | None:
        status = "APPROVED" if action.upper() == "APPROVE" else "SPLIT"
        grp = self.conn.execute("SELECT group_id FROM incident_groups WHERE group_id = ?", (group_id,)).fetchone()
        if not grp:
            return None
        linked = self.conn.execute(
            "SELECT grievance_id FROM grievances WHERE incident_group_id = ?", (group_id,)
        ).fetchall()
        try:
            self.conn.execute(
                "UPDATE incident_groups SET status = ? WHERE group_id = ?",
                (status, group_id),
            )
            if status == "SPLIT":
                self.conn.execute("UPDATE grievances SET incident_group_id = NULL WHERE incident_group_id = ?", (group_id,))
            now_iso = self._now().isoformat(timespec="seconds")
            if linked:
                self.conn.execute(
                    """
                    INSERT INTO audit_logs (grievance_id, actor, model, confidence, action, policy_rule, reasoning, timestamp)
                    VALUES (?, 'HUMAN_OFFICER', NULL, NULL, ?, 'Duplicate Group Review', ?, ?)
                    """,
                    (
                        linked[0]["grievance_id"],
                        f"GROUP_{status}",
                        f"[officer={officer_id}] Set group {group_id} to {status} ({len(linked)} linked ticket(s)).",
                        now_iso,
                    ),
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"group_id": group_id, "status": status, "officer_id": officer_id}

    def get_console_summary(self, *, data_origin: str = "") -> dict[str, Any]:
        """Non-PII aggregate metrics for the Civic Operations Console Overview, SLA Watch & Departments."""
        ref_date = self._snapshot_ref_date()
        origin_clause = "WHERE data_origin = ?" if data_origin else ""
        origin_params: tuple[Any, ...] = (data_origin,) if data_origin else ()

        total_grievances = self.conn.execute(
            f"SELECT COUNT(*) FROM grievances {origin_clause}", origin_params
        ).fetchone()[0]
        synthetic_count = self.conn.execute(
            "SELECT COUNT(*) FROM grievances WHERE data_origin = 'SYNTHETIC_DEMO'"
        ).fetchone()[0]
        live_count = self.conn.execute(
            "SELECT COUNT(*) FROM grievances WHERE data_origin = 'LIVE_DEMO'"
        ).fetchone()[0]
        pending_conf = self.conn.execute(
            f"SELECT COUNT(*) FROM grievances {origin_clause + (' AND ' if origin_clause else 'WHERE ')}status = 'Pending Citizen Confirmation'",
            origin_params,
        ).fetchone()[0]
        human_review_open = self.conn.execute(
            f"SELECT COUNT(*) FROM grievances {origin_clause + (' AND ' if origin_clause else 'WHERE ')}review_queue = 'HUMAN_REVIEW' AND status IN ('Submitted', 'In Progress')",
            origin_params,
        ).fetchone()[0]
        incident_groups_total = self.conn.execute("SELECT COUNT(*) FROM incident_groups").fetchone()[0]
        incident_groups_suggested = self.conn.execute(
            "SELECT COUNT(*) FROM incident_groups WHERE status = 'SUGGESTED'"
        ).fetchone()[0]
        work_orders_total = self.conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0]
        audit_events_total = self.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        emb_row = self.conn.execute(
            "SELECT model, COUNT(*) AS cnt FROM grievance_embeddings GROUP BY model ORDER BY cnt DESC LIMIT 1"
        ).fetchone()
        embeddings_total = int(emb_row["cnt"]) if emb_row else 0
        embedding_model = str(emb_row["model"]) if emb_row else self.embedder.model_name

        band_rows = self.conn.execute(
            f"""
            SELECT
              CASE
                WHEN age <= 3 THEN '1-3 days'
                WHEN age <= 7 THEN '4-7 days'
                WHEN age <= 14 THEN '8-14 days'
                ELSE '> 14 days'
              END AS band,
              COUNT(*) AS cnt
            FROM (
              SELECT (CASE WHEN data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(submission_date) AS age
              FROM grievances
              {origin_clause + (' AND ' if origin_clause else 'WHERE ')}status NOT IN ('Resolved', 'Closed') AND submission_date IS NOT NULL
            ) AS aged
            GROUP BY band
            """,
            (ref_date, *origin_params),
        ).fetchall()
        band_map = {str(r["band"]): int(r["cnt"]) for r in band_rows}
        age_bands = [
            {"label": lbl, "count": band_map.get(lbl, 0)}
            for lbl in ("1-3 days", "4-7 days", "8-14 days", "> 14 days")
        ]

        overdue_open_total = self.conn.execute(
            f"""
            SELECT COUNT(*) FROM grievances
            {origin_clause + (' AND ' if origin_clause else 'WHERE ')}status NOT IN ('Resolved', 'Closed')
              AND sla_days IS NOT NULL
              AND submission_date IS NOT NULL
              AND ((CASE WHEN data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(submission_date)) > sla_days
            """,
            (*origin_params, ref_date),
        ).fetchone()[0]
        synthetic_overdue_open = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE data_origin = 'SYNTHETIC_DEMO' AND status NOT IN ('Resolved', 'Closed')
              AND sla_days IS NOT NULL
              AND submission_date IS NOT NULL AND (julianday(?) - julianday(submission_date)) > sla_days
            """,
            (ref_date,),
        ).fetchone()[0]
        live_overdue_open = self.conn.execute(
            """
            SELECT COUNT(*) FROM grievances
            WHERE data_origin != 'SYNTHETIC_DEMO' AND status NOT IN ('Resolved', 'Closed')
              AND sla_days IS NOT NULL
              AND submission_date IS NOT NULL AND (julianday('now') - julianday(submission_date)) > sla_days
            """
        ).fetchone()[0]

        def _series_10(table: str, date_col: str) -> list[int]:
            rows = self.conn.execute(
                f"SELECT substr({date_col}, 1, 7) AS ym, COUNT(*) AS cnt FROM {table} WHERE {date_col} IS NOT NULL GROUP BY ym ORDER BY ym DESC LIMIT 10"
            ).fetchall()
            vals = [int(r["cnt"]) for r in reversed(rows)]
            return vals if vals else [0]

        sparklines = {
            "grievances": _series_10("grievances", "submission_date"),
            "incident_groups": _series_10("incident_groups", "created_at"),
            "work_orders": _series_10("work_orders", "created_at"),
            "audit_logs": _series_10("audit_logs", "timestamp"),
        }

        dept_rows = self.conn.execute(
            """
            SELECT d.department_id, d.department_name, d.mock_webhook_id,
                   COUNT(g.grievance_id) AS total,
                   SUM(CASE WHEN g.status NOT IN ('Resolved', 'Closed') THEN 1 ELSE 0 END) AS open_count,
                   SUM(CASE WHEN g.status IN ('Resolved', 'Closed') THEN 1 ELSE 0 END) AS resolved_count,
                   SUM(CASE WHEN g.status NOT IN ('Resolved', 'Closed') AND g.sla_days IS NOT NULL AND g.submission_date IS NOT NULL
                             AND ((CASE WHEN g.data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(g.submission_date)) > g.sla_days
                            THEN 1 ELSE 0 END) AS overdue_count,
                   ROUND(100.0 * SUM(CASE WHEN g.resolution_date IS NOT NULL
                             AND (julianday(g.resolution_date) - julianday(g.submission_date)) > g.sla_days
                            THEN 1 ELSE 0 END) / CASE WHEN SUM(CASE WHEN g.resolution_date IS NOT NULL THEN 1 ELSE 0 END) > 0
                                                      THEN SUM(CASE WHEN g.resolution_date IS NOT NULL THEN 1 ELSE 0 END)
                                                      ELSE 1 END, 1) AS breach_pct
            FROM departments d
            LEFT JOIN grievances g ON d.department_id = g.department_id
            GROUP BY d.department_id, d.department_name, d.mock_webhook_id
            ORDER BY overdue_count DESC, open_count DESC, d.department_id ASC
            """,
            (ref_date,),
        ).fetchall()

        return {
            "snapshot_ref_date": ref_date,
            "total_grievances": int(total_grievances),
            "synthetic_count": int(synthetic_count),
            "live_count": int(live_count),
            "pending_confirmation": int(pending_conf),
            "human_review_open": int(human_review_open),
            "incident_groups_total": int(incident_groups_total),
            "incident_groups_suggested": int(incident_groups_suggested),
            "work_orders_total": int(work_orders_total),
            "audit_events_total": int(audit_events_total),
            "overdue_open_total": int(overdue_open_total),
            "synthetic_overdue_open": int(synthetic_overdue_open),
            "live_overdue_open": int(live_overdue_open),
            "embeddings_total": embeddings_total,
            "embedding_model": embedding_model,
            "age_bands": age_bands,
            "sparklines": sparklines,
            "top_breaches": self.top_breaching_categories(10),
            "departments": [dict(r) for r in dept_rows],
        }

    def list_incident_groups(self, *, status: str = "") -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if status and status != "ALL":
            clauses.append("ig.status = ?")
            params.append(status.upper())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"""
            SELECT ig.group_id, ig.category_id, c.subcategory, d.department_name,
                   ig.broad_locality, ig.status, ig.created_at
            FROM incident_groups ig
            LEFT JOIN categories c ON ig.category_id = c.category_id
            LEFT JOIN departments d ON c.responsible_department_id = d.department_id
            {where_sql}
            ORDER BY CASE ig.status WHEN 'SUGGESTED' THEN 0 WHEN 'APPROVED' THEN 1 ELSE 2 END, ig.created_at DESC
            """,
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            members = self.conn.execute(
                "SELECT grievance_id FROM grievances WHERE incident_group_id = ? ORDER BY submission_date DESC",
                (item["group_id"],),
            ).fetchall()
            item["member_ids"] = [str(m["grievance_id"]) for m in members]
            item["member_count"] = len(item["member_ids"])
            out.append(item)
        return out

    def list_work_orders(self, *, event_type: str = "", limit: int = 100) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if event_type and event_type != "ALL":
            clauses.append("w.event_type = ?")
            params.append(event_type.upper())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        rows = self.conn.execute(
            f"""
            SELECT w.work_order_id, w.grievance_id, w.department_id, d.department_name,
                   w.mock_webhook_id, w.event_type, w.payload_json, w.created_at,
                   g.status AS grievance_status
            FROM work_orders w
            LEFT JOIN departments d ON w.department_id = d.department_id
            LEFT JOIN grievances g ON w.grievance_id = g.grievance_id
            {where_sql}
            ORDER BY w.created_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def list_overdue_tickets(
        self,
        *,
        limit: int = 60,
        triage_limit_hours: int = 24,
        include_held: bool = False,
    ) -> list[dict[str, Any]]:
        ref_date = self._snapshot_ref_date()
        max_rows = max(1, min(limit, 200))
        held_out: list[dict[str, Any]] = []
        if include_held:
            now_dt = self.clock.now() if getattr(self, "clock", None) is not None else datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            else:
                now_dt = now_dt.astimezone(timezone.utc)
            limit_hours = max(1, int(triage_limit_hours))
            held_rows = self.conn.execute(
                """
                SELECT g.grievance_id, g.category_id, c.subcategory, g.department_id, d.department_name,
                       g.priority, g.status, g.review_queue, g.sla_days, g.sla_risk_tier,
                       g.submission_date, g.submitted_at,
                       g.broad_location_locality, g.broad_location_taluka, g.masked_text,
                       g.identity_hiding, g.data_origin
                FROM grievances g
                LEFT JOIN categories c ON g.category_id = c.category_id
                LEFT JOIN departments d ON g.department_id = d.department_id
                WHERE g.status NOT IN ('Resolved', 'Closed')
                  AND (g.category_id IS NULL OR g.department_id IS NULL OR g.sla_days IS NULL)
                """
            ).fetchall()
            for r in held_rows:
                d = dict(r)
                sub_raw = d.get("submitted_at") or d.get("submission_date")
                if not sub_raw:
                    continue
                sub_text = str(sub_raw).strip()
                if len(sub_text) == 10 and sub_text[4] == "-" and sub_text[7] == "-":
                    sub_dt = datetime.fromisoformat(f"{sub_text}T00:00:00+00:00")
                else:
                    sub_dt = datetime.fromisoformat(sub_text.replace("Z", "+00:00"))
                    if sub_dt.tzinfo is None:
                        sub_dt = sub_dt.replace(tzinfo=timezone.utc)
                    else:
                        sub_dt = sub_dt.astimezone(timezone.utc)
                age_hours = (now_dt - sub_dt).total_seconds() / 3600.0
                if age_hours < float(limit_hours):
                    continue
                d["age_days"] = round(age_hours / 24.0, 1)
                d["days_overdue"] = round(max(0.0, (age_hours - float(limit_hours)) / 24.0), 1)
                d["overdue_reason"] = "TRIAGE_LIMIT_EXCEEDED"
                held_out.append(d)
            held_out.sort(key=lambda x: -float(x["days_overdue"]))

        rows = self.conn.execute(
            """
            SELECT g.grievance_id, g.category_id, c.subcategory, g.department_id, d.department_name,
                   g.priority, g.status, g.review_queue, g.sla_days, g.sla_risk_tier, g.submission_date,
                   g.broad_location_locality, g.broad_location_taluka, g.masked_text, g.identity_hiding, g.data_origin,
                   ((CASE WHEN g.data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(g.submission_date)) AS age_days
            FROM grievances g
            JOIN categories c ON g.category_id = c.category_id
            JOIN departments d ON g.department_id = d.department_id
            WHERE g.status NOT IN ('Resolved', 'Closed')
              AND g.sla_days IS NOT NULL
              AND g.submission_date IS NOT NULL
              AND ((CASE WHEN g.data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(g.submission_date)) > g.sla_days
            ORDER BY (((CASE WHEN g.data_origin = 'SYNTHETIC_DEMO' THEN julianday(?) ELSE julianday('now') END) - julianday(g.submission_date)) - g.sla_days) DESC,
                     CASE g.priority WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END
            LIMIT ?
            """,
            (ref_date, ref_date, ref_date, max_rows),
        ).fetchall()
        out = list(held_out)
        for r in rows:
            d = dict(r)
            age_days = round(float(d["age_days"]), 1)
            d["age_days"] = age_days
            d["days_overdue"] = round(max(0.0, age_days - float(d["sla_days"])), 1)
            out.append(d)
        return out[:max_rows]
