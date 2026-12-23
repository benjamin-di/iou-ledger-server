"""Environment-driven settings for iou-ledger."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("IOU_LEDGER_DATA_DIR", "./data"))
    )
    export_dir: Path | None = None
    people_export_dir: Path | None = None
    fx_rates_file: Path | None = None
    public_url: str = "http://127.0.0.1:8080"
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")
    backend_tokens: tuple[str, ...] = ()
    auth_mode: str = "gateway"  # "gateway" | "standalone"
    soft_cap_minor: int = 100_000  # e.g. 1,000.00 in 2-decimal currencies
    hard_cap_minor: int = 1_000_000_000  # 10,000,000.00 in 2-decimal currencies
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_required_group: str = ""
    oidc_admin_group: str = ""
    trust_admin_header: bool = False
    admin_persons: tuple[str, ...] = ()
    shared_party_raw: str = ""
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8000
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    csrf_secret: str = field(default_factory=lambda: secrets.token_hex(32))
    cursor_secret: str = field(default_factory=lambda: secrets.token_hex(32))
    briefs_url: str = ""
    briefs_token: str = ""
    briefs_slug: str = "split-updates"
    notify_debounce_seconds: int = 900
    notify_max_wait_seconds: int = 3600
    notify_poll_seconds: float = 30.0

    @property
    def shared_party(self) -> tuple[str, str, tuple[str, ...]] | None:
        """Optional generic shared-party preset: 'party_id:Display Label:member1,member2'."""
        raw = self.shared_party_raw.strip()
        if not raw:
            return None
        parts = raw.split(":", 2)
        if len(parts) != 3:
            return None
        party_id = parts[0].strip()
        label = parts[1].strip()
        members = _split_csv(parts[2])
        if not party_id or not label or not members:
            return None
        return (party_id, label, members)

    @property
    def notifications_enabled(self) -> bool:
        return bool(self.briefs_url and len(self.briefs_token) >= 32)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "iou_ledger.db"

    @property
    def resolved_export_dir(self) -> Path:
        return self.export_dir if self.export_dir is not None else self.data_dir / "exports"

    @property
    def resolved_people_export_dir(self) -> Path:
        return (
            self.people_export_dir
            if self.people_export_dir is not None
            else self.data_dir / "people"
        )

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = Path(os.environ.get("IOU_LEDGER_DATA_DIR", "./data"))
        export_raw = os.environ.get("IOU_LEDGER_EXPORT_DIR", "").strip()
        export_dir = Path(export_raw) if export_raw else None
        people_export_raw = os.environ.get("IOU_LEDGER_PEOPLE_EXPORT_DIR", "").strip()
        people_export_dir = Path(people_export_raw) if people_export_raw else None
        fx_rates_raw = os.environ.get("IOU_LEDGER_FX_RATES_FILE", "").strip()
        fx_rates_file = Path(fx_rates_raw) if fx_rates_raw else None
        allowed = _split_csv(os.environ.get("IOU_LEDGER_ALLOWED_HOSTS", "127.0.0.1,localhost"))
        tokens = _split_csv(os.environ.get("IOU_LEDGER_BACKEND_TOKENS", ""))
        auth_mode = os.environ.get("IOU_LEDGER_AUTH_MODE", "gateway").strip().lower()
        if auth_mode not in {"gateway", "standalone"}:
            raise ValueError(f"Unsupported IOU_LEDGER_AUTH_MODE: {auth_mode}")
        return cls(
            data_dir=data_dir,
            export_dir=export_dir,
            people_export_dir=people_export_dir,
            fx_rates_file=fx_rates_file,
            public_url=os.environ.get("IOU_LEDGER_PUBLIC_URL", "http://127.0.0.1:8080").rstrip("/"),
            allowed_hosts=allowed or ("127.0.0.1", "localhost"),
            backend_tokens=tokens,
            auth_mode=auth_mode,
            soft_cap_minor=int(os.environ.get("IOU_LEDGER_SOFT_CAP_MINOR", "100000")),
            hard_cap_minor=int(os.environ.get("IOU_LEDGER_HARD_CAP_MINOR", "1000000000")),
            oidc_issuer=os.environ.get("IOU_LEDGER_OIDC_ISSUER", "").strip(),
            oidc_client_id=os.environ.get("IOU_LEDGER_OIDC_CLIENT_ID", "").strip(),
            oidc_required_group=os.environ.get("IOU_LEDGER_OIDC_REQUIRED_GROUP", "").strip(),
            oidc_admin_group=os.environ.get("IOU_LEDGER_OIDC_ADMIN_GROUP", "").strip(),
            trust_admin_header=os.environ.get("IOU_LEDGER_TRUST_ADMIN_HEADER", "").strip().lower()
            == "true",
            admin_persons=_split_csv(os.environ.get("IOU_LEDGER_ADMIN_PERSONS", "")),
            shared_party_raw=os.environ.get("IOU_LEDGER_SHARED_PARTY", "").strip(),
            mcp_host=os.environ.get("IOU_LEDGER_MCP_HOST", "127.0.0.1").strip(),
            mcp_port=int(os.environ.get("IOU_LEDGER_MCP_PORT", "8000")),
            web_host=os.environ.get("IOU_LEDGER_WEB_HOST", "127.0.0.1").strip(),
            web_port=int(os.environ.get("IOU_LEDGER_WEB_PORT", "8080")),
            csrf_secret=os.environ.get("IOU_LEDGER_CSRF_SECRET") or secrets.token_hex(32),
            cursor_secret=os.environ.get("IOU_LEDGER_CURSOR_SECRET") or secrets.token_hex(32),
            briefs_url=os.environ.get("IOU_LEDGER_BRIEFS_URL", "").strip().rstrip("/"),
            briefs_token=os.environ.get("IOU_LEDGER_BRIEFS_TOKEN", "").strip(),
            briefs_slug=os.environ.get("IOU_LEDGER_BRIEFS_SLUG", "split-updates").strip()
            or "split-updates",
            notify_debounce_seconds=max(
                0, int(os.environ.get("IOU_LEDGER_NOTIFY_DEBOUNCE_SECONDS", "900"))
            ),
            notify_max_wait_seconds=max(
                0, int(os.environ.get("IOU_LEDGER_NOTIFY_MAX_WAIT_SECONDS", "3600"))
            ),
            notify_poll_seconds=max(
                1.0, float(os.environ.get("IOU_LEDGER_NOTIFY_POLL_SECONDS", "30"))
            ),
        )
