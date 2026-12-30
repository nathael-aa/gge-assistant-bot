"""GGE and E4K each get their own offers catalog, and an unchanged catalog (304) posts nothing."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import cogs.offres as offres
from cogs.offres import OffersCog


def test_each_game_gets_its_own_catalog_and_an_unchanged_one_is_skipped(tmp_path, monkeypatch):
    calls = []

    def get(url, headers, timeout):
        calls.append(dict(headers))
        server = headers["gge-server"]
        status = 304 if headers.get("If-None-Match") == f"tag-{server}" else 200
        catalog = {"promos": {"data": {"offers": [{"id": f"gift-{server}"}]}}}
        response = MagicMock(status=status, headers={"ETag": f"tag-{server}"}, json=AsyncMock(return_value=catalog))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context

    bot = MagicMock(maintenance_mode=False)
    bot.session.get.side_effect = get
    monkeypatch.setattr(offres, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    cog = OffersCog(bot)
    cog.alerts_file = tmp_path / "offers_alerts.json"
    cog.cache_file = tmp_path / "offers_cache.json"
    guilds = {
        "1": {"gge_server": "FR1", "channel_id": 11, "categories": ["promos"]},
        "2": {"gge_server": "E4K_DE1", "channel_id": 22, "categories": ["promos"]},
        "3": {"gge_server": "DE1", "channel_id": 33, "categories": ["promos"]},
    }
    cog.alerts_file.write_text(json.dumps({"guilds": guilds}), "utf-8")

    asyncio.run(cog._track_offers())  # first sight: the cache is filled, nothing is posted
    assert sorted(h["gge-server"] for h in calls) == ["E4K_FR1", "FR1"]  # one call per game, not per server
    cache = json.loads(cog.cache_file.read_text(encoding="utf-8"))
    assert cache == {"empire_70_0": {"promos": ["gift-FR1"]}, "70_0": {"promos": ["gift-E4K_FR1"]}}

    calls.clear()
    asyncio.run(cog._track_offers())
    assert sorted(h.get("If-None-Match") for h in calls) == ["tag-E4K_FR1", "tag-FR1"]
    bot.get_channel.assert_not_called()


def test_new_offers_are_sent_in_the_language_and_currency_of_each_guild(tmp_path, monkeypatch):
    urls = []

    def get(url, headers, timeout):
        urls.append(url)
        french_yen = "locale=fr&currency=JPY" in url
        offer = {"id": 2, "name": "Immenses provisions" if french_yen else "Huge Provisions"}
        offer |= {"price": 1610000, "currencyCode": "JPY"} if french_yen else {"price": 9999, "currencyCode": "EUR"}
        response = MagicMock(status=200, headers={}, json=AsyncMock(return_value={"supersale": {"data": {"offers": [offer]}}}))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context

    bot = MagicMock(maintenance_mode=False)
    bot.session.get.side_effect = get
    channels = {11: SimpleNamespace(id=11), 22: SimpleNamespace(id=22)}
    bot.get_channel.side_effect = channels.get
    monkeypatch.setattr(offres, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    cog = OffersCog(bot)
    cog.send_offers_to_channel = AsyncMock()
    cog.alerts_file = tmp_path / "offers_alerts.json"
    cog.cache_file = tmp_path / "offers_cache.json"
    guilds = {
        "1": {"gge_server": "FR1", "channel_id": 11, "categories": ["supersale"], "lang": "fr", "currency": "JPY"},
        "2": {"gge_server": "DE1", "channel_id": 22, "categories": ["supersale"]},  # English, euros
    }
    cog.alerts_file.write_text(json.dumps({"guilds": guilds}), "utf-8")
    cog.cache_file.write_text(json.dumps({"empire_70_0": {"supersale": ["1"]}}), "utf-8")  # offer 2 is new

    asyncio.run(cog._track_offers())

    assert len(urls) == 2 and "locale=fr&currency=JPY" in urls[1]  # one extra call, only for the French yen guild
    sent = {call.args[0].id: call.args[1][0] for call in cog.send_offers_to_channel.await_args_list}
    assert sent[11].title.endswith("Immenses provisions") and "16,100 JPY" in sent[11].description
    assert sent[22].title.endswith("Huge Provisions") and "99.99 EUR" in sent[22].description


def test_a_price_without_currency_code_takes_the_currency_of_its_catalog():
    # GGE-Tracker sends subscriptions with "currencyCode": null, yet priced like the rest of the catalog.
    subscription = {"id": 1, "name": "Player subscription #1", "price": 80000, "currencyCode": None}
    embed = OffersCog(MagicMock()).build_offer_embed(subscription, "subscriptions", "en", "JPY")
    assert "800 JPY" in embed.description
