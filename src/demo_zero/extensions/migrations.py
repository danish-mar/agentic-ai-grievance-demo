from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

# Fixed deterministic module execution order across all backends.
MODULE_ORDER: tuple[str, ...] = ("core_extensions", "governance", "intelligence", "operations")

OPTIONAL_GRIEVANCE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    # (column_name, sqlite_type_sql, postgres_type_sql)
    ("policy_version", "TEXT", "TEXT"),
    ("answers_json", "TEXT", "TEXT"),
    ("missing_fields_json", "TEXT", "TEXT"),
    ("escalation_level", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
    ("level_due_at", "TEXT", "TEXT"),
)


@dataclass(frozen=True)
class ExtensionMigration:
    """Single idempotent schema migration belonging to an extension module."""

    migration_id: str
    module: str
    apply: Callable[[Any, bool], None]


_REGISTERED_MIGRATIONS: list[ExtensionMigration] = []


def register_migration(migration: ExtensionMigration) -> None:
    if migration.module not in MODULE_ORDER:
        raise ValueError(f"Unknown migration module {migration.module!r}; expected one of {MODULE_ORDER}.")
    if any(m.migration_id == migration.migration_id for m in _REGISTERED_MIGRATIONS):
        return
    _REGISTERED_MIGRATIONS.append(migration)


def _apply_core_extensions_001(conn: Any, is_postgres: bool) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS extension_clock_state (
            key TEXT PRIMARY KEY,
            offset_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
        if is_postgres
        else """
        CREATE TABLE IF NOT EXISTS extension_clock_state (
            key TEXT PRIMARY KEY,
            offset_seconds REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )

    if is_postgres:
        for col_name, _, pg_type in OPTIONAL_GRIEVANCE_COLUMNS:
            conn.execute(f"ALTER TABLE grievances ADD COLUMN IF NOT EXISTS {col_name} {pg_type}")
    else:
        existing_cols = {
            str(r["name"] if hasattr(r, "keys") else r[1])
            for r in conn.execute("PRAGMA table_info(grievances)").fetchall()
        }
        for col_name, sq_type, _ in OPTIONAL_GRIEVANCE_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE grievances ADD COLUMN {col_name} {sq_type}")


register_migration(
    ExtensionMigration(
        migration_id="core_extensions_001_clock_and_grievance_cols",
        module="core_extensions",
        apply=_apply_core_extensions_001,
    )
)


def _ensure_migrations_table(conn: Any) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            migration_id TEXT PRIMARY KEY,
            module TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )


def run_extension_migrations(
    conn: Any,
    *,
    is_postgres: bool,
    extra_migrations: list[ExtensionMigration] | None = None,
    commit: bool = True,
) -> list[str]:
    """Run all registered extension migrations in fixed module order (idempotent)."""
    _ensure_migrations_table(conn)
    applied_rows = conn.execute("SELECT migration_id FROM schema_migrations").fetchall()
    applied = {str(r[0]) for r in applied_rows}

    all_migrations = list(_REGISTERED_MIGRATIONS)
    if extra_migrations:
        all_migrations.extend(extra_migrations)

    module_rank = {name: idx for idx, name in enumerate(MODULE_ORDER)}
    ordered = sorted(all_migrations, key=lambda m: (module_rank[m.module], m.migration_id))

    newly_applied: list[str] = []
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for mig in ordered:
        if mig.migration_id in applied:
            continue
        try:
            mig.apply(conn, is_postgres)
            conn.execute(
                "INSERT INTO schema_migrations (migration_id, module, applied_at) VALUES (?, ?, ?)",
                (mig.migration_id, mig.module, now_iso),
            )
            if commit:
                conn.commit()
            newly_applied.append(mig.migration_id)
        except Exception:
            conn.rollback()
            raise
    return newly_applied
