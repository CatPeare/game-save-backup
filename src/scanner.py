"""Hybrid game save auto-scanner for Windows.

Combines:
1. Known Windows folders via SHGetKnownFolderPath (handles OneDrive / redirected Documents).
2. Curated built-in catalog of popular PC games.
3. Dedicated save directories (`Documents/My Games`, `Saved Games`, major publishers).
4. Unreal Engine (`AppData/Local/*/Saved/SaveGames`) and Unity (`AppData/LocalLow/*/*`) heuristics.
5. Steam `userdata` scanner with real game-name resolution via local `appmanifest_*.acf` files.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
from typing import Callable, Iterable
import uuid

from .config import win_long_path
from .models import GameEntry, ScanCandidate


# Windows Known Folder GUIDs
_KNOWN_FOLDER_GUIDS = {
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "saved_games": "{4C5C32FF-BB9D-43B0-B5B4-2D72E54EAAA4}",
    "local": "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}",
    "locallow": "{A520A1A4-1780-4FF6-BD18-167343C5AF16}",
    "roaming": "{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}",
}

# Curated catalog: (Display Name, root_key, relative_subpath)
KNOWN_GAME_CATALOG: list[tuple[str, str, str]] = [
    ("Elden Ring", "roaming", "EldenRing"),
    ("Dark Souls III", "roaming", "DarkSoulsIII"),
    ("Dark Souls II", "roaming", "DarkSoulsII"),
    ("Dark Souls: Remastered", "documents", r"NBGI\DARK SOULS REMASTERED"),
    ("Sekiro: Shadows Die Twice", "roaming", "Sekiro"),
    ("Armored Core VI", "roaming", "ArmoredCore6"),
    ("Baldur's Gate 3", "local", r"Larian Studios\Baldur's Gate 3\PlayerProfiles"),
    ("Divinity: Original Sin 2", "documents", r"Larian Studios\Divinity Original Sin 2 Definitive Edition\PlayerProfiles"),
    ("Cyberpunk 2077", "saved_games", r"CD Projekt Red\Cyberpunk 2077"),
    ("The Witcher 3", "documents", r"The Witcher 3\gamesaves"),
    ("Skyrim Special Edition", "documents", r"My Games\Skyrim Special Edition\Saves"),
    ("Fallout 4", "documents", r"My Games\Fallout4\Saves"),
    ("Starfield", "documents", r"My Games\Starfield\Saves"),
    ("Hogwarts Legacy", "local", r"Hogwarts Legacy\Saved\SaveGames"),
    ("Stardew Valley", "roaming", r"StardewValley\Saves"),
    ("Hollow Knight", "locallow", r"Team Cherry\Hollow Knight"),
    ("Hollow Knight: Silksong", "locallow", r"Team Cherry\Hollow Knight Silksong"),
    ("Terraria", "documents", r"My Games\Terraria"),
    ("Minecraft", "roaming", r".minecraft\saves"),
    ("Factorio", "roaming", r"Factorio\saves"),
    ("RimWorld", "locallow", r"Ludeon Studios\RimWorld by Ludeon Studios\Saves"),
    ("Valheim", "locallow", r"IronGate\Valheim"),
    ("Palworld", "local", r"Pal\Saved\SaveGames"),
    ("Hades", "saved_games", "Hades"),
    ("Hades II", "saved_games", "Hades II"),
    ("Vampire Survivors", "roaming", "Vampire_Survivors"),
    ("Celeste", "roaming", "Celeste"),
    ("Cuphead", "roaming", "Cuphead"),
    ("Balatro", "roaming", "Balatro"),
    ("No Man's Sky", "roaming", r"HelloGames\NMS"),
    ("Satisfactory", "local", r"FactoryGame\Saved\SaveGames"),
    ("Manor Lords", "local", r"ManorLords\Saved\SaveGames"),
    ("Project Zomboid", "home", r"Zomboid\Saves"),
    ("GTA V", "documents", r"Rockstar Games\GTA V\Profiles"),
    ("Red Dead Redemption 2", "documents", r"Rockstar Games\Red Dead Redemption 2\Profiles"),
    ("Euro Truck Simulator 2", "documents", r"Euro Truck Simulator 2\profiles"),
    ("American Truck Simulator", "documents", r"American Truck Simulator\profiles"),
    ("Mount & Blade II: Bannerlord", "documents", r"Mount and Blade II Bannerlord\Game Saves"),
    ("Civilization VI", "documents", r"My Games\Sid Meier's Civilization VI\Saves"),
    ("Cities: Skylines II", "locallow", r"Colossal Order\Cities Skylines II\Saves"),
    ("Sons of the Forest", "locallow", r"Endnight\SonsOfTheForest\Saves"),
    ("The Forest", "locallow", r"SKS\TheForest"),
    ("Subnautica", "locallow", r"Unknown Worlds\Subnautica\Subnautica\SavedGames"),
    ("Subnautica: Below Zero", "locallow", r"Unknown Worlds\Subnautica Below Zero\SubnauticaZero\SavedGames"),
    ("Outer Wilds", "locallow", r"Mobius Digital\Outer Wilds"),
    ("Lethal Company", "locallow", r"ZeekerssRBLX\Lethal Company"),
    ("Phasmophobia", "locallow", r"Kinetic Games\Phasmophobia"),
    ("Dave the Diver", "locallow", r"nexon\DAVE THE DIVER"),
    ("God of War", "saved_games", "God of War"),
    ("God of War Ragnarök", "saved_games", "God of War Ragnarok"),
    ("Marvel's Spider-Man Remastered", "documents", "Marvel's Spider-Man Remastered"),
    ("Ghost of Tsushima", "documents", "Ghost of Tsushima DIRECTOR'S CUT"),
    ("The Last of Us Part I", "saved_games", "The Last of Us Part I"),
    ("Kingdom Come: Deliverance", "saved_games", r"kingdomcome\saves"),
    ("Kingdom Come: Deliverance II", "saved_games", r"kingdomcome2\saves"),
    ("Black Myth: Wukong", "local", r"b1\Saved\SaveGames"),
    ("Clair Obscur: Expedition 33", "local", r"Sandfall\Saved\SaveGames"),
    ("Assetto Corsa", "documents", "Assetto Corsa"),
    ("BeamNG.drive", "local", "BeamNG.drive"),
    ("Don't Starve Together", "documents", r"Klei\DoNotStarveTogether"),
    ("Oxygen Not Included", "documents", r"Klei\OxygenNotIncluded\save_files"),
    ("Football Manager 2024", "documents", r"Sports Interactive\Football Manager 2024\games"),
    ("EA Sports FC 24", "documents", "FC 24"),
    ("EA Sports FC 25", "documents", "FC 25"),
    ("The Sims 4", "documents", r"Electronic Arts\The Sims 4\saves"),
    ("Diablo II: Resurrected", "saved_games", "Diablo II Resurrected"),
    ("Control", "local", r"Remedy\Control"),
    ("Alan Wake 2", "local", r"Remedy\AlanWake2"),
    ("Hades (Documents)", "documents", r"Saved Games\Hades"),
    ("S.T.A.L.K.E.R. 2", "local", r"Stalker2\Saved\SaveGames"),
    ("Silent Hill 2", "local", r"SilentHill2\Saved\SaveGames"),
    ("Lies of P", "local", r"LiesofP\Saved\SaveGames"),
    ("Frostpunk 2", "local", r"11bitstudios\Frostpunk2\Saved\SaveGames"),
    ("Schedule I", "locallow", r"TVGS\Schedule I\Saves"),
]

# Publisher folders in Documents / Saved Games whose direct children are individual games
_PUBLISHER_CONTAINER_NAMES = {
    "cd projekt red",
    "electronic arts",
    "rockstar games",
    "paradox interactive",
    "larian studios",
    "klei",
    "capcom",
    "wb games",
    "2k games",
    "bioware",
    "ubisoft",
    "square enix",
    "blizzard entertainment",
    "ea sports",
    "sports interactive",
    "avalanche studios",
    "koeitecmo",
    "respawn",
    "id software",
    "tangogameworks",
    "arkane studios",
    "machinegames",
    "nightdive studios",
    "fromsoftware",
    "remedy",
    "supergiant games",
    "11bitstudios",
}

# Non-game vendors/folders to ignore during LocalLow / Local heuristic scans
_IGNORED_VENDORS = {
    "microsoft",
    "google",
    "adobe",
    "intel",
    "nvidia",
    "nvidia corporation",
    "amd",
    "mozilla",
    "temp",
    "packages",
    "programs",
    "python",
    "pip",
    "jetbrains",
    "discord",
    "spotify",
    "slack",
    "zoom",
    "valve",
    "steam",
    "epicgameslauncher",
    "origin",
    "ea desktop",
    "ubisoft game launcher",
    "battle.net",
    "gog.com",
    "sun",
    "oracle",
    "unity",
    "defaultcompany",
    "crashdumps",
    "d3dscache",
    "squirreltemp",
    "elevateddiagnostics",
    "connecteddevicesplatform",
    "comms",
    "peerdistrepub",
    "publishers",
    "windows",
    "windowsapps",
    "antigravity",
    "vscode",
    "cursor",
    "github",
    "brave",
    "bravesoftware",
    "opera software",
    "vivaldi",
    "yandex",
    "logitech",
    "razer",
    "corsair",
    "steelseries",
    "asus",
    "msi",
    "gigabyte",
    "realtek",
    "obs-studio",
    "vlc",
    "7-zip",
    "winrar",
    "telegram desktop",
    "whatsapp",
    "onedrive",
    "dropbox",
    "icloud",
    "google drive",
    "cef",
    "electron",
    "node-gyp",
    "npm-cache",
    "yarn",
    "go-build",
    "cargo",
    "rustup",
    "docker",
    "wsl",
    "krisp",
    "overwolf",
    "curseforge",
    "vortex",
    "nexusmods",
    "playnite",
    "wegame",
    "webviewdata",
    "webcache",
    "cryptneturlcache",
    "crashreportclient",
    "easyanticheat",
    "battleye",
    "riot games",
    "localcache",
    "microsoftedge",
}

# Steam internal / non-game AppIDs inside userdata/<steamid>/
_STEAM_IGNORED_APPIDS = {
    "0",
    "7",       # Steam client config
    "760",     # Screenshots
    "241100",  # Steam Controller configs
    "250820",  # SteamVR
    "431960",  # Wallpaper Engine (usually huge wallpapers, not saves)
}

_SAVE_LIKE_EXTS = {
    ".sav",
    ".save",
    ".sl2",
    ".co2",
    ".dat",
    ".es3",
    ".slot",
    ".profile",
    ".fos",
    ".ess",
    ".skse",
    ".lsv",
    ".sii",
    ".wld",
    ".plr",
    ".fch",
    ".fwl",
    ".rws",
    ".bin",
    ".json",
    ".xml",
    ".jkr",
    ".vdf",
    ".cfg",
    ".ini",
    ".db",
    ".sqlite",
    ".gz",
    ".zip",
}

_SAVE_LIKE_DIR_KEYWORDS = ("save", "saves", "savedgames", "savegames", "profile", "profiles", "slot")

# Well-known online/server-side games whose progress lives on servers (tagged as a hint, never auto-selected)
_ONLINE_ONLY_GAME_NAMES = {
    "apex",
    "apex legends",
    "fortnite",
    "fortnitegame",
    "valorant",
    "league of legends",
    "counter-strike 2",
    "counter-strike",
    "cs2",
    "dota 2",
    "overwatch",
    "overwatch 2",
    "path of exile",
    "path of exile 2",
    "rumbleverse",
    "rocket league",
    "pubg",
    "warframe",
    "destiny 2",
    "dead by daylight",
    "rainbow six siege",
    "marvel rivals",
    "fall guys",
    "hearthstone",
    "world of warcraft",
    "lost ark",
    "genshin impact",
    "honkai star rail",
    "zenless zone zero",
    "black desert",
    "albion online",
    "escape from tarkov",
    "the finals",
    "delta force",
    "call of duty",
    "warzone",
    "brawlhalla",
    "smite",
    "paladins",
    "multiversus",
    "naraka",
    "world of tanks",
    "war thunder",
    "darkorbit",
    "roblox",
    "metin2",
    "knight online",
    "deadlock",
    "once human",
    "the first descendant",
    "throne and liberty",
    "new world",
    "palia",
    "pubg: battlegrounds",
    "wuthering waves",
}

# Friendly display names for cryptic Unreal Engine AppData\Local\<Codename>\Saved\SaveGames folders
_UNREAL_CODENAME_MAP: dict[str, str] = {
    "sb": "Stellar Blade",
    "b1": "Black Myth: Wukong",
    "blackmythwukong": "Black Myth: Wukong",
    "pal": "Palworld",
    "factorygame": "Satisfactory",
    "sandfall": "Clair Obscur: Expedition 33",
    "expedition33": "Clair Obscur: Expedition 33",
    "stalker2": "S.T.A.L.K.E.R. 2",
    "silenthill2": "Silent Hill 2",
    "liesofp": "Lies of P",
    "manorlords": "Manor Lords",
    "phoenix": "Hogwarts Legacy",
    "fortnitegame": "Fortnite",
    "oakgame": "Borderlands 3",
    "indiana": "The Outer Worlds",
    "remnant2": "Remnant II",
    "remnant": "Remnant: From the Ashes",
    "wutheringwaves": "Wuthering Waves",
    "readyornot": "Ready or Not",
    "abioticfactor": "Abiotic Factor",
    "enshrouded": "Enshrouded",
    "arkascended": "ARK: Survival Ascended",
    "tslgame": "PUBG: Battlegrounds",
    "thefinals": "THE FINALS",
    "discovery": "THE FINALS",
    "marvel": "Marvel Rivals",
    "m1": "The First Descendant",
    "pacificdrive": "Pacific Drive",
    "penn": "Pacific Drive",
    "starwarsjedifallenorder": "Star Wars Jedi: Fallen Order",
    "swgame": "Star Wars Jedi: Survivor",
    "pumpkinjack": "Pumpkin Jack",
    "hibiki": "Hi-Fi RUSH",
    "atomic_heart": "Atomic Heart",
    "atomicheart": "Atomic Heart",
    "polar": "TEKKEN 8",
    "p3r": "Persona 3 Reload",
    "frostpunk2": "Frostpunk 2",
    "payday3": "PAYDAY 3",
    "hellblade2": "Senua's Saga: Hellblade II",
    "ninjagaiden2black": "NINJA GAIDEN 2 Black",
    "oblivionremastered": "Oblivion Remastered",
    "kingdomhearts3": "Kingdom Hearts III",
    "ff7remake": "Final Fantasy VII Remake",
    "end": "Final Fantasy VII Rebirth",
    "chivalry2": "Chivalry 2",
    "fsd": "Deep Rock Galactic",
    "maine": "Grounded",
    "splitfiction": "Split Fiction",
    "banishers": "Banishers: Ghosts of New Eden",
}


def resolve_unreal_game_name(folder_name: str) -> str:
    """Translate cryptic Unreal Engine folder codenames (like `SB`, `b1`, `Pal`) to readable names."""
    return _UNREAL_CODENAME_MAP.get(folder_name.strip().lower(), folder_name.strip())


def is_likely_online_game(name: str) -> bool:
    """Return True if a game name matches common server-side / live-service titles."""
    low = name.strip().lower()
    if low in _ONLINE_ONLY_GAME_NAMES:
        return True
    return any(
        kw in low
        for kw in (
            "apex legends",
            "fortnite",
            "valorant",
            "path of exile",
            "counter-strike",
            "overwatch",
            "warzone",
            "pubg",
            "the finals",
            "marvel rivals",
        )
    )


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _get_known_folder(guid_str: str) -> Path | None:
    """Resolve a Windows Known Folder path using SHGetKnownFolderPath."""
    if os.name != "nt":
        return None
    try:
        u = uuid.UUID(guid_str)
        guid = _GUID()
        guid.Data1 = u.time_low
        guid.Data2 = u.time_mid
        guid.Data3 = u.time_hi_version
        for i, b in enumerate(u.bytes[8:]):
            guid.Data4[i] = b

        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        p_path = ctypes.c_wchar_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(p_path))
        if hr == 0 and p_path.value:
            resolved = Path(p_path.value)
            ole32.CoTaskMemFree(p_path)
            return resolved
    except Exception:
        return None
    return None


def get_system_roots() -> dict[str, list[Path]]:
    """Collect deduplicated candidate root directories on the current Windows system."""
    home = Path.home()
    roots: dict[str, list[Path]] = {
        "home": [home],
        "documents": [],
        "saved_games": [],
        "local": [],
        "locallow": [],
        "roaming": [],
    }

    def _add(key: str, path: Path | None) -> None:
        if path is None:
            return
        try:
            if not path.exists() or not path.is_dir():
                return
            norm = os.path.normcase(os.path.normpath(str(path.resolve())))
            existing = {os.path.normcase(os.path.normpath(str(p.resolve()))) for p in roots[key]}
            if norm not in existing:
                roots[key].append(path)
        except OSError:
            pass

    for key, guid in _KNOWN_FOLDER_GUIDS.items():
        _add(key, _get_known_folder(guid))

    # Standard fallbacks (including OneDrive Documents)
    _add("documents", home / "Documents")
    _add("documents", home / "OneDrive" / "Documents")
    _add("documents", home / "OneDrive" / "Belgeler")
    _add("saved_games", home / "Saved Games")
    if os.environ.get("LOCALAPPDATA"):
        _add("local", Path(os.environ["LOCALAPPDATA"]))
    _add("local", home / "AppData" / "Local")
    _add("locallow", home / "AppData" / "LocalLow")
    if os.environ.get("APPDATA"):
        _add("roaming", Path(os.environ["APPDATA"]))
    _add("roaming", home / "AppData" / "Roaming")

    return roots


def _inspect_directory(path: Path, max_files: int = 15000) -> tuple[int, int, float, bool]:
    """Return (file_count, total_bytes, latest_mtime, has_save_signal) with a safety cap."""
    file_count = 0
    total_bytes = 0
    latest_mtime = 0.0
    has_save_signal = False

    try:
        latest_mtime = path.stat().st_mtime
    except OSError:
        return 0, 0, 0.0, False

    for root, dirnames, filenames in os.walk(path):
        # Skip obvious cache/crash dirs during inspection
        dirnames[:] = [
            d
            for d in dirnames
            if d.lower() not in {"cache", "gpucache", "shadercache", "crashdumps", "logs", "temp"}
        ]
        for d in dirnames:
            if any(kw in d.lower() for kw in _SAVE_LIKE_DIR_KEYWORDS):
                has_save_signal = True

        for fname in filenames:
            fpath = Path(root) / fname
            try:
                st = os.stat(win_long_path(fpath))
            except OSError:
                continue
            file_count += 1
            total_bytes += st.st_size
            if st.st_mtime > latest_mtime:
                latest_mtime = st.st_mtime
            if not has_save_signal:
                ext = fpath.suffix.lower()
                low = fname.lower()
                if ext in _SAVE_LIKE_EXTS or "save" in low or "slot" in low or "profile" in low:
                    has_save_signal = True
            if file_count >= max_files:
                return file_count, total_bytes, latest_mtime, has_save_signal

    return file_count, total_bytes, latest_mtime, has_save_signal


def _find_steam_root() -> Path | None:
    """Locate Steam installation folder via Windows Registry or standard paths."""
    if os.name == "nt":
        try:
            import winreg

            for root_hive, subkey, value_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(root_hive, subkey) as key:
                        val, _ = winreg.QueryValueEx(key, value_name)
                        if val:
                            p = Path(str(val))
                            if p.exists():
                                return p.resolve()
                except OSError:
                    continue
        except ImportError:
            pass

    for fallback in (
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
        Path(r"D:\Steam"),
    ):
        if fallback.exists():
            return fallback
    return None


def _load_steam_app_names(steam_root: Path) -> dict[str, str]:
    """Read local Steam libraryfolders.vdf and appmanifest_*.acf files to map AppID -> Game Name."""
    library_dirs: list[Path] = [steam_root]
    vdf_path = steam_root / "steamapps" / "libraryfolders.vdf"
    if vdf_path.exists():
        try:
            text = vdf_path.read_text(encoding="utf-8", errors="ignore")
            for match in re.finditer(r'"path"\s+"([^"]+)"', text):
                raw = match.group(1).replace("\\\\", "\\")
                lib = Path(raw)
                if lib.exists() and lib not in library_dirs:
                    library_dirs.append(lib)
        except OSError:
            pass

    app_names: dict[str, str] = {}
    name_re = re.compile(r'"name"\s+"([^"]+)"')
    appid_re = re.compile(r'"appid"\s+"(\d+)"')

    for lib in library_dirs:
        steamapps = lib / "steamapps"
        if not steamapps.exists():
            continue
        try:
            for acf in steamapps.glob("appmanifest_*.acf"):
                try:
                    content = acf.read_text(encoding="utf-8", errors="ignore")
                    m_id = appid_re.search(content)
                    m_name = name_re.search(content)
                    if m_id and m_name:
                        app_names[m_id.group(1)] = m_name.group(1).strip()
                except OSError:
                    continue
        except OSError:
            continue

    return app_names


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(Path(path).resolve())))


def scan_for_game_saves(
    existing_games: Iterable[GameEntry] = (),
    *,
    ignored_paths: Iterable[str] = (),
    size_warning_mb: int = 500,
    roots_override: dict[str, list[Path]] | None = None,
    steam_root_override: Path | None = None,
    include_steam: bool = True,
    progress_cb: Callable[[str], None] | None = None,
) -> list[ScanCandidate]:
    """Discover likely game save directories across the system.

    Parameters `roots_override` and `steam_root_override` allow deterministic unit testing.
    """
    roots = roots_override if roots_override is not None else get_system_roots()
    size_limit_bytes = max(1, size_warning_mb) * 1024 * 1024

    existing_norm_paths: set[str] = set()
    for game in existing_games:
        for sp in game.source_paths:
            try:
                existing_norm_paths.add(_norm_path(os.path.expandvars(os.path.expanduser(sp))))
            except OSError:
                existing_norm_paths.add(os.path.normcase(os.path.normpath(sp)))

    ignored_norm_paths: set[str] = set()
    for ip in ignored_paths:
        if not ip:
            continue
        try:
            ignored_norm_paths.add(_norm_path(os.path.expandvars(os.path.expanduser(ip))))
        except OSError:
            ignored_norm_paths.add(os.path.normcase(os.path.normpath(ip)))

    seen_paths: set[str] = set()
    candidates: list[ScanCandidate] = []

    def _register(name: str, path: Path, category: str, require_signal: bool = False) -> None:
        if not path.exists() or not path.is_dir():
            return
        try:
            norm = _norm_path(path)
        except OSError:
            return
        if norm in seen_paths:
            return

        file_count, total_bytes, latest_mtime, has_signal = _inspect_directory(path)
        if file_count == 0:
            return
        if require_signal and not has_signal:
            return

        seen_paths.add(norm)
        clean_name = name.strip()
        candidates.append(
            ScanCandidate(
                name=clean_name,
                path=str(path),
                category=category,
                file_count=file_count,
                total_bytes=total_bytes,
                last_modified=latest_mtime,
                already_added=(norm in existing_norm_paths),
                is_large=(total_bytes >= size_limit_bytes),
                ignored=(norm in ignored_norm_paths),
                likely_online=is_likely_online_game(clean_name),
            )
        )

    # 1. Curated popular game catalog
    if progress_cb:
        progress_cb("Bilinen oyun katalogu taranıyor...")
    for display_name, root_key, rel_subpath in KNOWN_GAME_CATALOG:
        for base in roots.get(root_key, []):
            candidate_path = base / rel_subpath
            if candidate_path.exists() and candidate_path.is_dir():
                _register(display_name, candidate_path, "Bilinen Oyun")

    # 2. Documents/My Games/*
    if progress_cb:
        progress_cb("Documents\\My Games taranıyor...")
    for doc_root in roots.get("documents", []):
        my_games = doc_root / "My Games"
        if my_games.exists() and my_games.is_dir():
            try:
                for child in sorted(my_games.iterdir(), key=lambda p: p.name.lower()):
                    if child.is_dir() and child.name.lower() not in _IGNORED_VENDORS:
                        _register(child.name, child, "My Games")
            except OSError:
                pass

        # Publisher folders directly inside Documents
        try:
            for child in sorted(doc_root.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir():
                    continue
                if child.name.lower() in _PUBLISHER_CONTAINER_NAMES:
                    try:
                        for sub in sorted(child.iterdir(), key=lambda p: p.name.lower()):
                            if sub.is_dir():
                                _register(sub.name, sub, f"Belgeler ({child.name})")
                    except OSError:
                        pass
        except OSError:
            pass

    # 3. Saved Games/*
    if progress_cb:
        progress_cb("Saved Games klasörü taranıyor...")
    for sg_root in roots.get("saved_games", []):
        try:
            for child in sorted(sg_root.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name.lower() in _IGNORED_VENDORS:
                    continue
                if child.name.lower() in _PUBLISHER_CONTAINER_NAMES:
                    try:
                        for sub in sorted(child.iterdir(), key=lambda p: p.name.lower()):
                            if sub.is_dir():
                                _register(sub.name, sub, "Saved Games")
                    except OSError:
                        pass
                else:
                    _register(child.name, child, "Saved Games")
        except OSError:
            pass

    # 4. Unreal Engine saves in AppData\Local\*\Saved\SaveGames
    if progress_cb:
        progress_cb("Unreal Engine oyun kayıtları taranıyor...")
    for local_root in roots.get("local", []):
        try:
            for child in sorted(local_root.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name.lower() in _IGNORED_VENDORS:
                    continue
                ue_saves = child / "Saved" / "SaveGames"
                if ue_saves.exists() and ue_saves.is_dir():
                    _register(resolve_unreal_game_name(child.name), ue_saves, "Unreal Engine")
        except OSError:
            pass

    # 5. Unity / LocalLow heuristics: AppData\LocalLow\<Studio>\<Game>
    if progress_cb:
        progress_cb("Unity / LocalLow klasörleri taranıyor...")
    for ll_root in roots.get("locallow", []):
        try:
            for studio in sorted(ll_root.iterdir(), key=lambda p: p.name.lower()):
                if not studio.is_dir() or studio.name.lower() in _IGNORED_VENDORS:
                    continue
                try:
                    for game_dir in sorted(studio.iterdir(), key=lambda p: p.name.lower()):
                        if (
                            not game_dir.is_dir()
                            or game_dir.name.lower() in _IGNORED_VENDORS
                            or game_dir.name.isdigit()
                        ):
                            continue
                        _register(game_dir.name, game_dir, "Unity / LocalLow", require_signal=True)
                except OSError:
                    continue
        except OSError:
            pass

    # 6. Steam userdata/<steamid>/<appid>/remote
    if include_steam:
        steam_root = steam_root_override if steam_root_override is not None else _find_steam_root()
        if steam_root and (steam_root / "userdata").exists():
            if progress_cb:
                progress_cb("Steam userdata kayıtları taranıyor...")
            app_names = _load_steam_app_names(steam_root)
            userdata_dir = steam_root / "userdata"
            try:
                for user_dir in userdata_dir.iterdir():
                    if not user_dir.is_dir() or not user_dir.name.isdigit():
                        continue
                    for app_dir in user_dir.iterdir():
                        if not app_dir.is_dir() or not app_dir.name.isdigit():
                            continue
                        appid = app_dir.name
                        if appid in _STEAM_IGNORED_APPIDS:
                            continue
                        remote_dir = app_dir / "remote"
                        if remote_dir.exists() and remote_dir.is_dir():
                            # Only auto-suggest Steam userdata when we can identify the game name
                            # OR when it clearly has save files
                            game_title = app_names.get(appid)
                            if game_title:
                                _register(game_title, remote_dir, "Steam")
                            else:
                                _register(f"Steam App {appid}", remote_dir, "Steam", require_signal=True)
            except OSError:
                pass

    # Sort: active new single-player candidates first, online hints after, already added / ignored last
    candidates.sort(
        key=lambda c: (c.ignored, c.already_added, c.likely_online, -c.last_modified, c.name.lower())
    )
    return candidates
