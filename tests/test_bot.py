"""Unit tests for Discord embeds, stateless views, CatalogIndex, and bot persistence."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from vinted_sniper.bot.discord_bot import (
    VintedSniperBot,
    _apply_feedback_footer,
    _paginate_lines,
    build_deal_embed,
    build_deal_view,
)
from vinted_sniper.config import DEFAULT_CATALOGS_PATH, DEFAULT_TARGETS_PATH, Settings
from vinted_sniper.core.catalog import EXCLUDE_PRESETS, CatalogIndex
from vinted_sniper.core.models import (
    DealEvaluation,
    Listing,
    ListingDetail,
    MarketBaseline,
    RiskAssessment,
    TargetSKU,
)


def _sample_deal() -> DealEvaluation:
    target = TargetSKU(
        id="laptop_dell_precision",
        name="Dell Precision",
        niche="Mobile Workstations",
        catalog_id=3580,
        search_query="Dell Precision",
        estimated_shipping_eur=6.5,
    )
    listing = Listing(
        item_id="98765",
        title="Dell Precision 5560 RTX A2000",
        url="https://www.vinted.pt/items/98765",
        price=250.0,
        total_price=263.2,
        brand="Dell",
        condition="Very good",
        photo_url="https://images1.vinted.net/test.webp",
    )
    detail = ListingDetail(
        item_id="98765",
        description="Impecavel, bateria ok.",
        seller_name="tech_seller",
        seller_feedback_count=22,
        seller_reputation=0.96,
        seller_has_photo=True,
    )
    baseline = MarketBaseline(
        target_id="laptop_dell_precision",
        sample_count=18,
        p25_price=420.0,
        median_price=490.0,
        p75_price=550.0,
        min_clean_price=390.0,
        max_clean_price=620.0,
        updated_at="2026-12-26T18:00:00+00:00",
    )
    return DealEvaluation(
        target=target,
        listing=listing,
        detail=detail,
        baseline=baseline,
        reference_price=420.0,
        reference_source="p25",
        discount_pct=37.3,
        estimated_net_margin_eur=150.3,
        risk=RiskAssessment(level="low", flags=[]),
    )


def test_build_deal_embed_includes_timestamp_shipping_and_non_inline_seller() -> None:
    embed = build_deal_embed(_sample_deal())
    assert embed.timestamp is not None
    fields = {f.name: f for f in embed.fields}
    assert "6.50 € ship" in (fields["Flip Potential"].value or "")
    assert "Vs Median" in (fields["Flip Potential"].value or "")
    assert fields["Seller"].inline is False
    assert "@tech_seller" in (fields["Seller"].value or "")


async def test_build_deal_view_is_stopped_to_prevent_viewstore_leak() -> None:
    view = build_deal_view("https://www.vinted.pt/items/98765", 42)
    assert view.is_finished() is True
    assert len(view.children) == 3

    voted = build_deal_view("https://www.vinted.pt/items/98765", 42, selected_vote="good")
    assert voted.is_finished() is True
    labels = [getattr(c, "label", "") for c in voted.children]
    assert "Good Deal ✓" in labels


def test_apply_feedback_footer_replaces_existing_vote_cleanly() -> None:
    f1 = _apply_feedback_footer("Vinted Sniper | Target: t1 | Item #1", "good")
    assert f1.endswith("| Reviewed: Good Deal")
    f2 = _apply_feedback_footer(f1, "bad")
    assert f2 == "Vinted Sniper | Target: t1 | Item #1 | Reviewed: False Positive"


def test_paginate_lines_splits_long_lists_with_page_footers() -> None:
    lines = [f"item-{i}" for i in range(25)]
    embeds = _paginate_lines("Targets", lines, per_page=10)
    assert len(embeds) == 3
    assert embeds[0].footer.text == "Page 1/3"
    assert embeds[2].footer.text == "Page 3/3"


def test_catalog_index_searches_real_vinted_catalogs_pt_en_and_id() -> None:
    index = CatalogIndex.from_file(DEFAULT_CATALOGS_PATH)
    assert len(index) > 100
    assert index.get(3580) is not None

    by_id = index.search("3580")
    assert by_id and by_id[0].id == 3580

    by_pt = index.search("portateis")
    assert any(e.id == 3580 for e in by_pt)

    by_en = index.search("laptop")
    assert any(e.id == 3580 for e in by_en)

    assert len(EXCLUDE_PRESETS["laptops"]) > 20


async def test_bot_persists_settings_and_handles_feedback_interaction(tmp_path: Path) -> None:
    settings = Settings(
        discord_token="dummy",
        guild_id=12345,
        alert_channel_id=None,
        db_path=tmp_path / "bot.db",
        targets_path=DEFAULT_TARGETS_PATH,
        catalogs_path=DEFAULT_CATALOGS_PATH,
    )
    bot = VintedSniperBot(settings)
    await bot.db.connect()
    try:
        # Persist and reload settings across restart
        await bot.db.set_setting("alert_channel_id", "999888")
        await bot.db.set_setting("paused", "1")
        await bot.db.set_setting("ping_role_id", "777666")
        await bot.db.set_setting("mute_high_risk", "1")
        await bot._load_persisted_settings()
        assert bot.alert_channel_id == 999888
        assert bot.paused is True
        assert bot.ping_role_id == 777666
        assert bot.mute_high_risk is True

        # Feedback button click edits embed and saves vote
        deal = _sample_deal()
        alert_id = await bot.db.record_alert(deal)
        original_embed = build_deal_embed(deal)
        fake_interaction = SimpleNamespace(
            type=discord.InteractionType.component,
            data={"custom_id": f"sniper:fb:{alert_id}:good"},
            message=SimpleNamespace(embeds=[original_embed]),
            response=SimpleNamespace(
                edit_message=AsyncMock(),
                send_message=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await bot.on_interaction(fake_interaction)  # type: ignore[arg-type]
        fake_interaction.response.edit_message.assert_awaited_once()
        edited_embed = fake_interaction.response.edit_message.call_args.kwargs["embed"]
        assert "Reviewed: Good Deal" in (edited_embed.footer.text or "")
        summary = await bot.db.get_feedback_summary()
        assert summary == {"total": 1, "good": 1, "bad": 0}
    finally:
        await bot.db.close()
