from cogs.radar.spy import drop_dead_channels


def test_dead_channel_keeps_watch_lists_and_a_channel_set_since():
    data = {
        "guild_configs": {"1": {"channel_id": 10, "ping_role": "@everyone"}, "2": {"channel_id": 21}},
        "players": {"p": {"abonnes": {}, "guild_abonnes": {"1": {"pseudo": True}, "2": {"pseudo": True}}}},
        "alliances": {"a": {"abonnes": {}, "guild_abonnes": {"1": {"infos": True}}}},
    }

    # Guild 1's channel answered 403; guild 2's old channel 20 too, but /server-setup moved it to 21 meanwhile.
    drop_dead_channels(data, {"1": 10, "2": 20})

    assert data["guild_configs"] == {"2": {"channel_id": 21}}
    assert data["players"]["p"]["guild_abonnes"] == {"1": {"pseudo": True}, "2": {"pseudo": True}}
    assert data["alliances"]["a"]["guild_abonnes"] == {"1": {"infos": True}}
