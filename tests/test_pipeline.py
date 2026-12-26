"""Offline tests for the 2-stage verify-first SniperEngine pipeline."""

from __future__ import annotations

from pathlib import Path

from vinted_sniper.config import DEFAULT_CATALOGS_PATH, DEFAULT_TARGETS_PATH, Settings
from vinted_sniper.core.models import Listing, ListingDetail, MarketBaseline, TargetSKU
from vinted_sniper.engine.pipeline import SniperEngine
from vinted_sniper.storage.database import SniperDatabase


class FakeVintedClient:
    """In-memory mock for VintedClient."""

    def __init__(
        self,
        catalog_listings: list[Listing],
        details: dict[str, ListingDetail],
    ) -> None:
        self._catalog = catalog_listings
        self._details = details
        self.detail_fetches: list[str] = []

    async def search_catalog(self, **_kwargs: object) -> list[Listing]:
        return list(self._catalog)

    async def fetch_item_detail(self, item_id: str, _url: str) -> ListingDetail | None:
        self.detail_fetches.append(item_id)
        return self._details.get(item_id)


async def test_verify_first_pipeline_only_fetches_detail_for_price_candidates(
    tmp_path: Path,
) -> None:
    target = TargetSKU(
        id="gpu_rtx_3060",
        name="NVIDIA RTX 3060",
        niche="Hardware PC",
        catalog_id=3602,
        search_query="RTX 3060",
        required_groups=[["rtx"], ["3060"]],
        exclude_keywords=["3060 ti"],
        min_discount_pct=30.0,
        min_net_margin_eur=30.0,
        estimated_shipping_eur=5.0,
        manual_ref_price=210.0,
        verify_mode="verify_first",
    )

    listings = [
        # Normal market price -> must NOT trigger detail fetch
        Listing(
            item_id="1",
            title="RTX 3060 12GB MSI",
            url="https://www.vinted.pt/items/1",
            price=200.0,
            total_price=210.0,
        ),
        # Cheap but broken in description -> triggers detail fetch, then REJECTED
        Listing(
            item_id="2",
            title="RTX 3060 12GB Gigabyte",
            url="https://www.vinted.pt/items/2",
            price=110.0,
            total_price=116.0,
        ),
        # Genuine snipe -> triggers detail fetch and PASSES
        Listing(
            item_id="3",
            title="Nvidia RTX 3060 12GB Asus",
            url="https://www.vinted.pt/items/3",
            price=120.0,
            total_price=126.5,
        ),
    ]
    details = {
        "2": ListingDetail(
            item_id="2",
            description="Não dá imagem, vendo para peças.",
            can_buy=True,
            is_reserved=False,
        ),
        "3": ListingDetail(
            item_id="3",
            description="A funcionar a 100%, pouco uso.",
            can_buy=True,
            is_reserved=False,
            seller_name="trusted_seller",
            seller_feedback_count=42,
            seller_reputation=0.98,
            seller_has_photo=True,
        ),
    }

    fake_client = FakeVintedClient(listings, details)
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "pipeline.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )

    received = []
    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_target(target)
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]

        deals, stats = await engine.scan_target(
            target,
            dry_run=False,
            on_deal=lambda d: _collect(received, d),
        )

        # Item 1 skipped detail fetch; items 2 & 3 fetched; only item 3 passed Stage 2
        assert fake_client.detail_fetches == ["2", "3"]
        assert stats.price_candidates == 2
        assert stats.stage2_verified == 1
        assert stats.deals_triggered == 1
        assert len(deals) == 1
        assert deals[0].listing.item_id == "3"
        assert deals[0].risk.level == "low"
        assert len(received) == 1

        # Second run sees all items already recorded -> 0 new items
        deals2, stats2 = await engine.scan_target(target, dry_run=False)
        assert stats2.new_items == 0
        assert deals2 == []


async def _collect(bucket: list, deal: object) -> None:
    bucket.append(deal)


async def test_pipeline_preserves_unverified_and_failed_items_and_deduplicates_alerts(
    tmp_path: Path,
) -> None:
    t1 = TargetSKU(
        id="laptop_a",
        name="Laptop A",
        niche="Laptops",
        catalog_id=3580,
        search_query="Nitro 5",
        required_groups=[["nitro"]],
        min_discount_pct=30.0,
        min_net_margin_eur=30.0,
        manual_ref_price=400.0,
    )
    t2 = TargetSKU(
        id="laptop_b",
        name="Laptop B",
        niche="Laptops",
        catalog_id=3580,
        search_query="GTX 1650",
        required_groups=[["1650"]],
        min_discount_pct=30.0,
        min_net_margin_eur=30.0,
        manual_ref_price=400.0,
    )
    listings = [
        Listing(
            item_id="10",
            title="Acer Nitro 5 GTX 1650",
            url="https://www.vinted.pt/items/10",
            price=200.0,
            total_price=210.0,
        ),
        Listing(
            item_id="11",
            title="Acer Nitro 5 RTX 3050",
            url="https://www.vinted.pt/items/11",
            price=200.0,
            total_price=210.0,
        ),
        Listing(
            item_id="12",
            title="Acer Nitro 5 i5",
            url="https://www.vinted.pt/items/12",
            price=200.0,
            total_price=210.0,
        ),
    ]
    details = {
        "10": ListingDetail(item_id="10", description="A funcionar bem", can_buy=True),
        # "11" missing -> simulates transient 429 detail_fetch_failed
        # "12" exceeds max_detail_checks=2 -> detail_budget_exceeded
        "12": ListingDetail(item_id="12", description="Impecavel", can_buy=True),
    }

    fake_client = FakeVintedClient(listings, details)
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "retry.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )

    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_targets_batch([t1, t2])
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]

        async def record_and_send(deal: object) -> None:
            await db.record_alert(deal)  # type: ignore[arg-type]

        deals1, stats1 = await engine.scan_target(
            t1, dry_run=False, max_detail_checks=2, on_deal=record_and_send
        )
        assert [d.listing.item_id for d in deals1] == ["10"]
        assert stats1.rejection_reasons["detail_fetch_failed"] == 1
        assert stats1.rejection_reasons["detail_budget_exceeded"] == 1
        assert await db.is_seen("laptop_a", "10") is True
        assert await db.is_seen("laptop_a", "11") is False
        assert await db.is_seen("laptop_a", "12") is False

        # Overlapping target t2 must NOT emit duplicate alert for already-alerted item "10"
        deals2, stats2 = await engine.scan_target(t2, dry_run=False, on_deal=record_and_send)
        assert deals2 == []
        assert stats2.rejection_reasons["already_alerted_other_target"] == 1


async def test_calibrate_target_keeps_existing_baseline_when_zero_samples_fetched(
    tmp_path: Path,
) -> None:
    target = TargetSKU(
        id="laptop_empty",
        name="Empty",
        niche="Laptops",
        catalog_id=3580,
        search_query="Empty",
    )
    existing = MarketBaseline(
        target_id="laptop_empty",
        sample_count=10,
        p25_price=300.0,
        median_price=350.0,
        p75_price=400.0,
        min_clean_price=280.0,
        max_clean_price=420.0,
        updated_at="2026-01-01T00:00:00+00:00",
    )
    fake_client = FakeVintedClient([], {})
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "cal.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )
    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_target(target)
        await db.save_baseline(existing)
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]

        result = await engine.calibrate_target(target, pages=1)
        assert result == existing
        stored = await db.get_baseline("laptop_empty")
        assert stored is not None
        assert stored.updated_at == "2026-01-01T00:00:00+00:00"
