import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from cogs import cible
from cogs.cible import (
    LOOKUP_BATCH,
    OUTER_ENOUGH,
    OUTER_LOOKUPS,
    CastleTable,
    CibleCog,
    ScanContext,
    build_target,
    download_castle_rows,
    first_index_at_distance,
    format_level,
    join_level,
    left_recently,
    level_param,
    main_castle_of,
    outer_candidates,
    parse_amount,
    parse_castle_rows,
    passes_list_filters,
    pick_targets,
    read_every_page,
    read_outer_targets,
    split_level,
)

NO_LIMITS = {f"{k}_{b}": -1 for k in ("lvl", "pp", "dist", "honor", "glory", "loot") for b in ("min", "max")}


def castle_line(pid, name, kingdom, x, y, ctype):
    return json.dumps(
        {
            "player_id": pid,
            "player_name": name,
            "kingdom_id": kingdom,
            "position_x": x,
            "position_y": y,
            "castle_type": ctype,
        }
    )


def rows_of(*lines):
    return parse_castle_rows("\n".join(lines).encode())


# ---------------------------------------------------------------- castle table
def test_parse_skips_malformed_lines():
    body = "\n".join([castle_line("1", "A", 0, 10, 20, 1), "{ truncated", '{"player_id": "2"}', ""]).encode()
    assert parse_castle_rows(body) == [("1", "A", 0, 10, 20, 1)]


def test_table_finds_castles_by_id_then_by_name():
    table = CastleTable(
        rows_of(castle_line("1", "Alice", 0, 10, 20, 1), castle_line("1", "Alice", 2, 5, 6, 12)), "etag", 0.0
    )
    assert table.castles_of("1") == ((0, 10, 20, 1), (2, 5, 6, 12))
    assert table.castles_of(None, "ALICE") == table.castles_of("1")  # names are matched in lower case
    assert table.castles_of("999", "alice") == table.castles_of("1")  # unknown id: the name still finds him
    assert table.castles_of("999", "nobody") == ()
    assert main_castle_of(table.castles_of("1")) == (10, 20)
    assert main_castle_of(((2, 5, 6, 12),)) is None


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status, self._body, self.headers = status, body, headers or {}

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Answers /export/castles from a list of pages; counts the calls."""

    def __init__(self, pages, etag='W/"v1"', delay=0.0):
        self.pages, self.etag, self.delay = pages, etag, delay
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"headers": headers, "params": params})
        if (headers or {}).get("If-None-Match") == self.etag and not (params or {}).get("cursor"):
            return FakeResponse(304)
        index = int((params or {}).get("cursor") or 0)
        more = index + 1 < len(self.pages)
        return FakeResponse(
            200,
            self.pages[index],
            {"ETag": self.etag, "X-Has-More": str(more).lower(), "X-Next-Cursor": str(index + 1) if more else ""},
        )


PAGES = [
    "\n".join([castle_line("1", "Alice", 0, 10, 20, 1), castle_line("1", "Alice", 0, 12, 22, 4)]).encode(),
    castle_line("2", "Bob", 0, 300, 400, 1).encode(),
]


def test_download_follows_the_cursor_and_sends_the_etag_back():
    session = FakeSession(PAGES)
    rows, etag = asyncio.run(download_castle_rows(session, {"gge-server": "FR1"}))
    assert [r[0] for r in rows] == ["1", "1", "2"] and etag == 'W/"v1"'
    assert len(session.calls) == 2 and session.calls[1]["params"]["cursor"] == "1"

    # Same ETag again: the first page answers 304 and nothing else is read.
    session = FakeSession(PAGES)
    assert asyncio.run(download_castle_rows(session, {}, etag)) == (None, etag)
    assert len(session.calls) == 1


def test_download_raises_on_http_error():
    class Failing(FakeSession):
        def get(self, *args, **kwargs):
            return FakeResponse(503)

    with pytest.raises(RuntimeError):
        asyncio.run(download_castle_rows(Failing(PAGES), {}))


# ---------------------------------------------------------------- cache in the cog
def make_cog(session):
    return CibleCog(SimpleNamespace(session=session))


def test_ten_searches_on_a_cold_server_make_one_download():
    async def run():
        session = FakeSession(PAGES)
        cog = make_cog(session)
        tables = await asyncio.gather(*(cog.get_castle_table("FR1", {}) for _ in range(10)))
        assert all(t is tables[0] for t in tables) and tables[0] is not None
        return session

    assert len(asyncio.run(run()).calls) == 2  # the 2 pages of one download, not 20


def test_old_table_is_served_at_once_and_refreshed_in_the_background(monkeypatch):
    async def run():
        session = FakeSession(PAGES)
        cog = make_cog(session)
        first = await cog.get_castle_table("FR1", {})
        first.fetched_at -= cible.CASTLE_TABLE_TTL + 1  # one hour later
        calls_before = len(session.calls)
        again = await cog.get_castle_table("FR1", {})
        assert again is first and len(session.calls) == calls_before  # no wait for the caller
        await asyncio.gather(*cog._background_tasks)
        assert len(session.calls) == calls_before + 1  # the ETag matched: one 304, nothing re-parsed
        assert first.fetched_at > 0 and cog._castle_tables["FR1"] is first

    asyncio.run(run())


def test_failed_first_download_is_not_retried_on_every_search():
    class Failing(FakeSession):
        def get(self, *args, **kwargs):
            self.calls.append(1)
            return FakeResponse(503)

    async def run():
        session = Failing(PAGES)
        cog = make_cog(session)
        assert await cog.get_castle_table("FR1", {}) is None
        assert await cog.get_castle_table("FR1", {}) is None
        return session

    assert len(asyncio.run(run()).calls) == 1


def test_only_the_most_recent_servers_stay_in_memory():
    async def run():
        cog = make_cog(FakeSession(PAGES))
        for server in ("A", "B", "C", "D"):
            await cog.get_castle_table(server, {})
        return set(cog._castle_tables)

    kept = asyncio.run(run())
    assert len(kept) == cible.CASTLE_TABLE_MAX_SERVERS and "D" in kept and "A" not in kept


# ---------------------------------------------------------------- search helpers
def test_first_index_at_distance_binary_search():
    distances = [1.0, 2.0, 5.0, 9.0, 12.0, None, None]  # nearest first, accounts without a castle last

    async def at(i):
        return distances[i]

    async def run(minimum, size=len(distances)):
        return await first_index_at_distance(at, size, minimum)

    assert asyncio.run(run(5.0)) == 2
    assert asyncio.run(run(0.5)) == 0
    assert asyncio.run(run(12.5)) == 5  # past the last distance: the rows with no distance
    assert asyncio.run(run(5.0, size=2)) == 2  # bound smaller than the list: stops at the bound


def test_parse_amount_understands_what_players_type():
    assert [parse_amount(s) for s in ("10M", "500k", "1.5m", "1,5M", "2B", " 3 K ")] == [
        10_000_000,
        500_000,
        1_500_000,
        1_500_000,
        2_000_000_000,
        3_000,
    ]
    assert [parse_amount(s) for s in ("5000", "10 000 000", "1,000,000", "1.000.000", "1 000")] == [
        5000,
        10_000_000,
        1_000_000,
        1_000_000,
        1000,
    ]
    assert [parse_amount(s) for s in ("", "  ", "-1")] == [-1, -1, -1]  # no limit
    for bad in ("abc", "1.5", "1,5", "10x", "-5", "1k5", "m"):
        with pytest.raises(ValueError):
            parse_amount(bad)


def test_level_modal_values_round_trip_through_the_stored_scale():
    # (level, legendary) typed -> stored scale used by the search (1-70 classic, 71-1020 = 70 + legendary)
    assert join_level(60, -1, "min") == 60 and join_level(-1, -1, "min") == -1
    assert join_level(-1, 900, "min") == 970 and join_level(50, 100, "min") == 170  # legendary wins
    assert join_level(60, -1, "max") == 60 and join_level(70, -1, "max") == -1  # level 70 = no cap
    assert join_level(-1, 0, "max") == 70  # legendary 0 = classic players only
    assert join_level(-1, 950, "max") == 1020 and join_level(60, 100, "max") == 170
    for stored in (-1, 1, 60, 69, 70, 71, 170, 970, 1020):
        for bound in ("min", "max"):
            assert join_level(*split_level(stored, bound), bound) == stored
    assert split_level(170, "min") == (-1, 100) and split_level(70, "max") == (-1, 0)
    assert [format_level(n) for n in (-1, 60, 70, 170)] == ["♾️", "60", "70", "70/100"]


def test_read_every_page_reads_the_whole_list_up_to_the_limit():
    total = 250  # 3 pages of 100

    def pages(limit):
        asked = []

        async def load_page(n):
            asked.append(n)
            return [n]

        return asyncio.run(read_every_page(load_page, lambda: total, limit)), sorted(asked)

    assert pages(50) == ([[1], [2], [3]], [1, 2, 3])
    assert pages(2) == ([[1], [2]], [1, 2])  # capped
    total = 0
    assert pages(50) == ([[1]], [1])  # nothing to read after the first page


def test_level_param_uses_the_api_level_slash_legendary_syntax():
    assert [level_param(n) for n in (1, 60, 69)] == ["1", "60", "69"]
    assert [level_param(n) for n in (70, 71, 120, 970, 1020)] == ["70/0", "70/1", "70/50", "70/900", "70/950"]
    assert level_param(5000) == "70/950"  # the API ignores a legendary level above 950


def make_ctx(mode, table=None, a_castles=None, **config):
    return ScanContext(
        config={**NO_LIMITS, **config},
        mode=mode,
        attacker="me",
        a_main=(100, 100),
        a_castles=a_castles or {},
        table=table,
        excluded=["the wolves"],
    )


def player(name="Target", **fields):
    row = {
        "player_id": "7",
        "player_name": name,
        "alliance_name": "Some Alliance",
        "level": 70,
        "legendary_level": 50,
        "might_current": "5000000",
        "honor": 2000,
        "loot_current": "1000",
        "current_fame": 300,
        "calculated_distance": 40.0,
        "castles": [[130, 140, 1], [101, 105, 4], [300, 300, 4]],
        "peace_disabled_at": None,
    }
    row.update(fields)
    return row


def test_main_mode_reads_coordinates_from_the_row_and_filters_on_the_api_distance():
    target = build_target(player(), make_ctx("main"))
    assert target["places"] == [(0, 1, 130, 140, 40.0)] and target["dist"] == 40.0
    assert build_target(player(), make_ctx("main", dist_max=30)) is None
    assert build_target(player(), make_ctx("main", dist_min=50)) is None
    assert build_target(player(calculated_distance=None), make_ctx("main")) is None  # no known castle


def test_player_filters_and_exclusions():
    assert build_target(player(), make_ctx("main", lvl_min=121)) is None  # 70 + 50 legendary = 120
    assert build_target(player(), make_ctx("main", lvl_min=120, pp_max=4_000_000)) is None
    assert build_target(player(alliance_name="The Wolves"), make_ctx("main")) is None  # excluded alliance
    assert build_target(player(name="Me"), make_ctx("main")) is None  # never the searcher himself


def test_outposts_mode_measures_each_outpost_from_the_searcher():
    target = build_target(player(), make_ctx("outposts"))
    assert [(c[2], c[3]) for c in target["places"]] == [(101, 105), (300, 300)]
    assert target["places"][0][4] == pytest.approx(5.1, abs=0.05) and target["dist"] == target["places"][0][4]
    # the distance limits are about the outposts, not about the main castle
    near = build_target(player(), make_ctx("outposts", dist_max=10))
    assert [(c[2], c[3]) for c in near["places"]] == [(101, 105)]
    assert build_target(player(castles=[[130, 140, 1]]), make_ctx("outposts")) is None  # no outpost


def test_a_kingdom_search_shows_only_that_kingdoms_castle_measured_from_mine_there():
    table = CastleTable(
        rows_of(
            castle_line("7", "Target", 0, 130, 140, 1),
            castle_line("7", "Target", 2, 50, 60, 12),
            castle_line("7", "Target", 3, 70, 80, 12),
        ),
        None,
        0.0,
    )
    ice = make_ctx("ice", table=table, a_castles={2: [(50, 70)]})
    target = build_target(player(), ice)
    assert [(c[0], c[4]) for c in target["places"]] == [(2, 10.0)] and target["dist"] == 10.0
    assert build_target(player(player_id="404", name="Nobody"), ice) is None  # not in the table
    assert build_target(player(), make_ctx("ice")) is None  # no table at all
    assert build_target(player(), make_ctx("sands", table=table)) is None  # no castle in the Burning Sands
    # no castle of mine there: no distance, and so nothing to limit
    peaks = build_target(player(), make_ctx("peaks", table=table, dist_max=5))
    assert peaks["places"][0][4] is None and peaks["dist"] is None
    # my castle is there: the distance limits are about that kingdom's map
    assert build_target(player(), make_ctx("ice", table=table, a_castles={2: [(50, 70)]}, dist_max=5)) is None
    assert build_target(player(), make_ctx("ice", table=table, a_castles={2: [(50, 70)]}, dist_min=5)) is not None


def test_alliance_wall_warning():
    assert build_target(player(alliance_name="Repos total"), make_ctx("main"))["wall_warning"] is True
    assert build_target(player(), make_ctx("main"))["wall_warning"] is False


def test_a_rerun_never_shows_a_player_the_earlier_scans_showed():
    pool = [{"id": i} for i in range(25)]
    seen: set = set()
    first, second = pick_targets(pool, seen), pick_targets(pool, seen)
    assert len(first) == len(second) == 10
    assert not {c["id"] for c in first} & {c["id"] for c in second}
    assert seen == {c["id"] for c in first + second}


def test_when_the_pool_runs_out_the_round_starts_over_without_duplicates():
    pool = [{"id": i} for i in range(25)]
    seen: set = set()
    pick_targets(pool, seen)
    pick_targets(pool, seen)
    third = pick_targets(pool, seen)  # only 5 fresh players left: filled up with already shown ones
    assert len(third) == 10
    assert len({c["id"] for c in third}) == 10
    assert seen == {c["id"] for c in third}
    assert len(pick_targets([{"id": 1}, {"id": 2}], set())) == 2  # fewer players than the limit: all of them


# ---------------------------------------------------------------- another kingdom, from the castle table
def outer_table():
    return CastleTable(
        rows_of(
            castle_line("1", "Near", 2, 50, 70, 12),
            castle_line("2", "Far", 2, 90, 70, 12),
            castle_line("3", "Mid", 2, 60, 70, 12),
            castle_line("4", "Elsewhere", 3, 50, 60, 12),
        ),
        None,
        0.0,
    )


def test_outer_candidates_are_the_holders_of_that_kingdom_nearest_first():
    table, no_limit = outer_table(), dict(NO_LIMITS)
    assert outer_candidates(table, 2, [(50, 60)], no_limit) == ["Near", "Mid", "Far"]  # 10, 14.1 and 41.2 leagues
    assert outer_candidates(table, 2, [(50, 60)], {**no_limit, "dist_max": 20}) == ["Near", "Mid"]
    assert sorted(outer_candidates(table, 2, None, {**no_limit, "dist_max": 20})) == ["Far", "Mid", "Near"]  # no limit
    assert outer_candidates(table, 3, None, no_limit) == ["Elsewhere"]
    assert outer_candidates(table, 4, None, no_limit) == []


def test_a_lone_profile_gets_the_filters_the_list_applies_on_the_server():
    ctx, future, past = make_ctx("ice"), "2999-01-01T00:00:00.000Z", "2000-01-01T00:00:00.000Z"
    assert passes_list_filters(player(peace_disabled_at=future), ctx)
    ctx.show_doves = False
    assert not passes_list_filters(player(peace_disabled_at=future), ctx)
    assert passes_list_filters(player(peace_disabled_at=past), ctx) and passes_list_filters(player(), ctx)
    ctx.only_with_alliance = True
    assert not passes_list_filters(player(alliance_name=""), ctx)
    ctx.target_alliance = "some alliance"
    assert passes_list_filters(player(), ctx) and not passes_list_filters(player(alliance_name="Other"), ctx)


def test_left_recently_needs_no_alliance_and_a_recent_departure():
    def left(days_ago, **fields):
        date = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
        history = [{"old_alliance_id": "9", "new_alliance_id": None, "date": date}]
        return {"alliance_name": None, "alliance_history": history, **fields}

    assert left_recently(left(3), 7) and not left_recently(left(20), 7)
    assert not left_recently(left(3, alliance_name="Wolves"), 7)
    assert not left_recently({"alliance_name": None, "alliance_history": []}, 7)
    ctx = make_ctx("ice")
    ctx.left_days = 7
    assert passes_list_filters(left(3), ctx) and not passes_list_filters(left(20), ctx)


def test_outer_search_reads_profiles_until_enough_new_players_pass(monkeypatch):
    monkeypatch.setattr(cible, "LOOKUP_PAUSE", 0)
    rows = [castle_line(str(i), f"P{i}", 2, 50, 60 + i, 12) for i in range(80)]
    ctx = make_ctx("ice", table=CastleTable(rows_of(*rows), None, 0.0))
    asked = []

    async def lookup(name):
        asked.append(name)
        return player(name, player_id=name[1:]), True

    names = [f"P{i}" for i in range(80)]
    targets = asyncio.run(read_outer_targets(names, lookup, ctx, set()))
    assert OUTER_ENOUGH <= len(targets) < OUTER_ENOUGH + LOOKUP_BATCH and len(asked) == len(targets)
    # players an earlier scan showed come along but do not count: the search reads further
    seen = {str(i) for i in range(10)}
    targets = asyncio.run(read_outer_targets(names, lookup, ctx, seen))
    assert sum(t["id"] not in seen for t in targets) >= OUTER_ENOUGH
    assert len(targets) >= OUTER_ENOUGH + len(seen)


def test_outer_search_stops_after_too_many_requests_but_cached_profiles_are_free(monkeypatch):
    monkeypatch.setattr(cible, "LOOKUP_PAUSE", 0)
    names, asked = [f"N{i}" for i in range(200)], []

    def lookup_returning(requested):
        async def lookup(name):
            asked.append(name)
            return None, requested

        return lookup

    asyncio.run(read_outer_targets(names, lookup_returning(True), make_ctx("ice"), set()))
    assert OUTER_LOOKUPS <= len(asked) < OUTER_LOOKUPS + LOOKUP_BATCH
    asked.clear()
    asyncio.run(read_outer_targets(names, lookup_returning(False), make_ctx("ice"), set()))
    assert len(asked) == len(names)
