import asyncio
import json
import os
import tracemalloc
from types import SimpleNamespace

import utils
from cogs.scan_serveurs import ScanServeursCog


def test_save_results_streams_valid_json_without_leftovers(tmp_path):
    cog = SimpleNamespace(base_output_dir=tmp_path)
    players = {
        "Kairos": {"alliance": "Old SchooI®", "main_points": "900"},
        "ΔPEX": {"alliance": "Sans alliance", "main_points": "10"},
    }

    path = ScanServeursCog.save_results(cog, players, 1.5, "FR1")

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["server"] == "FR1"
    assert saved["players"] == players
    assert saved["stats"]["total_alliances"] == 1
    assert not list(tmp_path.rglob("*.tmp"))
    assert json.loads((path.parent / "players_autocomplete.json").read_text(encoding="utf-8")) == ["Kairos", "ΔPEX"]


def test_save_results_does_not_hold_the_whole_json_in_memory(tmp_path):
    # 703db97 built the whole JSON string (~3x the data in extra memory): OOM kill on FR1 under the 512 MB limit.
    tracemalloc.start()
    try:
        players = {
            f"Joueur{i}Ω": {"alliance": f"Alliance {i % 500}", "alliance_id": i % 500, "main_points": str(i)}
            for i in range(20_000)
        }
        data_size = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]

        ScanServeursCog.save_results(SimpleNamespace(base_output_dir=tmp_path), players, 1.0, "FR1")

        extra = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()
    assert extra < data_size / 2, (
        f"save_results used {extra / 2**20:.1f} MB extra for {data_size / 2**20:.1f} MB of data"
    )


def test_cache_keeps_the_scan_date_for_plan_b(tmp_path, monkeypatch):
    # /alliance profile in Plan B showed the current time instead of the date of the scanned data.
    monkeypatch.setattr(utils, "BASE_DATA_PATH", tmp_path)
    monkeypatch.setattr(utils.cache_mngr, "server_data", {})
    players = {"Kairos": {"alliance": "Old SchooI®", "main_points": "900"}}
    path = ScanServeursCog.save_results(SimpleNamespace(base_output_dir=tmp_path / "server_scans"), players, 1.0, "FR1")

    cache = asyncio.run(utils.get_cached_data("FR1"))

    assert cache["players_data"] == players
    assert cache["scan_date"] == json.loads(path.read_text(encoding="utf-8"))["scan_date"]


def test_cache_parses_an_unchanged_scan_only_once(tmp_path, monkeypatch):
    # json.load keeps the GIL: re-parsing the same ~234 MB scan every 5 min froze the whole bot.
    monkeypatch.setattr(utils, "BASE_DATA_PATH", tmp_path)
    monkeypatch.setattr(utils.cache_mngr, "server_data", {})
    cog = SimpleNamespace(base_output_dir=tmp_path / "server_scans")
    parses = []
    real_load = json.load
    monkeypatch.setattr(json, "load", lambda f: parses.append(1) or real_load(f))

    ScanServeursCog.save_results(cog, {"Kairos": {"alliance": "A"}}, 1.0, "FR1")
    asyncio.run(utils.get_cached_data("FR1"))
    utils.cache_mngr.server_data["FR1"]["last_refresh"] = 0  # what the scan.flag watcher does
    asyncio.run(utils.get_cached_data("FR1"))
    assert len(parses) == 1

    newer = ScanServeursCog.save_results(cog, {"Kairos": {"alliance": "B"}}, 1.0, "FR1")
    os.utime(newer, (newer.stat().st_mtime + 60,) * 2)  # same-second saves share a name: make it newer
    utils.cache_mngr.server_data["FR1"]["last_refresh"] = 0
    cache = asyncio.run(utils.get_cached_data("FR1"))
    assert len(parses) == 2
    assert cache["alliances"] == ["B"] and cache["alliance_members"] == {"B": ["Kairos"]}
