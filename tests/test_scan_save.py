import json
from types import SimpleNamespace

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
