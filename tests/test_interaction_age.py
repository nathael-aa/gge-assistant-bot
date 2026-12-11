"""Interactions already old on arrival are logged, to tell a late delivery from a slow bot."""

import logging
from datetime import timedelta
from types import SimpleNamespace

import discord

import utils


def interaction_aged(seconds):
    return SimpleNamespace(created_at=discord.utils.utcnow() - timedelta(seconds=seconds))


def test_an_interaction_older_than_two_seconds_is_logged_with_its_age(caplog):
    with caplog.at_level(logging.INFO):
        utils.warn_if_late(interaction_aged(3.4), "autocomplete event_alliance")
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "3.4 s" in caplog.records[0].getMessage() and "event_alliance" in caplog.records[0].getMessage()


def test_a_fresh_interaction_logs_nothing(caplog):
    with caplog.at_level(logging.INFO):
        utils.warn_if_late(interaction_aged(0.4), "autocomplete event_alliance")
    assert caplog.records == []
