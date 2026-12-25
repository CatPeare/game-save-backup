"""Hybrid game save auto-scanner for Windows.

Combines:
1. Known Windows folders via SHGetKnownFolderPath (handles OneDrive / redirected Documents).
2. Curated built-in catalog of popular PC games (with nested-folder duplicate suppression).
3. Dedicated save directories (`Documents/My Games`, `Saved Games`, major publishers with launcher/social noise filtered).
4. Unreal Engine (`AppData/Local/*/Saved/SaveGames`) and Unity (`AppData/LocalLow/*/*`) heuristics + codename translation.
5. Steam `userdata` scanner with 4-tier real game-name resolution (installed `appmanifest_*.acf`, local sharded
   `appcache/appinfo/appinfo_*.vdf` binary cache, built-in popular AppID dictionary, and cached Steam Store lookup).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import struct
import time
from typing import Callable, Iterable
import urllib.error
import urllib.request
import uuid

from .backup_engine import paths_overlap
from .config import DEFAULT_DATA_DIR, atomic_write_json, win_long_path, win_walk_root
from .i18n import t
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
    ("Stray", "local", r"Hk_project\Saved\SaveGames"),
    ("Hellblade: Senua's Sacrifice", "local", r"HellbladeGame\Saved\SaveGames"),
    ("It Takes Two", "local", "ItTakesTwo"),
    ("A Way Out", "local", "AWayOut"),
    ("Split Fiction", "local", "SplitFiction"),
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

# Non-save utility subfolders inside publisher folders (e.g. Documents\Rockstar Games\Social Club)
_IGNORED_PUBLISHER_SUBFOLDERS = {
    "social club",
    "launcher",
    "rockstar games launcher",
    "ubisoft game launcher",
    "ea desktop",
    "origin",
    "battle.net",
    "crashdumps",
    "crashlogs",
    "crashreporter",
    "logs",
    "telemetry",
    "cache",
    "webcache",
    "shadercache",
    "gpucache",
    "benchmarks",
    "redist",
    "redistributables",
    "installer",
    "screenshots",
    "user music",
    "custom music",
    "video",
    "videos",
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
    "social club",
    "rockstar games",
}

# Steam internal / non-game AppIDs inside userdata/<steamid>/
_STEAM_IGNORED_APPIDS = {
    "0",
    "7",        # Steam client config
    "760",      # Screenshots
    "241100",   # Steam Controller configs
    "250820",   # SteamVR
    "431960",   # Wallpaper Engine
    "228980",   # Steamworks Common Redistributables
}

# Built-in offline fallback dictionary of popular Steam AppIDs (resolves uninstalled games even if appcache is cleared)
_STEAM_KNOWN_APPIDS: dict[str, str] = {
    "220": "Half-Life 2",
    "400": "Portal",
    "440": "Team Fortress 2",
    "550": "Left 4 Dead 2",
    "570": "Dota 2",
    "620": "Portal 2",
    "730": "Counter-Strike 2",
    "3590": "Plants vs. Zombies: Game of the Year",
    "4000": "Garry's Mod",
    "7670": "BioShock",
    "8850": "BioShock 2",
    "8870": "BioShock Infinite",
    "35140": "Batman: Arkham Asylum GOTY",
    "48700": "Mount & Blade: Warband",
    "105600": "Terraria",
    "108600": "Project Zomboid",
    "200260": "Batman: Arkham City GOTY",
    "203160": "Tomb Raider",
    "205100": "Dishonored",
    "208650": "Batman: Arkham Knight",
    "218620": "PAYDAY 2",
    "222880": "Insurgency",
    "227300": "Euro Truck Simulator 2",
    "231430": "Company of Heroes 2",
    "234140": "Mad Max",
    "236870": "HITMAN",
    "239140": "Dying Light",
    "241930": "Middle-earth: Shadow of Mordor",
    "242760": "The Forest",
    "250900": "The Binding of Isaac: Rebirth",
    "252490": "Rust",
    "261550": "Mount & Blade II: Bannerlord",
    "261570": "Ori and the Blind Forest",
    "264710": "Subnautica",
    "268910": "Cuphead",
    "270880": "American Truck Simulator",
    "271590": "Grand Theft Auto V",
    "275850": "No Man's Sky",
    "286690": "Metro 2033 Redux",
    "287390": "Metro: Last Light Redux",
    "289070": "Sid Meier's Civilization VI",
    "292030": "The Witcher 3: Wild Hunt",
    "294100": "RimWorld",
    "310560": "DiRT Rally",
    "319630": "Life is Strange",
    "322330": "Don't Starve Together",
    "356190": "Middle-earth: Shadow of War",
    "361420": "ASTRONEER",
    "362890": "Black Mesa",
    "367520": "Hollow Knight",
    "374320": "DARK SOULS III",
    "379430": "Kingdom Come: Deliverance",
    "381210": "Dead by Daylight",
    "387290": "Ori and the Blind Forest: Definitive Edition",
    "391220": "Rise of the Tomb Raider",
    "403640": "Dishonored 2",
    "409710": "BioShock Remastered",
    "409720": "BioShock 2 Remastered",
    "412020": "Metro Exodus",
    "413150": "Stardew Valley",
    "418370": "Resident Evil 7 Biohazard",
    "424840": "Little Nightmares",
    "427520": "Factorio",
    "435150": "Divinity: Original Sin 2",
    "457140": "Oxygen Not Included",
    "477160": "Human Fall Flat",
    "480490": "Prey",
    "485670": "Mini Golf Arena",
    "489520": "Minion Masters",
    "501590": "Bulletstorm: Full Clip Edition",
    "504230": "Celeste",
    "524220": "NieR:Automata",
    "526870": "Satisfactory",
    "534380": "Dying Light 2 Stay Human",
    "548430": "Deep Rock Galactic",
    "578080": "PUBG: BATTLEGROUNDS",
    "581320": "Insurgency: Sandstorm",
    "582010": "Monster Hunter: World",
    "588650": "Dead Cells",
    "601150": "Devil May Cry 5",
    "632360": "Risk of Rain 2",
    "632470": "Disco Elysium",
    "638970": "Yakuza 0",
    "646570": "Slay the Spire",
    "648800": "Raft",
    "739630": "Phasmophobia",
    "750920": "Shadow of the Tomb Raider",
    "753640": "Outer Wilds",
    "814380": "Sekiro: Shadows Die Twice",
    "860510": "Little Nightmares II",
    "863550": "HITMAN 2",
    "870780": "Control Ultimate Edition",
    "883710": "Resident Evil 2",
    "892970": "Valheim",
    "952060": "Resident Evil 3",
    "960910": "Heavy Rain",
    "960990": "Beyond: Two Souls",
    "976310": "Mortal Kombat 11",
    "1057090": "Ori and the Will of the Wisps",
    "1086940": "Baldur's Gate 3",
    "1091500": "Cyberpunk 2077",
    "1113000": "Persona 4 Golden",
    "1113560": "NieR Replicant ver.1.22474487139...",
    "1145350": "Hades II",
    "1145360": "Hades",
    "1151640": "Horizon Zero Dawn",
    "1172470": "Apex Legends",
    "1174180": "Red Dead Redemption 2",
    "1190460": "DEATH STRANDING",
    "1196590": "Resident Evil Village",
    "1203620": "Enshrouded",
    "1222140": "Detroit: Become Human",
    "1222700": "A Way Out",
    "1245620": "ELDEN RING",
    "1259420": "Days Gone",
    "1281930": "tModLoader",
    "1293830": "Forza Horizon 4",
    "1313140": "Cult of the Lamb",
    "1326470": "Sons Of The Forest",
    "1332010": "Stray",
    "1426210": "It Takes Two",
    "1446780": "MONSTER HUNTER RISE",
    "1551360": "Forza Horizon 5",
    "1593500": "God of War",
    "1623730": "Palworld",
    "1659040": "HITMAN World of Assassination",
    "1687950": "Persona 5 Royal",
    "1771300": "Kingdom Come: Deliverance II",
    "1794680": "Vampire Survivors",
    "1817070": "Marvel's Spider-Man Remastered",
    "1850570": "DEATH STRANDING DIRECTOR'S CUT",
    "1868140": "DAVE THE DIVER",
    "1911390": "Knightfall: A Daring Journey",
    "1966720": "Lethal Company",
    "2001120": "Split Fiction",
    "2050650": "Resident Evil 4",
    "2138710": "Sifu",
    "2215430": "Ghost of Tsushima DIRECTOR'S CUT",
    "2246340": "Monster Hunter Wilds",
    "2358720": "Black Myth: Wukong",
    "2379780": "Balatro",
    "3489700": "Stellar Blade",
}

_SAVE_LIKE_EXTS = {
    ".sav",
    ".save",
    ".nuts",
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
_LOCAL_ROOT_SAVE_EXTS = {".nuts", ".sav", ".save"}
_STEAM_NEGATIVE_CACHE_TTL_SECONDS = 7 * 86400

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
    "team fortress 2",
    "overwatch",
    "overwatch 2",
    "path of exile",
    "path of exile 2",
    "rumbleverse",
    "rocket league",
    "pubg",
    "pubg mobile",
    "pubg: battlegrounds",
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
    "wuthering waves",
    "minion masters",
    "insurgency",
    "insurgency: sandstorm",
    "eve online",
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
    "wuwa": "Wuthering Waves",
    "readyornot": "Ready or Not",
    "abioticfactor": "Abiotic Factor",
    "enshrouded": "Enshrouded",
    "arkascended": "ARK: Survival Ascended",
    "tslgame": "PUBG: Battlegrounds",
    "shadowtrackerextra": "PUBG Mobile",
    "thefinals": "THE FINALS",
    "discovery": "THE FINALS",
    "marvel": "Marvel Rivals",
    "m1": "The First Descendant",
    "tl": "THRONE AND LIBERTY",
    "deltaforce": "Delta Force",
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
    "hellbladegame": "Hellblade: Senua's Sacrifice",
    "hellblade2": "Senua's Saga: Hellblade II",
    "hk_project": "Stray",
    "lof2": "Layers of Fear 2",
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
    "sparkingzero": "DRAGON BALL: Sparking! ZERO",
    "robocop": "RoboCop: Rogue City",
    "terminator": "Terminator: Resistance",
    "deadisland2": "Dead Island 2",
    "lotf2": "Lords of the Fallen",
    "oregon": "High On Life",
    "returnal": "Returnal",
    "cronos": "Cronos: The New Dawn",
    "alabama": "Avowed",
    "avowed": "Avowed",
    "es2": "EVERSPACE 2",
    "ghostrunner": "Ghostrunner",
    "ghostrunner2": "Ghostrunner 2",
}

# General folder aliases across Documents / My Games / Saved Games / LocalLow
_FOLDER_ALIAS_MAP: dict[str, str] = {
    "g3": "Gothic 3",
    "fc 24": "EA Sports FC 24",
    "fc 25": "EA Sports FC 25",
    "kingdomcome": "Kingdom Come: Deliverance",
    "kingdomcome2": "Kingdom Come: Deliverance II",
    "donotstarvetogether": "Don't Starve Together",
}


def resolve_unreal_game_name(folder_name: str) -> str:
    """Translate cryptic Unreal Engine folder codenames (like `SB`, `b1`, `Hk_project`) to readable names."""
    clean = folder_name.strip()
    low = clean.lower()
    return _UNREAL_CODENAME_MAP.get(low) or _FOLDER_ALIAS_MAP.get(low) or clean


def resolve_folder_alias(folder_name: str) -> str:
    """Translate known cryptic folder names in Documents / Saved Games / LocalLow to readable game names."""
    clean = folder_name.strip()
    low = clean.lower()
    return _FOLDER_ALIAS_MAP.get(low) or _UNREAL_CODENAME_MAP.get(low) or clean


def _clean_steam_title(raw_title: str) -> str:
    """Strip noisy trademark symbols from Steam metadata names for cleaner display and folder creation."""
    cleaned = raw_title.replace("\u2122", "").replace("\u00ae", "").replace("\u00a9", "")
    return re.sub(r"\s+", " ", cleaned).strip()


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
            "team fortress 2",
            "overwatch",
            "warzone",
            "pubg",
            "the finals",
            "marvel rivals",
            "throne and liberty",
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

    for root, dirnames, filenames in os.walk(win_walk_root(path)):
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


def find_steam_root() -> Path | None:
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


def _load_steam_acf_names(steam_root: Path) -> dict[str, str]:
    """Read local Steam libraryfolders.vdf and appmanifest_*.acf files to map installed AppID -> Game Name."""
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
                        app_names[m_id.group(1)] = _clean_steam_title(m_name.group(1))
                except OSError:
                    continue
        except OSError:
            continue

    return app_names


def _read_binary_vdf_common_name(
    buf: bytes,
    pos: int,
    strs: list[str] | None,
    path: tuple[str, ...] = (),
    depth: int = 0,
) -> tuple[int, str | None]:
    """Walk Valve binary VDF nodes (indexed or inline keys) and extract `common -> name`."""
    if depth > 12:
        return len(buf), None
    end = len(buf)
    found: str | None = None

    while pos < end:
        node_type = buf[pos]
        pos += 1
        if node_type in (8, 11):
            break

        if strs is not None:
            if pos + 4 > end:
                break
            k_idx = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
            key = strs[k_idx] if k_idx < len(strs) else ""
        else:
            nul_k = buf.find(b"\x00", pos)
            if nul_k < 0:
                break
            key = buf[pos:nul_k].decode("utf-8", "replace")
            pos = nul_k + 1

        cur_path = path + (key.lower(),)
        if node_type == 0:
            pos, sub = _read_binary_vdf_common_name(buf, pos, strs, cur_path, depth + 1)
            if sub and not found:
                found = sub
        elif node_type == 1:
            nul_v = buf.find(b"\x00", pos)
            if nul_v < 0:
                break
            val = buf[pos:nul_v].decode("utf-8", "replace")
            pos = nul_v + 1
            if cur_path[-2:] == ("common", "name") and val.strip() and not found:
                found = val.strip()
        elif node_type in (2, 3, 4, 6):
            pos += 4
        elif node_type in (7, 10):
            pos += 8
        elif node_type == 5:
            nul_w = buf.find(b"\x00", pos)
            pos = (nul_w + 1) if nul_w >= 0 else end
        else:
            break

    return pos, found


def _parse_sharded_appinfo_vdf(shard_bytes: bytes, wanted_ids: set[int]) -> dict[str, str]:
    """Decode Steam 2025/2026 sharded `appcache/appinfo/appinfo_XX.vdf` (magic `0x0756442A`)."""
    if len(shard_bytes) < 44 or not wanted_ids:
        return {}
    try:
        magic, _, _, _, app_cnt, rec_bytes, str_cnt, str_bytes, vdf_bytes = struct.unpack_from(
            "<9I", shard_bytes, 0
        )
        if magic != 0x0756442A or app_cnt == 0 or rec_bytes % app_cnt != 0:
            return {}
        if 44 + rec_bytes + str_bytes + vdf_bytes > len(shard_bytes):
            return {}

        rec_size = rec_bytes // app_cnt
        if rec_size < 12:
            return {}

        matched: list[tuple[int, int, int]] = []
        rec_off = 44
        for _ in range(app_cnt):
            appid, vdf_off, size = struct.unpack_from("<3I", shard_bytes, rec_off)
            if appid in wanted_ids:
                matched.append((appid, vdf_off, size))
            rec_off += rec_size

        if not matched:
            return {}

        str_start = 44 + rec_bytes
        raw_strs = shard_bytes[str_start : str_start + str_bytes].split(b"\x00")
        strs = [s.decode("utf-8", "replace") for s in raw_strs[:str_cnt]]
        vdf_base = str_start + str_bytes

        resolved: dict[str, str] = {}
        for appid, vdf_off, size in matched:
            start = vdf_base + vdf_off
            if start < 0 or start + size > len(shard_bytes):
                continue
            chunk = shard_bytes[start : start + size]
            for hdr_skip in (20, 0):
                if len(chunk) > hdr_skip + 5 and chunk[hdr_skip] == 0:
                    _, title = _read_binary_vdf_common_name(chunk, hdr_skip, strs)
                    if title:
                        resolved[str(appid)] = _clean_steam_title(title)
                        break
        return resolved
    except Exception:
        return {}


def _load_steam_appinfo_names(steam_root: Path, wanted_appids: set[str]) -> dict[str, str]:
    """Resolve uninstalled Steam AppIDs offline from Steam's local `appcache/appinfo` binary database."""
    wanted_ints = {int(a) for a in wanted_appids if a.isdigit()}
    if not wanted_ints:
        return {}

    resolved: dict[str, str] = {}

    # Modern sharded directory: Steam/appcache/appinfo/appinfo_*.vdf
    sharded_dir = steam_root / "appcache" / "appinfo"
    if sharded_dir.exists() and sharded_dir.is_dir():
        try:
            for shard_file in sharded_dir.glob("appinfo_*.vdf"):
                remaining = wanted_ints - {int(k) for k in resolved}
                if not remaining:
                    break
                try:
                    found = _parse_sharded_appinfo_vdf(shard_file.read_bytes(), remaining)
                    resolved.update(found)
                except OSError:
                    continue
        except OSError:
            pass

    return resolved


_STEAM_TRANSIENT_ERROR = object()


def _lookup_steam_store_api(appid: str, timeout: float = 1.5) -> str | None | object:
    """Optional lightweight fallback querying Steam Store API once for an unknown AppID.

    Returns:
    - game title string on success
    - `None` for a definite miss (HTTP 200 with `success: false` or empty name)
    - `_STEAM_TRANSIENT_ERROR` on network/timeout errors (not negative-cached)
    """
    url = f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic"
    req = urllib.request.Request(url, headers={"User-Agent": "SaveGuard/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        entry = payload.get(str(appid))
        if isinstance(entry, dict) and entry.get("success") and isinstance(entry.get("data"), dict):
            name = str(entry["data"].get("name") or "").strip()
            if name:
                return _clean_steam_title(name)
        return None
    except (urllib.error.URLError, TimeoutError, OSError):
        return _STEAM_TRANSIENT_ERROR
    except Exception:
        return _STEAM_TRANSIENT_ERROR


def resolve_steam_app_names(
    steam_root: Path,
    userdata_appids: Iterable[str],
    *,
    cache_dir: Path | None = None,
    allow_online_lookup: bool = False,
) -> dict[str, str]:
    """Resolve Steam AppIDs -> readable game titles across installed manifests, local appinfo, built-in table, and cache."""
    wanted = {str(a).strip() for a in userdata_appids if str(a).strip().isdigit() and str(a).strip() not in _STEAM_IGNORED_APPIDS}
    if not wanted:
        return {}

    # 1. Installed appmanifest_*.acf files
    names = _load_steam_acf_names(steam_root)

    # 2. Local offline Steam appcache/appinfo binary shards
    unresolved = wanted - set(names.keys())
    if unresolved:
        names.update(_load_steam_appinfo_names(steam_root, unresolved))

    # 3. Built-in curated dictionary of popular Steam games
    unresolved = wanted - set(names.keys())
    for appid in list(unresolved):
        if appid in _STEAM_KNOWN_APPIDS:
            names[appid] = _STEAM_KNOWN_APPIDS[appid]

    # 4. Persistent local cache (with negative TTL) + parallel bounded Steam Store API fallback
    unresolved = wanted - set(names.keys())
    if unresolved:
        target_cache_dir = Path(cache_dir) if cache_dir is not None else DEFAULT_DATA_DIR
        cache_path = target_cache_dir / "steam_appid_cache.json"
        cached_map: dict[str, str] = {}
        failed_map: dict[str, float] = {}
        if cache_path.exists():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw_failed = raw.get("_failed")
                    if isinstance(raw_failed, dict):
                        for fk, fv in raw_failed.items():
                            if isinstance(fv, (int, float)):
                                failed_map[str(fk)] = float(fv)
                    for k, v in raw.items():
                        if k != "_failed" and isinstance(v, str) and v.strip():
                            cached_map[str(k)] = v
            except Exception:
                cached_map = {}
                failed_map = {}

        for appid in list(unresolved):
            if appid in cached_map:
                names[appid] = cached_map[appid]

        now_ts = time.time()
        unresolved = wanted - set(names.keys())
        to_query = [
            appid
            for appid in sorted(unresolved)
            if (now_ts - failed_map.get(appid, 0.0)) >= _STEAM_NEGATIVE_CACHE_TTL_SECONDS
        ][:12]
        if to_query and allow_online_lookup:
            cache_dirty = False
            with ThreadPoolExecutor(max_workers=min(6, len(to_query))) as pool:
                fetched_pairs = list(
                    zip(to_query, pool.map(_lookup_steam_store_api, to_query))
                )
            for appid, fetched in fetched_pairs:
                if fetched is _STEAM_TRANSIENT_ERROR:
                    # Do not cache transient network/timeout errors for 7 days
                    continue
                if isinstance(fetched, str) and fetched:
                    names[appid] = fetched
                    cached_map[appid] = fetched
                    failed_map.pop(appid, None)
                    cache_dirty = True
                elif fetched is None:
                    failed_map[appid] = now_ts
                    cache_dirty = True
            if cache_dirty:
                try:
                    # Prune expired negative cache entries before saving
                    live_failed = {
                        k: v
                        for k, v in failed_map.items()
                        if (now_ts - v) < _STEAM_NEGATIVE_CACHE_TTL_SECONDS
                    }
                    payload: dict[str, object] = dict(cached_map)
                    if live_failed:
                        payload["_failed"] = live_failed
                    atomic_write_json(cache_path, payload)
                except OSError:
                    pass

    return names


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
    allow_online_steam_lookup: bool | None = None,
    cache_dir: Path | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> list[ScanCandidate]:
    """Discover likely game save directories across the system.

    Parameters `roots_override` and `steam_root_override` allow deterministic unit testing.
    """
    roots = roots_override if roots_override is not None else get_system_roots()
    size_limit_bytes = max(1, size_warning_mb) * 1024 * 1024
    online_lookup = (
        (steam_root_override is None and roots_override is None)
        if allow_online_steam_lookup is None
        else allow_online_steam_lookup
    )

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
    registered_paths: list[Path] = []
    candidates: list[ScanCandidate] = []

    def _register(
        name: str,
        path: Path,
        category: str,
        require_signal: bool = False,
        skip_if_overlapping: bool = True,
    ) -> None:
        if not path.exists() or not path.is_dir():
            return
        try:
            resolved_path = path.resolve()
            norm = os.path.normcase(os.path.normpath(str(resolved_path)))
        except OSError:
            return
        if norm in seen_paths:
            return
        if skip_if_overlapping and any(paths_overlap(resolved_path, prev) for prev in registered_paths):
            return

        file_count, total_bytes, latest_mtime, has_signal = _inspect_directory(path)
        if file_count == 0:
            return
        if require_signal and not has_signal:
            return

        seen_paths.add(norm)
        registered_paths.append(resolved_path)
        clean_name = name.strip()
        is_added = (norm in existing_norm_paths) or any(
            paths_overlap(resolved_path, ep) for ep in existing_norm_paths
        )
        is_ignored = norm in ignored_norm_paths

        candidates.append(
            ScanCandidate(
                name=clean_name,
                path=str(path),
                category=category,
                file_count=file_count,
                total_bytes=total_bytes,
                last_modified=latest_mtime,
                already_added=is_added,
                is_large=(total_bytes >= size_limit_bytes),
                ignored=is_ignored,
                likely_online=is_likely_online_game(clean_name),
            )
        )

    # 1. Curated popular game catalog
    if progress_cb:
        progress_cb(t("scan_prog_catalog"))
    for display_name, root_key, rel_subpath in KNOWN_GAME_CATALOG:
        for base in roots.get(root_key, []):
            candidate_path = base / rel_subpath
            if candidate_path.exists() and candidate_path.is_dir():
                _register(display_name, candidate_path, "Known Game", skip_if_overlapping=False)

    # 2. Documents/My Games/*
    if progress_cb:
        progress_cb(t("scan_prog_my_games"))
    for doc_root in roots.get("documents", []):
        my_games = doc_root / "My Games"
        if my_games.exists() and my_games.is_dir():
            try:
                for child in sorted(my_games.iterdir(), key=lambda p: p.name.lower()):
                    low_name = child.name.lower()
                    if child.is_dir() and low_name not in _IGNORED_VENDORS and low_name not in _IGNORED_PUBLISHER_SUBFOLDERS:
                        _register(resolve_folder_alias(child.name), child, "My Games")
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
                            sub_low = sub.name.lower()
                            if (
                                sub.is_dir()
                                and sub_low not in _IGNORED_PUBLISHER_SUBFOLDERS
                                and sub_low not in _IGNORED_VENDORS
                            ):
                                _register(
                                    resolve_folder_alias(sub.name),
                                    sub,
                                    f"Documents ({child.name})",
                                )
                    except OSError:
                        pass
        except OSError:
            pass

    # 3. Saved Games/*
    if progress_cb:
        progress_cb(t("scan_prog_saved_games"))
    for sg_root in roots.get("saved_games", []):
        try:
            for child in sorted(sg_root.iterdir(), key=lambda p: p.name.lower()):
                low_name = child.name.lower()
                if not child.is_dir() or low_name in _IGNORED_VENDORS or low_name in _IGNORED_PUBLISHER_SUBFOLDERS:
                    continue
                if low_name in _PUBLISHER_CONTAINER_NAMES:
                    try:
                        for sub in sorted(child.iterdir(), key=lambda p: p.name.lower()):
                            sub_low = sub.name.lower()
                            if (
                                sub.is_dir()
                                and sub_low not in _IGNORED_PUBLISHER_SUBFOLDERS
                                and sub_low not in _IGNORED_VENDORS
                            ):
                                _register(resolve_folder_alias(sub.name), sub, "Saved Games")
                    except OSError:
                        pass
                else:
                    _register(resolve_folder_alias(child.name), child, "Saved Games")
        except OSError:
            pass

    # 4. Unreal Engine saves in AppData\Local\*\Saved\SaveGames
    if progress_cb:
        progress_cb(t("scan_prog_unreal"))
    for local_root in roots.get("local", []):
        try:
            for child in sorted(local_root.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name.lower() in _IGNORED_VENDORS:
                    continue
                ue_saves = child / "Saved" / "SaveGames"
                if ue_saves.exists() and ue_saves.is_dir():
                    _register(resolve_unreal_game_name(child.name), ue_saves, "Unreal Engine")
                    continue
                # Also detect games that place dedicated save files (.nuts/.sav/.save) directly in AppData\Local\<Game>
                try:
                    has_root_save = any(
                        entry.is_file() and entry.suffix.lower() in _LOCAL_ROOT_SAVE_EXTS
                        for entry in child.iterdir()
                    )
                except OSError:
                    has_root_save = False
                if has_root_save:
                    _register(resolve_unreal_game_name(child.name), child, "Unreal Engine")
        except OSError:
            pass

    # 5. Unity / LocalLow heuristics: AppData\LocalLow\<Studio>\<Game>
    if progress_cb:
        progress_cb(t("scan_prog_unity"))
    for ll_root in roots.get("locallow", []):
        try:
            for studio in sorted(ll_root.iterdir(), key=lambda p: p.name.lower()):
                if not studio.is_dir() or studio.name.lower() in _IGNORED_VENDORS:
                    continue
                try:
                    for game_dir in sorted(studio.iterdir(), key=lambda p: p.name.lower()):
                        g_low = game_dir.name.lower()
                        if (
                            not game_dir.is_dir()
                            or g_low in _IGNORED_VENDORS
                            or g_low in _IGNORED_PUBLISHER_SUBFOLDERS
                            or game_dir.name.isdigit()
                        ):
                            continue
                        _register(
                            resolve_folder_alias(game_dir.name),
                            game_dir,
                            "Unity / LocalLow",
                            require_signal=True,
                        )
                except OSError:
                    continue
        except OSError:
            pass

    # 6. Steam userdata/<steamid>/<appid>/remote
    if include_steam:
        steam_root = steam_root_override if steam_root_override is not None else find_steam_root()
        if steam_root and (steam_root / "userdata").exists():
            if progress_cb:
                progress_cb(t("scan_prog_steam"))
            userdata_dir = steam_root / "userdata"
            discovered_steam_dirs: list[tuple[str, Path]] = []
            try:
                for user_dir in sorted(userdata_dir.iterdir(), key=lambda p: p.name):
                    if not user_dir.is_dir() or not user_dir.name.isdigit():
                        continue
                    for app_dir in sorted(user_dir.iterdir(), key=lambda p: p.name):
                        if not app_dir.is_dir() or not app_dir.name.isdigit():
                            continue
                        appid = app_dir.name
                        if appid in _STEAM_IGNORED_APPIDS:
                            continue
                        remote_dir = app_dir / "remote"
                        if remote_dir.exists() and remote_dir.is_dir():
                            discovered_steam_dirs.append((appid, remote_dir))
            except OSError:
                pass

            if discovered_steam_dirs:
                app_names = resolve_steam_app_names(
                    steam_root,
                    (appid for appid, _ in discovered_steam_dirs),
                    cache_dir=cache_dir,
                    allow_online_lookup=online_lookup,
                )
                for appid, remote_dir in discovered_steam_dirs:
                    game_title = app_names.get(appid)
                    if game_title:
                        _register(game_title, remote_dir, "Steam")
                    else:
                        _register(f"Steam App {appid}", remote_dir, "Steam", require_signal=True)

    # Sort: active new single-player candidates first, online hints after, already added / ignored last
    candidates.sort(
        key=lambda c: (c.ignored, c.already_added, c.likely_online, -c.last_modified, c.name.lower())
    )
    return candidates
