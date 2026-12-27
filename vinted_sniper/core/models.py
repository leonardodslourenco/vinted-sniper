"""Data models for listings, targets, market baselines, and deal evaluations."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Listing:
    """Listing parsed from Vinted /catalog."""

    item_id: str
    title: str
    url: str
    price: float
    total_price: float
    currency: str = "EUR"
    brand: str | None = None
    size: str | None = None
    condition: str | None = None
    photo_url: str | None = None
    is_promoted: bool = False
    favourite_count: int = 0
    seller_id: str | None = None
    is_business: bool = False


@dataclass(frozen=True, slots=True)
class ListingDetail:
    """Extra details parsed from Vinted /items/<id>."""

    item_id: str
    description: str = ""
    brand: str | None = None
    condition: str | None = None
    category: str | None = None
    color: str | None = None
    can_buy: bool = True
    is_reserved: bool = False
    is_hidden: bool = False
    availability: str | None = None
    seller_name: str | None = None
    seller_feedback_count: int | None = None
    seller_reputation: float | None = None  # 0.0 to 1.0 (multiply by 5 for star rating)
    seller_has_photo: bool | None = None
    seller_is_business: bool = False
    parsed_ok: bool = True

    @property
    def seller_stars(self) -> float | None:
        """Convert Vinted 0.0-1.0 reputation score to a 5-star scale."""
        if self.seller_reputation is None:
            return None
        return round(self.seller_reputation * 5.0, 2)


@dataclass(slots=True)
class TargetSKU:
    """Search and pricing rules for a single watched item."""

    id: str
    name: str
    niche: str
    catalog_id: int
    search_query: str
    required_groups: list[list[str]] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    description_exclude_keywords: list[str] = field(default_factory=list)
    allowed_sizes: list[str] = field(default_factory=list)
    allowed_conditions: list[str] = field(default_factory=list)
    min_discount_pct: float = 30.0
    min_net_margin_eur: float = 25.0
    estimated_shipping_eur: float = 5.0
    manual_ref_price: float | None = None
    max_alert_price_eur: float | None = None
    max_query_price: float | None = None
    min_price_eur: float = 5.0
    brand_id: int | None = None
    special_evaluator: str | None = None
    ram_min_gb: int | None = None
    ram_max_eur_per_gb: float | None = None
    verify_mode: str = "verify_first"
    enabled: bool = True

    def validate(self) -> None:
        if not self.id or not self.id.strip():
            raise ValueError("Target id must be non-empty.")
        if not self.name or not self.name.strip():
            raise ValueError(f"Target {self.id}: name must be non-empty.")
        if self.catalog_id <= 0:
            raise ValueError(f"Target {self.id}: catalog_id must be positive.")
        if not math.isfinite(self.min_discount_pct) or not (0.0 <= self.min_discount_pct < 100.0):
            raise ValueError(f"Target {self.id}: min_discount_pct must be in [0, 100).")
        if not math.isfinite(self.min_net_margin_eur) or self.min_net_margin_eur < 0:
            raise ValueError(f"Target {self.id}: min_net_margin_eur must be >= 0.")
        if not math.isfinite(self.estimated_shipping_eur) or self.estimated_shipping_eur < 0:
            raise ValueError(f"Target {self.id}: estimated_shipping_eur must be >= 0.")
        if not math.isfinite(self.min_price_eur) or self.min_price_eur < 0:
            raise ValueError(f"Target {self.id}: min_price_eur must be >= 0.")
        if self.manual_ref_price is not None and (
            not math.isfinite(self.manual_ref_price) or self.manual_ref_price <= 0
        ):
            raise ValueError(f"Target {self.id}: manual_ref_price must be > 0.")
        if self.max_alert_price_eur is not None and (
            not math.isfinite(self.max_alert_price_eur) or self.max_alert_price_eur <= 0
        ):
            raise ValueError(f"Target {self.id}: max_alert_price_eur must be > 0.")
        if self.max_query_price is not None and (
            not math.isfinite(self.max_query_price) or self.max_query_price <= 0
        ):
            raise ValueError(f"Target {self.id}: max_query_price must be > 0.")
        if self.ram_max_eur_per_gb is not None and (
            not math.isfinite(self.ram_max_eur_per_gb) or self.ram_max_eur_per_gb <= 0
        ):
            raise ValueError(f"Target {self.id}: ram_max_eur_per_gb must be > 0.")
        if self.verify_mode not in {"verify_first", "speed_first"}:
            raise ValueError(
                f"Target {self.id}: verify_mode must be 'verify_first' or 'speed_first'."
            )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TargetSKU:
        target = cls(
            id=str(data["id"]).strip(),
            name=str(data["name"]).strip(),
            niche=str(data.get("niche", "General")).strip(),
            catalog_id=int(data["catalog_id"]),
            search_query=str(data.get("search_query", "")).strip(),
            required_groups=[
                [str(term) for term in group] for group in (data.get("required_groups") or [])
            ],
            exclude_keywords=[str(kw) for kw in (data.get("exclude_keywords") or [])],
            description_exclude_keywords=[
                str(kw) for kw in (data.get("description_exclude_keywords") or [])
            ],
            allowed_sizes=[str(sz) for sz in (data.get("allowed_sizes") or [])],
            allowed_conditions=[str(c) for c in (data.get("allowed_conditions") or [])],
            min_discount_pct=float(data.get("min_discount_pct", 30.0)),
            min_net_margin_eur=float(data.get("min_net_margin_eur", 25.0)),
            estimated_shipping_eur=float(data.get("estimated_shipping_eur", 5.0)),
            manual_ref_price=(
                float(data["manual_ref_price"])
                if data.get("manual_ref_price") is not None
                else None
            ),
            max_alert_price_eur=(
                float(data["max_alert_price_eur"])
                if data.get("max_alert_price_eur") is not None
                else None
            ),
            max_query_price=(
                float(data["max_query_price"]) if data.get("max_query_price") is not None else None
            ),
            min_price_eur=float(data.get("min_price_eur", 5.0)),
            brand_id=int(data["brand_id"]) if data.get("brand_id") is not None else None,
            special_evaluator=data.get("special_evaluator"),
            ram_min_gb=int(data["ram_min_gb"]) if data.get("ram_min_gb") is not None else None,
            ram_max_eur_per_gb=(
                float(data["ram_max_eur_per_gb"])
                if data.get("ram_max_eur_per_gb") is not None
                else None
            ),
            verify_mode=str(data.get("verify_mode", "verify_first")),
            enabled=bool(data.get("enabled", True)),
        )
        target.validate()
        return target

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "niche": self.niche,
            "catalog_id": self.catalog_id,
            "search_query": self.search_query,
            "required_groups": self.required_groups,
            "exclude_keywords": self.exclude_keywords,
            "description_exclude_keywords": self.description_exclude_keywords,
            "allowed_sizes": self.allowed_sizes,
            "allowed_conditions": self.allowed_conditions,
            "min_discount_pct": self.min_discount_pct,
            "min_net_margin_eur": self.min_net_margin_eur,
            "estimated_shipping_eur": self.estimated_shipping_eur,
            "manual_ref_price": self.manual_ref_price,
            "max_alert_price_eur": self.max_alert_price_eur,
            "max_query_price": self.max_query_price,
            "min_price_eur": self.min_price_eur,
            "brand_id": self.brand_id,
            "special_evaluator": self.special_evaluator,
            "ram_min_gb": self.ram_min_gb,
            "ram_max_eur_per_gb": self.ram_max_eur_per_gb,
            "verify_mode": self.verify_mode,
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class MarketBaseline:
    """Price distribution percentiles built from clean Vinted samples."""

    target_id: str
    sample_count: int
    p25_price: float
    median_price: float
    p75_price: float
    min_clean_price: float
    max_clean_price: float
    updated_at: str


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    """Seller and listing risk flags."""

    level: str  # "low", "medium", "high"
    flags: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DealEvaluation:
    """Result for a listing that cleared discount and margin thresholds."""

    target: TargetSKU
    listing: Listing
    detail: ListingDetail | None
    baseline: MarketBaseline | None
    reference_price: float
    reference_source: str  # "manual", "p25", "ram_eur_per_gb"
    discount_pct: float
    estimated_net_margin_eur: float
    risk: RiskAssessment
    extra_metrics: dict[str, Any] = field(default_factory=dict)
