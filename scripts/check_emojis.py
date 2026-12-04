"""CI check: emoji assets respect Discord limits, every {e_xxx} / emo("e_xxx") resolves, and code reaches
emojis only through {e_xxx} in t() or emo() (never DICT_EMOJIS directly)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER_RE = re.compile(r"\{(e_\w+)\}")
CUSTOM_RE = re.compile(r"<a?:\w+:\d+>")
NAME_RE = re.compile(r"^[a-z0-9_]{2,32}$")  # lowercase, so the key e_<name> is unique
MAX_BYTES = 256 * 1024  # Discord: max size of an (animated) emoji
MAX_APP_EMOJIS = 2000  # Discord: max application emojis per app
EXTENSIONS = (".png", ".gif", ".webp")  # same list as emojis.local_emoji_files
DICT_READERS = ("emojis.py", "utils.py", "cogs/admin/i18n.py")  # the registry, t() and the !check_emojis diagnostic
# Plain-text fields: Discord shows a custom emoji there as raw "<:name:id>" (use a Unicode emoji or the emoji= field).
# Checked with !check_emojis (2026-12): embed title, description, field name and value render it; author, footer don't.
PLAIN_TEXT_ARGS = {
    "Modal": {"title"},
    "TextInput": {"label", "placeholder", "default"},
    "Label": {"text", "description"},
    "SelectOption": {"label", "description"},
    "Select": {"placeholder"},
    "select": {"placeholder"},
    "Button": {"label"},
    "button": {"label"},
    "Choice": {"name"},
    "set_footer": {"text"},
    "set_author": {"name"},
}


def emoji_tables() -> dict[str, dict[str, str]]:
    tree = ast.parse((ROOT / "emojis.py").read_text(encoding="utf-8"))
    return {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("DICT_EMOJIS", "EMOJI_ALIASES")
    }


def image_type(data: bytes) -> str:
    """The extension matching the file content (Discord reads the content, not the name)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return "unknown"


def callee(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def main() -> int:
    tables = emoji_tables()
    unicode_keys = set(tables["DICT_EMOJIS"])
    folder = sorted((ROOT / "assets" / "emojis").iterdir())
    assets = [p for p in folder if p.suffix.lower() in EXTENSIONS]
    stems = {p.stem.lower() for p in assets}
    aliases = tables["EMOJI_ALIASES"]
    known = unicode_keys | set(aliases) | {f"e_{s}" for s in stems}
    errors: list[str] = [
        f"assets/emojis/{p.name}: never uploaded, use {'/'.join(EXTENSIONS)}" for p in folder if p not in assets
    ]

    if len(assets) > MAX_APP_EMOJIS:
        errors.append(f"{len(assets)} emojis in assets/emojis, Discord allows {MAX_APP_EMOJIS} per app")
    seen: dict[str, str] = {}
    for p in assets:
        if not NAME_RE.match(p.stem):
            errors.append(f"assets/emojis/{p.name}: name must be 2-32 chars of a-z, 0-9 or _")
        data = p.read_bytes()
        if (kind := image_type(data)) != p.suffix.lower():
            errors.append(f"assets/emojis/{p.name}: the file content is {kind}, rename or convert it")
        if len(data) > MAX_BYTES:
            errors.append(f"assets/emojis/{p.name}: {len(data)} bytes, Discord max is {MAX_BYTES}")
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            errors.append(f"assets/emojis/{p.name}: same image as {seen[digest]}, keep only one")
        seen.setdefault(digest, p.name)
    for key, target in aliases.items():
        if target.lower() not in stems:
            errors.append(f"emojis.py EMOJI_ALIASES[{key!r}]: no assets/emojis/{target}.png")

    en = json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8"))

    def custom_emojis_in(expr: ast.AST, assigns: dict[str, list[ast.AST]], depth: int = 0) -> list[str]:
        found = []
        for sub in ast.walk(expr):
            texts = []
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                texts.append(sub.value)
            elif isinstance(sub, ast.Call) and callee(sub) == "t" and len(sub.args) > 1:
                key = sub.args[1]
                texts.append(en.get(key.value, "") if isinstance(key, ast.Constant) else "")
            elif isinstance(sub, ast.Call) and callee(sub) == "emo" and sub.args:
                key = sub.args[0]
                if isinstance(key, ast.Constant) and key.value not in unicode_keys:
                    found.append(key.value)
            elif isinstance(sub, ast.Name) and depth == 0:
                for value in assigns.get(sub.id, []):
                    found += custom_emojis_in(value, assigns, depth + 1)
            for text in texts:
                found += [k for k in PLACEHOLDER_RE.findall(text) if k not in unicode_keys] + CUSTOM_RE.findall(text)
        return found

    used: list[tuple[str, str]] = []
    refs: set[str] = set()  # every key the code or en.json names, to find unused images and keys
    prefixes: set[str] = set()  # emo(f"e_division{n}")
    # shortcut: any e_xxx= keyword anywhere counts as provided; check per call if false negatives show up.
    kwargs: set[str] = set()
    for path in [
        ROOT / "emojis.py",
        ROOT / "utils.py",
        ROOT / "discord_bot.py",
        *sorted((ROOT / "cogs").rglob("*.py")),
    ]:
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # shortcut: variables are followed one level, by name, across the whole file.
        assigns: dict[str, list[ast.AST]] = defaultdict(list)
        # {e_x} is only resolved by t(): elsewhere it must be data handed to t() later (a dict value).
        resolved: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigns[target.id].append(node.value)
            elif isinstance(node, ast.Call) and callee(node) == "t":
                resolved |= {id(sub) for sub in ast.walk(node)}
            elif isinstance(node, ast.Dict):
                resolved |= {id(sub) for value in node.values for sub in ast.walk(value)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                placeholders = PLACEHOLDER_RE.findall(node.value)
                if rel != "emojis.py":
                    refs.update(placeholders)
                    refs.update(re.findall(r"^e_\w+$", node.value))
                used += [(f"{rel}:{node.lineno}", k) for k in placeholders]
                if placeholders and id(node) not in resolved:
                    errors.append(
                        f"{rel}:{node.lineno}: {{{placeholders[0]}}} outside t() is shown as raw text, "
                        f"use emo({placeholders[0]!r})"
                    )
                if CUSTOM_RE.search(node.value):
                    errors.append(
                        f"{rel}:{node.lineno}: hardcoded emoji ID, use an {{e_name}} key (IDs change per app)"
                    )
            elif isinstance(node, ast.Name) and node.id == "DICT_EMOJIS" and rel not in DICT_READERS:
                errors.append(f"{rel}:{node.lineno}: DICT_EMOJIS outside emojis.py, use emo('e_x') or {{e_x}} in t()")
            elif isinstance(node, ast.Call):
                key = node.args[0] if callee(node) == "emo" and node.args else None
                if isinstance(key, ast.Constant):
                    used.append((f"{rel}:{node.lineno}", key.value))
                    if key.value in aliases:
                        errors.append(
                            f"{rel}:{node.lineno}: use emo('e_{aliases[key.value].lower()}'), "
                            "EMOJI_ALIASES only keep the names translations already use"
                        )
                elif isinstance(key, ast.JoinedStr) and isinstance(key.values[0], ast.Constant):
                    prefixes.add(key.values[0].value)
                kwargs |= {kw.arg for kw in node.keywords if kw.arg}
                fields = PLAIN_TEXT_ARGS.get(callee(node), set())
                if callee(node) == "__init__" and isinstance(node.func.value, ast.Call):
                    fields = {"title"}  # super().__init__(title=...) in a Modal subclass
                for kw in node.keywords:
                    if kw.arg in fields and (found := custom_emojis_in(kw.value, assigns)):
                        errors.append(
                            f"{rel}:{node.lineno}: custom emoji {sorted(set(found))} in {callee(node)}({kw.arg}=...), "
                            "Discord shows it as raw text there"
                        )
    for key, value in en.items():
        used += [(f"locales/en.json [{key}]", k) for k in PLACEHOLDER_RE.findall(value)]
        refs.update(PLACEHOLDER_RE.findall(value))
        if CUSTOM_RE.search(value):
            errors.append(f"locales/en.json [{key}]: hardcoded emoji ID, use an {{e_name}} placeholder")

    for where, key in used:
        if key not in known and key not in kwargs:
            errors.append(f"{where}: {{{key}}} is not a known emoji, Discord would show it as raw text")

    alias_targets = {target.lower() for key, target in aliases.items() if key in refs}
    errors += [f"emojis.py EMOJI_ALIASES[{k!r}]: not used, remove it" for k in aliases if k not in refs]
    errors += [f"emojis.py DICT_EMOJIS[{k!r}]: not used, remove it" for k in sorted(unicode_keys - refs)]
    errors += [
        f"assets/emojis/{p.name}: never used, delete it (git history keeps it) then run !emojis_prune"
        for p in assets
        if f"e_{p.stem}" not in refs
        and p.stem not in alias_targets
        and not any(f"e_{p.stem}".startswith(prefix) for prefix in prefixes)
    ]

    for err in errors:
        print(f"::error::{err}" if "GITHUB_ACTIONS" in os.environ else f"ERROR: {err}")
    if not errors:
        print(f"Emojis OK ({len(assets)} assets, {len(used)} placeholders)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
