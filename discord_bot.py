import asyncio
import hashlib
import hmac
import json
import logging
import os
import signal
import socket
import sys
import time
import traceback
from collections.abc import Coroutine
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import aiohttp
import defusedxml.ElementTree as ET
import discord
from aiohttp import web
from discord.ext import commands, tasks

import observability as obs
from cogs.iles_orageuses import storm_transaction
from emojis import sync_and_load_emojis
from utils import (
    BASE_DATA_PATH,
    BOT_VERSION,
    CONFIG_DIR,
    JOUEURS_DIR,
    MON_ID_DISCORD,
    SERVEURS_DIR,
    TOKEN,
    TOPGG_TOKEN,
    GuardedView,
    SupportLinkView,
    async_json_load,
    cache_mngr,
    charger_langues,
    clear_config_cache,
    diff_server_catalog,
    dungeons_transaction,
    get_api_headers,
    get_file_lock,
    get_server_config,
    json_transaction,
    load_blocks_async,
    load_configuration_async,
    load_dungeons_async,
    load_json_async,
    load_maintenance,
    maintenance_message,
    save_configuration_async,
    surveillance_transaction,
    t,
    warn_if_late,
    write_text_atomic,
)


class RateLimitedSession:
    """Wrapper global pour limiter la cadence des requêtes HTTP sans héritage."""

    def __init__(self, limit=5, delay=0.3, **kwargs):
        self._semaphore = asyncio.Semaphore(limit)
        self._delay = delay
        self.session = aiohttp.ClientSession(**kwargs)
        self.closed = False

    def get(self, *args, **kwargs):
        return _RequestContextManager(self, self.session.get(*args, **kwargs))

    def post(self, *args, **kwargs):
        return _RequestContextManager(self, self.session.post(*args, **kwargs))

    # --- MÉTHODE AJOUTÉE POUR COMPATIBILITÉ 'AWAIT' DIRECT ---
    async def request(self, method, url, **kwargs):
        return await _RequestContextManager(self, self.session.request(method, url, **kwargs))

    async def close(self):
        if not self.closed:
            await self.session.close()
            self.closed = True


class _RequestContextManager(Coroutine):
    """
    Hybride magique :
    1. Fonctionne avec 'async with' (Context Manager)
    2. Fonctionne avec 'await' direct
    3. Passe les tests de 'asyncio.create_task' et 'asyncio.gather'
    """

    def __init__(self, rl_session, request_coro):
        self.rl_session = rl_session
        self.request_coro = request_coro
        self.response = None
        self._coro = self._execute()  # Encapsulation d'une vraie coroutine

    async def _execute(self):
        await self.rl_session._semaphore.acquire()
        try:
            if self.rl_session._delay > 0:
                await asyncio.sleep(self.rl_session._delay)
            self.response = await self.request_coro
            return self.response
        finally:
            self.rl_session._semaphore.release()

    # ==========================================
    # SUPPORT DU 'async with'
    # ==========================================
    async def __aenter__(self):
        return await self._coro

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.response:
            self.response.close()

    # ==========================================
    # SUPPORT NATIF COROUTINE (create_task, gather)
    # ==========================================
    def send(self, value):
        return self._coro.send(value)

    def throw(self, typ, val=None, tb=None):
        return self._coro.throw(typ, val, tb)

    def close(self):
        return self._coro.close()

    def __await__(self):
        return self._coro.__await__()


# =======================================
# INITIALISATION DU BOT, OBS ET DES LOGS
# =======================================
logger = logging.getLogger("GGE_Bot")
logger.setLevel(logging.INFO)

obs.setup(logger, bot_version=BOT_VERSION)


def custom_log_namer(default_name):
    return default_name.replace(".log.", "_") + ".log"


class ExpiredAutocompleteFilter(logging.Filter):
    """Turns discord.py's ERROR + traceback for an expired autocomplete (10062) into a one-line warning.

    Discord drops an autocomplete once the user types the next letter: nothing to fix, only noise in the log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, discord.NotFound) and exc.code == 10062 and "autocomplete" in str(record.msg):
            record.levelno, record.levelname = logging.WARNING, "WARNING"
            record.msg = "⚠️ [Autocomplete] Expirée avant la réponse : %r (Guild: %s, User: %s)"
            record.exc_info = record.exc_text = None
        return True


def _setup_logging() -> None:
    """File and console log handlers. Called from __main__ only: importing this module must not touch the disk."""
    os.makedirs("/app/logs/general", exist_ok=True)
    os.makedirs("/app/data", exist_ok=True)

    formatter = logging.Formatter("%(asctime)s | [%(levelname)s] | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = TimedRotatingFileHandler(
        "/app/logs/general/discord_bot.log", when="midnight", interval=1, backupCount=31, encoding="utf-8-sig"
    )
    file_handler.namer = custom_log_namer
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    # discord.py's own loggers (view errors, gateway RESUMED, rate limits) already print on the console through the
    # root handler; this only adds the log file, so those lines stop being missing from discord_bot.log.
    logging.getLogger("discord").addHandler(file_handler)
    logging.getLogger("discord.app_commands.tree").addFilter(ExpiredAutocompleteFilter())


# =======================================
# MESSAGE BIENVENUE/TUTOS AU NOUVEAUX SERVEURS
# =======================================
class WelcomeView(GuardedView):
    def __init__(self):
        super().__init__(timeout=None)

    def get_welcome_embed(self, lang="fr"):
        title = t(lang, "welcome_title", defaut="{e_std_winking_face} Welcome to GGE Assistant!")
        desc = t(lang, "welcome_desc", defaut="Here is how to get started:")

        embed = discord.Embed(title=title, description=desc, color=0x0B1D51)

        embed.add_field(
            name=t(lang, "welcome_step1_title", defaut="{e_one} Configuration"),
            value=t(lang, "welcome_step1_desc", defaut="Use </setup:0> to configure your profile."),
            inline=False,
        )
        embed.add_field(
            name=t(lang, "welcome_step2_title", defaut="{e_two} Tools"),
            value=t(lang, "welcome_step2_desc", defaut="Type </help:0> to see all commands."),
            inline=False,
        )
        embed.add_field(
            name=t(lang, "welcome_step3_title", defaut="{e_three} Server Setup"),
            value=t(
                lang,
                "welcome_step3_desc",
                defaut="Use </server-setup:0> to interactively configure all your server alerts, channels, and pings in one place (Admins only).",
            ),
            inline=False,
        )

        embed.set_footer(text=t(lang, "welcome_footer", defaut="Select your language below."))
        return embed

    @discord.ui.button(
        label="Français",
        emoji="🇫🇷",
        style=discord.ButtonStyle.secondary,
        custom_id="welc_fr",
    )
    async def btn_fr(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.get_welcome_embed("fr"))

    @discord.ui.button(
        label="English",
        emoji="🇬🇧",
        style=discord.ButtonStyle.secondary,
        custom_id="welc_en",
    )
    async def btn_en(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.get_welcome_embed("en"))

    @discord.ui.button(
        label="Deutsch",
        emoji="🇩🇪",
        style=discord.ButtonStyle.secondary,
        custom_id="welc_de",
    )
    async def btn_de(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.get_welcome_embed("de"))

    @discord.ui.button(
        label="Čeština",
        emoji="🇨🇿",
        style=discord.ButtonStyle.secondary,
        custom_id="welc_cs",
    )
    async def btn_cs(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.get_welcome_embed("cs"))


# =======================================
# CLASSE PRINCIPALE
# =======================================
RUNNING_FLAG = BASE_DATA_PATH / "bot_running.flag"


def _mark_running() -> bool:
    """Create the running flag. True if it was already there: the previous process never reached close()."""
    unclean = RUNNING_FLAG.exists()
    RUNNING_FLAG.touch()
    return unclean


class GGEAssistantBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        # Needed for the owner's "!" prefix commands. The privileged "members" intent is not used anywhere.
        intents.message_content = True

        # Replies echo names users type ("@everyone" as a player name): no mass ping unless a send allows it.
        # The alerts that ping a role on purpose pass their own allowed_mentions.
        super().__init__(
            # The local beta sets another one: a "!m" typed where both bots are must not reach the prod bot too.
            command_prefix=os.getenv("BOT_PREFIX", "!"),
            intents=intents,
            help_command=None,
            chunk_guilds_at_startup=False,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
        )

        self.maintenance_mode = load_maintenance()

        self.tree.interaction_check = self.global_interaction_check
        self.scan_flag_detected = False
        # on_ready fires again on every gateway reconnect: restart notices must go out once per process
        self._startup_notified = False
        self.unclean_restart = False

        self.status_index = 0
        self.custom_status = None

        self.tree.on_error = self.on_tree_error

    # =======================================
    # SETUP
    # =======================================
    async def setup_hook(self):

        # =======================================
        # VERIFICATION TOKEN TOPGG
        # =======================================
        if TOPGG_TOKEN and TOPGG_TOKEN != "FAUX_TOKEN":
            self.topgg_token = TOPGG_TOKEN
            logger.info("🟢 [Bot] Token Top.gg enregistré (utilisation via aiohttp v1).")
        else:
            self.topgg_token = None
            logger.warning("⚠️ [Bot] Aucun token Top.gg détecté. Les requêtes de vote seront ignorées.")

        # =======================================
        # DEMMARAGE OBS
        # =======================================
        await obs.start(self)

        # =======================================
        # ARRÊT PROPRE ET DÉTECTION DES CRASHS
        # =======================================
        # Python is PID 1 in Docker and ignores SIGTERM without a handler: docker stop waited 10 s, then SIGKILL skipped close().
        def _on_sigterm():
            self._sigterm_task = asyncio.create_task(self.close())

        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, _on_sigterm)
        except NotImplementedError:  # Windows
            pass

        self.unclean_restart = await asyncio.to_thread(_mark_running)
        if self.unclean_restart:
            logger.warning(
                "⚠️ [Bot] Redémarrage inattendu : le processus précédent s'est arrêté sans close() (crash, OOM ou kill)."
            )
            obs.record_error(
                source="core",
                scope="unclean_restart",
                severity="critical",
                cog="core",
                traceback_text="Previous process exited without close(): crash, OOM kill or SIGKILL.",
            )

        # =======================================
        # CONNEXION IPV4 ET RATE-LIMIT GLOBALE
        # =======================================
        connecteur_ipv4 = aiohttp.TCPConnector(family=socket.AF_INET)
        self.session = RateLimitedSession(limit=20, delay=0.05, connector=connecteur_ipv4)

        # =======================================
        # EMOJIS (avant les cogs : certains appellent emo() à l'import)
        # =======================================
        await sync_and_load_emojis(self, auto_upload=True)

        # =======================================
        # CHARGEMENT DES COGS
        # =======================================
        logger.info("🔌 [Bot] Chargement des modules ...")
        extensions = [
            "cogs.admin",
            "cogs.aide",
            "cogs.alliances",
            "cogs.calendrier",
            "cogs.cible",
            "cogs.classement",
            "cogs.configuration",
            "cogs.evenements",
            "cogs.faille",
            "cogs.forteresses",
            "cogs.gge_hub_community",
            "cogs.grand_tournoi",
            "cogs.iles_orageuses",
            "cogs.joueurs",
            "cogs.kingdoms_league",
            "cogs.offres",
            "cogs.radar",
            "cogs.roue_richesses",
            "cogs.scan_serveurs",
            "cogs.soutien",
        ]
        for ext in extensions:
            try:
                await self.load_extension(ext)
                logger.info(f"✅ [Bot] Module {ext} chargé.")
            except Exception as e:
                logger.error(f"❌ [Bot] Erreur chargement module {ext} : {e}")

        # =======================================
        # INITIALISATION DES TASKS
        # =======================================
        await asyncio.sleep(5)
        # The emergency scan runs inside this process and removes its flag in a finally: one found now is orphaned.
        stale_flag = BASE_DATA_PATH / "scan.flag"
        if await asyncio.to_thread(stale_flag.exists):
            await asyncio.to_thread(stale_flag.unlink, missing_ok=True)
            logger.warning("⚠️ [Bot] scan.flag orphelin supprimé au démarrage (arrêt pendant un scan).")
        if not self.flag_watcher_task.is_running():
            self.flag_watcher_task.start()
            logger.info("🛰️ [Tasks] flag_watcher_task initialisée dans le setup_hook.")

        if not self.status_task.is_running():
            self.status_task.start()
            logger.info("🛰️ [Tasks] status_task initialisée dans le setup_hook.")

        if not self.sync_topgg_votes_task.is_running():
            self.sync_topgg_votes_task.start()
            logger.info("🛰️ [Tasks] sync_topgg_votes_task initialisée dans le setup_hook.")

        if not self.post_server_count_task.is_running():
            self.post_server_count_task.start()
            logger.info("🛰️ [Tasks] post_server_count_task initialisée dans le setup_hook.")

        if not self.update_servers_task.is_running():
            self.update_servers_task.start()
            logger.info("🛰️ [Tasks] update_special_servers_task initialisée dans le setup_hook.")

        self.add_view(WelcomeView())

        # A top.gg vote payload is tiny; the 1 MiB default only helps whoever floods the unauthenticated port.
        self.web_app = web.Application(client_max_size=64 * 1024)
        self.web_app.router.add_post("/dblwebhook", self.vote_handler)
        self.web_app.router.add_get("/", self.health_handler)
        self.web_runner = web.AppRunner(self.web_app)
        await self.web_runner.setup()

        self.web_site = web.TCPSite(self.web_runner, "0.0.0.0", 5011)
        await self.web_site.start()
        logger.info("🌐 [Webhook] Serveur web en écoute sur le port 5011.")

        # =======================================
        # IDs DES COMMANDES (mentions </cmd:id> cliquables)
        # =======================================
        try:
            cache_mngr.command_ids = {cmd.name: cmd.id for cmd in await self.tree.fetch_commands()}
        except Exception as e:
            logger.warning(f"⚠️ [Bot] Impossible de récupérer les IDs des commandes : {e}")

    # =======================================
    # BOT PRÊT
    # =======================================
    async def on_ready(self):
        charger_langues()
        commit = os.getenv("GIT_SHA", "local")[:7]
        logger.info(f"✅ [Bot] Bot connecté en tant que {self.user} (ID: {self.user.id}) | commit {commit}")
        logger.info("🟢 [Bot] Démarrage du système de logs...")

        # ==========================================
        # VERIFICATION MAINTENANCE
        # ==========================================
        if self.maintenance_mode:
            statut_maint = t("en", "bot_activity_maintenance", defaut="🚧 EN MAINTENANCE 🚧")
            activity = discord.Activity(type=discord.ActivityType.watching, name=statut_maint)
            target_status = discord.Status.dnd
        else:
            activity = discord.Activity(type=discord.ActivityType.watching, name="/setup ➔ /help")
            target_status = discord.Status.online

        if not self.is_closed():
            await self.change_presence(activity=activity, status=target_status)
        logger.info(f"📡 [Bot] Statut mis à jour : {activity.name} | Pastille : {target_status}")

        if self._startup_notified:
            logger.info("🔁 [Bot] Reconnexion au gateway : notifications de démarrage déjà envoyées.")
            return
        self._startup_notified = True

        # ==========================================
        # WEBHOOK START NOTIFICATION
        # ==========================================
        webhook_start = os.getenv("WEBHOOK_START")
        if webhook_start and webhook_start.startswith("http"):
            infos = f"**Version :** `{BOT_VERSION}`\n**Serveurs :** `{len(self.guilds)}`"
            if self.unclean_restart:
                embed = discord.Embed(
                    title="⚠️ Redémarrage inattendu",
                    description=(
                        "Le processus précédent s'est arrêté sans arrêt propre : crash, manque de mémoire (OOM) ou kill. "
                        f"Le bot est de nouveau en ligne.\n{infos}"
                    ),
                    color=0xE67E22,
                )
            else:
                embed = discord.Embed(
                    title="🚀 Redémarrage Réussi",
                    description=f"Le bot est de nouveau en ligne et 100% opérationnel.\n{infos}",
                    color=0x2ECC71,
                )
            try:
                webhook = discord.Webhook.from_url(webhook_start, session=self.session.session)
                obs.spawn(webhook.send(embed=embed, username="GGE Console 🟢"))
            except Exception as e:
                logger.error(f"❌ [Bot] Impossible d'envoyer le webhook de démarrage : {e}")

        try:
            path_fort = JOUEURS_DIR / "forteresses_sessions.json"
            path_users = CONFIG_DIR / "users.json"

            # In maintenance the fortress radar is paused: "your radar resumed" would be false.
            if path_fort.exists() and not self.maintenance_mode:
                sessions = (await load_dungeons_async()).get("sessions", {})

                if sessions:
                    users_data = await load_json_async(path_users, {}, "load_users_restart")

                    logger.info(f"🛑 [Redémarrage] Envoi du préavis de reprise à {len(sessions)} joueurs...")

                    for uid in sessions.keys():
                        try:
                            user = self.get_user(int(uid)) or await self.fetch_user(int(uid))
                            langue = users_data.get(uid, {}).get("langue", "fr")

                            titre = t(langue, "bot_restart_notify_title", defaut="{e_refresh} Redémarrage système")
                            desc = t(
                                langue,
                                "bot_restart_notify_desc",
                                defaut=(
                                    "{e_working} Une mise à jour ou une maintenance du système vient d'avoir lieu.\n\n"
                                    "{e_icon_search} Votre radar de forteresses a repris automatiquement en arrière-plan.\n"
                                    "{e_nocheck} Veuillez noter que les boutons interactifs (*Relancer / Vérifier*) de vos anciennes alertes ne sont désormais plus fonctionnels.\n\n"
                                    "{e_check} *(Retour à la normale effectif)*"
                                ),
                            )

                            embed = discord.Embed(title=titre, description=desc, color=discord.Color.orange())
                            await user.send(embed=embed)
                        except Exception:
                            pass
                        await asyncio.sleep(1)  # One DM per second: a burst to every session risks a 429.

        except Exception as e:
            logger.error(f"❌ [Bot] Erreur lors de l'envoi du préavis au démarrage : {e}")

    # ==========================================
    # NOUVEAU SERVEUR
    # ==========================================
    async def on_guild_join(self, guild: discord.Guild):
        logger.info(
            f"🎉 [NOUVEAU SERVEUR] Le bot a rejoint '{guild.name}' (ID: {guild.id}) | Membres : {guild.member_count}"
        )

        obs.record_guild_event("guild_join", guild=guild, guild_total=len(self.guilds))
        obs.upsert_guild(guild=guild, is_active=1)

        webhook_servers = os.getenv("WEBHOOK_JOIN")
        if webhook_servers and webhook_servers.startswith("http"):
            if guild.owner:
                proprio = guild.owner.name
            elif guild.owner_id:
                try:
                    owner_user = await self.fetch_user(guild.owner_id)
                    proprio = owner_user.name
                except Exception:
                    proprio = f"ID: {guild.owner_id}"
            else:
                proprio = "Inconnu"

            embed = discord.Embed(
                title="🎉 Nouveau Serveur Rejoint !",
                description=f"**Nom :** `{guild.name}`\n**ID :** `{guild.id}`\n**Membres :** `{guild.member_count}`\n**Propriétaire :** `{proprio}`",
                color=0x2ECC71,
            )
            try:
                webhook = discord.Webhook.from_url(webhook_servers, session=self.session.session)
                await webhook.send(embed=embed, username="GGE Serveurs 📈")
            except Exception as e:
                logger.error(f"❌ [Bot] Erreur Webhook Join : {e}")

        channel_to_send = guild.system_channel

        def can_send_welcome(channel):
            if not channel:
                return False
            perms = channel.permissions_for(guild.me)
            return perms.view_channel and perms.send_messages and perms.embed_links

        if not can_send_welcome(channel_to_send):
            channel_to_send = None
            for channel in guild.text_channels:
                if can_send_welcome(channel):
                    channel_to_send = channel
                    break

        if channel_to_send:
            view = WelcomeView()
            embed_initial = view.get_welcome_embed("en")
            try:
                await channel_to_send.send(embed=embed_initial, view=view)
            except discord.Forbidden:
                logger.warning(f"🔇 [Bot] Message de bienvenue bloqué par les paramètres du serveur '{guild.name}'.")
            except Exception as e:
                logger.error(f"❌ [Bot] Erreur inattendue du message de bienvenue sur {guild.name} : {e}")
                obs.spawn(
                    self._send_background_error(
                        "🐛 Crash Inattendu (Bienvenue)",
                        f"Crash lors du message de bienvenue sur **{guild.name}**.\nErreur : `{e}`",
                    )
                )

    # ==========================================
    # SERVEUR SUPPRIME
    # ==========================================
    async def on_guild_remove(self, guild: discord.Guild):
        guild_id_str = str(guild.id)
        logger.info(f"👋 [DÉPART SERVEUR] Le bot a été retiré de '{guild.name}' (ID: {guild_id_str})")

        obs.record_guild_event("guild_leave", guild=guild, guild_total=len(self.guilds))
        obs.upsert_guild(guild=guild, is_active=0, left_at=obs.ch_datetime())

        # ==========================================
        # PURGE AUTOMATIQUE DES CONFIGURATIONS
        # ==========================================
        purged_modules = []

        def _purge_json_sync(filepath, key: str = None) -> bool:
            if not filepath.exists():
                return False
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)

                modified = False
                if key and isinstance(data, dict) and guild_id_str in data.get(key, {}):
                    del data[key][guild_id_str]
                    modified = True
                elif not key and isinstance(data, dict) and guild_id_str in data:
                    del data[guild_id_str]
                    modified = True

                if modified:
                    write_text_atomic(filepath, json.dumps(data, indent=4, ensure_ascii=False))
                return modified
            except Exception as e:
                logger.error(f"❌ [Purge] Erreur nettoyage {filepath.name} pour {guild_id_str} : {e}")
                return False

        async def _purge_json(filepath, key: str = None) -> bool:
            # Same lock as the loops that write these files: no lost or interleaved write.
            async with get_file_lock(filepath):
                return await asyncio.to_thread(_purge_json_sync, filepath, key)

        # 0. Purge de la langue / du serveur GGE épinglés pour la guilde
        if await _purge_json(CONFIG_DIR / "serveurs.json"):
            clear_config_cache()

        # 1. Purge Hub Community
        hub_file = SERVEURS_DIR / "hub_community.json"
        if await _purge_json(hub_file, "guilds"):
            purged_modules.append("Hub")

        # 2. Purge Îles Orageuses (Tempêtes)
        for storm_filename in ("storm_alerts.json", "iles_orageuses.json"):
            storm_file = SERVEURS_DIR / storm_filename
            if await _purge_json(storm_file) or await _purge_json(storm_file, "guilds"):
                purged_modules.append("Tempêtes")

        # 2b. Purge Calendrier
        for cal_filename in ("calendar_alerts.json", "calendar_tracks.json", "calendrier.json"):
            cal_file = SERVEURS_DIR / cal_filename
            if await _purge_json(cal_file) or await _purge_json(cal_file, "guilds"):
                if "Calendrier" not in purged_modules:
                    purged_modules.append("Calendrier")

        # 2c. Purge Boutique (offres)
        if await _purge_json(SERVEURS_DIR / "offers_alerts.json", "guilds"):
            purged_modules.append("Boutique")

        # 3. Purge Radar (surveillance.json)
        try:
            radar_modified = False
            # Under the lock: a radar change made by a command during this purge is not overwritten.
            async with surveillance_transaction() as surv_data:
                if guild_id_str in surv_data.get("guild_configs", {}):
                    del surv_data["guild_configs"][guild_id_str]
                    radar_modified = True

                for p_id in list(surv_data.get("players", {}).keys()):
                    if guild_id_str in surv_data["players"][p_id].get("guild_abonnes", {}):
                        del surv_data["players"][p_id]["guild_abonnes"][guild_id_str]
                        radar_modified = True
                        if not surv_data["players"][p_id].get("abonnes", {}) and not surv_data["players"][p_id].get(
                            "guild_abonnes", {}
                        ):
                            del surv_data["players"][p_id]

                for a_id in list(surv_data.get("alliances", {}).keys()):
                    if guild_id_str in surv_data["alliances"][a_id].get("guild_abonnes", {}):
                        del surv_data["alliances"][a_id]["guild_abonnes"][guild_id_str]
                        radar_modified = True
                        if not surv_data["alliances"][a_id].get("abonnes", {}) and not surv_data["alliances"][
                            a_id
                        ].get("guild_abonnes", {}):
                            del surv_data["alliances"][a_id]

            if radar_modified:
                purged_modules.append("Radar")
        except Exception as e:
            logger.error(f"❌ [Purge] Erreur nettoyage Radar pour {guild_id_str} : {e}")

        if purged_modules:
            logger.info(
                f"🧹 [Purge] Configurations supprimées pour '{guild.name}' ({guild_id_str}) : {', '.join(purged_modules)}"
            )

        # ==========================================
        # WEBHOOK DE DÉPART
        # ==========================================
        webhook_servers = os.getenv("WEBHOOK_LEAVE")
        if webhook_servers and webhook_servers.startswith("http"):
            purge_txt = f"\n**Configs purgées :** `{', '.join(purged_modules)}`" if purged_modules else ""
            embed = discord.Embed(
                title="👋 Serveur Quitté",
                description=(
                    f"**Nom :** `{guild.name}`\n"
                    f"**ID :** `{guild.id}`\n"
                    f"**Membres perdus :** `{guild.member_count}`"
                    f"{purge_txt}"
                ),
                color=0xE74C3C,
            )
            try:
                webhook = discord.Webhook.from_url(webhook_servers, session=self.session.session)
                await webhook.send(embed=embed, username="GGE Serveurs 📉")
            except Exception as e:
                logger.error(f"❌ [Bot] Erreur Webhook Leave : {e}")

    # ==========================================
    # VERIFICATION SI SCAN EN COURS
    # ==========================================
    @tasks.loop(seconds=15)
    async def flag_watcher_task(self):
        obs.set_task_name("flag_watcher_task")
        try:
            flag_path = BASE_DATA_PATH / "scan.flag"

            if flag_path.exists():
                if not self.scan_flag_detected:
                    logger.debug(
                        "⚡ [Watcher] Fichier scan.flag détecté. Un scan global du serveur est en cours d'exécution..."
                    )
                    self.scan_flag_detected = True
            else:
                if self.scan_flag_detected:
                    logger.info(
                        "🔄 [Watcher] Fichier scan.flag effacé ! Fin des écritures détectée. Actualisation de la RAM..."
                    )
                    self.scan_flag_detected = False
                    try:
                        for srv in cache_mngr.server_data:
                            cache_mngr.server_data[srv]["last_refresh"] = 0
                        logger.debug("✅ [Watcher] Le cache mémoire sera réactualisé à la prochaine commande.")
                    except Exception as e:
                        logger.error(f"❌ [Watcher] Échec actualisation RAM : {e}")
        except Exception as e:
            logger.error(f"❌ [Watcher] Erreur globale flag watcher : {e}")
            obs.record_error(source="task", scope="flag_watcher_task", exception=e, cog="core")

    # ==========================================
    # LOOP DE STATUS DU BOT
    # ==========================================
    @tasks.loop(seconds=20)
    async def status_task(self):
        obs.set_task_name("status_task")
        if self.is_closed() or not self.is_ready():
            return

        try:
            if self.maintenance_mode:
                statut_maint = t("en", "bot_activity_maintenance", defaut="🚧 EN MAINTENANCE 🚧")
                activity = discord.Activity(type=discord.ActivityType.watching, name=statut_maint)
                await self.change_presence(activity=activity, status=discord.Status.dnd)
                return

            nb_serveurs = len(self.guilds)
            nb_membres = sum(guild.member_count for guild in self.guilds if guild.member_count)

            def compter_serveurs_gge():
                dossier_serveurs = Path("/app/data/server_scans")
                if dossier_serveurs.exists():
                    return sum(1 for d in dossier_serveurs.iterdir() if d.is_dir())
                return 0

            nb_gge_serveurs = await asyncio.to_thread(compter_serveurs_gge)

            statuts = [
                discord.Activity(type=discord.ActivityType.listening, name="⚙️ /setup | Start here"),
                discord.Activity(type=discord.ActivityType.watching, name="📖 /help | All commands"),
                discord.Activity(
                    type=discord.ActivityType.watching, name=f"🌍 {nb_serveurs} servers | 👥 {nb_membres} users"
                ),
                discord.Activity(type=discord.ActivityType.competing, name=f"⚔️ {nb_gge_serveurs} GGE servers"),
                discord.Activity(type=discord.ActivityType.playing, name=f"🚀 {BOT_VERSION}"),
            ]

            if self.custom_status:
                statuts.append(discord.Activity(type=discord.ActivityType.playing, name=self.custom_status))

            activity = statuts[self.status_index % len(statuts)]
            self.status_index += 1

            await self.change_presence(activity=activity, status=discord.Status.online)
        except (ConnectionResetError, discord.ConnectionClosed, RuntimeError) as e:
            if "closing transport" in str(e).lower():
                logger.debug("🔄 [Bot] Reconnexion WebSocket en cours, change_presence reporté.")
            else:
                logger.warning(f"⚠️ [Bot] WebSocket occupé lors de status_task : {e}")
        except Exception as e:
            logger.error(f"❌ [Bot] Erreur status_task : {e}")
            obs.record_error(source="task", scope="status_task", exception=e, cog="core")

    @status_task.before_loop
    async def before_status_task(self):
        await self.wait_until_ready()

    # ==========================================
    # WEBHOOK TOPGG
    # ==========================================
    async def health_handler(self, request):
        """Docker healthcheck (GET /): 200 once connected to the Discord gateway, 503 otherwise."""
        if self.is_ready() and not self.is_closed():
            return web.Response(text="ok")
        return web.Response(status=503, text="not ready")

    # Verified v1 signatures already processed, kept for the 300 s replay window.
    _seen_vote_sigs: dict[str, float] = {}

    async def vote_handler(self, request):
        secret = os.getenv("TOPGG_WEBHOOK_SECRET")

        if not secret:
            logger.error("❌ [Webhook] TOPGG_WEBHOOK_SECRET non configuré — requête refusée.")
            obs.record_vote(accepted=False, reject_reason="secret_not_configured", signature_version="none")
            return web.Response(status=503, text="Webhook not configured")

        signature_header = request.headers.get("x-topgg-signature")
        # Reject before reading the body, and never log the headers: unsigned traffic is the cheap flood on this open port.
        # Rejections log at debug level only (record_vote keeps the count), so a flood cannot fill the logs.
        if not signature_header:
            logger.debug("❌ [Webhook] Requête refusée (absence de signature v1).")
            obs.record_vote(accepted=False, reject_reason="missing_auth", signature_version="none")
            return web.Response(status=401, text="Missing auth")

        try:
            raw_body = await request.text()
        except Exception as e:
            logger.error(f"❌ [Webhook] Impossible de lire le payload : {e}")
            obs.record_error(source="webhook", scope="topgg_body", exception=e, cog="core")
            return web.Response(status=400, text="Unreadable body")

        try:
            parts = dict(part.split("=") for part in signature_header.split(","))
            message = f"{parts.get('t')}.{raw_body}".encode()
            expected_sig = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected_sig, parts.get("v1")):
                logger.debug("❌ [Webhook] Signature v1 invalide.")
                obs.record_vote(accepted=False, reject_reason="bad_signature_v1", signature_version="v1")
                return web.Response(status=401, text="Signature invalide")
            # Reject replays of an old signed request (t may be in seconds or milliseconds).
            sig_ts = int(parts["t"])
            if sig_ts > 10**12:
                sig_ts //= 1000
            if abs(time.time() - sig_ts) > 300:
                logger.debug("❌ [Webhook] Signature v1 expirée (rejeu ?).")
                obs.record_vote(accepted=False, reject_reason="stale_signature_v1", signature_version="v1")
                return web.Response(status=401, text="Signature expirée")
        except Exception as e:
            # A malformed header is sender input, not a bot error: no traceback nor crash alert per request.
            logger.debug(f"❌ [Webhook] Erreur calcul signature v1 : {e}")
            obs.record_vote(accepted=False, reject_reason="invalid_signature_format", signature_version="v1")
            return web.Response(status=400, text="Erreur de calcul v1")

        try:
            payload = json.loads(raw_body)
        except Exception:
            logger.error("❌ [Webhook] JSON invalide.")
            obs.record_vote(accepted=False, reject_reason="invalid_json", signature_version="v1")
            return web.Response(status=400, text="Invalid JSON")

        if "data" in payload:
            user_id = payload.get("data", {}).get("user", {}).get("platform_id")
            event_type = payload.get("type")
        else:
            user_id = payload.get("user")
            event_type = payload.get("type")

        if not user_id:
            # Field names only: the values are the voter's data.
            fields = sorted(payload) if isinstance(payload, dict) else type(payload).__name__
            logger.error(f"❌ [Webhook] Impossible de lire l'ID dans le payload (champs : {fields}).")
            obs.record_vote(
                accepted=False,
                reject_reason="missing_user_id",
                event_type=str(event_type or ""),
                signature_version="v1" if signature_header else "v0",
            )
            return web.Response(status=400, text="Missing user ID")

        webhook_votes = os.getenv("WEBHOOK_VOTES")

        VOTES_FILE = JOUEURS_DIR / "votes.json"
        try:
            # Readability check before any notification: unreadable gets 503, so top.gg retries the vote.
            await load_json_async(VOTES_FILE, {}, "load_votes", strict=True)
        except Exception:
            return web.Response(status=503, text="Votes unavailable")

        # A signed request is processed once: a replay inside the timestamp window grants no second shield.
        # Marked after the readability check only, so a 503 (which top.gg retries) does not block the retry.
        seen_at = time.monotonic()
        self._seen_vote_sigs = {sig: t for sig, t in self._seen_vote_sigs.items() if seen_at - t <= 300}
        if parts["v1"] in self._seen_vote_sigs:
            # 200, not 401: top.gg resends a request it timed out on, and the shield is already granted.
            logger.info("ℹ️ [Webhook] Signature v1 déjà traitée (renvoi ignoré).")
            obs.record_vote(accepted=False, reject_reason="replayed_signature_v1", signature_version="v1")
            return web.Response(status=200, text="Already processed")
        self._seen_vote_sigs[parts["v1"]] = seen_at

        now = datetime.now()
        try:
            async with json_transaction(VOTES_FILE, {}, "load_votes") as votes_data:
                votes_data[str(user_id)] = (now + timedelta(days=7)).isoformat()
        except Exception as e:
            # Not granted: forget the signature and answer 503, so top.gg retries the vote instead of losing it.
            self._seen_vote_sigs.pop(parts["v1"], None)
            logger.error(f"❌ [Webhook] Erreur lors de la sauvegarde : {e}")
            obs.record_error(source="webhook", scope="topgg_save", exception=e, cog="core")
            obs.record_vote(accepted=False, reject_reason="votes_write_failed", signature_version="v1")
            return web.Response(status=503, text="Votes unavailable")

        obs.record_vote(
            user_id=int(user_id) if str(user_id).isdigit() else 0,
            source="webhook",
            event_type=str(event_type or "upvote"),
            accepted=True,
            signature_version="v1" if signature_header else "v0",
            shield_until=datetime.now() + timedelta(days=7),
        )

        if event_type in ["test", "webhook.test"]:
            logger.info(f"✅ [Webhook] TEST RÉUSSI ! La liaison avec Top.gg est parfaite (Test par {user_id}).")
        else:
            logger.info(f"✅ [Webhook] Vrai vote reçu ! Application du bouclier pour {user_id}.")

            if webhook_votes and webhook_votes.startswith("http"):
                embed = discord.Embed(
                    title="🌟 Nouveau Vote reçu !",
                    description=f"Un joueur (ID: `<@{user_id}>`) vient de voter pour le bot sur Top.gg !\nSon bouclier anti-pubs est activé pour 7 jours.",
                    color=0xFFD700,
                )
                try:
                    # discord.Webhook reads and releases the response itself (a bare session.post leaked it).
                    webhook = discord.Webhook.from_url(webhook_votes, session=self.session.session)
                    obs.spawn(webhook.send(embed=embed, username="GGE Top.gg 🏆"))
                except Exception as e:
                    logger.warning(f"⚠️ [Webhook] Impossible d'envoyer la notification de vote admin : {e}")

        # Answered at once: a slow DM would make top.gg time out and resend a vote already granted.
        obs.spawn(self._thank_voter(user_id), name="vote_thanks")
        return web.Response(status=200, text="OK")

    async def _thank_voter(self, user_id):
        try:
            user = self.get_user(int(user_id)) or await self.fetch_user(int(user_id))
            if user:
                langue = "en"

                user_data = None
                if cache_mngr.users_config is not None:
                    user_data = cache_mngr.users_config.get(str(user_id))

                if user_data and isinstance(user_data, dict):
                    langue = user_data.get("lang", user_data.get("langue", "en"))

                titre_defaut = "🎉 Thank you for your support!"
                desc_defaut = (
                    "Your vote on Top.gg has been successfully recorded.\n\n"
                    "🛡️ **Your shield is now active!**\n"
                    "You won't see any vote requests on radar commands for the next **7 days**.\n\n"
                    "Happy gaming! ⚔️"
                )

                titre = t(langue, "vote_thanks_title", defaut=titre_defaut)
                description = t(langue, "vote_thanks_desc", defaut=desc_defaut)

                embed = discord.Embed(title=titre, description=description, color=discord.Color.brand_green())
                await user.send(embed=embed)
        except Exception as e:
            logger.error(f"❌ [Webhook] Erreur envoi DM remerciement : {e}")

    # ==========================================
    # SYNCHRONISATION VOTES
    # ==========================================
    @tasks.loop(hours=12)
    async def sync_topgg_votes_task(self):
        obs.set_task_name("sync_topgg_votes_task")
        try:
            VOTES_FILE = JOUEURS_DIR / "votes.json"

            if not getattr(self, "topgg_token", None):
                return

            headers = {"Authorization": f"Bearer {self.topgg_token}"}
            url = f"https://top.gg/api/bots/{self.user.id}/votes"

            recent_voters_ids = []
            try:
                async with self.session.get(url, headers=headers, timeout=10) as r:
                    if r.status != 200:
                        err_txt = await r.text()
                        logger.error(f"❌ [Top.gg] Erreur API ({r.status}) : {err_txt}")
                        return

                    raw_voters = await r.json()

                    for v in raw_voters:
                        if isinstance(v, dict):
                            recent_voters_ids.append(str(v.get("id", "")))
                        else:
                            recent_voters_ids.append(str(v))

                    recent_voters_ids = [uid for uid in recent_voters_ids if uid]

            except Exception as e:
                logger.error(f"❌ [Top.gg] Erreur de requête aiohttp : {e}")
                obs.record_error(source="task", scope="sync_topgg_fetch", exception=e, cog="core")
                return

            # Top.gg lists its last 1000 voters with no vote date: only add voters the webhook missed.
            # Expired entries are kept, otherwise an old vote would be renewed into a new 7-day shield.
            now = datetime.now()
            try:
                async with json_transaction(VOTES_FILE, {}, "load_votes") as votes_data:
                    missed_voters = [uid for uid in recent_voters_ids if uid not in votes_data]
                    for uid in missed_voters:
                        votes_data[uid] = (now + timedelta(days=7)).isoformat()
                if missed_voters:
                    logger.info(
                        f"✅ [Top.gg] {len(missed_voters)} vote(s) manqué(s) par le webhook ajouté(s) (bouclier 7j)."
                    )
            except Exception as e:
                logger.error(f"❌ [Top.gg] Impossible de mettre à jour votes.json : {e}")
        except Exception as e:
            logger.error(f"❌ [Top.gg] Erreur globale sync_topgg_votes_task : {e}")
            obs.record_error(source="task", scope="sync_topgg_votes_task", exception=e, cog="core")

    @sync_topgg_votes_task.before_loop
    async def before_sync_votes(self):
        await self.wait_until_ready()

    # ==========================================
    # SYNCHRONISATION SERVEURS ET GGE-TRACKER
    # ==========================================
    @tasks.loop(hours=3)
    async def update_servers_task(self):
        obs.set_task_name("update_servers_task")

        url = "https://api.gge-tracker.com/api/v1/servers/catalog"
        webhook_url = os.getenv("WEBHOOK_SYNC")

        headers = await get_api_headers()
        headers["Accept"] = "text/xml,application/xml,application/xhtml+xml"
        headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )

        try:
            async with self.session.get(url, headers=headers, timeout=10) as r:
                if r.status == 200:
                    xml_text = await r.text()
                    root = ET.fromstring(xml_text)

                    anciennes_infos = (await load_configuration_async()).get("servers_info", {})

                    nouveau_servers_info = {}

                    for server in root.findall(".//server"):
                        name_elem = server.find("name")
                        enabled_elem = server.find("enabled")
                        storm_elem = server.find("storm")
                        fortress_elem = server.find("fortress")
                        advanced_castle_elem = server.find("advanced-castle")

                        if name_elem is not None and name_elem.text:
                            name = name_elem.text.strip()
                            if not name or "/" in name or "\\" in name or ".." in name:
                                continue  # the name becomes a folder and a URL segment: never accept a path-like one
                            is_enabled = (
                                (enabled_elem.text.strip().lower() == "true")
                                if (enabled_elem is not None and enabled_elem.text)
                                else False
                            )
                            is_storm = (
                                (storm_elem.text.strip().lower() == "true")
                                if (storm_elem is not None and storm_elem.text)
                                else False
                            )
                            is_fortress = (
                                (fortress_elem.text.strip().lower() == "true")
                                if (fortress_elem is not None and fortress_elem.text)
                                else False
                            )
                            is_advanced_castle = (
                                (advanced_castle_elem.text.strip().lower() == "true")
                                if (advanced_castle_elem is not None and advanced_castle_elem.text)
                                else False
                            )

                            api_name = anciennes_infos.get(name, {}).get("api_name", name.lower().replace(" ", "_"))

                            nouveau_servers_info[name] = {
                                "enabled": is_enabled,
                                "storm": is_storm,
                                "fortress": is_fortress,
                                "advanced_castle": is_advanced_castle,
                                "api_name": api_name,
                            }

                    if not nouveau_servers_info:
                        # A 200 with no <server> (maintenance, new format) would wipe servers_info: /setup and modules refused.
                        logger.warning("⚠️ [XML Sync] Catalogue reçu sans aucun serveur : cache existant conservé.")
                        return

                    nouveau_servers_info, nouveaux_serveurs, changements_features, to_clean = diff_server_catalog(
                        anciennes_infos, nouveau_servers_info
                    )

                    notices = []  # (channel or user, embed): sent one per second once the catalog is saved
                    for name in nouveau_servers_info:
                        # ==========================================
                        # 🧹 NETTOYAGE DES ABONNEMENTS TEMPÊTES
                        # ==========================================
                        if name in to_clean["storm"]:
                            try:
                                # Read, remove and write under the lock, so a /storm setup in between is not overwritten.
                                async with storm_transaction() as storm_data:
                                    guilds_to_remove = [
                                        (gid, config)
                                        for gid, config in storm_data.get("guilds", {}).items()
                                        if config.get("gge_server") == name
                                    ]
                                    for gid, _ in guilds_to_remove:
                                        del storm_data["guilds"][gid]
                                if guilds_to_remove:
                                    logger.info(
                                        f"🧹 [XML Sync] Nettoyage : {len(guilds_to_remove)} serveurs Discord désabonnés du radar tempête pour {name}."
                                    )

                                    for gid, config in guilds_to_remove:
                                        langue_serveur = config.get("langue", "fr")
                                        titre = t(
                                            langue_serveur,
                                            "bot_alert_module_disabled_title",
                                            defaut="⚠️ Fin des alertes Tempêtes",
                                        )
                                        desc = t(
                                            langue_serveur,
                                            "bot_alert_module_disabled_desc",
                                            server=name,
                                            defaut=f"Le serveur de jeu **{name}** ne gère plus les îles orageuses (ou a été désactivé par GGE-Tracker). Les alertes automatiques ont été désactivées pour ce salon.",
                                        )
                                        embed = discord.Embed(title=titre, description=desc, color=discord.Color.red())

                                        # A storm config has one channel per alert type, not a single "channel_id".
                                        for channel_id in {
                                            config.get("isle_channel_id"),
                                            config.get("fort_channel_id"),
                                        }:
                                            if not channel_id:
                                                continue
                                            try:
                                                channel = self.get_channel(channel_id) or await self.fetch_channel(
                                                    channel_id
                                                )
                                                notices.append((channel, embed))
                                            except Exception:
                                                pass
                            except Exception as e:
                                logger.error(f"❌ [XML Sync] Erreur nettoyage tempêtes pour {name} : {e}")

                        # ==========================================
                        # 🧹 NETTOYAGE DES SESSIONS FORTERESSES
                        # ==========================================
                        if name in to_clean["fortress"]:
                            try:
                                # Read, remove and write under the lock, so a /fortress scan in between is not overwritten.
                                async with dungeons_transaction() as fort_data:
                                    users_to_remove = [
                                        uid
                                        for uid, config in fort_data.get("sessions", {}).items()
                                        if (config.get("serveur") or config.get("gge_server")) == name
                                    ]
                                    for uid in users_to_remove:
                                        del fort_data["sessions"][uid]
                                if users_to_remove:
                                    logger.info(
                                        f"🧹 [XML Sync] Nettoyage : {len(users_to_remove)} sessions forteresses arrêtées pour {name}."
                                    )

                                    users_data = {}
                                    path_users = CONFIG_DIR / "users.json"
                                    if path_users.exists():
                                        try:
                                            users_data = await async_json_load(path_users)
                                        except Exception:
                                            pass

                                    for uid in users_to_remove:
                                        langue_user = users_data.get(uid, {}).get("langue", "fr")
                                        try:
                                            user = self.get_user(int(uid)) or await self.fetch_user(int(uid))
                                            if user:
                                                titre = t(
                                                    langue_user,
                                                    "bot_alert_fortress_disabled_title",
                                                    defaut="⚠️ Fin du Radar Forteresses",
                                                )
                                                desc = t(
                                                    langue_user,
                                                    "bot_alert_fortress_disabled_desc",
                                                    server=name,
                                                    defaut=f"Le serveur de jeu **{name}** ne gère plus les forteresses (ou a été désactivé par l'API).\nTon radar automatique vient d'être arrêté en arrière-plan.",
                                                )
                                                embed = discord.Embed(
                                                    title=titre, description=desc, color=discord.Color.red()
                                                )
                                                notices.append((user, embed))
                                        except Exception:
                                            pass
                            except Exception as e:
                                logger.error(f"❌ [XML Sync] Erreur nettoyage forteresses pour {name} : {e}")

                    await save_configuration_async({"servers_info": nouveau_servers_info})
                    if notices:
                        obs.spawn(self._send_spaced(notices), name="catalog_notices")

                    logger.info(
                        f"🔄 [XML Sync] Cache dynamique des serveurs mis à jour avec {len(nouveau_servers_info)} serveurs."
                    )

                    if nouveaux_serveurs or changements_features:
                        desc_parts = ["Le catalogue GGE-Tracker a évolué :"]

                        if nouveaux_serveurs:
                            desc_parts.append(
                                "\n🌍 **Nouveaux serveurs détectés :**\n"
                                + "\n".join([f"• `{s}`" for s in nouveaux_serveurs])
                            )

                        if changements_features:
                            desc_parts.append("\n⭐ **Changements de modules :**\n" + "\n".join(changements_features))

                        payload = {
                            "embeds": [
                                {
                                    "title": "🔄 Alerte Synchro GGE-Tracker",
                                    "description": "\n".join(desc_parts),
                                    "color": 3447003,
                                    "timestamp": datetime.now().isoformat(),
                                }
                            ]
                        }
                        if webhook_url and webhook_url.startswith("http"):
                            try:
                                async with self.session.post(webhook_url, json=payload) as resp:
                                    pass
                            except Exception as webhook_err:
                                logger.error(f"❌ [XML Sync] Erreur envoi webhook admin synchro : {webhook_err}")
                else:
                    err_txt = await r.text()
                    logger.warning(
                        f"⚠️ [XML Sync] Impossible d'accéder au XML (Erreur {r.status}). Réponse : {err_txt[:300]}"
                    )
        except Exception as e:
            logger.error(f"❌ [XML Sync] Erreur lors de l'unification des serveurs : {e}", exc_info=True)
            obs.record_error(source="task", scope="update_servers_task", exception=e, cog="core")

    @update_servers_task.before_loop
    async def before_update_servers(self):
        await self.wait_until_ready()
        await asyncio.sleep(3)

    # ==========================================
    # ENVOI NOMBRE SERVEUR A TOPGG
    # ==========================================
    @tasks.loop(minutes=30)
    async def post_server_count_task(self):
        obs.set_task_name("post_server_count_task")
        try:
            if not getattr(self, "topgg_token", None):
                return

            url = f"https://top.gg/api/bots/{self.user.id}/stats"
            headers = {"Authorization": f"Bearer {self.topgg_token}"}
            count = len(self.guilds)
            payload = {"server_count": count}

            async with self.session.post(url, headers=headers, json=payload, timeout=10) as r:
                if r.status == 200:
                    # Posted every 30 min, logged only when the count moved: the same line 48 times a day hid the rest.
                    if count != getattr(self, "_topgg_logged_count", None):
                        logger.info(f"📈 [Top.gg] Compteur de serveurs mis à jour : {count} serveurs.")
                        self._topgg_logged_count = count
                else:
                    logger.error(f"❌ [Top.gg] Échec de la mise à jour des stats ({r.status}).")
        except Exception as e:
            logger.error(f"❌ [Top.gg] Erreur réseau lors de la mise à jour des stats : {e}")
            obs.record_error(source="task", scope="post_server_count_task", exception=e, cog="core")

    @post_server_count_task.before_loop
    async def before_post_stats(self):
        await self.wait_until_ready()

    # ==========================================
    # WEBHOOK ALERT
    # ==========================================
    async def _send_spaced(self, notices):
        """One message per second, like the restart notices: hundreds at once hit 429s and Discord's DM anti-spam."""
        for target, embed in notices:
            try:
                await target.send(embed=embed)
            except Exception:
                pass
            await asyncio.sleep(1)

    async def _send_system_alert(
        self, interaction: discord.Interaction, titre: str, description: str, couleur: int = 0xFF0000
    ):
        """Alerte système attachée à une interaction utilisateur (ex: Spam, Logs de commandes)."""
        webhook_url = os.getenv("WEBHOOK_SYSTEM")
        if not webhook_url or webhook_url.startswith("https://discord.com/api/webhooks/TON/"):
            return

        embed = discord.Embed(title=titre, description=description, color=couleur)
        embed.set_footer(text=f"Utilisateur : {interaction.user.name} ({interaction.user.id})")

        try:
            webhook = discord.Webhook.from_url(webhook_url, session=self.session.session)
            await webhook.send(embed=embed, username="GGE Système 🚨")
        except Exception as e:
            logger.error(f"❌ [Bot] Erreur Webhook Système : {e}")
            obs.record_error(source="background", scope="send_system_alert", exception=e, cog="core")

    async def _send_background_error(self, titre: str, description: str, dedupe_key: str = ""):
        """Alerte système indépendante (Crash Global, Erreur de tâche de fond, Permissions)."""
        await obs.send_crash_alert(titre, description, dedupe_key=dedupe_key)

    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        """Close the command_logs row opened by global_interaction_check"""
        obs.complete_command(interaction, status="ok")

    async def on_error(self, event_method: str, *args, **kwargs):
        """Capture et signale automatiquement toutes les erreurs survenant dans un événement du bot."""
        exc_type, exc_value, exc_traceback = sys.exc_info()
        tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))

        logger.error(f"❌ [Bot] Erreur globale dans l'événement '{event_method}':\n{tb_str}")

        obs.record_error(
            source="on_error",
            scope=event_method,
            exception=exc_value,
            traceback_text=tb_str,
            severity="critical",
            notified=True,
        )

        tb_str_short = tb_str[-2000:] if len(tb_str) > 2000 else tb_str

        obs.spawn(
            self._send_background_error(
                f"💥 Crash Événement : `{event_method}`",
                f"Une erreur inattendue a fait planter un événement du bot.\n\n**Traceback :**\n```py\n{tb_str_short}\n```",
                dedupe_key=f"on_error|{event_method}|{obs.fingerprint_exception(exc_value) if exc_value else ''}",
            )
        )

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        """Le filet de sécurité #3 : Pour tes commandes d'administration classiques (!commande)."""

        # CheckFailure = a non-owner typed an admin `!command`: not a crash, and it must not ping the system webhook.
        # `type(...) is`: only the plain failure of cog_check; BotMissingPermissions and friends are real problems.
        if isinstance(error, commands.CommandNotFound) or type(error) is commands.CheckFailure:
            return

        tb_str = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        tb_str_short = tb_str[-2000:] if len(tb_str) > 2000 else tb_str

        logger.error(f"❌ [Bot] Crash sur la commande admin '!{ctx.command}':\n{tb_str}")

        obs.record_error(
            source="on_command_error",
            scope=str(ctx.command),
            exception=error,
            traceback_text=tb_str,
            command=str(ctx.command),
            notified=True,
            user_id=getattr(ctx.author, "id", 0) or 0,
            guild_id=getattr(ctx.guild, "id", 0) or 0 if ctx.guild else 0,
        )

        obs.spawn(
            self._send_background_error(
                f"💥 Crash Commande Admin : `!{ctx.command}`",
                f"**Exécuté par :** {ctx.author.mention}\n\n**Traceback :**\n```py\n{tb_str_short}\n```",
                dedupe_key=f"on_command_error|{ctx.command}|{obs.fingerprint_exception(error)}",
            )
        )

    async def on_tree_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
        """Capture et signale automatiquement les plantages lors de l'exécution d'une commande Slash."""

        try:
            langue, _ = await get_server_config(interaction)
        except Exception:
            langue = "fr"

        # ==========================================
        # ⏳ GESTION DU COOLDOWN
        # ==========================================
        if isinstance(error, discord.app_commands.CommandOnCooldown):
            retry_seconds = round(error.retry_after, 1)

            msg = t(
                langue,
                "err_cooldown",
                retry_seconds=retry_seconds,
                defaut=f"⏳ **Attention, tu vas trop vite !** Tu dois patienter encore **{retry_seconds}s** avant de pouvoir réutiliser cette commande.",
            )

            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except Exception:
                pass
            return

        # ==========================================
        # 💥 ERREURS TECHNIQUES CLASSIQUES
        # ==========================================
        tb_str = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        tb_str_short = tb_str[-2000:] if len(tb_str) > 2000 else tb_str

        cmd_name = interaction.command.name if interaction.command else "Inconnue"
        serveur = (
            (interaction.guild.name or f"Server ID {interaction.guild.id}")
            if interaction.guild
            else "Message Privé"
        )

        logger.error(f"❌ [Bot] Crash sur la commande '/{cmd_name}':\n{tb_str}")

        obs.record_error(
            source="on_tree_error",
            scope=cmd_name,
            exception=error,
            traceback_text=tb_str,
            command=cmd_name,
            notified=True,
            user_id=getattr(interaction.user, "id", 0) or 0,
            guild_id=getattr(interaction.guild, "id", 0) or 0 if interaction.guild else 0,
        )
        obs.complete_command(interaction, status="error", error=error)

        obs.spawn(
            self._send_background_error(
                f"💥 Crash Commande : `/{cmd_name}`",
                f"**Exécuté par :** {interaction.user.mention} (`{interaction.user.id}`)\n"
                f"**Serveur :** {serveur}\n\n"
                f"**Traceback :**\n```py\n{tb_str_short}\n```",
                dedupe_key=f"on_tree_error|{cmd_name}|{obs.fingerprint_exception(error)}",
            )
        )

        try:
            msg = t(
                langue,
                "err_internal_crash",
                defaut="⚠️ Aïe ! Une erreur interne a fait planter cette commande. Mon créateur vient de recevoir le rapport de crash et va corriger ça au plus vite.",
            )
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

    # ==========================================
    # VIDEUR
    # ==========================================
    async def global_interaction_check(self, interaction: discord.Interaction) -> bool:
        warn_if_late(interaction, f"{interaction.type.name} {(interaction.data or {}).get('name', '?')}")
        if interaction.type == discord.InteractionType.autocomplete:
            return True

        cmd_name = (
            interaction.command.qualified_name if interaction.command else interaction.data.get("name", "inconnue")
        )

        is_mine = interaction.user.id == MON_ID_DISCORD
        obs_ctx = obs.start_command(interaction, cmd_name, is_owner=is_mine)

        langue, serveur = await get_server_config(interaction)
        if obs_ctx is not None:
            obs_ctx.lang, obs_ctx.gge_server = langue, serveur

        # ====================================================
        # 1. IDENTIFICATION STRICTE DES PRÉREQUIS DE LA COMMANDE
        # ====================================================
        required_module = None
        is_server_only = False
        is_private_only = False
        is_admin_only = False

        try:
            from cogs.aide import HELP_CONFIG

            best_match_len = 0
            for categorie in HELP_CONFIG.values():
                for cmd in categorie.get("commands", []):
                    config_cmd_base = cmd["name"].split(" (")[0].replace("/", "").strip()

                    if cmd_name.startswith(config_cmd_base) and len(config_cmd_base) > best_match_len:
                        best_match_len = len(config_cmd_base)
                        is_server_only = cmd.get("server_only", False)
                        is_private_only = cmd.get("private_only", False)
                        required_module = cmd.get("required_module", None)
                        is_admin_only = cmd.get("admin_only", False)
        except Exception as e:
            logger.error(f"❌ [Bot] Erreur lors de la lecture de HELP_CONFIG : {e}")

        if cmd_name.startswith("storm"):
            required_module = "storm"
        elif cmd_name.startswith("fortress"):
            required_module = "fortress"
        elif cmd_name.startswith("target"):
            required_module = "advanced_castle"

        # ====================================================
        # 2. VÉRIFICATION MATÉRIELLE DU SERVEUR GGE
        # ====================================================
        if required_module and serveur:
            try:
                servers_info = (await load_configuration_async()).get("servers_info", {})
                is_module_active = servers_info.get(serveur, {}).get(required_module, False)

                if obs_ctx is not None:
                    setattr(obs_ctx, f"server_module_{required_module}", bool(is_module_active))

                if not is_module_active:
                    if interaction.type == discord.InteractionType.application_command:
                        nom_module_propre = required_module.replace("_", " ").title()
                        msg = t(
                            langue,
                            "err_unsupported_module",
                            cmd=cmd_name,
                            module=nom_module_propre,
                            server=serveur,
                            defaut="⚠️ La commande `/{cmd}` nécessite le module **{module}**, qui n'est pas activé sur le serveur **{server}**. Pour plus d'informations, rejoins notre serveur de support avec </support:0>.",
                        )
                        if interaction.response.is_done():
                            await interaction.followup.send(msg, ephemeral=True)
                        else:
                            await interaction.response.send_message(msg, ephemeral=True)
                    obs.deny_command(obs_ctx, f"missing_module_{required_module}")

                    return False
            except Exception as e:
                logger.error(f"❌ [Bot] Erreur lors de la vérification du module {required_module} : {e}")

        # ====================================================
        # 3. PASSE-PARTOUT CRÉATEUR
        # ====================================================
        if is_mine and getattr(self, "bypass_createur", True):
            return True

        # ====================================================
        # 4. ANTI-SPAM ET AUTRES CONTRÔLES...
        # ====================================================
        if not hasattr(self, "_spam_cache"):
            self._spam_cache = {}

        if interaction.user.id != MON_ID_DISCORD:
            user_id = interaction.user.id
            now = time.time()

            if len(self._spam_cache) > 1000:
                # One entry per user ever seen otherwise: keep only users active in the 10 s window.
                self._spam_cache = {u: ts for u, ts in self._spam_cache.items() if ts and now - ts[-1] < 10}

            self._spam_cache[user_id] = [t_stamp for t_stamp in self._spam_cache.get(user_id, []) if now - t_stamp < 10]
            self._spam_cache[user_id].append(now)

            if len(self._spam_cache[user_id]) > 6:
                if len(self._spam_cache[user_id]) == 7:
                    msg = t(langue, "err_spam", defaut="⚠️ Tu vas trop vite ! Patiente quelques secondes.")
                    await interaction.response.send_message(msg, ephemeral=True)
                obs.deny_command(obs_ctx, "spam_ratelimit")
                return False

        try:
            if interaction.type == discord.InteractionType.application_command:
                lieu = (
                    (interaction.guild.name or f"Server ID {interaction.guild.id}")
                    if interaction.guild
                    else "Message Privé"
                )
                params = []

                def extract_options(opts):
                    for opt in opts:
                        if opt.get("type") in (1, 2):
                            extract_options(opt.get("options", []))
                        elif "value" in opt:
                            # One line, 100 chars max: free text can neither forge log lines nor flood the file.
                            value = " ".join(str(opt["value"]).split())[:100]
                            params.append(f"{opt.get('name')}: {value}")

                extract_options(interaction.data.get("options", []))
                options_txt = f" | ⚙️ [{', '.join(params)}]" if params else ""
                logger.info(f"📝 [COMMANDE] {interaction.user.id} a lancé `/{cmd_name}` sur [{lieu}]{options_txt}")
        except Exception:
            pass

        commandes_libres = ["setup", "help", "support", "vote", "discover", "news"]

        if cmd_name not in commandes_libres:
            config_ok = False

            if cache_mngr.users_config and str(interaction.user.id) in cache_mngr.users_config:
                config_ok = True
            elif interaction.guild and str(interaction.guild.id) in (cache_mngr.guilds_config or {}):
                # Members of a configured Discord server use its language and GGE server (get_server_config).
                config_ok = True
            elif cmd_name == "server-setup":
                # With both options the command brings its own language and server (the admin check still applies).
                given = {option.get("name") for option in interaction.data.get("options", [])}
                config_ok = {"language", "server"} <= given

            if not config_ok:
                if interaction.type == discord.InteractionType.application_command:
                    msg = t(
                        langue,
                        "bot_err_config_dm",
                        defaut="{e_warning} **Hold on!**\nYou haven't set up your personal profile yet. Use the </setup:0> command to choose your server and language before using the bot.",
                    )
                    await interaction.response.send_message(msg, ephemeral=True)
                obs.deny_command(obs_ctx, "no_user_config")
                return False

        if interaction.guild and is_private_only:
            if interaction.type == discord.InteractionType.application_command:
                msg = t(
                    langue,
                    "err_dm_only",
                    defaut="{e_error} Cette commande est uniquement utilisable en **Messages Privés**.",
                )
                await interaction.response.send_message(msg, ephemeral=True)
            obs.deny_command(obs_ctx, "dm_only")
            return False

        if not interaction.guild and is_server_only:
            if interaction.type == discord.InteractionType.application_command:
                msg = t(
                    langue,
                    "err_guild_only",
                    defaut="{e_error} Cette commande est uniquement utilisable sur des **Serveurs Discord**.",
                )
                await interaction.response.send_message(msg, ephemeral=True)
            obs.deny_command(obs_ctx, "guild_only")
            return False

        if interaction.guild and is_admin_only:
            if not interaction.user.guild_permissions.manage_guild:
                if interaction.type == discord.InteractionType.application_command:
                    msg = t(
                        langue,
                        "err_admin_only",
                        defaut="{e_error} Vous devez avoir la permission **Gérer le serveur** pour utiliser cette commande.",
                    )
                    await interaction.response.send_message(msg, ephemeral=True)
                obs.deny_command(obs_ctx, "admin_only")
                return False

        if self.maintenance_mode:
            if interaction.type == discord.InteractionType.application_command:
                await interaction.response.send_message(
                    maintenance_message(langue), view=SupportLinkView(langue), ephemeral=True
                )
            obs.deny_command(obs_ctx, "maintenance")
            return False

        blocks_data = await load_blocks_async()
        global_cmds = blocks_data.get("global_commands", {})
        blocked_users = blocks_data.get("blocked_users", {})
        parts = cmd_name.split()

        for i in range(1, len(parts) + 1):
            check_name = " ".join(parts[:i])
            if check_name in global_cmds:
                if interaction.type == discord.InteractionType.application_command:
                    reason = global_cmds[check_name]
                    msg = t(
                        langue, "bot_err_cmd_blocked", reason=reason, defaut=f"⛔ **Commande désactivée** :\n> {reason}"
                    )
                    await interaction.response.send_message(msg, ephemeral=True)
                obs.deny_command(obs_ctx, "command_blocked")
                return False

        user_id_str = str(interaction.user.id)
        if user_id_str in blocked_users:
            user_blocks = blocked_users[user_id_str]
            if "ALL" in user_blocks:
                if interaction.type == discord.InteractionType.application_command:
                    reason = user_blocks["ALL"]
                    msg = t(
                        langue, "bot_err_user_blocked_all", reason=reason, defaut=f"🛑 **Accès refusé** :\n> {reason}"
                    )
                    await interaction.response.send_message(msg, ephemeral=True)
                obs.deny_command(obs_ctx, "user_banned_all")
                return False

            for i in range(1, len(parts) + 1):
                check_name = " ".join(parts[:i])
                if check_name in user_blocks:
                    if interaction.type == discord.InteractionType.application_command:
                        reason = user_blocks[check_name]
                        msg = t(
                            langue,
                            "bot_err_user_blocked_cmd",
                            reason=reason,
                            defaut=f"🛑 **Accès restreint** :\n> {reason}",
                        )
                        await interaction.response.send_message(msg, ephemeral=True)
                    obs.deny_command(obs_ctx, "user_banned_command")
                    return False

        return True

    # ==========================================
    # FERMETURE DES TACHES
    # ==========================================
    async def close(self):
        # Removed first: an intended shutdown is clean even if the cleanup below fails.
        await asyncio.to_thread(RUNNING_FLAG.unlink, missing_ok=True)
        # Alerts still being sent go out before the HTTP session they use is closed.
        await obs.drain_background()

        if hasattr(self, "flag_watcher_task"):
            self.flag_watcher_task.cancel()
        if hasattr(self, "status_task"):
            self.status_task.cancel()
        if hasattr(self, "sync_topgg_votes_task"):
            self.sync_topgg_votes_task.cancel()
        if hasattr(self, "post_server_count_task"):
            self.post_server_count_task.cancel()
        if hasattr(self, "update_servers_task"):
            self.update_servers_task.cancel()
        if hasattr(self, "web_site"):
            await self.web_site.stop()
            await self.web_runner.cleanup()

        session = getattr(self, "session", None)
        if session:
            await session.close()

        await obs.stop()

        await super().close()


if __name__ == "__main__":
    _setup_logging()
    # =======================================
    # DÉMARRAGE ESTHÉTIQUE EN LOG
    # =======================================
    print(
        "\n" + "█" * 60 + "\n" + "█" + " " * 18 + "NOUVEAU DÉMARRAGE DU BOT" + " " * 16 + "█\n" + "█" * 60 + "\n",
        flush=True,
    )
    GGEAssistantBot().run(TOKEN)
