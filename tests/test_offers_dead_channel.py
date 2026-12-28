"""A deleted or unreachable offers channel is removed from the alerts, so it stops failing at every new batch."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

import cogs.offres as offres
from cogs.offres import OffersCog

DEAD, ALIVE = 500, 600


def cog_with(tmp_path, content):
    cog = OffersCog(MagicMock())
    cog.alerts_file = tmp_path / "offers_alerts.json"
    cog.alerts_file.write_text(content, encoding="utf-8")
    return cog


def test_only_the_guilds_pointing_to_the_dead_channel_are_dropped(tmp_path):
    cog = cog_with(tmp_path, json.dumps({"guilds": {"1": {"channel_id": DEAD}, "2": {"channel_id": ALIVE}}}))
    assert asyncio.run(cog.forget_channel(DEAD)) == ["1"]
    assert json.loads(cog.alerts_file.read_text(encoding="utf-8"))["guilds"] == {"2": {"channel_id": ALIVE}}


def test_a_channel_the_bot_lost_access_to_is_turned_off_and_its_owner_told(tmp_path, monkeypatch):
    missing_access = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50001, "message": "x"})
    owner = SimpleNamespace(id=7, send=AsyncMock())
    guild = SimpleNamespace(name="Srv", owner_id=7)
    bot = MagicMock(maintenance_mode=False)
    bot.get_channel.return_value = SimpleNamespace(id=DEAD, guild=guild, send=AsyncMock(side_effect=missing_access))
    bot.get_guild.return_value = guild
    bot.get_user.return_value = owner
    response = MagicMock(status=200, json=AsyncMock(return_value={"promos": {"data": {"offers": [{"id": 1}, {"id": 2}]}}}))
    bot.session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    bot.session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(offres, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    cog = OffersCog(bot)
    cog.alerts_file = tmp_path / "offers_alerts.json"
    cog.alerts_file.write_text(json.dumps({"guilds": {"1": {"channel_id": DEAD, "categories": ["promos"]}}}), "utf-8")
    cog.cache_file = tmp_path / "offers_cache.json"
    cog.cache_file.write_text(json.dumps({"70_0": {"promos": ["1"]}}), "utf-8")  # offer 2 is new
    asyncio.run(cog._track_offers())

    assert json.loads(cog.alerts_file.read_text(encoding="utf-8"))["guilds"] == {}
    owner.send.assert_awaited_once()
    assert f"<#{DEAD}>" in owner.send.await_args.kwargs["embed"].description


def test_an_unreadable_file_is_neither_rewritten_nor_raised(tmp_path):
    cog = cog_with(tmp_path, "{ truncated")
    asyncio.run(cog.forget_channel(DEAD))
    assert cog.alerts_file.read_text(encoding="utf-8") == "{ truncated"
