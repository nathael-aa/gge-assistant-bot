import logging
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import commands

import observability as obs
from utils import (
    GgeTrackerLinkView,
    PaginationView,
    add_ggetracker_button,
    build_ggetracker_url,
    get_api_headers,
    get_server_config,
    neutralize,
    setup_embed_footer,
    t,
)

logger = logging.getLogger("GGE_Bot")


def rank_change(rank, previous_rank) -> str:
    """Move since the previous stored day of the season: ' ▲3', ' ▼2', ' 🆕' (not ranked then) or ''."""
    if previous_rank is None:
        return " 🆕"
    if rank < previous_rank:
        return f" ▲{previous_rank - rank}"
    if rank > previous_rank:
        return f" ▼{rank - previous_rank}"
    return ""


class KingdomsLeagueCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.api_base = "https://api.gge-tracker.com/api/v1"
        self.clr_kl = discord.Color.from_rgb(255, 196, 0)

    kingdom_group = app_commands.Group(name="kingdom", description="Commands related to the kingdoms")

    @kingdom_group.command(name="league", description="Kingdoms League season ranking of your server")
    @app_commands.describe(search="Part of a player name (or alliance name) to find beyond the top 100")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.choices(
        ranking=[
            app_commands.Choice(name="Players", value="players"),
            app_commands.Choice(name="Alliances", value="alliances"),
        ]
    )
    async def kingdoms_league(
        self,
        interaction: discord.Interaction,
        ranking: app_commands.Choice[str] = None,
        search: app_commands.Range[str, 1, 40] = None,
    ):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, _ = await get_server_config(interaction)
        kind = ranking.value if ranking else "players"
        headers = await get_api_headers(interaction)
        # Latest stored day of the current season when no day is given; 100 rows is the API maximum per call
        params = {"size": 100}
        if search:
            params["player_name" if kind == "players" else "alliance_name"] = search  # partial, case-insensitive

        try:
            async with self.bot.session.get(
                f"{self.api_base}/kingdoms-league/{kind}", headers=headers, params=params, timeout=15
            ) as r:
                if r.status != 200:
                    return await interaction.followup.send(
                        t(langue, "kl_no_data", defaut="{e_information} No Kingdoms League ranking on this server yet.")
                    )
                data = await r.json()
        except Exception as e:
            logger.error(f"❌ [KingdomsLeague] Erreur API {kind} : {e}")
            obs.record_error(source="command", scope="kingdoms_league", exception=e, cog="kingdoms_league")
            return await interaction.followup.send(
                t(langue, "ev_err_tech", e=str(e), defaut=f"{{e_error}} Technical error: {e}")
            )

        rows = data.get(kind) or []
        if not rows and search:
            return await interaction.followup.send(
                t(
                    langue,
                    "kl_no_match",
                    name=neutralize(search),
                    defaut=f"{{e_information}} No **{search}** in the Kingdoms League ranking.",
                )
            )
        if not rows:
            return await interaction.followup.send(
                t(langue, "kl_no_data", defaut="{e_information} No Kingdoms League ranking on this server yet.")
            )

        lignes = []
        for row in rows:
            name = row.get("player_name") or row.get("alliance_name") or "?"
            medals = f"🥇{row.get('gold', 0)} 🥈{row.get('silver', 0)} 🥉{row.get('bronze', 0)}"
            line = f"**#{row['rank']}**{rank_change(row['rank'], row.get('previous_rank'))} {name}"
            if kind == "players":
                line += f" *[{row.get('alliance_name') or '—'}]* · 👑 {row.get('title', '?')}"
            lignes.append(f"{line} · {medals}")

        try:
            ts = int(datetime.fromisoformat(data["day"]).replace(tzinfo=UTC).timestamp())
        except Exception:
            ts = int(discord.utils.utcnow().timestamp())

        titre = t(
            langue,
            f"kl_title_{kind}",
            defaut="👑 Kingdoms League | Players" if kind == "players" else "👑 Kingdoms League | Alliances",
        )
        desc = t(
            langue,
            "kl_day",
            season=data.get("season_id", "?"),
            ts=ts,
            defaut=f"*Season {data.get('season_id', '?')} · ranking of <t:{ts}:D>*",
        )
        tracker_url = build_ggetracker_url("/kingdoms-league", campaign="kl_rank")

        per_page = 20
        nb_pages = (len(lignes) - 1) // per_page + 1
        embeds = []
        for i in range(0, len(lignes), per_page):
            embed = discord.Embed(
                title=f"{titre} (Page {i // per_page + 1}/{nb_pages})",
                description=f"{desc}\n\n" + "\n".join(lignes[i : i + per_page]),
                color=self.clr_kl,
                url=tracker_url,
            )
            await setup_embed_footer(embed, interaction, langue)
            embeds.append(embed)

        if len(embeds) == 1:
            await interaction.followup.send(embed=embeds[0], view=GgeTrackerLinkView(tracker_url))
        else:
            view = PaginationView(embeds)
            add_ggetracker_button(view, tracker_url)
            view.message = await interaction.followup.send(embed=embeds[0], view=view, wait=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(KingdomsLeagueCog(bot))
