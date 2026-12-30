from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

_CLOCK_STATE_KEY = "demo_clock_offset"


class DBClock:
    """Shared UTC clock with an optional DB-persisted demo offset.

    Calling ``now()`` never commits, rolls back, or acquires the app lock,
    so it is safe inside transactional hooks and on both SQLite and PostgreSQL.
    """

    def __init__(self, conn: Any | None = None) -> None:
        self._conn = conn

    def bind(self, conn: Any) -> None:
        self._conn = conn

    def get_offset_seconds(self) -> float:
        if self._conn is None:
            return 0.0
        row = self._conn.execute(
            "SELECT offset_seconds FROM extension_clock_state WHERE key = ?",
            (_CLOCK_STATE_KEY,),
        ).fetchone()
        if not row:
            return 0.0
        return float(row[0])

    def now(self) -> datetime:
        base = datetime.now(timezone.utc)
        offset = self.get_offset_seconds()
        if offset == 0.0:
            return base
        return base + timedelta(seconds=offset)

    def advance(
        self,
        seconds: float = 0.0,
        *,
        hours: float = 0.0,
        days: float = 0.0,
        commit: bool = True,
    ) -> datetime:
        """Advance the persisted simulated clock offset and return the new UTC time."""
        if self._conn is None:
            raise RuntimeError("DBClock is not bound to a database connection.")
        delta_s = float(seconds) + float(hours) * 3600.0 + float(days) * 86400.0
        new_offset = self.get_offset_seconds() + delta_s
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._conn.execute(
            "INSERT INTO extension_clock_state (key, offset_seconds, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET offset_seconds = EXCLUDED.offset_seconds, updated_at = EXCLUDED.updated_at",
            (_CLOCK_STATE_KEY, new_offset, updated_at),
        )
        if commit:
            self._conn.commit()
        return self.now()

    def reset(self, *, commit: bool = True) -> datetime:
        """Reset the persisted simulated clock offset back to zero."""
        if self._conn is None:
            raise RuntimeError("DBClock is not bound to a database connection.")
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._conn.execute(
            "INSERT INTO extension_clock_state (key, offset_seconds, updated_at) VALUES (?, 0.0, ?) "
            "ON CONFLICT (key) DO UPDATE SET offset_seconds = 0.0, updated_at = EXCLUDED.updated_at",
            (_CLOCK_STATE_KEY, updated_at),
        )
        if commit:
            self._conn.commit()
        return self.now()
