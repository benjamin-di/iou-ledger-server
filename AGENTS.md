# iou-ledger — agent guide

Repository-level guide for `iou-ledger`.

## Rules

- Keep the repository export-clean: never commit personal names, real account identifiers, private hostnames, or real monetary amounts. The publication check cannot recognise a real amount, so invent round figures and never copy one from a live ledger. Use synthetic fixtures only (`alice`, `bob`, `demo-group`).
- Never use floating-point arithmetic for monetary amounts. All storage, API, and export math uses exact integer minor units (`int`) or `Decimal` at input boundaries.
- Keep `iou-export/1` strictly free of user-entered text (no descriptions, notes, or document links).
- Keep the MCP server (`mcp_server.py`) and Web UI (`web.py`) as separate ASGI applications on separate ports.
- Enforce group membership from the authenticated `person_id` before any tool or route logic executes.
- When adding, renaming or removing a web route, update `ROUTES` in `tests/test_web.py` and the README list, and deploy the front-server allowlists before the release that uses it.
- Update the golden tool-surface snapshot (`tests/golden_tools.json`) deliberately when changing tool definitions, and verify the surface size budget passes.

## Validation

Run `make check` before committing:
- `uv lock --check`
- `uv run --locked ruff check src tests scripts`
- `uv run --locked ruff format --check src tests scripts`
- `uv run --locked mypy src`
- `uv run --locked pytest -m 'not live' -q`
- `git diff --check`
