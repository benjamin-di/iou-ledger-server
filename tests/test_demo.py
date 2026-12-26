"""Verify the public demo against the ledger it leaves in its temporary directory."""

import asyncio
import json
import runpy
from pathlib import Path


def test_trip_after_retry_and_repayment(tmp_path: Path) -> None:
    demo = runpy.run_path(str(Path(__file__).resolve().parents[1] / "examples/demo.py"))["demo"]
    asyncio.run(demo(tmp_path))
    snapshot = json.loads((tmp_path / "exports/demo-group/alice.json").read_text())
    assert len(snapshot["entries"]) == 3
    assert snapshot["balances"] == {"EUR": 2000, "USD": -5000}
