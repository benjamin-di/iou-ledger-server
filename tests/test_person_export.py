"""Tests for iou-person/1 per-person snapshots, direct-member boundary, and refresh recovery."""

from __future__ import annotations

import gc
import json
import os
import shutil
import stat
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest
from pydantic import ValidationError

from iou_ledger import store as store_module
from iou_ledger.cli import _open_store
from iou_ledger.models import (
    IouExportV1,
    IouPersonExportV1,
    PersonExportEntry,
    PersonExportGroup,
)
from iou_ledger.results import LedgerError
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore


def _make_store(
    tmp_path: Path,
    *,
    people_export_dir: Path | None = None,
    shared_party_id: str | None = None,
) -> LedgerStore:
    return LedgerStore(
        tmp_path / "iou_ledger.db",
        tmp_path / "exports",
        people_export_dir=people_export_dir,
        shared_party_id=shared_party_id,
        cursor_secret="test-cursor-secret-0123456789abcdef",
    )


def test_settings_and_cli_people_export_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IOU_LEDGER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("IOU_LEDGER_PEOPLE_EXPORT_DIR", raising=False)
    monkeypatch.setenv("IOU_LEDGER_SHARED_PARTY", "household:Household:alice,bob")

    settings = Settings.from_env()
    assert settings.people_export_dir is None
    assert settings.resolved_people_export_dir == tmp_path / "data" / "people"
    assert settings.resolved_export_dir not in settings.resolved_people_export_dir.parents

    store = _open_store(settings)
    assert store.people_export_dir == tmp_path / "data" / "people"
    assert store.people_export_dir.is_dir()
    assert store.shared_party_id == "household"

    custom_people = tmp_path / "mounted-people"
    monkeypatch.setenv("IOU_LEDGER_PEOPLE_EXPORT_DIR", str(custom_people))
    custom_settings = Settings.from_env()
    assert custom_settings.people_export_dir == custom_people
    assert custom_settings.resolved_people_export_dir == custom_people

    custom_store = _open_store(custom_settings)
    assert custom_store.people_export_dir == custom_people
    assert custom_people.is_dir()


def test_person_export_schema_zero_free_text_and_iou_export_unchanged(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.create_group_with_members(
        "beta-group",
        "Beta Trips",
        ["alice", "bob"],
        export_owner_person_id="alice",
    )
    store.create_group_with_members(
        "alpha-group",
        "Alpha Loans",
        ["alice", "charlie"],
    )

    # Loan entry (stored as opening + loan=True; iou-person/1 uses kind='loan')
    e_loan = store.add_entry(
        "alpha-group",
        "alice",
        date="2026-11-01",
        currency="EUR",
        amount_minor=50_000,
        kind="loan",
        paid_by="alice",
        counterparty="charlie",
        description="SECRET_LOAN_DESC",
        notes="SECRET_LOAN_NOTE",
    )
    # Reversal of an expense in beta-group (populates reverses_entry_id)
    e_exp = store.add_entry(
        "beta-group",
        "alice",
        date="2026-11-02",
        currency="EUR",
        amount_minor=20_000,
        kind="expense",
        paid_by="alice",
        description="SECRET_EXPENSE_DESC",
        notes="SECRET_EXPENSE_NOTE",
    )
    store.edit_entry(
        "beta-group",
        e_exp.id,
        "alice",
        evidence_url="https://docs.example.test/SECRET_RECEIPT_LINK",
    )
    store.flag_entry("beta-group", e_exp.id, "bob", reason="SECRET_FLAG_REASON")
    e_rev = store.reverse_entry(
        "beta-group",
        e_exp.id,
        "alice",
        date="2026-11-03",
        reason="SECRET_REVERSAL_REASON",
    )
    # FX conversion pair (populates fx_pair_id)
    store.add_entry(
        "beta-group",
        "alice",
        date="2026-11-04",
        currency="USD",
        amount_minor=10_000,
        kind="expense",
        paid_by="alice",
        description="SECRET_USD_DESC",
    )
    fx_leg1, fx_leg2 = store.convert_balance(
        "beta-group",
        "alice",
        date="2026-11-05",
        from_currency="USD",
        from_amount_minor=5_000,
        to_currency="EUR",
        rate=Decimal("0.90"),
    )

    fixed_time = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
    store.export_group("alpha-group", exported_at=fixed_time)
    store.export_group("beta-group", exported_at=fixed_time)

    # 1. Verify alice.json conforms strictly to iou-person/1 and contains both groups sorted
    alice_path = store.people_export_dir / "alice.json"
    assert alice_path.is_file()
    raw_alice = alice_path.read_text(encoding="utf-8")

    # Zero free text & no other member IDs or forbidden metadata keys
    for forbidden in (
        "SECRET_LOAN_DESC",
        "SECRET_LOAN_NOTE",
        "SECRET_EXPENSE_DESC",
        "SECRET_EXPENSE_NOTE",
        "SECRET_RECEIPT_LINK",
        "SECRET_FLAG_REASON",
        "SECRET_REVERSAL_REASON",
        "SECRET_USD_DESC",
        "description",
        "notes",
        "evidence_url",
        "flag_reason",
        "paid_by",
        "created_by",
        "bob",
        "charlie",
    ):
        assert forbidden not in raw_alice

    parsed = json.loads(raw_alice)
    assert parsed["schema"] == "iou-person/1"
    assert parsed["person_id"] == "alice"
    assert parsed["exported_at"] == "2026-11-20T12:00:00Z"
    validated = IouPersonExportV1.model_validate(parsed)

    assert [g.group_id for g in validated.groups] == ["alpha-group", "beta-group"]
    alpha, beta = validated.groups
    assert alpha.group_name == "Alpha Loans"
    assert alpha.balances == {"EUR": 50_000}
    assert alpha.minor_units == {"EUR": 2}
    assert len(alpha.entries) == 1
    assert alpha.entries[0].id == e_loan.id
    assert alpha.entries[0].kind == "loan"
    assert alpha.entries[0].owner_delta_minor == 50_000
    assert alpha.entries[0].reverses_entry_id is None
    assert alpha.entries[0].fx_pair_id is None

    assert beta.group_name == "Beta Trips"
    assert beta.balances == {"EUR": 4_500, "USD": 0}
    assert beta.minor_units == {"EUR": 2, "USD": 2}
    by_id = {e.id: e for e in beta.entries}
    assert by_id[e_rev.id].reverses_entry_id == e_exp.id
    assert fx_leg1.fx_pair_id is not None
    assert by_id[fx_leg1.id].fx_pair_id == fx_leg1.fx_pair_id
    assert by_id[fx_leg2.id].fx_pair_id == fx_leg1.fx_pair_id

    # 2. Verify iou-export/1 matches an independent fixed wire fixture byte-for-byte
    alpha_alice = (store.export_dir / "alpha-group" / "alice.json").read_text(encoding="utf-8")
    expected_alpha_alice = (
        "{\n"
        '  "schema": "iou-export/1",\n'
        '  "exported_at": "2026-11-20T12:00:00Z",\n'
        '  "group_id": "alpha-group",\n'
        '  "owner_person_id": "alice",\n'
        '  "history_complete": true,\n'
        '  "balances": {\n'
        '    "EUR": 50000\n'
        "  },\n"
        '  "minor_units": {\n'
        '    "EUR": 2\n'
        "  },\n"
        '  "entries": [\n'
        "    {\n"
        f'      "id": "{e_loan.id}",\n'
        '      "date": "2026-11-01",\n'
        '      "currency": "EUR",\n'
        '      "minor_units": 2,\n'
        '      "amount_minor": 50000,\n'
        '      "owner_delta_minor": 50000,\n'
        '      "kind": "opening",\n'
        '      "deleted": false\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )
    assert alpha_alice == expected_alpha_alice
    latest_path = store.export_dir / "beta-group" / "latest.json"
    latest_text = latest_path.read_text(encoding="utf-8")
    for person_only in ("fx_pair_id", "reverses_entry_id", "group_name", '"loan"'):
        assert person_only not in latest_text
    IouExportV1.model_validate(json.loads(latest_text))


def test_direct_member_privacy_boundary_for_delegates_and_shared_party(tmp_path: Path) -> None:
    store = _make_store(tmp_path, shared_party_id="household")

    # Delegated shared-party group: household (delegated to alice & bob) + direct member charlie
    store.create_group_with_members(
        "shared-bills",
        "Shared Bills",
        ["household", "charlie"],
        delegates={"alice": "household", "bob": "household"},
        export_owner_person_id="household",
    )
    store.add_entry(
        "shared-bills",
        "alice",  # acting as household
        date="2026-11-10",
        currency="EUR",
        amount_minor=10_000,
        kind="expense",
        paid_by="household",
    )

    # Alice also has her own direct group with dan
    store.create_group_with_members(
        "alice-dan",
        "Alice and Dan",
        ["alice", "dan"],
    )
    store.add_entry(
        "alice-dan",
        "alice",
        date="2026-11-11",
        currency="EUR",
        amount_minor=4_000,
        kind="expense",
        paid_by="alice",
    )

    # household.json must NEVER be written under people/
    assert not (store.people_export_dir / "household.json").exists()
    # bob has no direct groups at all -> bob.json must NOT exist
    assert not (store.people_export_dir / "bob.json").exists()

    # charlie IS a direct member of shared-bills -> charlie.json has shared-bills
    charlie_snap = IouPersonExportV1.model_validate(
        json.loads((store.people_export_dir / "charlie.json").read_text(encoding="utf-8"))
    )
    assert [g.group_id for g in charlie_snap.groups] == ["shared-bills"]
    assert charlie_snap.groups[0].balances == {"EUR": -5_000}

    # alice has ONLY alice-dan, NEVER shared-bills (where she is only a delegate)
    alice_snap = IouPersonExportV1.model_validate(
        json.loads((store.people_export_dir / "alice.json").read_text(encoding="utf-8"))
    )
    assert [g.group_id for g in alice_snap.groups] == ["alice-dan"]
    assert alice_snap.groups[0].balances == {"EUR": 2_000}

    # dan has alice-dan
    dan_snap = IouPersonExportV1.model_validate(
        json.loads((store.people_export_dir / "dan.json").read_text(encoding="utf-8"))
    )
    assert [g.group_id for g in dan_snap.groups] == ["alice-dan"]

    # Adding a delegate to an existing party immediately prunes that party's people file
    store2 = _make_store(tmp_path / "dynamic")
    store2.create_group_with_members("house-trip", "House Trip", ["pool", "charlie"])
    assert (store2.people_export_dir / "pool.json").is_file()
    store2.add_delegate("house-trip", "alice", "pool")
    assert not (store2.people_export_dir / "pool.json").exists()
    assert not (store2.people_export_dir / "alice.json").exists()
    assert (store2.people_export_dir / "charlie.json").is_file()

    # Removing the last delegate restores pool.json
    assert store2.remove_delegate("house-trip", "alice") is True
    assert (store2.people_export_dir / "pool.json").is_file()

    # Per-group delegation: delegating a party in one group does not hide their direct membership in another
    store2.create_group_with_members("pool-direct", "Direct Group", ["pool", "dan"])
    store2.add_delegate("house-trip", "alice", "pool")
    pool_snap = IouPersonExportV1.model_validate(
        json.loads((store2.people_export_dir / "pool.json").read_text(encoding="utf-8"))
    )
    assert [g.group_id for g in pool_snap.groups] == ["pool-direct"]


def test_stale_cleanup_refresh_recovery_and_write_safety(tmp_path: Path) -> None:
    # Empty ledger still creates people_export_dir on startup and refresh
    empty_store = _make_store(tmp_path / "empty")
    assert empty_store.people_export_dir.is_dir()
    shutil.rmtree(empty_store.people_export_dir)
    assert not empty_store.people_export_dir.exists()
    assert empty_store.refresh_stale_exports() == []
    assert empty_store.people_export_dir.is_dir()

    store = _make_store(tmp_path / "active")
    store.create_group_with_members("duo", "Duo", ["alice", "bob"], export_owner_person_id="alice")
    store.add_entry(
        "duo",
        "alice",
        date="2026-11-10",
        currency="EUR",
        amount_minor=10_000,
        kind="expense",
        paid_by="alice",
    )

    nov = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)
    store.export_group("duo", exported_at=nov)
    alice_file = store.people_export_dir / "alice.json"
    before_bytes = alice_file.read_bytes()

    # Plant a stale person file, a dotfile, and a non-json file
    stale_file = store.people_export_dir / "ghost.json"
    stale_file.write_text('{"stale": true}\n', encoding="utf-8")
    dot_file = store.people_export_dir / ".keep"
    dot_file.write_text("ok", encoding="utf-8")
    note_file = store.people_export_dir / "README.txt"
    note_file.write_text("ok", encoding="utf-8")

    # Same month: alice.json unchanged, ghost.json pruned, dotfiles/non-json preserved
    same_month = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    assert store.refresh_stale_exports(now=same_month) == []
    assert alice_file.read_bytes() == before_bytes
    assert not stale_file.exists()
    assert dot_file.is_file()
    assert note_file.is_file()

    # Corrupt alice.json while exports/ is current -> refresh heals alice.json
    alice_file.write_text("{not valid json", encoding="utf-8")
    store.refresh_stale_exports(now=same_month)
    healed = IouPersonExportV1.model_validate(json.loads(alice_file.read_text(encoding="utf-8")))
    assert healed.groups[0].balances == {"EUR": 5_000}

    # Missing alice.json while exports/ is current -> refresh recreates alice.json
    alice_file.unlink()
    store.refresh_stale_exports(now=same_month)
    assert alice_file.is_file()

    # Old month alice.json while exports/ is current -> refresh rolls exported_at forward
    dec = datetime(2026, 12, 2, 8, 0, 0, tzinfo=timezone.utc)
    store.refresh_stale_exports(now=dec)
    dec_payload = json.loads(alice_file.read_text(encoding="utf-8"))
    assert dec_payload["exported_at"] == "2026-12-02T08:00:00Z"

    # Write-safety invariant: failing people export after commit must NOT fail the write
    with mock.patch.object(
        store_module, "write_people_exports", side_effect=OSError("people volume full")
    ):
        entry = store.add_entry(
            "duo",
            "alice",
            date="2026-12-03",
            currency="EUR",
            amount_minor=2_000,
            kind="expense",
            paid_by="alice",
        )
    assert entry.id
    # Ledger committed (+6000 EUR), people file still stale (+5000 EUR)
    assert store.get_balances("duo", "alice")["balances"] == {"EUR": 6_000}
    assert json.loads(alice_file.read_text(encoding="utf-8"))["groups"][0]["balances"] == {
        "EUR": 5_000
    }
    # Next refresh heals people/alice.json
    store.refresh_stale_exports(now=dec)
    assert json.loads(alice_file.read_text(encoding="utf-8"))["groups"][0]["balances"] == {
        "EUR": 6_000
    }


def test_person_export_model_validation_invariants() -> None:
    entry = PersonExportEntry(
        id="ent_1",
        date="2026-11-10",
        currency="EUR",
        minor_units=2,
        amount_minor=1000,
        owner_delta_minor=500,
        kind="expense",
        deleted=False,
    )
    # Extra field rejected
    with pytest.raises(ValidationError):
        PersonExportEntry.model_validate({**entry.model_dump(), "description": "leak"})

    # Balance mismatch rejected
    with pytest.raises(ValidationError):
        PersonExportGroup(
            group_id="demo",
            group_name="Demo",
            balances={"EUR": 999},
            minor_units={"EUR": 2},
            entries=[entry],
        )

    # Bad exported_at rejected
    group = PersonExportGroup(
        group_id="demo",
        group_name="Demo",
        balances={"EUR": 500},
        minor_units={"EUR": 2},
        entries=[entry],
    )
    with pytest.raises(ValidationError):
        IouPersonExportV1(
            schema="iou-person/1",
            exported_at="2026-11-10T10:00:00+08:00",
            person_id="alice",
            groups=[group],
        )

    # Unsorted groups rejected
    group_b = PersonExportGroup(
        group_id="beta",
        group_name="Beta",
        balances={},
        minor_units={},
        entries=[],
    )
    group_a = PersonExportGroup(
        group_id="alpha",
        group_name="Alpha",
        balances={},
        minor_units={},
        entries=[],
    )
    with pytest.raises(ValidationError):
        IouPersonExportV1(
            schema="iou-person/1",
            exported_at="2026-11-10T10:00:00Z",
            person_id="alice",
            groups=[group_b, group_a],
        )

    # Control and bidi format characters rejected in group_name
    for bad_name in ("Demo\nLine", "Demo\r\n", "Demo\u202eName", "  Demo  ", "x" * 121):
        with pytest.raises(ValidationError):
            PersonExportGroup(
                group_id="demo",
                group_name=bad_name,
                balances={},
                minor_units={},
                entries=[],
            )


def test_review_hardening_locking_fail_closed_reassignment_sanitization_and_isolation(
    tmp_path: Path,
) -> None:
    import threading

    # 1. Filesystem isolation: refuse overlapping export_dir, data_dir, or symlink
    with pytest.raises(ValueError, match="separate from export_dir"):
        LedgerStore(
            tmp_path / "iso" / "iou_ledger.db",
            tmp_path / "iso" / "exports",
            people_export_dir=tmp_path / "iso" / "exports",
        )
    with pytest.raises(ValueError, match="separate from export_dir"):
        LedgerStore(
            tmp_path / "iso" / "iou_ledger.db",
            tmp_path / "iso" / "exports",
            people_export_dir=tmp_path / "iso" / "exports" / "people",
        )
    with pytest.raises(ValueError, match="separate from data_dir"):
        LedgerStore(
            tmp_path / "iso" / "iou_ledger.db",
            tmp_path / "other_exports",
            people_export_dir=tmp_path / "iso",
        )
    link_target = tmp_path / "iso" / "real-people"
    link_target.mkdir(parents=True, exist_ok=True)
    link_path = tmp_path / "iso" / "people-link"
    link_path.symlink_to(link_target)
    with pytest.raises(ValueError, match="symlink"):
        LedgerStore(
            tmp_path / "iso" / "iou_ledger.db",
            tmp_path / "iso" / "exports",
            people_export_dir=link_path,
        )

    # 2. Existing 0o755 people_export_dir is tightened to 0o700 on init and export,
    # and post-init symlink replacement fails closed at runtime.
    perm_base = tmp_path / "perm"
    pre_people = perm_base / "people"
    pre_people.mkdir(parents=True)
    pre_people.chmod(0o755)
    assert stat.S_IMODE(pre_people.stat().st_mode) == 0o755
    store_perm = _make_store(perm_base)
    assert stat.S_IMODE(pre_people.stat().st_mode) == 0o700
    pre_people.chmod(0o755)
    store_perm.create_group_with_members("g-perm", "Perm", ["alice", "bob"])
    assert stat.S_IMODE(pre_people.stat().st_mode) == 0o700
    # Replace people_export_dir with a symlink after init -> runtime operations fail closed
    alt_dir = tmp_path / "alt-target"
    alt_dir.mkdir()
    for p in list(pre_people.iterdir()):
        p.unlink()
    pre_people.rmdir()
    pre_people.symlink_to(alt_dir)
    with pytest.raises(LedgerError, match="symlink"):
        store_perm.export_people()
    with pytest.raises(LedgerError, match="symlink"):
        store_perm.add_delegate("g-perm", "carol", "alice")
    # Delegation did NOT commit because lock/dir validation failed closed
    assert store_perm.list_delegates("g-perm") == []

    # 3. Control and bidi characters in group_name are sanitized on export
    store_san = _make_store(tmp_path / "san")
    store_san.create_group_with_members("clean-group", "Trip\n\t\u202e  Name", ["alice", "bob"])
    snap = IouPersonExportV1.model_validate(
        json.loads((store_san.people_export_dir / "alice.json").read_text(encoding="utf-8"))
    )
    assert snap.groups[0].group_name == "Trip Name"

    # 4. Fail-closed on failed delegation revocation:
    # (a) unlink failure rolls back delegation and raises (no silent commit with stale snapshot)
    store_rb = _make_store(tmp_path / "rollback")
    store_rb.create_group_with_members("g-del", "Delegated", ["pool", "charlie"])
    pool_rb = store_rb.people_export_dir / "pool.json"
    assert pool_rb.is_file()
    with (
        mock.patch.object(
            store_module, "unlink_person_export", side_effect=OSError("permission denied")
        ),
        pytest.raises(OSError, match="permission denied"),
    ):
        store_rb.add_delegate("g-del", "alice", "pool")
    assert store_rb.list_delegates("g-del") == []
    assert pool_rb.is_file()

    # (b) lock failure rolls back / prevents delegation commit and raises
    with (
        mock.patch.object(
            store_module, "people_export_lock", side_effect=OSError("lock unavailable")
        ),
        pytest.raises(OSError, match="lock unavailable"),
    ):
        store_rb.add_delegate("g-del", "alice", "pool")
    assert store_rb.list_delegates("g-del") == []

    # (c) rewrite failure AFTER fail-closed unlink keeps committed write safe with no stale leak
    store_fc = _make_store(tmp_path / "failclosed")
    store_fc.create_group_with_members("g-del", "Delegated", ["pool", "charlie"])
    store_fc.create_group_with_members("g-dir", "Direct", ["pool", "dan"])
    pool_file = store_fc.people_export_dir / "pool.json"
    assert pool_file.is_file()
    with mock.patch.object(store_module, "write_people_exports", side_effect=OSError("disk full")):
        store_fc.add_delegate("g-del", "alice", "pool")
    # Fail-closed: neither g-del nor stale file remains published after failed rewrite
    assert not pool_file.exists()
    assert len(store_fc.list_delegates("g-del")) == 1
    # Refresh repairs pool.json with only the remaining direct group g-dir
    store_fc.refresh_stale_exports()
    repaired = IouPersonExportV1.model_validate(json.loads(pool_file.read_text(encoding="utf-8")))
    assert [g.group_id for g in repaired.groups] == ["g-dir"]

    # 5. Delegate reassignment updates both former and new party immediately
    store_re = _make_store(tmp_path / "reassign")
    store_re.create_group_with_members("g-move", "Move", ["party-a", "party-b", "charlie"])
    store_re.add_delegate("g-move", "alice", "party-a")
    assert not (store_re.people_export_dir / "party-a.json").exists()
    assert (store_re.people_export_dir / "party-b.json").is_file()
    store_re.add_delegate("g-move", "alice", "party-b")
    assert (store_re.people_export_dir / "party-a.json").is_file()
    assert not (store_re.people_export_dir / "party-b.json").exists()

    # 6. Cross-instance serialization: pause store_a AFTER reading pre-delegation DB state
    # while holding people_export_lock; store_b.add_delegate must block before committing
    # until store_a finishes, then commit and unlink pool.json (fails immediately if lock is no-op).
    base = tmp_path / "race"
    store_a = _make_store(base)
    store_b = _make_store(base)
    store_a.create_group_with_members("g-race", "Race", ["pool", "charlie"])
    assert (store_a.people_export_dir / "pool.json").is_file()

    entered = threading.Event()
    release = threading.Event()
    original_write_people = store_module.write_people_exports
    paused_once = False

    def slow_write_people(*args, **kwargs):
        nonlocal paused_once
        if not paused_once:
            paused_once = True
            entered.set()
            release.wait(timeout=5.0)
        return original_write_people(*args, **kwargs)

    t_export = threading.Thread(target=store_a.export_group, args=("g-race",))
    t_delegate = threading.Thread(target=store_b.add_delegate, args=("g-race", "alice", "pool"))
    with mock.patch.object(store_module, "write_people_exports", side_effect=slow_write_people):
        t_export.start()
        assert entered.wait(timeout=5.0)
        # store_a has already read pre-delegation DB state and holds people_export_lock.
        # Start store_b.add_delegate; it must wait on the lock before committing to SQLite.
        t_delegate.start()
        t_delegate.join(timeout=0.15)
        assert t_delegate.is_alive(), "add_delegate must block on people_export_lock"
        assert store_b.list_delegates("g-race") == []
        release.set()
        t_export.join(timeout=5.0)
        t_delegate.join(timeout=5.0)

    assert not t_export.is_alive()
    assert not t_delegate.is_alive()
    assert len(store_b.list_delegates("g-race")) == 1
    assert not (store_a.people_export_dir / "pool.json").exists()

    # 7. Directory identity stays pinned via dir_fd throughout publication and revocation:
    # swapping people_export_dir to a symlink mid-operation cannot redirect unlink or writes.
    pin_base = tmp_path / "dirfd-pin"
    store_pin = _make_store(pin_base)
    store_pin.create_group_with_members("g-pin", "Pinned", ["pool", "charlie"])
    store_pin.create_group_with_members("g-keep", "Keep", ["pool", "dan"])
    moved_people = pin_base / "people-moved"
    decoy_people = pin_base / "decoy"
    decoy_people.mkdir()
    decoy_pool = decoy_people / "pool.json"
    decoy_pool.write_text('{"decoy": true}\n', encoding="utf-8")

    original_unlink = store_module.unlink_person_export

    def swap_dir_before_unlink(people_dir, person_id, *, dir_fd=None):
        assert dir_fd is not None
        people_dir.rename(moved_people)
        people_dir.symlink_to(decoy_people)
        return original_unlink(people_dir, person_id, dir_fd=dir_fd)

    with mock.patch.object(
        store_module, "unlink_person_export", side_effect=swap_dir_before_unlink
    ):
        store_pin.add_delegate("g-pin", "alice", "pool")

    # Revocation and rewrite stayed pinned to the original directory inode (now moved_people)
    # and never touched decoy_people.
    assert decoy_pool.read_text(encoding="utf-8") == '{"decoy": true}\n'
    assert sorted(p.name for p in decoy_people.iterdir()) == ["pool.json"]
    pinned_pool = IouPersonExportV1.model_validate(
        json.loads((moved_people / "pool.json").read_text(encoding="utf-8"))
    )
    assert [g.group_id for g in pinned_pool.groups] == ["g-keep"]

    # 8. Repeated failed reads (e.g. directory at alice.json) and os.fdopen failures leak zero fds.
    fd_base = tmp_path / "fd-leak"
    store_fd = _make_store(fd_base)
    store_fd.create_group_with_members("g-fd", "FD Check", ["alice", "bob"])
    alice_path = store_fd.people_export_dir / "alice.json"
    alice_path.unlink()
    alice_path.mkdir()

    def _open_fd_count() -> int:
        return len(os.listdir("/proc/self/fd"))

    # Warm once so any one-time runtime fds are settled, then repeat failed refreshes and fdopen errors.
    store_fd.refresh_stale_exports()
    gc.collect()
    baseline_fds = _open_fd_count()
    for _ in range(10):
        store_fd.refresh_stale_exports()
    gc.collect()
    assert _open_fd_count() == baseline_fds

    with mock.patch("os.fdopen", side_effect=OSError("fdopen failed")):
        for _ in range(5):
            with pytest.raises(OSError, match="fdopen failed"):
                store_fd.export_people()
    gc.collect()
    assert _open_fd_count() == baseline_fds
