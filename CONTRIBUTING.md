# Contributing

Thank you for your interest in `iou-ledger`.

This public repository is a release mirror exported from the upstream source
repository. Bug reports and feature requests are welcome via GitHub Issues.

Before submitting changes or proposals:

- Keep all examples, tests, and fixtures strictly synthetic (`alice`, `bob`, `demo-group`).
- Never use floating-point arithmetic for monetary amounts; use integer minor units (`int`) or `Decimal` at input boundaries.
- Preserve the zero-free-text `iou-export/1` contract.
- Run `make check` locally to verify linting, formatting, type checking, and unit tests.
