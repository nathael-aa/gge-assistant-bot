"""/server-setup and /server-stop: the only way left to configure or stop a guild's alerts."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import configuration as config

GUILD, CHANNEL, ROLE = 10, 500, 700
STORM_SERVER = {"E4K_FR1": {"storm": True, "fortress": False}}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A guild with every module configured; returns a reader for the saved files."""
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "configs")
    monkeypatch.setattr(config, "get_guild_config", AsyncMock(return_value=("en", "E4K_FR1")))
    ping = f"<@&{ROLE}>"
    files = {
        "serveurs/hub_community.json": {
            "posted_news": ["a"],
            "guilds": {
                str(GUILD): {k: {"channel_id": CHANNEL, "role": ping} for k in ("news", "patchnotes", "alerts")}
            },
        },
        "serveurs/calendrier.json": {"guilds": {str(GUILD): {"channel_id": CHANNEL, "tracked_alliances": [1]}}},
        "serveurs/storm_alerts.json": {
            "guilds": {
                str(GUILD): {
                    "isle_channel_id": CHANNEL,
                    "isle_ping_role": ping,
                    "isle_ping_big": True,
                    "fort_channel_id": CHANNEL,
                    "fort_min_level": 60,
                }
            }
        },
        "joueurs/surveillance.json": {"alliances": {"x": 1}, "guild_configs": {str(GUILD): {"channel_id": CHANNEL}}},
        "serveurs/offers_alerts.json": {
            "guilds": {
                str(GUILD): {"channel_id": CHANNEL, "legendary": 0, "categories": ["supersale"], "ping_role": ping}
            }
        },
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")
    return lambda name: json.loads((tmp_path / name).read_text(encoding="utf-8"))


def fake_interaction(**perms):
    channel = MagicMock(id=CHANNEL, mention="#alerts")
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True, **perms
    )
    role = MagicMock(mention=f"<@&{ROLE}>", id=ROLE)
    role.is_default.return_value = False
    interaction = MagicMock()
    interaction.guild.id = GUILD
    interaction.guild.get_channel = lambda i: channel if i == CHANNEL else None
    interaction.guild.get_role = lambda i: role if i == ROLE else None
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction, channel


def test_stop_one_module_keeps_the_others(store):
    assert asyncio.run(config.stop_modules(str(GUILD), ["isle"])) == ["isle"]
    entry = store("serveurs/storm_alerts.json")["guilds"][str(GUILD)]
    assert entry == {"fort_channel_id": CHANNEL, "fort_min_level": 60}


def test_stop_all_keeps_watch_lists_and_is_idempotent(store):
    assert asyncio.run(config.stop_modules(str(GUILD), config.MODULES)) == list(config.MODULES)
    assert store("serveurs/hub_community.json") == {"posted_news": ["a"], "guilds": {}}
    assert store("serveurs/calendrier.json")["guilds"][str(GUILD)] == {"tracked_alliances": [1]}
    assert store("serveurs/storm_alerts.json")["guilds"] == {}
    assert store("joueurs/surveillance.json") == {"alliances": {"x": 1}, "guild_configs": {}}
    assert store("serveurs/offers_alerts.json")["guilds"] == {}
    assert asyncio.run(config.stop_modules(str(GUILD), config.MODULES)) == []


def test_stop_all_goes_on_past_an_unreadable_file(store, tmp_path):
    (tmp_path / "serveurs/calendrier.json").write_text("{not json", encoding="utf-8")
    failed = []
    stopped = asyncio.run(config.stop_modules(str(GUILD), config.MODULES, failed))
    assert failed == ["calendar"] and "calendar" not in stopped and "radar" in stopped
    assert (tmp_path / "serveurs/calendrier.json").read_text(encoding="utf-8") == "{not json"  # never rewritten


def test_storm_modules_follow_the_storm_flag():
    async def run(servers_info):
        return config.ServerSetupWizard(MagicMock(), fake_interaction()[0], "en", "E4K_FR1", servers_info)

    without = asyncio.run(run({"E4K_FR1": {"storm": False, "fortress": True}}))
    assert without.unavailable == ["isle", "forts"]
    assert "forts" not in without.step_keys
    assert "Storm" in without.get_current_embed().description
    assert asyncio.run(run(STORM_SERVER)).step_keys == ["intro", *config.MODULES]


def test_thread_modules_refuse_a_channel_without_thread_rights(store):
    async def run(key, **perms):
        interaction, channel = fake_interaction(**perms)
        wizard = config.ServerSetupWizard(MagicMock(), interaction, "en", "E4K_FR1", STORM_SERVER)
        return await wizard._select_channel(interaction, key, channel)

    assert asyncio.run(run("calendar"))
    assert not asyncio.run(run("news"))
    assert not asyncio.run(run("shop", create_public_threads=True))
    assert asyncio.run(run("shop", create_public_threads=True, send_messages_in_threads=True))


def test_opening_a_saved_module_and_finishing_changes_nothing(store):
    cog = MagicMock()
    offers = cog.bot.get_cog.return_value
    offers.initialize_silent_cache = AsyncMock()
    before = store("serveurs/offers_alerts.json")["guilds"][str(GUILD)]

    async def run():
        interaction, _ = fake_interaction()
        current = await config.read_current(interaction.guild)
        assert current["forts"]["min_level"] == 60 and current["isle"]["ping_big"]
        wizard = config.ServerSetupWizard(cog, interaction, "en", "E4K_FR1", STORM_SERVER, current)
        wizard.chosen = ["shop"]
        wizard._build_steps()
        await wizard.advance(interaction)  # intro -> shop, the only and last step
        labels = [getattr(item, "label", None) for item in wizard.children]
        assert any("Finish" in str(x) for x in labels) and not any("Skip" in str(x) for x in labels)
        await wizard.advance(interaction)
        interaction.response.defer.assert_awaited()
        interaction.edit_original_response.assert_awaited_once()

    asyncio.run(run())
    after = store("serveurs/offers_alerts.json")["guilds"][str(GUILD)]
    assert {k: after[k] for k in before} == before
    offers.initialize_silent_cache.assert_not_called()
    # Modules that were not chosen are left alone.
    assert store("serveurs/storm_alerts.json")["guilds"][str(GUILD)]["fort_min_level"] == 60


def test_the_server_option_accepts_the_suggestion_label_in_any_language():
    info = {"E4K_PL1": {}, "WORLD2": {}}
    for sent in ("E4K_PL1", "e4k_pl1", "📱 E4K_PL1 (Mobile)", "💻 WORLD2 (Ordinateur)"):
        assert config.server_code(sent, info) in info
    assert config.server_code("nowhere", info) == "NOWHERE"  # still refused, with the text as typed
