from utils import diff_server_catalog


def srv(storm=True, fortress=True, advanced_castle=False):
    return {"enabled": True, "storm": storm, "fortress": fortress, "advanced_castle": advanced_castle, "api_name": "x"}


def test_new_server_is_reported_and_not_cleaned():
    info, new, changes, clean = diff_server_catalog({}, {"FR1": srv()})
    assert new == ["FR1"] and changes == [] and clean == {"storm": [], "fortress": []}
    assert info["FR1"]["storm"] is True


def test_switch_off_is_confirmed_by_the_next_scheduled_sync_only():
    old = {"FR1": srv()}

    # 1st sync says storm off: nothing cleaned, module kept on, first sighting remembered.
    info, _, changes, clean = diff_server_catalog(old, {"FR1": srv(storm=False)}, now=0)
    assert clean["storm"] == [] and changes == []
    assert info["FR1"]["storm"] is True and info["FR1"]["storm_off_since"] == 0

    # A restart 5 min later runs a sync: too early to confirm, the first sighting is kept.
    info, _, changes, clean = diff_server_catalog(info, {"FR1": srv(storm=False)}, now=300)
    assert clean["storm"] == [] and changes == []
    assert info["FR1"]["storm"] is True and info["FR1"]["storm_off_since"] == 0

    # The next 3-hourly sync confirms: cleaned and reported.
    info, _, changes, clean = diff_server_catalog(info, {"FR1": srv(storm=False)}, now=3 * 3600)
    assert clean["storm"] == ["FR1"] and "Storm: ❌ Désactivé" in changes[0]
    assert info["FR1"]["storm"] is False and "storm_off_since" not in info["FR1"]


def test_glitch_that_recovers_cleans_nothing():
    info, _, _, _ = diff_server_catalog({"FR1": srv()}, {"FR1": srv(fortress=False)}, now=0)
    info, _, changes, clean = diff_server_catalog(info, {"FR1": srv()}, now=3 * 3600)
    assert clean == {"storm": [], "fortress": []} and changes == []
    assert "fortress_off_since" not in info["FR1"]


def test_switch_on_and_advanced_castle_reported_immediately():
    _, _, changes, clean = diff_server_catalog(
        {"FR1": srv(storm=False, advanced_castle=False)}, {"FR1": srv(storm=True, advanced_castle=True)}
    )
    assert clean == {"storm": [], "fortress": []}
    assert changes == ["• **FR1** ➔ Storm: ✅ Activé | Advanced Castle: ✅ Activé"]
