"""Two-stage verify-first scanning pipeline, shared catalog fan-out, and baseline calibration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from vinted_sniper.config import Settings
from vinted_sniper.core.filters import FilterResult, filter_listing_stage1, filter_listing_stage2
from vinted_sniper.core.models import (
    DealEvaluation,
    Listing,
    ListingDetail,
    MarketBaseline,
    TargetSKU,
)
from vinted_sniper.core.pricing import (
    DEFAULT_MIN_BASELINE_SAMPLES,
    compute_market_baseline,
    evaluate_deal,
    resolve_reference_price,
)
from vinted_sniper.scraper.client import VintedClient
from vinted_sniper.storage.database import SniperDatabase

logger = logging.getLogger(__name__)

DealCallback = Callable[[DealEvaluation], Awaitable[None]]

DETAIL_CACHE_TTL_S = 120.0
DETAIL_CACHE_MAX_SIZE = 256
LOCAL_RECALIBRATION_MIN_SAMPLES = 20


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


@dataclass(frozen=True, slots=True)
class NearMiss:
    """Closest clean listing that fell short of flip discount/margin thresholds."""

    item_id: str
    title: str
    url: str
    total_price: float
    reference_price: float
    discount_pct: float
    estimated_net_margin_eur: float


@dataclass(slots=True)
class ScanStats:
    """Counters and diagnostics for a single target scan."""

    target_id: str
    fetched: int = 0
    new_items: int = 0
    stage1_passed: int = 0
    price_candidates: int = 0
    stage2_verified: int = 0
    deals_triggered: int = 0
    rejection_reasons: Counter[str] = field(default_factory=Counter)
    near_misses: list[NearMiss] = field(default_factory=list)


class SniperEngine:
    """Runs baseline calibration and 2-stage scans with shared catalog fan-out."""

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
        self._detail_cache: OrderedDict[str, tuple[float, ListingDetail]] = OrderedDict()
        self._live_scan_lock = asyncio.Lock()
        self.last_scan_stats: dict[str, ScanStats] = {}
        self.last_scan_at: dict[str, str] = {}
        self.last_sweep_at: str | None = None
        self.last_sweep_duration_s: float | None = None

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

    def _baseline_jitter_hours(self, target_id: str) -> float:
        """Deterministic per-target jitter (±15%) to avoid synchronized 6h expiry bursts."""
        digest = hashlib.blake2b(target_id.encode("utf-8"), digest_size=2).digest()
        frac = (int.from_bytes(digest, "big") / 65535.0) * 2.0 - 1.0  # [-1.0, +1.0]
        return frac * self.settings.baseline_refresh_hours * 0.15

    def is_baseline_stale(
        self,
        baseline: MarketBaseline | None,
        *,
        target_id: str | None = None,
    ) -> bool:
        """Return True if a baseline is missing or older than `baseline_refresh_hours` (+ jitter)."""
        if baseline is None:
            return True
        try:
            updated = datetime.fromisoformat(baseline.updated_at)
        except ValueError:
            return True
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        jitter_h = self._baseline_jitter_hours(target_id or baseline.target_id)
        max_age = timedelta(hours=max(0.5, self.settings.baseline_refresh_hours + jitter_h))
        return datetime.now(UTC) - updated >= max_age

    async def _fetch_detail_cached(self, listing: Listing) -> ListingDetail | None:
        """Fetch ListingDetail with a short TTL cache to avoid duplicate calls across targets."""
        now = time.monotonic()
        cached = self._detail_cache.get(listing.item_id)
        if cached is not None:
            expires_at, detail = cached
            if now < expires_at:
                self._detail_cache.move_to_end(listing.item_id)
                return detail
            self._detail_cache.pop(listing.item_id, None)

        detail = await self.client.fetch_item_detail(listing.item_id, listing.url)
        if detail is not None and detail.parsed_ok:
            self._detail_cache[listing.item_id] = (now + DETAIL_CACHE_TTL_S, detail)
            self._detail_cache.move_to_end(listing.item_id)
            while len(self._detail_cache) > DETAIL_CACHE_MAX_SIZE:
                self._detail_cache.popitem(last=False)
        return detail

    async def _calibrate_target_with_listings(
        self,
        target: TargetSKU,
        *,
        pages: int = 1,
        min_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
    ) -> tuple[MarketBaseline | None, list[Listing]]:
        """Calibrate baseline and also return page-1 fetched listings for immediate reuse."""
        collected_samples: list[tuple[str, float, float]] = []
        seen_sample_ids: set[str] = set()
        first_page_listings: list[Listing] = []

        for page in range(1, pages + 1):
            listings = await self.client.search_catalog(
                search_query=target.search_query,
                catalog_id=target.catalog_id,
                brand_id=target.brand_id,
                price_from=target.min_price_eur if target.min_price_eur > 0 else None,
                order="newest_first",
                page=page,
            )
            if page == 1:
                first_page_listings = listings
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
                return existing, first_page_listings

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
        return baseline, first_page_listings

    async def calibrate_target(
        self,
        target: TargetSKU,
        *,
        pages: int = 1,
        min_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
    ) -> MarketBaseline | None:
        """Sample clean active listings from Vinted.pt and store a fresh P25/Median baseline."""
        baseline, _ = await self._calibrate_target_with_listings(
            target, pages=pages, min_samples=min_samples
        )
        return baseline

    async def _ensure_fresh_baseline(
        self,
        target: TargetSKU,
        existing: MarketBaseline | None,
    ) -> tuple[MarketBaseline | None, list[Listing] | None]:
        """Refresh stale baseline locally from SQLite when possible, else fetch from Vinted."""
        if target.manual_ref_price is not None:
            return existing, None
        if not self.is_baseline_stale(existing, target_id=target.id):
            return existing, None

        # Fast path: recompute locally from recent SQLite price_samples (0 HTTP calls).
        if existing is not None and target.max_query_price is None:
            recent_local = await self.db.get_recent_sample_prices(
                target.id,
                limit=200,
                since_hours=self.settings.baseline_refresh_hours * 2.0,
            )
            if len(recent_local) >= LOCAL_RECALIBRATION_MIN_SAMPLES:
                recomputed = compute_market_baseline(
                    target.id, recent_local, min_samples=DEFAULT_MIN_BASELINE_SAMPLES
                )
                if recomputed is not None:
                    await self.db.save_baseline(recomputed)
                    logger.info(
                        "Refreshed baseline for %s from SQLite samples (n=%d, P25=%.2f€).",
                        target.id,
                        recomputed.sample_count,
                        recomputed.p25_price,
                    )
                    return recomputed, None

        retry_after = self._calibration_retry_after.get(target.id, 0.0)
        if time.monotonic() < retry_after:
            return existing, None

        fresh, page1_listings = await self._calibrate_target_with_listings(target, pages=1)
        reusable = page1_listings if (target.max_query_price is None and page1_listings) else None
        return fresh, reusable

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

        baselines = await self.db.list_baselines() if only_stale else {}
        results: dict[str, MarketBaseline | None] = {}
        for target in targets:
            if only_stale:
                existing = baselines.get(target.id)
                if not self.is_baseline_stale(existing, target_id=target.id):
                    results[target.id] = existing
                    continue
            results[target.id] = await self.calibrate_target(target, pages=pages)
        return results

    async def _evaluate_listings_for_target(
        self,
        target: TargetSKU,
        listings: list[Listing],
        *,
        baseline: MarketBaseline | None,
        dry_run: bool = False,
        max_detail_checks: int = 8,
        on_deal: DealCallback | None = None,
    ) -> tuple[list[DealEvaluation], ScanStats]:
        """Run Stage 1 (in-memory, prioritized) and Stage 2 (Verify-first) on provided listings."""
        stats = ScanStats(target_id=target.id, fetched=len(listings))
        if target.manual_ref_price is None and baseline is None:
            stats.rejection_reasons["no_baseline"] += 1
            self._record_scan_telemetry(target.id, stats)
            return [], stats

        if not listings:
            self._record_scan_telemetry(target.id, stats)
            return [], stats

        if dry_run:
            new_listings: list[Listing] = listings
        else:
            seen_ids = await self.db.get_seen_ids(target.id, [item.item_id for item in listings])
            new_listings = [item for item in listings if item.item_id not in seen_ids]

        stats.new_items = len(new_listings)
        if not new_listings:
            self._record_scan_telemetry(target.id, stats)
            return [], stats

        clean_samples: list[tuple[str, float, float]] = []
        processed_ids: list[str] = []
        candidates: list[tuple[Listing, FilterResult, DealEvaluation]] = []
        near_misses: list[NearMiss] = []

        resolved_ref = resolve_reference_price(target, baseline)

        # Pass 1: fast in-memory Stage 1 filtering and deal candidate collection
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
                if resolved_ref is not None:
                    ref_price, _ = resolved_ref
                    disc = round(((ref_price - listing.total_price) / ref_price) * 100.0, 1)
                    margin = round(
                        ref_price - (listing.total_price + target.estimated_shipping_eur), 2
                    )
                    if disc > 0:
                        near_misses.append(
                            NearMiss(
                                item_id=listing.item_id,
                                title=listing.title,
                                url=listing.url,
                                total_price=listing.total_price,
                                reference_price=ref_price,
                                discount_pct=disc,
                                estimated_net_margin_eur=margin,
                            )
                        )
                processed_ids.append(listing.item_id)
                continue

            stats.price_candidates += 1
            candidates.append((listing, stage1, preliminary))

        near_misses.sort(key=lambda nm: (nm.estimated_net_margin_eur, nm.discount_pct), reverse=True)
        stats.near_misses = near_misses[:5]

        # Prioritize highest-margin, non-promoted candidates before spending Phase 2 budget
        candidates.sort(
            key=lambda item: (
                item[0].is_promoted,
                -item[2].estimated_net_margin_eur,
                -item[2].discount_pct,
            )
        )

        deals: list[DealEvaluation] = []
        stage2_rejected_ids: set[str] = set()
        detail_checks = 0

        # Pass 2: Stage 2 detail verification + alert dispatch
        for listing, stage1, preliminary in candidates:
            if target.verify_mode == "verify_first":
                if detail_checks >= max_detail_checks:
                    stats.rejection_reasons["detail_budget_exceeded"] += 1
                    continue
                detail_checks += 1
                detail = await self._fetch_detail_cached(listing)
                if detail is None or not detail.parsed_ok:
                    stats.rejection_reasons["detail_fetch_failed"] += 1
                    continue

                stage2 = filter_listing_stage2(detail, target)
                if not stage2.passed:
                    stats.rejection_reasons[stage2.reason or "stage2_rejected"] += 1
                    stage2_rejected_ids.add(listing.item_id)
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
                await self.db.mark_seen(target.id, [listing.item_id])
            else:
                processed_ids.append(listing.item_id)

        if not dry_run:
            if stage2_rejected_ids:
                clean_samples = [s for s in clean_samples if s[0] not in stage2_rejected_ids]
            await self.db.record_scan_batch(
                target.id,
                samples=clean_samples,
                seen_ids=processed_ids,
            )

        self._record_scan_telemetry(target.id, stats)
        return deals, stats

    def _record_scan_telemetry(self, target_id: str, stats: ScanStats) -> None:
        self.last_scan_stats[target_id] = stats
        self.last_scan_at[target_id] = datetime.now(UTC).isoformat()

    async def scan_target(
        self,
        target: TargetSKU,
        *,
        dry_run: bool = False,
        catalog_limit: int | None = None,
        max_detail_checks: int = 8,
        on_deal: DealCallback | None = None,
        prefetched_baseline: MarketBaseline | None = None,
        has_prefetched_baseline: bool = False,
        _lock_held: bool = False,
    ) -> tuple[list[DealEvaluation], ScanStats]:
        """Run a 2-stage scan for one target and return qualified deals + telemetry."""
        if not dry_run and not _lock_held:
            async with self._live_scan_lock:
                return await self.scan_target(
                    target,
                    dry_run=dry_run,
                    catalog_limit=catalog_limit,
                    max_detail_checks=max_detail_checks,
                    on_deal=on_deal,
                    prefetched_baseline=prefetched_baseline,
                    has_prefetched_baseline=has_prefetched_baseline,
                    _lock_held=True,
                )

        existing_bl = (
            prefetched_baseline if has_prefetched_baseline else await self.db.get_baseline(target.id)
        )
        baseline, reusable_listings = await self._ensure_fresh_baseline(target, existing_bl)
        if target.manual_ref_price is None and baseline is None:
            stats = ScanStats(target_id=target.id)
            stats.rejection_reasons["no_baseline"] += 1
            self._record_scan_telemetry(target.id, stats)
            return [], stats

        if reusable_listings is not None:
            listings = (
                reusable_listings[:catalog_limit] if catalog_limit is not None else reusable_listings
            )
        else:
            listings = await self.client.search_catalog(
                search_query=target.search_query,
                catalog_id=target.catalog_id,
                brand_id=target.brand_id,
                price_from=target.min_price_eur if target.min_price_eur > 0 else None,
                price_to=target.max_query_price,
                order="newest_first",
                limit=catalog_limit,
            )

        return await self._evaluate_listings_for_target(
            target,
            listings,
            baseline=baseline,
            dry_run=dry_run,
            max_detail_checks=max_detail_checks,
            on_deal=on_deal,
        )

    @staticmethod
    def _can_use_shared_catalog_feed(target: TargetSKU) -> bool:
        """Return True only when a target can safely filter an unfiltered catalog feed in memory."""
        if target.max_query_price is not None:
            return False
        return bool(target.required_groups) or not target.search_query or target.special_evaluator is not None

    async def scan_all_enabled(
        self,
        *,
        dry_run: bool = False,
        on_deal: DealCallback | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[tuple[list[DealEvaluation], ScanStats]]:
        """Scan enabled targets using shared catalog-feed fan-out for overlapping groups."""
        if not dry_run:
            async with self._live_scan_lock:
                return await self._scan_all_enabled_unlocked(
                    dry_run=False, on_deal=on_deal, should_stop=should_stop
                )
        return await self._scan_all_enabled_unlocked(
            dry_run=True, on_deal=on_deal, should_stop=should_stop
        )

    async def _scan_all_enabled_unlocked(
        self,
        *,
        dry_run: bool,
        on_deal: DealCallback | None,
        should_stop: Callable[[], bool] | None,
    ) -> list[tuple[list[DealEvaluation], ScanStats]]:
        sweep_start = time.monotonic()
        targets = await self.db.list_targets(enabled_only=True)
        baselines = await self.db.list_baselines()
        outputs: list[tuple[list[DealEvaluation], ScanStats]] = []

        # Group targets sharing (catalog_id, brand_id) ONLY when they can filter an unfiltered feed safely.
        shared_groups: dict[tuple[int, int | None], list[TargetSKU]] = defaultdict(list)
        standalone_targets: list[TargetSKU] = []
        for target in targets:
            if self._can_use_shared_catalog_feed(target):
                shared_groups[(target.catalog_id, target.brand_id)].append(target)
            else:
                standalone_targets.append(target)

        for (catalog_id, brand_id), group_targets in shared_groups.items():
            if should_stop and should_stop():
                break
            if len(group_targets) == 1:
                standalone_targets.append(group_targets[0])
                continue

            # Ensure baselines are fresh for targets in this shared catalog group
            group_baselines: dict[str, MarketBaseline | None] = {}
            ready_targets: list[TargetSKU] = []
            for target in group_targets:
                if should_stop and should_stop():
                    break
                bl, _ = await self._ensure_fresh_baseline(target, baselines.get(target.id))
                group_baselines[target.id] = bl
                if target.manual_ref_price is None and bl is None:
                    stats = ScanStats(target_id=target.id)
                    stats.rejection_reasons["no_baseline"] += 1
                    self._record_scan_telemetry(target.id, stats)
                    outputs.append(([], stats))
                else:
                    ready_targets.append(target)

            if not ready_targets or (should_stop and should_stop()):
                continue

            min_floor = min(t.min_price_eur for t in ready_targets)
            try:
                shared_listings = await self.client.search_catalog(
                    search_query="",
                    catalog_id=catalog_id,
                    brand_id=brand_id,
                    price_from=min_floor if min_floor > 0 else None,
                    order="newest_first",
                    limit=None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "Error polling shared catalog (%s, brand=%s): %s", catalog_id, brand_id, exc
                )
                continue

            for target in ready_targets:
                if should_stop and should_stop():
                    break
                try:
                    res = await self._evaluate_listings_for_target(
                        target,
                        shared_listings,
                        baseline=group_baselines.get(target.id),
                        dry_run=dry_run,
                        on_deal=on_deal,
                    )
                    outputs.append(res)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Error scanning target %s: %s", target.id, exc)

        for target in standalone_targets:
            if should_stop and should_stop():
                break
            try:
                res = await self.scan_target(
                    target,
                    dry_run=dry_run,
                    on_deal=on_deal,
                    prefetched_baseline=baselines.get(target.id),
                    has_prefetched_baseline=True,
                    _lock_held=not dry_run,
                )
                outputs.append(res)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error scanning target %s: %s", target.id, exc)

        self.last_sweep_at = datetime.now(UTC).isoformat()
        self.last_sweep_duration_s = round(time.monotonic() - sweep_start, 2)
        return outputs
