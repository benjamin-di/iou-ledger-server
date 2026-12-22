"""Server-rendered HTML for the iou-ledger Web UI, in the shared Connect suite design."""

from __future__ import annotations

import html
from collections.abc import Collection, Mapping
from contextvars import ContextVar
from decimal import Decimal

from signin_window.connections import Suite, badge
from signin_window.connections import page as suite_page

from .models import ISO_CURRENCIES, EntryRecord, GroupRecord, format_money
from .web_assets import WEB_APP_JS, WEB_APP_STYLE

# The signed-in visitor's sibling applications for the page being rendered. The web layer sets it
# once per request, before any template runs, so every page carries the same top bar.
CURRENT_SUITE: ContextVar[Suite | None] = ContextVar("iou_ledger_suite", default=None)

_LOGIN_URL = "/connections/login"

_CURRENCIES = ("EUR", "USD", "GBP", "CHF", "HKD", "JPY", "SGD", "AUD", "CAD")


def _esc(val: str) -> str:
    return html.escape(val, quote=True)


def _display_name(person_id: str, names: dict[str, str] | None = None) -> str:
    if names and person_id in names and names[person_id].strip():
        return names[person_id].strip()
    return person_id


def _short_name(person_id: str, names: dict[str, str] | None = None) -> str:
    full = _display_name(person_id, names)
    return full.split()[0] if " " in full else full


def _format_split_summary(entry: EntryRecord, names: dict[str, str] | None = None) -> str:
    if entry.kind != "expense" or not entry.shares:
        return ""
    nonzero = [s for s in entry.shares if s.share_minor > 0]
    if len(nonzero) == 1 and nonzero[0].share_minor == entry.amount_minor:
        return f"{_display_name(nonzero[0].person_id, names)} owes all"
    parts: list[str] = []
    for s in nonzero:
        pct = (Decimal(s.share_minor) * Decimal(100)) / Decimal(entry.amount_minor)
        pct_str = f"{pct:.0f}%" if pct == int(pct) else f"{pct:.1f}%"
        parts.append(f"{_display_name(s.person_id, names)} {pct_str}")
    return "Split: " + ", ".join(parts)


def _amount(value: int, currency: str) -> str:
    tone = "pos" if value > 0 else ("neg" if value < 0 else "zero")
    return f'<span class="split-amt {tone}">{_esc(format_money(value, currency))}</span>'


def _balance_label(value: int) -> str:
    return "owed to you" if value > 0 else ("you owe" if value < 0 else "settled")


def _member_options(
    members: list[str],
    selected: str | None,
    names: dict[str, str] | None,
    *,
    blank_label: str | None = None,
) -> str:
    opts: list[str] = []
    if blank_label is not None:
        sel = " selected" if not selected else ""
        opts.append(f'<option value=""{sel}>{_esc(blank_label)}</option>')
    for m in members:
        sel = " selected" if m == selected else ""
        opts.append(f'<option value="{_esc(m)}"{sel}>{_esc(_display_name(m, names))}</option>')
    return "".join(opts)


def _currency_options(selected: str | None = None, extra_currencies: set[str] | None = None) -> str:
    common = [*_CURRENCIES, *sorted((extra_currencies or set()) - set(_CURRENCIES))]
    others = sorted(ISO_CURRENCIES - set(common))

    def options(codes: list[str]) -> str:
        return "".join(
            f'<option value="{c}"{" selected" if c == selected else ""}>{c}</option>' for c in codes
        )

    return f'{options(common)}<optgroup label="All currencies">{options(others)}</optgroup>'


def _page(
    title: str,
    body: str,
    *,
    person_id: str | None = None,
    names: dict[str, str] | None = None,
    notice: str = "",
    intro: str = "",
    include_script: bool = False,
) -> str:
    notice_html = f'<p role="status">{_esc(notice)}</p>' if notice else ""
    user_label = _display_name(person_id, names) if person_id else ""
    footer = (
        '<div class="split-footer">'
        f'<span class="muted">Signed in as <strong>{_esc(user_label)}</strong></span>'
        '<form method="post" action="/connections/logout">'
        '<button type="submit" class="secondary">Sign out</button></form>'
        "</div>"
        if person_id
        else ""
    )
    script_html = f"<script>{WEB_APP_JS}</script>" if include_script else ""
    return suite_page(
        title,
        f"{WEB_APP_STYLE}{notice_html}{body}{footer}{script_html}",
        intro=intro,
        login_url=_LOGIN_URL,
        suite=CURRENT_SUITE.get() if person_id else None,
    )


def render_signed_out() -> str:
    body = (
        '<section class="panel">'
        "<h2>Sign in required</h2>"
        '<p class="muted">Sign in to see your shared groups and balances.</p>'
        f'<div class="actions"><a class="button" href="{_LOGIN_URL}">Sign in</a></div>'
        "</section>"
    )
    return _page("Split", body, intro="Shared expenses and balances.")


def render_error(
    title: str,
    message: str,
    *,
    back: str = "/",
    person_id: str | None = None,
    names: dict[str, str] | None = None,
) -> str:
    body = (
        '<section class="panel">'
        f'<div class="callout bad"><p>{_esc(message)}</p></div>'
        '<div class="actions"><a class="button secondary" href="'
        + _esc(back)
        + '">Go back</a></div>'
        "</section>"
    )
    return _page(title, body, person_id=person_id, names=names)


def render_possible_duplicate(
    group: GroupRecord,
    existing: EntryRecord,
    action: str,
    fields: list[tuple[str, str]],
    *,
    person_id: str,
    names: dict[str, str] | None = None,
) -> str:
    """Offer the existing entry first; recording the same money again needs a second decision."""
    hidden = "".join(
        f'<input type="hidden" name="{_esc(key)}" value="{_esc(value)}">' for key, value in fields
    )
    body = (
        '<section class="panel">'
        '<div class="callout warn"><p>The same amount, date and payer is already recorded. '
        "Nothing was added.</p></div>"
        f"<p><b>{_esc(existing.description or existing.kind.title())}</b><br>"
        f'<span class="muted">{_esc(existing.date)} · '
        f"{_esc(format_money(existing.amount_minor, existing.currency))} · "
        f"Paid by {_esc(_display_name(existing.paid_by, names))}</span></p>"
        '<div class="actions">'
        f'<a class="button" href="/groups/{_esc(group.id)}">Keep the existing entry</a>'
        f'<form method="post" action="{_esc(action)}">{hidden}'
        '<input type="hidden" name="allow_duplicate" value="1">'
        '<button type="submit" class="secondary">It happened twice, record it</button>'
        "</form></div></section>"
    )
    return _page("Already recorded?", body, person_id=person_id, names=names)


def render_groups_page(
    person_id: str,
    groups_with_balances: list[tuple[GroupRecord, dict[str, int]]],
    *,
    names: dict[str, str] | None = None,
    notice: str = "",
    is_admin: bool = False,
) -> str:
    admin_bar = (
        '<div class="actions split-admin-bar">'
        '<a class="button" href="/groups/new">+ New group</a></div>'
        if is_admin
        else ""
    )
    if not groups_with_balances:
        content = (
            f"{admin_bar}"
            '<section class="panel">'
            '<p class="muted">You are not a member of any group yet. '
            "Ask an operator to add your person_id to a group.</p>"
            "</section>"
        )
        return _page("Your groups", content, person_id=person_id, names=names, notice=notice)

    cards: list[str] = []
    for group, balances in groups_with_balances:
        nonzero = [(cur, val) for cur, val in sorted(balances.items()) if val != 0]
        if nonzero:
            sums = "".join(
                f"<span>{_amount(val, cur)}<small>{_esc(_balance_label(val))}</small></span>"
                for cur, val in nonzero
            )
        else:
            sums = f"<span>{badge('Settled', 'ok')}</span>"
        members_str = ", ".join(_display_name(m, names) for m in group.members)
        cards.append(
            f'<a class="panel split-group" href="/groups/{_esc(group.id)}">'
            '<div class="card-head">'
            f"<div><h2>{_esc(group.name)}</h2>"
            f"<small>{_esc(members_str)}</small></div>"
            f'<div class="split-sums">{sums}</div>'
            "</div></a>"
        )
    return _page(
        "Your groups",
        admin_bar + "".join(cards),
        person_id=person_id,
        names=names,
        notice=notice,
        intro="Balances across the groups you share.",
    )


def render_new_group_page(
    person_id: str,
    csrf_token: str,
    *,
    known_people: list[tuple[str, str]],
    shared_party: tuple[str, str, tuple[str, ...]] | None = None,
    names: dict[str, str] | None = None,
    values: Mapping[str, str] | None = None,
    chosen: Collection[str] = (),
    error: str = "",
) -> str:
    typed = values or {}

    def value(name: str) -> str:
        return f'name="{name}" value="{_esc(typed.get(name, ""))}"'

    shared_side = typed.get("side") == "shared"
    csrf = f'<input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">'
    err_html = f'<div class="callout bad" role="alert"><p>{_esc(error)}</p></div>' if error else ""

    side_html = ""
    excluded_ids: set[str] = {person_id}
    if shared_party is not None and person_id in shared_party[2]:
        party_id, party_label, _party_members = shared_party
        excluded_ids.add(party_id)
        my_label = _display_name(person_id, names)
        side_html = (
            '<div class="split-mode-group">'
            '<span class="split-mode-label">Your side</span>'
            '<div class="split-pills">'
            f'<label class="split-pill"><input type="radio" name="side" value="self"{"" if shared_side else " checked"}>'
            f"Just me ({_esc(my_label)})</label>"
            f'<label class="split-pill"><input type="radio" name="side" value="shared"{" checked" if shared_side else ""}>'
            f"{_esc(party_label)}</label>"
            "</div></div>"
        )

    other_people = [(pid, label) for pid, label in known_people if pid not in excluded_ids]
    if other_people:
        person_checks = "".join(
            '<label class="split-pill">'
            f'<input type="checkbox" name="members" value="{_esc(pid)}"{" checked" if pid in chosen else ""}>'
            f"{_esc(label)}</label>"
            for pid, label in other_people
        )
        people_html = (
            '<div class="split-mode-group">'
            '<span class="split-mode-label">Split with</span>'
            f'<div class="split-pills">{person_checks}</div>'
            "</div>"
        )
    else:
        people_html = ""

    body = (
        '<p class="split-back"><a href="/">&larr; All groups</a></p>'
        '<section class="panel"><h2>New group</h2>'
        f"{err_html}"
        f'<form class="split-form" method="post" action="/groups/new">{csrf}'
        '<label class="split-wide">Group name'
        f'<input {value("name")} type="text" maxlength="120" required '
        'placeholder="Japan trip, Family expenses, etc."></label>'
        f"{side_html}"
        f"{people_html}"
        '<div class="split-fields">'
        + _field(
            "Add new person (optional)",
            f'<input {value("new_person_name")} type="text" maxlength="100" placeholder="Display name">',
        )
        + _field(
            "New person ID (optional)",
            f'<input {value("new_person_id")} type="text" maxlength="64" '
            'placeholder="Auto from name, or Pocket ID person_id">',
        )
        + "</div>"
        '<details class="split-action-details"'
        + (
            " open"
            if any(typed.get(k) for k in ("group_id", "export_owner_person_id", "delegates"))
            else ""
        )
        + "><summary>Advanced (custom ID, delegates, export)</summary>"
        '<div class="split-fields">'
        + _field(
            "Custom group ID (optional)",
            f'<input {value("group_id")} type="text" maxlength="64" '
            'placeholder="Auto-generated from group name">',
        )
        + _field(
            "Export owner person_id (optional)",
            f'<input {value("export_owner_person_id")} type="text" maxlength="64" '
            'placeholder="For external ledger export">',
        )
        + "</div>"
        '<label class="split-wide">Extra delegates (optional, actor=party separated by commas)'
        f'<input {value("delegates")} type="text" maxlength="400" '
        'placeholder="alice=household, bob=household"></label>'
        "</details>"
        '<div class="actions"><button type="submit">Create group</button></div>'
        "</form></section>"
    )
    return _page(
        "New group",
        body,
        person_id=person_id,
        names=names,
        intro="Create a shared expense group.",
    )


def _field(label: str, control: str) -> str:
    return f"<label>{_esc(label)}{control}</label>"
