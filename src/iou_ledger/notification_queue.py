"""Durable handoff to the per-recipient, idempotent Signal Briefs publisher."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from .results import LedgerError
from .store import LedgerStore, NotificationWindow, _now_iso


@dataclass(frozen=True)
class Recipient:
    person: str
    group: str
    subject: str
    destination: str

    @property
    def key(self) -> tuple[str, str]:
        return self.person, self.group


@dataclass(frozen=True)
class Request:
    item_key: str
    body: bytes = field(repr=False)


class NotificationQueue:
    """One immutable request per watermark. Never keep a SQLite lock over HTTP."""

    def __init__(self, store: LedgerStore) -> None:
        self.store = store

    def seed(self, recipient: Recipient) -> bool:
        if self.store.get_notification_watermark(*recipient.key) is not None:
            return False
        with self.store._write_tx() as conn:
            self.store._access(conn, recipient.group, recipient.person)
            return (
                conn.execute(
                    """
                INSERT OR IGNORE INTO notification_watermarks(person_id,group_id,last_seq,updated_at)
                SELECT ?1, ?2, COALESCE(MAX(seq),0), ?3 FROM entry_events WHERE group_id=?2
                """,
                    (*recipient.key, _now_iso()),
                ).rowcount
                == 1
            )

    def _authorized(self, conn: sqlite3.Connection, key: tuple[str, str], party: str) -> bool:
        try:
            return self.store._access(conn, key[1], key[0])[1] == party
        except LedgerError:
            return False

    @staticmethod
    def _revoke(conn: sqlite3.Connection, key: tuple[str, str]) -> None:
        # Keep the range as a barrier even if the same ID is reassigned later.
        conn.execute(
            """UPDATE pending_notifications SET request_body=NULL, blocked='revoked'
                        WHERE person_id=? AND group_id=?""",
            key,
        )

    def reconcile(self, subscribers: dict[str, str], destination: str) -> None:
        """Include people and groups that no longer appear in the poll."""
        with self.store._write_tx() as conn:
            rows = conn.execute("""SELECT person_id,group_id,subject_id,destination,acting_party
                FROM pending_notifications WHERE request_body IS NOT NULL""").fetchall()
            for person, group, subject, target, party in rows:
                if (
                    subscribers.get(person) != subject
                    or target != destination
                    or not self._authorized(conn, (person, group), party)
                ):
                    self._revoke(conn, (person, group))

    def reserve(
        self, recipient: Recipient, window: NotificationWindow, request: Request | None
    ) -> None:
        """A no-op may advance only if no other poll has reserved this range."""
        with self.store._write_tx() as conn:
            row = conn.execute(
                """SELECT last_seq FROM notification_watermarks
                WHERE person_id=?1 AND group_id=?2 AND NOT EXISTS (
                    SELECT 1 FROM pending_notifications WHERE person_id=?1 AND group_id=?2
                )""",
                recipient.key,
            ).fetchone()
            if (
                row is None
                or row[0] != window.watermark
                or not self._authorized(conn, recipient.key, window.acting_party)
            ):
                return
            end = window.events[-1].seq
            if request is None:
                self._advance(conn, recipient.key, end)
                return
            conn.execute(
                """
                INSERT INTO pending_notifications
                (person_id, group_id, previous_seq, end_seq, subject_id, acting_party,
                 destination, item_key, request_body, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    *recipient.key,
                    window.watermark,
                    end,
                    recipient.subject,
                    window.acting_party,
                    recipient.destination,
                    request.item_key,
                    request.body,
                    _now_iso(),
                ),
            )

    def state(self, recipient: Recipient) -> Literal["empty", "blocked", "ready"]:
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT blocked FROM pending_notifications WHERE person_id=? AND group_id=?",
                recipient.key,
            ).fetchone()
        if row is None:
            return "empty"
        return "blocked" if row[0] is not None else "ready"

    def for_send(self, recipient: Recipient) -> Request | None:
        with self.store._write_tx() as conn:
            row = conn.execute(
                """SELECT p.*, w.last_seq FROM pending_notifications p
                JOIN notification_watermarks w USING(person_id,group_id)
                WHERE person_id=? AND group_id=?""",
                recipient.key,
            ).fetchone()
            if row is None or row["blocked"] is not None:
                return None
            if (
                row["subject_id"] != recipient.subject
                or row["destination"] != recipient.destination
                or row["previous_seq"] != row["last_seq"]
                or not self._authorized(conn, recipient.key, row["acting_party"])
            ):
                self._revoke(conn, recipient.key)
                return None
            return Request(row["item_key"], row["request_body"])

    @staticmethod
    def _advance(conn: sqlite3.Connection, key: tuple[str, str], end: int) -> None:
        conn.execute(
            """UPDATE notification_watermarks SET last_seq=?,updated_at=?
            WHERE person_id=? AND group_id=?""",
            (end, _now_iso(), *key),
        )

    def finish(self, recipient: Recipient, request: Request, *, failure: str | None = None) -> bool:
        """Ignore stale replies. Only the matching reservation can advance its watermark."""
        with self.store._write_tx() as conn:
            row = conn.execute(
                """SELECT end_seq FROM pending_notifications
                JOIN notification_watermarks USING(person_id,group_id)
                WHERE person_id=? AND group_id=? AND item_key=? AND previous_seq=last_seq
                AND blocked IS NULL""",
                (*recipient.key, request.item_key),
            ).fetchone()
            if row is None:
                return False
            if failure:
                conn.execute(
                    "UPDATE pending_notifications SET blocked=? WHERE person_id=? AND group_id=?",
                    (failure, *recipient.key),
                )
                return False
            self._advance(conn, recipient.key, row[0])
            conn.execute(
                "DELETE FROM pending_notifications WHERE person_id=? AND group_id=?", recipient.key
            )
            return True

    def metrics(self) -> dict[str, int]:
        with self.store._connect() as conn:
            row = conn.execute("""SELECT COUNT(*), COUNT(blocked), IFNULL(SUM(length(request_body)),0),
                MAX(0,IFNULL(unixepoch('now')-unixepoch(MIN(created_at)),0))
                FROM pending_notifications""").fetchone()
            return dict(
                zip(
                    ("pending", "blocked", "pending_bytes", "oldest_pending_seconds"),
                    row,
                    strict=True,
                )
            )
