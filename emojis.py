import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path

import discord

logger = logging.getLogger("GGE_Bot")

ASSETS_DIR = Path(__file__).parent / "assets" / "emojis"
# One file per environment (./data in prod, ./data-local in beta): emoji IDs belong to one application.
STATE_PATH = Path(__file__).parent / "data" / "emoji_state.json"

# Named Unicode emojis only. Custom emojis are never written here: sync_and_load_emojis adds one
# e_<name> key per application emoji (one per file in assets/emojis), with the IDs of the running bot.
DICT_EMOJIS = {
    "e_std_alarm_clock": "⏰",
    "e_std_backhand_index_pointing_down": "👇",
    "e_std_balance_scale": "⚖️",
    "e_std_bar_chart": "📊",
    "e_std_bullseye": "🎯",
    "e_std_counterclockwise_arrows_button": "🔄",
    "e_std_crossed_swords": "⚔️",
    "e_std_crown": "👑",
    "e_std_door": "🚪",
    "e_std_dove": "🕊️",
    "e_std_floppy_disk": "💾",
    "e_std_gear": "⚙️",
    "e_std_green_circle": "🟢",
    "e_std_hot_beverage": "☕",
    "e_std_hourglass_not_done": "⏳",
    "e_std_man_detective": "🕵️‍♂️",
    "e_std_mantelpiece_clock": "🕰️",
    "e_std_microphone": "🎤",
    "e_std_military_medal": "🎖️",
    "e_std_newspaper": "📰",
    "e_std_open_file_folder": "📂",
    "e_std_open_mailbox_with_lowered_flag": "📭",
    "e_std_prohibited": "🚫",
    "e_std_red_circle": "🔴",
    "e_std_red_heart": "❤️",
    "e_std_robot": "🤖",
    "e_keyboard": "⌨️",
}

# Old names that translated texts still use (renaming them changes Crowdin placeholders).
# Code never uses them: emo() takes the file key, e.g. emo("e_season") rather than e_std_trophy.
EMOJI_ALIASES = {
    "e_dm": "message",
    "e_staff": "moderador",
    "e_std_chart_decreasing": "chart_down",
    "e_std_chart_increasing": "chart_up",
    "e_std_satellite_antenna": "status",
    "e_std_scroll": "book",
    "e_std_shield": "shield",
    "e_std_sleeping_face": "sleepy",
    "e_std_small_blue_diamond": "whitedot",
    "e_std_star": "sparkles",
    "e_std_stopwatch": "timer",
    "e_std_three_o_clock": "clock",
    "e_std_trophy": "season",
    "e_std_vs_button": "versus",
    "e_std_winking_face": "guides",
    "e_std_world_map": "words",
    "e_time": "waitingids",
    "e_heart": "pinkhearts",
    "e_marshal": "stalwartmarshal",
    "e_generalsforumlogo": "generalforum",
    "e_fort": "fortresses",
    "e_storm": "aquamarine_brut",
    "e_castle": "castles",
}


def emo(key: str, default: str = "▫️") -> str:
    """The emoji for an e_xxx key, for code (buttons, f-strings); translated texts put the key in braces, for t().

    A missing key (failed upload, no cache yet, dynamic key out of range) gives `default`, a Unicode emoji:
    "" would make Discord reject a button or select emoji. The CI checks every literal key.
    """
    return DICT_EMOJIS.get(key, default)


def local_emoji_files() -> list[Path]:
    return sorted(p for p in ASSETS_DIR.iterdir() if p.suffix.lower() in (".png", ".gif", ".webp"))


def _read_state(application_id: int | None) -> dict:
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    # A copy of ./data made for another application (prod -> beta) holds IDs this bot cannot use.
    return state if state.get("application_id") == application_id else {}


def _write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _apply(markup: dict[str, str]) -> None:
    lower = {name.lower(): value for name, value in markup.items()}
    for name, value in markup.items():
        DICT_EMOJIS[f"e_{name}"] = value
        DICT_EMOJIS[f"e_{name.lower()}"] = value
    for key, target in EMOJI_ALIASES.items():
        if target.lower() in lower:
            DICT_EMOJIS[key] = lower[target.lower()]


async def _upload_changes(bot: discord.Client, by_name: dict[str, discord.Emoji], hashes: dict[str, str]) -> None:
    """Upload new images and replace changed ones: Discord can only rename an emoji, so a new image is a new emoji."""
    by_lower = {name.lower(): emoji for name, emoji in by_name.items()}
    for path in await asyncio.to_thread(local_emoji_files):
        data = await asyncio.to_thread(path.read_bytes)
        digest = hashlib.sha256(data).hexdigest()
        current = by_lower.get(path.stem.lower())
        if current is not None and hashes.get(current.name, digest) == digest:
            hashes[current.name] = digest  # first run: record the image already on Discord without re-uploading it
            continue
        try:
            if current is not None:
                await current.delete()
                by_name.pop(current.name)
                hashes.pop(current.name, None)
            new = await bot.create_application_emoji(name=path.stem, image=data)
        except Exception as e:
            logger.error(f"❌ [Emojis] Impossible d'uploader {path.name} : {e}")
            continue
        by_name[new.name] = new
        hashes[new.name] = digest
        logger.info(f"✨ [Emojis] {'Émoji remplacé' if current else 'Nouvel émoji uploadé'} : {new.name}")


async def sync_and_load_emojis(bot: discord.Client, auto_upload: bool = False) -> None:
    """Load the application's emojis into DICT_EMOJIS; with auto_upload, first align the application on assets/emojis."""
    state = await asyncio.to_thread(_read_state, bot.application_id)
    try:
        by_name = {emoji.name: emoji for emoji in await bot.fetch_application_emojis()}
    except Exception as e:
        cached = state.get("emojis", {})
        _apply(cached)
        logger.error(f"❌ [Emojis] Discord injoignable, {len(cached)} émojis chargés depuis le cache : {e}")
        return

    hashes = state.get("hashes", {})
    # No assets/emojis on a fresh host: load the application's emojis anyway instead of crashing the boot.
    # local_emoji_files() itself stays strict, so !emojis_prune never reads "no folder" as "no image".
    has_assets = await asyncio.to_thread(ASSETS_DIR.is_dir)
    if not has_assets:
        logger.warning(f"⚠️ [Emojis] {ASSETS_DIR} introuvable : ni upload ni comparaison avec les images locales.")
    if auto_upload and has_assets:
        await _upload_changes(bot, by_name, hashes)

    markup = {name: str(emoji) for name, emoji in by_name.items()}
    _apply(markup)
    try:
        await asyncio.to_thread(
            _write_state, {"application_id": bot.application_id, "emojis": markup, "hashes": hashes}
        )
    except OSError as e:
        logger.warning(f"⚠️ [Emojis] Cache des émojis non sauvegardé : {e}")

    if has_assets:
        local = {p.stem.lower() for p in await asyncio.to_thread(local_emoji_files)}
        remote = {name.lower() for name in markup}
        if missing := sorted(local - remote):
            logger.warning(f"⚠️ [Emojis] {len(missing)} image(s) absente(s) de l'application : {', '.join(missing)}")
        if extra := sorted(remote - local):
            logger.info(
                f"🧹 [Emojis] {len(extra)} émoji(s) sans image dans assets/emojis (!emojis_prune) : {', '.join(extra)}"
            )
    logger.info(f"🎨 [Emojis] {len(markup)} émojis d'application synchronisés en mémoire.")
