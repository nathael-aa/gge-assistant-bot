import asyncio
import logging
from types import SimpleNamespace

import discord
import pytest
from yarl import URL

import utils

API = "https://api.gge-tracker.com/api/v1/players/"


def test_strict_load_never_turns_an_unreadable_file_into_the_default(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{ truncated", encoding="utf-8")

    # Non-strict keeps the old behaviour for read-only callers.
    assert asyncio.run(utils.load_json_async(path, {"k": 1})) == {"k": 1}
    # A caller that rewrites the file must fail instead of saving the default over the real data.
    with pytest.raises(ValueError):
        asyncio.run(utils.load_json_async(path, {"k": 1}, strict=True))
    # A missing file is a normal first run, not an error.
    assert asyncio.run(utils.load_json_async(tmp_path / "absent.json", {"k": 1}, strict=True)) == {"k": 1}


def test_unreadable_blocks_file_is_not_cached_and_strict_callers_get_the_error(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "ADMINS_DIR", tmp_path)
    monkeypatch.setattr(utils.cache_mngr, "blocks", None)
    (tmp_path / "blocks.json").write_text("{ truncated", encoding="utf-8")

    assert asyncio.run(utils.load_blocks_async()) == {"global_commands": {}, "blocked_users": {}}
    assert utils.cache_mngr.blocks is None  # bans apply again once the file is readable
    with pytest.raises(ValueError):
        asyncio.run(utils.load_blocks_async(strict=True))

    # Retried every 30 s, not on every interaction: no re-read inside the window, a fresh read after it.
    (tmp_path / "blocks.json").write_text('{"global_commands": {}, "blocked_users": {"1": {}}}', encoding="utf-8")
    assert asyncio.run(utils.load_blocks_async())["blocked_users"] == {}
    monkeypatch.setattr(utils, "_blocks_retry_after", 0.0)
    assert "1" in asyncio.run(utils.load_blocks_async())["blocked_users"]


def test_a_player_name_cannot_walk_out_of_the_players_route():
    hostile = "../../server/statistics"
    assert str(URL(API + utils.urllib.parse.quote(hostile))).startswith("https://api.gge-tracker.com/api/server/")  # old
    assert str(URL(API + utils.urllib.parse.quote(hostile, safe=""))).startswith(API)  # fixed form


def test_neutralize_stops_pings_and_masked_links():
    out = utils.neutralize("@everyone @here <@123456789012345678> [free gems](https://evil.example)")
    assert "@everyone" not in out and "@here" not in out and "<@123456789012345678>" not in out
    assert "](" not in out


def _view_error(error):
    async def run():
        class V(utils.GuardedView):
            pass

        interaction = SimpleNamespace(user=SimpleNamespace(id=1), guild=None)
        await V().on_error(interaction, error, SimpleNamespace(label="Refresh"))

    asyncio.run(run())


def test_expired_button_interaction_is_one_warning_not_a_traceback(caplog):
    expired = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10062, "message": "x"})
    with caplog.at_level(logging.INFO):
        _view_error(expired)
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "Refresh" in caplog.records[0].getMessage()


def test_other_button_errors_are_logged_with_their_traceback(caplog):
    with caplog.at_level(logging.INFO):
        _view_error(RuntimeError("boom"))
    assert caplog.records[-1].levelno == logging.ERROR and caplog.records[-1].exc_info
