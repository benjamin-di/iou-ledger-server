# IOU Ledger

**Split bills, track loans and see who owes what in each currency.**

IOU Ledger is a self-hosted alternative to Splitwise with a web app
and a built-in [Model Context Protocol (MCP) server](docs/SETUP.md#connect-an-mcp-client).
You and your assistant use the same SQLite ledger. Record a repayment in
chat and see it in the web app, with a history of every correction.

**[Try the interactive demo →](https://benjamin-di.github.io/iou-ledger-server/)** · [Self-host with Docker](docs/SETUP.md#docker-compose) · [Connect an assistant](docs/SETUP.md#connect-an-mcp-client)

No install or sign-in for the demo. Record the last €20, try it twice, then
delete and restore the payment. The example uses sample data and moves no money.

[![CI](https://github.com/benjamin-di/iou-ledger-server/actions/workflows/ci.yml/badge.svg)](https://github.com/benjamin-di/iou-ledger-server/actions/workflows/ci.yml)
[![Release](https://github.com/benjamin-di/iou-ledger-server/actions/workflows/release.yml/badge.svg)](https://github.com/benjamin-di/iou-ledger-server/releases/latest)
[`MIT license`](LICENSE)

## One trip, two currencies

Bob paid US$100 for train tickets. Alice covered a €120 dinner. They split both
equally, then Bob paid Alice back €40. Here’s what Alice sees in the web app.
[See the phone view](docs/weekend-mobile.webp) or [run the same trip locally](#try-it-locally).

<img src="docs/weekend-trip.webp" width="610" alt="Alice’s statement shows Bob owes her EUR 20 and she owes Bob USD 50. Below are the repayment, dinner and train tickets with running balances.">

Keep each currency separate until you agree on a conversion. In larger groups,
everyone can see each member's net balance per currency.

## Try it locally

With Git and [uv](https://github.com/astral-sh/uv) on Linux or macOS, run the
same trip through the MCP tools. The demo uses a temporary database, opens no
ports and needs no AI account or sign-in provider.

```sh
git clone https://github.com/benjamin-di/iou-ledger-server.git
cd iou-ledger-server
uv run --locked python examples/demo.py
```

The [demo](examples/demo.py) deliberately submits dinner twice. Look for these
lines alongside the tool logs.

```text
Train tickets: applied
Dinner: applied
Dinner retry: possible_duplicate
Repayment: applied
Alice: EUR 20.00
Alice: -USD 50.00
```

A positive amount is owed to you. A negative amount is what you owe. Run it
again for a fresh ledger.

## What you can ask an assistant

With the tickets already recorded, a conversation in an [MCP client](docs/SETUP.md#connect-an-mcp-client)
might look like this.

> **Alice** — I paid €120 for dinner yesterday. Split it equally with Bob.<br>
> **Assistant** — Recorded. Bob owes you €60 for dinner.
>
> **Alice** — Did that save? Try it again.<br>
> **Assistant** — I found a matching entry. I left the balance unchanged.
>
> **Alice** — Bob paid me back €40 today. Where do we stand?<br>
> **Assistant** — Bob owes you €20 and you owe him US$50.

The server flags matching retries and asks for confirmation above a configurable
limit. It records payments you report and never moves money. You can also use
the web app on its own.

## When the numbers change

- **Fix a typo** and see the old and new values, who changed them and why.
- **Cancel a debt from a specific date** while preserving earlier balances.
- **Restore a deleted entry** or flag a charge for discussion. Flags leave balances unchanged.
- **Check the maths** with a searchable statement, running balances and CSV download.
  Amounts use integer minor units, so splitting and settling stay exact.

## Self-hosting

| I want to… | Start here |
| --- | --- |
| Run a persistent ledger | [Docker Compose](docs/SETUP.md#docker-compose) or [Python 3.12+ and uv](docs/SETUP.md#from-source) |
| Use a local MCP client | [Codex CLI over HTTP](docs/SETUP.md#codex-cli-over-http) or [MCPorter over HTTP or stdio](docs/SETUP.md#mcporter-over-http-or-stdio) |
| Share the web app | [HTTPS and OpenID Connect](docs/SETUP.md#web-sign-in) on a reverse proxy in front of port 8080 |

You control group membership. Members can correct each other's entries, and
changes stay in the history. Choose an assistant you trust with the ledger
data it receives. See [permissions](docs/PERMISSIONS.md) and [security](SECURITY.md).

## Use the balances in your own accounts

Mount the [JSON exports](docs/SETUP.md#accounting-exports) read-only in your
accounting tool. Choose one member's view of a group (`iou-export/1`) or a
personal snapshot across eligible groups (`iou-person/1`). The snapshots omit
entry descriptions, notes and document links. Treat them as private financial
records because they still contain identifiers, dates and amounts.

## Reference

<details>
<summary>Web paths behind a reverse proxy</summary>

If your proxy admits only listed paths, admit these, plus `/connections/login`, `/connections/callback`, `/connections/logout` and `/connections/backchannel-logout` for sign-in:

- `GET`: `/`, `/health`, `/static/app.js`, `/connections/`, `/groups/new`, `/groups/{group_id}`, `/groups/{group_id}/convert`, `/groups/{group_id}/statement.csv`, `/groups/{group_id}/entries/new`, `/groups/{group_id}/entries/{entry_id}`, `/groups/{group_id}/entries/{entry_id}/edit`
- `POST`: `/groups/new`, `/groups/{group_id}/members`, `/groups/{group_id}/delegates`, `/groups/{group_id}/entries`, `/groups/{group_id}/convert`, `/groups/{group_id}/entries/{entry_id}/edit`, `/groups/{group_id}/entries/{entry_id}/reverse`, `/groups/{group_id}/entries/{entry_id}/delete`, `/groups/{group_id}/entries/{entry_id}/undo`, `/groups/{group_id}/entries/{entry_id}/flag`, `/groups/{group_id}/entries/{entry_id}/resolve`

</details>

<details>
<summary>All 14 MCP tools</summary>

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

</details>

[Architecture](docs/DESIGN.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

To run the development checks locally, use `make bootstrap` followed by `make check`.
