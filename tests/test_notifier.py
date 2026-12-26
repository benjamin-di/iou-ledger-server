"""Behavioral tests for the optional coalescing Split external brief notifier."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from iou_ledger.notifier import SplitNotifier
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore

_TOKEN = "t" * 40


class _FakeBriefsServer:
    def __init__(
        self,
        subscribers: list[dict[str, Any]],
        *,
        fail_for_subs: set[str] | None = None,
    ) -> None:
        self.subscribers = subscribers
        self.fail_for_subs: set[str] = set(fail_for_subs or set())
        self.published: list[dict[str, Any]] = []
        self.auth_headers: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.auth_headers.append(request.headers.get("authorization", ""))
        if request.method == "GET" and request.url.path.endswith("/subscribers"):
            return httpx.Response(
                200,
                json={"slug": "split-updates", "subscribers": self.subscribers},
            )
        if request.method == "POST" and request.url.path.endswith("/publish"):
            body = json.loads(request.content.decode("utf-8"))
            self.published.append(body)
            if body.get("person_sub") in self.fail_for_subs:
                return httpx.Response(500, json={"error": "upstream unavailable"})
            return httpx.Response(
                200,
                json={"ok": True, "run_id": f"run-{len(self.published)}", "created": True},
            )
        return httpx.Response(404, json={"error": "not found"})


def _make_store(tmp_path: Path) -> LedgerStore:
    store = LedgerStore(tmp_path / "iou.db", tmp_path / "exports")
    store.create_group("demo-group", "Demo Group", export_owner_person_id="alice")
    store.add_member("demo-group", "alice", role="owner", display_name="Alice")
    store.add_member("demo-group", "bob", role="member", display_name="Bob")
    return store


def _make_settings(
    tmp_path: Path,
    *,
    debounce: int = 900,
    max_wait: int = 3600,
) -> Settings:
    return Settings(
        data_dir=tmp_path,
        public_url="https://split.example.test",
        briefs_url="http://briefs.internal:8080",
        briefs_token=_TOKEN,
        briefs_slug="split-updates",
        notify_debounce_seconds=debounce,
        notify_max_wait_seconds=max_wait,
    )


def _sub(
    person_id: str = "alice",
    person_sub: str = "sub-alice",
    *,
    tz: str = "UTC",
    weekdays_only: bool = False,
    pause_until: str = "",
    global_pause_until: str = "",
) -> dict[str, Any]:
    return {
        "person_sub": person_sub,
        "person_id": person_id,
        "email": f"{person_id}@example.test",
        "timezone": tz,
        "slot_mode": "all",
        "weekdays_only": weekdays_only,
        "pause_until": pause_until,
        "global_pause_until": global_pause_until,
        "skip_quiet": True,
    }


def test_first_time_subscriber_seeds_watermark_without_backfill(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-20",
        currency="EUR",
        amount_minor=10000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 5000, "bob": 5000},
        description="Old dinner",
    )

    server = _FakeBriefsServer([_sub("alice", "sub-alice")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0),
        store,
        transport=httpx.MockTransport(server.handler),
    )

    stats = asyncio.run(notifier.run_once())
    assert stats["seeded"] == 1
    assert stats["published"] == 0
    assert stats["errors"] == 0
    assert server.published == []
    assert store.get_notification_watermark("alice", "demo-group") == 1


def test_self_writes_suppressed_and_other_writes_coalesce_and_max_wait(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    now = [datetime.now(timezone.utc)]
    server = _FakeBriefsServer([_sub("alice", "sub-alice")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=900, max_wait=3600),
        store,
        transport=httpx.MockTransport(server.handler),
        now_fn=lambda: now[0],
    )

    asyncio.run(notifier.run_once())  # seed

    # Alice adds her own expense -> suppressed, advances watermark silently
    store.add_entry(
        group_id="demo-group",
        actor_person_id="alice",
        date="2026-11-28",
        currency="EUR",
        amount_minor=4000,
        kind="expense",
        paid_by="alice",
        shares={"alice": 2000, "bob": 2000},
        description="Alice own coffee",
    )
    stats = asyncio.run(notifier.run_once())
    assert stats["published"] == 0
    assert store.get_notification_watermark("alice", "demo-group") == 1

    # Bob adds two expenses -> deferred during 15-min debounce window
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=10000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 5000, "bob": 5000},
        description="Water bill",
    )
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=6000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 3000, "bob": 3000},
        description="Internet bill",
    )
    stats_wait = asyncio.run(notifier.run_once())
    assert stats_wait["deferred"] == 1
    assert stats_wait["published"] == 0
    assert server.published == []

    # Advance clock past debounce window -> single coalesced brief published
    now[0] = now[0] + timedelta(minutes=16)
    stats_flush = asyncio.run(notifier.run_once())
    assert stats_flush["published"] == 1
    assert len(server.published) == 1
    msg = server.published[0]
    assert msg["person_sub"] == "sub-alice"
    assert msg["n_new"] == 2
    assert msg["item_key"] == "split:demo-group:2-3"
    assert "Water bill" in msg["body_html"]
    assert "Internet bill" in msg["body_html"]
    assert "EUR 60.00" in msg["body_html"]
    assert any(
        link["url"] == "https://split.example.test/groups/demo-group"
        for link in msg["footer"]["extra_links"]
    )
    assert store.get_notification_watermark("alice", "demo-group") == 3

    # Verify iou-export/1 remains strictly free of user text and notification metadata
    export_json = json.loads((tmp_path / "exports" / "demo-group" / "alice.json").read_text())
    assert export_json["schema"] == "iou-export/1"
    assert "Water bill" not in json.dumps(export_json)


def test_fx_canonical_leg_order_across_all_actions_and_churn_collapse(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    now = [datetime.now(timezone.utc)]
    server = _FakeBriefsServer([_sub("alice", "sub-alice")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=900, max_wait=3600),
        store,
        transport=httpx.MockTransport(server.handler),
        now_fn=lambda: now[0],
    )
    asyncio.run(notifier.run_once())  # seed at 0

    # Cross-actor same-batch create (bob) + delete (alice) collapses to 0 visible items
    typo = store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=5000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 2500, "bob": 2500},
        description="Typo entry",
    )
    store.soft_delete_entry("demo-group", typo.id, actor_person_id="alice", reason="typo")
    # Advance past debounce so it would flush if not collapsed
    now[0] = now[0] + timedelta(minutes=20)
    stats_churn = asyncio.run(notifier.run_once())
    assert stats_churn["published"] == 0
    assert server.published == []
    assert store.get_notification_watermark("alice", "demo-group") == 2

    # 2-leg FX conversion: create, flag, resolve_flag, delete, undo_delete must ALL group
    # into 1 logical item with canonical EUR 50.00 -> USD 55.00 order.
    leg1, _leg2 = store.convert_balance(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        from_currency="EUR",
        from_amount_minor=5000,
        to_currency="USD",
        to_amount_minor=5500,
        counterparty="alice",
        description="Convert EUR to USD",
    )
    assert asyncio.run(notifier.run_once())["published"] == 1
    assert server.published[-1]["n_new"] == 1
    assert "EUR 50.00 -&gt; USD 55.00" in server.published[-1]["body_html"]

    store.flag_entry("demo-group", leg1.id, actor_person_id="bob", reason="Check FX rate")
    assert asyncio.run(notifier.run_once())["published"] == 1
    assert server.published[-1]["n_new"] == 1
    assert "EUR 50.00 -&gt; USD 55.00" in server.published[-1]["body_html"]
    assert "FX flagged by Bob: Check FX rate" in server.published[-1]["body_html"]

    store.resolve_flag("demo-group", leg1.id, actor_person_id="bob", resolution="Verified rate")
    assert asyncio.run(notifier.run_once())["published"] == 1
    assert server.published[-1]["n_new"] == 1
    assert "FX flag resolved by Bob: Verified rate" in server.published[-1]["body_html"]

    store.soft_delete_entry("demo-group", leg1.id, actor_person_id="bob", reason="wrong rate")
    assert asyncio.run(notifier.run_once())["published"] == 1
    assert server.published[-1]["n_new"] == 1
    assert "EUR 50.00 -&gt; USD 55.00" in server.published[-1]["body_html"]
    assert "Deleted FX:" in server.published[-1]["body_html"]

    store.undo_delete_entry("demo-group", leg1.id, actor_person_id="bob")
    assert asyncio.run(notifier.run_once())["published"] == 1
    assert server.published[-1]["n_new"] == 1
    assert "EUR 50.00 -&gt; USD 55.00" in server.published[-1]["body_html"]
    assert "Restored FX:" in server.published[-1]["body_html"]


def test_fx_batch_keeps_pairs_separate_and_handles_a_partial_pair(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_member("demo-group", "carol", role="member", display_name="Carol")
    server = _FakeBriefsServer([_sub("bob", "sub-bob")])
    notifier = SplitNotifier(
        _make_settings(tmp_path), store, transport=httpx.MockTransport(server.handler)
    )
    for amount, recipient in [(1000, "bob"), (2000, "bob"), (3000, "carol"), (4000, "bob")]:
        store.convert_balance(
            "demo-group",
            "alice",
            date="2026-11-28",
            from_currency="USD",
            from_amount_minor=amount,
            to_currency="EUR",
            to_amount_minor=amount - 100,
            paid_by_from="alice",
            counterparty=recipient,
            description=f"Conversion {amount}",
        )

    # Only the second leg of the first pair is in this poll. It remains a settlement.
    store.set_notification_watermark("bob", "demo-group", 1)
    assert asyncio.run(notifier.run_once())["published"] == 1
    (message,) = server.published
    assert message["item_key"] == "split:demo-group:2-8"
    assert message["n_new"] == 3
    digest = message["rendered_md"]
    first, second, last = [line for line in digest.splitlines() if line.startswith("- **")]
    assert "Settlement paid by Bob (logged by Alice) (EUR 9.00" in first
    assert "Conversion 3000" not in digest
    assert "FX conversion by Alice (USD 20.00 -> EUR 19.00" in second
    assert "FX conversion by Alice (USD 40.00 -> EUR 39.00" in last
    assert store.get_notification_watermark("bob", "demo-group") == 8


def test_crlf_subject_sanitization_xss_and_delete_undo_delete_final_state(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    server = _FakeBriefsServer([_sub("alice", "sub-alice")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0),
        store,
        transport=httpx.MockTransport(server.handler),
    )
    asyncio.run(notifier.run_once())  # seed

    # Entry with CR/LF and HTML/XSS payload
    exp = store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=1234,
        kind="expense",
        paid_by="bob",
        shares={"alice": 617, "bob": 617},
        description='Line1\r\nLine2 <script>alert("xss")</script>',
    )
    assert asyncio.run(notifier.run_once())["published"] == 1
    msg = server.published[-1]
    assert "\r" not in msg["subject"]
    assert "\n" not in msg["subject"]
    assert "<script>" not in msg["body_html"]
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in msg["body_html"]

    # delete -> undo_delete -> delete in one batch emits only final Deleted state
    store.soft_delete_entry("demo-group", exp.id, actor_person_id="bob", reason="not ours")
    store.undo_delete_entry("demo-group", exp.id, actor_person_id="bob")
    store.soft_delete_entry("demo-group", exp.id, actor_person_id="bob", reason="not ours")
    assert asyncio.run(notifier.run_once())["published"] == 1
    del_msg = server.published[-1]
    assert del_msg["n_new"] == 1
    assert "Deleted:" in del_msg["body_html"]
    assert "Restored:" not in del_msg["body_html"]


def test_delegate_receives_party_balance_and_non_members_isolated(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_delegate("demo-group", "carol", "alice", display_name="Carol")
    # Create a separate private group that carol does NOT belong to
    store.create_group("other-group", "Other Group")
    store.add_member("other-group", "bob", role="owner", display_name="Bob")

    server = _FakeBriefsServer([_sub("carol", "sub-carol")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0),
        store,
        transport=httpx.MockTransport(server.handler),
    )
    asyncio.run(notifier.run_once())  # seed

    # Activity in other-group must never leak to carol
    store.add_entry(
        group_id="other-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=9999,
        kind="expense",
        paid_by="bob",
        shares={"bob": 9999},
        description="Secret other group expense",
    )

    # Carol logs on Alice's behalf -> Carol's own write is suppressed
    store.add_entry(
        group_id="demo-group",
        actor_person_id="carol",
        date="2026-11-28",
        currency="EUR",
        amount_minor=2000,
        kind="expense",
        paid_by="alice",
        shares={"alice": 1000, "bob": 1000},
        description="Carol logged",
    )
    assert asyncio.run(notifier.run_once())["published"] == 0

    # Bob adds an expense -> Carol receives Alice's delta (-EUR 50.00) and delegate note
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=10000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 5000, "bob": 5000},
        description="Shared utility",
    )
    assert asyncio.run(notifier.run_once())["published"] == 1
    msg = server.published[0]
    assert "-EUR 50.00" in msg["body_html"]
    assert "You owe EUR 40.00" in msg["body_html"]
    assert "delegate view" in msg["body_html"]
    assert "Secret other group expense" not in msg["body_html"]


def _future_saturday(hour: int = 10) -> datetime:
    base = datetime.now(timezone.utc) + timedelta(days=7)
    days_until_sat = (5 - base.weekday()) % 7
    return (base + timedelta(days=days_until_sat)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


def test_initial_pause_seeds_watermark_and_isolates_subscriber_errors(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_member("demo-group", "carol", role="member", display_name="Carol")
    saturday = _future_saturday(10)
    monday = saturday + timedelta(days=2)
    now = [saturday]

    # Alice subscribes on Saturday with weekdays_only=True -> watermark MUST still seed at 0
    server = _FakeBriefsServer(
        [
            _sub("alice", "sub-alice", weekdays_only=True),
            _sub("carol", "sub-carol"),
        ]
    )
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0),
        store,
        transport=httpx.MockTransport(server.handler),
        now_fn=lambda: now[0],
    )
    seed_stats = asyncio.run(notifier.run_once())
    assert seed_stats["seeded"] == 2
    assert store.get_notification_watermark("alice", "demo-group") == 0

    # Bob adds an expense on Saturday
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=3000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 1000, "bob": 1000, "carol": 1000},
        description="Weekend groceries",
    )

    # On Saturday: alice is skipped (weekend), carol gets published
    sat_stats = asyncio.run(notifier.run_once())
    assert sat_stats["published"] == 1
    assert server.published[-1]["person_sub"] == "sub-carol"
    assert store.get_notification_watermark("alice", "demo-group") == 0

    # On Monday: alice fails (500) -> isolated error; carol still receives a second expense!
    now[0] = monday
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-30",
        currency="EUR",
        amount_minor=1500,
        kind="expense",
        paid_by="bob",
        shares={"alice": 500, "bob": 500, "carol": 500},
        description="Monday bread",
    )
    server.fail_for_subs = {"sub-alice"}
    err_stats = asyncio.run(notifier.run_once())
    assert err_stats["errors"] == 1
    assert err_stats["published"] == 1  # carol was NOT starved by alice's failure!
    assert store.get_notification_watermark("alice", "demo-group") == 0
    assert store.get_notification_watermark("carol", "demo-group") == 2

    failed_alice_attempts = [p for p in server.published if p["person_sub"] == "sub-alice"]
    assert len(failed_alice_attempts) == 1
    failed_key = failed_alice_attempts[0]["item_key"]

    # Upstream recovers -> alice receives both Weekend groceries + Monday bread with same item_key
    server.fail_for_subs = set()
    rec_stats = asyncio.run(notifier.run_once())
    assert rec_stats["errors"] == 0
    assert rec_stats["published"] == 1
    recovered_alice = [p for p in server.published if p["person_sub"] == "sub-alice"][-1]
    assert recovered_alice["item_key"] == failed_key
    assert "Weekend groceries" in recovered_alice["body_html"]
    assert "Monday bread" in recovered_alice["body_html"]
    assert store.get_notification_watermark("alice", "demo-group") == 2


def test_publish_sample_renders_synthetic_email_and_fails_open(tmp_path: Path) -> None:
    from iou_ledger.notifier import render_sample_email

    subject, html_body, sample_header = render_sample_email("https://split.example.test")
    assert sample_header["kicker"] == "Split · Weekend Trip"
    assert "<html" not in html_body.lower() and "<body" not in html_body.lower()
    assert "Weekend Trip" in subject
    assert "Dinner at Harbor Bistro" in html_body
    assert "<script" not in html_body.lower()
    assert "cid:" not in html_body.lower()

    captured: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "PUT"
            and request.url.path == "/internal/external/split-updates/sample"
        ):
            assert request.headers.get("authorization") == "Bearer test-token-1234567890"
            captured.append((request.method, request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "slug": "split-updates"})
        return httpx.Response(200, json={"subscribers": []})

    store = LedgerStore(tmp_path / "ledger.db", tmp_path / "export")
    settings = Settings(
        data_dir=tmp_path,
        public_url="https://split.example.test",
        briefs_url="http://briefs.internal:8080",
        briefs_token="test-token-1234567890",
        briefs_slug="split-updates",
        notify_poll_seconds=0.01,
    )
    notifier = SplitNotifier(settings, store, transport=httpx.MockTransport(handler))
    assert asyncio.run(notifier.publish_sample()) is True
    assert len(captured) == 1
    assert captured[0][2]["subject"] == subject
    assert "Dinner at Harbor Bistro" in str(captured[0][2]["body_html"])

    # Failing upstream (404 / 500) must fail open and never crash serve_forever
    def fail_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json={"subscribers": []})

    failing = SplitNotifier(settings, store, transport=httpx.MockTransport(fail_handler))
    assert asyncio.run(failing.publish_sample()) is False

    async def _run_briefly() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(failing.serve_forever(stop))
        await asyncio.sleep(0.03)
        stop.set()
        await task

    asyncio.run(_run_briefly())


def test_notifier_passes_at_param_and_honors_server_eligible(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_member("demo-group", "carol", role="member", display_name="Carol")
    now_ts = _future_saturday(12)  # Saturday
    seen_queries: list[str] = []
    published: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/subscribers"):
            seen_queries.append(str(request.url.query.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "slug": "split-updates",
                    "subscribers": [
                        # Server says eligible=False despite empty local pause/weekdays
                        {**_sub("alice", "sub-alice"), "eligible": False, "reason": "paused"},
                        # Server says eligible=True despite Saturday + weekdays_only=True
                        {
                            **_sub("carol", "sub-carol", weekdays_only=True),
                            "eligible": True,
                            "reason": "ok",
                        },
                    ],
                },
            )
        if request.method == "POST" and request.url.path.endswith("/publish"):
            body = json.loads(request.content.decode("utf-8"))
            published.append(body)
            return httpx.Response(200, json={"ok": True, "run_id": f"r-{len(published)}"})
        return httpx.Response(404)

    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0),
        store,
        transport=httpx.MockTransport(handler),
        now_fn=lambda: now_ts,
    )
    assert asyncio.run(notifier.run_once())["seeded"] == 2
    assert seen_queries and "at=" in seen_queries[0]

    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=3000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 1000, "bob": 1000, "carol": 1000},
        description="Server-gated dinner",
    )
    stats = asyncio.run(notifier.run_once())
    assert stats["published"] == 1
    assert stats["skipped"] == 1
    assert [p["person_sub"] for p in published] == ["sub-carol"]
    assert published[0]["producer"]["service"] == "iou-ledger"
    assert "Open in Split" not in published[0]["body_html"]
    assert any(link["label"] == "Open in Split" for link in published[0]["footer"]["extra_links"])


def test_skips_zero_delta_entries_in_multi_party_group(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_member("demo-group", "carol", role="member", display_name="Carol")
    now = [datetime.now(timezone.utc)]
    server = _FakeBriefsServer([_sub("alice", "sub-alice"), _sub("carol", "sub-carol")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=900, max_wait=3600),
        store,
        transport=httpx.MockTransport(server.handler),
        now_fn=lambda: now[0],
    )
    assert asyncio.run(notifier.run_once())["seeded"] == 2

    # Bob adds an expense split only between Bob and Carol -> Alice has 0 delta.
    bc_entry = store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=4000,
        kind="expense",
        paid_by="bob",
        shares={"bob": 2000, "carol": 2000},
        description="Bob and Carol lunch",
    )
    # Alice's watermark advances immediately without waiting for debounce; Carol is deferred.
    stats1 = asyncio.run(notifier.run_once())
    assert stats1["published"] == 0
    assert stats1["deferred"] == 1
    assert store.get_notification_watermark("alice", "demo-group") == 1
    assert store.get_notification_watermark("carol", "demo-group") == 0

    # Immediate actions (flag, delete) on Bob+Carol-only entry still do not notify Alice.
    store.flag_entry("demo-group", bc_entry.id, actor_person_id="bob", reason="Check receipt")
    store.soft_delete_entry("demo-group", bc_entry.id, actor_person_id="bob", reason="x")
    stats2 = asyncio.run(notifier.run_once())
    assert store.get_notification_watermark("alice", "demo-group") == 3
    assert all(p["person_sub"] != "sub-alice" for p in server.published)
    assert stats2["published"] == 0  # Bob+Carol create+delete collapsed for Carol too

    # FX conversion solely between Bob and Carol -> skipped for Alice, immediate for Carol.
    store.convert_balance(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        from_currency="EUR",
        from_amount_minor=1000,
        to_currency="USD",
        to_amount_minor=1100,
        paid_by_from="bob",
        counterparty="carol",
    )
    stats3 = asyncio.run(notifier.run_once())
    assert stats3["published"] == 1
    assert [p["person_sub"] for p in server.published] == ["sub-carol"]
    assert store.get_notification_watermark("alice", "demo-group") == 5

    # Mixed batch: one Bob+Carol entry and one Bob+Alice entry -> Alice sees only Bob+Alice.
    server.published.clear()
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=2000,
        kind="expense",
        paid_by="bob",
        shares={"bob": 1000, "carol": 1000},
        description="Carol-only taxi",
    )
    store.add_entry(
        group_id="demo-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=6000,
        kind="expense",
        paid_by="bob",
        shares={"alice": 3000, "bob": 3000},
        description="Alice shared train",
    )
    now[0] = now[0] + timedelta(minutes=20)
    stats4 = asyncio.run(notifier.run_once())
    assert stats4["published"] == 2
    by_sub = {p["person_sub"]: p for p in server.published}
    assert by_sub["sub-alice"]["n_new"] == 1
    assert "Alice shared train" in by_sub["sub-alice"]["body_html"]
    assert "Carol-only taxi" not in by_sub["sub-alice"]["body_html"]
    assert by_sub["sub-carol"]["n_new"] == 1
    assert "Carol-only taxi" in by_sub["sub-carol"]["body_html"]
    assert "Alice shared train" not in by_sub["sub-carol"]["body_html"]


def test_zero_delta_filter_uses_delegate_acting_party(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path / "iou.db", tmp_path / "exports")
    store.create_group("hh-group", "Household & Friends", export_owner_person_id="household")
    store.add_member("hh-group", "household", role="owner", display_name="Household")
    store.add_member("hh-group", "bob", role="member", display_name="Bob")
    store.add_member("hh-group", "carol", role="member", display_name="Carol")
    store.add_delegate("hh-group", "alice", "household")

    server = _FakeBriefsServer([_sub("alice", "sub-alice")])
    notifier = SplitNotifier(
        _make_settings(tmp_path, debounce=0),
        store,
        transport=httpx.MockTransport(server.handler),
    )
    assert asyncio.run(notifier.run_once())["seeded"] == 1

    # Bob + Carol only -> does not affect household -> Alice (delegate) is not notified.
    store.add_entry(
        group_id="hh-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=2000,
        kind="expense",
        paid_by="bob",
        shares={"bob": 1000, "carol": 1000},
        description="Bob and Carol coffee",
    )
    assert asyncio.run(notifier.run_once())["published"] == 0
    assert server.published == []

    # Bob + Household -> affects household -> Alice (delegate) IS notified.
    store.add_entry(
        group_id="hh-group",
        actor_person_id="bob",
        date="2026-11-28",
        currency="EUR",
        amount_minor=5000,
        kind="expense",
        paid_by="bob",
        shares={"bob": 2500, "household": 2500},
        description="Shared groceries",
    )
    assert asyncio.run(notifier.run_once())["published"] == 1
    assert "Shared groceries" in server.published[0]["body_html"]
