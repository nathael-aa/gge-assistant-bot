import logging
from types import SimpleNamespace

from cogs.gge_hub_community import GGEHubCommunityCog


def test_a_refused_page_is_logged_once_then_its_return(caplog):
    cog = SimpleNamespace(_hub_status={})
    with caplog.at_level(logging.INFO, logger="GGE_Bot"):
        for status in (200, 403, 403, 403, 200, 200):
            GGEHubCommunityCog._note_status(cog, "https://hub/page", status)

    assert [(r.levelname, "403" in r.message) for r in caplog.records] == [("WARNING", True), ("INFO", False)]
