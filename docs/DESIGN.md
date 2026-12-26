# iou-ledger Design

## Prior art

Evaluated 2026-11-27 before building `iou-ledger`:

| Project | License | Multi-currency & exact minor units | Audit log & soft-delete | MCP & OIDC / gateway tenancy | Read-only zero-free-text accounting export | Decision |
|---|---|---|---|---|---|---|
| **SplitPro** (`oss-apps/split-pro`) | MIT | Multi-currency supported, Prisma/Postgres stack | Hard edits/deletes; no append-only ledger | No MCP server; NextAuth web app | None | Do not adopt: heavy JS/Postgres stack, no MCP boundary, no zero-free-text export contract. |
| **ihatemoney** (`spiral-project/ihatemoney`) | BSD-3 | Single currency per project | Basic history; no strict event log | No MCP server; project-password auth (no per-person OIDC/gateway identity) | CSV/JSON includes free-text descriptions | Do not adopt: single-currency projects and shared-password auth do not fit multi-user OIDC/MCP tenancy. |
| **Spliit** (`spliit-app/spliit`) | MIT | Single currency per group | Activity log; no soft-delete undo API | No MCP server; link-based group access (capability URLs) | None | Do not adopt: capability-URL access fails closed multi-user auth requirements. |
| **Cospend** (`julien-nc/cospend-nc`) | AGPL-3.0 | Multi-currency with conversion | Nextcloud app storage | Tied to Nextcloud; no MCP server | None | Do not adopt: AGPL-3.0 and Nextcloud runtime coupling. |
| **Splitwise** (commercial) | Proprietary | Multi-currency | Proprietary cloud | Unofficial scrapers/wrappers only; rate-limited & paywalled | None | Do not adopt: proprietary SaaS, paywall limits, no self-hosted exact export. |

**Outcome**: Build `iou-ledger` as a small, self-contained, MIT-licensed Python 3.12+ service with exact integer minor units, SQLite WAL append-only audit log, FastMCP 4 server, separate OIDC web UI, and atomic `iou-export/1` snapshots.

### Stdio transport

The MCP Registry lists general-purpose proxies. PyPI's `mcp-proxy` and npm's
`mcp-remote` also bridge local clients to HTTP servers. The existing
[FastMCP dependency](https://github.com/PrefectHQ/fastmcp) provides the same
transport via `create_proxy` and `StreamableHttpTransport`, with a client
factory where we can enforce the loopback and redirect policy.

`serve-mcp --stdio` forwards the running standalone server's instructions,
tool schemas and annotations. Only the HTTP server opens the ledger and
authenticates each request. This keeps authorization, duplicate detection
and token rotation in one place.

## Recorded deviations from `mcp-server-design.md`

1. **§4 Multi-user tenancy (group-scoped tenancy with `X-Fleet-Person` membership enforcement before tool code)**
   - `mcp-server-design.md` §4 defaults to personal `/state/<person>/` isolation or single-owner household connection sharing.
   - `iou-ledger` is a collaborative multi-party ledger where two or more people share a group's balance history and jointly record expenses and settlements.
   - **Mitigation**: All state is partitioned by `group_id` with an explicit `group_members` roster. The authenticated `person_id` is resolved strictly from the gateway-asserted `X-Fleet-Person` header (requiring a valid backend bearer) or standalone `/users/<user>/mcp` per-user token, and `store.require_member(group_id, person_id)` runs before any tool logic executes. Cross-group access is impossible by construction.
2. **§7 Side effects (R1 classification for ledger writes with soft-delete/undo and decoupled opt-in notifications)**
   - `mcp-server-design.md` §7 places irreversible financial actions or actions notifying third parties in R2 (prepare/commit tokens).
   - `iou-ledger` records internal shared IOU entries only: it never moves money and never touches payment rails. When optional external brief publishing is enabled (`IOU_LEDGER_BRIEFS_URL` + `IOU_LEDGER_BRIEFS_TOKEN`), a decoupled background poller reads `entry_events` out-of-band and publishes coalesced updates only for opted-in subscribers — MCP write tools remain synchronous-mail-free, offline-safe, and **R1**.
   - **Mitigation**: All write tools are classified as **R1** reversible writes: every write appends an immutable audit event, deletions are soft-deletes reversible via `iou_undo_delete`, entries above `IOU_LEDGER_SOFT_CAP_MINOR` return `requires_review` until retried with `confirmed=true`, entries above `IOU_LEDGER_HARD_CAP_MINOR` fail with `over_cap`, and every write reads back the persisted row before returning.

## Architecture

- **Storage (`store.py`)**: SQLite in WAL mode with `foreign_keys=ON`. Tables: `groups`, `group_members`, `group_delegates`, `people`, `standalone_tokens`, `entries`, `entry_shares`, `entry_events`, `notification_watermarks`, `pending_notifications`, and the retired, unread `attachments`, which backups and older releases still expect. SQLite triggers reject `UPDATE` and `DELETE` on `entry_events`.
- **Exact money math (`models.py`)**: Every entry stores `currency` (3-letter ISO-4217), `minor_units` (e.g., 2 for `EUR`/`USD`/`GBP`/`CHF`/`HKD`, 0 for `JPY`), and positive integer `amount_minor`. Each entry's `entry_shares` sum exactly to `amount_minor`. For any person `p` and entry `e`:
  `delta(p, e) = (e.amount_minor if e.paid_by == p else 0) - sum(s.share_minor for s in e.shares if s.person_id == p)`.
- **Corrections**: `edit` changes an entry in place and stores complete before and after values in its event. `reverse` adds a linked settlement dated when the debt ended, so earlier balances stay as they were; a partial unique index allows one active reversal per entry. Deleting is for entries that never should have existed. Changing the money of, or deleting, an entry someone else recorded requires a reason. The money of conversions, reversals and reversed entries cannot change; their description and document link can, and so can the notes except on a conversion, where they hold the rate.
- **Approvals**: a large correction or reversal is approved for the entry revision its preview showed (`confirmed_revision`); any later change asks again. Web forms carry the same revision.
- **Loans**: `loan` is stored as an `opening` transfer with a marker, so older releases and `iou-export/1` consumers see a kind they know.
- **Documents**: an entry can link to its invoice or contract by https URL. Files stay in the system that owns them.
- **Retry safety**: A write whose date, kind, currency, amount, payer and shares match an active entry is refused as `possible_duplicate` inside the write transaction, unless `allow_duplicate` is set. An export failure never fails a committed write; a background check compares every snapshot with the ledger every five minutes and rewrites any that differ.
- **Conversions**: When both amounts are known, the recorded rate is derived from them. A supplied rate that disagrees by more than 0.5% is refused. Confirming a large conversion requires both people to be named, so an approval cannot apply in the opposite direction if the balance changed meanwhile.
- **Export (`export.py`)**: Every mutation atomically writes `<export_dir>/<group_id>/<person_id>.json` (and `<export_dir>/<group_id>/latest.json` when `export_owner_person_id` is configured) conforming strictly to `iou-export/1`. The Pydantic export schema sets `extra="forbid"` and contains zero free-text fields (`description`, `notes`, and document links are excluded by schema and verified by tests).
- **MCP server (`mcp_server.py`, `results.py`)**: FastMCP 4 stateless streamable HTTP with `host_origin_protection=True`, closed error envelopes (`mask_error_details=True`), lean input schemas (no root `oneOf`/`anyOf`/`allOf`), 5 read tools and 9 write tools.
- **Web UI (`web.py`, `templates.py`)**: Separate Starlette ASGI app on its own port using `signin-window[oidc]` `BrowserAuth`, and CSRF tokens on all POST forms. `web.py` authorizes and parses, `group_pages.py` and `templates.py` render, `web_assets.py` holds the CSS and script.

## Recovering notification delivery

The optional publisher keeps at most one request per subscriber and group in the ledger database. This additive table starts empty. Its contents are private, like the ledger itself. Exports exclude pending messages. The stored request contains the recipient and rendered digest. It excludes transport credentials.

A poll reads one consistent event window. If the complete JSON would exceed 5 MiB, both formats identify the number of updates shown, keep the full count and balances, and direct the reader to the group. The producer reserves those exact bytes before sending. A lost acknowledgement retries the same request and item key, even if later events arrive. Deduplication depends on the receiver retaining the original run. A confirmed run advances the watermark and clears the reservation in the same transaction. A suppressed run counts separately. Confirmation does not guarantee mail delivery.

Check the aggregate pending count, blocked count, pending bytes and age of the oldest pending request in the notifier logs. A transient failure retries on the next eligible poll. A permanent rejection or malformed acknowledgement holds the range. If access, recipient or destination changes, the producer discards the private body and retains a blocked range. Never forward an old request to another recipient or use a new key to bypass a block.

The notifier runs inside `iou-ledger serve`. Install 2.2.1 before upgrading. Stop the running server before starting a different version. Never run two versions against one database. To disable notifications entirely, unset `IOU_LEDGER_BRIEFS_URL` or `IOU_LEDGER_BRIEFS_TOKEN` before starting the server.

Roll back only to 2.2.1. It checks for outstanding deliveries at the start of every poll and pauses all notifications while any row remains. Ledger reads, writes and exports stay available. Check `SELECT COUNT(*) FROM pending_notifications` using a read-only connection. Leave the table in place. Never downgrade further to 2.2.0 because it ignores pending and blocked deliveries.

Resume on 2.3.0 to drain retryable rows. For a blocked range, reconcile the original item key and recipient with the receiver's stored run and current access before any repair. If acceptance is uncertain, keep the range blocked. Never delete the reservation or advance the watermark to force progress.
