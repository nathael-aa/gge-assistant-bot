import asyncio
from types import SimpleNamespace

import discord

import cogs.radar.spy as spy


def _radar(maintenance, calls):
    bot = SimpleNamespace(maintenance_mode=maintenance, get_user=lambda uid: calls.append(uid))
    return SimpleNamespace(bot=bot, users_to_purge=set(), FILTRES_ALLIANCE=(), _serveur_courant="E4K_FR1")


def _send_both(radar, calls, monkeypatch):
    async def fake_load():
        calls.append("guild_configs")
        return {}

    monkeypatch.setattr(spy, "load_surveillance_async", fake_load)
    embeds = {"fr": discord.Embed(title="Alerte")}
    asyncio.run(spy.RadarSpyMixin.envoyer_alerte_privee(radar, {"1": {"infos": True}}, "infos", embeds, {}))
    asyncio.run(spy.RadarSpyMixin.envoyer_alerte_serveur(radar, {"9": {"infos": True}}, "infos", embeds))


def test_radar_alerts_are_dropped_in_maintenance(monkeypatch):
    calls = []
    _send_both(_radar(True, calls), calls, monkeypatch)
    assert calls == []


def test_radar_alerts_go_out_otherwise(monkeypatch):
    calls = []
    _send_both(_radar(False, calls), calls, monkeypatch)
    assert calls == [1, "guild_configs"]
