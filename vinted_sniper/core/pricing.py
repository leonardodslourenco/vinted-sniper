"""Market baseline math (P25/median), margin calculation, and seller risk flags."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from vinted_sniper.core.models import (
    DealEvaluation,
    Listing,
    ListingDetail,
    MarketBaseline,
    RiskAssessment,
    TargetSKU,
)

DEFAULT_MIN_BASELINE_SAMPLES = 8


def percentile(sorted_values: list[float], p: float) -> float:
    """Compute linear-interpolated percentile `p` (0..100) on a non-empty sorted list."""
    if not sorted_values:
        raise ValueError("Cannot compute percentile of an empty list.")
    if not (0.0 <= p <= 100.0):
        raise ValueError(f"Percentile p must be in [0, 100], got {p}")
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    pos = (p / 100.0) * (n - 1)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


def trim_outliers_iqr(prices: list[float]) -> list[float]:
    """Remove extreme low/high outliers using Tukey IQR fences (1.5 * IQR)."""
    clean = sorted(p for p in prices if math.isfinite(p) and p > 0)
    if len(clean) < 6:
        return clean

    q1 = percentile(clean, 25.0)
    q3 = percentile(clean, 75.0)
    iqr = q3 - q1
    if iqr <= 0:
        # Many identical prices: still trim extreme trolls far from the cluster.
        low_fence = max(0.01, q1 * 0.5)
        high_fence = q3 * 2.0
    else:
        low_fence = max(0.01, q1 - 1.5 * iqr)
        high_fence = q3 + 1.5 * iqr

    return [p for p in clean if low_fence <= p <= high_fence]


def compute_market_baseline(
    target_id: str,
    raw_total_prices: list[float],
    *,
    min_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
) -> MarketBaseline | None:
    """Build P25/median/P75 percentiles from clean total_price samples."""
    trimmed = trim_outliers_iqr(raw_total_prices)
    if len(trimmed) < min_samples:
        return None

    return MarketBaseline(
        target_id=target_id,
        sample_count=len(trimmed),
        p25_price=round(percentile(trimmed, 25.0), 2),
        median_price=round(percentile(trimmed, 50.0), 2),
        p75_price=round(percentile(trimmed, 75.0), 2),
        min_clean_price=round(trimmed[0], 2),
        max_clean_price=round(trimmed[-1], 2),
        updated_at=datetime.now(UTC).isoformat(),
    )


def assess_risk(
    listing: Listing,
    detail: ListingDetail | None,
    target: TargetSKU,
) -> RiskAssessment:
    """Evaluate seller credibility and scam/counterfeit risk flags."""
    flags: list[str] = []
    high_risk = False

    if listing.is_promoted:
        flags.append("Promoted listing")

    if detail is not None:
        fc = detail.seller_feedback_count
        rep = detail.seller_reputation
        stars = detail.seller_stars

        if fc is not None:
            if fc == 0:
                flags.append("New seller (0 reviews)")
                if listing.total_price >= 60.0:
                    high_risk = True
            elif fc < 3:
                flags.append(f"Low seller feedback ({fc} reviews)")

        if rep is not None and fc and fc > 0:
            if rep < 0.80:
                flags.append(f"Poor seller rating ({stars:.1f}/5)")
                high_risk = True
            elif rep < 0.88:
                flags.append(f"Below-average rating ({stars:.1f}/5)")

        if detail.seller_has_photo is False and listing.total_price >= 40.0:
            flags.append("Seller has no profile photo")

        # Common fake-item pattern on Vinted fashion listings
        is_fashion = "fashion" in target.niche.lower() or "sneaker" in target.niche.lower()
        cond_text = (detail.condition or listing.condition or "").lower()
        is_new_cond = any(
            tok in cond_text for tok in ("new", "novo", "neuf", "nuevo", "nuovo", "neu")
        )
        if is_fashion and fc == 0 and is_new_cond and listing.total_price >= 45.0:
            flags.append("Counterfeit risk (0-review seller on brand-new item)")
            high_risk = True

    if high_risk:
        level = "high"
    elif flags:
        level = "medium"
    else:
        level = "low"

    return RiskAssessment(level=level, flags=flags)


def resolve_reference_price(
    target: TargetSKU,
    baseline: MarketBaseline | None,
) -> tuple[float, str] | None:
    """Resolve the active reference market price and its source ('manual' or 'p25')."""
    if target.manual_ref_price is not None and target.manual_ref_price > 0:
        return target.manual_ref_price, "manual"
    if baseline is not None and baseline.p25_price > 0:
        return baseline.p25_price, "p25"
    return None


def evaluate_deal(
    target: TargetSKU,
    listing: Listing,
    *,
    baseline: MarketBaseline | None,
    detail: ListingDetail | None = None,
    extra_metrics: dict[str, Any] | None = None,
) -> DealEvaluation | None:
    """Evaluate whether a listing meets flip discount & net margin thresholds."""
    resolved = resolve_reference_price(target, baseline)
    if resolved is None:
        return None
    ref_price, ref_source = resolved

    if target.max_alert_price_eur is not None and listing.total_price > target.max_alert_price_eur:
        return None

    discount_pct = round(((ref_price - listing.total_price) / ref_price) * 100.0, 1)
    estimated_net_margin = round(
        ref_price - (listing.total_price + target.estimated_shipping_eur), 2
    )

    if discount_pct < target.min_discount_pct:
        return None
    if estimated_net_margin < target.min_net_margin_eur:
        return None

    risk = assess_risk(listing, detail, target)
    return DealEvaluation(
        target=target,
        listing=listing,
        detail=detail,
        baseline=baseline,
        reference_price=round(ref_price, 2),
        reference_source=ref_source,
        discount_pct=discount_pct,
        estimated_net_margin_eur=estimated_net_margin,
        risk=risk,
        extra_metrics=dict(extra_metrics or {}),
    )
