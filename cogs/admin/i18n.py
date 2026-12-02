import asyncio
import io
import logging
import os
import re

import discord
from discord.ext import commands

from utils import BASE_DIR, LOCALES_DIR, async_json_load

logger = logging.getLogger("GGE_Bot")

EMOJI_REGEX = re.compile(r"<(a?):([a-zA-Z0-9_]+):([0-9]+)>")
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

    @commands.command(name="emojis_list", hidden=True)
    async def emojis_list(self, ctx):
        """[CACHÉE] !emojis_list : Scan le code pour trouver tous les émojis utilisés."""
        msg_wait = await ctx.send("⏳ **Scan du code en cours...**")

        def _scan_emojis():
            found = {}
            for root, dirs, files in os.walk(BASE_DIR):
                dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
                for file in files:
                    if file.endswith((".py", ".json", ".sh")):
                        filepath = os.path.join(root, file)
                        try:
                            with open(filepath, encoding="utf-8") as f:
                                for animated, name, emoji_id in EMOJI_REGEX.findall(f.read()):
                                    full_emoji = f"<{animated}:{name}:{emoji_id}>"
                                    rel_path = os.path.relpath(filepath, BASE_DIR)
                                    found.setdefault(full_emoji, set()).add(rel_path)
                        except Exception:
                            pass
            return found

        try:
            emojis_found = await asyncio.to_thread(_scan_emojis)
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur scan des émojis : {e}")
            return await msg_wait.edit(content="❌ Erreur pendant le scan des emojis.")

        if not emojis_found:
            return await msg_wait.edit(
                content="ℹ️ Aucun émoji `<:name:id>` détecté dans le code (normal si tout est centralisé)."
            )

        report_lines = ["=== RAPPORT DES EMOJIS UTILISÉS DANS LE CODE ===\n"]
        for emoji, paths in sorted(emojis_found.items()):
            report_lines.append(f"{emoji} :")
            for path in sorted(paths):
                report_lines.append(f"  └─ {path}")
            report_lines.append("")

        discord_file = discord.File(
            fp=io.BytesIO("\n".join(report_lines).encode("utf-8")),
            filename="emojis_report.txt",
        )
        try:
            await msg_wait.delete()
        except Exception:
            pass
        await ctx.send(
            f"✅ **Scan terminé !** J'ai trouvé **{len(emojis_found)}** émojis uniques dans le code source.",
            file=discord_file,
        )

    @commands.command(name="check_emojis", hidden=True)
    async def check_emojis(self, ctx):
        """[CACHÉE] Vérifie si le bot a accès à tous les émojis du code."""
        msg_wait = await ctx.send("⏳ **Scanner d'émojis en cours d'analyse...**")
        bot_emoji_ids = {str(e.id) for e in self.bot.emojis}

        try:
            app_emojis = await self.bot.fetch_application_emojis()
            bot_emoji_ids.update(str(e.id) for e in app_emojis)
        except Exception as e:
            logger.warning(f"⚠️ [AdminI18n] Impossible de récupérer les émojis d'application : {e}")

        def _scan_missing_emojis():
            missing = {}
            for root, dirs, files in os.walk(BASE_DIR):
                dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
                for file in files:
                    if file.endswith((".py", ".json")):
                        filepath = os.path.join(root, file)
                        try:
                            with open(filepath, encoding="utf-8") as f:
                                for animated, name, emoji_id in EMOJI_REGEX.findall(f.read()):
                                    if emoji_id not in bot_emoji_ids:
                                        full_tag = f"<{animated}:{name}:{emoji_id}>"
                                        missing.setdefault(full_tag, set()).add(file)
                        except Exception:
                            pass
            return missing

        try:
            missing_emojis = await asyncio.to_thread(_scan_missing_emojis)
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur scan_missing_emojis : {e}")
            return await msg_wait.edit(content="❌ Erreur lors de l'analyse des émojis manquants.")

        if not missing_emojis:
            return await msg_wait.edit(
                content="✅ **Parfait !** Le bot a les droits sur **TOUS** les émojis restants dans le code."
            )

        embed = discord.Embed(
            title="⚠️ Émojis inaccessibles détectés",
            description=f"Le bot ne possède pas les droits pour **{len(missing_emojis)}** émojis trouvés dans le code.",
            color=discord.Color.orange(),
        )
        for emoji_tag, files_set in list(missing_emojis.items())[:20]:
            embed.add_field(
                name=f"`{emoji_tag}`",
                value=f"📁 {', '.join(f'`{f}`' for f in sorted(files_set))}",
                inline=False,
            )

        fichier_joint = None
        if len(missing_emojis) > 20:
            embed.set_footer(text="⚠️ Affichage limité à 20. Consultez le fichier joint pour la liste complète.")
            lignes_rapport = [
                f"🚨 RAPPORT DES ÉMOJIS FANTÔMES ({len(missing_emojis)} trouvés)\n",
            ]
            for tag, files_set in missing_emojis.items():
                lignes_rapport.append(f"▶ Émoji : {tag}")
                lignes_rapport.append(f"  Présent dans : {', '.join(sorted(files_set))}\n")
            fichier_joint = discord.File(
                fp=io.BytesIO("\n".join(lignes_rapport).encode("utf-8")),
                filename="emojis_fantomes_rapport.txt",
            )
        else:
            embed.set_footer(text="Fin du rapport.")

        try:
            await msg_wait.delete()
        except Exception:
            pass
        await ctx.send(embed=embed, file=fichier_joint)

    @commands.command(name="check_bad_emojis", hidden=True)
    async def check_bad_emojis(self, ctx):
        """[CACHÉE] Traque les erreurs de syntaxe comme <<: ou >ID>."""
        msg_wait = await ctx.send("🔍 **Recherche des émojis malformés en cours...**")
        regexes = [
            re.compile(r"<<a?:[a-zA-Z0-9_]+:\d+>"),
            re.compile(r">\d+>"),
            re.compile(r"<a?:[a-zA-Z0-9_]+:\d+>>"),
        ]

        def _scan_bad_emojis():
            trouvees = {}
            for root, dirs, files in os.walk(BASE_DIR):
                dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
                for file in files:
                    if file.endswith((".py", ".json")):
                        filepath = os.path.join(root, file)
                        try:
                            with open(filepath, encoding="utf-8") as f:
                                for i, line in enumerate(f, start=1):
                                    for regex in regexes:
                                        matches = regex.findall(line)
                                        if matches:
                                            trouvees.setdefault(file, []).append(f"Ligne {i} : `{matches[0]}`")
                        except Exception:
                            pass
            return trouvees

        try:
            erreurs_trouvees = await asyncio.to_thread(_scan_bad_emojis)
        except Exception as e:
            logger.error(f"❌ [AdminI18n] Erreur scan_bad_emojis : {e}")
            return await msg_wait.edit(content="❌ Erreur lors de l'analyse.")

        if not erreurs_trouvees:
            return await msg_wait.edit(
                content="✅ **Code 100% propre !** Aucune balise malformée (`<<:` ou `>>` ou `>ID>`) n'a été détectée."
            )

        embed = discord.Embed(
            title="⚠️ Syntaxe d'émoji cassée",
            description="J'ai trouvé des restes de mauvais copier-coller dans ces fichiers :",
            color=discord.Color.red(),
        )
        for file, erreurs in erreurs_trouvees.items():
            valeur = "\n".join(erreurs[:10])
            if len(erreurs) > 10:
                valeur += f"\n*... et {len(erreurs) - 10} autres erreurs.*"
            embed.add_field(name=f"📁 `{file}`", value=valeur, inline=False)

        try:
            await msg_wait.delete()
        except Exception:
            pass
        await ctx.send(embed=embed)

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
