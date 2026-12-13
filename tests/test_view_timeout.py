"""Expired views are greyed out even once the interaction token (15 min) has died."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord

from utils import edit_view_message


def http_error(status):
    return discord.HTTPException(MagicMock(status=status, reason=""), "")


def test_falls_back_to_the_bot_token_when_the_interaction_token_expired():
    message = MagicMock(id=42)
    message.edit = AsyncMock(side_effect=http_error(401))
    partial = message.channel.get_partial_message.return_value
    partial.edit = AsyncMock()
    view = object()
    asyncio.run(edit_view_message(message, view))
    message.channel.get_partial_message.assert_called_once_with(42)
    partial.edit.assert_awaited_once_with(view=view)


def test_an_ephemeral_message_fails_quietly():
    message = MagicMock(id=42)
    message.edit = AsyncMock(side_effect=http_error(401))
    message.channel.get_partial_message.return_value.edit = AsyncMock(side_effect=http_error(404))
    asyncio.run(edit_view_message(message, object()))  # no exception
