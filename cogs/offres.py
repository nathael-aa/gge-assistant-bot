import asyncio
import html
import logging
import os

import discord
from discord.ext import commands, tasks

import observability as obs
from cogs.soutien import count_post
from utils import (
    CONFIG_DIR,
    async_json_dump,
    async_json_load,
    format_num,
    get_api_headers,
    get_file_lock,
    load_json_async,
    save_json_async,
    setup_embed_footer,
    t,
    track_api_outage,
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


def offers_group(prefs: dict) -> tuple[str, int, str]:
    """The store a guild follows, as (gge-server header, legendary level, cache key).

    The catalog differs per game (GGE or E4K) and legendary profile, not per server: one call serves a whole group.
    """
    leg = 950 if prefs.get("legendary", 0) > 0 else 0
    if prefs.get("gge_server", "E4K_FR1").startswith("E4K_"):
        return "E4K_FR1", leg, f"70_{leg}"  # the cache key from before GGE got its own catalog
    return "FR1", leg, f"empire_70_{leg}"


def cat_offers(catalog: dict, cat_key: str, ids: set | None = None) -> list:
    """The offers of one category of a GGE-Tracker catalog, only those of `ids` when given."""
    section = catalog.get(cat_key)
    offers = section.get("data", {}).get("offers", []) if isinstance(section, dict) else []
    return offers if ids is None else [o for o in offers if str(o.get("id")) in ids]


class OffersCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.servers_dir = CONFIG_DIR.parent / "serveurs"
        self.alerts_file = self.servers_dir / "offers_alerts.json"
        self.cache_file = self.servers_dir / "offers_cache.json"
        self.etags: dict[str, str] = {}  # per cache key: GGE-Tracker answers 304 while the catalog is unchanged
        self.api_down: set[str] = set()

    async def cog_load(self):
        os.makedirs(self.servers_dir, exist_ok=True)

        if not self.offers_tracker_task.is_running():
            self.offers_tracker_task.start()

    async def cog_unload(self):
        self.offers_tracker_task.cancel()

    def clean_gge_text(self, text: str) -> str:
        if not text:
            return ""
        cleaned = text.replace("\n", " ").strip()
        cleaned = cleaned.replace("embl?me", "emblème").replace("B?atrice", "Béatrice").replace("?norme", "énorme")
        return html.unescape(cleaned)

    def build_offer_embed(self, offer: dict, category_key: str, langue: str = "en", priced_in: str = "EUR") -> discord.Embed:
        price_raw = offer.get("price", 0)
        curr = offer.get("currencyCode") or priced_in  # null on subscriptions, though priced like the catalog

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
            # GGE-Tracker gives every price in hundredths, JPY and KRW included (1610000 JPY = 16,100 JPY).
            decimals = 0 if curr in ("JPY", "KRW") else 2
            price_str = f"💰 **{price_raw / 100:,.{decimals}f} {curr}**"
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
            count_post(channel, "offers")
            thread = await parent_msg.create_thread(name=f"{cat_emoji} {cat_name} Offers", auto_archive_duration=1440)

            for i in range(0, len(embeds), 10):
                await thread.send(embeds=embeds[i : i + 10])
                await asyncio.sleep(2.0)  # Délai augmenté pour éviter le rate-limit
        except (discord.Forbidden, discord.NotFound):
            raise  # Lost or deleted channel: the delivery loop turns the alerts off
        except Exception as e:
            logger.error(f"❌ [Offers] Erreur création de thread pour l'envoi d'offres (Canal {channel.id}): {e}")

    async def initialize_silent_cache(self, guild_id: str, prefs: dict):
        """Récupère silencieusement les ID des offres actuelles pour ne pas les reposter au premier scan."""
        server, leg, param_key = offers_group(prefs)
        headers = await get_api_headers(custom_server=server)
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

    async def fetch_version(self, server: str, leg: int, locale: str, currency: str) -> tuple[dict, str] | None:
        """(catalog, currency it is priced in) in one language and currency, or None when GGE-Tracker does not give it.

        The currency is EUR while GGE-Tracker has not learned the prices of the one asked for yet.
        """
        url = f"https://api.gge-tracker.com/api/v1/offers?locale={locale}&currency={currency}&level=70&legendaryLevel={leg}"
        try:
            async with self.bot.session.get(url, headers=await get_api_headers(custom_server=server), timeout=10) as r:
                if r.status == 200:
                    return await r.json(), r.headers.get("X-Offers-Currency", currency)
                problem = f"code {r.status}"
        except Exception as e:
            problem = type(e).__name__
        logger.warning(f"⚠️ [Offers] Offres {locale}/{currency} indisponibles ({problem}) : envoi en anglais et en euros.")
        return None

    async def forget_channel(self, channel_id: int) -> list[str]:
        """Drop the offer alerts of a deleted or unreachable channel and return the guilds dropped.

        Never raises: the delivery loop must reach the cache save.
        """
        dead = []
        try:
            async with get_file_lock(self.alerts_file):
                data = await async_json_load(self.alerts_file)  # raises when unreadable: never rewrite the file then
                guilds = data.get("guilds", {})
                # Compared under the lock: a channel set again by /server-setup in the meantime is kept.
                dead = [guild_id for guild_id, prefs in guilds.items() if prefs.get("channel_id") == channel_id]
                for guild_id in dead:
                    del guilds[guild_id]
                if dead:
                    await async_json_dump(self.alerts_file, data)
                    logger.warning(f"🧹 [Offers] Canal {channel_id} retiré : alertes désactivées ({', '.join(dead)}).")
        except Exception as e:
            logger.error(f"❌ [Offers] Retrait du canal {channel_id} impossible : {e}")
            obs.record_error(source="task", scope="offers_forget_channel", exception=e, cog="offers")
            return []  # Nothing was saved: telling the owner the alerts are off would be wrong
        return dead

    async def notify_owner(self, guild_id: str, channel_id: int, langue: str):
        """Tells the guild owner by DM that the offers alerts were turned off. Never raises."""
        try:
            guild = self.bot.get_guild(int(guild_id)) or await self.bot.fetch_guild(int(guild_id))
            owner = self.bot.get_user(guild.owner_id) or await self.bot.fetch_user(guild.owner_id)
            embed = discord.Embed(
                title=t(langue, "hub_err_proprio_title", defaut="⚠️ GGE Assistant Configuration Alert"),
                description=t(
                    langue,
                    "offres_err_proprio_perm",
                    srv_name=guild.name,
                    channel=f"<#{channel_id}>",
                    defaut=f"My shop offers alerts were turned off on **{guild.name}**: I can no longer post in <#{channel_id}>.",
                ),
                color=0xE74C3C,
            )
            await setup_embed_footer(embed, None, langue)
            await owner.send(embed=embed)
            logger.info(f"✉️ [Offers] Alerte de désactivation envoyée au propriétaire {owner.id} pour {guild.name}.")
        except (discord.Forbidden, discord.NotFound):
            logger.warning(f"⚠️ [Offers] Propriétaire du serveur {guild_id} injoignable (MPs fermés ou bot retiré).")
        except Exception as e:
            logger.error(f"❌ [Offers] Impossible d'avertir le propriétaire du serveur {guild_id} : {e}")

    # GGE-Tracker reads the store at most every 30 minutes: asking more often would only get the same catalog.
    @tasks.loop(minutes=30)
    async def offers_tracker_task(self):
        """Scans GGE-Tracker every 30 minutes. Envois espacés pour éviter le rate-limit Discord."""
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

        groups = {}
        for guild_id, prefs in configs.items():
            groups.setdefault(offers_group(prefs), []).append((guild_id, prefs))

        cache_modified = False
        fresh_etags = {}

        for (server, leg_val, param_key), guilds in groups.items():
            url = f"https://api.gge-tracker.com/api/v1/offers?locale=en&currency=EUR&level=70&legendaryLevel={leg_val}"
            headers = await get_api_headers(custom_server=server)
            if param_key in self.etags:
                headers["If-None-Match"] = self.etags[param_key]

            try:
                async with self.bot.session.get(url, headers=headers, timeout=10) as r:
                    if r.status == 304:
                        track_api_outage(self.api_down, param_key, "Offers")
                        continue  # same catalog as the last call: nothing new to post
                    if r.status != 200:
                        track_api_outage(self.api_down, param_key, "Offers", f"Code {r.status} API ({param_key})")
                        continue
                    api_data = await r.json()
                    etag = r.headers.get("ETag")
            except Exception as e:
                track_api_outage(self.api_down, param_key, "Offers", f"Erreur HTTP ({param_key}) : {type(e).__name__}")
                continue
            track_api_outage(self.api_down, param_key, "Offers")

            if param_key not in cache:
                cache[param_key] = {}

            channel_deliveries = {}
            new_by_cat = {}

            for cat_key in CAT_MAPPING.keys():
                offers = cat_offers(api_data, cat_key)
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
                    new_by_cat[cat_key] = new_ids

            if getattr(self.bot, "maintenance_mode", False):
                new_by_cat = {}  # Maintenance: offers are cached as seen, not announced later
            # The offer ids are the same in every language and currency: the other versions are only asked for
            # when there is something new, once per language and currency the guilds of this group use.
            catalogs = {("en", "EUR"): (api_data, "EUR")}
            for guild_id, prefs in guilds:
                # /server-setup keeps the guild entry but drops channel_id when the shop step is disabled.
                c_id = prefs.get("channel_id")
                cats = [cat_key for cat_key in prefs.get("categories", []) if cat_key in new_by_cat]
                if not c_id or not cats:
                    continue
                langue = prefs.get("lang", "en")
                version = (langue, prefs.get("currency", "EUR"))
                if version not in catalogs:
                    catalogs[version] = await self.fetch_version(server, leg_val, *version) or (api_data, "EUR")
                delivery = channel_deliveries.setdefault(
                    c_id, {"categories": {}, "ping_role": prefs.get("ping_role"), "langue": langue}
                )
                for cat_key in cats:
                    ids = new_by_cat[cat_key]
                    catalog, priced_in = catalogs[version]
                    new_offers = cat_offers(catalog, cat_key, ids)
                    if not new_offers:  # the store changed between the two calls: the English euro version then
                        new_offers, priced_in = cat_offers(api_data, cat_key, ids), "EUR"
                    delivery["categories"][cat_key] = [
                        self.build_offer_embed(o, cat_key, langue, priced_in) for o in new_offers
                    ]

            if etag:
                fresh_etags[param_key] = etag

            # Délai entre les envois vers différents salons pour éviter de surcharger l'API Discord
            for channel_id, data in channel_deliveries.items():
                try:
                    channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                    if not channel:
                        continue

                    for cat_key, embeds in data["categories"].items():
                        await self.send_offers_to_channel(channel, embeds, cat_key, data["ping_role"], data["langue"])
                        await asyncio.sleep(2.0)  # Pause entre les catégories d'un même salon

                except (discord.Forbidden, discord.NotFound) as e:
                    if isinstance(e, discord.NotFound) and e.code != 10003:  # 10003 Unknown Channel: deleted for good
                        logger.error(f"❌ [Offers] Impossible d'envoyer les nouvelles offres (Canal {channel_id}): {e}")
                    else:
                        # Like the Hub: a lost channel is turned off and its owner told, instead of failing at every batch.
                        logger.warning(f"⚠️ [Offers] Canal {channel_id} perdu ({e.code}) : désactivation.")
                        for guild_id in await self.forget_channel(channel_id):
                            await self.notify_owner(guild_id, channel_id, data["langue"])
                except Exception as e:
                    logger.error(f"❌ [Offers] Impossible d'envoyer les nouvelles offres (Canal {channel_id}): {e}")

                await asyncio.sleep(5.0)  # 👈 Délai crucial entre chaque serveur

            await asyncio.sleep(2)

        if cache_modified:
            await save_json_async(self.cache_file, cache, ensure_ascii=False)
        self.etags.update(fresh_etags)  # only once saved: a 304 must never skip offers the cache file lacks

    @offers_tracker_task.before_loop
    async def before_tracker(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(OffersCog(bot))
