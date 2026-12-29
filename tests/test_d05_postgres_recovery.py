from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from demo_zero.db import _PostgresConnAdapter


def test_d05_adapter_rolls_back_after_failed_statement() -> None:
    rollbacks = 0
    calls = 0

    class _FakeCursor:
        rowcount = 1
        description = [SimpleNamespace(name="ok")]

        def execute(self, sql: str, _params: Any = ()) -> None:
            nonlocal calls
            calls += 1
            if "no_such_table" in sql:
                raise ValueError("relation no_such_table does not exist")

        def fetchone(self) -> tuple[int]:
            return (1,)

    class _FakeConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def rollback(self) -> None:
            nonlocal rollbacks
            rollbacks += 1
            self.info.transaction_status = 0

        def close(self) -> None:
            self.closed = True

    adapter = _PostgresConnAdapter("postgresql://unused", conn=_FakeConn())
    with pytest.raises(ValueError, match="no_such_table"):
        adapter.execute("SELECT * FROM no_such_table")
    assert rollbacks == 1

    # Next statement executes cleanly without poisoned transaction state.
    row = adapter.execute("SELECT 1 AS ok").fetchone()
    assert row is not None and row["ok"] == 1
    assert calls == 2


def test_d05_adapter_reconnects_after_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    class _OperationalError(Exception):
        pass

    OperationalError = type("OperationalError", (Exception,), {})
    connect_calls = 0

    class _GoodCursor:
        rowcount = 1
        description = [SimpleNamespace(name="ok")]

        def execute(self, _sql: str, _params: Any = ()) -> None:
            return None

        def fetchone(self) -> tuple[int]:
            return (42,)

    class _DeadCursor:
        def execute(self, _sql: str, _params: Any = ()) -> None:
            raise OperationalError("server closed the connection unexpectedly")

    class _FakePgConn:
        def __init__(self, dead: bool) -> None:
            self.dead = dead
            self.closed = False
            self.broken = dead
            self.info = SimpleNamespace(transaction_status=0)

        def cursor(self) -> Any:
            return _DeadCursor() if self.dead else _GoodCursor()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    adapter = _PostgresConnAdapter.__new__(_PostgresConnAdapter)
    adapter.database_url = "postgresql://unused"
    adapter._injected_conn = False
    adapter._conn = _FakePgConn(dead=True)

    def _fake_connect() -> Any:
        nonlocal connect_calls
        connect_calls += 1
        return _FakePgConn(dead=False)

    monkeypatch.setattr(adapter, "_connect", _fake_connect)

    row = adapter.execute("SELECT 42 AS ok").fetchone()
    assert row is not None and row["ok"] == 42
    assert connect_calls >= 1
