import asyncio
import hashlib
import logging
import re
import traceback
from datetime import datetime, timedelta

import discord
from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import commands, tasks

import observability as obs
from utils import (
    SERVEURS_DIR,
    get_guild_config,
    get_server_config,
    load_json_async,
    save_json_async,
    setup_embed_footer,
    t,
)

logger = logging.getLogger("GGE_Bot")

HUB_CONFIG_FILE = SERVEURS_DIR / "hub_community.json"
MAX_ARTICLE_AGE_DAYS = 14


def is_retitled(article_id: str, posted_news: list) -> bool:
    """A pinned page GGS re-titled: the same page ("<url hash>:<title hash>") was already seen under another title."""
    page, sep, _ = article_id.partition(":")
    return bool(sep) and any(p.startswith(page + ":") and p != article_id for p in posted_news)


async def load_hub_config():
    data = await load_json_async(HUB_CONFIG_FILE, {}, "load_hub_config")
    data.setdefault("guilds", {})
    data.setdefault("posted_news", [])
    return data


async def save_hub_config(data):
    try:
        await save_json_async(HUB_CONFIG_FILE, data, ensure_ascii=False)
    except Exception as e:
        logger.error(f"❌ [Hub] Erreur écriture fichier config hub : {e}")


class GGEHubCommunityCog(commands.GroupCog, group_name="hub", group_description="GGE Community Hub News"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.hub_urls = {
            "e4k": "https://communityhub.goodgamestudios.com/newshube4k/",
            "empire": "https://communityhub.goodgamestudios.com/newshubempire/",
        }
        self.changelog_url = "https://communityhub.goodgamestudios.com/2026/05/18/goodgame-empire-changelog/"
        self.headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        self._pending_purge_notifications = {}

    async def cog_load(self):
        if not self.check_hub_news_task.is_running():
            self.check_hub_news_task.start()

    async def cog_unload(self):
        self.check_hub_news_task.cancel()

    async def _handle_permission_purge(
        self, guild_id_str: str, category: str, channel_id: int, channel_name: str, langue: str, channel_obj=None
    ):
        """Enregistre la catégorie en échec pour l'alerte Embed groupée et purge immédiatement la config sur le disque."""
        logger.warning(
            f"⚠️ [Hub] Permissions manquantes ou salon introuvable pour {channel_id} (Guild {guild_id_str}). Purge."
        )
        if not guild_id_str:
            return

        try:
            if guild_id_str not in self._pending_purge_notifications:
                self._pending_purge_notifications[guild_id_str] = {
                    "langue": langue,
                    "channel_obj": channel_obj,
                    "items": {},
                }
            elif channel_obj and not self._pending_purge_notifications[guild_id_str].get("channel_obj"):
                self._pending_purge_notifications[guild_id_str]["channel_obj"] = channel_obj

            self._pending_purge_notifications[guild_id_str]["items"][category] = (channel_id, channel_name)

            # Purge immédiate dans le fichier JSON sur le disque
            data = await load_hub_config()
            if guild_id_str in data.get("guilds", {}):
                if category in data["guilds"][guild_id_str]:
                    data["guilds"][guild_id_str][category] = {}

                if not any(data["guilds"][guild_id_str].get(cat) for cat in ["news", "patchnotes", "alerts"]):
                    del data["guilds"][guild_id_str]

                await save_hub_config(data)
                logger.info(f"🧹 [Hub] Configuration {category} purgée sur le disque pour le serveur {guild_id_str}.")
        except Exception as e:
            logger.error(f"❌ [Hub] Erreur lors de la purge automatique : {e}")

    async def _flush_purge_notifications(self):
        """Envoie un seul Embed récapitulatif au propriétaire de chaque serveur ayant subi une ou plusieurs purges."""
        if not self._pending_purge_notifications:
            return

        notifications = self._pending_purge_notifications.copy()
        self._pending_purge_notifications.clear()

        for guild_id_str, notif_data in notifications.items():
            langue = notif_data["langue"]
            channel_obj = notif_data["channel_obj"]
            items = notif_data["items"]  # {category: (channel_id, channel_name)}

            if not items:
                continue

            try:
                guild = getattr(channel_obj, "guild", None) or self.bot.get_guild(int(guild_id_str))
                if not guild or not getattr(guild, "owner_id", None):
                    try:
                        guild = await self.bot.fetch_guild(int(guild_id_str))
                    except discord.NotFound:
                        # Le bot n'est plus sur ce serveur (Unknown Guild 10004) : on purge tout le serveur !
                        data = await load_hub_config()
                        if guild_id_str in data.get("guilds", {}):
                            del data["guilds"][guild_id_str]
                            await save_hub_config(data)
                        logger.info(
                            f"🧹 [Hub] Serveur {guild_id_str} introuvable (bot retiré). Entrée supprimée de hub_community.json."
                        )
                        continue
                    except discord.Forbidden:
                        logger.warning(f"⚠️ [Hub] Accès refusé (403) lors du fetch du serveur {guild_id_str}.")
                        continue
                    except Exception as e_guild:
                        logger.error(
                            f"❌ [Hub] Impossible de fetch le serveur {guild_id_str} pour avertir le proprio : {e_guild}"
                        )
                        continue

                if guild and getattr(guild, "owner_id", None):
                    try:
                        proprio = self.bot.get_user(guild.owner_id) or await self.bot.fetch_user(guild.owner_id)
                        if proprio:
                            lignes_modules = []
                            for cat, (chan_id, chan_name) in items.items():
                                nom_salon_txt = f" (`#{chan_name}`)" if chan_name and chan_name != str(chan_id) else ""
                                lignes_modules.append(f"• **{cat.upper()}** ➔ <#{chan_id}>{nom_salon_txt}")

                            modules_list_str = "\n".join(lignes_modules)
                            nb_modules = len(items)

                            titre_embed = t(
                                langue,
                                "hub_err_proprio_title",
                                defaut="⚠️ Alerte Configuration GGE Assistant",
                            )
                            desc_embed = t(
                                langue,
                                "hub_err_proprio_perm",
                                srv_name=guild.name,
                                nb=nb_modules,
                                modules_list=modules_list_str,
                                defaut=(
                                    f"Salut !\nMon système d'actualités automatiques GGE vient d'être bloqué sur ton serveur **{guild.name}** suite à un manque de permissions (voir le salon, envoyer des messages, intégrer des liens ou créer des fils de discussion publics).\n\n"
                                    f"📋 **Module(s) désactivé(s) ({nb_modules}/3) :**\n{modules_list_str}\n\n"
                                    f"*Pour éviter de spammer l'API Discord, la réception a été coupée pour ce(s) module(s). Merci de corriger mes permissions et de relancer la commande `/hub setup`.*"
                                ),
                            )

                            embed = discord.Embed(
                                title=titre_embed,
                                description=desc_embed,
                                color=0xE74C3C,
                            )
                            await setup_embed_footer(embed, None, langue)

                            await proprio.send(embed=embed)
                            logger.info(
                                f"✉️ [Hub] Embed d'alerte ({nb_modules} module(s)) envoyé à {proprio.name} ({proprio.id}) pour {guild.name}."
                            )
                        else:
                            logger.warning(
                                f"⚠️ [Hub] Utilisateur propriétaire ({guild.owner_id}) introuvable pour {guild.name}."
                            )
                    except discord.Forbidden:
                        logger.warning(
                            f"⚠️ [Hub] Impossible d'avertir le proprio de {guild.name} ({guild.owner_id}) : MPs fermés."
                        )
                    except Exception as e_dm:
                        logger.error(f"❌ [Hub] Erreur lors de l'envoi du MP au proprio ({guild.owner_id}) : {e_dm}")
                else:
                    logger.warning(
                        f"⚠️ [Hub] Impossible d'identifier le propriétaire du serveur {guild_id_str} (guild={guild})."
                    )
            except Exception as e:
                logger.error(f"❌ [Hub] Erreur lors de l'envoi de la notification de purge pour {guild_id_str} : {e}")

    async def translate_text(self, text: str, target_lang: str) -> str:
        """Traduit un texte dynamiquement en le découpant pour éviter les limites d'URL de Google."""
        if not text or target_lang == "en":
            return text

        url = "https://clients5.google.com/translate_a/t"
        headers_trad = {"User-Agent": "Mozilla/5.0"}

        chunks = []
        current_chunk = ""
        for line in text.split("\n"):
            if len(current_chunk) + len(line) < 1000:
                current_chunk += line + "\n"
            else:
                chunks.append(current_chunk)
                current_chunk = line + "\n"
        if current_chunk:
            chunks.append(current_chunk)

        translated_text = ""
        for chunk in chunks:
            if not chunk.strip():
                translated_text += "\n"
                continue

            params = {"client": "dict-chrome-ex", "sl": "en", "tl": target_lang, "q": chunk}
            try:
                await asyncio.sleep(1)
                r = await self.bot.session.get(url, params=params, headers=headers_trad, timeout=10)
                try:
                    if r.status == 200:
                        data = await r.json()
                        if isinstance(data, list):
                            translated_text += "".join(str(item) for item in data)
                        else:
                            translated_text += str(data)
                    else:
                        translated_text += chunk
                finally:
                    r.close()
            except Exception as e:
                logger.error(f"❌ [Hub] Erreur traduction : {e}")
                translated_text += chunk

        return translated_text

    async def _build_and_send_embed(
        self, article, channel, ping_role, langue, serveur, final_titre, final_resume, final_full_md, guild_id_str=None
    ) -> bool:
        """Méthode utilitaire pour générer l'embed complet et l'envoyer proprement. Retourne False si purgé."""
        if article["type"] == "patchnotes":
            couleur = 0x2ECC71
            titre_prefix = t(langue, "hub_patchnote_prefix", defaut="⚙️ [MISE À JOUR]")
        elif article["type"] == "alerts":
            couleur = 0xE74C3C
            titre_prefix = t(langue, "hub_alerts_prefix", defaut="⚠️ [ALERTE / INFOS]")
        else:
            couleur = 0x3498DB
            titre_prefix = t(langue, "hub_news_prefix", defaut="📰 [ACTUALITÉ]")

        titre_complet = f"{titre_prefix} {final_titre}"
        if len(titre_complet) > 250:
            titre_complet = titre_complet[:247] + "..."

        if final_resume and len(final_resume) > 3000:
            msg_tronque = t(langue, "hub_resume_truncated", defaut="*(...Résumé tronqué car trop long...)*")
            final_resume = final_resume[:3000] + f"...\n\n{msg_tronque}"

        resume_fallback = t(
            langue,
            "hub_news_resume_fallback",
            defaut="Cliquez sur le lien ci-dessous pour découvrir les détails de cette annonce.",
        )
        read_more_text = t(langue, "hub_news_read_more_append", defaut="*(Lisez la suite sur le site complet)*")
        date_label = t(langue, "hub_news_date_label", defaut="Date :")
        date_txt = article["date_discord"] or t(langue, "rad_time_recent", defaut="Récemment")
        link_label = t(langue, "hub_news_link_label", defaut="🔗 Voir l'annonce complète")

        if final_resume:
            if article["type"] == "patchnotes":
                thread_hint = t(
                    langue,
                    "hub_thread_hint",
                    defaut="👇 *Le détail complet de la mise à jour est disponible dans le fil de discussion ci-dessous !*",
                )
                final_resume_texte = f"{final_resume}\n\n{thread_hint}"
            else:
                final_resume_texte = f"{final_resume}\n\n{read_more_text}"
        else:
            final_resume_texte = resume_fallback

        embed = discord.Embed(
            title=titre_complet,
            url=article["url"],
            description=f"**{date_label}** {date_txt}\n\n{final_resume_texte}\n\n[{link_label}]({article['url']})",
            color=couleur,
        )

        if article.get("image"):
            embed.set_image(url=article["image"])

        await setup_embed_footer(embed, None, langue)

        # Sécurisation du format du rôle (au cas où un int soit stocké dans le JSON)
        if isinstance(ping_role, int):
            ping_content = f"<@&{ping_role}>"
        elif isinstance(ping_role, str) and ping_role.strip().isdigit():
            ping_content = f"<@&{ping_role.strip()}>"
        else:
            ping_content = ping_role if ping_role else None

        try:
            message = await channel.send(content=ping_content, embed=embed)

            if article["type"] == "patchnotes" and final_full_md:
                try:
                    thread_name = t(
                        langue,
                        "hub_thread_name",
                        titre=final_titre,
                        defaut=f"📄 Détails : {final_titre}",
                    )
                    thread = await message.create_thread(name=thread_name[:100], auto_archive_duration=1440)

                    chunks_md = []
                    current_chunk = ""

                    for ligne in final_full_md.split("\n"):
                        if len(ligne) > 1900:
                            if current_chunk:
                                chunks_md.append(current_chunk)
                                current_chunk = ""
                            for i in range(0, len(ligne), 1900):
                                chunks_md.append(ligne[i : i + 1900])

                        elif len(current_chunk) + len(ligne) < 1900:
                            current_chunk += ligne + "\n"
                        else:
                            chunks_md.append(current_chunk)
                            current_chunk = ligne + "\n"

                    if current_chunk:
                        chunks_md.append(current_chunk)

                    for chunk in chunks_md:
                        if chunk.strip():
                            await thread.send(chunk)
                except discord.Forbidden:
                    logger.warning(f"⚠️ [Hub] Impossible de créer le thread patchnote dans {channel.id} (Permissions).")
                    raise  # Déclenche la purge et le MP au propriétaire
                except Exception as e:
                    logger.error(f"❌ [Hub] Erreur création thread patchnote : {e}")

            obs.record_alert(
                source="hub_news",
                alert_type=article["type"],
                gge_server=serveur,
                channel="guild",
                recipients=1,
                delivered=1,
                failed=0,
                dm_blocked=0,
            )
            return True

        except (discord.Forbidden, discord.NotFound):
            chan_name = channel.name if getattr(channel, "name", None) else str(channel.id)
            await self._handle_permission_purge(
                guild_id_str=guild_id_str,
                category=article["type"],
                channel_id=channel.id,
                channel_name=chan_name,
                langue=langue,
                channel_obj=channel,
            )
            return False

        except Exception as e:
            logger.error(f"❌ [Hub] Erreur d'envoi annonce HUB : {e}")
            return True

    @app_commands.command(name="setup", description="Configure the channel for GGE announcements")
    @app_commands.choices(
        categorie=[
            app_commands.Choice(name="News (General news, Offers, Teasers)", value="news"),
            app_commands.Choice(name="Patchnotes (Game updates, Changelogs)", value="patchnotes"),
            app_commands.Choice(name="Alerts (Bugs, Delays, Server issues)", value="alerts"),
        ]
    )
    @app_commands.describe(
        categorie="What type of announcement should be sent to this channel?",
        channel="The text channel for news",
        role="Role to ping (Leave empty for no ping)",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def hub_setup(
        self, interaction: discord.Interaction, categorie: str, channel: discord.TextChannel, role: discord.Role = None
    ):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            logger.warning(f"❌ [Hub] Defer failed sur /{interaction.command.name} : {e}")
            return
        langue, serveur = await get_guild_config(interaction)

        bot_permissions = channel.permissions_for(interaction.guild.me)
        if (
            not bot_permissions.view_channel
            or not bot_permissions.send_messages
            or not bot_permissions.embed_links
            or not bot_permissions.create_public_threads
        ):
            msg = t(
                langue,
                "hub_setup_perms",
                salon=channel.mention,
                defaut="{e_error} Je dois avoir la permission de voir le salon, d'envoyer des messages, des embeds et de **créer des fils de discussion (threads)** dans {salon}.",
            )
            return await interaction.followup.send(msg)

        data = await load_hub_config()
        guild_id = str(interaction.guild_id)

        if guild_id not in data["guilds"]:
            data["guilds"][guild_id] = {
                "news": {},
                "patchnotes": {},
                "alerts": {},
                "langue": langue,
                "gge_server": serveur,
            }
        elif "alerts" not in data["guilds"][guild_id]:
            data["guilds"][guild_id]["alerts"] = {}

        if role:
            ping_format = role.mention
        else:
            ping_format = ""

        data["guilds"][guild_id][categorie] = {"channel_id": channel.id, "role": ping_format}
        await save_hub_config(data)

        obs.record_guild_event(
            f"hub_setup_{categorie}",
            guild=interaction.guild,
            user_id=interaction.user.id,
            gge_server=serveur,
            new_value=f"channel:{channel.id}",
        )

        msg = t(
            langue,
            "hub_setup_success",
            categorie=categorie.upper(),
            salon=channel.mention,
            defaut="{e_check} **Configuration validée !** Les annonces de type `{categorie}` seront publiées dans {salon}.",
        )

        if ping_format:
            msg_ping = t(langue, "hub_setup_ping", role=ping_format, defaut="\nLe rôle {role} sera mentionné.")
            msg += msg_ping

        await interaction.followup.send(msg)

        try:
            articles = await self.fetch_latest_news()

            guild_game = "e4k" if serveur.startswith("E4K_") else "empire"

            cat_articles = [a for a in articles if a["type"] == categorie and a["game"] in [guild_game, "both"]]

            if cat_articles:
                latest_article = cat_articles[-1]
                texte_resume = latest_article.get("resume_content", "")

                if not texte_resume and latest_article["type"] in ["news", "alerts"]:
                    try:
                        r = await self.bot.session.get(latest_article["url"], headers=self.headers, timeout=10)
                        try:
                            if r.status == 200:
                                html_article = await r.text()

                                if not latest_article.get("image"):
                                    match_img = re.search(r'"featuredImage":"([^"]+)"', html_article)
                                    if match_img:
                                        latest_article["image"] = match_img.group(1).replace("\\/", "/")
                                    else:
                                        match_poster = re.search(r'<video[^>]+poster="([^"]+)"', html_article)
                                        if match_poster:
                                            latest_article["image"] = match_poster.group(1)

                                soup_art = await asyncio.to_thread(BeautifulSoup, html_article, "html.parser")
                                content_div = soup_art.find("div", class_="elementor-widget-theme-post-content")
                                if content_div:
                                    for header in content_div.find_all(["h1", "h2", "h3"]):
                                        header.decompose()
                                    texte_complet = content_div.get_text(separator=" ", strip=True)
                                    texte_resume = (
                                        texte_complet[:400] + "..." if len(texte_complet) > 400 else texte_complet
                                    )
                        finally:
                            r.close()
                    except Exception as e:
                        logger.error(f"❌ [Hub] Setup fetch error: {e}")

                if latest_article["type"] == "patchnotes":
                    final_titre = latest_article["title"]
                else:
                    final_titre = await self.translate_text(latest_article["title"], langue)

                final_resume = await self.translate_text(texte_resume, langue) if texte_resume else ""
                final_full_md = (
                    await self.translate_text(latest_article.get("full_content", ""), langue)
                    if latest_article.get("full_content")
                    else ""
                )

                await self._build_and_send_embed(
                    article=latest_article,
                    channel=channel,
                    ping_role=ping_format,
                    langue=langue,
                    serveur=serveur,
                    final_titre=final_titre,
                    final_resume=final_resume,
                    final_full_md=final_full_md,
                    guild_id_str=guild_id,
                )
                await self._flush_purge_notifications()
        except Exception as e:
            logger.error(f"❌ [Hub] Erreur lors de l'envoi de bienvenue : {e}")

    @app_commands.command(name="stop", description="Disable specific Hub announcements for this server")
    @app_commands.choices(
        categorie=[
            app_commands.Choice(name="News (General news)", value="news"),
            app_commands.Choice(name="Patchnotes (Game updates)", value="patchnotes"),
            app_commands.Choice(name="Alerts (Bugs, Delays, Server issues)", value="alerts"),
        ]
    )
    @app_commands.describe(categorie="Which type of announcement do you want to disable?")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def hub_stop(self, interaction: discord.Interaction, categorie: str):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            logger.warning(f"❌ [Hub] Defer failed sur /{interaction.command.name} : {e}")
            return
        langue, serveur = await get_server_config(interaction)

        data = await load_hub_config()
        guild_id = str(interaction.guild_id)

        if guild_id in data["guilds"] and data["guilds"][guild_id].get(categorie):
            data["guilds"][guild_id][categorie] = {}

            if (
                not data["guilds"][guild_id].get("news")
                and not data["guilds"][guild_id].get("patchnotes")
                and not data["guilds"][guild_id].get("alerts")
            ):
                del data["guilds"][guild_id]

            await save_hub_config(data)

            obs.record_guild_event(
                f"hub_stop_{categorie}", guild=interaction.guild, user_id=interaction.user.id, gge_server=serveur
            )

            msg = t(
                langue,
                "hub_stop_success",
                categorie=categorie.upper(),
                defaut="{e_check} Les actualités de type `{categorie}` ont été désactivées pour ce serveur.",
            )
            await interaction.followup.send(msg)
        else:
            msg_fail = t(
                langue,
                "hub_stop_fail",
                categorie=categorie.upper(),
                defaut="{e_warning} Les actualités de type `{categorie}` n'étaient pas configurées sur ce serveur.",
            )
            await interaction.followup.send(msg_fail)

    async def fetch_latest_news(self):
        """Scrape les Hubs, crée le résumé propre ET extrait la version Markdown complète pour le fil Discord."""
        articles = []

        for game_type, url in self.hub_urls.items():
            try:
                r = await self.bot.session.get(url, headers=self.headers, timeout=15)
                try:
                    if r.status == 200:
                        html_content = await r.text()
                        soup = await asyncio.to_thread(BeautifulSoup, html_content, "html.parser")

                        for heading in soup.find_all(["h1", "h2"]):
                            if "e-heading-base" in heading.get("class", []):
                                parent = heading.find_parent("div", class_="elementor-element")
                                if parent:
                                    # On parcourt tous les liens du parent pour ignorer les liens wp-admin laissés par erreur par GGS
                                    url_article = None
                                    match = None
                                    for a_tag in parent.find_all("a", href=True):
                                        m = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", a_tag["href"])
                                        if m and "wp-admin" not in a_tag["href"]:
                                            url_article = a_tag["href"].split("?")[0].rstrip("/")
                                            match = m
                                            break

                                    if url_article and match:
                                        if url_article == self.changelog_url.rstrip("/"):
                                            continue

                                        existing = next((a for a in articles if a["url"] == url_article), None)
                                        if existing:
                                            if existing["game"] != game_type:
                                                existing["game"] = "both"
                                            continue

                                        title = heading.get_text(strip=True)
                                        title = re.sub(
                                            r"(?i)\[TODO\]\s*(Missing Text|Texte manquant|Fehlender Text)?\s*",
                                            "",
                                            title,
                                        ).strip()

                                        date_obj = datetime(
                                            int(match.group(1)), int(match.group(2)), int(match.group(3))
                                        )
                                        discord_date = f"<t:{int(date_obj.timestamp())}:D>"

                                        # Image d'arrière-plan éventuelle sur la bannière
                                        banner_img = None
                                        style_bg = parent.get("data-settings", "")
                                        m_bg = re.search(r'"url":"([^"]+)"', style_bg)
                                        if m_bg:
                                            banner_img = m_bg.group(1).replace("\\/", "/")

                                        article_id = hashlib.md5(url_article.encode()).hexdigest()

                                        articles.append(
                                            {
                                                "id": article_id,
                                                "title": title,
                                                "url": url_article,
                                                "date_discord": discord_date,
                                                "date_obj": date_obj,
                                                "image": banner_img,
                                                "type": "news",
                                                "resume_content": "",
                                                "game": game_type,
                                            }
                                        )

                        for post in soup.find_all("article", class_="elementor-grid-item"):
                            title_elem = post.find(["h1", "h2", "h3"], class_="elementor-post__title")
                            if not title_elem:
                                continue

                            link_elem = title_elem.find("a", href=True)
                            if not link_elem:
                                continue

                            url_article = link_elem["href"].split("?")[0].rstrip("/")

                            if url_article == self.changelog_url.rstrip("/") or "wp-admin" in url_article:
                                continue

                            existing = next((a for a in articles if a["url"] == url_article), None)
                            if existing:
                                if existing["game"] != game_type:
                                    existing["game"] = "both"

                                img_elem = post.find("img")
                                img_url = img_elem["src"].split("?")[0] if img_elem else None
                                if img_url and not existing["image"]:
                                    existing["image"] = img_url
                                continue

                            title = title_elem.get_text(strip=True)
                            title = re.sub(
                                r"(?i)\[TODO\]\s*(Missing Text|Texte manquant|Fehlender Text)?\s*", "", title
                            ).strip()

                            date_elem = post.find("span", class_="elementor-post-date")
                            date_str = date_elem.get_text(strip=True) if date_elem else ""

                            date_obj = None
                            for fmt in ("%d %B %Y", "%d.%m.%Y", "%B %d, %Y", "%Y-%m-%d"):
                                try:
                                    clean_date_str = date_str.replace(".", "").strip()
                                    date_obj = datetime.strptime(clean_date_str, fmt)
                                    break
                                except ValueError:
                                    continue

                            if not date_obj:
                                match = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url_article)
                                if match:
                                    date_obj = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))

                            if not date_obj:
                                date_obj = datetime.now()
                                discord_date = date_str  # Empty: each guild shows "Recently" in its own language.
                            else:
                                discord_date = f"<t:{int(date_obj.timestamp())}:D>"

                            img_elem = post.find("img")
                            img_url = img_elem["src"].split("?")[0] if img_elem else None

                            classes = " ".join(post.get("class", [])).lower()
                            is_alert = "alert" in classes or "alert" in url_article.lower()
                            article_type = "alerts" if is_alert else "news"

                            article_id = hashlib.md5(url_article.encode()).hexdigest()
                            # GGS reuses some pinned pages (e.g. /2026/04/27/upcoming-update/) and only edits the
                            # title: for an undated post with an old URL date, the title is part of its identity.
                            if not date_str and date_obj < datetime.now() - timedelta(days=MAX_ARTICLE_AGE_DAYS):
                                article_id += ":" + hashlib.md5(title.encode()).hexdigest()[:8]
                                discord_date = ""

                            articles.append(
                                {
                                    "id": article_id,
                                    "title": title,
                                    "url": url_article,
                                    "date_discord": discord_date,
                                    "date_obj": date_obj,
                                    "image": img_url,
                                    "type": article_type,
                                    "resume_content": "",
                                    "game": game_type,
                                }
                            )
                finally:
                    r.close()
            except Exception as e:
                logger.error(f"❌ [Hub] Erreur de parsing HTML ({game_type}) : {e}")

        try:
            r2 = await self.bot.session.get(self.changelog_url, headers=self.headers, timeout=15)
            try:
                if r2.status == 200:
                    html_changelog = await r2.text()
                    soup_cl = await asyncio.to_thread(BeautifulSoup, html_changelog, "html.parser")

                    for details in soup_cl.find_all("details", class_="e-n-accordion-item"):
                        title_elem = details.find("div", class_="e-n-accordion-item-title-text")
                        if not title_elem:
                            continue

                        date_str = title_elem.get_text(strip=True)
                        try:
                            date_obj = datetime.strptime(date_str, "%d.%m.%Y")
                            discord_date = f"<t:{int(date_obj.timestamp())}:D>"
                        except Exception:
                            date_obj = datetime.min
                            discord_date = date_str

                        content_div = details.find("div", role="region")
                        texte_resume, texte_full_md = "", ""

                        if content_div:
                            for br in content_div.find_all("br"):
                                br.replace_with("\n")
                            for li in content_div.find_all("li"):
                                li.insert(0, "\n")
                            for strong in content_div.find_all(["b", "strong"]):
                                strong.insert(0, "**")
                                strong.append("**")

                            texte_brut = content_div.get_text(separator="\n", strip=True)

                            lignes_resume = []
                            lignes_full = []
                            in_bug_section = False
                            bug_count = 0

                            for ligne in texte_brut.split("\n"):
                                ligne = ligne.strip()
                                ligne = ligne.replace("****", "")

                                if not ligne:
                                    continue

                                if (
                                    ligne.startswith("- ")
                                    or ligne.startswith("– ")
                                    or ligne.startswith("— ")
                                    or ligne.startswith("• ")
                                ):
                                    ligne = f"- {ligne[2:].strip()}"
                                elif (
                                    ligne.startswith("-")
                                    or ligne.startswith("–")
                                    or ligne.startswith("—")
                                    or ligne.startswith("•")
                                ):
                                    ligne = f"- {ligne[1:].strip()}"

                                is_header = ligne.startswith("**") or (
                                    len(ligne) < 40 and not ligne.endswith(".") and not ligne.startswith("-")
                                )

                                if is_header:
                                    clean_header = ligne.replace("**", "").strip()
                                    if not clean_header:
                                        continue

                                    if in_bug_section and bug_count > 0:
                                        lignes_resume.append(f"- {bug_count} bug fixes and optimizations.")
                                        bug_count = 0

                                    if (
                                        "bug" in clean_header.lower()
                                        or "fix" in clean_header.lower()
                                        or "correction" in clean_header.lower()
                                    ):
                                        in_bug_section = True
                                    else:
                                        in_bug_section = False

                                    if lignes_full:
                                        lignes_full.append("")
                                    lignes_full.append(f"**{clean_header}**")

                                    if lignes_resume:
                                        lignes_resume.append("")
                                    lignes_resume.append(f"**{clean_header}**")
                                else:
                                    lignes_full.append(ligne)
                                    if in_bug_section:
                                        bug_count += 1
                                    else:
                                        first_sentence = ligne.split(". ")[0]
                                        if len(first_sentence) > 90:
                                            short_text = first_sentence[:90]
                                            if " " in short_text:
                                                short_text = short_text.rsplit(" ", 1)[0]
                                            lignes_resume.append(f"- {short_text}...")
                                        else:
                                            lignes_resume.append(
                                                f"- {first_sentence}{'.' if not first_sentence.endswith('.') else ''}"
                                            )

                            if in_bug_section and bug_count > 0:
                                lignes_resume.append(f"- {bug_count} bug fixes and optimizations.")

                            texte_full_md = "\n".join(lignes_full).strip()
                            texte_resume = "\n".join(lignes_resume).strip()

                        article_id = hashlib.md5(f"patchnote_{date_str}".encode()).hexdigest()

                        articles.append(
                            {
                                "id": article_id,
                                "title": f"Update {date_str}",
                                "url": self.changelog_url,
                                "date_discord": discord_date,
                                "date_obj": date_obj,
                                "image": None,
                                "type": "patchnotes",
                                "resume_content": texte_resume,
                                "full_content": texte_full_md,
                                "game": "both",
                            }
                        )
            finally:
                r2.close()
        except Exception as e:
            logger.error(f"❌ [Hub] Erreur de parsing HTML Patchnotes : {e}")

        articles.sort(key=lambda x: x["date_obj"])
        return articles

    @tasks.loop(minutes=15)
    async def check_hub_news_task(self):
        # Maintenance: news are held, not lost; the anti-spam shield caps the catch-up at resume
        if not getattr(self.bot, "maintenance_mode", False):
            await self.check_hub_news_logic()

    async def check_hub_news_logic(self):
        """Logique d'envoi et traduction."""
        obs.set_task_name("check_hub_news_task")
        self._pending_purge_notifications.clear()

        try:
            nouveaux_articles = await self.fetch_latest_news()
            if not nouveaux_articles:
                return

            data = await load_hub_config()
            # Nettoyage des doublons éventuels tout en préservant l'ordre
            posted_news = list(dict.fromkeys(data.get("posted_news", [])))
            guilds_config = data.get("guilds", {})

            if not guilds_config:
                return

            date_limite_recente = datetime.now() - timedelta(days=MAX_ARTICLE_AGE_DAYS)
            needs_silent_save = False

            # ==========================================
            # 🛡️ GESTION DU DÉMARRAGE ET BOUCLIER ANTI-SPAM
            # ==========================================
            if not posted_news:
                logger.info(
                    "📡 [Hub] Initialisation. Mémorisation de l'historique et envoi du dernier article de chaque catégorie."
                )

                derniers_par_type = {}
                for art in nouveaux_articles:
                    derniers_par_type[art["type"]] = art

                ids_a_garder = {art["id"] for art in derniers_par_type.values()}

                for art in nouveaux_articles:
                    if art["id"] not in ids_a_garder:
                        posted_news.append(art["id"])

                data["posted_news"] = posted_news[-500:]
                await save_hub_config(data)

                articles_a_publier = sorted(derniers_par_type.values(), key=lambda x: x["date_obj"])
            else:
                articles_non_vus = [art for art in nouveaux_articles if art["id"] not in posted_news]
                articles_a_publier = []

                # Filtre anti-archéologie : tout article vieux de plus de 14 jours qui remonte en page 1
                # est silencieusement enregistré dans posted_news sans être envoyé aux serveurs.
                for art in articles_non_vus:
                    if art["date_obj"] < date_limite_recente and not is_retitled(art["id"], posted_news):
                        logger.info(
                            f"⏭️ [Hub] Article ancien ignoré et mémorisé ({art['title']} - {art['date_obj'].strftime('%Y-%m-%d')})."
                        )
                        posted_news.append(art["id"])
                        needs_silent_save = True
                    else:
                        articles_a_publier.append(art)

                if len(articles_a_publier) > 6:
                    logger.warning(
                        f"🛡️ [Hub] Bouclier activé ({len(articles_a_publier)} articles détectés). Envoi uniquement du dernier de chaque catégorie."
                    )

                    derniers_par_type = {}
                    for art in articles_a_publier:
                        derniers_par_type[art["type"]] = art

                    ids_a_garder = {art["id"] for art in derniers_par_type.values()}

                    for art in articles_a_publier:
                        if art["id"] not in ids_a_garder:
                            posted_news.append(art["id"])
                            needs_silent_save = True

                    articles_a_publier = sorted(derniers_par_type.values(), key=lambda x: x["date_obj"])

            if articles_a_publier:
                langues_cibles = set(config.get("langue", "fr") for config in guilds_config.values())

                for article in articles_a_publier:
                    texte_resume = article.get("resume_content", "")

                    if not texte_resume and article["type"] in ["news", "alerts"]:
                        try:
                            r = await self.bot.session.get(article["url"], headers=self.headers, timeout=10)
                            try:
                                if r.status == 200:
                                    html_article = await r.text()

                                    if not article.get("image"):
                                        match_img = re.search(r'"featuredImage":"([^"]+)"', html_article)
                                        if match_img:
                                            article["image"] = match_img.group(1).replace("\\/", "/")
                                        else:
                                            match_poster = re.search(r'<video[^>]+poster="([^"]+)"', html_article)
                                            if match_poster:
                                                article["image"] = match_poster.group(1)

                                    soup_art = await asyncio.to_thread(BeautifulSoup, html_article, "html.parser")
                                    content_div = soup_art.find("div", class_="elementor-widget-theme-post-content")
                                    if content_div:
                                        for header in content_div.find_all(["h1", "h2", "h3"]):
                                            header.decompose()
                                        texte_complet = content_div.get_text(separator=" ", strip=True)

                                        texte_complet = (
                                            texte_complet.replace("[TODO] Missing text", "")
                                            .replace("[TODO] Texte manquant", "")
                                            .strip()
                                        )

                                        if len(texte_complet) > 400:
                                            texte_resume = texte_complet[:400] + "..."
                                        else:
                                            texte_resume = texte_complet
                            finally:
                                r.close()
                        except Exception as e:
                            logger.error(f"❌ [Hub] Impossible de lire le contenu de {article['url']} : {e}")

                    traductions = {}
                    for lang in langues_cibles:
                        if article["type"] == "patchnotes":
                            trad_titre = article["title"]
                        else:
                            trad_titre = await self.translate_text(article["title"], lang)

                        trad_resume = await self.translate_text(texte_resume, lang) if texte_resume else ""
                        trad_full = (
                            await self.translate_text(article.get("full_content", ""), lang)
                            if article.get("full_content")
                            else ""
                        )
                        traductions[lang] = {"title": trad_titre, "resume": trad_resume, "full": trad_full}

                    for guild_id_str, config in list(guilds_config.items()):
                        cat_config = config.get(article["type"], {})
                        channel_id = cat_config.get("channel_id")

                        if not channel_id:
                            continue

                        serveur_cible = config.get("gge_server", "E4K_FR1")
                        guild_game = "e4k" if serveur_cible.startswith("E4K_") else "empire"

                        if article["game"] not in [guild_game, "both"]:
                            continue

                        ping_role = cat_config.get("role", "")
                        langue = config.get("langue", "fr")

                        final_titre = traductions.get(langue, {}).get("title", article["title"])
                        final_resume = traductions.get(langue, {}).get("resume", "")
                        final_full_md = traductions.get(langue, {}).get("full", "")

                        def clean_md(texte):
                            if not texte:
                                return ""
                            texte = texte.replace("- -", "-").replace("- •", "-").replace("•", "-").replace("-  -", "-")
                            texte = re.sub(r"^[0-9]+\.\s*\*\*", "**", texte, flags=re.MULTILINE)
                            texte = texte.replace(".- ", ".\n")
                            return texte.strip()

                        final_resume = clean_md(final_resume)
                        final_full_md = clean_md(final_full_md)

                        channel = self.bot.get_channel(channel_id)
                        if not channel:
                            try:
                                channel = await self.bot.fetch_channel(channel_id)
                            except (discord.Forbidden, discord.NotFound):
                                await self._handle_permission_purge(
                                    guild_id_str=guild_id_str,
                                    category=article["type"],
                                    channel_id=channel_id,
                                    channel_name=str(channel_id),
                                    langue=langue,
                                    channel_obj=None,
                                )
                                config[article["type"]] = {}
                                continue
                            except Exception:
                                continue

                        sent_ok = await self._build_and_send_embed(
                            article=article,
                            channel=channel,
                            ping_role=ping_role,
                            langue=langue,
                            serveur=serveur_cible,
                            final_titre=final_titre,
                            final_resume=final_resume,
                            final_full_md=final_full_md,
                            guild_id_str=guild_id_str,
                        )
                        if not sent_ok:
                            # Si le salon vient d'être purgé, on vide aussi la config en mémoire
                            # pour ne pas réessayer sur un 2e article lors du même scan
                            config[article["type"]] = {}

                    posted_news.append(article["id"])

                # Envoi groupé des Embeds d'alerte aux propriétaires concernés
                await self._flush_purge_notifications()

                # Rechargement depuis le disque avant de sauvegarder posted_news pour conserver les purges
                data = await load_hub_config()
                data["posted_news"] = list(dict.fromkeys(posted_news))[-500:]
                await save_hub_config(data)
                logger.info(f"📰 [Hub] {len(articles_a_publier)} actualités envoyées et traduites.")

            elif needs_silent_save:
                data = await load_hub_config()
                data["posted_news"] = list(dict.fromkeys(posted_news))[-500:]
                await save_hub_config(data)

        except Exception as e:
            logger.error(f"❌ [Hub] CRASH FATAL : {traceback.format_exc()}")
            obs.record_error(source="task", scope="check_hub_news_task", exception=e, cog="hub")

    @check_hub_news_task.before_loop
    async def before_check_hub_news_task(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(GGEHubCommunityCog(bot))
