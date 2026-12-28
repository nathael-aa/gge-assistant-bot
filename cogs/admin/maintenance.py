import asyncio
import contextlib
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

import observability as obs
from cogs.configuration import alert_channels
from utils import (
    ADMINS_DIR,
    get_server_config,
    load_json_async,
    save_json_async,
    save_maintenance_async,
    setup_embed_footer,
    t,
)

logger = logging.getLogger("GGE_Bot")

PLAN_FILE = ADMINS_DIR / "maintenance_plan.json"
SUPPORT_CHANNEL_ID = 1531592213916815460
SUPPORT_LANG = "en"
TICKET_CHANNEL_ID = 1555896716966891530  # support server: where players open a ticket
PARIS = ZoneInfo("Europe/Paris")
WARN_BEFORE_S = 15 * 60  # players running a command in this window are told once
# shortcut: fixed lead, 1 server per second fits ~300 servers; past that the switch comes a little late.
NOTICE_LEAD_S = 5 * 60
SEND_SPACING_S = 1.0  # between two channels: far below Discord's global limit, no 429 burst


def parse_plan(args, now: datetime) -> tuple[datetime, int]:
    """`[DD/MM] HH:MM minutes`, in Paris time, to (start, minutes). Without a date: the next HH:MM to come."""
    if len(args) not in (2, 3):
        raise ValueError("2 or 3 arguments")
    *when, minutes = args
    minutes = int(minutes)
    if not 1 <= minutes <= 24 * 60:
        raise ValueError("duration out of range")
    hour, minute = map(int, when[-1].split(":"))
    if len(when) == 2:
        day, month = map(int, when[0].split("/"))
        start = now.replace(month=month, day=day, hour=hour, minute=minute, second=0, microsecond=0)
        if start <= now:
            start = start.replace(year=now.year + 1)
    else:
        start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start <= now:
            start += timedelta(days=1)
    return start, minutes


class AdminMaintenance(commands.Cog):
    """!m: maintenance now or planned. A plan goes planned -> announced (notices posted) -> running -> dropped."""

    def __init__(self, bot):
        self.bot = bot
        self.plan: dict = {}
        self._warned: set[int] = set()
        self._lock = asyncio.Lock()
        self._cancel = False

    async def cog_load(self):
        self.plan = await load_json_async(PLAN_FILE, {}, "maintenance_plan")
        if not self.maintenance_scheduler.is_running():
            self.maintenance_scheduler.start()

    async def cog_unload(self):
        self.maintenance_scheduler.cancel()

    @commands.command(name="m", hidden=True)
    async def maintenance(self, ctx, *args):
        """[CACHÉE] !m : bascule la maintenance. `!m [JJ/MM] HH:MM minutes` la programme, `!m statut`, `!m annuler`."""
        usage = (
            "❌ Utilisation : `!m` (activer/désactiver), `!m [JJ/MM] HH:MM minutes` (heure de Paris), "
            "`!m statut`, `!m annuler`.\n*Une seule maintenance à la fois, et `!m` seul termine celle en cours.*"
        )
        action = args[0].lower() if args else ""
        if action in ("statut", "status"):
            return await ctx.send(self._describe() if self.plan else "ℹ️ Aucune maintenance programmée.")
        if self._lock.locked():  # the scheduler is sending notices, minutes with many servers: never make you wait
            if action in ("annuler", "cancel") and self.plan.get("phase") == "planned":
                self._cancel = True  # read between two notices: the sending stops, the posted ones are deleted
                return await ctx.send(
                    "⏳ Annulation : l'envoi des annonces s'arrête, celles déjà postées vont être supprimées."
                )
            return await ctx.send("⏳ Annonces en cours d'envoi : réessaie dans un instant, ou `!m annuler`.")
        async with self._lock:
            if not args:
                return await self._toggle(ctx)
            if action in ("annuler", "cancel"):
                if self.plan.get("phase") not in ("planned", "announced"):
                    return await ctx.send(usage)
                await self._cancel_plan()
                return await ctx.send("✅ Maintenance programmée annulée (annonces déjà postées supprimées).")
            if self.plan:
                return await ctx.send(usage)
            try:
                start, minutes = parse_plan(args, datetime.now(PARIS))
            except ValueError:
                return await ctx.send(usage)
            self.plan = {"start": start.timestamp(), "end": start.timestamp() + minutes * 60, "phase": "planned"}
            self._warned.clear()
            await self._save_plan()
            logger.info(f"🗓️ [Maintenance] Programmée le {start:%d/%m %H:%M} pour {minutes} min.")
            await ctx.send(self._describe())

    def _describe(self) -> str:
        start, end = int(self.plan["start"]), int(self.plan["end"])
        return (
            f"🗓️ **Maintenance programmée** : <t:{start}:F> → <t:{end}:t> ({(end - start) // 60} min, état `{self.plan['phase']}`).\n"
            "*Les joueurs sont prévenus 15 min avant, puis un salon d'alertes par serveur et le support juste avant. "
            "`!m annuler` pour l'annuler.*"
        )

    async def _toggle(self, ctx):
        on = not getattr(self.bot, "maintenance_mode", False)
        if not on and self.plan.get("phase") == "running":
            await ctx.send("⏳ Fin anticipée de la maintenance programmée, annonces de fin en cours d'envoi…")
            await self._finish()
        elif not await self._set_maintenance(on):
            return await ctx.send("❌ Impossible de sauvegarder l'état de la maintenance de façon asynchrone.")
        defauts = {
            "admin_maint_on": "🚧 **Mode Maintenance : 🔴 ACTIVÉ**\n*Le bot ignore toutes les commandes Slash et suspend les alertes automatiques (celles manquées ne seront pas envoyées).*",
            "admin_maint_off": "🚧 **Mode Maintenance : 🟢 DÉSACTIVÉ**\n*Le bot est de nouveau accessible à tous.*",
        }
        key = "admin_maint_on" if on else "admin_maint_off"
        await ctx.send(t(getattr(self, "admin_lang", "fr"), key, defaut=defauts[key]))

    async def _set_maintenance(self, on: bool) -> bool:
        self.bot.maintenance_mode = on
        try:
            await save_maintenance_async(on)
        except Exception as e:
            logger.error(f"❌ [AdminSystem] Erreur sauvegarde mode maintenance : {e}")
            return False
        if on:
            statut = t("en", "bot_activity_maintenance", defaut="🛠️ Under Maintenance 🛠️")
            activity, status = discord.Activity(type=discord.ActivityType.watching, name=statut), discord.Status.dnd
        else:
            activity = discord.Activity(type=discord.ActivityType.watching, name="/setup ➔ /help")
            status = discord.Status.online
        try:
            await self.bot.change_presence(activity=activity, status=status)
        except Exception as e:
            logger.error(f"❌ [AdminSystem] Impossible de changer le statut Discord : {e}")
        return True

    # ===========================================
    # 🗓️ PLANNED MAINTENANCE
    # ===========================================
    @tasks.loop(seconds=30)
    async def maintenance_scheduler(self):
        if not self.plan:
            return
        async with self._lock:
            try:
                await self._advance()
            except Exception as e:
                logger.error(f"❌ [Maintenance] Erreur du planificateur : {e}")
                obs.record_error(source="task", scope="maintenance_scheduler", exception=e, cog="admin")

    @maintenance_scheduler.before_loop
    async def before_scheduler(self):
        await self.bot.wait_until_ready()

    async def _advance(self):
        if not self.plan:  # cancelled while this tick waited for the lock
            return
        if self._cancel:
            return await self._cancel_plan()
        phase, start, end = self.plan["phase"], self.plan["start"], self.plan["end"]
        if time.time() >= end:
            if phase == "planned":  # the bot was off the whole time: nobody was told, nothing to close
                logger.warning("⚠️ [Maintenance] Maintenance programmée manquée (bot éteint) : abandonnée.")
                return await self._drop_plan()
            return await self._finish()
        if phase == "planned" and time.time() >= start - NOTICE_LEAD_S:
            self.plan["notices"] = await self._post_notices()
            if self._cancel:  # `!m annuler` during the sending: no maintenance, the posted notices go
                return await self._cancel_plan()
            self.plan["phase"] = phase = "announced"
            await self._save_plan()
        if phase == "announced" and time.time() >= start:
            await self._set_maintenance(True)
            self.plan["phase"] = "running"
            await self._save_plan()
            logger.info("🚧 [Maintenance] Maintenance programmée commencée.")

    def _embed(self, langue: str, ended: bool) -> discord.Embed:
        start, end = int(self.plan["start"]), int(self.plan["end"])
        if ended:
            title = t(langue, "maint_end_title", defaut="{e_check} Maintenance finished")
            desc = t(
                langue,
                "maint_end_desc",
                defaut="GGE Assistant is back: commands and automatic alerts are running again.",
            )
        else:
            title = t(langue, "maint_plan_title", defaut="{e_working} Scheduled maintenance")
            desc = t(
                langue,
                "maint_plan_desc",
                start=f"<t:{start}:F>",
                end=f"<t:{end}:t>",
                duration=(end - start) // 60,
                defaut=f"GGE Assistant goes into maintenance on <t:{start}:F> for about {(end - start) // 60} minutes "
                f"(until <t:{end}:t>).",
            )
        return discord.Embed(title=title, description=desc, color=0x2ECC71 if ended else 0xE67E22)

    def _support_embed(self, ended: bool) -> discord.Embed:
        """The support server's notice: English only, with what changes for players (never sent to Crowdin)."""
        embed = self._embed("en", ended)
        start, end = int(self.plan["start"]), int(self.plan["end"])
        if ended:
            ended_at = int(self.plan.get("ended_at") or time.time())
            embed.description = "GGE Assistant is back online: commands, buttons and automatic alerts work again."
            embed.add_field(
                name="🕒 Maintenance",
                value=f"<t:{start}:F> → <t:{ended_at}:t> ({max(1, round((ended_at - start) / 60))} min)",
                inline=False,
            )
            embed.add_field(
                name="📭 Missed alerts",
                value="Alerts due during the maintenance were not sent and will not be sent afterwards.",
                inline=False,
            )
            embed.add_field(
                name="🐛 Something still wrong?",
                value=f"You can open a ticket in <#{TICKET_CHANNEL_ID}> to report any issue.",
                inline=False,
            )
            return embed
        embed.description = "GGE Assistant is going into planned maintenance. Thank you for your patience!"
        embed.add_field(name="🕒 Start", value=f"<t:{start}:F> (<t:{start}:R>)", inline=False)
        embed.add_field(
            name="⏱️ Expected duration", value=f"About {(end - start) // 60} minutes, until <t:{end}:t>", inline=False
        )
        embed.add_field(
            name="⛔ During the maintenance",
            value="• Slash commands, buttons and menus are unavailable\n"
            "• The bot may restart or appear offline at times\n"
            "• Automatic alerts are paused: Hub news, patch notes and alerts, event calendar, storm isles and "
            "fortresses, radar, shop offers\n"
            "• Alerts missed meanwhile will not be sent afterwards",
            inline=False,
        )
        embed.add_field(
            name="📣 Updates", value="Any change to the schedule will be posted in this channel.", inline=False
        )
        return embed

    async def _post_notices(self) -> dict[str, list]:
        """Posts the notice once per server with alerts, and in the support channel: {channel_id: [message_id, langue]}."""
        targets = {SUPPORT_CHANNEL_ID: SUPPORT_LANG, **await alert_channels()}  # support first: it is where players ask
        notices, failed = {}, 0
        for channel_id, langue in targets.items():
            if self._cancel:
                break
            embed = self._support_embed(False) if channel_id == SUPPORT_CHANNEL_ID else self._embed(langue, False)
            await setup_embed_footer(embed, None, langue)
            try:
                message = await self.bot.get_partial_messageable(channel_id).send(embed=embed)
                notices[str(channel_id)] = [message.id, langue]
            except discord.HTTPException:  # deleted channel or missing rights: its alerts are not sent either
                failed += 1
            await asyncio.sleep(SEND_SPACING_S)
        logger.info(f"📣 [Maintenance] Annonce postée dans {len(notices)} salon(s), {failed} échec(s).")
        return notices

    async def _close_notices(self, send_end: bool):
        """With `send_end`, posts the end message below each notice, kept since it says when the maintenance
        started; without (cancelled), deletes the notices of a maintenance that will not happen."""
        ended = 0
        for channel_id, (message_id, langue) in (self.plan.get("notices") or {}).items():
            channel = self.bot.get_partial_messageable(int(channel_id))
            if not send_end:
                with contextlib.suppress(discord.HTTPException):  # already deleted by the server's moderators
                    await channel.get_partial_message(message_id).delete()
            else:
                support = int(channel_id) == SUPPORT_CHANNEL_ID
                embed = self._support_embed(True) if support else self._embed(langue, ended=True)
                await setup_embed_footer(embed, None, langue)
                try:
                    await channel.send(embed=embed)
                    ended += 1
                except discord.HTTPException:
                    pass
            await asyncio.sleep(SEND_SPACING_S)
        if send_end:
            logger.info(f"📣 [Maintenance] Fin annoncée dans {ended} salon(s).")

    async def _finish(self):
        self.plan["ended_at"] = time.time()  # the real end, for the support message: early or after a restart
        if getattr(self.bot, "maintenance_mode", False):
            await self._set_maintenance(False)  # first: the alerts resume while the end messages go out
        await self._close_notices(send_end=True)
        await self._drop_plan()
        logger.info("✅ [Maintenance] Maintenance programmée terminée.")

    async def _cancel_plan(self):
        await self._close_notices(send_end=False)
        await self._drop_plan()
        logger.info("🗑️ [Maintenance] Maintenance programmée annulée.")

    async def _save_plan(self):
        await save_json_async(PLAN_FILE, self.plan, indent=None)

    async def _drop_plan(self):
        self.plan = {}
        self._warned.clear()
        self._cancel = False
        await self._save_plan()

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        """In the 15 min before a planned maintenance, tells each player once, after the command's own reply."""
        start = self.plan.get("start")
        if not start or self.plan.get("phase") == "running" or interaction.user.id in self._warned:
            return
        if not start - WARN_BEFORE_S <= time.time() < start:
            return
        self._warned.add(interaction.user.id)
        langue, _ = await get_server_config(interaction)
        end = int(self.plan["end"])
        msg = t(
            langue,
            "maint_plan_warn",
            start=f"<t:{int(start)}:t>",
            end=f"<t:{end}:t>",
            duration=(end - int(start)) // 60,
            defaut=f"⚠️ **Maintenance planned at <t:{int(start)}:t>**: I will be unavailable until <t:{end}:t>.",
        )
        with contextlib.suppress(discord.HTTPException):
            await interaction.followup.send(msg, ephemeral=True)
