"""A catch-up poll must read one ledger snapshot with bounded SQL parameters."""

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
from test_notifier import _FakeBriefsServer, _make_settings, _make_store, _sub

from iou_ledger.notifier import SplitNotifier


@pytest.mark.parametrize("concurrent", [False, True])
def test_catch_up_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrent: bool
) -> None:
    store = _make_store(tmp_path)
    server = _FakeBriefsServer([_sub("bob", "sub-bob")])
    svc = SplitNotifier(
        _make_settings(tmp_path, debounce=0), store, transport=httpx.MockTransport(server.handler)
    )
    assert asyncio.run(svc.run_once())["seeded"] == 1
    for i in range(6):
        store.add_member("demo-group", f"member{i}", role="member", display_name=f"Guest {i}")
        store.add_entry(
            "demo-group",
            f"member{i}",
            date="2026-01-01",
            currency="EUR",
            amount_minor=100,
            kind="expense",
            paid_by=f"member{i}",
            shares={"bob": 100},
            description=f"Expense {i}",
        )
    connect = store._connect
    inserted = False

    def trace(sql: str) -> None:
        nonlocal inserted
        if concurrent and not inserted and "FROM entry_shares" in sql:
            with connect() as writer:
                writer.execute("UPDATE entries SET amount_minor=200")
                writer.execute("UPDATE entry_shares SET share_minor=200")
            inserted = True

    def limited(*, isolation_level="DEFERRED"):
        conn = connect(isolation_level=isolation_level)
        if isolation_level is not None:
            if not concurrent:
                conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)
            conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(store, "_connect", limited)
    assert asyncio.run(svc.run_once())["published"] == 1
    assert inserted == concurrent
    (message,) = server.published
    assert message["n_new"] == 6
    assert "You owe EUR 6.00" in message["rendered_md"]
    assert all(f"Guest {i}" in message["rendered_md"] for i in range(6))
    assert store.get_notification_watermark("bob", "demo-group") == 6
