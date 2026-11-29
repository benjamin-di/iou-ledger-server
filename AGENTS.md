# iou-ledger — agent guide

Repository-level guide for `iou-ledger`.

## Rules

- Keep the repository export-clean: never commit personal names, real account identifiers, private hostnames, or real monetary amounts. Use synthetic fixtures only (`alice`, `bob`, `demo-group`).
- Never use floating-point arithmetic for monetary amounts. All storage, API, and export math uses exact integer minor units (`int`) or `Decimal` at input boundaries.
- Keep `iou-export/1` strictly free of user-entered text (no descriptions, notes, or attachment filenames).
- Keep the MCP server (`mcp_server.py`) and Web UI (`web.py`) as separate ASGI applications on separate ports.
- Enforce group membership from the authenticated `person_id` before any tool or route logic executes.
- Update the golden tool-surface snapshot (`tests/golden_tools.json`) deliberately when changing tool definitions, and verify the surface size budget passes.

## Validation

Run `make check` before committing:
- `uv lock --check`
- `uv run --locked ruff check src tests`
- `uv run --locked ruff format --check src tests`
- `uv run --locked mypy src`
- `uv run --locked pytest -m 'not live' -q`
- `git diff --check`
