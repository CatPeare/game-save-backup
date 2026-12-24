# SaveGuard — Automatic Game Save Backup Manager (Windows)

SaveGuard is a lightweight Windows desktop app that automatically backs up your PC game save folders to multiple drives (e.g., both `C:` and `D:`) — **copy-only**, keeping the last **5 versions** per game, with silent startup backups via Windows Task Scheduler.

> **Languages:** **English** (default) and **Turkish (Türkçe)** — switchable live inside the app without restarting.

---

## Project Layout

```text
game-save-backup/
├── SaveGuard.bat        ← Double-click to launch (auto-installs on first run!)
├── README.md
├── app/                 ← Application source, entry points, requirements & tests
└── scripts/             ← Setup.bat, Kurulum.bat & BuildExe.bat
```

---

## Features

- **Parallel Dual-Drive Copy-Only Backups (`C:` & `D:`):** Copies saves to `C:\GameSaveBackups` and `D:\GameSaveBackups` concurrently (fully configurable, supports extra drives). Source save files are **never moved or modified**.
- **NTFS Hardlink Deduplication (70–85% Disk Space Savings Without ZIP):** Links verified byte-identical files across backup versions on the same drive using NTFS hardlinks (`os.link`) while copying only modified files — every backup remains a normal browsable folder, and deleting an older version never affects newer ones.
- **Atomic Staging, 5-Version Retention & Milestone Pinning (📌):** Copies into a temporary `.staging_*` folder, commits atomically once complete, and keeps **5 rolling versions** (1 latest + 4 older backups, configurable). Pin any important backup version (*"Before final boss"*, *"Clean unmodded save"*) with a custom note so auto-pruning never deletes it.
- **Two-Stage Fast Pre-Check (`size + mtime_ns` → `SHA-256`):** Checks file metadata signatures in milliseconds with ~0 MB disk reads when saves haven't changed, falling back to full deterministic SHA-256 verification whenever metadata differs or a target drive needs recovery.
- **Hybrid Game Save Scanner:**
  - Built-in catalog of popular PC games, `Documents\My Games`, `Saved Games`, and publisher folders (filtering non-save subfolders like `Social Club` and `Launcher`, and suppressing nested duplicate paths)
  - Unreal Engine & folder codename resolver (`SB` → *Stellar Blade*, `b1` → *Black Myth: Wukong*, `Hk_project` → *Stray*, `Pal` → *Palworld*, etc.) and Unity (`AppData\LocalLow`) heuristics
  - 4-tier Steam `userdata` title resolver: installed `appmanifest_*.acf` manifests, offline decoding of Steam's local sharded `appcache/appinfo/appinfo_*.vdf` binary cache (resolves uninstalled Steam games!), built-in popular AppID dictionary, and cached Steam Store lookup
  - Online/server-side game hints (*Apex Legends, Fortnite, CS2*, etc.), quick-select controls, bulk actions + **"Remove & Ignore"** in *My Games*, and a permanent **Ignore** list
- **Portable Profile Export / Import:** Export and import your game list, ignore list, and preferences across PCs or fresh Windows installs using `%USERPROFILE%`, `%DOCUMENTS%`, `%APPDATA%`, `%LOCALLOW%`, `%SAVEDGAMES%`, and `%STEAM%` path templates.
- **Silent Startup & Periodic Auto-Backup (0 MB idle RAM):** Uses Windows Task Scheduler (`LeastPrivilege`, `Priority=7`, no console window) to run 5 minutes after logon and optionally repeat every 2–3 hours while your PC stays on + native Windows Toast notifications. Zero background RAM usage when idle.
- **One-Click Safe Restore:** Choose between **Overwrite** or **Clean Restore (Exact)** — automatically saves a `_pre_restore_*` safety snapshot of your current save files first.
- **Safety Guards:** Cross-process file lock (`backup.lock`), nested source/target prevention, low disk space protection (`500 MB` default margin), locked-file retry, and Windows `>260 char` long-path support.

---

## Backup Folder Layout

```text
D:\GameSaveBackups\
└── Elden Ring\
    ├── 2026-12-24_10-30-00\
    │   ├── EldenRing\          ← Exact copy of the original save folder
    │   └── _backup_meta.json
    ├── 2026-12-22_21-15-00\
    ├── 2026-12-20_18-05-00\
    ├── 2026-12-18_14-10-00\
    └── 2026-12-15_22-40-00\
```

---

## Quick Setup on Any Windows PC

### Option 1: One-Click Auto Setup (Recommended)
Download this repository (`Code → Download ZIP` or `git clone`) and simply double-click **`SaveGuard.bat`** (or `scripts\Setup.bat` if you also want a Desktop shortcut):
1. If Python 3.10+ is not installed, `scripts\Setup.bat` automatically installs **Python 3.12** via Windows `winget`.
2. Creates a local `.venv` and installs `customtkinter` from `app\requirements.txt`.
3. Launches SaveGuard right away.

### Option 2: Standalone `.EXE` (No Python Required)
Double-click **`scripts\BuildExe.bat`** on your dev PC to generate a single portable `dist\SaveGuard.exe` (works with Task Scheduler without Python).

---

## Enabling the 5-Minute Startup Auto-Backup
1. Launch SaveGuard via `SaveGuard.bat`.
2. Open **Settings & Schedule** in the left sidebar.
3. Verify your target folders and delay (`5` minutes), then click **Install / Update Task**.

---

## Türkçe Özet
SaveGuard, oyun save dosyalarını **taşımadan yalnızca kopyalayarak** hem `C:` hem `D:` disklerine otomatik yedekler ve her oyun için son **5 sürümü** saklar. Yeni bir bilgisayarda sadece ana klasördeki **`SaveGuard.bat`** dosyasına çift tıklamanız yeterlidir (Python ve kütüphaneleri otomatik kurar). Uygulama varsayılan olarak **İngilizce** açılır; sol menüden veya **Settings** sekmesinden tek tıkla **Türkçe**'ye geçebilirsiniz.

---

## Development & Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r app\requirements-dev.txt
.\.venv\Scripts\pytest.exe -v
```
