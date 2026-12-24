"""Tests for English-default + Turkish internationalization (i18n) parity and live switching."""

from __future__ import annotations

import re

from src.i18n import (
    TRANSLATIONS,
    get_language,
    language_code_to_label,
    language_label_to_code,
    localize_category,
    set_language,
    t,
)


_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def test_default_language_and_switching():
    set_language("en")
    assert get_language() == "en"
    assert t("btn_backup_all") == "Backup All Now"
    assert localize_category("Known Game") == "Known Game"
    assert localize_category("Documents (Rockstar Games)") == "Documents (Rockstar Games)"

    set_language("tr")
    assert get_language() == "tr"
    assert t("btn_backup_all") == "Şimdi Tümünü Yedekle"
    assert localize_category("Known Game") == "Bilinen Oyun"
    assert localize_category("Documents (Rockstar Games)") == "Belgeler (Rockstar Games)"

    # Unknown language falls back safely to English
    assert set_language("xx") == "en"
    assert get_language() == "en"


def test_en_and_tr_translation_key_and_placeholder_parity():
    en_keys = set(TRANSLATIONS["en"].keys())
    tr_keys = set(TRANSLATIONS["tr"].keys())

    missing_in_tr = en_keys - tr_keys
    extra_in_tr = tr_keys - en_keys
    assert not missing_in_tr, f"Missing Turkish keys: {sorted(missing_in_tr)}"
    assert not extra_in_tr, f"Extra Turkish keys not in English: {sorted(extra_in_tr)}"

    for key in sorted(en_keys):
        en_placeholders = set(_PLACEHOLDER_RE.findall(TRANSLATIONS["en"][key]))
        tr_placeholders = set(_PLACEHOLDER_RE.findall(TRANSLATIONS["tr"][key]))
        assert en_placeholders == tr_placeholders, (
            f"Placeholder mismatch for key '{key}': en={en_placeholders}, tr={tr_placeholders}"
        )


def test_language_label_helpers():
    assert language_code_to_label("en") == "English"
    assert language_code_to_label("tr") == "Türkçe"
    assert language_label_to_code("English") == "en"
    assert language_label_to_code("Türkçe") == "tr"
    assert language_label_to_code("unknown") == "en"
