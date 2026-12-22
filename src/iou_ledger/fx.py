"""Optional read-only fx-rates/1 loader and exact Decimal FX conversion math."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .models import minor_units_for, validate_currency, validate_date
from .results import ErrorCode, LedgerError

STALE_RATE_DAYS = 7
# Far above any configurable hard cap that makes sense, and safely inside Decimal precision.
MAX_CONVERSION_MINOR = 10**15


def parse_fx_rate(raw: Decimal | str) -> Decimal:
    """Parse and validate a positive finite FX rate without ever using float."""
    if isinstance(raw, bool) or isinstance(raw, float):
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate must be a decimal string or Decimal")
    if isinstance(raw, Decimal):
        dec = raw
    elif isinstance(raw, str):
        cleaned = raw.strip().replace(",", "")
        if not cleaned:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate is required")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid decimal rate") from exc
    else:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "invalid rate type")
    if not dec.is_finite() or dec <= 0:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate must be positive")
    if not -12 <= dec.adjusted() <= 12:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate is out of range")
    return dec


def format_fx_rate(rate: Decimal, *, max_decimals: int = 6) -> str:
    """Format a positive rate with max_decimals places, or six significant digits if smaller."""
    quant = Decimal(10) ** min(-max_decimals, rate.adjusted() - 5)
    rounded = rate.quantize(quant, rounding=ROUND_HALF_UP).normalize()
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def convert_minor_amount(
    from_amount_minor: int,
    from_currency: str,
    to_currency: str,
    rate: Decimal,
) -> int:
    """Convert exact integer minor units across currencies using Decimal ROUND_HALF_UP."""
    if not isinstance(from_amount_minor, int) or isinstance(from_amount_minor, bool):
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "from_amount_minor must be an integer")
    if from_amount_minor <= 0:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "from_amount_minor must be positive")
    src_mu = minor_units_for(from_currency)
    dst_mu = minor_units_for(to_currency)
    dec_rate = parse_fx_rate(rate)
    from_major = Decimal(from_amount_minor) / (Decimal(10) ** src_mu)
    to_major = from_major * dec_rate
    to_minor = to_major * (Decimal(10) ** dst_mu)
    # Checked before rounding: quantize fails on values wider than the Decimal context.
    if to_minor > MAX_CONVERSION_MINOR:
        raise LedgerError(ErrorCode.OVER_CAP, "converted amount is too large")
    return int(to_minor.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def derive_fx_rate(
    from_amount_minor: int,
    from_currency: str,
    to_amount_minor: int,
    to_currency: str,
) -> Decimal:
    """Derive exact Decimal rate (1 FROM in TO) from two positive minor-unit amounts."""
    if from_amount_minor <= 0 or to_amount_minor <= 0:
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "amounts must be positive")
    src_mu = minor_units_for(from_currency)
    dst_mu = minor_units_for(to_currency)
    from_major = Decimal(from_amount_minor) / (Decimal(10) ** src_mu)
    to_major = Decimal(to_amount_minor) / (Decimal(10) ** dst_mu)
    return to_major / from_major


def resolve_conversion(
    from_amount_minor: int,
    from_currency: str,
    to_currency: str,
    *,
    rate: Decimal | str | None,
    to_amount_minor: int | None,
) -> tuple[int, Decimal]:
    """Return (target minor units, rate) that agree with each other.

    An explicit target amount is what actually changed hands, so the recorded rate is derived
    from the two amounts. A supplied rate that disagrees by more than rounding is refused.
    """
    if max(from_amount_minor, to_amount_minor or 0) > MAX_CONVERSION_MINOR:
        raise LedgerError(ErrorCode.OVER_CAP, "amount is too large")
    given = None if rate is None or rate == "" else parse_fx_rate(rate)
    if to_amount_minor is None:
        if given is None:
            raise LedgerError(ErrorCode.INVALID_ARGUMENT, "rate or to_amount_minor is required")
        target = convert_minor_amount(from_amount_minor, from_currency, to_currency, given)
        if target <= 0:
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT, "converted target amount must be positive"
            )
        return (target, given)
    if (
        not isinstance(to_amount_minor, int)
        or isinstance(to_amount_minor, bool)
        or to_amount_minor <= 0
    ):
        raise LedgerError(ErrorCode.INVALID_ARGUMENT, "to_amount_minor must be a positive integer")
    actual = derive_fx_rate(from_amount_minor, from_currency, to_amount_minor, to_currency)
    if given is not None:
        # Accept a rounded quote (within 0.5%), or a target within half a minor unit of what the
        # rate gives, whichever way the exact half was rounded.
        scale = Decimal(10) ** (minor_units_for(to_currency) - minor_units_for(from_currency))
        off_by = abs(Decimal(from_amount_minor) * given * scale - to_amount_minor)
        if abs(given - actual) > actual * Decimal("0.005") and off_by > Decimal("0.5"):
            raise LedgerError(
                ErrorCode.INVALID_ARGUMENT,
                f"rate {format_fx_rate(given)} does not match the two amounts "
                f"(they imply {format_fx_rate(actual)})",
            )
    return (to_amount_minor, actual)


def load_fx_rates(path: Path | None) -> dict[str, Any] | None:
    """Read and validate an optional fx-rates/1 JSON file; degrade gracefully to None."""
    if path is None:
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") != "fx-rates/1" or data.get("base") != "EUR":
        return None
    raw_rates = data.get("rates")
    if not isinstance(raw_rates, dict):
        return None

    as_of: str | None = None
    raw_as_of = data.get("as_of")
    if isinstance(raw_as_of, str):
        try:
            as_of = validate_date(raw_as_of.strip())
        except LedgerError:
            as_of = None

    valid_rates: dict[str, dict[str, str]] = {}
    for code, entry in raw_rates.items():
        if not isinstance(code, str) or not isinstance(entry, dict):
            continue
        try:
            norm_code = validate_currency(code)
            raw_rate = entry.get("rate")
            if not isinstance(raw_rate, str):
                continue
            parse_fx_rate(raw_rate)
        except LedgerError:
            continue
        rate_date = as_of or ""
        raw_entry_date = entry.get("date")
        if isinstance(raw_entry_date, str):
            try:
                rate_date = validate_date(raw_entry_date.strip())
            except LedgerError:
                pass
        valid_rates[norm_code] = {"rate": raw_rate.strip(), "date": rate_date}

    return {
        "schema": "fx-rates/1",
        "base": "EUR",
        "as_of": as_of,
        "rates": valid_rates,
    }


def compute_cross_rate(
    fx_rates: dict[str, Any] | None,
    from_currency: str,
    to_currency: str,
) -> tuple[Decimal, str | None] | None:
    """Compute cross-rate (1 FROM in TO) from an EUR-based fx-rates/1 payload."""
    if fx_rates is None:
        return None
    try:
        src = validate_currency(from_currency)
        dst = validate_currency(to_currency)
    except LedgerError:
        return None
    if src == dst:
        return None
    rates = fx_rates.get("rates")
    if not isinstance(rates, dict):
        return None

    dates: list[str] = []
    if src == "EUR":
        eur_to_src = Decimal("1")
    else:
        src_entry = rates.get(src)
        if not isinstance(src_entry, dict) or not isinstance(src_entry.get("rate"), str):
            return None
        try:
            eur_to_src = parse_fx_rate(src_entry["rate"])
        except LedgerError:
            return None
        if isinstance(src_entry.get("date"), str) and src_entry["date"]:
            dates.append(src_entry["date"])

    if dst == "EUR":
        eur_to_dst = Decimal("1")
    else:
        dst_entry = rates.get(dst)
        if not isinstance(dst_entry, dict) or not isinstance(dst_entry.get("rate"), str):
            return None
        try:
            eur_to_dst = parse_fx_rate(dst_entry["rate"])
        except LedgerError:
            return None
        if isinstance(dst_entry.get("date"), str) and dst_entry["date"]:
            dates.append(dst_entry["date"])

    cross = eur_to_dst / eur_to_src
    rate_date = min(dates) if dates else fx_rates.get("as_of")
    return (cross, rate_date if isinstance(rate_date, str) else None)


def is_rate_stale(rate_date: str | None, today_iso: str) -> bool:
    """Return True if rate_date is strictly more than STALE_RATE_DAYS older than today_iso."""
    if not rate_date:
        return False
    try:
        d_rate: date = datetime.strptime(rate_date, "%Y-%m-%d").date()
        d_today: date = datetime.strptime(today_iso, "%Y-%m-%d").date()
    except ValueError:
        return False
    return (d_today - d_rate).days > STALE_RATE_DAYS
