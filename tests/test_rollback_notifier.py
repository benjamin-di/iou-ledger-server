"""A downgraded publisher must leave reservations to the version that owns them."""

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
from test_notifier import _FakeBriefsServer, _make_settings, _make_store, _sub

from iou_ledger.notifier import SplitNotifier


@pytest.mark.parametrize("body", [b"queued", None], ids=["retry", "blocked"])
def test_rollback_pauses_delivery_until_queue_is_empty(tmp_path: Path, body: bytes | None) -> None:
    store = _make_store(tmp_path)
    store.set_notification_watermark("bob", "demo-group", 0)
    store.add_entry(
        "demo-group",
        "alice",
        date="2026-01-01",
        currency="EUR",
        amount_minor=100,
        kind="expense",
        paid_by="alice",
        shares={"bob": 100},
    )
    with sqlite3.connect(store.db_path) as db:
        db.execute("CREATE TABLE pending_notifications(request_body BLOB)")
        db.execute("INSERT INTO pending_notifications VALUES (?)", (body,))

    server = _FakeBriefsServer([_sub("bob", "sub-bob")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0), store, transport=httpx.MockTransport(server.handler)
    )
    assert not asyncio.run(notifier.publish_sample())
    assert asyncio.run(notifier.run_once())["published"] == 0
    assert not server.auth_headers
    assert store.get_notification_watermark("bob", "demo-group") == 0
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT * FROM pending_notifications").fetchall() == [(body,)]
        db.execute("DELETE FROM pending_notifications")

    assert asyncio.run(notifier.run_once())["published"] == 1
    assert store.get_notification_watermark("bob", "demo-group") == 1
