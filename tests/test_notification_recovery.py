"""Exercise restart, authorization and competing polls at the HTTP boundary."""

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from test_notifier import _TOKEN, _FakeBriefsServer, _make_settings, _make_store, _sub

from iou_ledger.notifier import SplitNotifier
from iou_ledger.store import LedgerStore

# This link occurs in the request but never in the source entries or audit log.
_LINK = "https://split.example.test/groups/demo-group"


def _expense(store: LedgerStore, number: int) -> None:
    store.add_entry(
        "demo-group",
        "bob",
        date=f"2026-01-{number:02d}",
        currency="EUR",
        amount_minor=100 * number,
        kind="expense",
        paid_by="bob",
        shares={"alice": 100 * number},
        description=f"Expense {number}",
    )


class _Briefs(_FakeBriefsServer):
    def __init__(self, person: str = "alice") -> None:
        super().__init__([_sub(person, f"sub-{person}")])
        self.attempts: list[bytes] = []
        self.runs: dict[tuple[str, str, str], str] = {}

    def accept(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        key = request.url.path, payload["person_sub"], payload["item_key"]
        created = key not in self.runs
        if created:
            self.runs[key] = f"run-{len(self.runs) + 1}"
            self.published.append(payload)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "run_id": self.runs[key],
                "created": created,
                "delivery_queued": created,
            },
        )

    async def poll(
        self,
        store: LedgerStore,
        publish: httpx.Response
        | Callable[[httpx.Request], Awaitable[httpx.Response]]
        | None = None,
        *,
        slug: str = "split-updates",
    ) -> dict[str, int]:
        async def handle(request: httpx.Request) -> httpx.Response:
            if request.method != "POST":
                return self.handler(request)
            self.attempts.append(request.content)
            if isinstance(publish, httpx.Response):
                return publish
            return await publish(request) if publish else self.accept(request)

        # Reopen both the notifier and SQLite store on each poll.
        settings = replace(_make_settings(store.db_path.parent, debounce=0), briefs_slug=slug)
        notifier = SplitNotifier(
            settings,
            LedgerStore(store.db_path, store.export_dir),
            transport=httpx.MockTransport(handle),
        )
        return await notifier.run_once()


@pytest.fixture
def ledger(tmp_path: Path) -> LedgerStore:
    store = _make_store(tmp_path)
    store.set_notification_watermark("alice", "demo-group", 0)
    _expense(store, 1)
    return store


async def test_lost_reply_replays_only_the_accepted_range(ledger: LedgerStore) -> None:
    briefs = _Briefs()
    for number in range(2, 6):
        _expense(ledger, number)

    async def lose_reply(request: httpx.Request) -> httpx.Response:
        briefs.accept(request)
        raise httpx.ReadTimeout("reply lost", request=request)

    assert (await briefs.poll(ledger, lose_reply))["errors"] == 1
    assert ledger.get_notification_watermark("alice", "demo-group") == 0
    (first,) = briefs.attempts
    assert json.loads(first)["item_key"] == "split:demo-group:1-5"
    assert json.loads(first)["n_new"] == 5

    _expense(ledger, 6)
    retry = await briefs.poll(ledger)
    assert briefs.attempts == [first, first]
    assert len(briefs.runs) == 1
    assert retry["errors"] == retry["pending"] == 0
    assert ledger.get_notification_watermark("alice", "demo-group") == 5

    assert (await briefs.poll(ledger))["published"] == 1
    assert len(briefs.runs) == 2
    last = briefs.published[-1]
    assert last["item_key"] == "split:demo-group:6-6"
    assert last["n_new"] == 1
    assert "Expense 6" in last["rendered_md"]
    assert ledger.get_notification_watermark("alice", "demo-group") == 6


async def test_receiver_suppression_is_final_without_counting_a_delivery(
    ledger: LedgerStore,
) -> None:
    briefs = _Briefs()
    receipt = httpx.Response(
        200,
        json={
            "ok": True,
            "run_id": "run-1",
            "delivery_queued": False,
            "delivery_state": "suppressed",
        },
    )
    stats = await briefs.poll(ledger, receipt)
    assert stats["suppressed"] == 1
    assert stats["published"] == stats["errors"] == stats["pending"] == 0
    assert ledger.get_notification_watermark("alice", "demo-group") == 1
    await briefs.poll(ledger)
    assert len(briefs.attempts) == 1


@pytest.mark.parametrize("accepted", [False, True])
async def test_interruption_at_publish_boundary(ledger: LedgerStore, accepted: bool) -> None:
    briefs = _Briefs()

    async def interrupt(request: httpx.Request) -> httpx.Response:
        if accepted:
            briefs.accept(request)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await briefs.poll(ledger, interrupt)
    (first,) = briefs.attempts
    assert ledger.get_notification_watermark("alice", "demo-group") == 0
    _expense(ledger, 2)
    await briefs.poll(ledger)
    assert briefs.attempts == [first, first]
    assert len(briefs.runs) == 1
    assert ledger.get_notification_watermark("alice", "demo-group") == 1


@pytest.mark.parametrize("status", [429, 503])
async def test_retry_waits_for_pause_to_end(ledger: LedgerStore, status: int) -> None:
    briefs = _Briefs()
    assert (await briefs.poll(ledger, httpx.Response(status)))["errors"] == 1
    (first,) = briefs.attempts
    _expense(ledger, 2)
    briefs.subscribers[0].update(eligible=False, reason="paused")
    paused = await briefs.poll(ledger)
    assert briefs.attempts == [first]
    assert ledger.get_notification_watermark("alice", "demo-group") == 0
    assert paused["blocked"] == 0
    assert paused["pending_bytes"] == len(first)

    briefs.subscribers[0].update(eligible=True, reason="ok")
    assert (await briefs.poll(ledger))["published"] == 1
    assert briefs.attempts == [first, first]
    assert ledger.get_notification_watermark("alice", "demo-group") == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(413),
        httpx.Response(200, json={"ok": True, "detail": "private-reply"}),
        httpx.Response(200, json={"ok": True, "run_id": " "}),
        httpx.Response(200, json={"ok": False, "run_id": "run-1"}),
        httpx.Response(200, content=b"private-reply"),
    ],
    ids=["413", "missing-run", "blank-run", "not-ok", "non-json"],
)
async def test_permanent_failure_is_held_for_reconciliation(
    ledger: LedgerStore, reply: httpx.Response, caplog: pytest.LogCaptureFixture
) -> None:
    briefs = _Briefs()
    failed = await briefs.poll(ledger, reply)
    assert failed["errors"] == 1
    assert "private-reply" not in caplog.text
    (first,) = briefs.attempts
    _expense(ledger, 2)
    held = await briefs.poll(ledger)
    assert briefs.attempts == [first]
    assert held["pending"] == held["blocked"] == 1
    assert held["pending_bytes"] == len(first)
    assert ledger.get_notification_watermark("alice", "demo-group") == 0


def _stored(store: LedgerStore, marker: str) -> bool:
    with closing(sqlite3.connect(store.db_path)) as db:
        # SQLite dumps text literally and BLOBs as hexadecimal.
        return any(
            marker in line or marker.encode().hex() in line.lower() for line in db.iterdump()
        )


@pytest.mark.parametrize("change", ["missing", "subject", "removed", "reassigned", "destination"])
async def test_revocation_purges_body_and_blocks_even_after_restoring_access(
    ledger: LedgerStore, change: str
) -> None:
    ledger.add_delegate("demo-group", "carol", "alice")
    ledger.set_notification_watermark("carol", "demo-group", 0)
    briefs = _Briefs("carol")
    assert (await briefs.poll(ledger, httpx.Response(503)))["errors"] == 1
    (first,) = briefs.attempts
    assert _LINK.encode() in first and _stored(ledger, _LINK)
    assert not _stored(ledger, _TOKEN)

    slug = "split-updates"
    if change == "missing":
        briefs.subscribers.clear()
    elif change == "subject":
        briefs.subscribers[0]["person_sub"] = "sub-replacement"
    elif change == "removed":
        assert ledger.remove_delegate("demo-group", "carol")
    elif change == "reassigned":
        ledger.add_delegate("demo-group", "carol", "bob")
    else:
        slug = "other-brief"

    revoked = await briefs.poll(ledger, slug=slug)
    assert briefs.attempts == [first]
    assert revoked["blocked"] == 1
    assert revoked["pending_bytes"] == 0
    assert not _stored(ledger, _LINK)
    assert ledger.get_notification_watermark("carol", "demo-group") == 0

    briefs.subscribers = [_sub("carol", "sub-carol")]
    if change in ("removed", "reassigned"):
        ledger.add_delegate("demo-group", "carol", "alice")
    _expense(ledger, 2)
    assert (await briefs.poll(ledger))["blocked"] == 1
    assert briefs.attempts == [first]
    assert ledger.get_notification_watermark("carol", "demo-group") == 0


async def test_stale_ack_cannot_discard_a_newer_reservation(ledger: LedgerStore) -> None:
    briefs = _Briefs()
    accepted, release = asyncio.Event(), asyncio.Event()

    async def delay_reply(request: httpx.Request) -> httpx.Response:
        receipt = briefs.accept(request)
        accepted.set()
        await release.wait()
        return receipt

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        slow = tasks.create_task(briefs.poll(ledger, delay_reply))
        await accepted.wait()
        _expense(ledger, 2)
        await briefs.poll(ledger)
        first, duplicate = briefs.attempts
        assert duplicate == first
        assert len(briefs.runs) == 1
        assert ledger.get_notification_watermark("alice", "demo-group") == 1
        assert (await briefs.poll(ledger, httpx.Response(503)))["errors"] == 1
        newer = briefs.attempts[-1]
        assert json.loads(newer)["item_key"] == "split:demo-group:2-2"
        release.set()

    assert slow.result()["published"] == 0
    assert ledger.get_notification_watermark("alice", "demo-group") == 1
    _expense(ledger, 3)
    await briefs.poll(ledger)
    assert briefs.attempts == [first, first, newer, newer]
    assert ledger.get_notification_watermark("alice", "demo-group") == 2


async def test_invalid_roster_does_not_revoke_a_pending_request(ledger: LedgerStore) -> None:
    briefs = _Briefs()
    await briefs.poll(ledger, httpx.Response(503))
    (first,) = briefs.attempts
    briefs.subscribers = [{"person_id": "alice"}]
    with pytest.raises(ValueError):
        await briefs.poll(ledger)
    briefs.subscribers = [_sub("alice", "sub-alice")]
    assert (await briefs.poll(ledger))["published"] == 1
    assert briefs.attempts == [first, first]


async def test_access_changes_during_preparation(ledger: LedgerStore) -> None:
    # A second group is ready when the roster changes during the first delivery.
    ledger.create_group_with_members("later", "Later", ["alice", "bob"])
    ledger.set_notification_watermark("alice", "later", 0)
    ledger.add_entry(
        "later",
        "bob",
        date="2026-01-02",
        currency="EUR",
        kind="expense",
        paid_by="bob",
        amount_minor=100,
        shares={"alice": 100},
    )
    briefs = _Briefs()
    reads = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        if request.method == "GET":
            reads += 1
            if reads == 2:
                briefs.subscribers.clear()
        return briefs.handler(request)

    notifier = SplitNotifier(
        _make_settings(ledger.db_path.parent, debounce=0),
        ledger,
        transport=httpx.MockTransport(handle),
    )
    stats = await notifier.run_once()
    assert not briefs.published
    assert stats["blocked"] == 1 and stats["pending_bytes"] == 0
    assert ledger.get_notification_watermark("alice", "demo-group") == 0

    # On re-subscription only the already reserved group should be blocked.
    briefs.subscribers = [_sub("alice", "sub-alice")]
    assert (await notifier.run_once())["published"] == 1
    assert briefs.published[0]["item_key"].startswith("split:later:")


async def test_pending_digest_is_excluded_from_both_exports(ledger: LedgerStore) -> None:
    when = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def snapshots() -> dict[Path, bytes]:
        group = ledger.export_group("demo-group", exported_at=when)
        people = ledger.export_people(exported_at=when)
        assert group and people
        return {path: path.read_bytes() for path in [*group, *people]}

    original = snapshots()
    stats = await _Briefs().poll(ledger, httpx.Response(503))
    assert stats["pending_bytes"] > 0 and _stored(ledger, _LINK)
    assert snapshots() == original
