import asyncio
import json

import pytest

import utils


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_transaction_writes_back_on_clean_exit(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"a": 1}', encoding="utf-8")

    async def edit():
        async with utils.json_transaction(path, {}, "test") as data:
            data["b"] = 2

    asyncio.run(edit())
    assert _read(path) == {"a": 1, "b": 2}


def test_transaction_starts_from_the_default_when_the_file_is_missing(tmp_path):
    path = tmp_path / "absent.json"

    async def edit():
        async with utils.json_transaction(path, {"sessions": {}}, "test") as data:
            data["sessions"]["u1"] = 1

    asyncio.run(edit())
    assert _read(path) == {"sessions": {"u1": 1}}


def test_unreadable_file_raises_and_is_never_overwritten(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{ truncated", encoding="utf-8")
    entered = []

    async def edit():
        async with utils.json_transaction(path, {}, "test") as data:
            entered.append(data)

    with pytest.raises(ValueError):
        asyncio.run(edit())
    assert entered == []
    assert path.read_text(encoding="utf-8") == "{ truncated"


def test_exception_inside_the_block_skips_the_write(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"a": 1}', encoding="utf-8")

    async def edit():
        async with utils.json_transaction(path, {}, "test") as data:
            data["b"] = 2
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        asyncio.run(edit())
    assert _read(path) == {"a": 1}


def test_concurrent_transactions_keep_every_update(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{}", encoding="utf-8")

    async def add(key):
        async with utils.json_transaction(path, {}, "test") as data:
            # Other writers run during this await: without the lock, their keys would be lost.
            await asyncio.sleep(0)
            data[key] = True

    async def main():
        await asyncio.gather(*(add(str(i)) for i in range(20)))

    asyncio.run(main())
    assert sorted(_read(path)) == sorted(str(i) for i in range(20))


def test_radar_transaction_migrates_legacy_keys_and_read_does_not_write(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "JOUEURS_DIR", tmp_path)
    path = tmp_path / "surveillance.json"
    legacy = {"players": {"123": {"name": "Kairos", "serveur": "E4K_FR1", "abonnes": {}, "guild_abonnes": {}}}}
    path.write_text(json.dumps(legacy), encoding="utf-8")

    # A read migrates in memory only: the file keeps its legacy key.
    data = asyncio.run(utils.load_surveillance_async())
    assert list(data["players"]) == ["E4K_FR1:123"]
    assert "123" in _read(path)["players"]

    async def edit():
        async with utils.surveillance_transaction() as tx:
            tx["players"]["E4K_FR1:123"]["abonnes"]["9"] = {"pseudo": True}

    asyncio.run(edit())
    saved = _read(path)
    assert list(saved["players"]) == ["E4K_FR1:123"]
    assert saved["players"]["E4K_FR1:123"]["abonnes"] == {"9": {"pseudo": True}}
    assert saved["alliances"] == {}


def test_blocks_cache_follows_the_file_only_after_a_successful_write(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "ADMINS_DIR", tmp_path)
    monkeypatch.setattr(utils.cache_mngr, "blocks", None)

    async def ban_then_fail():
        async with utils.blocks_transaction() as data:
            data["global_commands"]["rank"] = "maintenance"
            raise RuntimeError("the admin command failed")

    with pytest.raises(RuntimeError):
        asyncio.run(ban_then_fail())
    assert utils.cache_mngr.blocks is None
    assert not (tmp_path / "blocks.json").exists()

    async def ban():
        async with utils.blocks_transaction() as data:
            data["global_commands"]["rank"] = "maintenance"

    asyncio.run(ban())
    assert utils.cache_mngr.blocks["global_commands"] == {"rank": "maintenance"}
    assert _read(tmp_path / "blocks.json")["global_commands"] == {"rank": "maintenance"}
