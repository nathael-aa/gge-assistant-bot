import asyncio

from cogs.scan_serveurs import ScanServeursCog

EXPORT_URL = "https://api.gge-tracker.com/api/v1/export/players"
KAIROS = {"player_id": "1", "player_name": "Kairos", "alliance_name": "[Old SchooI®]", "might_current": 900}
APEX = {"player_id": "2", "player_name": "ΔPEX", "alliance_name": None, "might_current": 10}


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status, self.payload = status, payload

    async def json(self):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, params=None, **kwargs):
        return self.pages.get((params or {}).get("cursor"), FakeResponse(404))


def scan(pages, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    cog = ScanServeursCog.__new__(ScanServeursCog)
    cog.api_url, cog._scan_kind = "https://api.gge-tracker.com/api/v1", "daily"
    return asyncio.run(cog.scan_server(FakeSession(pages), "FR1", 1, 1))


def test_all_export_pages_are_read_and_sorted_by_might(monkeypatch):
    players, _ = scan(
        {
            None: FakeResponse(payload={"players": [APEX], "page": {"has_more": True, "next_cursor": "c2"}}),
            "c2": FakeResponse(payload={"players": [KAIROS], "page": {"has_more": False}}),
        },
        monkeypatch,
    )

    assert list(players) == ["Kairos", "ΔPEX"]
    assert players["Kairos"]["alliance"] == "Old SchooI®"
    assert players["ΔPEX"]["alliance"] == "Sans alliance"


def test_export_failing_after_page_one_saves_nothing(monkeypatch):
    # Avant, un scan interrompu après la page 1 était enregistré et écrasait le dernier scan complet.
    result = scan(
        {
            None: FakeResponse(payload={"players": [KAIROS], "page": {"has_more": True, "next_cursor": "c2"}}),
            "c2": FakeResponse(503),
        },
        monkeypatch,
    )

    assert result is None
