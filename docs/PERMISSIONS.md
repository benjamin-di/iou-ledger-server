# Permissions and Tenancy Model

`iou-ledger` is multi-user by default with **group-scoped tenancy**. Every group contains an explicit roster of `person_id` members. No tool or web route trusts a caller-supplied identity argument.

## Authentication Surfaces

| Surface | Port | Mechanism | Anonymous routes |
|---|---|---|---|
| MCP Server (`gateway` mode) | `8000` | Constant-time backend bearer (`IOU_LEDGER_BACKEND_TOKENS`, >= 32 chars) + gateway-asserted `X-Fleet-Person` header | `GET /health` only |
| MCP Server (`standalone` mode) | `8000` | Per-user path `/users/<person_id>/mcp` + SHA-256 hashed per-user bearer token (>= 32 chars) | `GET /health` only |
| Web UI | `8080` | Standard OIDC PKCE via `signin-window[oidc]` `BrowserAuth` (`__Host-iou-ledger` cookie, `person_id` claim) | `GET /health`, OIDC login/callback |

These surfaces never substitute for each other:
- An MCP bearer token is never accepted by the Web UI.
- A Web UI session cookie is never accepted by the MCP server.
- `X-Fleet-Person` without a valid backend bearer token is always rejected with HTTP 401.

### Local stdio clients

Start the standalone HTTP server first on a trusted local port. Launch
`iou-ledger serve-mcp --stdio` with `IOU_LEDGER_STDIO_PERSON` set to the
person ID and `IOU_LEDGER_STDIO_TOKEN` supplied through the client's secret
environment. Use the raw per-person token (at least 32 printable ASCII
characters without spaces). Keep it out of command arguments and URLs.
The client needs no `IOU_LEDGER_AUTH_MODE`, gateway credentials or database access.

The bridge connects only to `http://127.0.0.1:<port>/users/<person_id>/mcp`.
`--port` overrides `IOU_LEDGER_MCP_PORT`, which defaults to `8000`. The
bridge rejects `--host` and redirects, ignores environment proxies and
`IOU_LEDGER_MCP_HOST`, and sends no gateway identity or admin headers.
Only launch it for a server you control. Any client with access to its
stdio pipes can act as that person.

The server checks the token on every request and applies its own membership
and admin rules. Rotating the token with `token-set` invalidates the old
credential even for a running bridge. Update the client's secret and restart
the bridge to use the new token.

## Group Authorization

1. Every MCP tool resolves `person_id` from the authenticated request context (failing closed if absent).
2. Every group-scoped MCP tool and web route calls `store.require_member(group_id, person_id)` before reading or mutating any group data.
3. Non-members receive `forbidden` (MCP) or HTTP 403 (Web UI); unknown groups receive `not_found` / HTTP 404.
4. `iou_list_groups` and `GET /` return only groups where the authenticated `person_id` is a member.
5. Group creation and membership management are available via operator CLI (`group-create`, `member-add`, `delegate-add`), admin-gated Web UI routes (`GET/POST /groups/new`, `POST /groups/{id}/members`, `POST /groups/{id}/delegates` gated by `IOU_LEDGER_OIDC_ADMIN_GROUP`, fail-closed when unset), and the admin-gated MCP tool `iou_create_group` (in `gateway` mode, requires explicit `IOU_LEDGER_TRUST_ADMIN_HEADER=true` plus gateway-asserted singleton `X-Fleet-Admin: true`; in `standalone` mode, requires membership in `IOU_LEDGER_ADMIN_PERSONS`).

## Side-Effect Policy

- **R0 (read)**: `iou_status`, `iou_list_groups`, `iou_get_balances`, `iou_list_entries`, `iou_get_entry`.
- **R1 (reversible write / admin write)**: `iou_add_entry`, `iou_edit_entry`, `iou_reverse_entry`, `iou_delete_entry`, `iou_undo_delete`, `iou_flag_entry`, `iou_resolve_flag`, `iou_convert_balance`, `iou_create_group` (admin-only).
  - Entries are never hard-deleted; `iou_delete_entry` sets `deleted=true` and `iou_undo_delete` restores `deleted=false` (applying atomically to paired FX conversion legs).
  - Every write appends an immutable row to `entry_events`.
  - Any member may correct, reverse or delete any entry of the group. Changing the money of, or deleting, an entry someone else recorded requires a reason, which the history shows.
  - Entries and FX conversions exceeding `IOU_LEDGER_SOFT_CAP_MINOR` return `requires_review` until repeated with `confirmed=true`. Corrections and reversals are confirmed with the revision the preview showed.
  - Entries and FX conversions exceeding `IOU_LEDGER_HARD_CAP_MINOR` are refused with `over_cap`.
  - Flagging and resolving flags never alter balances or `iou-export/1`.
  - No tool sends emails, push notifications, or external payments itself. The optional background notifier emails subscribed members about changes to their balance.

## Attachments (Retired)

- Uploads and downloads no longer exist. Entries link to documents by https URL, and access to those stays with the system that hosts them.
- The `attachments` table is kept unread so that backups and older releases continue to work.
