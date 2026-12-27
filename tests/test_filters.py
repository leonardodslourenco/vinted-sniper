"""Unit tests for multilingual title/description filters, targets, sizes, and RAM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vinted_sniper.config import DEFAULT_CATALOGS_PATH, DEFAULT_TARGETS_PATH
from vinted_sniper.core.filters import (
    filter_listing_stage1,
    filter_listing_stage2,
    normalize_size_token,
)
from vinted_sniper.core.models import Listing, ListingDetail, TargetSKU
from vinted_sniper.engine.pipeline import load_targets_from_file


def _listing(
    title: str,
    *,
    price: float = 100.0,
    total_price: float | None = None,
    currency: str = "EUR",
    brand: str | None = None,
    size: str | None = None,
    condition: str | None = "Very good",
) -> Listing:
    return Listing(
        item_id="1",
        title=title,
        url="https://www.vinted.pt/items/1",
        price=price,
        total_price=total_price if total_price is not None else round(price * 1.05, 2),
        currency=currency,
        brand=brand,
        size=size,
        condition=condition,
    )


def _switch_target() -> TargetSKU:
    return TargetSKU(
        id="console_switch_oled",
        name="Nintendo Switch OLED",
        niche="Consoles",
        catalog_id=3620,
        search_query="Nintendo Switch OLED",
        required_groups=[["switch"], ["oled"]],
        exclude_keywords=["lite", "capa", "estojo", "pelicula", "comando"],
        min_price_eur=80.0,
    )


def _jacket_target() -> TargetSKU:
    return TargetSKU(
        id="jacket_barbour_bedale",
        name="Barbour Bedale",
        niche="Fashion",
        catalog_id=1206,
        search_query="Barbour Bedale",
        required_groups=[["barbour"], ["bedale"]],
        allowed_sizes=["m", "l", "xl", "38", "40", "42"],
        min_price_eur=40.0,
    )


def _audio_target() -> TargetSKU:
    return TargetSKU(
        id="audio_sony_xm5",
        name="Sony WH-1000XM5",
        niche="Audio",
        catalog_id=3650,
        search_query="Sony WH-1000XM5",
        required_groups=[["sony"], ["xm5", "1000xm5"]],
        exclude_keywords=["wf-1000xm5", "wf1000xm5", "earbuds", "almofadas"],
        min_price_eur=60.0,
    )


def _laptop_target() -> TargetSKU:
    return TargetSKU(
        id="laptop_dell_precision",
        name="Dell Precision",
        niche="Mobile Workstations",
        catalog_id=3580,
        search_query="Dell Precision",
        required_groups=[["dell"], ["precision"]],
        exclude_keywords=["carregador", "mochila", "capa"],
        description_exclude_keywords=["sem disco rigido", "bateria inchada"],
        min_price_eur=70.0,
    )


def test_pilot_targets_valid_against_vinted_catalogs() -> None:
    targets = load_targets_from_file(DEFAULT_TARGETS_PATH)
    assert len(targets) >= 1
    with Path(DEFAULT_CATALOGS_PATH).open("r", encoding="utf-8") as fh:
        valid_ids = {int(c["id"]) for c in json.load(fh)}
    for target in targets:
        assert target.catalog_id in valid_ids


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("42", "42"),
        ("EU 42.5", "42.5"),
        ("42,5", "42.5"),
        ("43 1/2", "43.5"),
        ("M / 38 / 10", "m"),
        ("2XL", "xxl"),
    ],
)
def test_normalize_size_token(raw: str, expected: str) -> None:
    assert normalize_size_token(raw) == expected


def test_shoe_target_prefers_shoe_size_over_single_letter() -> None:
    sneaker = TargetSKU(
        id="nike_dunk",
        name="Nike Dunk",
        niche="Sneakers",
        catalog_id=1242,
        search_query="Nike Dunk",
        required_groups=[["nike"], ["dunk"]],
        allowed_sizes=["41", "42", "43"],
        min_price_eur=30.0,
    )
    res = filter_listing_stage1(_listing("Nike Dunk Low M 42", price=50.0, size=None), sneaker)
    assert res.passed is True


@pytest.mark.parametrize(
    "title",
    [
        "Nintendo Switch OLED avariada para peças",
        "Nintendo Switch OLED boîte vide OVP",
        "Nintendo Switch OLED caja vacía solo caja",
        "Nintendo Switch OLED defekt für Bastler",
        "Nintendo Switch OLED não comprar reservado para Joao",
        "Nintendo Switch OLED ne s'allume pas",
        "Nintendo Switch OLED don't buy reserved",
        "Nintendo Switch OLED nur OVP",
        "Capa protetora para Nintendo Switch OLED",
        "Nintendo Switch Lite azul",
    ],
)
def test_stage1_rejects_noise_defects_and_wrong_models(title: str) -> None:
    res = filter_listing_stage1(_listing(title, price=120.0), _switch_target())
    assert res.passed is False


@pytest.mark.parametrize(
    "title",
    [
        "Nintendo Switch OLED Branca Novp Completa",
        "Nintendo Switch OLED sem defeito",
        "Nintendo Switch OLED mit OVP",
        "Nintendo Switch OLED no dead pixels",
    ],
)
def test_stage1_accepts_clean_listings_and_avoids_false_positives(title: str) -> None:
    res = filter_listing_stage1(_listing(title, price=140.0), _switch_target())
    assert res.passed is True


def test_stage1_allows_iso_keyboard_layout_on_laptops() -> None:
    res = filter_listing_stage1(
        _listing("Dell Precision 5560 teclado ISO PT sem avaria", price=300.0),
        _laptop_target(),
    )
    assert res.passed is True


def test_stage1_rejects_non_eur_currency() -> None:
    res = filter_listing_stage1(
        _listing("Dell Precision 5560 RTX", price=300.0, currency="PLN"),
        _laptop_target(),
    )
    assert res.passed is False
    assert res.reason == "currency_not_eur"


def test_stage1_jacket_liquid_sizes_and_replica_rejection() -> None:
    barbour = _jacket_target()

    assert (
        filter_listing_stage1(_listing("Barbour Bedale Wax Jacket", price=75.0, size="L"), barbour).passed
        is True
    )
    assert (
        filter_listing_stage1(_listing("Barbour Bedale Wax Jacket", price=75.0, size="40"), barbour).passed
        is True
    )
    assert (
        filter_listing_stage1(_listing("Barbour Bedale Wax Jacket", price=75.0, size="XS"), barbour).passed
        is False
    )
    assert (
        filter_listing_stage1(_listing("Barbour Bedale 1:1 pandabuy", price=75.0, size="L"), barbour).passed
        is False
    )


def test_stage1_audio_excludes_earbuds_variant() -> None:
    xm5 = _audio_target()

    assert filter_listing_stage1(_listing("Sony WH-1000XM5 Black", price=120.0), xm5).passed is True
    assert filter_listing_stage1(_listing("Sony WF-1000XM5 earbuds", price=120.0), xm5).passed is False


def test_stage2_rejects_hidden_defects_locks_out_of_stock_and_parse_failure() -> None:
    laptop = _laptop_target()

    clean_detail = ListingDetail(
        item_id="1",
        description="Usado pouco tempo, sem defeito, envio noutra caixa com mochila e carregador.",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(clean_detail, laptop).passed is True

    broken_detail = ListingDetail(
        item_id="2",
        description="Tem o ecrã partido e não liga, vendo para peças.",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(broken_detail, laptop).passed is False

    bios_locked_detail = ListingDetail(
        item_id="3",
        description="Excelente estado estético mas BIOS locked e não carrega.",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(bios_locked_detail, laptop).passed is False

    custom_desc_exclude = ListingDetail(
        item_id="4",
        description="Portátil a funcionar, bateria inchada.",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(custom_desc_exclude, laptop).passed is False

    oos_uri_detail = ListingDetail(
        item_id="5",
        description="Impecável",
        availability="https://schema.org/OutOfStock",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(oos_uri_detail, laptop).passed is False
    assert filter_listing_stage2(oos_uri_detail, laptop).reason == "out_of_stock"

    unparsed_detail = ListingDetail(item_id="6", parsed_ok=False)
    assert filter_listing_stage2(unparsed_detail, laptop).passed is False
    assert filter_listing_stage2(unparsed_detail, laptop).reason == "detail_parse_failed"

    reserved_detail = ListingDetail(
        item_id="7",
        description="Impecável",
        can_buy=True,
        is_reserved=True,
    )
    assert filter_listing_stage2(reserved_detail, laptop).passed is False


def test_stage2_rejects_used_condition_for_new_only_target() -> None:
    new_only = TargetSKU(
        id="new_only_item",
        name="New Only",
        niche="Tech",
        catalog_id=3580,
        search_query="Dell",
        allowed_conditions=["new_with_tags"],
    )
    detail = ListingDetail(
        item_id="9",
        description="Impecável",
        condition="https://schema.org/UsedCondition",
        can_buy=True,
    )
    assert filter_listing_stage2(detail, new_only).passed is False


def test_ram_evaluator_calibration_vs_snipe_mode() -> None:
    ram_target = TargetSKU(
        id="ram_test",
        name="DDR4 SO-DIMM",
        niche="Hardware PC",
        catalog_id=3603,
        search_query="DDR4",
        required_groups=[["ddr4", "pc4"]],
        special_evaluator="ram_ddr4_sodimm",
        ram_min_gb=16,
        ram_max_eur_per_gb=1.5,
    )
    expensive = _listing("Kit 2x8Go DDR4 SO-DIMM PC portable", price=40.0, total_price=42.0)
    assert filter_listing_stage1(expensive, ram_target, for_calibration=True).passed is True
    assert filter_listing_stage1(expensive, ram_target, for_calibration=False).passed is False

    cheap = _listing("Kit 2x8Go DDR4 SO-DIMM PC portable", price=18.0, total_price=19.2)
    res = filter_listing_stage1(cheap, ram_target, for_calibration=False)
    assert res.passed is True
    assert res.extra_metrics["capacity_gb"] == 16
    assert res.extra_metrics["eur_per_gb"] == 1.2
    assert res.extra_metrics["sodimm_confirmed"] is True
