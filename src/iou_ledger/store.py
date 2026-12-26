"""SQLite WAL append-only ledger store with automatic iou-export/1 snapshots."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from .export import (
    direct_person_groups,
    ensure_people_export_dir,
    exports_current,
    people_export_lock,
    person_export_current,
    prune_stale_person_exports,
    unlink_person_export,
    write_group_exports,
    write_people_exports,
    write_person_export,
)
from .fx import format_fx_rate, resolve_conversion
from .models import (
    MONEY_FIELDS,
    DelegateRecord,
    EntryEventRecord,
    EntryKind,
    EntryRecord,
    EntryShare,
    GroupRecord,
    MemberRecord,
    WriteKind,
    format_money,
    minor_units_for,
    reversal_terms,
    split_kind,
    validate_currency,
    validate_date,
    validate_evidence_url,
    validate_group_id,
    validate_new_currency,
    validate_party_id,
    validate_person_id,
)
from .results import ErrorCode, LedgerError, PossibleDuplicate

logger = logging.getLogger("iou_ledger.store")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    export_owner_person_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    added_at TEXT NOT NULL,
    PRIMARY KEY (group_id, person_id),
    FOREIGN KEY (group_id) REFERENCES groups(id)
);

CREATE TABLE IF NOT EXISTS group_delegates (
    group_id TEXT NOT NULL,
    actor_person_id TEXT NOT NULL,
    party_person_id TEXT NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY (group_id, actor_person_id),
    FOREIGN KEY (group_id) REFERENCES groups(id),
    FOREIGN KEY (group_id, party_person_id)
        REFERENCES group_members(group_id, person_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS standalone_tokens (
    person_id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS people (
    person_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    date TEXT NOT NULL,
    currency TEXT NOT NULL,
    minor_units INTEGER NOT NULL,
    amount_minor INTEGER NOT NULL,
    kind TEXT NOT NULL,
    paid_by TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    flag_status TEXT,
    flagged_by TEXT,
    flagged_at TEXT,
    flag_reason TEXT,
    flag_resolved_by TEXT,
    flag_resolved_at TEXT,
    flag_resolution TEXT,
    fx_pair_id TEXT,
    loan INTEGER NOT NULL DEFAULT 0,
    evidence_url TEXT NOT NULL DEFAULT '',
    reverses_entry_id TEXT,
    FOREIGN KEY (group_id) REFERENCES groups(id)
);

CREATE INDEX IF NOT EXISTS idx_entries_group_date
    ON entries (group_id, date DESC, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_entries_active_group
    ON entries (group_id) WHERE deleted = 0;

CREATE TABLE IF NOT EXISTS entry_shares (
    entry_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    share_minor INTEGER NOT NULL,
    PRIMARY KEY (entry_id, person_id),
    FOREIGN KEY (entry_id) REFERENCES entries(id)
);

CREATE TABLE IF NOT EXISTS entry_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    group_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_person_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id)
);

CREATE TRIGGER IF NOT EXISTS entry_events_no_update
BEFORE UPDATE ON entry_events
BEGIN
    SELECT RAISE(ABORT, 'entry_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS entry_events_no_delete
BEFORE DELETE ON entry_events
BEGIN
    SELECT RAISE(ABORT, 'entry_events is append-only');
END;

-- Retired feature. Kept because backups and older releases still read the table.
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    storage_relpath TEXT NOT NULL,
    uploaded_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id),
    FOREIGN KEY (entry_id) REFERENCES entries(id)
);

CREATE TABLE IF NOT EXISTS notification_watermarks (
    person_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    last_seq INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (person_id, group_id),
    FOREIGN KEY (group_id) REFERENCES groups(id)
);

CREATE TABLE IF NOT EXISTS pending_notifications (
    person_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    previous_seq INTEGER NOT NULL,
    end_seq INTEGER NOT NULL,
    subject_id TEXT NOT NULL,
    acting_party TEXT NOT NULL,
    destination TEXT NOT NULL,
    item_key TEXT NOT NULL,
    request_body BLOB,
    created_at TEXT NOT NULL,
    blocked TEXT,
    PRIMARY KEY (person_id, group_id),
    FOREIGN KEY (person_id, group_id) REFERENCES notification_watermarks(person_id, group_id),
    CHECK (end_seq > previous_seq AND (request_body IS NOT NULL OR blocked IS NOT NULL))
);
"""


_ENTRY_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("flag_status", "TEXT"),
    ("flagged_by", "TEXT"),
    ("flagged_at", "TEXT"),
    ("flag_reason", "TEXT"),
    ("flag_resolved_by", "TEXT"),
    ("flag_resolved_at", "TEXT"),
    ("flag_resolution", "TEXT"),
    ("fx_pair_id", "TEXT"),
    ("loan", "INTEGER NOT NULL DEFAULT 0"),
    ("evidence_url", "TEXT NOT NULL DEFAULT ''"),
    ("reverses_entry_id", "TEXT"),
)


_FIRST_LEG_ONLY = (
    "(fx_pair_id IS NULL OR rowid = "
    "(SELECT MIN(leg.rowid) FROM entries leg WHERE leg.fx_pair_id = entries.fx_pair_id))"
)
_EITHER_LEG = (
    " OR EXISTS (SELECT 1 FROM entries leg "
    "WHERE leg.fx_pair_id = entries.fx_pair_id AND leg.currency = ?)"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _validate_people_export_dir(
    people_export_dir: Path,
    export_dir: Path,
    data_dir: Path,
) -> Path:
    if people_export_dir.is_symlink():
        raise ValueError("people_export_dir must not be a symlink")
    p_res = people_export_dir.resolve()
    e_res = export_dir.resolve()
    d_res = data_dir.resolve()
    if p_res == e_res or p_res.is_relative_to(e_res) or e_res.is_relative_to(p_res):
        raise ValueError("people_export_dir must be separate from export_dir")
    if p_res == d_res or d_res.is_relative_to(p_res):
        raise ValueError("people_export_dir must be a dedicated directory separate from data_dir")
    return people_export_dir


@dataclass(frozen=True)
class NotificationWindow:
    group: GroupRecord
    acting_party: str
    watermark: int
    events: list[EntryEventRecord]
    entries: dict[str, EntryRecord]
    balances: dict[str, int]
    names: dict[str, str]


class LedgerStore:
    """Synchronous SQLite WAL store for groups, entries, audit events, and exports."""

    def __init__(
        self,
        db_path: Path,
        export_dir: Path,
        *,
        people_export_dir: Path | None = None,
        shared_party_id: str | None = None,
        cursor_secret: str = "default-cursor-secret",
    ) -> None:
        self.db_path = db_path
        self.export_dir = export_dir
        raw_people_dir = (
            people_export_dir if people_export_dir is not None else export_dir.parent / "people"
        )
        self.people_export_dir = _validate_people_export_dir(
            raw_people_dir, self.export_dir, self.db_path.parent
        )
        self.shared_party_id = validate_person_id(shared_party_id) if shared_party_id else None
        self._cursor_secret = cursor_secret.encode("utf-8")
        self._write_lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)
        ensure_people_export_dir(self.people_export_dir)
        self._init_db()

    def _connect(
        self, *, isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED"
    ) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=isolation_level)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT;")
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            existing_cols = {
                str(row["name"]) for row in conn.execute("PRAGMA table_info(entries)").fetchall()
            }
            for col_name, col_type in _ENTRY_MIGRATION_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE entries ADD COLUMN {col_name} {col_type}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_group_fx_pair "
                "ON entries (group_id, fx_pair_id) WHERE fx_pair_id IS NOT NULL"
            )
            # An entry has at most one active reversal, whatever path writes it.
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_active_reversal "
                "ON entries (reverses_entry_id) "
                "WHERE reverses_entry_id IS NOT NULL AND deleted = 0"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entry_events_entry ON entry_events (entry_id, seq)"
            )

    def integrity_check(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("PRAGMA integrity_check;").fetchone()
            return bool(row and row[0] == "ok")

    # -- Standalone per-user tokens --

    def set_standalone_token(self, person_id: str, raw_token: str) -> None:
        pid = validate_person_id(person_id)
        if len(raw_token) < 32:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "token must be at least 32 characters")
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self._write_lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO standalone_tokens (person_id, token_hash, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET token_hash=excluded.token_hash, created_at=excluded.created_at
                """,
                (pid, digest, _now_iso()),
            )

    def verify_standalone_token(self, person_id: str, raw_token: str) -> bool:
        if len(raw_token) < 32:
            return False
        try:
            pid = validate_person_id(person_id)
        except LedgerError:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_hash FROM standalone_tokens WHERE person_id = ?",
                (pid,),
            ).fetchone()
        if row is None:
            return False
        actual = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(str(row["token_hash"]), actual)

    # -- People display names --

    def upsert_person(self, person_id: str, display_name: str) -> str | None:
        """Record or update a human-readable display name for person_id (e.g. from Pocket ID)."""
        pid = validate_person_id(person_id)
        clean = " ".join(display_name.strip().split())[:100]
        if not clean or clean.lower() == "your account":
            return None
        now = _now_iso()
        with self._write_lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO people (person_id, display_name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE
                SET display_name=excluded.display_name, updated_at=excluded.updated_at
                """,
                (pid, clean, now),
            )
        return clean

    def get_display_names(self, person_ids: Sequence[str] | None = None) -> dict[str, str]:
        """Return a mapping of person_id -> display_name for stored people."""
        with self._connect() as conn:
            return self._display_names(conn, person_ids)

    @staticmethod
    def _display_names(
        conn: sqlite3.Connection, person_ids: Sequence[str] | None
    ) -> dict[str, str]:
        if person_ids is None:
            return dict(conn.execute("SELECT person_id, display_name FROM people"))
        ids = sorted(set(person_ids))
        names: dict[str, str] = {}
        limit = min(1000, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
        for start in range(0, len(ids), limit):
            batch = ids[start : start + limit]
            placeholders = ",".join("?" for _ in batch)
            names.update(
                conn.execute(
                    f"SELECT person_id, display_name FROM people WHERE person_id IN ({placeholders})",
                    batch,
                )
            )
        return names

    def list_people(self) -> list[tuple[str, str]]:
        """Return all known (person_id, display_name) pairs ordered by display name."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT person_id, display_name FROM people ORDER BY LOWER(display_name), person_id"
            ).fetchall()
        return [(str(r["person_id"]), str(r["display_name"])) for r in rows]

    # -- Groups & membership --

    def create_group(
        self,
        group_id: str,
        name: str,
        *,
        export_owner_person_id: str | None = None,
    ) -> GroupRecord:
        gid = validate_group_id(group_id)
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 120:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "group name must be 1-120 characters")
        owner = validate_party_id(export_owner_person_id) if export_owner_person_id else None
        now = _now_iso()
        try:
            with self._write_lock, self._write_tx() as conn:
                conn.execute(
                    "INSERT INTO groups (id, name, export_owner_person_id, created_at) VALUES (?, ?, ?, ?)",
                    (gid, clean_name, owner, now),
                )
        except sqlite3.IntegrityError as exc:
            raise LedgerError(ErrorCode.CONFLICT, "group already exists") from exc
        return GroupRecord(
            id=gid,
            name=clean_name,
            export_owner_person_id=owner,
            created_at=now,
            members=[],
        )

    def create_group_with_members(
        self,
        group_id: str,
        name: str,
        members: Sequence[str],
        *,
        delegates: Mapping[str, str] | None = None,
        export_owner_person_id: str | None = None,
        display_names: Mapping[str, str] | None = None,
    ) -> GroupRecord:
        """Atomically create a group with 2+ members, optional delegates, and display names."""
        gid = validate_group_id(group_id)
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 120:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "group name must be 1-120 characters")
        seen: list[str] = []
        for raw_member in members:
            pid = validate_party_id(raw_member)
            if pid not in seen:
                seen.append(pid)
        if len(seen) < 2:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "group requires at least 2 distinct members"
            )
        member_set = set(seen)
        owner = validate_party_id(export_owner_person_id) if export_owner_person_id else None
        if owner is not None and owner not in member_set:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                "export_owner_person_id must be one of the group members",
            )
        clean_delegates: list[tuple[str, str]] = []
        if delegates:
            for raw_actor, raw_party in delegates.items():
                actor = validate_person_id(raw_actor)
                party = validate_person_id(raw_party)
                if actor == party:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        "delegate actor_person_id and party_person_id must differ",
                    )
                if party not in member_set:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        f"delegate party '{party}' is not in members",
                    )
                if actor in member_set:
                    raise LedgerError(
                        ErrorCode.CONFLICT,
                        f"delegate actor '{actor}' is already a direct member",
                    )
                clean_delegates.append((actor, party))
        clean_names: list[tuple[str, str]] = []
        allowed_name_ids = member_set | {actor for actor, _ in clean_delegates}
        if display_names:
            for raw_pid, raw_label in display_names.items():
                pid = validate_person_id(raw_pid)
                if pid not in allowed_name_ids:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        f"display_names key '{pid}' must be a group member or delegate",
                    )
                clean_label = " ".join(str(raw_label).strip().split())[:100]
                if clean_label and clean_label.lower() != "your account":
                    clean_names.append((pid, clean_label))

        now = _now_iso()
        try:
            with self._write_lock:
                with self._write_tx() as conn:
                    conn.execute(
                        "INSERT INTO groups (id, name, export_owner_person_id, created_at) VALUES (?, ?, ?, ?)",
                        (gid, clean_name, owner, now),
                    )
                    for idx, pid in enumerate(seen):
                        role = (
                            "owner" if (owner == pid or (owner is None and idx == 0)) else "member"
                        )
                        conn.execute(
                            "INSERT INTO group_members (group_id, person_id, role, added_at) VALUES (?, ?, ?, ?)",
                            (gid, pid, role, now),
                        )
                    for actor, party in clean_delegates:
                        conn.execute(
                            """
                            INSERT INTO group_delegates (group_id, actor_person_id, party_person_id, added_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(group_id, actor_person_id)
                            DO UPDATE SET party_person_id=excluded.party_person_id
                            """,
                            (gid, actor, party, now),
                        )
                    for pid, label in clean_names:
                        conn.execute(
                            """
                            INSERT INTO people (person_id, display_name, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(person_id) DO UPDATE
                            SET display_name=excluded.display_name, updated_at=excluded.updated_at
                            """,
                            (pid, label, now),
                        )
                self._export_after_commit(gid)
        except sqlite3.IntegrityError as exc:
            raise LedgerError(ErrorCode.CONFLICT, "group already exists") from exc
        return GroupRecord(
            id=gid,
            name=clean_name,
            export_owner_person_id=owner,
            created_at=now,
            members=sorted(seen),
        )

    def add_member(
        self,
        group_id: str,
        person_id: str,
        *,
        role: str = "member",
        display_name: str | None = None,
    ) -> MemberRecord:
        gid = validate_group_id(group_id)
        pid = validate_party_id(person_id)
        if role not in {"member", "owner"}:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "role must be 'member' or 'owner'")
        now = _now_iso()
        with self._write_lock:
            with self._write_tx() as conn:
                grp = conn.execute("SELECT id FROM groups WHERE id = ?", (gid,)).fetchone()
                if grp is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "group not found")
                existing_del = conn.execute(
                    "SELECT party_person_id FROM group_delegates WHERE group_id = ? AND actor_person_id = ?",
                    (gid, pid),
                ).fetchone()
                if existing_del is not None:
                    raise LedgerError(
                        ErrorCode.CONFLICT,
                        "person is already a delegate in this group; remove delegation first",
                    )
                conn.execute(
                    """
                    INSERT INTO group_members (group_id, person_id, role, added_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id, person_id) DO UPDATE SET role=excluded.role
                    """,
                    (gid, pid, role, now),
                )
            if display_name:
                self.upsert_person(pid, display_name)
            self._export_after_commit(gid)
        return MemberRecord(group_id=gid, person_id=pid, role=role, added_at=now)

    def add_delegate(
        self,
        group_id: str,
        actor_person_id: str,
        party_person_id: str,
        *,
        display_name: str | None = None,
    ) -> DelegateRecord:
        gid = validate_group_id(group_id)
        actor = validate_person_id(actor_person_id)
        party = validate_person_id(party_person_id)
        if actor == party:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "actor_person_id and party_person_id must differ"
            )
        now = _now_iso()
        with self._write_lock, people_export_lock(self.people_export_dir) as dir_fd:
            with self._write_tx() as conn:
                grp = conn.execute("SELECT id FROM groups WHERE id = ?", (gid,)).fetchone()
                if grp is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "group not found")
                party_row = conn.execute(
                    "SELECT 1 FROM group_members WHERE group_id = ? AND person_id = ?",
                    (gid, party),
                ).fetchone()
                if party_row is None:
                    raise LedgerError(
                        ErrorCode.NOT_FOUND, "party_person_id is not a member of this group"
                    )
                actor_member = conn.execute(
                    "SELECT 1 FROM group_members WHERE group_id = ? AND person_id = ?",
                    (gid, actor),
                ).fetchone()
                if actor_member is not None:
                    raise LedgerError(
                        ErrorCode.CONFLICT,
                        "actor_person_id is already a direct member of this group",
                    )
                existing_delegate = conn.execute(
                    "SELECT party_person_id FROM group_delegates WHERE group_id = ? AND actor_person_id = ?",
                    (gid, actor),
                ).fetchone()
                previous_party = (
                    str(existing_delegate["party_person_id"])
                    if existing_delegate is not None
                    else None
                )
                conn.execute(
                    """
                    INSERT INTO group_delegates (group_id, actor_person_id, party_person_id, added_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id, actor_person_id)
                    DO UPDATE SET party_person_id=excluded.party_person_id
                    """,
                    (gid, actor, party, now),
                )
                # Fail-closed revocation before commit: if unlinking the party's published
                # snapshot fails, roll back the delegation instead of leaving revoked group
                # data readable on disk.
                unlink_person_export(self.people_export_dir, party, dir_fd=dir_fd)
            if display_name:
                self.upsert_person(actor, display_name)
            affected = {party}
            if previous_party and previous_party != party:
                affected.add(previous_party)
            try:
                groups_with_entries = self._all_groups_with_entries()
                delegated_by_group = self._delegated_party_ids_by_group()
                write_people_exports(
                    self.people_export_dir,
                    groups_with_entries,
                    delegated_party_ids_by_group=delegated_by_group,
                    excluded_party_ids=self._excluded_party_ids(),
                    person_ids=affected,
                    dir_fd=dir_fd,
                )
            except Exception:
                logger.exception(
                    "people export rewrite failed after revoked snapshot removal; will retry on refresh"
                )
        return DelegateRecord(
            group_id=gid,
            actor_person_id=actor,
            party_person_id=party,
            added_at=now,
        )

    def remove_delegate(self, group_id: str, actor_person_id: str) -> bool:
        gid = validate_group_id(group_id)
        actor = validate_person_id(actor_person_id)
        with self._write_lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT party_person_id FROM group_delegates WHERE group_id = ? AND actor_person_id = ?",
                    (gid, actor),
                ).fetchone()
                cur = conn.execute(
                    "DELETE FROM group_delegates WHERE group_id = ? AND actor_person_id = ?",
                    (gid, actor),
                )
            removed = cur.rowcount > 0
            if removed and row is not None:
                self._export_people_after_commit(person_ids={str(row["party_person_id"])})
        return removed

    def list_delegates(self, group_id: str) -> list[DelegateRecord]:
        gid = validate_group_id(group_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT group_id, actor_person_id, party_person_id, added_at
                FROM group_delegates
                WHERE group_id = ?
                ORDER BY actor_person_id
                """,
                (gid,),
            ).fetchall()
        return [
            DelegateRecord(
                group_id=str(r["group_id"]),
                actor_person_id=str(r["actor_person_id"]),
                party_person_id=str(r["party_person_id"]),
                added_at=str(r["added_at"]),
            )
            for r in rows
        ]

    def get_group(self, group_id: str) -> GroupRecord:
        gid = validate_group_id(group_id)
        with self._connect() as conn:
            return self._group(conn, gid)

    @staticmethod
    def _group(conn: sqlite3.Connection, gid: str) -> GroupRecord:
        row = conn.execute("SELECT * FROM groups WHERE id = ?", (gid,)).fetchone()
        if row is None:
            raise LedgerError(ErrorCode.NOT_FOUND, "group not found")
        members = [
            str(r["person_id"])
            for r in conn.execute(
                "SELECT person_id FROM group_members WHERE group_id = ? ORDER BY person_id",
                (gid,),
            ).fetchall()
        ]
        return GroupRecord(
            id=str(row["id"]),
            name=str(row["name"]),
            export_owner_person_id=(
                str(row["export_owner_person_id"]) if row["export_owner_person_id"] else None
            ),
            created_at=str(row["created_at"]),
            members=members,
        )

    def require_access(self, group_id: str, actor_person_id: str) -> tuple[GroupRecord, str]:
        """Authorize actor_person_id and return (group, acting_party_id)."""
        pid = validate_person_id(actor_person_id)
        with self._connect() as conn:
            return self._access(conn, validate_group_id(group_id), pid)

    def _access(self, conn: sqlite3.Connection, gid: str, pid: str) -> tuple[GroupRecord, str]:
        group = self._group(conn, gid)
        if pid in group.members:
            return group, pid
        row = conn.execute(
            "SELECT party_person_id FROM group_delegates WHERE group_id = ? AND actor_person_id = ?",
            (group.id, pid),
        ).fetchone()
        if row is not None:
            party = str(row["party_person_id"])
            if party in group.members:
                return (group, party)
        raise LedgerError(ErrorCode.FORBIDDEN, "not a member of this group")

    def is_member(self, group_id: str, person_id: str) -> bool:
        try:
            self.require_access(group_id, person_id)
            return True
        except LedgerError:
            return False

    def require_member(self, group_id: str, person_id: str) -> GroupRecord:
        group, _ = self.require_access(group_id, person_id)
        return group

    def list_groups_for_person(self, person_id: str) -> list[GroupRecord]:
        pid = validate_person_id(person_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT g.* FROM groups g
                WHERE EXISTS (
                    SELECT 1 FROM group_members gm
                    WHERE gm.group_id = g.id AND gm.person_id = ?
                ) OR EXISTS (
                    SELECT 1 FROM group_delegates gd
                    INNER JOIN group_members gm2
                        ON gm2.group_id = gd.group_id AND gm2.person_id = gd.party_person_id
                    WHERE gd.group_id = g.id AND gd.actor_person_id = ?
                )
                ORDER BY g.id
                """,
                (pid, pid),
            ).fetchall()
            result: list[GroupRecord] = []
            for row in rows:
                gid = str(row["id"])
                members = [
                    str(r["person_id"])
                    for r in conn.execute(
                        "SELECT person_id FROM group_members WHERE group_id = ? ORDER BY person_id",
                        (gid,),
                    ).fetchall()
                ]
                result.append(
                    GroupRecord(
                        id=gid,
                        name=str(row["name"]),
                        export_owner_person_id=(
                            str(row["export_owner_person_id"])
                            if row["export_owner_person_id"]
                            else None
                        ),
                        created_at=str(row["created_at"]),
                        members=members,
                    )
                )
        return result

    def list_all_group_ids(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id FROM groups ORDER BY id").fetchall()
        return [str(r["id"]) for r in rows]

    # -- Entries --

    def _hydrate_entries(
        self, conn: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> list[EntryRecord]:
        # Each share, revision and reversal query binds one parameter per entry.
        batch_size = min(1000, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
        entries: list[EntryRecord] = []
        for start in range(0, len(rows), batch_size):
            entries.extend(self._hydrate_batch(conn, rows[start : start + batch_size]))
        return entries

    @staticmethod
    def _hydrate_batch(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[EntryRecord]:
        entry_ids = [str(r["id"]) for r in rows]
        placeholders = ",".join("?" for _ in entry_ids)
        share_rows = conn.execute(
            f"SELECT entry_id, person_id, share_minor FROM entry_shares WHERE entry_id IN ({placeholders}) ORDER BY person_id",
            entry_ids,
        ).fetchall()
        shares_by_entry: dict[str, list[EntryShare]] = {}
        for srow in share_rows:
            shares_by_entry.setdefault(str(srow["entry_id"]), []).append(
                EntryShare(person_id=str(srow["person_id"]), share_minor=int(srow["share_minor"]))
            )

        revisions = {
            str(r["entry_id"]): int(r["revision"])
            for r in conn.execute(
                f"SELECT entry_id, MAX(seq) AS revision FROM entry_events "
                f"WHERE entry_id IN ({placeholders}) GROUP BY entry_id",
                entry_ids,
            ).fetchall()
        }
        reversals = {
            str(r["reverses_entry_id"]): str(r["id"])
            for r in conn.execute(
                f"SELECT id, reverses_entry_id FROM entries "
                f"WHERE deleted = 0 AND reverses_entry_id IN ({placeholders})",
                entry_ids,
            ).fetchall()
        }

        out: list[EntryRecord] = []
        for row in rows:
            eid = str(row["id"])
            out.append(
                EntryRecord(
                    id=eid,
                    group_id=str(row["group_id"]),
                    date=str(row["date"]),
                    currency=str(row["currency"]),
                    minor_units=int(row["minor_units"]),
                    amount_minor=int(row["amount_minor"]),
                    kind=row["kind"],
                    paid_by=str(row["paid_by"]),
                    description=str(row["description"]),
                    notes=str(row["notes"]),
                    deleted=bool(row["deleted"]),
                    created_by=str(row["created_by"]),
                    created_at=str(row["created_at"]),
                    updated_at=str(row["updated_at"]),
                    flag_status=row["flag_status"],
                    flagged_by=str(row["flagged_by"]) if row["flagged_by"] is not None else None,
                    flagged_at=str(row["flagged_at"]) if row["flagged_at"] is not None else None,
                    flag_reason=(
                        str(row["flag_reason"]) if row["flag_reason"] is not None else None
                    ),
                    flag_resolved_by=(
                        str(row["flag_resolved_by"])
                        if row["flag_resolved_by"] is not None
                        else None
                    ),
                    flag_resolved_at=(
                        str(row["flag_resolved_at"])
                        if row["flag_resolved_at"] is not None
                        else None
                    ),
                    flag_resolution=(
                        str(row["flag_resolution"]) if row["flag_resolution"] is not None else None
                    ),
                    fx_pair_id=str(row["fx_pair_id"]) if row["fx_pair_id"] is not None else None,
                    shares=shares_by_entry.get(eid, []),
                    loan=bool(row["loan"]),
                    evidence_url=str(row["evidence_url"]),
                    reverses_entry_id=row["reverses_entry_id"],
                    reversed_by_entry_id=reversals.get(eid),
                    revision=revisions.get(eid, 0),
                )
            )
        return out

    def _all_entries_for_export(self, group_id: str) -> list[EntryRecord]:
        with self._connect() as conn:
            # Keep entries and all detail batches on the same snapshot.
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT * FROM entries WHERE group_id = ? ORDER BY date ASC, created_at ASC, rowid ASC",
                (group_id,),
            ).fetchall()
            return self._hydrate_entries(conn, rows)

    def _delegated_party_ids_by_group(self) -> dict[str, set[str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT group_id, party_person_id FROM group_delegates"
            ).fetchall()
        by_group: dict[str, set[str]] = {}
        for row in rows:
            by_group.setdefault(str(row["group_id"]), set()).add(str(row["party_person_id"]))
        return by_group

    def _excluded_party_ids(self) -> frozenset[str]:
        return frozenset({self.shared_party_id}) if self.shared_party_id else frozenset()

    def _all_groups_with_entries(self) -> list[tuple[GroupRecord, list[EntryRecord]]]:
        out: list[tuple[GroupRecord, list[EntryRecord]]] = []
        for gid in self.list_all_group_ids():
            group = self.get_group(gid)
            entries = self._all_entries_for_export(group.id)
            out.append((group, entries))
        return out

    def export_people(
        self,
        *,
        person_ids: AbstractSet[str] | None = None,
        exported_at: datetime | None = None,
    ) -> list[Path]:
        with self._write_lock, people_export_lock(self.people_export_dir) as dir_fd:
            groups_with_entries = self._all_groups_with_entries()
            delegated_by_group = self._delegated_party_ids_by_group()
            return write_people_exports(
                self.people_export_dir,
                groups_with_entries,
                delegated_party_ids_by_group=delegated_by_group,
                excluded_party_ids=self._excluded_party_ids(),
                person_ids=person_ids,
                exported_at=exported_at,
                dir_fd=dir_fd,
            )

    def export_group(self, group_id: str, *, exported_at: datetime | None = None) -> list[Path]:
        with self._write_lock:
            group = self.get_group(group_id)
            entries = self._all_entries_for_export(group.id)
            written = write_group_exports(
                self.export_dir,
                group,
                entries,
                exported_at=exported_at,
            )
            with people_export_lock(self.people_export_dir) as dir_fd:
                groups_with_entries = self._all_groups_with_entries()
                delegated_by_group = self._delegated_party_ids_by_group()
                write_people_exports(
                    self.people_export_dir,
                    groups_with_entries,
                    delegated_party_ids_by_group=delegated_by_group,
                    excluded_party_ids=self._excluded_party_ids(),
                    person_ids=set(group.members),
                    exported_at=exported_at,
                    dir_fd=dir_fd,
                )
            return written

    def _export_people_after_commit(
        self,
        *,
        person_ids: AbstractSet[str] | None = None,
    ) -> None:
        try:
            with self._write_lock, people_export_lock(self.people_export_dir) as dir_fd:
                groups_with_entries = self._all_groups_with_entries()
                delegated_by_group = self._delegated_party_ids_by_group()
                write_people_exports(
                    self.people_export_dir,
                    groups_with_entries,
                    delegated_party_ids_by_group=delegated_by_group,
                    excluded_party_ids=self._excluded_party_ids(),
                    person_ids=person_ids,
                    dir_fd=dir_fd,
                )
        except Exception:
            logger.exception("people export failed after a committed write; will retry on refresh")

    def _export_after_commit(self, group_id: str) -> None:
        """Refresh snapshots for a write that is already durable.

        Reporting an export failure as a failed write would invite a retry that records the
        money twice. The background refresh rewrites the snapshot instead.
        """
        try:
            self.export_group(group_id)
        except Exception:
            logger.exception("export failed after a committed write; group %s will retry", group_id)

    def _refresh_stale_people_exports(self, *, now: datetime) -> list[str]:
        refreshed_people: list[str] = []
        try:
            with self._write_lock, people_export_lock(self.people_export_dir) as dir_fd:
                try:
                    groups_with_entries = self._all_groups_with_entries()
                    delegated_by_group = self._delegated_party_ids_by_group()
                    by_person = direct_person_groups(
                        groups_with_entries,
                        delegated_party_ids_by_group=delegated_by_group,
                        excluded_party_ids=self._excluded_party_ids(),
                    )
                except Exception:
                    logger.exception("people export refresh preparation failed")
                    return refreshed_people

                for person_id, person_groups in sorted(by_person.items()):
                    try:
                        if person_export_current(
                            self.people_export_dir,
                            person_id,
                            person_groups,
                            now=now,
                            dir_fd=dir_fd,
                        ):
                            continue
                        write_person_export(
                            self.people_export_dir,
                            person_id,
                            person_groups,
                            exported_at=now,
                            dir_fd=dir_fd,
                        )
                    except Exception:
                        logger.exception("people export refresh failed for person %s", person_id)
                        continue
                    refreshed_people.append(person_id)

                try:
                    prune_stale_person_exports(
                        self.people_export_dir, set(by_person.keys()), dir_fd=dir_fd
                    )
                except Exception:
                    logger.exception("stale people export cleanup failed")
        except Exception:
            logger.exception("people export refresh failed to acquire lock")

        return refreshed_people

    def refresh_stale_exports(self, *, now: datetime | None = None) -> list[str]:
        """Rewrite the snapshots of any group whose files do not match the ledger.

        Covers failed or missing exports and the month rollover for quiet groups. Snapshots that
        already match and were written this UTC month are left untouched.
        """
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        refreshed: list[str] = []
        for group_id in self.list_all_group_ids():
            try:
                with self._write_lock:
                    group = self.get_group(group_id)
                    if not group.members and not group.export_owner_person_id:
                        continue
                    entries = self._all_entries_for_export(group.id)
                    if exports_current(self.export_dir, group, entries, now=current):
                        continue
                    self.export_group(group.id, exported_at=current)
            except Exception:
                # One unwritable group must not hold back the others.
                logger.exception("export refresh failed for group %s", group_id)
                continue
            refreshed.append(group.id)
        self._refresh_stale_people_exports(now=current)
        return refreshed

    def resolve_shares(
        self,
        group: GroupRecord,
        kind: EntryKind,
        amount_minor: int,
        paid_by: str,
        shares: dict[str, int] | None,
        counterparty: str | None = None,
    ) -> dict[str, int]:
        if paid_by not in group.members:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "paid_by must be a member of the group")
        if shares is not None and counterparty is not None:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                "counterparty cannot be provided alongside shares",
            )
        if kind == "expense" and counterparty is not None:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                "counterparty is only valid for settlement or opening entries",
            )
        if shares is not None:
            if not shares:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "shares cannot be empty")
            normalized: dict[str, int] = {}
            total = 0
            if kind != "expense" and paid_by in shares:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"{kind} shares cannot include the payer; name the other member",
                )
            for pid, val in shares.items():
                valid_pid = validate_person_id(pid)
                if valid_pid not in group.members:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT, "all share recipients must be group members"
                    )
                if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT, "share_minor must be a non-negative integer"
                    )
                normalized[valid_pid] = val
                total += val
            if total != amount_minor:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT, "sum of shares must equal amount_minor"
                )
            return normalized

        if kind in {"settlement", "opening"}:
            if counterparty is not None:
                target = validate_person_id(counterparty)
                if target not in group.members or target == paid_by:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        "counterparty must be a different member of the group",
                    )
                return {target: amount_minor}
            others = [m for m in group.members if m != paid_by]
            if len(others) == 1:
                return {others[0]: amount_minor}
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                "counterparty or explicit shares required for groups with != 2 members",
            )

        # Default equal split for expenses across all group members; deterministic remainder to payer.
        if not group.members:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "group has no members")
        count = len(group.members)
        base, rem = divmod(amount_minor, count)
        result = {member: base for member in group.members}
        if rem:
            result[paid_by] += rem
        return result

    def add_entry(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        date: str,
        currency: str,
        amount_minor: int,
        kind: WriteKind,
        paid_by: str | None = None,
        shares: dict[str, int] | None = None,
        counterparty: str | None = None,
        description: str = "",
        notes: str = "",
        evidence_url: str = "",
        allow_duplicate: bool = False,
    ) -> EntryRecord:
        group, acting_party = self.require_access(group_id, actor_person_id)
        valid_date = validate_date(date)
        valid_currency = validate_new_currency(currency)
        if not isinstance(amount_minor, int) or isinstance(amount_minor, bool) or amount_minor <= 0:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "amount_minor must be a positive integer")
        stored_kind, loan = split_kind(kind)
        payer = validate_person_id(paid_by) if paid_by else acting_party
        resolved_shares = self.resolve_shares(
            group, stored_kind, amount_minor, payer, shares, counterparty=counterparty
        )
        clean_url = validate_evidence_url(evidence_url)
        clean_desc = description.strip()[:500]
        clean_notes = notes.strip()[:2000]
        mu = minor_units_for(valid_currency)
        entry_id = _new_id("ent")
        now = _now_iso()
        event_payload = {
            "date": valid_date,
            "currency": valid_currency,
            "minor_units": mu,
            "amount_minor": amount_minor,
            "kind": kind,
            "paid_by": payer,
            "shares": resolved_shares,
            "description": clean_desc,
            "notes": clean_notes,
            "evidence_url": clean_url,
        }
        with self._write_lock:
            with self._write_tx() as conn:
                if not allow_duplicate:
                    self._refuse_duplicate(
                        conn,
                        group.id,
                        [(valid_currency, amount_minor, payer, resolved_shares)],
                        date=valid_date,
                        kind=stored_kind,
                    )
                conn.execute(
                    """
                    INSERT INTO entries (
                        id, group_id, date, currency, minor_units, amount_minor,
                        kind, loan, paid_by, description, notes, evidence_url, deleted,
                        created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        group.id,
                        valid_date,
                        valid_currency,
                        mu,
                        amount_minor,
                        stored_kind,
                        int(loan),
                        payer,
                        clean_desc,
                        clean_notes,
                        clean_url,
                        actor_person_id,
                        now,
                        now,
                    ),
                )
                for pid, s_minor in sorted(resolved_shares.items()):
                    conn.execute(
                        "INSERT INTO entry_shares (entry_id, person_id, share_minor) VALUES (?, ?, ?)",
                        (entry_id, pid, s_minor),
                    )
                self._append_event(
                    conn, group.id, entry_id, "create", actor_person_id, event_payload, now
                )
            self._export_after_commit(group.id)
        return self.get_entry(group.id, entry_id, actor_person_id)

    @staticmethod
    def _append_event(
        conn: sqlite3.Connection,
        group_id: str,
        entry_id: str,
        action: str,
        actor_person_id: str,
        payload: dict[str, Any],
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, "
            "payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                _new_id("evt"),
                group_id,
                entry_id,
                action,
                actor_person_id,
                json.dumps(payload, sort_keys=True),
                now,
            ),
        )

    def _refuse_duplicate(
        self,
        conn: sqlite3.Connection,
        group_id: str,
        legs: list[tuple[str, int, str, dict[str, int]]],
        *,
        date: str,
        kind: str,
    ) -> None:
        """Refuse a write whose money already exists as an active entry (or conversion pair).

        Runs inside the write transaction, so a retry or double submit cannot slip past. The
        description is ignored: a retried call may word it differently.
        """
        # A conversion matches only a whole pair; a single entry matches either leg of one too.
        pair_filter = "AND fx_pair_id IS NOT NULL" if len(legs) > 1 else ""
        matches: list[dict[str, str]] = []
        for currency, amount_minor, payer, shares in legs:
            wanted = {pid: val for pid, val in shares.items() if val}
            rows = conn.execute(
                f"""
                SELECT id, fx_pair_id FROM entries
                WHERE group_id = ? AND deleted = 0 AND date = ? AND kind = ? AND currency = ?
                  AND amount_minor = ? AND paid_by = ? {pair_filter}
                ORDER BY rowid
                """,
                (group_id, date, kind, currency, amount_minor, payer),
            ).fetchall()
            found: dict[str, str] = {}
            for row in rows:
                stored = conn.execute(
                    "SELECT person_id, share_minor FROM entry_shares "
                    "WHERE entry_id = ? AND share_minor > 0",
                    (row["id"],),
                ).fetchall()
                if {str(r["person_id"]): int(r["share_minor"]) for r in stored} == wanted:
                    found.setdefault(str(row["fx_pair_id"] or ""), str(row["id"]))
            matches.append(found)
        if len(legs) == 1:
            for entry_id in matches[0].values():
                raise PossibleDuplicate(entry_id)
        for pair_id, entry_id in matches[0].items():
            if all(pair_id in found for found in matches[1:]):
                raise PossibleDuplicate(entry_id)

    def _target_entry_ids(
        self, conn: sqlite3.Connection, group_id: str, entry_id: str, fx_pair_id: str | None
    ) -> list[str]:
        if fx_pair_id:
            rows = conn.execute(
                "SELECT id FROM entries WHERE group_id = ? AND fx_pair_id = ? ORDER BY id ASC",
                (group_id, fx_pair_id),
            ).fetchall()
            if rows:
                return [str(r["id"]) for r in rows]
        return [entry_id]

    def soft_delete_entry(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
        *,
        reason: str = "",
    ) -> EntryRecord:
        group = self.require_member(group_id, actor_person_id)
        now = _now_iso()
        clean_reason = reason.strip()[:200]
        with self._write_lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT deleted, fx_pair_id, created_by FROM entries "
                    "WHERE id = ? AND group_id = ?",
                    (entry_id, group.id),
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                if bool(row["deleted"]):
                    raise LedgerError(ErrorCode.CONFLICT, "entry is already deleted")
                if not clean_reason and str(row["created_by"]) != actor_person_id:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        "a reason is required to delete an entry someone else recorded",
                    )
                self._refuse_if_reversed(conn, entry_id)
                fx_pair_id = str(row["fx_pair_id"]) if row["fx_pair_id"] is not None else None
                target_ids = self._target_entry_ids(conn, group.id, entry_id, fx_pair_id)
                for tid in target_ids:
                    cursor = conn.execute(
                        "UPDATE entries SET deleted = 1, updated_at = ? WHERE id = ? AND group_id = ? AND deleted = 0",
                        (now, tid, group.id),
                    )
                    if cursor.rowcount != 1:
                        raise LedgerError(ErrorCode.CONFLICT, "entry is already deleted")
                    payload: dict[str, Any] = {"reason": clean_reason}
                    if fx_pair_id:
                        payload["fx_pair_id"] = fx_pair_id
                    self._append_event(conn, group.id, tid, "delete", actor_person_id, payload, now)
            self._export_after_commit(group.id)
        return self.get_entry(group.id, entry_id, actor_person_id)

    @staticmethod
    def _refuse_if_reversed(conn: sqlite3.Connection, entry_id: str) -> None:
        row = conn.execute(
            "SELECT id FROM entries WHERE reverses_entry_id = ? AND deleted = 0", (entry_id,)
        ).fetchone()
        if row is not None:
            raise LedgerError(
                ErrorCode.CONFLICT, f"entry is reversed by {row['id']}; delete that reversal first"
            )

    @staticmethod
    def _refuse_if_changed(entry: EntryRecord, expected_revision: int | None) -> None:
        if expected_revision is not None and expected_revision != entry.revision:
            raise LedgerError(
                ErrorCode.CONFLICT,
                "someone changed this entry after you opened it; review it and try again",
            )

    def _require_reversible(
        self, conn: sqlite3.Connection, group_id: str, entry_id: str
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM entries WHERE id = ? AND group_id = ?", (entry_id, group_id)
        ).fetchone()
        if row is None:
            raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
        if bool(row["deleted"]):
            raise LedgerError(ErrorCode.CONFLICT, "the original entry is deleted")
        if row["reverses_entry_id"] is not None:
            raise LedgerError(ErrorCode.CONFLICT, "entry is itself a reversal; delete it instead")
        if row["fx_pair_id"] is not None:
            raise LedgerError(ErrorCode.CONFLICT, "delete a currency conversion instead")
        self._refuse_if_reversed(conn, entry_id)
        return row

    def _require_matching_original(
        self, conn: sqlite3.Connection, group_id: str, reversal_id: str
    ) -> None:
        """Refuse to restore a reversal that no longer cancels exactly what the original owes."""
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (reversal_id,)).fetchone()
        reversal = self._hydrate_entries(conn, [row])[0]
        original = self._hydrate_entries(
            conn, [self._require_reversible(conn, group_id, str(reversal.reverses_entry_id))]
        )[0]
        cancels = {s.person_id: s.share_minor for s in reversal.shares}
        try:
            debtor, amount_minor = reversal_terms(original)
        except LedgerError:
            debtor, amount_minor = "", 0
        if (
            (reversal.paid_by, reversal.currency) != (debtor, original.currency)
            or cancels != {original.paid_by: amount_minor}
            or reversal.date < original.date
        ):
            raise LedgerError(
                ErrorCode.CONFLICT,
                "the original entry changed after this reversal was deleted; reverse it again",
            )

    def reverse_entry(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
        *,
        date: str,
        reason: str,
        expected_revision: int | None = None,
        dry_run: bool = False,
    ) -> EntryRecord:
        """Cancel an entry from date onwards, keeping what was owed before then.

        Returns the new reversal. dry_run validates and returns the original instead.
        """
        group = self.require_member(group_id, actor_person_id)
        valid_date = validate_date(date)
        clean_reason = reason.strip()[:2000]
        if not clean_reason:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "a reason is required to reverse")
        now = _now_iso()
        reversal_id = _new_id("ent")
        with self._write_lock:
            with self._write_tx() as conn:
                original = self._hydrate_entries(
                    conn, [self._require_reversible(conn, group.id, entry_id)]
                )[0]
                self._refuse_if_changed(original, expected_revision)
                debtor, amount_minor = reversal_terms(original)
                if valid_date < original.date:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT, "a reversal cannot predate the original entry"
                    )
                if dry_run:
                    return original
                payload = {
                    "date": valid_date,
                    "currency": original.currency,
                    "minor_units": original.minor_units,
                    "amount_minor": amount_minor,
                    "kind": "settlement",
                    "paid_by": debtor,
                    "shares": {original.paid_by: amount_minor},
                    "description": f"Cancelled: {original.description or original.kind_label}"[
                        :500
                    ],
                    "notes": clean_reason,
                    "reverses_entry_id": original.id,
                }
                conn.execute(
                    """
                    INSERT INTO entries (
                        id, group_id, date, currency, minor_units, amount_minor, kind, paid_by,
                        description, notes, deleted, created_by, created_at, updated_at,
                        reverses_entry_id
                    ) VALUES (?, ?, ?, ?, ?, ?, 'settlement', ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        reversal_id,
                        group.id,
                        valid_date,
                        original.currency,
                        original.minor_units,
                        amount_minor,
                        debtor,
                        payload["description"],
                        clean_reason,
                        actor_person_id,
                        now,
                        now,
                        original.id,
                    ),
                )
                conn.execute(
                    "INSERT INTO entry_shares (entry_id, person_id, share_minor) VALUES (?, ?, ?)",
                    (reversal_id, original.paid_by, amount_minor),
                )
                self._append_event(
                    conn, group.id, reversal_id, "create", actor_person_id, payload, now
                )
                self._append_event(
                    conn,
                    group.id,
                    original.id,
                    "reverse",
                    actor_person_id,
                    {"reason": clean_reason, "reversal_entry_id": reversal_id},
                    now,
                )
            self._export_after_commit(group.id)
        return self.get_entry(group.id, reversal_id, actor_person_id)

    def edit_entry(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
        *,
        date: str | None = None,
        currency: str | None = None,
        amount_minor: int | None = None,
        kind: WriteKind | None = None,
        paid_by: str | None = None,
        shares: dict[str, int] | None = None,
        counterparty: str | None = None,
        description: str | None = None,
        notes: str | None = None,
        evidence_url: str | None = None,
        reason: str = "",
        expected_revision: int | None = None,
        dry_run: bool = False,
    ) -> tuple[EntryRecord, dict[str, dict[str, Any]]]:
        """Correct an entry in place. Omitted fields keep their value.

        Returns the entry and {field: {"before", "after"}}. The event keeps both values, so the
        history always shows what the entry said before. dry_run validates without writing.
        """
        group = self.require_member(group_id, actor_person_id)
        clean_reason = reason.strip()[:280]
        now = _now_iso()
        with self._write_lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT * FROM entries WHERE id = ? AND group_id = ?", (entry_id, group.id)
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                entry = self._hydrate_entries(conn, [row])[0]
                if entry.deleted:
                    raise LedgerError(ErrorCode.CONFLICT, "restore the entry before editing it")
                self._refuse_if_changed(entry, expected_revision)
                before = entry.editable_fields()
                after = dict(before)
                if description is not None:
                    after["description"] = description.strip()[:500]
                if notes is not None:
                    after["notes"] = notes.strip()[:2000]
                if evidence_url is not None:
                    after["evidence_url"] = validate_evidence_url(evidence_url)
                if date is not None and date != entry.date:
                    after["date"] = validate_date(date)
                if currency is not None and currency.strip().upper() != entry.currency:
                    after["currency"] = validate_new_currency(currency)
                if kind is not None:
                    split_kind(kind)
                    after["kind"] = kind
                if paid_by is not None:
                    after["paid_by"] = validate_person_id(paid_by)
                if amount_minor is not None:
                    if (
                        not isinstance(amount_minor, int)
                        or isinstance(amount_minor, bool)
                        or amount_minor <= 0
                    ):
                        raise LedgerError(
                            ErrorCode.INVALID_ARGUMENT, "amount_minor must be a positive integer"
                        )
                    after["amount_minor"] = amount_minor
                after["shares"] = self._edited_shares(group, entry, after, shares, counterparty)

                changes = {
                    field: {"before": before[field], "after": after[field]}
                    for field in before
                    if before[field] != after[field]
                }
                if not changes:
                    return (entry, {})
                linked = bool(entry.fx_pair_id or entry.reverses_entry_id)
                if entry.reversed_by_entry_id or linked:
                    locked = set(changes) - {"description", "evidence_url"}
                    if not entry.fx_pair_id:
                        locked -= {"notes"}
                    if locked:
                        raise LedgerError(
                            ErrorCode.CONFLICT,
                            "the money of a conversion, a reversal or a reversed entry cannot "
                            "change; delete the linked entry first",
                        )
                if (
                    set(changes) & MONEY_FIELDS
                    and not clean_reason
                    and entry.created_by != actor_person_id
                ):
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        "a reason is required to change the money of an entry someone else recorded",
                    )
                if dry_run:
                    return (entry, changes)

                stored_kind, loan = split_kind(after["kind"])
                target_ids = self._target_entry_ids(conn, group.id, entry_id, entry.fx_pair_id)
                for tid in target_ids:
                    leg_before, leg_after = before, after
                    if tid != entry_id:
                        # The other leg keeps its own money; only the shared text changes.
                        leg_row = conn.execute(
                            "SELECT * FROM entries WHERE id = ?", (tid,)
                        ).fetchone()
                        leg_before = self._hydrate_entries(conn, [leg_row])[0].editable_fields()
                        leg_after = {**leg_before, **{f: after[f] for f in changes}}
                    if entry.fx_pair_id:
                        conn.execute(
                            "UPDATE entries SET description = ?, evidence_url = ?, updated_at = ? "
                            "WHERE id = ?",
                            (after["description"], after["evidence_url"], now, tid),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE entries SET date = ?, currency = ?, minor_units = ?,
                                amount_minor = ?, kind = ?, loan = ?, paid_by = ?,
                                description = ?, notes = ?, evidence_url = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                after["date"],
                                after["currency"],
                                minor_units_for(after["currency"]),
                                after["amount_minor"],
                                stored_kind,
                                int(loan),
                                after["paid_by"],
                                after["description"],
                                after["notes"],
                                after["evidence_url"],
                                now,
                                tid,
                            ),
                        )
                    payload: dict[str, Any] = {
                        "before": leg_before,
                        "after": leg_after,
                        "reason": clean_reason,
                    }
                    if entry.fx_pair_id:
                        payload["fx_pair_id"] = entry.fx_pair_id
                    self._append_event(conn, group.id, tid, "edit", actor_person_id, payload, now)
                if "shares" in changes:
                    conn.execute("DELETE FROM entry_shares WHERE entry_id = ?", (entry_id,))
                    conn.executemany(
                        "INSERT INTO entry_shares (entry_id, person_id, share_minor) "
                        "VALUES (?, ?, ?)",
                        [(entry_id, pid, val) for pid, val in sorted(after["shares"].items())],
                    )
            self._export_after_commit(group.id)
        return (self.get_entry(group.id, entry_id, actor_person_id), changes)

    def _edited_shares(
        self,
        group: GroupRecord,
        entry: EntryRecord,
        after: dict[str, Any],
        shares: dict[str, int] | None,
        counterparty: str | None,
    ) -> dict[str, int]:
        """Resolve shares for an edit, never guessing a new split of a custom one."""
        kind, _ = split_kind(after["kind"])
        amount, payer = after["amount_minor"], after["paid_by"]
        current = {s.person_id: s.share_minor for s in entry.shares}
        if shares is not None or counterparty is not None:
            return self.resolve_shares(group, kind, amount, payer, shares, counterparty)
        if (amount, payer, kind) == (entry.amount_minor, entry.paid_by, entry.kind):
            return current
        owing = [pid for pid, val in current.items() if val]
        if len(owing) == 1 and owing[0] != payer:
            return self.resolve_shares(group, kind, amount, payer, {owing[0]: amount})
        was_equal = entry.kind == "expense" and current == self.resolve_shares(
            group, "expense", entry.amount_minor, entry.paid_by, None
        )
        transfer = "expense" not in (entry.kind, kind)
        if (kind == "expense" and was_equal) or (transfer and len(group.members) == 2):
            return self.resolve_shares(group, kind, amount, payer, None)
        raise LedgerError(
            ErrorCode.INVALID_ARGUMENT, "state the new shares; the current split cannot be adapted"
        )

    def undo_delete_entry(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
    ) -> EntryRecord:
        group = self.require_member(group_id, actor_person_id)
        now = _now_iso()
        with self._write_lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT deleted, fx_pair_id, reverses_entry_id FROM entries "
                    "WHERE id = ? AND group_id = ?",
                    (entry_id, group.id),
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                if not bool(row["deleted"]):
                    raise LedgerError(ErrorCode.CONFLICT, "entry is not deleted")
                if row["reverses_entry_id"] is not None:
                    self._require_matching_original(conn, group.id, entry_id)
                fx_pair_id = str(row["fx_pair_id"]) if row["fx_pair_id"] is not None else None
                target_ids = self._target_entry_ids(conn, group.id, entry_id, fx_pair_id)
                for tid in target_ids:
                    cursor = conn.execute(
                        "UPDATE entries SET deleted = 0, updated_at = ? WHERE id = ? AND group_id = ? AND deleted = 1",
                        (now, tid, group.id),
                    )
                    if cursor.rowcount != 1:
                        raise LedgerError(ErrorCode.CONFLICT, "entry is not deleted")
                    payload: dict[str, Any] = {}
                    if fx_pair_id:
                        payload["fx_pair_id"] = fx_pair_id
                    self._append_event(
                        conn, group.id, tid, "undo_delete", actor_person_id, payload, now
                    )
            self._export_after_commit(group.id)
        return self.get_entry(group.id, entry_id, actor_person_id)

    def flag_entry(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
        reason: str = "",
    ) -> EntryRecord:
        group = self.require_member(group_id, actor_person_id)
        clean_reason = reason.strip()[:280]
        now = _now_iso()
        with self._write_lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT deleted, fx_pair_id FROM entries WHERE id = ? AND group_id = ?",
                    (entry_id, group.id),
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                if bool(row["deleted"]):
                    raise LedgerError(ErrorCode.CONFLICT, "cannot flag a deleted entry")
                fx_pair_id = str(row["fx_pair_id"]) if row["fx_pair_id"] is not None else None
                target_ids = self._target_entry_ids(conn, group.id, entry_id, fx_pair_id)
                for tid in target_ids:
                    cursor = conn.execute(
                        """
                        UPDATE entries
                        SET flag_status = 'open',
                            flagged_by = ?,
                            flagged_at = ?,
                            flag_reason = ?,
                            flag_resolved_by = NULL,
                            flag_resolved_at = NULL,
                            flag_resolution = NULL,
                            updated_at = ?
                        WHERE id = ? AND group_id = ? AND deleted = 0
                        """,
                        (actor_person_id, now, clean_reason, now, tid, group.id),
                    )
                    if cursor.rowcount != 1:
                        raise LedgerError(ErrorCode.CONFLICT, "cannot flag a deleted entry")
                    payload: dict[str, Any] = {"reason": clean_reason}
                    if fx_pair_id:
                        payload["fx_pair_id"] = fx_pair_id
                    self._append_event(conn, group.id, tid, "flag", actor_person_id, payload, now)
        return self.get_entry(group.id, entry_id, actor_person_id)

    def resolve_flag(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
        resolution: str = "",
    ) -> EntryRecord:
        group = self.require_member(group_id, actor_person_id)
        clean_resolution = resolution.strip()[:280]
        now = _now_iso()
        with self._write_lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT deleted, flag_status, fx_pair_id FROM entries WHERE id = ? AND group_id = ?",
                    (entry_id, group.id),
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                if bool(row["deleted"]):
                    raise LedgerError(ErrorCode.CONFLICT, "cannot resolve flag on a deleted entry")
                if row["flag_status"] != "open":
                    raise LedgerError(ErrorCode.CONFLICT, "entry does not have an open flag")
                fx_pair_id = str(row["fx_pair_id"]) if row["fx_pair_id"] is not None else None
                target_ids = self._target_entry_ids(conn, group.id, entry_id, fx_pair_id)
                for tid in target_ids:
                    cursor = conn.execute(
                        """
                        UPDATE entries
                        SET flag_status = 'resolved',
                            flag_resolved_by = ?,
                            flag_resolved_at = ?,
                            flag_resolution = ?,
                            updated_at = ?
                        WHERE id = ? AND group_id = ? AND deleted = 0 AND flag_status = 'open'
                        """,
                        (actor_person_id, now, clean_resolution, now, tid, group.id),
                    )
                    if cursor.rowcount != 1:
                        raise LedgerError(ErrorCode.CONFLICT, "entry does not have an open flag")
                    payload: dict[str, Any] = {"resolution": clean_resolution}
                    if fx_pair_id:
                        payload["fx_pair_id"] = fx_pair_id
                    self._append_event(
                        conn, group.id, tid, "resolve_flag", actor_person_id, payload, now
                    )
        return self.get_entry(group.id, entry_id, actor_person_id)

    def _resolve_conversion_parties(
        self,
        group: GroupRecord,
        actor_person_id: str,
        from_currency: str,
        *,
        paid_by_from: str | None = None,
        counterparty: str | None = None,
    ) -> tuple[str, str]:
        """Return (debtor, creditor) of the source balance, inferring what two people make clear."""
        debtor = validate_person_id(paid_by_from) if paid_by_from else None
        creditor = validate_person_id(counterparty) if counterparty else None
        for label, person in (("paid_by_from", debtor), ("counterparty", creditor)):
            if person is not None and person not in group.members:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, f"{label} must be a group member")
        if (debtor is None or creditor is None) and len(group.members) != 2:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                "paid_by_from and counterparty are required for groups with != 2 members",
            )
        if debtor is None and creditor is None:
            data = self.get_balances(group.id, actor_person_id)
            balance = data["balances"].get(from_currency, 0)
            if balance == 0:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"cannot infer conversion direction with zero {from_currency} balance",
                )
            if balance > 0:
                creditor = str(data["acting_as"])
            else:
                debtor = str(data["acting_as"])
        if debtor is None:
            debtor = next(m for m in group.members if m != creditor)
        if creditor is None:
            creditor = next(m for m in group.members if m != debtor)
        if debtor == creditor:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "debtor and creditor must be different members"
            )
        return (debtor, creditor)

    def _conversion_parties(
        self,
        conn: sqlite3.Connection,
        group: GroupRecord,
        actor_person_id: str,
        date: str,
        source: tuple[str, int],
        target: tuple[str, int],
        *,
        paid_by_from: str | None,
        counterparty: str | None,
        allow_duplicate: bool,
    ) -> tuple[str, str]:
        """Return (debtor, creditor), refusing a conversion that is already recorded.

        The first call changes the balance an omitted direction is inferred from, so a retry may
        infer the opposite one. Without named people, look for the conversion both ways first.
        """

        def refuse_repeat(debtor: str, creditor: str) -> None:
            if not allow_duplicate:
                legs = [
                    (source[0], source[1], debtor, {creditor: source[1]}),
                    (target[0], target[1], creditor, {debtor: target[1]}),
                ]
                self._refuse_duplicate(conn, group.id, legs, date=date, kind="settlement")

        if not paid_by_from and not counterparty and len(group.members) == 2:
            first, second = group.members
            refuse_repeat(first, second)
            refuse_repeat(second, first)
        debtor, creditor = self._resolve_conversion_parties(
            group,
            actor_person_id,
            source[0],
            paid_by_from=paid_by_from,
            counterparty=counterparty,
        )
        refuse_repeat(debtor, creditor)
        return (debtor, creditor)

    def preview_conversion(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        date: str,
        source: tuple[str, int],
        target: tuple[str, int],
        paid_by_from: str | None = None,
        counterparty: str | None = None,
        allow_duplicate: bool = False,
    ) -> tuple[str, str]:
        """Return the (debtor, creditor) a conversion would use, without writing."""
        group = self.require_member(group_id, actor_person_id)
        with self._connect() as conn:
            return self._conversion_parties(
                conn,
                group,
                actor_person_id,
                date,
                source,
                target,
                paid_by_from=paid_by_from,
                counterparty=counterparty,
                allow_duplicate=allow_duplicate,
            )

    def convert_balance(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        date: str,
        from_currency: str,
        from_amount_minor: int,
        to_currency: str,
        rate: Decimal | str | None = None,
        to_amount_minor: int | None = None,
        counterparty: str | None = None,
        paid_by_from: str | None = None,
        description: str = "",
        allow_duplicate: bool = False,
    ) -> tuple[EntryRecord, EntryRecord]:
        group = self.require_member(group_id, actor_person_id)
        valid_date = validate_date(date)
        src_cur = validate_new_currency(from_currency)
        dst_cur = validate_new_currency(to_currency)
        if src_cur == dst_cur:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "from_currency and to_currency must differ"
            )
        if (
            not isinstance(from_amount_minor, int)
            or isinstance(from_amount_minor, bool)
            or from_amount_minor <= 0
        ):
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "from_amount_minor must be a positive integer"
            )

        resolved_to_minor, dec_rate = resolve_conversion(
            from_amount_minor, src_cur, dst_cur, rate=rate, to_amount_minor=to_amount_minor
        )
        src_mu = minor_units_for(src_cur)
        dst_mu = minor_units_for(dst_cur)
        rate_str = format_fx_rate(dec_rate)
        default_desc = (
            f"FX conversion {format_money(from_amount_minor, src_cur)} -> "
            f"{format_money(resolved_to_minor, dst_cur)}"
        )
        clean_desc = (description.strip() or default_desc)[:500]
        fx_notes = f"FX rate: 1 {src_cur} = {rate_str} {dst_cur}"

        fx_pair_id = _new_id("fx")
        leg1_id = _new_id("ent")
        leg2_id = _new_id("ent")
        now = _now_iso()

        with self._write_lock:
            with self._write_tx() as conn:
                debtor, creditor = self._conversion_parties(
                    conn,
                    group,
                    actor_person_id,
                    valid_date,
                    (src_cur, from_amount_minor),
                    (dst_cur, resolved_to_minor),
                    paid_by_from=paid_by_from,
                    counterparty=counterparty,
                    allow_duplicate=allow_duplicate,
                )
                legs = (
                    (leg1_id, src_cur, src_mu, from_amount_minor, debtor, creditor),
                    (leg2_id, dst_cur, dst_mu, resolved_to_minor, creditor, debtor),
                )
                for leg_id, cur, mu, amt_minor, payer, recipient in legs:
                    conn.execute(
                        """
                        INSERT INTO entries (
                            id, group_id, date, currency, minor_units, amount_minor,
                            kind, paid_by, description, notes, deleted, created_by,
                            created_at, updated_at, fx_pair_id
                        ) VALUES (?, ?, ?, ?, ?, ?, 'settlement', ?, ?, ?, 0, ?, ?, ?, ?)
                        """,
                        (
                            leg_id,
                            group.id,
                            valid_date,
                            cur,
                            mu,
                            amt_minor,
                            payer,
                            clean_desc,
                            fx_notes,
                            actor_person_id,
                            now,
                            now,
                            fx_pair_id,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO entry_shares (entry_id, person_id, share_minor) VALUES (?, ?, ?)",
                        (leg_id, recipient, amt_minor),
                    )
                    event_payload = {
                        "date": valid_date,
                        "currency": cur,
                        "minor_units": mu,
                        "amount_minor": amt_minor,
                        "kind": "settlement",
                        "paid_by": payer,
                        "shares": {recipient: amt_minor},
                        "fx_pair_id": fx_pair_id,
                        "rate": rate_str,
                    }
                    self._append_event(
                        conn, group.id, leg_id, "create", actor_person_id, event_payload, now
                    )
            self._export_after_commit(group.id)
        return (
            self.get_entry(group.id, leg1_id, actor_person_id),
            self.get_entry(group.id, leg2_id, actor_person_id),
        )

    def get_entry(self, group_id: str, entry_id: str, actor_person_id: str) -> EntryRecord:
        group = self.require_member(group_id, actor_person_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM entries WHERE id = ? AND group_id = ?",
                (entry_id, group.id),
            ).fetchone()
            if row is None:
                raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
            return self._hydrate_entries(conn, [row])[0]

    def _sign_cursor(self, scope: dict[str, Any], offset: int) -> str:
        payload = json.dumps({"s": scope, "o": offset}, separators=(",", ":"), sort_keys=True)
        sig = hmac.new(self._cursor_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[
            :16
        ]
        token = json.dumps({"p": payload, "h": sig}, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(token).decode("ascii")

    def _verify_cursor(self, cursor: str, expected_scope: dict[str, Any]) -> int:
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
            obj = json.loads(raw.decode("utf-8"))
            payload = str(obj["p"])
            sig = str(obj["h"])
            expected_sig = hmac.new(
                self._cursor_secret, payload.encode("utf-8"), hashlib.sha256
            ).hexdigest()[:16]
            if not hmac.compare_digest(sig, expected_sig):
                raise ValueError("bad signature")
            data = json.loads(payload)
            if data["s"] != expected_scope:
                raise ValueError("scope mismatch")
            offset = int(data["o"])
            if offset < 0:
                raise ValueError("negative offset")
            return offset
        except Exception as exc:
            raise LedgerError(ErrorCode.INVALID_CURSOR, "invalid pagination cursor") from exc

    def search_entries(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        include_deleted: bool = False,
        flagged: bool = False,
        currency: str | None = None,
        kind: WriteKind | None = None,
        query: str = "",
        limit: int = 25,
        offset: int = 0,
        whole_conversions: bool = False,
    ) -> tuple[list[EntryRecord], int]:
        """Return one newest-first page and the total number of matches.

        whole_conversions counts a conversion as one match and always returns both of its legs,
        source first, so a page boundary or currency filter cannot show half of one.
        """
        group = self.require_member(group_id, actor_person_id)
        if limit < 1 or limit > 100:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "limit must be between 1 and 100")
        clauses = ["group_id = ?"]
        params: list[Any] = [group.id]
        if not include_deleted:
            clauses.append("deleted = 0")
        if flagged:
            clauses.append("flag_status = 'open'")
        if currency is not None:
            code = validate_currency(currency)
            clauses.append("(currency = ?" + (_EITHER_LEG if whole_conversions else "") + ")")
            params += [code] * (2 if whole_conversions else 1)
        if whole_conversions:
            clauses.append(_FIRST_LEG_ONLY)
        if kind is not None:
            stored_kind, loan = split_kind(kind)
            clauses.append("kind = ? AND loan = ?")
            params += [stored_kind, int(loan)]
        for word in query.split()[:10]:
            clauses.append(
                "(casefold(description) LIKE ? ESCAPE '\\' OR casefold(notes) LIKE ? ESCAPE '\\')"
            )
            escaped = re.sub(r"([\\%_])", r"\\\1", word.casefold())
            params += [f"%{escaped}%"] * 2
        where = " AND ".join(clauses)
        with self._connect() as conn:
            conn.create_function("casefold", 1, str.casefold, deterministic=True)
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM entries WHERE {where}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM entries
                WHERE {where}
                ORDER BY date DESC, created_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            if whole_conversions:
                rows = [
                    leg
                    for row in rows
                    for leg in (
                        [row]
                        if row["fx_pair_id"] is None
                        else conn.execute(
                            "SELECT * FROM entries WHERE fx_pair_id = ? ORDER BY rowid",
                            (row["fx_pair_id"],),
                        ).fetchall()
                    )
                ]
            return (self._hydrate_entries(conn, rows), total)

    def list_entries(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        include_deleted: bool = False,
        currency: str | None = None,
        kind: WriteKind | None = None,
        query: str = "",
        limit: int = 25,
        cursor: str | None = None,
    ) -> tuple[list[EntryRecord], str | None]:
        scope = {
            "actor": actor_person_id,
            "group": group_id,
            "del": include_deleted,
            "cur": validate_currency(currency) if currency is not None else None,
            "kind": kind,
            "q": query,
        }
        offset = self._verify_cursor(cursor, scope) if cursor else 0
        entries, total = self.search_entries(
            group_id,
            actor_person_id,
            include_deleted=include_deleted,
            currency=currency,
            kind=kind,
            query=query,
            limit=limit,
            offset=offset,
        )
        more = offset + limit < total
        return (entries, self._sign_cursor(scope, offset + limit) if more else None)

    def statement(self, group_id: str, actor_person_id: str) -> list[EntryRecord]:
        """Return every active entry, oldest first."""
        group = self.require_member(group_id, actor_person_id)
        return [e for e in self._all_entries_for_export(group.id) if not e.deleted]

    def conversion_legs(
        self, group_id: str, fx_pair_id: str, actor_person_id: str
    ) -> list[EntryRecord]:
        """Return both legs of a conversion, source first."""
        group = self.require_member(group_id, actor_person_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entries WHERE group_id = ? AND fx_pair_id = ? ORDER BY rowid",
                (group.id, fx_pair_id),
            ).fetchall()
            return self._hydrate_entries(conn, rows)

    def running_balances(self, group_id: str, actor_person_id: str) -> dict[str, int]:
        """Return the caller's balance in each entry's currency right after that entry."""
        _, running = self.balances_with_running(group_id, actor_person_id)
        return running

    def statement_with_running(
        self, group_id: str, actor_person_id: str
    ) -> tuple[list[EntryRecord], dict[str, int]]:
        """Pair each statement row with its balance from the same ordered entries."""
        entries = self.statement(group_id, actor_person_id)
        _, acting_party = self.require_access(group_id, actor_person_id)
        totals: dict[str, int] = {}
        after: dict[str, int] = {}
        for entry in entries:
            totals[entry.currency] = totals.get(entry.currency, 0) + entry.delta_for(acting_party)
            after[entry.id] = totals[entry.currency]
        return entries, after

    def balances_with_running(
        self, group_id: str, actor_person_id: str
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Compute group totals and running balances from one ledger snapshot."""
        running: dict[str, int] = {}
        balances = self._balances(group_id, actor_person_id, running)
        return balances, running

    def get_balances(self, group_id: str, actor_person_id: str) -> dict[str, Any]:
        return self._balances(group_id, actor_person_id, None)

    def _balances(
        self, group_id: str, actor_person_id: str, running: dict[str, int] | None
    ) -> dict[str, Any]:
        group, acting_party = self.require_access(group_id, actor_person_id)
        with self._connect() as conn:
            conn.row_factory = None
            conn.execute("BEGIN")
            return self._snapshot_balances(conn, group, actor_person_id, acting_party, running)

    @staticmethod
    def _snapshot_balances(
        conn: sqlite3.Connection,
        group: GroupRecord,
        actor_person_id: str,
        acting_party: str,
        running: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        # Aggregate in Python because credits and debits may exceed int64.
        per_member: dict[str, dict[str, int]] = {m: {} for m in group.members}
        currencies: dict[str, int] = {}
        shares: dict[str, int] = {}
        for eid, currency, person, owed in conn.execute(
            """
            SELECT e.id, e.currency, s.person_id, s.share_minor
            FROM entries AS e JOIN entry_shares AS s ON s.entry_id = e.id
            WHERE e.group_id = ? AND e.deleted = 0
            """,
            (group.id,),
        ):
            if person in per_member:
                balances = per_member[person]
                balances[currency] = balances.get(currency, 0) - owed
            if running is not None and person == acting_party:
                shares[eid] = owed

        totals: dict[str, int] = {}
        for eid, currency, units, payer, paid in conn.execute(
            """
            SELECT id, currency, minor_units, paid_by, amount_minor FROM entries
            WHERE group_id = ? AND deleted = 0 ORDER BY date, created_at, rowid
            """,
            (group.id,),
        ):
            currencies[currency] = units
            if payer in per_member:
                balances = per_member[payer]
                balances[currency] = balances.get(currency, 0) + paid
            if running is not None:
                credit = paid if payer == acting_party else 0
                totals[currency] = totals.get(currency, 0) + credit - shares.pop(eid, 0)
                running[eid] = totals[currency]
        currencies = dict(sorted(currencies.items()))
        for member, balances in per_member.items():
            per_member[member] = {cur: balances.get(cur, 0) for cur in currencies}
        return {
            "group_id": group.id,
            "person_id": actor_person_id,
            "acting_as": acting_party,
            "balances": per_member[acting_party],
            "member_balances": per_member,
            "minor_units": currencies,
        }

    def list_events(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        entry_id: str | None = None,
    ) -> list[EntryEventRecord]:
        group = self.require_member(group_id, actor_person_id)
        with self._connect() as conn:
            if entry_id is not None:
                rows = conn.execute(
                    "SELECT * FROM entry_events WHERE group_id = ? AND entry_id = ? ORDER BY seq ASC",
                    (group.id, entry_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM entry_events WHERE group_id = ? ORDER BY seq ASC",
                    (group.id,),
                ).fetchall()
        return [
            EntryEventRecord(
                seq=int(r["seq"]),
                event_id=str(r["event_id"]),
                group_id=str(r["group_id"]),
                entry_id=str(r["entry_id"]),
                action=str(r["action"]),
                actor_person_id=str(r["actor_person_id"]),
                payload_json=str(r["payload_json"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    # -- Notification watermarks & event readers --

    def max_event_seq(self, group_id: str) -> int:
        gid = validate_group_id(group_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM entry_events WHERE group_id = ?",
                (gid,),
            ).fetchone()
        return int(row["max_seq"]) if row is not None else 0

    def get_notification_watermark(self, person_id: str, group_id: str) -> int | None:
        pid = validate_person_id(person_id)
        gid = validate_group_id(group_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_seq FROM notification_watermarks WHERE person_id = ? AND group_id = ?",
                (pid, gid),
            ).fetchone()
        return int(row["last_seq"]) if row is not None else None

    def set_notification_watermark(self, person_id: str, group_id: str, last_seq: int) -> None:
        pid = validate_person_id(person_id)
        gid = validate_group_id(group_id)
        now = _now_iso()
        with self._write_lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO notification_watermarks (person_id, group_id, last_seq, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(person_id, group_id) DO UPDATE
                SET last_seq = MAX(notification_watermarks.last_seq, excluded.last_seq),
                    updated_at = excluded.updated_at
                """,
                (pid, gid, int(last_seq), now),
            )

    def notification_window(self, person_id: str, group_id: str) -> NotificationWindow | None:
        """Read one consistent catch-up window, including amounts and delegated balances."""
        pid, gid = validate_person_id(person_id), validate_group_id(group_id)
        with self._connect() as conn:
            conn.execute("BEGIN")
            group, party = self._access(conn, gid, pid)
            row = conn.execute(
                "SELECT last_seq FROM notification_watermarks WHERE person_id=? AND group_id=?",
                (pid, gid),
            ).fetchone()
            if row is None:
                return None
            watermark = int(row[0])
            events = [
                EntryEventRecord.model_validate(dict(r))
                for r in conn.execute(
                    "SELECT * FROM entry_events WHERE group_id=? AND seq>? ORDER BY seq",
                    (gid, watermark),
                )
            ]
            if not events:
                return None
            if all(e.actor_person_id == pid for e in events):
                return NotificationWindow(group, party, watermark, events, {}, {}, {})
            # Sorting ID batches independently can swap conversion legs. Order once
            # across the entire snapshot and bound only the detail lookups.
            rows = conn.execute(
                """
                SELECT * FROM entries WHERE group_id=?1 AND id IN (
                    SELECT DISTINCT entry_id FROM entry_events
                    WHERE group_id=?1 AND seq>?2 AND seq<=?3 AND actor_person_id<>?4
                ) ORDER BY rowid
                """,
                (gid, watermark, events[-1].seq, pid),
            ).fetchall()
            entries = {e.id: e for e in self._hydrate_entries(conn, rows)}
            del rows
            people = {pid, party, *group.members}
            people.update(e.actor_person_id for e in events if e.actor_person_id != pid)
            people.update(e.paid_by for e in entries.values())
            names = self._display_names(conn, sorted(people))
            balances = self._snapshot_balances(conn, group, pid, party)["balances"]
            return NotificationWindow(group, party, watermark, events, entries, balances, names)
