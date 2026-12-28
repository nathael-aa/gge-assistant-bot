"""An expired autocomplete is one warning line in the log; any other autocomplete crash keeps its traceback."""

import logging
from types import SimpleNamespace

import discord

from discord_bot import ExpiredAutocompleteFilter

HEADER = "Ignoring exception in autocomplete for %r (Guild: %s, User: %s)"


def test_only_the_expired_autocomplete_loses_its_traceback(caplog):
    log = logging.getLogger("discord.app_commands.tree")
    log_filter = ExpiredAutocompleteFilter()
    log.addFilter(log_filter)
    expired = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10062, "message": "x"})
    try:
        with caplog.at_level(logging.INFO, logger="discord.app_commands.tree"):
            for error, command in ((expired, "alliance profile"), (ValueError("boom"), "player profile")):
                try:
                    raise error
                except Exception:
                    log.exception(HEADER, command, None, 1)
    finally:
        log.removeFilter(log_filter)

    expired_line, crash = caplog.records
    assert (expired_line.levelname, expired_line.exc_info) == ("WARNING", None)
    assert "alliance profile" in expired_line.getMessage()
    assert crash.levelname == "ERROR" and crash.exc_info
