"""Writes that must stay correct under retries, double submits, and export failures."""

from __future__ import annotations

import itertools
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from iou_ledger import store as store_module
from iou_ledger.fx import format_fx_rate, resolve_conversion
from iou_ledger.mcp_server import create_mcp, person_context
from iou_ledger.results import ErrorCode, LedgerError, PossibleDuplicate
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore
from iou_ledger.web import create_web_app, make_csrf_token

DINNER: dict[str, Any] = {
    "date": "2026-11-10",
    "currency": "EUR",
    "amount_minor": 5_000,
    "kind": "expense",
    "description": "Dinner",
}


def _setup(tmp_path: Path) -> tuple[Settings, LedgerStore]:
    settings = Settings(
        data_dir=tmp_path,
        csrf_secret="test-csrf-secret-0123456789abcdef",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir)
    store.create_group_with_members("duo", "Duo", ["alice", "bob"], export_owner_person_id="alice")
    store.create_group_with_members("trio", "Trio", ["alice", "bob", "carol"])
    return settings, store


async def _call(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    return json.loads((await client.call_tool(tool, args)).content[0].text)


@pytest.fixture
def as_alice():
    token = person_context.set("alice")
    yield
    person_context.reset(token)


async def test_export_failure_keeps_the_write_and_heals_later(tmp_path: Path, as_alice) -> None:
    settings, store = _setup(tmp_path)
    latest = store.export_dir / "duo" / "latest.json"
    with mock.patch.object(store_module, "write_group_exports", side_effect=OSError("disk full")):
        async with Client(create_mcp(settings, store)) as client:
            result = await _call(client, "iou_add_entry", {"group_id": "duo", **DINNER})
        assert result["status"] == "applied"
        # A failing volume is retried without raising or blocking the loop.
        assert store.refresh_stale_exports() == []
    assert json.loads(latest.read_text())["entries"] == []

    assert store.refresh_stale_exports() == ["duo"]
    assert json.loads(latest.read_text())["balances"] == {"EUR": 2_500}
    assert store.refresh_stale_exports() == []


@pytest.mark.parametrize(
    "damage",
    [
        {"exported_at": "invalid"},
        {"exported_at": None},
        {"exported_at": "2026-12-01T01:00:00+08:00"},
        {"history_complete": 1},
        {"entries": []},
    ],
)
def test_refresh_rewrites_snapshots_the_consumer_would_reject(
    tmp_path: Path, damage: dict[str, Any]
) -> None:
    _, store = _setup(tmp_path)
    store.add_entry("duo", "alice", **DINNER)
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    for group in ("duo", "trio"):
        store.export_group(group, exported_at=now)
    latest = store.export_dir / "duo" / "latest.json"
    good = latest.read_bytes()
    latest.write_text(json.dumps({**json.loads(good), **damage}, indent=2) + "\n")
    assert store.refresh_stale_exports(now=now) == ["duo"]
    assert latest.read_bytes() == good
    assert store.refresh_stale_exports(now=now) == []


def test_export_file_name_is_not_a_valid_member(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    with pytest.raises(LedgerError, match="reserved"):
        store.add_member("duo", "latest")
    with pytest.raises(LedgerError, match="reserved"):
        store.create_group_with_members("other", "Other", ["alice", "latest"])


def test_refresh_isolates_one_broken_group(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    for group in ("duo", "trio"):
        (store.export_dir / group / "alice.json").unlink()
    real = store.export_group

    def flaky(group_id: str, **kwargs: Any) -> list[Path]:
        if group_id == "duo":
            raise OSError("read-only")
        return real(group_id, **kwargs)

    with mock.patch.object(store, "export_group", flaky):
        assert store.refresh_stale_exports() == ["trio"]


async def test_retry_is_reported_as_already_recorded(tmp_path: Path, as_alice) -> None:
    settings, store = _setup(tmp_path)
    async with Client(create_mcp(settings, store)) as client:
        args = {"group_id": "duo", **DINNER}
        first = await _call(client, "iou_add_entry", args)
        again = await _call(client, "iou_add_entry", {**args, "description": "dinner (retry)"})
        assert (again["ok"], again["status"]) == (False, "possible_duplicate")
        assert again["existing_entry"]["id"] == first["entry"]["id"]
        assert len(store.list_entries("duo", "alice")[0]) == 1

        # The confirmation for a large amount never doubles as duplicate consent.
        again = await _call(client, "iou_add_entry", {**args, "confirmed": True})
        assert again["status"] == "possible_duplicate"

        # Different splits are different money; a real repeat can be recorded deliberately.
        other = await _call(client, "iou_add_entry", {**args, "shares": {"bob": 5_000}})
        assert other["status"] == "applied"
        twice = await _call(client, "iou_add_entry", {**args, "allow_duplicate": True})
        assert twice["status"] == "applied"

        convert = {
            "group_id": "duo",
            "date": "2026-11-11",
            "from_currency": "EUR",
            "from_amount_minor": 1_000,
            "to_currency": "USD",
            "to_amount_minor": 1_100,
        }
        assert (await _call(client, "iou_convert_balance", convert))["status"] == "applied"
        repeat = await _call(client, "iou_convert_balance", convert)
        assert repeat["status"] == "possible_duplicate"


def test_deleted_entries_do_not_block_recording_again(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    entry = store.add_entry("duo", "alice", **DINNER)
    store.soft_delete_entry("duo", entry.id, "alice")
    assert store.add_entry("duo", "alice", **DINNER).id != entry.id


def test_concurrent_identical_writes_record_once(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    outcomes: list[str] = []
    barrier = threading.Barrier(6)

    def submit() -> None:
        barrier.wait()
        try:
            store.add_entry("duo", "alice", **DINNER)
            outcomes.append("applied")
        except PossibleDuplicate:
            outcomes.append("duplicate")

    threads = [threading.Thread(target=submit) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["applied"] + ["duplicate"] * 5


def test_conversion_rate_always_matches_the_amounts(tmp_path: Path) -> None:
    _, store = _setup(tmp_path)
    store.add_entry("duo", "alice", **{**DINNER, "currency": "NZD", "amount_minor": 2_000_000})
    with pytest.raises(LedgerError, match="does not match"):
        store.convert_balance(
            "duo",
            "alice",
            date="2026-11-12",
            from_currency="NZD",
            from_amount_minor=1_000_000,
            to_currency="EUR",
            rate="0.6",
            to_amount_minor=480_000,
        )
    leg, _ = store.convert_balance(
        "duo",
        "alice",
        date="2026-11-12",
        from_currency="NZD",
        from_amount_minor=1_000_000,
        to_currency="EUR",
        rate="0.481",
        to_amount_minor=480_000,
    )
    assert leg.notes == "FX rate: 1 NZD = 0.48 EUR"

    # Tiny rates keep their significant digits, and rounding on small amounts is accepted.
    target, rate = resolve_conversion(
        100_000_000, "VND", "EUR", rate="0.0000344", to_amount_minor=344_000
    )
    assert (target, format_fx_rate(rate)) == (344_000, "0.0000344")
    assert resolve_conversion(3, "EUR", "USD", rate="1.1", to_amount_minor=3)[0] == 3
    # The web form rounds an exact half down (0.615 -> 0.61); the server alone rounds it up.
    for half in (61, 62):
        assert resolve_conversion(500, "HKD", "EUR", rate="0.123", to_amount_minor=half)[0] == half
    for args, bad_rate, target in (
        ((100_000_000, "VND", "EUR"), "0.00003350", 344_000),
        ((10_000, "EUR", "USD"), "0.000001", 1),
    ):
        with pytest.raises(LedgerError, match="does not match"):
            resolve_conversion(*args, rate=bad_rate, to_amount_minor=target)


def test_no_combination_of_amount_and_rate_crashes() -> None:
    amounts = [1, 999, 10**9, 10**15 - 1, 10**15, 10**15 + 1, 10**40]
    rates = ["1e-12", "9.9999999999999999999999999999e-13", "0.48", "1", "1e12"]
    rates += ["9.9999999999999999999999999999e12", "1e13", "1" * 40, "0." + "3" * 60, None]
    currencies = ["JPY", "EUR", "KWD"]
    outcomes = {"converted": 0, "refused": 0}
    for source, target in itertools.permutations(currencies, 2):
        for amount, rate, to_amount in itertools.product(amounts, rates, [None, *amounts]):
            try:
                resolved, agreed = resolve_conversion(
                    amount, source, target, rate=rate, to_amount_minor=to_amount
                )
            except LedgerError:
                outcomes["refused"] += 1
                continue
            outcomes["converted"] += 1
            assert 0 < resolved <= 10**15 and agreed > 0
            assert format_fx_rate(agreed)
    assert min(outcomes.values()) > 100


async def test_three_member_conversion_and_specific_errors(tmp_path: Path, as_alice) -> None:
    settings, store = _setup(tmp_path)
    async with Client(create_mcp(settings, store)) as client:
        await _call(client, "iou_add_entry", {"group_id": "trio", **DINNER, "amount_minor": 9_000})
        convert = {
            "group_id": "trio",
            "date": "2026-11-12",
            "from_currency": "EUR",
            "from_amount_minor": 3_000,
            "to_currency": "USD",
            "rate": "1.1",
        }
        with pytest.raises(ToolError) as refused:
            await client.call_tool("iou_convert_balance", convert)
        error = json.loads(str(refused.value))["error"]
        assert "paid_by_from and counterparty are required" in error["detail"]

        done = await _call(
            client,
            "iou_convert_balance",
            {**convert, "paid_by_from": "bob", "counterparty": "alice"},
        )
        assert done["balances"] == {"EUR": 3_000, "USD": 3_300}

        for bad, expected in (
            ({"currency": "ZZZ"}, "unknown ISO-4217 currency ZZZ"),
            ({"kind": "settlement", "shares": {"alice": 5_000}}, "cannot include the payer"),
            ({"kind": "settlement", "shares": {"alice": 0, "bob": 5_000}}, "cannot include"),
        ):
            with pytest.raises(ToolError) as refused:
                await client.call_tool("iou_add_entry", {"group_id": "duo", **DINNER, **bad})
            assert expected in json.loads(str(refused.value))["error"]["detail"]


@pytest.mark.parametrize("converted", [5_000, 5_001])
async def test_repeated_conversion_is_caught_when_its_direction_flips(
    tmp_path: Path, as_alice, converted: int
) -> None:
    settings, store = _setup(tmp_path)
    store.add_entry("duo", "alice", **{**DINNER, "amount_minor": 10_000})
    convert = {
        "group_id": "duo",
        "date": "2026-11-12",
        "from_currency": "EUR",
        "from_amount_minor": converted,
        "to_currency": "USD",
        "rate": "1.1",
    }
    async with Client(create_mcp(settings, store)) as client:
        first = await _call(client, "iou_convert_balance", convert)
        retry = await _call(client, "iou_convert_balance", convert)
    assert (first["status"], retry["status"]) == ("applied", "possible_duplicate")
    assert store.get_balances("duo", "alice")["balances"] == first["balances"]


async def test_settlement_matching_a_conversion_leg_is_a_duplicate(
    tmp_path: Path, as_alice
) -> None:
    _, store = _setup(tmp_path)
    store.add_entry("duo", "alice", **{**DINNER, "amount_minor": 10_000})
    store.convert_balance(
        "duo",
        "alice",
        date="2026-11-12",
        from_currency="EUR",
        from_amount_minor=5_000,
        to_currency="USD",
        rate="1.1",
    )
    with pytest.raises(PossibleDuplicate):
        store.add_entry(
            "duo",
            "bob",
            date="2026-11-12",
            currency="EUR",
            amount_minor=5_000,
            kind="settlement",
            counterparty="alice",
        )


async def test_confirming_a_conversion_applies_only_the_direction_shown(
    tmp_path: Path, as_alice
) -> None:
    settings, store = _setup(tmp_path)
    store.add_entry("duo", "alice", **{**DINNER, "amount_minor": 400_000})
    convert = {
        "group_id": "duo",
        "date": "2026-11-12",
        "from_currency": "EUR",
        "from_amount_minor": 150_000,
        "to_currency": "USD",
        "rate": "1.1",
    }
    async with Client(create_mcp(settings, store)) as client:
        shown = (await _call(client, "iou_convert_balance", convert))["preview"]
        assert (shown["debtor"], shown["creditor"]) == ("bob", "alice")
        # Bob overpays before the approval arrives, so the balance now points the other way.
        store.add_entry(
            "duo",
            "bob",
            date="2026-11-12",
            currency="EUR",
            amount_minor=500_000,
            kind="settlement",
            counterparty="alice",
        )
        blind = await _call(client, "iou_convert_balance", {**convert, "confirmed": True})
        assert blind["status"] == "requires_review"
        assert blind["preview"]["debtor"] == "alice"
        named = {"confirmed": True, "paid_by_from": "bob", "counterparty": "alice"}
        done = await _call(client, "iou_convert_balance", {**convert, **named})
        assert done["status"] == "applied"
        assert done["entries"][0]["paid_by"] == "bob"


async def test_large_conversion_preview_names_both_sides(tmp_path: Path, as_alice) -> None:
    settings, store = _setup(tmp_path)
    store.add_entry("duo", "bob", **{**DINNER, "amount_minor": 900_000})
    async with Client(create_mcp(settings, store)) as client:
        preview = await _call(
            client,
            "iou_convert_balance",
            {
                "group_id": "duo",
                "date": "2026-11-12",
                "from_currency": "EUR",
                "from_amount_minor": 450_000,
                "to_currency": "USD",
                "rate": "1.1",
            },
        )
    assert preview["status"] == "requires_review"
    assert (preview["preview"]["debtor"], preview["preview"]["creditor"]) == ("alice", "bob")


def test_storage_failures_never_expose_detail() -> None:
    assert "detail" not in LedgerError(ErrorCode.INTERNAL_ERROR, "/data/secret").envelope()["error"]


async def test_web_double_submit_asks_before_recording_twice(tmp_path: Path) -> None:
    settings, store = _setup(tmp_path)

    class Auth:
        def identity(self, request: Any) -> dict[str, Any]:
            return {"sub": "sub-alice", "claims": {"person_id": "alice"}}

    app = create_web_app(settings, store, auth=Auth())
    form = {
        "csrf_token": make_csrf_token(settings.csrf_secret, "alice", "sub-alice"),
        "date": "2026-11-10",
        "kind": "expense",
        "currency": "EUR",
        "amount": "50.00",
        "description": "<b>Dinner</b>",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        assert (await client.post("/groups/duo/entries", data=form)).status_code == 303
        second = await client.post("/groups/duo/entries", data=form)
        assert second.status_code == 409
        assert "Already recorded?" in second.text and "<b>Dinner</b>" not in second.text
        assert len(store.list_entries("duo", "alice")[0]) == 1
        repeat = await client.post("/groups/duo/entries", data={**form, "allow_duplicate": "1"})
        assert repeat.status_code == 303
    assert len(store.list_entries("duo", "alice")[0]) == 2
