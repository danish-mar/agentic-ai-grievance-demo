from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from demo_zero.db import _PostgresConnAdapter


def _make_adapter(conn: Any) -> _PostgresConnAdapter:
    adapter = _PostgresConnAdapter.__new__(_PostgresConnAdapter)
    adapter.database_url = "postgresql://unused"
    adapter._injected_conn = False
    adapter._tx_dirty = False
    adapter._conn = conn
    return adapter


def test_f01_does_not_silently_continue_lost_write_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    OperationalError = type("OperationalError", (Exception,), {})
    executed_on_new: list[str] = []

    class _WriteConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def cursor(self) -> Any:
            return SimpleNamespace(execute=lambda _s, _p=(): None, rowcount=1, description=[])

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    class _FreshConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def cursor(self) -> Any:
            class _C:
                rowcount = 1
                description = [SimpleNamespace(name="ok")]

                def execute(self, sql: str, _p: Any = ()) -> None:
                    executed_on_new.append(sql)

                def fetchone(self) -> tuple[int]:
                    return (1,)

            return _C()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    first = _WriteConn()
    adapter = _make_adapter(first)
    monkeypatch.setattr(adapter, "_connect", lambda: _FreshConn())

    # Statement 1 mutates state inside a transaction.
    adapter.execute("INSERT INTO grievances (grievance_id) VALUES (?)", ("G1",))
    # Simulate server dropping connection mid-transaction.
    first.broken = True

    # Statement 2 MUST fail loudly instead of continuing on a brand-new connection.
    with pytest.raises(ConnectionError, match="mid-transaction"):
        adapter.execute("INSERT INTO work_orders (work_order_id) VALUES (?)", ("W1",))
    assert executed_on_new == []

    # Subsequent fresh request recovers cleanly on the new connection.
    row = adapter.execute("SELECT 1 AS ok").fetchone()
    assert row is not None and row["ok"] == 1
    assert executed_on_new == ["SELECT 1 AS ok"]


def test_f01_commit_on_dead_connection_raises_never_silently_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    class _DeadConn:
        closed = False
        broken = True
        info = SimpleNamespace(transaction_status=0)

        def close(self) -> None:
            self.closed = True

    reconnected = 0

    class _FreshConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def close(self) -> None:
            self.closed = True

    adapter = _make_adapter(_DeadConn())

    def _connect() -> Any:
        nonlocal reconnected
        reconnected += 1
        return _FreshConn()

    monkeypatch.setattr(adapter, "_connect", _connect)

    with pytest.raises(ConnectionError, match="commit could be confirmed"):
        adapter.commit()
    assert reconnected == 1


def test_f01_ambiguous_commit_failure_is_not_swallowed_or_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    OperationalError = type("OperationalError", (Exception,), {})
    commit_attempts = 0

    class _AmbiguousConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=2)

        def commit(self) -> None:
            nonlocal commit_attempts
            commit_attempts += 1
            self.broken = True
            raise OperationalError("connection lost during commit")

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    class _FreshConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def cursor(self) -> Any:
            return SimpleNamespace(execute=lambda _s, _p=(): None, rowcount=1, description=[SimpleNamespace(name="ok")], fetchone=lambda: (7,))

        def close(self) -> None:
            self.closed = True

    adapter = _make_adapter(_AmbiguousConn())
    adapter._tx_dirty = True
    monkeypatch.setattr(adapter, "_connect", lambda: _FreshConn())

    with pytest.raises(OperationalError, match="during commit"):
        adapter.commit()
    assert commit_attempts == 1
    assert adapter._tx_dirty is False

    # Next request uses the recovered fresh connection cleanly.
    row = adapter.execute("SELECT 7 AS ok").fetchone()
    assert row is not None and row["ok"] == 7


def test_f01_never_retries_failed_write_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    OperationalError = type("OperationalError", (Exception,), {})
    write_attempts = 0

    class _DropOnWriteConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def cursor(self) -> Any:
            class _C:
                def execute(self, _sql: str, _p: Any = ()) -> None:
                    nonlocal write_attempts
                    write_attempts += 1
                    raise OperationalError("lost connection during insert")

            return _C()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    class _FreshConn:
        closed = False
        broken = False
        info = SimpleNamespace(transaction_status=0)

        def close(self) -> None:
            self.closed = True

    adapter = _make_adapter(_DropOnWriteConn())
    monkeypatch.setattr(adapter, "_connect", lambda: _FreshConn())

    with pytest.raises(OperationalError, match="during insert"):
        adapter.execute("INSERT INTO grievances (grievance_id) VALUES (?)", ("G1",))
    # Must NOT auto-replay write statement (avoids duplicate writes on ambiguous failures).
    assert write_attempts == 1
