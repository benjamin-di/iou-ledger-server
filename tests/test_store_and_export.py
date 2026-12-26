"""Tests for SQLite WAL store, exact integer money math, audit log, CLI, and iou-export/1."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from iou_ledger.cli import main as cli_main
from iou_ledger.models import (
    IouExportV1,
    format_money,
    minor_units_for,
    parse_decimal_to_minor,
)
from iou_ledger.results import ErrorCode, LedgerError
from iou_ledger.store import LedgerStore


def _make_store(tmp_path: Path) -> LedgerStore:
    return LedgerStore(
        tmp_path / "iou_ledger.db",
        tmp_path / "exports",
        cursor_secret="test-cursor-secret-0123456789abcdef",
    )


def test_exact_money_math_and_formatting() -> None:
    assert minor_units_for("EUR") == 2
    assert minor_units_for("USD") == 2
    assert minor_units_for("JPY") == 0
    assert minor_units_for("BHD") == 3

    assert parse_decimal_to_minor("123.45", "EUR") == 12345
    assert parse_decimal_to_minor("1,000.00", "USD") == 100000
    assert parse_decimal_to_minor("5000", "JPY") == 5000
    assert parse_decimal_to_minor("12.345", "BHD") == 12345

    assert format_money(12345, "EUR") == "EUR 123.45"
    assert format_money(-5000, "JPY") == "-JPY 5,000"
    assert format_money(12345, "BHD") == "BHD 12.345"

    with pytest.raises(LedgerError) as exc_info:
        parse_decimal_to_minor("10.5", "JPY")
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT

    with pytest.raises(LedgerError) as exc_info2:
        parse_decimal_to_minor("-10.00", "EUR")
    assert exc_info2.value.code == ErrorCode.INVALID_ARGUMENT


def test_store_lifecycle_reconciliation_and_zero_free_text_export(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    assert store.integrity_check() is True

    store.create_group("demo-group", "Demo Shared", export_owner_person_id="alice")
    store.add_member("demo-group", "alice", role="owner")
    store.add_member("demo-group", "bob", role="member")

    # Opening balance: bob owes alice 200.00 EUR
    e_open = store.add_entry(
        "demo-group",
        "alice",
        date="2026-11-01",
        currency="EUR",
        amount_minor=20000,
        kind="opening",
        paid_by="alice",
        description="SECRET_OPENING_TEXT",
        notes="SECRET_OPENING_NOTE",
    )
    # Expense: alice pays 100.00 EUR split 50/50
    e_exp = store.add_entry(
        "demo-group",
        "alice",
        date="2026-11-02",
        currency="EUR",
        amount_minor=10000,
        kind="expense",
        paid_by="alice",
        description="SECRET_DINNER_TEXT",
        notes="SECRET_DINNER_NOTE",
    )
    # Multi-currency expense: bob pays 3000 JPY split 50/50
    store.add_entry(
        "demo-group",
        "bob",
        date="2026-11-03",
        currency="JPY",
        amount_minor=3000,
        kind="expense",
        paid_by="bob",
        description="SECRET_RAMEN_TEXT",
    )
    # Settlement: bob pays alice 50.00 EUR
    store.add_entry(
        "demo-group",
        "bob",
        date="2026-11-04",
        currency="EUR",
        amount_minor=5000,
        kind="settlement",
        paid_by="bob",
        counterparty="alice",
        description="SECRET_WIRE_REF",
    )

    # The evidence link must never leak into the export either.
    store.edit_entry(
        "demo-group",
        e_exp.id,
        "alice",
        evidence_url="https://docs.example.test/SECRET_INVOICE_FILENAME",
    )
    store.export_group("demo-group")

    bal_alice = store.get_balances("demo-group", "alice")
    bal_bob = store.get_balances("demo-group", "bob")
    # EUR: +20000 + 5000 - 5000 = +20000 for alice, -20000 for bob
    # JPY: -1500 for alice, +1500 for bob
    assert bal_alice["balances"] == {"EUR": 20000, "JPY": -1500}
    assert bal_bob["balances"] == {"EUR": -20000, "JPY": 1500}

    # Verify atomic export files exist and conform strictly to iou-export/1
    alice_export_path = tmp_path / "exports" / "demo-group" / "alice.json"
    latest_export_path = tmp_path / "exports" / "demo-group" / "latest.json"
    bob_export_path = tmp_path / "exports" / "demo-group" / "bob.json"
    assert alice_export_path.is_file()
    assert latest_export_path.is_file()
    assert bob_export_path.is_file()

    raw_text = latest_export_path.read_text(encoding="utf-8")
    for secret in (
        "SECRET_OPENING_TEXT",
        "SECRET_OPENING_NOTE",
        "SECRET_DINNER_TEXT",
        "SECRET_DINNER_NOTE",
        "SECRET_RAMEN_TEXT",
        "SECRET_WIRE_REF",
        "SECRET_INVOICE_FILENAME",
        "description",
        "notes",
        "filename",
    ):
        assert secret not in raw_text

    parsed = json.loads(raw_text)
    assert parsed["schema"] == "iou-export/1"
    assert parsed["group_id"] == "demo-group"
    assert parsed["owner_person_id"] == "alice"
    assert parsed["history_complete"] is True
    assert parsed["balances"] == {"EUR": 20000, "JPY": -1500}
    assert parsed["minor_units"] == {"EUR": 2, "JPY": 0}
    # Validate strictly via Pydantic model
    validated = IouExportV1.model_validate(parsed)
    assert len(validated.entries) == 4

    # Soft-delete and undo update both balances and exports
    deleted = store.soft_delete_entry("demo-group", e_open.id, "alice", reason="typo")
    assert deleted.deleted is True
    after_del = json.loads(latest_export_path.read_text(encoding="utf-8"))
    assert after_del["balances"] == {"EUR": 0, "JPY": -1500}
    IouExportV1.model_validate(after_del)

    # Double delete -> conflict
    with pytest.raises(LedgerError) as del_exc:
        store.soft_delete_entry("demo-group", e_open.id, "alice")
    assert del_exc.value.code == ErrorCode.CONFLICT

    restored = store.undo_delete_entry("demo-group", e_open.id, "alice")
    assert restored.deleted is False
    after_undo = json.loads(latest_export_path.read_text(encoding="utf-8"))
    assert after_undo["balances"] == {"EUR": 20000, "JPY": -1500}
    IouExportV1.model_validate(after_undo)

    # Double undo -> conflict
    with pytest.raises(LedgerError) as undo_exc:
        store.undo_delete_entry("demo-group", e_open.id, "alice")
    assert undo_exc.value.code == ErrorCode.CONFLICT

    # Audit events are append-only (create, delete, undo_delete)
    events = store.list_events("demo-group", "alice", entry_id=e_open.id)
    assert [ev.action for ev in events] == ["create", "delete", "undo_delete"]

    # SQLite triggers block UPDATE and DELETE on entry_events
    conn = sqlite3.connect(tmp_path / "iou_ledger.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE entry_events SET action = 'tampered'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM entry_events")
    finally:
        conn.close()


def test_export_model_rejects_extra_fields_and_mismatched_balances() -> None:
    with pytest.raises(ValidationError):
        IouExportV1.model_validate(
            {
                "schema": "iou-export/1",
                "exported_at": "2026-11-30T23:59:59Z",
                "group_id": "demo-group",
                "owner_person_id": "alice",
                "history_complete": True,
                "balances": {"EUR": 100},
                "minor_units": {"EUR": 2},
                "entries": [
                    {
                        "id": "ent_1",
                        "date": "2026-11-01",
                        "currency": "EUR",
                        "minor_units": 2,
                        "amount_minor": 100,
                        "owner_delta_minor": 100,
                        "kind": "expense",
                        "deleted": False,
                        "description": "forbidden free text",
                    }
                ],
            }
        )

    with pytest.raises(ValidationError):
        IouExportV1.model_validate(
            {
                "schema": "iou-export/1",
                "exported_at": "2026-11-30T23:59:59Z",
                "group_id": "demo-group",
                "owner_person_id": "alice",
                "history_complete": True,
                "balances": {"EUR": 999},
                "minor_units": {"EUR": 2},
                "entries": [
                    {
                        "id": "ent_1",
                        "date": "2026-11-01",
                        "currency": "EUR",
                        "minor_units": 2,
                        "amount_minor": 100,
                        "owner_delta_minor": 100,
                        "kind": "expense",
                        "deleted": False,
                    }
                ],
            }
        )


def test_cursor_pagination_and_binding(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.create_group("demo-group", "Demo")
    store.add_member("demo-group", "alice")
    store.add_member("demo-group", "bob")
    for idx in range(5):
        store.add_entry(
            "demo-group",
            "alice",
            date=f"2026-11-0{idx + 1}",
            currency="EUR",
            amount_minor=1000,
            kind="expense",
        )

    page1, cur1 = store.list_entries("demo-group", "alice", limit=2)
    assert len(page1) == 2
    assert cur1 is not None

    # Cursor bound to alice cannot be used by bob
    with pytest.raises(LedgerError) as exc_info:
        store.list_entries("demo-group", "bob", limit=2, cursor=cur1)
    assert exc_info.value.code == ErrorCode.INVALID_CURSOR

    page2, cur2 = store.list_entries("demo-group", "alice", limit=2, cursor=cur1)
    assert len(page2) == 2
    assert cur2 is not None
    page3, cur3 = store.list_entries("demo-group", "alice", limit=2, cursor=cur2)
    assert len(page3) == 1
    assert cur3 is None


def test_cli_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IOU_LEDGER_DATA_DIR", str(tmp_path))
    assert cli_main(["health"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    assert (
        cli_main(["group-create", "trip-2026", "--name", "Trip 2026", "--export-owner", "alice"])
        == 0
    )
    capsys.readouterr()

    assert cli_main(["member-add", "trip-2026", "alice", "--role", "owner"]) == 0
    capsys.readouterr()
    assert cli_main(["member-add", "trip-2026", "bob"]) == 0
    capsys.readouterr()

    assert cli_main(["export", "--group", "trip-2026"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["exported"]) == 3  # alice.json, latest.json, bob.json


def test_counterparty_validation_unequal_shares_and_three_member_group(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.create_group("trio", "Trio Trip", export_owner_person_id="alice")
    store.add_member("trio", "alice", role="owner")
    store.add_member("trio", "bob")
    store.add_member("trio", "carol")

    # 1. counterparty alongside shares -> INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc1:
        store.add_entry(
            "trio",
            "alice",
            date="2026-11-10",
            currency="EUR",
            amount_minor=1000,
            kind="settlement",
            paid_by="alice",
            shares={"bob": 1000},
            counterparty="bob",
        )
    assert exc1.value.code == ErrorCode.INVALID_ARGUMENT

    # 2. counterparty with kind='expense' -> INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc2:
        store.add_entry(
            "trio",
            "alice",
            date="2026-11-10",
            currency="EUR",
            amount_minor=1000,
            kind="expense",
            paid_by="alice",
            counterparty="bob",
        )
    assert exc2.value.code == ErrorCode.INVALID_ARGUMENT

    # 3. 3-member group equal split with remainder to payer (1000 / 3 -> 334, 333, 333)
    e_eq = store.add_entry(
        "trio",
        "alice",
        date="2026-11-10",
        currency="EUR",
        amount_minor=1000,
        kind="expense",
        paid_by="alice",
    )
    assert {s.person_id: s.share_minor for s in e_eq.shares} == {
        "alice": 334,
        "bob": 333,
        "carol": 333,
    }

    # 4. 3-member settlement without counterparty or shares -> INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc3:
        store.add_entry(
            "trio",
            "bob",
            date="2026-11-11",
            currency="EUR",
            amount_minor=333,
            kind="settlement",
            paid_by="bob",
        )
    assert exc3.value.code == ErrorCode.INVALID_ARGUMENT

    # 5. 3-member settlement with explicit counterparty -> succeeds
    store.add_entry(
        "trio",
        "bob",
        date="2026-11-11",
        currency="EUR",
        amount_minor=333,
        kind="settlement",
        paid_by="bob",
        counterparty="alice",
    )

    # 6. Explicit unequal shares across 3 members
    store.add_entry(
        "trio",
        "carol",
        date="2026-11-12",
        currency="EUR",
        amount_minor=10000,
        kind="expense",
        paid_by="carol",
        shares={"alice": 5000, "bob": 3000, "carol": 2000},
    )

    bal = store.get_balances("trio", "alice")["member_balances"]
    # alice: +666 - 333 - 5000 = -4667
    # bob:   -333 + 333 - 3000 = -3000
    # carol: -333 + 8000       = +7667
    assert bal == {
        "alice": {"EUR": -4667},
        "bob": {"EUR": -3000},
        "carol": {"EUR": 7667},
    }
    assert sum(m["EUR"] for m in bal.values()) == 0


def test_concurrent_writes_and_exports_never_truncate_or_stale(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.create_group("conc", "Concurrent Group", export_owner_person_id="alice")
    store.add_member("conc", "alice", role="owner")
    store.add_member("conc", "bob")

    num_threads = 8
    per_thread = 5
    errors: list[BaseException] = []
    stop_reading = threading.Event()
    latest_path = tmp_path / "exports" / "conc" / "latest.json"

    def _writer(tid: int) -> None:
        try:
            for idx in range(per_thread):
                store.add_entry(
                    "conc",
                    "alice",
                    date="2026-11-15",
                    currency="EUR",
                    amount_minor=200,
                    kind="expense",
                    paid_by="alice",
                    description=f"t{tid}-{idx}",
                    allow_duplicate=True,
                )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def _reader() -> None:
        try:
            while not stop_reading.is_set():
                if latest_path.exists():
                    data = json.loads(latest_path.read_text(encoding="utf-8"))
                    IouExportV1.model_validate(data)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    reader = threading.Thread(target=_reader)
    writers = [threading.Thread(target=_writer, args=(i,)) for i in range(num_threads)]
    reader.start()
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    stop_reading.set()
    reader.join()

    assert errors == []
    final_export = IouExportV1.model_validate(json.loads(latest_path.read_text(encoding="utf-8")))
    expected_entries = num_threads * per_thread
    assert len(final_export.entries) == expected_entries
    assert final_export.balances == {"EUR": expected_entries * 100}
    assert store.get_balances("conc", "alice")["balances"] == {"EUR": expected_entries * 100}


def test_idempotent_schema_migration_preserves_legacy_db_and_attachments(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                export_owner_person_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE group_members (
                group_id TEXT NOT NULL,
                person_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                added_at TEXT NOT NULL,
                PRIMARY KEY (group_id, person_id)
            );
            CREATE TABLE entries (
                id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                date TEXT NOT NULL,
                currency TEXT NOT NULL,
                minor_units INTEGER NOT NULL,
                amount_minor INTEGER NOT NULL,
                kind TEXT NOT NULL,
                paid_by TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                deleted INTEGER NOT NULL DEFAULT 0,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE entry_shares (
                entry_id TEXT NOT NULL,
                person_id TEXT NOT NULL,
                share_minor INTEGER NOT NULL,
                PRIMARY KEY (entry_id, person_id)
            );
            CREATE TABLE attachments (
                id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                entry_id TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                content_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                storage_relpath TEXT NOT NULL,
                uploaded_by TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            INSERT INTO groups VALUES ('legacy', 'Legacy Group', 'alice', '2026-11-01T00:00:00Z');
            INSERT INTO group_members VALUES ('legacy', 'alice', 'owner', '2026-11-01T00:00:00Z');
            INSERT INTO group_members VALUES ('legacy', 'bob', 'member', '2026-11-01T00:00:00Z');
            INSERT INTO entries VALUES (
                'ent_legacy1', 'legacy', '2026-11-01', 'EUR', 2, 1000, 'expense',
                'alice', 'Old entry', '', 0, 'alice', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z'
            );
            INSERT INTO entry_shares VALUES ('ent_legacy1', 'alice', 500);
            INSERT INTO entry_shares VALUES ('ent_legacy1', 'bob', 500);
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Opening LedgerStore twice must migrate idempotently without dropping attachments
    store1 = LedgerStore(db_path, tmp_path / "exports")
    store2 = LedgerStore(db_path, tmp_path / "exports")
    assert store2.integrity_check() is True

    ent = store1.get_entry("legacy", "ent_legacy1", "alice")
    assert ent.flag_status is None
    assert ent.fx_pair_id is None

    conn = sqlite3.connect(db_path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(entries)").fetchall()}
        for expected in (
            "flag_status",
            "flagged_by",
            "flagged_at",
            "flag_reason",
            "flag_resolved_by",
            "flag_resolved_at",
            "flag_resolution",
            "fx_pair_id",
        ):
            assert expected in cols
        att_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='attachments'"
        ).fetchone()
        assert att_table is not None
    finally:
        conn.close()


def test_flag_resolve_and_fx_conversion_exact_math_and_export_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from decimal import Decimal

    from iou_ledger.fx import compute_cross_rate, is_rate_stale, load_fx_rates
    from iou_ledger.settings import Settings

    store = _make_store(tmp_path)
    store.create_group("fx-group", "FX Group", export_owner_person_id="alice")
    store.add_member("fx-group", "alice", role="owner")
    store.add_member("fx-group", "bob")

    # Bob owes Alice USD 100.00 (opening) and Alice owes Bob JPY 10,000 (opening)
    e_usd = store.add_entry(
        "fx-group",
        "alice",
        date="2026-11-20",
        currency="USD",
        amount_minor=10000,
        kind="opening",
        paid_by="alice",
        counterparty="bob",
        description="USD opening",
    )
    e_jpy = store.add_entry(
        "fx-group",
        "bob",
        date="2026-11-20",
        currency="JPY",
        amount_minor=10000,
        kind="opening",
        paid_by="bob",
        counterparty="alice",
        description="JPY opening",
    )

    # 1. Flagging trims to 280 chars, does not alter balances or export
    long_reason = "Q" * 350
    flagged = store.flag_entry("fx-group", e_usd.id, "bob", reason=long_reason)
    assert flagged.flag_status == "open"
    assert flagged.flagged_by == "bob"
    assert flagged.flag_reason == "Q" * 280
    assert store.get_balances("fx-group", "alice")["balances"] == {"JPY": -10000, "USD": 10000}

    # Cannot resolve a non-flagged entry
    with pytest.raises(LedgerError) as exc_not_open:
        store.resolve_flag("fx-group", e_jpy.id, "alice")
    assert exc_not_open.value.code == ErrorCode.CONFLICT

    # Resolve flag with note, then re-flag clears previous resolution
    resolved = store.resolve_flag("fx-group", e_usd.id, "alice", resolution="Confirmed wire")
    assert resolved.flag_status == "resolved"
    assert resolved.flag_resolved_by == "alice"
    assert resolved.flag_resolution == "Confirmed wire"

    reflagged = store.flag_entry("fx-group", e_usd.id, "bob", reason="One more check")
    assert reflagged.flag_status == "open"
    assert reflagged.flag_resolved_by is None
    assert reflagged.flag_resolved_at is None
    assert reflagged.flag_resolution is None

    # 2. FX conversion: USD 100.00 -> EUR at 1 USD = 0.914461 EUR -> EUR 91.45 (ROUND_HALF_UP)
    leg1, leg2 = store.convert_balance(
        "fx-group",
        "alice",
        date="2026-11-25",
        from_currency="USD",
        from_amount_minor=10000,
        to_currency="EUR",
        rate=Decimal("0.914461"),
    )
    assert leg1.fx_pair_id is not None
    assert leg1.fx_pair_id == leg2.fx_pair_id
    assert leg1.kind == "settlement" and leg2.kind == "settlement"
    assert leg1.currency == "USD" and leg1.amount_minor == 10000
    assert leg2.currency == "EUR" and leg2.amount_minor == 9145
    assert store.get_balances("fx-group", "alice")["balances"] == {
        "EUR": 9145,
        "JPY": -10000,
        "USD": 0,
    }

    # 3. 0-decimal JPY -> EUR conversion (Alice owes Bob JPY 10,000 -> debtor is alice)
    jpy_leg1, jpy_leg2 = store.convert_balance(
        "fx-group",
        "alice",
        date="2026-11-26",
        from_currency="JPY",
        from_amount_minor=10000,
        to_currency="EUR",
        rate=Decimal("0.00615"),
    )
    assert jpy_leg1.paid_by == "alice"
    assert jpy_leg2.paid_by == "bob"
    assert jpy_leg2.amount_minor == 6150  # 10,000 * 0.00615 = 61.50 EUR
    assert store.get_balances("fx-group", "alice")["balances"] == {
        "EUR": 9145 - 6150,
        "JPY": 0,
        "USD": 0,
    }

    # 4. Atomic flag, resolve, delete, and undo on FX pair
    store.flag_entry("fx-group", leg1.id, "bob", reason="Check FX rate")
    assert store.get_entry("fx-group", leg2.id, "alice").flag_status == "open"
    assert store.get_entry("fx-group", leg2.id, "alice").flag_reason == "Check FX rate"

    store.resolve_flag("fx-group", leg2.id, "alice", resolution="ECB rate")
    assert store.get_entry("fx-group", leg1.id, "alice").flag_status == "resolved"
    assert store.get_entry("fx-group", leg1.id, "alice").flag_resolution == "ECB rate"

    store.soft_delete_entry("fx-group", leg1.id, "alice")
    assert store.get_entry("fx-group", leg1.id, "alice").deleted is True
    assert store.get_entry("fx-group", leg2.id, "alice").deleted is True
    assert store.get_balances("fx-group", "alice")["balances"]["USD"] == 10000

    store.undo_delete_entry("fx-group", leg2.id, "alice")
    assert store.get_entry("fx-group", leg1.id, "alice").deleted is False
    assert store.get_entry("fx-group", leg2.id, "alice").deleted is False
    assert store.get_balances("fx-group", "alice")["balances"]["USD"] == 0

    # 5. iou-export/1 remains strictly valid and contains zero flag or fx_pair_id metadata
    latest_text = (tmp_path / "exports" / "fx-group" / "latest.json").read_text(encoding="utf-8")
    for forbidden in ("flag_status", "flag_reason", "flag_resolution", "fx_pair_id", "ECB rate"):
        assert forbidden not in latest_text
    IouExportV1.model_validate(json.loads(latest_text))

    # 6. fx-rates/1 loader, cross-rates, staleness, and Settings.from_env()
    rates_path = tmp_path / "fx-rates.json"
    rates_path.write_text(
        json.dumps(
            {
                "schema": "fx-rates/1",
                "base": "EUR",
                "as_of": "2026-11-27",
                "exported_at": "2026-11-28T00:00:00Z",
                "rates": {
                    "USD": {"rate": "1.09354", "date": "2026-11-27"},
                    "JPY": {"rate": "164.031", "date": "2026-11-18"},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_fx_rates(rates_path)
    assert loaded is not None
    usd_to_eur = compute_cross_rate(loaded, "USD", "EUR")
    assert usd_to_eur is not None
    assert usd_to_eur[0] == Decimal("1") / Decimal("1.09354")
    assert usd_to_eur[1] == "2026-11-27"
    assert is_rate_stale(usd_to_eur[1], "2026-11-28") is False

    usd_to_jpy = compute_cross_rate(loaded, "USD", "JPY")
    assert usd_to_jpy is not None
    assert usd_to_jpy[0] == Decimal("164.031") / Decimal("1.09354")
    assert usd_to_jpy[1] == "2026-11-18"
    assert is_rate_stale(usd_to_jpy[1], "2026-11-28") is True

    assert compute_cross_rate(loaded, "USD", "CHF") is None
    assert load_fx_rates(tmp_path / "missing.json") is None

    monkeypatch.setenv("IOU_LEDGER_FX_RATES_FILE", str(rates_path))
    assert Settings.from_env().fx_rates_file == rates_path
    monkeypatch.setenv("IOU_LEDGER_FX_RATES_FILE", "")
    assert Settings.from_env().fx_rates_file is None


def test_create_group_with_members_validation_and_rollback(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.upsert_person("alice", "Alice Original")
    store.create_group_with_members(
        "existing",
        "Existing Group",
        ["alice", "bob"],
        display_names={"bob": "Bob Original"},
    )

    # Duplicate group_id conflicts and rolls back without altering people
    with pytest.raises(LedgerError) as exc_dup:
        store.create_group_with_members(
            "existing",
            "Duplicate",
            ["alice", "carol"],
            display_names={"alice": "Mutated Alice", "carol": "Carol Ghost"},
        )
    assert exc_dup.value.code == ErrorCode.CONFLICT
    assert store.get_display_names(["alice", "carol"]) == {"alice": "Alice Original"}

    # < 2 distinct members rejected
    with pytest.raises(LedgerError) as exc_one:
        store.create_group_with_members("solo", "Solo", ["alice", "alice"])
    assert exc_one.value.code == ErrorCode.INVALID_ARGUMENT

    # export_owner_person_id not in members rejected
    with pytest.raises(LedgerError) as exc_owner:
        store.create_group_with_members(
            "bad-owner", "Bad Owner", ["alice", "bob"], export_owner_person_id="carol"
        )
    assert exc_owner.value.code == ErrorCode.INVALID_ARGUMENT

    # delegate actor already a member rejected
    with pytest.raises(LedgerError) as exc_act:
        store.create_group_with_members(
            "bad-del-actor",
            "Bad Del Actor",
            ["alice", "bob"],
            delegates={"alice": "bob"},
        )
    assert exc_act.value.code == ErrorCode.CONFLICT

    # delegate party not in members rejected
    with pytest.raises(LedgerError) as exc_party:
        store.create_group_with_members(
            "bad-del-party",
            "Bad Del Party",
            ["alice", "bob"],
            delegates={"carol": "household"},
        )
    assert exc_party.value.code == ErrorCode.INVALID_ARGUMENT

    # display_names for unrelated person_id rejected
    with pytest.raises(LedgerError) as exc_name:
        store.create_group_with_members(
            "bad-name-key",
            "Bad Name Key",
            ["alice", "bob"],
            display_names={"stranger": "Stranger Danger"},
        )
    assert exc_name.value.code == ErrorCode.INVALID_ARGUMENT
    assert store.get_display_names(["stranger"]) == {}


def test_refresh_stale_exports_only_rolls_over_on_month_boundary(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    store = _make_store(tmp_path)
    store.create_group_with_members(
        "quiet-group",
        "Quiet Group",
        ["alice", "bob"],
        export_owner_person_id="alice",
    )
    store.add_entry(
        "quiet-group",
        "alice",
        date="2026-11-15",
        currency="EUR",
        amount_minor=10000,
        kind="expense",
        paid_by="alice",
    )
    nov_time = datetime(2026, 11, 28, 3, 45, 0, tzinfo=timezone.utc)
    store.export_group("quiet-group", exported_at=nov_time)

    latest_path = store.export_dir / "quiet-group" / "latest.json"
    before_bytes = latest_path.read_bytes()

    # Same month (Nov 30): must NOT rewrite (avoids volatile daily churn).
    same_month = datetime(2026, 11, 30, 23, 59, 0, tzinfo=timezone.utc)
    assert store.refresh_stale_exports(now=same_month) == []
    assert latest_path.read_bytes() == before_bytes

    # Next month (Dec 1): rewrites once so downstream month-end closing advances.
    next_month = datetime(2026, 12, 1, 0, 5, 0, tzinfo=timezone.utc)
    assert store.refresh_stale_exports(now=next_month) == ["quiet-group"]
    payload = json.loads(latest_path.read_text(encoding="utf-8"))
    assert payload["exported_at"] == "2026-12-01T00:05:00Z"

    # Second check in the same new month: no-op.
    later_dec = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert store.refresh_stale_exports(now=later_dec) == []

    # Missing latest.json: recreated.
    latest_path.unlink()
    assert store.refresh_stale_exports(now=later_dec) == ["quiet-group"]
    assert latest_path.is_file()


@pytest.mark.parametrize(
    "method",
    ["get_balances", "running_balances", "balances_with_running", "statement_with_running"],
)
def test_balance_reads_are_independent_of_sql_variable_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    store = _make_store(tmp_path)
    store.create_group_with_members("demo-group", "Demo", ["alice", "bob"])
    for day in range(1, 7):
        store.add_entry(
            "demo-group",
            "alice",
            date=f"2026-01-{day:02}",
            currency="EUR",
            amount_minor=100,
            kind="expense",
        )
    read = getattr(store, method)
    expected = read("demo-group", "alice")
    connect = store._connect

    def limited_connection() -> sqlite3.Connection:
        conn = connect()
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)
        return conn

    monkeypatch.setattr(store, "_connect", limited_connection)
    assert read("demo-group", "alice") == expected


def test_balances_preserve_exact_totals_order_and_membership(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.create_group_with_members(
        "demo-group", "Demo", ["bob", "alice", "carol"], delegates={"dave": "alice"}
    )
    store.create_group_with_members("other", "Other", ["alice", "bob"])
    large = 5_000_000_000_000_000_001
    with store._connect() as conn:
        # Equal timestamps break ties by insertion order, independent of entry ID.
        conn.executemany(
            """INSERT INTO entries(id, group_id, date, currency, minor_units, amount_minor,
                                   kind, paid_by, deleted, created_by, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'expense', ?, ?, 'alice',
                       '2026-01-01T12:00:00Z', '2026-01-01T12:00:00Z')""",
            [
                ("z", "demo-group", "2026-01-02", "EUR", 3, large, "alice", 0),
                ("a", "demo-group", "2026-01-02", "EUR", 2, large, "alice", 0),
                # A historical payer must not appear among current members.
                ("first", "demo-group", "2026-01-01", "JPY", 0, 100, "former", 0),
                ("deleted", "demo-group", "2026-01-03", "USD", 2, 100, "bob", 1),
                ("outside", "other", "2026-01-01", "USD", 2, 100, "alice", 0),
            ],
        )
        conn.executemany(
            "INSERT INTO entry_shares VALUES (?, ?, ?)",
            [
                ("z", "bob", large),
                ("a", "bob", large),
                ("first", "carol", 100),
                ("deleted", "alice", 100),
                ("outside", "bob", 100),
            ],
        )

    totals = store.get_balances("demo-group", "dave")
    assert totals == {
        "group_id": "demo-group",
        "person_id": "dave",
        "acting_as": "alice",
        "balances": {"EUR": large * 2, "JPY": 0},
        "member_balances": {
            "alice": {"EUR": large * 2, "JPY": 0},
            "bob": {"EUR": -large * 2, "JPY": 0},
            "carol": {"EUR": 0, "JPY": -100},
        },
        "minor_units": {"EUR": 2, "JPY": 0},
    }
    assert list(totals["minor_units"]) == list(totals["balances"]) == ["EUR", "JPY"]
    assert list(store.running_balances("demo-group", "dave").items()) == [
        ("first", 0),
        ("z", large),
        ("a", large * 2),
    ]
    assert store.running_balances("demo-group", "bob")["a"] == -large * 2
    assert store.balances_with_running("demo-group", "dave") == (
        totals,
        store.running_balances("demo-group", "dave"),
    )
    for read in (store.get_balances, store.running_balances, store.balances_with_running):
        with pytest.raises(LedgerError) as exc:
            read("other", "dave")
        assert exc.value.code == ErrorCode.FORBIDDEN
