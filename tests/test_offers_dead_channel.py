"""A deleted offers channel is removed from the alerts, so it stops failing at every new batch."""

import asyncio
import json
from unittest.mock import MagicMock

from cogs.offres import OffersCog

DEAD, ALIVE = 500, 600


def cog_with(tmp_path, content):
    cog = OffersCog(MagicMock())
    cog.alerts_file = tmp_path / "offers_alerts.json"
    cog.alerts_file.write_text(content, encoding="utf-8")
    return cog


def test_only_the_guilds_pointing_to_the_dead_channel_are_dropped(tmp_path):
    cog = cog_with(tmp_path, json.dumps({"guilds": {"1": {"channel_id": DEAD}, "2": {"channel_id": ALIVE}}}))
    asyncio.run(cog.forget_channel(DEAD))
    assert json.loads(cog.alerts_file.read_text(encoding="utf-8"))["guilds"] == {"2": {"channel_id": ALIVE}}


def test_an_unreadable_file_is_neither_rewritten_nor_raised(tmp_path):
    cog = cog_with(tmp_path, "{ truncated")
    asyncio.run(cog.forget_channel(DEAD))
    assert cog.alerts_file.read_text(encoding="utf-8") == "{ truncated"
