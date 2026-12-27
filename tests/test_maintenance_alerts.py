import asyncio
from types import SimpleNamespace

import discord

import cogs.radar.spy as spy
import utils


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


def test_buttons_in_maintenance_point_to_the_support_server(monkeypatch):
    sent = {}

    async def fake_config(_interaction):
        return "en", None

    async def send_message(msg, **kwargs):
        sent.update(msg=msg, **kwargs)

    monkeypatch.setattr(utils, "get_server_config", fake_config)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1),
        client=SimpleNamespace(maintenance_mode=True),
        response=SimpleNamespace(is_done=lambda: False, send_message=send_message),
    )
    assert asyncio.run(utils.component_allowed(interaction)) is False
    assert [b.url for b in sent["view"].children] == [utils.SUPPORT_INVITE_URL]
    assert sent["ephemeral"] is True
