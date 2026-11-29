"""Tests for delegated household sub-ledger operators (group_delegates)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from iou_ledger.cli import main as cli_main
from iou_ledger.mcp_server import create_mcp, person_context
from iou_ledger.results import ErrorCode, LedgerError
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore
from iou_ledger.web import create_web_app, make_csrf_token


class _FakeAuth:
    def __init__(self, person_id: str | None, subject: str = "sub-1") -> None:
        self._person_id = person_id
        self._subject = subject

    def identity(self, request: Any) -> dict[str, Any] | None:
        if self._person_id is None:
            return None
        return {"sub": self._subject, "claims": {"person_id": self._person_id}}


def _make_store(tmp_path: Path) -> LedgerStore:
    store = LedgerStore(
        tmp_path / "ledger.db",
        tmp_path / "exports",
        tmp_path / "attachments",
        cursor_secret="test-secret-0123456789abcdef",
    )
    store.create_group(
        "household-counterparty", "Household Counterparty", export_owner_person_id="household"
    )
    store.add_member("household-counterparty", "household", display_name="Alice & Carol")
    store.add_member("household-counterparty", "bob", display_name="Bob")
    store.add_delegate("household-counterparty", "alice", "household", display_name="Alice")
    store.add_delegate("household-counterparty", "carol", "household", display_name="Carol")
    return store


def test_delegate_access_balances_audit_and_export(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    # Unauthorized user is rejected.
    with pytest.raises(LedgerError) as exc_info:
        store.require_access("household-counterparty", "eve")
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    assert not store.is_member("household-counterparty", "eve")

    # Both delegates see the group and act as 'household'.
    assert [g.id for g in store.list_groups_for_person("alice")] == ["household-counterparty"]
    assert [g.id for g in store.list_groups_for_person("carol")] == ["household-counterparty"]
    assert store.require_access("household-counterparty", "alice")[1] == "household"
    assert store.require_access("household-counterparty", "carol")[1] == "household"

    # Opening balance paid by bob, owed by household (-100.00 EUR for household).
    e1 = store.add_entry(
        "household-counterparty",
        "alice",
        date="2026-10-31",
        currency="EUR",
        amount_minor=10000,
        kind="opening",
        paid_by="bob",
        counterparty="household",
        description="Opening balance",
    )
    assert e1.created_by == "alice"

    # Carol omits paid_by -> defaults to 'household', 50/50 split -> +25.00 EUR for household.
    e2 = store.add_entry(
        "household-counterparty",
        "carol",
        date="2026-11-15",
        currency="EUR",
        amount_minor=5000,
        kind="expense",
        description="Shared dinner",
    )
    assert e2.paid_by == "household"
    assert e2.created_by == "carol"
    assert {s.person_id: s.share_minor for s in e2.shares} == {"bob": 2500, "household": 2500}

    # Both alice and carol see the exact household net balance (-75.00 EUR).
    bal_alice = store.get_balances("household-counterparty", "alice")
    bal_carol = store.get_balances("household-counterparty", "carol")
    assert bal_alice["acting_as"] == "household"
    assert bal_alice["balances"] == {"EUR": -7500}
    assert bal_carol["balances"] == {"EUR": -7500}
    assert sorted(bal_alice["member_balances"].keys()) == ["bob", "household"]

    # Audit log preserves real human actors (alice vs carol).
    events = store.list_events("household-counterparty", "alice")
    assert [ev.actor_person_id for ev in events] == ["alice", "carol"]

    # iou-export/1 snapshot exports owner_person_id='household' with zero free text.
    latest = json.loads(
        (tmp_path / "exports" / "household-counterparty" / "latest.json").read_text()
    )
    assert latest["schema"] == "iou-export/1"
    assert latest["owner_person_id"] == "household"
    assert latest["balances"] == {"EUR": -7500}
    assert [row["owner_delta_minor"] for row in latest["entries"]] == [-10000, 2500]


def test_delegate_conflict_guards_and_removal(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    # Cannot add a direct member as a delegate.
    with pytest.raises(LedgerError) as exc_info:
        store.add_delegate("household-counterparty", "bob", "household")
    assert exc_info.value.code == ErrorCode.CONFLICT

    # Cannot add an existing delegate as a direct member.
    with pytest.raises(LedgerError) as exc_info:
        store.add_member("household-counterparty", "alice")
    assert exc_info.value.code == ErrorCode.CONFLICT

    # Cannot delegate to self or non-member party.
    with pytest.raises(LedgerError) as exc_info:
        store.add_delegate("household-counterparty", "dave", "dave")
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc_info:
        store.add_delegate("household-counterparty", "dave", "nonexistent")
    assert exc_info.value.code == ErrorCode.NOT_FOUND

    # Removing delegation revokes access immediately.
    assert store.remove_delegate("household-counterparty", "carol") is True
    assert store.remove_delegate("household-counterparty", "carol") is False
    with pytest.raises(LedgerError) as exc_info:
        store.require_access("household-counterparty", "carol")
    assert exc_info.value.code == ErrorCode.FORBIDDEN


def test_delegate_web_ui_perspective_and_write(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.add_entry(
        "household-counterparty",
        "alice",
        date="2026-10-31",
        currency="EUR",
        amount_minor=10000,
        kind="opening",
        paid_by="bob",
        counterparty="household",
    )
    settings = Settings(
        data_dir=tmp_path,
        export_dir=tmp_path / "exports",
        csrf_secret="csrf-test-secret",
        allowed_hosts=("testserver", "localhost"),
    )

    # Carol (delegate) sees household balance, Acting as badge, and can post omitting paid_by.
    app = create_web_app(settings, store, auth=_FakeAuth("carol", "sub-carol"))
    client = TestClient(app)
    resp = client.get("/groups/household-counterparty")
    assert resp.status_code == 200
    assert "Acting as Alice &amp; Carol" in resp.text
    assert "-EUR 100.00" in resp.text
    assert '<option value="household" selected>' in resp.text

    csrf = make_csrf_token("csrf-test-secret", "carol", "sub-carol")
    post = client.post(
        "/groups/household-counterparty/entries",
        data={
            "csrf_token": csrf,
            "kind": "expense",
            "date": "2026-11-10",
            "currency": "EUR",
            "amount": "40.00",
            "split_mode": "equal",
            "description": "Flight",
        },
        follow_redirects=False,
    )
    assert post.status_code == 303
    bal = store.get_balances("household-counterparty", "carol")
    assert bal["balances"] == {"EUR": -8000}

    # Eve (unauthorized) gets 403.
    eve_client = TestClient(create_web_app(settings, store, auth=_FakeAuth("eve", "sub-eve")))
    assert eve_client.get("/groups/household-counterparty").status_code == 403


def test_delegate_mcp_tools_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("IOU_LEDGER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("IOU_LEDGER_EXPORT_DIR", str(tmp_path / "exports"))
    assert (
        cli_main(["group-create", "hh-demo", "--name", "HH Demo", "--export-owner", "household"])
        == 0
    )
    assert cli_main(["member-add", "hh-demo", "household", "--name", "Alice & Carol"]) == 0
    assert cli_main(["member-add", "hh-demo", "bob", "--name", "Bob"]) == 0
    assert (
        cli_main(["delegate-add", "hh-demo", "alice", "--as", "household", "--name", "Alice"]) == 0
    )
    capsys.readouterr()

    settings = Settings(data_dir=tmp_path, export_dir=tmp_path / "exports")
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    mcp = create_mcp(settings, store)

    async def _run() -> tuple[dict[str, Any], dict[str, Any]]:
        token = person_context.set("alice")
        try:
            add_res = await mcp.call_tool(
                "iou_add_entry",
                {
                    "group_id": "hh-demo",
                    "date": "2026-11-20",
                    "currency": "EUR",
                    "amount_minor": 6000,
                    "kind": "expense",
                    "description": "Transfer",
                },
            )
            list_res = await mcp.call_tool("iou_list_groups", {})
            return (
                json.loads(add_res.content[0].text),
                json.loads(list_res.content[0].text),
            )
        finally:
            person_context.reset(token)

    added, listed = asyncio.run(_run())
    assert added["ok"] is True
    assert added["acting_as"] == "household"
    assert added["entry"]["paid_by"] == "household"
    assert added["entry"]["created_by"] == "alice"
    assert added["entry"]["your_delta_minor"] == 3000
    assert listed["groups"][0]["acting_as"] == "household"
    assert listed["groups"][0]["your_balances"] == {"EUR": 3000}

    assert cli_main(["delegate-remove", "hh-demo", "alice"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["removed"] is True


def test_delegate_security_attribution_cursors_and_orphans(tmp_path: Path) -> None:
    import sqlite3

    store = _make_store(tmp_path)
    # Create a second group B where alice is NOT a member or delegate.
    store.create_group("other-group", "Other Group", export_owner_person_id="bob")
    store.add_member("other-group", "bob", display_name="Bob")
    store.add_member("other-group", "dave", display_name="Dave")
    other_entry = store.add_entry(
        "other-group",
        "bob",
        date="2026-11-01",
        currency="EUR",
        amount_minor=1000,
        kind="expense",
        description="Private",
    )
    other_att = store.add_attachment(
        "other-group",
        other_entry.id,
        "bob",
        data=b"%PDF-1.4\n%fake\n",
        original_filename="secret.pdf",
    )

    # 1. Delegate-as-party rejection (paid_by, shares, counterparty).
    with pytest.raises(LedgerError) as exc_info:
        store.add_entry(
            "household-counterparty",
            "alice",
            date="2026-11-05",
            currency="EUR",
            amount_minor=1000,
            kind="expense",
            paid_by="alice",
        )
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc_info:
        store.add_entry(
            "household-counterparty",
            "alice",
            date="2026-11-05",
            currency="EUR",
            amount_minor=1000,
            kind="expense",
            paid_by="household",
            shares={"alice": 500, "bob": 500},
        )
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc_info:
        store.add_entry(
            "household-counterparty",
            "alice",
            date="2026-11-05",
            currency="EUR",
            amount_minor=1000,
            kind="settlement",
            paid_by="bob",
            counterparty="alice",
        )
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT

    # 2. Attachment attribution & cross-group isolation.
    e1 = store.add_entry(
        "household-counterparty",
        "alice",
        date="2026-11-05",
        currency="EUR",
        amount_minor=2000,
        kind="expense",
    )
    e2 = store.add_entry(
        "household-counterparty",
        "carol",
        date="2026-11-06",
        currency="EUR",
        amount_minor=3000,
        kind="expense",
    )
    att = store.add_attachment(
        "household-counterparty",
        e1.id,
        "carol",
        data=b"%PDF-1.4\n%receipt\n",
        original_filename="receipt.pdf",
    )
    assert att.uploaded_by == "carol"
    with pytest.raises(LedgerError) as exc_info:
        store.get_entry("other-group", other_entry.id, "alice")
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    with pytest.raises(LedgerError) as exc_info:
        store.get_attachment_with_bytes("other-group", other_att.id, "alice")
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # 3. Soft-delete / undo attribution via MCP.
    settings = Settings(data_dir=tmp_path, export_dir=tmp_path / "exports")
    mcp = create_mcp(settings, store)

    async def _del_undo() -> tuple[dict[str, Any], dict[str, Any]]:
        tok = person_context.set("carol")
        try:
            d = await mcp.call_tool(
                "iou_delete_entry", {"group_id": "household-counterparty", "entry_id": e1.id}
            )
            u = await mcp.call_tool(
                "iou_undo_delete", {"group_id": "household-counterparty", "entry_id": e1.id}
            )
            return (json.loads(d.content[0].text), json.loads(u.content[0].text))
        finally:
            person_context.reset(tok)

    del_res, undo_res = asyncio.run(_del_undo())
    assert del_res["acting_as"] == "household"
    assert del_res["balances"] == {"EUR": 1500}
    assert undo_res["acting_as"] == "household"
    assert undo_res["balances"] == {"EUR": 2500}
    evs = store.list_events("household-counterparty", "alice", entry_id=e1.id)
    assert [(ev.action, ev.actor_person_id) for ev in evs] == [
        ("create", "alice"),
        ("delete", "carol"),
        ("undo_delete", "carol"),
    ]

    # 4. Co-delegate cursor isolation & revocation.
    _, cursor = store.list_entries("household-counterparty", "alice", limit=1)
    assert cursor is not None
    assert e2.id  # ensure second entry forced pagination
    with pytest.raises(LedgerError) as exc_info:
        store.list_entries("household-counterparty", "carol", limit=1, cursor=cursor)
    assert exc_info.value.code == ErrorCode.INVALID_CURSOR
    store.remove_delegate("household-counterparty", "alice")
    with pytest.raises(LedgerError) as exc_info:
        store.list_entries("household-counterparty", "alice", limit=1, cursor=cursor)
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # 5. Orphan-safety when party is removed with PRAGMA foreign_keys=OFF.
    conn = sqlite3.connect(tmp_path / "ledger.db")
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "DELETE FROM group_members WHERE group_id = ? AND person_id = ?",
            ("household-counterparty", "household"),
        )
        conn.commit()
    finally:
        conn.close()
    assert store.list_groups_for_person("carol") == []
    with pytest.raises(LedgerError) as exc_info:
        store.require_access("household-counterparty", "carol")
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # 6. Whitespace-only paid_by in web form falls back to acting_party.
    store2 = _make_store(tmp_path / "s2")
    web_settings = Settings(
        data_dir=tmp_path / "s2",
        export_dir=tmp_path / "s2" / "exports",
        csrf_secret="csrf-test-secret",
        allowed_hosts=("testserver", "localhost"),
    )
    app = create_web_app(web_settings, store2, auth=_FakeAuth("carol", "sub-carol"))
    client = TestClient(app)
    csrf = make_csrf_token("csrf-test-secret", "carol", "sub-carol")
    post = client.post(
        "/groups/household-counterparty/entries",
        data={
            "csrf_token": csrf,
            "kind": "expense",
            "date": "2026-11-11",
            "currency": "EUR",
            "amount": "1.01",
            "paid_by": "   ",
            "split_mode": "percent",
            "pct_household": "50",
            "pct_bob": "50",
            "description": "Odd cent",
        },
        follow_redirects=False,
    )
    assert post.status_code == 303
    entries, _ = store2.list_entries("household-counterparty", "carol")
    assert entries[0].paid_by == "household"
    # Payer ('household') gets odd-cent remainder (51 vs 50).
    assert {s.person_id: s.share_minor for s in entries[0].shares} == {"household": 51, "bob": 50}
