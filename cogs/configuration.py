import asyncio
import logging
import os
import re

import discord
from discord import app_commands
from discord.ext import commands

import observability as obs
from utils import (
    BASE_DATA_PATH,
    CONFIG_DIR,
    GUILDS_CONFIG_FILE,
    SUPPORTED_LANGS,
    GuardedView,
    async_json_dump,
    async_json_load,
    clear_config_cache,
    get_file_lock,
    get_guild_config,
    get_server_config,
    json_transaction,
    load_configuration_async,
    load_json_async,
    t,
)

logger = logging.getLogger("GGE_Bot")

# Built from SUPPORTED_LANGS: a language added there shows up in /setup and /server-setup (by its code until labelled).
LANG_LABELS = {"fr": "🇫🇷 Français", "en": "🇬🇧 English", "de": "🇩🇪 Deutsch", "cs": "🇨🇿 Čeština"}
LANG_CHOICES = [app_commands.Choice(name=LANG_LABELS.get(code, code), value=code) for code in SUPPORTED_LANGS]

# ===========================================
# 🛒 OFFERS CATEGORIES (Pour le Wizard)
# ===========================================
CAT_MAPPING = {
    "promos": ("🎁", "Gifts & Promos (Free)"),
    "supersale": ("🛍️", "Super Sales"),
    "eventoffers": ("⚔️", "Event Offers"),
    "dailybundles": ("📅", "Daily Bundles"),
    "hcbundles": ("💰", "Ruby Bundles"),
    "hardCurrency": ("💎", "Direct Ruby Purchases"),
    "cashoffers": ("🛒", "Classic Offers"),
    "subscriptions": ("📜", "Subscriptions"),
}
# The currencies GGE-Tracker prices offers in (its /offers docs).
CURRENCIES = ("EUR", "USD", "GBP", "BRL", "TRY", "PLN", "CZK", "HUF", "RON", "SEK", "AUD", "JPY", "KRW", "INR", "SAR", "AED", "TWD")


# ===========================================
# 💾 USER CONFIGURATION (DMs)
# ===========================================
async def update_user_profile(user_id: str, profile: dict):
    """Set one profile in users.json, with the read-modify-write under one lock.

    Two users running /setup at the same time each keep their profile. Returns the previous profile,
    or None when users.json is unreadable: nothing is written then, so other profiles are not wiped.
    """
    path = CONFIG_DIR / "users.json"
    async with get_file_lock(path):
        try:
            data = await async_json_load(path) if path.exists() else {}
        except Exception as e:
            logger.error(f"❌ [Configuration] Erreur lecture users.json : {e}")
            return None
        old_profile = data.get(user_id) or {}
        data[user_id] = profile
        await async_json_dump(path, data, indent=2, ensure_ascii=False)
    return old_profile


# ===========================================
# 🧩 ALERT MODULES (shared by the wizard and /server-stop)
# ===========================================
# Wizard key -> English choice name. Users see the `wizard_<key>_title` strings.
MODULES = {
    "news": "Official News",
    "patchnotes": "Patchnotes",
    "hub_alerts": "Hub Alerts",
    "calendar": "Event Calendar",
    "isle": "Storm Islands",
    "forts": "Storm Fortresses",
    "radar": "Radar",
    "shop": "Shop Offers & Gifts",
}
STORM_MODULES = ("isle", "forts")  # only on GGE servers where GGE-Tracker provides the storm module
HUB_CATEGORIES = {"news": "news", "patchnotes": "patchnotes", "hub_alerts": "alerts"}
# Channel rights needed on top of view / send / embed: without them the posts are lost.
EXTRA_PERMS = {
    **dict.fromkeys(HUB_CATEGORIES, ("create_public_threads",)),
    "shop": ("create_public_threads", "send_messages_in_threads"),
}
# Wizard key -> (setup event, stop event); names kept from the former per-module commands.
MODULE_EVENTS = {
    **{key: (f"hub_setup_{cat}", f"hub_stop_{cat}") for key, cat in HUB_CATEGORIES.items()},
    "calendar": ("calendar_setup", "calendar_stop"),
    "isle": ("storm_setup_isles", "storm_stop_isles"),
    "forts": ("storm_setup_forts", "storm_stop_forts"),
    "radar": ("radar_setup", "radar_stop"),
    "shop": ("offers_setup", "offers_stop"),
}


def module_store(key: str):
    """(file, section, keys removed on stop (the first one means "configured"), keys that keep the guild entry)."""
    servers = CONFIG_DIR.parent / "serveurs"
    if key in HUB_CATEGORIES:
        return servers / "hub_community.json", "guilds", (HUB_CATEGORIES[key],), tuple(HUB_CATEGORIES.values())
    storm_file = servers / "storm_alerts.json"
    storm_keep = ("isle_channel_id", "fort_channel_id")
    return {
        "calendar": (
            servers / "calendrier.json",
            "guilds",
            ("channel_id", "ping_role"),
            ("channel_id", "tracked_alliances"),
        ),
        "isle": (
            storm_file,
            "guilds",
            ("isle_channel_id", "isle_ping_role", "isle_ping_small", "isle_ping_big"),
            storm_keep,
        ),
        "forts": (storm_file, "guilds", ("fort_channel_id", "fort_ping_role", "fort_min_level"), storm_keep),
        "radar": (
            CONFIG_DIR.parent / "joueurs" / "surveillance.json",
            "guild_configs",
            ("channel_id", "ping_role"),
            ("channel_id",),
        ),
        "shop": (servers / "offers_alerts.json", "guilds", ("channel_id",), ("channel_id",)),
    }[key]


async def alert_channels() -> dict[int, str]:
    """One alert channel per guild, the first in MODULES order, with the guild's language.

    The maintenance notices go there: one message per server, not one per module.
    """
    pinned = await load_json_async(GUILDS_CONFIG_FILE, {}, "alert_channels")
    channels, done = {}, set()
    for key in MODULES:
        path, section, drop, _ = module_store(key)
        data = await load_json_async(path, {}, "alert_channels")
        for guild_id, entry in (data.get(section) or {}).items():
            if guild_id in done or not isinstance(entry, dict):  # an odd entry must not stop the maintenance
                continue
            value = entry.get(drop[0])
            channel_id = (value or {}).get("channel_id") if key in HUB_CATEGORIES else value
            if channel_id:
                langue = (pinned.get(guild_id) or {}).get("langue") or entry.get("langue") or entry.get("lang") or "en"
                channels[int(channel_id)] = langue
                done.add(guild_id)
    return channels


async def stop_modules(guild_id: str, keys, failed: list | None = None) -> list[str]:
    """Removes the alerts of these modules and returns those that were configured. Watch lists are kept.
    A module whose file cannot be read or written goes to `failed` and the others are still stopped."""
    stopped = []
    for key in keys:
        path, section, drop, keep = module_store(key)
        try:
            async with get_file_lock(path):
                if not path.exists():
                    continue
                data = await async_json_load(path)  # raises when unreadable: never rewrite the file then
                entry = data.get(section, {}).get(guild_id)
                if not entry or not entry.get(drop[0]):
                    continue
                for name in drop:
                    entry.pop(name, None)
                if not any(entry.get(name) for name in keep):
                    del data[section][guild_id]
                await async_json_dump(path, data, indent=4)
        except Exception as e:
            logger.error(f"❌ [Configuration] /server-stop {key} : {path.name} illisible ou non écrit : {e}")
            obs.record_error(source="command", scope="server_stop", exception=e, cog="configuration")
            if failed is not None:
                failed.append(key)
            continue
        stopped.append(key)
    return stopped


def server_code(value: str, servers_info: dict) -> str:
    """Server code of a `server` option: Discord sometimes sends the suggestion's label ("📱 E4K_PL1 (Mobile)")."""
    upper = value.strip().upper()
    return next((word for word in upper.split() if word in servers_info), upper)


def _ping_role_id(guild, ping) -> int | None:
    if ping == "@everyone":
        return guild.id
    match = re.fullmatch(r"<@&(\d+)>", ping or "")
    return int(match[1]) if match and guild.get_role(int(match[1])) else None


async def read_current(guild) -> dict:
    """Saved settings of this guild in the wizard's shape. Modules whose channel is gone are left out."""
    current = {}
    for key in MODULES:
        path, section, drop, _ = module_store(key)
        data = await load_json_async(path, {}, "read_server_setup")
        entry = data.get(section, {}).get(str(guild.id)) or {}
        if key in HUB_CATEGORIES:
            sub = entry.get(drop[0]) or {}
            channel_id, ping = sub.get("channel_id"), sub.get("role")
        else:
            channel_id = entry.get(drop[0])
            ping = entry.get({"isle": "isle_ping_role", "forts": "fort_ping_role"}.get(key, "ping_role"))
        if not channel_id or not guild.get_channel(int(channel_id)):
            continue
        settings = {"channel_id": int(channel_id)}
        if key != "calendar":
            settings["ping_role"] = _ping_role_id(guild, ping)
        if key == "isle":
            settings["ping_small"] = bool(entry.get("isle_ping_small"))
            settings["ping_big"] = bool(entry.get("isle_ping_big"))
        elif key == "forts":
            settings["min_level"] = int(entry.get("fort_min_level") or 70)
        elif key == "shop":
            settings["profile"] = int(entry.get("legendary", 950))
            settings["currency"] = entry.get("currency", "EUR")
            settings["categories"] = list(entry.get("categories") or ["promos"])
        current[key] = settings
    return current


# ===========================================
# 🛠️ SERVER SETUP WIZARD (UI)
# ===========================================
class ServerSetupWizard(GuardedView):
    def __init__(
        self, cog, interaction: discord.Interaction, lang: str, gge_server: str, servers_info: dict, current=None
    ):
        super().__init__(timeout=900)
        self.cog = cog
        self.guild = interaction.guild
        self.lang = lang
        self.gge_server = gge_server
        self.step_idx = 0
        self.servers_dir = CONFIG_DIR.parent / "serveurs"
        self.current = dict(current or {})  # saved settings, copied into self.data when their step opens
        self.original = {}

        self.data = {
            "news": {"channel_id": None, "ping_role": None, "disabled": False},
            "patchnotes": {"channel_id": None, "ping_role": None, "disabled": False},
            "hub_alerts": {"channel_id": None, "ping_role": None, "disabled": False},
            "calendar": {"channel_id": None, "disabled": False},
            "isle": {"channel_id": None, "ping_role": None, "ping_small": False, "ping_big": False, "disabled": False},
            "forts": {"channel_id": None, "min_level": 70, "ping_role": None, "disabled": False},
            "radar": {"channel_id": None, "ping_role": None, "disabled": False},
            "shop": {
                "channel_id": None,
                "profile": 950,
                "currency": "EUR",
                "ping_role": None,
                "categories": ["promos"],
                "disabled": False,
            },
        }

        self.module_storm_active = servers_info.get(self.gge_server, {}).get("storm", False)
        self.unavailable = [] if self.module_storm_active else list(STORM_MODULES)
        for key in self.unavailable:
            self.data[key]["disabled"] = True
        self.available = [key for key in MODULES if key not in self.unavailable]

        self.chosen = []  # empty = every available module
        self._build_steps()
        self.setup_current_step()

    def _build_steps(self):
        self.step_keys = ["intro", *(self.chosen or self.available)]
        self.steps = [getattr(self, f"step_{key}") for key in self.step_keys]

    async def _select_channel(self, interaction: discord.Interaction, step_key: str, selected_channel) -> bool:
        """Vérifie que le bot possède les permissions nécessaires dans le salon sélectionné."""
        real_channel = self.guild.get_channel(selected_channel.id) if self.guild else None
        if real_channel and self.guild and self.guild.me:
            perms = real_channel.permissions_for(self.guild.me)
            extra = EXTRA_PERMS.get(step_key, ())
            if not all(getattr(perms, name) for name in ("view_channel", "send_messages", "embed_links", *extra)):
                self.data[step_key]["channel_id"] = None
                if extra:
                    msg_perm = t(
                        self.lang,
                        "hub_setup_perms",
                        salon=real_channel.mention,
                        defaut="{e_error} Je dois avoir la permission de voir le salon, d'envoyer des messages, des embeds et de **créer des fils de discussion (threads)** dans {salon}.",
                    )
                else:
                    msg_perm = t(
                        self.lang,
                        "cal_err_missing_perms",
                        salon=real_channel.mention,
                        defaut=(
                            f"⚠️ Je n'ai pas les permissions nécessaires (**Voir le salon**, **Envoyer des messages** "
                            f"et **Intégrer des liens**) dans {real_channel.mention}. Donne-moi ces permissions ou choisis un autre salon."
                        ),
                    )
                await interaction.response.send_message(msg_perm, ephemeral=True)
                return False

        self.data[step_key]["channel_id"] = int(selected_channel.id)
        await interaction.response.defer()
        return True

    def format_ping(self, r_id):
        if not r_id:
            return ""
        role = self.guild.get_role(r_id)
        if role:
            return "@everyone" if role.is_default() else role.mention
        return f"<@&{r_id}>"

    def setup_current_step(self):
        self.clear_items()
        key = self.step_keys[self.step_idx]
        if key in self.current:
            self.data[key].update(self.current.pop(key))
            self.original[key] = dict(self.data[key])
        self.steps[self.step_idx]()

    def add_controls(self, extra_buttons: list = None, ctrl_row: int = 3):
        is_last = self.step_idx == len(self.steps) - 1

        btn_cancel = discord.ui.Button(
            label=t(self.lang, "wizard_btn_cancel", defaut="Cancel ✖️"), style=discord.ButtonStyle.danger, row=ctrl_row
        )
        btn_cancel.callback = self.cancel_wizard
        self.add_item(btn_cancel)

        if extra_buttons:
            for btn in extra_buttons:
                btn.row = 2
                self.add_item(btn)

        btn_disable = discord.ui.Button(
            label=t(self.lang, "wizard_btn_disable", defaut="Disable 🚫"),
            style=discord.ButtonStyle.secondary,
            row=ctrl_row,
        )
        btn_disable.callback = self.disable_step
        self.add_item(btn_disable)

        if not is_last:
            btn_skip = discord.ui.Button(
                label=t(self.lang, "wizard_btn_skip", defaut="Skip ⏭️"),
                style=discord.ButtonStyle.secondary,
                row=ctrl_row,
            )
            btn_skip.callback = self.skip_step
            self.add_item(btn_skip)

        if is_last:
            btn_next = discord.ui.Button(
                label=t(self.lang, "wizard_btn_finish", defaut="Finish ✅"),
                style=discord.ButtonStyle.success,
                row=ctrl_row,
            )
        else:
            btn_next = discord.ui.Button(
                label=t(self.lang, "wizard_btn_next", defaut="Next ➡️"), style=discord.ButtonStyle.primary, row=ctrl_row
            )
        btn_next.callback = self.advance
        self.add_item(btn_next)

    async def advance(self, interaction: discord.Interaction):
        self.step_idx += 1
        if self.step_idx >= len(self.steps):
            await self.finish_setup(interaction)
        else:
            self.setup_current_step()
            embed = self.get_current_embed()
            await interaction.response.edit_message(embed=embed, view=self)

    async def skip_step(self, interaction: discord.Interaction):
        await self.advance(interaction)

    async def disable_step(self, interaction: discord.Interaction):
        current_key = self.step_keys[self.step_idx]
        if current_key != "intro":
            self.data[current_key]["disabled"] = True
        await self.advance(interaction)

    async def cancel_wizard(self, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(
            content=t(self.lang, "wizard_cancelled", defaut="❌ Configuration cancelled. No changes were saved."),
            embed=None,
            view=None,
        )

    def module_label(self, key: str) -> str:
        """Title of a module without custom emojis, which menus show as raw text."""
        return re.sub(r"<a?:\w+:\d+>", "", t(self.lang, f"wizard_{key}_title", defaut=MODULES[key])).strip()

    def _add_channel_select(self, key: str, placeholder: str):
        saved = self.data[key]["channel_id"]
        kwargs = {}
        if saved:
            kwargs["default_values"] = [
                discord.SelectDefaultValue(id=saved, type=discord.SelectDefaultValueType.channel)
            ]
        # Announcement channels included: the former commands accepted them, and a saved one must stay selectable.
        select = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder=placeholder,
            row=0,
            **kwargs,
        )

        async def callback(interaction: discord.Interaction):
            await self._select_channel(interaction, key, select.values[0])

        select.callback = callback
        self.add_item(select)

    def _add_role_select(self, key: str, row: int = 1):
        saved = self.data[key]["ping_role"]
        kwargs = {}
        if saved:
            kwargs["default_values"] = [discord.SelectDefaultValue(id=saved, type=discord.SelectDefaultValueType.role)]
        select = discord.ui.RoleSelect(
            placeholder=t(self.lang, "wizard_sel_ping_role", defaut="Select a role to ping (optional)..."),
            min_values=0,  # lets the admin remove a saved ping
            row=row,
            **kwargs,
        )

        async def callback(interaction: discord.Interaction):
            self.data[key]["ping_role"] = int(select.values[0].id) if select.values else None
            await interaction.response.defer()

        select.callback = callback
        self.add_item(select)

    def step_intro(self):
        select = discord.ui.Select(
            placeholder=t(self.lang, "wizard_sel_modules", defaut="Modules to configure (empty = all of them)"),
            min_values=0,
            max_values=len(self.available),
            options=[
                discord.SelectOption(label=self.module_label(key)[:100], value=key, default=key in self.chosen)
                for key in self.available
            ],
            row=0,
        )

        async def callback(interaction: discord.Interaction):
            self.chosen = [key for key in self.available if key in select.values]
            self._build_steps()
            await interaction.response.defer()

        select.callback = callback
        self.add_item(select)

        btn_cancel = discord.ui.Button(
            label=t(self.lang, "wizard_btn_cancel", defaut="Cancel ✖️"), style=discord.ButtonStyle.danger, row=3
        )
        btn_cancel.callback = self.cancel_wizard
        self.add_item(btn_cancel)

        btn_start = discord.ui.Button(
            label=t(self.lang, "wizard_btn_start", defaut="Start 🚀"), style=discord.ButtonStyle.success, row=3
        )
        btn_start.callback = self.advance
        self.add_item(btn_start)

    def step_news(self):
        self._add_channel_select(
            "news", t(self.lang, "wizard_sel_news_chan", defaut="Select the official news channel...")
        )
        self._add_role_select("news")
        self.add_controls()

    def step_patchnotes(self):
        self._add_channel_select(
            "patchnotes", t(self.lang, "wizard_sel_patch_chan", defaut="Select the patchnotes channel...")
        )
        self._add_role_select("patchnotes")
        self.add_controls()

    def step_hub_alerts(self):
        self._add_channel_select(
            "hub_alerts", t(self.lang, "wizard_sel_hub_alerts_chan", defaut="Select the Hub Alerts channel...")
        )
        self._add_role_select("hub_alerts")
        self.add_controls()

    def step_calendar(self):
        self._add_channel_select(
            "calendar", t(self.lang, "wizard_sel_cal_chan", defaut="Select the event calendar channel...")
        )
        self.add_controls()

    def step_isle(self):
        self._add_channel_select(
            "isle", t(self.lang, "wizard_sel_isle_chan", defaut="Select the Storm Islands channel...")
        )
        self._add_role_select("isle")

        small = "ON" if self.data["isle"]["ping_small"] else "OFF"
        big = "ON" if self.data["isle"]["ping_big"] else "OFF"
        toggles = []
        for field, label in (
            ("ping_small", t(self.lang, "wizard_btn_small_ping", status=small, defaut=f"Ping Small Isles: {small}")),
            ("ping_big", t(self.lang, "wizard_btn_big_ping", status=big, defaut=f"Ping Big Isles: {big}")),
        ):
            button = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.success if self.data["isle"][field] else discord.ButtonStyle.secondary,
            )

            async def callback(interaction: discord.Interaction, field=field):
                self.data["isle"][field] = not self.data["isle"][field]
                self.setup_current_step()  # rebuilt so the menus keep showing the current choices
                await interaction.response.edit_message(view=self)

            button.callback = callback
            toggles.append(button)

        self.add_controls(extra_buttons=toggles)

    def step_forts(self):
        self._add_channel_select(
            "forts", t(self.lang, "wizard_sel_forts_chan", defaut="Select the Storm Fortresses channel...")
        )
        self._add_role_select("forts")

        level = str(self.data["forts"]["min_level"])
        lvl_select = discord.ui.Select(
            placeholder=t(self.lang, "wizard_sel_forts_lvl", defaut="Minimum fortress level..."),
            options=[
                discord.SelectOption(label=label, value=value, default=value == level)
                for label, value in (
                    (t(self.lang, "wizard_lvl_40", defaut="Level 40+"), "40"),
                    (t(self.lang, "wizard_lvl_60", defaut="Level 60+"), "60"),
                    (t(self.lang, "wizard_lvl_70", defaut="Level 70+"), "70"),
                    (t(self.lang, "wizard_lvl_80", defaut="Level 80 only"), "80"),
                )
            ],
            row=2,
        )

        async def lvl_cb(interaction: discord.Interaction):
            self.data["forts"]["min_level"] = int(lvl_select.values[0])
            await interaction.response.defer()

        lvl_select.callback = lvl_cb
        self.add_item(lvl_select)

        self.add_controls()

    def step_radar(self):
        self._add_channel_select(
            "radar", t(self.lang, "wizard_sel_radar_chan", defaut="Select the Radar alerts channel...")
        )
        self._add_role_select("radar")
        self.add_controls()

    def step_shop(self):
        self._add_channel_select(
            "shop", t(self.lang, "wizard_sel_shop_chan", defaut="Select the Shop Offers & Gifts channel...")
        )

        currency = self.data["shop"]["currency"]
        cur_sel = discord.ui.Select(
            placeholder=t(self.lang, "wizard_sel_shop_currency", defaut="Currency of the offer prices..."),
            options=[discord.SelectOption(label=code, value=code, default=code == currency) for code in CURRENCIES],
            row=1,
        )

        async def cur_cb(interaction: discord.Interaction):
            self.data["shop"]["currency"] = cur_sel.values[0]
            await interaction.response.defer()

        cur_sel.callback = cur_cb
        self.add_item(cur_sel)

        # A toggle button, not a menu: a Discord message holds 5 rows and the currency menu took the profile's row.
        if self.data["shop"]["profile"] == 950:
            prof_label = t(self.lang, "wizard_prof_leg", defaut="Legendary (Level 70 / LL 950+)")
        else:
            prof_label = t(self.lang, "wizard_prof_norm", defaut="Normal (Level 70 / No LL)")
        prof_btn = discord.ui.Button(label=f"🔁 {prof_label}", style=discord.ButtonStyle.secondary, row=4)

        async def prof_cb(interaction: discord.Interaction):
            self.data["shop"]["profile"] = 0 if self.data["shop"]["profile"] == 950 else 950
            self.setup_current_step()  # rebuilt from self.data: the other menus keep what was picked
            await interaction.response.edit_message(view=self)

        prof_btn.callback = prof_cb
        self.add_item(prof_btn)

        self._add_role_select("shop", row=2)

        options_cats = []
        for key, (emoji, name_en) in CAT_MAPPING.items():
            name_local = t(self.lang, f"offres_cat_{key}", defaut=name_en)
            options_cats.append(
                discord.SelectOption(
                    label=name_local, value=key, emoji=emoji, default=(key in self.data["shop"]["categories"])
                )
            )

        cat_sel = discord.ui.Select(
            placeholder=t(self.lang, "wizard_sel_shop_cat", defaut="Select categories to track..."),
            min_values=1,
            max_values=len(options_cats),
            options=options_cats,
            row=3,
        )

        async def cat_cb(interaction: discord.Interaction):
            self.data["shop"]["categories"] = cat_sel.values
            await interaction.response.defer()

        cat_sel.callback = cat_cb
        self.add_item(cat_sel)

        self.add_controls(ctrl_row=4)

    def _announce_changes(self, interaction: discord.Interaction):
        """Telemetry for what changed, and a first post in newly chosen Hub channels."""
        hub_posts = []
        for key in self.step_keys[1:]:
            settings, before = self.data[key], self.original.get(key)
            setup_event, stop_event = MODULE_EVENTS[key]
            if settings["disabled"]:
                event, new_value = (stop_event if before else None), ""
            elif settings["channel_id"] and settings != before:
                event, new_value = setup_event, f"channel:{settings['channel_id']}"
                if key in HUB_CATEGORIES and settings["channel_id"] != (before or {}).get("channel_id"):
                    hub_posts.append((HUB_CATEGORIES[key], settings))
            else:
                event = None
            if event:
                obs.record_guild_event(
                    event,
                    guild=self.guild,
                    user_id=interaction.user.id,
                    gge_server=self.gge_server,
                    new_value=new_value,
                )

        hub_cog = self.cog.bot.get_cog("GGEHubCommunityCog")
        if hub_cog and hub_posts:
            obs.spawn(self._post_latest_news(hub_cog, hub_posts))

    async def _post_latest_news(self, hub_cog, posts):
        for category, settings in posts:
            channel = self.guild.get_channel(settings["channel_id"])
            if channel:
                await hub_cog.post_latest(
                    str(self.guild.id),
                    category,
                    channel,
                    self.format_ping(settings["ping_role"]),
                    self.lang,
                    self.gge_server,
                )

    def get_progress_color(self) -> discord.Color:
        progress = self.step_idx / max(1, len(self.steps) - 1)
        r = int(52 + (46 - 52) * progress)
        g = int(152 + (204 - 152) * progress)
        b = int(219 + (113 - 219) * progress)
        return discord.Color.from_rgb(r, g, b)

    def get_current_embed(self) -> discord.Embed:
        if self.step_idx == 0:
            embed = discord.Embed(
                title=t(self.lang, "wizard_intro_title", defaut="⚙️ Server Configuration Wizard"),
                description=t(
                    self.lang,
                    "wizard_intro_desc",
                    defaut="Welcome to the Server Setup Wizard!\nThis tool will guide you step-by-step to configure channels, pings, and alerts for your server.\n\nAt each step, you can select options, **Skip ⏭️** to keep your existing settings, or **Disable 🚫** the feature entirely.\n\nClick **Start 🚀** when you're ready!",
                ),
                color=self.get_progress_color(),
            )
            embed.set_footer(text=t(self.lang, "wizard_intro_footer", defaut="GGE Assistant • Configuration Mode"))
            if self.unavailable:
                embed.description += "\n\n" + t(
                    self.lang,
                    "wizard_unavailable",
                    server=self.gge_server,
                    modules=", ".join(self.module_label(key) for key in self.unavailable),
                    defaut="⚠️ Not available on **{server}** (GGE-Tracker has no data for it): {modules}",
                )
            return embed

        current_key = self.step_keys[self.step_idx]

        all_steps_info = {
            "news": (
                t(self.lang, "wizard_news_title", defaut="📢 Official News"),
                t(
                    self.lang,
                    "wizard_news_desc",
                    defaut="Select the channel and an optional role to ping for official game announcements.",
                ),
            ),
            "patchnotes": (
                t(self.lang, "wizard_patchnotes_title", defaut="📜 Patchnotes"),
                t(
                    self.lang,
                    "wizard_patchnotes_desc",
                    defaut="Select the channel and an optional role to ping for game updates.",
                ),
            ),
            "hub_alerts": (
                t(self.lang, "wizard_hub_alerts_title", defaut="⚠️ Hub Alerts"),
                t(
                    self.lang,
                    "wizard_hub_alerts_desc",
                    defaut="Select the channel and an optional role to ping for quick Hub Alerts.",
                ),
            ),
            "calendar": (
                t(self.lang, "wizard_calendar_title", defaut="📅 Event Calendar"),
                t(
                    self.lang,
                    "wizard_calendar_desc",
                    defaut="Select the channel. To track a specific alliance later, use `/calendar track`.",
                ),
            ),
            "isle": (
                t(self.lang, "wizard_isle_title", defaut="🏝️ Storm Islands"),
                t(
                    self.lang,
                    "wizard_isle_desc",
                    defaut="Select the channel, ping role, and toggle pings for small/big islands.",
                ),
            ),
            "forts": (
                t(self.lang, "wizard_forts_title", defaut="🏰 Storm Fortresses"),
                t(self.lang, "wizard_forts_desc", defaut="Select the channel, ping role, and minimum fortress level."),
            ),
            "radar": (
                t(self.lang, "wizard_radar_title", defaut="🛰️ Radar & Targets"),
                t(
                    self.lang,
                    "wizard_radar_desc",
                    defaut="Select the channel and ping role for radar alerts. To track alliances later, use `/radar server add_alliance`.",
                ),
            ),
            "shop": (
                t(self.lang, "wizard_shop_title", defaut="🛒 Shop Offers & Gifts"),
                t(
                    self.lang,
                    "wizard_shop_desc",
                    defaut="Select the channel, price currency, ping role and categories for shop alerts. The profile button switches between Legendary and Normal offers.",
                ),
            ),
        }

        title, desc = all_steps_info[current_key]
        idx = self.step_idx
        total = len(self.steps) - 1

        embed = discord.Embed(
            title=f"Server Setup ({idx}/{total}) — {title}",
            description=desc,
            color=self.get_progress_color(),
        )
        embed.set_footer(
            text=t(
                self.lang,
                "wizard_footer",
                defaut="GGE Assistant • Select your options then click Next, Disable, or Skip.",
            )
        )
        return embed

    async def finish_setup(self, interaction: discord.Interaction):
        self.stop()
        await interaction.response.defer()
        await get_guild_config(interaction, langue=self.lang, gge_server=self.gge_server)
        guild_id = str(self.guild.id)
        os.makedirs(self.servers_dir, exist_ok=True)
        recap = []
        failed = []  # MODULES keys whose file could not be read or written: the admin must know
        lbl_disabled = t(self.lang, "wizard_recap_disabled", defaut="Disabled")

        # 1. Hub / News / Patchnotes / Alerts (hub_community.json)
        hub_file = self.servers_dir / "hub_community.json"
        try:
            async with json_transaction(
                hub_file, {"guilds": {}}, "setup_hub", indent=4, ensure_ascii=False
            ) as hub_data:
                if "guilds" not in hub_data:
                    hub_data["guilds"] = {}
                if guild_id not in hub_data["guilds"]:
                    hub_data["guilds"][guild_id] = {}

                hub_data["guilds"][guild_id]["gge_server"] = self.gge_server
                hub_data["guilds"][guild_id]["langue"] = self.lang

                for old_key in ["news_channel_id", "news_ping_role", "patchnotes_channel_id", "patchnotes_ping_role"]:
                    hub_data["guilds"][guild_id].pop(old_key, None)

                if self.data["news"]["disabled"]:
                    hub_data["guilds"][guild_id].pop("news", None)
                    recap.append(f"• **News:** *{lbl_disabled}*")
                elif self.data["news"]["channel_id"]:
                    hub_data["guilds"][guild_id]["news"] = {
                        "channel_id": self.data["news"]["channel_id"],
                        "role": self.format_ping(self.data["news"]["ping_role"]),
                    }
                    c = self.guild.get_channel(self.data["news"]["channel_id"])
                    recap.append(f"• **News:** {c.mention if c else 'Set'}")

                if self.data["patchnotes"]["disabled"]:
                    hub_data["guilds"][guild_id].pop("patchnotes", None)
                    recap.append(f"• **Patchnotes:** *{lbl_disabled}*")
                elif self.data["patchnotes"]["channel_id"]:
                    hub_data["guilds"][guild_id]["patchnotes"] = {
                        "channel_id": self.data["patchnotes"]["channel_id"],
                        "role": self.format_ping(self.data["patchnotes"]["ping_role"]),
                    }
                    c = self.guild.get_channel(self.data["patchnotes"]["channel_id"])
                    recap.append(f"• **Patchnotes:** {c.mention if c else 'Set'}")

                if self.data["hub_alerts"]["disabled"]:
                    hub_data["guilds"][guild_id].pop("alerts", None)
                    recap.append(f"• **Hub Alerts:** *{lbl_disabled}*")
                elif self.data["hub_alerts"]["channel_id"]:
                    hub_data["guilds"][guild_id]["alerts"] = {
                        "channel_id": self.data["hub_alerts"]["channel_id"],
                        "role": self.format_ping(self.data["hub_alerts"]["ping_role"]),
                    }
                    c = self.guild.get_channel(self.data["hub_alerts"]["channel_id"])
                    recap.append(f"• **Hub Alerts:** {c.mention if c else 'Set'}")

                if not any(k in hub_data["guilds"][guild_id] for k in ("news", "patchnotes", "alerts")):
                    del hub_data["guilds"][guild_id]

        except Exception as e:
            logger.error(f"❌ [Configuration] Échec de sauvegarde hub_community.json : {e}")
            failed += ["news", "patchnotes", "hub_alerts"]

        # 2. Calendar (calendrier.json)
        cal_file = self.servers_dir / "calendrier.json"
        try:
            async with json_transaction(
                cal_file,
                {"guilds": {}, "notified": [], "cached_events": []},
                "setup_calendar",
                indent=4,
                ensure_ascii=False,
            ) as cal_data:
                if "guilds" not in cal_data:
                    cal_data["guilds"] = {}
                if guild_id not in cal_data["guilds"]:
                    cal_data["guilds"][guild_id] = {}

                cal_data["guilds"][guild_id]["gge_server"] = self.gge_server
                cal_data["guilds"][guild_id]["langue"] = self.lang
                cal_data["guilds"][guild_id].setdefault("tracked_alliances", [])

                if self.data["calendar"]["disabled"]:
                    cal_data["guilds"][guild_id].pop("channel_id", None)
                    cal_data["guilds"][guild_id].pop("ping_role", None)
                    recap.append(f"• **Calendar:** *{lbl_disabled}*")
                elif self.data["calendar"]["channel_id"]:
                    cal_data["guilds"][guild_id]["channel_id"] = self.data["calendar"]["channel_id"]
                    cal_data["guilds"][guild_id].pop("ping_role", None)
                    c = self.guild.get_channel(self.data["calendar"]["channel_id"])
                    recap.append(f"• **Calendar:** {c.mention if c else 'Set'}")

                if not cal_data["guilds"][guild_id].get("channel_id") and not cal_data["guilds"][guild_id].get(
                    "tracked_alliances"
                ):
                    del cal_data["guilds"][guild_id]

        except Exception as e:
            logger.error(f"❌ [Configuration] Échec de sauvegarde calendrier.json : {e}")
            failed.append("calendar")

        # 3 & 4. Storm Isle & Forts (storm_alerts.json)
        storm_file = self.servers_dir / "storm_alerts.json"
        try:
            async with json_transaction(
                storm_file, {"guilds": {}}, "setup_storm", indent=4, ensure_ascii=False
            ) as storm_data:
                if "guilds" not in storm_data:
                    storm_data["guilds"] = {}

                if not self.data["isle"]["disabled"] or not self.data["forts"]["disabled"]:
                    if guild_id not in storm_data["guilds"]:
                        storm_data["guilds"][guild_id] = {}
                    storm_data["guilds"][guild_id]["gge_server"] = self.gge_server
                    storm_data["guilds"][guild_id]["langue"] = self.lang

                if self.data["isle"]["disabled"]:
                    if guild_id in storm_data["guilds"]:
                        storm_data["guilds"][guild_id].pop("isle_channel_id", None)
                    if self.module_storm_active:
                        recap.append(f"• **Storm Isles:** *{lbl_disabled}*")
                elif self.data["isle"]["channel_id"]:
                    storm_data["guilds"][guild_id]["isle_channel_id"] = self.data["isle"]["channel_id"]
                    storm_data["guilds"][guild_id]["isle_ping_role"] = self.format_ping(self.data["isle"]["ping_role"])
                    storm_data["guilds"][guild_id]["isle_ping_small"] = self.data["isle"]["ping_small"]
                    storm_data["guilds"][guild_id]["isle_ping_big"] = self.data["isle"]["ping_big"]

                    c_isle = self.guild.get_channel(self.data["isle"]["channel_id"])
                    recap.append(f"• **Storm Isles:** {c_isle.mention if c_isle else 'Set'}")

                if self.data["forts"]["disabled"]:
                    if guild_id in storm_data["guilds"]:
                        storm_data["guilds"][guild_id].pop("fort_channel_id", None)
                    if self.module_storm_active:
                        recap.append(f"• **Storm Fortresses:** *{lbl_disabled}*")
                elif self.data["forts"]["channel_id"]:
                    storm_data["guilds"][guild_id]["fort_channel_id"] = self.data["forts"]["channel_id"]
                    storm_data["guilds"][guild_id]["fort_ping_role"] = self.format_ping(self.data["forts"]["ping_role"])
                    storm_data["guilds"][guild_id]["fort_min_level"] = self.data["forts"]["min_level"]

                    c_forts = self.guild.get_channel(self.data["forts"]["channel_id"])
                    recap.append(
                        f"• **Storm Fortresses:** {c_forts.mention if c_forts else 'Set'} (Lvl: `{self.data['forts']['min_level']}+`)"
                    )

                if guild_id in storm_data["guilds"]:
                    if not storm_data["guilds"][guild_id].get("isle_channel_id") and not storm_data["guilds"][guild_id].get(
                        "fort_channel_id"
                    ):
                        del storm_data["guilds"][guild_id]

        except Exception as e:
            logger.error(f"❌ [Configuration] Échec de sauvegarde storm_alerts.json : {e}")
            failed += ["isle", "forts"]

        # 5. Radar (/joueurs/surveillance.json)
        radar_dir = self.servers_dir.parent / "joueurs"
        os.makedirs(radar_dir, exist_ok=True)
        radar_file = radar_dir / "surveillance.json"

        try:
            async with json_transaction(
                radar_file,
                {"players": {}, "alliances": {}, "guild_configs": {}},
                "setup_radar",
                indent=4,
                ensure_ascii=False,
            ) as radar_data:
                radar_data.setdefault("players", {})
                radar_data.setdefault("alliances", {})
                radar_data.setdefault("guild_configs", {})

                if guild_id not in radar_data["guild_configs"]:
                    radar_data["guild_configs"][guild_id] = {}

                radar_data["guild_configs"][guild_id]["serveur"] = self.gge_server
                radar_data["guild_configs"][guild_id]["langue"] = self.lang

                if self.data["radar"]["disabled"]:
                    radar_data["guild_configs"][guild_id].pop("channel_id", None)
                    radar_data["guild_configs"][guild_id].pop("ping_role", None)
                    recap.append(f"• **Radar:** *{lbl_disabled}*")
                elif self.data["radar"]["channel_id"]:
                    radar_data["guild_configs"][guild_id]["channel_id"] = self.data["radar"]["channel_id"]
                    radar_data["guild_configs"][guild_id]["ping_role"] = self.format_ping(self.data["radar"]["ping_role"])

                    c = self.guild.get_channel(self.data["radar"]["channel_id"])
                    recap.append(f"• **Radar:** {c.mention if c else 'Set'}")

                if not radar_data["guild_configs"][guild_id].get("channel_id"):
                    del radar_data["guild_configs"][guild_id]

        except Exception as e:
            logger.error(f"❌ [Configuration] Échec de sauvegarde surveillance.json : {e}")
            failed.append("radar")

        # 6. Offers / Shop (offers_alerts.json)
        alerts_file = self.servers_dir / "offers_alerts.json"
        try:
            async with json_transaction(
                alerts_file, {"guilds": {}}, "setup_offers", indent=4, ensure_ascii=False
            ) as alerts_data:
                if "guilds" not in alerts_data:
                    alerts_data["guilds"] = {}
                if guild_id not in alerts_data["guilds"]:
                    alerts_data["guilds"][guild_id] = {}

                alerts_data["guilds"][guild_id]["gge_server"] = self.gge_server
                alerts_data["guilds"][guild_id]["lang"] = self.lang

                if self.data["shop"]["disabled"]:
                    alerts_data["guilds"][guild_id].pop("channel_id", None)
                    recap.append(f"• **Shop Offers:** *{lbl_disabled}*")
                elif self.data["shop"]["channel_id"]:
                    alerts_data["guilds"][guild_id]["channel_id"] = self.data["shop"]["channel_id"]
                    alerts_data["guilds"][guild_id]["legendary"] = self.data["shop"]["profile"]
                    alerts_data["guilds"][guild_id]["currency"] = self.data["shop"]["currency"]
                    alerts_data["guilds"][guild_id]["categories"] = self.data["shop"]["categories"]
                    alerts_data["guilds"][guild_id]["ping_role"] = self.format_ping(self.data["shop"]["ping_role"])

                    c = self.guild.get_channel(self.data["shop"]["channel_id"])
                    prof_label = "LL 950+" if self.data["shop"]["profile"] == 950 else "Normal (LL 0)"
                    currency = self.data["shop"]["currency"]
                    recap.append(f"• **Shop Offers:** {c.mention if c else 'Set'} (`{prof_label}`, `{currency}`)")

                    offers_cog = self.cog.bot.get_cog("OffersCog")
                    # Only on a change: re-seeding the cache would swallow offers published since the last run.
                    changed = self.data["shop"] != self.original.get("shop")
                    if offers_cog and hasattr(offers_cog, "initialize_silent_cache") and c and changed:
                        obs.spawn(offers_cog.initialize_silent_cache(guild_id, alerts_data["guilds"][guild_id]))

                if not alerts_data["guilds"][guild_id].get("channel_id"):
                    del alerts_data["guilds"][guild_id]

        except Exception as e:
            logger.error(f"❌ [Configuration] Échec de sauvegarde offers_alerts.json : {e}")
            failed.append("shop")

        if not recap:
            recap.append(t(self.lang, "wizard_recap_none", defaut="*No channels were modified.*"))

        if failed:
            recap.append(
                t(
                    self.lang,
                    "wizard_recap_failed",
                    modules=", ".join(t(self.lang, f"wizard_{key}_title", defaut=MODULES[key]) for key in failed),
                    defaut="⚠️ **Not saved:** {modules}. Please run </server-setup:0> again in a moment.",
                )
            )

        embed = discord.Embed(
            title=t(self.lang, "wizard_done_partial_title", defaut="⚠️ Server Configuration Partly Saved")
            if failed
            else t(self.lang, "wizard_done_title", defaut="✅ Server Configuration Saved"),
            description="\n".join(recap),
            color=discord.Color.orange() if failed else discord.Color.green(),
        )
        embed.set_footer(
            text=t(self.lang, "wizard_done_footer", defaut="GGE Assistant • Settings Updated"),
            icon_url=self.cog.bot.user.display_avatar.url,
        )
        await interaction.edit_original_response(content=None, embed=embed, view=None)
        self._announce_changes(interaction)


class ConfigurationCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._emergency_scans = set()

    async def server_autocomplete(self, interaction: discord.Interaction, current: str):
        langue, _ = await get_server_config(interaction)

        lbl_mobile = t(langue, "platform_mobile", defaut="Mobile")
        lbl_pc = t(langue, "platform_pc", defaut="PC")
        lbl_ko = t(langue, "config_unsupported", defaut="Unsupported")
        lbl_unk = t(langue, "config_unknown", defaut="Unknown")

        choix_valides = []
        choix_invalides = []

        config_data = await load_configuration_async()
        servers_info = config_data.get("servers_info", {})

        for srv, data in servers_info.items():
            if current.lower() in srv.lower():
                is_mobile = srv.startswith("E4K_")
                emoji_platform = "📱" if is_mobile else "💻"
                platform_tag = lbl_mobile if is_mobile else lbl_pc

                is_enabled = data.get("enabled", False)

                if is_enabled:
                    full_name = f"{emoji_platform} {srv} ({platform_tag})"[:100]
                    choix_valides.append(app_commands.Choice(name=full_name, value=srv))
                else:
                    full_name = f"🔴 {srv} ({lbl_ko})"[:100]
                    choix_invalides.append(app_commands.Choice(name=full_name, value=srv))

        choix_valides.sort(key=lambda x: x.name)
        choix_invalides.sort(key=lambda x: x.name)

        choix = (choix_valides + choix_invalides)[:25]

        if not choix and current:
            safe_value = current.upper()[:100]
            full_name = f"❓ {safe_value} ({lbl_unk})"[:100]
            choix.append(app_commands.Choice(name=full_name, value=safe_value))

        return choix

    def trigger_emergency_scan(self, serveur_upper: str) -> bool:
        dossier_serveur = BASE_DATA_PATH / "server_scans" / serveur_upper
        scanner = self.bot.get_cog("ScanServeursCog")
        if dossier_serveur.exists() or scanner is None or serveur_upper in self._emergency_scans:
            return False
        self._emergency_scans.add(serveur_upper)

        async def scan_urgence_background(srv):
            flag = BASE_DATA_PATH / "scan.flag"

            def _create_flag():
                flag.touch(exist_ok=True)

            def _remove_flag():
                if flag.exists():
                    flag.unlink()

            await asyncio.to_thread(_create_flag)
            try:
                await scanner.scan_specific_server(srv)
            except Exception as e:
                logger.error(f"❌ [Configuration] Erreur scan urgence : {e}")
            finally:
                self._emergency_scans.discard(srv)
                await asyncio.to_thread(_remove_flag)

        obs.spawn(scan_urgence_background(serveur_upper))
        return True

    @app_commands.command(name="setup", description="Configure your language and your primary GGE server.")
    @app_commands.describe(language="Your primary language", server="Your Goodgame Empire server")
    @app_commands.choices(language=LANG_CHOICES)
    @app_commands.autocomplete(server=server_autocomplete)
    async def c_setup(self, interaction: discord.Interaction, language: app_commands.Choice[str], server: str):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            logger.warning(f"❌ [Configuration] Defer failed on /{interaction.command.name}: {e}")
            return

        config_data = await load_configuration_async()
        servers_info = config_data.get("servers_info", {})
        serveur_upper = server_code(server, servers_info)
        srv_data = servers_info.get(serveur_upper, {})

        is_supported = srv_data.get("enabled", False)

        if not is_supported:
            msg_erreur = t(
                language.value,
                "error_unsupported_server",
                serveur=serveur_upper,
                defaut="{e_error} **Error**: The server `{serveur}` is not supported by the API at the moment.",
            )
            return await interaction.followup.send(msg_erreur)

        user_id = str(interaction.user.id)
        old_profile = await update_user_profile(
            user_id, {"nom_discord": interaction.user.name, "langue": language.value, "gge_server": serveur_upper}
        )
        if old_profile is None:
            msg_err = t(
                language.value,
                "config_err_profile_save",
                defaut="{e_error} Your profile could not be saved right now. Please try again in a few minutes.",
            )
            return await interaction.followup.send(msg_err)
        clear_config_cache()

        obs.record_guild_event(
            "setup",
            guild=interaction.guild,
            user_id=interaction.user.id,
            lang=language.value,
            gge_server=serveur_upper,
            old_value=f"{old_profile.get('langue', '')}/{old_profile.get('gge_server', '')}".strip("/"),
            new_value=f"{language.value}/{serveur_upper}",
        )

        titre = t(language.value, "config_dm_setup_title", defaut="{e_check} Profile Configured")
        desc = t(
            language.value,
            "config_dm_setup_desc",
            defaut="Your personal profile has been successfully configured!\nThe bot will use these settings for you on any Discord server.",
        )

        if self.trigger_emergency_scan(serveur_upper):
            desc += t(
                language.value,
                "config_scan_init",
                srv=serveur_upper,
                defaut="\n\n{e_std_hourglass_not_done} *An initialization scan for {srv} has just been launched in the background. The radar will be available in 1-2 minutes.*",
            )

        embed = discord.Embed(title=titre, description=desc, color=discord.Color.blue())

        lbl_lang = t(language.value, "config_field_lang", defaut="Language")
        lbl_srv = t(language.value, "config_field_server", defaut="GGE Server")

        is_mobile = serveur_upper.startswith("E4K_")
        pastille = "📱" if is_mobile else "💻"

        embed.add_field(name=lbl_lang, value=language.name, inline=False)
        embed.add_field(name=lbl_srv, value=f"{pastille} `{serveur_upper}`", inline=False)

        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="server-setup",
        description="Launch the interactive wizard to configure alerts, channels and notifications.",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        language="Language of this Discord server's alerts (kept from the first setup if empty)",
        server="GGE server followed by this Discord server (kept from the first setup if empty)",
    )
    @app_commands.choices(language=LANG_CHOICES)
    @app_commands.autocomplete(server=server_autocomplete)
    async def server_setup(
        self,
        interaction: discord.Interaction,
        language: app_commands.Choice[str] = None,
        server: str = None,
    ):
        if not interaction.guild:
            return await interaction.response.send_message(
                "❌ This command must be executed within a Discord server.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        servers_info = (await load_configuration_async()).get("servers_info", {})
        new_server = server_code(server, servers_info) if server else None
        if new_server:
            if not servers_info.get(new_server, {}).get("enabled", False):
                langue, _ = await get_server_config(interaction)
                msg_erreur = t(
                    langue,
                    "error_unsupported_server",
                    serveur=new_server,
                    defaut="{e_error} **Error**: The server `{serveur}` is not supported by the API at the moment.",
                )
                return await interaction.followup.send(msg_erreur, ephemeral=True)

        # Saved only in finish_setup: cancelling the wizard must leave the guild unchanged.
        langue, gge_server = await get_guild_config(
            interaction, langue=language.value if language else None, gge_server=new_server, pin=False
        )
        current = await read_current(interaction.guild)
        wizard = ServerSetupWizard(self, interaction, langue, gge_server, servers_info, current)

        await interaction.followup.send(
            embed=wizard.get_current_embed(),
            view=wizard,
            ephemeral=True,
        )

    @app_commands.command(name="server-stop", description="Stop one alert module of this server, or all of them.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(module="Which alerts to stop")
    @app_commands.choices(
        module=[
            app_commands.Choice(name="All alerts", value="all"),
            *(app_commands.Choice(name=name, value=key) for key, name in MODULES.items()),
        ]
    )
    async def server_stop(self, interaction: discord.Interaction, module: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        # No server capability check on purpose: stopping must work even after a module disappears.
        langue, gge_server = await get_guild_config(interaction, pin=False)
        keys = MODULES if module.value == "all" else [module.value]
        failed = []
        stopped = await stop_modules(str(interaction.guild.id), keys, failed)

        for key in stopped:
            obs.record_guild_event(
                MODULE_EVENTS[key][1], guild=interaction.guild, user_id=interaction.user.id, gge_server=gge_server
            )

        if stopped:
            names = "\n".join("• " + t(langue, f"wizard_{key}_title", defaut=MODULES[key]) for key in stopped)
            msg = t(langue, "server_stop_done", modules=names, defaut="{e_check} Alerts stopped:\n{modules}")
        elif not failed:
            msg = t(langue, "server_stop_none", defaut="{e_warning} Nothing to stop: these alerts were not configured.")
        else:
            msg = ""
        if failed:
            names = ", ".join(t(langue, f"wizard_{key}_title", defaut=MODULES[key]) for key in failed)
            msg += "\n" + t(
                langue,
                "server_stop_failed",
                modules=names,
                defaut="{e_warning} Could not be stopped right now, please try again in a moment: {modules}",
            )
        await interaction.followup.send(msg.strip(), ephemeral=True)


async def setup(bot):
    await bot.add_cog(ConfigurationCog(bot))
