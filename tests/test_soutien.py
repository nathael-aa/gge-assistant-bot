"""A server is asked once for a Top.gg review, a week after setup, with what the bot posted there."""

import asyncio
from types import SimpleNamespace

import cogs.soutien as soutien
from utils import TOPGG_VOTE_URL


class Channel:
    def __init__(self, guild_id, log):
        self.guild, self.log = SimpleNamespace(id=guild_id), log

    async def send(self, embed=None, view=None):
        self.log.append((self.guild.id, embed.description, [b.url for b in view.children]))


def make(tmp_path, monkeypatch):
    log = []
    busy, quiet = Channel(1, log), Channel(2, log)
    channels = {10: busy, 20: quiet}

    async def alert_channels():
        return {10: "en", 20: "en"}

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(soutien, "REVIEW_FILE", tmp_path / "review_prompt.json")
    monkeypatch.setattr(soutien, "alert_channels", alert_channels)
    monkeypatch.setattr(soutien, "setup_embed_footer", nothing)
    monkeypatch.setattr(asyncio, "sleep", nothing)
    monkeypatch.setattr(soutien, "_counts", {})
    bot = SimpleNamespace(get_channel=channels.get, maintenance_mode=False)
    return soutien.Soutien(bot), busy, quiet, log


def test_one_review_request_after_a_busy_week(tmp_path, monkeypatch):
    cog, busy, quiet, log = make(tmp_path, monkeypatch)
    for _ in range(6):
        soutien.count_post(busy, "isles")
    soutien.count_post(quiet, "news")
    soutien.count_post(SimpleNamespace(), "radar")  # a DM: counted nowhere
    run = lambda now: asyncio.run(cog.run_once(now))  # noqa: E731

    run(1000)
    assert log == []  # the week has only started
    run(1000 + soutien.WEEK_S)
    assert len(log) == 1 and log[0][0] == 1 and "Storm Islands alerts: **6**" in log[0][1]
    assert TOPGG_VOTE_URL in log[0][2]
    run(1000 + 3 * soutien.WEEK_S)
    assert len(log) == 1  # once per server, ever; the quiet one never reached 5 posts


def test_the_support_button_links_to_the_vote_page():
    assert [b.url for b in soutien.support_view("fr").children] == [TOPGG_VOTE_URL]
