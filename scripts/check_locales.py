"""Validate locale JSON files against locales/en.json for CI."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"
SOURCE_LOCALE = "en"
PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
# Left out of Crowdin on purpose (brand names, placeholders only): they show the English text, so they count
# as translated. Without this, every run warned of 99.1% coverage and a really missing key went unnoticed.
NO_TRANSLATION = {
    "btn_api",
    "btn_discord",
    "cmd_disc_generalsforum_title",
    "cmd_disc_gge_tracker_title",
    "cmd_disc_ranking_title",
    "ev_alli_title",
    "fort_field_name",
    "fort_verify_field_name",
    "rad_list_filter_active",
}


def load_json_strict(path: Path) -> tuple[dict[str, str] | None, list[str]]:
    errors: list[str] = []

    def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                errors.append(f"Clé dupliquée '{key}'")
            result[key] = value
        return result

    try:
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError as exc:
        return None, [f"JSON invalide ligne {exc.lineno}, col {exc.colno}: {exc.msg}"]

    if not isinstance(raw, dict):
        return None, ["La racine du fichier doit être un objet JSON ({...})."]

    for key, value in raw.items():
        if not isinstance(value, str):
            errors.append(f"La clé '{key}' doit être une chaîne (trouvé: {type(value).__name__}).")

    return raw, errors


def extract_placeholders(text: str) -> tuple[set[str], bool]:
    placeholders = set(PLACEHOLDER_RE.findall(text))
    stripped = PLACEHOLDER_RE.sub("", text)
    has_unbalanced_braces = "{" in stripped or "}" in stripped
    return placeholders, has_unbalanced_braces


def gh_error(rel_path: str, msg: str) -> None:
    print(f"::error file={rel_path}::{msg}")


def gh_warning(rel_path: str, msg: str) -> None:
    print(f"::warning file={rel_path}::{msg}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate locale JSON files against locales/en.json.")
    parser.add_argument(
        "--sort",
        action="store_true",
        help="Trie locales/en.json par ordre alphabétique avant de lancer la validation.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source_path = LOCALES_DIR / f"{SOURCE_LOCALE}.json"
    if not source_path.exists():
        print(f"::error::Fichier source introuvable: {source_path}")
        return 1

    source_rel = source_path.relative_to(LOCALES_DIR.parent).as_posix()
    en_data, en_errors = load_json_strict(source_path)
    if en_errors or en_data is None:
        for err in en_errors:
            gh_error(source_rel, err)
        return 1

    if args.sort:
        sorted_en = dict(sorted(en_data.items()))
        if list(en_data.keys()) != list(sorted_en.keys()):
            source_path.write_text(
                json.dumps(sorted_en, indent=4, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            en_data = sorted_en
            print(f"[{SOURCE_LOCALE.upper()}] {source_rel} trié par ordre alphabétique ({len(en_data)} clés).")
        else:
            print(f"[{SOURCE_LOCALE.upper()}] {source_rel} est déjà trié.")

    has_errors = False
    en_placeholders: dict[str, set[str]] = {}
    for key, val in en_data.items():
        ph, unbalanced = extract_placeholders(val)
        en_placeholders[key] = ph
        if unbalanced:
            gh_error(source_rel, f"Accolade non fermée/orpheline dans la clé '{key}'")
            has_errors = True

    total_keys = len(en_data)
    summary_rows: list[str] = [
        "### i18n Locales Check",
        "",
        "| Langue | Clés traduites | Couverture | Obsolètes | Statut |",
        "| :--- | :---: | :---: | :---: | :---: |",
        f"| `{SOURCE_LOCALE}` *(source)* | {total_keys}/{total_keys} | 100.0% | 0 | ✅ |",
    ]

    for path in sorted(LOCALES_DIR.glob("*.json")):
        lang = path.stem
        if lang == SOURCE_LOCALE:
            continue

        rel_path = path.relative_to(LOCALES_DIR.parent).as_posix()
        data, load_errors = load_json_strict(path)
        if load_errors or data is None:
            for err in load_errors:
                gh_error(rel_path, err)
            has_errors = True
            summary_rows.append(f"| `{lang}` | - | - | - | ❌ JSON invalide |")
            continue

        file_errors = 0
        for key, val in data.items():
            if key not in en_data:
                continue

            ph, unbalanced = extract_placeholders(val)
            if unbalanced:
                gh_error(rel_path, f"Accolade non fermée/orpheline dans '{key}'")
                file_errors += 1
                continue

            expected = en_placeholders[key]
            if ph != expected:
                missing = sorted(expected - ph)
                extra = sorted(ph - expected)
                parts = []
                if missing:
                    parts.append(f"manquants: {', '.join(missing)}")
                if extra:
                    parts.append(f"inattendus: {', '.join(extra)}")
                gh_error(rel_path, f"Placeholders invalides dans '{key}' ({'; '.join(parts)})")
                file_errors += 1

        translated = sum(
            1 for k in en_data if k in NO_TRANSLATION or (isinstance(data.get(k), str) and data[k].strip())
        )
        missing_count = total_keys - translated
        coverage = (translated / total_keys * 100.0) if total_keys else 100.0
        obsolete_keys = sorted(set(data) - set(en_data))

        if missing_count > 0:
            gh_warning(
                rel_path,
                f"Couverture {lang.upper()}: {coverage:.1f}% ({translated}/{total_keys}, {missing_count} clé(s) manquante(s))",
            )
        if obsolete_keys:
            preview = ", ".join(obsolete_keys[:5]) + ("..." if len(obsolete_keys) > 5 else "")
            gh_warning(rel_path, f"{len(obsolete_keys)} clé(s) absente(s) de en.json: {preview}")

        if file_errors:
            has_errors = True
            status = f"❌ {file_errors} erreur(s)"
        elif missing_count > 0:
            status = "⚠️ Partiel"
        else:
            status = "✅ Complet"

        summary_rows.append(
            f"| `{lang}` | {translated}/{total_keys} | {coverage:.1f}% | {len(obsolete_keys)} | {status} |"
        )
        print(f"[{lang.upper()}] {translated}/{total_keys} ({coverage:.1f}%) | erreurs: {file_errors}")

    summary_file = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as f:
            f.write("\n".join(summary_rows) + "\n")

    return 1 if has_errors else 0


if __name__ == "__main__":
    sys.exit(main())
