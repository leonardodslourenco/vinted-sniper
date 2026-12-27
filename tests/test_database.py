"""Async unit tests for SQLite persistence (`SniperDatabase`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from vinted_sniper.core.models import (
    DealEvaluation,
    Listing,
    MarketBaseline,
    RiskAssessment,
    TargetSKU,
)
from vinted_sniper.storage.database import SniperDatabase


async def test_database_targets_seen_baselines_and_feedback(tmp_path: Path) -> None:
    db_file = tmp_path / "test_sniper.db"
    async with SniperDatabase(db_file) as db:
        t1 = TargetSKU(
            id="gpu_rtx_3060",
            name="RTX 3060",
            niche="Hardware PC",
            catalog_id=3602,
            search_query="RTX 3060",
        )
        assert await db.seed_targets_if_empty([t1]) == 1
        assert await db.seed_targets_if_empty([t1]) == 0

        targets = await db.list_targets(enabled_only=True)
        assert len(targets) == 1 and targets[0].id == "gpu_rtx_3060"

        assert await db.set_target_enabled("gpu_rtx_3060", False) is True
        assert await db.list_targets(enabled_only=True) == []
        assert await db.set_target_enabled("gpu_rtx_3060", True) is True

        # Seen items
        await db.mark_seen("gpu_rtx_3060", ["111", "222"])
        assert await db.is_seen("gpu_rtx_3060", "111") is True
        assert await db.get_seen_ids("gpu_rtx_3060", ["111", "333"]) == {"111"}
        assert await db.count_seen("gpu_rtx_3060") == 2

        # Price samples & baseline
        await db.record_price_samples(
            "gpu_rtx_3060",
            [("10", 190.0, 200.0), ("11", 210.0, 220.0)],
        )
        prices = await db.get_recent_sample_prices("gpu_rtx_3060")
        assert sorted(prices) == [200.0, 220.0]

        bl = MarketBaseline(
            target_id="gpu_rtx_3060",
            sample_count=10,
            p25_price=200.0,
            median_price=215.0,
            p75_price=230.0,
            min_clean_price=190.0,
            max_clean_price=245.0,
            updated_at="2026-12-18T22:00:00+00:00",
        )
        await db.save_baseline(bl)
        loaded = await db.get_baseline("gpu_rtx_3060")
        assert loaded == bl

        # Alerts & feedback
        deal = DealEvaluation(
            target=t1,
            listing=Listing(
                item_id="999",
                title="RTX 3060 12GB",
                url="https://www.vinted.pt/items/999",
                price=110.0,
                total_price=116.0,
            ),
            detail=None,
            baseline=bl,
            reference_price=200.0,
            reference_source="p25",
            discount_pct=42.0,
            estimated_net_margin_eur=79.0,
            risk=RiskAssessment(level="low", flags=[]),
        )
        alert_id = await db.record_alert(deal)
        assert await db.has_alerted_item("999") is True
        assert await db.update_alert_message_id(alert_id, "123456789") is True
        assert await db.set_alert_feedback(alert_id, "good") is True
        summary = await db.get_feedback_summary()
        assert summary == {"total": 1, "good": 1, "bad": 0}
        by_target = await db.get_feedback_by_target()
        assert by_target == {"gpu_rtx_3060": {"total": 1, "good": 1, "bad": 0}}

        # Bot settings persistence
        await db.set_setting("alert_channel_id", "55555")
        assert await db.get_setting("alert_channel_id") == "55555"
        await db.set_setting("alert_channel_id", None)
        assert await db.get_setting("alert_channel_id") is None


async def test_database_atomic_seed_rollback_and_concurrent_writes(tmp_path: Path) -> None:
    db_file = tmp_path / "atomic.db"
    async with SniperDatabase(db_file) as db:
        valid = TargetSKU(
            id="t_valid",
            name="Valid",
            niche="Tech",
            catalog_id=3580,
            search_query="Dell",
        )
        invalid = TargetSKU(
            id="t_bad",
            name="Invalid",
            niche="Tech",
            catalog_id=-1,
            search_query="Bad",
        )
        with pytest.raises(ValueError):
            await db.seed_targets_if_empty([valid, invalid])
        assert await db.list_targets() == []

        await db.upsert_target(valid)
        await asyncio.gather(
            db.mark_seen("t_valid", ["1", "2", "3"]),
            db.record_price_samples("t_valid", [("1", 100.0, 105.0), ("2", 120.0, 126.0)]),
            db.set_target_enabled("t_valid", False),
            db.set_setting("paused", "1"),
        )
        assert await db.count_seen("t_valid") == 3
        assert (await db.get_target("t_valid")).enabled is False  # type: ignore[union-attr]
        assert await db.get_setting("paused") == "1"

        pruned = await db.prune_old_data(seen_max_age_days=30, max_samples_per_target=1)
        assert pruned["samples_deleted"] == 1

        # Deleting a target also removes its orphaned baseline and returns isolated cache copies
        bl = MarketBaseline(
            target_id="t_valid",
            sample_count=10,
            p25_price=200.0,
            median_price=220.0,
            p75_price=250.0,
            min_clean_price=190.0,
            max_clean_price=260.0,
            updated_at="2026-12-26T18:00:00+00:00",
        )
        await db.save_baseline(bl)
        first_list = await db.list_targets()
        first_list[0].name = "Mutated Caller Copy"
        assert (await db.list_targets())[0].name == "Valid"

        assert await db.delete_target("t_valid") is True
        assert await db.get_baseline("t_valid") is None
