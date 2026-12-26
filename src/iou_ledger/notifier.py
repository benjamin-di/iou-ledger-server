"""Optional coalescing external brief publisher for shared IOU group updates."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .build_identity import BUILD
from .history import describe_changes
from .models import (
    MONEY_FIELDS,
    EntryEventRecord,
    EntryRecord,
    GroupRecord,
    format_money,
    validate_person_id,
)
from .notification_queue import NotificationQueue, Recipient, Request
from .results import LedgerError
from .settings import Settings
from .store import LedgerStore, NotificationWindow

logger = logging.getLogger("iou_ledger.notifier")

_IMMEDIATE_ACTIONS: frozenset[str] = frozenset(
    {"edit", "flag", "resolve_flag", "delete", "undo_delete"}
)
_FX_GROUPED_ACTIONS: frozenset[str] = frozenset(
    {"create", "delete", "undo_delete", "flag", "resolve_flag"}
)


def _parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_signed_money(amount_minor: int, currency: str) -> str:
    if amount_minor > 0:
        return f"+{format_money(amount_minor, currency)}"
    return format_money(amount_minor, currency)


def _sanitize_header_text(raw: str, *, max_len: int = 200) -> str:
    """Strip CR/LF and control characters and collapse whitespace for RFC-safe mail headers."""
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in raw)
    return " ".join(cleaned.split())[:max_len]


def _is_suppressed_by_prefs(sub: dict[str, Any], now_utc: datetime) -> bool:
    tz_name = str(sub.get("timezone") or "UTC").strip() or "UTC"
    try:
        local_now = now_utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        local_now = now_utc.astimezone(timezone.utc)
    today = local_now.date().isoformat()
    for field in ("pause_until", "global_pause_until"):
        val = str(sub.get(field) or "").strip()
        if val and val >= today:
            return True
    if bool(sub.get("weekdays_only")) and local_now.weekday() >= 5:
        return True
    return False


def _make_item_key(group_id: str, from_seq: int, to_seq: int) -> str:
    key = f"split:{group_id}:{from_seq}-{to_seq}"
    if len(key) <= 160:
        return key
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"split:{digest}:{from_seq}-{to_seq}"


def _display_name(person_id: str, names: dict[str, str]) -> str:
    return names.get(person_id) or person_id


def _payload_text(event: EntryEventRecord, key: str) -> str:
    val = event.payload.get(key)
    return val.strip() if isinstance(val, str) else ""


def _with_note(detail: str, note: str) -> str:
    return f"{detail}: {note}" if note else detail


@dataclass(frozen=True)
class _DigestItem:
    category: str  # "expense" | "settlement_fx" | "edit" | "flag" | "deletion"
    date: str
    actor_id: str
    title: str
    detail: str
    amount_text: str
    delta_text: str
    currency: str = ""
    delta_minor: int = 0


def _edit_effect(event: EntryEventRecord, party: str) -> tuple[int, int]:
    """Return the party's (before, after) balance effect of the entry this edit changed."""

    def effect(side: str) -> int:
        entry = event.payload[side]
        paid = entry["amount_minor"] if entry["paid_by"] == party else 0
        return int(paid - entry["shares"].get(party, 0))

    return (effect("before"), effect("after"))


def _affects_party(
    event: EntryEventRecord,
    entries_by_id: dict[str, EntryRecord],
    legs_by_pair: dict[str, list[EntryRecord]],
    acting_party: str,
) -> bool:
    """Return True when the event concerns money that changes acting_party's balance."""
    entry = entries_by_id.get(event.entry_id)
    if entry is None or event.action == "reverse":
        # The reversal itself is a new entry and is announced as one.
        return False
    if event.action == "edit":
        return bool(MONEY_FIELDS & set(event.changes)) and any(_edit_effect(event, acting_party))
    if entry.fx_pair_id:
        legs = legs_by_pair[entry.fx_pair_id]
        return any(leg.delta_for(acting_party) != 0 for leg in legs)
    return entry.delta_for(acting_party) != 0


def _build_digest_items(
    other_events: list[EntryEventRecord],
    entries_by_id: dict[str, EntryRecord],
    legs_by_pair: dict[str, list[EntryRecord]],
    acting_party: str,
    names: dict[str, str],
    *,
    all_events: list[EntryEventRecord] | None = None,
) -> list[_DigestItem]:
    """Normalize raw entry_events into concise digest items.

    - Collapses same-batch create + delete churn (even across actors) when final state is delete.
    - Keeps only the final delete/undo_delete state per entry/FX pair in a batch.
    - Groups 2-leg FX conversions by fx_pair_id across all actions in canonical rowid order.
    """
    lifecycle_events = all_events if all_events is not None else other_events
    all_actions_by_entry: dict[str, list[str]] = {}
    for ev in lifecycle_events:
        all_actions_by_entry.setdefault(ev.entry_id, []).append(ev.action)

    collapsed_entries: set[str] = {
        eid
        for eid, actions in all_actions_by_entry.items()
        if "create" in actions and actions[-1] == "delete"
    }

    # For delete/undo_delete transitions on pre-existing entries, emit only the final state.
    final_del_seq_by_key: dict[str, int] = {}
    for ev in other_events:
        if ev.entry_id in collapsed_entries:
            continue
        if ev.action in {"delete", "undo_delete"}:
            entry = entries_by_id.get(ev.entry_id)
            key = f"fx:{entry.fx_pair_id}" if (entry and entry.fx_pair_id) else f"e:{ev.entry_id}"
            final_del_seq_by_key[key] = ev.seq

    created_here = {ev.entry_id for ev in other_events if ev.action == "create"}
    items: list[_DigestItem] = []
    seen_fx_actions: set[tuple[str, str]] = set()
    seen_entry_actions: set[tuple[str, str]] = set()

    for ev in other_events:
        if ev.entry_id in collapsed_entries:
            continue
        entry = entries_by_id.get(ev.entry_id)
        if entry is None:
            continue

        if ev.action == "undo_delete" and ev.entry_id in created_here:
            continue  # Announced as new in this batch, which already counts it once.

        if ev.action in {"delete", "undo_delete"}:
            del_key = f"fx:{entry.fx_pair_id}" if entry.fx_pair_id else f"e:{ev.entry_id}"
            if ev.seq != final_del_seq_by_key.get(del_key):
                continue

        if entry.fx_pair_id and ev.action in _FX_GROUPED_ACTIONS:
            fx_key = (entry.fx_pair_id, ev.action)
            if fx_key in seen_fx_actions:
                continue
            seen_fx_actions.add(fx_key)
            legs = legs_by_pair[entry.fx_pair_id]
            if len(legs) == 2:
                leg_a, leg_b = legs
                amt_text = (
                    f"{format_money(leg_a.amount_minor, leg_a.currency)} -> "
                    f"{format_money(leg_b.amount_minor, leg_b.currency)}"
                )
                d_a = leg_a.delta_for(acting_party)
                d_b = leg_b.delta_for(acting_party)
                delta_text = ", ".join(
                    [
                        _format_signed_money(d_a, leg_a.currency),
                        _format_signed_money(d_b, leg_b.currency),
                    ]
                )
                desc = leg_a.description.strip() or "FX balance conversion"
                actor_name = _display_name(ev.actor_person_id, names)
                if ev.action == "create":
                    items.append(
                        _DigestItem(
                            category="settlement_fx",
                            date=leg_a.date,
                            actor_id=ev.actor_person_id,
                            title=desc,
                            detail=f"FX conversion by {actor_name}",
                            amount_text=amt_text,
                            delta_text=delta_text,
                        )
                    )
                elif ev.action == "delete":
                    items.append(
                        _DigestItem(
                            category="deletion",
                            date=leg_a.date,
                            actor_id=ev.actor_person_id,
                            title=f"Deleted FX: {desc}",
                            detail=_with_note(
                                f"Deleted by {actor_name}", _payload_text(ev, "reason")
                            ),
                            amount_text=amt_text,
                            delta_text="",
                        )
                    )
                elif ev.action == "undo_delete":
                    items.append(
                        _DigestItem(
                            category="deletion",
                            date=leg_a.date,
                            actor_id=ev.actor_person_id,
                            title=f"Restored FX: {desc}",
                            detail=f"Restored by {actor_name}",
                            amount_text=amt_text,
                            delta_text=delta_text,
                        )
                    )
                elif ev.action == "flag":
                    reason = _payload_text(ev, "reason") or leg_a.flag_reason or ""
                    detail = f"FX flagged by {actor_name}" + (f": {reason}" if reason else "")
                    items.append(
                        _DigestItem(
                            category="flag",
                            date=leg_a.date,
                            actor_id=ev.actor_person_id,
                            title=desc,
                            detail=detail,
                            amount_text=amt_text,
                            delta_text=delta_text,
                        )
                    )
                elif ev.action == "resolve_flag":
                    resolution = _payload_text(ev, "resolution") or leg_a.flag_resolution or ""
                    detail = f"FX flag resolved by {actor_name}" + (
                        f": {resolution}" if resolution else ""
                    )
                    items.append(
                        _DigestItem(
                            category="flag",
                            date=leg_a.date,
                            actor_id=ev.actor_person_id,
                            title=desc,
                            detail=detail,
                            amount_text=amt_text,
                            delta_text=delta_text,
                        )
                    )
                continue

        if ev.action == "edit":
            before, after = _edit_effect(ev, acting_party)
            detail = "; ".join(describe_changes(ev, names))
            items.append(
                _DigestItem(
                    category="edit",
                    date=entry.date,
                    actor_id=ev.actor_person_id,
                    title=entry.description.strip() or entry.kind_label.capitalize(),
                    detail=_with_note(
                        f"Corrected by {_display_name(ev.actor_person_id, names)}",
                        " · ".join(part for part in (detail, _payload_text(ev, "reason")) if part),
                    ),
                    amount_text=_format_signed_money(after, ev.payload["after"]["currency"]),
                    delta_text=f"was {_format_signed_money(before, ev.payload['before']['currency'])}",
                )
            )
            continue

        dedup_key = (ev.entry_id, ev.action)
        if dedup_key in seen_entry_actions:
            continue
        seen_entry_actions.add(dedup_key)

        desc = entry.description.strip() or entry.kind_label.capitalize()
        actor_name = _display_name(ev.actor_person_id, names)
        payer_name = _display_name(entry.paid_by, names)
        amt_text = format_money(entry.amount_minor, entry.currency)
        delta_minor = entry.delta_for(acting_party)
        delta_text = _format_signed_money(delta_minor, entry.currency)

        if ev.action == "create":
            category = "settlement_fx" if entry.kind == "settlement" else "expense"
            if entry.reverses_entry_id:
                detail = _with_note(f"Cancelled by {actor_name}", entry.notes)
            elif entry.kind == "settlement":
                detail = f"Settlement paid by {payer_name}"
            else:
                detail = f"Paid by {payer_name}"
            if ev.actor_person_id != entry.paid_by and not entry.reverses_entry_id:
                detail += f" (logged by {actor_name})"
            items.append(
                _DigestItem(
                    category=category,
                    date=entry.date,
                    actor_id=ev.actor_person_id,
                    title=desc,
                    detail=detail,
                    amount_text=amt_text,
                    delta_text=delta_text,
                    currency=entry.currency,
                    delta_minor=delta_minor,
                )
            )
        elif ev.action == "flag":
            reason = _payload_text(ev, "reason") or entry.flag_reason or ""
            detail = f"Flagged by {actor_name}" + (f": {reason}" if reason else "")
            items.append(
                _DigestItem(
                    category="flag",
                    date=entry.date,
                    actor_id=ev.actor_person_id,
                    title=desc,
                    detail=detail,
                    amount_text=amt_text,
                    delta_text=delta_text,
                )
            )
        elif ev.action == "resolve_flag":
            resolution = _payload_text(ev, "resolution") or entry.flag_resolution or ""
            detail = f"Flag resolved by {actor_name}" + (f": {resolution}" if resolution else "")
            items.append(
                _DigestItem(
                    category="flag",
                    date=entry.date,
                    actor_id=ev.actor_person_id,
                    title=desc,
                    detail=detail,
                    amount_text=amt_text,
                    delta_text=delta_text,
                )
            )
        elif ev.action == "delete":
            items.append(
                _DigestItem(
                    category="deletion",
                    date=entry.date,
                    actor_id=ev.actor_person_id,
                    title=f"Deleted: {desc}",
                    detail=_with_note(
                        f"Deleted by {actor_name} (was paid by {payer_name})",
                        _payload_text(ev, "reason"),
                    ),
                    amount_text=amt_text,
                    delta_text="",
                )
            )
        elif ev.action == "undo_delete":
            items.append(
                _DigestItem(
                    category="deletion",
                    date=entry.date,
                    actor_id=ev.actor_person_id,
                    title=f"Restored: {desc}",
                    detail=f"Restored by {actor_name} (paid by {payer_name})",
                    amount_text=amt_text,
                    delta_text=delta_text,
                    currency=entry.currency,
                    delta_minor=delta_minor,
                )
            )

    return items


def _render_subject(
    group: GroupRecord,
    items: list[_DigestItem],
    names: dict[str, str],
) -> str:
    actors = sorted({_display_name(it.actor_id, names) for it in items})
    actor_label = actors[0] if len(actors) == 1 else f"{actors[0]} +{len(actors) - 1}"
    if len(items) == 1:
        it = items[0]
        if it.category == "flag":
            raw = f"[Split · {group.name}] {actor_label}: {it.title} (flag update)"
        elif it.category == "edit":
            raw = f'[Split · {group.name}] {actor_label} corrected "{it.title}"'
        elif it.category == "deletion":
            raw = f"[Split · {group.name}] {it.title}"
        else:
            suffix = f" ({it.delta_text})" if it.delta_text else ""
            raw = f'[Split · {group.name}] {actor_label} added "{it.title}"{suffix}'
        return _sanitize_header_text(raw)

    # Only include a single-currency net suffix when every item in the batch is in that currency.
    net_suffix = ""
    if all(it.currency for it in items):
        currencies = {it.currency for it in items}
        if len(currencies) == 1:
            cur = next(iter(currencies))
            total_delta = sum(it.delta_minor for it in items)
            if total_delta != 0:
                net_suffix = f" ({_format_signed_money(total_delta, cur)} net)"
    raw = f"[Split · {group.name}] {len(items)} updates from {actor_label}{net_suffix}"
    return _sanitize_header_text(raw)


# Signal Briefs checks the entire UTF-8 JSON envelope, including Markdown and metadata.
_MAX_PUBLISH_BYTES = 5 * 1024 * 1024


class _DigestTooLarge(ValueError):
    pass


def _group_url(public_url: str, group: GroupRecord) -> str:
    if public_url.startswith(("https://", "http://")):
        return f"{public_url.rstrip('/')}/groups/{group.id}"
    return ""


def _render_email(
    *,
    group: GroupRecord,
    items: list[_DigestItem],
    balances: dict[str, int],
    acting_party: str,
    recipient_person_id: str,
    names: dict[str, str],
    public_url: str,
    preview: int | None = None,
) -> tuple[str, str, str, dict[str, Any]]:
    subject = _render_subject(group, items, names)
    group_url = _group_url(public_url, group)
    shown = items if preview is None else items[:preview]

    bal_lines_html: list[str] = []
    bal_lines_md: list[str] = []
    nonzero = [(cur, amt) for cur, amt in sorted(balances.items()) if amt != 0]
    if not nonzero:
        bal_lines_html.append(
            '<span class="bull-lbl" style="color:#15803d;font-weight:600;">All settled (0 balance)</span>'
        )
        bal_lines_md.append("- All settled (0 balance)")
    else:
        for cur, amt in nonzero:
            formatted = format_money(abs(amt), cur)
            if amt > 0:
                text = f"You are owed {formatted}"
                color = "#15803d"
                cls = "bull-lbl"
            else:
                text = f"You owe {formatted}"
                color = "#b91c1c"
                cls = "bear-lbl"
            bal_lines_html.append(
                f'<span class="{cls}" style="color:{color};font-weight:600;">{html.escape(text)}</span>'
            )
            bal_lines_md.append(f"- {text}")

    delegate_note_html = ""
    delegate_note_md = ""
    if acting_party != recipient_person_id:
        party_label = _display_name(acting_party, names)
        delegate_note_html = (
            f'<div class="muted" style="font-size:12px;color:#64748b;margin-top:4px;">'
            f"Balances shown for {html.escape(party_label)} (delegate view)</div>"
        )
        delegate_note_md = f"\n_Balances shown for {party_label} (delegate view)_\n"

    sections: list[tuple[str, str]] = [
        ("flag", "Flags & Review"),
        ("expense", "New Expenses"),
        ("settlement_fx", "Settlements & FX Conversions"),
        ("edit", "Corrections"),
        ("deletion", "Deletions & Restores"),
    ]

    sec_html_parts: list[str] = []
    sec_md_parts: list[str] = []
    if preview is not None:
        notice = f"Showing {len(shown)} of {len(items)} updates"
        sec_html_parts.append(f"<p><strong>{notice}</strong></p>")
        sec_md_parts.append(f"**{notice}**")
        if not group_url:
            sec_html_parts.append("<p>Open the group in Split for details.</p>")

    remaining = _MAX_PUBLISH_BYTES
    for cat_key, heading in sections:
        cat_items = [it for it in shown if it.category == cat_key]
        if not cat_items:
            continue
        rows_html: list[str] = []
        sec_md_parts.append(f"\n### {heading}\n")
        for it in cat_items:
            delta_cell = (
                f'<div class="secondary" style="font-size:12px;color:#363c44;">{html.escape(it.delta_text)}</div>'
                if it.delta_text
                else ""
            )
            rows_html.append(
                "<tr>"
                f'<td class="rule" style="padding:9px 0;border-bottom:1px solid #dce1e5;vertical-align:top;">'
                f'<div style="font-weight:600;">{html.escape(it.title)}</div>'
                f'<div class="muted" style="font-size:12px;color:#62676f;">{html.escape(it.date)} · {html.escape(it.detail)}</div>'
                "</td>"
                f'<td class="rule" style="padding:9px 0 9px 12px;border-bottom:1px solid #dce1e5;text-align:right;white-space:nowrap;vertical-align:top;">'
                f'<div style="font-weight:600;">{html.escape(it.amount_text)}</div>'
                f"{delta_cell}"
                "</td>"
                "</tr>"
            )
            delta_md = f" | your share: {it.delta_text}" if it.delta_text else ""
            sec_md_parts.append(
                f"- **{it.date}** {it.title} — {it.detail} ({it.amount_text}{delta_md})"
            )
            # These rows alone give a lower bound. Stop before building an
            # unbounded digest, then check the exact serialized request below.
            remaining -= len(rows_html[-1].encode()) + len(sec_md_parts[-1].encode())
            if remaining < 0:
                raise _DigestTooLarge
        sec_html_parts.append(
            f'<h3 class="rule" style="margin:22px 0 8px 0;font-size:13px;font-weight:700;'
            f"border-bottom:1px solid #dce1e5;padding-bottom:5px;"
            f'text-transform:uppercase;letter-spacing:0.07em;">{html.escape(heading)}</h3>'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;">' + "".join(rows_html) + "</table>"
        )

    body_html = (
        f'<h2 style="margin:0 0 12px 0;font-size:18px;line-height:1.35;">'
        f"{html.escape(subject)}</h2>"
        '<div class="card" style="padding:12px 14px;background:#fbfbfc;border:1px solid #e2e6ea;'
        'border-radius:8px;">'
        '<div class="muted" style="font-size:12px;color:#62676f;margin-bottom:4px;">'
        "Current Net Balance</div>"
        f'<div style="font-size:15px;">{" &nbsp;·&nbsp; ".join(bal_lines_html)}</div>'
        f"{delegate_note_html}"
        "</div>" + "".join(sec_html_parts)
    )
    preheader = " · ".join(bal_lines_md) if bal_lines_md else subject
    n_items = len(items)
    header = {
        "kicker": f"Split · {group.name}",
        "summary_line": f"{n_items} {'update' if n_items == 1 else 'updates'}",
        "preheader": preheader[:200],
    }

    rendered_md = (
        f"# {subject}\n\n"
        "**Current Net Balance**\n"
        + "\n".join(bal_lines_md)
        + delegate_note_md
        + "\n"
        + "\n".join(sec_md_parts)
        + (
            f"\n\nOpen in Split: {group_url}\n"
            if group_url
            else "\n\nOpen the group in Split for details.\n"
        )
    )
    return subject, body_html, rendered_md, header


def _render_request(
    *,
    group: GroupRecord,
    items: list[_DigestItem],
    balances: dict[str, int],
    acting_party: str,
    recipient_person_id: str,
    names: dict[str, str],
    public_url: str,
    person_sub: str,
    item_key: str,
) -> bytes:
    """Serialize once for persistence and transmission, preserving whole digest items."""
    group_url = _group_url(public_url, group)
    count = len(items)
    summary = f"{count} {'update' if count == 1 else 'updates'}"
    preview: int | None = None
    while True:
        try:
            subject, body_html, rendered_md, header = _render_email(
                group=group,
                items=items,
                balances=balances,
                acting_party=acting_party,
                recipient_person_id=recipient_person_id,
                names=names,
                public_url=public_url,
                preview=preview,
            )
        except _DigestTooLarge:
            pass
        else:
            payload = {
                "person_sub": person_sub,
                "item_key": item_key,
                "subject": subject,
                "body_html": body_html,
                "header": header,
                "rendered_md": rendered_md,
                "n_new": count,
                "deliver": True,
                "producer": {
                    "service": BUILD.service,
                    "version": BUILD.version,
                    "source_revision": BUILD.source_revision,
                },
                "footer": {
                    "scope_summary": f"{group.name} · {summary}" if group.name else summary,
                    "extra_links": [{"label": "Open in Split", "url": group_url}]
                    if group_url
                    else [],
                },
            }
            data = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
            if len(data) <= _MAX_PUBLISH_BYTES:
                return data
        if preview == 0:
            raise _DigestTooLarge("Notification summary exceeds the publish limit")
        # Bound additional attempts even if the summary itself is too large.
        preview = min(50, count - 1) if preview is None else preview // 2


def render_sample_email(public_url: str) -> tuple[str, str, dict[str, Any]]:
    """Render a pure synthetic Split Updates email fragment + header."""
    sample_group = GroupRecord(
        id="sample-group",
        name="Weekend Trip",
        created_at="2026-01-15T10:00:00Z",
    )
    sample_items = [
        _DigestItem(
            category="expense",
            title="Dinner at Harbor Bistro",
            date="2026-01-15",
            detail="Added by Alex · Paid by Alex (split 50/50)",
            amount_text="HK$480.00",
            delta_text="−HK$240.00",
            delta_minor=-24000,
            currency="HKD",
            actor_id="alex",
        ),
        _DigestItem(
            category="settlement_fx",
            title="Bank transfer settlement",
            date="2026-01-15",
            detail="Recorded by Alex",
            amount_text="HK$100.00",
            delta_text="+HK$100.00",
            delta_minor=10000,
            currency="HKD",
            actor_id="alex",
        ),
    ]
    subject, body_html, _md, header = _render_email(
        group=sample_group,
        items=sample_items,
        balances={"HKD": -14000},
        acting_party="sam",
        recipient_person_id="sam",
        names={"alex": "Alex", "sam": "Sam"},
        public_url=public_url or "https://split.example.test",
    )
    return subject, body_html, header


class _SubscriberChanged(Exception):
    """The initial group list no longer belongs to an active subscriber."""


class SplitNotifier:
    """Polls entry_events and publishes coalesced per-person updates to an external brief server."""

    def __init__(
        self,
        settings: Settings,
        store: LedgerStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._queue = NotificationQueue(store)
        # Bind retries to the original server and brief without storing URL credentials.
        self._destination = hashlib.sha256(
            f"{settings.briefs_url.rstrip('/')}/{settings.briefs_slug}".encode()
        ).hexdigest()
        self._transport = transport
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def _client(self) -> httpx.AsyncClient:
        headers = {
            "Authorization": f"Bearer {self._settings.briefs_token}",
            "Accept": "application/json",
        }
        return httpx.AsyncClient(
            base_url=self._settings.briefs_url,
            timeout=20.0,
            headers=headers,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
        )

    async def _fetch_subscribers(
        self, client: httpx.AsyncClient, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        slug = self._settings.briefs_slug
        params = {"at": now_utc.isoformat()} if now_utc is not None else None
        resp = await client.get(f"/internal/external/{slug}/subscribers", params=params)
        resp.raise_for_status()
        body = resp.json()
        subs = body.get("subscribers") if isinstance(body, dict) else None
        if not isinstance(subs, list) or any(not isinstance(sub, dict) for sub in subs):
            raise ValueError("invalid subscriber response")
        return subs

    @staticmethod
    def _audience(subscribers: list[dict[str, Any]]) -> dict[str, str]:
        identities: dict[str, str] = {}
        for sub in subscribers:
            pid, subject = sub.get("person_id"), sub.get("person_sub")
            # A malformed roster is not evidence that a subscriber opted out.
            if (
                not isinstance(pid, str)
                or not isinstance(subject, str)
                or not subject.strip()
                or not isinstance(sub.get("enabled", True), bool)
                or ("eligible" in sub and not isinstance(sub["eligible"], bool))
            ):
                raise ValueError("invalid subscriber identity or status")
            if not pid.strip():
                continue  # Some subscriptions have no linked ledger identity.
            pid = pid.strip()
            if pid in identities:
                raise ValueError("ambiguous subscriber mapping")
            if sub.get("enabled", True) is True:
                identities[pid] = subject.strip()
        return identities

    @staticmethod
    def _suppressed(sub: dict[str, Any], now: datetime) -> bool:
        eligible = sub.get("eligible")
        return not eligible if isinstance(eligible, bool) else _is_suppressed_by_prefs(sub, now)

    async def _deliver(
        self, client: httpx.AsyncClient, recipient: Recipient, stats: dict[str, int]
    ) -> None:
        # Rendering or a prior failed attempt may have outlived a subscription.
        now = self._now_fn()
        subscribers = await self._fetch_subscribers(client, now_utc=now)
        active = self._audience(subscribers)
        if active.get(recipient.person) != recipient.subject:
            await asyncio.to_thread(self._queue.reconcile, active, self._destination)
            raise _SubscriberChanged
        sub = next(
            s
            for s in subscribers
            if str(s.get("person_id")).strip() == recipient.person
            and s.get("enabled", True) is True
        )
        if self._suppressed(sub, now):
            stats["skipped"] += 1
            return
        request = await asyncio.to_thread(self._queue.for_send, recipient)
        if request is None:
            return
        response = await client.post(
            f"/internal/external/{self._settings.briefs_slug}/publish",
            content=request.body,
            headers={"Content-Type": "application/json"},
        )
        if response.status_code in (408, 429) or response.status_code >= 500:
            response.raise_for_status()
        failure = None
        if not response.is_success:
            failure = f"http_{response.status_code}"
        else:
            try:
                data = response.json()
            except ValueError:
                data = None
            if (
                not isinstance(data, dict)
                or data.get("ok") is not True
                or not isinstance(data.get("run_id"), str)
                or not data["run_id"].strip()
            ):
                failure = "invalid_receipt"
        accepted = await asyncio.to_thread(self._queue.finish, recipient, request, failure=failure)
        if failure:
            logger.warning("notifier.publish_blocked reason=%s", failure)
            stats["errors"] += 1
        elif accepted:
            if data.get("delivery_state") == "suppressed":
                stats["suppressed"] += 1
            else:
                stats["published"] += 1

    async def publish_sample(self) -> bool:
        """Best-effort push of a synthetic sample preview to Signal Briefs."""
        if not self._settings.briefs_url or not self._settings.briefs_token:
            return False
        slug = self._settings.briefs_slug
        subject, body_html, header = render_sample_email(self._settings.public_url)
        try:
            async with self._client() as client:
                resp = await client.put(
                    f"/internal/external/{slug}/sample",
                    json={"subject": subject, "body_html": body_html, "header": header},
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict) or body.get("ok") is not True:
                    raise RuntimeError(f"sample push not confirmed: {body}")
            logger.info("notifier.sample_published slug=%s", slug)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("notifier.sample_push_failed slug=%s err=%s", slug, exc)
            return False

    def _should_flush(
        self,
        other_events: list[EntryEventRecord],
        entries_by_id: dict[str, EntryRecord],
        now_utc: datetime,
    ) -> bool:
        for ev in other_events:
            if ev.action in _IMMEDIATE_ACTIONS:
                return True
            entry = entries_by_id.get(ev.entry_id)
            if entry is not None and (entry.kind == "settlement" or entry.fx_pair_id is not None):
                return True

        first_ts = _parse_iso_utc(other_events[0].created_at)
        latest_ts = _parse_iso_utc(other_events[-1].created_at)
        quiet_elapsed = (now_utc - latest_ts).total_seconds()
        total_elapsed = (now_utc - first_ts).total_seconds()
        return (
            quiet_elapsed >= self._settings.notify_debounce_seconds
            or total_elapsed >= self._settings.notify_max_wait_seconds
        )

    def _prepare(self, recipient: Recipient, window: NotificationWindow, now_utc: datetime) -> bool:
        """Reserve the complete digest or consume an irrelevant window. False means debounce."""
        group, acting_party = window.group, window.acting_party
        events, entries_by_id = window.events, window.entries
        other_events = [e for e in events if e.actor_person_id != recipient.person]
        # Preserve entries.rowid order (from leg, then to leg) even when event order differs.
        legs_by_pair: dict[str, list[EntryRecord]] = {}
        for leg in entries_by_id.values():
            if leg.fx_pair_id:
                legs_by_pair.setdefault(leg.fx_pair_id, []).append(leg)

        # An entry someone else created in this batch is news in its final state only.
        created_here = {e.entry_id for e in other_events if e.action == "create"}
        relevant_events = [
            e
            for e in other_events
            if _affects_party(e, entries_by_id, legs_by_pair, acting_party)
            and not (e.action == "edit" and e.entry_id in created_here)
        ]
        if relevant_events and not self._should_flush(relevant_events, entries_by_id, now_utc):
            return False
        items = _build_digest_items(
            relevant_events,
            entries_by_id,
            legs_by_pair,
            acting_party,
            window.names,
            all_events=events,
        )
        request = None
        if items:
            key = _make_item_key(group.id, relevant_events[0].seq, events[-1].seq)
            body = _render_request(
                group=group,
                items=items,
                balances=window.balances,
                acting_party=acting_party,
                recipient_person_id=recipient.person,
                names=window.names,
                public_url=self._settings.public_url,
                person_sub=recipient.subject,
                item_key=key,
            )
            request = Request(key, body)
        self._queue.reserve(recipient, window, request)
        return True

    async def _process_group(
        self,
        client: httpx.AsyncClient,
        *,
        recipient: Recipient,
        suppressed: bool,
        now_utc: datetime,
        stats: dict[str, int],
    ) -> None:
        if await asyncio.to_thread(self._queue.seed, recipient):
            stats["seeded"] += 1
            return
        if suppressed:
            stats["skipped"] += 1
            return
        state = await asyncio.to_thread(self._queue.state, recipient)
        if state == "blocked":
            return
        if state == "empty":
            window = await asyncio.to_thread(self._store.notification_window, *recipient.key)
            if window is None:
                return
            if not await asyncio.to_thread(self._prepare, recipient, window, now_utc):
                stats["deferred"] += 1
                return
            if await asyncio.to_thread(self._queue.state, recipient) != "ready":
                return
        await self._deliver(client, recipient, stats)

    async def run_once(self) -> dict[str, int]:
        """Run one poll-and-publish pass across all active subscribers."""
        stats = {
            "subscribers": 0,
            "seeded": 0,
            "published": 0,
            "suppressed": 0,
            "deferred": 0,
            "skipped": 0,
            "errors": 0,
        }
        if not self._settings.notifications_enabled:
            return stats

        now_utc = self._now_fn()
        async with self._client() as client:
            subscribers = await self._fetch_subscribers(client, now_utc=now_utc)
            stats["subscribers"] = len(subscribers)

            active = self._audience(subscribers)
            await asyncio.to_thread(self._queue.reconcile, active, self._destination)
            for sub in subscribers:
                raw_pid = str(sub.get("person_id") or "").strip()
                if raw_pid not in active or sub.get("enabled", True) is not True:
                    stats["skipped"] += 1
                    continue
                try:
                    person_id = validate_person_id(raw_pid)
                except LedgerError:
                    stats["skipped"] += 1
                    continue
                suppressed = self._suppressed(sub, now_utc)
                try:
                    groups = await asyncio.to_thread(self._store.list_groups_for_person, person_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("notifier.list_groups_failed error=%s", type(exc).__name__)
                    stats["errors"] += 1
                    continue

                for group in groups:
                    try:
                        await self._process_group(
                            client,
                            recipient=Recipient(
                                person_id, group.id, active[raw_pid], self._destination
                            ),
                            suppressed=suppressed,
                            now_utc=now_utc,
                            stats=stats,
                        )
                    except _SubscriberChanged:
                        # Avoid reserving any more groups from the stale roster.
                        stats["skipped"] += 1
                        break
                    except Exception as exc:  # noqa: BLE001
                        reason = (
                            f"http_{exc.response.status_code}"
                            if isinstance(exc, httpx.HTTPStatusError)
                            else type(exc).__name__
                        )
                        logger.warning("notifier.group_failed error=%s", reason)
                        stats["errors"] += 1

        stats.update(await asyncio.to_thread(self._queue.metrics))
        return stats

    async def serve_forever(self, stop_event: asyncio.Event) -> None:
        """Continuously poll for ledger activity until stop_event is set."""
        logger.info(
            "notifier.start slug=%s poll_seconds=%.1f debounce=%ds max_wait=%ds",
            self._settings.briefs_slug,
            self._settings.notify_poll_seconds,
            self._settings.notify_debounce_seconds,
            self._settings.notify_max_wait_seconds,
        )
        await self.publish_sample()
        while not stop_event.is_set():
            try:
                stats = await self.run_once()
                if (
                    stats["published"]
                    or stats["seeded"]
                    or stats["errors"]
                    or stats["suppressed"]
                    or stats.get("pending")
                ):
                    logger.info("notifier.tick %s", stats)
            except Exception as exc:  # noqa: BLE001
                logger.warning("notifier.tick_failed error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self._settings.notify_poll_seconds
                )
            except TimeoutError:
                pass
