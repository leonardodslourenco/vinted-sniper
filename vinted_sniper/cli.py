"""CLI entry point for baseline calibration, dry-runs, target sync, and running the bot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from vinted_sniper.bot.discord_bot import VintedSniperBot
from vinted_sniper.config import load_settings
from vinted_sniper.core.models import DealEvaluation
from vinted_sniper.engine.pipeline import SniperEngine
from vinted_sniper.scraper.client import VintedClient
from vinted_sniper.storage.database import SniperDatabase


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


def _format_deal_line(deal: DealEvaluation) -> str:
    seller = ""
    if deal.detail and deal.detail.seller_feedback_count is not None:
        stars = f" {deal.detail.seller_stars:.1f}*" if deal.detail.seller_stars is not None else ""
        seller = f" | seller: {deal.detail.seller_feedback_count} rev{stars}"
    flags = f" | flags: {', '.join(deal.risk.flags)}" if deal.risk.flags else ""
    return (
        f"  [SNIPE][{deal.risk.level.upper()}] {deal.listing.title} | "
        f"{deal.listing.price:.2f}€ (total {deal.listing.total_price:.2f}€) vs "
        f"ref {deal.reference_price:.2f}€ (-{deal.discount_pct:.1f}%, net +{deal.estimated_net_margin_eur:.2f}€)"
        f"{seller}{flags}\n"
        f"    -> {deal.listing.url}"
    )


async def _run_calibrate(target_id: str | None, pages: int) -> int:
    settings = load_settings(require_discord=False)
    async with (
        SniperDatabase(settings.db_path) as db,
        VintedClient(min_request_gap_s=settings.min_request_gap_s) as client,
    ):
        engine = SniperEngine(client=client, db=db, settings=settings)
        await engine.initialize()
        results = await engine.calibrate_all(pages=pages, only_stale=False, target_id=target_id)
        if not results:
            print("No matching targets found.")
            return 1

        print("\n=== Market Baselines (Vinted.pt) ===")
        for tid, bl in results.items():
            if bl is None:
                sample_cnt = len(await db.get_recent_sample_prices(tid, limit=200))
                print(f"  {tid:<28} -> INSUFFICIENT CLEAN SAMPLES (stored={sample_cnt})")
            else:
                print(
                    f"  {tid:<28} -> n={bl.sample_count:<3} | "
                    f"P25={bl.p25_price:>6.2f}€ | Med={bl.median_price:>6.2f}€ | "
                    f"P75={bl.p75_price:>6.2f}€ | range={bl.min_clean_price:.0f}-{bl.max_clean_price:.0f}€"
                )
    return 0


async def _run_dry_run(target_id: str | None, *, show_near_misses: bool = False) -> int:
    settings = load_settings(require_discord=False)
    async with (
        SniperDatabase(settings.db_path) as db,
        VintedClient(min_request_gap_s=settings.min_request_gap_s) as client,
    ):
        engine = SniperEngine(client=client, db=db, settings=settings)
        await engine.initialize()

        if target_id:
            target = await db.get_target(target_id)
            targets = [target] if target is not None else []
        else:
            targets = await db.list_targets(enabled_only=True)

        if not targets:
            print("No matching targets found.")
            return 1

        print("\n=== Dry-Run Scan (Verify-first, no Discord alerts sent) ===")
        total_deals = 0
        for target in targets:
            deals, stats = await engine.scan_target(target, dry_run=True)
            bl = await db.get_baseline(target.id)
            bl_str = f"P25={bl.p25_price:.2f}€ Med={bl.median_price:.2f}€" if bl else "no baseline"
            print(
                f"\n[{target.id}] {target.name} ({bl_str})\n"
                f"  fetched={stats.fetched} stage1_clean={stats.stage1_passed} "
                f"price_candidates={stats.price_candidates} verified_deals={stats.deals_triggered}"
            )
            if stats.rejection_reasons:
                top_reasons = ", ".join(
                    f"{k}={v}" for k, v in stats.rejection_reasons.most_common(5)
                )
                print(f"  rejections: {top_reasons}")
            for deal in deals:
                print(_format_deal_line(deal))
            if show_near_misses and stats.near_misses:
                print("  near-misses:")
                for nm in stats.near_misses[:3]:
                    print(
                        f"    ~ {nm.title[:60]} | {nm.total_price:.2f}€ vs {nm.reference_price:.2f}€ "
                        f"(-{nm.discount_pct:.1f}%, net {nm.estimated_net_margin_eur:+.2f}€)"
                    )
            total_deals += len(deals)

        print(f"\nDone. Total verified snipe candidates found: {total_deals}")
    return 0


async def _run_sync_targets(file_path: str | None) -> int:
    settings = load_settings(require_discord=False)
    path = Path(file_path) if file_path else settings.targets_path
    if not path.is_file():
        print(f"Targets file not found: {path}", file=sys.stderr)
        return 1
    async with (
        SniperDatabase(settings.db_path) as db,
        VintedClient(min_request_gap_s=settings.min_request_gap_s) as client,
    ):
        engine = SniperEngine(client=client, db=db, settings=settings)
        count = await engine.sync_targets_from_file(path)
        print(f"Synced {count} targets from {path} into {settings.db_path} (history preserved).")
    return 0


async def _run_list_targets() -> int:
    settings = load_settings(require_discord=False)
    async with SniperDatabase(settings.db_path) as db:
        targets = await db.list_targets()
        baselines = await db.list_baselines()
        if not targets:
            print("No targets stored in SQLite yet. Run `sync-targets` or `calibrate`.")
            return 0
        print(f"\n=== Stored Targets ({len(targets)}) in {settings.db_path} ===")
        for t in targets:
            state = "ON " if t.enabled else "OFF"
            bl = baselines.get(t.id)
            ref = (
                f"Manual={t.manual_ref_price:.0f}€"
                if t.manual_ref_price
                else (f"P25={bl.p25_price:.0f}€ Med={bl.median_price:.0f}€ (n={bl.sample_count})" if bl else "uncalibrated")
            )
            print(
                f"  [{state}] {t.id:<30} | cat={t.catalog_id:<5} | "
                f">={t.min_discount_pct:>4.0f}% & >={t.min_net_margin_eur:>4.0f}€ | {ref}"
            )
    return 0


def _run_bot() -> int:
    try:
        settings = load_settings(require_discord=True)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    assert settings.discord_token is not None
    bot = VintedSniperBot(settings)
    bot.run(settings.discord_token)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vinted-sniper",
        description="Vinted.pt price sniper CLI and Discord bot.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    cal = sub.add_parser("calibrate", help="Calibrate P25/Median baselines from live Vinted.pt")
    cal.add_argument("--target", dest="target_id", default=None, help="Calibrate a single target ID")
    cal.add_argument("--pages", type=int, default=1, help="Catalog pages per target (default: 1)")

    dry = sub.add_parser("dry-run", help="Run a Verify-first scan and print deals to stdout")
    dry.add_argument("--target", dest="target_id", default=None, help="Scan a single target ID")
    dry.add_argument(
        "--near-misses",
        action="store_true",
        help="Also print closest listings rejected by flip thresholds",
    )

    sync = sub.add_parser(
        "sync-targets",
        help="Upsert targets from JSON file into SQLite without wiping history/baselines",
    )
    sync.add_argument("--file", dest="file_path", default=None, help="Path to targets JSON file")

    sub.add_parser("targets", help="List all targets currently stored in SQLite")
    sub.add_parser("run-bot", help="Start the Discord bot")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)

    if args.command == "calibrate":
        return asyncio.run(_run_calibrate(args.target_id, max(1, args.pages)))
    if args.command == "dry-run":
        return asyncio.run(_run_dry_run(args.target_id, show_near_misses=args.near_misses))
    if args.command == "sync-targets":
        return asyncio.run(_run_sync_targets(args.file_path))
    if args.command == "targets":
        return asyncio.run(_run_list_targets())
    if args.command == "run-bot":
        return _run_bot()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
