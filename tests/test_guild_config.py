import asyncio
from types import SimpleNamespace

import utils


def _interaction(user_id, guild_id=1):
    return SimpleNamespace(user=SimpleNamespace(id=user_id), guild=SimpleNamespace(id=guild_id))


def test_first_setup_pins_guild_and_second_admin_cannot_switch_it(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "GUILDS_CONFIG_FILE", tmp_path / "serveurs.json")
    users = {"10": {"langue": "fr", "gge_server": "E4K_FR1"}, "20": {"langue": "de", "gge_server": "E4K_DE1"}}
    monkeypatch.setattr(utils.cache_mngr, "users_config", users)
    monkeypatch.setattr(utils.cache_mngr, "guilds_config", None)
    monkeypatch.setattr(utils, "clear_config_cache", lambda: setattr(utils.cache_mngr, "guilds_config", None))

    # pin=False (cancellable /server-setup) computes the values but saves nothing.
    assert asyncio.run(utils.get_guild_config(_interaction(20), pin=False)) == ("de", "E4K_DE1")
    assert asyncio.run(utils.get_guild_config(_interaction(10), langue="en", pin=False)) == ("en", "E4K_FR1")
    assert not (tmp_path / "serveurs.json").exists()

    assert asyncio.run(utils.get_guild_config(_interaction(10))) == ("fr", "E4K_FR1")
    # A second admin whose personal profile is on DE1 keeps the guild on FR1.
    assert asyncio.run(utils.get_guild_config(_interaction(20))) == ("fr", "E4K_FR1")
    # Explicit change (/server-setup server:...) is applied and kept.
    assert asyncio.run(utils.get_guild_config(_interaction(20), gge_server="E4K_DE1")) == ("fr", "E4K_DE1")
    assert asyncio.run(utils.get_guild_config(_interaction(10))) == ("fr", "E4K_DE1")
