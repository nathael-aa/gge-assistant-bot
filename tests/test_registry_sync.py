import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import utils
from observability import recorders, runtime


def test_registry_sync_copies_every_profile_ban_and_guild(tmp_path, monkeypatch):
    for name, content in {
        "users.json": {
            "1": {"nom_discord": "alice", "langue": "de", "gge_server": "E4K_DE1"},
            "2": {"nom_discord": "bob", "langue": "fr", "gge_server": "E4K_FR1"},
        },
        "votes.json": {"1": "2099-01-01T00:00:00", "2": "not-a-date"},
        "serveurs.json": {"10": {"langue": "cs", "gge_server": "E4K_CZ1"}},
        "calendrier.json": {"guilds": {"11": {"channel_id": 5, "tracked_alliances": ["A"], "langue": "en"}}},
    }.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    for constant in ("CONFIG_DIR", "JOUEURS_DIR", "SERVEURS_DIR"):
        monkeypatch.setattr(utils, constant, tmp_path)
    # 3 is banned from everything (profile purged), 4 only from one command
    blocks = {"blocked_users": {"3": {"ALL": "spam"}, "4": {"radar": "abuse"}}}
    monkeypatch.setattr(utils.cache_mngr, "blocks", blocks)

    users, guilds = {}, {}
    monkeypatch.setattr(recorders, "upsert_user", lambda user_id, **fields: users.update({user_id: fields}))
    monkeypatch.setattr(recorders, "upsert_guild", lambda guild, **fields: guilds.update({guild.id: fields}))
    bot = SimpleNamespace(
        guilds=[
            SimpleNamespace(id=10, me=SimpleNamespace(joined_at=datetime(2025, 1, 1, tzinfo=UTC))),
            SimpleNamespace(id=11, me=None),
        ]
    )

    asyncio.run(runtime.sync_registry(bot))

    assert set(users) == {1, 2, 3}
    assert (users[1]["lang"], users[1]["is_blocked"], users[1]["shield_until"][:4]) == ("de", 0, "2099")
    assert "shield_until" not in users[2]
    assert (users[3]["gge_server"], users[3]["is_blocked"], users[3]["block_reason"]) == ("", 1, "spam")
    assert (guilds[10]["lang"], guilds[10]["gge_server"], guilds[10]["joined_at"][:4]) == ("cs", "E4K_CZ1", "2025")
    assert (guilds[11]["lang"], guilds[11]["calendar_channel_id"], guilds[11]["tracked_alliances"]) == ("en", 5, ["A"])
    assert guilds[11]["joined_at"] is None
