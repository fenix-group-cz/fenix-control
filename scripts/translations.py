#!/usr/bin/env python3
"""
Translation verification script for Fenix TFT integration.

This script checks translation files against en.json (source) and reports:
- Missing keys: present in en.json but missing in translation
- Extra keys: present in translation but not in en.json
- Untranslated values: a value left byte-identical to the English source that
  looks like a sentence (not a short label such as "Email" or "Boost")

Usage: python scripts/translations.py
"""

import json
import sys
from pathlib import Path

# Keys whose value is legitimately identical to English in some/all languages
# (brand names, sentences that genuinely do not change). Dotted, as produced by
# collect_values. Add a key here only after confirming the value is correct as-is.
IDENTICAL_OK: set[str] = set()

# A value identical to English is treated as a possible untranslated sentence
# when it ends with sentence punctuation, or is at least this long and has a space.
MIN_SENTENCE_LEN = 25


def collect_keys(data: dict, prefix: str = "") -> set[str]:
    """Recursively collect all dot-separated keys from a dict."""
    keys = set()
    if isinstance(data, dict):
        for k, v in data.items():
            p = f"{prefix}.{k}" if prefix else k
            keys.add(p)
            if isinstance(v, dict):
                keys |= collect_keys(v, p)
    return keys


def collect_values(data: dict, prefix: str = "") -> dict[str, str]:
    """Recursively collect dot-separated key to leaf string value."""
    values: dict[str, str] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            p = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                values.update(collect_values(v, p))
            elif isinstance(v, str):
                values[p] = v
    return values


def looks_untranslated(value: str) -> bool:
    """Return True when a value looks like a sentence, not a short label."""
    v = value.strip()
    return v.endswith((".", "?", "!")) or (len(v) >= MIN_SENTENCE_LEN and " " in v)


def report_file(
    tf: str,
    missing: list[str],
    extra: list[str],
    untranslated: list[str],
    en_values: dict[str, str],
) -> None:
    """Print the issues found for one translation file."""
    print(f"\n{tf}:")  # noqa: T201
    if missing:
        print(f"  Missing keys ({len(missing)}):")  # noqa: T201
        for k in missing:
            print(f"    {k}")  # noqa: T201
    if extra:
        print(f"  Extra keys ({len(extra)}):")  # noqa: T201
        for k in extra:
            print(f"    {k}")  # noqa: T201
    if untranslated:
        print(f"  Untranslated, same as en ({len(untranslated)}):")  # noqa: T201
        for k in untranslated:
            print(f"    {k}: {en_values[k]!r}")  # noqa: T201


def main() -> None:
    """Check translation alignment."""
    repo_root = Path(__file__).parent.parent
    translations_dir = repo_root / "custom_components" / "fenix_tft" / "translations"

    if not translations_dir.exists():
        print(f"Error: Translations directory not found: {translations_dir}")  # noqa: T201
        sys.exit(1)

    # Load English (source)
    en_file = translations_dir / "en.json"
    if not en_file.exists():
        print(f"Error: en.json not found: {en_file}")  # noqa: T201
        sys.exit(1)

    with en_file.open(encoding="utf-8") as f:
        en_data = json.load(f)

    en_keys = collect_keys(en_data)
    en_values = collect_values(en_data)

    # Check each translation file
    # Every language file in the folder, so a new one is checked without a change here
    translation_files = sorted(
        path.name for path in translations_dir.glob("*.json") if path.name != "en.json"
    )
    all_good = True

    for tf in translation_files:
        tf_path = translations_dir / tf
        with tf_path.open(encoding="utf-8") as f:
            tf_data = json.load(f)

        tf_keys = collect_keys(tf_data)
        tf_values = collect_values(tf_data)

        missing = sorted(en_keys - tf_keys)
        extra = sorted(tf_keys - en_keys)
        untranslated = sorted(
            k
            for k, v in tf_values.items()
            if k not in IDENTICAL_OK and en_values.get(k) == v and looks_untranslated(v)
        )

        if missing or extra or untranslated:
            all_good = False
            report_file(tf, missing, extra, untranslated, en_values)
        else:
            print(f"{tf}: OK")  # noqa: T201

    if all_good:
        print("\nAll translations are aligned with en.json.")  # noqa: T201
        sys.exit(0)
    else:
        print("\nSome translations have issues. Please fix them.")  # noqa: T201
        sys.exit(1)


if __name__ == "__main__":
    main()
