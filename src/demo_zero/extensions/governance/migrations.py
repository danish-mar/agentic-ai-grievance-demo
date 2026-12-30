from __future__ import annotations

from typing import Any

from ..migrations import ExtensionMigration, register_migration


def _apply_governance_001(conn: Any, is_postgres: bool) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS policy_versions (
            version_id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            source_label TEXT,
            activated_at TEXT NOT NULL,
            summary_json TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS policy_local_rules (
            version_id TEXT NOT NULL,
            category_id TEXT NOT NULL,
            taluka TEXT NOT NULL,
            department_id TEXT NOT NULL,
            sla_days INTEGER NOT NULL,
            require_review INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (version_id, category_id, taluka)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS policy_field_definitions (
            version_id TEXT NOT NULL,
            field_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            field_type TEXT NOT NULL,
            constraint_expr TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (version_id, field_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS policy_category_meta (
            version_id TEXT NOT NULL,
            category_id TEXT NOT NULL,
            required_fields TEXT NOT NULL DEFAULT '',
            evidence_mode TEXT NOT NULL DEFAULT 'officer_note',
            escalation_hours TEXT NOT NULL DEFAULT '24|12',
            PRIMARY KEY (version_id, category_id)
        )
        """
    )


def register_governance_migrations() -> None:
    register_migration(
        ExtensionMigration(
            migration_id="governance_001_policy_tables",
            module="governance",
            apply=_apply_governance_001,
        )
    )
