import asyncio
import json
import logging
import math
import random
import re
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

import observability as obs
import utils
from emojis import emo
from utils import (
    CONFIG_DIR,
    GuardedView,
    alliance_autocomplete,
    edit_view_message,
    format_num,
    get_api_headers,
    get_server_config,
    joueur_autocomplete,
    neutralize,
    prompt_vote_if_lucky,
    setup_embed_footer,
    t,
)

logger = logging.getLogger("GGE_Bot")

API = "https://api.gge-tracker.com/api/v1"

RERUN_COOLDOWN = 20.0  # seconds between two "Rerun scan" clicks of the same user

# What a search looks for: the player's main castle, his outposts, or his castle in one of the other kingdoms.
OUTER_KINGDOMS = {"sands": 1, "ice": 2, "peaks": 3, "storm": 4}  # target type -> the API's kingdom_id
TARGET_TYPES = ("main", "outposts", *OUTER_KINGDOMS)
MAIN_CASTLE, OUTPOST = 1, 4  # castle_type values of the API

PAGE_SIZE = 100  # players per /players page (API maximum)
MAX_PAGES = 6  # pages read for one search
OUTPOST_MAX_PAGES = 50  # outposts search reads every castle holder (about 4,300 on a big server)
# Another kingdom starts from the castle table (the /players list barely knows those players) and asks for the profile of
# each candidate, which costs API quota: cached profiles are free, the others are paced.
OUTER_ENOUGH = 15  # stop once this many new players pass every rule
OUTER_LOOKUPS = 45  # ...or after this many profile requests
LOOKUP_BATCH = 3  # profile requests at the same time
LOOKUP_PAUSE = 0.5  # seconds between two batches: the API allows 30 requests per 5 s, shared with every command
PROFILE_TTL = 600  # seconds a fetched profile is reused
PROFILE_CACHE_MAX = 3000
ENOUGH_CANDIDATES = 60  # stop reading pages once this many players pass every filter
SHOWN_TARGETS = 10
PLACES_SHOWN = 4  # outposts / other-kingdom castles listed under a target

# Alliances whose name announces a rest / mourning / hospital period get a warning on the target.
WALL_WORDS = ("repos", "deuil", "hospitalisé", "rest", "hospital", "mourning", "ruhe", "krankenhaus")

# Castle table: every castle of a server (/export/castles, ~80 000 rows and ~20 MB on a big server).
CASTLE_TABLE_TTL = 3600  # older than this it is still served, and refreshed in the background
CASTLE_TABLE_RETRY = 300  # seconds before trying again after a failed refresh
CASTLE_TABLE_FULL_REFRESH = 6 * 3600  # re-download even if the ETag says "unchanged"
CASTLE_TABLE_MAX_SERVERS = 3  # tables kept in memory, least recently used dropped first
CASTLE_EXPORT_MAX_PAGES = 100  # safety net on the pagination loop


def parse_castle_rows(body: bytes) -> list[tuple]:
    """ndjson page of /export/castles -> (player_id, name, kingdom, x, y, type); malformed lines are skipped."""
    rows = []
    for line in body.splitlines():
        try:
            c = json.loads(line)
            rows.append(
                (
                    str(c["player_id"]),
                    str(c.get("player_name") or ""),
                    int(c["kingdom_id"]),
                    int(c["position_x"]),
                    int(c["position_y"]),
                    int(c["castle_type"]),
                )
            )
        except (ValueError, KeyError, TypeError):
            continue
    return rows


async def download_castle_rows(session, headers, etag=None):
    """Whole /export/castles of a server. Returns (rows, etag), or (None, etag) when `etag` is still current."""
    rows, cursor, new_etag = [], None, None
    for page in range(CASTLE_EXPORT_MAX_PAGES):
        params = {"limit": 5000, "format": "ndjson"}
        if cursor:
            params["cursor"] = cursor
        page_headers = {**headers, "If-None-Match": etag} if (page == 0 and etag) else headers
        async with session.get(f"{API}/export/castles", headers=page_headers, params=params, timeout=60) as r:
            if r.status == 304:
                return None, etag
            if r.status != 200:
                raise RuntimeError(f"/export/castles : HTTP {r.status}")
            if page == 0:
                new_etag = r.headers.get("ETag")
            body = await r.read()
            cursor = r.headers.get("X-Next-Cursor")
            more = r.headers.get("X-Has-More", "").lower() == "true"
        # In a thread, line by line: the event loop keeps its turns while ~4 MB of JSON is parsed.
        rows.extend(await asyncio.to_thread(parse_castle_rows, body))
        if not (more and cursor):
            return rows, new_etag
    raise RuntimeError("/export/castles : too many pages")


class CastleTable:
    """Every castle of one server indexed by owner: player_id -> ((kingdom, x, y, type), ...)."""

    __slots__ = ("by_player", "by_name", "by_kingdom", "names", "etag", "fetched_at", "full_at", "used_at")

    def __init__(self, rows, etag, now):
        acc: dict[str, list] = {}
        self.by_name: dict[str, str] = {}
        self.names: dict[str, str] = {}  # player_id -> name
        for player_id, name, kingdom, x, y, ctype in rows:
            acc.setdefault(player_id, []).append((kingdom, x, y, ctype))
            self.by_name[name.lower()] = player_id
            self.names[player_id] = name
        self.by_player = {pid: tuple(castles) for pid, castles in acc.items()}
        self.by_kingdom: dict[int, list[str]] = {}  # kingdom -> ids of the players holding a castle there
        for pid, castles in self.by_player.items():
            for kingdom in {c[0] for c in castles}:
                self.by_kingdom.setdefault(kingdom, []).append(pid)
        self.etag = etag
        self.fetched_at = self.full_at = self.used_at = now

    def castles_of(self, player_id=None, name=None):
        castles = self.by_player.get(str(player_id)) if player_id is not None else None
        if castles is None and name:
            castles = self.by_player.get(self.by_name.get(name.lower()))
        return castles or ()


def main_castle_of(castles):
    """(x, y) of the main castle (Great Empire, type 1) among (kingdom, x, y, type) tuples, or None."""
    return next(((x, y) for kingdom, x, y, ctype in castles if kingdom == 0 and ctype == MAIN_CASTLE), None)


def castle_distance(a, b) -> float:
    """Straight-line distance between two map positions, rounded like the API does."""
    return round(math.hypot(a[0] - b[0], a[1] - b[1]), 1)


async def read_every_page(load_page, total_items, limit):
    """Rows of every page of a list, read together: `load_page(n)` gives page n (1-based), and `total_items()` the
    size of the list once page 1 has been read. At most `limit` pages."""
    first = await load_page(1)
    last = min(math.ceil(total_items() / PAGE_SIZE), limit)
    return [first, *await asyncio.gather(*(load_page(n) for n in range(2, last + 1)))]


def level_param(limit: int) -> str:
    """Wizard level (1-70 classic, 71-1020 = 70 + legendary 1-950) in the API's `level/legendary` syntax:
    `minLevel=70/900` is level 70 with legendary >= 900. Without the `/`, only the classic level is filtered."""
    limit = min(limit, 1020)
    return str(limit) if limit < 70 else f"70/{limit - 70}"


AMOUNT_SUFFIXES = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_amount(text: str) -> int:
    """What a player types in a limit field -> a whole number: '10M' = 10000000, '1,5k' = 1500, '1 000 000' = 1000000.
    Empty or '-1' = no limit (-1). Raises ValueError for anything else."""
    s = "".join(text.lower().split()).replace("_", "")
    if s in ("", "-1"):
        return -1
    if short := re.fullmatch(r"(\d+(?:[.,]\d+)?)([kmb])", s):
        return round(float(short[1].replace(",", ".")) * AMOUNT_SUFFIXES[short[2]])
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+|\d+", s):  # thousands separated by a dot or a comma
        return int(s.replace(",", "").replace(".", ""))
    raise ValueError(text)


def limit_text(value: int) -> str:
    """A stored limit as pre-filled in a field: nothing for 'no limit'."""
    return "" if value == -1 else str(value)


def split_level(stored: int, bound: str) -> tuple[int, int]:
    """Stored wizard level (1-70 classic, 71-1020 = 70 + legendary 1-950) -> (level, legendary) for the level modal,
    -1 = field left empty. A maximum of exactly 70 means 'no legendary', so legendary 0."""
    if stored < 0:
        return -1, -1
    if stored > 70 or (stored == 70 and bound == "max"):
        return -1, stored - 70
    return stored, -1


def join_level(level: int, legendary: int, bound: str) -> int:
    """(level 1-70, legendary 0-950) typed in the level modal, -1 = empty -> stored wizard level.
    A legendary limit wins over a level below 70: legendary players are all level 70."""
    if bound == "min":
        return 70 + legendary if legendary > 0 else level
    if legendary >= 0:
        return 70 + legendary
    return level if level < 70 else -1  # 'up to level 70' with no legendary limit is no limit


def format_level(stored: int) -> str:
    """Stored wizard level for the summary: '60', '70', or '70/120' (level 70, legendary 120)."""
    if stored == -1:
        return "♾️"
    return str(stored) if stored <= 70 else f"70/{stored - 70}"


async def first_index_at_distance(distance_at, size, minimum):
    """Index of the first row, in a list sorted by distance (rows with no distance last), whose distance is
    >= `minimum`; `size` if none. `distance_at(i)` returns the distance of row i or None. ~log2(size) calls."""
    lo, hi = 0, size
    while lo < hi:
        mid = (lo + hi) // 2
        d = await distance_at(mid)
        if d is not None and d < minimum:
            lo = mid + 1
        else:
            hi = mid
    return lo


def out_of_range(value, low, high) -> bool:
    return (low != -1 and value < low) or (high != -1 and value > high)


@dataclass
class ScanContext:
    config: dict  # the user's rules, -1 = no limit
    mode: str  # one of TARGET_TYPES
    attacker: str  # lower-case name of the player who searches
    a_main: tuple  # (x, y) of his main castle
    a_castles: dict  # his castles per kingdom: kingdom -> [(x, y), ...]
    table: CastleTable | None
    excluded: list  # lower-case names of the alliances to leave out
    # What /players filters on its own side; a profile fetched alone needs them checked here (passes_list_filters)
    show_doves: bool = True
    only_with_alliance: bool = False
    target_alliance: str | None = None
    left_days: int = -1  # no alliance now, left one within this many days


def kingdom_places(castles, kingdom, mine, cfg) -> list:
    """[(kingdom, castle_type, x, y, distance or None)] of one kingdom among (kingdom, x, y, type) tuples, nearest first.

    Measured from `mine` (my castles there) and kept inside the distance limits. Without a castle of mine there is no
    distance, so nothing to limit."""
    places = []
    for k, x, y, ctype in castles:
        if k != kingdom:
            continue
        d = min(castle_distance(m, (x, y)) for m in mine) if mine else None
        if d is None or not out_of_range(d, cfg["dist_min"], cfg["dist_max"]):
            places.append((k, ctype, x, y, d))
    places.sort(key=lambda c: (c[4] is None, c[4] or 0))
    return places


def build_target(p: dict, ctx: ScanContext):
    """One /players row -> the target to display, or None when it does not match the rules or has no castle to show.

    places = [(kingdom, castle_type, x, y, distance or None)]: what the search is about, listed under the target."""
    cfg = ctx.config
    name = p.get("player_name") or p.get("name") or ""
    if not name or name.lower() == ctx.attacker:
        return None
    alliance = str(p.get("alliance_name") or "")
    if alliance.lower() in ctx.excluded:
        return None

    level, legendary = int(p.get("level") or 0), int(p.get("legendary_level") or 0)
    might, honor = int(p.get("might_current") or 0), int(p.get("honor") or 0)
    loot = int(p.get("loot_current") or 0)
    glory = int(p.get("current_fame", p.get("highest_fame")) or 0)
    for value, key in (
        (level + legendary, "lvl"),
        (might, "pp"),
        (honor, "honor"),
        (loot, "loot"),
        (glory, "glory"),
    ):
        if out_of_range(value, cfg[f"{key}_min"], cfg[f"{key}_max"]):
            return None

    # Great Empire castles carried by the row: (x, y, type)
    row_castles = [(int(c[0]), int(c[1]), int(c[2])) for c in (p.get("castles") or []) if len(c) >= 3]
    dist = float(p.get("calculated_distance") or 0)  # main castle to main castle, computed by the API

    if ctx.mode == "main":
        if not dist or out_of_range(dist, cfg["dist_min"], cfg["dist_max"]):
            return None
        main = next(((x, y) for x, y, ctype in row_castles if ctype == MAIN_CASTLE), None)
        if main is None and ctx.table:
            main = main_castle_of(ctx.table.castles_of(p.get("player_id"), name))
        places = [(0, MAIN_CASTLE, main[0], main[1], dist)] if main else []
    elif ctx.mode == "outposts":
        places = [
            (0, OUTPOST, x, y, castle_distance(ctx.a_main, (x, y))) for x, y, ctype in row_castles if ctype == OUTPOST
        ]
        places = [c for c in places if not out_of_range(c[4], cfg["dist_min"], cfg["dist_max"])]
        places.sort(key=lambda c: c[4])
        dist = places[0][4] if places else 0
    else:  # one of the other kingdoms: his castle there, measured from mine in the same kingdom
        kingdom = OUTER_KINGDOMS[ctx.mode]
        castles = ctx.table.castles_of(p.get("player_id"), name) if ctx.table else ()
        places = kingdom_places(castles, kingdom, ctx.a_castles.get(kingdom), cfg)
        dist = places[0][4] if places else None

    if not places and ctx.mode != "main":
        return None
    return {
        "id": p.get("player_id") or name,
        "name": name,
        "alliance": alliance,
        "lvl": level,
        "leg": legendary,
        "pp": might,
        "honor": honor,
        "glory": glory,
        "loot": loot,
        "dist": dist,
        "places": places[:PLACES_SHOWN],
        "wall_warning": any(word in alliance.lower() for word in WALL_WORDS),
        "peace_disabled_at": p.get("peace_disabled_at", "null"),
    }


def pick_targets(candidates: list, seen: set, limit: int = SHOWN_TARGETS) -> list:
    """`limit` random targets, the ones no earlier scan of this message showed first. `seen` is updated in place.

    When fewer than `limit` fresh ones are left the round starts over: seen is emptied and topped up with old ones."""
    fresh = [c for c in candidates if c["id"] not in seen]
    random.shuffle(fresh)
    picked = fresh[:limit]
    if len(picked) < limit:
        seen.clear()
        old = [c for c in candidates if c not in picked]
        random.shuffle(old)
        picked += old[: limit - len(picked)]
    seen.update(c["id"] for c in picked)
    return picked


def parse_time(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def under_dove(peace_disabled_at) -> bool:
    """True while the protection of a player (his dove) is still active."""
    moment = parse_time(peace_disabled_at)
    return bool(moment and moment > discord.utils.utcnow())


def left_recently(profile: dict, days: int) -> bool:
    """No alliance now, and the last time he left one (alliance_history, newest first) was within `days` days."""
    if profile.get("alliance_name"):
        return False
    for event in profile.get("alliance_history") or []:
        if event.get("new_alliance_id") is None:
            moment = parse_time(event.get("date"))
            return bool(moment and (discord.utils.utcnow() - moment).days <= days)
    return False


def passes_list_filters(profile: dict, ctx: ScanContext) -> bool:
    """What /players filters on the server, checked on a profile fetched on its own."""
    alliance = str(profile.get("alliance_name") or "")
    if ctx.only_with_alliance and not alliance:
        return False
    if ctx.target_alliance and alliance.lower() != ctx.target_alliance.lower():
        return False
    if not ctx.show_doves and under_dove(profile.get("peace_disabled_at")):
        return False
    return ctx.left_days == -1 or left_recently(profile, ctx.left_days)


def outer_candidates(table: CastleTable, kingdom: int, mine, cfg: dict) -> list[str]:
    """Names of the players holding a castle in `kingdom` inside the distance limits.

    Nearest first when I have a castle there to measure from, in random order otherwise."""
    found = []
    for pid in table.by_kingdom.get(kingdom, ()):
        places = kingdom_places(table.by_player[pid], kingdom, mine, cfg)
        if places:
            found.append((places[0][4], table.names[pid]))
    if mine:
        found.sort()
    else:
        random.shuffle(found)
    return [name for _, name in found]


async def read_outer_targets(names: list[str], lookup, ctx: ScanContext, seen: set) -> list:
    """The profile of each name, in order, until OUTER_ENOUGH new players pass every rule or OUTER_LOOKUPS requests are made.

    `lookup(name)` returns (profile or None, True when it took an API request)."""
    targets, fresh, requests = [], 0, 0
    for i in range(0, len(names), LOOKUP_BATCH):
        if fresh >= OUTER_ENOUGH or requests >= OUTER_LOOKUPS:
            break
        answers = await asyncio.gather(*(lookup(name) for name in names[i : i + LOOKUP_BATCH]))
        for profile, requested in answers:
            requests += requested
            if profile and passes_list_filters(profile, ctx) and (target := build_target(profile, ctx)):
                targets.append(target)
                fresh += target["id"] not in seen
        if any(requested for _, requested in answers):
            await asyncio.sleep(LOOKUP_PAUSE)
    return targets


# =======================================================
# 🎛️ UI COMPONENTS : SEARCH ENGINE WIZARD
# =======================================================
class WizardButton(discord.ui.Button):
    def __init__(
        self, label, step_target, wizard, action="ignore", style=discord.ButtonStyle.primary, row=0, emoji=None
    ):
        super().__init__(label=label, style=style, row=row, emoji=emoji)
        self.step_target = step_target
        self.wizard = wizard
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        if self.action == "ignore_lvl":
            self.wizard.config["lvl_min"], self.wizard.config["lvl_max"] = -1, -1
        elif self.action == "ignore_pp":
            self.wizard.config["pp_min"], self.wizard.config["pp_max"] = -1, -1
        elif self.action == "ignore_dist":
            self.wizard.config["dist_min"], self.wizard.config["dist_max"] = -1, -1
        elif self.action == "ignore_honor":
            self.wizard.config["honor_min"], self.wizard.config["honor_max"] = -1, -1
        elif self.action == "ignore_glory":
            self.wizard.config["glory_min"], self.wizard.config["glory_max"] = -1, -1
        elif self.action == "ignore_loot":
            self.wizard.config["loot_min"], self.wizard.config["loot_max"] = -1, -1

        self.wizard.step = self.step_target
        await self.wizard.update_view(interaction)


class CustomMinMaxModal(discord.ui.Modal):
    def __init__(self, title, ph_min, ph_max, wizard, key_min, key_max, next_step, langue="en"):
        super().__init__(title=title)
        self.wizard = wizard
        self.key_min = key_min
        self.key_max = key_max
        self.next_step = next_step
        self.langue = langue

        lbl_min = t(langue, "wizard_modal_min", defaut="Minimum (empty = no min)")
        lbl_max = t(langue, "wizard_modal_max", defaut="Maximum (empty = no max)")

        self.val_min = discord.ui.TextInput(
            label=lbl_min, placeholder=ph_min, required=False, default=limit_text(wizard.config.get(key_min, -1))
        )
        self.val_max = discord.ui.TextInput(
            label=lbl_max, placeholder=ph_max, required=False, default=limit_text(wizard.config.get(key_max, -1))
        )
        self.add_item(self.val_min)
        self.add_item(self.val_max)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            new_min, new_max = parse_amount(self.val_min.value), parse_amount(self.val_max.value)
        except ValueError:
            err = t(
                self.langue,
                "wizard_err_nan",
                defaut="❌ Invalid values. Use numbers like 5000000, 5M or 500k (leave empty to ignore).",
            )
            return await interaction.response.send_message(err, ephemeral=True)
        self.wizard.config[self.key_min], self.wizard.config[self.key_max] = new_min, new_max
        self.wizard.step = self.next_step
        await self.wizard.update_view(interaction)


class LevelModal(discord.ui.Modal):
    """Level (1-70) and legendary level (0-950) typed apart, stored as the single wizard scale (see join_level)."""

    def __init__(self, title, wizard, next_step, langue="en"):
        super().__init__(title=title)
        self.wizard = wizard
        self.next_step = next_step
        self.langue = langue

        level_min, legendary_min = split_level(wizard.config.get("lvl_min", -1), "min")
        level_max, legendary_max = split_level(wizard.config.get("lvl_max", -1), "max")
        self.level_inputs = [
            discord.ui.TextInput(
                label=t(langue, "wizard_lvl_min", defaut="Minimum level (1-70, empty = any)"),
                placeholder="Ex: 60",
                required=False,
                max_length=4,
                default=limit_text(level_min),
            ),
            discord.ui.TextInput(
                label=t(langue, "wizard_lvl_max", defaut="Maximum level (1-70, empty = any)"),
                placeholder="Ex: 70",
                required=False,
                max_length=4,
                default=limit_text(level_max),
            ),
            discord.ui.TextInput(
                label=t(langue, "wizard_leg_min", defaut="Minimum legendary level (0-950)"),
                placeholder="Ex: 100",
                required=False,
                max_length=4,
                default=limit_text(legendary_min),
            ),
            discord.ui.TextInput(
                label=t(langue, "wizard_leg_max", defaut="Maximum legendary level (0 = none)"),
                placeholder="Ex: 500",
                required=False,
                max_length=4,
                default=limit_text(legendary_max),
            ),
        ]
        for field in self.level_inputs:
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            level_min, level_max, legendary_min, legendary_max = (parse_amount(f.value) for f in self.level_inputs)
            valid = all(v == -1 or 1 <= v <= 70 for v in (level_min, level_max)) and all(
                v == -1 or 0 <= v <= 950 for v in (legendary_min, legendary_max)
            )
        except ValueError:
            valid = False
        if not valid:
            err = t(
                self.langue,
                "wizard_err_levels",
                defaut="❌ Invalid levels. Level: 1 to 70, legendary level: 0 to 950 (leave empty to ignore).",
            )
            return await interaction.response.send_message(err, ephemeral=True)
        self.wizard.config["lvl_min"] = join_level(level_min, legendary_min, "min")
        self.wizard.config["lvl_max"] = join_level(level_max, legendary_max, "max")
        self.wizard.step = self.next_step
        await self.wizard.update_view(interaction)


class CustomTextModal(discord.ui.Modal):
    def __init__(self, title, label, placeholder, wizard, key_to_update, next_step):
        super().__init__(title=title)
        self.wizard = wizard
        self.key_to_update = key_to_update
        self.next_step = next_step

        self.val_input = discord.ui.TextInput(
            label=label,
            placeholder=placeholder,
            required=False,
            max_length=300,
            default=wizard.config.get(key_to_update, ""),
        )
        self.add_item(self.val_input)

    async def on_submit(self, interaction: discord.Interaction):
        self.wizard.config[self.key_to_update] = self.val_input.value
        self.wizard.step = self.next_step
        await self.wizard.update_view(interaction)


class ToggleButton(discord.ui.Button):
    def __init__(
        self,
        key,
        wizard,
        label_on,
        label_off,
        emoji_on=None,
        emoji_off=None,
        style_on=discord.ButtonStyle.success,
        style_off=discord.ButtonStyle.secondary,
        row=0,
    ):
        self.wizard = wizard
        self.key = key
        self.label_on = label_on
        self.label_off = label_off
        self.emoji_on = emoji_on
        self.emoji_off = emoji_off
        is_on = self.wizard.config.get(key, False)
        super().__init__(
            label=label_on if is_on else label_off,
            emoji=emoji_on if is_on else emoji_off,
            style=style_on if is_on else style_off,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction):
        self.wizard.config[self.key] = not self.wizard.config[self.key]
        is_on = self.wizard.config[self.key]
        self.label = self.label_on if is_on else self.label_off
        self.emoji = self.emoji_on if is_on else self.emoji_off
        self.style = discord.ButtonStyle.success if is_on else discord.ButtonStyle.secondary
        await self.wizard.update_view(interaction)


class CycleButton(discord.ui.Button):
    def __init__(self, key, wizard, states, row=0):
        self.wizard = wizard
        self.key = key
        self.states = states

        current_val = self.wizard.config.get(key, states[0]["value"])
        current_state = next((s for s in states if s["value"] == current_val), states[0])

        super().__init__(
            label=current_state["label"], emoji=current_state.get("emoji"), style=current_state["style"], row=row
        )

    async def callback(self, interaction: discord.Interaction):
        current_val = self.wizard.config.get(self.key, self.states[0]["value"])
        current_idx = next((i for i, s in enumerate(self.states) if s["value"] == current_val), 0)
        next_idx = (current_idx + 1) % len(self.states)
        next_state = self.states[next_idx]

        self.wizard.config[self.key] = next_state["value"]
        self.label = next_state["label"]
        self.emoji = next_state.get("emoji")
        self.style = next_state["style"]
        await self.wizard.update_view(interaction)


class WorldSelect(discord.ui.Select):
    """Step 0: where the targets are looked for, the current choice preselected."""

    def __init__(self, wizard):
        current = wizard.config.get("target_type", "main")
        icons = {
            "main": emo("e_dungeon0"),
            "outposts": "⛺",
            **{k: emo(f"e_dungeon{i}") for k, i in OUTER_KINGDOMS.items()},
        }
        super().__init__(
            options=[
                discord.SelectOption(
                    label=wizard.type_label(kind), value=kind, emoji=icons[kind], default=kind == current
                )
                for kind in TARGET_TYPES
            ]
        )
        self.wizard = wizard

    async def callback(self, interaction: discord.Interaction):
        self.wizard.config["target_type"] = self.values[0]
        await self.wizard.update_view(interaction)


class TargetWizard(GuardedView):
    def __init__(self, user_id, langue="en", current_config=None):
        super().__init__(timeout=600)
        self.user_id = user_id
        self.message = None
        self.langue = langue
        self.config = current_config or {
            "lvl_min": -1,
            "lvl_max": -1,
            "pp_min": -1,
            "pp_max": -1,
            "dist_min": -1,
            "dist_max": -1,
            "honor_min": -1,
            "honor_max": -1,
            "glory_min": -1,
            "glory_max": -1,
            "loot_min": -1,
            "loot_max": -1,
            "show_doves": False,
            "only_with_alliance": False,
            "excluded_alliances": "",
            "target_type": "main",
        }
        if self.config.get("target_type") not in TARGET_TYPES:  # a type that no longer exists
            self.config["target_type"] = "main"
        self.step = 0

    async def start(self, interaction: discord.Interaction, content=None):
        await self.update_view(interaction, initial=True, content=content)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if hasattr(self, "message") and self.message:
            try:
                await edit_view_message(self.message, self)
            except discord.HTTPException:
                pass

    async def update_view(self, interaction: discord.Interaction, initial=False, content=None):
        self.clear_items()
        embed = discord.Embed(color=discord.Color.blue())

        e_next = emo("e_nextpage")
        e_last = emo("e_lastpage")
        e_check = emo("e_check")
        e_nocheck = emo("e_nocheck")
        e_refresh = emo("e_refresh")
        e_keyboard = emo("e_keyboard")
        e_dove = emo("e_std_dove")
        e_alli = emo("e_alliance")
        e_prohib = emo("e_std_prohibited")
        e_ignore = "♾️"

        lbl_ignore = t(self.langue, "wizard_btn_ignore", defaut="Doesn't matter")
        lbl_custom = t(self.langue, "wizard_btn_custom", defaut="Enter Min / Max")
        lbl_back = t(self.langue, "wizard_btn_back", defaut="Back")

        if self.step == 0:
            embed.title = t(self.langue, "wizard_s0_title", defaut="{e_map} Step 1/8 : Where to search")
            embed.description = t(
                self.langue,
                "wizard_s0_desc",
                defaut=(
                    "Where do you want to find targets?\n"
                    "• **Main castle** or **Outposts**: in the Great Empire\n"
                    "• **Sands**, **Ice**, **Peaks**, **Storm Islands**: their castle in that world"
                ),
            )
            self.add_item(WorldSelect(self))
            self.add_item(WizardButton(t(self.langue, "wizard_btn_next", defaut="Next ➡️"), 1, self, row=1))

        elif self.step == 1:
            embed.title = t(self.langue, "wizard_s1_title", defaut="{e_std_balance_scale} Step 2/8 : Absolute Level")
            embed.description = t(
                self.langue,
                "wizard_s1_desc",
                defaut=(
                    "What level range are you looking for?\n"
                    "• **Level**: 1 to 70\n"
                    "• **Legendary level**: 0 to 950 (legendary players are level 70)\n"
                    "*Leave a field empty to ignore it.*"
                ),
            )

            self.add_item(WizardButton(lbl_ignore, 2, self, action="ignore_lvl", emoji=e_ignore))
            btn_custom = discord.ui.Button(label=lbl_custom, style=discord.ButtonStyle.secondary, emoji=e_keyboard)

            async def cb_custom(i):
                titre = t(self.langue, "wizard_m1_title", defaut="Level Filter")
                await i.response.send_modal(LevelModal(titre, self, 2, self.langue))

            btn_custom.callback = cb_custom
            self.add_item(btn_custom)
            self.add_item(
                WizardButton(lbl_back, 0, self, action="back", style=discord.ButtonStyle.secondary, row=1, emoji=e_last)
            )

        elif self.step == 2:
            embed.title = t(self.langue, "wizard_s2_title", defaut="{e_pp1} Step 3/8 : Might")
            embed.description = t(self.langue, "wizard_s2_desc", defaut="What might range are you looking for?")

            self.add_item(WizardButton(lbl_ignore, 3, self, action="ignore_pp", emoji=e_ignore))
            btn_custom = discord.ui.Button(label=lbl_custom, style=discord.ButtonStyle.secondary, emoji=e_keyboard)

            async def cb_custom(i):
                titre = t(self.langue, "wizard_m2_title", defaut="Might Filter")
                await i.response.send_modal(
                    CustomMinMaxModal(titre, "Ex: 1M", "Ex: 5M", self, "pp_min", "pp_max", 3, self.langue)
                )

            btn_custom.callback = cb_custom
            self.add_item(btn_custom)
            self.add_item(
                WizardButton(lbl_back, 1, self, action="back", style=discord.ButtonStyle.secondary, row=1, emoji=e_last)
            )

        elif self.step == 3:
            embed.title = t(self.langue, "wizard_s3_title", defaut="{e_compass} Step 4/8 : Distance")
            embed.description = t(self.langue, "wizard_s3_desc", defaut="How far from your main castle?")
            if self.config.get("target_type") in OUTER_KINGDOMS:
                embed.description += "\n" + t(
                    self.langue,
                    "wizard_dist_world_hint",
                    defaut="*In another world, distance is measured from your castle there (ignored if you have none).*",
                )

            self.add_item(WizardButton(lbl_ignore, 4, self, action="ignore_dist", emoji=e_ignore))
            btn_custom = discord.ui.Button(label=lbl_custom, style=discord.ButtonStyle.secondary, emoji=e_keyboard)

            async def cb_custom(i):
                titre = t(self.langue, "wizard_m3_title", defaut="Distance Filter")
                await i.response.send_modal(
                    CustomMinMaxModal(titre, "Ex: 10", "Ex: 150", self, "dist_min", "dist_max", 4, self.langue)
                )

            btn_custom.callback = cb_custom
            self.add_item(btn_custom)
            self.add_item(
                WizardButton(lbl_back, 2, self, action="back", style=discord.ButtonStyle.secondary, row=1, emoji=e_last)
            )

        elif self.step == 4:
            embed.title = t(self.langue, "wizard_s4_title", defaut="{e_honor} Step 5/8 : Honor")
            embed.description = t(
                self.langue,
                "wizard_s4_desc",
                defaut="Are you looking for a specific amount of Honor?",
            )

            self.add_item(WizardButton(lbl_ignore, 5, self, action="ignore_honor", emoji=e_ignore))
            btn_custom = discord.ui.Button(label=lbl_custom, style=discord.ButtonStyle.secondary, emoji=e_keyboard)

            async def cb_custom(i):
                titre = t(self.langue, "wizard_m4_title", defaut="Honor Filter")
                await i.response.send_modal(
                    CustomMinMaxModal(titre, "Ex: 1000", "Ex: 99999", self, "honor_min", "honor_max", 5, self.langue)
                )

            btn_custom.callback = cb_custom
            self.add_item(btn_custom)
            self.add_item(
                WizardButton(lbl_back, 3, self, action="back", style=discord.ButtonStyle.secondary, row=1, emoji=e_last)
            )

        elif self.step == 5:
            embed.title = t(self.langue, "wizard_s5_title", defaut="{e_glory} Step 6/8 : Glory")
            embed.description = t(
                self.langue,
                "wizard_s5_desc",
                defaut="Are you looking for a specific amount of Glory?",
            )

            self.add_item(WizardButton(lbl_ignore, 6, self, action="ignore_glory", emoji=e_ignore))
            btn_custom = discord.ui.Button(label=lbl_custom, style=discord.ButtonStyle.secondary, emoji=e_keyboard)

            async def cb_custom(i):
                titre = t(self.langue, "wizard_m5_title", defaut="Glory Filter")
                await i.response.send_modal(
                    CustomMinMaxModal(titre, "Ex: 10k", "Ex: 500k", self, "glory_min", "glory_max", 6, self.langue)
                )

            btn_custom.callback = cb_custom
            self.add_item(btn_custom)
            self.add_item(
                WizardButton(lbl_back, 4, self, action="back", style=discord.ButtonStyle.secondary, row=1, emoji=e_last)
            )

        elif self.step == 6:
            embed.title = t(self.langue, "wizard_s6_title", defaut="{e_loot} Step 7/8 : Loot")
            embed.description = t(
                self.langue,
                "wizard_s6_desc",
                defaut="Want to target players with available resources?",
            )

            self.add_item(WizardButton(lbl_ignore, 7, self, action="ignore_loot", emoji=e_ignore))
            btn_custom = discord.ui.Button(label=lbl_custom, style=discord.ButtonStyle.secondary, emoji=e_keyboard)

            async def cb_custom(i):
                titre = t(self.langue, "wizard_m6_title", defaut="Loot Filter")
                await i.response.send_modal(
                    CustomMinMaxModal(titre, "Ex: 50k", "Ex: 10M", self, "loot_min", "loot_max", 7, self.langue)
                )

            btn_custom.callback = cb_custom
            self.add_item(btn_custom)
            self.add_item(
                WizardButton(lbl_back, 5, self, action="back", style=discord.ButtonStyle.secondary, row=1, emoji=e_last)
            )

        elif self.step == 7:
            embed.title = t(self.langue, "wizard_s7_title", defaut="{e_parameters} Step 8/8 : Advanced Filters")
            embed.description = t(self.langue, "wizard_s7_desc", defaut="Final adjustments before saving:")

            d_on = t(self.langue, "wizard_btn_dove_on", defaut="Doves: Included")
            d_off = t(self.langue, "wizard_btn_dove_off", defaut="Doves: Hidden")
            self.add_item(ToggleButton("show_doves", self, d_on, d_off, emoji_on=e_dove, emoji_off=e_dove))

            a_on = t(self.langue, "wizard_btn_alli_on", defaut="Alliance: Mandatory")
            a_off = t(self.langue, "wizard_btn_alli_off", defaut="Alliance: Not required")
            self.add_item(ToggleButton("only_with_alliance", self, a_on, a_off, emoji_on=e_alli, emoji_off=e_alli))

            # leftAllianceDays: players with no alliance who left one recently (the API accepts 1 to 30)
            e_door = emo("e_std_door")
            left_states = [
                {
                    "label": t(self.langue, "wizard_btn_left_any", defaut="Left alliance: Any"),
                    "value": -1,
                    "style": discord.ButtonStyle.secondary,
                    "emoji": e_door,
                }
            ] + [
                {
                    "label": t(self.langue, "wizard_btn_left_days", n=n, defaut=f"Left alliance ≤ {n} days"),
                    "value": n,
                    "style": discord.ButtonStyle.success,
                    "emoji": e_door,
                }
                for n in (7, 30)
            ]
            self.add_item(CycleButton("left_alliance_days", self, left_states))

            lbl_excl = t(self.langue, "wizard_btn_exclude", defaut="Alliances to exclude")
            btn_excl = discord.ui.Button(label=lbl_excl, style=discord.ButtonStyle.secondary, row=1, emoji=e_prohib)

            async def cb_excl(i):
                titre = t(self.langue, "wizard_m7_title", defaut="Exclude alliances")
                lbl = t(self.langue, "wizard_m7_lbl", defaut="Names (comma separated)")
                ph = t(self.langue, "wizard_m7_ph", defaut="Ex: The Wolves, Academy")
                await i.response.send_modal(CustomTextModal(titre, lbl, ph, self, "excluded_alliances", 7))

            btn_excl.callback = cb_excl
            self.add_item(btn_excl)

            lbl_save = t(self.langue, "wizard_btn_save", defaut="Save Filter")
            b_finish = discord.ui.Button(label=lbl_save, style=discord.ButtonStyle.primary, row=2, emoji=e_check)

            async def finish_cb(i):
                self.step = 8
                await self.save_config(interaction=i)
                await self.update_view(i)

            b_finish.callback = finish_cb
            self.add_item(b_finish)

            self.add_item(
                WizardButton(lbl_back, 6, self, action="back", style=discord.ButtonStyle.secondary, row=2, emoji=e_last)
            )

        elif self.step == 8:
            embed = self.generate_summary_embed()
            embed.color = discord.Color.green()

            lbl_edit = t(self.langue, "wizard_btn_edit", defaut="Edit Filter")
            self.add_item(
                WizardButton(lbl_edit, 0, self, action="back", style=discord.ButtonStyle.secondary, emoji=e_refresh)
            )

            lbl_close = t(self.langue, "wizard_btn_close", defaut="Close")
            b_close = discord.ui.Button(label=lbl_close, style=discord.ButtonStyle.danger, emoji=e_nocheck)

            async def close_cb(i):
                msg_fermeture = t(
                    self.langue,
                    "wizard_msg_done",
                    defaut="{e_check} Search Engine configured. Run /target search to use it.",
                )
                await i.response.edit_message(content=msg_fermeture, embed=None, view=None)

            b_close.callback = close_cb
            self.add_item(b_close)

        if self.step in (2, 4, 5, 6):  # might, honor, glory, loot: amounts that can be typed short
            embed.description += "\n\n" + t(
                self.langue,
                "wizard_amount_hint",
                defaut="*Short forms work: `k` = thousand, `M` = million, `B` = billion (`500k`, `1.5M`, `10M`).*",
            )

        if initial:
            await interaction.response.send_message(content=content, embed=embed, view=self, ephemeral=True)
            self.message = await interaction.original_response()
        else:
            await interaction.response.edit_message(content=None, embed=embed, view=self)
            self.message = interaction.message

    def type_label(self, kind):
        defaults = {
            "main": "Main castle",
            "outposts": "Outposts",
            "sands": "Sands",
            "ice": "Ice",
            "peaks": "Peaks",
            "storm": "Storm Islands",
        }
        return t(self.langue, f"wizard_val_type_{kind}", defaut=defaults.get(kind, kind))

    async def save_config(self, interaction: discord.Interaction = None):
        path_users = CONFIG_DIR / "target.json"
        try:
            # One lock over the read-modify-write: two users saving at once both keep their filters.
            async with utils.get_file_lock(path_users):
                data = await utils.async_json_load(path_users) if path_users.exists() else {}
                data.setdefault(self.user_id, {})["custom_rules"] = self.config
                await utils.async_json_dump(path_users, data, indent=2, ensure_ascii=False)
            utils.clear_config_cache()

            if interaction and interaction.guild:
                obs.record_guild_event(
                    "target_setup",
                    guild=interaction.guild,
                    user_id=interaction.user.id,
                    new_value=f"lvl:{self.config.get('lvl_min', -1)}-{self.config.get('lvl_max', -1)}|pp:{self.config.get('pp_min', -1)}-{self.config.get('pp_max', -1)}",
                )
        except Exception as e:
            logger.error(f"❌ [Cible] Error saving user config : {e}")

    def generate_summary_embed(self):
        titre = t(self.langue, "wizard_sum_title", defaut="{e_check} Search Engine Ready!")
        desc = t(self.langue, "wizard_sum_desc", defaut="Here are your radar scan criteria:")
        embed = discord.Embed(title=titre, description=desc)

        def fmt_val(val):
            return "♾️" if val == -1 else format_num(val)

        txt_yes = t(self.langue, "wizard_val_yes", defaut="{e_check} Yes")
        txt_no = t(self.langue, "wizard_val_no", defaut="{e_nocheck} No")

        txt_doves = txt_yes if self.config.get("show_doves") else txt_no
        txt_alli = txt_yes if self.config.get("only_with_alliance") else txt_no
        txt_excl = self.config.get("excluded_alliances", "") or t(self.langue, "wizard_val_none", defaut="None")

        l_lvl = t(self.langue, "wizard_lbl_lvl", defaut="Levels")
        l_pp = t(self.langue, "wizard_lbl_pp", defaut="Might")
        l_dist = t(self.langue, "wizard_lbl_dist", defaut="Distance")

        f1_val = (
            f"**{l_lvl}** : {format_level(self.config.get('lvl_min', -1))} ➔ {format_level(self.config.get('lvl_max', -1))}\n"
            f"**{l_pp}** : {fmt_val(self.config.get('pp_min', -1))} ➔ {fmt_val(self.config.get('pp_max', -1))}\n"
            f"**{l_dist}** : {fmt_val(self.config.get('dist_min', -1))} ➔ {fmt_val(self.config.get('dist_max', -1))}"
        )

        l_hon = t(self.langue, "wizard_lbl_honor", defaut="Honor")
        l_glo = t(self.langue, "wizard_lbl_glory", defaut="Glory")
        l_loo = t(self.langue, "wizard_lbl_loot", defaut="Loot")

        f2_val = (
            f"**{l_hon}** : {fmt_val(self.config.get('honor_min', -1))} ➔ {fmt_val(self.config.get('honor_max', -1))}\n"
            f"**{l_glo}** : {fmt_val(self.config.get('glory_min', -1))} ➔ {fmt_val(self.config.get('glory_max', -1))}\n"
            f"**{l_loo}** : {fmt_val(self.config.get('loot_min', -1))} ➔ {fmt_val(self.config.get('loot_max', -1))}"
        )

        l_col = t(self.langue, "wizard_lbl_dove", defaut="Include Doves")
        l_for = t(self.langue, "wizard_lbl_for", defaut="Force Alliance")
        l_excl = t(self.langue, "wizard_lbl_excl", defaut="Exclusions")
        l_left = t(self.langue, "wizard_lbl_left", defaut="Left an alliance")
        left_days = self.config.get("left_alliance_days", -1)
        txt_left = t(self.langue, "wizard_val_left_days", n=left_days, defaut=f"≤ {left_days} days")
        if left_days == -1:
            txt_left = "♾️"

        l_type = t(self.langue, "wizard_lbl_type", defaut="Target type")
        txt_type = self.type_label(self.config.get("target_type", "main"))

        f3_val = (
            f"**{l_type}** : {txt_type}\n**{l_col}** : {txt_doves}\n**{l_for}** : {txt_alli}\n"
            f"**{l_left}** : {txt_left}\n**{l_excl}** : {txt_excl}"
        )

        t1 = t(self.langue, "wizard_t1", defaut="{e_std_bullseye} Core Criteria")
        t2 = t(self.langue, "wizard_t2", defaut="{e_lootbox} Reward Criteria")
        t3 = t(self.langue, "wizard_t3", defaut="{e_information} Advanced Filters")

        embed.add_field(name=t1, value=f1_val, inline=False)
        embed.add_field(name=t2, value=f2_val, inline=False)
        embed.add_field(name=t3, value=f3_val, inline=False)
        return embed


class CiblePaginationView(GuardedView):
    def __init__(self, cog, attacker, sort_by, target_alliance, embeds, langue="en", owner_id=None, seen=None):
        super().__init__(timeout=3600)
        self.cog = cog
        self.seen = seen if seen is not None else set()  # players already shown by this message's scans
        self.attacker = attacker
        self.sort_by = sort_by
        self.target_alliance = target_alliance
        self.embeds = embeds
        self.current_page = 0
        self.langue = langue
        self.owner_id = owner_id
        self.message = None

        self.btn_prev.label = t(langue, "target_btn_prev", defaut="Previous Page")
        self.btn_prev.emoji = emo("e_lastpage")

        self.btn_next.label = t(langue, "target_btn_next", defaut="Next Page")
        self.btn_next.emoji = emo("e_nextpage")

        self.btn_rerun.label = t(langue, "target_btn_rerun", defaut="Rerun scan")
        self.btn_rerun.emoji = emo("e_refresh")

        self.update_buttons()

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if hasattr(self, "message") and self.message:
            try:
                await edit_view_message(self.message, self)
            except discord.HTTPException:
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if self.owner_id is not None and interaction.user.id != self.owner_id:
            msg_err = t(self.langue, "target_err_not_yours", defaut="❌ This radar scan is not yours.")
            await interaction.response.send_message(msg_err, ephemeral=True)
            return False
        return True

    def update_buttons(self):
        self.btn_prev.disabled = self.current_page == 0
        self.btn_next.disabled = self.current_page == len(self.embeds) - 1

    @discord.ui.button(style=discord.ButtonStyle.secondary, custom_id="cible_prev")
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page -= 1
        self.update_buttons()
        if not self.message:
            self.message = interaction.message
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

    @discord.ui.button(style=discord.ButtonStyle.secondary, custom_id="cible_next")
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page += 1
        self.update_buttons()
        if not self.message:
            self.message = interaction.message
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

    @discord.ui.button(style=discord.ButtonStyle.primary, custom_id="cible_rerun")
    async def btn_rerun(self, interaction: discord.Interaction, button: discord.ui.Button):
        # A rerun costs ~15 API calls: rate it per user, across every scan message the user has open.
        now = time.monotonic()
        wait = RERUN_COOLDOWN - (now - self.cog._last_rerun.get(interaction.user.id, -RERUN_COOLDOWN))
        if wait > 0:
            msg = t(
                self.langue,
                "target_err_rerun_cooldown",
                seconds=math.ceil(wait),
                defaut="{e_std_hourglass_not_done} Please wait {seconds}s before launching a new scan.",
            )
            return await interaction.response.send_message(msg, ephemeral=True)
        if len(self.cog._last_rerun) > 1000:
            self.cog._last_rerun = {u: ts for u, ts in self.cog._last_rerun.items() if now - ts < RERUN_COOLDOWN}
        self.cog._last_rerun[interaction.user.id] = now

        for item in self.children:
            item.disabled = True

        msg = t(self.langue, "target_lbl_calc_rerun", defaut="Launching a new radar scan...")
        await interaction.response.edit_message(content=msg, embed=None, view=self)

        await self.cog._execute_cible(interaction, self.attacker, self.sort_by, self.target_alliance, seen=self.seen)


class CibleCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.clr_cible = discord.Color.from_rgb(183, 0, 0)
        self._last_rerun: dict[int, float] = {}
        self._profiles: dict[
            tuple[str, str], tuple[float, dict]
        ] = {}  # (server, name) -> (fetched at, /players/{name})
        self._castle_tables: dict[str, CastleTable] = {}
        self._castle_locks: dict[str, asyncio.Lock] = {}
        self._castle_retry_at: dict[str, float] = {}  # after a failed first download: no new try before this
        self._castle_refreshing: set[str] = set()
        self._background_tasks: set[asyncio.Task] = set()

    async def cog_unload(self):
        for task in self._background_tasks:
            task.cancel()

    def castle_table_cold(self, serveur):
        return serveur not in self._castle_tables

    async def get_castle_table(self, serveur, headers):
        """Castle table of a server, or None when it cannot be downloaded.

        An old table is served at once and refreshed in the background, so a search only waits for the first
        download of a server since the bot started."""
        table = self._castle_tables.get(serveur)
        if table is None:
            if time.monotonic() < self._castle_retry_at.get(serveur, 0):
                return None
            return await self._refresh_castle_table(serveur, headers)
        table.used_at = time.monotonic()
        if table.used_at - table.fetched_at > CASTLE_TABLE_TTL and serveur not in self._castle_refreshing:
            self._castle_refreshing.add(serveur)
            task = asyncio.create_task(self._refresh_castle_table(serveur, headers))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return table

    async def _refresh_castle_table(self, serveur, headers):
        lock = self._castle_locks.setdefault(serveur, asyncio.Lock())
        try:
            async with lock:  # ten searches on a cold server make one download
                old = self._castle_tables.get(serveur)
                now = time.monotonic()
                if old and now - old.fetched_at <= CASTLE_TABLE_TTL:
                    return old  # refreshed by whoever held the lock before
                full = old is None or now - old.full_at > CASTLE_TABLE_FULL_REFRESH
                try:
                    rows, etag = await download_castle_rows(self.bot.session, headers, None if full else old.etag)
                    if rows is None:  # 304: nothing changed since the last download
                        old.fetched_at = time.monotonic()
                        return old
                    table = await asyncio.to_thread(CastleTable, rows, etag, time.monotonic())
                except Exception as e:
                    logger.error(f"❌ [Cible] Table des châteaux indisponible pour {serveur} : {e}")
                    obs.record_error(source="command", scope="castle_table", exception=e, cog="cible")
                    if old:  # keep serving the old table, try again in a few minutes
                        old.fetched_at = now - CASTLE_TABLE_TTL + CASTLE_TABLE_RETRY
                    else:
                        self._castle_retry_at[serveur] = now + CASTLE_TABLE_RETRY
                    return old
                self._castle_tables[serveur] = table
                while len(self._castle_tables) > CASTLE_TABLE_MAX_SERVERS:
                    unused = min(
                        (s for s in self._castle_tables if s != serveur), key=lambda s: self._castle_tables[s].used_at
                    )
                    del self._castle_tables[unused]
                return table
        finally:
            self._castle_refreshing.discard(serveur)

    async def get_target_rules(self, user_id):
        data = await utils.load_json_async(CONFIG_DIR / "target.json", {}, "load_target_rules")
        return data.get(str(user_id), {}).get("custom_rules", None)

    target_group = app_commands.Group(name="target", description="Search engine to find specific targets on the map")

    @target_group.command(name="setup", description="Set up your search engine filters")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def target_setup(self, interaction: discord.Interaction):
        langue, _ = await get_server_config(interaction)
        user_id = str(interaction.user.id)
        current_rules = await self.get_target_rules(user_id)

        wizard = TargetWizard(user_id, langue, current_rules)
        await wizard.start(interaction)

    @target_group.command(name="search", description="Launch the radar based on your active filters")
    @app_commands.checks.cooldown(1, 5.0, key=lambda i: i.user.id)
    @app_commands.autocomplete(origin_player=joueur_autocomplete)
    @app_commands.autocomplete(target_alliance=alliance_autocomplete)
    async def target_search(self, interaction: discord.Interaction, origin_player: str, target_alliance: str = None):
        langue, _ = await get_server_config(interaction)
        user_id = str(interaction.user.id)

        user_rules = await self.get_target_rules(user_id)

        if not user_rules:
            wizard = TargetWizard(user_id, langue)
            err_msg = t(
                langue,
                "target_err_no_setup",
                defaut="Stop! You must set up your search engine filters first:",
            )
            return await wizard.start(interaction, content=err_msg)

        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return
        await self._execute_cible(interaction, origin_player, "aleatoire", target_alliance)

    async def _execute_cible(
        self,
        interaction: discord.Interaction,
        origin_player: str,
        sort_by: str = "aleatoire",
        target_alliance: str = None,
        seen: set | None = None,
    ):
        seen = seen if seen is not None else set()  # players the earlier scans of this message already showed
        langue, serveur = await get_server_config(interaction)

        user_rules = await self.get_target_rules(str(interaction.user.id)) or {}
        config = {
            f"{key}_{bound}": user_rules.get(f"{key}_{bound}", -1)
            for key in ("lvl", "pp", "dist", "honor", "glory", "loot")
            for bound in ("min", "max")
        }
        mode = user_rules.get("target_type", "main")
        if mode not in TARGET_TYPES:
            mode = "main"
        show_doves = user_rules.get("show_doves", False)
        only_with_alliance = user_rules.get("only_with_alliance", False)
        excluded_raw = user_rules.get("excluded_alliances") or ""
        excluded = (
            [a.strip().lower() for a in excluded_raw.split(",") if a.strip()] if isinstance(excluded_raw, str) else []
        )

        headers = await get_api_headers(custom_server=serveur)
        session_active = self.bot.session
        # Also right for a button click (the message its first answer edited): unlike Message.edit it needs no access to
        # the channel, which the bot does not always have.
        reply = interaction.edit_original_response

        loading_title = t(langue, "target_load_title", defaut="📡 GGE-Tracker Radar Scan...")
        loading_embed = discord.Embed(title=loading_title, color=discord.Color.orange())
        loading_embed.description = t(langue, "target_load_desc", defaut="Querying database directly and sorting...")
        if self.castle_table_cold(serveur):
            loading_embed.description += "\n" + t(
                langue,
                "target_load_cold",
                defaut="First scan of this server since the bot started: downloading the castle map, a few seconds...",
            )
        await reply(content=None, embed=loading_embed, view=None)

        async def main_castle_coords(name):
            """Main castle (kingdom 0, type 1). castle/search spends the game-command quota (60/min, 600/day)."""
            coords_url = f"{API}/castle/search/{urllib.parse.quote(name, safe='')}"
            async with session_active.get(coords_url, headers=headers, timeout=5) as r:
                if r.status == 200:
                    c_data = await r.json()
                    if isinstance(c_data, dict):
                        c_data = [c_data]
                    if isinstance(c_data, list):
                        for c in c_data:
                            if (
                                str(c.get("kingdomId", c.get("kingdom_id", "X"))) == "0"
                                and str(c.get("type", c.get("castle_type", "X"))) == "1"
                            ):
                                return (
                                    c.get("positionX") or c.get("position_x") or c.get("x"),
                                    c.get("positionY") or c.get("position_y") or c.get("y"),
                                )
            return None, None

        # Who searches: his real name and id, then his castles from the castle table (no game command).
        a_name_real, a_id = origin_player, None
        try:
            search_url = f"{API}/players/{urllib.parse.quote(origin_player, safe='')}"
            async with session_active.get(search_url, headers=headers, timeout=5) as r:
                if r.status == 200:
                    p_data = await r.json()
                    if isinstance(p_data, list) and p_data:
                        p_data = p_data[0]
                    if isinstance(p_data, dict):
                        a_name_real = str(p_data.get("player_name") or p_data.get("playerName") or origin_player)
                        a_id = p_data.get("player_id")
        except Exception as e:
            logger.error(f"❌ [Cible] Erreur lors de la récupération du joueur {origin_player} : {e}")

        table = await self.get_castle_table(serveur, headers)
        a_castles = table.castles_of(a_id, a_name_real) if table else ()
        a_main = main_castle_of(a_castles)
        if a_main is None:  # not in the table (new account, renamed): the game knows
            try:
                a_main = await main_castle_coords(a_name_real)
            except Exception as e:
                logger.error(f"❌ [Cible] Erreur lors de la récupération des coordonnées pour {origin_player} : {e}")
        if a_main is None or None in a_main:
            err_msg = t(
                langue,
                "target_err_atk_not_found",
                atk=origin_player,
                defaut="{e_error} Cannot locate player on the map to calculate distances.",
            )
            return await reply(content=err_msg, embed=None, view=None)
        if mode in OUTER_KINGDOMS and table is None:
            err_msg = t(
                langue,
                "target_err_map_unavailable",
                defaut="{e_error} The castle map of this server is unavailable right now. Try again in a few minutes.",
            )
            return await reply(content=err_msg, embed=None, view=None)

        a_by_kingdom = {}
        for kingdom, x, y, _ctype in a_castles:
            a_by_kingdom.setdefault(kingdom, []).append((x, y))
        ctx = ScanContext(
            config=config,
            mode=mode,
            attacker=a_name_real.lower(),
            a_main=(int(a_main[0]), int(a_main[1])),
            a_castles=a_by_kingdom,
            table=table,
            excluded=excluded,
            show_doves=show_doves,
            only_with_alliance=only_with_alliance,
            target_alliance=target_alliance,
            left_days=user_rules.get("left_alliance_days", -1),
        )

        params = {
            "orderBy": "distance",  # castle holders first, nearest first; accounts with no castle come last
            "orderType": "ASC",
            "playerNameForDistance": a_name_real,
            "minMight": config["pp_min"],
            "maxMight": config["pp_max"],
            "minHonor": config["honor_min"],
            "maxHonor": config["honor_max"],
            "minLoot": config["loot_min"],
            "maxLoot": config["loot_max"],
            "minLevel": -1,
            "maxLevel": -1,
            "allianceFilter": 1 if only_with_alliance else -1,
            "protectionFilter": -1 if show_doves else 0,
            "banFilter": -1,
            "inactiveFilter": -1,
        }

        if user_rules.get("left_alliance_days", -1) != -1:
            params["leftAllianceDays"] = user_rules["left_alliance_days"]

        for bound in ("min", "max"):
            if config[f"lvl_{bound}"] != -1:
                params[f"{bound}Level"] = level_param(config[f"lvl_{bound}"])

        if target_alliance:
            params["alliance"] = target_alliance

        total_items = 0

        async def load_page(page, size=PAGE_SIZE):
            """One /players page (the rows); also keeps how many players match in `total_items`."""
            nonlocal total_items
            query = urllib.parse.urlencode({**params, "page": page, "size": size})
            try:
                async with session_active.get(f"{API}/players?{query}", headers=headers, timeout=10) as r:
                    if r.status != 200:
                        logger.warning(f"⚠️ [Cible] /players page {page} : HTTP {r.status}")
                        return []
                    data = await r.json()
            except Exception as e:
                logger.error(f"❌ [Cible] Error API _execute_cible : {e}")
                return []
            if not isinstance(data, dict):
                return []
            total_items = int((data.get("pagination") or {}).get("total_items_count") or total_items)
            return data.get("players") or []

        final_targets = []
        pages = ()  # pages read one after the other below, until enough targets are found
        if mode == "outposts":
            # An outpost can be anywhere: the order of the main castles' distances says nothing about it. So read
            # every player who holds a castle and measure each of his outposts from the searcher.
            # inactiveFilter is backwards in GGE-Tracker's docs (its author confirmed, 2026-12-06): 1 = the player has a
            # castle on the map, 0 = none. The API is right, the doc is wrong.
            params["inactiveFilter"] = 1
            for players in await read_every_page(load_page, lambda: total_items, OUTPOST_MAX_PAGES):
                final_targets += [target for p in players if (target := build_target(p, ctx))]
        elif mode in OUTER_KINGDOMS:
            # The /players list barely knows the players of the other kingdoms (none of the Sands, Ice or Peaks ones on
            # E4K_FR1): start from the castle table and ask for the profile of each candidate, nearest first.
            async def lookup(name):
                """(profile or None, True when it took an API request). Profiles are kept for PROFILE_TTL seconds."""
                key = (serveur, name.lower())
                hit = self._profiles.get(key)
                if hit and time.monotonic() - hit[0] < PROFILE_TTL:
                    return hit[1], False
                url = f"{API}/players/{urllib.parse.quote(name, safe='')}"
                for attempt in range(2):
                    try:
                        async with session_active.get(url, headers=headers, timeout=8) as r:
                            if r.status == 429 and attempt == 0:  # too many requests: wait as long as asked, once
                                await asyncio.sleep(min(float(r.headers.get("Retry-After", 1)), 3))
                                continue
                            if r.status != 200:
                                logger.warning(f"⚠️ [Cible] Profil de {name} : HTTP {r.status}")
                                return None, True
                            data = await r.json()
                    except Exception as e:
                        logger.warning(f"⚠️ [Cible] Profil de {name} : {e}")
                        return None, True
                    break
                profile = data[0] if isinstance(data, list) and data else data
                if not isinstance(profile, dict):
                    return None, True
                if len(self._profiles) >= PROFILE_CACHE_MAX:  # oldest first: dicts keep their insertion order
                    for old in list(self._profiles)[: PROFILE_CACHE_MAX // 5]:
                        del self._profiles[old]
                self._profiles[key] = (time.monotonic(), profile)
                return profile, True

            kingdom = OUTER_KINGDOMS[mode]
            names = outer_candidates(table, kingdom, ctx.a_castles.get(kingdom), config)
            final_targets = await read_outer_targets(names, lookup, ctx, seen)
        else:
            first_page = 1
            if config["dist_min"] > 0:
                # Sorted by distance: find where the minimum distance starts instead of reading the pages before it.
                await load_page(1, size=1)

                async def distance_at(index):
                    rows = await load_page(index + 1, size=1)
                    return (float(rows[0].get("calculated_distance") or 0) or None) if rows else None

                known = min(total_items, len(table.by_player) if table else 20_000)
                first_page = await first_index_at_distance(distance_at, known, config["dist_min"]) // PAGE_SIZE + 1
            pages = range(first_page, first_page + MAX_PAGES)

        for page in pages:
            players = await load_page(page)
            if not players:
                break
            for p in players:
                target = build_target(p, ctx)
                if target:
                    final_targets.append(target)
            if sum(c["id"] not in seen for c in final_targets) >= ENOUGH_CANDIDATES:
                break  # only new players count, so a rerun reads on instead of drawing from the same few
            if len(players) < PAGE_SIZE:
                break  # last page
            last_dist = float(players[-1].get("calculated_distance") or 0)
            if mode == "main" and config["dist_max"] != -1 and last_dist > config["dist_max"]:
                break  # sorted by distance: everything after is farther than the maximum

        if not final_targets:
            empty_msg = t(
                langue, "target_err_no_target_valid", defaut="{e_error} No player matching your filters was found."
            )
            return await reply(content=empty_msg, embed=None, view=None)

        best_targets = pick_targets(final_targets, seen)
        best_targets.sort(key=lambda x: (x["dist"] is None, x["dist"] or 0))

        actualisation_dt = discord.utils.utcnow()

        embeds = []
        chunk_size = 5
        nb_pages = max(1, (len(best_targets) - 1) // chunk_size + 1)

        target_a_str = t(
            langue,
            "target_cible_alli_target",
            a=target_alliance,
            defaut=f" (Targeted Alliance: {target_alliance})",
        )
        titre_alliance = target_a_str if target_alliance else ""

        lbl_alli = t(langue, "target_cible_field_alli", defaut="Alliance:")
        lbl_lvl = t(langue, "target_cible_field_lvl", defaut="Level:")
        lbl_puiss = t(langue, "target_cible_field_pp", defaut="Might:")
        lbl_honneur = t(langue, "target_cible_field_honor", defaut="Honor:")
        lbl_gloire = t(langue, "target_cible_field_glory", defaut="Glory:")
        lbl_loot = t(langue, "target_cible_field_loot", defaut="Loot:")
        lbl_dist = t(langue, "target_cible_field_dist", defaut="Distance:")
        lbl_coords = t(langue, "target_cible_field_coords", defaut="Coordinates:")
        lbl_outposts = t(langue, "target_cible_field_outposts", defaut="Outposts:")
        lbl_worlds = t(langue, "target_cible_field_worlds", defaut="Other worlds:")

        e_peace = emo("e_peace")
        e_players = emo("e_players")
        e_alli_icon = emo("e_alliance_icon")
        e_lvl = emo("e_lvl")
        e_pp1 = emo("e_pp1")
        e_honor = emo("e_honor")
        e_glory = emo("e_glory")
        e_loot = emo("e_loot")
        e_compass = emo("e_compass")
        e_map = emo("e_map")

        def dist_text(d):
            return t(langue, "target_dist_lieues", d=int(d), defaut=f"{int(d)} leagues")

        def place_line(place):
            kingdom, ctype, x, y, d = place
            extra = f" ({dist_text(d)})" if d is not None else ""
            if mode in OUTER_KINGDOMS:
                world_emoji = emo(f"e_dungeon{kingdom}")
                type_label = t(langue, f"prof_castle_{ctype}", defaut=f"#{ctype}")
                return f"{world_emoji} {type_label} `{x}:{y}`{extra}"
            return f"`{x}:{y}`{extra}"

        for i in range(0, len(best_targets), chunk_size):
            chunk = best_targets[i : i + chunk_size]
            page_num = (i // chunk_size) + 1

            titre_emb = t(
                langue,
                "target_res_title",
                a=a_name_real,
                t=titre_alliance,
                defaut=f"{{e_attaque}} Scan Results from {a_name_real}{titre_alliance}",
            )
            desc_emb = t(
                langue,
                "target_res_desc",
                shown=len(best_targets),
                total=len(final_targets),
                defaut=f"{{e_icon_search}} **{len(best_targets)} targets displayed** (randomly selected from {len(final_targets)} valid targets found).\n━━━━━━━━━━━━━━━━━━━━━━━",
            )

            embed = discord.Embed(title=titre_emb, color=self.clr_cible)

            lbl_date = t(langue, "target_lbl_date_data", defaut="⏱️ **Data dated from:**")
            embed.description = f"{lbl_date} <t:{int(actualisation_dt.timestamp())}:F> (<t:{int(actualisation_dt.timestamp())}:R>)\n\n{desc_emb}"

            for j, t_cnd in enumerate(chunk):
                index_global = i + j + 1

                is_under_colombe = under_dove(t_cnd.get("peace_disabled_at"))

                target_icon = e_peace if is_under_colombe else e_players

                warnings = []
                if t_cnd["wall_warning"]:
                    warnings.append(
                        t(
                            langue,
                            "target_warn_wall",
                            defaut="\n{e_error} **CHECK WALL:** Sensitive alliance description!",
                        )
                    )
                if is_under_colombe:
                    warnings.append(
                        t(
                            langue,
                            "target_warn_peace",
                            defaut="\n{e_peace} **PLAYER UNDER DOVE: Protection active!**",
                        )
                    )

                warning_txt = "".join(warnings) if warnings else ""

                dist_line = (
                    f"{e_compass} {lbl_dist} **{dist_text(t_cnd['dist'])}**\n" if t_cnd["dist"] is not None else ""
                )
                if mode == "main":
                    x, y = (t_cnd["places"][0][2], t_cnd["places"][0][3]) if t_cnd["places"] else ("???", "???")
                    places_txt = f"{e_map} {lbl_coords} `{x}:{y}`\n"
                else:
                    lbl_places = lbl_outposts if mode == "outposts" else lbl_worlds
                    places_txt = f"{e_map} {lbl_places}\n" + "\n".join(place_line(c) for c in t_cnd["places"]) + "\n"

                description_cible = (
                    f"{e_alli_icon} {lbl_alli} **{neutralize(t_cnd['alliance'])}**\n"
                    f"{e_lvl} {lbl_lvl} {t_cnd['lvl']}/{t_cnd['leg']}\n"
                    f"{e_pp1} {lbl_puiss} **{format_num(t_cnd['pp'])}**\n"
                    f"{e_honor} {lbl_honneur} **{format_num(t_cnd['honor'])}**\n"
                    f"{e_glory} {lbl_gloire} **{format_num(t_cnd['glory'])}**\n"
                    f"{e_loot} {lbl_loot} **{format_num(t_cnd['loot'])}**\n"
                    f"{dist_line}{places_txt}"
                    f"{warning_txt}\n━━━━━━━━━━━━━━━━━━━━━━━"
                )

                name_cible = t(
                    langue,
                    "target_cible_field_title",
                    idx=index_global,
                    n=neutralize(t_cnd["name"]),
                    icon=target_icon,
                    defaut=f"{target_icon} Target #{index_global} : {neutralize(t_cnd['name'])}",
                )
                embed.add_field(name=name_cible, value=description_cible, inline=False)

            titre_page = t(
                langue,
                "target_cible_footer_page",
                cur=page_num,
                tot=nb_pages,
                defaut=f"Page {page_num}/{nb_pages}",
            )
            # Crowdin locales already use {e_name}, so map it to the real key here.
            val_spy = t(
                langue,
                "target_cible_footer_spy",
                e_name=emo("e_icon_name"),
                defaut="{e_icon_name} **SPY REQUIRED** before attack.",
            )
            embed.add_field(name=titre_page, value=val_spy, inline=False)

            await setup_embed_footer(embed, interaction, langue)
            embeds.append(embed)

        view = CiblePaginationView(
            self, origin_player, sort_by, target_alliance, embeds, langue, owner_id=interaction.user.id, seen=seen
        )
        view.message = await reply(content=None, embed=embeds[0], view=view)

        await prompt_vote_if_lucky(interaction, probability_percent=15, langue=langue)


async def setup(bot: commands.Bot):
    await bot.add_cog(CibleCog(bot))
