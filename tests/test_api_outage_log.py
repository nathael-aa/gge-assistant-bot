"""An API down for an hour writes one line when it falls and one when it is back, not one per poll."""

import logging

from utils import track_api_outage


def test_an_outage_is_logged_once_then_its_end(caplog):
    down = set()
    with caplog.at_level(logging.INFO, logger="GGE_Bot"):
        for _ in range(3):
            track_api_outage(down, "Forts FR1", "Storms Alerts", "Code 503 API (Forts). Serveur: FR1")
        track_api_outage(down, "Forts DE1", "Storms Alerts", "Code 503 API (Forts). Serveur: DE1")
        for _ in range(2):
            track_api_outage(down, "Forts FR1", "Storms Alerts")
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING", "INFO"]
    assert "FR1" in caplog.records[2].getMessage() and down == {"Forts DE1"}
