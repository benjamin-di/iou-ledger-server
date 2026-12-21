"""Separate Starlette Web UI ASGI application with OIDC auth and CSRF protection."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from signin_window.oidc import PAGE_HEADERS, BrowserAuth, OIDCConfig
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from . import __version__
from .fx import convert_minor_amount, load_fx_rates, parse_fx_rate
from .models import (
    EntryKind,
    parse_decimal_to_minor,
    parse_percentage,
    resolve_percentage_shares,
    slugify_id,
    validate_currency,
    validate_person_id,
)
from .results import ErrorCode, LedgerError
from .settings import Settings
from .store import LedgerStore
from .templates import (
    CURRENT_SUITE,
    WEB_APP_JS,
    WEB_APP_JS_CSP_HASH,
    render_error,
    render_group_detail,
    render_groups_page,
    render_new_group_page,
    render_signed_out,
)

_NOTICE_MESSAGES: dict[str, str] = {
    "entry_recorded": "Entry recorded.",
    "entry_deleted": "Entry deleted.",
    "entry_restored": "Entry restored.",
    "entry_flagged": "Entry flagged for review.",
    "entry_resolved": "Flag resolved.",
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
    return re.fullmatch(r"/groups/[a-z0-9]+(?:-[a-z0-9]+)*", path) is not None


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

    async def _resolve_user(request: Request) -> tuple[str, str, bool] | None:
        # Every page handler resolves the visitor first, so the top bar never outlives a request.
        CURRENT_SUITE.set(None)
        if auth is None:
            return None
        who = auth.identity(request)
        if not who:
            return None
        person_id = _person_id(who)
        if not person_id:
            return None
        subject = str(who["sub"])
        raw_groups = who.get("groups")
        groups_list = raw_groups if isinstance(raw_groups, list) else []
        is_admin = bool(settings.oidc_admin_group and settings.oidc_admin_group in groups_list)
        if hasattr(auth, "suite"):
            CURRENT_SUITE.set(auth.suite(request))
        return (person_id, subject, is_admin)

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

    async def connections_home(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _unauthenticated_page(request)
        return RedirectResponse("/", status_code=303)

    async def index(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _unauthenticated_page(request)
        person_id, _, is_admin = user
        groups = await asyncio.to_thread(store.list_groups_for_person, person_id)
        pairs = []
        person_ids: set[str] = {person_id}
        for g in groups:
            person_ids.update(g.members)
            bal = await asyncio.to_thread(store.get_balances, g.id, person_id)
            pairs.append((g, bal["balances"]))
        names = await asyncio.to_thread(store.get_display_names, list(person_ids))
        return _html_response(render_groups_page(person_id, pairs, names=names, is_admin=is_admin))

    async def new_group_get(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _unauthenticated_page(request)
        person_id, subject, is_admin = user
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not is_admin:
            return _html_response(
                render_error(
                    "Access denied",
                    "Administrator privilege is required to create groups.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        known_people = await asyncio.to_thread(store.list_people)
        csrf = make_csrf_token(settings.csrf_secret, person_id, subject)
        return _html_response(
            render_new_group_page(
                person_id,
                csrf,
                known_people=known_people,
                shared_party=settings.shared_party,
                names=names,
            )
        )

    async def new_group_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, is_admin = user
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not is_admin:
            return _html_response(
                render_error(
                    "Access denied",
                    "Administrator privilege is required to create groups.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        form = await request.form()
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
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
            known_people = await asyncio.to_thread(store.list_people)
            csrf = make_csrf_token(settings.csrf_secret, person_id, subject)
            status = 409 if exc.code == ErrorCode.CONFLICT else 400
            return _html_response(
                render_new_group_page(
                    person_id,
                    csrf,
                    known_people=known_people,
                    shared_party=settings.shared_party,
                    names=names,
                    error=exc.detail or exc.code.value,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{created.id}?notice=group_created", status_code=303)

    async def group_detail(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _unauthenticated_page(request)
        person_id, subject, is_admin = user
        group_id = request.path_params["group_id"]
        notice = _resolve_notice(request)
        try:
            group, acting_party = await asyncio.to_thread(store.require_access, group_id, person_id)
            bal = await asyncio.to_thread(store.get_balances, group.id, person_id)
            entries, _ = await asyncio.to_thread(
                lambda: store.list_entries(group.id, person_id, include_deleted=True, limit=100)
            )
            delegates = await asyncio.to_thread(store.list_delegates, group.id) if is_admin else []
            known_people = await asyncio.to_thread(store.list_people) if is_admin else []
            person_ids: set[str] = {person_id, acting_party, *group.members}
            for d in delegates:
                person_ids.add(d.actor_person_id)
                person_ids.add(d.party_person_id)
            for e in entries:
                person_ids.add(e.paid_by)
                person_ids.update(s.person_id for s in e.shares)
                if e.flagged_by:
                    person_ids.add(e.flagged_by)
                if e.flag_resolved_by:
                    person_ids.add(e.flag_resolved_by)
            names = await asyncio.to_thread(store.get_display_names, list(person_ids))
            fx_rates = await asyncio.to_thread(load_fx_rates, settings.fx_rates_file)
        except LedgerError as exc:
            names = await asyncio.to_thread(store.get_display_names, [person_id])
            status = 403 if exc.code == ErrorCode.FORBIDDEN else 404
            return _html_response(
                render_error(
                    "Access denied" if status == 403 else "Not found",
                    exc.detail,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        csrf = make_csrf_token(settings.csrf_secret, person_id, subject)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return _html_response(
            render_group_detail(
                person_id,
                group,
                bal,
                entries,
                csrf,
                today_iso=today,
                acting_as=acting_party,
                names=names,
                notice=notice,
                fx_rates=fx_rates,
                is_admin=is_admin,
                delegates=delegates,
                known_people=known_people,
            ),
            inline_script_hash=WEB_APP_JS_CSP_HASH,
        )

    async def add_member_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, is_admin = user
        group_id = request.path_params["group_id"]
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not is_admin:
            return _html_response(
                render_error(
                    "Access denied",
                    "Administrator privilege is required to add members.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        form = await request.form()
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        try:
            existing = str(form.get("existing_person_id") or "").strip()
            display_name = str(form.get("display_name") or "").strip()
            raw_pid = str(form.get("person_id") or "").strip().lower()
            target_pid = existing or raw_pid or slugify_id(display_name)
            if not target_pid:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "select a person or enter a name")
            await asyncio.to_thread(
                lambda: store.add_member(group_id, target_pid, display_name=display_name or None)
            )
        except LedgerError as exc:
            status = (
                404
                if exc.code == ErrorCode.NOT_FOUND
                else (409 if exc.code == ErrorCode.CONFLICT else 400)
            )
            return _html_response(
                render_error(
                    "Could not add member",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=member_added", status_code=303)

    async def add_delegate_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, is_admin = user
        group_id = request.path_params["group_id"]
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not is_admin:
            return _html_response(
                render_error(
                    "Access denied",
                    "Administrator privilege is required to add delegates.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        form = await request.form()
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        try:
            actor_pid = str(form.get("actor_person_id") or "").strip()
            party_pid = str(form.get("party_person_id") or "").strip()
            await asyncio.to_thread(store.add_delegate, group_id, actor_pid, party_pid)
        except LedgerError as exc:
            status = (
                404
                if exc.code == ErrorCode.NOT_FOUND
                else (409 if exc.code == ErrorCode.CONFLICT else 400)
            )
            return _html_response(
                render_error(
                    "Could not add delegate",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=delegate_added", status_code=303)

    async def add_entry_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, _ = user
        group_id = request.path_params["group_id"]
        form = await request.form()
        token = str(form.get("csrf_token") or "")
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not verify_csrf_token(settings.csrf_secret, person_id, subject, token):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        try:
            group, acting_party = await asyncio.to_thread(store.require_access, group_id, person_id)
            currency = str(form.get("currency") or "").strip().upper()
            amount_minor = parse_decimal_to_minor(str(form.get("amount") or ""), currency)
            if amount_minor > settings.hard_cap_minor:
                raise LedgerError(ErrorCode.OVER_CAP, "amount exceeds hard cap")
            raw_kind = str(form.get("kind") or "expense").strip()
            if raw_kind not in {"opening", "expense", "settlement"}:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid kind")
            kind: EntryKind = raw_kind  # type: ignore[assignment]
            date_str = str(form.get("date") or "").strip()
            paid_by = str(form.get("paid_by") or "").strip() or acting_party
            counterparty = str(form.get("counterparty") or "").strip() or None
            description = str(form.get("description") or "").strip()
            shares: dict[str, int] | None = None

            if kind == "expense":
                split_mode = str(form.get("split_mode") or "equal").strip()
                if split_mode == "equal":
                    shares = None
                elif split_mode.startswith("full:"):
                    target_pid = validate_person_id(split_mode.removeprefix("full:").strip())
                    if target_pid not in group.members:
                        raise LedgerError(
                            ErrorCode.INVALID_ARGUMENT, "split target must be a group member"
                        )
                    shares = {target_pid: amount_minor}
                elif split_mode == "percent":
                    percentages = {
                        m: parse_percentage(str(form.get(f"pct_{m}") or "")) for m in group.members
                    }
                    shares = resolve_percentage_shares(amount_minor, percentages, payer_id=paid_by)
                elif split_mode == "exact":
                    exact_shares: dict[str, int] = {}
                    for m in group.members:
                        exact_shares[m] = parse_decimal_to_minor(
                            str(form.get(f"exact_{m}") or ""),
                            currency,
                            allow_zero=True,
                        )
                    if sum(exact_shares.values()) != amount_minor:
                        raise LedgerError(
                            ErrorCode.INVALID_ARGUMENT,
                            "exact split amounts must sum to the expense total",
                        )
                    shares = exact_shares
                else:
                    raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid split_mode")

            await asyncio.to_thread(
                lambda: store.add_entry(
                    group_id,
                    person_id,
                    date=date_str,
                    currency=currency,
                    amount_minor=amount_minor,
                    kind=kind,
                    paid_by=paid_by,
                    shares=shares,
                    counterparty=counterparty,
                    description=description,
                )
            )
        except LedgerError as exc:
            status = (
                403
                if exc.code == ErrorCode.FORBIDDEN
                else (404 if exc.code == ErrorCode.NOT_FOUND else 400)
            )
            return _html_response(
                render_error(
                    "Could not add entry",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=entry_recorded", status_code=303)

    async def delete_entry_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, _ = user
        group_id = request.path_params["group_id"]
        entry_id = request.path_params["entry_id"]
        form = await request.form()
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        try:
            await asyncio.to_thread(store.soft_delete_entry, group_id, entry_id, person_id)
        except LedgerError as exc:
            status = (
                403
                if exc.code == ErrorCode.FORBIDDEN
                else (404 if exc.code == ErrorCode.NOT_FOUND else 409)
            )
            return _html_response(
                render_error(
                    "Could not delete entry",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=entry_deleted", status_code=303)

    async def undo_entry_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, _ = user
        group_id = request.path_params["group_id"]
        entry_id = request.path_params["entry_id"]
        form = await request.form()
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        try:
            await asyncio.to_thread(store.undo_delete_entry, group_id, entry_id, person_id)
        except LedgerError as exc:
            status = (
                403
                if exc.code == ErrorCode.FORBIDDEN
                else (404 if exc.code == ErrorCode.NOT_FOUND else 409)
            )
            return _html_response(
                render_error(
                    "Could not restore entry",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=entry_restored", status_code=303)

    async def flag_entry_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, _ = user
        group_id = request.path_params["group_id"]
        entry_id = request.path_params["entry_id"]
        form = await request.form()
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        reason = str(form.get("reason") or "")
        try:
            await asyncio.to_thread(
                lambda: store.flag_entry(group_id, entry_id, person_id, reason=reason)
            )
        except LedgerError as exc:
            status = (
                403
                if exc.code == ErrorCode.FORBIDDEN
                else (404 if exc.code == ErrorCode.NOT_FOUND else 409)
            )
            return _html_response(
                render_error(
                    "Could not flag entry",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=entry_flagged", status_code=303)

    async def resolve_flag_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, _ = user
        group_id = request.path_params["group_id"]
        entry_id = request.path_params["entry_id"]
        form = await request.form()
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        resolution = str(form.get("resolution") or "")
        try:
            await asyncio.to_thread(
                lambda: store.resolve_flag(group_id, entry_id, person_id, resolution=resolution)
            )
        except LedgerError as exc:
            status = (
                403
                if exc.code == ErrorCode.FORBIDDEN
                else (404 if exc.code == ErrorCode.NOT_FOUND else 409)
            )
            return _html_response(
                render_error(
                    "Could not resolve flag",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=entry_resolved", status_code=303)

    async def convert_balance_post(request: Request) -> Response:
        user = await _resolve_user(request)
        if user is None:
            return _html_response(render_signed_out(), status_code=401)
        person_id, subject, _ = user
        group_id = request.path_params["group_id"]
        form = await request.form()
        names = await asyncio.to_thread(store.get_display_names, [person_id])
        if not verify_csrf_token(
            settings.csrf_secret, person_id, subject, str(form.get("csrf_token") or "")
        ):
            return _html_response(
                render_error(
                    "Invalid CSRF token",
                    "Refresh the page and try again.",
                    person_id=person_id,
                    names=names,
                ),
                status_code=403,
            )
        try:
            await asyncio.to_thread(store.require_member, group_id, person_id)
            date_str = str(form.get("date") or "").strip()
            from_currency = validate_currency(str(form.get("from_currency") or ""))
            to_currency = validate_currency(str(form.get("to_currency") or ""))
            from_amount_minor = parse_decimal_to_minor(
                str(form.get("from_amount") or ""), from_currency
            )
            raw_to_amount = str(form.get("to_amount") or "").strip()
            raw_rate = str(form.get("rate") or "").strip()
            to_amount_minor: int | None = None
            if raw_to_amount:
                to_amount_minor = parse_decimal_to_minor(raw_to_amount, to_currency)
            elif raw_rate:
                dec_rate = parse_fx_rate(raw_rate)
                to_amount_minor = convert_minor_amount(
                    from_amount_minor, from_currency, to_currency, dec_rate
                )
            else:
                raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate or target amount is required")

            if (
                from_amount_minor > settings.hard_cap_minor
                or to_amount_minor > settings.hard_cap_minor
            ):
                raise LedgerError(ErrorCode.OVER_CAP, "amount exceeds hard cap")

            paid_by_from = str(form.get("paid_by_from") or "").strip() or None
            counterparty = str(form.get("counterparty") or "").strip() or None
            description = str(form.get("description") or "").strip()

            await asyncio.to_thread(
                lambda: store.convert_balance(
                    group_id,
                    person_id,
                    date=date_str,
                    from_currency=from_currency,
                    from_amount_minor=from_amount_minor,
                    to_currency=to_currency,
                    rate=raw_rate or None,
                    to_amount_minor=to_amount_minor,
                    counterparty=counterparty,
                    paid_by_from=paid_by_from,
                    description=description,
                )
            )
        except LedgerError as exc:
            status = (
                403
                if exc.code == ErrorCode.FORBIDDEN
                else (404 if exc.code == ErrorCode.NOT_FOUND else 400)
            )
            return _html_response(
                render_error(
                    "Could not convert balance",
                    exc.detail or exc.code.value,
                    person_id=person_id,
                    names=names,
                ),
                status_code=status,
            )
        return RedirectResponse(f"/groups/{group_id}?notice=balance_converted", status_code=303)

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
        Route("/groups/{group_id}/entries", add_entry_post, methods=["POST"]),
        Route("/groups/{group_id}/convert", convert_balance_post, methods=["POST"]),
        Route("/groups/{group_id}/entries/{entry_id}/delete", delete_entry_post, methods=["POST"]),
        Route("/groups/{group_id}/entries/{entry_id}/undo", undo_entry_post, methods=["POST"]),
        Route("/groups/{group_id}/entries/{entry_id}/flag", flag_entry_post, methods=["POST"]),
        Route("/groups/{group_id}/entries/{entry_id}/resolve", resolve_flag_post, methods=["POST"]),
    ]
    if auth is not None and hasattr(auth, "routes"):
        routes += auth.routes()

    app = Starlette(routes=routes)
    wrapped = auth.middleware(app) if (auth is not None and hasattr(auth, "middleware")) else app
    return TrustedHostMiddleware(wrapped, allowed_hosts=list(settings.allowed_hosts))
