"""The scan routine writes one summary line, not two lines per server."""

import asyncio
import logging
from unittest.mock import MagicMock

from cogs.scan_serveurs import ScanServeursCog


def test_the_routine_logs_one_summary_with_its_failures(caplog, monkeypatch):
    async def no_sleep(_):
        return None

    async def servers():
        return ["FR1", "DE1", "NL1"]

    async def scan_server(session, srv, index, total):
        if srv == "NL1":
            raise OSError("disk full")
        return ({"Kairos": {}, "Apex": {}}, 1.0) if srv == "FR1" else None

    async def alert(*args):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    cog = ScanServeursCog.__new__(ScanServeursCog)
    cog.bot, cog._scan_kind = MagicMock(), "daily"
    cog.get_active_servers, cog.scan_server, cog.send_discord_alert = servers, scan_server, alert
    cog.save_results = lambda *args: None
    with caplog.at_level(logging.INFO, logger="GGE_Bot"):
        asyncio.run(cog.daily_scan.coro(cog))
    summaries = [r.getMessage() for r in caplog.records if "Routine terminée" in r.getMessage()]
    assert summaries == [
        "✅ [Scanner] Routine terminée : 1/3 serveurs scannés, 2 joueurs en 0 min 00 s. Échecs : DE1, NL1."
    ]
