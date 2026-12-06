import asyncio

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
