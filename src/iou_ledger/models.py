"""Domain models, currency minor-unit rules, and strict iou-export/1 schema."""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .results import ErrorCode, LedgerError

EntryKind = Literal["opening", "expense", "settlement"]
FlagStatus = Literal["open", "resolved"]

GROUP_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RESERVED_GROUP_IDS: frozenset[str] = frozenset({"new"})
PERSON_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ISO-4217 minor-unit exponents for currencies that differ from 2 decimal places.
ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)
THREE_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {
        "BHD",
        "IQD",
        "JOD",
        "KWD",
        "LYD",
        "OMR",
        "TND",
    }
)


def validate_group_id(group_id: str) -> str:
    if not isinstance(group_id, str) or not GROUP_ID_RE.fullmatch(group_id):
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "group_id must match [a-z0-9-]+")
    if group_id in RESERVED_GROUP_IDS:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, f"group_id '{group_id}' is reserved")
    return group_id


def slugify_id(text: str, *, max_len: int = 48) -> str:
    """Convert a human label into a lowercase [a-z0-9-]+ identifier."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:max_len].strip("-")
    return slug


def validate_person_id(person_id: str) -> str:
    if not isinstance(person_id, str) or not PERSON_ID_RE.fullmatch(person_id):
        raise LedgerError(
            ErrorCode.INVALID_ARGUMENT, "person_id must match [a-z0-9][a-z0-9_-]{0,63}"
        )
    return person_id


def validate_currency(currency: str) -> str:
    code = currency.strip().upper() if isinstance(currency, str) else ""
    if not CURRENCY_RE.fullmatch(code):
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "currency must be a 3-letter ISO-4217 code")
    return code


def validate_date(value: str) -> str:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "date must be YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid calendar date") from exc
    return value


def minor_units_for(currency: str) -> int:
    code = validate_currency(currency)
    if code in ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in THREE_DECIMAL_CURRENCIES:
        return 3
    return 2


def format_money(amount_minor: int, currency: str) -> str:
    """Format exact integer minor units without ever touching float."""
    code = validate_currency(currency)
    decimals = minor_units_for(code)
    sign = "-" if amount_minor < 0 else ""
    magnitude = abs(amount_minor)
    if decimals == 0:
        return f"{sign}{code} {magnitude:,}"
    scale = 10**decimals
    whole, frac = divmod(magnitude, scale)
    return f"{sign}{code} {whole:,}.{frac:0{decimals}d}"


def format_minor_plain(amount_minor: int, currency: str) -> str:
    """Format exact integer minor units as a plain decimal string for form inputs."""
    code = validate_currency(currency)
    decimals = minor_units_for(code)
    sign = "-" if amount_minor < 0 else ""
    magnitude = abs(amount_minor)
    if decimals == 0:
        return f"{sign}{magnitude}"
    scale = 10**decimals
    whole, frac = divmod(magnitude, scale)
    return f"{sign}{whole}.{frac:0{decimals}d}"


def parse_decimal_to_minor(raw: str, currency: str, *, allow_zero: bool = False) -> int:
    """Parse a human-entered decimal string into exact integer minor units."""
    code = validate_currency(currency)
    decimals = minor_units_for(code)
    cleaned = raw.strip().replace(",", "")
    if not cleaned:
        if allow_zero:
            return 0
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "amount is required")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid decimal amount") from exc
    if not dec.is_finite() or (dec < 0 if allow_zero else dec <= 0):
        raise LedgerError(
            ErrorCode.INVALID_ARGUMENT,
            "amount must be non-negative" if allow_zero else "amount must be positive",
        )
    scaled = dec * (Decimal(10) ** decimals)
    if scaled != int(scaled):
        raise LedgerError(
            ErrorCode.INVALID_ARGUMENT,
            f"amount has more than {decimals} decimal places for {code}",
        )
    return int(scaled)


def parse_percentage(raw: str) -> Decimal:
    """Parse a percentage string (0 to 100, up to 2 decimal places) as exact Decimal."""
    cleaned = raw.strip().replace("%", "").replace(",", "")
    if not cleaned:
        return Decimal("0")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid percentage value") from exc
    if not dec.is_finite() or dec < 0 or dec > 100:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "percentage must be between 0 and 100")
    scaled = dec * Decimal(100)
    if scaled != int(scaled):
        raise LedgerError(
            ErrorCode.INVALID_ARGUMENT, "percentage may have at most 2 decimal places"
        )
    return dec


def resolve_percentage_shares(
    amount_minor: int,
    percentages: dict[str, Decimal],
    *,
    payer_id: str,
) -> dict[str, int]:
    """Convert exact percentages summing to 100 into integer minor-unit shares summing to amount_minor.

    Uses largest-remainder allocation with deterministic tie-breaking (payer first, then person_id).
    """
    if amount_minor <= 0:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "amount_minor must be positive")
    if not percentages:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "percentages cannot be empty")
    total_pct = sum(percentages.values(), Decimal("0"))
    if total_pct != Decimal("100"):
        raise LedgerError(
            ErrorCode.INVALID_ARGUMENT,
            f"split percentages must sum to 100% (got {total_pct}%)",
        )
    floors: dict[str, int] = {}
    remainders: list[tuple[Decimal, int, str]] = []
    allocated = 0
    for pid, pct in percentages.items():
        if pct < 0 or pct > 100:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "percentage must be between 0 and 100")
        exact = Decimal(amount_minor) * pct / Decimal(100)
        floor_val = int(exact)
        rem = exact - Decimal(floor_val)
        floors[pid] = floor_val
        allocated += floor_val
        # Higher remainder first; tie-break: payer first (0 < 1), then person_id ascending.
        remainders.append((-rem, 0 if pid == payer_id else 1, pid))

    leftover = amount_minor - allocated
    remainders.sort()
    for i in range(leftover):
        _, _, pid = remainders[i]
        floors[pid] += 1
    return floors


class GroupRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    export_owner_person_id: str | None = None
    created_at: str
    members: list[str] = Field(default_factory=list)


class MemberRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    group_id: str
    person_id: str
    role: str = "member"
    added_at: str


class DelegateRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    group_id: str
    actor_person_id: str
    party_person_id: str
    added_at: str


class EntryShare(BaseModel):
    model_config = ConfigDict(extra="allow")

    person_id: str
    share_minor: int = Field(ge=0)


class AttachmentRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    group_id: str
    entry_id: str
    original_filename: str
    content_type: str
    size_bytes: int
    sha256: str
    storage_relpath: str
    uploaded_by: str
    created_at: str


class EntryEventRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    seq: int
    event_id: str
    group_id: str
    entry_id: str
    action: str
    actor_person_id: str
    payload_json: str
    created_at: str


class EntryRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    group_id: str
    date: str
    currency: str
    minor_units: int
    amount_minor: int = Field(gt=0)
    kind: EntryKind
    paid_by: str
    description: str = ""
    notes: str = ""
    deleted: bool = False
    created_by: str
    created_at: str
    updated_at: str
    flag_status: FlagStatus | None = None
    flagged_by: str | None = None
    flagged_at: str | None = None
    flag_reason: str | None = None
    flag_resolved_by: str | None = None
    flag_resolved_at: str | None = None
    flag_resolution: str | None = None
    fx_pair_id: str | None = None
    shares: list[EntryShare] = Field(default_factory=list)
    attachments: list[AttachmentRecord] = Field(default_factory=list)

    def delta_for(self, person_id: str) -> int:
        """Signed integer net balance change for person_id (+ receivable, - payable)."""
        paid = self.amount_minor if self.paid_by == person_id else 0
        owed = sum(share.share_minor for share in self.shares if share.person_id == person_id)
        return paid - owed


class ExportEntry(BaseModel):
    """Strict zero-free-text entry in iou-export/1."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    date: str
    currency: str
    minor_units: int = Field(ge=0)
    amount_minor: int = Field(gt=0)
    owner_delta_minor: int
    kind: EntryKind
    deleted: bool

    @field_validator("date")
    @classmethod
    def _check_date(cls, value: str) -> str:
        return validate_date(value)

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, value: str) -> str:
        return validate_currency(value)


class IouExportV1(BaseModel):
    """Locked iou-export/1 schema: amounts only, zero free text."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal["iou-export/1"] = Field(
        default="iou-export/1", alias="schema", serialization_alias="schema"
    )
    exported_at: str
    group_id: str
    owner_person_id: str
    history_complete: Literal[True] = True
    balances: dict[str, int]
    minor_units: dict[str, int]
    entries: list[ExportEntry]

    @field_validator("group_id")
    @classmethod
    def _check_group_id(cls, value: str) -> str:
        return validate_group_id(value)

    @field_validator("owner_person_id")
    @classmethod
    def _check_owner(cls, value: str) -> str:
        return validate_person_id(value)

    @model_validator(mode="after")
    def _check_reconciliation_invariant(self) -> IouExportV1:
        currencies = set(self.balances.keys()) | {e.currency for e in self.entries if not e.deleted}
        for cur in currencies:
            validate_currency(cur)
            expected = sum(
                e.owner_delta_minor for e in self.entries if not e.deleted and e.currency == cur
            )
            actual = self.balances.get(cur, 0)
            if expected != actual:
                raise ValueError(
                    f"iou-export/1 balance mismatch for {cur}: sum={expected} != balance={actual}"
                )
            if cur not in self.minor_units:
                raise ValueError(f"iou-export/1 missing minor_units for {cur}")
        return self
