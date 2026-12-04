import asyncio
import html
import logging
import os

import discord
from discord import app_commands
from discord.ext import commands, tasks

import observability as obs
from emojis import emo
from utils import (
    CONFIG_DIR,
    GuardedView,
    format_num,
    get_api_headers,
    get_guild_config,
    get_server_config,
    load_json_async,
    save_json_async,
    t,
)

logger = logging.getLogger("GGE_Bot")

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

CAT_COLORS = {
    "promos": discord.Color(0x2ECC71),
    "supersale": discord.Color(0xFF4757),
    "eventoffers": discord.Color(0xFF9F43),
    "dailybundles": discord.Color(0x1E90FF),
    "hcbundles": discord.Color(0xFFD700),
    "hardCurrency": discord.Color(0x8E44AD),
    "cashoffers": discord.Color(0xA4B0BD),
    "subscriptions": discord.Color(0x00CEC9),
}


class OffersSetupView(GuardedView):
    def __init__(self, cog, guild_id: str, default_cats: list, alerts_file, base_desc: str, langue: str):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.alerts_file = alerts_file
        self.base_desc = base_desc
        self.langue = langue
        self.selected_cats = default_cats

        options = []
        for key, (emoji, name_en) in CAT_MAPPING.items():
            name_local = t(self.langue, f"offres_cat_{key}", defaut=name_en)
            options.append(
                discord.SelectOption(label=name_local, value=key, emoji=emoji, default=(key in default_cats))
            )

        self.select = discord.ui.Select(
            placeholder=t(self.langue, "offres_select_cat", defaut="Select categories to track..."),
            min_values=1,
            max_values=len(options),
            options=options,
        )
        self.select.callback = self.select_callback
        self.add_item(self.select)

        self.btn_confirm = discord.ui.Button(
            label=t(self.langue, "offres_btn_confirm", defaut="Confirm ✅"), style=discord.ButtonStyle.success
        )
        self.btn_confirm.callback = self.confirm_callback
        self.add_item(self.btn_confirm)

    async def select_callback(self, interaction: discord.Interaction):
        self.selected_cats = self.select.values
        for opt in self.select.options:
            opt.default = opt.value in self.selected_cats
        await interaction.response.edit_message(view=self)

    async def confirm_callback(self, interaction: discord.Interaction):
        data = await load_json_async(self.alerts_file, {"guilds": {}}, "load_offers_alerts")
        if "guilds" not in data:
            data["guilds"] = {}

        if self.guild_id in data["guilds"]:
            data["guilds"][self.guild_id]["categories"] = self.selected_cats
            prefs = data["guilds"][self.guild_id]
            await save_json_async(self.alerts_file, data, ensure_ascii=False)

            e_check = emo("e_check")
            cats_localized = [t(self.langue, f"offres_cat_{v}", defaut=CAT_MAPPING[v][1]) for v in self.selected_cats]
            cats_str = ", ".join(cats_localized)

            # Texte modifié pour indiquer qu'on commence à surveiller (et non plus "Initializing the first scan...")
            success_msg = t(
                self.langue,
                "offres_cat_saved",
                cats=cats_str,
                defaut=f"{e_check} **Categories saved!** Monitoring for future new offers...",
            )

            embed = interaction.message.embeds[0]
            embed.description = f"{self.base_desc}\n\n{success_msg}"
            embed.color = discord.Color.green()

            await interaction.response.edit_message(content=None, embed=embed, view=None)

            # Au lieu d'envoyer les offres, on initialise silencieusement le cache
            channel = interaction.guild.get_channel(prefs["channel_id"])
            if channel:
                asyncio.create_task(self.cog.initialize_silent_cache(self.guild_id, prefs))


class OffersCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.servers_dir = CONFIG_DIR.parent / "serveurs"
        self.alerts_file = self.servers_dir / "offers_alerts.json"
        self.cache_file = self.servers_dir / "offers_cache.json"

    async def cog_load(self):
        os.makedirs(self.servers_dir, exist_ok=True)

        if not self.offers_tracker_task.is_running():
            self.offers_tracker_task.start()

    async def cog_unload(self):
        self.offers_tracker_task.cancel()

    offers_group = app_commands.Group(
        name="offers",
        description="GGE offers and gifts tracker configuration",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @offers_group.command(name="setup", description="Configure automatic alerts for new offers and gifts.")
    @app_commands.describe(
        channel="The channel where alerts will be sent",
        profile="Select the player profile (Legendary or Normal)",
        ping_role="Optional role to ping when new offers arrive",
    )
    @app_commands.choices(
        profile=[
            app_commands.Choice(name="Legendary (Level 70 / LL 950+)", value="legendary"),
            app_commands.Choice(name="Normal (Level 70 / LL 0)", value="normal"),
        ]
    )
    @app_commands.checks.cooldown(1, 300, key=lambda i: i.guild_id)
    async def offers_setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        profile: app_commands.Choice[str],
        ping_role: discord.Role = None,
    ):
        langue, gge_server = await get_guild_config(interaction)
        guild_id = str(interaction.guild.id)

        # Offers are posted in a thread under a parent message: without these rights they would be lost.
        perms = channel.permissions_for(interaction.guild.me)
        if not (
            perms.view_channel
            and perms.send_messages
            and perms.embed_links
            and perms.create_public_threads
            and perms.send_messages_in_threads
        ):
            msg = t(
                langue,
                "hub_setup_perms",
                salon=channel.mention,
                defaut="{e_error} Je dois avoir la permission de voir le salon, d'envoyer des messages, des embeds et de **créer des fils de discussion (threads)** dans {salon}.",
            )
            return await interaction.response.send_message(msg, ephemeral=True)

        legendary_level = 950 if profile.value == "legendary" else 0

        data = await load_json_async(self.alerts_file, {"guilds": {}}, "load_offers_alerts")
        if "guilds" not in data:
            data["guilds"] = {}

        default_cats = data["guilds"].get(guild_id, {}).get("categories", ["promos"])

        ping_val = None
        if ping_role:
            ping_val = "@everyone" if ping_role.is_default() else ping_role.mention

        data["guilds"][guild_id] = {
            "gge_server": gge_server,
            "channel_id": channel.id,
            "lang": langue,
            "legendary": legendary_level,
            "categories": default_cats,
            "ping_role": ping_val,
        }
        await save_json_async(self.alerts_file, data, ensure_ascii=False)

        prof_str = "Lvl 70 | LL 950+" if legendary_level == 950 else "Lvl 70 | LL 0"

        base_desc = t(
            langue,
            "offres_setup_base_desc_opti",
            prof=prof_str,
            channel=channel.mention,
            defaut=f"New offers for profile `{prof_str}` will be sent to {channel.mention} (Prices in EUR).",
        )

        if ping_val:
            base_desc += f"\n🔔 **Ping:** {ping_val}"

        prompt_desc = t(
            langue,
            "offres_setup_prompt",
            defaut="\n\n👇 **Select the categories you want to monitor, then click Confirm:**",
        )

        view = OffersSetupView(self, guild_id, default_cats, self.alerts_file, base_desc, langue)

        embed = discord.Embed(
            title=t(langue, "offres_setup_title", defaut="🛒 Offers Tracker Configuration"),
            description=base_desc + prompt_desc,
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @offers_setup.error
    async def offers_setup_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CommandOnCooldown):
            langue, _ = await get_server_config(interaction)
            msg = t(
                langue,
                "cooldown_msg",
                sec=int(error.retry_after),
                defaut=f"⏳ Please wait **{int(error.retry_after)}s** before using this command again.",
            )
            await interaction.response.send_message(msg, ephemeral=True)

    @offers_group.command(name="stop", description="Disable the offers tracker for this server.")
    async def offers_stop(self, interaction: discord.Interaction):
        langue, _ = await get_server_config(interaction)
        guild_id = str(interaction.guild.id)
        data = await load_json_async(self.alerts_file, {"guilds": {}}, "load_offers_alerts")

        if "guilds" in data and guild_id in data["guilds"]:
            del data["guilds"][guild_id]
            await save_json_async(self.alerts_file, data, ensure_ascii=False)
            msg = t(langue, "offres_stop_success", defaut="🛑 The offers tracker has been disabled on this server.")
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            msg = t(langue, "offres_stop_fail", defaut="⚠️ The tracker was not enabled on this server.")
            await interaction.response.send_message(msg, ephemeral=True)

    def clean_gge_text(self, text: str) -> str:
        if not text:
            return ""
        cleaned = text.replace("\n", " ").strip()
        cleaned = cleaned.replace("embl?me", "emblème").replace("B?atrice", "Béatrice").replace("?norme", "énorme")
        return html.unescape(cleaned)

    def build_offer_embed(self, offer: dict, category_key: str, langue: str = "en") -> discord.Embed:
        price_raw = offer.get("price", 0)
        curr = offer.get("currencyCode", "EUR")

        cat_emoji, cat_name_en = CAT_MAPPING.get(category_key, ("🛒", "New Offer"))
        cat_name = t(langue, f"offres_cat_{category_key}", defaut=cat_name_en)

        name_raw = offer.get("name") or offer.get("title")
        if not name_raw or name_raw.strip() == "":
            name = cat_name
        else:
            name = self.clean_gge_text(name_raw)

        if price_raw == 0 or curr == "GGS-mock":
            color = discord.Color.green()
            if "gift" in name.lower() or "free" in name.lower():
                price_str = None
            else:
                price_str = "🎁 **FREE GIFT!**"
        else:
            price_val = price_raw if curr in ["JPY", "KRW"] else price_raw / 100
            price_str = f"💰 **{price_val:,.2f} {curr}**"
            color = CAT_COLORS.get(category_key, discord.Color.gold())

        embed = discord.Embed(title=f"{cat_emoji} {name}", description=price_str, color=color)

        teaser = offer.get("teaserImg") or offer.get("headerImageUrl")
        if teaser:
            embed.set_thumbnail(url=teaser)

        rewards = offer.get("rewards", [])
        rewards_lines = []
        for r in rewards:
            title_raw = r.get("title", "")
            title = self.clean_gge_text(title_raw)

            if any(
                phrase in title
                for phrase in ["Voici un cadeau", "cadeau de notre part", "Here's a gift", "gift from us"]
            ):
                continue

            qty = r.get("qty", 1)
            details = r.get("details", f"x{format_num(qty)}")
            details = self.clean_gge_text(details)

            if title:
                rewards_lines.append(f"• **{details}** {title}")
            else:
                rewards_lines.append(f"• {details}")

        if rewards_lines:
            chunk = "\n".join(rewards_lines)[:1020]
            embed.add_field(name=t(langue, "offres_content", defaut="Content:"), value=chunk, inline=False)

        footer_text = t(langue, "offres_footer", cat=cat_name, defaut=f"Category: {cat_name} • GGE Assistant")
        embed.set_footer(text=footer_text, icon_url=self.bot.user.display_avatar.url)
        embed.timestamp = discord.utils.utcnow()

        return embed

    async def send_offers_to_channel(
        self, channel: discord.TextChannel, embeds: list, cat_key: str, ping_role_val=None, langue: str = "en"
    ):
        cat_emoji, cat_name_en = CAT_MAPPING.get(cat_key, ("🛒", "Offers"))
        cat_name = t(langue, f"offres_cat_{cat_key}", defaut=cat_name_en)

        msg_text = t(
            langue,
            "offres_thread_msg",
            count=len(embeds),
            cat=cat_name,
            cat_emoji=cat_emoji,
            defaut=f"{cat_emoji} **{len(embeds)} new offers** are available in the **{cat_name}** category!",
        )

        allowed_mentions = discord.AllowedMentions.none()

        if ping_role_val:
            if isinstance(ping_role_val, int) or (isinstance(ping_role_val, str) and ping_role_val.isdigit()):
                role = channel.guild.get_role(int(ping_role_val))
                if str(ping_role_val) == str(channel.guild.id) or (role and role.name in ("@everyone", "@here")):
                    ping_role_val = "@everyone"
                else:
                    ping_role_val = f"<@&{ping_role_val}>"

            msg_text = f"{ping_role_val} {msg_text}"
            if ping_role_val in ["@everyone", "@here"]:
                allowed_mentions = discord.AllowedMentions(everyone=True)
            else:
                allowed_mentions = discord.AllowedMentions(roles=True)

        try:
            parent_msg = await channel.send(
                content=msg_text,
                allowed_mentions=allowed_mentions,
            )
            thread = await parent_msg.create_thread(name=f"{cat_emoji} {cat_name} Offers", auto_archive_duration=1440)

            for i in range(0, len(embeds), 10):
                await thread.send(embeds=embeds[i : i + 10])
                await asyncio.sleep(2.0)  # Délai augmenté pour éviter le rate-limit
        except Exception as e:
            logger.error(f"❌ [Offers] Erreur création de thread pour l'envoi d'offres (Canal {channel.id}): {e}")

    async def initialize_silent_cache(self, guild_id: str, prefs: dict):
        """Récupère silencieusement les ID des offres actuelles pour ne pas les reposter au premier scan."""
        headers = await get_api_headers()
        leg = 950 if prefs.get("legendary", 0) > 0 else 0
        url = f"https://api.gge-tracker.com/api/v1/offers?locale=en&currency=EUR&level=70&legendaryLevel={leg}"

        try:
            async with self.bot.session.get(url, headers=headers, timeout=10) as r:
                if r.status != 200:
                    return
                api_data = await r.json()
        except Exception as e:
            logger.error(f"❌ [Offers] Init silencieuse impossible pour le serveur {guild_id} : {e}")
            return

        cache = await load_json_async(self.cache_file, {}, "load_offers_cache")
        param_key = f"70_{leg}"
        if param_key not in cache:
            cache[param_key] = {}

        cache_modified = False

        for cat_key in prefs.get("categories", []):
            if cat_key not in api_data or not isinstance(api_data[cat_key], dict):
                continue
            offers = api_data[cat_key].get("data", {}).get("offers", [])
            if not offers:
                continue

            current_ids = {str(o["id"]) for o in offers if "id" in o}
            existing_cache = set(cache[param_key].get(cat_key, []))

            new_cache_set = existing_cache | current_ids
            if len(new_cache_set) != len(existing_cache):
                cache[param_key][cat_key] = list(new_cache_set)
                cache_modified = True

        if cache_modified:
            await save_json_async(self.cache_file, cache, ensure_ascii=False)

    @tasks.loop(hours=12)
    async def offers_tracker_task(self):
        """Scans GGE-Tracker every 12 hours. Envois espacés pour éviter le rate-limit Discord."""
        try:
            await self._track_offers()
        except Exception as e:
            # Uncaught, one unexpected error would stop this loop until the next restart.
            logger.error(f"❌ [Offers] Tracker - Erreur inattendue : {e}")
            obs.record_error(source="task", scope="offers_tracker_task", exception=e, cog="offers")

    async def _track_offers(self):
        if not os.path.exists(self.alerts_file):
            return

        raw_configs = await load_json_async(self.alerts_file, {}, "load_offers_alerts")
        configs = raw_configs.get("guilds", {}) if raw_configs else {}

        if not configs:
            return

        cache = await load_json_async(self.cache_file, {}, "load_offers_cache")

        groups = {0: [], 950: []}
        for guild_id, prefs in configs.items():
            leg = 950 if prefs.get("legendary", 0) > 0 else 0
            groups[leg].append((guild_id, prefs))

        headers = await get_api_headers()
        cache_modified = False

        for leg_val, guilds in groups.items():
            if not guilds:
                continue

            url = f"https://api.gge-tracker.com/api/v1/offers?locale=en&currency=EUR&level=70&legendaryLevel={leg_val}"
            param_key = f"70_{leg_val}"

            try:
                async with self.bot.session.get(url, headers=headers, timeout=10) as r:
                    if r.status != 200:
                        continue
                    api_data = await r.json()
            except Exception as e:
                logger.error(f"❌ [Offers] Tracker - Erreur HTTP pour le groupe {param_key} : {e}")
                continue

            if param_key not in cache:
                cache[param_key] = {}

            channel_deliveries = {}

            for cat_key in CAT_MAPPING.keys():
                if cat_key not in api_data or not isinstance(api_data[cat_key], dict):
                    continue

                offers = api_data[cat_key].get("data", {}).get("offers", [])
                if not offers:
                    continue

                current_ids = {str(o["id"]) for o in offers if "id" in o}
                cached_ids = set(cache[param_key].get(cat_key, []))

                if not cached_ids:
                    # Premier passage complet pour ce niveau: on peuple le cache sans rien envoyer
                    cache[param_key][cat_key] = list(current_ids)
                    cache_modified = True
                    continue

                new_ids = current_ids - cached_ids
                if new_ids:
                    cache[param_key][cat_key] = list(current_ids)
                    cache_modified = True

                    new_offers = [o for o in offers if str(o.get("id")) in new_ids]

                    for guild_id, prefs in guilds:
                        if cat_key in prefs.get("categories", []):
                            # /server-setup keeps the guild entry but drops channel_id when the shop step is disabled.
                            c_id = prefs.get("channel_id")
                            if not c_id:
                                continue
                            langue = prefs.get("lang", "en")
                            cat_embeds = [self.build_offer_embed(o, cat_key, langue) for o in new_offers]

                            if c_id not in channel_deliveries:
                                channel_deliveries[c_id] = {
                                    "categories": {},
                                    "ping_role": prefs.get("ping_role"),
                                    "langue": langue,
                                }
                            channel_deliveries[c_id]["categories"][cat_key] = cat_embeds

            if getattr(self.bot, "maintenance_mode", False):
                channel_deliveries = {}  # Maintenance: offers are cached as seen, not announced later
            # Délai entre les envois vers différents salons pour éviter de surcharger l'API Discord
            for channel_id, data in channel_deliveries.items():
                try:
                    channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                    if not channel:
                        continue

                    for cat_key, embeds in data["categories"].items():
                        await self.send_offers_to_channel(channel, embeds, cat_key, data["ping_role"], data["langue"])
                        await asyncio.sleep(2.0)  # Pause entre les catégories d'un même salon

                except discord.Forbidden:
                    pass
                except Exception as e:
                    logger.error(f"❌ [Offers] Impossible d'envoyer les nouvelles offres (Canal {channel_id}): {e}")

                await asyncio.sleep(5.0)  # 👈 Délai crucial entre chaque serveur

            await asyncio.sleep(2)

        if cache_modified:
            await save_json_async(self.cache_file, cache, ensure_ascii=False)

    @offers_tracker_task.before_loop
    async def before_tracker(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(OffersCog(bot))
