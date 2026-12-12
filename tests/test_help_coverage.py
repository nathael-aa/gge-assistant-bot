import re
from pathlib import Path

from cogs.aide import HELP_CONFIG

COGS_DIR = Path(__file__).resolve().parents[1] / "cogs"


def _slash_command_names():
    """Qualified names of every slash command declared in cogs/, as discord.py builds them."""
    names = []
    for path in COGS_DIR.rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        group_cog = re.search(r'class\s+\w+\(commands\.GroupCog[^)]*group_name="([^"]+)"', src)
        prefix = f"{group_cog.group(1)} " if group_cog else ""
        groups = dict(re.findall(r'(\w+)\s*=\s*app_commands\.Group\(\s*name="([^"]+)"', src))
        names += [prefix + name for name in re.findall(r'@app_commands\.command\(\s*name="([^"]+)"', src)]
        for var, sub in re.findall(r'@(\w+)\.command\(\s*name="([^"]+)"', src):
            if var in groups:
                names.append(f"{prefix}{groups[var]} {sub}")
    return names


def test_every_slash_command_has_a_help_entry():
    # global_interaction_check reads admin_only / server_only / private_only from these entries only:
    # a command without one skips every gate.
    entries = [cmd["name"].split(" (")[0].replace("/", "").strip() for cat in HELP_CONFIG.values() for cmd in cat.get("commands", [])]

    missing = [
        name
        for name in _slash_command_names()
        if not any(name == base or name.startswith(base + " ") for base in entries)
    ]

    assert missing == [], f"Slash commands without a HELP_CONFIG entry: {sorted(missing)}"


def test_every_help_entry_is_a_real_command_listed_once():
    # A stale or duplicated entry is shown twice (or under a command that no longer exists) in /help.
    names = [cmd["name"].split(" (")[0].replace("/", "").strip() for cat in HELP_CONFIG.values() for cmd in cat.get("commands", [])]

    duplicated = sorted({name for name in names if names.count(name) > 1})
    stale = sorted(set(names) - set(_slash_command_names()))

    assert duplicated == [], f"Duplicated HELP_CONFIG entries: {duplicated}"
    assert stale == [], f"HELP_CONFIG entries that are not slash commands: {stale}"
