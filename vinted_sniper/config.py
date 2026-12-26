"""Environment configuration loader."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "vinted_sniper.db"
DEFAULT_TARGETS_PATH = PROJECT_ROOT / "data" / "targets.json"
DEFAULT_CATALOGS_PATH = PROJECT_ROOT / "data" / "vinted_catalogs.json"


@dataclass(frozen=True, slots=True)
class Settings:

    discord_token: str | None
    guild_id: int | None
    alert_channel_id: int | None
    db_path: Path
    targets_path: Path
    catalogs_path: Path
    poll_interval_min_s: float = 25.0
    poll_interval_max_s: float = 45.0
    baseline_refresh_hours: float = 6.0
    min_request_gap_s: float = 2.0


def _parse_optional_int(raw: str | None, name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.startswith("your_"):
        return None
    try:
        value = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"Environment variable {name} must be positive, got: {value}")
    return value


def _parse_positive_float(raw: str | None, default: float, name: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Environment variable {name} must be a finite positive number, got: {value}")
    return value


def load_settings(*, require_discord: bool = False) -> Settings:
    """Load settings from `.env` and OS environment variables."""
    load_dotenv(PROJECT_ROOT / ".env")

    token_raw = (os.getenv("DISCORD_TOKEN") or "").strip()
    discord_token = None if (not token_raw or token_raw.startswith("your_")) else token_raw
    guild_id = _parse_optional_int(os.getenv("GUILD_ID"), "GUILD_ID")
    alert_channel_id = _parse_optional_int(os.getenv("ALERT_CHANNEL_ID"), "ALERT_CHANNEL_ID")

    if require_discord:
        if not discord_token:
            raise ValueError("DISCORD_TOKEN is required to run the Discord bot (check .env).")
        if guild_id is None:
            raise ValueError("GUILD_ID is required to run the Discord bot (check .env).")

    db_env = (os.getenv("DB_PATH") or "").strip()
    db_path = Path(db_env) if db_env else DEFAULT_DB_PATH
    if not db_path.is_absolute():
        db_path = PROJECT_ROOT / db_path

    targets_env = (os.getenv("TARGETS_PATH") or "").strip()
    targets_path = Path(targets_env) if targets_env else DEFAULT_TARGETS_PATH
    if not targets_path.is_absolute():
        targets_path = PROJECT_ROOT / targets_path

    poll_min = _parse_positive_float(os.getenv("POLL_INTERVAL_MIN_S"), 25.0, "POLL_INTERVAL_MIN_S")
    poll_max = _parse_positive_float(os.getenv("POLL_INTERVAL_MAX_S"), 45.0, "POLL_INTERVAL_MAX_S")
    if poll_max < poll_min:
        poll_max = poll_min

    baseline_hours = _parse_positive_float(
        os.getenv("BASELINE_REFRESH_HOURS"), 6.0, "BASELINE_REFRESH_HOURS"
    )
    min_gap = _parse_positive_float(os.getenv("MIN_REQUEST_GAP_S"), 2.0, "MIN_REQUEST_GAP_S")

    return Settings(
        discord_token=discord_token,
        guild_id=guild_id,
        alert_channel_id=alert_channel_id,
        db_path=db_path,
        targets_path=targets_path,
        catalogs_path=DEFAULT_CATALOGS_PATH,
        poll_interval_min_s=poll_min,
        poll_interval_max_s=poll_max,
        baseline_refresh_hours=baseline_hours,
        min_request_gap_s=min_gap,
    )
