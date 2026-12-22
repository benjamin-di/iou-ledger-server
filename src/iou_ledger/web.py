"""Separate Starlette Web UI ASGI application with OIDC auth and CSRF protection."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timezone
from functools import wraps
from typing import Any, cast

from signin_window.oidc import PAGE_HEADERS, BrowserAuth, OIDCConfig
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from . import __version__
from .fx import load_fx_rates, resolve_conversion
from .group_pages import (
    PAGE_SIZE,
    Filters,
    Viewer,
    entry_form_values,
    render_convert_form,
    render_details_form,
    render_entry_detail,
    render_entry_form,
    render_group_detail,
)
from .models import (
    EntryRecord,
    GroupRecord,
    WriteKind,
    format_minor_plain,
    parse_decimal_to_minor,
    parse_percentage,
    resolve_percentage_shares,
    reversal_terms,
    slugify_id,
    split_kind,
    validate_new_currency,
    validate_person_id,
)
from .results import ErrorCode, LedgerError, PossibleDuplicate
from .settings import Settings
from .store import LedgerStore
from .templates import (
    CURRENT_SUITE,
    render_error,
    render_groups_page,
    render_new_group_page,
    render_possible_duplicate,
    render_signed_out,
)
from .web_assets import WEB_APP_JS, WEB_APP_JS_CSP_HASH

_NOTICE_MESSAGES: dict[str, str] = {
    "entry_recorded": "Entry recorded.",
    "entry_updated": "Changes saved.",
    "entry_reversed": "Cancellation recorded.",
    "entry_deleted": "Entry deleted.",
    "entry_restored": "Entry restored.",
    "entry_flagged": "Question added.",
    "entry_resolved": "Question answered.",
    "balance_converted": "Balance converted.",
    "group_created": "Group created.",
    "member_added": "Member added.",
    "delegate_added": "Delegate added.",
}


def _resolve_notice(request: Request) -> str:
    return _NOTICE_MESSAGES.get(request.query_params.get("notice", ""), "")


def _html_response(
    content: str, status_code: int = 200, *, inline_script_hash: str | None = None
) -> HTMLResponse:
    headers = dict(PAGE_HEADERS)
    if inline_script_hash:
        csp = headers.get("content-security-policy", "")
        if "script-src " in csp and inline_script_hash not in csp:
            headers["content-security-policy"] = csp.replace(
                "script-src ", f"script-src {inline_script_hash} ", 1
            )
    return HTMLResponse(content, status_code=status_code, headers=headers)


def make_csrf_token(secret: str, person_id: str, subject: str) -> str:
    msg = f"csrf:{person_id}:{subject}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_csrf_token(secret: str, person_id: str, subject: str, token: str) -> bool:
    if not token:
        return False
    expected = make_csrf_token(secret, person_id, subject)
    return hmac.compare_digest(expected, token)


def _return_page(path: str) -> bool:
    group = r"/groups/[a-z0-9]+(?:-[a-z0-9]+)*"
    return re.fullmatch(rf"{group}(?:/entries/ent_[0-9a-f]{{20}})?", path) is not None


_STATUS = {ErrorCode.FORBIDDEN: 403, ErrorCode.NOT_FOUND: 404, ErrorCode.CONFLICT: 409}


def _status_for(exc: LedgerError) -> int:
    return _STATUS.get(exc.code, 400)


def _csv_text(value: str) -> str:
    """Keep spreadsheet applications from running user text as a formula."""
    return f"'{value}" if value[:1] in {"=", "+", "-", "@", "\t", "\r"} else value


class _Refused(Exception):
    """Carries a finished response out of request validation."""

    def __init__(self, response: Response) -> None:
        super().__init__()
        self.response = response


Handler = Callable[[Request], Awaitable[Response]]


def _person_id(identity: dict[str, Any]) -> str | None:
    claims = identity.get("claims")
    if not identity.get("sub") or not isinstance(claims, dict):
        return None
    raw = claims.get("person_id")
    if not isinstance(raw, str):
        return None
    try:
        return validate_person_id(raw.strip())
    except LedgerError:
        return None


def create_web_app(
    settings: Settings,
    store: LedgerStore,
    *,
    auth: Any = None,
) -> Any:
    """Create the separate Web UI Starlette app (served on its own port, separate from MCP)."""
    if auth is None and settings.oidc_issuer:
        if not settings.oidc_required_group.strip():
            raise ValueError("OIDC mode requires a non-empty IOU_LEDGER_OIDC_REQUIRED_GROUP")

        def sync_name(identity: dict[str, Any]) -> None:
            # Session names may predate a profile correction. Only sync fresh claims.
            person_id = _person_id(identity)
            name = identity.get("name")
            if person_id and isinstance(name, str):
                try:
                    store.upsert_person(person_id, name)
                except sqlite3.Error:
                    # A callback exception would deny access and revoke the session.
                    logging.getLogger(__name__).warning("Could not cache display name at sign-in")

        auth = BrowserAuth(
            OIDCConfig(
                issuer=settings.oidc_issuer,
                client_id=settings.oidc_client_id,
                public_url=settings.public_url,
                state_dir=settings.data_dir / "browser",
                required_group=settings.oidc_required_group,
                cookie_name="__Host-iou-ledger",
                claim_names=("person_id",),
            ),
            home="/",
            return_path=_return_page,
            on_sign_in=sync_name,
        )

    def _unauthenticated_page(request: Request) -> Response:
        if auth is not None and hasattr(auth, "routes"):
            if auth.identity(request) is not None:
                return auth.refused(request)
            return auth.entry(request, next=request.url.path)
        return _html_response(render_signed_out(), status_code=401)

    async def _viewer(request: Request) -> tuple[Viewer, str]:
        """Return the signed-in visitor and session subject, or refuse the request."""
        # Every handler resolves the visitor first, so the top bar never outlives a request.
        CURRENT_SUITE.set(None)
        who = auth.identity(request) if auth is not None else None
        person_id = _person_id(who) if who else None
        if not who or not person_id:
            if request.method == "GET":
                raise _Refused(_unauthenticated_page(request))
            raise _Refused(_html_response(render_signed_out(), status_code=401))
        subject = str(who["sub"])
        raw_groups = who.get("groups")
        groups = raw_groups if isinstance(raw_groups, list) else []
        if hasattr(auth, "suite"):
            CURRENT_SUITE.set(auth.suite(request))
        viewer = Viewer(
            person_id=person_id,
            party=person_id,
            csrf_token=make_csrf_token(settings.csrf_secret, person_id, subject),
            names=await asyncio.to_thread(store.get_display_names, [person_id]),
            is_admin=bool(settings.oidc_admin_group and settings.oidc_admin_group in groups),
        )
        return (viewer, subject)

    def _error_page(
        viewer: Viewer, title: str, message: str, status: int, *, back: str = "/"
    ) -> Response:
        return _html_response(
            render_error(title, message, back=back, person_id=viewer.person_id, names=viewer.names),
            status_code=status,
        )

    async def _submitted(request: Request, *, admin: bool = False) -> tuple[Viewer, Any]:
        """Return the visitor and a form whose origin and permissions are verified."""
        viewer, subject = await _viewer(request)
        if admin and not viewer.is_admin:
            raise _Refused(
                _error_page(viewer, "Access denied", "Administrator privilege is required.", 403)
            )
        form = await request.form()
        token = str(form.get("csrf_token") or "")
        if not verify_csrf_token(settings.csrf_secret, viewer.person_id, subject, token):
            raise _Refused(
                _error_page(viewer, "Invalid CSRF token", "Refresh the page and try again.", 403)
            )
        return (viewer, form)

    async def _in_group(
        request: Request, viewer: Viewer, *people: str | None
    ) -> tuple[GroupRecord, Viewer]:
        """Authorize the visitor for the group in the URL and load the names a page shows."""
        try:
            group, party = await asyncio.to_thread(
                store.require_access, request.path_params["group_id"], viewer.person_id
            )
        except LedgerError as exc:
            status = 403 if exc.code == ErrorCode.FORBIDDEN else 404
            title = "Access denied" if status == 403 else "Not found"
            raise _Refused(_error_page(viewer, title, exc.detail, status)) from None
        wanted = {viewer.person_id, party, *group.members, *(p for p in people if p)}
        names = await asyncio.to_thread(store.get_display_names, sorted(wanted))
        return (group, replace(viewer, party=party, names=names))

    def page(title: str) -> Callable[[Handler], Handler]:
        """Turn refusals and ledger errors into pages, so handlers only describe success."""

        def decorate(handler: Handler) -> Handler:
            @wraps(handler)
            async def wrapped(request: Request) -> Response:
                try:
                    return await handler(request)
                except _Refused as refused:
                    return refused.response
                except LedgerError as exc:
                    viewer, _ = await _viewer(request)
                    back = "/".join(request.url.path.split("/")[:5])
                    group_id = request.path_params.get("group_id")
                    if group_id and "entry_id" not in request.path_params:
                        back = f"/groups/{group_id}"
                    return _error_page(
                        viewer,
                        title,
                        exc.detail or exc.code.value,
                        _status_for(exc),
                        back=back if group_id and exc.code != ErrorCode.NOT_FOUND else "/",
                    )

            return wrapped

        return decorate

    def _go(path: str, notice: str) -> Response:
        return RedirectResponse(f"{path}?notice={notice}", status_code=303)

    async def _duplicate_page(
        request: Request, form: Any, viewer: Viewer, group: GroupRecord, exc: PossibleDuplicate
    ) -> Response:
        existing = await asyncio.to_thread(
            store.get_entry, group.id, exc.entry_id, viewer.person_id
        )
        fields = [(key, str(value)) for key, value in form.multi_items()]
        return _html_response(
            render_possible_duplicate(
                group,
                existing,
                request.url.path,
                fields,
                person_id=viewer.person_id,
                names=viewer.names,
            ),
            status_code=409,
        )

    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    async def static_app_js(request: Request) -> Response:
        return Response(
            content=WEB_APP_JS,
            media_type="application/javascript; charset=utf-8",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "public, max-age=3600",
                "Referrer-Policy": "strict-origin",
            },
        )

    async def health(request: Request) -> JSONResponse:
        ok = await asyncio.to_thread(store.integrity_check)
        return JSONResponse(
            {"status": "ok" if ok else "error", "version": __version__},
            status_code=200 if ok else 503,
            headers={"Cache-Control": "no-store"},
        )

    @page("Split")
    async def connections_home(request: Request) -> Response:
        await _viewer(request)
        return RedirectResponse("/", status_code=303)

    @page("Split")
    async def index(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        groups = await asyncio.to_thread(store.list_groups_for_person, viewer.person_id)
        pairs = []
        people = {viewer.person_id}
        for group in groups:
            people.update(group.members)
            data = await asyncio.to_thread(store.get_balances, group.id, viewer.person_id)
            pairs.append((group, data["balances"]))
        names = await asyncio.to_thread(store.get_display_names, sorted(people))
        return _html_response(
            render_groups_page(viewer.person_id, pairs, names=names, is_admin=viewer.is_admin)
        )

    async def _new_group_page(
        viewer: Viewer, form: Any = None, error: str = "", status: int = 200
    ) -> Response:
        return _html_response(
            render_new_group_page(
                viewer.person_id,
                viewer.csrf_token,
                known_people=await asyncio.to_thread(store.list_people),
                shared_party=settings.shared_party,
                names=viewer.names,
                values={k: str(v) for k, v in form.items() if k != "members"} if form else {},
                chosen={str(m) for m in form.getlist("members")} if form else set(),
                error=error,
            ),
            status_code=status,
        )

    @page("New group")
    async def new_group_get(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        if not viewer.is_admin:
            message = "Administrator privilege is required to create groups."
            return _error_page(viewer, "Access denied", message, 403)
        return await _new_group_page(viewer)

    @page("New group")
    async def new_group_post(request: Request) -> Response:
        viewer, form = await _submitted(request, admin=True)
        person_id = viewer.person_id
        try:
            name = str(form.get("name") or "").strip()
            if not name:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "group name is required")
            raw_gid = str(form.get("group_id") or "").strip().lower()
            group_id = raw_gid or slugify_id(name)
            if not group_id:
                raise LedgerError(
                    ErrorCode.INVALID_ARGUMENT, "could not derive group_id; enter a custom group ID"
                )

            members: list[str] = []
            delegates: dict[str, str] = {}
            display_names: dict[str, str] = {}

            side = str(form.get("side") or "self").strip()
            shared = settings.shared_party
            if side == "shared" and shared is not None and person_id in shared[2]:
                party_id, party_label, party_members = shared
                members.append(party_id)
                display_names[party_id] = party_label
                for pm in party_members:
                    delegates[pm] = party_id
            else:
                members.append(person_id)

            for selected in form.getlist("members"):
                pid = str(selected).strip()
                if pid:
                    members.append(pid)

            new_person_name = str(form.get("new_person_name") or "").strip()
            new_person_id = str(form.get("new_person_id") or "").strip().lower()
            if new_person_name or new_person_id:
                derived_pid = new_person_id or slugify_id(new_person_name)
                if not derived_pid:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        "could not derive person_id for new person",
                    )
                members.append(derived_pid)
                if new_person_name:
                    display_names[derived_pid] = new_person_name

            raw_delegates = str(form.get("delegates") or "").strip()
            if raw_delegates:
                for pair in raw_delegates.replace("\n", ",").split(","):
                    pair = pair.strip()
                    if not pair:
                        continue
                    if "=" not in pair:
                        raise LedgerError(
                            ErrorCode.INVALID_ARGUMENT,
                            "delegates must use actor=party format",
                        )
                    actor, party = (p.strip() for p in pair.split("=", 1))
                    delegates[actor] = party

            export_owner = str(form.get("export_owner_person_id") or "").strip() or None

            created = await asyncio.to_thread(
                lambda: store.create_group_with_members(
                    group_id,
                    name,
                    members,
                    delegates=delegates or None,
                    export_owner_person_id=export_owner,
                    display_names=display_names or None,
                )
            )
        except LedgerError as exc:
            return await _new_group_page(
                viewer, form, exc.detail or exc.code.value, _status_for(exc)
            )
        return RedirectResponse(f"/groups/{created.id}?notice=group_created", status_code=303)

    @page("Group")
    async def group_detail(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        group, viewer = await _in_group(request, viewer)
        params = request.query_params
        raw_page = params.get("page", "1")
        show = params.get("show", "")
        filters = Filters(
            query=params.get("q", "").strip()[:200],
            kind=params.get("kind", ""),
            currency=params.get("currency", ""),
            show=show if show in {"flagged", "deleted"} else "",
            page=max(1, int(raw_page)) if re.fullmatch(r"[0-9]{1,6}", raw_page) else 1,
        )

        def search(page_number: int) -> tuple[list[EntryRecord], int]:
            return store.search_entries(
                group.id,
                viewer.person_id,
                include_deleted=filters.show == "deleted",
                flagged=filters.show == "flagged",
                currency=filters.currency or None,
                kind=cast(WriteKind, filters.kind) if filters.kind else None,
                query=filters.query,
                limit=PAGE_SIZE,
                offset=(page_number - 1) * PAGE_SIZE,
                whole_conversions=True,
            )

        def load() -> tuple[Any, ...]:
            entries, total = search(1)
            # A page beyond the last one (an old link, a crafted number) shows the last page.
            number = min(filters.page, max(1, -(-total // PAGE_SIZE)))
            if number > 1:
                entries, total = search(number)
            _, questions = store.search_entries(
                group.id, viewer.person_id, flagged=True, limit=1, whole_conversions=True
            )
            _, recorded = store.search_entries(
                group.id, viewer.person_id, include_deleted=True, limit=1
            )
            return (
                store.get_balances(group.id, viewer.person_id),
                entries,
                total,
                number,
                recorded,
                store.running_balances(group.id, viewer.person_id),
                questions,
                store.list_delegates(group.id) if viewer.is_admin else [],
                store.list_people() if viewer.is_admin else [],
            )

        (
            balances,
            entries,
            total,
            number,
            recorded,
            running,
            questions,
            delegates,
            known,
        ) = await asyncio.to_thread(load)
        people = [e.flagged_by for e in entries]
        for delegate in delegates:
            people += [delegate.actor_person_id, delegate.party_person_id]
        _, viewer = await _in_group(request, viewer, *people)
        return _html_response(
            render_group_detail(
                group,
                balances,
                entries,
                total,
                running,
                questions,
                viewer,
                recorded=recorded,
                filters=replace(filters, page=number),
                notice=_resolve_notice(request),
                delegates=delegates,
                known_people=known,
            ),
            inline_script_hash=WEB_APP_JS_CSP_HASH,
        )

    @page("Statement")
    async def statement_csv(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        group, viewer = await _in_group(request, viewer)
        entries, running = await asyncio.to_thread(
            lambda: (
                store.statement(group.id, viewer.person_id),
                store.running_balances(group.id, viewer.person_id),
            )
        )
        _, viewer = await _in_group(request, viewer, *(e.created_by for e in entries))
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(
            ["Date", "Type", "Description", "Paid by", "Currency", "Total", "Effect", "Balance"]
            + ["Notes", "Document", "Recorded by", "Entry"]
        )
        for e in entries:
            amounts = (e.amount_minor, e.delta_for(viewer.party), running[e.id])
            writer.writerow(
                [e.date, "conversion" if e.fx_pair_id else e.kind_label]
                + [_csv_text(e.description), _csv_text(viewer.name(e.paid_by)), e.currency]
                + [format_minor_plain(value, e.currency) for value in amounts]
                + [_csv_text(e.notes), e.evidence_url, _csv_text(viewer.name(e.created_by)), e.id]
            )
        return Response(
            "\ufeff" + out.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{group.id}-{_today()}.csv"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @page("Could not add member")
    async def add_member_post(request: Request) -> Response:
        _, form = await _submitted(request, admin=True)
        group_id = request.path_params["group_id"]
        display_name = str(form.get("display_name") or "").strip()
        target = (
            str(form.get("existing_person_id") or "").strip()
            or str(form.get("person_id") or "").strip().lower()
            or slugify_id(display_name)
        )
        if not target:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "select a person or enter a name")
        await asyncio.to_thread(
            lambda: store.add_member(group_id, target, display_name=display_name or None)
        )
        return _go(f"/groups/{group_id}", "member_added")

    @page("Could not add delegate")
    async def add_delegate_post(request: Request) -> Response:
        _, form = await _submitted(request, admin=True)
        group_id = request.path_params["group_id"]
        actor = str(form.get("actor_person_id") or "").strip()
        party = str(form.get("party_person_id") or "").strip()
        await asyncio.to_thread(store.add_delegate, group_id, actor, party)
        return _go(f"/groups/{group_id}", "delegate_added")

    # -- Entries --

    def _money_fields(form: Any, group: GroupRecord, viewer: Viewer) -> dict[str, Any]:
        """Parse the entry form into complete, explicit store arguments."""
        currency = validate_new_currency(str(form.get("currency") or ""))
        amount_minor = parse_decimal_to_minor(str(form.get("amount") or ""), currency)
        if amount_minor > settings.hard_cap_minor:
            raise LedgerError(ErrorCode.OVER_CAP, "amount exceeds hard cap")
        kind = str(form.get("kind") or "expense").strip()
        stored_kind, _ = split_kind(kind)
        paid_by = str(form.get("paid_by") or "").strip() or viewer.party
        counterparty = str(form.get("counterparty") or "").strip() or None
        shares: dict[str, int] | None = None
        if stored_kind == "expense":
            # The recipient field belongs to transfers; the form hides it for expenses.
            counterparty = None
            mode = str(form.get("split_mode") or "equal").strip()
            if mode.startswith("full:"):
                shares = {validate_person_id(mode.removeprefix("full:").strip()): amount_minor}
            elif mode == "percent":
                percentages = {
                    m: parse_percentage(str(form.get(f"pct_{m}") or "")) for m in group.members
                }
                shares = resolve_percentage_shares(amount_minor, percentages, payer_id=paid_by)
            elif mode == "exact":
                shares = {
                    m: parse_decimal_to_minor(
                        str(form.get(f"exact_{m}") or ""), currency, allow_zero=True
                    )
                    for m in group.members
                }
                if sum(shares.values()) != amount_minor:
                    raise LedgerError(
                        ErrorCode.INVALID_ARGUMENT,
                        "exact split amounts must sum to the expense total",
                    )
            elif mode != "equal":
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid split_mode")
        return {
            "date": str(form.get("date") or "").strip(),
            "currency": currency,
            "amount_minor": amount_minor,
            "kind": kind,
            "paid_by": paid_by,
            "shares": store.resolve_shares(
                group, stored_kind, amount_minor, paid_by, shares, counterparty
            ),
            "description": str(form.get("description") or ""),
            "notes": str(form.get("notes") or "").replace("\r\n", "\n"),
            "evidence_url": str(form.get("evidence_url") or ""),
        }

    async def _entry_form(
        group: GroupRecord,
        viewer: Viewer,
        values: dict[str, str],
        *,
        entry: EntryRecord | None = None,
        error: LedgerError | None = None,
    ) -> Response:
        data = await asyncio.to_thread(store.get_balances, group.id, viewer.person_id)
        return _html_response(
            render_entry_form(
                group,
                viewer,
                values,
                set(data["minor_units"]),
                today_iso=_today(),
                entry=entry,
                error=(error.detail or error.code.value) if error else "",
            ),
            status_code=_status_for(error) if error else 200,
            inline_script_hash=WEB_APP_JS_CSP_HASH,
        )

    @page("Add entry")
    async def new_entry_get(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        group, viewer = await _in_group(request, viewer)
        return await _entry_form(group, viewer, dict(request.query_params))

    @page("Could not add entry")
    async def add_entry_post(request: Request) -> Response:
        viewer, form = await _submitted(request)
        group, viewer = await _in_group(request, viewer)
        try:
            fields = _money_fields(form, group, viewer)
            await asyncio.to_thread(
                lambda: store.add_entry(
                    group.id,
                    viewer.person_id,
                    allow_duplicate=form.get("allow_duplicate") == "1",
                    **fields,
                )
            )
        except PossibleDuplicate as exc:
            return await _duplicate_page(request, form, viewer, group, exc)
        except LedgerError as exc:
            values = {key: str(value) for key, value in form.items()}
            return await _entry_form(group, viewer, values, error=exc)
        return _go(f"/groups/{group.id}", "entry_recorded")

    async def _entry(request: Request, viewer: Viewer, group: GroupRecord) -> EntryRecord:
        entry_id = request.path_params["entry_id"]
        return await asyncio.to_thread(store.get_entry, group.id, entry_id, viewer.person_id)

    @page("Not found")
    async def entry_detail(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        group, viewer = await _in_group(request, viewer)
        entry = await _entry(request, viewer, group)
        legs = [entry]
        if entry.fx_pair_id:
            legs = await asyncio.to_thread(
                store.conversion_legs, group.id, entry.fx_pair_id, viewer.person_id
            )
        events = await asyncio.to_thread(
            lambda: store.list_events(group.id, viewer.person_id, entry_id=legs[0].id)
        )
        people = [e.actor_person_id for e in events]
        _, viewer = await _in_group(request, viewer, entry.flagged_by, *people)
        reversible = not (
            entry.deleted
            or entry.fx_pair_id
            or entry.reverses_entry_id
            or entry.reversed_by_entry_id
        )
        if reversible:
            try:
                reversal_terms(entry)
            except LedgerError:
                reversible = False
        return _html_response(
            render_entry_detail(
                group,
                legs,
                events,
                viewer,
                today_iso=_today(),
                reversible=reversible,
                notice=_resolve_notice(request),
            ),
            inline_script_hash=WEB_APP_JS_CSP_HASH,
        )

    def _linked(entry: EntryRecord) -> bool:
        return bool(entry.fx_pair_id or entry.reverses_entry_id or entry.reversed_by_entry_id)

    @page("Correct entry")
    async def edit_entry_get(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        group, viewer = await _in_group(request, viewer)
        entry = await _entry(request, viewer, group)
        if entry.deleted:
            raise LedgerError(ErrorCode.CONFLICT, "restore the entry before editing it")
        equal = store.resolve_shares(group, "expense", entry.amount_minor, entry.paid_by, None)
        values = entry_form_values(entry, equal)
        if _linked(entry):
            return _html_response(
                render_details_form(group, entry, viewer, values),
                inline_script_hash=WEB_APP_JS_CSP_HASH,
            )
        return await _entry_form(group, viewer, values, entry=entry)

    def _revision(form: Any) -> int:
        try:
            return int(str(form.get("revision") or ""))
        except ValueError:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "open the entry again before changing it"
            ) from None

    @page("Could not save changes")
    async def edit_entry_post(request: Request) -> Response:
        viewer, form = await _submitted(request)
        group, viewer = await _in_group(request, viewer)
        entry = await _entry(request, viewer, group)
        revision = _revision(form)
        linked = _linked(entry)
        try:
            fields: dict[str, Any] = (
                {
                    "description": str(form.get("description") or ""),
                    "evidence_url": str(form.get("evidence_url") or ""),
                }
                if linked
                else _money_fields(form, group, viewer)
            )
            await asyncio.to_thread(
                lambda: store.edit_entry(
                    group.id,
                    entry.id,
                    viewer.person_id,
                    reason=str(form.get("reason") or ""),
                    expected_revision=revision,
                    **fields,
                )
            )
        except LedgerError as exc:
            if exc.code == ErrorCode.CONFLICT:
                raise
            values = {key: str(value) for key, value in form.items()}
            if linked:
                return _html_response(
                    render_details_form(
                        group, entry, viewer, values, error=exc.detail or exc.code.value
                    ),
                    status_code=_status_for(exc),
                    inline_script_hash=WEB_APP_JS_CSP_HASH,
                )
            return await _entry_form(group, viewer, values, entry=entry, error=exc)
        return _go(f"/groups/{group.id}/entries/{entry.id}", "entry_updated")

    @page("Could not record the cancellation")
    async def reverse_entry_post(request: Request) -> Response:
        viewer, form = await _submitted(request)
        group, viewer = await _in_group(request, viewer)
        revision = _revision(form)
        reversal = await asyncio.to_thread(
            lambda: store.reverse_entry(
                group.id,
                request.path_params["entry_id"],
                viewer.person_id,
                date=str(form.get("date") or "").strip(),
                reason=str(form.get("reason") or ""),
                expected_revision=revision,
            )
        )
        return _go(f"/groups/{group.id}/entries/{reversal.id}", "entry_reversed")

    def _entry_action(
        title: str, notice: str, change: Callable[[str, str, str, Any], object]
    ) -> Handler:
        """Build a handler for the one-step entry actions."""

        @page(title)
        async def handler(request: Request) -> Response:
            viewer, form = await _submitted(request)
            group, viewer = await _in_group(request, viewer)
            entry_id = request.path_params["entry_id"]
            await asyncio.to_thread(change, group.id, entry_id, viewer.person_id, form)
            return _go(f"/groups/{group.id}/entries/{entry_id}", notice)

        return handler

    delete_entry_post = _entry_action(
        "Could not delete entry",
        "entry_deleted",
        lambda g, e, p, form: store.soft_delete_entry(
            g, e, p, reason=str(form.get("reason") or "")
        ),
    )
    undo_entry_post = _entry_action(
        "Could not restore entry",
        "entry_restored",
        lambda g, e, p, form: store.undo_delete_entry(g, e, p),
    )
    flag_entry_post = _entry_action(
        "Could not add the question",
        "entry_flagged",
        lambda g, e, p, form: store.flag_entry(g, e, p, reason=str(form.get("reason") or "")),
    )
    resolve_flag_post = _entry_action(
        "Could not answer the question",
        "entry_resolved",
        lambda g, e, p, form: store.resolve_flag(
            g, e, p, resolution=str(form.get("resolution") or "")
        ),
    )

    # -- Conversions --

    async def _convert_form(
        group: GroupRecord,
        viewer: Viewer,
        values: dict[str, str],
        error: LedgerError | None = None,
    ) -> Response:
        data = await asyncio.to_thread(store.get_balances, group.id, viewer.person_id)
        fx_rates = await asyncio.to_thread(load_fx_rates, settings.fx_rates_file)
        return _html_response(
            render_convert_form(
                group,
                viewer,
                values,
                data["balances"],
                fx_rates,
                today_iso=_today(),
                error=(error.detail or error.code.value) if error else "",
            ),
            status_code=_status_for(error) if error else 200,
            inline_script_hash=WEB_APP_JS_CSP_HASH,
        )

    @page("Convert balance")
    async def convert_get(request: Request) -> Response:
        viewer, _ = await _viewer(request)
        group, viewer = await _in_group(request, viewer)
        return await _convert_form(group, viewer, dict(request.query_params))

    @page("Could not convert balance")
    async def convert_balance_post(request: Request) -> Response:
        viewer, form = await _submitted(request)
        group, viewer = await _in_group(request, viewer)
        try:
            source = validate_new_currency(str(form.get("from_currency") or ""))
            target = validate_new_currency(str(form.get("to_currency") or ""))
            from_minor = parse_decimal_to_minor(str(form.get("from_amount") or ""), source)
            raw_target = str(form.get("to_amount") or "").strip()
            rate = str(form.get("rate") or "").strip()
            to_minor = parse_decimal_to_minor(raw_target, target) if raw_target else None
            resolved, _ = resolve_conversion(
                from_minor, source, target, rate=rate, to_amount_minor=to_minor
            )
            if max(from_minor, resolved) > settings.hard_cap_minor:
                raise LedgerError(ErrorCode.OVER_CAP, "amount exceeds hard cap")
            await asyncio.to_thread(
                lambda: store.convert_balance(
                    group.id,
                    viewer.person_id,
                    date=str(form.get("date") or "").strip(),
                    from_currency=source,
                    from_amount_minor=from_minor,
                    to_currency=target,
                    rate=rate or None,
                    to_amount_minor=to_minor,
                    paid_by_from=str(form.get("paid_by") or "").strip() or None,
                    counterparty=str(form.get("counterparty") or "").strip() or None,
                    description=str(form.get("description") or ""),
                    allow_duplicate=form.get("allow_duplicate") == "1",
                )
            )
        except PossibleDuplicate as exc:
            return await _duplicate_page(request, form, viewer, group, exc)
        except LedgerError as exc:
            values = {key: str(value) for key, value in form.items()}
            return await _convert_form(group, viewer, values, error=exc)
        return _go(f"/groups/{group.id}", "balance_converted")

    entry_path = "/groups/{group_id}/entries/{entry_id}"
    routes: list[BaseRoute] = [
        Route("/health", health, methods=["GET"]),
        Route("/static/app.js", static_app_js, methods=["GET"]),
        Route("/", index, methods=["GET"]),
        Route("/connections/", connections_home, methods=["GET"]),
        Route("/groups/new", new_group_get, methods=["GET"]),
        Route("/groups/new", new_group_post, methods=["POST"]),
        Route("/groups/{group_id}", group_detail, methods=["GET"]),
        Route("/groups/{group_id}/members", add_member_post, methods=["POST"]),
        Route("/groups/{group_id}/delegates", add_delegate_post, methods=["POST"]),
        Route("/groups/{group_id}/statement.csv", statement_csv, methods=["GET"]),
        Route("/groups/{group_id}/entries", add_entry_post, methods=["POST"]),
        Route("/groups/{group_id}/entries/new", new_entry_get, methods=["GET"]),
        Route("/groups/{group_id}/convert", convert_get, methods=["GET"]),
        Route("/groups/{group_id}/convert", convert_balance_post, methods=["POST"]),
        Route(entry_path, entry_detail, methods=["GET"]),
        Route(entry_path + "/edit", edit_entry_get, methods=["GET"]),
        Route(entry_path + "/edit", edit_entry_post, methods=["POST"]),
        Route(entry_path + "/reverse", reverse_entry_post, methods=["POST"]),
        Route(entry_path + "/delete", delete_entry_post, methods=["POST"]),
        Route(entry_path + "/undo", undo_entry_post, methods=["POST"]),
        Route(entry_path + "/flag", flag_entry_post, methods=["POST"]),
        Route(entry_path + "/resolve", resolve_flag_post, methods=["POST"]),
    ]
    if auth is not None and hasattr(auth, "routes"):
        routes += auth.routes()

    app = Starlette(routes=routes)
    wrapped = auth.middleware(app) if (auth is not None and hasattr(auth, "middleware")) else app
    return TrustedHostMiddleware(wrapped, allowed_hosts=list(settings.allowed_hosts))
