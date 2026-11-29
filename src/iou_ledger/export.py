"""Atomic, zero-free-text iou-export/1 JSON snapshot writer."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .models import EntryRecord, ExportEntry, GroupRecord, IouExportV1, minor_units_for
from .results import ErrorCode, LedgerError


def _utc_iso_z(dt: datetime | None = None) -> str:
    now = dt or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_export_v1(
    group_id: str,
    owner_person_id: str,
    entries: list[EntryRecord],
    *,
    exported_at: datetime | None = None,
) -> IouExportV1:
    """Build a strictly validated iou-export/1 snapshot containing amounts only."""
    export_entries: list[ExportEntry] = []
    balances: dict[str, int] = {}
    minor_units: dict[str, int] = {}

    for entry in entries:
        owner_delta = entry.delta_for(owner_person_id)
        export_entries.append(
            ExportEntry(
                id=entry.id,
                date=entry.date,
                currency=entry.currency,
                minor_units=entry.minor_units,
                amount_minor=entry.amount_minor,
                owner_delta_minor=owner_delta,
                kind=entry.kind,
                deleted=entry.deleted,
            )
        )
        if not entry.deleted:
            balances[entry.currency] = balances.get(entry.currency, 0) + owner_delta
            minor_units[entry.currency] = entry.minor_units
        elif entry.currency not in minor_units:
            minor_units[entry.currency] = minor_units_for(entry.currency)

    sorted_balances = dict(sorted(balances.items()))
    sorted_minor_units = {
        cur: minor_units[cur]
        for cur in sorted(set(minor_units.keys()) | set(sorted_balances.keys()))
    }

    return IouExportV1(
        schema="iou-export/1",
        exported_at=_utc_iso_z(exported_at),
        group_id=group_id,
        owner_person_id=owner_person_id,
        history_complete=True,
        balances=sorted_balances,
        minor_units=sorted_minor_units,
        entries=export_entries,
    )


def _atomic_write_json(target: Path, payload: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, indent=2, sort_keys=False) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise LedgerError(ErrorCode.INTERNAL_ERROR, "failed to write export file") from exc


def write_group_exports(
    export_dir: Path,
    group: GroupRecord,
    entries: list[EntryRecord],
    member_ids: list[str],
    *,
    exported_at: datetime | None = None,
) -> list[Path]:
    """Atomically write <export_dir>/<group_id>/<person_id>.json and optional latest.json."""
    written: list[Path] = []
    targets = sorted(set(member_ids))
    if group.export_owner_person_id and group.export_owner_person_id not in targets:
        targets.append(group.export_owner_person_id)

    for person_id in targets:
        snapshot = build_export_v1(
            group.id,
            person_id,
            entries,
            exported_at=exported_at,
        )
        payload = snapshot.model_dump(mode="json", by_alias=True)
        person_path = export_dir / group.id / f"{person_id}.json"
        _atomic_write_json(person_path, payload)
        written.append(person_path)

        if group.export_owner_person_id and person_id == group.export_owner_person_id:
            latest_path = export_dir / group.id / "latest.json"
            _atomic_write_json(latest_path, payload)
            written.append(latest_path)

    return written
