"""Unit tests for P25/Median baseline computation, flip margin, and risk scoring."""

from __future__ import annotations

import pytest

from vinted_sniper.core.models import Listing, ListingDetail, TargetSKU
from vinted_sniper.core.pricing import (
    assess_risk,
    compute_market_baseline,
    evaluate_deal,
    trim_outliers_iqr,
)


def _target(**overrides: object) -> TargetSKU:
    base = {
        "id": "gpu_rtx_3060",
        "name": "NVIDIA RTX 3060",
        "niche": "Hardware PC",
        "catalog_id": 3602,
        "search_query": "RTX 3060",
        "min_discount_pct": 30.0,
        "min_net_margin_eur": 30.0,
        "estimated_shipping_eur": 5.0,
    }
    base.update(overrides)
    return TargetSKU.from_dict(base)


def _listing(price: float, total_price: float, *, promoted: bool = False) -> Listing:
    return Listing(
        item_id="100",
        title="RTX 3060 12GB",
        url="https://www.vinted.pt/items/100",
        price=price,
        total_price=total_price,
        condition="New with tags",
        is_promoted=promoted,
    )


def test_compute_market_baseline_trims_iqr_outliers() -> None:
    # Include 2 extreme outliers (1€ troll and 999€ overpriced) among realistic 190-240€ listings
    prices = [1.0, 190.0, 195.0, 200.0, 205.0, 210.0, 215.0, 220.0, 225.0, 230.0, 240.0, 999.0]
    baseline = compute_market_baseline("gpu_rtx_3060", prices, min_samples=8)
    assert baseline is not None
    assert baseline.sample_count == 10
    assert baseline.min_clean_price == 190.0
    assert baseline.max_clean_price == 240.0
    assert 200.0 <= baseline.p25_price <= 205.0
    assert baseline.median_price == 212.5


def test_compute_market_baseline_returns_none_when_too_few_samples() -> None:
    assert compute_market_baseline("gpu_rtx_3060", [200.0, 210.0, 220.0], min_samples=8) is None


def test_evaluate_deal_enforces_both_discount_and_net_margin() -> None:
    target = _target(min_discount_pct=30.0, min_net_margin_eur=30.0, estimated_shipping_eur=5.0)
    baseline = compute_market_baseline(
        target.id, [200.0, 200.0, 205.0, 210.0, 215.0, 220.0, 225.0, 230.0]
    )
    assert baseline is not None  # P25 ~ 203.75€

    # 130€ total vs ~203.75€ P25 -> ~36.2% discount and ~68.75€ net margin -> PASS
    deal = evaluate_deal(target, _listing(123.0, 130.0), baseline=baseline)
    assert deal is not None
    assert deal.discount_pct >= 30.0
    assert deal.estimated_net_margin_eur >= 30.0
    assert deal.reference_source == "p25"

    # 165€ total -> ~19% discount -> REJECT
    assert evaluate_deal(target, _listing(157.0, 165.0), baseline=baseline) is None


def test_evaluate_deal_respects_manual_ref_price_override() -> None:
    target = _target(manual_ref_price=220.0, min_discount_pct=30.0, min_net_margin_eur=40.0)
    deal = evaluate_deal(target, _listing(140.0, 148.0), baseline=None)
    assert deal is not None
    assert deal.reference_source == "manual"
    assert deal.reference_price == 220.0
    assert deal.estimated_net_margin_eur == 67.0


def test_assess_risk_flags_scam_and_counterfeit_patterns() -> None:
    fashion_target = _target(niche="Fashion & Sneakers")
    detail = ListingDetail(
        item_id="100",
        seller_feedback_count=0,
        seller_reputation=0.0,
        seller_has_photo=False,
        condition="NewCondition",
    )
    risk = assess_risk(_listing(65.0, 69.0, promoted=True), detail, fashion_target)
    assert risk.level == "high"
    assert any("0 reviews" in f for f in risk.flags)
    assert any("Counterfeit risk" in f for f in risk.flags)
    assert any("no profile photo" in f.lower() for f in risk.flags)


def test_trim_outliers_iqr_handles_zero_iqr_and_non_finite() -> None:
    prices = [1.0, 200.0, 200.0, 200.0, 200.0, 200.0, 200.0, 9999.0, float("nan"), float("inf")]
    trimmed = trim_outliers_iqr(prices)
    assert trimmed == [200.0] * 6


def test_target_sku_rejects_nan_and_inf() -> None:
    with pytest.raises(ValueError):
        _target(min_discount_pct=float("nan"))
    with pytest.raises(ValueError):
        _target(manual_ref_price=float("inf"))
    with pytest.raises(ValueError):
        _target(max_alert_price_eur=-10.0)


def test_evaluate_deal_respects_max_alert_price_cap() -> None:
    target = _target(
        manual_ref_price=500.0,
        min_discount_pct=15.0,
        min_net_margin_eur=30.0,
        max_alert_price_eur=340.0,
    )
    # 360€ total is -28% off 500€ but exceeds personal 340€ cap -> REJECT
    assert evaluate_deal(target, _listing(342.0, 360.0), baseline=None) is None
    # 315€ total is -37% off 500€ and within 340€ cap -> PASS
    deal = evaluate_deal(target, _listing(300.0, 315.0), baseline=None)
    assert deal is not None
    assert deal.listing.total_price == 315.0


def test_assess_risk_recognizes_spanish_and_italian_new_condition() -> None:
    fashion_target = _target(niche="Fashion")
    detail = ListingDetail(
        item_id="101",
        seller_feedback_count=0,
        seller_reputation=0.0,
        condition="Nuevo con etiquetas",
    )
    risk = assess_risk(_listing(50.0, 55.0), detail, fashion_target)
    assert risk.level == "high"
    assert any("Counterfeit risk" in f for f in risk.flags)
