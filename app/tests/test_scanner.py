"""Tests for the hybrid Windows game save auto-scanner."""

from __future__ import annotations

from pathlib import Path
import struct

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
    assert by_name["Elden Ring"].category == "Known Game"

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


def test_scanner_resolves_uninstalled_steam_appids_via_sharded_appinfo_and_catalog(tmp_path: Path):
    steam = tmp_path / "Steam"

    # 1. Uninstalled popular game (105600 = Terraria) -> no appmanifest, resolved from built-in table
    terraria_remote = steam / "userdata" / "99999" / "105600" / "remote"
    terraria_remote.mkdir(parents=True)
    (terraria_remote / "world1.wld").write_bytes(b"terraria_world")

    # 2. Uninstalled custom AppID (999888) -> resolved from synthetic sharded appcache/appinfo/appinfo_00.vdf
    custom_remote = steam / "userdata" / "99999" / "999888" / "remote"
    custom_remote.mkdir(parents=True)
    (custom_remote / "slot.sav").write_bytes(b"custom_save")

    # Build a minimal valid 0x0756442A sharded appinfo_00.vdf containing AppID 999888 -> "Secret Indie RPG™"
    strs = [b"appinfo", b"common", b"name"]
    str_blob = b"\x00".join(strs) + b"\x00"
    vdf_chunk = (
        b"\x00" * 20  # 20-byte SHA-1 prefix
        + b"\x00" + struct.pack("<I", 0)  # dict "appinfo"
        + b"\x00" + struct.pack("<I", 1)  # dict "common"
        + b"\x01" + struct.pack("<I", 2) + "Secret Indie RPG™".encode("utf-8") + b"\x00"
        + b"\x08\x08\x08"
    )
    rec_80 = struct.pack("<3I", 999888, 0, len(vdf_chunk)) + b"\x00" * (80 - 12)
    header_44 = struct.pack(
        "<9I",
        0x0756442A,
        1,
        0,
        256,
        1,
        80,
        len(strs),
        len(str_blob),
        len(vdf_chunk),
    ) + b"\x00" * 8
    appinfo_dir = steam / "appcache" / "appinfo"
    appinfo_dir.mkdir(parents=True)
    (appinfo_dir / "appinfo_00.vdf").write_bytes(header_44 + rec_80 + str_blob + vdf_chunk)

    empty_roots = {k: [] for k in ("home", "documents", "saved_games", "local", "locallow", "roaming")}
    candidates = scan_for_game_saves(
        roots_override=empty_roots,
        steam_root_override=steam,
        include_steam=True,
        cache_dir=tmp_path / "cache",
    )
    by_name = {c.name: c for c in candidates}
    assert "Terraria" in by_name
    assert "Secret Indie RPG" in by_name
    assert "Steam App 999888" not in by_name


def test_scanner_filters_publisher_noise_and_suppresses_nested_duplicates(tmp_path: Path):
    docs = tmp_path / "Documents"
    local = tmp_path / "Local"

    # Known catalog matches Rockstar Games\Red Dead Redemption 2\Profiles;
    # parent Rockstar Games\Red Dead Redemption 2 must NOT appear as a duplicate,
    # and Rockstar Games\Social Club + Launcher must be filtered out!
    rdr_profiles = docs / "Rockstar Games" / "Red Dead Redemption 2" / "Profiles"
    rdr_profiles.mkdir(parents=True)
    (rdr_profiles / "SRDR30000").write_bytes(b"arthur")

    social_club = docs / "Rockstar Games" / "Social Club"
    social_club.mkdir(parents=True)
    (social_club / "profile.dat").write_bytes(b"noise")

    launcher = docs / "Rockstar Games" / "Launcher"
    launcher.mkdir(parents=True)
    (launcher / "settings.json").write_text("{}", encoding="utf-8")

    # Hk_project -> Stray
    stray = local / "Hk_project" / "Saved" / "SaveGames"
    stray.mkdir(parents=True)
    (stray / "Slot_1.sav").write_bytes(b"meow")

    roots = {
        "home": [tmp_path],
        "documents": [docs],
        "saved_games": [],
        "local": [local],
        "locallow": [],
        "roaming": [],
    }
    candidates = scan_for_game_saves(roots_override=roots, include_steam=False)
    names = [c.name for c in candidates]
    assert names.count("Red Dead Redemption 2") == 1
    assert "Social Club" not in names
    assert "Launcher" not in names
    assert "Stray" in names


def test_scanner_detects_local_root_nuts_and_it_takes_two_without_app_noise(tmp_path: Path):
    local = tmp_path / "Local"
    itt = local / "ItTakesTwo"
    itt.mkdir(parents=True)
    (itt / "SaveData.Nuts").write_bytes(b"cody_and_may")

    custom_local = local / "CustomCoop"
    custom_local.mkdir(parents=True)
    (custom_local / "progress.nuts").write_bytes(b"coop")

    noisy_app = local / "RandomElectronApp"
    noisy_app.mkdir(parents=True)
    (noisy_app / "settings.json").write_text("{}", encoding="utf-8")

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
    assert "It Takes Two" in by_name
    assert by_name["It Takes Two"].category == "Known Game"
    assert "CustomCoop" in by_name
    assert "RandomElectronApp" not in by_name


def test_resolve_steam_app_names_negative_cache_and_parallel_lookup(tmp_path: Path, monkeypatch):
    import json
    from src import scanner

    calls: list[str] = []

    def _fake_lookup(appid: str, timeout: float = 1.5):
        calls.append(appid)
        if appid == "111111":
            return "Resolved Indie"
        return None

    monkeypatch.setattr(scanner, "_lookup_steam_store_api", _fake_lookup)
    cache_dir = tmp_path / "cache"
    steam = tmp_path / "Steam"
    (steam / "steamapps").mkdir(parents=True)

    names1 = scanner.resolve_steam_app_names(
        steam,
        ["111111", "222222"],
        cache_dir=cache_dir,
        allow_online_lookup=True,
    )
    assert names1 == {"111111": "Resolved Indie"}
    assert set(calls) == {"111111", "222222"}

    cache_payload = json.loads((cache_dir / "steam_appid_cache.json").read_text(encoding="utf-8"))
    assert cache_payload["111111"] == "Resolved Indie"
    assert "222222" in cache_payload["_failed"]

    # Second scan skips both positive-cached and negative-cached AppIDs
    calls.clear()
    names2 = scanner.resolve_steam_app_names(
        steam,
        ["111111", "222222"],
        cache_dir=cache_dir,
        allow_online_lookup=True,
    )
    assert names2 == {"111111": "Resolved Indie"}
    assert calls == []


def test_resolve_steam_app_names_skips_caching_transient_network_errors(tmp_path: Path, monkeypatch):
    import json
    from src import scanner

    def _fake_lookup(appid: str, timeout: float = 1.5):
        return scanner._STEAM_TRANSIENT_ERROR

    monkeypatch.setattr(scanner, "_lookup_steam_store_api", _fake_lookup)
    cache_dir = tmp_path / "cache"
    steam = tmp_path / "Steam"
    (steam / "steamapps").mkdir(parents=True)

    names = scanner.resolve_steam_app_names(
        steam,
        ["333333"],
        cache_dir=cache_dir,
        allow_online_lookup=True,
    )
    assert names == {}
    cache_path = cache_dir / "steam_appid_cache.json"
    if cache_path.exists():
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        assert "333333" not in data.get("_failed", {})
