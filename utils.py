import asyncio
import gc
import json
import logging
import os
import random
import re
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import discord
from discord import app_commands

import observability as obs
from emojis import DICT_EMOJIS, emo

logger = logging.getLogger("GGE_Bot")
BOT_VERSION = "GGE Assistant • Version 1.4.9"

# ========================================
# ⚙️ GESTION DES CHEMINS & DOSSIER
# ========================================
BASE_DIR = Path(__file__).parent

LOCALES_DIR = BASE_DIR / "locales"
BASE_DATA_PATH = BASE_DIR / "data"

CONFIG_DIR = BASE_DATA_PATH / "configs"
JOUEURS_DIR = BASE_DATA_PATH / "joueurs"
SERVEURS_DIR = BASE_DATA_PATH / "serveurs"
ADMINS_DIR = BASE_DATA_PATH / "admins"

for directory in [CONFIG_DIR, JOUEURS_DIR, SERVEURS_DIR, ADMINS_DIR, LOCALES_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

# ========================================
# ⚙️ RECUPERATION .ENV
# ========================================

MON_ID_DISCORD = int(os.getenv("MON_ID_DISCORD") or 0)  # `or`: a line "MON_ID_DISCORD=" gives "" and int("") crashes
TOKEN = os.getenv("DISCORD_TOKEN")
TOPGG_TOKEN = os.getenv("TOPGG_TOKEN")


# ========================================
# 📦 CACHE MANAGER (BPA-06)
# ========================================


class CacheManager:
    """Gestionnaire centralisé pour remplacer les variables globales mutables."""

    def __init__(self):
        self.server_data = {}
        self.users_config = None
        self.guilds_config = None
        self.blocks = None
        self.file_locks = {}
        self.translations = {}
        # Slash command name -> Discord id, filled at startup and after !sync (clickable </cmd:id> mentions).
        self.command_ids = {}

    def clear_configs(self):
        self.users_config = None
        self.guilds_config = None


cache_mngr = CacheManager()


def clear_config_cache():
    cache_mngr.clear_configs()


# ========================================
# CONFIGURATION UTILISATEUR
# ========================================


_config_retry_after = 0.0  # set when users.json / serveurs.json was unreadable: their {} stand-in expires then


async def get_server_config(interaction: discord.Interaction):
    global _config_retry_after
    default_lang = "fr"
    default_server = "E4K_FR1"

    if _config_retry_after and time.monotonic() >= _config_retry_after:
        # A read failed: read the files again (every 30 s, not per interaction) instead of keeping {} until a /setup.
        _config_retry_after = 0.0
        cache_mngr.users_config = cache_mngr.guilds_config = None

    if cache_mngr.users_config is None:
        path_users = CONFIG_DIR / "users.json"
        if path_users.exists():
            try:

                def _read_users():
                    with open(path_users, encoding="utf-8") as f:
                        return json.load(f)

                cache_mngr.users_config = await asyncio.to_thread(_read_users)
            except Exception as e:
                logger.error(f"❌ [Utils] Erreur lors du chargement de users.json : {e}")
                obs.record_error(source="utils", scope="load_users_config", exception=e, cog="utils")
                cache_mngr.users_config = {}
                _config_retry_after = time.monotonic() + 30
        else:
            cache_mngr.users_config = {}

    user_id = str(interaction.user.id)
    if user_id in cache_mngr.users_config:
        u_lang = cache_mngr.users_config[user_id].get("langue", default_lang)
        u_srv = cache_mngr.users_config[user_id].get("gge_server", default_server)
        return u_lang, u_srv

    if interaction.guild:
        if cache_mngr.guilds_config is None:
            path_guilds = CONFIG_DIR / "serveurs.json"
            if path_guilds.exists():
                try:

                    def _read_guilds():
                        with open(path_guilds, encoding="utf-8") as f:
                            return json.load(f)

                    cache_mngr.guilds_config = await asyncio.to_thread(_read_guilds)
                except Exception as e:
                    logger.error(f"❌ [Utils] Erreur lors du chargement de serveurs.json : {e}")
                    obs.record_error(source="utils", scope="load_guilds_config", exception=e, cog="utils")
                    cache_mngr.guilds_config = {}
                    _config_retry_after = time.monotonic() + 30
            else:
                cache_mngr.guilds_config = {}

        guild_id = str(interaction.guild.id)
        if guild_id in cache_mngr.guilds_config:
            g_lang = cache_mngr.guilds_config[guild_id].get("langue", default_lang)
            g_srv = cache_mngr.guilds_config[guild_id].get("gge_server", default_server)
            return g_lang, g_srv

    return default_lang, default_server


GUILDS_CONFIG_FILE = CONFIG_DIR / "serveurs.json"


async def get_guild_config(
    interaction: discord.Interaction, langue: str = None, gge_server: str = None, pin: bool = True
):
    """Language and GGE server of a whole Discord server, for guild-wide setup commands.

    The first guild-wide setup pins the caller's values for the guild; later setups reuse them, so an
    admin whose personal profile is on another GGE server cannot switch the whole guild by accident.
    Passing `langue` / `gge_server` changes the pinned values on purpose (/server-setup options).
    `pin=False` only computes the values, for flows that save them later (cancellable wizard).
    """
    if not interaction.guild:
        return await get_server_config(interaction)

    guild_id = str(interaction.guild.id)
    async with get_file_lock(GUILDS_CONFIG_FILE):
        try:
            data = await async_json_load(GUILDS_CONFIG_FILE) if GUILDS_CONFIG_FILE.exists() else {}
        except Exception as e:
            # Never rewrite an unreadable file: it would drop every other guild's settings.
            logger.error(f"❌ [Utils] Erreur lecture serveurs.json : {e}")
            obs.record_error(source="utils", scope="load_guild_pin", exception=e, cog="utils")
            return await get_server_config(interaction)

        entry = data.get(guild_id)
        if entry and not langue and not gge_server:
            return entry.get("langue", "fr"), entry.get("gge_server", "E4K_FR1")

        if not entry:
            u_lang, u_srv = await get_server_config(interaction)
            entry = {"langue": u_lang, "gge_server": u_srv}
        if langue:
            entry["langue"] = langue
        if gge_server:
            entry["gge_server"] = gge_server
        if not pin:
            return entry["langue"], entry["gge_server"]
        data[guild_id] = entry
        await async_json_dump(GUILDS_CONFIG_FILE, data, ensure_ascii=False)

    clear_config_cache()
    return entry["langue"], entry["gge_server"]


# ========================================
# HEADERS
# ========================================


async def get_api_headers(interaction: discord.Interaction = None, custom_server: str = None):
    server = "E4K_FR1"
    if custom_server:
        server = custom_server
    elif interaction:
        _, server = await get_server_config(interaction)

    headers = {
        "Accept": "application/json",
        "gge-server": server,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GGE-Assistant/3.0 (Async)",
    }

    api_key = os.getenv("GGETRACKER_API_KEY")
    if api_key:
        headers["X-Api-Key"] = api_key

    return headers


# ========================================
# EMOJIS ET TRADUCTIONS
# ========================================

SUPPORTED_LANGS: tuple[str, ...] = ("en", "fr", "de", "cs")


def charger_langues():
    cache_mngr.translations.clear()
    if not LOCALES_DIR.exists():
        logger.warning(f"⚠️ [i18n] Le dossier des langues n'existe pas : {LOCALES_DIR}")
        return

    for fichier in LOCALES_DIR.glob("*.json"):
        langue = fichier.stem
        try:
            with open(fichier, encoding="utf-8") as f:
                cache_mngr.translations[langue] = json.load(f)
            logger.info(f"📚 [i18n] Langue chargée : {langue.upper()} ({len(cache_mngr.translations[langue])} clés)")
        except Exception as e:
            logger.error(f"❌ [i18n] Erreur lors du chargement de {fichier.name} : {e}")
            obs.record_error(source="utils", scope="load_locales", exception=e, cog="utils")


def neutralize(text) -> str:
    """Free text echoed in a public message: no mention can fire and no masked link `[x](url)` can render."""
    return discord.utils.escape_mentions(str(text)).replace("](", "]​(")


def t(langue: str, cle: str, defaut: str = None, **kwargs) -> str:
    langue_key = (langue or "fr").lower()
    dico_lang = cache_mngr.translations.get(langue_key, {})
    dico_en = cache_mngr.translations.get("en", {})
    dico_fr = cache_mngr.translations.get("fr", {})

    texte = dico_lang.get(cle)
    if texte is None:
        texte = dico_en.get(cle)
    if texte is None:
        texte = dico_fr.get(cle)
    if texte is None:
        texte = defaut if defaut is not None else f"[{cle}_MANQUANT]"

    variables_fusionnees = {**DICT_EMOJIS, **kwargs}
    if variables_fusionnees:
        texte = re.sub(r"\{(\w+)\}", lambda m: str(variables_fusionnees.get(m.group(1), m.group(0))), str(texte))

    if "</" in texte:
        texte = _COMMAND_MENTION.sub(_resolve_command_mention, texte)

    return texte


# Translations write command mentions as </setup:0>; Discord only makes them clickable with the real id.
_COMMAND_MENTION = re.compile(r"</([\w-]+(?: [\w-]+)*):0>")


def _resolve_command_mention(match: re.Match) -> str:
    name = match.group(1)
    cmd_id = cache_mngr.command_ids.get(name.split(" ")[0])
    return f"</{name}:{cmd_id}>" if cmd_id else f"`/{name}`"


# ========================================
# GARDE DES COMPOSANTS (BOUTONS / MENUS)
# ========================================


async def component_allowed(interaction: discord.Interaction) -> bool:
    """Maintenance mode and global user bans for buttons and selects.

    The command tree check only runs for slash commands, so without this a banned user or anyone during
    maintenance could still use Refresh / Rerun / pagination buttons on older messages.
    """
    if interaction.user.id == MON_ID_DISCORD:
        return True

    langue, _ = await get_server_config(interaction)
    view = discord.utils.MISSING  # None would crash send_message
    if getattr(interaction.client, "maintenance_mode", False):
        msg = maintenance_message(langue)
        view = SupportLinkView(langue)
    else:
        user_blocks = (await load_blocks_async()).get("blocked_users", {}).get(str(interaction.user.id), {})
        if "ALL" not in user_blocks:
            return True
        reason = user_blocks["ALL"]
        msg = t(langue, "bot_err_user_blocked_all", reason=reason, defaut=f"🛑 **Accès refusé** :\n> {reason}")

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True, view=view)
        else:
            await interaction.response.send_message(msg, ephemeral=True, view=view)
    except discord.HTTPException:
        pass
    return False


def maintenance_message(langue: str) -> str:
    """Refus des commandes et des boutons pendant la maintenance (à envoyer avec SupportLinkView)."""
    return (
        t(
            langue,
            "bot_err_maintenance",
            defaut="🚧 **En cours de maintenance !**\nMes gobelins travaillent pour réactiver l'ensemble des fonctionnalités au plus vite.",
        )
        + "\n"
        + t(langue, "bot_err_maintenance_support", defaut="Suivez l'avancement sur notre serveur support.")
    )


# Discord allows 3 s to acknowledge: older than this on arrival, the bot has almost no time left.
LATE_INTERACTION_S = 2.0


def warn_if_late(interaction: discord.Interaction, what: str) -> None:
    """Log an interaction that is already old when the bot starts handling it.

    A "10062 Unknown interaction" with this warning just before = delivered late (Discord, network or a blocked
    loop); without it = it reached the handler in time and the bot was slow to answer. The age is measured against
    the local clock: a clock that is off by seconds makes every interaction look late.
    """
    age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
    if age > LATE_INTERACTION_S:
        logger.warning(f"⚠️ [Interaction] Reçue avec {age:.1f} s de retard : {what}.")


class GuardedView(discord.ui.View):
    """Base view for every bot view with callbacks: applies `component_allowed` before any click."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        warn_if_late(interaction, type(self).__name__)
        return await component_allowed(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        # discord.py's default only prints the traceback on the console: never in discord_bot.log nor ClickHouse.
        who = f"{type(self).__name__}/{getattr(item, 'label', None) or type(item).__name__}"
        if isinstance(error, discord.NotFound) and error.code == 10062:
            # Not acknowledged within Discord's 3 s: the click is lost, nothing to fix in the callback itself.
            logger.warning(f"⚠️ [View] Interaction expirée avant l'accusé de réception : {who}.")
            return
        logger.error(f"❌ [View] Erreur dans {who} : {error!r}", exc_info=error)
        obs.record_error(
            source="view",
            scope=who,
            exception=error,
            cog="views",
            user_id=getattr(interaction.user, "id", 0) or 0,
            guild_id=getattr(interaction.guild, "id", 0) or 0,
        )


async def edit_view_message(message, view) -> None:
    """Grey out an expired view. A followup's own edit() uses the interaction token, dead after 15 min while the
    views live up to 1 h: then edit with the bot token (fails quietly on an ephemeral message)."""
    try:
        await message.edit(view=view)
    except discord.HTTPException:
        try:
            await message.channel.get_partial_message(message.id).edit(view=view)
        except (discord.HTTPException, AttributeError):
            pass


# ========================================
# CLASSE PAGINATION
# ========================================


class PaginationView(GuardedView):
    def __init__(self, embeds, timeout=3600):
        super().__init__(timeout=timeout)
        self.embeds = embeds
        self.current_page = 0
        self.message = None

        # No fixed custom_id: a view sent by followup without wait=True is keyed by custom_id alone,
        # so two users' paginations would share (and steal) the same buttons.
        self.btn_prev = discord.ui.Button(emoji=emo("e_lastpage"), style=discord.ButtonStyle.secondary)
        self.btn_prev.callback = self.cb_prev

        self.btn_next = discord.ui.Button(emoji=emo("e_nextpage"), style=discord.ButtonStyle.secondary)
        self.btn_next.callback = self.cb_next

        self.add_item(self.btn_prev)
        self.add_item(self.btn_next)
        self.update_buttons()

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True

        if self.message:
            try:
                await edit_view_message(self.message, self)
            except discord.HTTPException:
                pass
            except Exception as e:
                logger.error(f"❌ [UI] Erreur désactivation boutons PaginationView : {e}")

    def update_buttons(self):
        self.btn_prev.disabled = self.current_page == 0
        self.btn_next.disabled = self.current_page == len(self.embeds) - 1

    async def cb_prev(self, interaction: discord.Interaction):
        self.current_page = max(0, self.current_page - 1)
        self.update_buttons()
        if not self.message:
            self.message = interaction.message
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

    async def cb_next(self, interaction: discord.Interaction):
        self.current_page = min(len(self.embeds) - 1, self.current_page + 1)
        self.update_buttons()
        if not self.message:
            self.message = interaction.message
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)


class RefreshOnlyView(GuardedView):
    def __init__(self, callback_func, langue="fr", timeout=3600):
        super().__init__(timeout=timeout)
        self.message = None
        self.callback_func = callback_func

        self.refresh_btn = discord.ui.Button(
            style=discord.ButtonStyle.primary,
            emoji=emo("e_refresh"),
            label=t(langue, "btn_refresh", defaut="Refresh"),
        )
        self.refresh_btn.callback = self.cb_refresh
        self.add_item(self.refresh_btn)

    async def cb_refresh(self, interaction: discord.Interaction):
        if not self.message:
            self.message = interaction.message
        await self.callback_func(interaction)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await edit_view_message(self.message, self)
            except discord.HTTPException:
                pass


# ==========================================
# 🔗 LIENS GGE-TRACKER (UTM)
# ==========================================

GGETRACKER_WEB_BASE = "https://gge-tracker.com"


def build_ggetracker_url(
    path: str,
    campaign: str = "discord_bot",
    params: dict | None = None,
) -> str:
    """Construit une URL gge-tracker.com avec paramètres de requête et UTM."""
    clean_path = path if path.startswith("/") else f"/{path}"
    query = {}
    if params:
        query.update({k: v for k, v in params.items() if v is not None})
    query.update(
        {
            "utm_source": "gge_assistant",
            "utm_medium": "discord_bot",
            "utm_campaign": campaign,
        }
    )
    return f"{GGETRACKER_WEB_BASE}{clean_path}?{urllib.parse.urlencode(query)}"


def add_ggetracker_button(view: discord.ui.View, url: str, label: str = "GGE-Tracker") -> discord.ui.View:
    """Ajoute un bouton lien GGE-Tracker à une View existante."""
    view.add_item(
        discord.ui.Button(
            label=label,
            url=url,
            emoji=emo("e_website"),
        )
    )
    return view


class GgeTrackerLinkView(discord.ui.View):
    """Vue légère avec un bouton lien vers GGE-Tracker (pour les commandes sans autre bouton)."""

    def __init__(self, url: str, label: str = "GGE-Tracker"):
        super().__init__(timeout=None)
        add_ggetracker_button(self, url, label=label)


SUPPORT_INVITE_URL = "https://discord.gg/zrrhxp6wDj"
TOPGG_VOTE_URL = "https://top.gg/bot/1472309793065533493/vote"
TOPGG_REVIEW_URL = "https://top.gg/bot/1472309793065533493#reviews"


class SupportLinkView(discord.ui.View):
    """Vue légère avec un bouton lien vers le serveur support."""

    def __init__(self, langue: str):
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label=t(langue, "cmd_support_btn", defaut="Rejoindre le serveur"), url=SUPPORT_INVITE_URL, emoji="💬"
            )
        )


# ========================================
# VOTES ET RAPPELS
# ========================================

VOTES_FILE = JOUEURS_DIR / "votes.json"


async def prompt_vote_if_lucky(interaction: discord.Interaction, probability_percent: int, langue: str = "fr"):
    user_id_str = str(interaction.user.id)

    if VOTES_FILE.exists():
        try:

            def _read_votes():
                with open(VOTES_FILE, encoding="utf-8") as f:
                    return json.load(f)

            votes_data = await asyncio.to_thread(_read_votes)

            if user_id_str in votes_data:
                deadline = datetime.fromisoformat(votes_data[user_id_str])
                if datetime.now() < deadline:
                    return

        except Exception as e:
            logger.error(f"❌ [Vote] Erreur lors de la lecture de votes.json : {e}")
            obs.record_error(source="utils", scope="vote_shield", exception=e, cog="utils")

    if random.randint(1, 100) > probability_percent:
        return

    vote_url, review_url = TOPGG_VOTE_URL, TOPGG_REVIEW_URL

    btn_vote_lbl = t(langue, "vote_prompt_btn", defaut="Voter (1 clic)")
    btn_review_lbl = t(langue, "review_prompt_btn", defaut="Laisser un avis")
    titre_txt = t(langue, "vote_prompt_title", defaut="⭐ Coucou ! Un petit service ?")

    desc_txt = t(
        langue,
        "vote_prompt_desc",
        defaut="Tu utilises souvent cette commande ! Si GGE Assistant t'aide au quotidien, prends quelques secondes pour voter ou nous laisser un petit avis sur Top.gg. C'est gratuit et ça nous aide énormément ! ❤️\n\n*(Ce message disparaîtra pendant 7 jours après ton vote !)*",
    )

    view = discord.ui.View()

    btn_vote = discord.ui.Button(label=btn_vote_lbl, url=vote_url, emoji=emo("e_sparkles"))
    view.add_item(btn_vote)

    btn_review = discord.ui.Button(label=btn_review_lbl, url=review_url, emoji=emo("e_main"))
    view.add_item(btn_review)

    embed = discord.Embed(title=titre_txt, description=desc_txt, color=discord.Color.random())

    try:
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    except Exception:
        pass


# ========================================
# RESULTAT API
# ========================================


def fmt_net_err(exc: Exception) -> str:
    msg = str(exc).strip()
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"TimeoutError ({msg})" if msg else "TimeoutError (délai dépassé)"
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def track_api_outage(down: set, key: str, tag: str, problem: str | None = None) -> None:
    """Logs an API outage once when it starts and once when it ends, not at every poll of every server.

    `problem` describes the failed call; None means the call worked. `down` holds the keys failing now.
    """
    if problem is None:
        if key in down:
            down.discard(key)
            logger.info(f"✅ [{tag}] API de nouveau joignable ({key}).")
    elif key not in down:
        down.add(key)
        logger.warning(f"⚠️ [{tag}] {problem} (plus signalé jusqu'au retour de l'API).")


def get_month_name(month_num_str, langue="fr"):
    return t(langue, f"month_{month_num_str}", defaut=month_num_str)


def _get_api_timestamp(*sources):
    dates_trouvees = []

    def search_ts(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in [
                    "updated_at",
                    "updatedAt",
                    "last_update",
                    "date",
                    "collected_at",
                    "last_collected_at",
                    "attacked_at",
                ] and isinstance(v, str):
                    if len(v) >= 10 and v[4] == "-":
                        dates_trouvees.append(v)

            for v in obj.values():
                if isinstance(v, (dict, list)):
                    search_ts(v)

        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, (dict, list)):
                    search_ts(item)

    for src in sources:
        if src:
            search_ts(src)

    if dates_trouvees:
        try:
            latest_str = max(dates_trouvees)
            return datetime.fromisoformat(latest_str.replace("Z", "+00:00"))
        except:
            pass

    return discord.utils.utcnow()


# ========================================
# FORMAT DES NOMBRES
# ========================================


def format_num(n):
    try:
        n = int(n)
        signe = "-" if n < 0 else ""
        n = abs(n)

        if n >= 1_000_000_000:
            return f"{signe}{n / 1_000_000_000:.1f}B"
        if n >= 1_000_000:
            return f"{signe}{n / 1_000_000:.1f}M"
        if n >= 1_000:
            return f"{signe}{n / 1_000:.1f}k"
        return f"{signe}{n}"
    except:
        return "0"


def division_arrow(ali: dict) -> str:
    """Trend + badge of the division the alliance's rank leads to at the end of the event (GT, Rift Raid)."""
    proj, div = ali.get("projected_division"), ali.get("division")
    if proj is None or div is None or proj == div:
        return ""
    trend = emo("e_chart_up", "📈") if proj > div else emo("e_chart_down", "📉")
    return f" {trend} {emo(f'e_division{proj}', '🏅')}"


# ========================================
# TIMESTAMP DISCORD
# ========================================


def get_discord_timestamp(iso_str, style="R", langue="fr"):
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return f"<t:{int(dt.timestamp())}:{style}>"
    except:
        return t(langue, "utils_unknown_date", defaut="Date inconnue")


# ========================================
# RECUPERATION DONNEES EN CACHE
# ========================================


_cache_reload_lock = asyncio.Lock()


async def get_cached_data(serveur="E4K_FR1"):
    if len(cache_mngr.server_data) >= 1 and serveur not in cache_mngr.server_data:
        logger.info(f"🧹 [Cache] Anti-OOM : Vidage du cache mémoire complet pour charger {serveur}.")
        cache_mngr.server_data.clear()
        gc.collect()

    # Local reference: another server's call may clear server_data while we await the file read.
    entry = cache_mngr.server_data.setdefault(
        serveur,
        {
            "players": [],
            "players_data": {},
            "alliances": [],
            "alliance_members": {},
            "scan_date": None,
            "last_refresh": 0,
        },
    )

    def _dernier_scan():
        dossier_serveur = BASE_DATA_PATH / "server_scans" / serveur
        player_files = list(dossier_serveur.rglob("server_*.json")) if dossier_serveur.exists() else []
        if not player_files:
            return None
        latest = max(player_files, key=lambda p: p.stat().st_mtime)
        return latest, latest.stat().st_mtime

    def _lecture_lourde(latest):
        if latest is None:
            return {}, None, [], {}

        try:
            with open(latest, encoding="utf-8") as f:
                scan = json.load(f)
            players_data = scan.get("players", {})
        except json.JSONDecodeError as e:
            # Never delete here: the newest scan may be valid and the error transient.
            logger.error(f"❌ [Cache] Fichier corrompu détecté pour {serveur} ({latest.name}) : {e}")
            obs.record_error(source="utils", scope="cache_load_corrupt", exception=e, cog="utils")
            return {}, None, [], {}
        except Exception as e:
            logger.error(f"❌ [Cache] Erreur lors de la lecture lourde de {serveur} : {e}")
            obs.record_error(source="utils", scope="cache_load", exception=e, cog="utils")
            return {}, None, [], {}

        # Grouped in this thread too: a loop over every player would otherwise run on the event loop.
        alliance_members = {}
        for p_name, p_info in players_data.items():
            a_name = p_info.get("alliance") or p_info.get("alliance_name")
            if isinstance(a_name, dict):
                a_name = a_name.get("name")
            if a_name and a_name not in ["Sans alliance", ""]:
                alliance_members.setdefault(a_name, []).append(p_name)
        return players_data, scan.get("scan_date"), list(alliance_members), alliance_members

    if time.time() - entry["last_refresh"] > 300:
        # One reload at a time: a scan is ~234 MB on disk and several times that once parsed (container mem_limit 1g,
        # docker-compose.yaml), so concurrent callers must wait for the first reload instead of each parsing a copy.
        async with _cache_reload_lock:
            if time.time() - entry["last_refresh"] > 300:
                latest = await asyncio.to_thread(_dernier_scan)
                # Parsed again only when a newer scan exists: json.load keeps the GIL, so even in a thread
                # a ~234 MB parse freezes the whole bot (interactions past their 3 s, late alerts).
                if latest is None or latest != entry.get("scan_file"):
                    entry["players_data"] = {}  # drop the previous copy before parsing the new one
                    loaded = await asyncio.to_thread(_lecture_lourde, latest and latest[0])
                    players_data, entry["scan_date"], entry["alliances"], entry["alliance_members"] = loaded
                    entry["players_data"] = players_data
                    entry["players"] = list(players_data)
                    entry["scan_file"] = latest if players_data else None  # a failed or empty read is retried
                entry["last_refresh"] = time.time()

    return entry


async def find_player_in_cache(serveur: str, player_name: str):
    cache = await get_cached_data(serveur)
    players_data = cache.get("players_data", {})

    for p_name, p_info in players_data.items():
        if p_name.lower() == player_name.lower():
            return p_name, p_info

    return player_name, None


# ========================================
# LECTURE DES INDEX ULTRA-LÉGERS
# ========================================


async def get_autocomplete_list(serveur: str, type_liste: str):
    def _lecture_index():
        try:
            dossier_serveur = BASE_DATA_PATH / "server_scans" / serveur
            if not dossier_serveur.exists():
                return []

            date_dirs = sorted([d for d in dossier_serveur.iterdir() if d.is_dir()], reverse=True)
            if not date_dirs:
                return []

            index_file = date_dirs[0] / f"{type_liste}_autocomplete.json"
            if index_file.exists():
                with open(index_file, encoding="utf-8") as f:
                    return json.load(f)
            return []
        except Exception:
            return []

    return await asyncio.to_thread(_lecture_index)


# ========================================
# FONCTIONS AUTOCOMPLETE DISCORD
# ========================================


def _build_safe_choices(items: list, current: str, limit: int = 25) -> list[app_commands.Choice[str]]:
    """
    Filtre et construit jusqu'à 25 Choice Discord de manière ultra-rapide (arrêt dès 25 résultats)
    en éliminant les None, les chaînes vides et les caractères invisibles.
    """
    q = (current or "").strip().lower()
    results = []
    seen = set()

    for raw in items:
        if not raw or not isinstance(raw, str):
            continue
        clean = raw.strip()[:100].strip()
        if not clean or clean in seen:
            continue
        if not q or q in clean.lower():
            seen.add(clean)
            results.append(app_commands.Choice(name=clean, value=clean))
            if len(results) >= limit:
                break

    return results


async def joueur_autocomplete(interaction: discord.Interaction, current: str):
    _, serveur = await get_server_config(interaction)
    joueurs = await get_autocomplete_list(serveur, "players")
    # In a thread: a query matching nothing scans every name of a big server; the event loop keeps its turns meanwhile.
    return await asyncio.to_thread(_build_safe_choices, joueurs, current)


async def alliance_autocomplete(interaction: discord.Interaction, current: str):
    _, serveur = await get_server_config(interaction)
    alliances = await get_autocomplete_list(serveur, "alliances")
    return await asyncio.to_thread(_build_safe_choices, alliances, current)


async def event_autocomplete(interaction: discord.Interaction, current: str):
    events_en = [
        "Nomad Invasion",
        "Samurai Invasion",
        "Bloodcrow Invasion",
        "War of the Realms",
        "Battle of Berimond",
    ]
    return _build_safe_choices(events_en, current)


# ========================================
# FONCTION EMBED RESULTAT EVENT
# ========================================


def index_scan_by_id(local_data: dict, alliance_id, alliance_name: str) -> tuple[dict, set]:
    """Scan players by exact player id, and the ids of the alliance's members.

    Every id ends with the server's 3 digits (...164 on E4K_FR1), so one id can start another
    (60061 / 600616061): never match on a prefix.
    """
    player_dict, members = {}, set()
    wanted_alliance = str(alliance_id)
    for p_name, p_info in local_data.items():
        pid = str(p_info.get("player_id", p_info.get("id", "")))
        player_dict[pid] = p_name
        p_all_id = str(p_info.get("allianceId", p_info.get("alliance_id", "")))
        same_alliance_id = bool(p_all_id) and p_all_id == wanted_alliance
        if same_alliance_id or str(p_info.get("allianceName", "")).lower() == alliance_name.lower():
            members.add(pid)
    return player_dict, members


async def generer_rapport_alliance_embed(
    bot,
    event_name,
    event_keys,
    alliance_name,
    clr_alliance=0x3498DB,
    interaction: discord.Interaction = None,
    custom_server: str = None,
    langue: str = "fr",  # the guild's language for the calendar's end reports, which have no interaction
):
    headers = await get_api_headers(interaction=interaction, custom_server=custom_server)
    safe_alliance = urllib.parse.quote(alliance_name, safe="")

    serveur_cible = custom_server or "E4K_FR1"

    if interaction:
        langue, srv = await get_server_config(interaction)
        if not custom_server:
            serveur_cible = srv

    search_url = f"https://api.gge-tracker.com/api/v1/alliances/name/{safe_alliance}"

    try:
        async with bot.session.get(search_url, headers=headers, timeout=10) as resp:
            if resp.status != 200:
                return None, t(langue, "utils_err_alliance_id", defaut="ID Alliance introuvable."), None, None
            data1 = await resp.json()
            target = data1[0] if isinstance(data1, list) and data1 else data1
            alliance_id = target.get("alliance_id") or target.get("id")
    except Exception:
        return None, t(langue, "utils_err_api_connection", defaut="Erreur de connexion avec GGE-Tracker."), None, None

    if not alliance_id:
        return None, t(langue, "utils_err_alliance_not_found", defaut="Alliance introuvable."), None, None

    stats_url = f"https://api.gge-tracker.com/api/v1/statistics/alliance/{alliance_id}"
    try:
        async with bot.session.get(stats_url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                return (
                    None,
                    t(langue, "utils_err_stats_download", defaut="Échec du téléchargement des stats."),
                    None,
                    None,
                )
            stats_data = await resp.json()
    except Exception:
        return (
            None,
            t(langue, "utils_err_history_download", defaut="Erreur lors du téléchargement de l'historique."),
            None,
            None,
        )

    best_history = []
    global_latest_str = ""

    for key in event_keys:
        curr_history = stats_data.get("points", {}).get(key, [])
        if curr_history:
            dates = [entry.get("date", "") for entry in curr_history if entry.get("date")]
            if dates:
                curr_max = max(dates)
                if curr_max > global_latest_str:
                    global_latest_str = curr_max
                    best_history = curr_history

    if not best_history:
        msg = t(
            langue,
            "utils_err_no_points",
            alliance=alliance_name,
            nom_event=event_name,
            defaut=f"Aucun point enregistré pour **{alliance_name}** sur **{event_name}**.",
        )
        return None, msg, None, None

    cache = await get_cached_data(serveur_cible)
    player_dict, alliance_members = index_scan_by_id(cache.get("players_data", {}), alliance_id, alliance_name)

    cutoff_str = ""
    if best_history:
        dates_uniques = set(entry.get("date", "") for entry in best_history if entry.get("date"))
        if dates_uniques:
            dts_tries = sorted([datetime.fromisoformat(d.replace("Z", "+00:00")) for d in dates_uniques])
            debut_cluster_actuel = dts_tries[-1]
            for i in range(len(dts_tries) - 2, -1, -1):
                if ((dts_tries[i + 1] - dts_tries[i]).total_seconds() / 86400.0) > 2.0:
                    debut_cluster_actuel = dts_tries[i + 1]
                    break
                debut_cluster_actuel = dts_tries[i]
            cutoff_str = (debut_cluster_actuel - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    latest_points = {}
    for entry in best_history:
        pid = str(entry.get("player_id"))
        pt = int(entry.get("point", 0))
        d_str = entry.get("date", "")
        if cutoff_str and d_str < cutoff_str:
            continue
        if pid not in latest_points or d_str > latest_points[pid]["date"]:
            latest_points[pid] = {"date": d_str, "point": pt}

    active_players = []
    zero_players = []
    all_pids_to_check = set(alliance_members).union(set(latest_points.keys()))

    for pid in all_pids_to_check:
        pt = latest_points.get(pid, {}).get("point", 0)
        default_unknown = f"ID Inconnu ({pid[:4]}...)"
        p_name = player_dict.get(pid, t(langue, "utils_unknown_id", pid_short=pid[:4], defaut=default_unknown))

        if pt > 0:
            active_players.append((p_name, pt))
        elif pid in alliance_members:
            zero_players.append(p_name)

    active_players.sort(key=lambda x: x[1], reverse=True)

    if not active_players and not zero_players:
        return None, t(langue, "utils_err_event_not_started", defaut="Événement non démarré ou vide."), None, None

    total_score = sum(x[1] for x in active_players)
    total_current_members = len(alliance_members)
    active_current_count = sum(1 for pid in alliance_members if latest_points.get(pid, {}).get("point", 0) > 0)
    taux_participation = (active_current_count / total_current_members) * 100 if total_current_members > 0 else 0.0

    lignes_classement = []
    for j, (name, score) in enumerate(active_players):
        medal = "🥇" if j == 0 else "🥈" if j == 1 else "🥉" if j == 2 else f"**{j + 1}.**"
        lignes_classement.append(f"{medal} **{name}** ➔ **{format_num(score)} pts**")
    for name in zero_players:
        lignes_classement.append(f"{emo('e_movements')} **{name}** ➔ **0 pts**")

    stats_text = t(
        langue,
        "utils_embed_stats_text",
        total_score=format_num(total_score),
        taux_participation=f"{taux_participation:.1f}",
        active=active_current_count,
        total=total_current_members,
        defaut=f"**Points Totaux** : **{format_num(total_score)}**\n**Participation** : {taux_participation:.1f}% ({active_current_count}/{total_current_members} membres)",
    )

    embed = discord.Embed(
        title=f"{emo('e_alliance_icon')} {alliance_name} | {event_name}",
        color=clr_alliance,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name=t(langue, "utils_embed_stats_title", defaut="{e_stats} Statistiques"),
        value=stats_text,
        inline=False,
    )

    chunk_txt = ""
    part_num = 1
    for ligne in lignes_classement:
        if len(chunk_txt) + len(ligne) + 1 > 1024:
            part_title = t(
                langue,
                "utils_embed_ranking_part",
                part_num=part_num,
                defaut=f"{{e_ranking}} Classement (Partie {part_num})",
            )
            embed.add_field(name=part_title, value=chunk_txt, inline=False)
            chunk_txt = ligne + "\n"
            part_num += 1
        else:
            chunk_txt += ligne + "\n"

    if chunk_txt:
        part_title = t(
            langue,
            "utils_embed_ranking_part",
            part_num=part_num,
            defaut=f"{{e_ranking}} Classement (Partie {part_num})",
        )
        embed.add_field(name=part_title, value=chunk_txt, inline=False)

    if global_latest_str:
        ts_r = get_discord_timestamp(global_latest_str, "R", langue)
        ts_t = get_discord_timestamp(global_latest_str, "t", langue)

        update_title = t(langue, "utils_embed_update_title", defaut="⏱️ Actualisation")
        update_text = t(
            langue, "utils_embed_update_text", ts_r=ts_r, ts_t=ts_t, defaut=f"Dernier relevé effectué {ts_r} (*{ts_t}*)"
        )

        embed.add_field(name=update_title, value=update_text, inline=False)

    return embed, lignes_classement, stats_text, global_latest_str


# ==========================================
# 🔄 DIFF DU CATALOGUE DES SERVEURS
# ==========================================


OFF_CONFIRM_SECONDS = 2.5 * 3600  # just under the 3-hourly sync: the next scheduled sync confirms


def diff_server_catalog(old_info: dict, new_info: dict, now: float | None = None):
    """Compare the stored server catalog with a fresh one.

    A storm/fortress switch-off counts only once a sync still sees it OFF_CONFIRM_SECONDS after the first
    sighting, so a single bad API answer can't wipe everyone's subscriptions, even when a restart (every push)
    runs a sync minutes later. Returns
    (info_to_store, new_servers, change_lines, to_clean) with to_clean = {"storm": [...], "fortress": [...]}.
    """
    now = time.time() if now is None else now
    info_to_store, new_servers, change_lines = {}, [], []
    to_clean = {"storm": [], "fortress": []}

    for name, new in new_info.items():
        new = dict(new)
        info_to_store[name] = new
        old = old_info.get(name)
        if old is None:
            new_servers.append(name)
            continue

        flags = []
        for key, label in (("storm", "Storm"), ("fortress", "Fortress"), ("advanced_castle", "Advanced Castle")):
            was_on = old.get(key, False)
            if key in to_clean and was_on and not new[key]:
                since = old.get(f"{key}_off_since", now)
                if now - since < OFF_CONFIRM_SECONDS:
                    # Not confirmed yet: keep the module on and remember when the switch-off was first seen.
                    new[key] = True
                    new[f"{key}_off_since"] = since
                    continue
                to_clean[key].append(name)
            if was_on != new[key]:
                flags.append(f"{label}: {'✅ Activé' if new[key] else '❌ Désactivé'}")

        if flags:
            change_lines.append(f"• **{name}** ➔ " + " | ".join(flags))

    return info_to_store, new_servers, change_lines, to_clean


# ==========================================
# 🌍 CORRESPONDANCE DES SERVEURS (FLY.DEV)
# ==========================================
FLYDEV_MAPPING = {
    "int1": "EmpireEx",
    "de1": "EmpireEx_2",
    "fr1": "EmpireEx_3",
    "cz1": "EmpireEx_4",
    "pl1": "EmpireEx_5",
    "pt1": "EmpireEx_6",
    "int2": "EmpireEx_7",
    "es1": "EmpireEx_8",
    "it1": "EmpireEx_9",
    "tr1": "EmpireEx_10",
    "nl1": "EmpireEx_11",
    "hu1": "EmpireEx_12",
    "skn1": "EmpireEx_13",
    "ru1": "EmpireEx_14",
    "ro1": "EmpireEx_15",
    "bg1": "EmpireEx_16",
    "hu2": "EmpireEx_17",
    "sk1": "EmpireEx_18",
    "gb1": "EmpireEx_19",
    "br1": "EmpireEx_20",
    "us1": "EmpireEx_21",
    "au1": "EmpireEx_22",
    "kr1": "EmpireEx_23",
    "jp1": "EmpireEx_24",
    "his1": "EmpireEx_25",
    "in1": "EmpireEx_26",
    "cn1": "EmpireEx_27",
    "gr1": "EmpireEx_28",
    "lt1": "EmpireEx_29",
    "sa1": "EmpireEx_32",
    "ae1": "EmpireEx_33",
    "eg1": "EmpireEx_34",
    "arab1": "EmpireEx_35",
    "asia": "EmpireEx_36",
    "hant1": "EmpireEx_37",
    "es2": "EmpireEx_38",
    "int3": "EmpireEx_43",
    "world1": "EmpireEx_46",
    "world2": "EmpireEx_49",
    "global": None,
    "partner_sp3": None,
    "e4k_ro1": None,
    "e4k_hu1": None,
    "e4k_cz1": None,
    "e4k_sk1": None,
    "e4k_bg1": None,
    "e4k_hr1": None,
    "e4k_se1": None,
    "e4k_no1": None,
    "e4k_fi1": None,
    "e4k_dk1": None,
    "e4k_tw1": None,
    "e4k_int1": None,
    "e4k_de1": "EmpirefourkingdomsExGG",
    "e4k_fr1": "EmpirefourkingdomsExGG_2",
    "e4k_pl1": "EmpirefourkingdomsExGG_3",
    "e4k_us1": "EmpirefourkingdomsExGG_4",
    "e4k_gb1": "EmpirefourkingdomsExGG_5",
    "e4k_nl1": "EmpirefourkingdomsExGG_6",
    "e4k_es1": "EmpirefourkingdomsExGG_7",
    "e4k_pt1": "EmpirefourkingdomsExGG_8",
    "e4k_it1": "EmpirefourkingdomsExGG_9",
    "e4k_ru1": "EmpirefourkingdomsExGG_10",
    "e4k_skn1": "EmpirefourkingdomsExGG_11",
    "e4k_his1": "EmpirefourkingdomsExGG_12",
    "e4k_br1": "EmpirefourkingdomsExGG_13",
    "e4k_jp1": "EmpirefourkingdomsExGG_14",
    "e4k_kr1": "EmpirefourkingdomsExGG_15",
    "e4k_cn1": "EmpirefourkingdomsExGG_16",
    "e4k_au1": "EmpirefourkingdomsExGG_17",
    "e4k_ph1": "EmpirefourkingdomsExGG_18",
    "e4k_ar1": "EmpirefourkingdomsExGG_19",
    "e4k_mx1": "EmpirefourkingdomsExGG_20",
    "e4k_int2": "EmpirefourkingdomsExGG_21",
    "e4k_tr1": "EmpirefourkingdomsExGG_22",
    "e4k_gr1": "EmpirefourkingdomsExGG_23",
    "e4k_arab1": "EmpirefourkingdomsExGG_24",
    "e4k_in1": "EmpirefourkingdomsExGG_25",
    "e4k_id1": "EmpirefourkingdomsExGG_26",
    "e4k_asia1": "EmpirefourkingdomsExGG_27",
    "e4k_de2": "EmpirefourkingdomsExGG_28",
    "e4k_us2": "EmpirefourkingdomsExGG_29",
    "e4k_hant1": "EmpirefourkingdomsExGG_30",
    "e4k_ru2": "EmpirefourkingdomsExGG_31",
    "e4k_int3": "EmpirefourkingdomsExGG_32",
    "e4k_int4": "EmpirefourkingdomsExGG_34",
    "e4k_world1": "EmpirefourkingdomsExGG_36",
    "e4k_world2": "EmpirefourkingdomsExGG_37",
}

# ==========================================
# 📊 CONSTANTES DES ÉVÉNEMENTS & CLASSEMENTS
# ==========================================

EVENT_IDS = {
    "achievements": 1,
    "plunder": 2,
    "honor": 5,
    "might": 6,
    "legendary": 7,
    "berimond": 30,
    "nobility": 40,
    "foreigners": 44,
    "nomads": 46,
    "samurais": 51,
    "season": 53,
    "bloodcrows": 58,
    "shapeshifters": 60,
    "master": 61,
    "league": 63,
    "woa": 72,
    "realms": 76,
    "horizon": 78,
    "patronage": 79,
    "flora": 80,
    "snowglobe": 81,
    "hollowmoon": 82,
    "sandfortune": 83,
    "banquet": 85,
    "midnight": 87,
    "alliance_honor": 10,
    "alliance_might": 11,
    "alliance_command": 12,
    "alliance_cargo": 13,
    "alliance_foreigners": 45,
    "alliance_nomad": 47,
    "alliance_samurais": 52,
    "alliance_bloodcrows": 59,
    "alliance_league": 67,
    "alliance_horizon": 77,
    "alliance_berimond": 56,
}

BRACKETS = {
    "1": "Niveaux Classiques (< 70)",
    "2": "Légendaire 1 - 299",
    "3": "Légendaire 300 - 649",
    "4": "Légendaire 650 - 949",
    "5": "Légendaire 950+",
    "6": "Niveau 70",
}

# ==========================================
# CORRESPONDANCE NOM DES EVENTS
# ==========================================

TRACKER_EVENTS = {
    "Nomades": ["player_event_nomad_history"],
    "Nomad Invasion": ["player_event_nomad_history"],
    "Samouraïs": ["player_event_samurai_history"],
    "Samurai Invasion": ["player_event_samurai_history"],
    "Corbeaux de Sang": ["player_event_bloodcrow_history"],
    "Bloodcrow Invasion": ["player_event_bloodcrow_history"],
    "Guerre des Royaumes": ["player_event_war_realms_history"],
    "War of the Realms": ["player_event_war_realms_history"],
    "Îles Orageuses": ["aquamarine"],
    "Storm Islands": ["aquamarine"],
    "Bataille de Bérimond": ["player_event_berimond_invasion_history", "player_event_berimond_kingdom_history"],
    "Battle of Berimond": ["player_event_berimond_invasion_history", "player_event_berimond_kingdom_history"],
}

# ==========================================
# GESTION DES EVENEMENTS ET DESCIPRTIONS
# ==========================================

EVENT_MAPPING = {
    "samurai invasion": {
        "name_key": "cal_ev_samurai",
        "name_default": "Samouraï",
        "emoji": "{e_samurai}",
        "color": 0xBF0000,
        "tracker_name": "Samouraïs",
        "start": "11:00",
        "end": "10:00",
    },
    "nomad invasion": {
        "name_key": "cal_ev_nomad",
        "name_default": "Nomade",
        "emoji": "{e_nomads}",
        "color": 0xEDC951,
        "tracker_name": "Nomades",
        "start": "11:00",
        "end": "10:00",
    },
    "bloodcrow invasion": {
        "name_key": "cal_ev_bloodcrow",
        "name_default": "Corbeaux de Sang",
        "emoji": "{e_bloodcrow}",
        "color": 0xEDC951,
        "tracker_name": "Corbeaux de Sang",
        "start": "11:00",
        "end": "10:00",
    },
    "war of the realms": {
        "name_key": "cal_ev_realms",
        "name_default": "Guerre des Royaumes",
        "emoji": "{e_war_realms}",
        "color": 0xA69EB0,
        "tracker_name": "Guerre des Royaumes",
        "start": "11:00",
        "end": "10:00",
    },
    "berimond": {
        "name_key": "cal_ev_berimond",
        "name_default": "Bérimond",
        "emoji": "{e_berimond}",
        "color": 0x4B86B4,
        "tracker_name": "Bataille de Bérimond",
        "start": "11:00",
        "end": "10:00",
    },
    "bladecoast": {
        "name_key": "cal_ev_bladecoast",
        "name_default": "Côte Tranchante",
        "emoji": "{e_bladecoast}",
        "color": 0xBFB5B2,
        "tracker_name": None,
        "start": "11:00",
        "end": "10:00",
    },
    "rift raid": {
        "name_key": "cal_ev_rift",
        "name_default": "Raid de la Faille",
        "emoji": "{e_riftraid}",
        "color": 0xFB2E01,
        "tracker_name": None,
        "start": "11:00",
        "end": "10:00",
    },
    "grand tournament": {
        "name_key": "cal_ev_tournament",
        "name_default": "Grand Tournoi",
        "emoji": "{e_grandtournament}",
        "color": 0x03396C,
        "tracker_name": None,
        "start": "11:00",
        "end": "10:00",
    },
    "beyond the horizon": {
        "name_key": "cal_ev_horizon",
        "name_default": "Au-delà de l'horizon",
        "emoji": "{e_bth}",
        "color": 0x006666,
        "tracker_name": None,
        "start": "11:00",
        "end": "00:40",
    },
    "outer realms": {
        "name_key": "cal_ev_outer",
        "name_default": "Royaumes extérieurs",
        "emoji": "{e_outerrealmsicon}",
        "color": 0xFFE28A,
        "tracker_name": None,
        "start": "11:00",
        "end": "00:40",
    },
    "imperial patronage": {
        "name_key": "cal_ev_patronage",
        "name_default": "Patronage impérial",
        "emoji": "{e_patronage}",
        "color": 0xE8702A,
        "tracker_name": None,
        "start": "11:00",
        "end": "10:00",
    },
    "grand nobility contest": {
        "name_key": "cal_ev_nobility",
        "name_default": "Grand concours de noblesse",
        "emoji": "{e_ltpe}",
        "color": 0xE8702A,
        "tracker_name": None,
        "start": "11:00",
        "end": "10:00",
    },
}

# ==========================================
# FOOTER COMMUN TOUT EMBED
# ==========================================


async def setup_embed_footer(
    embed: discord.Embed, interaction: discord.Interaction = None, langue: str = "fr", custom_server: str = None
):
    txt = BOT_VERSION
    if custom_server:
        txt += f" • {custom_server}"
    elif interaction:
        _, server = await get_server_config(interaction)
        txt += f" • {server}"
    embed.set_footer(text=txt)


# ==========================================
# FILELOCK
# ==========================================


def get_file_lock(filepath):
    path_key = str(Path(filepath).resolve())
    if path_key not in cache_mngr.file_locks:
        cache_mngr.file_locks[path_key] = asyncio.Lock()
    return cache_mngr.file_locks[path_key]


# ==========================================
# HELPERS JSON NON-BLOQUANTS
# ==========================================


def _json_read_sync(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_text_atomic(path, payload: str):
    # Write to a temp file then swap: a crash mid-write leaves the old file intact instead of a truncated one.
    # One temp file per thread: two writers of the same file never interleave into a shared temp file.
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        # On disk before the swap: after a power cut the NAS could otherwise keep the new name with empty content.
        os.fsync(f.fileno())
    os.replace(tmp, path)


async def async_json_load(path):
    return await asyncio.to_thread(_json_read_sync, path)


async def async_json_dump(path, data, indent=4, ensure_ascii=False):
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    await asyncio.to_thread(write_text_atomic, path, payload)


# ==========================================
# LOAD / SAVE
# ==========================================


async def _read_json_unlocked(path, default, scope, strict):
    """Read a JSON file; the caller holds its lock. A missing file gives `default`."""
    if os.path.exists(path):
        try:
            return await async_json_load(path)
        except Exception as e:
            logger.error(f"❌ [JSON] Erreur lecture {Path(path).name} : {e}")
            obs.record_error(source="utils", scope=scope, exception=e, cog="utils")
            if strict:
                raise
    return default


async def load_json_async(path, default, scope="load_json", strict=False):
    """Read a JSON state file under its lock; return `default` if it is missing or unreadable.

    `strict` re-raises a read error instead. Use it when the caller rewrites the file, or the
    rewrite would replace the real data with `default`. Edits that rewrite the file belong in
    `json_transaction`, which holds the lock across the read and the write.
    """
    async with get_file_lock(path):
        return await _read_json_unlocked(path, default, scope, strict)


async def save_json_async(path, data, indent=4, ensure_ascii=True):
    async with get_file_lock(path):
        await async_json_dump(path, data, indent=indent, ensure_ascii=ensure_ascii)


@asynccontextmanager
async def json_transaction(path, default, scope, indent=4, ensure_ascii=True):
    """Edit a JSON state file as one read-modify-write under its lock.

    Yields the parsed file, or `default` if it does not exist, for in-place edits. The lock is held
    from the read to the write, so no other writer lands in between. The read is strict: an unreadable
    file raises instead of yielding `default`, which would overwrite the real data. When the block exits
    normally, the file is written only if its content changed; an exception in the block leaves it untouched.
    Never call a load/save helper on the same path inside the block: the lock is not reentrant.
    """
    async with get_file_lock(path):
        data = await _read_json_unlocked(path, default, scope, strict=True)
        # `data` is private to this lock, so serializing it off the event loop is safe (async_json_dump's are not).
        before = await asyncio.to_thread(json.dumps, data, indent=indent, ensure_ascii=ensure_ascii)
        yield data
        payload = await asyncio.to_thread(json.dumps, data, indent=indent, ensure_ascii=ensure_ascii)
        if payload != before:
            await asyncio.to_thread(write_text_atomic, path, payload)


_blocks_retry_after = 0.0


async def load_blocks_async(strict=False):
    """Block lists. `strict` (for the ban/unban commands, which rewrite the file) raises on an unreadable file."""
    global _blocks_retry_after
    if cache_mngr.blocks is None:
        default = {"global_commands": {}, "blocked_users": {}}
        if not strict and time.monotonic() < _blocks_retry_after:
            return default
        try:
            cache_mngr.blocks = await load_json_async(ADMINS_DIR / "blocks.json", default, "load_blocks", strict=True)
        except Exception:
            if strict:
                raise
            # Not cached for good: bans apply again once the file is readable, retried every 30 s (not per interaction).
            _blocks_retry_after = time.monotonic() + 30
            return default
    return cache_mngr.blocks


@asynccontextmanager
async def blocks_transaction():
    """Ban lists, edited under the lock. The cache follows the file: it changes only once the write succeeded."""
    async with json_transaction(
        ADMINS_DIR / "blocks.json", {"global_commands": {}, "blocked_users": {}}, "load_blocks", ensure_ascii=False
    ) as data:
        yield data
    cache_mngr.blocks = data


async def load_configuration_async():
    return await load_json_async(CONFIG_DIR / "servers_cache.json", {"servers_info": {}}, "load_configuration")


async def save_configuration_async(data):
    await save_json_async(CONFIG_DIR / "servers_cache.json", data, ensure_ascii=False)


async def load_pseudos_async():
    return await load_json_async(JOUEURS_DIR / "discord_pseudos.json", {}, "load_pseudos")


@asynccontextmanager
async def pseudos_transaction():
    """Discord id -> GGE name links, edited under the lock."""
    async with json_transaction(JOUEURS_DIR / "discord_pseudos.json", {}, "load_pseudos") as data:
        yield data


async def load_rivals_async():
    return await load_json_async(JOUEURS_DIR / "rival_radar.json", {}, "load_rivals", strict=True)


@asynccontextmanager
async def rivals_transaction():
    """Rival radar, edited under the lock."""
    async with json_transaction(JOUEURS_DIR / "rival_radar.json", {}, "load_rivals") as data:
        yield data


async def load_dungeons_async():
    return await load_json_async(JOUEURS_DIR / "forteresses_sessions.json", {"sessions": {}}, "load_dungeons")


@asynccontextmanager
async def dungeons_transaction():
    """Fortress scan sessions, edited under the lock."""
    async with json_transaction(JOUEURS_DIR / "forteresses_sessions.json", {"sessions": {}}, "load_dungeons") as data:
        yield data


def load_maintenance():
    path = ADMINS_DIR / "maintenance.json"
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f).get("maintenance_mode", False)
        except Exception as e:
            logger.error(f"❌ [Admin] Impossible de lire maintenance.json : {e}")
            obs.record_error(source="utils", scope="load_maintenance", exception=e, cog="utils")
    return False


async def load_maintenance_async():
    data = await load_json_async(ADMINS_DIR / "maintenance.json", {}, "load_maintenance_async")
    return data.get("maintenance_mode", False)


async def save_maintenance_async(etat):
    await save_json_async(ADMINS_DIR / "maintenance.json", {"maintenance_mode": etat}, indent=None)


def radar_key(serveur: str, target_id) -> str:
    """Radar entry key: GGE player/alliance ids are only unique inside one game server."""
    return f"{str(serveur).upper()}:{target_id}"


def radar_target_id(key) -> str:
    """GGE id of a radar entry (also accepts legacy keys, which are the bare id)."""
    return str(key).rpartition(":")[2]


def gge_id(value) -> str | None:
    """Numeric GGE id as a string, else None (`/alliances/name` answers 200 `{"error": ...}` for an unknown name)."""
    s = str(value)
    return s if s.isascii() and s.isdigit() else None


def migrate_radar_keys(data: dict) -> bool:
    """Rename legacy bare-id radar keys to `SERVER:id`. Returns True if something changed."""
    changed = False
    for kind in ("players", "alliances"):
        table = data.get(kind, {})
        for old_key in [k for k in table if ":" not in k]:
            info = table.pop(old_key)
            new_key = radar_key(info.get("serveur", "E4K_FR1"), old_key)
            if new_key in table:
                for subs in ("abonnes", "guild_abonnes"):
                    table[new_key].setdefault(subs, {}).update(info.get(subs, {}))
            else:
                table[new_key] = info
            changed = True
    return changed


async def load_surveillance_async():
    """Radar state for reads. Legacy keys are migrated in memory; the next transaction writes them back."""
    data = await load_json_async(JOUEURS_DIR / "surveillance.json", {"players": {}}, "load_surveillance", strict=True)
    data.setdefault("alliances", {})
    migrate_radar_keys(data)
    return data


@asynccontextmanager
async def surveillance_transaction():
    """Radar state edited under the lock, with the legacy key migration applied before the edit."""
    async with json_transaction(JOUEURS_DIR / "surveillance.json", {"players": {}}, "load_surveillance") as data:
        data.setdefault("players", {})
        data.setdefault("alliances", {})
        if migrate_radar_keys(data):
            logger.info("🔑 [Radar] surveillance.json migré vers des clés SERVEUR:id.")
        yield data
