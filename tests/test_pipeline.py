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
        self.catalog_calls: list[dict[str, object]] = []
        self.detail_fetches: list[str] = []

    async def search_catalog(self, **kwargs: object) -> list[Listing]:
        self.catalog_calls.append(dict(kwargs))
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


async def test_shared_catalog_fanout_uses_single_request_and_caches_detail(
    tmp_path: Path,
) -> None:
    t1 = TargetSKU(
        id="laptop_nitro",
        name="Nitro",
        niche="Laptops",
        catalog_id=3580,
        search_query="Acer Nitro",
        required_groups=[["nitro"]],
        min_discount_pct=30.0,
        min_net_margin_eur=30.0,
        min_price_eur=70.0,
        manual_ref_price=450.0,
    )
    t2 = TargetSKU(
        id="laptop_tuf",
        name="TUF",
        niche="Laptops",
        catalog_id=3580,
        search_query="ASUS TUF",
        required_groups=[["tuf"]],
        min_discount_pct=30.0,
        min_net_margin_eur=30.0,
        min_price_eur=80.0,
        manual_ref_price=500.0,
    )
    listings = [
        Listing(
            item_id="501",
            title="Acer Nitro 5 RTX 3050",
            url="https://www.vinted.pt/items/501",
            price=220.0,
            total_price=231.0,
        ),
        Listing(
            item_id="502",
            title="ASUS TUF Gaming F15",
            url="https://www.vinted.pt/items/502",
            price=250.0,
            total_price=263.0,
        ),
        Listing(
            item_id="503",
            title="ASUS TUF Gaming A15 near miss",
            url="https://www.vinted.pt/items/503",
            price=400.0,
            total_price=420.0,
        ),
    ]
    details = {
        "501": ListingDetail(item_id="501", description="Impecavel", can_buy=True),
        "502": ListingDetail(item_id="502", description="Como novo", can_buy=True),
    }

    fake_client = FakeVintedClient(listings, details)
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "fanout.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )

    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_targets_batch([t1, t2])
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]

        outputs = await engine.scan_all_enabled(dry_run=False)
        # Only 1 shared /catalog poll for both catalog_id=3580 targets!
        assert len(fake_client.catalog_calls) == 1
        assert fake_client.catalog_calls[0]["search_query"] == ""
        assert fake_client.catalog_calls[0]["catalog_id"] == 3580
        assert fake_client.catalog_calls[0]["price_from"] == 70.0

        by_tid = {stats.target_id: (deals, stats) for deals, stats in outputs}
        assert [d.listing.item_id for d in by_tid["laptop_nitro"][0]] == ["501"]
        assert [d.listing.item_id for d in by_tid["laptop_tuf"][0]] == ["502"]
        assert len(by_tid["laptop_tuf"][1].near_misses) == 1
        assert by_tid["laptop_tuf"][1].near_misses[0].item_id == "503"


async def test_phase2_prioritizes_highest_margin_non_promoted_candidates(tmp_path: Path) -> None:
    target = TargetSKU(
        id="laptop_prio",
        name="Priority Test",
        niche="Laptops",
        catalog_id=3580,
        search_query="Nitro",
        required_groups=[["nitro"]],
        min_discount_pct=20.0,
        min_net_margin_eur=30.0,
        manual_ref_price=500.0,
    )
    listings = [
        # Promoted, decent margin
        Listing(
            item_id="p1",
            title="Acer Nitro promoted",
            url="https://www.vinted.pt/items/p1",
            price=250.0,
            total_price=260.0,
            is_promoted=True,
        ),
        # Non-promoted, moderate margin
        Listing(
            item_id="m1",
            title="Acer Nitro medium",
            url="https://www.vinted.pt/items/m1",
            price=300.0,
            total_price=315.0,
            is_promoted=False,
        ),
        # Non-promoted, HUGE margin (listed last!)
        Listing(
            item_id="best",
            title="Acer Nitro huge snipe",
            url="https://www.vinted.pt/items/best",
            price=150.0,
            total_price=158.0,
            is_promoted=False,
        ),
    ]
    details = {
        "best": ListingDetail(item_id="best", description="Funciona bem", can_buy=True),
        "m1": ListingDetail(item_id="m1", description="Funciona bem", can_buy=True),
        "p1": ListingDetail(item_id="p1", description="Funciona bem", can_buy=True),
    }

    fake_client = FakeVintedClient(listings, details)
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "prio.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )

    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_target(target)
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]

        deals, stats = await engine.scan_target(target, dry_run=False, max_detail_checks=1)
        # Budget=1 must pick "best" (highest non-promoted margin), not "p1" or "m1"!
        assert fake_client.detail_fetches == ["best"]
        assert [d.listing.item_id for d in deals] == ["best"]
        assert stats.rejection_reasons["detail_budget_exceeded"] == 2


async def test_local_sqlite_baseline_refresh_avoids_extra_http_call(tmp_path: Path) -> None:
    target = TargetSKU(
        id="laptop_local_bl",
        name="Local BL",
        niche="Laptops",
        catalog_id=3580,
        search_query="Local",
        required_groups=[["local"]],
    )
    stale_bl = MarketBaseline(
        target_id="laptop_local_bl",
        sample_count=20,
        p25_price=300.0,
        median_price=350.0,
        p75_price=400.0,
        min_clean_price=280.0,
        max_clean_price=420.0,
        updated_at="2020-01-01T00:00:00+00:00",
    )
    fake_client = FakeVintedClient([], {})
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "local_bl.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )
    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_target(target)
        await db.save_baseline(stale_bl)
        samples = [(str(i), 300.0 + i * 2.0, 315.0 + i * 2.0) for i in range(25)]
        await db.record_price_samples(target.id, samples)
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]

        refreshed, reusable = await engine._ensure_fresh_baseline(target, stale_bl)
        assert refreshed is not None
        assert reusable is None
        assert len(fake_client.catalog_calls) == 0
        assert refreshed.updated_at != stale_bl.updated_at


async def test_target_without_required_groups_keeps_standalone_search_query(
    tmp_path: Path,
) -> None:
    grouped_a = TargetSKU(
        id="laptop_a",
        name="Laptop A",
        niche="Laptops",
        catalog_id=3580,
        search_query="Nitro",
        required_groups=[["nitro"]],
        manual_ref_price=400.0,
    )
    grouped_b = TargetSKU(
        id="laptop_b",
        name="Laptop B",
        niche="Laptops",
        catalog_id=3580,
        search_query="TUF",
        required_groups=[["tuf"]],
        manual_ref_price=400.0,
    )
    # Custom target with search_query but NO required_groups must NOT be collapsed into search_query=""
    custom_no_req = TargetSKU(
        id="custom_thinkpad",
        name="ThinkPad",
        niche="Custom",
        catalog_id=3580,
        search_query="ThinkPad X1",
        required_groups=[],
        manual_ref_price=400.0,
    )
    fake_client = FakeVintedClient([], {})
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "standalone.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )
    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_targets_batch([grouped_a, grouped_b, custom_no_req])
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]
        await engine.scan_all_enabled(dry_run=True)

        queries = [c["search_query"] for c in fake_client.catalog_calls]
        assert "" in queries
        assert "ThinkPad X1" in queries
        assert len(queries) == 2


async def test_stage2_rejected_item_is_excluded_from_price_samples(tmp_path: Path) -> None:
    target = TargetSKU(
        id="laptop_clean_samples",
        name="Clean Samples",
        niche="Laptops",
        catalog_id=3580,
        search_query="Nitro",
        required_groups=[["nitro"]],
        min_discount_pct=20.0,
        min_net_margin_eur=30.0,
        manual_ref_price=500.0,
    )
    listings = [
        Listing(
            item_id="broken1",
            title="Acer Nitro 5 RTX 3050",
            url="https://www.vinted.pt/items/broken1",
            price=180.0,
            total_price=190.0,
        ),
        Listing(
            item_id="normal1",
            title="Acer Nitro 5 RTX 3050 normal",
            url="https://www.vinted.pt/items/normal1",
            price=450.0,
            total_price=473.0,
        ),
    ]
    details = {
        "broken1": ListingDetail(
            item_id="broken1", description="BIOS locked, não liga para peças", can_buy=True
        )
    }
    fake_client = FakeVintedClient(listings, details)
    settings = Settings(
        discord_token=None,
        guild_id=None,
        alert_channel_id=None,
        db_path=tmp_path / "clean_samples.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )
    async with SniperDatabase(settings.db_path) as db:
        await db.upsert_target(target)
        engine = SniperEngine(client=fake_client, db=db, settings=settings)  # type: ignore[arg-type]
        await engine.scan_target(target, dry_run=False)
        samples = await db.get_recent_sample_prices(target.id)
        assert samples == [473.0]
