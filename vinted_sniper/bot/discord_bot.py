"""Discord bot with slash commands, autocomplete, paginated views, deal embeds, and feedback."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vinted_sniper.config import Settings
from vinted_sniper.core.catalog import EXCLUDE_PRESETS, CatalogIndex
from vinted_sniper.core.filters import normalize_text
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
_REF_LABELS: dict[str, str] = {
    "manual": "Manual Ref",
    "p25": "Market P25",
    "ram_eur_per_gb": "RAM €/GB",
}
_FEEDBACK_CUSTOM_ID_RE = re.compile(r"^sniper:fb:(\d+):(good|bad)$")
_PRUNE_INTERVAL_S = 24 * 3600.0


def _format_relative_ts(iso_ts: str | None) -> str:
    """Format an ISO timestamp as a Discord relative timestamp (`<t:unix:R>`)."""
    if not iso_ts:
        return "never"
    try:
        dt = datetime.fromisoformat(iso_ts)
    except ValueError:
        return iso_ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return f"<t:{int(dt.timestamp())}:R>"


def _apply_feedback_footer(footer_text: str | None, vote: str) -> str:
    """Append or replace the reviewed status suffix in an embed footer."""
    base = re.sub(r"\s*\|\s*Reviewed:\s*(Good Deal|False Positive)$", "", footer_text or "").strip()
    label = "Good Deal" if vote == "good" else "False Positive"
    return f"{base} | Reviewed: {label}" if base else f"Reviewed: {label}"


def build_deal_embed(deal: DealEvaluation) -> discord.Embed:
    """Build a scannable Discord embed comparing listing price against market baseline."""
    listing = deal.listing
    detail = deal.detail
    color = _RISK_COLORS.get(deal.risk.level, 0x3498DB)

    embed = discord.Embed(
        title=f"{deal.target.name}: {listing.title}"[:256],
        url=listing.url,
        color=color,
        timestamp=datetime.now(UTC),
    )

    price_line = f"**{listing.price:.2f} €**\nTotal w/ fee: **{listing.total_price:.2f} €**"
    embed.add_field(name="Price", value=price_line, inline=True)

    ref_label = _REF_LABELS.get(deal.reference_source, "Market P25")
    ref_text = f"**{deal.reference_price:.2f} €** ({ref_label})"
    if deal.baseline is not None:
        ref_text += (
            f"\nMedian: {deal.baseline.median_price:.2f} € (n={deal.baseline.sample_count})"
        )
    embed.add_field(name="Market Reference", value=ref_text, inline=True)

    margin_lines = [
        f"**-{deal.discount_pct:.1f}%** vs ref",
        f"Net vs Ref: **+{deal.estimated_net_margin_eur:.2f} €**",
        f"(incl. {deal.target.estimated_shipping_eur:.2f} € ship)",
    ]
    if deal.baseline is not None and deal.baseline.median_price > deal.reference_price:
        med_margin = round(
            deal.baseline.median_price
            - (listing.total_price + deal.target.estimated_shipping_eur),
            2,
        )
        margin_lines.append(f"Vs Median: **+{med_margin:.2f} €**")
    embed.add_field(name="Flip Potential", value="\n".join(margin_lines), inline=True)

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
            embed.add_field(name="Seller", value=" · ".join(seller_bits), inline=False)

        if detail.description:
            snippet = detail.description.replace("\n", " ").strip()
            if snippet:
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


def build_deal_view(
    deal_url: str,
    alert_id: int,
    *,
    selected_vote: str | None = None,
) -> discord.ui.View:
    """Build stateless action buttons for a deal alert without leaking ViewStore entries."""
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
            label="Good Deal ✓" if selected_vote == "good" else "Good Deal",
            style=(
                discord.ButtonStyle.success
                if selected_vote in (None, "good")
                else discord.ButtonStyle.secondary
            ),
            custom_id=f"sniper:fb:{alert_id}:good",
        )
    )
    view.add_item(
        discord.ui.Button(
            label="False Positive ✓" if selected_vote == "bad" else "False Positive",
            style=(
                discord.ButtonStyle.danger
                if selected_vote in (None, "bad")
                else discord.ButtonStyle.secondary
            ),
            custom_id=f"sniper:fb:{alert_id}:bad",
        )
    )
    # Stop immediately so discord.py ViewStore does not retain every sent view forever;
    # clicks are handled statelessly in on_interaction().
    view.stop()
    return view


class PaginationView(discord.ui.View):
    """Simple ephemeral Prev/Next paginator for lists of embeds."""

    def __init__(self, embeds: list[discord.Embed], *, timeout: float = 180.0) -> None:
        super().__init__(timeout=timeout)
        self._embeds = embeds
        self._index = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self._index <= 0
        self.next_button.disabled = self._index >= len(self._embeds) - 1

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button[PaginationView]
    ) -> None:
        self._index = max(0, self._index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self._embeds[self._index], view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button[PaginationView]
    ) -> None:
        self._index = min(len(self._embeds) - 1, self._index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self._embeds[self._index], view=self)


def _paginate_lines(
    title: str,
    lines: list[str],
    *,
    per_page: int = 10,
    color: int = 0x3498DB,
) -> list[discord.Embed]:
    """Split lines into 1 or more Discord embeds staying safely under the 4096-char limit."""
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        if current and (len(current) >= per_page or current_len + len(line) + 1 > 3800):
            chunks.append(current)
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line) + 1
    if current:
        chunks.append(current)

    total_pages = max(1, len(chunks))
    embeds: list[discord.Embed] = []
    for idx, chunk in enumerate(chunks, start=1):
        embed = discord.Embed(title=title, description="\n".join(chunk), color=color)
        if total_pages > 1:
            embed.set_footer(text=f"Page {idx}/{total_pages}")
        embeds.append(embed)
    return embeds


class VintedSniperBot(commands.Bot):
    """Discord bot running the Vinted Sniper loop."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(command_prefix="!", intents=discord.Intents.default())
        self.settings = settings
        self.db = SniperDatabase(settings.db_path)
        self.client = VintedClient(min_request_gap_s=settings.min_request_gap_s)
        self.engine = SniperEngine(client=self.client, db=self.db, settings=settings)
        self.catalogs = CatalogIndex.from_file(settings.catalogs_path)

        self.alert_channel_id: int | None = settings.alert_channel_id
        self.paused: bool = False
        self.snooze_until: datetime | None = None
        self.ping_role_id: int | None = None
        self.mute_high_risk: bool = False
        self._last_prune_ts: float = 0.0

        self._register_error_handler()
        self._register_commands()

    def _is_snoozed(self) -> bool:
        if self.snooze_until is None:
            return False
        if datetime.now(UTC) >= self.snooze_until:
            self.snooze_until = None
            return False
        return True

    async def _load_persisted_settings(self) -> None:
        """Restore alert channel, pause, snooze, and notification prefs from SQLite."""
        saved_channel = await self.db.get_setting("alert_channel_id")
        if saved_channel and saved_channel.isdigit():
            self.alert_channel_id = int(saved_channel)

        saved_paused = await self.db.get_setting("paused")
        if saved_paused is not None:
            self.paused = saved_paused == "1"

        saved_snooze = await self.db.get_setting("snooze_until")
        if saved_snooze:
            try:
                dt = datetime.fromisoformat(saved_snooze)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                if dt > datetime.now(UTC):
                    self.snooze_until = dt
                else:
                    await self.db.set_setting("snooze_until", None)
            except ValueError:
                await self.db.set_setting("snooze_until", None)

        saved_role = await self.db.get_setting("ping_role_id")
        if saved_role and saved_role.isdigit():
            self.ping_role_id = int(saved_role)

        saved_mute = await self.db.get_setting("mute_high_risk")
        if saved_mute is not None:
            self.mute_high_risk = saved_mute == "1"

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.engine.initialize()
        await self._load_persisted_settings()
        await self.client.ensure_session()

        if self.settings.guild_id is not None:
            guild = discord.Object(id=self.settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.Forbidden as exc:
                logger.error(
                    "Failed to sync slash commands to guild %s (ensure bot was invited with "
                    "'bot' AND 'applications.commands' OAuth2 scopes): %s",
                    self.settings.guild_id,
                    exc,
                )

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
        if self.alert_channel_id is None:
            logger.warning(
                "No alert channel configured! Run /set_channel in Discord or set ALERT_CHANNEL_ID in .env."
            )

    def _register_error_handler(self) -> None:
        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            if isinstance(error, app_commands.MissingPermissions):
                msg = "You need `Manage Server` permission to run this command."
            elif isinstance(error, app_commands.CommandInvokeError):
                logger.exception("Slash command error in /%s: %s", interaction.command, error.original)
                msg = f"Command failed: `{type(error.original).__name__}: {error.original}`"
            else:
                logger.warning("Slash command error: %s", error)
                msg = f"Command error: {error}"

            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg[:1900], ephemeral=True)
                else:
                    await interaction.response.send_message(msg[:1900], ephemeral=True)
            except discord.DiscordException:
                logger.debug("Could not send slash command error response.", exc_info=True)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Handle Good Deal / False Positive feedback button clicks and update alert card."""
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
            if not updated:
                await interaction.response.send_message(
                    f"Alert #{alert_id} not found in database.", ephemeral=True
                )
                return

            label = "Good Deal" if vote == "good" else "False Positive"
            if interaction.message and interaction.message.embeds:
                embed = interaction.message.embeds[0].copy()
                embed.set_footer(text=_apply_feedback_footer(embed.footer.text, vote))
                deal_url = embed.url or "https://www.vinted.pt"
                updated_view = build_deal_view(deal_url, alert_id, selected_vote=vote)
                await interaction.response.edit_message(embed=embed, view=updated_view)
                await interaction.followup.send(
                    f"Feedback saved for alert #{alert_id}: **{label}**.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"Feedback saved for alert #{alert_id}: **{label}**.",
                    ephemeral=True,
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
        if self.mute_high_risk and deal.risk.level == "high":
            logger.info(
                "Muted high-risk alert for %s (%s) per bot settings.",
                deal.target.id,
                deal.listing.item_id,
            )
            return

        channel = await self._get_alert_channel()
        if channel is None:
            raise RuntimeError(f"Alert channel not set; cannot send alert for {deal.listing.item_id}")

        alert_id = await self.db.record_alert(deal)
        embed = build_deal_embed(deal)
        view = build_deal_view(deal.listing.url, alert_id)
        content = (
            f"<@&{self.ping_role_id}>"
            if (self.ping_role_id is not None and deal.risk.level == "low")
            else None
        )
        try:
            msg = await channel.send(content=content, embed=embed, view=view)
        except Exception:
            await self.db.delete_alert(alert_id)
            raise
        await self.db.update_alert_message_id(alert_id, str(msg.id))

    @tasks.loop(seconds=10)
    async def snipe_loop(self) -> None:
        try:
            now_mono = time.monotonic()
            if now_mono - self._last_prune_ts >= _PRUNE_INTERVAL_S:
                self._last_prune_ts = now_mono
                pruned = await self.db.prune_old_data()
                if pruned["seen_deleted"] or pruned["samples_deleted"]:
                    logger.info("SQLite maintenance pruned: %s", pruned)

            if self.paused or self._is_snoozed() or self.alert_channel_id is None:
                return

            await self.engine.scan_all_enabled(
                dry_run=False,
                on_deal=self._send_deal_alert,
                should_stop=lambda: self.paused or self._is_snoozed(),
            )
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

    async def _autocomplete_target_id(
        self, _interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        targets = await self.db.list_targets()
        q = normalize_text(current).strip()
        choices: list[app_commands.Choice[str]] = []
        for t in targets:
            blob = normalize_text(f"{t.id} {t.name} {t.niche}")
            if not q or q in blob:
                state = "ON" if t.enabled else "OFF"
                label = f"[{state}] {t.id} — {t.name}"[:100]
                choices.append(app_commands.Choice(name=label, value=t.id))
                if len(choices) >= 25:
                    break
        return choices

    async def _autocomplete_catalog_id(
        self, _interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        matches = self.catalogs.search(current, limit=25)
        return [app_commands.Choice(name=entry.format_choice_name(), value=entry.id) for entry in matches]

    def _register_commands(self) -> None:
        @self.tree.command(name="status", description="Show sniper status, health, and feedback stats")
        async def status_cmd(interaction: discord.Interaction) -> None:
            targets = await self.db.list_targets()
            enabled = [t for t in targets if t.enabled]
            baselines = await self.db.list_baselines()
            seen_total = await self.db.count_seen()
            fb = await self.db.get_feedback_summary()
            fb_by_target = await self.db.get_feedback_by_target()

            if self.paused:
                state_text = "Paused"
                color = 0xF1C40F
            elif self._is_snoozed() and self.snooze_until is not None:
                state_text = f"Snoozed (resumes <t:{int(self.snooze_until.timestamp())}:R>)"
                color = 0xF1C40F
            else:
                state_text = "Running"
                color = 0x2ECC71

            if self.alert_channel_id is None:
                state_text += " — no alert channel set (run `/set_channel`)"
                color = 0xE74C3C

            sweep_info = _format_relative_ts(self.engine.last_sweep_at)
            if self.engine.last_sweep_duration_s is not None:
                sweep_info += f" ({self.engine.last_sweep_duration_s:.1f}s)"

            http_info = f"{self.client.requests_total} reqs | {self.client.rate_limit_hits} x 429"
            if self.client.last_http_error:
                http_info += f"\nLast error: `{self.client.last_http_error[:120]}`"

            voted = fb["good"] + fb["bad"]
            precision = f" ({(fb['good'] / voted) * 100:.0f}% precision)" if voted else ""
            fb_lines = [
                f"Total: {fb['total']} | Good: {fb['good']} | Bad: {fb['bad']}{precision}"
            ]
            top_bad = sorted(
                ((tid, s) for tid, s in fb_by_target.items() if s["bad"] > 0),
                key=lambda kv: kv[1]["bad"],
                reverse=True,
            )[:3]
            if top_bad:
                fb_lines.append(
                    "Most false positives: "
                    + ", ".join(f"`{tid}` ({s['good']}👍/{s['bad']}👎)" for tid, s in top_bad)
                )

            notif_bits = []
            if self.ping_role_id:
                notif_bits.append(f"Low-risk ping: <@&{self.ping_role_id}>")
            if self.mute_high_risk:
                notif_bits.append("High-risk alerts: muted")

            embed = discord.Embed(title="Vinted Sniper Status", color=color)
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
            embed.add_field(name="Last Sweep", value=sweep_info, inline=True)
            embed.add_field(name="Scraper Health", value=http_info, inline=True)
            if notif_bits:
                embed.add_field(name="Notifications", value=" | ".join(notif_bits), inline=False)
            embed.add_field(name="Alerts & Feedback", value="\n".join(fb_lines), inline=False)
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(name="set_channel", description="Send snipe alerts to this channel")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        async def set_channel_cmd(interaction: discord.Interaction) -> None:
            self.alert_channel_id = interaction.channel_id
            await self.db.set_setting(
                "alert_channel_id",
                str(interaction.channel_id) if interaction.channel_id is not None else None,
            )
            await interaction.response.send_message(
                f"Alert channel set and persisted to <#{interaction.channel_id}>.",
                ephemeral=True,
            )

        @self.tree.command(name="pause", description="Pause the Vinted sniping loop (persisted)")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        async def pause_cmd(interaction: discord.Interaction) -> None:
            self.paused = True
            await self.db.set_setting("paused", "1")
            await interaction.response.send_message("Vinted Sniper paused.", ephemeral=True)

        @self.tree.command(name="resume", description="Resume the Vinted sniping loop")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        async def resume_cmd(interaction: discord.Interaction) -> None:
            self.paused = False
            self.snooze_until = None
            await self.db.set_setting("paused", "0")
            await self.db.set_setting("snooze_until", None)
            await interaction.response.send_message("Vinted Sniper resumed.", ephemeral=True)

        @self.tree.command(name="snooze", description="Temporarily snooze alerts for N minutes")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(minutes="Duration in minutes (5 to 1440)")
        async def snooze_cmd(
            interaction: discord.Interaction,
            minutes: app_commands.Range[int, 5, 1440],
        ) -> None:
            until = datetime.now(UTC) + timedelta(minutes=minutes)
            self.snooze_until = until
            await self.db.set_setting("snooze_until", until.isoformat())
            await interaction.response.send_message(
                f"Alerts snoozed for {minutes} min (resumes <t:{int(until.timestamp())}:R>).",
                ephemeral=True,
            )

        @self.tree.command(
            name="alert_config",
            description="Configure optional role pings and high-risk alert muting",
        )
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(
            ping_role="Optional role to ping on low-risk snipes",
            clear_ping_role="Set True to remove role ping",
            mute_high_risk="Set True to suppress high-risk scam/counterfeit alerts",
        )
        async def alert_config_cmd(
            interaction: discord.Interaction,
            ping_role: discord.Role | None = None,
            clear_ping_role: bool = False,
            mute_high_risk: bool | None = None,
        ) -> None:
            if clear_ping_role:
                self.ping_role_id = None
                await self.db.set_setting("ping_role_id", None)
            elif ping_role is not None:
                self.ping_role_id = ping_role.id
                await self.db.set_setting("ping_role_id", str(ping_role.id))

            if mute_high_risk is not None:
                self.mute_high_risk = mute_high_risk
                await self.db.set_setting("mute_high_risk", "1" if mute_high_risk else "0")

            role_str = f"<@&{self.ping_role_id}>" if self.ping_role_id else "None"
            mute_str = "ON (muted)" if self.mute_high_risk else "OFF (alerts shown)"
            await interaction.response.send_message(
                f"Notification config updated:\n- Low-risk ping role: {role_str}\n- High-risk mute: **{mute_str}**",
                ephemeral=True,
            )

        @self.tree.command(name="watch_list", description="List all configured sniper targets")
        async def watch_list_cmd(interaction: discord.Interaction) -> None:
            targets = await self.db.list_targets()
            baselines = await self.db.list_baselines()
            if not targets:
                await interaction.response.send_message("No targets configured.", ephemeral=True)
                return

            lines: list[str] = []
            current_niche: str | None = None
            for t in sorted(targets, key=lambda x: (x.niche.lower(), x.id)):
                if t.niche != current_niche:
                    current_niche = t.niche
                    lines.append(f"\n**{t.niche}**")
                state = "ON" if t.enabled else "OFF"
                bl = baselines.get(t.id)
                ref = (
                    f"Manual {t.manual_ref_price:.0f}€"
                    if t.manual_ref_price
                    else (
                        f"P25 {bl.p25_price:.0f}€ / Med {bl.median_price:.0f}€ (n={bl.sample_count})"
                        if bl
                        else "Uncalibrated"
                    )
                )
                lines.append(
                    f"`[{state}]` `{t.id}` ({t.name}) | >={t.min_discount_pct:.0f}% & >={t.min_net_margin_eur:.0f}€ | {ref}"
                )

            embeds = _paginate_lines("Configured Sniper Targets", lines, per_page=14)
            if len(embeds) == 1:
                await interaction.response.send_message(embed=embeds[0], ephemeral=True)
            else:
                await interaction.response.send_message(
                    embed=embeds[0], view=PaginationView(embeds), ephemeral=True
                )

        @self.tree.command(name="watch_inspect", description="Inspect full config and stats of a target")
        @app_commands.describe(target_id="Target ID to inspect")
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
        async def watch_inspect_cmd(interaction: discord.Interaction, target_id: str) -> None:
            target = await self.db.get_target(target_id.strip())
            if target is None:
                await interaction.response.send_message(
                    f"Target `{target_id}` not found.", ephemeral=True
                )
                return

            bl = await self.db.get_baseline(target.id)
            fb_map = await self.db.get_feedback_by_target()
            fb = fb_map.get(target.id, {"total": 0, "good": 0, "bad": 0})
            cat_entry = self.catalogs.get(target.catalog_id)
            cat_str = cat_entry.format_choice_name() if cat_entry else str(target.catalog_id)

            embed = discord.Embed(
                title=f"Target: {target.name} (`{target.id}`)"[:256],
                color=0x2ECC71 if target.enabled else 0x95A5A6,
            )
            embed.add_field(
                name="Status & Niche",
                value=f"{'Enabled' if target.enabled else 'Disabled'} | {target.niche} | `{target.verify_mode}`",
                inline=False,
            )
            embed.add_field(name="Catalog", value=cat_str, inline=True)
            embed.add_field(name="Search Query", value=f"`{target.search_query or '(catalog feed)'}`", inline=True)
            embed.add_field(
                name="Pricing Rules",
                value=(
                    f"Min discount: **>={target.min_discount_pct:.1f}%**\n"
                    f"Min net margin: **>={target.min_net_margin_eur:.0f} €**\n"
                    f"Min price floor: **{target.min_price_eur:.0f} €** | Ship: {target.estimated_shipping_eur:.2f} €\n"
                    f"Max alert price: {f'**<= {target.max_alert_price_eur:.0f} €**' if target.max_alert_price_eur else 'No cap'}\n"
                    f"Manual ref: {f'{target.manual_ref_price:.2f} €' if target.manual_ref_price else 'None (uses P25)'}"
                ),
                inline=False,
            )
            if bl is not None:
                embed.add_field(
                    name="Baseline",
                    value=(
                        f"P25: **{bl.p25_price:.2f} €** | Med: **{bl.median_price:.2f} €** | "
                        f"P75: {bl.p75_price:.2f} € (n={bl.sample_count})\n"
                        f"Updated {_format_relative_ts(bl.updated_at)}"
                    ),
                    inline=False,
                )
            else:
                embed.add_field(name="Baseline", value="Uncalibrated", inline=False)

            req_str = (
                " AND ".join(f"({' / '.join(g[:6])}{'...' if len(g) > 6 else ''})" for g in target.required_groups)
                if target.required_groups
                else "None"
            )
            excl_preview = ", ".join(target.exclude_keywords[:12])
            if len(target.exclude_keywords) > 12:
                excl_preview += f" (+{len(target.exclude_keywords) - 12} more)"
            embed.add_field(name="Required Groups", value=req_str[:1024], inline=False)
            embed.add_field(
                name=f"Exclude Keywords ({len(target.exclude_keywords)})",
                value=(excl_preview or "None")[:1024],
                inline=False,
            )
            embed.add_field(
                name="Feedback",
                value=f"Alerts: {fb['total']} | Good: {fb['good']} | Bad: {fb['bad']}",
                inline=False,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(name="watch_toggle", description="Enable or disable a target by ID")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(target_id="Target ID", enabled="True to enable, False to disable")
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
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

        @self.tree.command(name="watch_add", description="Add a new custom sniper target SKU")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(
            target_id="Unique short ID (e.g. gpu_rtx_4060)",
            name="Display name",
            catalog_id="Vinted catalog (type name or ID to search)",
            search_query="Search query sent to Vinted during calibration",
            required_keywords="Comma-separated required keywords (use | inside a group for OR)",
            exclude_preset="Optional reusable exclusion keyword preset",
            exclude_keywords="Extra comma-separated exclude keywords",
            min_discount_pct="Minimum discount % below P25 (default 25)",
            min_net_margin_eur="Minimum estimated net margin in EUR (default 35)",
            min_price_eur="Minimum listing price floor in EUR (default 20)",
            allowed_sizes="Optional comma-separated liquid sizes (e.g. 41,42,43,44)",
            manual_ref_price="Optional manual market reference price in EUR",
        )
        @app_commands.autocomplete(catalog_id=self._autocomplete_catalog_id)
        @app_commands.choices(
            exclude_preset=[
                app_commands.Choice(name="None", value="none"),
                app_commands.Choice(name="Laptops (chargers/cases/parts)", value="laptops"),
                app_commands.Choice(name="Hardware PC (boxes/coolers/cables)", value="hardware_pc"),
                app_commands.Choice(name="Sneakers & Fashion (laces/boxes)", value="sneakers_fashion"),
            ]
        )
        async def watch_add_cmd(
            interaction: discord.Interaction,
            target_id: str,
            name: str,
            catalog_id: int,
            search_query: str,
            required_keywords: str = "",
            exclude_preset: str = "none",
            exclude_keywords: str = "",
            min_discount_pct: float = 25.0,
            min_net_margin_eur: float = 35.0,
            min_price_eur: float = 20.0,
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

            if await self.db.get_target(clean_id) is not None:
                await interaction.response.send_message(
                    f"Target `{clean_id}` already exists. Use `/watch_edit` to update it safely without losing keywords.",
                    ephemeral=True,
                )
                return

            req_groups = [
                [opt.strip() for opt in grp.split("|") if opt.strip()]
                for grp in required_keywords.split(",")
                if grp.strip()
            ]
            req_groups = [g for g in req_groups if g]

            preset_kws = list(EXCLUDE_PRESETS.get(exclude_preset, ()))
            extra_kws = [kw.strip() for kw in exclude_keywords.split(",") if kw.strip()]
            merged_excludes = list(dict.fromkeys([*preset_kws, *extra_kws]))
            sizes = [sz.strip() for sz in allowed_sizes.split(",") if sz.strip()]

            try:
                target = TargetSKU(
                    id=clean_id,
                    name=name.strip(),
                    niche="Custom",
                    catalog_id=catalog_id,
                    search_query=search_query.strip(),
                    required_groups=req_groups,
                    exclude_keywords=merged_excludes,
                    allowed_sizes=sizes,
                    min_discount_pct=min_discount_pct,
                    min_net_margin_eur=min_net_margin_eur,
                    min_price_eur=min_price_eur,
                    manual_ref_price=manual_ref_price,
                )
                await self.db.upsert_target(target)
            except ValueError as exc:
                await interaction.response.send_message(f"Validation error: {exc}", ephemeral=True)
                return

            await interaction.response.send_message(
                f"Target `{clean_id}` ({target.name}) created with {len(merged_excludes)} exclude keywords. "
                f"Run `/baseline target_id:{clean_id} refresh:True` to calibrate.",
                ephemeral=True,
            )

        @self.tree.command(name="watch_edit", description="Safely edit fields of an existing target")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(
            target_id="Target ID to edit",
            name="New display name",
            min_discount_pct="New min discount %",
            min_net_margin_eur="New min net margin (EUR)",
            min_price_eur="New min price floor (EUR)",
            max_alert_price_eur="Max total price to alert on in EUR (pass 0 to remove cap)",
            estimated_shipping_eur="New estimated shipping (EUR)",
            manual_ref_price="Manual reference price in EUR (pass 0 to clear and use P25)",
            add_excludes="Comma-separated exclude keywords to append",
            remove_excludes="Comma-separated exclude keywords to remove",
            verify_mode="Switch between verify_first and speed_first",
        )
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
        @app_commands.choices(
            verify_mode=[
                app_commands.Choice(name="verify_first (recommended)", value="verify_first"),
                app_commands.Choice(name="speed_first (no detail check)", value="speed_first"),
            ]
        )
        async def watch_edit_cmd(
            interaction: discord.Interaction,
            target_id: str,
            name: str | None = None,
            min_discount_pct: float | None = None,
            min_net_margin_eur: float | None = None,
            min_price_eur: float | None = None,
            max_alert_price_eur: float | None = None,
            estimated_shipping_eur: float | None = None,
            manual_ref_price: float | None = None,
            add_excludes: str | None = None,
            remove_excludes: str | None = None,
            verify_mode: str | None = None,
        ) -> None:
            target = await self.db.get_target(target_id.strip())
            if target is None:
                await interaction.response.send_message(
                    f"Target `{target_id}` not found.", ephemeral=True
                )
                return

            changes: list[str] = []
            if name is not None and name.strip():
                target.name = name.strip()
                changes.append(f"name=`{target.name}`")
            if min_discount_pct is not None:
                target.min_discount_pct = min_discount_pct
                changes.append(f"min_discount_pct={min_discount_pct}%")
            if min_net_margin_eur is not None:
                target.min_net_margin_eur = min_net_margin_eur
                changes.append(f"min_net_margin={min_net_margin_eur}€")
            if min_price_eur is not None:
                target.min_price_eur = min_price_eur
                changes.append(f"min_price={min_price_eur}€")
            if max_alert_price_eur is not None:
                if max_alert_price_eur == 0:
                    target.max_alert_price_eur = None
                    changes.append("max_alert_price=cleared")
                else:
                    target.max_alert_price_eur = max_alert_price_eur
                    changes.append(f"max_alert_price<={max_alert_price_eur}€")
            if estimated_shipping_eur is not None:
                target.estimated_shipping_eur = estimated_shipping_eur
                changes.append(f"shipping={estimated_shipping_eur}€")
            if manual_ref_price is not None:
                if manual_ref_price == 0:
                    target.manual_ref_price = None
                    changes.append("manual_ref=cleared (P25)")
                else:
                    target.manual_ref_price = manual_ref_price
                    changes.append(f"manual_ref={manual_ref_price}€")
            if add_excludes:
                to_add = [kw.strip() for kw in add_excludes.split(",") if kw.strip()]
                existing_norm = {normalize_text(k) for k in target.exclude_keywords}
                added = [kw for kw in to_add if normalize_text(kw) not in existing_norm]
                target.exclude_keywords.extend(added)
                if added:
                    changes.append(f"+{len(added)} excludes")
            if remove_excludes:
                to_rm = {normalize_text(kw.strip()) for kw in remove_excludes.split(",") if kw.strip()}
                before = len(target.exclude_keywords)
                target.exclude_keywords = [
                    kw for kw in target.exclude_keywords if normalize_text(kw) not in to_rm
                ]
                removed = before - len(target.exclude_keywords)
                if removed:
                    changes.append(f"-{removed} excludes")
            if verify_mode is not None:
                target.verify_mode = verify_mode
                changes.append(f"verify_mode={verify_mode}")

            if not changes:
                await interaction.response.send_message("No changes specified.", ephemeral=True)
                return

            try:
                await self.db.upsert_target(target)
            except ValueError as exc:
                await interaction.response.send_message(f"Validation error: {exc}", ephemeral=True)
                return

            await interaction.response.send_message(
                f"Updated `{target.id}`: {', '.join(changes)}.", ephemeral=True
            )

        @self.tree.command(name="watch_remove", description="Delete a sniper target from SQLite")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(target_id="Target ID to delete")
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
        async def watch_remove_cmd(interaction: discord.Interaction, target_id: str) -> None:
            deleted = await self.db.delete_target(target_id.strip())
            if not deleted:
                await interaction.response.send_message(
                    f"Target `{target_id}` not found.", ephemeral=True
                )
                return
            await interaction.response.send_message(
                f"Target `{target_id}` deleted from SQLite.", ephemeral=True
            )

        @self.tree.command(name="scan", description="Trigger an on-demand scan now")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.checks.has_permissions(manage_guild=True)
        @app_commands.describe(
            target_id="Optional single target ID (scans all enabled if omitted)",
            dry_run="Set True to preview matches without sending channel alerts or marking seen",
        )
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
        async def scan_cmd(
            interaction: discord.Interaction,
            target_id: str | None = None,
            dry_run: bool = True,
        ) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            callback = None if dry_run else self._send_deal_alert
            if target_id:
                target = await self.db.get_target(target_id.strip())
                if target is None:
                    await interaction.followup.send(f"Target `{target_id}` not found.", ephemeral=True)
                    return
                deals, stats = await self.engine.scan_target(target, dry_run=dry_run, on_deal=callback)
                outputs = [(deals, stats)]
            else:
                outputs = await self.engine.scan_all_enabled(dry_run=dry_run, on_deal=callback)

            lines: list[str] = []
            total_deals = 0
            for deals, stats in outputs:
                total_deals += len(deals)
                lines.append(
                    f"`{stats.target_id}`: fetched={stats.fetched} clean={stats.stage1_passed} "
                    f"candidates={stats.price_candidates} deals=**{stats.deals_triggered}**"
                )
                for d in deals[:3]:
                    lines.append(
                        f"  ↳ [{d.listing.title[:50]}]({d.listing.url}) "
                        f"**{d.listing.total_price:.0f}€** (-{d.discount_pct:.0f}%, +{d.estimated_net_margin_eur:.0f}€)"
                    )

            mode = "Dry-Run" if dry_run else "Live Scan"
            embeds = _paginate_lines(f"On-Demand {mode} ({total_deals} deals)", lines or ["No enabled targets."])
            if len(embeds) == 1:
                await interaction.followup.send(embed=embeds[0], ephemeral=True)
            else:
                await interaction.followup.send(
                    embed=embeds[0], view=PaginationView(embeds), ephemeral=True
                )

        @self.tree.command(
            name="diagnose",
            description="Show rejection funnel and closest near-miss listings for a target",
        )
        @app_commands.describe(
            target_id="Target ID to diagnose",
            live="Run a fresh dry-run scan right now (Manage Server required)",
        )
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
        async def diagnose_cmd(
            interaction: discord.Interaction,
            target_id: str,
            live: bool = False,
        ) -> None:
            tid = target_id.strip()
            cached_stats = self.engine.last_scan_stats.get(tid)
            needs_live_scrape = live or cached_stats is None
            if needs_live_scrape:
                perms = getattr(interaction.user, "guild_permissions", None)
                if interaction.guild is None or perms is None or not perms.manage_guild:
                    msg = (
                        "You need `Manage Server` permission to trigger a live Vinted scrape."
                        if live
                        else f"No cached scan stats for `{tid}` yet. Wait for the next loop cycle or ask an admin to run `/diagnose live:True`."
                    )
                    await interaction.response.send_message(msg, ephemeral=True)
                    return

            await interaction.response.defer(ephemeral=True, thinking=True)
            target = await self.db.get_target(tid)
            if target is None:
                await interaction.followup.send(f"Target `{tid}` not found.", ephemeral=True)
                return

            stats = cached_stats
            if needs_live_scrape or stats is None:
                _, stats = await self.engine.scan_target(target, dry_run=True)

            bl = await self.db.get_baseline(tid)
            bl_text = (
                f"P25 **{bl.p25_price:.2f} €** | Med {bl.median_price:.2f} € (n={bl.sample_count}, {_format_relative_ts(bl.updated_at)})"
                if bl
                else "None"
            )
            embed = discord.Embed(title=f"Diagnostics: {target.name} (`{tid}`)"[:256], color=0x3498DB)
            embed.add_field(name="Baseline", value=bl_text, inline=False)
            embed.add_field(
                name="Last Scan Funnel",
                value=(
                    f"Fetched: {stats.fetched} → New: {stats.new_items} → "
                    f"Stage1 Clean: {stats.stage1_passed} → Price Candidates: {stats.price_candidates} → "
                    f"Verified Deals: **{stats.deals_triggered}**\n"
                    f"Scanned {_format_relative_ts(self.engine.last_scan_at.get(tid))}"
                ),
                inline=False,
            )
            if stats.rejection_reasons:
                top_rej = "\n".join(
                    f"- `{reason}`: {count}" for reason, count in stats.rejection_reasons.most_common(6)
                )
                embed.add_field(name="Top Rejection Reasons", value=top_rej[:1024], inline=False)
            if stats.near_misses:
                nm_lines = [
                    f"- [{nm.title[:48]}]({nm.url}) — **{nm.total_price:.0f}€** "
                    f"(-{nm.discount_pct:.1f}%, net {nm.estimated_net_margin_eur:+.0f}€ vs {nm.reference_price:.0f}€)"
                    for nm in stats.near_misses[:5]
                ]
                embed.add_field(name="Closest Near-Misses", value="\n".join(nm_lines)[:1024], inline=False)
            await interaction.followup.send(embed=embed, ephemeral=True)

        @self.tree.command(name="baseline", description="View or refresh P25/Median market baselines")
        @app_commands.describe(
            target_id="Optional single target ID",
            refresh="Set True to fetch fresh market samples from Vinted now (Manage Server)",
        )
        @app_commands.autocomplete(target_id=self._autocomplete_target_id)
        async def baseline_cmd(
            interaction: discord.Interaction,
            target_id: str | None = None,
            refresh: bool = False,
        ) -> None:
            if refresh:
                perms = getattr(interaction.user, "guild_permissions", None)
                if interaction.guild is None or perms is None or not perms.manage_guild:
                    await interaction.response.send_message(
                        "You need `Manage Server` permission inside a server to refresh baselines.",
                        ephemeral=True,
                    )
                    return

            await interaction.response.defer(ephemeral=True, thinking=True)
            refresh_note = ""
            if refresh:
                res = await self.engine.calibrate_all(pages=1, only_stale=False, target_id=target_id)
                ok_ids = [tid for tid, bl in res.items() if bl is not None]
                fail_ids = [tid for tid, bl in res.items() if bl is None]
                refresh_note = f"Refreshed: **{len(ok_ids)} OK**"
                if fail_ids:
                    refresh_note += f", **{len(fail_ids)} insufficient samples** ({', '.join(f'`{x}`' for x in fail_ids)})"

            baselines = await self.db.list_baselines()
            if target_id:
                bl = baselines.get(target_id.strip())
                if bl is None:
                    msg = f"No baseline stored for `{target_id}`."
                    if refresh_note:
                        msg += f"\n{refresh_note}"
                    await interaction.followup.send(msg, ephemeral=True)
                    return
                await interaction.followup.send(
                    f"**{bl.target_id}**: P25 **{bl.p25_price:.2f} €** | "
                    f"Median **{bl.median_price:.2f} €** | P75 {bl.p75_price:.2f} € "
                    f"(n={bl.sample_count}, range {bl.min_clean_price:.0f}-{bl.max_clean_price:.0f} €, "
                    f"updated {_format_relative_ts(bl.updated_at)})"
                    + (f"\n{refresh_note}" if refresh_note else ""),
                    ephemeral=True,
                )
                return

            if not baselines:
                await interaction.followup.send(
                    "No baselines calibrated yet. Run `/baseline refresh:True`."
                    + (f"\n{refresh_note}" if refresh_note else ""),
                    ephemeral=True,
                )
                return

            lines = [
                f"`{tid}`: P25 **{bl.p25_price:.2f} €** | Med **{bl.median_price:.2f} €** "
                f"(n={bl.sample_count}, {_format_relative_ts(bl.updated_at)})"
                for tid, bl in sorted(baselines.items())
            ]
            if refresh_note:
                lines.insert(0, f"{refresh_note}\n")
            embeds = _paginate_lines("Market Baselines (Vinted.pt)", lines, per_page=14)
            if len(embeds) == 1:
                await interaction.followup.send(embed=embeds[0], ephemeral=True)
            else:
                await interaction.followup.send(
                    embed=embeds[0], view=PaginationView(embeds), ephemeral=True
                )
