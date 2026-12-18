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
        brand=brand,
        size=size,
        condition=condition,
    )


def test_pilot_targets_valid_against_vinted_catalogs() -> None:
    targets = load_targets_from_file(DEFAULT_TARGETS_PATH)
    assert len(targets) == 8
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


@pytest.mark.parametrize(
    "title",
    [
        "Nintendo Switch OLED avariada para peças",
        "Nintendo Switch OLED boîte vide OVP",
        "Nintendo Switch OLED caja vacía solo caja",
        "Nintendo Switch OLED defekt für Bastler",
        "Nintendo Switch OLED não comprar reservado para Joao",
        "Capa protetora para Nintendo Switch OLED",
        "Nintendo Switch Lite azul",
    ],
)
def test_stage1_rejects_noise_defects_and_wrong_models(title: str) -> None:
    targets = {t.id: t for t in load_targets_from_file(DEFAULT_TARGETS_PATH)}
    res = filter_listing_stage1(_listing(title, price=120.0), targets["console_switch_oled"])
    assert res.passed is False


def test_stage1_accepts_clean_console_and_avoids_substring_false_positives() -> None:
    targets = {t.id: t for t in load_targets_from_file(DEFAULT_TARGETS_PATH)}
    res = filter_listing_stage1(
        _listing("Nintendo Switch OLED Branca Novp Completa", price=140.0),
        targets["console_switch_oled"],
    )
    assert res.passed is True


def test_stage1_jacket_liquid_sizes_and_replica_rejection() -> None:
    targets = {t.id: t for t in load_targets_from_file(DEFAULT_TARGETS_PATH)}
    barbour = targets["jacket_barbour_bedale"]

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
    targets = {t.id: t for t in load_targets_from_file(DEFAULT_TARGETS_PATH)}
    xm5 = targets["audio_sony_xm5"]

    assert filter_listing_stage1(_listing("Sony WH-1000XM5 Black", price=120.0), xm5).passed is True
    assert filter_listing_stage1(_listing("Sony WF-1000XM5 earbuds", price=120.0), xm5).passed is False


def test_stage2_rejects_hidden_defect_in_description_but_allows_shipping_box() -> None:
    targets = {t.id: t for t in load_targets_from_file(DEFAULT_TARGETS_PATH)}
    switch = targets["console_switch_oled"]

    clean_detail = ListingDetail(
        item_id="1",
        description="Usada pouco tempo, envio noutra caixa bem embalada.",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(clean_detail, switch).passed is True

    broken_detail = ListingDetail(
        item_id="2",
        description="Tem o ecrã partido e não liga, vendo para peças.",
        can_buy=True,
        is_reserved=False,
    )
    assert filter_listing_stage2(broken_detail, switch).passed is False

    reserved_detail = ListingDetail(
        item_id="3",
        description="Impecável",
        can_buy=True,
        is_reserved=True,
    )
    assert filter_listing_stage2(reserved_detail, switch).passed is False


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
