"""Discord bot with slash commands, deal embeds, and feedback buttons."""

from __future__ import annotations

import asyncio
import logging
import random
import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vinted_sniper.config import Settings
from vinted_sniper.core.models import DealEvaluation, TargetSKU
from vinted_sniper.engine.pipeline import SniperEngine
from vinted_sniper.scraper.client import VintedClient
from vinted_sniper.storage.database import SniperDatabase

logger = logging.getLogger(__name__)

_RISK_COLORS: dict[str, int] = {
    "low": 0x2ECC71,
    "medium": 0xF1C40F,
    "high": 0xE74C3C,
}
_RISK_LABELS: dict[str, str] = {
    "low": "Low risk",
    "medium": "Medium risk",
    "high": "High risk",
}
_FEEDBACK_CUSTOM_ID_RE = re.compile(r"^sniper:fb:(\d+):(good|bad)$")


def build_deal_embed(deal: DealEvaluation) -> discord.Embed:
    """Build a Discord embed comparing listing price against the market baseline."""
    listing = deal.listing
    detail = deal.detail
    color = _RISK_COLORS.get(deal.risk.level, 0x3498DB)

    embed = discord.Embed(
        title=f"{deal.target.name}: {listing.title}"[:256],
        url=listing.url,
        color=color,
    )

    price_line = f"**{listing.price:.2f} €**\nTotal w/ fee: **{listing.total_price:.2f} €**"
    embed.add_field(name="Price", value=price_line, inline=True)

    ref_label = "Manual Ref" if deal.reference_source == "manual" else "Market P25"
    ref_text = f"**{deal.reference_price:.2f} €** ({ref_label})"
    if deal.baseline is not None:
        ref_text += f"\nMedian: {deal.baseline.median_price:.2f} € (n={deal.baseline.sample_count})"
    embed.add_field(name="Market Reference", value=ref_text, inline=True)

    margin_text = (
        f"**-{deal.discount_pct:.1f}%** vs ref\n"
        f"Est. Net Margin: **+{deal.estimated_net_margin_eur:.2f} €**"
    )
    embed.add_field(name="Flip Potential", value=margin_text, inline=True)

    meta_parts: list[str] = []
    if listing.brand:
        meta_parts.append(f"Brand: {listing.brand}")
    if listing.size:
        meta_parts.append(f"Size: {listing.size}")
    cond = listing.condition or (detail.condition if detail else None)
    if cond:
        meta_parts.append(f"Condition: {cond}")
    if meta_parts:
        embed.add_field(name="Item Info", value=" | ".join(meta_parts), inline=False)

    if deal.extra_metrics.get("capacity_gb"):
        gb = deal.extra_metrics["capacity_gb"]
        eur_gb = deal.extra_metrics.get("eur_per_gb")
        confirmed = "Confirmed" if deal.extra_metrics.get("sodimm_confirmed") else "Check photo"
        embed.add_field(
            name="RAM Metrics",
            value=f"{gb} GB | {eur_gb:.2f} €/GB | SO-DIMM: {confirmed}" if eur_gb else f"{gb} GB",
            inline=False,
        )

    if detail is not None:
        seller_bits: list[str] = []
        if detail.seller_name:
            seller_bits.append(f"@{detail.seller_name}")
        if detail.seller_feedback_count is not None:
            stars = f" ({detail.seller_stars:.1f}★)" if detail.seller_stars is not None else ""
            seller_bits.append(f"{detail.seller_feedback_count} reviews{stars}")
        if seller_bits:
            embed.add_field(name="Seller", value=" · ".join(seller_bits), inline=True)

        if detail.description:
            snippet = detail.description.replace("\n", " ").strip()
            if len(snippet) > 220:
                snippet = snippet[:217] + "..."
            embed.add_field(name="Description", value=snippet, inline=False)

    risk_header = _RISK_LABELS.get(deal.risk.level, deal.risk.level)
    risk_value = (
        f"{risk_header}\n" + "\n".join(f"- {flag}" for flag in deal.risk.flags)
        if deal.risk.flags
        else f"{risk_header} (no flags)"
    )
    embed.add_field(name="Risk Check", value=risk_value[:1024], inline=False)

    if listing.photo_url:
        embed.set_image(url=listing.photo_url)

    embed.set_footer(text=f"Vinted Sniper | Target: {deal.target.id} | Item #{listing.item_id}")
    return embed


def build_deal_view(deal_url: str, alert_id: int) -> discord.ui.View:
    """Build action buttons for a deal alert."""
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Open on Vinted",
            style=discord.ButtonStyle.link,
            url=deal_url,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Good Deal",
            style=discord.ButtonStyle.success,
            custom_id=f"sniper:fb:{alert_id}:good",
        )
    )
    view.add_item(
        discord.ui.Button(
            label="False Positive",
            style=discord.ButtonStyle.danger,
            custom_id=f"sniper:fb:{alert_id}:bad",
        )
    )
    # Stop immediately so discord.py ViewStore does not retain every sent view forever;
    # button clicks are handled statelessly by on_interaction().
    view.stop()
    return view


class VintedSniperBot(commands.Bot):
    """Discord bot running the Vinted Sniper loop."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(command_prefix="!", intents=discord.Intents.default())
        self.settings = settings
        self.db = SniperDatabase(settings.db_path)
        self.client = VintedClient(min_request_gap_s=settings.min_request_gap_s)
        self.engine = SniperEngine(client=self.client, db=self.db, settings=settings)
        self.alert_channel_id: int | None = settings.alert_channel_id
        self.paused: bool = False
        self._register_commands()

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.engine.initialize()
        await self.client.ensure_session()

        if self.settings.guild_id is not None:
            guild = discord.Object(id=self.settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)

        self.snipe_loop.start()

    async def close(self) -> None:
        if self.snipe_loop.is_running():
            loop_task = self.snipe_loop.get_task()
            self.snipe_loop.cancel()
            if loop_task is not None:
                await asyncio.gather(loop_task, return_exceptions=True)
        await self.client.close()
        await self.db.close()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (alert channel: %s)", self.user, self.alert_channel_id)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Handle Good Deal / False Positive feedback button clicks."""
        if interaction.type != discord.InteractionType.component or not interaction.data:
            return
        custom_id = str(interaction.data.get("custom_id") or "")
        match = _FEEDBACK_CUSTOM_ID_RE.match(custom_id)
        if not match:
            return

        alert_id = int(match.group(1))
        vote = match.group(2)
        try:
            updated = await self.db.set_alert_feedback(alert_id, vote)
            if updated:
                label = "Good Deal" if vote == "good" else "False Positive"
                await interaction.response.send_message(
                    f"Feedback saved for alert #{alert_id}: **{label}**.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"Alert #{alert_id} not found in database.", ephemeral=True
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to handle feedback interaction for alert #%s: %s", alert_id, exc)

    async def _get_alert_channel(self) -> discord.abc.Messageable | None:
        if self.alert_channel_id is None:
            return None
        channel = self.get_channel(self.alert_channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(self.alert_channel_id)
            except discord.DiscordException as exc:
                logger.warning("Cannot fetch alert channel %s: %s", self.alert_channel_id, exc)
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def _send_deal_alert(self, deal: DealEvaluation) -> None:
        channel = await self._get_alert_channel()
        if channel is None:
            raise RuntimeError(f"Alert channel not set; cannot send alert for {deal.listing.item_id}")

        alert_id = await self.db.record_alert(deal)
        embed = build_deal_embed(deal)
        view = build_deal_view(deal.listing.url, alert_id)
        try:
            msg = await channel.send(embed=embed, view=view)
        except discord.DiscordException:
            await self.db.delete_alert(alert_id)
            raise
        await self.db.update_alert_message_id(alert_id, str(msg.id))

    @tasks.loop(seconds=30)
    async def snipe_loop(self) -> None:
        try:
            if self.paused or self.alert_channel_id is None:
                return
            await self.engine.scan_all_enabled(dry_run=False, on_deal=self._send_deal_alert)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected error in snipe loop: %s", exc)
        finally:
            next_interval = random.uniform(
                self.settings.poll_interval_min_s, self.settings.poll_interval_max_s
            )
            self.snipe_loop.change_interval(seconds=next_interval)

    @snipe_loop.before_loop
    async def _before_snipe_loop(self) -> None:
        await self.wait_until_ready()

    def _register_commands(self) -> None:
        @self.tree.command(name="status", description="Show sniper engine status and feedback stats")
        async def status_cmd(interaction: discord.Interaction) -> None:
            targets = await self.db.list_targets()
            enabled = [t for t in targets if t.enabled]
            baselines = await self.db.list_baselines()
            seen_total = await self.db.count_seen()
            fb = await self.db.get_feedback_summary()

            state_text = "Paused" if self.paused else "Running"
            if self.alert_channel_id is None:
                state_text += " (no alert channel set, run `/set_channel`)"

            embed = discord.Embed(
                title="Vinted Sniper Status",
                color=0xF1C40F if self.paused else 0x2ECC71,
            )
            embed.add_field(name="Engine", value=state_text, inline=False)
            embed.add_field(
                name="Targets",
                value=f"{len(enabled)} enabled / {len(targets)} total ({len(baselines)} calibrated)",
                inline=True,
            )
            embed.add_field(name="Seen Items", value=str(seen_total), inline=True)
            embed.add_field(
                name="Alert Channel",
                value=f"<#{self.alert_channel_id}>" if self.alert_channel_id else "Not set",
                inline=True,
            )
            embed.add_field(
                name="Alerts & Feedback",
                value=f"Total: {fb['total']} | Good: {fb['good']} | Bad: {fb['bad']}",
                inline=False,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(name="set_channel", description="Send snipe alerts to this channel")
        async def set_channel_cmd(interaction: discord.Interaction) -> None:
            self.alert_channel_id = interaction.channel_id
            await interaction.response.send_message(
                f"Alert channel set to <#{interaction.channel_id}>.", ephemeral=True
            )

        @self.tree.command(name="pause", description="Pause the Vinted sniping loop")
        async def pause_cmd(interaction: discord.Interaction) -> None:
            self.paused = True
            await interaction.response.send_message("Vinted Sniper paused.", ephemeral=True)

        @self.tree.command(name="resume", description="Resume the Vinted sniping loop")
        async def resume_cmd(interaction: discord.Interaction) -> None:
            self.paused = False
            await interaction.response.send_message("Vinted Sniper resumed.", ephemeral=True)

        @self.tree.command(name="watch_list", description="List all configured sniper targets")
        async def watch_list_cmd(interaction: discord.Interaction) -> None:
            targets = await self.db.list_targets()
            baselines = await self.db.list_baselines()
            if not targets:
                await interaction.response.send_message("No targets configured.", ephemeral=True)
                return

            lines: list[str] = []
            for t in targets:
                state = "ON" if t.enabled else "OFF"
                bl = baselines.get(t.id)
                ref = (
                    f"Manual {t.manual_ref_price:.0f}€"
                    if t.manual_ref_price
                    else (f"P25 {bl.p25_price:.0f}€ / Med {bl.median_price:.0f}€ (n={bl.sample_count})" if bl else "Uncalibrated")
                )
                lines.append(
                    f"[{state}] `{t.id}` ({t.name}) | >={t.min_discount_pct:.0f}% & >={t.min_net_margin_eur:.0f}€ | {ref}"
                )
            embed = discord.Embed(
                title="Configured Sniper Targets",
                description="\n".join(lines)[:4096],
                color=0x3498DB,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(name="watch_toggle", description="Enable or disable a target by ID")
        @app_commands.describe(target_id="Target ID (see /watch_list)", enabled="True to enable, False to disable")
        async def watch_toggle_cmd(
            interaction: discord.Interaction, target_id: str, enabled: bool
        ) -> None:
            ok = await self.db.set_target_enabled(target_id.strip(), enabled)
            if not ok:
                await interaction.response.send_message(
                    f"Target `{target_id}` not found.", ephemeral=True
                )
                return
            state = "enabled" if enabled else "disabled"
            await interaction.response.send_message(
                f"Target `{target_id}` {state}.", ephemeral=True
            )

        @self.tree.command(name="watch_add", description="Add or update a custom sniper target SKU")
        @app_commands.describe(
            target_id="Unique short ID (e.g. gpu_rtx_4060)",
            name="Display name",
            catalog_id="Vinted catalog ID (e.g. 3602 GPU, 1242 Men Sneakers)",
            search_query="Search query sent to Vinted",
            required_keywords="Comma-separated required keywords (all must appear)",
            min_discount_pct="Minimum discount % below P25 (default 30)",
            min_net_margin_eur="Minimum estimated net margin in EUR (default 25)",
            allowed_sizes="Optional comma-separated liquid sizes (e.g. 41,42,43,44)",
            manual_ref_price="Optional manual market reference price in EUR",
        )
        async def watch_add_cmd(
            interaction: discord.Interaction,
            target_id: str,
            name: str,
            catalog_id: int,
            search_query: str,
            required_keywords: str = "",
            min_discount_pct: float = 30.0,
            min_net_margin_eur: float = 25.0,
            allowed_sizes: str = "",
            manual_ref_price: float | None = None,
        ) -> None:
            clean_id = re.sub(r"[^a-z0-9_-]", "", target_id.strip().lower())
            if not clean_id:
                await interaction.response.send_message(
                    "Invalid target_id (use lowercase letters, digits, `_` or `-`).",
                    ephemeral=True,
                )
                return
            req_groups = [
                [kw.strip()] for kw in required_keywords.split(",") if kw.strip()
            ]
            sizes = [sz.strip() for sz in allowed_sizes.split(",") if sz.strip()]
            try:
                target = TargetSKU(
                    id=clean_id,
                    name=name.strip(),
                    niche="Custom",
                    catalog_id=catalog_id,
                    search_query=search_query.strip(),
                    required_groups=req_groups,
                    allowed_sizes=sizes,
                    min_discount_pct=min_discount_pct,
                    min_net_margin_eur=min_net_margin_eur,
                    manual_ref_price=manual_ref_price,
                )
                await self.db.upsert_target(target)
            except ValueError as exc:
                await interaction.response.send_message(f"Validation error: {exc}", ephemeral=True)
                return

            await interaction.response.send_message(
                f"Target `{clean_id}` ({target.name}) saved. Run `/baseline refresh:True` to calibrate.",
                ephemeral=True,
            )

        @self.tree.command(name="baseline", description="View or refresh P25/Median market baselines")
        @app_commands.describe(
            target_id="Optional single target ID",
            refresh="Set True to fetch fresh market samples from Vinted now",
        )
        async def baseline_cmd(
            interaction: discord.Interaction,
            target_id: str | None = None,
            refresh: bool = False,
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if refresh:
                await self.engine.calibrate_all(pages=1, only_stale=False, target_id=target_id)

            baselines = await self.db.list_baselines()
            if target_id:
                bl = baselines.get(target_id.strip())
                if bl is None:
                    await interaction.followup.send(
                        f"No baseline stored for `{target_id}`.", ephemeral=True
                    )
                    return
                await interaction.followup.send(
                    f"**{bl.target_id}**: P25 **{bl.p25_price:.2f} €** | "
                    f"Median **{bl.median_price:.2f} €** | P75 {bl.p75_price:.2f} € "
                    f"(n={bl.sample_count}, range {bl.min_clean_price:.0f}-{bl.max_clean_price:.0f} €)",
                    ephemeral=True,
                )
                return

            if not baselines:
                await interaction.followup.send(
                    "No baselines calibrated yet. Run `/baseline refresh:True`.", ephemeral=True
                )
                return

            lines = [
                f"`{tid}`: P25 **{bl.p25_price:.2f} €** | Med **{bl.median_price:.2f} €** (n={bl.sample_count})"
                for tid, bl in sorted(baselines.items())
            ]
            embed = discord.Embed(
                title="Market Baselines (Vinted.pt)",
                description="\n".join(lines)[:4096],
                color=0x3498DB,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
