import asyncio
import io
import logging
import os
import re

import discord
from discord.ext import commands

from emojis import DICT_EMOJIS, EMOJI_ALIASES, emo, local_emoji_files, sync_and_load_emojis
from utils import BASE_DIR, LOCALES_DIR, async_json_load

logger = logging.getLogger("GGE_Bot")

T_KEY_REGEX = re.compile(r'\bt\s*\(\s*[^,]+,\s*["\']([a-zA-Z0-9_]+)["\']')
EXCLUDE_DIRS = (".git", "__pycache__", "venv", ".venv", "logs", "data")

DYNAMIC_KEYS = {f"month_{i:02d}" for i in range(1, 13)} | {
    "cal_ev_nomad",
    "cal_ev_samurai",
    "cal_ev_bloodcrow",
    "cal_ev_realms",
    "cal_ev_storm",
    "cal_ev_berimond",
    "cal_ev_bladecoast",
    "cal_ev_rift",
    "cal_ev_tournament",
    "cal_ev_horizon",
    "cal_ev_outer",
    "cal_ev_patronage",
    "cal_ev_nobility",
    "offres_cat_cashoffers",
    "offres_cat_dailybundles",
    "offres_cat_eventoffers",
    "offres_cat_hardCurrency",
    "offres_cat_hcbundles",
    "offres_cat_promos",
    "offres_cat_subscriptions",
    "offres_cat_supersale",
}


class AdminI18n(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="i18n_check", aliases=["check_i18n", "missing_keys"], hidden=True)
    async def i18n_check(self, ctx):
        """[CACHÉE] !i18n_check : Vérifie en lecture seule les clés manquantes dans en.json et les traductions."""

        def _scan_used_keys() -> set[str]:
            found = set()
            for root, dirs, files in os.walk(BASE_DIR):
                dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
                for file in files:
                    if file.endswith(".py"):
                        with open(os.path.join(root, file), encoding="utf-8") as f:
                            found.update(T_KEY_REGEX.findall(f.read()))
            return found

        try:
            used_keys = (await asyncio.to_thread(_scan_used_keys)) | DYNAMIC_KEYS
            locales_data = {
                fichier.stem: await async_json_load(fichier) for fichier in sorted(LOCALES_DIR.glob("*.json"))
            }
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur lors du check i18n : {e}")
            return await ctx.send("❌ Erreur lors de la lecture du code ou des fichiers JSON.")

        en_data = locales_data.get("en")
        if en_data is None:
            return await ctx.send("❌ Fichier source `locales/en.json` introuvable.")

        en_keys = set(en_data.keys())
        missing_in_en = sorted(used_keys - en_keys)
        orphan_in_en = sorted(en_keys - used_keys)

        missing_by_lang: dict[str, list[str]] = {}
        for lang, data in locales_data.items():
            if lang == "en":
                continue
            missing = sorted(k for k in en_keys if not isinstance(data.get(k), str) or not data[k].strip())
            if missing:
                missing_by_lang[lang] = missing

        if not missing_in_en and not missing_by_lang:
            msg = f"✅ **Tout est à jour !** Aucune clé manquante sur `{len(en_keys)}` clés (`{', '.join(locales_data.keys())}`)."
            if orphan_in_en:
                msg += f"\nℹ️ `{len(orphan_in_en)}` clé(s) présente(s) dans `en.json` mais non détectée(s) dans le code."
            return await ctx.send(msg)

        embed = discord.Embed(title="🔍 Rapport i18n (lecture seule)", color=discord.Color.orange())
        report_lines = []

        if missing_in_en:
            preview = ", ".join(f"`{k}`" for k in missing_in_en[:10])
            if len(missing_in_en) > 10:
                preview += f" *(+{len(missing_in_en) - 10})*"
            embed.add_field(
                name=f"❌ Manquantes dans en.json ({len(missing_in_en)})",
                value=preview,
                inline=False,
            )
            report_lines.append(f"=== MANQUANTES DANS en.json ({len(missing_in_en)}) ===")
            report_lines.extend(missing_in_en)
            report_lines.append("")

        for lang, keys in missing_by_lang.items():
            pct = (len(en_keys) - len(keys)) / len(en_keys) * 100 if en_keys else 100.0
            preview = ", ".join(f"`{k}`" for k in keys[:10])
            if len(keys) > 10:
                preview += f" *(+{len(keys) - 10})*"
            embed.add_field(
                name=f"⚠️ {lang.upper()} — {len(keys)} clé(s) à traduire ({pct:.1f}%)",
                value=preview,
                inline=False,
            )
            report_lines.append(f"=== MANQUANTES DANS {lang}.json ({len(keys)}) ===")
            report_lines.extend(keys)
            report_lines.append("")

        if orphan_in_en:
            embed.set_footer(text=f"ℹ️ {len(orphan_in_en)} clé(s) orpheline(s) dans en.json (voir fichier joint).")
            report_lines.append(f"=== ORPHELINES DANS en.json ({len(orphan_in_en)}) ===")
            report_lines.extend(orphan_in_en)

        discord_file = discord.File(
            fp=io.BytesIO("\n".join(report_lines).encode("utf-8")),
            filename="i18n_missing_keys.txt",
        )
        await ctx.send(embed=embed, file=discord_file)

    @commands.command(name="check_emojis", hidden=True)
    async def check_emojis(self, ctx):
        """[CACHÉE] !check_emojis : compare assets/emojis, l'application Discord et les émojis chargés."""
        local = {p.stem.lower() for p in await asyncio.to_thread(local_emoji_files)}
        try:
            app = await self.bot.fetch_application_emojis()
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur check_emojis : {e}")
            return await ctx.send("❌ Impossible de récupérer les émojis d'application.")

        app_names = {e.name.lower() for e in app}
        app_markup = {str(e) for e in app}
        expected_keys = {f"e_{name}" for name in local} | set(EMOJI_ALIASES)
        problems = {
            "Images sans émoji sur l'application (upload raté : redémarre le bot)": local - app_names,
            "Clés non chargées (affichées ▫️ ou en brut)": expected_keys - set(DICT_EMOJIS),
            "Émojis chargés mais absents de l'application (redémarre le bot)": {
                k for k, v in DICT_EMOJIS.items() if v.startswith("<") and v not in app_markup
            },
            "Émojis de l'application sans image (`!emojis_prune`)": app_names - local,
        }
        lines = [
            f"**{title}** ({len(names)}) : " + ", ".join(f"`{n}`" for n in sorted(names))[:900]
            for title, names in problems.items()
            if names
        ]
        summary = f"{len(local)} images, {len(app)} émojis d'application, {len(DICT_EMOJIS)} clés chargées."
        await ctx.send(f"⚠️ {summary}\n" + "\n".join(lines) if lines else f"✅ {summary} Tout correspond.")

        # Same custom emoji in every embed field: shows on screen which fields render it (from_dict on purpose).
        sample = emo("e_fortresses")
        await ctx.send(
            embed=discord.Embed.from_dict(
                {
                    "title": f"{sample} titre",
                    "description": f"{sample} description",
                    "author": {"name": f"{sample} auteur"},
                    "fields": [{"name": f"{sample} nom de champ", "value": f"{sample} valeur", "inline": False}],
                    "footer": {"text": f"{sample} pied de page"},
                }
            )
        )

    @commands.command(name="emojis_prune", hidden=True)
    async def emojis_prune(self, ctx, confirm: str = ""):
        """[CACHÉE] !emojis_prune [confirm] : supprime les émojis d'application sans image dans assets/emojis."""
        local = {p.stem.lower() for p in await asyncio.to_thread(local_emoji_files)}
        try:
            extra = [e for e in await self.bot.fetch_application_emojis() if e.name.lower() not in local]
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur emojis_prune : {e}")
            return await ctx.send("❌ Impossible de récupérer les émojis d'application.")

        if not extra:
            return await ctx.send("✅ Aucun émoji d'application en trop.")
        names = ", ".join(f"`{e.name}`" for e in extra)[:1500]
        if confirm != "confirm":
            return await ctx.send(
                f"🧹 **{len(extra)}** émoji(s) sans image dans `assets/emojis` : {names}\n"
                "Vérifie qu'aucun n'est encore utilisé, puis lance `!emojis_prune confirm`."
            )

        deleted = 0
        for emoji in extra:
            try:
                await emoji.delete()
                deleted += 1
            except Exception as e:
                logger.warning(f"⚠️ [AdminI18n] Suppression de {emoji.name} impossible : {e}")
        await sync_and_load_emojis(self.bot)
        await ctx.send(f"🗑️ **{deleted}/{len(extra)}** émoji(s) supprimé(s) de l'application.")

    @commands.command(name="export_app_emojis", hidden=True)
    async def export_app_emojis(self, ctx):
        """[CACHÉE] Sauvegarde les émojis d'application dans assets/emojis."""
        await ctx.send("📥 Récupération des émojis d'application depuis le portail développeur...")

        dossier_destination = "assets/emojis"
        try:
            await asyncio.to_thread(os.makedirs, dossier_destination, exist_ok=True)
            app_emojis = await self.bot.fetch_application_emojis()
        except AttributeError:
            return await ctx.send("❌ Ta version de discord.py est trop ancienne (nécessite 2.4+).")
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur export_app_emojis : {e}")
            return await ctx.send("❌ Erreur lors de la récupération des émojis Discord.")

        compteur = 0
        for emoji in app_emojis:
            extension = "gif" if emoji.animated else "png"
            try:
                await emoji.save(f"{dossier_destination}/{emoji.name}.{extension}")
                compteur += 1
            except Exception as e:
                logger.warning(f"⚠️ [AdminI18n] Erreur sauvegarde {emoji.name} : {e}")

        await ctx.send(
            f"✅ Exportation terminée ! `{compteur}` émojis d'application sauvegardés dans `{dossier_destination}/`."
        )


async def setup(bot):
    await bot.add_cog(AdminI18n(bot))
