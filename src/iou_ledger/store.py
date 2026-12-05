"""SQLite WAL append-only ledger store with automatic iou-export/1 snapshots."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from .attachments import read_attachment_bytes, save_attachment_bytes
from .export import write_group_exports
from .fx import convert_minor_amount, derive_fx_rate, format_fx_rate, parse_fx_rate
from .models import (
    AttachmentRecord,
    DelegateRecord,
    EntryEventRecord,
    EntryKind,
    EntryRecord,
    EntryShare,
    GroupRecord,
    MemberRecord,
    format_money,
    minor_units_for,
    validate_currency,
    validate_date,
    validate_group_id,
    validate_person_id,
)
from .results import ErrorCode, LedgerError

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
    FOREIGN KEY (group_id) REFERENCES groups(id)
);

CREATE INDEX IF NOT EXISTS idx_entries_group_date
    ON entries (group_id, date DESC, created_at DESC, id DESC);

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
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


class LedgerStore:
    """Synchronous SQLite WAL store for groups, entries, audit events, and exports."""

    def __init__(
        self,
        db_path: Path,
        export_dir: Path,
        attachments_dir: Path,
        *,
        cursor_secret: str = "default-cursor-secret",
    ) -> None:
        self.db_path = db_path
        self.export_dir = export_dir
        self.attachments_dir = attachments_dir
        self._cursor_secret = cursor_secret.encode("utf-8")
        self._write_lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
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
            if person_ids is None:
                rows = conn.execute("SELECT person_id, display_name FROM people").fetchall()
            else:
                unique_ids = sorted(set(person_ids))
                if not unique_ids:
                    return {}
                placeholders = ",".join("?" for _ in unique_ids)
                rows = conn.execute(
                    f"SELECT person_id, display_name FROM people WHERE person_id IN ({placeholders})",
                    unique_ids,
                ).fetchall()
        return {str(r["person_id"]): str(r["display_name"]) for r in rows}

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
        owner = validate_person_id(export_owner_person_id) if export_owner_person_id else None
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
            pid = validate_person_id(raw_member)
            if pid not in seen:
                seen.append(pid)
        if len(seen) < 2:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "group requires at least 2 distinct members"
            )
        member_set = set(seen)
        owner = validate_person_id(export_owner_person_id) if export_owner_person_id else None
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
                self.export_group(gid)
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
        pid = validate_person_id(person_id)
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
            self.export_group(gid)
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
        with self._write_lock:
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
                conn.execute(
                    """
                    INSERT INTO group_delegates (group_id, actor_person_id, party_person_id, added_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id, actor_person_id)
                    DO UPDATE SET party_person_id=excluded.party_person_id
                    """,
                    (gid, actor, party, now),
                )
            if display_name:
                self.upsert_person(actor, display_name)
        return DelegateRecord(
            group_id=gid,
            actor_person_id=actor,
            party_person_id=party,
            added_at=now,
        )

    def remove_delegate(self, group_id: str, actor_person_id: str) -> bool:
        gid = validate_group_id(group_id)
        actor = validate_person_id(actor_person_id)
        with self._write_lock, self._write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM group_delegates WHERE group_id = ? AND actor_person_id = ?",
                (gid, actor),
            )
        return cur.rowcount > 0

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
        group = self.get_group(group_id)
        if pid in group.members:
            return (group, pid)
        with self._connect() as conn:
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
        if not rows:
            return []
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

        att_rows = conn.execute(
            f"SELECT * FROM attachments WHERE entry_id IN ({placeholders}) ORDER BY created_at, id",
            entry_ids,
        ).fetchall()
        atts_by_entry: dict[str, list[AttachmentRecord]] = {}
        for arow in att_rows:
            atts_by_entry.setdefault(str(arow["entry_id"]), []).append(
                AttachmentRecord(
                    id=str(arow["id"]),
                    group_id=str(arow["group_id"]),
                    entry_id=str(arow["entry_id"]),
                    original_filename=str(arow["original_filename"]),
                    content_type=str(arow["content_type"]),
                    size_bytes=int(arow["size_bytes"]),
                    sha256=str(arow["sha256"]),
                    storage_relpath=str(arow["storage_relpath"]),
                    uploaded_by=str(arow["uploaded_by"]),
                    created_at=str(arow["created_at"]),
                )
            )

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
                    attachments=atts_by_entry.get(eid, []),
                )
            )
        return out

    def _all_entries_for_export(self, group_id: str) -> list[EntryRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entries WHERE group_id = ? ORDER BY date ASC, created_at ASC, id ASC",
                (group_id,),
            ).fetchall()
            return self._hydrate_entries(conn, rows)

    def export_group(self, group_id: str, *, exported_at: datetime | None = None) -> list[Path]:
        with self._write_lock:
            group = self.get_group(group_id)
            entries = self._all_entries_for_export(group.id)
            return write_group_exports(
                self.export_dir,
                group,
                entries,
                group.members,
                exported_at=exported_at,
            )

    def refresh_stale_month_exports(self, *, now: datetime | None = None) -> list[str]:
        """Re-export any group whose export is missing or from a prior UTC month.

        Produces no writes when a group's export already falls in the current UTC
        month, avoiding volatile churn while ensuring quiet groups automatically
        roll over on the 1st of each month.
        """
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        else:
            current = current.astimezone(timezone.utc)
        current_ym = (current.year, current.month)

        refreshed: list[str] = []
        for group_id in self.list_all_group_ids():
            group = self.get_group(group_id)
            if group.export_owner_person_id:
                probe_path = self.export_dir / group.id / "latest.json"
            elif group.members:
                probe_path = self.export_dir / group.id / f"{sorted(group.members)[0]}.json"
            else:
                continue

            needs_refresh = True
            if probe_path.is_file():
                try:
                    raw = json.loads(probe_path.read_text(encoding="utf-8"))
                    exported_raw = raw.get("exported_at") if isinstance(raw, dict) else None
                    if isinstance(exported_raw, str):
                        cleaned = exported_raw.strip()
                        if cleaned.endswith("Z"):
                            cleaned = cleaned[:-1] + "+00:00"
                        exported_dt = datetime.fromisoformat(cleaned)
                        if exported_dt.tzinfo is None:
                            exported_dt = exported_dt.replace(tzinfo=timezone.utc)
                        else:
                            exported_dt = exported_dt.astimezone(timezone.utc)
                        if (exported_dt.year, exported_dt.month) >= current_ym:
                            needs_refresh = False
                except (OSError, ValueError, TypeError):
                    needs_refresh = True

            if needs_refresh:
                self.export_group(group.id, exported_at=current)
                refreshed.append(group.id)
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
        kind: EntryKind,
        paid_by: str | None = None,
        shares: dict[str, int] | None = None,
        counterparty: str | None = None,
        description: str = "",
        notes: str = "",
    ) -> EntryRecord:
        group, acting_party = self.require_access(group_id, actor_person_id)
        valid_date = validate_date(date)
        valid_currency = validate_currency(currency)
        if not isinstance(amount_minor, int) or isinstance(amount_minor, bool) or amount_minor <= 0:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "amount_minor must be a positive integer")
        if kind not in {"opening", "expense", "settlement"}:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid entry kind")
        payer = validate_person_id(paid_by) if paid_by else acting_party
        resolved_shares = self.resolve_shares(
            group, kind, amount_minor, payer, shares, counterparty=counterparty
        )
        clean_desc = description.strip()[:500]
        clean_notes = notes.strip()[:2000]
        mu = minor_units_for(valid_currency)
        entry_id = _new_id("ent")
        event_id = _new_id("evt")
        now = _now_iso()
        event_payload = {
            "date": valid_date,
            "currency": valid_currency,
            "minor_units": mu,
            "amount_minor": amount_minor,
            "kind": kind,
            "paid_by": payer,
            "shares": resolved_shares,
        }
        with self._write_lock:
            with self._write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO entries (
                        id, group_id, date, currency, minor_units, amount_minor,
                        kind, paid_by, description, notes, deleted, created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        group.id,
                        valid_date,
                        valid_currency,
                        mu,
                        amount_minor,
                        kind,
                        payer,
                        clean_desc,
                        clean_notes,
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
                conn.execute(
                    """
                    INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        group.id,
                        entry_id,
                        "create",
                        actor_person_id,
                        json.dumps(event_payload, sort_keys=True),
                        now,
                    ),
                )
            self.export_group(group.id)
        return self.get_entry(group.id, entry_id, actor_person_id)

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
                    "SELECT deleted, fx_pair_id FROM entries WHERE id = ? AND group_id = ?",
                    (entry_id, group.id),
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                if bool(row["deleted"]):
                    raise LedgerError(ErrorCode.CONFLICT, "entry is already deleted")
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
                    conn.execute(
                        """
                        INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("evt"),
                            group.id,
                            tid,
                            "delete",
                            actor_person_id,
                            json.dumps(payload, sort_keys=True),
                            now,
                        ),
                    )
            self.export_group(group.id)
        return self.get_entry(group.id, entry_id, actor_person_id)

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
                    "SELECT deleted, fx_pair_id FROM entries WHERE id = ? AND group_id = ?",
                    (entry_id, group.id),
                ).fetchone()
                if row is None:
                    raise LedgerError(ErrorCode.NOT_FOUND, "entry not found")
                if not bool(row["deleted"]):
                    raise LedgerError(ErrorCode.CONFLICT, "entry is not deleted")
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
                    conn.execute(
                        """
                        INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("evt"),
                            group.id,
                            tid,
                            "undo_delete",
                            actor_person_id,
                            json.dumps(payload, sort_keys=True),
                            now,
                        ),
                    )
            self.export_group(group.id)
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
                    conn.execute(
                        """
                        INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("evt"),
                            group.id,
                            tid,
                            "flag",
                            actor_person_id,
                            json.dumps(payload, sort_keys=True),
                            now,
                        ),
                    )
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
                    conn.execute(
                        """
                        INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("evt"),
                            group.id,
                            tid,
                            "resolve_flag",
                            actor_person_id,
                            json.dumps(payload, sort_keys=True),
                            now,
                        ),
                    )
        return self.get_entry(group.id, entry_id, actor_person_id)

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
    ) -> tuple[EntryRecord, EntryRecord]:
        group, acting_party = self.require_access(group_id, actor_person_id)
        valid_date = validate_date(date)
        src_cur = validate_currency(from_currency)
        dst_cur = validate_currency(to_currency)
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

        if to_amount_minor is not None:
            if (
                not isinstance(to_amount_minor, int)
                or isinstance(to_amount_minor, bool)
                or to_amount_minor <= 0
            ):
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT, "to_amount_minor must be a positive integer"
                )
            if rate is not None and (not isinstance(rate, str) or rate.strip() != ""):
                dec_rate = parse_fx_rate(rate)
            else:
                dec_rate = derive_fx_rate(from_amount_minor, src_cur, to_amount_minor, dst_cur)
            resolved_to_minor = to_amount_minor
        else:
            if rate is None:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate or to_amount_minor is required")
            dec_rate = parse_fx_rate(rate)
            resolved_to_minor = convert_minor_amount(from_amount_minor, src_cur, dst_cur, dec_rate)
            if resolved_to_minor <= 0:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT, "converted target amount must be positive"
                )

        # Resolve debtor (paid_by_from) and creditor (counterparty)
        norm_debtor = validate_person_id(paid_by_from) if paid_by_from else None
        norm_creditor = validate_person_id(counterparty) if counterparty else None

        if norm_debtor is not None and norm_creditor is not None:
            if norm_debtor not in group.members or norm_creditor not in group.members:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT, "conversion participants must be group members"
                )
            if norm_debtor == norm_creditor:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT, "debtor and creditor must be different members"
                )
            debtor, creditor = norm_debtor, norm_creditor
        elif len(group.members) == 2:
            other = [m for m in group.members if m != acting_party][0]
            if norm_debtor is not None:
                if norm_debtor not in group.members:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT, "paid_by_from must be a group member"
                    )
                debtor = norm_debtor
                creditor = [m for m in group.members if m != debtor][0]
            elif norm_creditor is not None:
                if norm_creditor not in group.members:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT, "counterparty must be a group member"
                    )
                creditor = norm_creditor
                debtor = [m for m in group.members if m != creditor][0]
            else:
                bal = self.get_balances(group.id, actor_person_id)["balances"].get(src_cur, 0)
                if bal > 0:
                    debtor, creditor = other, acting_party
                elif bal < 0:
                    debtor, creditor = acting_party, other
                else:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        f"cannot infer conversion direction with zero {src_cur} balance",
                    )
        else:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                "paid_by_from and counterparty are required for groups with != 2 members",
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

        legs = (
            (leg1_id, src_cur, src_mu, from_amount_minor, debtor, creditor),
            (leg2_id, dst_cur, dst_mu, resolved_to_minor, creditor, debtor),
        )
        with self._write_lock:
            with self._write_tx() as conn:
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
                    conn.execute(
                        """
                        INSERT INTO entry_events (event_id, group_id, entry_id, action, actor_person_id, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("evt"),
                            group.id,
                            leg_id,
                            "create",
                            actor_person_id,
                            json.dumps(event_payload, sort_keys=True),
                            now,
                        ),
                    )
            self.export_group(group.id)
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

    def list_entries(
        self,
        group_id: str,
        actor_person_id: str,
        *,
        include_deleted: bool = False,
        currency: str | None = None,
        kind: EntryKind | None = None,
        limit: int = 25,
        cursor: str | None = None,
    ) -> tuple[list[EntryRecord], str | None]:
        group = self.require_member(group_id, actor_person_id)
        if limit < 1 or limit > 100:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "limit must be between 1 and 100")
        clauses = ["group_id = ?"]
        params: list[Any] = [group.id]
        if not include_deleted:
            clauses.append("deleted = 0")
        norm_currency: str | None = None
        if currency is not None:
            norm_currency = validate_currency(currency)
            clauses.append("currency = ?")
            params.append(norm_currency)
        if kind is not None:
            if kind not in {"opening", "expense", "settlement"}:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid entry kind")
            clauses.append("kind = ?")
            params.append(kind)

        scope = {
            "actor": actor_person_id,
            "group": group.id,
            "del": include_deleted,
            "cur": norm_currency,
            "kind": kind,
        }
        offset = self._verify_cursor(cursor, scope) if cursor else 0
        where = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM entries
                WHERE {where}
                ORDER BY date DESC, created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit + 1, offset],
            ).fetchall()
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            entries = self._hydrate_entries(conn, page_rows)
        next_cursor = self._sign_cursor(scope, offset + limit) if has_more else None
        return (entries, next_cursor)

    def get_balances(self, group_id: str, actor_person_id: str) -> dict[str, Any]:
        group, acting_party = self.require_access(group_id, actor_person_id)
        entries = self._all_entries_for_export(group.id)
        per_member: dict[str, dict[str, int]] = {m: {} for m in group.members}
        currencies: dict[str, int] = {}
        for entry in entries:
            if entry.deleted:
                continue
            currencies[entry.currency] = entry.minor_units
            for member in group.members:
                delta = entry.delta_for(member)
                per_member[member][entry.currency] = (
                    per_member[member].get(entry.currency, 0) + delta
                )
        for member in group.members:
            per_member[member] = dict(sorted(per_member[member].items()))
        return {
            "group_id": group.id,
            "person_id": actor_person_id,
            "acting_as": acting_party,
            "balances": per_member.get(acting_party, {}),
            "member_balances": per_member,
            "minor_units": dict(sorted(currencies.items())),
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

    # -- Attachments --

    def add_attachment(
        self,
        group_id: str,
        entry_id: str,
        actor_person_id: str,
        *,
        data: bytes,
        original_filename: str,
    ) -> AttachmentRecord:
        entry = self.get_entry(group_id, entry_id, actor_person_id)
        relpath, content_type, safe_name, size_bytes, sha256 = save_attachment_bytes(
            self.attachments_dir, data, original_filename
        )
        att_id = _new_id("att")
        now = _now_iso()
        with self._write_lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO attachments (
                    id, group_id, entry_id, original_filename, content_type,
                    size_bytes, sha256, storage_relpath, uploaded_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    att_id,
                    entry.group_id,
                    entry.id,
                    safe_name,
                    content_type,
                    size_bytes,
                    sha256,
                    relpath,
                    actor_person_id,
                    now,
                ),
            )
        return AttachmentRecord(
            id=att_id,
            group_id=entry.group_id,
            entry_id=entry.id,
            original_filename=safe_name,
            content_type=content_type,
            size_bytes=size_bytes,
            sha256=sha256,
            storage_relpath=relpath,
            uploaded_by=actor_person_id,
            created_at=now,
        )

    def get_attachment_with_bytes(
        self,
        group_id: str,
        attachment_id: str,
        actor_person_id: str,
    ) -> tuple[AttachmentRecord, bytes]:
        group = self.require_member(group_id, actor_person_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM attachments WHERE id = ? AND group_id = ?",
                (attachment_id, group.id),
            ).fetchone()
        if row is None:
            raise LedgerError(ErrorCode.NOT_FOUND, "attachment not found")
        record = AttachmentRecord(
            id=str(row["id"]),
            group_id=str(row["group_id"]),
            entry_id=str(row["entry_id"]),
            original_filename=str(row["original_filename"]),
            content_type=str(row["content_type"]),
            size_bytes=int(row["size_bytes"]),
            sha256=str(row["sha256"]),
            storage_relpath=str(row["storage_relpath"]),
            uploaded_by=str(row["uploaded_by"]),
            created_at=str(row["created_at"]),
        )
        blob = read_attachment_bytes(self.attachments_dir, record.storage_relpath)
        return (record, blob)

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

    def list_events_after(self, group_id: str, after_seq: int) -> list[EntryEventRecord]:
        gid = validate_group_id(group_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM entry_events WHERE group_id = ? AND seq > ? ORDER BY seq ASC",
                (gid, int(after_seq)),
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

    def get_entries_by_ids(self, group_id: str, entry_ids: Sequence[str]) -> dict[str, EntryRecord]:
        gid = validate_group_id(group_id)
        unique_ids = sorted(set(entry_ids))
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM entries WHERE group_id = ? AND id IN ({placeholders}) ORDER BY rowid ASC",
                [gid, *unique_ids],
            ).fetchall()
            entries = self._hydrate_entries(conn, rows)
        return {entry.id: entry for entry in entries}
