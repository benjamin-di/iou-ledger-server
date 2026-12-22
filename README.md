# iou-ledger

Shared multi-currency IOU and invoice ledger with a server-rendered web UI, FastMCP 4 server, append-only SQLite WAL audit log, and read-only `iou-export/1` accounting snapshots.

## Features

- **Exact integer minor units**: all amounts are stored and reconciled in integer minor units per ISO-4217 currency (`EUR`, `USD`, `GBP`, `CHF`, `HKD`, `JPY`, etc.) with zero floating-point money math.
- **Append-only audit log**: every change appends an immutable event row in SQLite WAL mode. Corrections keep the old and new values, and each entry shows who changed what, when and why.
- **Three ways to put things right**: correct a mistake in place, cancel a debt that was real from the day it ended, or delete an entry that should never have existed.
- **Retry-safe writes**: the same money on the same date is refused as a possible duplicate until someone confirms it happened twice.
- **Zero-free-text accounting export (`iou-export/1`)**: every mutation atomically writes reconciled JSON snapshots containing only amounts, currencies, dates, kinds, and deletion flags — never descriptions, notes, or filenames.
- **Two isolated HTTP surfaces**:
  - **MCP server** (default port `8000`): stateless streamable HTTP with `host_origin_protection=True`, constant-time bearer authentication, and group membership enforcement before tool logic runs. Supports gateway (`X-Fleet-Person`) and standalone (`/users/<user>/mcp`) modes.
  - **Web UI** (default port `8080`): separate Starlette ASGI app using `signin-window[oidc]` `BrowserAuth`, CSRF-protected forms, a searchable statement with running balances, CSV download, questions on entries, settlements, loans, document links, and FX balance conversion. Pages use the shared `signin-window` page shell; when the optional `SIGNIN_WINDOW_SUITE` directory is set, signed-in visitors get a top-bar switcher listing the sibling applications their groups allow (navigation only).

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

### Web paths behind a reverse proxy

If your proxy admits only listed paths, admit these, plus `/connections/login`, `/connections/callback`, `/connections/logout` and `/connections/backchannel-logout` for sign-in:

- `GET`: `/`, `/health`, `/static/app.js`, `/connections/`, `/groups/new`, `/groups/{group_id}`, `/groups/{group_id}/convert`, `/groups/{group_id}/statement.csv`, `/groups/{group_id}/entries/new`, `/groups/{group_id}/entries/{entry_id}`, `/groups/{group_id}/entries/{entry_id}/edit`
- `POST`: `/groups/new`, `/groups/{group_id}/members`, `/groups/{group_id}/delegates`, `/groups/{group_id}/entries`, `/groups/{group_id}/convert`, `/groups/{group_id}/entries/{entry_id}/edit`, `/groups/{group_id}/entries/{entry_id}/reverse`, `/groups/{group_id}/entries/{entry_id}/delete`, `/groups/{group_id}/entries/{entry_id}/undo`, `/groups/{group_id}/entries/{entry_id}/flag`, `/groups/{group_id}/entries/{entry_id}/resolve`

## MCP tools

| Tool | Class | Description |
|---|---|---|
| `iou_status` | R0 (read) | Server health, caller identity, group count, and configured soft cap. |
| `iou_list_groups` | R0 (read) | List groups the authenticated person belongs to with balance summaries. |
| `iou_get_balances` | R0 (read) | Native per-currency net balances for a group. |
| `iou_list_entries` | R0 (read) | Paginated, searchable entry list (`concise` or `detailed` format). |
| `iou_get_entry` | R0 (read) | Full details, shares, document link, and change history for one entry. |
| `iou_add_entry` | R1 (write) | Add an `expense`, `settlement`, `loan`, or `opening` entry with duplicate check, soft-cap review and read-back. |
| `iou_edit_entry` | R1 (write) | Correct an entry in place; the history keeps the old values. |
| `iou_reverse_entry` | R1 (write) | Cancel a real debt from a given date with a linked settlement. |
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
