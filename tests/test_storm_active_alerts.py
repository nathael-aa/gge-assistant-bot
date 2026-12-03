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
