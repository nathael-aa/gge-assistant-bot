import logging
import time
import traceback
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import observability as obs
from emojis import emo
from utils import (
    CONFIG_DIR,
    GgeTrackerLinkView,
    GuardedView,
    PaginationView,
    add_ggetracker_button,
    build_ggetracker_url,
    dungeons_transaction,
    fmt_net_err,
    get_api_headers,
    get_cached_data,
    get_server_config,
    joueur_autocomplete,
    load_dungeons_async,
    load_json_async,
    prompt_vote_if_lucky,
    setup_embed_footer,
    t,
)

logger = logging.getLogger("GGE_Bot")


def merge_notified(fresh_info: dict, notified: list) -> None:
    """Union, not overwrite: the loop and a "Relaunch" click may each have notified new targets meanwhile."""
    known = fresh_info.setdefault("notified", [])
    known.extend(uid for uid in notified if uid not in known)


class FortressActionView(GuardedView):
    def __init__(
        self, cog: "ForteressesCog", user_id: str, cibles: list, joueur: str, serveur: str, langue: str = "fr"
    ):
        super().__init__(timeout=3600)
        self.cog = cog
        self.user_id = str(user_id)
        self.message = None
        self.cibles = cibles
        self.joueur = joueur
        self.serveur = serveur
        self.langue = langue
        self._is_processing = False
        self._last_verify_ts = 0.0

        self.btn_verify = discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            label=t(langue, "fort_btn_verify", defaut="Vérifier ces cibles"),
            emoji=emo("e_icon_search"),
            custom_id="btn_fort_verify",
        )
        self.btn_verify.callback = self.callback_verify

        self.btn_relaunch = discord.ui.Button(
            style=discord.ButtonStyle.primary,
            label=t(langue, "fort_btn_relaunch", defaut="Relancer (10 suivantes)"),
            emoji=emo("e_refresh"),
            custom_id="btn_fort_relaunch",
        )
        self.btn_relaunch.callback = self.callback_relaunch

        self.add_item(self.btn_verify)
        self.add_item(self.btn_relaunch)

        self.cog.register_view(self.user_id, self)

    async def disable_relaunch_only(self):
        if self.btn_relaunch.disabled:
            return
        self.btn_relaunch.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def disable_all_buttons(self):
        for child in self.children:
            if getattr(child, "url", None) is None:
                child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def callback_verify(self, interaction: discord.Interaction):
        now = time.monotonic()
        if self._is_processing or (now - self._last_verify_ts) < 3.0:
            msg_wait = t(self.langue, "err_spam", defaut="⏳ Une action est déjà en cours, patiente un instant...")
            return await interaction.response.send_message(msg_wait, ephemeral=True)

        self._is_processing = True
        self._last_verify_ts = now
        try:
            logger.info(f"🔎 [Forts] {interaction.user.name} a cliqué sur 'Vérifier' pour {self.joueur}.")
            await interaction.response.defer(thinking=True, ephemeral=False)
            if not self.message:
                self.message = interaction.message
            await self.cog.verify_and_send(interaction, self.cibles, self.joueur, self.serveur, self.langue)
        finally:
            self._is_processing = False

    async def callback_relaunch(self, interaction: discord.Interaction):
        now = time.monotonic()
        last_global = self.cog._last_user_relaunch.get(self.user_id, 0.0)
        if self._is_processing or self.btn_relaunch.disabled or (now - last_global) < 5.0:
            msg_wait = t(self.langue, "err_spam", defaut="⏳ Relance déjà en cours, patiente quelques secondes...")
            return await interaction.response.send_message(msg_wait, ephemeral=True)

        self._is_processing = True
        if len(self.cog._last_user_relaunch) > 1000:
            self.cog._last_user_relaunch = {u: ts for u, ts in self.cog._last_user_relaunch.items() if now - ts < 5.0}
        self.cog._last_user_relaunch[self.user_id] = now
        self.btn_relaunch.disabled = True
        try:
            logger.info(f"🔄 [Forts] {interaction.user.name} a cliqué sur 'Relancer' pour {self.joueur}.")
            await interaction.response.defer(thinking=True, ephemeral=False)
            if not self.message:
                self.message = interaction.message
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
            await self.cog.relaunch_scan(interaction, self.user_id, self.langue, source_view=self)
        finally:
            self._is_processing = False

    async def on_timeout(self):
        await self.disable_all_buttons()


@app_commands.allowed_contexts(guilds=False, dms=True, private_channels=True)
class ForteressesCog(commands.GroupCog, group_name="fortress", group_description="Fortress Radar (Sands, Ice, Peaks)"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        super().__init__()

        self.clr_activation = discord.Color.from_rgb(180, 238, 180)
        self.clr_attente = discord.Color.from_rgb(255, 195, 160)
        self.base_api = "https://api.gge-tracker.com/api/v1"
        self.active_views: dict[str, list[FortressActionView]] = defaultdict(list)
        self._last_user_relaunch: dict[str, float] = {}

    def register_view(self, user_id: str, view: FortressActionView):
        uid = str(user_id)
        self.active_views[uid].append(view)
        if len(self.active_views[uid]) > 10:
            self.active_views[uid] = self.active_views[uid][-10:]

    async def disable_previous_relaunch_buttons(self, user_id: str, exclude_view: FortressActionView = None):
        uid = str(user_id)
        for v in list(self.active_views.get(uid, [])):
            if v is not exclude_view:
                await v.disable_relaunch_only()

    async def deactivate_user_views(self, user_id: str):
        uid = str(user_id)
        views = self.active_views.pop(uid, [])
        for v in views:
            v.stop()
            await v.disable_all_buttons()

    async def cog_load(self):
        if not self.dungeon_spy_task.is_running():
            self.dungeon_spy_task.start()

    async def cog_unload(self):
        self.dungeon_spy_task.cancel()

    async def build_session_recap_embed(
        self,
        info: dict,
        langue: str,
        stopped_manually: bool,
        interaction: discord.Interaction = None,
    ) -> tuple[discord.Embed, str]:
        joueur = info.get("joueur", "Inconnu")
        kids = info.get("kids", [])
        # A fortress can be announced up to 3 times per cycle (1h, 5m, free): count each fortress once.
        nb_cibles = len({uid.rsplit("_", 2)[0] for uid in info.get("notified", [])})

        noms_royaumes = []
        if 1 in kids:
            noms_royaumes.append(t(langue, "fort_realm_sands", defaut="Sables {e_dungeon1}"))
        if 2 in kids:
            noms_royaumes.append(t(langue, "fort_realm_ice", defaut="Glaces {e_dungeon2}"))
        if 3 in kids:
            noms_royaumes.append(t(langue, "fort_realm_peaks", defaut="Pics {e_dungeon3}"))

        duree_str = "< 1 min"
        started_raw = info.get("started_at")
        if started_raw:
            try:
                start_dt = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
                total_mins = max(0, int((discord.utils.utcnow() - start_dt).total_seconds() // 60))
                heures, mins = divmod(total_mins, 60)
                if heures > 0:
                    duree_str = f"{heures}h {mins:02d} min"
                elif mins > 0:
                    duree_str = f"{mins} min"
            except Exception:
                pass

        tracker_url = build_ggetracker_url("/dungeons", campaign="fortress_recap")

        if stopped_manually:
            title = t(langue, "fort_recap_title_stop", defaut="{e_tomatobulletpoint} Session de Guet Arrêtée")
            desc = t(
                langue,
                "fort_recap_desc_stop",
                defaut="Ton radar de forteresses a bien été arrêté. Voici le récapitulatif de ta session :",
            )
            color = discord.Color.from_rgb(231, 76, 60)
        else:
            title = t(langue, "fort_recap_title_end", defaut="{e_std_alarm_clock} Fin de Session de Guet")
            desc = t(
                langue,
                "fort_recap_desc_end",
                defaut="Ton radar de forteresses s'est éteint automatiquement. Voici le récapitulatif de ta session :",
            )
            color = discord.Color.from_rgb(241, 196, 15)

        embed = discord.Embed(title=title, description=desc, color=color, url=tracker_url)
        embed.add_field(
            name=t(langue, "fort_field_player", defaut="{e_players} Joueur"),
            value=f"`{joueur}`",
            inline=True,
        )
        embed.add_field(
            name=t(langue, "fort_recap_field_duration", defaut="{e_std_stopwatch} Durée"),
            value=f"`{duree_str}`",
            inline=True,
        )
        embed.add_field(
            name=t(langue, "fort_recap_field_targets", defaut="{e_attaque} Cibles repérées"),
            value=f"**{nb_cibles}**",
            inline=True,
        )
        if noms_royaumes:
            embed.add_field(
                name=t(langue, "fort_field_realms", defaut="{e_icon_world} Mondes"),
                value=" • ".join(noms_royaumes),
                inline=False,
            )

        await setup_embed_footer(embed, interaction, langue)
        return embed, tracker_url

    async def fetch_meta_scan(self, session: aiohttp.ClientSession, headers: dict) -> str:
        url = f"{self.base_api}/dungeons/meta"
        try:
            async with session.get(url, headers=headers, timeout=5) as r:
                if r.status == 200:
                    data = await r.json()
                    last_scan = data.get("last_scan_at", "")
                    if last_scan:
                        dt = datetime.fromisoformat(last_scan.replace("Z", "+00:00"))
                        return f"<t:{int(dt.timestamp())}:R>"
        except Exception:
            pass
        return "❓ Inconnu"

    async def verify_and_send(
        self, interaction: discord.Interaction, cibles: list, joueur: str, serveur: str, langue: str
    ):
        headers = await get_api_headers(custom_server=serveur)
        safe_joueur = urllib.parse.quote(joueur, safe="")
        kids = list(set([c["kid"] for c in cibles]))

        kids_str = "%5B" + ",".join(f"%22{k}%22" for k in kids) + "%5D"
        etats = {}

        url = f"{self.base_api}/dungeons?page=1&size=4000&filterByKid={kids_str}&filterByPlayerName={safe_joueur}&nearPlayerName={safe_joueur}"

        try:
            async with self.bot.session.get(url, headers=headers, timeout=10) as r:
                if r.status == 200:
                    dungeons = (await r.json()).get("dungeons", [])
                    maintenant_ts = int(discord.utils.utcnow().timestamp())

                    for d in dungeons:
                        status = "libre"
                        cd_until = d.get("effective_cooldown_until", "")

                        if cd_until:
                            try:
                                ts_cd = int(datetime.fromisoformat(cd_until.replace("Z", "+00:00")).timestamp())
                                if ts_cd > maintenant_ts:
                                    status = "feu"
                            except Exception:
                                pass

                        etats[f"{d['kid']}_{d['position_x']}_{d['position_y']}"] = {
                            "status": status,
                            "cd_until": cd_until,
                            "last_attack": d.get("last_attack", ""),
                        }
        except Exception as e:
            logger.warning(f"⚠️ [Forts] Erreur API lors de la vérification globale : {fmt_net_err(e)}")
            obs.record_error(source="background", scope="verify_and_send", exception=e, cog="forteresses")

        embed = discord.Embed(
            title=t(langue, "fort_verify_title", defaut="{e_icon_search} Résultat de la vérification"),
            color=discord.Color.blue(),
            timestamp=discord.utils.utcnow(),
        )

        for idx, cible in enumerate(cibles, start=1):
            cle = f"{cible['kid']}_{cible['x']}_{cible['y']}"
            etat = etats.get(cle)

            nom_f = t(
                langue,
                "fort_verify_field_name",
                idx=idx,
                royaume=cible["royaume"],
                x=cible["x"],
                y=cible["y"],
                defaut=f"{idx}. {cible['royaume']} `({cible['x']}:{cible['y']})`",
            )

            if not etat:
                status_txt = t(langue, "fort_verify_unknown", defaut="❓ **Inconnu** *(Trop loin ou disparue)*")
            elif etat["status"] == "libre":
                status_txt = t(langue, "fort_verify_free", defaut="{e_std_green_circle} **Attaquable maintenant**")
            else:
                try:
                    dt_cd = datetime.fromisoformat(etat["cd_until"].replace("Z", "+00:00"))
                    ts_cd = int(dt_cd.timestamp())
                    maintenant_ts = int(discord.utils.utcnow().timestamp())
                    minutes_restantes = max(1, int((ts_cd - maintenant_ts) / 60))

                    status_txt = t(
                        langue,
                        "fort_verify_burning",
                        mins=minutes_restantes,
                        ts=ts_cd,
                        defaut=f"🔥 **En feu** *(Dispo dans {minutes_restantes} min)*",
                    )
                except Exception:
                    status_txt = t(langue, "fort_verify_burning_unk", defaut="🔥 **En feu** *(Temps inconnu)*")

            embed.add_field(name=nom_f, value=status_txt, inline=False)

        await setup_embed_footer(embed, interaction, langue)
        await interaction.followup.send(embed=embed, ephemeral=False)

    async def relaunch_scan(
        self,
        interaction: discord.Interaction,
        user_id: str,
        langue: str,
        source_view: FortressActionView = None,
    ):
        data = await load_dungeons_async()
        if user_id not in data.get("sessions", {}):
            if source_view:
                await source_view.disable_all_buttons()
            msg_err = t(
                langue,
                "fort_err_no_session",
                defaut="{e_warning} Ta session de scan est terminée ou introuvable. Relance `/fortress scan` pour en démarrer une nouvelle.",
            )
            return await interaction.followup.send(msg_err, ephemeral=False)

        info = data["sessions"][user_id]
        joueur = info["joueur"]
        kids = info["kids"]
        dist = info["distance_max"]
        notified = info.get("notified", [])
        serveur = info.get("serveur", "E4K_FR1")

        modifie, embed_cibles, cibles_list = await self.fetch_cibles(
            joueur, kids, dist, notified, self.bot.session, serveur=serveur, langue=langue
        )

        if modifie:
            maintenant = discord.utils.utcnow()
            freq = info.get("frequence_minutes", 5)
            # Under the lock, after the API call, so other users' changes made meanwhile are kept.
            async with dungeons_transaction() as data:
                fresh_info = data.get("sessions", {}).get(user_id)
                if fresh_info and fresh_info.get("end_time") == info.get("end_time"):
                    merge_notified(fresh_info, notified)
                    fresh_info["next_scan"] = (maintenant + timedelta(minutes=freq)).isoformat().replace("+00:00", "Z")

        if cibles_list:
            await self.disable_previous_relaunch_buttons(user_id)
            view = FortressActionView(self, user_id, cibles_list, joueur, serveur, langue)
            await setup_embed_footer(embed_cibles, interaction, langue)
            view.message = await interaction.followup.send(embed=embed_cibles, view=view, ephemeral=False, wait=True)
        else:
            embed_attente = discord.Embed(
                title=t(
                    langue,
                    "fort_wait_title",
                    defaut="{e_std_open_mailbox_with_lowered_flag} Calme plat sur les frontières...",
                ),
                color=self.clr_attente,
                description=t(
                    langue,
                    "fort_wait_desc",
                    defaut="{e_std_sleeping_face} **Aucune forteresse n'est attaquable ou proche de s'ouvrir.**\nToutes les structures aux alentours sont verrouillées en phase de reconstruction.\n\n*Le guet reste en alerte invisible et te contactera par MP dès qu'un mur redevient vulnérable !* {e_std_hot_beverage}",
                ),
            )
            await setup_embed_footer(embed_attente, interaction, langue)
            await interaction.followup.send(embed=embed_attente, ephemeral=False)

    def chain_targets_by_coordinates(self, cibles: list) -> list:
        if not cibles:
            return []

        by_kid = defaultdict(list)
        for c in cibles:
            by_kid[c["kid"]].append(c)

        result = []
        for kid, items in by_kid.items():
            items.sort(key=lambda c: c.get("dist", 99999))
            chain = [items.pop(0)]

            while items:
                current = chain[-1]
                best_idx = 0
                best_score = float("inf")

                for i, candidate in enumerate(items):
                    dist_sq = (current["x"] - candidate["x"]) ** 2 + (current["y"] - candidate["y"]) ** 2

                    if candidate["x"] == current["x"] or candidate["y"] == current["y"]:
                        score = dist_sq
                    else:
                        score = 1000000 + dist_sq

                    if score < best_score:
                        best_score = score
                        best_idx = i

                chain.append(items.pop(best_idx))

            result.extend(chain)

        return result

    async def fetch_cibles(
        self,
        joueur: str,
        kids_to_scan: list,
        dist_max: int,
        notified: list,
        session: aiohttp.ClientSession,
        serveur: str = "E4K_FR1",
        langue: str = "fr",
    ):
        headers = await get_api_headers(custom_server=serveur)

        dict_royaumes = {
            1: t(langue, "fort_realm_sands", defaut="Sables {e_dungeon1}"),
            2: t(langue, "fort_realm_ice", defaut="Glaces {e_dungeon2}"),
            3: t(langue, "fort_realm_peaks", defaut="Pics {e_dungeon3}"),
        }
        safe_joueur = urllib.parse.quote(joueur, safe="")
        kids_str = "%5B" + ",".join(f"%22{k}%22" for k in kids_to_scan) + "%5D"

        cibles_dispo = []
        cibles_moins_5min = []
        cibles_moins_1h = []

        url = f"{self.base_api}/dungeons?page=1&size=2000&filterByKid={kids_str}&filterByPlayerName={safe_joueur}&nearPlayerName={safe_joueur}"

        try:
            async with session.get(url, headers=headers, timeout=10) as r:
                if r.status == 200:
                    response_data = await r.json()
                    dungeons = response_data.get("dungeons", [])
                    maintenant_ts = int(discord.utils.utcnow().timestamp())

                    for d in dungeons:
                        kid_dungeon = d.get("kid")
                        raw_dist = d.get("distance")
                        try:
                            dist = float(raw_dist)
                        except Exception:
                            dist = -1.0

                        if dist != -1.0 and dist > dist_max:
                            continue

                        x, y = d.get("position_x"), d.get("position_y")

                        cd_until = d.get("effective_cooldown_until", "")
                        cd_secondes = 0
                        if cd_until:
                            try:
                                ts_cd = int(datetime.fromisoformat(cd_until.replace("Z", "+00:00")).timestamp())
                                cd_secondes = ts_cd - maintenant_ts
                            except Exception:
                                pass

                        if cd_secondes < 0:
                            cd_secondes = 0

                        # Stable across scans (last_attack only changes on a new attack): one alert per state per cycle.
                        etat = "free" if cd_secondes == 0 else ("5m" if cd_secondes <= 300 else "1h")
                        uid = f"{kid_dungeon}_{x}_{y}_{d.get('last_attack')}_{etat}"
                        unk_player = t(langue, "fort_unknown_player", defaut="Inconnu")
                        unk_realm = t(langue, "fort_unknown_realm", kid=kid_dungeon, defaut=f"Monde {kid_dungeon}")

                        cible_data = {
                            "uid": uid,
                            "kid": kid_dungeon,
                            "x": x,
                            "y": y,
                            "dist": dist,
                            "cooldown": cd_secondes,
                            "ancien": d.get("player_name", unk_player),
                            "royaume": dict_royaumes.get(kid_dungeon, unk_realm),
                        }

                        if uid not in notified:
                            if cd_secondes == 0:
                                cibles_dispo.append(cible_data)
                            elif 0 < cd_secondes <= 300:
                                cibles_moins_5min.append(cible_data)
                            elif 300 < cd_secondes <= 3600:
                                cibles_moins_1h.append(cible_data)

        except Exception as e:
            logger.warning(f"⚠️ [Forts] Erreur API Globale fetch_cibles : {fmt_net_err(e)}")
            obs.record_error(source="background", scope="fetch_cibles", exception=e, cog="forteresses")

        last_scan_str = await self.fetch_meta_scan(session, headers)
        lbl_last_scan = t(langue, "fort_lbl_last_scan", defaut="Dernier scan API :")
        txt_last_scan = f"\n*{emo('e_status')} {lbl_last_scan} {last_scan_str}*"

        if cibles_dispo:
            cibles_dispo.sort(key=lambda c: c["dist"] if c["dist"] != -1.0 else 99999)
            vivier = cibles_dispo[:30]
            cibles_a_envoyer = self.chain_targets_by_coordinates(vivier)[:10]

            sessions_modifiees = False
            for c in cibles_a_envoyer:
                notified.append(c["uid"])
                sessions_modifiees = True

            titre = t(langue, "fort_title_avail", defaut="{e_attaque} CIBLES DISPONIBLES IMMÉDIATEMENT")
            embed = discord.Embed(title=titre, color=discord.Color.green())

            embed_desc_base = t(
                langue,
                "fort_desc_avail",
                count=len(cibles_a_envoyer),
                defaut=f"Le guet a repéré **{len(cibles_a_envoyer)}** forteresse(s) prête(s) au pillage :",
            )
            embed.description = embed_desc_base + txt_last_scan

            for idx, c in enumerate(cibles_a_envoyer, start=1):
                dist_str = (
                    t(langue, "fort_dist_val", dist=int(c["dist"]), defaut=f"**{int(c['dist'])}** lieues")
                    if c["dist"] != -1.0
                    else t(langue, "fort_dist_unk", defaut="{e_icon_search} Inconnue")
                )
                name_f = t(
                    langue,
                    "fort_field_name",
                    idx=idx,
                    royaume=c["royaume"],
                    dist_str=dist_str,
                    defaut=f"{idx}. {c['royaume']} ({dist_str})",
                )
                val_f = t(
                    langue,
                    "fort_field_val_avail",
                    x=c["x"],
                    y=c["y"],
                    ancien=c["ancien"],
                    defaut=f"{{e_compass}} Position : `{c['x']}:{c['y']}` {{e_empirerankings}} Dernier roi : *{c['ancien']}*\n**Statut : {{e_std_green_circle}} Attaquable maintenant**",
                )
                embed.add_field(name=name_f, value=val_f, inline=False)

            await setup_embed_footer(embed, None, langue)
            return sessions_modifiees, embed, cibles_a_envoyer

        cibles_finales = []
        embed_color = discord.Color.gold()
        embed_title = ""
        embed_desc = ""
        status_label = ""

        if cibles_moins_5min:
            cibles_moins_5min.sort(key=lambda c: c["cooldown"])
            cibles_finales = cibles_moins_5min[:10]
            embed_title = t(
                langue,
                "fort_title_imminent",
                defaut="{e_time} SURVEILLANCE : Cibles imminentes (< 5 min)",
            )
            embed_color = discord.Color.orange()
            embed_desc = t(
                langue,
                "fort_desc_imminent",
                defaut="Aucune cible libre de suite, mais le guet a identifié ces structures sur le point de s'ouvrir :",
            )
            status_label = t(langue, "fort_status_imminent", defaut="{e_deeporangebullet} Ouverture dans")
        elif cibles_moins_1h:
            cibles_moins_1h.sort(key=lambda c: c["cooldown"])
            cibles_finales = cibles_moins_1h[:10]
            embed_title = t(
                langue,
                "fort_title_anticip",
                defaut="{e_time} ANTICIPATION : Cibles en recharge (< 1 heure)",
            )
            embed_color = discord.Color.red()
            embed_desc = t(
                langue,
                "fort_desc_anticip",
                defaut="Zone calme pour l'instant. Voici les prochaines cibles disponibles dans l'heure pour préparer tes calages :",
            )
            status_label = t(langue, "fort_status_anticip", defaut="{e_tomatobulletpoint} Verrouillée pendant")

        if cibles_finales:
            sessions_modifiees = False
            for c in cibles_finales:
                notified.append(c["uid"])
                sessions_modifiees = True

            embed = discord.Embed(title=embed_title, color=embed_color)
            embed.description = embed_desc + txt_last_scan

            for idx, c in enumerate(cibles_finales, start=1):
                dist_str = (
                    t(langue, "fort_dist_val", dist=int(c["dist"]), defaut=f"**{int(c['dist'])}** lieues")
                    if c["dist"] != -1.0
                    else t(langue, "fort_dist_unk", defaut="{e_icon_search} Inconnue")
                )
                minutes_restantes = max(1, int(c["cooldown"] // 60))

                name_f = t(
                    langue,
                    "fort_field_name",
                    idx=idx,
                    royaume=c["royaume"],
                    dist_str=dist_str,
                    defaut=f"{idx}. {c['royaume']} ({dist_str})",
                )
                val_f = t(
                    langue,
                    "fort_field_val_cd",
                    x=c["x"],
                    y=c["y"],
                    ancien=c["ancien"],
                    status=status_label,
                    mins=minutes_restantes,
                    defaut=f"{{e_compass}} Position : `{c['x']}:{c['y']}` {{e_empirerankings}} Dernier roi : *{c['ancien']}*\n**Statut : {status_label} {minutes_restantes} min**",
                )

                embed.add_field(name=name_f, value=val_f, inline=False)

            await setup_embed_footer(embed, None, langue)
            return sessions_modifiees, embed, cibles_finales

        return False, None, []

    @app_commands.command(name="scan", description="Activates the automatic radar of the free fortresses")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    @app_commands.autocomplete(player=joueur_autocomplete)
    @app_commands.describe(
        player="The player's username to center the search on",
        ice="Monitor the Everwinter Glacier? (Default: False)",
        sands="Monitor the Burning Sands? (Default: False)",
        peaks="Monitor the Fire Peaks? (Default: False)",
    )
    async def f_scan(
        self, interaction: discord.Interaction, player: str, ice: bool = False, sands: bool = False, peaks: bool = False
    ):
        try:
            await interaction.response.defer(ephemeral=False, thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)

        DIST_MAX = 999
        nom_joueur = player.strip()

        kids = []
        if sands:
            kids.append(1)
        if ice:
            kids.append(2)
        if peaks:
            kids.append(3)

        if not kids:
            err_msg = t(
                langue,
                "fort_err_no_realms",
                defaut="{e_error} Tu as laissé tous les mondes sur `False`. Active au moins un royaume !",
            )
            return await interaction.followup.send(err_msg, ephemeral=False)

        data = await load_dungeons_async()
        user_id = str(interaction.user.id)

        if user_id in data.get("sessions", {}):
            await self.deactivate_user_views(user_id)
            msg_warn = t(
                langue,
                "fort_warn_overwrite",
                defaut="{e_warning} **Attention :** Tu avais déjà un radar en cours ! Il vient d'être réinitialisé. Pense à utiliser `/fortress stop` la prochaine fois pour éviter de recevoir des alertes en double.",
            )
            try:
                await interaction.followup.send(msg_warn, ephemeral=True)
            except Exception:
                pass

        nb_sessions_actives = len(data.get("sessions", {}))
        freq_val = min(20, 5 + (nb_sessions_actives // 3))
        duree_val = max(40, 120 - ((nb_sessions_actives // 3) * 10))

        maintenant = discord.utils.utcnow()
        end_time = maintenant + timedelta(minutes=duree_val)

        info_session = {
            "joueur": nom_joueur,
            "kids": kids,
            "distance_max": DIST_MAX,
            "frequence_minutes": freq_val,
            "started_at": maintenant.isoformat().replace("+00:00", "Z"),
            "end_time": end_time.isoformat().replace("+00:00", "Z"),
            "next_scan": (maintenant + timedelta(minutes=freq_val)).isoformat().replace("+00:00", "Z"),
            "notified": [],
            "serveur": serveur,
        }

        modifie, embed_cibles, cibles_list = await self.fetch_cibles(
            nom_joueur, kids, DIST_MAX, info_session["notified"], self.bot.session, serveur=serveur, langue=langue
        )

        async with dungeons_transaction() as data:
            data.setdefault("sessions", {})[user_id] = info_session

        if interaction.guild:
            obs.record_guild_event(
                "fortress_scan_started",
                guild=interaction.guild,
                user_id=interaction.user.id,
                gge_server=serveur,
                new_value=f"player:{nom_joueur}|kids:{kids}|dur:{duree_val}",
            )

        ts_fin = int(end_time.timestamp())
        noms_royaumes = []
        if 1 in kids:
            noms_royaumes.append(t(langue, "fort_realm_sands", defaut="Sables {e_dungeon1}"))
        if 2 in kids:
            noms_royaumes.append(t(langue, "fort_realm_ice", defaut="Glaces {e_dungeon2}"))
        if 3 in kids:
            noms_royaumes.append(t(langue, "fort_realm_peaks", defaut="Pics {e_dungeon3}"))

        st_fluide = t(langue, "fort_status_fluid", defaut="{e_greencirclebullet} `Fluide`")
        st_mod = t(langue, "fort_status_mod", defaut="{e_deeporangebullet} `Modérée`")
        st_elev = t(langue, "fort_status_high", defaut="{e_tomatobulletpoint} `Élevée`")
        status_charge = st_fluide if nb_sessions_actives < 4 else st_mod if nb_sessions_actives < 8 else st_elev

        tracker_url = build_ggetracker_url("/dungeons", campaign="fortress_scan")
        embed_conf = discord.Embed(
            title=t(langue, "fort_setup_title", defaut="{e_events4} Dispositif de Guet Activé"),
            color=self.clr_activation,
            url=tracker_url,
        )
        embed_conf.add_field(
            name=t(langue, "fort_field_player", defaut="{e_players} Joueur"),
            value=f"`{nom_joueur}`",
            inline=False,
        )
        embed_conf.add_field(
            name=t(langue, "fort_field_realms", defaut="{e_icon_world} Mondes"),
            value=" • ".join(noms_royaumes),
            inline=False,
        )
        embed_conf.add_field(
            name=t(langue, "fort_field_freq", defaut="{e_time} Fréquence"), value=f"`{freq_val} min`", inline=True
        )
        embed_conf.add_field(
            name=t(langue, "fort_field_end", defaut="⏳ Fin du guet"), value=f"<t:{ts_fin}:R>", inline=True
        )
        embed_conf.add_field(
            name=t(langue, "fort_field_load", defaut="{e_stats} Charge Bot"), value=f"{status_charge}", inline=True
        )
        await setup_embed_footer(embed_conf, interaction, langue)
        await interaction.followup.send(embed=embed_conf, view=GgeTrackerLinkView(tracker_url), ephemeral=False)

        logger.info(f"🟢 [Forts] {interaction.user.name} a démarré un scan radar pour {nom_joueur}.")

        if cibles_list:
            view = FortressActionView(self, user_id, cibles_list, nom_joueur, serveur, langue)
            await setup_embed_footer(embed_cibles, interaction, langue)
            view.message = await interaction.followup.send(embed=embed_cibles, view=view, ephemeral=False, wait=True)
        else:
            embed_attente = discord.Embed(
                title=t(
                    langue,
                    "fort_wait_title",
                    defaut="{e_std_open_mailbox_with_lowered_flag} Calme plat sur les frontières...",
                ),
                color=self.clr_attente,
                description=t(
                    langue,
                    "fort_wait_desc",
                    defaut="{e_std_sleeping_face} **Aucune forteresse n'est attaquable ou proche de s'ouvrir (rien à moins d'une heure).**\nToutes les structures aux alentours sont verrouillées en phase de reconstruction.\n\n*Profites-en pour former de nouvelles troupes, gérer ton alliance ou t'accorder une pause café. Le guet reste en alerte invisible et te contactera par MP dès qu'un mur redevient vulnérable !* {e_std_hot_beverage}",
                ),
            )
            await setup_embed_footer(embed_attente, interaction, langue)
            await interaction.followup.send(embed=embed_attente, ephemeral=False)
        await prompt_vote_if_lucky(interaction, probability_percent=15, langue=langue)

    @app_commands.command(name="stop", description="Stop your fortress scanning session")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def f_stop(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(ephemeral=False, thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)
        user_id = str(interaction.user.id)

        await self.deactivate_user_views(user_id)

        async with dungeons_transaction() as data:
            session_info = data.get("sessions", {}).pop(user_id, None)
        if session_info is not None:
            logger.info(f"🛑 [Forts] {interaction.user.name} a stoppé son scan radar.")

            if interaction.guild:
                obs.record_guild_event(
                    "fortress_scan_stopped", guild=interaction.guild, user_id=interaction.user.id, gge_server=serveur
                )

            embed_recap, tracker_url = await self.build_session_recap_embed(
                session_info, langue, stopped_manually=True, interaction=interaction
            )
            await interaction.followup.send(embed=embed_recap, view=GgeTrackerLinkView(tracker_url), ephemeral=False)
        else:
            await interaction.followup.send(
                t(langue, "fort_stop_fail", defaut="{e_error} Tu n'as aucune session active."),
                ephemeral=False,
            )
        await prompt_vote_if_lucky(interaction, probability_percent=15, langue=langue)

    @tasks.loop(minutes=1)
    async def dungeon_spy_task(self):
        obs.set_task_name("dungeon_spy_task")
        try:
            data = await load_dungeons_async()
            sessions = data.get("sessions", {})
            if not sessions:
                return

            users_data = await load_json_async(CONFIG_DIR / "users.json", {}, "load_users_dungeons")

            maintenant = discord.utils.utcnow()
            sessions_modifiees = False
            ended_sessions = []
            scanned = []
            # Maintenance: sessions still end and scan (targets marked notified), only the DMs are dropped
            paused = getattr(self.bot, "maintenance_mode", False)

            for user_id, info in list(sessions.items()):
                joueur = info.get("joueur", "Inconnu")
                serveur = info.get("serveur", "E4K_FR1")
                langue = users_data.get(user_id, {}).get("langue", "fr")

                try:
                    end_dt = datetime.fromisoformat(info["end_time"].replace("Z", "+00:00"))
                    if maintenant > end_dt:
                        session_info = data["sessions"].pop(user_id)
                        ended_sessions.append((user_id, session_info.get("end_time")))
                        sessions_modifiees = True
                        await self.deactivate_user_views(user_id)
                        if paused:
                            continue
                        try:
                            user = self.bot.get_user(int(user_id)) or await self.bot.fetch_user(int(user_id))
                            embed_recap, tracker_url = await self.build_session_recap_embed(
                                session_info, langue, stopped_manually=False
                            )
                            await user.send(embed=embed_recap, view=GgeTrackerLinkView(tracker_url))
                            logger.info(f"🏁 [Forts] Session terminée naturellement pour {user.name}.")
                        except Exception:
                            pass
                        continue
                except Exception:
                    pass

                try:
                    next_scan_dt = datetime.fromisoformat(info["next_scan"].replace("Z", "+00:00"))
                    if maintenant < next_scan_dt:
                        continue
                except Exception:
                    pass

                kids = info.get("kids", [2])
                dist = info.get("distance_max", 999)
                if "notified" not in info:
                    info["notified"] = []

                modifie, embed_cibles, cibles_list = await self.fetch_cibles(
                    joueur, kids, dist, info["notified"], self.bot.session, serveur=serveur, langue=langue
                )

                freq = info.get("frequence_minutes", 5)
                info["next_scan"] = (maintenant + timedelta(minutes=freq)).isoformat().replace("+00:00", "Z")
                scanned.append(user_id)
                sessions_modifiees = True

                if cibles_list and not paused:
                    try:
                        await self.disable_previous_relaunch_buttons(user_id)
                        user = self.bot.get_user(int(user_id)) or await self.bot.fetch_user(int(user_id))
                        view = FortressActionView(self, user_id, cibles_list, joueur, serveur, langue)
                        logger.info(
                            f"📤 [Forts] Envoi automatique de nouvelles cibles à {user.name} ({user_id}) pour {joueur}."
                        )
                        view.message = await user.send(embed=embed_cibles, view=view)

                        obs.record_alert(
                            source="fortress",
                            alert_type="spawned",
                            gge_server=serveur,
                            channel="dm",
                            recipients=1,
                            delivered=1,
                            failed=0,
                            dm_blocked=0,
                        )
                    except discord.Forbidden:
                        obs.record_alert(
                            source="fortress",
                            alert_type="spawned",
                            gge_server=serveur,
                            channel="dm",
                            recipients=1,
                            delivered=0,
                            failed=1,
                            dm_blocked=1,
                        )
                    except Exception as e:
                        logger.error(f"❌ [Forts] Erreur d'envoi MP à {user_id}: {fmt_net_err(e)}")
                        obs.record_alert(
                            source="fortress",
                            alert_type="spawned",
                            gge_server=serveur,
                            channel="dm",
                            recipients=1,
                            delivered=0,
                            failed=1,
                            dm_blocked=0,
                        )

            if sessions_modifiees:
                # Under the lock: users may have started/stopped a session while this loop was scanning.
                async with dungeons_transaction() as fresh:
                    fresh_sessions = fresh.setdefault("sessions", {})
                    # Match on end_time so a session restarted meanwhile is left untouched.
                    for user_id, end_time in ended_sessions:
                        if fresh_sessions.get(user_id, {}).get("end_time") == end_time:
                            del fresh_sessions[user_id]
                    # Only the sessions scanned here: the others were not touched and may have changed meanwhile.
                    for user_id in scanned:
                        info = sessions[user_id]
                        if fresh_sessions.get(user_id, {}).get("end_time") == info.get("end_time"):
                            fresh_sessions[user_id]["next_scan"] = info.get("next_scan")
                            merge_notified(fresh_sessions[user_id], info.get("notified", []))

        except Exception as e:
            logger.error(f"❌ [Forts CRASH FATAL] : {traceback.format_exc()}")
            obs.record_error(
                source="task", scope="dungeon_spy_task", exception=e, cog="forteresses", severity="critical"
            )

    @dungeon_spy_task.before_loop
    async def before_dungeon_spy(self):
        # Translations load in on_ready: earlier, every DM of the first run would use the French default text.
        await self.bot.wait_until_ready()

    @app_commands.command(name="history", description="View a player's fortress attack history (up to 365 days)")
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    @app_commands.autocomplete(player=joueur_autocomplete)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def f_history(self, interaction: discord.Interaction, player: str):
        try:
            await interaction.response.defer(ephemeral=False, thinking=True)
        except Exception:
            return

        langue, serveur = await get_server_config(interaction)
        headers = await get_api_headers(custom_server=serveur)
        lbl_date = t(langue, "guerre_lbl_date_data", defaut="{e_time} **Données datées de :**")

        player_id = None
        vrai_nom = player
        cache = await get_cached_data(serveur)
        local_data = cache.get("players_data", {})

        for p_name, p_info in local_data.items():
            if p_name.lower() == player.lower():
                player_id = str(p_info.get("player_id", p_info.get("id", "")))
                vrai_nom = p_name
                break

        if not player_id:
            try:
                async with self.bot.session.get(
                    f"{self.base_api}/players/{urllib.parse.quote(player, safe='')}", headers=headers, timeout=8
                ) as r:
                    if r.status == 200:
                        p_data = await r.json()
                        if isinstance(p_data, list) and p_data:
                            p_data = p_data[0]
                            player_id = str(p_data.get("player_id", p_data.get("id", "")))
                            vrai_nom = p_data.get("player_name", player)
            except Exception as e:
                logger.warning(f"⚠️ [Forts] Erreur recherche joueur API : {fmt_net_err(e)}")

        if not player_id:
            return await interaction.followup.send(
                t(
                    langue,
                    "ev_woa_player_not_found",
                    p=player,
                    defaut=f"{{e_error}} Joueur **{player}** introuvable sur le serveur {serveur}.",
                )
            )

        url_history = f"{self.base_api}/dungeons/player/{player_id}?lastDays=365"
        try:
            async with self.bot.session.get(url_history, headers=headers, timeout=12) as r:
                if r.status != 200:
                    return await interaction.followup.send(
                        t(
                            langue,
                            "fort_err_api",
                            defaut="{e_error} Impossible de récupérer l'historique depuis l'API.",
                        )
                    )
                data = await r.json()
                dungeons = data.get("dungeons", [])
        except Exception as e:
            logger.warning(f"⚠️ [Forts] Erreur API Fortress History : {fmt_net_err(e)}")
            return await interaction.followup.send(
                t(langue, "ev_err_tech", e=fmt_net_err(e), defaut=f"{{e_error}} Erreur technique : {fmt_net_err(e)}")
            )

        if not dungeons:
            return await interaction.followup.send(
                t(
                    langue,
                    "fort_hist_empty",
                    p=vrai_nom,
                    defaut=f"📭 **{vrai_nom}** n'a attaqué aucune forteresse enregistrée durant l'année écoulée.",
                )
            )

        dungeons.sort(key=lambda x: x.get("attacked_at", ""), reverse=True)

        latest_attack_ts = int(discord.utils.utcnow().timestamp())
        if dungeons and dungeons[0].get("attacked_at"):
            try:
                latest_dt = datetime.fromisoformat(dungeons[0]["attacked_at"].replace("Z", "+00:00"))
                latest_attack_ts = int(latest_dt.timestamp())
            except Exception:
                pass

        total_hits = len(dungeons)

        dict_royaumes = {
            1: t(langue, "fort_realm_sands", defaut="Sables {e_dungeon1}"),
            2: t(langue, "fort_realm_ice", defaut="Glaces {e_dungeon2}"),
            3: t(langue, "fort_realm_peaks", defaut="Pics {e_dungeon3}"),
        }
        kid_counts = Counter(d.get("kid") for d in dungeons if d.get("kid"))

        total_rubies = (kid_counts.get(1, 0) * 280) + (kid_counts.get(2, 0) * 50) + (kid_counts.get(3, 0) * 370)
        rubies_str = f"{total_rubies:,}".replace(",", " ")

        best_kid, best_kid_count = kid_counts.most_common(1)[0]
        royaume_prefere = dict_royaumes.get(best_kid, f"Monde {best_kid}")
        pct_kid = (best_kid_count / total_hits) * 100

        date_counts = Counter(d.get("attacked_at", "")[:10] for d in dungeons if d.get("attacked_at"))
        best_date_str, best_date_count = date_counts.most_common(1)[0]
        try:
            best_date_obj = datetime.strptime(best_date_str, "%Y-%m-%d")
            jour_actif_str = best_date_obj.strftime("%d/%m/%Y")
        except Exception:
            jour_actif_str = best_date_str

        stats_desc = t(
            langue,
            "fort_hist_stats",
            tot=total_hits,
            rp=royaume_prefere,
            pct=f"{pct_kid:.1f}",
            j=jour_actif_str,
            jc=best_date_count,
            rub=rubies_str,
            defaut=(
                f"**{{e_stats}} Bilan Annuel**\n"
                f"{{e_attaque}} **Total des attaques :** {total_hits}\n"
                f"{{e_ruby}} **Gains estimés :** {rubies_str} Rubis\n"
                f"{{e_std_world_map}} **Royaume favori :** {royaume_prefere} *( {pct_kid:.1f}% des frappes )*\n"
                f"{{e_std_crossed_swords}} **Jour le plus actif :** {jour_actif_str} *( {best_date_count} attaques )*"
            ),
        )

        daily_stats = {}
        for d in dungeons:
            kid = d.get("kid")
            dt_str = d.get("attacked_at", "")[:10]

            if not dt_str or not kid:
                continue

            if dt_str not in daily_stats:
                daily_stats[dt_str] = {1: 0, 2: 0, 3: 0, "rubies": 0}

            daily_stats[dt_str][kid] += 1

            rubies_gained = {1: 280, 2: 50, 3: 370}.get(kid, 0)
            daily_stats[dt_str]["rubies"] += rubies_gained

        lignes = []

        for day_str, stats in sorted(daily_stats.items(), reverse=True):
            try:
                day_obj = datetime.strptime(day_str, "%Y-%m-%d")
                day_fmt = day_obj.strftime("%d/%m/%Y")
            except Exception:
                day_fmt = day_str

            details_royaumes = []
            if stats[1] > 0:
                details_royaumes.append(f"{stats[1]} {emo('e_dungeon1')}")
            if stats[2] > 0:
                details_royaumes.append(f"{stats[2]} {emo('e_dungeon2')}")
            if stats[3] > 0:
                details_royaumes.append(f"{stats[3]} {emo('e_dungeon3')}")

            texte_royaumes = " │ ".join(details_royaumes)
            jour_rubis = f"{stats['rubies']:,}".replace(",", " ")

            lignes.append(f"• **{day_fmt}** : {texte_royaumes} ➔ **{jour_rubis}** {emo('e_ruby')}")

        tracker_url = build_ggetracker_url("/dungeons", campaign="fortress_history")

        embeds = []
        chunk_size = 5
        nb_pages = max(1, (len(lignes) - 1) // chunk_size + 1)

        title = t(
            langue,
            "fort_hist_title",
            p=vrai_nom,
            defaut=f"{{e_events4}} Historique des Pillages : {vrai_nom}",
        )

        for i in range(0, len(lignes), chunk_size):
            chunk = lignes[i : i + chunk_size]
            page_actuelle = (i // chunk_size) + 1

            embed = discord.Embed(title=title, color=self.clr_attente, url=tracker_url)
            embed.description = f"{lbl_date} <t:{latest_attack_ts}:F> (<t:{latest_attack_ts}:R>)\n\n{stats_desc}"

            field_value = "\n".join(chunk)
            f_title = t(
                langue,
                "fort_hist_page_title",
                curr=page_actuelle,
                tot=nb_pages,
                defaut=f"{{e_memberlist}} Rapports journaliers (Page {page_actuelle}/{nb_pages})",
            )

            if field_value:
                embed.add_field(name=f_title, value=field_value, inline=False)

            await setup_embed_footer(embed, interaction, langue)
            embeds.append(embed)

        if not embeds:
            return

        if len(embeds) == 1:
            await interaction.followup.send(embed=embeds[0], view=GgeTrackerLinkView(tracker_url))
        else:
            view = PaginationView(embeds)
            add_ggetracker_button(view, tracker_url)
            view.message = await interaction.followup.send(embed=embeds[0], view=view, wait=True)
        await prompt_vote_if_lucky(interaction, probability_percent=8, langue=langue)


async def setup(bot: commands.Bot):
    await bot.add_cog(ForteressesCog(bot))
