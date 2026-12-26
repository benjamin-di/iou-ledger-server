"""Build a static walkthrough from a fresh, synthetic MCP session."""

import asyncio
import json
import runpy
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client

from iou_ledger.mcp_server import create_mcp, person_context
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore

ROOT = Path(__file__).resolve().parents[1]


async def walkthrough(directory: Path) -> list[list[int]]:
    demo = runpy.run_path(str(ROOT / "examples/demo.py"))["demo"]
    await demo(directory)
    settings = Settings(data_dir=directory)
    store = LedgerStore(settings.db_path, settings.resolved_export_dir)
    group = {"group_id": "demo-group"}
    payment = dict(
        date="2026-05-11",
        currency="EUR",
        amount_minor=2000,
        kind="settlement",
        paid_by="bob",
        counterparty="alice",
        description="Last payment",
    )
    states = []
    token = person_context.set("alice")
    try:
        async with Client(create_mcp(settings, store)) as client:

            async def capture() -> None:
                result = await client.call_tool("iou_get_balances", group)
                balances = result.structured_content["balances"]
                amounts = [balances.get("EUR", 0), balances["USD"]]
                if any(type(value) is not int for value in amounts):
                    raise ValueError("Expected integer minor units")
                states.append(amounts)

            await capture()
            added = await client.call_tool("iou_add_entry", group | payment)
            entry = group | {"entry_id": added.structured_content["entry"]["id"]}
            await capture()
            retry = await client.call_tool("iou_add_entry", group | payment)
            if retry.structured_content["status"] != "possible_duplicate":
                raise ValueError("Expected a duplicate warning")
            await capture()
            await client.call_tool("iou_delete_entry", entry)
            await capture()
            await client.call_tool("iou_undo_delete", entry)
            await capture()
    finally:
        person_context.reset(token)
    return states


async def build(output: Path) -> None:
    output.mkdir()  # Never package a pre-existing directory.
    with TemporaryDirectory() as directory:
        states = await walkthrough(Path(directory))
    for name in (
        "site/index.html",
        "site/style.css",
        "site/share.png",
        "docs/weekend-trip.webp",
        "docs/weekend-mobile.webp",
    ):
        shutil.copyfile(ROOT / name, output / Path(name).name)
    script = (ROOT / "site/tour.js").read_text(encoding="utf-8")
    (output / "tour.js").write_text(
        f"const balances = {json.dumps(states)};\n{script}", encoding="utf-8"
    )


if __name__ == "__main__":
    asyncio.run(build(Path(sys.argv[1])))
