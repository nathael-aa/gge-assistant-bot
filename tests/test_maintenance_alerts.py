import asyncio
from types import SimpleNamespace

import discord

import cogs.radar.spy as spy


def _radar(maintenance, calls):
    bot = SimpleNamespace(
        maintenance_mode=maintenance,
        get_user=lambda uid: calls.append(uid),
        get_channel=lambda channel_id: calls.append(channel_id),
    )
    return SimpleNamespace(bot=bot, users_to_purge=set(), FILTRES_ALLIANCE=(), _serveur_courant="E4K_FR1")


def _send_both(radar):
    embeds = {"fr": discord.Embed(title="Alerte")}
    guild_configs = {"9": {"channel_id": 5}}
    asyncio.run(spy.RadarSpyMixin.envoyer_alerte_privee(radar, {"1": {"infos": True}}, "infos", embeds, {}))
    asyncio.run(spy.RadarSpyMixin.envoyer_alerte_serveur(radar, guild_configs, {"9": {"infos": True}}, "infos", embeds))


def test_radar_alerts_are_dropped_in_maintenance():
    calls = []
    _send_both(_radar(True, calls))
    assert calls == []


def test_radar_alerts_go_out_otherwise():
    calls = []
    _send_both(_radar(False, calls))
    assert calls == [1, 5]
