"""Atomic, zero-free-text iou-export/1 and iou-person/1 JSON snapshot writers."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .models import (
    EntryRecord,
    ExportEntry,
    GroupRecord,
    IouExportV1,
    IouPersonExportV1,
    PersonExportEntry,
    PersonExportGroup,
    minor_units_for,
    sanitize_export_group_name,
    validate_person_id,
)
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


def _encode(snapshot: IouExportV1 | IouPersonExportV1) -> bytes:
    payload = snapshot.model_dump(mode="json", by_alias=True)
    return (json.dumps(payload, indent=2, sort_keys=False) + "\n").encode("utf-8")


def _atomic_write(target: Path, encoded: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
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


def _targets(export_dir: Path, group: GroupRecord) -> list[tuple[str, list[Path]]]:
    """Return each person's snapshot owner id and the files that carry it."""
    owner = group.export_owner_person_id
    people = set(group.members)
    if owner:
        people.add(owner)
    folder = export_dir / group.id
    return [
        (pid, [folder / f"{pid}.json"] + ([folder / "latest.json"] if pid == owner else []))
        for pid in sorted(people)
    ]


def exports_current(
    export_dir: Path, group: GroupRecord, entries: list[EntryRecord], *, now: datetime
) -> bool:
    """True when every snapshot is byte for byte what the ledger would write this UTC month."""
    for person_id, paths in _targets(export_dir, group):
        for path in paths:
            try:
                stored = path.read_bytes()
                exported_at = datetime.strptime(
                    json.loads(stored)["exported_at"], "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=timezone.utc)
            except (OSError, ValueError, KeyError, TypeError):
                return False
            if (exported_at.year, exported_at.month) != (now.year, now.month):
                return False
            snapshot = build_export_v1(group.id, person_id, entries, exported_at=exported_at)
            if stored != _encode(snapshot):
                return False
    return True


def write_group_exports(
    export_dir: Path,
    group: GroupRecord,
    entries: list[EntryRecord],
    *,
    exported_at: datetime | None = None,
) -> list[Path]:
    """Atomically write <export_dir>/<group_id>/<person_id>.json and optional latest.json."""
    written: list[Path] = []
    for person_id, paths in _targets(export_dir, group):
        snapshot = build_export_v1(group.id, person_id, entries, exported_at=exported_at)
        encoded = _encode(snapshot)
        for path in paths:
            _atomic_write(path, encoded)
            written.append(path)
    return written


def direct_person_groups(
    groups_with_entries: Sequence[tuple[GroupRecord, list[EntryRecord]]],
    *,
    delegated_party_ids_by_group: Mapping[str, AbstractSet[str]],
    excluded_party_ids: AbstractSet[str] = frozenset(),
) -> dict[str, list[tuple[GroupRecord, list[EntryRecord]]]]:
    """Map each direct non-delegated person_id to their (group, entries) pairs sorted by group_id.

    Configured shared-party IDs are excluded globally, per-group delegated party IDs are excluded
    for that group, and delegates are never expanded into people snapshots.
    """
    by_person: dict[str, list[tuple[GroupRecord, list[EntryRecord]]]] = {}
    for group, entries in sorted(groups_with_entries, key=lambda item: item[0].id):
        group_delegated = delegated_party_ids_by_group.get(group.id, frozenset())
        for person_id in group.members:
            if person_id in excluded_party_ids or person_id in group_delegated:
                continue
            by_person.setdefault(person_id, []).append((group, entries))
    return by_person


def build_person_export_v1(
    person_id: str,
    groups_with_entries: Sequence[tuple[GroupRecord, list[EntryRecord]]],
    *,
    exported_at: datetime | None = None,
) -> IouPersonExportV1:
    """Build a strictly validated iou-person/1 snapshot containing amounts only."""
    export_groups: list[PersonExportGroup] = []
    for group, entries in sorted(groups_with_entries, key=lambda item: item[0].id):
        export_entries: list[PersonExportEntry] = []
        balances: dict[str, int] = {}
        minor_units: dict[str, int] = {}

        for entry in entries:
            owner_delta = entry.delta_for(person_id)
            export_entries.append(
                PersonExportEntry(
                    id=entry.id,
                    date=entry.date,
                    currency=entry.currency,
                    minor_units=entry.minor_units,
                    amount_minor=entry.amount_minor,
                    owner_delta_minor=owner_delta,
                    kind=entry.kind_label,
                    deleted=entry.deleted,
                    reverses_entry_id=entry.reverses_entry_id,
                    fx_pair_id=entry.fx_pair_id,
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
        export_groups.append(
            PersonExportGroup(
                group_id=group.id,
                group_name=sanitize_export_group_name(group.name, fallback=group.id),
                history_complete=True,
                balances=sorted_balances,
                minor_units=sorted_minor_units,
                entries=export_entries,
            )
        )

    return IouPersonExportV1(
        schema="iou-person/1",
        exported_at=_utc_iso_z(exported_at),
        person_id=person_id,
        groups=export_groups,
    )


def _read_bytes_in_dir(dir_fd: int, filename: str) -> bytes:
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def _atomic_write_in_dir(dir_fd: int, filename: str, encoded: bytes) -> None:
    tmp_name = f".{filename}.{secrets.token_hex(8)}.tmp"
    created = False
    try:
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        created = True
        try:
            with os.fdopen(fd, "wb", closefd=False) as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = False
    except OSError as exc:
        if created:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise LedgerError(ErrorCode.INTERNAL_ERROR, "failed to write export file") from exc


@contextmanager
def _open_people_export_dir(people_export_dir: Path) -> Iterator[int]:
    """Open people_export_dir with O_DIRECTORY | O_NOFOLLOW, enforce 0o700, and yield its dir_fd."""
    if people_export_dir.is_symlink():
        raise LedgerError(ErrorCode.INTERNAL_ERROR, "people_export_dir must not be a symlink")
    try:
        people_export_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(people_export_dir, 0o700)
        except FileExistsError:
            pass
        dir_fd = os.open(people_export_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except LedgerError:
        raise
    except OSError as exc:
        raise LedgerError(
            ErrorCode.INTERNAL_ERROR, "invalid or inaccessible people_export_dir"
        ) from exc
    try:
        try:
            st = os.fstat(dir_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise LedgerError(ErrorCode.INTERNAL_ERROR, "people_export_dir is not a directory")
            if stat.S_IMODE(st.st_mode) != 0o700:
                os.fchmod(dir_fd, 0o700)
        except LedgerError:
            raise
        except OSError as exc:
            raise LedgerError(
                ErrorCode.INTERNAL_ERROR, "invalid or inaccessible people_export_dir"
            ) from exc
        yield dir_fd
    finally:
        os.close(dir_fd)


def ensure_people_export_dir(people_export_dir: Path) -> Path:
    """Create people_export_dir if needed, reject symlinks, and enforce 0o700 permissions."""
    with _open_people_export_dir(people_export_dir):
        pass
    return people_export_dir


def person_export_current(
    people_export_dir: Path,
    person_id: str,
    groups_with_entries: Sequence[tuple[GroupRecord, list[EntryRecord]]],
    *,
    now: datetime,
    dir_fd: int | None = None,
) -> bool:
    """True when <people_export_dir>/<person_id>.json matches what would be written this UTC month."""
    clean_id = validate_person_id(person_id)
    filename = f"{clean_id}.json"
    try:
        if dir_fd is not None:
            stored = _read_bytes_in_dir(dir_fd, filename)
        else:
            with _open_people_export_dir(people_export_dir) as opened_fd:
                stored = _read_bytes_in_dir(opened_fd, filename)
        exported_at = datetime.strptime(
            json.loads(stored)["exported_at"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=timezone.utc)
    except (OSError, ValueError, KeyError, TypeError, LedgerError):
        return False
    if (exported_at.year, exported_at.month) != (now.year, now.month):
        return False
    snapshot = build_person_export_v1(clean_id, groups_with_entries, exported_at=exported_at)
    return stored == _encode(snapshot)


@contextmanager
def people_export_lock(people_export_dir: Path) -> Iterator[int]:
    """Cross-process/cross-instance advisory lock yielding the validated people/ dir_fd."""
    with _open_people_export_dir(people_export_dir) as dir_fd:
        try:
            lock_fd = os.open(
                ".people-export.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
        except OSError as exc:
            raise LedgerError(
                ErrorCode.INTERNAL_ERROR, "failed to open people export lock file"
            ) from exc
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise LedgerError(ErrorCode.INTERNAL_ERROR, "invalid people export lock file")
            with os.fdopen(lock_fd, "r+b", closefd=False) as stream:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    yield dir_fd
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _unlink_in_dir(dir_fd: int, filename: str) -> bool:
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise LedgerError(ErrorCode.INTERNAL_ERROR, "refusing to unlink symlinked export")
    try:
        os.unlink(filename, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return False


def unlink_person_export(
    people_export_dir: Path, person_id: str, *, dir_fd: int | None = None
) -> bool:
    """Fail-closed removal of <people_export_dir>/<person_id>.json if present."""
    clean_id = validate_person_id(person_id)
    filename = f"{clean_id}.json"
    if dir_fd is not None:
        return _unlink_in_dir(dir_fd, filename)
    with _open_people_export_dir(people_export_dir) as opened_fd:
        return _unlink_in_dir(opened_fd, filename)


def write_person_export(
    people_export_dir: Path,
    person_id: str,
    groups_with_entries: Sequence[tuple[GroupRecord, list[EntryRecord]]],
    *,
    exported_at: datetime | None = None,
    dir_fd: int | None = None,
) -> Path:
    """Atomically write <people_export_dir>/<person_id>.json via a validated dir_fd."""
    snapshot = build_person_export_v1(person_id, groups_with_entries, exported_at=exported_at)
    filename = f"{snapshot.person_id}.json"
    encoded = _encode(snapshot)
    if dir_fd is not None:
        _atomic_write_in_dir(dir_fd, filename, encoded)
    else:
        with _open_people_export_dir(people_export_dir) as opened_fd:
            _atomic_write_in_dir(opened_fd, filename, encoded)
    return people_export_dir / filename


def _prune_in_dir(
    people_export_dir: Path, dir_fd: int, active_person_ids: AbstractSet[str]
) -> list[Path]:
    removed: list[Path] = []
    for name in sorted(os.listdir(dir_fd)):
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        stem = name[:-5]
        if stem not in active_person_ids:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            removed.append(people_export_dir / name)
    return removed


def prune_stale_person_exports(
    people_export_dir: Path,
    active_person_ids: AbstractSet[str],
    *,
    dir_fd: int | None = None,
) -> list[Path]:
    """Remove <people_export_dir>/*.json files for people with no active direct groups."""
    if dir_fd is not None:
        return _prune_in_dir(people_export_dir, dir_fd, active_person_ids)
    with _open_people_export_dir(people_export_dir) as opened_fd:
        return _prune_in_dir(people_export_dir, opened_fd, active_person_ids)


def write_people_exports(
    people_export_dir: Path,
    groups_with_entries: Sequence[tuple[GroupRecord, list[EntryRecord]]],
    *,
    delegated_party_ids_by_group: Mapping[str, AbstractSet[str]],
    excluded_party_ids: AbstractSet[str] = frozenset(),
    person_ids: AbstractSet[str] | None = None,
    exported_at: datetime | None = None,
    dir_fd: int | None = None,
) -> list[Path]:
    """Atomically write iou-person/1 snapshots for active direct members and prune stale files."""
    by_person = direct_person_groups(
        groups_with_entries,
        delegated_party_ids_by_group=delegated_party_ids_by_group,
        excluded_party_ids=excluded_party_ids,
    )
    targets = (
        sorted(by_person.keys())
        if person_ids is None
        else sorted(pid for pid in person_ids if pid in by_person)
    )

    def _run(fd: int) -> list[Path]:
        written: list[Path] = []
        for pid in targets:
            written.append(
                write_person_export(
                    people_export_dir,
                    pid,
                    by_person[pid],
                    exported_at=exported_at,
                    dir_fd=fd,
                )
            )
        prune_stale_person_exports(people_export_dir, set(by_person.keys()), dir_fd=fd)
        return written

    if dir_fd is not None:
        return _run(dir_fd)
    with _open_people_export_dir(people_export_dir) as opened_fd:
        return _run(opened_fd)
