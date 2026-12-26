# Changelog

## [2.3.0] - 2026-12-26

### Fixed

- Large ledgers load balances without reading every entry into memory. Exports fetch entry details in batches to stay within SQLite query limits.
- Update digests match currency conversions in one pass and summarize oversized backlogs so they can be delivered. After an interrupted delivery, the notifier retries the original request even if more entries arrive.

### Upgrade

- Action required: Install 2.2.1 first as the rollback target. Stop the previous `iou-ledger serve` process before starting the new version. The notifier runs inside that process. The ledger adds a private SQLite table for pending notifications on first use. Protect the database and its backups.
- Rollback: Compatible with 2.2.1 only. Stop the 2.3.0 server before starting 2.2.1. Ledger reads and writes remain available while 2.2.1 pauses delivery if any pending rows remain. Return to 2.3.0 to drain retries and reconcile blocked deliveries following the [notification recovery guide](https://github.com/benjamin-di/iou-ledger-server/blob/main/docs/DESIGN.md#recovering-notification-delivery). Never switch to 2.2.0.

## [2.2.1] - 2026-12-26

### Fixed

- When switching back from a newer server with outstanding deliveries, the notifier pauses before sending updates or advancing delivery positions. Ledger reads and writes remain available.

### Upgrade

- Action required: none.
- Rollback: Compatible with 2.2.0 on the original database schema. If a newer version has created pending deliveries, stay on 2.2.1 or return to the newer version. Never run 2.2.0 against a ledger with pending deliveries.

## [2.2.0] - 2026-12-26

### Added

- Try a weekend trip in the [interactive demo](https://benjamin-di.github.io/iou-ledger-server/). Record a repayment, catch a duplicate and undo a deletion using sample data.
- Connect a local assistant using the Codex CLI and MCPorter examples in the [setup guide](https://github.com/benjamin-di/iou-ledger-server/blob/main/docs/SETUP.md#connect-an-mcp-client).
- Publish a manual-install listing to the official MCP Registry with each release.

### Fixed

- `serve-mcp --stdio` now authenticates through a running standalone MCP server on loopback. Supply the member ID and per-person token via `IOU_LEDGER_STDIO_PERSON` and `IOU_LEDGER_STDIO_TOKEN`. The bridge does not open the database.

### Upgrade

- Action required: none.
- Rollback: Compatible with 2.1.2. Keep the same database and server configuration. Use standalone HTTP directly for clients that need authenticated operations on 2.1.2.

## [2.1.2] - 2026-12-26

### Fixed

- Group pages and CSV statements now calculate running balances from the entries already loaded for the request. This avoids a second full read and keeps each CSV balance consistent with its statement rows.

### Upgrade

- Action required: None.
- Rollback: Compatible with 2.1.1. The stored ledger and export formats are unchanged.

## [2.1.1] - 2026-12-26

### Fixed

- Replace the health-check-only quick start with a reproducible expense split, duplicate check and repayment using `uv run --locked python examples/demo.py`.
- Document standalone MCP tokens, web sign-in and accounting exports. Pass the documented OIDC settings through the Docker Compose example.

### Upgrade

- Action required: None.
- Rollback: Compatible with 2.1.0. No changes to the server or stored data.

## [2.1.0] - 2026-12-23

### Added

- Write atomic, zero-free-text per-person snapshots (`iou-person/1`) to `IOU_LEDGER_PEOPLE_EXPORT_DIR` (defaulting to `<data_dir>/people`) for direct, non-delegated group members so downstream personal accounting consumers can read each member's balances and entries without household or cross-person exposure.
- Keep `people/` exports synchronized across writes, delegation changes (fail-closed before commit), stale snapshot pruning, CLI `export`, and periodic background refresh, with cross-process locking and directory-descriptor pinning.

### Upgrade

- Action required: None. `IOU_LEDGER_PEOPLE_EXPORT_DIR` defaults to `<data_dir>/people` and existing `iou-export/1` snapshots are unchanged.
- Rollback: Compatible with 2.0.2. Rolling back stops refreshing `people/` snapshots without affecting the SQLite ledger or `exports/`.

## [2.0.2] - 2026-12-22

### Fixed

- Use invented amounts throughout the conversion tests.

### Upgrade

- Action required: None.
- Rollback: Compatible with 2.0.1. The application itself is unchanged.

## [2.0.1] - 2026-12-22

### Fixed

- List every web path in the README, so a front server that admits only listed paths can be updated before an upgrade. Version 2.0.0 added paths without saying so; admit them if that version shows missing pages.

### Upgrade

- Action required: None.
- Rollback: Compatible with 2.0.0. The application itself is unchanged.

## [2.0.0] - 2026-12-22

### Changed

- **Breaking:** Require a reason to delete an entry someone else recorded, or to change its money.
- Start the group page with the balance and the entries. Adding, settling and converting open their own forms, which keep what was typed after an error.
- Ask who owes whom on the conversion form instead of inferring it.

### Added

- Correct an entry in place on the web or with `iou_edit_entry`. The history keeps the old and new values.
- Cancel a debt that was real but has ended, on the web or with `iou_reverse_entry`. Balances before that date stay as they were.
- Open any entry to see who changed what, when and why.
- Search and filter entries, page through all of them, see the balance after each one, and download a CSV statement.
- Record loans as their own type, and link entries to an invoice, receipt or contract.
- Show every member's balance in groups of three or more, and display names in tool results.
- Email subscribers about corrections and cancellations, with the reason.

### Removed

- **Breaking:** Unused attachment code and the empty `attachments` and `attachment_count` fields in tool results. The database table stays.

### Fixed

- Show entries older than the latest 100.
- Show the reason given for a deletion.
- Refuse extreme rates, amounts and page numbers with a message instead of an error page.
- Keep what was typed when creating a group fails.
- Count an entry that was created, deleted and restored between two emails only once.

### Upgrade

- Action required: Agents that delete another person's entry, or change its money, must pass `reason`. Readers of `attachments` and `attachment_count` must stop expecting them; both were always empty. New database columns are added on first start.
- Rollback: Compatible with 1.7.0. That version shows loans as opening balances, and it does not list corrections in the history.

## [1.7.0] - 2026-12-22

### Added

- Refuse a repeated write of the same money as `possible_duplicate` and return the existing entry. Agents repeat with `allow_duplicate=true`, and the web page asks, when it really happened twice.
- Accept `paid_by_from` in `iou_convert_balance`, so groups with three or more members can convert balances. Previews name the debtor and creditor.
- Accept the actual target amount without a rate in `iou_convert_balance`.
- Include the specific cause as `detail` in tool errors.

### Fixed

- Keep a recorded entry successful when its accounting export cannot be written. A background check rewrites any snapshot that differs from the ledger.
- Record the exchange rate that the two amounts imply, and refuse a supplied rate that contradicts them.
- Refuse unknown currency codes, and settlements or opening balances that name the payer as recipient.
- Ask agents to name both people when confirming a large conversion, so an approval cannot apply in the opposite direction.
- Rewrite accounting snapshots the accounting side would reject, and refuse a member named `latest`, whose file would replace the owner snapshot.

### Upgrade

- Action required: None.
- Rollback: Compatible with 1.6.10. That version can record a retried write twice.

## [1.6.10] - 2026-12-22

### Fixed

- Keep a verified sign-in usable when the display name cannot be saved. The next sign-in retries the update.

### Upgrade

- Action required: None.
- Rollback: Compatible with 1.6.9. That version can refuse sign-in if saving a display name fails.

## [1.6.9] - 2026-12-22

### Fixed

- Refresh stored display names at sign-in so opening an older session cannot overwrite a corrected name.
- Use a synthetic member identifier in web tests and check distribution files for unexpected UUIDs.

### Upgrade

- Action required: None.
- Rollback: Compatible with 1.6.8. Restoring that version also restores display name updates on page views.

## [1.6.8] - 2026-12-17

### Fixed

- Filter `SplitNotifier` updates to entries that change the subscriber's (or their delegated party's) balance, skipping zero-delta entries in multi-party groups.

### Upgrade

- Action required: None.
- Rollback: compatible with 1.6.7. Restore the preceding application and its locked dependencies together.

## [1.6.7] - 2026-12-12

### Fixed

- Open the application directly through ordinary single sign-on and keep it signed out after local logout until the user starts sign-in again.

### Upgrade

- Action required: None.
- Rollback: compatible with 1.6.6. Restore the preceding application and its locked dependencies together.

## [1.6.6] - 2026-12-06

### Fixed

- Fixed time-dependent Saturday timestamps in `SplitNotifier` debounce tests so they remain deterministic regardless of wall-clock date.

### Upgrade

- Action required: none.
- Rollback: compatible with `v1.6.5`.

## [1.6.5] - 2026-11-30

### Fixed

- Add an unconditional month-rollover-only background export check (`LedgerStore.refresh_stale_month_exports`) that re-exports a group only when its snapshot is missing or its `exported_at` is from a prior UTC month, ensuring quiet groups automatically roll over at month end without daily volatile export churn.

### Upgrade

- Action required: none.
- Rollback: compatible with `1.6.4`; no schema or configuration changes.

## [1.6.4] - 2026-11-30

### Fixed

- Add `.bull-lbl`, `.bear-lbl`, and `.muted` classes to Split email balance and delegate callouts so they meet WCAG AA contrast in dark mode.

### Upgrade

- Action required: none
- Rollback: compatible with `1.6.3`

## [1.6.3] - 2026-11-30

### Fixed

- Stamp `VCS_REF` into `src/iou_ledger/build_identity.json` during Docker builds and read it in `SplitNotifier` instead of hardcoding `source_revision: "unknown"`.
- Remove the duplicate inline `Open in Split` link from `body_html` since it is already rendered in `footer.extra_links`.

### Upgrade

- Action required: None.
- Rollback: Compatible with `1.6.2`; no schema or configuration changes.

## [1.6.2] - 2026-11-29

### Fixed

- Upgrade `signin-window[oidc]` to `>=0.17.1,<0.18` for 12-hour browser sessions, atomic per-state pending OIDC login tracking, and OIDC Back-Channel Logout (`/connections/backchannel-logout`).

### Upgrade

- Action required: None.
- Rollback: compatible with 1.6.1.

## [1.6.1] - 2026-11-29

### Fixed

- Dark-mode contrast in Split Updates email fragments: entry titles, amounts, receipt badges, section headings, and the Open in Split link now inherit the canonical Briefs dark-mode palette instead of hardcoded light-mode colors.

### Upgrade

- Action required: None.
- Rollback: Compatible with `1.6.0`; no database schema changes.

## [1.6.0] - 2026-11-29

### Changed

- Generalized the historical `0.1.0` changelog entry to remove a private repository reference.

### Added

- Public release mirror configuration (`publish/config.toml`, `publish/check.py`, `.gitattributes`), standalone Docker Compose example (`examples/compose.yml`), `SECURITY.md`, `CONTRIBUTING.md`, and OCI image labels in `Dockerfile` for the public release mirror.

### Upgrade

- Action required: None.
- Rollback: Compatible with `1.5.1`; no runtime, schema, or `iou-export/1` changes.

## [1.5.1] - 2026-11-29

### Changed

- Split Updates emails now publish `body_html` inner fragments and structured `header` metadata (`kicker`, `summary_line`, `preheader`) to `signal-briefs`'s Fragment-in-Shell contract.

### Upgrade

- Action required: None.
- Rollback: Compatible with `1.5.0`; no database schema changes.

## [1.5.0] - 2026-11-29

### Added

- Send structured `producer` and `footer` metadata (`Open in Split` link, group update scope) and `<!-- BRIEFS_FOOTER -->` slot when publishing Split Updates to Signal Briefs.

### Upgrade

- Action required: None.
- Rollback: Compatible with `1.4.1`; no schema changes.

## [1.4.1] - 2026-11-28

### Changed

- Pass `?at=<utc-iso>` when polling Signal Briefs `/internal/external/{slug}/subscribers` and honor server-evaluated `eligible` gating directly (falling back to local pause/weekday checks only when `eligible` is absent).

### Upgrade

- Action required: None.
- Rollback: Compatible with `v1.4.0`; no SQLite schema or `iou-export/1` change.

## [1.4.0] - 2026-11-28

### Added

- Push a pure synthetic `split-updates` sample preview rendered via `_render_email` to Signal Briefs (`PUT /internal/external/{slug}/sample`) on `SplitNotifier` startup (best-effort, non-fatal).

### Upgrade

- Action required: None.
- Rollback: Compatible with `v1.3.1`; no SQLite schema or `iou-export/1` change.

## [1.3.1] - 2026-11-28

### Fixed

- Hide zero-balance (settled) currencies from the Web UI groups overview cards and group detail balance hero, showing the `Settled` badge on `/` and `All settled.` on `/groups/{id}` when all historical currencies are settled while keeping historical currencies in form dropdowns.

### Upgrade

- Action required: None.
- Rollback: Compatible with `v1.3.0`; Web UI template change only, no SQLite schema or `iou-export/1` change.

## [1.3.0] - 2026-11-28

### Added

- Admin-gated Web UI group creation (`GET/POST /groups/new`) with known-people display-name picker, optional generic `IOU_LEDGER_SHARED_PARTY` toggle, collapsed Advanced drawer, and admin Group settings (`POST /groups/{id}/members` and `/delegates`) gated by `IOU_LEDGER_OIDC_ADMIN_GROUP` (fail-closed when unset).
- Admin-gated `iou_create_group` MCP tool (12 tools, 9,359 / 10,000 B surface budget) gated by explicit fail-closed `IOU_LEDGER_TRUST_ADMIN_HEADER=true` plus singleton `X-Fleet-Admin: true` in gateway mode, or `IOU_LEDGER_ADMIN_PERSONS` in standalone mode.
- Reserve `group_id == "new"` and add atomic `create_group_with_members` with scoped `display_names` validation.

### Upgrade

- Action required: None when admin env vars are unset (Web UI and MCP admin group creation fail closed by default). To enable in gateway mode, first ensure the gateway strips/overwrites `X-Fleet-Admin`, then set `IOU_LEDGER_OIDC_ADMIN_GROUP` and `IOU_LEDGER_TRUST_ADMIN_HEADER=true` (plus optional `IOU_LEDGER_SHARED_PARTY`).
- Rollback: Compatible with `v1.2.0`; no SQLite schema migration or `iou-export/1` change.

## [1.2.0] - 2026-11-28

### Added

- Optional, env-gated coalescing external brief publisher (`IOU_LEDGER_BRIEFS_URL` + `IOU_LEDGER_BRIEFS_TOKEN`) that reads `entry_events` out-of-band and publishes per-person shared group updates (`split-updates`) with first-time watermark seeding, self-write suppression, 15-minute quiet debounce (immediate flush for flags, deletions/undos, settlements, and FX conversions), canonical 2-leg FX grouping, delegate party-balance resolution, pause/weekday filtering, and idempotent retries.
- Additive `notification_watermarks` SQLite table; `iou-export/1` snapshots and MCP write tool semantics remain unchanged.

### Upgrade

- Action required: None when notification env vars are unset. To enable, set `IOU_LEDGER_BRIEFS_URL` and a 32+ character `IOU_LEDGER_BRIEFS_TOKEN`.
- Rollback: Compatible with `v1.1.0`; `notification_watermarks` is an additive table and `iou-export/1` is unchanged.

## [1.1.0] - 2026-11-28

### Added

- Add `group_delegates` table and `require_access(group_id, actor)` so multiple Pocket ID users can operate a 2-party household counterparty ledger on behalf of one party while keeping per-human audit attribution (`created_by`, `entry_events`, `attachments`) and unchanged `iou-export/1` snapshots.
- Add `delegate-add` and `delegate-remove` CLI commands with conflict guards preventing dual direct-member/delegate ambiguity.
- Resolve Web UI and MCP balances, entry deltas, default `paid_by`, settlement/FX conversion perspective, and flag/resolve views from the delegated party (`acting_as`), without changing MCP tool input schemas.

### Upgrade

- Action required: None. Existing groups continue unchanged; use `iou-ledger delegate-add <group> <actor> --as <party>` to grant delegated operator access.
- Rollback: Compatible with `v1.0.0`; `group_delegates` is an additive table and `iou-export/1` is unchanged.

## [1.0.0] - 2026-11-28

### Added

- Inline entry Challenge / Flag and Resolve workflow (`POST /groups/{id}/entries/{entry_id}/flag`, `/resolve`, `iou_flag_entry`, `iou_resolve_flag`) with optional 1-line reason and resolution note, top flagged banner, and audit events in `entry_events` (excluded from `iou-export/1`).
- Promoted first-class **Settle** button in the balance hero panel pre-filling the actual debtor → creditor direction and outstanding balance.
- Atomic 2-leg `settlement` FX balance conversion (`POST /groups/{id}/convert`, `iou_convert_balance`) sharing `fx_pair_id`, rendered as a single unified `FX` row with atomic pair flag/delete/undo, exact `Decimal` math, and optional `fx-rates/1` auto-fill via `IOU_LEDGER_FX_RATES_FILE` (`data-fx-rates`, preserving static CSP hash).

### Removed

- **Breaking:** Retired unused invoice upload UI (`Invoice` button), web routes (`/upload`, `/attachments/{id}`), and `iou_upload_link` MCP tool (0 live attachments; SQLite `attachments` table kept inert).

### Upgrade

- Action required: Update Agentgateway tool allowlist/catalogue to drop `iou_upload_link` and add `iou_flag_entry`, `iou_resolve_flag`, `iou_convert_balance`. Optional: mount read-only `fx-rates/1` JSON and set `IOU_LEDGER_FX_RATES_FILE`.
- Rollback: Compatible with `v0.2.4`; SQLite schema additions are nullable columns and `iou-export/1` is unchanged.

## [0.2.4] - 2026-11-27

### Fixed

- Moved `Paid by` onto its own full-width row below `Date`, `Amount`, and `Currency` so full Pocket ID display names never truncate.
- Switched `Custom %` and `Exact` panel visibility to pure CSS `:has()` and embedded the live auto-balancing helper inline with its exact SHA-256 `script-src` CSP hash, removing the `/static/app.js` edge-route dependency.
- Redirected unauthenticated `GET` pages to `/connections/login` when `BrowserAuth` is active (with `home="/"`) so active Pocket ID SSO sessions silently renew expired 15-minute browser cookies without manual re-login.

### Upgrade

- Action required: None.
- Rollback: Compatible with `v0.2.3` (web UI and auth redirect only; no schema or export changes).

## [0.2.3] - 2026-11-27

### Fixed

- Raise uvicorn HTTP keep-alive timeout to 65 seconds across MCP and Web UI entrypoints so reverse proxies can reuse idle upstream connections across 60-second windows.

### Upgrade

- Action required: None.
- Rollback: Compatible with `v0.2.2`.

## [0.2.2] - 2026-11-27

### Fixed

- Synced `iou_ledger.__version__` with the package version (`0.2.2`) so the release image smoke check and health endpoints report the exact installed version.

### Upgrade

- Action required: None.
- Rollback: Compatible with `v0.2.0` (UI, static helper, and version metadata fix only; no schema or export changes).

## [0.2.1] - 2026-11-27

### Changed

- Replaced the narrow `Split` dropdown and dual `<details>` panel with full-width segmented split pills (`50 / 50`, `100% <member>`, `Custom %`, `Exact`) and a single contextual split panel.
- Added `/static/app.js` (keeping `signin-window`'s switcher script hash in CSP) to auto-balance percentage and exact split inputs as you type and show live per-member amounts and remaining totals.

### Fixed

- Fixed entry row flex alignment so descriptions, badges, dates, and right-hand amount/action controls stay cleanly aligned without wrapping mid-date or orphaning badges.

### Upgrade

- Action required: None.
- Rollback: Compatible with `v0.2.0` (UI and static helper only; no schema or export changes).

## [0.2.0] - 2026-11-27

### Changed

- Web UI rebuilt on the shared `signin-window` 0.15.0 page shell: balance summary, grouped entry list, one expense form with settlements and opening balances behind a disclosure, light and dark themes, and phone-width layouts.
- Signed-in pages show the optional application switcher from `SIGNIN_WINDOW_SUITE`, filtered by the visitor's groups. Signed-out pages never list applications.
- Pages now send the shared page policy headers (`Content-Security-Policy`, `Referrer-Policy: strict-origin`, `X-Frame-Options: DENY`).

### Added

- Sync and display Pocket ID human-readable names across the Web UI (footer, group cards, group intro, Paid by, Counterparty, split participants, entry rows, and invoice upload page) with a `people` table and `person-set-name` / `member-add --name` CLI commands while keeping `iou-export/1` strictly amounts-only.
- Add Splitwise-style expense split options in the Web UI: equal split, 100% owed by any member, custom percentages (`%`, exact Decimal largest-remainder rounding), and exact per-member amounts, preserving the Connect suite `PAGE_HEADERS` without custom JavaScript.

### Upgrade

- Action required: None. `SIGNIN_WINDOW_SUITE` is optional; without it pages render with no switcher.
- Rollback: Compatible. No stored state or export format changed; existing browser sessions remain valid.

## [0.1.0] - 2026-11-27

### Added

- Initial `iou-ledger` release: SQLite WAL append-only shared multi-currency IOU & invoice ledger, 9 R0/R1 FastMCP 4 tools (`X-Fleet-Person` + standalone mode), separate `signin-window[oidc]` `BrowserAuth` mobile web UI with magic-byte-checked PDF/image attachments, and atomic `iou-export/1` amounts-only export for external accounting consumers.

### Upgrade

- Action required: Initial deployment; mount `/data` and configure Pocket ID OIDC + backend bearer.
- Rollback: Compatible (initial release; no prior installed state).
