"""Bridge one local stdio client to the standalone MCP server."""

from __future__ import annotations

import os
from functools import partial

import httpx2
from fastmcp import FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server import create_proxy

from .models import validate_person_id
from .results import LedgerError
from .settings import Settings


async def _refuse_redirect(response: httpx2.Response) -> None:
    # The MCP SDK handles same-origin redirects itself, even with follow_redirects=False.
    # Stop before it can replay the bearer or put the Location in an error.
    if response.is_redirect:
        raise httpx2.RequestError("Standalone MCP redirects are disabled")


async def _require_endpoint(url: str, request: httpx2.Request) -> None:
    if request.url != httpx2.URL(url):
        raise httpx2.RequestError("Unexpected standalone MCP destination")


def _local_client(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: httpx2.Timeout | None = None,
    auth: httpx2.Auth | None = None,
    **_: object,
) -> httpx2.AsyncClient:
    # Only use the configured bearer. Discard forwarded headers and FastMCP's redirect flag.
    return httpx2.AsyncClient(
        auth=auth,
        timeout=timeout or httpx2.Timeout(30, read=300),
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [partial(_require_endpoint, url)], "response": [_refuse_redirect]},
    )


def create_stdio_proxy(port: int | None) -> FastMCP:
    try:
        person = validate_person_id(os.environ.get("IOU_LEDGER_STDIO_PERSON", ""))
    except LedgerError:
        raise ValueError("Set IOU_LEDGER_STDIO_PERSON to a valid person ID") from None
    token = os.environ.get("IOU_LEDGER_STDIO_TOKEN", "")
    if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("Set IOU_LEDGER_STDIO_TOKEN to a valid standalone bearer token")
    if port is None:
        try:
            port = int(os.environ.get("IOU_LEDGER_MCP_PORT", Settings.mcp_port))
        except ValueError:
            raise ValueError("Invalid IOU_LEDGER_MCP_PORT") from None
    if not 1 <= port <= 65535:
        raise ValueError("The standalone MCP port must be between 1 and 65535")

    url = f"http://127.0.0.1:{port}/users/{person}/mcp"
    transport = StreamableHttpTransport(
        url,
        auth=token,
        httpx_client_factory=partial(_local_client, url),
    )
    return create_proxy(transport, name="IOU Ledger", provider_error_strategy="raise")
