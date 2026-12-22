"""Pages of one shared group: statement, entry details, and the entry and conversion forms."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from signin_window.connections import badge

from .fx import compute_cross_rate, convert_minor_amount, format_fx_rate, is_rate_stale
from .history import ACTION_LABELS, describe_changes
from .models import (
    DelegateRecord,
    EntryEventRecord,
    EntryRecord,
    GroupRecord,
    format_minor_plain,
    format_money,
)
from .templates import (
    _amount,
    _currency_options,
    _display_name,
    _esc,
    _field,
    _format_split_summary,
    _member_options,
    _page,
    _short_name,
)

PAGE_SIZE = 50
KIND_LABELS = {
    "expense": "Expense",
    "settlement": "Settlement",
    "loan": "Loan",
    "opening": "Opening balance",
}


@dataclass(frozen=True)
class Viewer:
    """Who is looking, on whose behalf, and how to name people."""

    person_id: str
    party: str
    csrf_token: str
    names: dict[str, str] = field(default_factory=dict)
    is_admin: bool = False

    def name(self, person_id: str) -> str:
        return _display_name(person_id, self.names)

    @property
    def csrf(self) -> str:
        return f'<input type="hidden" name="csrf_token" value="{_esc(self.csrf_token)}">'


@dataclass(frozen=True)
class Filters:
    query: str = ""
    kind: str = ""
    currency: str = ""
    show: str = ""  # "" | "flagged" | "deleted"
    page: int = 1

    @property
    def active(self) -> bool:
        return bool(self.query or self.kind or self.currency or self.show)

    def url(self, group_id: str, page: int) -> str:
        values = {
            "q": self.query,
            "kind": self.kind,
            "currency": self.currency,
            "show": self.show,
            "page": str(page) if page > 1 else "",
        }
        encoded = urlencode({k: v for k, v in values.items() if v})
        return f"/groups/{group_id}" + (f"?{encoded}" if encoded else "")


def _group_url(group: GroupRecord, path: str = "", **query: str) -> str:
    encoded = urlencode({k: v for k, v in query.items() if v})
    return _esc(f"/groups/{group.id}{path}" + (f"?{encoded}" if encoded else ""))


def _back(url: str, label: str) -> str:
    return f'<p class="split-back"><a href="{url}">&larr; {_esc(label)}</a></p>'


def _other(group: GroupRecord, party: str) -> str:
    """The one other member of a two-person group, or an empty string."""
    return next(m for m in group.members if m != party) if len(group.members) == 2 else ""


def _balance_sentence(value: int, group: GroupRecord, viewer: Viewer) -> str:
    you = "you" if viewer.party == viewer.person_id else viewer.name(viewer.party)
    other = _other(group, viewer.party)
    if value == 0:
        return "settled"
    if not other:
        return f"owed to {you}" if value > 0 else f"{you} owe{'' if you == 'you' else 's'}"
    if value > 0:
        return f"{viewer.name(other)} owes {you}"
    return f"{you} owe{'' if you == 'you' else 's'} {viewer.name(other)}"


def _kind_badge(entry: EntryRecord) -> str:
    if entry.fx_pair_id:
        return badge("Conversion", "info")
    if entry.reverses_entry_id:
        return badge("Cancellation", "info")
    return badge(KIND_LABELS[entry.kind_label])


def _state_badges(entry: EntryRecord) -> str:
    out = ""
    if entry.deleted:
        out += badge("Deleted", "bad")
    if entry.reversed_by_entry_id:
        out += badge("Cancelled", "warn")
    if entry.flag_status == "open" and not entry.deleted:
        out += badge("Question", "warn")
    if entry.evidence_url:
        out += badge("Document", "ok")
    return out


def _conversion_text(source: EntryRecord, target: EntryRecord) -> str:
    return (
        f"{format_money(source.amount_minor, source.currency)} → "
        f"{format_money(target.amount_minor, target.currency)}"
    )


def _entry_row(
    group: GroupRecord, legs: list[EntryRecord], running: dict[str, int], viewer: Viewer
) -> str:
    entry = legs[0]
    if len(legs) == 2:
        title = entry.description or "Currency conversion"
        meta = [entry.date, _conversion_text(*legs)]
    else:
        title = entry.description or KIND_LABELS[entry.kind_label]
        meta = [entry.date, f"Paid by {viewer.name(entry.paid_by)}"]
        pair = len(group.members) == 2
        if entry.kind != "expense" and not pair:
            meta[1] += f" to {', '.join(viewer.name(s.person_id) for s in entry.shares)}"
        split = _format_split_summary(entry, viewer.names)
        # Between two people the amount on the right already says who owes everything.
        if split and not (pair and abs(entry.delta_for(viewer.party)) == entry.amount_minor):
            meta += [f"Total {format_money(entry.amount_minor, entry.currency)}", split]
    question = ""
    if entry.flag_status == "open" and not entry.deleted:
        text = f"{viewer.name(entry.flagged_by or '')}: {entry.flag_reason or 'Please check this.'}"
        question = f'<span class="split-flag-note">{_esc(text)}</span>'
    amounts = "".join(_amount(leg.delta_for(viewer.party), leg.currency) for leg in legs)
    after = [
        f"{format_money(running[leg.id], leg.currency)}"
        if running[leg.id]
        else f"{leg.currency} settled"
        for leg in legs
        if leg.id in running
    ]
    after_html = (
        f'<span class="split-after">Balance {_esc(" · ".join(after))}</span>' if after else ""
    )
    deleted = " split-deleted" if entry.deleted else ""
    return (
        f'<li class="split-row{deleted}"><div class="who"><div class="split-entry-title">'
        f'<a href="{_group_url(group, f"/entries/{entry.id}")}">{_esc(title)}</a>'
        f"{'' if entry.kind_label == 'expense' else _kind_badge(entry)}{_state_badges(entry)}</div>"
        f'<small class="split-entry-meta">{_esc(" · ".join(meta))}</small>{question}</div>'
        f'<div class="split-entry-right split-figures">{amounts}{after_html}</div></li>'
    )


def _rows(
    group: GroupRecord, entries: list[EntryRecord], running: dict[str, int], viewer: Viewer
) -> str:
    rows: list[str] = []
    position = 0
    while position < len(entries):
        size = 2 if entries[position].fx_pair_id else 1
        rows.append(_entry_row(group, entries[position : position + size], running, viewer))
        position += size
    return "".join(rows)


def _toolbar(group: GroupRecord, filters: Filters, currencies: set[str]) -> str:
    def options(selected: str, choices: list[tuple[str, str]]) -> str:
        return "".join(
            f'<option value="{_esc(value)}"{" selected" if value == selected else ""}>'
            f"{_esc(label)}</option>"
            for value, label in choices
        )

    kinds = [("", "All types"), *KIND_LABELS.items()]
    codes = [("", "All currencies"), *((c, c) for c in sorted(currencies))]
    states = [("", "Current"), ("flagged", "Questions"), ("deleted", "Including deleted")]
    clear = f'<a href="{_group_url(group)}">Clear</a>' if filters.active else ""
    return (
        f'<form class="split-toolbar" method="get" action="{_group_url(group)}" role="search">'
        f'<input type="search" name="q" value="{_esc(filters.query)}" '
        'placeholder="Search entries" aria-label="Search entries">'
        f'<select name="kind" aria-label="Type">{options(filters.kind, kinds)}</select>'
        f'<select name="currency" aria-label="Currency">{options(filters.currency, codes)}</select>'
        f'<select name="show" aria-label="Status">{options(filters.show, states)}</select>'
        f'<button type="submit" class="secondary">Search</button>{clear}</form>'
    )


def _hero(group: GroupRecord, balances: dict[str, int], viewer: Viewer) -> str:
    other = _other(group, viewer.party)
    items: list[str] = []
    for currency, value in sorted(balances.items()):
        if not value:
            continue
        amount = format_minor_plain(abs(value), currency)
        debtor, creditor = (viewer.party, other) if value < 0 else (other, viewer.party)
        people = {"paid_by": debtor, "counterparty": creditor}
        settle = _group_url(
            group, "/entries/new", kind="settlement", currency=currency, amount=amount, **people
        )
        convert = _group_url(
            group, "/convert", from_currency=currency, from_amount=amount, **people
        )
        items.append(
            f'<div class="split-bal-item">{_amount(value, currency)}'
            f"<small>{_esc(_balance_sentence(value, group, viewer))}</small>"
            '<div class="split-bal-actions">'
            f'<a class="button secondary" href="{settle}">Settle</a>'
            f'<a class="button secondary" href="{convert}">Convert</a></div></div>'
        )
    if items:
        content = f'<div class="split-balances">{"".join(items)}</div>'
    else:
        content = f"<p>{'All settled.' if balances else 'No entries yet.'}</p>"
    return (
        f'<section class="panel hero"><h2>Balance</h2>{content}<div class="actions">'
        f'<a class="button" href="{_group_url(group, "/entries/new")}">Add entry</a>'
        "</div></section>"
    )


def _member_balances(
    group: GroupRecord, member_balances: dict[str, dict[str, int]], viewer: Viewer
) -> str:
    rows = ""
    for member in group.members:
        amounts = "".join(_amount(v, c) for c, v in member_balances[member].items() if v)
        rows += (
            f'<li><div class="who"><b>{_esc(viewer.name(member))}</b></div>'
            '<div class="split-entry-right split-figures">'
            f"{amounts or badge('Settled', 'ok')}</div></li>"
        )
    return (
        '<section class="panel"><h2>Everyone</h2>'
        '<p class="muted">Positive amounts are owed to that person.</p>'
        f'<ul class="rows">{rows}</ul></section>'
    )


def render_group_detail(
    group: GroupRecord,
    balances: dict[str, Any],
    entries: list[EntryRecord],
    total: int,
    running: dict[str, int],
    open_questions: int,
    viewer: Viewer,
    *,
    recorded: int,
    filters: Filters = Filters(),
    notice: str = "",
    delegates: list[DelegateRecord] | None = None,
    known_people: list[tuple[str, str]] | None = None,
) -> str:
    questions = ""
    if open_questions and filters.show != "flagged":
        noun = "question" if open_questions == 1 else "questions"
        questions = (
            f'<div class="callout warn" role="status"><p><strong>{open_questions} open {noun}'
            f"</strong> about entries in this group. "
            f'<a href="{_group_url(group, show="flagged")}">Review</a></p></div>'
        )
    if entries:
        listing = f'<ul class="rows">{_rows(group, entries, running, viewer)}</ul>'
    elif filters.active:
        listing = '<p class="muted">No entries match this search.</p>'
    elif recorded:
        listing = (
            '<p class="muted">All entries were deleted. '
            f'<a href="{_group_url(group, show="deleted")}">Show deleted entries</a></p>'
        )
    else:
        listing = '<p class="muted">No entries recorded in this group yet.</p>'
    pages = max(1, -(-total // PAGE_SIZE))
    pager = ""
    if pages > 1:

        def step(page: int, label: str) -> str:
            url = _esc(filters.url(group.id, page))
            return f'<a href="{url}">{label}</a>' if 1 <= page <= pages else "<span></span>"

        pager = (
            f'<nav class="split-pager" aria-label="Pages">{step(filters.page - 1, "Newer")}'
            f"<span>Page {filters.page} of {pages} · {total} entries</span>"
            f"{step(filters.page + 1, 'Older')}</nav>"
        )
    everyone = (
        _member_balances(group, balances["member_balances"], viewer)
        if len(group.members) > 2
        else ""
    )
    toolbar = _toolbar(group, filters, set(balances["minor_units"])) if recorded else ""
    body = (
        f"{_back('/', 'All groups')}{questions}{_hero(group, balances['balances'], viewer)}{everyone}"
        '<section class="panel"><div class="split-head"><h2>Entries</h2>'
        f'<a href="{_group_url(group, "/statement.csv")}">Download CSV</a></div>'
        f"{toolbar}{listing}{pager}</section>"
        f"{_admin_panel(group, viewer, delegates or [], known_people or [])}"
    )
    intro = f"Shared between {', '.join(viewer.name(m) for m in group.members)}."
    if viewer.party != viewer.person_id:
        intro += f" Acting as {viewer.name(viewer.party)}."
    return _page(
        group.name,
        body,
        person_id=viewer.person_id,
        names=viewer.names,
        notice=notice,
        intro=intro,
        include_script=True,
    )


def _admin_panel(
    group: GroupRecord,
    viewer: Viewer,
    delegates: list[DelegateRecord],
    known_people: list[tuple[str, str]],
) -> str:
    if not viewer.is_admin:
        return ""
    summary = (
        ", ".join(
            f"{viewer.name(d.actor_person_id)} → {viewer.name(d.party_person_id)}"
            for d in delegates
        )
        or "None"
    )
    known = '<option value="">Choose known person…</option>' + "".join(
        f'<option value="{_esc(pid)}">{_esc(label)}</option>'
        for pid, label in known_people
        if pid not in group.members
    )
    return (
        '<section class="panel">'
        '<details class="split-action-details"><summary>Group settings (admin)</summary>'
        f'<p class="muted">Group ID: <code>{_esc(group.id)}</code> · Delegates: {_esc(summary)}</p>'
        f'<form class="split-form" method="post" action="{_group_url(group, "/members")}">'
        f'{viewer.csrf}<div class="split-fields">'
        + _field("Add known person", f'<select name="existing_person_id">{known}</select>')
        + _field(
            "Or new display name",
            '<input name="display_name" type="text" maxlength="100" placeholder="Alex Smith">',
        )
        + _field(
            "New person ID (optional)",
            '<input name="person_id" type="text" maxlength="64" placeholder="Auto from name">',
        )
        + "</div>"
        '<div class="actions"><button type="submit" class="secondary">Add member</button></div>'
        "</form>"
        '<form class="split-form split-admin-form" method="post" '
        f'action="{_group_url(group, "/delegates")}">{viewer.csrf}<div class="split-fields">'
        + _field(
            "Delegate person_id",
            '<input name="actor_person_id" type="text" maxlength="64" required '
            'placeholder="Pocket ID person_id">',
        )
        + _field(
            "Acts as party",
            f'<select name="party_person_id">{_member_options(group.members, None, viewer.names)}'
            "</select>",
        )
        + "</div>"
        '<div class="actions"><button type="submit" class="secondary">Add delegate</button></div>'
        "</form></details></section>"
    )


# -- Entry form (new and edit) --


def _equal_percentages(members: list[str]) -> dict[str, str]:
    base, extra = divmod(10000, len(members))
    return {
        member: format(Decimal(base + (index < extra)) / 100, "f")
        for index, member in enumerate(members)
    }


def entry_form_values(entry: EntryRecord, equal_shares: dict[str, int]) -> dict[str, str]:
    """Form values that reproduce an existing entry exactly."""
    shares = {s.person_id: s.share_minor for s in entry.shares}
    owing = [pid for pid, minor in shares.items() if minor]
    values = {
        "date": entry.date,
        "amount": format_minor_plain(entry.amount_minor, entry.currency),
        "currency": entry.currency,
        "kind": entry.kind_label,
        "paid_by": entry.paid_by,
        "description": entry.description,
        "notes": entry.notes,
        "evidence_url": entry.evidence_url,
        "revision": str(entry.revision),
    }
    if entry.kind != "expense":
        values["counterparty"] = owing[0] if len(owing) == 1 else ""
    elif shares == equal_shares:
        values["split_mode"] = "equal"
    elif len(owing) == 1:
        values["split_mode"] = f"full:{owing[0]}"
    else:
        values["split_mode"] = "exact"
        for pid, minor in shares.items():
            values[f"exact_{pid}"] = format_minor_plain(minor, entry.currency)
    return values


def _split_rows(group: GroupRecord, viewer: Viewer, mode: str, values: Mapping[str, str]) -> str:
    unit = "<span>%</span>" if mode == "pct" else ""
    noun = "Percentage" if mode == "pct" else "Exact amount"
    defaults = _equal_percentages(group.members) if mode == "pct" else {}
    return "".join(
        f'<div class="split-custom-row"><span>{_esc(viewer.name(m))}</span>'
        f'<span class="split-input-wrap"><input name="{mode}_{_esc(m)}" type="text" '
        f'inputmode="decimal" value="{_esc(values.get(f"{mode}_{m}", defaults.get(m, "")))}" '
        f'data-{mode}-input="{_esc(m)}" aria-label="{noun} for {_esc(viewer.name(m))}">{unit}'
        f'</span><span class="split-preview" data-{mode}-preview="{_esc(m)}"></span></div>'
        for m in group.members
    )


def render_entry_form(
    group: GroupRecord,
    viewer: Viewer,
    values: Mapping[str, str],
    currencies: set[str],
    *,
    today_iso: str,
    entry: EntryRecord | None = None,
    error: str = "",
) -> str:
    """One form for recording and correcting, always showing what was typed after an error."""

    def val(key: str, default: str = "") -> str:
        return values.get(key) or default

    def checked(condition: bool) -> str:
        return " checked" if condition else ""

    kind = val("kind", "expense")
    kinds = "".join(
        f'<label class="split-pill"><input type="radio" name="kind" value="{value}"'
        f"{checked(value == kind)}>{label}</label>"
        for value, label in KIND_LABELS.items()
    )
    mode = val("split_mode", "equal")
    modes = [("equal", "50 / 50" if len(group.members) == 2 else "Equal")]
    modes += [(f"full:{m}", f"{_short_name(m, viewer.names)} owes all") for m in group.members]
    modes += [("percent", "Custom %"), ("exact", "Exact")]
    pills = "".join(
        f'<label class="split-pill"><input type="radio" name="split_mode" value="{_esc(value)}"'
        f"{checked(value == mode)}>{_esc(label)}</label>"
        for value, label in modes
    )
    recipient = ""
    if len(group.members) > 2:
        options = _member_options(
            group.members, val("counterparty"), viewer.names, blank_label="Select recipient"
        )
        recipient = (
            '<div data-only="transfer"><label class="split-wide">Paid to'
            f'<select name="counterparty">{options}</select></label></div>'
        )
    payer = val("paid_by", viewer.party)
    if payer == val("counterparty") and not values.get("paid_by"):
        payer = ""  # Settling what several people owe the visitor: they choose who paid.
    date_default = "" if entry or values.get("date") else " data-default-today"
    details_open = " open" if val("evidence_url") or val("notes") else ""
    if entry is None:
        title, action, submit = "Add entry", "/entries", "Record entry"
        back = _back(_group_url(group), group.name)
        extra = ""
    else:
        title, action, submit = "Correct entry", f"/entries/{entry.id}/edit", "Save changes"
        back = _back(_group_url(group, f"/entries/{entry.id}"), "Entry")
        needed = entry.created_by != viewer.person_id
        hint = (
            "Needed to change the money, because someone else recorded it" if needed else "Optional"
        )
        extra = (
            f'<input type="hidden" name="revision" value="{_esc(val("revision"))}">'
            '<label class="split-wide">Reason for the change'
            f'<input name="reason" type="text" maxlength="280" value="{_esc(val("reason"))}" '
            f'placeholder="{hint}"></label>'
        )
    error_html = (
        f'<div class="callout bad" role="alert"><p>{_esc(error)}</p></div>' if error else ""
    )
    body = (
        f'{back}<section class="panel">{error_html}'
        f'<form class="split-form" method="post" action="{_group_url(group, action)}" '
        f'data-entry-form="1">{viewer.csrf}'
        f'<div class="split-mode-group"><span class="split-mode-label">Type</span>'
        f'<div class="split-pills" role="radiogroup" aria-label="Type">{kinds}</div></div>'
        '<div class="split-fields-top">'
        + _field(
            "Amount",
            f'<input name="amount" type="text" inputmode="decimal" value="{_esc(val("amount"))}" '
            f'placeholder="125.50" required{"" if val("amount") else " autofocus"}>',
        )
        + _field(
            "Currency",
            f'<select name="currency">{_currency_options(val("currency", "EUR"), currencies)}'
            "</select>",
        )
        + _field(
            "Date",
            f'<input name="date" type="date" value="{_esc(val("date", today_iso))}" required'
            f"{date_default}>",
        )
        + "</div>"
        '<label class="split-wide">Description'
        f'<input name="description" type="text" maxlength="500" value="{_esc(val("description"))}" '
        'placeholder="Dinner, flight, bank transfer…"></label>'
        '<label class="split-wide">Paid by<select name="paid_by" required>'
        f"{_member_options(group.members, payer, viewer.names, blank_label=None if payer else 'Select payer')}"
        f"</select></label>{recipient}"
        '<div data-only="expense"><div class="split-mode-group">'
        '<span class="split-mode-label">Split</span>'
        f'<div class="split-pills" role="radiogroup" aria-label="Split">{pills}</div></div>'
        '<div class="split-panel" data-split-panel="percent">'
        '<div class="split-panel-head"><span>Split by percentage</span><span>Sum = 100%</span></div>'
        f"{_split_rows(group, viewer, 'pct', values)}"
        '<div class="split-status" data-pct-status="1"></div></div>'
        '<div class="split-panel" data-split-panel="exact">'
        '<div class="split-panel-head"><span>Split by exact amount</span><span>Sum = total</span></div>'
        f"{_split_rows(group, viewer, 'exact', values)}"
        '<div class="split-status" data-exact-status="1"></div></div></div>'
        f'<details class="split-action-details"{details_open}>'
        "<summary>Document link and notes</summary>"
        '<label class="split-wide">Link to the invoice, receipt or contract'
        f'<input name="evidence_url" type="url" maxlength="1000" value="{_esc(val("evidence_url"))}" '
        'placeholder="https://"></label>'
        '<label class="split-wide">Notes'
        f'<textarea name="notes" maxlength="2000">{_esc(val("notes"))}</textarea></label></details>'
        f'{extra}<div class="actions"><button type="submit">{submit}</button></div></form></section>'
    )
    return _page(
        title,
        body,
        person_id=viewer.person_id,
        names=viewer.names,
        intro=group.name,
        include_script=True,
    )


# -- Conversion form --


def render_convert_form(
    group: GroupRecord,
    viewer: Viewer,
    values: Mapping[str, str],
    balances: dict[str, int],
    fx_rates: dict[str, Any] | None,
    *,
    today_iso: str,
    error: str = "",
) -> str:
    open_balances = [(cur, val) for cur, val in sorted(balances.items()) if val]
    first = open_balances[0] if open_balances else ("USD", 0)
    source = values.get("from_currency") or first[0]
    balance = balances.get(source, 0)
    amount = values.get("from_amount") or (
        format_minor_plain(abs(balance), source) if balance else ""
    )
    target = values.get("to_currency") or ("USD" if source == "EUR" else "EUR")
    rate, target_amount = values.get("rate", ""), values.get("to_amount", "")
    note, stale = "", False
    cross = None if rate or target_amount or error else compute_cross_rate(fx_rates, source, target)
    if cross is not None:
        rate = format_fx_rate(cross[0])
        if balance and amount == format_minor_plain(abs(balance), source):
            converted = convert_minor_amount(abs(balance), source, target, cross[0])
            target_amount = format_minor_plain(converted, target) if converted > 0 else ""
        if cross[1]:
            stale = is_rate_stale(cross[1], today_iso)
            note = f"Auto-filled as of {cross[1]}" + (" (stale > 7 days)" if stale else "")

    other = _other(group, viewer.party)
    debtor = values.get("paid_by") or (viewer.party if balance < 0 else other)
    creditor = values.get("counterparty") or (other if balance < 0 else viewer.party)
    people = _field(
        "Who owes",
        f'<select name="paid_by" required>'
        f"{_member_options(group.members, debtor, viewer.names, blank_label='Select')}</select>",
    ) + _field(
        "Owed to",
        f'<select name="counterparty" required>'
        f"{_member_options(group.members, creditor, viewer.names, blank_label='Select')}</select>",
    )
    currencies = set(balances)
    error_html = (
        f'<div class="callout bad" role="alert"><p>{_esc(error)}</p></div>' if error else ""
    )
    rates = json.dumps(fx_rates, separators=(",", ":")) if fx_rates else ""
    today = "" if values.get("date") else " data-default-today"
    body = (
        f'{_back(_group_url(group), group.name)}<section class="panel">{error_html}'
        '<p class="muted">Moves what is owed from one currency to another. No money changes '
        "hands.</p>"
        f'<form class="split-form" method="post" action="{_group_url(group, "/convert")}" '
        f'data-convert-form="1" data-fx-rates="{_esc(rates)}" data-today="{_esc(today_iso)}">'
        f'{viewer.csrf}<div class="split-fields">'
        + people
        + _field(
            "From amount",
            f'<input name="from_amount" type="text" inputmode="decimal" value="{_esc(amount)}" '
            'placeholder="100.00" required>',
        )
        + _field(
            "From currency",
            f'<select name="from_currency">{_currency_options(source, currencies)}</select>',
        )
        + _field(
            "To currency",
            f'<select name="to_currency">{_currency_options(target, currencies)}</select>',
        )
        + _field(
            "Exchange rate",
            '<div class="split-fx-rate-line">'
            f'<span>1 <span data-fx-from="1">{_esc(source)}</span> =</span>'
            f'<input name="rate" type="text" inputmode="decimal" value="{_esc(rate)}" '
            'placeholder="0.9145">'
            f'<span data-fx-to="1">{_esc(target)}</span></div>'
            f'<small class="split-fx-asof{" warn" if stale else ""}" data-fx-asof="1">'
            f"{_esc(note)}</small>",
        )
        + _field(
            "Target amount",
            f'<input name="to_amount" type="text" inputmode="decimal" value="{_esc(target_amount)}" '
            'placeholder="91.45">',
        )
        + _field(
            "Date",
            f'<input name="date" type="date" value="{_esc(values.get("date") or today_iso)}" '
            f"required{today}>",
        )
        + "</div>"
        '<div class="split-status muted" data-fx-preview="1"></div>'
        '<label class="split-wide">Description (optional)'
        f'<input name="description" type="text" maxlength="500" '
        f'value="{_esc(values.get("description", ""))}" placeholder="Rate source, bank, date…">'
        '</label><div class="actions"><button type="submit">Convert balance</button></div>'
        "</form></section>"
    )
    return _page(
        "Convert balance",
        body,
        person_id=viewer.person_id,
        names=viewer.names,
        intro=group.name,
        include_script=True,
    )


# -- Entry details --


def _facts(group: GroupRecord, legs: list[EntryRecord], viewer: Viewer) -> str:
    entry = legs[0]
    facts: list[tuple[str, str]] = [("Date", _esc(entry.date))]
    if len(legs) == 2:
        facts.append(("Converted", _esc(_conversion_text(*legs))))
        facts.append(("Rate", _esc(entry.notes.removeprefix("FX rate: "))))
        facts.append(("Owed by", _esc(viewer.name(entry.paid_by))))
        facts.append(("Owed to", _esc(viewer.name(legs[1].paid_by))))
    else:
        facts.append(("Total", _esc(format_money(entry.amount_minor, entry.currency))))
        facts.append(("Paid by", _esc(viewer.name(entry.paid_by))))
        shares = [s for s in entry.shares if s.share_minor]
        if entry.kind != "expense" and len(shares) == 1:
            facts.append(("Paid to", _esc(viewer.name(shares[0].person_id))))
        else:
            owed = (
                f"{viewer.name(s.person_id)} {format_money(s.share_minor, entry.currency)}"
                for s in shares
            )
            facts.append(("Split", _esc(", ".join(owed))))
    if entry.evidence_url:
        facts.append(
            (
                "Document",
                f'<a class="split-wrap" href="{_esc(entry.evidence_url)}" target="_blank" '
                f'rel="noopener noreferrer">{_esc(entry.evidence_url)}</a>',
            )
        )
    if entry.notes and len(legs) == 1:
        facts.append(("Notes", f'<span class="split-wrap">{_esc(entry.notes)}</span>'))
    for label, linked in (
        ("Original entry", entry.reverses_entry_id),
        ("Cancellation", entry.reversed_by_entry_id),
    ):
        if linked:
            facts.append(
                (label, f'<a href="{_group_url(group, f"/entries/{linked}")}">View entry</a>')
            )
    rows = "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in facts)
    return f'<dl class="facts">{rows}</dl>'


def _history(events: list[EntryEventRecord], viewer: Viewer) -> str:
    items: list[str] = []
    for event in reversed(events):
        label = ACTION_LABELS.get(event.action, event.action.replace("_", " "))
        note = str(event.payload.get("reason") or event.payload.get("resolution") or "")
        changes = "".join(f"<li>{_esc(c)}</li>" for c in describe_changes(event, viewer.names))
        when = event.created_at.replace("T", " ").removesuffix("Z")[:16]
        items.append(
            f"<li><b>{_esc(viewer.name(event.actor_person_id))}</b> {_esc(label)}"
            + (f': <span class="split-wrap">{_esc(note)}</span>' if note else "")
            + (f"<ul>{changes}</ul>" if changes else "")
            + f"<small>{_esc(when)} UTC</small></li>"
        )
    return f'<section class="panel"><h2>History</h2><ul class="split-history">{"".join(items)}</ul></section>'


def _action(
    summary: str,
    action: str,
    viewer: Viewer,
    controls: str,
    button: str,
    *,
    hint: str = "",
    tone: str = "secondary",
) -> str:
    hint_html = f'<p class="muted">{_esc(hint)}</p>' if hint else ""
    return (
        f'<details class="split-action-details"><summary>{_esc(summary)}</summary>{hint_html}'
        f'<form class="split-form" method="post" action="{action}">{viewer.csrf}{controls}'
        f'<div class="actions"><button type="submit" class="{tone}">{_esc(button)}</button></div>'
        "</form></details>"
    )


def _reason(name: str, label: str, *, required: bool, value: str = "") -> str:
    return (
        f'<label class="split-wide">{_esc(label)}<input name="{name}" type="text" maxlength="280" '
        f'value="{_esc(value)}"{" required" if required else ""}></label>'
    )


def render_entry_detail(
    group: GroupRecord,
    legs: list[EntryRecord],
    events: list[EntryEventRecord],
    viewer: Viewer,
    *,
    today_iso: str,
    reversible: bool,
    notice: str = "",
    error: str = "",
) -> str:
    """Show one entry (or both legs of a conversion), what happened to it, and what can."""
    entry = legs[0]
    base = f"/entries/{entry.id}"
    amounts = " ".join(_amount(leg.delta_for(viewer.party), leg.currency) for leg in legs)
    effect = "" if len(legs) == 2 else "<small class='muted'>effect on the balance</small>"
    question = ""
    actions = ""
    if entry.deleted:
        actions = (
            f'<form method="post" action="{_group_url(group, f"{base}/undo")}">{viewer.csrf}'
            '<button type="submit">Restore entry</button></form>'
        )
    else:
        flag_url = _group_url(group, f"{base}/flag")
        if entry.flag_status == "open":
            asked = f"{viewer.name(entry.flagged_by or '')} asks: {entry.flag_reason or 'Please check this.'}"
            question = (
                f'<div class="callout warn"><p>{_esc(asked)}</p>'
                f'<form class="split-form" method="post" action="{_group_url(group, f"{base}/resolve")}">'
                f"{viewer.csrf}{_reason('resolution', 'Answer', required=False)}"
                '<div class="actions"><button type="submit" class="secondary">Mark as answered'
                "</button></div></form></div>"
            )
        else:
            actions += _action(
                "Ask a question",
                flag_url,
                viewer,
                _reason("reason", "What is unclear?", required=True),
                "Ask",
                hint="The other people see it on the group page and in their update emails.",
            )
        if reversible:
            when = (
                f'<label class="split-wide">Since when<input name="date" type="date" '
                f'min="{_esc(entry.date)}" value="{_esc(max(today_iso, entry.date))}" required'
                " data-default-today></label>"
            )
            actions += _action(
                "Cancel or refund",
                _group_url(group, f"{base}/reverse"),
                viewer,
                f'<input type="hidden" name="revision" value="{entry.revision}">{when}'
                + _reason("reason", "What happened?", required=True),
                "Record cancellation",
                hint="For a debt that was real and has ended. Earlier balances stay as they were.",
            )
        if not entry.reversed_by_entry_id:
            own = entry.created_by == viewer.person_id
            actions += _action(
                "Delete",
                _group_url(group, f"{base}/delete"),
                viewer,
                _reason("reason", "Reason (optional)" if own else "Reason", required=not own),
                "Delete entry",
                hint="For an entry that should never have existed. You can restore it later.",
                tone="danger",
            )
    linked = bool(entry.fx_pair_id or entry.reverses_entry_id or entry.reversed_by_entry_id)
    edit = (
        ""
        if entry.deleted
        else f'<a class="button secondary" href="{_group_url(group, f"{base}/edit")}">'
        f"{'Edit details' if linked else 'Correct'}</a>"
    )
    error_html = (
        f'<div class="callout bad" role="alert"><p>{_esc(error)}</p></div>' if error else ""
    )
    title = entry.description or KIND_LABELS[entry.kind_label]
    body = (
        f"{_back(_group_url(group), group.name)}{error_html}{question}"
        f'<section class="panel"><div class="split-head"><div class="split-entry-title">'
        f"{_kind_badge(entry)}{_state_badges(entry)}</div>{edit}</div>"
        f'<div class="split-detail-amt">{amounts}</div>{effect}'
        f"{_facts(group, legs, viewer)}{actions}</section>{_history(events, viewer)}"
    )
    return _page(
        title,
        body,
        person_id=viewer.person_id,
        names=viewer.names,
        notice=notice,
        include_script=True,
    )


def render_details_form(
    group: GroupRecord,
    entry: EntryRecord,
    viewer: Viewer,
    values: Mapping[str, str],
    *,
    error: str = "",
) -> str:
    """Edit what stays editable on a conversion, a reversal, or a reversed entry."""
    error_html = (
        f'<div class="callout bad" role="alert"><p>{_esc(error)}</p></div>' if error else ""
    )
    body = (
        f'{_back(_group_url(group, f"/entries/{entry.id}"), "Entry")}<section class="panel">'
        f'{error_html}<form class="split-form" method="post" '
        f'action="{_group_url(group, f"/entries/{entry.id}/edit")}">{viewer.csrf}'
        f'<input type="hidden" name="revision" value="{_esc(values.get("revision", ""))}">'
        '<label class="split-wide">Description<input name="description" type="text" '
        f'maxlength="500" value="{_esc(values.get("description", ""))}"></label>'
        '<label class="split-wide">Link to the invoice, receipt or contract'
        '<input name="evidence_url" type="url" maxlength="1000" placeholder="https://" '
        f'value="{_esc(values.get("evidence_url", ""))}"></label>'
        '<p class="muted">The money is linked to another entry and cannot change here.</p>'
        '<div class="actions"><button type="submit">Save changes</button></div></form></section>'
    )
    return _page(
        "Edit details",
        body,
        person_id=viewer.person_id,
        names=viewer.names,
        intro=group.name,
        include_script=True,
    )
