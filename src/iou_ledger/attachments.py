"""Magic-byte validated, sandboxed attachment storage."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path

from .results import ErrorCode, LedgerError

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MiB

_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def detect_media_type(data: bytes) -> tuple[str, str]:
    """Inspect magic bytes and return (content_type, file_extension)."""
    if not data:
        raise LedgerError(ErrorCode.ATTACHMENT_INVALID, "empty file")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise LedgerError(ErrorCode.ATTACHMENT_INVALID, "file exceeds 10 MiB limit")
    if data.startswith(b"%PDF-"):
        return ("application/pdf", ".pdf")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", ".png")
    if data.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", ".jpg")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    raise LedgerError(
        ErrorCode.ATTACHMENT_INVALID,
        "unsupported file format; only PDF, PNG, JPEG, and WebP are accepted",
    )


def sanitize_display_filename(raw_name: str, fallback_ext: str) -> str:
    """Produce a safe metadata filename for Content-Disposition; never used as a disk path."""
    base = Path(raw_name or "").name.strip()
    cleaned = _FILENAME_SAFE_RE.sub("_", base).strip("._")
    if not cleaned:
        return f"attachment{fallback_ext}"
    if not cleaned.lower().endswith(fallback_ext):
        cleaned = f"{cleaned}{fallback_ext}"
    return cleaned[:120]


def save_attachment_bytes(
    attachments_dir: Path,
    data: bytes,
    original_filename: str,
) -> tuple[str, str, str, int, str]:
    """Validate and atomically write attachment under a sandboxed UUID filename.

    Returns (storage_relpath, content_type, safe_filename, size_bytes, sha256).
    """
    content_type, ext = detect_media_type(data)
    safe_filename = sanitize_display_filename(original_filename, ext)
    sha256 = hashlib.sha256(data).hexdigest()
    attachments_dir.mkdir(parents=True, exist_ok=True)
    root = attachments_dir.resolve()
    relpath = f"{uuid.uuid4().hex}{ext}"
    target = (root / relpath).resolve()
    if target.parent != root:
        raise LedgerError(ErrorCode.ATTACHMENT_INVALID, "invalid storage path")
    tmp = root / f".{relpath}.tmp"
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except OSError as exc:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise LedgerError(ErrorCode.INTERNAL_ERROR, "failed to store attachment") from exc
    return (relpath, content_type, safe_filename, len(data), sha256)


def read_attachment_bytes(attachments_dir: Path, storage_relpath: str) -> bytes:
    """Read attachment bytes while enforcing strict path containment inside attachments_dir."""
    if (
        not storage_relpath
        or "/" in storage_relpath
        or "\\" in storage_relpath
        or ".." in storage_relpath
        or storage_relpath.startswith(".")
    ):
        raise LedgerError(ErrorCode.ATTACHMENT_INVALID, "invalid attachment path")
    root = attachments_dir.resolve()
    target = (root / storage_relpath).resolve()
    if target.parent != root or not target.is_file():
        raise LedgerError(ErrorCode.NOT_FOUND, "attachment file not found")
    return target.read_bytes()
