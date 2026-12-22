"""Plain-language descriptions of what an entry event changed."""

from __future__ import annotations

from typing import Any

from .models import EntryEventRecord, format_money

_LABELS = {
    "date": "Date",
    "currency": "Currency",
    "amount_minor": "Amount",
    "kind": "Type",
    "paid_by": "Paid by",
    "shares": "Split",
    "description": "Description",
    "notes": "Notes",
    "evidence_url": "Document link",
}
ACTION_LABELS = {
    "create": "recorded this",
    "edit": "corrected this",
    "reverse": "cancelled this",
    "delete": "deleted this",
    "undo_delete": "restored this",
    "flag": "asked a question",
    "resolve_flag": "answered the question",
}


def describe_changes(event: EntryEventRecord, names: dict[str, str]) -> list[str]:
    """Return one 'Label: before → after' line per field an edit changed."""
    changes = event.changes
    if not changes:
        return []
    codes = {side: event.payload[side]["currency"] for side in ("before", "after")}

    def show(field: str, value: Any, code: str) -> str:
        if field == "amount_minor":
            return format_money(int(value), code)
        if field == "shares":
            return ", ".join(
                f"{names.get(pid, pid)} {format_money(int(minor), code)}"
                for pid, minor in value.items()
                if minor
            )
        if field == "paid_by":
            return names.get(value, value)
        return str(value) or "none"

    return [
        f"{label}: {show(field, changes[field]['before'], codes['before'])} → "
        f"{show(field, changes[field]['after'], codes['after'])}"
        for field, label in _LABELS.items()
        if field in changes
    ]
