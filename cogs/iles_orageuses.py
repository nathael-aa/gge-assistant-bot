import asyncio
import logging
import time
import traceback
import urllib.parse
from datetime import datetime

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import observability as obs
from utils import (
    DICT_EMOJIS,
    SERVEURS_DIR,
    GgeTrackerLinkView,
    GuardedView,
    PaginationView,
    _get_api_timestamp,
    add_ggetracker_button,
    build_ggetracker_url,
    find_player_in_cache,
    format_num,
    get_api_headers,
    get_cached_data,
    get_discord_timestamp,
    get_guild_config,
    get_server_config,
    joueur_autocomplete,
    load_json_async,
    prompt_vote_if_lucky,
    save_json_async,
    setup_embed_footer,
    t,
)

logger = logging.getLogger("GGE_Bot")

STORM_CONFIG_PATH = SERVEURS_DIR / "storm_alerts.json"
# Alerts still being updated (pending -> spawned -> captured), kept across restarts.
ACTIVE_ALERTS_PATH = SERVEURS_DIR / "storm_active_alerts.json"


def _fmt_net_err(exc: Exception) -> str:
    msg = str(exc).strip()
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"TimeoutError ({msg})" if msg else "TimeoutError (délai dépassé)"
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


# ===========================================
# 💾 GESTION DE LA SAUVEGARDE
# ===========================================
async def load_storm_config():
    return await load_json_async(STORM_CONFIG_PATH, {"guilds": {}, "notified": []}, "load_storm_config")


async def save_storm_config(data):
    await save_json_async(STORM_CONFIG_PATH, data, ensure_ascii=False)


# ===========================================
# ⚙️ MAPPINGS (FORTS ET ÎLES)
# ===========================================
FORT_LEVELS_MAPPING = {
    10: {"lvl": 40, "desc": "40"},
    11: {"lvl": 50, "desc": "50"},
    7: {"lvl": 60, "desc": "60"},
    12: {"lvl": 60, "desc": f"60 {DICT_EMOJIS.get('e_std_shield', '🛡️')}"},
    8: {"lvl": 70, "desc": "70"},
    13: {"lvl": 70, "desc": f"70 {DICT_EMOJIS.get('e_std_shield', '🛡️')}"},
    9: {"lvl": 80, "desc": "80"},
    14: {"lvl": 80, "desc": f"80 {DICT_EMOJIS.get('e_std_shield', '🛡️')}"},
}

ISLE_RESOURCE_MAPPING = {
    1: {"key": "storm_res_wood", "def": "Wood", "qty": f"40,000 {DICT_EMOJIS.get('e_wood', '🪵')}"},
    4: {"key": "storm_res_wood", "def": "Wood", "qty": f"20,000 {DICT_EMOJIS.get('e_wood', '🪵')}"},
    2: {"key": "storm_res_stone", "def": "Stone", "qty": f"40,000 {DICT_EMOJIS.get('e_stone', '🪨')}"},
    5: {"key": "storm_res_stone", "def": "Stone", "qty": f"20,000 {DICT_EMOJIS.get('e_stone', '🪨')}"},
    3: {"key": "storm_res_aqua", "def": "Aquamarine", "qty": f"52,000 {DICT_EMOJIS.get('e_aquamarine_brut', '💎')}"},
    6: {"key": "storm_res_aqua", "def": "Aquamarine", "qty": f"11,500 {DICT_EMOJIS.get('e_aquamarine_brut', '💎')}"},
}


def get_isle_name(isle_id, langue):
    res_data = ISLE_RESOURCE_MAPPING.get(isle_id)
    if not res_data:
        return t(langue, "storm_res_unknown", defaut="Unknown Island")
    name = t(langue, res_data["key"], defaut=res_data["def"])
    return f"{name} ({res_data['qty']})"


def get_month_name(month_num_str, langue="fr"):
    return t(langue, f"month_{month_num_str}", defaut=month_num_str)


# ===========================================
# 🖼️ VUES (UI INTERACTIVE)
# ===========================================
class RefreshOnlyView(GuardedView):
    def __init__(self, callback_func, langue="fr", timeout=3600):
        super().__init__(timeout=timeout)
        self.message = None
        self.refresh_btn = discord.ui.Button(
            style=discord.ButtonStyle.primary,
            emoji=DICT_EMOJIS.get("e_refresh", "🔄"),
            label=t(langue, "btn_refresh", defaut="Refresh"),
        )
        self.refresh_btn.callback = callback_func
        self.add_item(self.refresh_btn)

    async def on_timeout(self):
        for child in self.children:
            if getattr(child, "url", None) is None:
                child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class LocalPaginationView(GuardedView):
    def __init__(self, embeds, timeout=3600):
        super().__init__(timeout=timeout)
        self.embeds = embeds
        self.current_page = 0
        self.message = None
        self.btn_prev.emoji = DICT_EMOJIS.get("e_last", "⏮️")
        self.btn_next.emoji = DICT_EMOJIS.get("e_next", "⏭️")
        self.update_buttons()

    async def on_timeout(self):
        for child in self.children:
            if getattr(child, "url", None) is None:
                child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    def update_buttons(self):
        self.btn_prev.disabled = self.current_page == 0
        self.btn_next.disabled = self.current_page == len(self.embeds) - 1

    @discord.ui.button(style=discord.ButtonStyle.secondary, custom_id="page_prev")
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page -= 1
        self.update_buttons()
        if not self.message:
            self.message = interaction.message
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

    @discord.ui.button(style=discord.ButtonStyle.secondary, custom_id="page_next")
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page += 1
        self.update_buttons()
        if not self.message:
            self.message = interaction.message
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)


class AquamarineSelectView(GuardedView):
    def __init__(
        self,
        interaction,
        player,
        alliance_name,
        actualisation_dt,
        langue,
        clr,
        sorted_months,
        monthly_finals,
        gt_cargo,
        gt_am,
        tracker_url: str = None,
    ):
        super().__init__(timeout=3600)
        self.interaction = interaction
        self.player = player
        self.alliance_name = alliance_name
        self.actualisation_dt = actualisation_dt
        self.langue = langue
        self.clr = clr
        self.sorted_months = sorted_months
        self.monthly_finals = monthly_finals
        self.gt_cargo = gt_cargo
        self.gt_am = gt_am
        self.tracker_url = tracker_url
        self.message = None

        options = []
        for i, m_key in enumerate(sorted_months[:25]):
            annee, mois_num = m_key.split("-")
            nom_mois = f"{get_month_name(mois_num, langue)} {annee}"

            options.append(discord.SelectOption(label=nom_mois, value=m_key, default=(i == 0), emoji="📅"))

        placeholder_txt = t(langue, "ev_aqua_select_placeholder", defaut="Sélectionnez un mois...")
        self.select = discord.ui.Select(placeholder=placeholder_txt, options=options)
        self.select.callback = self.on_select
        self.add_item(self.select)

        if tracker_url:
            add_ggetracker_button(self, tracker_url)

        self.current_month = sorted_months[0]

    async def on_select(self, interaction: discord.Interaction):
        self.current_month = self.select.values[0]

        for opt in self.select.options:
            opt.default = opt.value == self.current_month

        if not self.message:
            self.message = interaction.message

        embed = await self.generate_embed(self.current_month)
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self):
        for child in self.children:
            if getattr(child, "url", None) is None:
                child.disabled = True
        if hasattr(self, "message") and self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def generate_embed(self, month_key):
        annee, mois_num = month_key.split("-")
        nom_mois = f"{get_month_name(mois_num, self.langue)} {annee}"

        final_sn = self.monthly_finals[month_key]
        m_metrics = final_sn["metrics"]

        gt_c = f"{self.gt_cargo:,}".replace(",", " ")
        gt_a = f"{self.gt_am:,}".replace(",", " ")

        p_f = f"{m_metrics.get(100, 0):,}".replace(",", " ")
        a_f = f"{m_metrics.get(15, 0):,}".replace(",", " ")
        i_f = f"{m_metrics.get(16, 0):,}".replace(",", " ")
        f_f = f"{m_metrics.get(17, 0):,}".replace(",", " ")
        w_f = f"{m_metrics.get(18, 0):,}".replace(",", " ")
        d_f = f"{m_metrics.get(19, 0):,}".replace(",", " ")

        lbl_date = t(self.langue, "guerre_lbl_date_data", defaut="⏱️ **Données datées de :**")

        profil_desc = t(
            self.langue,
            "ev_prof_desc",
            p=self.player,
            a=self.alliance_name,
            defaut=f"**Joueur :** {self.player}\n**Alliance :** {self.alliance_name}",
        )

        embed = discord.Embed(
            title=t(
                self.langue,
                "ev_aqua_cumul_title",
                player=self.player,
                defaut=f"{{e_stats}} Historique Îles Orageuses de {self.player}",
            ),
            description=f"{lbl_date} <t:{int(self.actualisation_dt.timestamp())}:F> (<t:{int(self.actualisation_dt.timestamp())}:R>)\n\n{profil_desc}\n",
            color=self.clr,
            url=self.tracker_url,
        )

        stats_globales = t(
            self.langue,
            "ev_aqua_cumul_stats",
            gtc=gt_c,
            gta=gt_a,
            pf=p_f,
            defaut=(
                f"🏆 **Total Historique Cargo :** `{gt_c}` {{e_aquamarinedepenser}}\n"
                f"📈 **Total Historique Aigue-Marine :** `{gt_a}` {{e_aquamarinetotalcollectee}}"
            ),
        )

        if "`" not in stats_globales:
            stats_globales = stats_globales.replace(gt_c, f"`{gt_c}`").replace(gt_a, f"`{gt_a}`")

        embed.add_field(
            name=t(
                self.langue,
                "ev_aqua_cumul_overview",
                defaut="{e_icon_world} **Vue d'ensemble historique**",
            ),
            value=stats_globales,
            inline=False,
        )

        details_txt = t(
            self.langue,
            "ev_aqua_cumul_details",
            pf=p_f,
            af=a_f,
            i_f=i_f,
            f_f=f_f,
            wf=w_f,
            df=d_f,
            defaut=(
                f"**Score Final Cargo :** `{p_f}` {{e_pointscargo}}\n\n"
                f"{{e_aquamarinetotalcollectee}} **Aigue-marine collectées :** `{a_f}`\n"
                f" ↳ {{e_aquamarineiles}} *Dans les îles à ressources :* `{i_f}`\n"
                f" ↳ {{e_aquamarineforts}} *Dans les forts orageux :* `{f_f}`\n"
                f" ↳ {{e_aquamarinegagnerjcj}} *Gagné en JcJ :* `{w_f}`\n\n"
                f"{{e_aquamarinedepenser}} **Dépensé en points cargo :** `{d_f}`"
            ),
        )

        for val in [p_f, a_f, i_f, f_f, w_f, d_f]:
            if val and f"`{val}`" not in details_txt:
                details_txt = details_txt.replace(val, f"`{val}`")

        embed.add_field(
            name=t(
                self.langue, "ev_aqua_cumul_archive", m=nom_mois, defaut=f"**📜 Archives de l'édition ({nom_mois})**"
            ),
            value=details_txt,
            inline=False,
        )

        await setup_embed_footer(embed, self.interaction, self.langue)
        return embed


# ===========================================
# 🚀 MODULE PRINCIPAL
# ===========================================
class IlesOrageusesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.clr_forts = discord.Color.from_rgb(230, 126, 34)
        self.clr_isles = discord.Color.from_rgb(64, 224, 208)
        self.clr_occupier = discord.Color.from_rgb(137, 196, 199)
        self.clr_status = discord.Color.from_rgb(132, 206, 209)
        self.clr_setup = discord.Color.from_rgb(144, 232, 219)
        self.clr_aqua = discord.Color.from_rgb(226, 235, 252)
        self.clr_joueur_cumul = discord.Color.from_rgb(172, 192, 205)
        self.clr_joueur_dernier = discord.Color.from_rgb(192, 214, 228)
        self.api_base = "https://api.gge-tracker.com/api/v1/"
        self.active_alerts = []
        self._saved_alerts: list = []
        self._last_edit_by_channel: dict[int, float] = {}

    async def _restore_active_alerts(self):
        """Reload the alerts that were still being updated before a restart (deploy, crash)."""
        restored = []
        for item in await load_json_async(ACTIVE_ALERTS_PATH, [], "load_storm_active_alerts"):
            try:
                channel = self.bot.get_partial_messageable(item.pop("channel_id"))
                item["message"] = channel.get_partial_message(item.pop("message_id"))
                item["embed"] = discord.Embed.from_dict(item["embed"])
                restored.append(item)
            except Exception as e:
                logger.warning(f"⚠️ [Storms Alerts] Alerte active illisible ignorée : {e}")
        self.active_alerts = restored
        if restored:
            logger.info(f"♻️ [Storms Alerts] {len(restored)} alerte(s) active(s) restaurée(s).")

    async def _save_active_alerts(self):
        payload = [
            {
                **{k: v for k, v in alert.items() if k not in ("message", "embed")},
                "channel_id": alert["message"].channel.id,
                "message_id": alert["message"].id,
                "embed": alert["embed"].to_dict(),
            }
            for alert in self.active_alerts
            if alert.get("message") is not None
        ]
        if payload != self._saved_alerts:
            await save_json_async(ACTIVE_ALERTS_PATH, payload, ensure_ascii=False)
            self._saved_alerts = payload

    storm_group = app_commands.Group(name="storm", description="Commands for the Storm Islands event")

    async def _fetch_storm_api(self, url: str, headers: dict, params: dict, label: str, gge_server: str) -> dict:
        for attempt in range(2):
            try:
                async with self.bot.session.get(url, headers=headers, params=params, timeout=18) as r:
                    if r.status == 200:
                        return await r.json()
                    logger.warning(f"⚠️ [Storms Alerts] Code {r.status} API ({label}). Serveur: {gge_server}")
                    return {}
            except (TimeoutError, aiohttp.ClientOSError, ConnectionResetError) as e:
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                logger.warning(f"⚠️ [Storms Alerts] Réseau/Timeout API ({label}) pour {gge_server} : {_fmt_net_err(e)}")
            except Exception as e:
                logger.error(f"❌ [Storms Alerts] Erreur API ({label}) pour {gge_server} : {_fmt_net_err(e)}")
                break
        return {}

    async def _send_with_retry(
        self, channel: discord.abc.Messageable, content: str = None, embed: discord.Embed = None
    ):
        for attempt in range(2):
            try:
                return await channel.send(content=content, embed=embed)
            except (discord.Forbidden, discord.NotFound):
                raise
            except (aiohttp.ClientOSError, ConnectionResetError, TimeoutError):
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise

    async def _edit_with_retry(self, message: discord.Message, embed: discord.Embed) -> bool:
        """Édite un message en respectant la limite Discord (5 PATCH / 5s par salon).

        Retourne False uniquement si le message/salon n'est plus accessible (Forbidden/NotFound).
        """
        channel_id = message.channel.id
        wait = 1.2 - (time.monotonic() - self._last_edit_by_channel.get(channel_id, 0.0))
        if wait > 0:
            await asyncio.sleep(wait)

        for attempt in range(2):
            try:
                await message.edit(embed=embed)
                return True
            except (discord.Forbidden, discord.NotFound):
                return False
            except (aiohttp.ClientOSError, ConnectionResetError, TimeoutError) as e:
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                logger.warning(
                    f"⚠️ [Storms Alerts] Réseau/Timeout édition message {message.id} (salon {channel_id}) : {_fmt_net_err(e)}"
                )
                return True
            except Exception as e:
                logger.warning(
                    f"⚠️ [Storms Alerts] Erreur édition message {message.id} (salon {channel_id}) : {_fmt_net_err(e)}"
                )
                return True
            finally:
                self._last_edit_by_channel[channel_id] = time.monotonic()
        return True

    # -------------------------------------------
    # 🔍 COMMANDES DE RECHERCHE ET CLASSEMENT
    # -------------------------------------------
    @storm_group.command(name="forts", description="Search for storm forts based on your criteria")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.choices(
        availability=[
            app_commands.Choice(name="Available Now", value=1),
            app_commands.Choice(name="In < 5 mins", value=2),
            app_commands.Choice(name="In < 1 hour", value=3),
            app_commands.Choice(name="All", value=0),
        ]
    )
    @app_commands.describe(
        availability="When the fort will be attackable (Default: Available Now)",
        lvl40="Include level 40 forts",
        lvl50="Include level 50 forts",
        lvl60="Include level 60 forts",
        lvl70="Include level 70 forts",
        lvl80="Include level 80 forts",
        min_attacks="Minimum attacks left (0-10)",
    )
    async def storm_forts(
        self,
        interaction: discord.Interaction,
        availability: int = 1,
        lvl40: bool = False,
        lvl50: bool = False,
        lvl60: bool = False,
        lvl70: bool = False,
        lvl80: bool = False,
        min_attacks: app_commands.Range[int, 0, 10] = 0,
    ):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)
        headers = await get_api_headers(interaction)
        tracker_url = build_ggetracker_url("/storm-tracker", campaign="storm_forts")

        async def fetch_and_build_view(current_inter: discord.Interaction, is_refresh: bool):
            isle_ids = []
            if lvl40:
                isle_ids.append(10)
            if lvl50:
                isle_ids.append(11)
            if lvl60:
                isle_ids.extend([7, 12])
            if lvl70:
                isle_ids.extend([8, 13])
            if lvl80:
                isle_ids.extend([9, 14])

            if not isle_ids:
                isle_ids = [7, 8, 9, 10, 11, 12, 13, 14]

            params = {
                "page": 1,
                "size": 500,
                "minAttacksLeft": min_attacks,
                "filterByIsleIds": f"[{','.join(map(str, isle_ids))}]",
                "orderDirection": "desc",
            }
            if availability != 0:
                params["filterByAvailability"] = availability

            url = f"{self.api_base}storms/forts"

            try:
                async with self.bot.session.get(url, headers=headers, params=params, timeout=15) as r:
                    if r.status != 200:
                        msg = t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API.")
                        return await current_inter.followup.send(msg, ephemeral=is_refresh)
                    data = await r.json()
            except Exception as e:
                logger.error(f"❌ [Storms] Erreur connexion API {url}: {_fmt_net_err(e)}")
                obs.record_error(source="command", scope="storm_forts", exception=e, cog="storms")
                return await current_inter.followup.send(
                    t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API."),
                    ephemeral=is_refresh,
                )

            forts = data.get("forts", [])
            if not forts:
                msg = t(langue, "cmd_storm_no_forts", defaut="{e_information} No forts match your criteria.")
                return await current_inter.followup.send(msg, ephemeral=is_refresh)

            forts_filtres = []
            for fort in forts:
                fort_info = FORT_LEVELS_MAPPING.get(fort.get("isle_id"))
                if fort_info:
                    forts_filtres.append((fort_info["desc"], fort))

            if availability in [2, 3]:

                def sort_by_spawn(item):
                    desc, fort = item
                    try:
                        dt = datetime.fromisoformat(fort.get("available_at", "").replace("Z", "+00:00"))
                        return (int(dt.timestamp()), -fort.get("isle_id", 0))
                    except Exception:
                        return (9999999999, -fort.get("isle_id", 0))

                forts_filtres.sort(key=sort_by_spawn)
            else:
                forts_filtres.sort(key=lambda x: (x[0], x[1].get("attacks_left", 0)), reverse=True)

            embeds = []
            items_par_page = 15
            total_pages = (len(forts_filtres) - 1) // items_par_page + 1
            titre_base = t(langue, "cmd_storm_forts_title", defaut="{e_aquamarineforts} Available Storm Forts")
            last_update = f"\n*{{e_time}} {t(langue, 'storm_last_refreshed', defaut='Last refreshed:')} <t:{int(datetime.now().timestamp())}:T>*"
            lbl_att_left = t(langue, "storm_att_left", defaut="att. left")

            for i in range(0, len(forts_filtres), items_par_page):
                page_items = forts_filtres[i : i + items_par_page]
                numero_page = (i // items_par_page) + 1
                embed = discord.Embed(
                    title=f"{titre_base} (Page {numero_page}/{total_pages})",
                    color=self.clr_forts,
                    url=tracker_url,
                )

                lignes_description = []
                for desc, fort in page_items:
                    attaques = fort.get("attacks_left", 0)
                    x, y = fort.get("position_x", 0), fort.get("position_y", 0)
                    time_str = ""
                    if availability in [2, 3]:
                        try:
                            dt = datetime.fromisoformat(fort.get("available_at", "").replace("Z", "+00:00"))
                            time_str = f" | {{e_time}} <t:{int(dt.timestamp())}:R>"
                        except Exception:
                            pass
                    lignes_description.append(
                        f"**Lvl. {desc}** | {{e_compass}} `({x}:{y})` | {{e_attaque}} {attaques} {lbl_att_left}{time_str}"
                    )

                embed.description = ("\n".join(lignes_description) + "\n" + last_update).format(**DICT_EMOJIS)
                await setup_embed_footer(embed, interaction, langue)
                embeds.append(embed)

            async def refresh_callback(btn_inter: discord.Interaction):
                await btn_inter.response.defer()
                await fetch_and_build_view(btn_inter, is_refresh=True)

            view = LocalPaginationView(embeds) if len(embeds) > 1 else RefreshOnlyView(refresh_callback, langue)
            if isinstance(view, LocalPaginationView):
                refresh_btn = discord.ui.Button(
                    style=discord.ButtonStyle.primary,
                    emoji=DICT_EMOJIS.get("e_refresh", "🔄"),
                    label=t(langue, "btn_refresh", defaut="Refresh"),
                )
                refresh_btn.callback = refresh_callback
                view.add_item(refresh_btn)
            add_ggetracker_button(view, tracker_url)

            if is_refresh:
                await current_inter.edit_original_response(embed=embeds[0], view=view)
            else:
                view.message = await current_inter.followup.send(embed=embeds[0], view=view, wait=True)
                await prompt_vote_if_lucky(interaction, probability_percent=15, langue=langue)

        await fetch_and_build_view(interaction, is_refresh=False)

    @storm_group.command(name="isles", description="Search for resource islands in the Storm Islands")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.choices(
        status=[
            app_commands.Choice(name="All", value=0),
            app_commands.Choice(name="Free (Ready to capture)", value=1),
            app_commands.Choice(name="Occupied", value=2),
            app_commands.Choice(name="Respawning (Sunk)", value=3),
        ],
        resource=[
            app_commands.Choice(name="All", value=0),
            app_commands.Choice(name="Aquamarine", value=1),
            app_commands.Choice(name="Wood", value=2),
            app_commands.Choice(name="Stone", value=3),
        ],
    )
    async def storm_isles(
        self, interaction: discord.Interaction, status: app_commands.Choice[int], resource: app_commands.Choice[int]
    ):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)
        headers = await get_api_headers(interaction)
        tracker_url = build_ggetracker_url("/storm-tracker", campaign="storm_isles")

        async def fetch_and_build_view(current_inter: discord.Interaction, is_refresh: bool):
            params = {"page": 1, "size": 500}
            if status.value != 0:
                params["filterByState"] = status.value

            url = f"{self.api_base}storms/isles"
            try:
                async with self.bot.session.get(url, headers=headers, params=params, timeout=15) as r:
                    if r.status != 200:
                        msg = t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API.")
                        return await current_inter.followup.send(msg, ephemeral=is_refresh)
                    data = await r.json()
            except Exception as e:
                logger.error(f"❌ [Storms] Erreur connexion API {url}: {_fmt_net_err(e)}")
                obs.record_error(source="command", scope="storm_isles", exception=e, cog="storms")
                return await current_inter.followup.send(
                    t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API."),
                    ephemeral=is_refresh,
                )

            isles = data.get("isles", [])
            allowed_isles = []
            if resource.value == 1:
                allowed_isles = [3, 6]
            elif resource.value == 2:
                allowed_isles = [1, 4]
            elif resource.value == 3:
                allowed_isles = [2, 5]

            if allowed_isles:
                isles = [i for i in isles if i.get("isle_id") in allowed_isles]

            if not isles:
                msg = t(langue, "cmd_storm_no_isles", defaut="{e_information} No islands match your criteria.")
                return await current_inter.followup.send(msg, ephemeral=is_refresh)

            if status.value == 3:

                def sort_by_spawn(isle):
                    try:
                        dt = datetime.fromisoformat(isle.get("available_at", "").replace("Z", "+00:00"))
                        return int(dt.timestamp())
                    except Exception:
                        return 9999999999

                isles.sort(key=sort_by_spawn)
            else:
                isles.sort(key=lambda x: x.get("isle_id", 0))

            embeds = []
            items_par_page = 15
            total_pages = (len(isles) - 1) // items_par_page + 1

            titre_base = t(langue, "cmd_storm_isles_title", defaut="{e_aquamarineiles} Storm Islands")
            last_update = f"\n*{{e_refresh}} {t(langue, 'storm_last_refreshed', defaut='Last refreshed:')} <t:{int(datetime.now().timestamp())}:T>*"
            lbl_free, lbl_respawns, lbl_unknown_state = (
                t(langue, "storm_isle_free", defaut="Free!"),
                t(langue, "storm_isle_respawns", defaut="Respawns:"),
                t(langue, "storm_isle_unknown", defaut="State unknown"),
            )
            lbl_unknown_player, lbl_none_alliance = (
                t(langue, "storm_unknown_player", defaut="Unknown"),
                t(langue, "storm_none_alliance", defaut="None"),
            )

            for i in range(0, len(isles), items_par_page):
                page_items = isles[i : i + items_par_page]
                embed = discord.Embed(
                    title=f"{titre_base} (Page {(i // items_par_page) + 1}/{total_pages})",
                    color=self.clr_isles,
                    url=tracker_url,
                )

                lignes_description = []
                for isle in page_items:
                    x, y = isle.get("position_x"), isle.get("position_y")
                    res_nom = get_isle_name(isle.get("isle_id"), langue)
                    etat = isle.get("state")

                    if etat == 0:
                        ligne = f"{{e_greencirclebullet}} **{res_nom}** | {{e_compass}} `({x}:{y})` | *{lbl_free}*"
                    elif etat == 1:
                        ligne = f"{{e_std_red_circle}} **{res_nom}** | {{e_compass}} `({x}:{y})` | {{e_std_shield}} {isle.get('occupier_name') or lbl_unknown_player} (*{isle.get('occupier_alliance_name') or lbl_none_alliance}*)"
                    elif etat == 2:
                        try:
                            ts = int(
                                datetime.fromisoformat(isle.get("available_at", "").replace("Z", "+00:00")).timestamp()
                            )
                            time_str = f"<t:{ts}:R>"
                        except Exception:
                            time_str = t(langue, "storm_isle_soon", defaut="Soon")
                        ligne = f"{{e_time}} **{res_nom}** | {{e_compass}} `({x}:{y})` | {lbl_respawns} {time_str}"
                    else:
                        ligne = f"{{e_information}} **{res_nom}** | {{e_compass}} `({x}:{y})` | {lbl_unknown_state}"
                    lignes_description.append(ligne)

                embed.description = ("\n".join(lignes_description) + "\n" + last_update).format(**DICT_EMOJIS)
                await setup_embed_footer(embed, interaction, langue)
                embeds.append(embed)

            async def refresh_callback(btn_inter: discord.Interaction):
                await btn_inter.response.defer()
                await fetch_and_build_view(btn_inter, is_refresh=True)

            view = LocalPaginationView(embeds) if len(embeds) > 1 else RefreshOnlyView(refresh_callback, langue)
            if isinstance(view, LocalPaginationView):
                refresh_btn = discord.ui.Button(
                    style=discord.ButtonStyle.primary,
                    emoji=DICT_EMOJIS.get("e_refresh", "🔄"),
                    label=t(langue, "btn_refresh", defaut="Refresh"),
                )
                refresh_btn.callback = refresh_callback
                view.add_item(refresh_btn)
            add_ggetracker_button(view, tracker_url)

            if is_refresh:
                await current_inter.edit_original_response(embed=embeds[0], view=view)
            else:
                view.message = await current_inter.followup.send(embed=embeds[0], view=view, wait=True)
                await prompt_vote_if_lucky(interaction, probability_percent=15, langue=langue)

        await fetch_and_build_view(interaction, is_refresh=False)

    @storm_group.command(name="occupier", description="List all islands currently held by a specific player")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.autocomplete(player=joueur_autocomplete)
    @app_commands.describe(player="Exact player name")
    async def storm_occupier(self, interaction: discord.Interaction, player: str):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)
        headers = await get_api_headers(interaction)
        safe_joueur = urllib.parse.quote(player)
        tracker_url = build_ggetracker_url("/storm-tracker", campaign="storm_occupier")

        async def fetch_and_build_view(current_inter: discord.Interaction, is_refresh: bool):
            url = f"{self.api_base}storms/isles?filterByOccupierName={safe_joueur}&size=4000"
            try:
                async with self.bot.session.get(url, headers=headers, timeout=15) as r:
                    if r.status != 200:
                        msg = t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API.")
                        return await current_inter.followup.send(msg, ephemeral=is_refresh)
                    data = await r.json()
            except Exception as e:
                logger.error(f"❌ [Storms] Erreur connexion API {url}: {_fmt_net_err(e)}")
                obs.record_error(source="command", scope="storm_occupier", exception=e, cog="storms")
                return await current_inter.followup.send(
                    t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API."),
                    ephemeral=is_refresh,
                )

            isles = data.get("isles", [])
            if not isles:
                msg = t(
                    langue,
                    "cmd_storm_no_occupier",
                    player=player,
                    defaut=f"{{e_information}} The player **{player}** does not currently hold any resource islands.",
                )
                return await current_inter.followup.send(msg, ephemeral=is_refresh)

            embeds = []
            items_par_page = 20
            total_pages = (len(isles) - 1) // items_par_page + 1
            titre_base = t(
                langue, "cmd_storm_occupier_title", player=player, defaut=f"{{e_players}} Islands held by {player}"
            )
            desc_total = t(
                langue, "storm_occ_total", count=len(isles), defaut=f"Total islands under control: **{len(isles)}**"
            )
            last_update = f"\n*{{e_refresh}} {t(langue, 'storm_last_refreshed', defaut='Last refreshed:')} <t:{int(datetime.now().timestamp())}:T>*"

            for i in range(0, len(isles), items_par_page):
                page_items = isles[i : i + items_par_page]
                embed = discord.Embed(
                    title=f"{titre_base} (Page {(i // items_par_page) + 1}/{total_pages})",
                    description=f"{desc_total}\n\n",
                    color=self.clr_occupier,
                    url=tracker_url,
                )
                lignes_description = [
                    f"{{e_compass}} `({isle.get('position_x')}:{isle.get('position_y')})` | {get_isle_name(isle.get('isle_id'), langue)}"
                    for isle in page_items
                ]
                embed.description += "\n".join(lignes_description) + "\n" + last_update
                await setup_embed_footer(embed, interaction, langue)
                embeds.append(embed)

            async def refresh_callback(btn_inter: discord.Interaction):
                await btn_inter.response.defer()
                await fetch_and_build_view(btn_inter, is_refresh=True)

            view = LocalPaginationView(embeds) if len(embeds) > 1 else RefreshOnlyView(refresh_callback, langue)
            if isinstance(view, LocalPaginationView):
                refresh_btn = discord.ui.Button(
                    style=discord.ButtonStyle.primary,
                    emoji=DICT_EMOJIS.get("e_refresh", "🔄"),
                    label=t(langue, "btn_refresh", defaut="Refresh"),
                )
                refresh_btn.callback = refresh_callback
                view.add_item(refresh_btn)
            add_ggetracker_button(view, tracker_url)

            if is_refresh:
                await current_inter.edit_original_response(embed=embeds[0], view=view)
            else:
                view.message = await current_inter.followup.send(embed=embeds[0], view=view, wait=True)
                await prompt_vote_if_lucky(interaction, probability_percent=5, langue=langue)

        await fetch_and_build_view(interaction, is_refresh=False)

    @storm_group.command(name="status", description="Displays the freshness state of the Storm Islands map scan")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def storm_status(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)
        headers = await get_api_headers(interaction)

        url = f"{self.api_base}storms/meta"
        try:
            async with self.bot.session.get(url, headers=headers, timeout=10) as r:
                if r.status != 200:
                    return await interaction.followup.send(
                        t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API.")
                    )
                data = await r.json()
        except Exception as e:
            logger.error(f"❌ [Storms] Erreur connexion API {url}: {_fmt_net_err(e)}")
            obs.record_error(source="command", scope="storm_status", exception=e, cog="storms")
            return await interaction.followup.send(
                t(langue, "cmd_storm_api_err", defaut="{e_error} Error connecting to the Storms API.")
            )

        try:
            scan_str = (
                f"<t:{int(datetime.fromisoformat(data.get('last_scan_at', '').replace('Z', '+00:00')).timestamp())}:R>"
            )
        except Exception:
            scan_str = t(langue, "storm_status_unknown", defaut="Unknown")

        try:
            season_str = f"<t:{int(datetime.fromisoformat(data.get('season_started_at', '').replace('Z', '+00:00')).timestamp())}:D>"
        except Exception:
            season_str = t(langue, "storm_status_unknown", defaut="Unknown")

        tracker_url = build_ggetracker_url("/storm-tracker", campaign="storm_status")
        embed = discord.Embed(
            title=t(langue, "cmd_storm_status_title", defaut="{e_std_satellite} Storm Islands Status"),
            color=self.clr_status,
            url=tracker_url,
        )
        embed.description = t(
            langue,
            "storm_status_desc_v2",
            season=season_str,
            scan=scan_str,
            radius=data.get("scan_radius", 0),
            forts=format_num(data.get("forts_count", 0)),
            isles=format_num(data.get("isles_count", 0)),
            defaut=(
                f"**Season Started:** {season_str}\n**Last Scan:** {scan_str}\n**Covered Radius:** {data.get('scan_radius', 0)} tiles\n\n"
                f"{{e_aquamarineforts}} **Tracked Forts:** {format_num(data.get('forts_count', 0))}\n"
                f"{{e_aquamarineiles}} **Tracked Isles:** {format_num(data.get('isles_count', 0))}"
            ),
        )
        await setup_embed_footer(embed, interaction, langue)
        await interaction.followup.send(embed=embed, view=GgeTrackerLinkView(tracker_url))

    @storm_group.command(name="player", description="View a player's Aquamarine performance (Latest or History)")
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.autocomplete(player=joueur_autocomplete)
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Latest score", value="latest"),
            app_commands.Choice(name="History", value="history"),
        ]
    )
    async def storm_player(self, interaction: discord.Interaction, player: str, mode: app_commands.Choice[str]):
        try:
            await interaction.followup.defer(
                thinking=True
            ) if interaction.response.is_done() else await interaction.response.defer(thinking=True)
        except Exception:
            pass

        langue, serveur = await get_server_config(interaction)
        lbl_date = t(langue, "guerre_lbl_date_data", defaut="⏱️ **Données datées de :**")

        player_id = None
        alliance_name = "Sans alliance"

        p_name_exact, p_info = await find_player_in_cache(serveur, player)
        if p_info:
            player_id = str(p_info.get("player_id", p_info.get("id", "")))
            player = p_name_exact
            alli_raw = p_info.get("allianceName", p_info.get("alliance_id", "Sans alliance"))
            if isinstance(alli_raw, dict):
                alli_raw = alli_raw.get("name", "Sans alliance")
            if alli_raw and alli_raw not in ["", "None"]:
                alliance_name = alli_raw

        if not player_id:
            return await interaction.followup.send(
                t(
                    langue,
                    "ev_err_player_local",
                    player=player,
                    defaut=f"{{e_error}} Joueur **{player}** introuvable dans le cache local.",
                )
            )

        headers = await get_api_headers(interaction)

        try:
            async with self.bot.session.get(
                f"{self.api_base}aquamarine/player/{player_id}", headers=headers, timeout=10
            ) as resp:
                if resp.status != 200:
                    return await interaction.followup.send(
                        t(
                            langue,
                            "ev_err_aqua_hist",
                            player=player,
                            defaut=f"{{e_error}} Aucun historique Aquamarine trouvé pour **{player}**.",
                        )
                    )
                snapshots = (await resp.json()).get("snapshots", [])
        except Exception as e:
            logger.error(f"❌ [Storms] ERREUR API Aquamarine : {_fmt_net_err(e)}")
            obs.record_error(source="command", scope="storm_player", exception=e, cog="storms")
            return await interaction.followup.send(
                t(
                    langue,
                    "ev_err_aqua_tech",
                    type=type(e).__name__,
                    defaut=f"{{e_error}} Erreur technique Aquamarine : {type(e).__name__}",
                )
            )

        if not snapshots:
            return await interaction.followup.send(
                t(
                    langue,
                    "ev_err_aqua_no_snap",
                    player=player,
                    defaut=f"{{e_error}} **{player}** ne possède aucun snapshot enregistré pour l'Aquamarine.",
                )
            )

        snapshots.sort(key=lambda x: x.get("collected_at", ""), reverse=True)

        if alliance_name.isdigit():
            target_aid = alliance_name
            cache = await get_cached_data(serveur)
            local_data = cache.get("players_data", {})
            for _, info in local_data.items():
                curr_aid = str(info.get("allianceId", info.get("alliance_id", "")))
                if curr_aid == target_aid:
                    a_name = info.get("allianceName", info.get("alliance", ""))
                    if isinstance(a_name, dict):
                        a_name = a_name.get("name", "")
                    if a_name and not a_name.isdigit():
                        alliance_name = a_name
                        break

        tracker_url = f"{build_ggetracker_url(f'/player/{player_id}', campaign='storm_player')}#aquamarine"

        if mode.value == "latest":
            live = snapshots[0]
            actualisation_dt = _get_api_timestamp(live)
            live_metrics = {m["metric_id"]: int(m["value"]) for m in live.get("metrics", [])}

            pts_cargo_str = f"{live_metrics.get(100, 0):,}".replace(",", " ")
            total_am_str = f"{live_metrics.get(15, 0):,}".replace(",", " ")
            cargo_iles_str = f"{live_metrics.get(16, 0):,}".replace(",", " ")
            cargo_forts_str = f"{live_metrics.get(17, 0):,}".replace(",", " ")
            cargo_pvp_win_str = f"{live_metrics.get(18, 0):,}".replace(",", " ")
            cargo_depense_str = f"{live_metrics.get(19, 0):,}".replace(",", " ")
            cargo_pvp_loss_str = f"{live_metrics.get(20, 0):,}".replace(",", " ")

            status_txt = t(
                langue,
                "ev_aqua_live_stats",
                pts=pts_cargo_str,
                am=total_am_str,
                iles=cargo_iles_str,
                forts=cargo_forts_str,
                win=cargo_pvp_win_str,
                loss=cargo_pvp_loss_str,
                dep=cargo_depense_str,
                defaut=(
                    f"{{e_pointscargo}} **Points cargo (Classement) :** {pts_cargo_str} pts\n\n"
                    f"{{e_aquamarinetotalcollectee}} **Total aigue-marine collectées :** {total_am_str}\n"
                    f" ↳ {{e_aquamarineiles}} *Dans les îles à ressources :* {cargo_iles_str}\n"
                    f" ↳ {{e_aquamarineforts}} *Dans les forts orageux :* {cargo_forts_str}\n"
                    f" ↳ {{e_aquamarinegagnerjcj}} *Gagné en JcJ :* {cargo_pvp_win_str}\n"
                    f" ↳ {{e_aquamarineperdujcj}} *Perdu en JcJ :* {cargo_pvp_loss_str}\n\n"
                    f"{{e_aquamarinedepenser}} **Dépensé en points cargo :** {cargo_depense_str}"
                ),
            )

            maintenant_str = discord.utils.utcnow().strftime("%Y-%m")
            snapshot_month = live.get("collected_at", "")[:7]
            event_trad = t(langue, "cal_ev_storm", defaut="Îles Orageuses")

            title_txt = t(
                langue,
                "ev_aqua_title_live",
                player=player,
                event=event_trad,
                defaut=f"{{e_podium}} Score en direct de {player} pour : {event_trad}",
            )
            warning_desc = ""
            couleur_embed = self.clr_aqua

            if snapshot_month != maintenant_str:
                try:
                    annee_s, mois_s = snapshot_month.split("-")
                    nom_mois_s = f"{get_month_name(mois_s, langue)} {annee_s}"
                    title_txt = t(
                        langue,
                        "ev_aqua_title_archive",
                        player=player,
                        defaut=f"⚓ Score Final Édition Précédente : {player}",
                    )
                    warning_desc = t(
                        langue,
                        "ev_aqua_warning_archive",
                        mois=nom_mois_s,
                        defaut=f"{{e_error}} **Attention :** Ce joueur n'a pas encore lancé l'édition actuelle. Affichage des archives de l'édition de **{nom_mois_s}**.\n\n",
                    )
                    couleur_embed = discord.Color.orange()
                except Exception:
                    pass

            embed = discord.Embed(title=title_txt, color=couleur_embed, url=tracker_url)
            embed.description = (
                f"{lbl_date} <t:{int(actualisation_dt.timestamp())}:F> (<t:{int(actualisation_dt.timestamp())}:R>)"
            )

            embed.add_field(
                name=t(langue, "ev_prof_title", defaut="{e_players} Profil"),
                value=t(
                    langue,
                    "ev_prof_desc",
                    p=player,
                    a=alliance_name,
                    defaut=f"**Joueur :** {player}\n**Alliance :** [{alliance_name}]",
                ),
                inline=True,
            )
            embed.add_field(
                name=t(
                    langue,
                    "ev_aqua_reserves_title",
                    defaut="{e_stats} État des Réserves Live\n\n",
                ),
                value=f"{warning_desc}{status_txt}",
                inline=False,
            )

            latest_date = live.get("collected_at", "")
            if latest_date:
                ts_r = get_discord_timestamp(latest_date, "R", langue)
                ts_t = get_discord_timestamp(latest_date, "t", langue)
                embed.add_field(
                    name=t(langue, "ev_aqua_last_hit_title", defaut="⏱️ Dernière Frappe"),
                    value=t(
                        langue,
                        "ev_aqua_last_hit_desc",
                        r=ts_r,
                        t=ts_t,
                        defaut=f"Relevée par l'API {ts_r} (*{ts_t}*)",
                    ),
                    inline=False,
                )

            await setup_embed_footer(embed, interaction, langue)
            await interaction.followup.send(embed=embed, view=GgeTrackerLinkView(tracker_url))
            await prompt_vote_if_lucky(interaction, probability_percent=8, langue=langue)

        elif mode.value == "history":
            from collections import defaultdict

            months_dict = defaultdict(list)

            for sn in snapshots:
                try:
                    dt = datetime.fromisoformat(sn["collected_at"].replace("Z", "+00:00"))
                    month_key = dt.strftime("%Y-%m")
                    months_dict[month_key].append(
                        {
                            "dt": dt,
                            "collected_at": sn["collected_at"],
                            "metrics": {m["metric_id"]: int(m["value"]) for m in sn.get("metrics", [])},
                        }
                    )
                except Exception:
                    continue

            if not months_dict:
                return await interaction.followup.send(
                    t(
                        langue,
                        "ev_err_monthly_hist",
                        defaut="{e_error} Impossible d'analyser l'historique mensuel.",
                    )
                )

            sorted_months = sorted(months_dict.keys(), reverse=True)
            actualisation_dt = _get_api_timestamp(snapshots)

            grand_total_cargo = 0
            grand_total_am = 0
            monthly_finals = {}

            for m_key in sorted_months:
                final_sn = max(months_dict[m_key], key=lambda x: x["metrics"].get(100, 0))
                grand_total_cargo += final_sn["metrics"].get(100, 0)
                grand_total_am += final_sn["metrics"].get(15, 0)
                monthly_finals[m_key] = final_sn

            view = AquamarineSelectView(
                interaction=interaction,
                player=player,
                alliance_name=alliance_name,
                actualisation_dt=actualisation_dt,
                langue=langue,
                clr=self.clr_joueur_cumul,
                sorted_months=sorted_months,
                monthly_finals=monthly_finals,
                gt_cargo=grand_total_cargo,
                gt_am=grand_total_am,
                tracker_url=tracker_url,
            )

            embed = await view.generate_embed(sorted_months[0])
            view.message = await interaction.followup.send(embed=embed, view=view, wait=True)
            await prompt_vote_if_lucky(interaction, probability_percent=8, langue=langue)

    @storm_group.command(name="leaderboard", description="Displays the Top 100 looters of Aquamarine")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def classement_iles(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, _ = await get_server_config(interaction)
        lbl_date = t(langue, "guerre_lbl_date_data", defaut="⏱️ **Données datées de :**")

        headers = await get_api_headers(interaction)
        session = self.bot.session
        try:
            async with session.get(
                f"{self.api_base}aquamarine?page=1&order_by=100&order_dir=DESC", headers=headers, timeout=8
            ) as r:
                if r.status != 200:
                    return await interaction.followup.send(
                        t(langue, "ev_err_api_unavail", defaut="{e_error} API indisponible.")
                    )
                data_rank = await r.json()
                players = data_rank.get("players", [])
                total_pages = data_rank.get("pagination", {}).get("total_pages", 1)
                total_items = data_rank.get("pagination", {}).get("total_items_count", "?")

            pages_to_fetch = min(total_pages, 15)
            if pages_to_fetch > 1:
                fetch_tasks = [
                    session.get(
                        f"{self.api_base}aquamarine?page={p}&order_by=100&order_dir=DESC", headers=headers, timeout=8
                    )
                    for p in range(2, pages_to_fetch + 1)
                ]
                responses = await asyncio.gather(*fetch_tasks, return_exceptions=True)
                for resp in responses:
                    if isinstance(resp, aiohttp.ClientResponse) and resp.status == 200:
                        players.extend((await resp.json()).get("players", []))
        except Exception as e:
            logger.error(f"❌ [Storms] Erreur connexion API pour leaderboard : {_fmt_net_err(e)}")
            obs.record_error(source="command", scope="classement_iles", exception=e, cog="storms")
            return await interaction.followup.send(
                t(langue, "ev_err_api_unavail", defaut="{e_error} API indisponible.")
            )

        if not players:
            return await interaction.followup.send(
                t(langue, "ev_err_no_players", defaut="{e_error} Aucun joueur trouvé.")
            )

        mois_actif = ""
        for p in players:
            date_p = p.get("last_collected_at", "")
            if date_p and date_p[:7] > mois_actif:
                mois_actif = date_p[:7]

        players_filtres = []
        for p in players:
            date_p = p.get("last_collected_at", "")
            if date_p and date_p.startswith(mois_actif):
                players_filtres.append(p)

        players = players_filtres[:100]

        if not players:
            return await interaction.followup.send(
                t(
                    langue,
                    "ev_err_aqua_not_started",
                    defaut="{e_error} Aucun joueur n'a encore débuté l'édition de ce mois-ci.",
                )
            )

        lignes = []
        e_cargo = DICT_EMOJIS.get("e_pointscargo", "")

        for r_idx, p in enumerate(players):
            rang = r_idx + 1
            nom = p.get("player_name", "???")
            metrics = p.get("metrics", {})
            pts = f"{int(metrics.get('100', 0)):,}".replace(",", " ")
            medal = "🥇" if rang == 1 else "🥈" if rang == 2 else "🥉" if rang == 3 else f"**{rang}.**"

            lignes.append(f"{medal} **{nom}** ➔ **{pts} {e_cargo}**")

            actualisation_dt = _get_api_timestamp(players)

        tracker_url = build_ggetracker_url("/stormy-isles", campaign="storm_leaderboard")

        embeds = []
        try:
            annee_actuelle, mois_num_actuel = mois_actif.split("-")
            nom_mois_actif = f"{get_month_name(mois_num_actuel, langue)} {annee_actuelle}"
        except Exception:
            nom_mois_actif = mois_actif

        titre = t(
            langue,
            "ev_class_aqua_title",
            m=nom_mois_actif,
            defaut=f"Top 100 Serveur - Îles Orageuses ({nom_mois_actif})",
        )
        desc = t(
            langue,
            "ev_class_aqua_desc",
            t=total_items,
            defaut=f"Classement basé sur les points cargo de l'édition en cours.\n*Total recensé sur le serveur : {total_items} joueurs*",
        )

        for i in range(0, len(lignes), 10):
            embed = discord.Embed(
                title=titre,
                description=f"{lbl_date} <t:{int(actualisation_dt.timestamp())}:F> (<t:{int(actualisation_dt.timestamp())}:R>)\n\n{desc}",
                color=self.clr_aqua,
                url=tracker_url,
            )
            embed.add_field(
                name=t(langue, "ev_class_global_field", defaut="Classement global"),
                value="\n".join(lignes[i : i + 10]),
                inline=False,
            )
            await setup_embed_footer(embed, interaction, langue)
            embeds.append(embed)

        try:
            if len(embeds) == 1:
                await interaction.followup.send(embed=embeds[0], view=GgeTrackerLinkView(tracker_url))
            else:
                view = PaginationView(embeds)
                add_ggetracker_button(view, tracker_url)
                view.message = await interaction.followup.send(embed=embeds[0], view=view, wait=True)
            await prompt_vote_if_lucky(interaction, probability_percent=15, langue=langue)
        except Exception as e:
            logger.error(f"❌ [Storms] Erreur lors de l'affichage du leaderboard Aquamarine : {e}")
            obs.record_error(source="command", scope="leaderboard_storm_islands", exception=e, cog="storms")
            await interaction.followup.send(
                t(langue, "ev_err_tech", e=str(e), defaut=f"{{e_error}} Erreur technique : {e}")
            )

    # -------------------------------------------
    # 🔔 CONFIGURATION ALERTES ÎLES
    # -------------------------------------------
    @storm_group.command(name="setup_isles", description="Configure automatic alerts for respawning islands")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.describe(
        channel="The channel where notifications will be sent",
        ping_small="Ping for small islands (Default: False)",
        ping_big="Ping for big islands (Default: False)",
        role="Role to ping (Leave empty for no mention)",
    )
    async def storm_setup_isles(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        ping_small: bool = False,
        ping_big: bool = False,
        role: discord.Role = None,
    ):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_guild_config(interaction)

        bot_permissions = channel.permissions_for(interaction.guild.me)
        if not bot_permissions.send_messages or not bot_permissions.embed_links:
            msg = t(
                langue,
                "cmd_storm_setup_perms",
                defaut=f"{{e_error}} I need permissions to send messages and embed links in {channel.mention}.",
            )
            return await interaction.followup.send(msg)

        ping_format = role.mention if role else ""
        data = await load_storm_config()
        if "guilds" not in data:
            data["guilds"] = {}
        guild_id_str = str(interaction.guild.id)

        if guild_id_str not in data["guilds"]:
            data["guilds"][guild_id_str] = {"gge_server": serveur, "langue": langue}

        data["guilds"][guild_id_str].update(
            {
                "isle_channel_id": channel.id,
                "isle_ping_small": ping_small,
                "isle_ping_big": ping_big,
                "isle_ping_role": ping_format,
                "gge_server": serveur,
                "langue": langue,
            }
        )

        await save_storm_config(data)

        obs.record_guild_event(
            "storm_setup_isles",
            guild=interaction.guild,
            user_id=interaction.user.id,
            gge_server=serveur,
            new_value=f"channel:{channel.id}|big:{ping_big}|small:{ping_small}",
        )

        desc = t(
            langue,
            "storm_setup_desc",
            channel=channel.mention,
            defaut=f"Notifications will be sent in {channel.mention}.",
        )
        titre = t(
            langue, "cmd_storm_setup_isles_title", defaut="{e_greencirclebullet} Storm Islands Alerts Configured!"
        ).format(**DICT_EMOJIS)
        embed = discord.Embed(title=titre, color=self.clr_setup, description=desc)

        val_yes = t(langue, "storm_setup_yes", defaut="Yes")
        val_no = t(langue, "storm_setup_no", defaut="No")
        val_no_mention = t(langue, "storm_setup_no_mention", defaut="No mention")

        emo_yes = DICT_EMOJIS.get("e_greencirclebullet", "🟢")
        emo_no = DICT_EMOJIS.get("e_tomatobulletpoint", "🔴")

        etat_big = f"{emo_yes} {val_yes}" if ping_big else f"{emo_no} {val_no}"
        etat_small = f"{emo_yes} {val_yes}" if ping_small else f"{emo_no} {val_no}"
        mention_txt = ping_format if ping_format else val_no_mention

        embed.add_field(name=t(langue, "storm_setup_field_big", defaut="Ping Big Isles"), value=etat_big, inline=True)
        embed.add_field(
            name=t(langue, "storm_setup_field_small", defaut="Ping Small Isles"), value=etat_small, inline=True
        )
        embed.add_field(name=t(langue, "storm_setup_field_mention", defaut="Mention"), value=mention_txt, inline=True)

        await setup_embed_footer(embed, interaction, langue)
        await interaction.followup.send(embed=embed)

    @storm_group.command(name="stop_isles", description="Stop automatic alerts for respawning islands")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def storm_stop_isles(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)

        data = await load_storm_config()
        guild_id_str = str(interaction.guild.id)

        if "guilds" in data and guild_id_str in data["guilds"] and "isle_channel_id" in data["guilds"][guild_id_str]:
            keys_to_remove = ["isle_channel_id", "isle_ping_small", "isle_ping_big", "isle_ping_role"]
            for k in keys_to_remove:
                data["guilds"][guild_id_str].pop(k, None)

            if "fort_channel_id" not in data["guilds"][guild_id_str]:
                del data["guilds"][guild_id_str]

            await save_storm_config(data)
            obs.record_guild_event(
                "storm_stop_isles", guild=interaction.guild, user_id=interaction.user.id, gge_server=serveur
            )

            embed = discord.Embed(
                title=t(langue, "cmd_storm_stop_isles_title", defaut="🛑 Alerts Stopped"),
                description=t(
                    langue,
                    "cmd_storm_stop_isles_desc",
                    defaut="Automatic Storm Islands alerts have been successfully disabled for this server.",
                ),
                color=discord.Color.red(),
            )
            await setup_embed_footer(embed, interaction, langue)
            await interaction.followup.send(embed=embed)
        else:
            msg = t(
                langue,
                "cmd_storm_stop_none",
                defaut="{e_information} No active alerts configuration found for this server.",
            )
            await interaction.followup.send(msg)

    # -------------------------------------------
    # 🔔 CONFIGURATION ALERTES FORTS
    # -------------------------------------------
    @storm_group.command(name="setup_forts", description="Configure automatic alerts for returning storm forts")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.describe(
        channel="The channel where notifications will be sent",
        min_level="Minimum fort level to receive alerts for",
        role="Role to ping (Leave empty for no mention)",
    )
    @app_commands.choices(
        min_level=[
            app_commands.Choice(name="Level 80 only", value=80),
            app_commands.Choice(name="Level 70 and 80", value=70),
            app_commands.Choice(name="Level 60+", value=60),
            app_commands.Choice(name="All forts (40+)", value=40),
        ]
    )
    async def storm_setup_forts(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        min_level: app_commands.Choice[int],
        role: discord.Role = None,
    ):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_guild_config(interaction)

        bot_permissions = channel.permissions_for(interaction.guild.me)
        if not bot_permissions.send_messages or not bot_permissions.embed_links:
            msg = t(
                langue,
                "cmd_storm_setup_perms",
                defaut=f"{{e_error}} I need permissions to send messages and embed links in {channel.mention}.",
            )
            return await interaction.followup.send(msg)

        ping_format = role.mention if role else ""
        data = await load_storm_config()
        if "guilds" not in data:
            data["guilds"] = {}
        guild_id_str = str(interaction.guild.id)

        if guild_id_str not in data["guilds"]:
            data["guilds"][guild_id_str] = {"gge_server": serveur, "langue": langue}

        data["guilds"][guild_id_str].update(
            {
                "fort_channel_id": channel.id,
                "fort_min_level": min_level.value,
                "fort_ping_role": ping_format,
                "gge_server": serveur,
                "langue": langue,
            }
        )
        await save_storm_config(data)

        obs.record_guild_event(
            "storm_setup_forts",
            guild=interaction.guild,
            user_id=interaction.user.id,
            gge_server=serveur,
            new_value=f"channel:{channel.id}|min_lvl:{min_level.value}",
        )

        desc = t(
            langue,
            "storm_setup_forts_desc",
            channel=channel.mention,
            lvl=min_level.value,
            defaut=f"Fort notifications (Level {min_level.value}+) will be sent in {channel.mention}.",
        )
        titre = t(langue, "cmd_storm_setup_forts_title", defaut="{e_greencirclebullet} Fort Alerts Configured!").format(
            **DICT_EMOJIS
        )
        embed = discord.Embed(title=titre, color=self.clr_setup, description=desc)

        val_no_mention = t(langue, "storm_setup_no_mention", defaut="No mention")
        mention_txt = ping_format if ping_format else val_no_mention

        embed.add_field(
            name=t(langue, "storm_setup_field_min_lvl", defaut="Min. Level"),
            value=f"**{min_level.value}+**",
            inline=True,
        )
        embed.add_field(name=t(langue, "storm_setup_field_mention", defaut="Mention"), value=mention_txt, inline=True)

        await setup_embed_footer(embed, interaction, langue)
        await interaction.followup.send(embed=embed)

    @storm_group.command(name="stop_forts", description="Stop automatic alerts for storm forts")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def storm_stop_forts(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)

        data = await load_storm_config()
        guild_id_str = str(interaction.guild.id)

        if "guilds" in data and guild_id_str in data["guilds"] and "fort_channel_id" in data["guilds"][guild_id_str]:
            keys_to_remove = ["fort_channel_id", "fort_min_level", "fort_ping_role"]
            for k in keys_to_remove:
                data["guilds"][guild_id_str].pop(k, None)

            if "isle_channel_id" not in data["guilds"][guild_id_str]:
                del data["guilds"][guild_id_str]

            await save_storm_config(data)
            obs.record_guild_event(
                "storm_stop_forts", guild=interaction.guild, user_id=interaction.user.id, gge_server=serveur
            )

            embed = discord.Embed(
                title=t(langue, "cmd_storm_stop_forts_title", defaut="🛑 Fort Alerts Stopped"),
                description=t(
                    langue,
                    "cmd_storm_stop_forts_desc",
                    defaut="Automatic Storm Forts alerts have been successfully disabled for this server.",
                ),
                color=discord.Color.red(),
            )
            await setup_embed_footer(embed, interaction, langue)
            await interaction.followup.send(embed=embed)
        else:
            msg = t(
                langue,
                "cmd_storm_stop_none",
                defaut="{e_information} No active alerts configuration found for this server.",
            )
            await interaction.followup.send(msg)

    # -------------------------------------------
    # 🔄 TÂCHE DE FOND (BOUCLE D'ALERTES)
    # -------------------------------------------
    def cog_load(self):
        self.storm_alert_loop.start()

    def cog_unload(self):
        self.storm_alert_loop.cancel()

    @tasks.loop(minutes=1.0)
    async def storm_alert_loop(self):
        obs.set_task_name("storm_alert_loop")
        try:
            now = datetime.now().timestamp()
            data = await load_storm_config()
            guilds_config = data.get("guilds", {})
            notified = data.get("notified", [])

            if not guilds_config:
                return

            servers_to_check = {}
            needs_isles = set()
            needs_forts = set()

            for guild_id_str, config in guilds_config.items():
                gge_server = config.get("gge_server", "E4K_FR1")

                if gge_server not in servers_to_check:
                    servers_to_check[gge_server] = []
                servers_to_check[gge_server].append((guild_id_str, config))

                if config.get("isle_channel_id"):
                    needs_isles.add(gge_server)
                if config.get("fort_channel_id"):
                    needs_forts.add(gge_server)

            servers_with_spawned = {
                alert["gge_server"]
                for alert in self.active_alerts
                if now >= alert["ts"] and alert.get("status", "pending") in ["pending", "spawned"]
            }

            modifie = False
            guilds_to_purge = []
            occupied_isles_by_server = {}

            for gge_server, guilds_list in servers_to_check.items():
                headers = await get_api_headers(custom_server=gge_server)

                # ==========================================
                # 🏝️ SCAN DES ÎLES
                # ==========================================
                isles_respawning = []
                if gge_server in needs_isles:
                    api_data = await self._fetch_storm_api(
                        f"{self.api_base}storms/isles",
                        headers,
                        {"size": 4000, "filterByState": 3},
                        "Respawning",
                        gge_server,
                    )
                    isles_respawning = api_data.get("isles", [])

                if gge_server in servers_with_spawned:
                    occ_data = await self._fetch_storm_api(
                        f"{self.api_base}storms/isles",
                        headers,
                        {"size": 4000, "filterByState": 2},
                        "Occupied",
                        gge_server,
                    )
                    if occ_data:
                        occupied_isles_by_server[gge_server] = {
                            (isle.get("position_x"), isle.get("position_y")): isle for isle in occ_data.get("isles", [])
                        }

                # ==========================================
                # 🏰 SCAN DES FORTS
                # ==========================================
                forts_respawning = []
                if gge_server in needs_forts:
                    api_data = await self._fetch_storm_api(
                        f"{self.api_base}storms/forts",
                        headers,
                        {"size": 4000, "filterByAvailability": 2},
                        "Forts",
                        gge_server,
                    )
                    forts_respawning = api_data.get("forts", [])

                isles_to_announce = []
                for isle in isles_respawning:
                    isle_id = isle.get("isle_id")
                    if isle_id not in [3, 6]:
                        continue
                    try:
                        dt = datetime.fromisoformat(isle.get("available_at", "").replace("Z", "+00:00"))
                        ts = dt.timestamp()
                        time_left = ts - now
                        x, y = isle.get("position_x"), isle.get("position_y")
                        uid = f"isle_{gge_server}_{x}_{y}_{int(ts) // 3600}"

                        if 0 < time_left <= 300 and uid not in notified:
                            isles_to_announce.append((isle, ts))
                            notified.append(uid)
                            modifie = True
                    except Exception:
                        continue

                forts_to_announce = []
                for fort in forts_respawning:
                    isle_id = fort.get("isle_id")
                    fort_info = FORT_LEVELS_MAPPING.get(isle_id)
                    if not fort_info:
                        continue
                    try:
                        dt = datetime.fromisoformat(fort.get("available_at", "").replace("Z", "+00:00"))
                        ts = dt.timestamp()
                        time_left = ts - now
                        x, y = fort.get("position_x"), fort.get("position_y")
                        uid = f"fort_{gge_server}_{x}_{y}_{int(ts) // 3600}"

                        if 0 < time_left <= 300 and uid not in notified:
                            forts_to_announce.append((fort, ts, fort_info["lvl"], fort_info["desc"]))
                            notified.append(uid)
                            modifie = True
                    except Exception:
                        continue

                if not isles_to_announce and not forts_to_announce:
                    continue

                for guild_id_str, config in guilds_list:
                    langue = config.get("langue", "fr")

                    # ==========================================
                    # 📣 ENVOI DES ALERTES ÎLES
                    # ==========================================
                    channel_id = config.get("isle_channel_id")
                    if channel_id and isles_to_announce:
                        channel = self.bot.get_channel(channel_id)
                        if not channel:
                            try:
                                channel = await self.bot.fetch_channel(channel_id)
                            except (discord.Forbidden, discord.NotFound):
                                guilds_to_purge.append((guild_id_str, "isle"))
                                channel = None
                            except Exception:
                                channel = None

                        if channel:
                            ping_small = config.get("isle_ping_small", False)
                            ping_big = config.get("isle_ping_big", False)
                            ping_role = config.get("isle_ping_role", "")

                            for isle, ts in isles_to_announce:
                                isle_id = isle.get("isle_id")
                                is_big = isle_id == 3
                                is_small = isle_id == 6
                                should_ping = (is_big and ping_big) or (is_small and ping_small)
                                res_nom = get_isle_name(isle_id, langue)
                                x, y = isle.get("position_x"), isle.get("position_y")

                                msg_content = ping_role if (should_ping and ping_role) else None
                                titre = t(
                                    langue, "alert_storm_title", defaut="{e_aquamarineiles} Island Respawning Soon!"
                                )
                                desc = t(
                                    langue,
                                    "alert_storm_desc",
                                    name=res_nom,
                                    ts=int(ts),
                                    x=x,
                                    y=y,
                                    defaut=f"**{res_nom}** will spawn at **<t:{int(ts)}:T>** (<t:{int(ts)}:R>)\n{{e_compass}} Coords: `{x}:{y}`",
                                )
                                embed = discord.Embed(
                                    title=titre, description=desc.format(**DICT_EMOJIS), color=self.clr_isles
                                )

                                try:
                                    sent_msg = await self._send_with_retry(channel, content=msg_content, embed=embed)
                                    obs.record_alert(
                                        source="storm_islands",
                                        alert_type="respawn",
                                        gge_server=gge_server,
                                        channel="guild",
                                        recipients=1,
                                        delivered=1,
                                        failed=0,
                                        dm_blocked=0,
                                    )
                                    self.active_alerts.append(
                                        {
                                            "type": "isle",
                                            "message": sent_msg,
                                            "embed": embed,
                                            "ts": ts,
                                            "langue": langue,
                                            "x": x,
                                            "y": y,
                                            "gge_server": gge_server,
                                            "res_nom": res_nom,
                                            "status": "pending",
                                        }
                                    )
                                except (discord.Forbidden, discord.NotFound):
                                    guilds_to_purge.append((guild_id_str, "isle"))
                                    obs.record_alert(
                                        source="storm_islands",
                                        alert_type="respawn",
                                        gge_server=gge_server,
                                        channel="guild",
                                        recipients=1,
                                        delivered=0,
                                        failed=1,
                                        dm_blocked=1,
                                    )
                                    break
                                except Exception as e:
                                    logger.warning(
                                        f"⚠️ [Storms Alerts] Erreur envoi Île sur {channel_id} : {_fmt_net_err(e)}"
                                    )

                    # ==========================================
                    # 📣 ENVOI DES ALERTES FORTS
                    # ==========================================
                    fort_channel_id = config.get("fort_channel_id")
                    if fort_channel_id and forts_to_announce:
                        fort_channel = self.bot.get_channel(fort_channel_id)
                        if not fort_channel:
                            try:
                                fort_channel = await self.bot.fetch_channel(fort_channel_id)
                            except (discord.Forbidden, discord.NotFound):
                                guilds_to_purge.append((guild_id_str, "fort"))
                                fort_channel = None
                            except Exception:
                                fort_channel = None

                        if fort_channel:
                            fort_min_level = config.get("fort_min_level", 80)
                            fort_ping_role = config.get("fort_ping_role", "")

                            for fort, ts, lvl, desc_str in forts_to_announce:
                                if lvl >= fort_min_level:
                                    x, y = fort.get("position_x"), fort.get("position_y")

                                    titre = t(
                                        langue, "alert_fort_title", defaut="{e_aquamarineforts} Fort Available Soon!"
                                    )
                                    desc = t(
                                        langue,
                                        "alert_fort_desc",
                                        lvl=desc_str,
                                        ts=int(ts),
                                        x=x,
                                        y=y,
                                        defaut=f"A **Level {desc_str} Fort** will be attackable at **<t:{int(ts)}:T>** (<t:{int(ts)}:R>)\n{{e_compass}} Coords: `{x}:{y}`",
                                    )
                                    embed = discord.Embed(
                                        title=titre, description=desc.format(**DICT_EMOJIS), color=self.clr_forts
                                    )

                                    msg_content = fort_ping_role if fort_ping_role else None
                                    try:
                                        sent_msg = await self._send_with_retry(
                                            fort_channel, content=msg_content, embed=embed
                                        )
                                        self.active_alerts.append(
                                            {
                                                "type": "fort",
                                                "message": sent_msg,
                                                "embed": embed,
                                                "ts": ts,
                                                "langue": langue,
                                                "x": x,
                                                "y": y,
                                                "gge_server": gge_server,
                                                "res_nom": f"Fort {desc_str}",
                                                "status": "pending",
                                            }
                                        )
                                    except (discord.Forbidden, discord.NotFound):
                                        guilds_to_purge.append((guild_id_str, "fort"))
                                        break
                                    except Exception as e:
                                        logger.warning(
                                            f"⚠️ [Storms Alerts] Erreur envoi Fort sur {fort_channel_id} : {_fmt_net_err(e)}"
                                        )

            if guilds_to_purge:
                modifie = True

            # ==========================================
            # 🔄 MISE À JOUR DES ANCIENS MESSAGES
            # ==========================================
            alerts_to_keep = []
            edits_by_channel: dict[int, list[tuple[dict, discord.Embed, bool]]] = {}

            for alert in self.active_alerts:
                status = alert.get("status", "pending")
                ts = alert["ts"]
                langue_alert = alert["langue"]
                emb = alert["embed"]
                msg = alert["message"]
                is_fort = alert.get("type") == "fort"

                if now < ts:
                    alerts_to_keep.append(alert)
                    continue

                if status == "pending":
                    alert["status"] = "spawned"
                    emb.color = discord.Color.dark_green() if is_fort else discord.Color.green()

                    if is_fort:
                        emb.title = t(
                            langue_alert, "alert_fort_spawned_title", defaut="{e_aquamarineforts} Fort Available!"
                        ).format(**DICT_EMOJIS)
                    else:
                        emb.title = t(
                            langue_alert, "alert_storm_spawned_title", defaut="{e_aquamarineiles} Island Spawned!"
                        ).format(**DICT_EMOJIS)

                    emb.description = t(
                        langue_alert,
                        "alert_storm_spawned_desc",
                        name=alert["res_nom"],
                        x=alert["x"],
                        y=alert["y"],
                        defaut=f"**{alert['res_nom']}** is now available!\n{{e_compass}} Coords: `{alert['x']}:{alert['y']}`",
                    ).format(**DICT_EMOJIS)

                    edits_by_channel.setdefault(msg.channel.id, []).append((alert, emb, True))
                    continue

                if status == "spawned":
                    gge_server = alert["gge_server"]
                    x, y = alert["x"], alert["y"]
                    occ_dict = occupied_isles_by_server.get(gge_server, {})
                    isle_data = occ_dict.get((x, y))

                    if isle_data:
                        occupier = isle_data.get("occupier_name") or "Unknown"
                        alliance = isle_data.get("occupier_alliance_name") or "None"

                        emb.color = discord.Color.dark_red() if is_fort else discord.Color.red()

                        if is_fort:
                            emb.title = t(
                                langue_alert, "alert_fort_captured_title", defaut="{e_aquamarineforts} Fort Captured!"
                            ).format(**DICT_EMOJIS)
                        else:
                            emb.title = t(
                                langue_alert, "alert_storm_captured_title", defaut="{e_aquamarineiles} Island Captured!"
                            ).format(**DICT_EMOJIS)

                        emb.description = t(
                            langue_alert,
                            "alert_storm_captured_desc",
                            name=alert["res_nom"],
                            x=x,
                            y=y,
                            occupier=occupier,
                            alliance=alliance,
                            defaut=f"**{alert['res_nom']}** was captured by **{occupier}** (*{alliance}*)!\n{{e_compass}} Coords: `{x}:{y}`",
                        ).format(**DICT_EMOJIS)

                        edits_by_channel.setdefault(msg.channel.id, []).append((alert, emb, False))
                    else:
                        if now <= ts + 7200:
                            alerts_to_keep.append(alert)

            if edits_by_channel:
                edit_sem = asyncio.Semaphore(5)

                async def _process_channel_edits(items: list[tuple[dict, discord.Embed, bool]]) -> list[dict]:
                    kept = []
                    async with edit_sem:
                        for alert_item, emb_item, keep_on_success in items:
                            still_valid = await self._edit_with_retry(alert_item["message"], embed=emb_item)
                            if keep_on_success and still_valid:
                                kept.append(alert_item)
                    return kept

                results = await asyncio.gather(*(_process_channel_edits(items) for items in edits_by_channel.values()))
                for kept_alerts in results:
                    alerts_to_keep.extend(kept_alerts)

            self.active_alerts = alerts_to_keep
            await self._save_active_alerts()

            if modifie:
                # Re-read: setup/stop commands may have saved while this loop was sending, don't overwrite them.
                data = await load_storm_config()
                fresh_notified = data.get("notified", [])
                fresh_notified += [uid for uid in notified if uid not in fresh_notified]
                data["notified"] = fresh_notified[-200:]

                for gid, module_type in guilds_to_purge:
                    if gid in data.get("guilds", {}):
                        if module_type == "isle":
                            for k in ("isle_channel_id", "isle_ping_small", "isle_ping_big", "isle_ping_role"):
                                data["guilds"][gid].pop(k, None)
                        elif module_type == "fort":
                            for k in ("fort_channel_id", "fort_min_level", "fort_ping_role"):
                                data["guilds"][gid].pop(k, None)
                        if not data["guilds"][gid].get("isle_channel_id") and not data["guilds"][gid].get(
                            "fort_channel_id"
                        ):
                            del data["guilds"][gid]
                        logger.info(
                            f"🧹 [Storms Alerts] Abonnement {module_type} purgé (salon inaccessible) pour {gid}."
                        )

                await save_storm_config(data)

        except Exception as e:
            logger.error(f"❌ [Storms Alerts CRASH FATAL] : {traceback.format_exc()}")
            obs.record_error(source="task", scope="storm_alert_loop", exception=e, cog="storms", severity="critical")

    @storm_alert_loop.before_loop
    async def before_storm_alert_loop(self):
        await self.bot.wait_until_ready()
        await self._restore_active_alerts()
        await asyncio.sleep(15)

    def _dummy_i18n():
        langue = "fr"
        t(langue, "storm_res_aqua")
        t(langue, "storm_res_stone")
        t(langue, "storm_res_wood")


async def setup(bot: commands.Bot):
    await bot.add_cog(IlesOrageusesCog(bot))
