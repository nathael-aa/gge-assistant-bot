"""Alerts older than 1 hour are edited at Discord's stricter pace instead of hitting 429 in a burst."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

import cogs.iles_orageuses as storm


def wait_before_second_edit(monkeypatch, age: timedelta) -> float:
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(storm, "asyncio", SimpleNamespace(sleep=fake_sleep))
    cog = storm.IlesOrageusesCog(SimpleNamespace())
    message_id = discord.utils.time_snowflake(discord.utils.utcnow() - age)
    message = SimpleNamespace(id=message_id, channel=SimpleNamespace(id=1), edit=AsyncMock())
    for _ in range(2):
        assert asyncio.run(cog._edit_with_retry(message, embed=None))
    return max(sleeps)


def test_an_hour_old_alert_waits_about_6_s_after_the_previous_edit(monkeypatch):
    assert 5.5 < wait_before_second_edit(monkeypatch, timedelta(minutes=65)) <= 6.0


def test_a_recent_alert_keeps_the_short_spacing(monkeypatch):
    assert wait_before_second_edit(monkeypatch, timedelta(minutes=10)) <= 1.2
