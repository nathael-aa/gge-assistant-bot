import asyncio
from types import SimpleNamespace

import discord

import cogs.iles_orageuses as storm


class _Channel:
    def __init__(self, channel_id):
        self.id = channel_id

    def get_partial_message(self, message_id):
        return SimpleNamespace(id=message_id, channel=self)


def test_active_alerts_survive_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(storm, "ACTIVE_ALERTS_PATH", tmp_path / "storm_active_alerts.json")
    bot = SimpleNamespace(get_partial_messageable=_Channel)

    before = storm.IlesOrageusesCog(bot)
    embed = discord.Embed(title="Island incoming", description="Aqua 3", color=discord.Color.blue())
    before.active_alerts = [
        {
            "type": "isle",
            "message": SimpleNamespace(id=222, channel=_Channel(111)),
            "embed": embed,
            "ts": 1_800_000_000.0,
            "langue": "fr",
            "x": 10,
            "y": 20,
            "gge_server": "E4K_FR1",
            "res_nom": "Aqua 3",
            "status": "pending",
        }
    ]
    asyncio.run(before._save_active_alerts())

    after = storm.IlesOrageusesCog(bot)
    asyncio.run(after._restore_active_alerts())

    [alert] = after.active_alerts
    assert alert["message"].id == 222 and alert["message"].channel.id == 111
    assert alert["embed"].title == "Island incoming" and alert["embed"].color == discord.Color.blue()
    assert (alert["status"], alert["x"], alert["gge_server"]) == ("pending", 10, "E4K_FR1")


def test_a_server_without_storm_data_is_paused_not_polled(tmp_path, monkeypatch):
    # GGE-Tracker dropped GB1: its settings stay, the loop just stops asking the API for it.
    monkeypatch.setattr(storm, "ACTIVE_ALERTS_PATH", tmp_path / "storm_active_alerts.json")
    guilds = {"1": {"gge_server": "GB1", "isle_channel_id": 10}, "2": {"gge_server": "FR1", "isle_channel_id": 20}}
    polled = []

    async def storm_config():
        return {"guilds": guilds, "notified": []}

    async def catalog():
        return {"servers_info": {"GB1": {"storm": False}, "FR1": {"storm": True}}}

    async def headers(custom_server=None):
        return {}

    async def fetch(self, url, headers, params, label, gge_server):
        polled.append(gge_server)
        return {}

    monkeypatch.setattr(storm, "load_storm_config", storm_config)
    monkeypatch.setattr(storm, "load_configuration_async", catalog)
    monkeypatch.setattr(storm, "get_api_headers", headers)
    monkeypatch.setattr(storm.IlesOrageusesCog, "_fetch_storm_api", fetch)
    cog = storm.IlesOrageusesCog(SimpleNamespace(get_partial_messageable=_Channel, get_channel=lambda _id: None))

    asyncio.run(cog.storm_alert_loop.coro(cog))

    assert polled == ["FR1"] and "1" in guilds
