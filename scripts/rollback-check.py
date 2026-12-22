"""Prove that the previous release can read and write a database this release has used.

The previous release's source is exported from its tag and run in a separate interpreter with the
same locked dependencies, on disposable synthetic state. Receipt: .artifacts/rollback-check.json.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = ROOT / ".artifacts"

SIDE = r"""
import inspect, json, sys
from pathlib import Path
import iou_ledger
from iou_ledger.results import LedgerError
from iou_ledger.store import LedgerStore

op, state, source = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]).resolve()
assert Path(iou_ledger.__file__).resolve().is_relative_to(source), iou_ledger.__file__
paths = [state / "ledger.db", state / "exports", state / "attachments"]
store = LedgerStore(*paths[: 3 if "attachments_dir" in inspect.signature(LedgerStore).parameters else 2])
base = {"date": "2026-09-09", "currency": "EUR"}
if op == "seed":
    store.create_group_with_members(
        "duo", "Duo", ["alice", "household"],
        delegates={"bob": "household"}, export_owner_person_id="alice",
    )
    store.set_standalone_token("alice", "t" * 40)
    store.add_entry("duo", "alice", kind="expense", amount_minor=10_000, description="Hotel", **base)
    flagged = store.add_entry("duo", "bob", kind="opening", amount_minor=700, **base)
    store.flag_entry("duo", flagged.id, "alice", reason="Which one?")
    store.convert_balance(
        "duo", "alice", date="2026-09-10", from_currency="EUR", from_amount_minor=1_000,
        to_currency="USD", rate="1.1",
    )
    store.set_notification_watermark("alice", "duo", 3)
elif op == "use-new-features":
    hotel = store.search_entries("duo", "alice", query="hotel")[0][0]
    store.edit_entry("duo", hotel.id, "alice", amount_minor=9_000)
    loan = store.add_entry(
        "duo", "alice", kind="loan", amount_minor=50_000,
        evidence_url="https://docs.example.test/contract", **base,
    )
    store.reverse_entry("duo", loan.id, "bob", date="2026-12-18", reason="Repaid")
elif op == "write":
    entry = store.add_entry("duo", "bob", kind="expense", amount_minor=202, **base)
    store.soft_delete_entry("duo", entry.id, "bob")
    store.undo_delete_entry("duo", entry.id, "bob")
    store.set_notification_watermark("alice", "duo", store.max_event_seq("duo"))

try:
    store.require_access("duo", "mallory")
    outsider = "allowed"
except LedgerError as exc:
    outsider = exc.code.value
export = json.loads((paths[1] / "duo" / "latest.json").read_text())
print(json.dumps({
    "balances": store.get_balances("duo", "alice")["balances"],
    "export": {"balances": export["balances"], "entries": len(export["entries"])},
    "entries": sorted(e.id for e in store.list_entries("duo", "alice", limit=100)[0]),
    "events": [[e.seq, e.event_id, e.payload_json] for e in store.list_events("duo", "alice")],
    "controls": {
        "outsider": outsider,
        "delegate": store.require_access("duo", "bob")[1],
        "token": store.verify_standalone_token("alice", "t" * 40),
        "owner": store.get_group("duo").export_owner_person_id,
    },
    "watermark": store.get_notification_watermark("alice", "duo"),
    "integrity": store.integrity_check(),
}))
"""


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True).stdout


def main() -> None:
    contract = json.loads((ROOT / "release/compatibility.json").read_text())
    if contract["state"]["change"] == "none":
        print("release/compatibility.json declares no database change; nothing to prove")
        return
    previous = contract["state"]["rollback_versions"][0]
    evidence: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        old = Path(tmp) / "previous"
        archive = tarfile.open(fileobj=io.BytesIO(git("archive", f"v{previous}", "src")))
        archive.extractall(old, filter="data")
        state = Path(tmp) / "state"
        state.mkdir()

        def run(label: str, source: Path, op: str) -> dict:
            env = {**os.environ, "PYTHONPATH": str(source / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run(
                [sys.executable, "-c", SIDE, op, str(state), str(source)],
                env=env,
                check=True,
                stdout=subprocess.PIPE,
            )
            evidence[label] = value = json.loads(result.stdout)
            return value

        seeded = run("previous seeds", old, "seed")
        upgraded = run("current upgrades", ROOT, "read")
        used = run("current writes", ROOT, "use-new-features")
        read = run("previous reads", old, "read")
        written = run("previous writes", old, "write")
        final = run("current reads", ROOT, "read")

    runs = [seeded, upgraded, used, read, written, final]
    checks = {
        "upgrade": upgraded == seeded and seeded["balances"] == {"EUR": 3_300, "USD": 1_100},
        "previous-read": read == used and used["balances"] == {"EUR": 2_800, "USD": 1_100},
        "previous-write": final == written and written["balances"] == {"EUR": 2_699, "USD": 1_100},
        "controls-preserved": all(r["controls"] == seeded["controls"] for r in runs)
        and seeded["controls"]
        == {"outsider": "forbidden", "delegate": "household", "token": True, "owner": "alice"},
        "delivery-journal-preserved": read["watermark"] == 3
        and all(
            later["events"][: len(r["events"])] == r["events"] for r, later in zip(runs, runs[1:])
        ),
    }
    checks["previous-read"] &= all(r["export"]["balances"] == r["balances"] for r in runs)
    checks["previous-write"] &= all(r["integrity"] for r in runs)

    report = ARTIFACTS / "rollback-check" / "evidence.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(evidence, indent=2) + "\n")
    receipt = {
        "schema": 1,
        "status": "passed" if all(checks.values()) else "failed",
        "source_sha": git("rev-parse", "HEAD").decode().strip(),
        "previous_version": previous,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "scenarios": {name: "passed" if ok else "failed" for name, ok in checks.items()},
        "artifacts": [
            {
                "path": str(report.relative_to(ROOT)),
                "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
            }
        ],
    }
    (ARTIFACTS / "rollback-check.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt["scenarios"]))
    if receipt["status"] != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
