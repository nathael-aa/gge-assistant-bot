from utils import gge_id, migrate_radar_keys, radar_key, radar_target_id


def test_gge_id_keeps_only_numeric_ids():
    assert gge_id(152108010) == "152108010"
    assert gge_id("152108010") == "152108010"
    # `/alliances/name` answers 200 `{"error": ...}` for an unknown name: `.get("alliance_id")` is None.
    for bad in (None, "None", "", "FirstGuard", "12a", "١٢"):
        assert gge_id(bad) is None
    assert gge_id(radar_target_id("DE1:None")) is None


def test_key_round_trip_and_legacy_ids():
    assert radar_key("e4k_fr1", 123) == "E4K_FR1:123"
    assert radar_target_id("E4K_FR1:123") == "123"
    assert radar_target_id("123") == "123"


def test_same_id_on_two_servers_stays_separate():
    data = {"players": {radar_key("FR1", "7"): {"name": "A"}, radar_key("DE1", "7"): {"name": "B"}}}
    assert not migrate_radar_keys(data)
    assert len(data["players"]) == 2


def test_legacy_keys_are_migrated_with_their_subscribers():
    data = {
        "players": {"7": {"serveur": "FR1", "abonnes": {"u1": {}}}},
        "alliances": {"9": {"serveur": "DE1", "guild_abonnes": {"g1": {}}}, "DE1:9": {"guild_abonnes": {"g2": {}}}},
    }
    assert migrate_radar_keys(data)
    assert list(data["players"]) == ["FR1:7"] and data["players"]["FR1:7"]["abonnes"] == {"u1": {}}
    assert list(data["alliances"]) == ["DE1:9"]
    assert data["alliances"]["DE1:9"]["guild_abonnes"] == {"g2": {}, "g1": {}}
    assert not migrate_radar_keys(data)
