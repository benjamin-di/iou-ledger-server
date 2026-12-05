"""Immutable build identity for the iou-ledger package."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib.resources import files

from . import __version__

SERVICE = "iou-ledger"
_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


@dataclass(frozen=True)
class BuildIdentity:
    service: str
    version: str
    source_revision: str


def _load_build() -> BuildIdentity:
    try:
        raw = files("iou_ledger").joinpath("build_identity.json").read_bytes()
        data = json.loads(raw.decode("utf-8"))
        rev = str(data.get("source_revision") or "").strip().lower()
        if _REVISION.fullmatch(rev):
            return BuildIdentity(SERVICE, __version__, rev)
    except (FileNotFoundError, ValueError, OSError):
        pass
    return BuildIdentity(SERVICE, __version__, "unknown")


BUILD = _load_build()
