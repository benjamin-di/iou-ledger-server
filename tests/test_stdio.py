"""Exercise the installed stdio command against a real standalone HTTP server."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from starlette.responses import RedirectResponse

from iou_ledger.cli import main
from iou_ledger.mcp_server import SERVER_INSTRUCTIONS, create_mcp_http_app
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore

TOKEN = "a" * 32
COMMAND = ["-m", "iou_ledger.cli", "serve-mcp", "--stdio"]


@asynccontextmanager
async def _serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("HTTP server exited before startup")
                    await asyncio.sleep(0.01)
            yield sock.getsockname()[1]
        finally:
            server.should_exit = True
            await task


def _client(tmp_path: Path, port: int, *args: str) -> Client:
    return Client(
        StdioTransport(
            command=sys.executable,
            args=[*COMMAND, *args],
            env={
                "IOU_LEDGER_STDIO_PERSON": "alice",
                "IOU_LEDGER_STDIO_TOKEN": TOKEN,
                "IOU_LEDGER_MCP_PORT": str(port),
                "IOU_LEDGER_MCP_HOST": "invalid.example",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "",
            },
            cwd=str(tmp_path),
            log_file=tmp_path / "stderr",
            keep_alive=False,
        ),
        timeout=15,
    )


async def test_stdio_standalone(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "server", auth_mode="standalone")
    store = LedgerStore(settings.db_path, settings.resolved_export_dir)
    store.create_group_with_members("duo", "Duo", ["alice", "bob"])
    store.create_group_with_members("other", "Other", ["bob", "carol"])
    store.set_standalone_token("alice", TOKEN)

    async with (
        _serve(create_mcp_http_app(settings, store)) as port,
        _client(tmp_path, port) as client,
    ):
        status = await client.call_tool("iou_status", {})
        assert status.structured_content["person_id"] == "alice"
        assert status.structured_content["group_count"] == 1
        assert client.instructions == SERVER_INSTRUCTIONS
        tools = await client.list_tools()
        golden = json.loads(Path(__file__).with_name("golden_tools.json").read_text())
        assert len(tools) == len(golden) == 14
        assert [
            {
                "name": t.name,
                "title": t.title,
                "description": t.description,
                "inputSchema": t.input_schema,
                "annotations": t.annotations.model_dump(by_alias=True, exclude_none=True),
            }
            for t in tools
        ] == golden

        entry = {
            "group_id": "duo",
            "date": "2026-11-10",
            "kind": "expense",
            "currency": "EUR",
            "amount_minor": 1000,
        }
        first = await client.call_tool("iou_add_entry", entry)
        assert first.structured_content["status"] == "applied"
        retry = await client.call_tool("iou_add_entry", entry)
        assert retry.structured_content["status"] == "possible_duplicate"
        assert (
            retry.structured_content["existing_entry"]["id"]
            == first.structured_content["entry"]["id"]
        )
        assert len(store.list_entries("duo", "alice")[0]) == 1
        for tool, args in [
            ("iou_get_balances", {"group_id": "other"}),
            ("iou_add_entry", {**entry, "group_id": "other"}),
            (
                "iou_create_group",
                {"group_id": "new-duo", "name": "New", "members": ["alice", "bob"]},
            ),
        ]:
            with pytest.raises(ToolError) as denied:
                await client.call_tool(tool, args)
            assert json.loads(str(denied.value))["error"]["code"] == "forbidden"

        store.set_standalone_token("alice", "b" * 32)
        with pytest.raises(ToolError) as expired:
            await client.call_tool("iou_status", {})
        assert TOKEN not in str(expired.value)

    assert not (tmp_path / "data").exists()
    assert TOKEN not in (tmp_path / "stderr").read_text()


@pytest.mark.parametrize("status_code", [302, 307, 308])
async def test_stdio_refuses_same_origin_redirect(tmp_path: Path, status_code: int) -> None:
    paths = []
    settings = Settings(data_dir=tmp_path / "server", auth_mode="standalone")
    store = LedgerStore(settings.db_path, settings.resolved_export_dir)
    store.set_standalone_token("alice", TOKEN)
    app = create_mcp_http_app(settings, store)
    redirect = False

    async def endpoint(scope, receive, send):
        if scope["type"] == "http":
            paths.append(scope["path"])
            assert not any(k.startswith(b"x-fleet-") for k, _ in scope["headers"])
            if redirect:
                await RedirectResponse(f"/other?secret={TOKEN}", status_code=status_code)(
                    scope, receive, send
                )
                return
        await app(scope, receive, send)

    async with _serve(endpoint) as port, _client(tmp_path, 0, "--port", str(port)) as client:
        assert (await client.call_tool("iou_status", {})).structured_content["ok"]
        redirect = True
        paths.clear()
        with pytest.raises(ToolError) as refused:
            await client.call_tool("iou_status", {})
        assert TOKEN not in str(refused.value)
    assert set(paths) == {"/users/alice/mcp"}
    assert TOKEN not in (tmp_path / "stderr").read_text()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("IOU_LEDGER_STDIO_PERSON", None),
        ("IOU_LEDGER_STDIO_PERSON", "../bob"),
        ("IOU_LEDGER_STDIO_TOKEN", None),
        ("IOU_LEDGER_STDIO_TOKEN", "a" * 31),
        ("IOU_LEDGER_STDIO_TOKEN", TOKEN + "\r\nextra"),
        ("IOU_LEDGER_STDIO_TOKEN", TOKEN + " "),
        ("IOU_LEDGER_STDIO_TOKEN", TOKEN + "é"),
        ("IOU_LEDGER_MCP_PORT", "0"),
        ("IOU_LEDGER_MCP_PORT", "65536"),
        ("IOU_LEDGER_MCP_PORT", "invalid"),
    ],
)
def test_invalid_config_fails_before_opening_store(tmp_path, monkeypatch, capsys, name, value):
    monkeypatch.setenv("IOU_LEDGER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IOU_LEDGER_STDIO_PERSON", "alice")
    monkeypatch.setenv("IOU_LEDGER_STDIO_TOKEN", TOKEN)
    monkeypatch.setenv("IOU_LEDGER_MCP_PORT", "8000")
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as failed:
        main(["serve-mcp", "--stdio"])
    assert failed.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "a" * 31 not in err
    assert not (tmp_path / "data").exists()
