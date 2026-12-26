"""Correcting, reversing and deleting entries, and the history that explains them."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from iou_ledger.mcp_server import create_mcp, person_context
from iou_ledger.models import EntryRecord
from iou_ledger.notifier import SplitNotifier
from iou_ledger.results import ErrorCode, LedgerError
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore
from iou_ledger.web import create_web_app, make_csrf_token

NAMES = {"alice": "Alice Example", "bob": "Bob Example", "carol": "Carol Example"}


def _setup(tmp_path: Path, **extra: Any) -> tuple[Settings, LedgerStore]:
    settings = Settings(data_dir=tmp_path, csrf_secret="c" * 32, soft_cap_minor=100_000, **extra)
    store = LedgerStore(settings.db_path, settings.resolved_export_dir)
    store.create_group_with_members(
        "duo",
        "Duo",
        ["alice", "bob"],
        export_owner_person_id="alice",
        display_names={k: v for k, v in NAMES.items() if k != "carol"},
    )
    store.create_group_with_members("trio", "Trio", list(NAMES), display_names=NAMES)
    return settings, store


def _add(store: LedgerStore, group: str = "duo", actor: str = "alice", **extra: Any) -> EntryRecord:
    fields: dict[str, Any] = {
        "date": "2026-09-09",
        "currency": "EUR",
        "amount_minor": 10_000,
        "kind": "expense",
        "description": "Hotel deposit",
    }
    return store.add_entry(group, actor, **{**fields, **extra})


def _balance(store: LedgerStore, group: str = "duo") -> dict[str, int]:
    return store.get_balances(group, "alice")["balances"]


# -- Store rules --


def test_edit_keeps_the_entry_and_the_old_values(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    entry = _add(store, shares={"bob": 10_000})
    edited, changes = store.edit_entry(
        "duo", entry.id, "alice", amount_minor=12_000, currency="USD", description="Hotel"
    )
    assert edited.id == entry.id
    assert changes["amount_minor"] == {"before": 10_000, "after": 12_000}
    assert changes["shares"]["after"] == {"bob": 12_000}
    assert _balance(store) == {"USD": 12_000}
    event = store.list_events("duo", "alice", entry_id=entry.id)[-1]
    assert (event.action, event.changes) == ("edit", changes)
    export = json.loads((store.export_dir / "duo" / "latest.json").read_text())
    assert export["balances"] == {"USD": 12_000}
    assert "Hotel" not in json.dumps(export)

    # Nothing changed, nothing recorded.
    assert store.edit_entry("duo", entry.id, "alice", description="Hotel")[1] == {}
    assert len(store.list_events("duo", "alice", entry_id=entry.id)) == 2


@pytest.mark.parametrize(
    ("shares", "change", "expected"),
    [
        (None, {"amount_minor": 9_001}, {"alice": 4_501, "bob": 4_500}),
        ({"bob": 10_000}, {"amount_minor": 500}, {"bob": 500}),
        ({"alice": 3_000, "bob": 7_000}, {"date": "2026-09-10"}, {"alice": 3_000, "bob": 7_000}),
        ({"bob": 10_000}, {"kind": "loan"}, {"bob": 10_000}),
        # Adapting these would mean guessing who owes what.
        ({"alice": 3_000, "bob": 7_000}, {"amount_minor": 500}, None),
        ({"bob": 10_000}, {"paid_by": "bob"}, None),
        ({"alice": 3_000, "bob": 7_000}, {"kind": "loan"}, None),
        (None, {"kind": "settlement"}, None),
    ],
)
def test_edit_adapts_only_unambiguous_splits(
    tmp_path: Path, shares: Any, change: dict[str, Any], expected: Any
) -> None:
    _, store = _setup(tmp_path)
    entry = _add(store, shares=shares)
    if expected is None:
        with pytest.raises(LedgerError, match="state the new shares"):
            store.edit_entry("duo", entry.id, "alice", **change)
        return
    edited, _ = store.edit_entry("duo", entry.id, "alice", **change)
    assert {s.person_id: s.share_minor for s in edited.shares} == expected


def test_changing_someone_elses_money_needs_a_reason(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    entry = _add(store)
    with pytest.raises(LedgerError, match="reason is required"):
        store.edit_entry("duo", entry.id, "bob", amount_minor=1)
    with pytest.raises(LedgerError, match="reason is required"):
        store.soft_delete_entry("duo", entry.id, "bob")
    # Adding a document is not a change of money.
    store.edit_entry("duo", entry.id, "bob", evidence_url="https://docs.example.test/invoice")
    store.edit_entry("duo", entry.id, "bob", amount_minor=9_000, reason="Invoice says 90")
    store.soft_delete_entry("duo", entry.id, "bob", reason="Paid in cash")
    assert _balance(store) == {}


def test_edit_refuses_a_stale_view(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    entry = _add(store)
    store.edit_entry("duo", entry.id, "alice", description="Newer")
    for change in (
        lambda: store.edit_entry(
            "duo", entry.id, "alice", description="Older", expected_revision=entry.revision
        ),
        lambda: store.reverse_entry(
            "duo",
            entry.id,
            "alice",
            date="2026-12-18",
            reason="x",
            expected_revision=entry.revision,
        ),
    ):
        with pytest.raises(LedgerError) as refused:
            change()
        assert refused.value.code == ErrorCode.CONFLICT


def test_reversal_keeps_history_and_is_unique(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    entry = _add(store)
    reversal = store.reverse_entry(
        "duo", entry.id, "bob", date="2026-12-18", reason="Villa cancelled, credit went to Alice"
    )
    assert _balance(store) == {"EUR": 0}
    running = store.running_balances("duo", "alice")
    assert (running[entry.id], running[reversal.id]) == (5_000, 0)
    assert store.get_entry("duo", entry.id, "alice").reversed_by_entry_id == reversal.id

    for blocked in (
        lambda: store.reverse_entry("duo", entry.id, "alice", date="2026-12-19", reason="again"),
        lambda: store.reverse_entry("duo", reversal.id, "alice", date="2026-12-19", reason="x"),
        lambda: store.soft_delete_entry("duo", entry.id, "alice"),
        lambda: store.edit_entry("duo", entry.id, "alice", amount_minor=1),
        lambda: store.edit_entry("duo", reversal.id, "bob", amount_minor=1),
    ):
        with pytest.raises(LedgerError) as refused:
            blocked()
        assert refused.value.code == ErrorCode.CONFLICT
    store.edit_entry("duo", entry.id, "alice", evidence_url="https://docs.example.test/credit-note")

    # Deleting the reversal reopens the entry; it cannot return once the entry is gone.
    store.soft_delete_entry("duo", reversal.id, "bob")
    assert _balance(store) == {"EUR": 5_000}
    store.soft_delete_entry("duo", entry.id, "alice")
    with pytest.raises(LedgerError, match="original entry is deleted"):
        store.undo_delete_entry("duo", reversal.id, "bob")


@pytest.mark.parametrize(
    "change",
    [{"amount_minor": 12_000}, {"currency": "USD"}, {"date": "2026-12-20"}, {"shares": None}],
)
def test_restored_reversal_must_still_cancel_the_whole_debt(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    _, store = _setup(tmp_path)
    entry = _add(store, shares={"bob": 10_000})
    reversal = store.reverse_entry("duo", entry.id, "alice", date="2026-12-18", reason="refund")
    store.soft_delete_entry("duo", reversal.id, "alice")
    store.undo_delete_entry("duo", reversal.id, "alice")  # Unchanged, so it comes back.
    assert _balance(store) == {"EUR": 0}
    store.soft_delete_entry("duo", reversal.id, "alice")
    store.edit_entry(
        "duo",
        entry.id,
        "alice",
        **(change if "shares" not in change else {"shares": {"alice": 5_000, "bob": 5_000}}),
    )
    owed = _balance(store)
    with pytest.raises(LedgerError, match="reverse it again"):
        store.undo_delete_entry("duo", reversal.id, "alice")
    assert _balance(store) == owed


def test_reversal_limits(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    shared = _add(store, "trio")
    single = _add(store, "trio", shares={"carol": 10_000})
    with pytest.raises(LedgerError, match="exactly one other person"):
        store.reverse_entry("trio", shared.id, "alice", date="2026-12-18", reason="x")
    with pytest.raises(LedgerError, match="cannot predate"):
        store.reverse_entry("trio", single.id, "alice", date="2026-09-08", reason="x")
    with pytest.raises(LedgerError, match="reason is required"):
        store.reverse_entry("trio", single.id, "alice", date="2026-12-18", reason=" ")
    with pytest.raises(LedgerError) as refused:
        store.reverse_entry("duo", single.id, "alice", date="2026-12-18", reason="x")
    assert refused.value.code == ErrorCode.NOT_FOUND
    store.reverse_entry("trio", single.id, "bob", date="2026-12-18", reason="refunded")
    assert store.get_balances("trio", "carol")["balances"] == {"EUR": -3_333}


def test_conversion_allows_only_description_and_document_edits(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    _add(store)
    legs = store.convert_balance(
        "duo",
        "alice",
        date="2026-10-01",
        from_currency="EUR",
        from_amount_minor=5_000,
        to_currency="USD",
        rate="1.1",
    )
    with pytest.raises(LedgerError, match="conversion"):
        store.edit_entry("duo", legs[1].id, "alice", amount_minor=1)
    store.edit_entry("duo", legs[1].id, "alice", evidence_url="https://docs.example.test/rate")
    for leg in legs:
        assert (
            store.get_entry("duo", leg.id, "alice").evidence_url == "https://docs.example.test/rate"
        )
        event = store.list_events("duo", "alice", entry_id=leg.id)[-1]
        assert set(event.changes) == {"evidence_url"}
        for side in ("before", "after"):
            recorded = event.payload[side]
            assert (recorded["currency"], recorded["amount_minor"]) == (
                leg.currency,
                leg.amount_minor,
            )


def test_loan_exports_as_the_existing_opening_kind(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    loan = _add(store, kind="loan", description="Loan")
    assert (loan.kind, loan.kind_label) == ("opening", "loan")
    assert [e.id for e in store.search_entries("duo", "alice", kind="loan")[0]] == [loan.id]
    assert store.search_entries("duo", "alice", kind="opening") == ([], 0)
    export = json.loads((store.export_dir / "duo" / "latest.json").read_text())
    assert export["entries"][0]["kind"] == "opening"


@pytest.mark.parametrize(
    "url",
    [
        "http://docs.example.test/a",
        "javascript:alert(1)",
        "https://",
        "https://docs.example.test/a".replace("//", "//user:pass@"),
    ],
)
def test_document_links_must_be_plain_https(tmp_path: Path, url: str) -> None:
    _, store = _setup(tmp_path)
    with pytest.raises(LedgerError, match="https"):
        _add(store, evidence_url=url)


def test_search_is_literal_and_case_insensitive(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    _add(store, description="Zürich 100% GRÖTZ", notes="INV_7")
    _add(store, amount_minor=1, description="Other")

    def found(query: str) -> int:
        return store.search_entries("duo", "alice", query=query)[1]

    assert [found(q) for q in ("zürich grötz", "100%", "inv_7", "", "0%0", "INVx7")] == [
        1,
        1,
        1,
        2,
        0,
        0,
    ]


# -- MCP --


async def test_agent_approval_covers_only_the_version_shown(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    entry = _add(store, amount_minor=900_000, shares={"bob": 900_000})
    token = person_context.set("alice")

    async def call(tool: str, **args: Any) -> dict[str, Any]:
        base = {"group_id": "duo", "entry_id": entry.id}
        return json.loads((await client.call_tool(tool, {**base, **args})).content[0].text)

    try:
        async with Client(create_mcp(settings, store)) as client:
            # A document link never needs a money approval.
            linked = await call("iou_edit_entry", evidence_url="https://docs.example.test/i")
            assert linked["status"] == "applied"

            shown = await call("iou_edit_entry", amount_minor=800_000)
            assert shown["status"] == "requires_review"
            assert shown["preview"]["changes"]["amount_minor"]["after"] == 800_000
            store.edit_entry("duo", entry.id, "alice", amount_minor=700_000)
            revision = shown["preview"]["revision"]
            stale = await call("iou_edit_entry", amount_minor=800_000, confirmed_revision=revision)
            assert stale["status"] == "requires_review"
            assert stale["preview"]["changes"]["amount_minor"]["before"] == 700_000

            why = {"date": "2026-12-18", "reason": "Cancelled"}
            shown = await call("iou_reverse_entry", **why)
            assert shown["preview"]["no_longer_owed_by"] == "bob"
            done = await call(
                "iou_reverse_entry", confirmed_revision=shown["preview"]["revision"], **why
            )
            assert done["balances"] == {"EUR": 0}

            detail = await call("iou_get_entry")
            assert detail["names"]["bob"] == "Bob Example"
            assert [e["action"] for e in detail["events"]] == ["create", "edit", "edit", "reverse"]
            assert detail["events"][2]["changes"]["amount_minor"]["before"] == 900_000
            assert detail["events"][3]["reason"] == "Cancelled"

            with pytest.raises(ToolError, match="over_cap"):
                await call("iou_edit_entry", amount_minor=settings.hard_cap_minor + 1)
            person_context.set("mallory")
            for tool, args in (("iou_edit_entry", {}), ("iou_reverse_entry", why)):
                with pytest.raises(ToolError, match="forbidden"):
                    await call(tool, **args)
    finally:
        person_context.reset(token)


@pytest.mark.parametrize("tool", ["iou_edit_entry", "iou_reverse_entry"])
async def test_stale_approval_never_applies_to_a_now_small_entry(tmp_path: Path, tool: str) -> None:
    settings, store = _setup(tmp_path)
    entry = _add(store, amount_minor=200_000, shares={"bob": 200_000})
    args: dict[str, Any] = {"group_id": "duo", "entry_id": entry.id}
    args |= (
        {"amount_minor": 80_000}
        if tool == "iou_edit_entry"
        else {"date": "2026-12-18", "reason": "refund"}
    )
    token = person_context.set("alice")
    try:
        async with Client(create_mcp(settings, store)) as client:

            async def call(**extra: Any) -> dict[str, Any]:
                return json.loads((await client.call_tool(tool, {**args, **extra})).content[0].text)

            revision = (await call())["preview"]["revision"]
            # Meanwhile the entry turns around: now Alice owes a small amount.
            store.edit_entry(
                "duo",
                entry.id,
                "alice",
                paid_by="bob",
                amount_minor=10_000,
                shares={"alice": 10_000},
            )
            stale = await call(confirmed_revision=revision)
            assert stale["status"] == "requires_review"
            assert _balance(store) == {"EUR": -10_000}
            fresh = await call(confirmed_revision=stale["preview"]["revision"])
            assert fresh["status"] == "applied"
    finally:
        person_context.reset(token)


async def test_impossible_reversals_fail_before_asking_for_approval(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    entry = _add(store, amount_minor=200_000, shares={"bob": 200_000})
    token = person_context.set("alice")
    try:
        async with Client(create_mcp(settings, store)) as client:
            for bad, message in (
                ({"date": "2026-01-01", "reason": "x"}, "cannot predate"),
                ({"date": "2026-12-18", "reason": " "}, "reason is required"),
            ):
                with pytest.raises(ToolError, match=message):
                    await client.call_tool(
                        "iou_reverse_entry", {"group_id": "duo", "entry_id": entry.id, **bad}
                    )
    finally:
        person_context.reset(token)
    assert len(store.list_events("duo", "alice", entry_id=entry.id)) == 1


def test_running_balance_follows_the_displayed_order(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    same_day = "2026-09-09"
    for index in range(12):  # Same date and second: only insertion order is left to decide.
        store.convert_balance(
            "duo",
            "alice",
            date=same_day,
            from_currency="EUR",
            from_amount_minor=1_000 + index,
            to_currency="USD",
            rate="1.1",
            paid_by_from="bob",
            counterparty="alice",
        )
        _add(store, currency="USD", amount_minor=200 + index, shares={"bob": 200 + index})
    running = store.running_balances("duo", "alice")
    rows, _ = store.search_entries("duo", "alice", whole_conversions=True, limit=100)
    balance = 0
    for entry in reversed([e for e in rows if e.currency == "USD"]):
        balance += entry.delta_for("alice")
        assert running[entry.id] == balance


# -- Web --


class _Auth:
    def __init__(self, person: str) -> None:
        self.person = person
        self.groups: list[str] = []

    def identity(self, request: Any) -> dict[str, Any]:
        return {
            "sub": f"sub-{self.person}",
            "groups": self.groups,
            "claims": {"person_id": self.person},
        }


class _Browser:
    def __init__(self, settings: Settings, store: LedgerStore, person: str = "alice") -> None:
        self.auth = _Auth(person)
        app = create_web_app(settings, store, auth=self.auth)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        )
        self.csrf = make_csrf_token(settings.csrf_secret, person, f"sub-{person}")

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(path)

    async def post(self, path: str, **data: Any) -> httpx.Response:
        return await self.client.post(path, data={"csrf_token": self.csrf, **data})


def _form_values(page: str) -> dict[str, str]:
    """Read back what a browser would submit unchanged from the entry form."""
    form = page[page.index("data-entry-form") :]
    values = dict(
        re.findall(r'<input name="([^"]+)" type="(?:text|date|url)"[^>]*? value="([^"]*)"', form)
    )
    values |= dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
    values |= dict(re.findall(r'<input type="radio" name="([^"]+)" value="([^"]*)" checked', form))
    for name, options in re.findall(r'<select name="([^"]+)"[^>]*>(.*?)</select>', form):
        values[name] = re.search(r'value="([^"]*)" selected', options)[1]  # type: ignore[index]
    return values


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"shares": {"bob": 10_000}},
        {"shares": {"alice": 3_333, "bob": 6_667}},
        {"kind": "loan", "paid_by": "bob"},
        {"currency": "JPY", "amount_minor": 1_001},
    ],
)
async def test_saving_an_unchanged_form_changes_nothing(
    tmp_path: Path, fields: dict[str, Any]
) -> None:
    settings, store = _setup(tmp_path)
    entry = _add(store, evidence_url="https://docs.example.test/a?b=1", **fields)
    browser = _Browser(settings, store)
    page = await browser.get(f"/groups/duo/entries/{entry.id}/edit")
    values = {k: v.replace("&amp;", "&") for k, v in _form_values(page.text).items()}
    saved = await browser.post(f"/groups/duo/entries/{entry.id}/edit", **values)
    assert saved.status_code == 303, saved.text
    assert store.get_entry("duo", entry.id, "alice") == entry


async def test_web_correction_reversal_and_history(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    entry = _add(store, description="<script>x</script>", shares={"bob": 10_000})
    path = f"/groups/duo/entries/{entry.id}"
    bob = _Browser(settings, store, "bob")

    # Bob did not record this, so the page asks him why before deleting or changing money.
    page = (await bob.get(path)).text
    assert "<script>x</script>" not in page
    assert re.search(r'Reason<input name="reason"[^>]* required', page)
    assert (await bob.post(f"{path}/delete")).status_code == 400
    values = _form_values((await bob.get(f"{path}/edit")).text)
    refused = await bob.post(f"{path}/edit", **{**values, "amount": "80.00"})
    assert refused.status_code == 400
    assert 'value="80.00"' in refused.text and "reason is required" in refused.text
    saved = await bob.post(f"{path}/edit", **{**values, "amount": "80.00", "reason": "See invoice"})
    assert saved.headers["location"] == f"{path}?notice=entry_updated"
    stale = await bob.post(f"{path}/edit", **{**values, "amount": "70.00", "reason": "again"})
    assert stale.status_code == 409

    revision = store.get_entry("duo", entry.id, "bob").revision
    done = await bob.post(
        f"{path}/reverse", date="2026-12-18", reason="Booking cancelled", revision=revision
    )
    assert done.status_code == 303
    page = (await bob.get(path)).text
    assert "Amount: EUR 100.00 → EUR 80.00" in page
    assert "Split: Bob Example EUR 100.00 → Bob Example EUR 80.00" in page
    assert "See invoice" in page and "Booking cancelled" in page
    assert f"{path}/delete" not in page and f"{path}/reverse" not in page
    group = (await bob.get("/groups/duo")).text
    assert "Balance EUR settled" in group and "Balance -EUR 80.00" in group

    outsider = _Browser(settings, store, "carol")
    for route in ("", "/edit"):
        assert (await outsider.get(path + route)).status_code == 403
    for route in ("/entries/new", "/convert", "/statement.csv"):
        assert (await outsider.get("/groups/duo" + route)).status_code == 403
    for route in ("/edit", "/reverse"):
        assert (await outsider.post(path + route, revision="1")).status_code == 403
    # An entry of another group is not reachable through a group the visitor belongs to.
    other = _add(store, "trio")
    assert (await bob.get(f"/groups/duo/entries/{other.id}")).status_code == 404


async def test_web_form_keeps_what_was_typed(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    browser = _Browser(settings, store)
    typed = {
        "kind": "expense",
        "date": "2026-11-01",
        "amount": "12.345",
        "currency": "CHF",
        "paid_by": "bob",
        "split_mode": "percent",
        "pct_alice": "25",
        "pct_bob": "75",
        "description": 'Dinner "Zum Hirsch"',
        "notes": "Table for two",
    }
    page = await browser.post("/groups/duo/entries", **typed)
    assert page.status_code == 400
    assert "more than 2 decimal places" in page.text
    for expected in ("12.345", "2026-11-01", "Dinner &quot;Zum Hirsch&quot;", "Table for two"):
        assert expected in page.text
    values = _form_values(page.text)
    assert (values["currency"], values["paid_by"], values["split_mode"]) == (
        "CHF",
        "bob",
        "percent",
    )
    assert (values["pct_alice"], values["pct_bob"]) == ("25", "75")


async def test_statement_pages_never_split_a_conversion(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    for index in range(49):
        _add(store, amount_minor=100 + index, description=f"row {index:02d}")
    _add(store, date="2026-01-01", description="oldest")
    store.convert_balance(
        "duo",
        "alice",
        date="2026-09-08",
        from_currency="EUR",
        from_amount_minor=1_000,
        to_currency="USD",
        rate="1.1",
        description="pair",
    )
    browser = _Browser(settings, store)
    first = (await browser.get("/groups/duo")).text
    second = (await browser.get("/groups/duo?page=2")).text
    assert (first.count("split-row"), second.count("split-row")) >= (50, 1)
    assert "Page 1 of 2 · 51 entries" in first
    assert "pair" in first and "EUR 10.00 → USD 11.00" in first
    assert "oldest" in second and "pair" not in second
    usd = (await browser.get("/groups/duo?currency=USD")).text
    assert "EUR 10.00 → USD 11.00" in usd
    assert "row 07" in (await browser.get("/groups/duo?q=ROW+07")).text
    assert "No entries match" in (await browser.get("/groups/duo?q=nothing")).text
    for odd in ("page=0", "page=x", "page=" + "9" * 40, "show=%3Cb%3E", "page=%C2%B2"):
        assert (await browser.get(f"/groups/duo?{odd}")).status_code == 200


async def test_page_past_the_end_shows_the_last_page(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    for index in range(51):
        _add(store, amount_minor=100 + index)
    page = (await _Browser(settings, store).get("/groups/duo?page=99")).text
    assert "Page 2 of 2" in page and page.count('<li class="split-row') == 1


async def test_deleted_entries_stay_reachable(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    browser = _Browser(settings, store)
    assert "No entries recorded" in (await browser.get("/groups/duo")).text
    store.soft_delete_entry("duo", _add(store).id, "alice")
    page = (await browser.get("/groups/duo")).text
    assert "Show deleted entries" in page and "Including deleted" in page


async def test_oversized_numbers_are_refused_politely(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    entry = _add(store)
    browser = _Browser(settings, store)
    assert (await browser.get("/groups/duo?page=" + "9" * 5000)).status_code == 200
    convert = {
        "paid_by": "bob",
        "counterparty": "alice",
        "from_currency": "EUR",
        "from_amount": "100",
        "to_currency": "USD",
        "date": "2026-10-01",
    }
    for odd in (
        {"rate": "1e25"},
        {"rate": "1e-30"},
        {"rate": "1e25", "to_amount": "100"},
        {"rate": "1", "from_amount": "1e999999"},
        {"rate": "1", "from_amount": "9" * 15, "to_amount": "9" * 40},
        {"rate": "1e12", "from_amount": "1000000000000000", "from_currency": "JPY"},
        {"rate": "1e12", "from_amount": "10000000000000", "to_currency": "KWD"},
    ):
        page = await browser.post("/groups/duo/convert", **{**convert, **odd})
        assert page.status_code == 400 and "Convert balance" in page.text
    for amount in ("1e999999", "9" * 5000, "NaN", "-1", "Infinity"):
        page = await browser.post("/groups/duo/entries", amount=amount, currency="EUR", kind="loan")
        assert page.status_code == 400
    refused = await browser.post(
        f"/groups/duo/entries/{entry.id}/reverse", reason=" ", date="2026-12-01", revision="1"
    )
    assert f'href="/groups/duo/entries/{entry.id}">Go back' in refused.text
    assert _balance(store) == {"EUR": 5_000}


async def test_settling_what_several_people_owe_asks_who_paid(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    _add(store, "trio")
    browser = _Browser(settings, store)
    link = re.search(
        r'href="([^"]*kind=settlement[^"]*)"', (await browser.get("/groups/trio")).text
    )
    assert link
    form = (await browser.get(link[1].replace("&amp;", "&"))).text
    assert '<select name="paid_by" required><option value="" selected>Select payer' in form
    assert '<option value="alice" selected>' in form


async def test_larger_groups_name_who_owes(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    _add(store, "trio", shares={"bob": 10_000})
    _add(store, "trio", kind="loan", counterparty="carol")
    pair = store.convert_balance(
        "trio",
        "alice",
        date="2026-10-01",
        from_currency="EUR",
        from_amount_minor=5_000,
        to_currency="USD",
        rate="1.1",
        paid_by_from="bob",
        counterparty="alice",
    )
    browser = _Browser(settings, store, "carol")
    page = (await browser.get("/groups/trio")).text
    assert "Bob Example owes all" in page
    assert "Paid by Alice Example to Carol Example" in page
    detail = (await browser.get(f"/groups/trio/entries/{pair[0].id}")).text
    assert "<dt>Owed by</dt><dd>Bob Example</dd>" in detail
    assert "<dt>Owed to</dt><dd>Alice Example</dd>" in detail


async def test_new_group_form_keeps_what_was_typed(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path, oidc_admin_group="admins")
    browser = _Browser(settings, store)
    browser.auth.groups = ["admins"]
    page = await browser.post(
        "/groups/new", name='Trip "A"', members="bob", new_person_name="Dave", delegates="wrong"
    )
    assert page.status_code == 400
    for kept in (
        'name="name" value="Trip &quot;A&quot;"',
        'name="members" value="bob" checked',
        'name="new_person_name" value="Dave"',
        'name="delegates" value="wrong"',
        '<details class="split-action-details" open><summary>Advanced',
    ):
        assert kept in page.text


async def test_only_csv_loads_the_full_ledger_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, store = _setup(tmp_path)
    store.add_delegate("duo", "carol", "bob")
    _add(store, description="Deposit")
    _add(store, currency="USD", description="Tickets")
    _add(store, actor="bob", amount_minor=4_000, description="Snacks")
    browser = _Browser(settings, store, "carol")
    loads = []
    original = store._all_entries_for_export

    def load(group_id: str) -> list[EntryRecord]:
        loads.append(group_id)
        return original(group_id)

    monkeypatch.setattr(store, "_all_entries_for_export", load)
    # A filtered page still shows the delegate's running balance over all entries.
    page = await browser.get("/groups/duo?q=Snacks")
    assert page.status_code == 200
    assert "Balance -EUR 30.00" in page.text
    assert loads == []

    response = await browser.get("/groups/duo/statement.csv")
    rows = list(csv.DictReader(io.StringIO(response.text.removeprefix("\ufeff"))))
    assert [(row["Currency"], row["Balance"]) for row in rows] == [
        ("EUR", "-50.00"),
        ("USD", "-50.00"),
        ("EUR", "-30.00"),
    ]
    assert loads == ["duo"]


async def test_csv_statement_spans_sql_variable_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, store = _setup(tmp_path)
    entries = [_add(store, date=f"2026-09-{i:02}") for i in range(1, 8)]
    connect = store._connect

    def limited_connection() -> sqlite3.Connection:
        conn = connect()
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)
        return conn

    monkeypatch.setattr(store, "_connect", limited_connection)
    response = await _Browser(settings, store).get("/groups/duo/statement.csv")
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.text.removeprefix("\ufeff"))))
    assert [(row["Entry"], row["Balance"]) for row in rows] == [
        (entry.id, f"{50 * i}.00") for i, entry in enumerate(entries, 1)
    ]


async def test_csv_statement_reconciles_and_neutralises_formulas(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    _add(store, description="=HYPERLINK(1)")
    _add(store, "duo", "bob", date="2026-10-01", kind="settlement", amount_minor=2_000)
    deleted = _add(store, amount_minor=1)
    store.soft_delete_entry("duo", deleted.id, "alice")
    response = await _Browser(settings, store).get("/groups/duo/statement.csv")
    rows = list(csv.DictReader(io.StringIO(response.text.removeprefix("\ufeff"))))
    assert [r["Description"] for r in rows] == ["'=HYPERLINK(1)", "Hotel deposit"]
    assert [(r["Effect"], r["Balance"]) for r in rows] == [("50.00", "50.00"), ("-20.00", "30.00")]
    assert rows[1]["Paid by"] == "Bob Example"


async def test_convert_form_names_who_owes(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)
    _add(store, "duo", "bob")
    browser = _Browser(settings, store)
    page = (await browser.get("/groups/duo/convert")).text
    assert re.search(r'name="paid_by" required>.*?value="alice" selected', page)
    assert re.search(r'name="counterparty" required>.*?value="bob" selected', page)
    done = await browser.post(
        "/groups/duo/convert",
        paid_by="alice",
        counterparty="bob",
        from_currency="EUR",
        from_amount="50.00",
        to_currency="USD",
        to_amount="55.00",
        rate="",
        date="2026-10-01",
    )
    assert done.status_code == 303
    assert _balance(store) == {"EUR": 0, "USD": -5_500}


# -- Email --


def _alice_mailbox(settings: Settings, store: LedgerStore) -> Any:
    published: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/subscribers"):
            who = {"person_sub": "sub-alice", "person_id": "alice", "eligible": True}
            return httpx.Response(200, json={"subscribers": [who]})
        published.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "run_id": "r1"})

    notifier = SplitNotifier(settings, store, transport=httpx.MockTransport(server))

    def deliver() -> list[dict[str, Any]]:
        published.clear()
        asyncio.run(notifier.run_once())
        return list(published)

    deliver()  # Seeds the subscriber without sending history.
    return deliver


def test_batches_report_only_the_final_state_of_new_entries(tmp_path: Path) -> None:
    settings, store = _setup(
        tmp_path,
        briefs_url="http://briefs.internal:8080",
        briefs_token="t" * 32,
        notify_debounce_seconds=0,
    )
    deliver = _alice_mailbox(settings, store)

    # Bob fixes his own typo before anything was sent: it never concerned Alice.
    typo = _add(store, "trio", "bob", shares={"alice": 5_000, "bob": 5_000})
    store.edit_entry("trio", typo.id, "bob", shares={"bob": 5_000, "carol": 5_000})
    assert deliver() == []

    # New, corrected, deleted and restored in one batch counts once, at its final amount.
    entry = _add(store, "duo", "bob", shares={"alice": 10_000})
    store.edit_entry("duo", entry.id, "bob", amount_minor=8_000)
    store.soft_delete_entry("duo", entry.id, "bob")
    store.undo_delete_entry("duo", entry.id, "bob")
    (update,) = deliver()
    assert "(-EUR 80.00)" in update["subject"]
    assert update["n_new"] == 1

    # Alice's own entry, corrected by Bob in the same batch, is news to her.
    mine = _add(store, shares={"bob": 4_000}, amount_minor=4_000)
    store.edit_entry("duo", mine.id, "bob", amount_minor=3_000, reason="Receipt")
    (update,) = deliver()
    assert "corrected" in update["subject"]


def test_updates_explain_corrections_and_cancellations(tmp_path: Path) -> None:
    settings, store = _setup(
        tmp_path, briefs_url="http://briefs.internal:8080", briefs_token="t" * 32
    )
    published: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/subscribers"):
            who = {"person_sub": "sub-alice", "person_id": "alice", "eligible": True}
            return httpx.Response(200, json={"subscribers": [who]})
        published.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "run_id": "r1"})

    notifier = SplitNotifier(settings, store, transport=httpx.MockTransport(server))
    entry = _add(store, shares={"bob": 10_000})
    asyncio.run(notifier.run_once())  # Seeds the subscriber.

    store.edit_entry("duo", entry.id, "bob", evidence_url="https://docs.example.test/i")
    asyncio.run(notifier.run_once())
    assert published == []  # A document link is not worth an email.

    store.edit_entry("duo", entry.id, "bob", amount_minor=8_000, reason="See invoice")
    asyncio.run(notifier.run_once())
    edited = published.pop()
    assert 'Bob Example corrected "Hotel deposit"' in edited["subject"]
    assert "Amount: EUR 100.00 → EUR 80.00" in edited["rendered_md"]
    assert "See invoice" in edited["rendered_md"]
    assert "+EUR 80.00 | your share: was +EUR 100.00" in edited["rendered_md"]

    store.reverse_entry("duo", entry.id, "bob", date="2026-12-18", reason="Trip cancelled")
    asyncio.run(notifier.run_once())
    assert "Cancelled by Bob Example: Trip cancelled" in published.pop()["rendered_md"]
