"""Command-line interface for iou-ledger."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Sequence

import uvicorn

from . import __version__
from .mcp_server import create_mcp_http_app
from .notifier import SplitNotifier
from .results import LedgerError
from .settings import Settings
from .store import LedgerStore
from .web import create_web_app

logger = logging.getLogger("iou_ledger.cli")
_EXPORT_REFRESH_INTERVAL_SECONDS = 300.0


def _open_store(settings: Settings) -> LedgerStore:
    return LedgerStore(
        settings.db_path,
        settings.resolved_export_dir,
        people_export_dir=settings.resolved_people_export_dir,
        shared_party_id=(settings.shared_party[0] if settings.shared_party else None),
        cursor_secret=settings.cursor_secret,
    )


async def _export_refresh_loop(
    store: LedgerStore,
    stop_event: asyncio.Event,
    *,
    interval_seconds: float = _EXPORT_REFRESH_INTERVAL_SECONDS,
) -> None:
    while not stop_event.is_set():
        try:
            refreshed = await asyncio.to_thread(store.refresh_stale_exports)
            if refreshed:
                logger.info("refreshed exports for groups: %s", ", ".join(refreshed))
        except Exception:
            logger.exception("export refresh failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue


async def _run_both_servers(
    settings: Settings,
    store: LedgerStore,
    *,
    mcp_host: str,
    mcp_port: int,
    web_host: str,
    web_port: int,
) -> None:
    mcp_app = create_mcp_http_app(settings, store)
    web_app = create_web_app(settings, store)
    mcp_server = uvicorn.Server(
        uvicorn.Config(
            mcp_app, host=mcp_host, port=mcp_port, log_level="info", timeout_keep_alive=65
        )
    )
    web_server = uvicorn.Server(
        uvicorn.Config(
            web_app, host=web_host, port=web_port, log_level="info", timeout_keep_alive=65
        )
    )

    stop_event = asyncio.Event()
    bg_tasks: list[asyncio.Task[None]] = [
        asyncio.create_task(_export_refresh_loop(store, stop_event)),
    ]
    if settings.notifications_enabled:
        bg_tasks.append(
            asyncio.create_task(SplitNotifier(settings, store).serve_forever(stop_event))
        )
    try:
        await asyncio.gather(mcp_server.serve(), web_server.serve())
    finally:
        stop_event.set()
        for task in bg_tasks:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iou-ledger",
        description="Shared multi-currency IOU and invoice ledger.",
    )
    parser.add_argument("--version", action="version", version=f"iou-ledger {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run MCP and Web UI servers on separate ports.")
    p_serve.add_argument("--mcp-host", default=None)
    p_serve.add_argument("--mcp-port", type=int, default=None)
    p_serve.add_argument("--web-host", default=None)
    p_serve.add_argument("--web-port", type=int, default=None)

    p_mcp = sub.add_parser("serve-mcp", help="Run only the MCP server.")
    mode = p_mcp.add_mutually_exclusive_group()
    mode.add_argument("--host", default=None)
    p_mcp.add_argument("--port", type=int, default=None)
    mode.add_argument(
        "--stdio", action="store_true", help="Bridge stdio to the local standalone MCP server."
    )

    p_web = sub.add_parser("serve-web", help="Run only the Web UI server.")
    p_web.add_argument("--host", default=None)
    p_web.add_argument("--port", type=int, default=None)

    sub.add_parser("health", help="Check SQLite database integrity.")

    p_gc = sub.add_parser("group-create", help="Create a new IOU group.")
    p_gc.add_argument("group_id", help="Group slug matching [a-z0-9-]+.")
    p_gc.add_argument("--name", required=True, help="Display name for the group.")
    p_gc.add_argument("--export-owner", default=None, help="Optional export owner person_id.")

    p_ma = sub.add_parser("member-add", help="Add a person_id to a group roster.")
    p_ma.add_argument("group_id", help="Group slug.")
    p_ma.add_argument("person_id", help="Administrator-owned person_id.")
    p_ma.add_argument("--role", choices=("member", "owner"), default="member")
    p_ma.add_argument("--name", default=None, help="Optional display name for the person.")

    p_da = sub.add_parser(
        "delegate-add", help="Authorize an actor person_id to operate a group on behalf of a party."
    )
    p_da.add_argument("group_id", help="Group slug.")
    p_da.add_argument("actor_person_id", help="Authenticated Pocket ID person_id.")
    p_da.add_argument("--as", dest="party_person_id", required=True, help="Ledger party person_id.")
    p_da.add_argument("--name", default=None, help="Optional display name for the actor.")

    p_dr = sub.add_parser("delegate-remove", help="Remove a delegated operator from a group.")
    p_dr.add_argument("group_id", help="Group slug.")
    p_dr.add_argument("actor_person_id", help="Authenticated Pocket ID person_id.")

    p_pn = sub.add_parser("person-set-name", help="Set or update a person's display name.")
    p_pn.add_argument("person_id", help="Administrator-owned person_id.")
    p_pn.add_argument("--name", required=True, help="Display name (e.g. from Pocket ID).")

    p_exp = sub.add_parser("export", help="Write iou-export/1 JSON snapshots.")
    p_exp.add_argument("--group", default=None, help="Optional single group_id to export.")

    p_tok = sub.add_parser(
        "token-set", help="Set a standalone mode per-user bearer token (reads token from stdin)."
    )
    p_tok.add_argument("person_id", help="User person_id.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve-mcp" and args.stdio:
        from .stdio import create_stdio_proxy

        try:
            proxy = create_stdio_proxy(args.port)
        except ValueError as exc:
            parser.error(str(exc))
        proxy.run(transport="stdio", show_banner=False)
        return 0

    settings = Settings.from_env()
    store = _open_store(settings)

    try:
        if args.command == "health":
            ok = store.integrity_check()
            print(json.dumps({"status": "ok" if ok else "error", "version": __version__}))
            return 0 if ok else 1

        if args.command == "group-create":
            group = store.create_group(
                args.group_id, args.name, export_owner_person_id=args.export_owner
            )
            print(json.dumps(group.model_dump(mode="json")))
            return 0

        if args.command == "member-add":
            member = store.add_member(
                args.group_id, args.person_id, role=args.role, display_name=args.name
            )
            print(json.dumps(member.model_dump(mode="json")))
            return 0

        if args.command == "delegate-add":
            delegate = store.add_delegate(
                args.group_id,
                args.actor_person_id,
                args.party_person_id,
                display_name=args.name,
            )
            print(json.dumps(delegate.model_dump(mode="json")))
            return 0

        if args.command == "delegate-remove":
            removed = store.remove_delegate(args.group_id, args.actor_person_id)
            print(
                json.dumps(
                    {
                        "group_id": args.group_id,
                        "actor_person_id": args.actor_person_id,
                        "removed": removed,
                    }
                )
            )
            return 0

        if args.command == "person-set-name":
            stored = store.upsert_person(args.person_id, args.name)
            print(json.dumps({"person_id": args.person_id, "display_name": stored}))
            return 0

        if args.command == "export":
            group_ids = [args.group] if args.group else store.list_all_group_ids()
            written: list[str] = []
            for gid in group_ids:
                written.extend(str(p) for p in store.export_group(gid))
            if not args.group and not group_ids:
                store.export_people()
            print(json.dumps({"exported": written}))
            return 0

        if args.command == "token-set":
            raw = sys.stdin.read().strip()
            store.set_standalone_token(args.person_id, raw)
            print(json.dumps({"ok": True, "person_id": args.person_id}))
            return 0

        if args.command == "serve-mcp":
            app = create_mcp_http_app(settings, store)
            uvicorn.run(
                app,
                host=args.host or settings.mcp_host,
                port=args.port or settings.mcp_port,
                log_level="info",
                timeout_keep_alive=65,
            )
            return 0

        if args.command == "serve-web":
            app = create_web_app(settings, store)
            uvicorn.run(
                app,
                host=args.host or settings.web_host,
                port=args.port or settings.web_port,
                log_level="info",
                timeout_keep_alive=65,
            )
            return 0

        if args.command == "serve":
            asyncio.run(
                _run_both_servers(
                    settings,
                    store,
                    mcp_host=args.mcp_host or settings.mcp_host,
                    mcp_port=args.mcp_port or settings.mcp_port,
                    web_host=args.web_host or settings.web_host,
                    web_port=args.web_port or settings.web_port,
                )
            )
            return 0
    except LedgerError as exc:
        print(json.dumps(exc.envelope()), file=sys.stderr)
        return 2
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
