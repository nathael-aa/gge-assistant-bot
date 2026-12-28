"""Planned maintenance: parsing of `!m`, the notices before and after, and the one-time warning to players."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import cogs.admin.maintenance as maint

NOW = datetime(2026, 12, 28, 21, 0, tzinfo=maint.PARIS)


def test_parse_plan():
    assert maint.parse_plan(("22:00", "30"), NOW) == (NOW.replace(hour=22), 30)
    assert maint.parse_plan(("20:00", "30"), NOW)[0] == datetime(2026, 12, 29, 20, 0, tzinfo=maint.PARIS)
    assert maint.parse_plan(("02/01", "22:00", "45"), NOW) == (datetime(2027, 1, 2, 22, 0, tzinfo=maint.PARIS), 45)
    for bad in (("22:00",), ("25:00", "30"), ("22:00", "0"), ("31/02", "22:00", "30"), ("22h", "30")):
        with pytest.raises(ValueError):
            maint.parse_plan(bad, NOW)


def make_cog(tmp_path, monkeypatch, clock):
    log = []

    class Channel:
        def __init__(self, channel_id):
            self.id = channel_id

        async def send(self, embed):
            log.append(("send", self.id, embed.color.value))
            return SimpleNamespace(id=self.id * 10)

        def get_partial_message(self, message_id):
            async def delete():
                log.append(("delete", self.id, message_id))

            return SimpleNamespace(delete=delete)

    monkeypatch.setattr(maint, "PLAN_FILE", tmp_path / "maintenance_plan.json")
    monkeypatch.setattr(maint, "alert_channels", AsyncMock(return_value={111: "fr", 222: "de"}))
    monkeypatch.setattr(maint, "save_maintenance_async", AsyncMock())
    monkeypatch.setattr(maint, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(maint.asyncio, "sleep", AsyncMock())
    bot = SimpleNamespace(maintenance_mode=False, change_presence=AsyncMock(), get_partial_messageable=Channel)
    return maint.AdminMaintenance(bot), bot, log


def test_planned_maintenance_announces_switches_and_closes(tmp_path, monkeypatch):
    start, end = 10_000, 10_000 + 1800
    clock = [start - 6 * 60]
    cog, bot, log = make_cog(tmp_path, monkeypatch, clock)
    cog.plan = {"start": start, "end": end, "phase": "planned"}
    channels = [maint.SUPPORT_CHANNEL_ID, 111, 222]  # the support server first

    asyncio.run(cog._advance())
    assert log == []  # more than 5 min before: nothing posted yet

    clock[0] = start - 4 * 60
    asyncio.run(cog._advance())
    assert log == [("send", cid, 0xE67E22) for cid in channels]
    assert cog.plan["phase"] == "announced" and bot.maintenance_mode is False

    clock[0] = start
    asyncio.run(cog._advance())
    assert cog.plan["phase"] == "running" and bot.maintenance_mode is True

    log.clear()
    clock[0] = end
    asyncio.run(cog._advance())
    assert bot.maintenance_mode is False
    assert log == [("send", cid, 0x2ECC71) for cid in channels]  # the notices stay: they say when it started
    assert cog.plan == {} and json.loads(maint.PLAN_FILE.read_text(encoding="utf-8")) == {}


def test_a_plan_missed_while_the_bot_was_off_is_dropped_without_messages(tmp_path, monkeypatch):
    clock = [20_000]
    cog, bot, log = make_cog(tmp_path, monkeypatch, clock)
    cog.plan = {"start": 10_000, "end": 11_800, "phase": "planned"}
    asyncio.run(cog._advance())
    assert cog.plan == {} and log == [] and bot.maintenance_mode is False


def test_players_are_warned_once_in_the_15_minutes_before(tmp_path, monkeypatch):
    clock = [10_000 - 20 * 60]
    cog, _, _ = make_cog(tmp_path, monkeypatch, clock)
    monkeypatch.setattr(maint, "get_server_config", AsyncMock(return_value=("en", "E4K_FR1")))
    cog.plan = {"start": 10_000, "end": 11_800, "phase": "planned"}
    player = SimpleNamespace(user=SimpleNamespace(id=5), followup=SimpleNamespace(send=AsyncMock()))

    asyncio.run(cog.on_app_command_completion(player, None))
    player.followup.send.assert_not_awaited()  # 20 min before: too early

    clock[0] = 10_000 - 10 * 60
    for _ in range(2):
        asyncio.run(cog.on_app_command_completion(player, None))
    player.followup.send.assert_awaited_once()
    assert player.followup.send.await_args.kwargs == {"ephemeral": True}


def test_alert_channels_gives_one_channel_per_server_with_its_language(tmp_path, monkeypatch):
    import cogs.configuration as conf

    files = {
        "hub_community.json": {"guilds": {"1": {"news": {"channel_id": 11}, "patchnotes": {"channel_id": 11}}}},
        "storm_alerts.json": {"guilds": {"2": {"isle_channel_id": 22, "fort_channel_id": 23}, "3": None}},
        "offers_alerts.json": {"guilds": {"2": {"channel_id": 22}, "4": {"channel_id": 44, "lang": "cs"}}},
    }
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data), "utf-8")
    pinned = tmp_path / "serveurs.json"
    pinned.write_text(json.dumps({"1": {"langue": "de"}, "2": {"langue": "fr"}}), "utf-8")
    monkeypatch.setattr(conf, "GUILDS_CONFIG_FILE", pinned)
    monkeypatch.setattr(
        conf, "module_store", lambda key, real=conf.module_store: (tmp_path / real(key)[0].name, *real(key)[1:])
    )

    assert asyncio.run(conf.alert_channels()) == {11: "de", 22: "fr", 44: "cs"}  # server 2: isles before forts and shop


def test_cancel_during_the_sending_stops_it_and_deletes_what_was_posted(tmp_path, monkeypatch):
    start = 10_000
    clock = [start - 60]
    cog, bot, log = make_cog(tmp_path, monkeypatch, clock)
    cog.plan = {"start": start, "end": start + 600, "phase": "planned"}
    real_partial = bot.get_partial_messageable

    def partial(channel_id):  # `!m annuler` arrives right after the first notice
        channel = real_partial(channel_id)
        send = channel.send

        async def send_then_cancel(embed):
            cog._cancel = True
            return await send(embed)

        channel.send = send_then_cancel
        return channel

    bot.get_partial_messageable = partial
    asyncio.run(cog._advance())
    support = maint.SUPPORT_CHANNEL_ID
    assert log == [("send", support, 0xE67E22), ("delete", support, support * 10)]
    assert cog.plan == {} and bot.maintenance_mode is False and cog._cancel is False


def test_m_answers_at_once_while_the_notices_are_being_sent(tmp_path, monkeypatch):
    cog, _, _ = make_cog(tmp_path, monkeypatch, [0])
    cog.plan = {"start": 10_000, "end": 10_600, "phase": "planned"}
    ctx = SimpleNamespace(send=AsyncMock())

    async def while_sending():
        async with cog._lock:
            for action in ("statut", "annuler"):
                await cog.maintenance.callback(cog, ctx, action)

    asyncio.run(while_sending())
    status, cancel = (c.args[0] for c in ctx.send.await_args_list)
    assert status.startswith("🗓️") and cancel.startswith("⏳ Annulation") and cog._cancel is True


def test_only_a_cancel_deletes_the_notices_an_early_end_keeps_them(tmp_path, monkeypatch):
    notices = {"111": [1110, "fr"]}
    ctx = SimpleNamespace(send=AsyncMock())

    cog, bot, log = make_cog(tmp_path, monkeypatch, [9_900])
    cog.plan = {"start": 10_000, "end": 10_600, "phase": "announced", "notices": dict(notices)}
    asyncio.run(cog.maintenance.callback(cog, ctx, "annuler"))
    assert log == [("delete", 111, 1110)] and cog.plan == {}

    cog, bot, log = make_cog(tmp_path, monkeypatch, [10_100])
    bot.maintenance_mode = True
    cog.plan = {"start": 10_000, "end": 10_600, "phase": "running", "notices": dict(notices)}
    asyncio.run(cog.maintenance.callback(cog, ctx))  # `!m` alone: ends it early
    assert log == [("send", 111, 0x2ECC71)] and cog.plan == {} and bot.maintenance_mode is False


def test_the_support_server_gets_a_detailed_english_notice(tmp_path, monkeypatch):
    cog, _, _ = make_cog(tmp_path, monkeypatch, [10_300])
    cog.plan = {"start": 10_000, "end": 11_800, "phase": "running", "ended_at": 10_900}
    planned, ended, players = cog._support_embed(False), cog._support_embed(True), cog._embed("fr", False)
    assert [f.name for f in planned.fields] == [
        "🕒 Start",
        "⏱️ Expected duration",
        "⛔ During the maintenance",
        "📣 Updates",
    ]
    assert "About 30 minutes" in planned.fields[1].value and "shop offers" in planned.fields[2].value
    assert "(15 min)" in ended.fields[0].value  # the real length, not the planned one
    assert f"<#{maint.TICKET_CHANNEL_ID}>" in ended.fields[-1].value
    assert "may restart or appear offline" in planned.fields[2].value
    assert players.fields == []  # the other servers keep the short translated notice
