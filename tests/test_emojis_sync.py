import asyncio
import hashlib
import json

import emojis


class _Emoji:
    def __init__(self, bot, name, emoji_id):
        self.bot, self.name, self.id = bot, name, emoji_id

    def __str__(self):
        return f"<:{self.name}:{self.id}>"

    async def delete(self):
        self.bot.deleted.append(self.name)


class _Bot:
    application_id = 1

    def __init__(self, remote, fail=False):
        self.deleted, self.created, self.fail = [], [], fail
        self.remote = [_Emoji(self, name, emoji_id) for name, emoji_id in remote]

    async def fetch_application_emojis(self):
        if self.fail:
            raise RuntimeError("discord down")
        return list(self.remote)

    async def create_application_emoji(self, *, name, image):
        self.created.append(name)
        return _Emoji(self, name, 100 + len(self.created))


def _setup(tmp_path, monkeypatch, state):
    assets = tmp_path / "assets"
    assets.mkdir(parents=True)
    for name, data in {"same": b"A", "changed": b"B2", "new": b"C"}.items():
        (assets / f"{name}.png").write_bytes(data)
    monkeypatch.setattr(emojis, "ASSETS_DIR", assets)
    monkeypatch.setattr(emojis, "STATE_PATH", tmp_path / "emoji_state.json")
    monkeypatch.setattr(emojis, "DICT_EMOJIS", {})
    monkeypatch.setattr(emojis, "EMOJI_ALIASES", {"e_alias": "same"})
    emojis.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")


def test_sync_uploads_new_replaces_changed_and_keeps_the_rest(tmp_path, monkeypatch):
    old_hash = hashlib.sha256(b"B1").hexdigest()
    _setup(tmp_path, monkeypatch, {"application_id": 1, "hashes": {"changed": old_hash}})
    bot = _Bot([("same", 10), ("changed", 11), ("orphan", 12)])

    asyncio.run(emojis.sync_and_load_emojis(bot, auto_upload=True))

    assert bot.deleted == ["changed"]  # "same" has no recorded hash yet: recorded, not re-uploaded
    assert sorted(bot.created) == ["changed", "new"]
    assert emojis.DICT_EMOJIS["e_same"] == emojis.DICT_EMOJIS["e_alias"] == "<:same:10>"
    assert emojis.DICT_EMOJIS["e_changed"] != "<:changed:11>"
    assert emojis.DICT_EMOJIS["e_orphan"] == "<:orphan:12>"  # only !emojis_prune deletes
    state = json.loads(emojis.STATE_PATH.read_text(encoding="utf-8"))
    assert state["hashes"]["same"] == hashlib.sha256(b"A").hexdigest()
    assert state["emojis"]["new"] == emojis.DICT_EMOJIS["e_new"]


def test_sync_falls_back_to_the_cache_of_the_same_application_only(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, {"application_id": 1, "emojis": {"same": "<:same:10>"}})
    asyncio.run(emojis.sync_and_load_emojis(_Bot([], fail=True)))
    assert emojis.DICT_EMOJIS["e_alias"] == "<:same:10>"

    _setup(tmp_path / "other", monkeypatch, {"application_id": 2, "emojis": {"same": "<:same:99>"}})
    asyncio.run(emojis.sync_and_load_emojis(_Bot([], fail=True)))
    assert emojis.DICT_EMOJIS == {}
