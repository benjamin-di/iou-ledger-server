"""iou-ledger: Shared multi-currency IOU and invoice ledger."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

try:
    __version__ = _pkg_version("iou-ledger")
except PackageNotFoundError:  # pragma: no cover - editable/uninstalled fallback
    __version__ = "0.2.2"
