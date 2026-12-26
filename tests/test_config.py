"""Unit tests for config loading and CLI argument parsing."""

from __future__ import annotations

import pytest

from vinted_sniper import config as config_mod
from vinted_sniper.cli import build_parser
from vinted_sniper.config import load_settings


def test_load_settings_defaults_and_placeholders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *_a, **_kw: False)
    for key in (
        "DISCORD_TOKEN",
        "GUILD_ID",
        "ALERT_CHANNEL_ID",
        "DB_PATH",
        "TARGETS_PATH",
        "POLL_INTERVAL_MIN_S",
        "POLL_INTERVAL_MAX_S",
        "BASELINE_REFRESH_HOURS",
        "MIN_REQUEST_GAP_S",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("DISCORD_TOKEN", "your_discord_bot_token_here")
    monkeypatch.setenv("GUILD_ID", "your_discord_guild_id_here")

    settings = load_settings(require_discord=False)
    assert settings.discord_token is None
    assert settings.guild_id is None
    assert settings.poll_interval_min_s == 8.0
    assert settings.poll_interval_max_s == 14.0

    with pytest.raises(ValueError, match="DISCORD_TOKEN"):
        load_settings(require_discord=True)


def test_load_settings_rejects_nan_and_non_positive_floats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *_a, **_kw: False)
    monkeypatch.setenv("MIN_REQUEST_GAP_S", "nan")
    with pytest.raises(ValueError, match="finite positive"):
        load_settings(require_discord=False)

    monkeypatch.setenv("MIN_REQUEST_GAP_S", "-1")
    with pytest.raises(ValueError, match="finite positive"):
        load_settings(require_discord=False)


def test_cli_parser_supports_all_subcommands() -> None:
    parser = build_parser()

    args_cal = parser.parse_args(["calibrate", "--target", "laptop_dell_precision", "--pages", "2"])
    assert args_cal.command == "calibrate"
    assert args_cal.target_id == "laptop_dell_precision"
    assert args_cal.pages == 2

    args_dry = parser.parse_args(["dry-run", "--near-misses"])
    assert args_dry.command == "dry-run"
    assert args_dry.near_misses is True

    args_sync = parser.parse_args(["sync-targets", "--file", "data/targets.json"])
    assert args_sync.command == "sync-targets"
    assert args_sync.file_path == "data/targets.json"

    assert parser.parse_args(["targets"]).command == "targets"
    assert parser.parse_args(["run-bot"]).command == "run-bot"
