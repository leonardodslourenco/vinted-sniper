"""Async unit tests for SQLite persistence (`SniperDatabase`)."""

from __future__ import annotations

from pathlib import Path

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
        assert await db.set_alert_feedback(alert_id, "good") is True
        summary = await db.get_feedback_summary()
        assert summary == {"total": 1, "good": 1, "bad": 0}
