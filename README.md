# iou-ledger

Shared multi-currency IOU and invoice ledger with a server-rendered web UI, FastMCP 4 server, append-only SQLite WAL audit log, and read-only `iou-export/1` accounting snapshots.

## Features

- **Exact integer minor units**: all amounts are stored and reconciled in integer minor units per ISO-4217 currency (`EUR`, `USD`, `GBP`, `CHF`, `HKD`, `JPY`, etc.) with zero floating-point money math.
- **Append-only audit log**: every create, soft-delete, and undo appends an immutable event row in SQLite WAL mode.
- **Zero-free-text accounting export (`iou-export/1`)**: every mutation atomically writes reconciled JSON snapshots containing only amounts, currencies, dates, kinds, and deletion flags — never descriptions, notes, or filenames.
- **Two isolated HTTP surfaces**:
  - **MCP server** (default port `8000`): stateless streamable HTTP with `host_origin_protection=True`, constant-time bearer authentication, and group membership enforcement before tool logic runs. Supports gateway (`X-Fleet-Person`) and standalone (`/users/<user>/mcp`) modes.
  - **Web UI** (default port `8080`): separate Starlette ASGI app using `signin-window[oidc]` `BrowserAuth`, CSRF-protected forms, inline entry flagging/resolution, promoted settlements, and FX balance conversion. Pages use the shared `signin-window` page shell; when the optional `SIGNIN_WINDOW_SUITE` directory is set, signed-in visitors get a top-bar switcher listing the sibling applications their groups allow (navigation only).

## Quick start

```bash
uv sync
uv run iou-ledger group-create demo-group --name "Demo Shared Expenses" --export-owner alice
uv run iou-ledger member-add demo-group alice --role owner
uv run iou-ledger member-add demo-group bob
uv run iou-ledger health
```

### Running the servers

```bash
# Gateway mode (requires a 32+ char backend bearer token)
export IOU_LEDGER_BACKEND_TOKENS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run iou-ledger serve --mcp-port 8000 --web-port 8080
```

## MCP tools

| Tool | Class | Description |
|---|---|---|
| `iou_status` | R0 (read) | Server health, caller identity, group count, and configured soft cap. |
| `iou_list_groups` | R0 (read) | List groups the authenticated person belongs to with balance summaries. |
| `iou_get_balances` | R0 (read) | Native per-currency net balances for a group. |
| `iou_list_entries` | R0 (read) | Paginated entry list (`concise` or `detailed` format). |
| `iou_get_entry` | R0 (read) | Full details, shares, flags, and audit events for one entry. |
| `iou_add_entry` | R1 (write) | Add an `opening`, `expense`, or `settlement` entry with soft-cap review and read-back. |
| `iou_delete_entry` | R1 (write) | Soft-delete an entry (or FX pair atomically) with audit event and read-back. |
| `iou_undo_delete` | R1 (write) | Restore a soft-deleted entry (or FX pair atomically) with audit event and read-back. |
| `iou_flag_entry` | R1 (write) | Flag an active entry for review without altering balances. |
| `iou_resolve_flag` | R1 (write) | Resolve an open flag with an optional resolution note. |
| `iou_convert_balance` | R1 (write) | Convert a currency balance via an atomic 2-leg settlement pair with soft-cap review. |
| `iou_create_group` | R1 (admin write) | Admin-only: create a shared group with 2+ members, optional delegates, and display names. |

## Development

```bash
make bootstrap
make check
```

See [docs/DESIGN.md](docs/DESIGN.md) for architecture, prior-art evaluation, and recorded design deviations, and [docs/PERMISSIONS.md](docs/PERMISSIONS.md) for the tenancy and authority model.
