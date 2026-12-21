"""Tests for the separate Web UI app, CSRF, OIDC auth injection, and attachment safety."""

from __future__ import annotations

import secrets
import sqlite3
import time
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from signin_window.oidc import BrowserAuth, OIDCConfig

import iou_ledger
from iou_ledger.attachments import read_attachment_bytes
from iou_ledger.results import ErrorCode, LedgerError
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore
from iou_ledger.web import create_web_app, make_csrf_token

SYNTHETIC_PERSON_ID = "dddddddd-0000-4000-8000-000000000001"


class FakeBrowserAuth:
    """Injectable auth adapter for offline Web UI tests."""

    def __init__(self) -> None:
        self.current_user: dict[str, Any] | None = None

    def identity(self, request: Any) -> dict[str, Any] | None:
        return self.current_user


def _make_web(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=("127.0.0.1", "localhost"),
        csrf_secret="test-csrf-secret-0123456789abcdef",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    store.create_group("demo-group", "Demo Shared", export_owner_person_id="alice")
    store.add_member("demo-group", "alice", role="owner")
    store.add_member("demo-group", "bob", role="member")
    auth = FakeBrowserAuth()
    app = create_web_app(settings, store, auth=auth)
    return settings, store, auth, app


def test_package_version_matches_pyproject() -> None:
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert iou_ledger.__version__ == pyproject["project"]["version"]


@pytest.mark.asyncio
async def test_web_ui_auth_csrf_crud_and_isolation(tmp_path: Path) -> None:
    settings, store, auth, app = _make_web(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        # Anonymous health check
        assert (await client.get("/health")).status_code == 200

        # Unauthenticated index -> 401
        r_unauth = await client.get("/")
        assert r_unauth.status_code == 401
        assert "Sign in required" in r_unauth.text

        # Sign in as Alice
        auth.current_user = {"sub": "sub-alice", "name": "Alice", "claims": {"person_id": "alice"}}
        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert "Demo Shared" in r_home.text

        r_grp = await client.get("/groups/demo-group")
        assert r_grp.status_code == 200
        csrf = make_csrf_token(settings.csrf_secret, "alice", "sub-alice")

        # Missing CSRF token -> 403
        r_no_csrf = await client.post(
            "/groups/demo-group/entries",
            data={
                "date": "2026-11-15",
                "kind": "expense",
                "currency": "EUR",
                "amount": "42.50",
                "paid_by": "alice",
                "description": "Groceries",
            },
        )
        assert r_no_csrf.status_code == 403

        # Valid CSRF -> 303 redirect and entry persisted
        r_add = await client.post(
            "/groups/demo-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-15",
                "kind": "expense",
                "currency": "EUR",
                "amount": "42.50",
                "paid_by": "alice",
                "description": "Groceries",
            },
        )
        assert r_add.status_code == 303

        entries, _ = store.list_entries("demo-group", "alice")
        assert len(entries) == 1
        entry_id = entries[0].id
        assert entries[0].amount_minor == 4250

        # Soft-delete and undo via Web UI
        r_del = await client.post(
            f"/groups/demo-group/entries/{entry_id}/delete",
            data={"csrf_token": csrf},
        )
        assert r_del.status_code == 303
        assert store.get_entry("demo-group", entry_id, "alice").deleted is True

        r_undo = await client.post(
            f"/groups/demo-group/entries/{entry_id}/undo",
            data={"csrf_token": csrf},
        )
        assert r_undo.status_code == 303
        assert store.get_entry("demo-group", entry_id, "alice").deleted is False

        # Non-member Carol is denied with 403 across GET and all POST routes
        auth.current_user = {"sub": "sub-carol", "name": "Carol", "claims": {"person_id": "carol"}}
        carol_csrf = make_csrf_token(settings.csrf_secret, "carol", "sub-carol")
        assert (await client.get("/groups/demo-group")).status_code == 403
        assert (
            await client.post(
                "/groups/demo-group/entries",
                data={
                    "csrf_token": carol_csrf,
                    "date": "2026-11-15",
                    "kind": "expense",
                    "currency": "EUR",
                    "amount": "10.00",
                    "paid_by": "alice",
                },
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/groups/demo-group/entries/{entry_id}/delete",
                data={"csrf_token": carol_csrf},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/groups/demo-group/entries/{entry_id}/undo",
                data={"csrf_token": carol_csrf},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/groups/demo-group/entries/{entry_id}/flag",
                data={"csrf_token": carol_csrf, "reason": "nope"},
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/groups/demo-group/entries/{entry_id}/resolve",
                data={"csrf_token": carol_csrf},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/groups/demo-group/convert",
                data={
                    "csrf_token": carol_csrf,
                    "date": "2026-11-15",
                    "from_currency": "EUR",
                    "from_amount": "10.00",
                    "to_currency": "USD",
                    "rate": "1.1",
                },
            )
        ).status_code == 403

        # Expense with counterparty fails closed with 400
        auth.current_user = {"sub": "sub-alice", "name": "Alice", "claims": {"person_id": "alice"}}
        r_exp_cp = await client.post(
            "/groups/demo-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-15",
                "kind": "expense",
                "currency": "EUR",
                "amount": "10.00",
                "paid_by": "alice",
                "counterparty": "bob",
            },
        )
        assert r_exp_cp.status_code == 400

        # Notice allowlist: known key renders fixed message; arbitrary query text is not reflected
        r_notice_ok = await client.get("/groups/demo-group?notice=entry_recorded")
        assert r_notice_ok.status_code == 200
        assert "Entry recorded." in r_notice_ok.text

        r_notice_bad = await client.get("/groups/demo-group?notice=PHISHING_BANNER_TEXT")
        assert r_notice_bad.status_code == 200
        assert "PHISHING_BANNER_TEXT" not in r_notice_bad.text


@pytest.mark.asyncio
async def test_retired_upload_and_attachment_routes_return_404(tmp_path: Path) -> None:
    settings, store, auth, app = _make_web(tmp_path)
    entry = store.add_entry(
        "demo-group",
        "alice",
        date="2026-11-15",
        currency="EUR",
        amount_minor=15000,
        kind="expense",
    )
    auth.current_user = {"sub": "sub-alice", "name": "Alice", "claims": {"person_id": "alice"}}
    csrf = make_csrf_token(settings.csrf_secret, "alice", "sub-alice")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        r_grp = await client.get("/groups/demo-group")
        assert r_grp.status_code == 200
        assert "/upload" not in r_grp.text
        assert ">Invoice<" not in r_grp.text

        assert (
            await client.get(f"/groups/demo-group/entries/{entry.id}/upload")
        ).status_code == 404
        assert (
            await client.post(
                f"/groups/demo-group/entries/{entry.id}/upload",
                data={"csrf_token": csrf},
            )
        ).status_code == 404
        assert (await client.get("/groups/demo-group/attachments/att_123")).status_code == 404

    # Direct path traversal attempt in read_attachment_bytes remains rejected
    with pytest.raises(LedgerError) as exc_info:
        read_attachment_bytes(settings.attachments_dir, "../iou_ledger.db")
    assert exc_info.value.code == ErrorCode.ATTACHMENT_INVALID


@pytest.mark.asyncio
async def test_web_ui_flag_resolve_promoted_settlement_and_fx_conversion(tmp_path: Path) -> None:
    import json

    from iou_ledger.templates import WEB_APP_JS_CSP_HASH

    rates_path = tmp_path / "fx-rates.json"
    rates_path.write_text(
        json.dumps(
            {
                "schema": "fx-rates/1",
                "base": "EUR",
                "as_of": "2026-11-10",
                "exported_at": "2026-11-10T00:00:00Z",
                "rates": {
                    "USD": {"rate": "1.09354", "date": "2026-11-10"},
                },
            }
        ),
        encoding="utf-8",
    )
    settings = Settings(
        data_dir=tmp_path,
        fx_rates_file=rates_path,
        allowed_hosts=("127.0.0.1", "localhost"),
        csrf_secret="test-csrf-secret-0123456789abcdef",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    store.create_group("pair-fx", "Pair FX", export_owner_person_id="alice")
    store.add_member("pair-fx", "alice", role="owner", display_name="Alice Example")
    store.add_member("pair-fx", "bob", role="member", display_name="Bob Example")

    # Bob owes Alice USD 200.00
    e_usd = store.add_entry(
        "pair-fx",
        "alice",
        date="2026-11-20",
        currency="USD",
        amount_minor=20000,
        kind="opening",
        paid_by="alice",
        counterparty="bob",
        description="USD carry-over",
    )

    auth = FakeBrowserAuth()
    app = create_web_app(settings, store, auth=auth)
    transport = httpx.ASGITransport(app=app)
    alice_csrf = make_csrf_token(settings.csrf_secret, "alice", "sub-alice")
    bob_csrf = make_csrf_token(settings.csrf_secret, "bob", "sub-bob")

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        # 1. Alice sees Settle (debtor=bob, creditor=alice) and Convert buttons + stale fx-rates auto-fill
        auth.current_user = {
            "sub": "sub-alice",
            "name": "Alice Example",
            "claims": {"person_id": "alice"},
        }
        r_alice = await client.get("/groups/pair-fx")
        assert r_alice.status_code == 200
        assert WEB_APP_JS_CSP_HASH in r_alice.headers["content-security-policy"]
        assert 'data-settle-trigger="1"' in r_alice.text
        assert 'data-debtor="bob" data-creditor="alice"' in r_alice.text
        assert 'data-convert-trigger="1"' in r_alice.text
        assert "data-fx-rates=" in r_alice.text
        assert "Auto-filled as of 2026-11-10 (stale &gt; 7 days)" in r_alice.text
        assert "<summary>Record an opening balance</summary>" in r_alice.text

        # 2. Bob sees Settle with debtor=bob, creditor=alice (since Bob's balance is negative)
        auth.current_user = {
            "sub": "sub-bob",
            "name": "Bob Example",
            "claims": {"person_id": "bob"},
        }
        r_bob = await client.get("/groups/pair-fx")
        assert r_bob.status_code == 200
        assert 'data-debtor="bob" data-creditor="alice"' in r_bob.text

        # 3. Bob flags USD entry; top callout banner + badge + Resolve control appear
        r_flag = await client.post(
            f"/groups/pair-fx/entries/{e_usd.id}/flag",
            data={"csrf_token": bob_csrf, "reason": "Verify USD amount"},
        )
        assert r_flag.status_code == 303
        assert "notice=entry_flagged" in r_flag.headers["location"]

        r_flagged_page = await client.get("/groups/pair-fx")
        assert "1 flagged entry" in r_flagged_page.text
        assert "Flagged" in r_flagged_page.text
        assert "Bob Example: Verify USD amount" in r_flagged_page.text
        assert f"/groups/pair-fx/entries/{e_usd.id}/resolve" in r_flagged_page.text

        # 4. Alice resolves with a note; Resolved note <details> appears, banner disappears
        auth.current_user = {
            "sub": "sub-alice",
            "name": "Alice Example",
            "claims": {"person_id": "alice"},
        }
        r_res = await client.post(
            f"/groups/pair-fx/entries/{e_usd.id}/resolve",
            data={"csrf_token": alice_csrf, "resolution": "Matches bank slip"},
        )
        assert r_res.status_code == 303
        assert "notice=entry_resolved" in r_res.headers["location"]

        r_resolved_page = await client.get("/groups/pair-fx")
        assert "flagged entry" not in r_resolved_page.text
        assert "<summary>Resolved note</summary>" in r_resolved_page.text
        assert "Resolved by Alice Example: Matches bank slip" in r_resolved_page.text

        # 5. Alice converts USD 200.00 -> EUR via POST /groups/pair-fx/convert
        r_conv = await client.post(
            "/groups/pair-fx/convert",
            data={
                "csrf_token": alice_csrf,
                "date": "2026-11-28",
                "from_currency": "USD",
                "from_amount": "200.00",
                "to_currency": "EUR",
                "rate": "0.91446",
                "to_amount": "182.89",
            },
        )
        assert r_conv.status_code == 303
        assert "notice=balance_converted" in r_conv.headers["location"]
        assert store.get_balances("pair-fx", "alice")["balances"] == {"EUR": 18289, "USD": 0}

        # Collapsed single FX row renders with FX badge and both deltas
        r_fx_page = await client.get("/groups/pair-fx")
        assert r_fx_page.status_code == 200
        assert '<span class="badge info">FX</span>' in r_fx_page.text
        assert "USD 200.00 -&gt; EUR 182.89" in r_fx_page.text
        assert "-USD 200.00" in r_fx_page.text
        assert "EUR 182.89" in r_fx_page.text

        # Flagging the FX pair counts as 1 item in the top callout banner
        entries, _ = store.list_entries("pair-fx", "alice")
        fx_leg = next(e for e in entries if e.fx_pair_id is not None)
        await client.post(
            f"/groups/pair-fx/entries/{fx_leg.id}/flag",
            data={"csrf_token": alice_csrf, "reason": "Check FX rate"},
        )
        r_fx_flagged = await client.get("/groups/pair-fx")
        assert "1 flagged entry" in r_fx_flagged.text

        # Deleting the FX row deletes both legs atomically
        await client.post(
            f"/groups/pair-fx/entries/{fx_leg.id}/delete",
            data={"csrf_token": alice_csrf},
        )
        assert store.get_balances("pair-fx", "alice")["balances"] == {"USD": 20000}

        # 6. 3-member group keeps explicit Paid by and Counterparty selects in Settlement
        store.create_group("trio-ui", "Trio UI", export_owner_person_id="alice")
        store.add_member("trio-ui", "alice")
        store.add_member("trio-ui", "bob")
        store.add_member("trio-ui", "carol")
        r_trio = await client.get("/groups/trio-ui")
        assert r_trio.status_code == 200
        assert "Select recipient" in r_trio.text
        assert "Select creditor" in r_trio.text


def test_oidc_mode_requires_non_empty_required_group(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        public_url="https://ledger.example.test",
        allowed_hosts=("ledger.example.test",),
        oidc_issuer="https://idp.example.test",
        oidc_client_id="iou-ledger",
        oidc_required_group="",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    with pytest.raises(ValueError, match="IOU_LEDGER_OIDC_REQUIRED_GROUP"):
        create_web_app(settings, store)


@pytest.fixture
def oidc_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Use real callback verification with a local, ephemeral signing key."""
    key = RSAKey.generate_key()
    key.ensure_kid()
    codes: dict[str, dict[str, Any]] = {}
    issuer = "https://idp.example.test"
    public_url = "https://ledger.example.test"

    def _mock_idp(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/authorize",
                    "token_endpoint": f"{issuer}/token",
                    "jwks_uri": f"{issuer}/jwks",
                },
            )
        if request.url.path == "/jwks":
            return httpx2.Response(200, json={"keys": [key.as_dict(private=False)]})
        if request.url.path == "/token":
            code = parse_qs(request.content.decode())["code"][0]
            claims = codes.pop(code)
            token = jwt.encode({"alg": "RS256", "kid": key.kid}, claims, key)
            return httpx2.Response(
                200, json={"token_type": "Bearer", "access_token": "example", "id_token": token}
            )
        return httpx2.Response(404)

    settings = Settings(
        data_dir=tmp_path,
        public_url=public_url,
        allowed_hosts=("ledger.example.test",),
        oidc_issuer=issuer,
        oidc_client_id="iou-ledger",
        oidc_required_group="iou-users",
        csrf_secret="test-csrf-secret-0123456789abcdef",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    store.create_group("demo-group", "Demo Shared", export_owner_person_id="alice")
    store.add_member("demo-group", "alice", role="owner")

    # Use the application's actual OIDC configuration with an offline provider.
    instances: list[BrowserAuth] = []

    def make_auth(config: OIDCConfig, **kwargs: Any) -> BrowserAuth:
        instance = BrowserAuth(config, transport=httpx2.MockTransport(_mock_idp), **kwargs)
        instances.append(instance)
        return instance

    monkeypatch.setattr("iou_ledger.web.BrowserAuth", make_auth)
    app = create_web_app(settings, store)
    (auth,) = instances

    async def sign_in(client: httpx.AsyncClient, name: str, *, allowed: bool = True):
        start = await client.get("/connections/login")
        assert start.status_code == 302
        assert start.headers["location"].startswith(f"{issuer}/authorize")
        params = parse_qs(urlsplit(start.headers["location"]).query)
        state = params["state"][0]
        now = int(time.time())
        code = secrets.token_urlsafe(24)
        codes[code] = {
            "iss": issuer,
            "aud": settings.oidc_client_id,
            "sub": "sub-alice",
            "person_id": "alice",
            "groups": ["iou-users"] if allowed else [],
            "name": name,
            "nonce": params["nonce"][0],
            "iat": now,
            "exp": now + 600,
        }
        return await client.get("/connections/callback", params={"state": state, "code": code})

    return (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=public_url),
        store,
        auth,
        sign_in,
    )


@pytest.mark.asyncio
async def test_real_browser_auth_connections_routes_do_not_404(oidc_app) -> None:
    client, store, auth, sign_in = oidc_app
    async with client:
        # Unauthenticated index with real BrowserAuth redirects to /connections/login for seamless SSO
        r_index = await client.get("/")
        assert r_index.status_code == 303
        assert r_index.headers["location"] == "/connections/login?automatic=1"

        r_group_unauth = await client.get("/groups/demo-group")
        assert r_group_unauth.status_code == 303
        assert (
            r_group_unauth.headers["location"]
            == "/connections/login?automatic=1&next=/groups/demo-group"
        )

        # /connections/ redirects unauthenticated users to /connections/login (not 404)
        r_conn_unauth = await client.get("/connections/")
        assert r_conn_unauth.status_code == 303
        assert r_conn_unauth.headers["location"] == "/connections/login?automatic=1"

        # /connections/callback handles invalid callback with 403 (not 404)
        r_cb = await client.get("/connections/callback?state=bad&code=bad")
        assert r_cb.status_code == 403

        # Only a fresh, verified sign-in may update the stored profile.
        assert auth.on_sign_in is not None
        profile = {"sub": "sub-alice", "claims": {"person_id": "alice"}}
        assert (await sign_in(client, " Alice   Example ")).status_code == 303
        assert store.get_display_names() == {"alice": "Alice Example"}
        auth.on_sign_in({**profile, "name": "Your account"})
        for claims in ({}, {"person_id": "INVALID"}, {"person_id": 123}):
            auth.on_sign_in({**profile, "claims": claims, "name": "Invalid"})
        auth.on_sign_in({**profile, "sub": "", "name": "Invalid"})
        assert store.get_display_names() == {"alice": "Alice Example"}

        r_conn_auth = await client.get("/connections/")
        assert r_conn_auth.status_code == 303
        assert r_conn_auth.headers["location"] == "/"

        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert 'action="/connections/logout"' in r_home.text
        assert "Signed in as <strong>Alice Example</strong>" in r_home.text

        r_logout = await client.post(
            "/connections/logout",
            headers={"Origin": str(client.base_url).rstrip("/")},
        )
        assert r_logout.status_code == 200
        assert "signed out" in r_logout.text.lower()


@pytest.mark.asyncio
async def test_profile_write_failure_preserves_verified_sign_in(
    oidc_app, caplog: pytest.LogCaptureFixture
) -> None:
    client, store, _, sign_in = oidc_app
    async with client:
        assert (await sign_in(client, "Alice Original")).status_code == 303
        with sqlite3.connect(store.db_path) as db:
            db.execute("""
                CREATE TRIGGER fail_cache BEFORE INSERT ON people
                BEGIN SELECT RAISE(ABORT, 'private storage detail'); END
            """)
        caplog.clear()
        result = await sign_in(client, "Alice Changed")
        assert result.status_code == 303
        assert (await client.get("/groups/demo-group")).status_code == 200
        assert store.get_display_names() == {"alice": "Alice Original"}
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert any("display name" in r.message.lower() for r in warnings)
        assert "alice" not in caplog.text.lower()
        assert "private storage detail" not in caplog.text

        with sqlite3.connect(store.db_path) as db:
            db.execute("DROP TRIGGER fail_cache")
        assert (await sign_in(client, "Alice Changed")).status_code == 303
        assert store.get_display_names() == {"alice": "Alice Changed"}
        assert (await sign_in(client, "Alice Denied", allowed=False)).status_code == 403
        assert (await client.get("/groups/demo-group")).status_code == 303
        assert store.get_display_names() == {"alice": "Alice Changed"}


@pytest.mark.asyncio
async def test_pages_use_suite_shell_and_group_filtered_switcher(tmp_path: Path) -> None:
    from signin_window.connections import SuiteDirectory
    from signin_window.oidc import PAGE_HEADERS

    settings, store, auth, app = _make_web(tmp_path)
    directory = SuiteDirectory.from_json(
        '{"name":"Suite","apps":['
        '{"label":"Split","url":"https://split.example/","groups":["iou"]},'
        '{"label":"Rides","url":"https://rides.example/","groups":["rides"]},'
        '{"label":"Vault","url":"https://vault.example/","groups":["vault"]}]}'
    )

    def suite(request: Any) -> Any:
        return directory.suite(
            groups=["iou", "rides"], current="https://split.example", account="Alice"
        )

    auth.suite = suite  # type: ignore[attr-defined]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        # Signed out: the shared shell and policy, but no directory of applications
        r_out = await client.get("/")
        assert r_out.status_code == 401
        assert r_out.headers["content-security-policy"] == PAGE_HEADERS["content-security-policy"]
        assert r_out.headers["cache-control"] == "no-store"
        assert 'class="suite-switch"' not in r_out.text
        assert "rides.example" not in r_out.text

        auth.current_user = {"sub": "sub-alice", "name": "Alice", "claims": {"person_id": "alice"}}
        for path in ("/", "/groups/demo-group"):
            r = await client.get(path)
            assert r.status_code == 200
            assert 'class="suite-switch"' in r.text
            assert "https://rides.example/" in r.text
            assert "vault.example" not in r.text
            assert 'action="/connections/logout"' in r.text

        # Refusals keep the top bar for a signed-in visitor
        auth.current_user = {"sub": "sub-eve", "name": "Eve", "claims": {"person_id": "eve"}}
        r_forbidden = await client.get("/groups/demo-group")
        assert r_forbidden.status_code == 403
        assert 'class="suite-switch"' in r_forbidden.text

        # Signing out again never reuses the previous visitor's directory
        auth.current_user = None
        r_again = await client.get("/groups/demo-group")
        assert r_again.status_code == 401
        assert 'class="suite-switch"' not in r_again.text


@pytest.mark.asyncio
async def test_old_session_cannot_undo_a_name_correction(tmp_path: Path) -> None:
    _, store, auth, app = _make_web(tmp_path)
    store.upsert_person("alice", "Alice Corrected")
    auth.current_user = {"sub": "sub-alice", "name": "Alice Old", "claims": {"person_id": "alice"}}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as client:
        for path in ("/", "/groups/demo-group"):
            response = await client.get(path)
            assert response.status_code == 200
            assert store.get_display_names(["alice"]) == {"alice": "Alice Corrected"}
            assert "Alice Corrected" in response.text
            assert "Alice Old" not in response.text


@pytest.mark.asyncio
async def test_web_ui_pocket_id_display_names_and_split_modes(tmp_path: Path) -> None:
    """Display names sync from OIDC and render everywhere; full/percent/exact splits work."""
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=("127.0.0.1", "localhost"),
        csrf_secret="test-csrf-secret-0123456789abcdef",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    uuid_member = SYNTHETIC_PERSON_ID
    store.create_group("pair-group", "Pair Shared", export_owner_person_id="alice")
    store.add_member("pair-group", "alice", role="owner", display_name="Alice Example")
    store.add_member("pair-group", uuid_member, role="member", display_name="Bob Example")

    auth = FakeBrowserAuth()
    app = create_web_app(settings, store, auth=auth)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        # Render the Pocket ID name stored at sign-in
        auth.current_user = {
            "sub": "sub-alice",
            "name": "Alice Example",
            "claims": {"person_id": "alice"},
        }
        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert "Signed in as <strong>Alice Example</strong>" in r_home.text
        assert "Alice Example, Bob Example" in r_home.text
        assert uuid_member not in r_home.text

        r_js = await client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "javascript" in r_js.headers["content-type"]
        assert r_js.headers["x-content-type-options"] == "nosniff"

        r_grp = await client.get("/groups/pair-group")
        assert r_grp.status_code == 200
        from iou_ledger.templates import WEB_APP_JS_CSP_HASH

        assert WEB_APP_JS_CSP_HASH in r_grp.headers["content-security-policy"]
        assert "100% Bob" in r_grp.text
        assert "Custom %" in r_grp.text
        assert "Exact" in r_grp.text
        assert f'<option value="{uuid_member}">Bob Example</option>' in r_grp.text

        csrf = make_csrf_token(settings.csrf_secret, "alice", "sub-alice")

        # 1. Paid by Alice, 100% owed by Bob
        r_full = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "100.00",
                "paid_by": "alice",
                "split_mode": f"full:{uuid_member}",
                "description": "Flight booked for Bob",
            },
        )
        assert r_full.status_code == 303

        # 2. Split by percentage: 30% Alice / 70% Bob on EUR 100.00
        r_pct = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "100.00",
                "paid_by": "alice",
                "split_mode": "percent",
                "pct_alice": "30",
                f"pct_{uuid_member}": "70",
                "description": "Shared dinner 30/70",
            },
        )
        assert r_pct.status_code == 303

        # 3. Odd-cent percentage split (33.33% / 66.67% on EUR 10.01 -> exact sum 1001)
        r_odd = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "10.01",
                "paid_by": "alice",
                "split_mode": "percent",
                "pct_alice": "33.33",
                f"pct_{uuid_member}": "66.67",
                "description": "Odd cent split",
            },
        )
        assert r_odd.status_code == 303

        # 4. Split by exact amounts: 12.34 Alice / 37.66 Bob on EUR 50.00
        r_exact = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "50.00",
                "paid_by": "alice",
                "split_mode": "exact",
                "exact_alice": "12.34",
                f"exact_{uuid_member}": "37.66",
                "description": "Exact split",
            },
        )
        assert r_exact.status_code == 303

        # 5. Invalid percentage total (90%) -> 400
        r_bad_pct = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "50.00",
                "paid_by": "alice",
                "split_mode": "percent",
                "pct_alice": "40",
                f"pct_{uuid_member}": "50",
                "description": "Bad pct",
            },
        )
        assert r_bad_pct.status_code == 400
        assert "100%" in r_bad_pct.text

        # 6. Invalid exact total -> 400
        r_bad_exact = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "50.00",
                "paid_by": "alice",
                "split_mode": "exact",
                "exact_alice": "10.00",
                f"exact_{uuid_member}": "10.00",
                "description": "Bad exact",
            },
        )
        assert r_bad_exact.status_code == 400

        # 7. full:<non-member> -> 400
        r_bad_full = await client.post(
            "/groups/pair-group/entries",
            data={
                "csrf_token": csrf,
                "date": "2026-11-27",
                "kind": "expense",
                "currency": "EUR",
                "amount": "50.00",
                "paid_by": "alice",
                "split_mode": "full:carol",
                "description": "Bad full",
            },
        )
        assert r_bad_full.status_code == 400

        # Verify exact balances: +10000 + 7000 + 667 + 3766
        bal = store.get_balances("pair-group", "alice")
        assert bal["balances"]["EUR"] == 10000 + 7000 + 667 + 3766

        # Verify rendered entry rows show display names & split summary
        r_grp_after = await client.get("/groups/pair-group")
        assert r_grp_after.status_code == 200
        assert "Paid by Alice Example · 100% Bob Example" in r_grp_after.text
        assert "Alice Example 30%, Bob Example 70%" in r_grp_after.text

        # Verify iou-export/1 remains strictly zero-PII (no display names leaked)
        export_text = (settings.resolved_export_dir / "pair-group" / "latest.json").read_text()
        assert "Alice Example" not in export_text
        assert "Bob Example" not in export_text


@pytest.mark.asyncio
async def test_admin_gated_group_creation_shared_party_and_settings(tmp_path: Path) -> None:
    # 0. Default unset oidc_admin_group fails closed even for users with admin groups
    closed_settings = Settings(
        data_dir=tmp_path / "closed",
        allowed_hosts=("127.0.0.1", "localhost"),
        csrf_secret="test-csrf-secret-0123456789abcdef",
    )
    closed_store = LedgerStore(
        closed_settings.db_path,
        closed_settings.resolved_export_dir,
        closed_settings.attachments_dir,
    )
    closed_auth = FakeBrowserAuth()
    closed_auth.current_user = {
        "sub": "sub-alice",
        "name": "Alice Example",
        "groups": ["iou-users", "iou-admins"],
        "claims": {"person_id": "alice"},
    }
    closed_app = create_web_app(closed_settings, closed_store, auth=closed_auth)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=closed_app), base_url="http://127.0.0.1:8080"
    ) as closed_client:
        assert "/groups/new" not in (await closed_client.get("/")).text
        assert (await closed_client.get("/groups/new")).status_code == 403

    settings = Settings(
        data_dir=tmp_path / "open",
        allowed_hosts=("127.0.0.1", "localhost"),
        csrf_secret="test-csrf-secret-0123456789abcdef",
        oidc_admin_group="iou-admins",
        shared_party_raw="household:Alice & Bob:alice,bob",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    store.upsert_person(SYNTHETIC_PERSON_ID, "Carol Friend")
    store.upsert_person("bob", "Bob Example")
    auth = FakeBrowserAuth()
    app = create_web_app(settings, store, auth=auth)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        # Unauthenticated GET/POST /groups/new -> 401
        assert (await client.get("/groups/new")).status_code == 401
        assert (await client.post("/groups/new", data={"name": "Anon"})).status_code == 401

        # Non-admin user: no "+ New group" button, GET/POST /groups/new -> 403
        auth.current_user = {
            "sub": "sub-carol",
            "name": "Carol Friend",
            "groups": ["iou-users"],
            "claims": {"person_id": SYNTHETIC_PERSON_ID},
        }
        r_idx_non = await client.get("/")
        assert r_idx_non.status_code == 200
        assert "/groups/new" not in r_idx_non.text
        assert (await client.get("/groups/new")).status_code == 403
        carol_csrf = make_csrf_token(settings.csrf_secret, SYNTHETIC_PERSON_ID, "sub-carol")
        r_post_non = await client.post(
            "/groups/new",
            data={"csrf_token": carol_csrf, "name": "Nope", "members": "bob"},
        )
        assert r_post_non.status_code == 403

        # Admin user: sees "+ New group", sees display name picker (hiding UUID) & shared-party toggle
        auth.current_user = {
            "sub": "sub-alice",
            "name": "Alice Example",
            "groups": ["iou-users", "iou-admins"],
            "claims": {"person_id": "alice"},
        }
        r_idx_adm = await client.get("/")
        assert r_idx_adm.status_code == 200
        assert "/groups/new" in r_idx_adm.text

        r_new = await client.get("/groups/new")
        assert r_new.status_code == 200
        assert "Alice &amp; Bob" in r_new.text
        assert "Carol Friend" in r_new.text

        csrf = make_csrf_token(settings.csrf_secret, "alice", "sub-alice")

        # Missing CSRF -> 403
        assert (
            await client.post("/groups/new", data={"name": "No CSRF", "members": "bob"})
        ).status_code == 403

        # Reserved group_id "new" -> 400
        r_reserved = await client.post(
            "/groups/new",
            data={
                "csrf_token": csrf,
                "name": "Reserved",
                "group_id": "new",
                "members": SYNTHETIC_PERSON_ID,
            },
        )
        assert r_reserved.status_code == 400

        # Create shared-party group picking Carol by UUID + auto-slugged group_id
        r_create = await client.post(
            "/groups/new",
            data={
                "csrf_token": csrf,
                "name": "Ski Trip 2026",
                "side": "shared",
                "members": SYNTHETIC_PERSON_ID,
                "export_owner_person_id": "household",
            },
            follow_redirects=False,
        )
        assert r_create.status_code == 303
        assert r_create.headers["location"] == "/groups/ski-trip-2026?notice=group_created"

        grp = store.get_group("ski-trip-2026")
        assert grp.members == [SYNTHETIC_PERSON_ID, "household"]
        assert grp.export_owner_person_id == "household"
        delegates = store.list_delegates("ski-trip-2026")
        assert {(d.actor_person_id, d.party_person_id) for d in delegates} == {
            ("alice", "household"),
            ("bob", "household"),
        }

        # Admin sees Group settings on detail page; missing CSRF on /members and /delegates -> 403
        r_det = await client.get("/groups/ski-trip-2026")
        assert r_det.status_code == 200
        assert "Group settings (admin)" in r_det.text
        assert (
            await client.post(
                "/groups/ski-trip-2026/members",
                data={"display_name": "Missing CSRF"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/groups/ski-trip-2026/delegates",
                data={"actor_person_id": "eve", "party_person_id": "household"},
            )
        ).status_code == 403

        r_add_m = await client.post(
            "/groups/ski-trip-2026/members",
            data={"csrf_token": csrf, "display_name": "Dave New"},
            follow_redirects=False,
        )
        assert r_add_m.status_code == 303
        assert "dave-new" in store.get_group("ski-trip-2026").members

        r_add_d = await client.post(
            "/groups/ski-trip-2026/delegates",
            data={"csrf_token": csrf, "actor_person_id": "eve", "party_person_id": "dave-new"},
            follow_redirects=False,
        )
        assert r_add_d.status_code == 303
        assert any(
            d.actor_person_id == "eve" and d.party_person_id == "dave-new"
            for d in store.list_delegates("ski-trip-2026")
        )

        # Non-admin detail page hides admin settings and cannot POST to /members or /delegates
        auth.current_user = {
            "sub": "sub-carol",
            "name": "Carol Friend",
            "groups": ["iou-users"],
            "claims": {"person_id": SYNTHETIC_PERSON_ID},
        }
        r_det_non = await client.get("/groups/ski-trip-2026")
        assert r_det_non.status_code == 200
        assert "Group settings (admin)" not in r_det_non.text
        assert (
            await client.post(
                "/groups/ski-trip-2026/members",
                data={"csrf_token": carol_csrf, "display_name": "Sneaky"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/groups/ski-trip-2026/delegates",
                data={
                    "csrf_token": carol_csrf,
                    "actor_person_id": "x",
                    "party_person_id": "household",
                },
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_web_ui_hides_zero_balance_currencies(tmp_path: Path) -> None:
    """Zero-balance currencies are hidden on both / and /groups/<id> while keeping dropdown options."""
    _settings, store, auth, app = _make_web(tmp_path)

    # Group 1: active EUR balance + settled NZD balance (0.00)
    store.add_entry(
        "demo-group",
        "alice",
        date="2026-11-20",
        currency="EUR",
        amount_minor=20000,
        kind="expense",
        paid_by="alice",
        description="Shared hotel",
    )
    store.add_entry(
        "demo-group",
        "alice",
        date="2026-11-21",
        currency="NZD",
        amount_minor=10000,
        kind="expense",
        paid_by="alice",
        description="NZD activity",
    )
    store.add_entry(
        "demo-group",
        "bob",
        date="2026-11-22",
        currency="NZD",
        amount_minor=5000,
        kind="settlement",
        paid_by="bob",
        counterparty="alice",
        description="Settled NZD",
    )

    # Group 2: all historical currencies settled to 0.00
    store.create_group("settled-group", "All Settled Group", export_owner_person_id="alice")
    store.add_member("settled-group", "alice", role="owner")
    store.add_member("settled-group", "bob", role="member")
    store.add_entry(
        "settled-group",
        "alice",
        date="2026-11-21",
        currency="NZD",
        amount_minor=6000,
        kind="expense",
        paid_by="alice",
        description="NZD lunch",
    )
    store.add_entry(
        "settled-group",
        "bob",
        date="2026-11-22",
        currency="NZD",
        amount_minor=3000,
        kind="settlement",
        paid_by="bob",
        counterparty="alice",
        description="Paid back",
    )

    assert store.get_balances("demo-group", "alice")["balances"] == {"EUR": 10000, "NZD": 0}
    assert store.get_balances("settled-group", "alice")["balances"] == {"NZD": 0}

    auth.current_user = {"sub": "sub-alice", "name": "Alice", "claims": {"person_id": "alice"}}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        r_home = await client.get("/")
        assert r_home.status_code == 200
        assert "EUR 100.00" in r_home.text
        assert "NZD 0.00" not in r_home.text
        assert '<span class="badge ok">Settled</span>' in r_home.text

        r_demo = await client.get("/groups/demo-group")
        assert r_demo.status_code == 200
        assert "EUR 100.00" in r_demo.text
        assert "NZD 0.00" not in r_demo.text
        assert '<option value="NZD">NZD</option>' in r_demo.text

        r_settled = await client.get("/groups/settled-group")
        assert r_settled.status_code == 200
        assert "NZD 0.00" not in r_settled.text
        assert "All settled." in r_settled.text
