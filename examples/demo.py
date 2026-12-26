"""Run the README example in a temporary ledger. No network listener or AI client."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastmcp import Client

from iou_ledger.mcp_server import create_mcp, person_context
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore


async def demo(directory: Path) -> None:
    settings = Settings(data_dir=directory)
    store = LedgerStore(settings.db_path, settings.resolved_export_dir)
    group = "demo-group"
    store.create_group(group, "Weekend trip", export_owner_person_id="alice")
    store.add_member(group, "alice", role="owner", display_name="Alice")
    store.add_member(group, "bob", display_name="Bob")

    # Only this in-process example supplies its own identity. HTTP clients authenticate.
    token = person_context.set("alice")
    try:
        async with Client(create_mcp(settings, store)) as client:
            dinner = dict(
                date="2026-05-09", currency="EUR", amount_minor=12000, description="Dinner"
            )
            repayment = dict(
                date="2026-05-10",
                currency="EUR",
                amount_minor=4000,
                kind="settlement",
                paid_by="bob",
                counterparty="alice",
                description="Paid back",
            )
            tickets = dict(
                date="2026-05-08",
                currency="USD",
                amount_minor=10000,
                paid_by="bob",
                description="Train tickets",
            )
            for label, entry in [
                ("Train tickets", tickets),
                ("Dinner", dinner),
                ("Dinner retry", dinner),
                ("Repayment", repayment),
            ]:
                result = await client.call_tool("iou_add_entry", {"group_id": group, **entry})
                print(f"{label}: {result.structured_content['status']}")
            result = await client.call_tool("iou_get_balances", {"group_id": group})
            for amount in result.structured_content["balances_display"].values():
                print(f"Alice: {amount}")
    finally:
        person_context.reset(token)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(demo(Path(directory)))
