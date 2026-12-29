"""Counts what the bot posts on each server and, a week after setup, asks each server once for a Top.gg review.

The players who only read the automatic alerts never run a command, so they never see the vote prompt: the
review request shows them what the bot did for them that week, and a button under the reports and news lets
them support it.
"""

import asyncio
import logging
import time

import discord
from discord.ext import commands, tasks

import observability as obs
from cogs.configuration import alert_channels
from utils import CONFIG_DIR, TOPGG_REVIEW_URL, TOPGG_VOTE_URL, load_json_async, save_json_async, setup_embed_footer, t

logger = logging.getLogger("GGE_Bot")

REVIEW_FILE = CONFIG_DIR / "review_prompt.json"
WEEK_S = 7 * 86400
MIN_POSTS = 5  # a quieter week shows too little: the server is asked after a busier one
MAX_PER_RUN = 10  # every server reaches its first week together after the deploy: spread over the hours
SEND_SPACING_S = 1.0
KINDS = {
    "isles": "🌊 Storm Islands alerts: **{n}**",
    "forts": "🏰 Storm fort alerts: **{n}**",
    "events": "📅 Event alerts: **{n}**",
    "reports": "📊 End-of-event reports: **{n}**",
    "radar": "📡 Radar alerts: **{n}**",
    "news": "📰 GGE news: **{n}**",
    "offers": "🛒 Shop offers: **{n}**",
}

# shortcut: counted in memory and saved every hour, a restart loses the posts of the hour; fine for a weekly total.
_counts: dict[str, dict[str, int]] = {}


def count_post(channel, kind: str) -> None:
    """Notes one message posted on a server channel (never a DM), for its weekly review request."""
    guild = getattr(channel, "guild", None)
    if guild is not None:
        kinds = _counts.setdefault(str(guild.id), {})
        kinds[kind] = kinds.get(kind, 0) + 1


def support_view(langue: str) -> discord.ui.View:
    """A link to the vote page, under messages the bot already sends: it adds no message."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=t(langue, "support_btn", defaut="⭐ Support the bot"), url=TOPGG_VOTE_URL))
    return view


def review_embed(langue: str, counts: dict[str, int]) -> discord.Embed:
    lines = "\n".join(
        t(langue, f"review_line_{kind}", n=counts[kind], defaut=text)
        for kind, text in KINDS.items()
        if counts.get(kind)
    )
    return discord.Embed(
        title=t(langue, "review_title", defaut="📊 A week with GGE Assistant"),
        description=t(
            langue,
            "review_desc",
            lines=lines,
            defaut="Over the last 7 days, GGE Assistant posted on this server:\n{lines}\n\n"
            "If it helps your alliance, a review on Top.gg helps other alliances find it. It only takes a minute!",
        ),
        color=0xF1C40F,
    )


def review_view(langue: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label=t(langue, "review_prompt_btn", defaut="Leave a review"), url=TOPGG_REVIEW_URL, emoji="⭐"
        )
    )
    view.add_item(discord.ui.Button(label=t(langue, "vote_prompt_btn", defaut="Vote (1 click)"), url=TOPGG_VOTE_URL))
    return view


class Soutien(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.review_loop.start()

    async def cog_unload(self):
        self.review_loop.cancel()

    @tasks.loop(hours=1)
    async def review_loop(self):
        obs.set_task_name("review_loop")
        try:
            await self.run_once(time.time())
        except Exception as e:
            logger.error(f"❌ [Soutien] Erreur de la demande d'avis : {e}")
            obs.record_error(source="task", scope="review_loop", exception=e, cog="soutien")

    @review_loop.before_loop
    async def before_review_loop(self):
        await self.bot.wait_until_ready()

    async def run_once(self, now: float) -> None:
        global _counts
        pending, _counts = _counts, {}
        data = await load_json_async(REVIEW_FILE, {}, "review_prompt")
        for guild_id, kinds in pending.items():
            entry = data.setdefault(guild_id, {"since": now, "counts": {}})
            for kind, n in kinds.items():
                entry["counts"][kind] = entry["counts"].get(kind, 0) + n

        # The week starts when a server first has an alert channel, so about when /server-setup ran.
        targets = {}
        for channel_id, langue in (await alert_channels()).items():
            channel = self.bot.get_channel(channel_id)
            if channel is not None and getattr(channel, "guild", None) is not None:
                targets[str(channel.guild.id)] = (channel, langue)
                data.setdefault(str(channel.guild.id), {"since": now, "counts": {}})

        sent = 0
        for guild_id, entry in data.items():
            if entry.get("asked") or now - entry["since"] < WEEK_S or guild_id not in targets:
                continue
            if getattr(self.bot, "maintenance_mode", False) or sent >= MAX_PER_RUN:
                break
            if sum(entry["counts"].values()) < MIN_POSTS:
                entry.update(since=now, counts={})
                continue
            channel, langue = targets[guild_id]
            embed = review_embed(langue, entry["counts"])
            await setup_embed_footer(embed, None, langue)
            try:
                await channel.send(embed=embed, view=review_view(langue))
                sent += 1
            except (discord.Forbidden, discord.NotFound):
                pass  # the alerts module drops this channel on its own: no review request there, ever
            except Exception as e:
                logger.warning(f"⚠️ [Soutien] Demande d'avis non envoyée sur {guild_id} : {e}")
                continue
            entry["asked"] = now
            await asyncio.sleep(SEND_SPACING_S)

        await save_json_async(REVIEW_FILE, data)
        if sent:
            logger.info(f"⭐ [Soutien] Demande d'avis envoyée sur {sent} serveur(s).")


async def setup(bot):
    await bot.add_cog(Soutien(bot))
