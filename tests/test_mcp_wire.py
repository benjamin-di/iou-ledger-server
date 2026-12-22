"""FastMCP wire tests: golden surface, size budget, annotations, isolation, R1 caps, and undo."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from iou_ledger.mcp_server import admin_context, create_mcp, create_mcp_http_app, person_context
from iou_ledger.results import ErrorCode, PublicErrorAction, error_envelope
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore

GOLDEN_PATH = Path(__file__).parent / "golden_tools.json"
SURFACE_BUDGET_BYTES = 13_000
ROOT_COMBINATORS = {"oneOf", "anyOf", "allOf", "not", "if"}


def _setup(tmp_path: Path, *, soft_cap: int = 50_000, hard_cap: int = 500_000):
    settings = Settings(
        data_dir=tmp_path,
        public_url="https://ledger.example.test",
        soft_cap_minor=soft_cap,
        hard_cap_minor=hard_cap,
    )
    store = LedgerStore(
        settings.db_path,
        settings.resolved_export_dir,
        cursor_secret="wire-cursor-secret",
    )
    store.create_group("group-a", "Group A", export_owner_person_id="alice")
    store.add_member("group-a", "alice", role="owner")
    store.add_member("group-a", "bob", role="member")

    store.create_group("group-b", "Group B", export_owner_person_id="bob")
    store.add_member("group-b", "bob", role="owner")
    store.add_member("group-b", "carol", role="member")

    mcp = create_mcp(settings, store)
    return settings, store, mcp


def _extract_payload(call_result: Any) -> dict[str, Any]:
    if getattr(call_result, "structured_content", None) is not None:
        return dict(call_result.structured_content)
    text = call_result.content[0].text
    return json.loads(text)


def test_all_error_codes_have_closed_self_describing_envelopes() -> None:
    valid_actions = {a.value for a in PublicErrorAction}
    for code in ErrorCode:
        env = error_envelope(code)
        assert "error" in env
        err = env["error"]
        assert err["code"] == code.value
        assert isinstance(err["retryable"], bool)
        assert err["action"] in valid_actions
        assert isinstance(err["next_step"], str) and len(err["next_step"]) > 10


@pytest.mark.asyncio
async def test_golden_tool_surface_budget_and_schema_rules(tmp_path: Path) -> None:
    _, _, mcp = _setup(tmp_path)
    async with Client(mcp) as client:
        tools = await client.list_tools()

    assert len(tools) == 14
    snap = [
        {
            "name": t.name,
            "title": getattr(t, "title", None),
            "description": t.description,
            "inputSchema": t.input_schema,
            "annotations": (
                t.annotations.model_dump(by_alias=True, exclude_none=True)
                if t.annotations
                else None
            ),
        }
        for t in tools
    ]
    serialized = json.dumps(snap, sort_keys=True)
    assert len(serialized.encode("utf-8")) < SURFACE_BUDGET_BYTES

    # Verify zero root combinators and explicit R0/R1 annotations
    read_tools = {
        "iou_status",
        "iou_list_groups",
        "iou_get_balances",
        "iou_list_entries",
        "iou_get_entry",
    }
    write_tools = {
        "iou_add_entry",
        "iou_edit_entry",
        "iou_reverse_entry",
        "iou_delete_entry",
        "iou_undo_delete",
        "iou_flag_entry",
        "iou_resolve_flag",
        "iou_convert_balance",
        "iou_create_group",
    }
    assert {t["name"] for t in snap} == read_tools | write_tools

    for item in snap:
        schema = item["inputSchema"]
        assert not (ROOT_COMBINATORS & set(schema.keys())), f"root combinator in {item['name']}"
        ann = item["annotations"]
        assert ann is not None
        if item["name"] in read_tools:
            assert ann["readOnlyHint"] is True
        else:
            assert ann["readOnlyHint"] is False
            assert ann["destructiveHint"] is False
            assert ann["idempotentHint"] is False

    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert snap == golden


@pytest.mark.asyncio
async def test_multi_user_and_cross_group_isolation(tmp_path: Path) -> None:
    _, store, mcp = _setup(tmp_path)
    bob_entry = store.add_entry(
        "group-b",
        "bob",
        date="2026-11-10",
        currency="EUR",
        amount_minor=1000,
        kind="expense",
    )

    # Unset person_context fails closed with unauthorized
    async with Client(mcp) as client:
        with pytest.raises(ToolError) as exc_info:
            await client.call_tool("iou_status", {})
        env = json.loads(str(exc_info.value))
        assert env["error"]["code"] == "unauthorized"

    # Alice sees only group-a, denied on group-b across read and write tools
    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            res = _extract_payload(await client.call_tool("iou_list_groups", {}))
            assert [g["group_id"] for g in res["groups"]] == ["group-a"]

            with pytest.raises(ToolError) as forb_exc:
                await client.call_tool("iou_get_balances", {"group_id": "group-b"})
            assert json.loads(str(forb_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as add_exc:
                await client.call_tool(
                    "iou_add_entry",
                    {
                        "group_id": "group-b",
                        "date": "2026-11-10",
                        "currency": "EUR",
                        "amount_minor": 1000,
                        "kind": "expense",
                    },
                )
            assert json.loads(str(add_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as del_exc:
                await client.call_tool(
                    "iou_delete_entry",
                    {"group_id": "group-b", "entry_id": bob_entry.id},
                )
            assert json.loads(str(del_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as undo_exc:
                await client.call_tool(
                    "iou_undo_delete",
                    {"group_id": "group-b", "entry_id": bob_entry.id},
                )
            assert json.loads(str(undo_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as flag_exc:
                await client.call_tool(
                    "iou_flag_entry",
                    {"group_id": "group-b", "entry_id": bob_entry.id, "reason": "check"},
                )
            assert json.loads(str(flag_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as res_exc:
                await client.call_tool(
                    "iou_resolve_flag",
                    {"group_id": "group-b", "entry_id": bob_entry.id},
                )
            assert json.loads(str(res_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as fx_exc:
                await client.call_tool(
                    "iou_convert_balance",
                    {
                        "group_id": "group-b",
                        "date": "2026-11-10",
                        "from_currency": "EUR",
                        "from_amount_minor": 500,
                        "to_currency": "USD",
                        "rate": "1.1",
                    },
                )
            assert json.loads(str(fx_exc.value))["error"]["code"] == "forbidden"

            with pytest.raises(ToolError) as nf_exc:
                await client.call_tool("iou_get_balances", {"group_id": "no-such-group"})
            assert json.loads(str(nf_exc.value))["error"]["code"] == "not_found"
    finally:
        person_context.reset(tok)


@pytest.mark.asyncio
async def test_r1_soft_cap_review_confirmed_readback_delete_undo_and_upload_link(
    tmp_path: Path,
) -> None:
    _, _, mcp = _setup(tmp_path, soft_cap=50_000, hard_cap=500_000)

    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            # 1. Above soft cap without confirmed=True -> requires_review (not persisted)
            rev = _extract_payload(
                await client.call_tool(
                    "iou_add_entry",
                    {
                        "group_id": "group-a",
                        "date": "2026-11-10",
                        "currency": "EUR",
                        "amount_minor": 80_000,
                        "kind": "expense",
                        "description": "Hotel booking",
                    },
                )
            )
            assert rev["ok"] is False
            assert rev["status"] == "requires_review"
            assert rev["code"] == "requires_review"
            assert rev["preview"]["amount_minor"] == 80_000

            listed = _extract_payload(
                await client.call_tool("iou_list_entries", {"group_id": "group-a"})
            )
            assert listed["entries"] == []

            # 2. Above hard cap -> over_cap error envelope
            with pytest.raises(ToolError) as cap_exc:
                await client.call_tool(
                    "iou_add_entry",
                    {
                        "group_id": "group-a",
                        "date": "2026-11-10",
                        "currency": "EUR",
                        "amount_minor": 999_999,
                        "kind": "expense",
                        "confirmed": True,
                    },
                )
            assert json.loads(str(cap_exc.value))["error"]["code"] == "over_cap"

            # 3. Repeat above soft cap with confirmed=True -> applied + read-back
            applied = _extract_payload(
                await client.call_tool(
                    "iou_add_entry",
                    {
                        "group_id": "group-a",
                        "date": "2026-11-10",
                        "currency": "EUR",
                        "amount_minor": 80_000,
                        "kind": "expense",
                        "description": "Hotel booking",
                        "confirmed": True,
                    },
                )
            )
            assert applied["ok"] is True
            assert applied["status"] == "applied"
            entry_id = applied["entry"]["id"]
            assert applied["balances"] == {"EUR": 40_000}

            # 4. Flag and resolve via MCP without altering balances
            flag_res = _extract_payload(
                await client.call_tool(
                    "iou_flag_entry",
                    {
                        "group_id": "group-a",
                        "entry_id": entry_id,
                        "reason": "Double-check hotel receipt",
                    },
                )
            )
            assert flag_res["ok"] is True
            assert flag_res["entry"]["flag_status"] == "open"
            assert flag_res["entry"]["flagged_by"] == "alice"
            assert flag_res["entry"]["flag_reason"] == "Double-check hotel receipt"

            resolve_res = _extract_payload(
                await client.call_tool(
                    "iou_resolve_flag",
                    {
                        "group_id": "group-a",
                        "entry_id": entry_id,
                        "resolution": "Verified on statement",
                    },
                )
            )
            assert resolve_res["ok"] is True
            assert resolve_res["entry"]["flag_status"] == "resolved"
            assert resolve_res["entry"]["flag_resolved_by"] == "alice"
            assert resolve_res["entry"]["flag_resolution"] == "Verified on statement"

            # List entries includes all flag + fx_pair_id fields
            listed_after = _extract_payload(
                await client.call_tool("iou_list_entries", {"group_id": "group-a"})
            )
            e0 = listed_after["entries"][0]
            for field_name in (
                "flag_status",
                "flagged_by",
                "flagged_at",
                "flag_reason",
                "flag_resolved_by",
                "flag_resolved_at",
                "flag_resolution",
                "fx_pair_id",
            ):
                assert field_name in e0
            assert e0["flag_status"] == "resolved"
            assert e0["fx_pair_id"] is None

            # 5. Soft delete + read-back
            del_res = _extract_payload(
                await client.call_tool(
                    "iou_delete_entry",
                    {"group_id": "group-a", "entry_id": entry_id, "reason": "duplicate"},
                )
            )
            assert del_res["entry"]["deleted"] is True
            assert del_res["balances"] == {}

            # 6. Undo delete + read-back
            undo_res = _extract_payload(
                await client.call_tool(
                    "iou_undo_delete", {"group_id": "group-a", "entry_id": entry_id}
                )
            )
            assert undo_res["entry"]["deleted"] is False
            assert undo_res["balances"] == {"EUR": 40_000}

            # 7. Get entry includes full audit history
            got = _extract_payload(
                await client.call_tool(
                    "iou_get_entry", {"group_id": "group-a", "entry_id": entry_id}
                )
            )
            assert [ev["action"] for ev in got["events"]] == [
                "create",
                "flag",
                "resolve_flag",
                "delete",
                "undo_delete",
            ]

            # 8. FX convert: soft-cap triggered by target amount (> 50_000)
            fx_rev = _extract_payload(
                await client.call_tool(
                    "iou_convert_balance",
                    {
                        "group_id": "group-a",
                        "date": "2026-11-12",
                        "from_currency": "EUR",
                        "from_amount_minor": 40_000,
                        "to_currency": "USD",
                        "rate": "1.5",
                    },
                )
            )
            assert fx_rev["ok"] is False
            assert fx_rev["status"] == "requires_review"
            assert fx_rev["preview"]["to_amount_minor"] == 60_000

            # Confirm FX conversion -> applied, EUR zeroed, USD +60_000
            fx_ok = _extract_payload(
                await client.call_tool(
                    "iou_convert_balance",
                    {
                        "group_id": "group-a",
                        "date": "2026-11-12",
                        "from_currency": "EUR",
                        "from_amount_minor": 40_000,
                        "to_currency": "USD",
                        "rate": "1.5",
                        "paid_by_from": "bob",
                        "counterparty": "alice",
                        "confirmed": True,
                    },
                )
            )
            assert fx_ok["ok"] is True
            assert fx_ok["status"] == "applied"
            assert fx_ok["fx_pair_id"].startswith("fx_")
            assert len(fx_ok["entries"]) == 2
            assert fx_ok["balances"] == {"EUR": 0, "USD": 60_000}

            # Deleting one FX leg atomically deletes both legs
            leg1_id = fx_ok["entries"][0]["id"]
            fx_del = _extract_payload(
                await client.call_tool(
                    "iou_delete_entry", {"group_id": "group-a", "entry_id": leg1_id}
                )
            )
            assert fx_del["balances"] == {"EUR": 40_000}
    finally:
        person_context.reset(tok)


@pytest.mark.asyncio
async def test_iou_create_group_admin_gating_and_http_header(tmp_path: Path) -> None:
    import httpx

    backend_token = "t" * 40
    settings = Settings(
        data_dir=tmp_path,
        public_url="https://ledger.example.test",
        allowed_hosts=("127.0.0.1", "localhost"),
        backend_tokens=(backend_token,),
        auth_mode="gateway",
    )
    store = LedgerStore(
        settings.db_path,
        settings.resolved_export_dir,
        cursor_secret="wire-cursor-secret",
    )
    mcp = create_mcp(settings, store)

    # 1. Direct MCP call without admin_context fails closed (FORBIDDEN)
    tok = person_context.set("alice")
    try:
        async with Client(mcp) as client:
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool(
                    "iou_create_group",
                    {
                        "group_id": "trip-2026",
                        "name": "Trip 2026",
                        "members": ["alice", "bob"],
                    },
                )
            err = json.loads(str(exc_info.value))
            assert err["error"]["code"] == ErrorCode.FORBIDDEN.value

            # Reserved group_id "new" rejected even for admin
            atok = admin_context.set(True)
            try:
                with pytest.raises(ToolError) as exc_new:
                    await client.call_tool(
                        "iou_create_group",
                        {
                            "group_id": "new",
                            "name": "Reserved",
                            "members": ["alice", "bob"],
                        },
                    )
                assert (
                    json.loads(str(exc_new.value))["error"]["code"]
                    == ErrorCode.INVALID_ARGUMENT.value
                )

                res = _extract_payload(
                    await client.call_tool(
                        "iou_create_group",
                        {
                            "group_id": "trip-2026",
                            "name": "Trip 2026",
                            "members": ["household", "carol"],
                            "delegates": {"alice": "household", "bob": "household"},
                            "export_owner_person_id": "household",
                            "display_names": {"household": "Alice & Bob", "carol": "Carol"},
                        },
                    )
                )
                assert res["ok"] is True
                assert res["group"]["group_id"] == "trip-2026"
                assert res["group"]["members"] == ["carol", "household"]
                assert res["group"]["export_owner_person_id"] == "household"
            finally:
                admin_context.reset(atok)
    finally:
        person_context.reset(tok)

    # 2. HTTP gateway mode: default trust_admin_header=False fails closed even with x-fleet-admin: true
    closed_http = create_mcp_http_app(settings, store)
    async with closed_http.app.router.lifespan_context(closed_http.app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=closed_http), base_url="http://127.0.0.1:8000"
        ) as http:
            r_closed = await http.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "authorization": f"Bearer {backend_token}",
                    "x-fleet-person": "alice",
                    "x-fleet-admin": "true",
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "iou_create_group",
                        "arguments": {
                            "group_id": "spoofed-grp",
                            "name": "Spoofed",
                            "members": ["alice", "bob"],
                        },
                    },
                },
            )
            assert r_closed.status_code == 200
            assert ErrorCode.FORBIDDEN.value in r_closed.text
            assert not any(g.id == "spoofed-grp" for g in store.list_groups_for_person("alice"))

    # 3. HTTP gateway mode with explicit trust_admin_header=True
    trusted_settings = Settings(
        data_dir=tmp_path,
        public_url="https://ledger.example.test",
        allowed_hosts=("127.0.0.1", "localhost"),
        backend_tokens=(backend_token,),
        auth_mode="gateway",
        trust_admin_header=True,
    )
    http_app = create_mcp_http_app(trusted_settings, store)
    async with http_app.app.router.lifespan_context(http_app.app):
        transport = httpx.ASGITransport(app=http_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as http:
            r_dup = await http.post(
                "/mcp",
                headers=[
                    ("host", "127.0.0.1:8000"),
                    ("authorization", f"Bearer {backend_token}"),
                    ("x-fleet-person", "alice"),
                    ("x-fleet-admin", "false"),
                    ("x-fleet-admin", "true"),
                ],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert r_dup.status_code == 400

            # Non-admin (absent or non-"true" x-fleet-admin values) fails closed and does not persist
            for bad_val in ("", "false", "1", "false, true"):
                headers = {
                    "host": "127.0.0.1:8000",
                    "authorization": f"Bearer {backend_token}",
                    "x-fleet-person": "alice",
                    "accept": "application/json, text/event-stream",
                }
                if bad_val:
                    headers["x-fleet-admin"] = bad_val
                r_non_admin = await http.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "iou_create_group",
                            "arguments": {
                                "group_id": "denied-grp",
                                "name": "Denied",
                                "members": ["alice", "bob"],
                            },
                        },
                    },
                )
                assert r_non_admin.status_code == 200
                assert ErrorCode.FORBIDDEN.value in r_non_admin.text
            assert not any(g.id == "denied-grp" for g in store.list_groups_for_person("alice"))

            # Admin (x-fleet-admin: true) succeeds
            r_admin = await http.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "authorization": f"Bearer {backend_token}",
                    "x-fleet-person": "alice",
                    "x-fleet-admin": "true",
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "iou_create_group",
                        "arguments": {
                            "group_id": "http-grp",
                            "name": "HTTP Group",
                            "members": ["alice", "bob"],
                        },
                    },
                },
            )
            assert r_admin.status_code == 200
            assert "http-grp" in r_admin.text
            assert store.get_group("http-grp").name == "HTTP Group"

    # 4. Standalone mode: gated by admin_persons only (spoofed x-fleet-admin header ignored)
    standalone_settings = Settings(
        data_dir=tmp_path / "standalone",
        public_url="https://ledger.example.test",
        allowed_hosts=("127.0.0.1", "localhost"),
        auth_mode="standalone",
        trust_admin_header=True,
        admin_persons=("alice",),
    )
    standalone_store = LedgerStore(
        standalone_settings.db_path,
        standalone_settings.resolved_export_dir,
    )
    alice_tok = "a" * 40
    bob_tok = "b" * 40
    standalone_store.set_standalone_token("alice", alice_tok)
    standalone_store.set_standalone_token("bob", bob_tok)
    standalone_app = create_mcp_http_app(standalone_settings, standalone_store)
    async with standalone_app.app.router.lifespan_context(standalone_app.app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=standalone_app), base_url="http://127.0.0.1:8000"
        ) as http:
            r_bob = await http.post(
                "/users/bob/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "authorization": f"Bearer {bob_tok}",
                    "x-fleet-admin": "true",
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "iou_create_group",
                        "arguments": {
                            "group_id": "bob-denied",
                            "name": "Bob Denied",
                            "members": ["alice", "bob"],
                        },
                    },
                },
            )
            assert r_bob.status_code == 200
            assert ErrorCode.FORBIDDEN.value in r_bob.text
            assert not any(
                g.id == "bob-denied" for g in standalone_store.list_groups_for_person("bob")
            )

            r_alice = await http.post(
                "/users/alice/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "authorization": f"Bearer {alice_tok}",
                    "accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "iou_create_group",
                        "arguments": {
                            "group_id": "alice-ok",
                            "name": "Alice OK",
                            "members": ["alice", "bob"],
                        },
                    },
                },
            )
            assert r_alice.status_code == 200
            assert standalone_store.get_group("alice-ok").name == "Alice OK"
