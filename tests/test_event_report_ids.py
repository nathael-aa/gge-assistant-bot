"""Alliance event report: player and alliance ids are matched whole, never by prefix."""

from utils import index_scan_by_id


def scan(*players):
    return {name: {"player_id": pid, "alliance_id": aid} for name, pid, aid in players}


def test_a_short_id_that_starts_a_longer_one_keeps_its_own_name():
    # JØKΞR (60061) and SEBAZOSIEDLA3 (600616061): 60061 is the start of 600616061, whatever the scan order
    for order in (("JOKER", "SEBAZOSI"), ("SEBAZOSI", "JOKER")):
        ids = {"JOKER": "60061", "SEBAZOSI": "600616061"}
        names, _ = index_scan_by_id(scan(*[(n, ids[n], "1") for n in order]), "9", "Palladium")
        assert names == {"60061": "JOKER", "600616061": "SEBAZOSI"}
        assert "600616" not in names  # a prefix is not an id


def test_an_alliance_id_that_starts_another_does_not_pull_its_members():
    local = scan(("A", "1001", "1234164"), ("B", "1002", "12341641"))
    _, members = index_scan_by_id(local, "1234164", "Mine")
    assert members == {"1001"}
