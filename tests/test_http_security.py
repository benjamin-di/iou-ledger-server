"""HTTP boundary tests: bearer auth, X-Fleet-Person without bearer, Host/Origin refusal, standalone mode."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from iou_ledger.mcp_server import MAX_HTTP_BODY_BYTES, create_mcp_http_app
from iou_ledger.settings import Settings
from iou_ledger.store import LedgerStore

VALID_BEARER = "test-backend-bearer-token-0123456789abcdef"
ALICE_TOKEN = "alice-standalone-token-0123456789abcdef012345"
BOB_TOKEN = "bob-standalone-token-0123456789abcdef01234567"

MCP_INIT_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "iou_status", "arguments": {}},
}


def _make_gateway_app(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=("127.0.0.1", "localhost"),
        backend_tokens=(VALID_BEARER,),
        auth_mode="gateway",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    store.create_group("demo-group", "Demo")
    store.add_member("demo-group", "alice")
    return create_mcp_http_app(settings, store)


def test_gateway_mode_refuses_startup_without_backend_token(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, backend_tokens=(), auth_mode="gateway")
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    with pytest.raises(ValueError, match="IOU_LEDGER_BACKEND_TOKENS"):
        create_mcp_http_app(settings, store)


@pytest.mark.asyncio
async def test_gateway_http_auth_host_and_origin_enforcement(tmp_path: Path) -> None:
    app = _make_gateway_app(tmp_path)
    async with app.app.router.lifespan_context(app.app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            # 1. GET /health is anonymous
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"

            # 2. X-Fleet-Person WITHOUT bearer is rejected (401)
            r_no_bearer = await client.post(
                "/mcp",
                headers={
                    "X-Fleet-Person": "alice",
                    "Accept": "application/json, text/event-stream",
                },
                json=MCP_INIT_BODY,
            )
            assert r_no_bearer.status_code == 401

            # 3. Valid bearer WITHOUT X-Fleet-Person is rejected (401)
            r_no_person = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {VALID_BEARER}",
                    "Accept": "application/json, text/event-stream",
                },
                json=MCP_INIT_BODY,
            )
            assert r_no_person.status_code == 401

            # 4. Disallowed Host header is refused (403)
            r_bad_host = await client.get("/health", headers={"Host": "evil.example.com"})
            assert r_bad_host.status_code == 403

            # 5. Mismatched Origin header is refused (403)
            r_bad_origin = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {VALID_BEARER}",
                    "X-Fleet-Person": "alice",
                    "Origin": "https://evil.example.com",
                    "Accept": "application/json, text/event-stream",
                },
                json=MCP_INIT_BODY,
            )
            assert r_bad_origin.status_code == 403

            # 6. Valid bearer + X-Fleet-Person succeeds over stateless streamable HTTP
            r_ok = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {VALID_BEARER}",
                    "X-Fleet-Person": "alice",
                    "Accept": "application/json, text/event-stream",
                },
                json=MCP_INIT_BODY,
            )
            assert r_ok.status_code == 200
            data = r_ok.json()
            result = data["result"]
            payload = (
                result["structuredContent"]
                if "structuredContent" in result
                else json.loads(result["content"][0]["text"])
            )
            assert payload["ok"] is True
            assert payload["person_id"] == "alice"
            assert payload["group_count"] == 1


@pytest.mark.asyncio
async def test_standalone_multi_user_token_isolation(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=("127.0.0.1", "localhost"),
        auth_mode="standalone",
    )
    store = LedgerStore(settings.db_path, settings.resolved_export_dir, settings.attachments_dir)
    store.create_group("demo-group", "Demo")
    store.add_member("demo-group", "alice")
    store.set_standalone_token("alice", ALICE_TOKEN)
    store.set_standalone_token("bob", BOB_TOKEN)

    app = create_mcp_http_app(settings, store)
    async with app.app.router.lifespan_context(app.app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            # Alice's token on Alice's endpoint -> 200
            r_alice = await client.post(
                "/users/alice/mcp",
                headers={
                    "Authorization": f"Bearer {ALICE_TOKEN}",
                    "Accept": "application/json, text/event-stream",
                },
                json=MCP_INIT_BODY,
            )
            assert r_alice.status_code == 200

            # Bob's token on Alice's endpoint -> 401
            r_cross = await client.post(
                "/users/alice/mcp",
                headers={
                    "Authorization": f"Bearer {BOB_TOKEN}",
                    "Accept": "application/json, text/event-stream",
                },
                json=MCP_INIT_BODY,
            )
            assert r_cross.status_code == 401


async def _raw_asgi_request(
    app,
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: list[tuple[bytes, bytes]],
    body: bytes = b"",
) -> tuple[int, bytes]:
    status_code = 0
    chunks: list[bytes] = []
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }
    await app(scope, receive, send)
    return status_code, b"".join(chunks)


@pytest.mark.asyncio
async def test_duplicate_headers_origin_path_and_body_size_limits(tmp_path: Path) -> None:
    app = _make_gateway_app(tmp_path)
    body_bytes = json.dumps(MCP_INIT_BODY).encode("utf-8")
    base_headers = [
        (b"host", b"127.0.0.1:8000"),
        (b"authorization", f"Bearer {VALID_BEARER}".encode("ascii")),
        (b"x-fleet-person", b"alice"),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
    ]

    async with app.app.router.lifespan_context(app.app):
        # 1. Duplicate sensitive headers -> 400
        for dup_name, dup_val in (
            (b"host", b"127.0.0.1:8000"),
            (b"origin", b"http://127.0.0.1:8000"),
            (b"authorization", f"Bearer {VALID_BEARER}".encode("ascii")),
            (b"x-fleet-person", b"bob"),
            (b"content-length", str(len(body_bytes)).encode("ascii")),
        ):
            headers = list(base_headers)
            if dup_name == b"origin":
                headers.append((b"origin", b"http://127.0.0.1:8000"))
            elif dup_name == b"content-length":
                headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))
            headers.append((dup_name, dup_val))
            status, _ = await _raw_asgi_request(app, headers=headers, body=body_bytes)
            assert status == 400, f"expected 400 for duplicate {dup_name!r}, got {status}"

        # 2. Origin with path, query, or fragment -> 403
        for bad_origin in (
            b"http://127.0.0.1:8000/",
            b"http://127.0.0.1:8000/evil",
            b"http://127.0.0.1:8000?x=1",
            b"http://127.0.0.1:8000#frag",
        ):
            status, _ = await _raw_asgi_request(
                app,
                headers=[*base_headers, (b"origin", bad_origin)],
                body=body_bytes,
            )
            assert status == 403, f"expected 403 for origin {bad_origin!r}, got {status}"

        # Exact Origin without path/query/fragment -> 200
        status_ok, _ = await _raw_asgi_request(
            app,
            headers=[*base_headers, (b"origin", b"http://127.0.0.1:8000")],
            body=body_bytes,
        )
        assert status_ok == 200

        # 3. > 256 KiB body rejected with 413 (both via Content-Length and streamed body)
        oversized = b"x" * (MAX_HTTP_BODY_BYTES + 1)
        status_cl, _ = await _raw_asgi_request(
            app,
            headers=[*base_headers, (b"content-length", str(len(oversized)).encode("ascii"))],
            body=b"",
        )
        assert status_cl == 413

        status_stream, _ = await _raw_asgi_request(
            app,
            headers=base_headers,
            body=oversized,
        )
        assert status_stream == 413
