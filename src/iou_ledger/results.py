"""Closed error taxonomy and MCP error envelope helpers."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    OVER_CAP = "over_cap"
    REQUIRES_REVIEW = "requires_review"
    INVALID_CURSOR = "invalid_cursor"
    ATTACHMENT_INVALID = "attachment_invalid"
    INTERNAL_ERROR = "internal_error"


class PublicErrorAction(StrEnum):
    RETRY_LATER = "retry_later"
    RENEWAL_PENDING = "renewal_pending"
    RECOVERY_PENDING = "recovery_pending"
    HUMAN_ACCOUNT_CHECK = "human_account_check"
    REPAIR_LOCAL_INFRASTRUCTURE = "repair_local_infrastructure"
    NONE = "none"


_ERROR_SPECS: dict[ErrorCode, tuple[bool, PublicErrorAction, str]] = {
    ErrorCode.INVALID_ARGUMENT: (
        False,
        PublicErrorAction.NONE,
        "Check the tool arguments (for example: 3-letter ISO-4217 currency, YYYY-MM-DD date, positive integer amount_minor, and shares summing to amount_minor) and retry.",
    ),
    ErrorCode.UNAUTHORIZED: (
        False,
        PublicErrorAction.HUMAN_ACCOUNT_CHECK,
        "Caller identity is missing or unverified. Sign in or verify gateway credentials before retrying.",
    ),
    ErrorCode.FORBIDDEN: (
        False,
        PublicErrorAction.NONE,
        "You are not a member of this group. Ask an operator to add your person_id to the group roster.",
    ),
    ErrorCode.NOT_FOUND: (
        False,
        PublicErrorAction.NONE,
        "The requested group, entry, or attachment was not found. Call iou_list_groups or iou_list_entries to verify IDs.",
    ),
    ErrorCode.CONFLICT: (
        False,
        PublicErrorAction.NONE,
        "The resource state conflicts with this operation (for example, already deleted or already active). Read the current state first.",
    ),
    ErrorCode.OVER_CAP: (
        False,
        PublicErrorAction.NONE,
        "The entry amount exceeds the server hard cap. If you are an AI agent, do not change server settings — tell the user.",
    ),
    ErrorCode.REQUIRES_REVIEW: (
        False,
        PublicErrorAction.NONE,
        "The entry exceeds the soft review cap. Show the preview to the user and repeat the call with confirmed=true once approved.",
    ),
    ErrorCode.INVALID_CURSOR: (
        False,
        PublicErrorAction.NONE,
        "The pagination cursor is invalid or bound to a different query. Call iou_list_entries without a cursor to restart.",
    ),
    ErrorCode.ATTACHMENT_INVALID: (
        False,
        PublicErrorAction.NONE,
        "Upload a valid PDF, PNG, JPEG, or WebP file no larger than 10 MiB.",
    ),
    ErrorCode.INTERNAL_ERROR: (
        True,
        PublicErrorAction.REPAIR_LOCAL_INFRASTRUCTURE,
        "The ledger encountered an internal storage error. Retry once; if it persists, inspect server logs.",
    ),
}


class LedgerError(Exception):
    """Domain error mapped cleanly to a closed public error envelope."""

    def __init__(self, code: ErrorCode, detail: str = "") -> None:
        super().__init__(detail or code.value)
        self.code = code
        self.detail = detail

    def envelope(self, *, retry_after_seconds: int | None = None) -> dict[str, Any]:
        return error_envelope(self.code, retry_after_seconds=retry_after_seconds)


def error_envelope(
    code: ErrorCode,
    *,
    retry_after_seconds: int | None = None,
) -> dict[str, Any]:
    retryable, action, next_step = _ERROR_SPECS[code]
    body: dict[str, Any] = {
        "code": code.value,
        "retryable": retryable,
        "action": action.value,
        "next_step": next_step,
    }
    if retryable and retry_after_seconds is not None:
        body["retry_after_seconds"] = retry_after_seconds
    return {"error": body}
