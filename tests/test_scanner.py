"""Tests for the hybrid Windows game save auto-scanner."""

from __future__ import annotations

from pathlib import Path

from src.models import GameEntry
from src.scanner import scan_for_game_saves


def test_scanner_discovers_all_tiers_and_resolves_steam_names(tmp_path: Path):
    docs = tmp_path / "Documents"
    saved_games = tmp_path / "SavedGames"
    local = tmp_path / "AppData" / "Local"
    locallow = tmp_path / "AppData" / "LocalLow"
    roaming = tmp_path / "AppData" / "Roaming"
    steam = tmp_path / "Steam"

    # 1. Known catalog game (Elden Ring in Roaming)
    er = roaming / "EldenRing"
    er.mkdir(parents=True)
    (er / "ER0000.sl2").write_bytes(b"elden_save")

    # 2. My Games entry
    mg = docs / "My Games" / "CustomRPG"
    mg.mkdir(parents=True)
    (mg / "save01.sav").write_bytes(b"rpg_save")

    # 3. Saved Games with publisher container (CD Projekt Red -> Cyberpunk 2077)
    cp = saved_games / "CD Projekt Red" / "Cyberpunk 2077"
    cp.mkdir(parents=True)
    (cp / "sav.dat").write_bytes(b"v_save")

    # 4. Unreal Engine heuristic (AppData/Local/<Game>/Saved/SaveGames)
    ue = local / "MyUnrealGame" / "Saved" / "SaveGames"
    ue.mkdir(parents=True)
    (ue / "Slot0.sav").write_bytes(b"ue5_save")

    # 5. Unity / LocalLow heuristic (game kept, non-game vendor ignored)
    unity_game = locallow / "CoolIndieStudio" / "PixelQuest"
    unity_game.mkdir(parents=True)
    (unity_game / "player.save").write_bytes(b"indie_save")

    ignored_vendor = locallow / "Microsoft" / "EdgeStuff"
    ignored_vendor.mkdir(parents=True)
    (ignored_vendor / "data.json").write_text("{}", encoding="utf-8")

    # 6. Steam userdata + appmanifest name resolution
    steamapps = steam / "steamapps"
    steamapps.mkdir(parents=True)
    (steamapps / "appmanifest_1245620.acf").write_text(
        '"AppState"\n{\n  "appid" "1245620"\n  "name" "Hades Test Steam"\n}\n',
        encoding="utf-8",
    )
    steam_remote = steam / "userdata" / "123456" / "1245620" / "remote"
    steam_remote.mkdir(parents=True)
    (steam_remote / "Profile1.sav").write_bytes(b"steam_save")

    roots = {
        "home": [tmp_path],
        "documents": [docs],
        "saved_games": [saved_games],
        "local": [local],
        "locallow": [locallow],
        "roaming": [roaming],
    }

    already = [GameEntry(name="Elden Ring", source_paths=[str(er)])]

    candidates = scan_for_game_saves(
        existing_games=already,
        size_warning_mb=1,
        roots_override=roots,
        steam_root_override=steam,
        include_steam=True,
    )

    by_name = {c.name: c for c in candidates}
    assert "Elden Ring" in by_name
    assert by_name["Elden Ring"].already_added is True
    assert by_name["Elden Ring"].category == "Bilinen Oyun"

    assert "CustomRPG" in by_name
    assert by_name["CustomRPG"].category == "My Games"
    assert by_name["CustomRPG"].already_added is False

    assert "Cyberpunk 2077" in by_name

    assert "MyUnrealGame" in by_name
    assert by_name["MyUnrealGame"].category == "Unreal Engine"

    assert "PixelQuest" in by_name
    assert by_name["PixelQuest"].category == "Unity / LocalLow"
    assert "EdgeStuff" not in by_name

    assert "Hades Test Steam" in by_name
    assert by_name["Hades Test Steam"].category == "Steam"


def test_scanner_marks_ignored_and_likely_online_games(tmp_path: Path):
    saved_games = tmp_path / "SavedGames"
    apex = saved_games / "Respawn" / "Apex"
    apex.mkdir(parents=True)
    (apex / "settings.cfg").write_text("fov=110", encoding="utf-8")

    fortnite = tmp_path / "Local" / "FortniteGame" / "Saved" / "SaveGames"
    fortnite.mkdir(parents=True)
    (fortnite / "client.sav").write_bytes(b"cfg")

    roots = {
        "home": [tmp_path],
        "documents": [],
        "saved_games": [saved_games],
        "local": [tmp_path / "Local"],
        "locallow": [],
        "roaming": [],
    }

    candidates = scan_for_game_saves(
        ignored_paths=[str(apex)],
        roots_override=roots,
        include_steam=False,
    )
    by_name = {c.name: c for c in candidates}
    assert by_name["Apex"].ignored is True
    assert by_name["Apex"].likely_online is True
    assert by_name["Fortnite"].ignored is False
    assert by_name["Fortnite"].likely_online is True


def test_scanner_resolves_unreal_codenames(tmp_path: Path):
    local = tmp_path / "Local"
    sb = local / "SB" / "Saved" / "SaveGames"
    sb.mkdir(parents=True)
    (sb / "StellarSlot.sav").write_bytes(b"eve")

    pal = local / "Pal" / "Saved" / "SaveGames"
    pal.mkdir(parents=True)
    (pal / "World.sav").write_bytes(b"pal")

    roots = {
        "home": [tmp_path],
        "documents": [],
        "saved_games": [],
        "local": [local],
        "locallow": [],
        "roaming": [],
    }
    candidates = scan_for_game_saves(roots_override=roots, include_steam=False)
    by_name = {c.name: c for c in candidates}
    assert "Stellar Blade" in by_name
    assert "Palworld" in by_name
