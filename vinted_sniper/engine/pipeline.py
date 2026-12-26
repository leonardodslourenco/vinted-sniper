"""Two-stage verify-first scanning pipeline and baseline calibration."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from vinted_sniper.config import Settings
from vinted_sniper.core.filters import filter_listing_stage1, filter_listing_stage2
from vinted_sniper.core.models import DealEvaluation, Listing, MarketBaseline, TargetSKU
from vinted_sniper.core.pricing import (
    DEFAULT_MIN_BASELINE_SAMPLES,
    compute_market_baseline,
    evaluate_deal,
)
from vinted_sniper.scraper.client import VintedClient
from vinted_sniper.storage.database import SniperDatabase

logger = logging.getLogger(__name__)

DealCallback = Callable[[DealEvaluation], Awaitable[None]]


def load_targets_from_file(path: Path) -> list[TargetSKU]:
    """Load and validate TargetSKU definitions from a JSON file."""
    with path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, list):
        raise ValueError(f"Targets file {path} must contain a JSON array.")
    targets: list[TargetSKU] = []
    seen_ids: set[str] = set()
    for entry in raw:
        target = TargetSKU.from_dict(entry)
        if target.id in seen_ids:
            raise ValueError(f"Duplicate target id in {path}: {target.id}")
        seen_ids.add(target.id)
        targets.append(target)
    return targets


@dataclass(slots=True)
class ScanStats:
    """Counters for a single target scan."""

    target_id: str
    fetched: int = 0
    new_items: int = 0
    stage1_passed: int = 0
    price_candidates: int = 0
    stage2_verified: int = 0
    deals_triggered: int = 0
    rejection_reasons: Counter[str] = field(default_factory=Counter)


class SniperEngine:
    """Runs baseline calibration and 2-stage scans across configured targets."""

    def __init__(
        self,
        *,
        client: VintedClient,
        db: SniperDatabase,
        settings: Settings,
    ) -> None:
        self.client = client
        self.db = db
        self.settings = settings
        self._calibration_retry_after: dict[str, float] = {}
        self._calibration_backoff_s: float = 1800.0

    async def initialize(self) -> int:
        """Seed default targets into SQLite if none are configured yet."""
        if not self.settings.targets_path.exists():
            return 0
        defaults = load_targets_from_file(self.settings.targets_path)
        seeded = await self.db.seed_targets_if_empty(defaults)
        if seeded:
            logger.info("Seeded %d default targets from %s.", seeded, self.settings.targets_path)
        return seeded

    async def sync_targets_from_file(self, path: Path | None = None) -> int:
        """Upsert targets from a JSON file into SQLite without wiping history/baselines."""
        target_file = path or self.settings.targets_path
        targets = load_targets_from_file(target_file)
        return await self.db.upsert_targets_batch(targets)

    def is_baseline_stale(self, baseline: MarketBaseline | None) -> bool:
        """Return True if a baseline is missing or older than `baseline_refresh_hours`."""
        if baseline is None:
            return True
        try:
            updated = datetime.fromisoformat(baseline.updated_at)
        except ValueError:
            return True
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        max_age = timedelta(hours=self.settings.baseline_refresh_hours)
        return datetime.now(UTC) - updated >= max_age

    async def calibrate_target(
        self,
        target: TargetSKU,
        *,
        pages: int = 1,
        min_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
    ) -> MarketBaseline | None:
        """Sample clean active listings from Vinted.pt and store a fresh P25/Median baseline."""
        collected_samples: list[tuple[str, float, float]] = []
        seen_sample_ids: set[str] = set()

        for page in range(1, pages + 1):
            listings = await self.client.search_catalog(
                search_query=target.search_query,
                catalog_id=target.catalog_id,
                brand_id=target.brand_id,
                order="newest_first",
                page=page,
            )
            if not listings:
                break

            for listing in listings:
                if listing.item_id in seen_sample_ids:
                    continue
                res = filter_listing_stage1(listing, target, for_calibration=True)
                if not res.passed:
                    continue
                seen_sample_ids.add(listing.item_id)
                collected_samples.append((listing.item_id, listing.price, listing.total_price))

        if collected_samples:
            await self.db.record_price_samples(target.id, collected_samples)
        else:
            existing = await self.db.get_baseline(target.id)
            if existing is not None:
                logger.warning(
                    "No new clean samples fetched for %s; keeping existing baseline from %s.",
                    target.id,
                    existing.updated_at,
                )
                self._calibration_retry_after[target.id] = (
                    time.monotonic() + self._calibration_backoff_s
                )
                return existing

        recent_prices = await self.db.get_recent_sample_prices(target.id, limit=200)
        baseline = compute_market_baseline(target.id, recent_prices, min_samples=min_samples)
        if baseline is not None:
            await self.db.save_baseline(baseline)
            self._calibration_retry_after.pop(target.id, None)
            logger.info(
                "Calibrated %s: n=%d P25=%.2f€ Median=%.2f€ (range %.2f€-%.2f€)",
                target.id,
                baseline.sample_count,
                baseline.p25_price,
                baseline.median_price,
                baseline.min_clean_price,
                baseline.max_clean_price,
            )
        else:
            self._calibration_retry_after[target.id] = (
                time.monotonic() + self._calibration_backoff_s
            )
            logger.warning(
                "Insufficient clean samples for %s (%d < %d).",
                target.id,
                len(recent_prices),
                min_samples,
            )
        return baseline

    async def calibrate_all(
        self,
        *,
        pages: int = 1,
        only_stale: bool = False,
        target_id: str | None = None,
    ) -> dict[str, MarketBaseline | None]:
        """Calibrate baselines for all enabled targets (or a single target_id)."""
        if target_id is not None:
            target = await self.db.get_target(target_id)
            targets = [target] if target is not None else []
        else:
            targets = await self.db.list_targets(enabled_only=True)

        results: dict[str, MarketBaseline | None] = {}
        for target in targets:
            if only_stale:
                existing = await self.db.get_baseline(target.id)
                if not self.is_baseline_stale(existing):
                    results[target.id] = existing
                    continue
            results[target.id] = await self.calibrate_target(target, pages=pages)
        return results

    async def scan_target(
        self,
        target: TargetSKU,
        *,
        dry_run: bool = False,
        catalog_limit: int = 40,
        max_detail_checks: int = 8,
        on_deal: DealCallback | None = None,
    ) -> tuple[list[DealEvaluation], ScanStats]:
        """Run a 2-stage scan for one target and return qualified deals + telemetry."""
        stats = ScanStats(target_id=target.id)

        baseline = await self.db.get_baseline(target.id)
        if target.manual_ref_price is None and self.is_baseline_stale(baseline):
            retry_after = self._calibration_retry_after.get(target.id, 0.0)
            if time.monotonic() >= retry_after:
                baseline = await self.calibrate_target(target, pages=1)
        if target.manual_ref_price is None and baseline is None:
            stats.rejection_reasons["no_baseline"] += 1
            return [], stats

        listings = await self.client.search_catalog(
            search_query=target.search_query,
            catalog_id=target.catalog_id,
            brand_id=target.brand_id,
            price_from=target.min_price_eur if target.min_price_eur > 0 else None,
            price_to=target.max_query_price,
            order="newest_first",
            limit=catalog_limit,
        )
        stats.fetched = len(listings)
        if not listings:
            return [], stats

        if dry_run:
            new_listings: list[Listing] = listings
        else:
            seen_ids = await self.db.get_seen_ids(target.id, [item.item_id for item in listings])
            new_listings = [item for item in listings if item.item_id not in seen_ids]

        stats.new_items = len(new_listings)
        if not new_listings:
            return [], stats

        clean_samples: list[tuple[str, float, float]] = []
        processed_ids: list[str] = []
        deals: list[DealEvaluation] = []
        detail_checks = 0

        for listing in new_listings:
            stage1 = filter_listing_stage1(listing, target, for_calibration=False)
            if not stage1.passed:
                stats.rejection_reasons[stage1.reason or "stage1_rejected"] += 1
                processed_ids.append(listing.item_id)
                continue

            stats.stage1_passed += 1
            clean_samples.append((listing.item_id, listing.price, listing.total_price))

            preliminary = evaluate_deal(
                target,
                listing,
                baseline=baseline,
                detail=None,
                extra_metrics=stage1.extra_metrics,
            )
            if preliminary is None:
                stats.rejection_reasons["below_flip_threshold"] += 1
                processed_ids.append(listing.item_id)
                continue

            stats.price_candidates += 1

            # Stage 2: Verify-first detail page check (cap per scan to protect rate budget)
            if target.verify_mode == "verify_first":
                if detail_checks >= max_detail_checks:
                    stats.rejection_reasons["detail_budget_exceeded"] += 1
                    # Leave unmarked so the next scan can still verify this candidate.
                    continue
                detail_checks += 1
                detail = await self.client.fetch_item_detail(listing.item_id, listing.url)
                if detail is None or not detail.parsed_ok:
                    stats.rejection_reasons["detail_fetch_failed"] += 1
                    # Transient HTTP/challenge failure: leave unmarked for retry.
                    continue

                stage2 = filter_listing_stage2(detail, target)
                if not stage2.passed:
                    stats.rejection_reasons[stage2.reason or "stage2_rejected"] += 1
                    processed_ids.append(listing.item_id)
                    continue
                stats.stage2_verified += 1

                final_deal = evaluate_deal(
                    target,
                    listing,
                    baseline=baseline,
                    detail=detail,
                    extra_metrics=stage1.extra_metrics,
                )
            else:
                # speed_first mode emits without waiting for detail page
                final_deal = preliminary

            if final_deal is None:
                stats.rejection_reasons["below_flip_threshold_post_detail"] += 1
                processed_ids.append(listing.item_id)
                continue

            if not dry_run and await self.db.has_alerted_item(listing.item_id):
                stats.rejection_reasons["already_alerted_other_target"] += 1
                processed_ids.append(listing.item_id)
                continue

            if on_deal is not None:
                try:
                    await on_deal(final_deal)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Deal callback failed for %s (%s): %s",
                        target.id,
                        listing.item_id,
                        exc,
                    )
                    stats.rejection_reasons["alert_delivery_failed"] += 1
                    continue

            deals.append(final_deal)
            stats.deals_triggered += 1
            if not dry_run:
                # Mark immediately after confirmed delivery to prevent duplicate alerts on crash.
                await self.db.mark_seen(target.id, [listing.item_id])
            else:
                processed_ids.append(listing.item_id)

        if not dry_run:
            await self.db.record_scan_batch(
                target.id,
                samples=clean_samples,
                seen_ids=processed_ids,
            )

        return deals, stats

    async def scan_all_enabled(
        self,
        *,
        dry_run: bool = False,
        on_deal: DealCallback | None = None,
    ) -> list[tuple[list[DealEvaluation], ScanStats]]:
        """Scan every enabled target sequentially under the shared rate-limited client."""
        targets = await self.db.list_targets(enabled_only=True)
        outputs: list[tuple[list[DealEvaluation], ScanStats]] = []
        for target in targets:
            try:
                res = await self.scan_target(target, dry_run=dry_run, on_deal=on_deal)
                outputs.append(res)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error scanning target %s: %s", target.id, exc)
        return outputs
