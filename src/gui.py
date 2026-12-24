"""Modern CustomTkinter desktop GUI for SaveGuard."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import shutil
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Callable

import customtkinter as ctk

from . import __app_name__, __version__
from .backup_engine import BackupEngine, paths_overlap
from .config import (
    BackupLockError,
    ConfigManager,
    StateStore,
    clear_log_file,
    format_bytes,
    sanitize_folder_name,
    setup_logger,
)
from .hasher import scan_sources
from .models import AppConfig, GameEntry, RestoreResult, ScanCandidate, VersionInfo
from .notifier import show_windows_toast
from .scanner import scan_for_game_saves
from .scheduler import TaskStatus, get_task_status, install_task, run_task_now, uninstall_task


# Palette (light_mode_color, dark_mode_color)
COLOR_SIDEBAR = ("#eef2f7", "#111827")
COLOR_BG = ("#f8fafc", "#0f172a")
COLOR_CARD = ("#ffffff", "#1e293b")
COLOR_CARD_ALT = ("#f1f5f9", "#162032")
COLOR_BORDER = ("#cbd5e1", "#334155")
COLOR_TEXT = ("#0f172a", "#f8fafc")
COLOR_MUTED = ("#475569", "#94a3b8")

COLOR_PRIMARY = "#10b981"
COLOR_PRIMARY_HOVER = "#059669"
COLOR_BLUE = "#3b82f6"
COLOR_BLUE_HOVER = "#2563eb"
COLOR_AMBER = "#d97706"
COLOR_AMBER_HOVER = "#b45309"
COLOR_DANGER = "#ef4444"
COLOR_DANGER_HOVER = "#dc2626"
COLOR_NEUTRAL_BTN = ("#e2e8f0", "#334155")
COLOR_NEUTRAL_HOVER = ("#cbd5e1", "#475569")


def _open_in_explorer(path_str: str) -> None:
    p = Path(os.path.expandvars(os.path.expanduser(path_str)))
    target = p if p.exists() else p.parent
    if not target.exists():
        messagebox.showwarning("Klasör Bulunamadı", f"Klasör mevcut değil:\n{path_str}")
        return
    try:
        os.startfile(str(target))
    except OSError as exc:
        messagebox.showerror("Hata", f"Klasör açılamadı:\n{exc}")


def _drive_free_text(target_root: str) -> tuple[bool, str]:
    p = Path(target_root)
    anchor = Path(p.anchor) if p.anchor else p
    if not anchor.exists():
        return False, "Disk erişilemiyor"
    try:
        usage = shutil.disk_usage(str(anchor))
        return True, f"Boş: {format_bytes(usage.free)}"
    except OSError:
        return True, "Hazır"


def _short_iso(iso_str: str | None) -> str:
    if not iso_str:
        return "Henüz yedeklenmedi"
    return iso_str.replace("T", " ")[:16]


class GameEditorDialog(ctk.CTkToplevel):
    """Modal dialog to add or edit a game entry with one or more save paths."""

    def __init__(
        self,
        parent: "SaveGuardApp",
        *,
        game: GameEntry | None = None,
        size_warning_mb: int = 500,
        on_save: Callable[[GameEntry], None],
    ) -> None:
        super().__init__(parent)
        self.parent_app = parent
        self.editing_game = game
        self.size_warning_mb = size_warning_mb
        self.on_save = on_save
        self.source_paths: list[str] = list(game.source_paths) if game else []

        self.title("Oyun Düzenle" if game else "Yeni Oyun Ekle")
        self.geometry("660x560")
        self.minsize(580, 480)
        self.configure(fg_color=COLOR_BG)
        self.transient(parent)
        self.grab_set()

        self._build_ui()
        self._render_paths()

    def _build_ui(self) -> None:
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=20, pady=18)

        title_text = "Oyun Bilgilerini Düzenle" if self.editing_game else "Manuel Oyun Save Ekle"
        ctk.CTkLabel(
            container,
            text=title_text,
            font=ctk.CTkFont(size=20, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 12))

        # Game Name
        ctk.CTkLabel(
            container,
            text="Oyun Adı (Yedek ana klasörü bu isimle açılır)",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w")
        self.name_entry = ctk.CTkEntry(
            container,
            placeholder_text="Örn: Elden Ring, Baldur's Gate 3, Witcher 3",
            height=36,
        )
        self.name_entry.pack(fill="x", pady=(4, 12))
        if self.editing_game:
            self.name_entry.insert(0, self.editing_game.name)

        # Source Paths header + buttons
        path_hdr = ctk.CTkFrame(container, fg_color="transparent")
        path_hdr.pack(fill="x", pady=(0, 6))
        ctk.CTkLabel(
            path_hdr,
            text="Save Klasör(leri) veya Dosyaları (Yalnızca kopyalanır)",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        ctk.CTkButton(
            path_hdr,
            text="+ Dosya Seç",
            width=96,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self._add_file,
        ).pack(side="right", padx=(6, 0))
        ctk.CTkButton(
            path_hdr,
            text="+ Klasör Seç",
            width=105,
            height=28,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._add_folder,
        ).pack(side="right")

        self.paths_frame = ctk.CTkScrollableFrame(
            container,
            height=135,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        self.paths_frame.pack(fill="x", pady=(0, 6))

        self.size_info_label = ctk.CTkLabel(
            container,
            text="",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        )
        self.size_info_label.pack(anchor="w", pady=(0, 10))

        # Per-game Excludes
        ctk.CTkLabel(
            container,
            text="Oyuna Özel Hariç Tutma Desenleri (isteğe bağlı, virgülle ayırın)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w")
        self.exclude_entry = ctk.CTkEntry(
            container,
            placeholder_text="Örn: *.bak, screenshots, cache",
            height=34,
        )
        self.exclude_entry.pack(fill="x", pady=(4, 10))
        if self.editing_game and self.editing_game.exclude_patterns:
            self.exclude_entry.insert(0, ", ".join(self.editing_game.exclude_patterns))

        # Notes
        ctk.CTkLabel(
            container,
            text="Not (isteğe bağlı)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w")
        self.notes_entry = ctk.CTkEntry(
            container,
            placeholder_text="Örn: Steam sürümü veya modlu kayıt",
            height=34,
        )
        self.notes_entry.pack(fill="x", pady=(4, 16))
        if self.editing_game and self.editing_game.notes:
            self.notes_entry.insert(0, self.editing_game.notes)

        # Footer Buttons
        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")
        ctk.CTkButton(
            footer,
            text="İptal",
            width=100,
            height=36,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            footer,
            text="Kaydet",
            width=120,
            height=36,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=ctk.CTkFont(weight="bold"),
            command=self._save,
        ).pack(side="right")

    def _add_folder(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self,
            title="Oyun Save Klasörünü Seçin",
            initialdir=str(Path.home() / "Documents"),
        )
        if not chosen:
            return
        norm = os.path.normpath(chosen)
        existing_norms = {os.path.normcase(p) for p in self.source_paths}
        if os.path.normcase(norm) not in existing_norms:
            self.source_paths.append(norm)
            if not self.name_entry.get().strip():
                self.name_entry.insert(0, Path(norm).name)
            self._render_paths()

    def _add_file(self) -> None:
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Oyun Save Dosyasını Seçin",
            initialdir=str(Path.home() / "Documents"),
        )
        if not chosen:
            return
        norm = os.path.normpath(chosen)
        existing_norms = {os.path.normcase(p) for p in self.source_paths}
        if os.path.normcase(norm) not in existing_norms:
            self.source_paths.append(norm)
            if not self.name_entry.get().strip():
                self.name_entry.insert(0, Path(norm).parent.name)
            self._render_paths()

    def _remove_path(self, path_to_remove: str) -> None:
        self.source_paths = [p for p in self.source_paths if p != path_to_remove]
        self._render_paths()

    def _render_paths(self) -> None:
        for w in self.paths_frame.winfo_children():
            w.destroy()

        if not self.source_paths:
            ctk.CTkLabel(
                self.paths_frame,
                text="Henüz klasör veya dosya eklenmedi. '+ Klasör Seç' ile save klasörünü seçin.",
                text_color=COLOR_MUTED,
                font=ctk.CTkFont(size=12),
            ).pack(pady=24)
            self.size_info_label.configure(text="", text_color=COLOR_MUTED)
            return

        for p in self.source_paths:
            row = ctk.CTkFrame(self.paths_frame, fg_color=COLOR_CARD_ALT, corner_radius=6)
            row.pack(fill="x", padx=4, pady=3)
            exists = Path(os.path.expandvars(os.path.expanduser(p))).exists()
            badge = "OK" if exists else "YOK"
            badge_color = COLOR_PRIMARY if exists else COLOR_DANGER
            ctk.CTkLabel(
                row,
                text=badge,
                width=36,
                font=ctk.CTkFont(size=11, weight="bold"),
                text_color=badge_color,
            ).pack(side="left", padx=(8, 4), pady=6)
            ctk.CTkLabel(
                row,
                text=p,
                anchor="w",
                font=ctk.CTkFont(size=12),
                text_color=COLOR_TEXT,
            ).pack(side="left", fill="x", expand=True, padx=4, pady=6)
            ctk.CTkButton(
                row,
                text="Kaldır",
                width=64,
                height=26,
                fg_color=COLOR_DANGER,
                hover_color=COLOR_DANGER_HOVER,
                command=lambda target=p: self._remove_path(target),
            ).pack(side="right", padx=6, pady=4)

        # Quick size check in background
        paths_copy = list(self.source_paths)
        self.size_info_label.configure(text="Boyut hesaplanıyor...", text_color=COLOR_MUTED)

        def _calc():
            try:
                snap = scan_sources(
                    paths_copy,
                    self.parent_app.config.global_exclude_patterns,
                    retry_delay=0.0,
                )
                total_mb = snap.total_bytes / (1024 * 1024)
                txt = f"Toplam: {snap.file_count} dosya, {format_bytes(snap.total_bytes)}"
                color = COLOR_MUTED
                if total_mb >= self.size_warning_mb:
                    txt += f"  — UYARI: {self.size_warning_mb} MB sınırını aşıyor! Doğru klasör olduğundan emin olun."
                    color = COLOR_AMBER
                self.after(0, lambda: self._safe_set_size_label(txt, color))
            except Exception:
                try:
                    self.after(0, lambda: self._safe_set_size_label("", COLOR_MUTED))
                except (tk.TclError, RuntimeError):
                    pass

        threading.Thread(target=_calc, daemon=True).start()

    def _safe_set_size_label(self, text: str, color) -> None:
        try:
            if self.winfo_exists():
                self.size_info_label.configure(text=text, text_color=color)
        except (tk.TclError, RuntimeError):
            pass

    def _save(self) -> None:
        name = self.name_entry.get().strip()
        if not name:
            messagebox.showwarning("Eksik Bilgi", "Lütfen oyun adını girin.", parent=self)
            return
        if not self.source_paths:
            messagebox.showwarning(
                "Eksik Bilgi",
                "Lütfen en az bir kaynak save klasörü veya dosyası seçin.",
                parent=self,
            )
            return

        # Guard against colliding backup folder names across games
        candidate_safe = sanitize_folder_name(name).lower()
        editing_id = self.editing_game.id if self.editing_game else None
        for other in self.parent_app.config.games:
            if other.id != editing_id and sanitize_folder_name(other.name).lower() == candidate_safe:
                messagebox.showwarning(
                    "İsim Çakışması",
                    f"'{other.name}' adıyla aynı yedek klasörünü kullanacak başka bir oyun zaten listede.\n"
                    "Lütfen farklı bir oyun adı girin (örn. Steam / Epic etiketi ekleyin).",
                    parent=self,
                )
                return

        # Guard against nested source/target paths
        for sp in self.source_paths:
            for tgt in self.parent_app.config.backup_targets:
                if paths_overlap(sp, tgt):
                    messagebox.showwarning(
                        "Geçersiz Klasör",
                        f"Seçilen save klasörü yedekleme hedefiyle iç içe olamaz:\n{sp}\n↔ {tgt}",
                        parent=self,
                    )
                    return

        excludes = [
            p.strip()
            for p in self.exclude_entry.get().split(",")
            if p.strip()
        ]
        notes = self.notes_entry.get().strip()

        if self.editing_game:
            entry = GameEntry(
                id=self.editing_game.id,
                name=name,
                source_paths=list(self.source_paths),
                enabled=self.editing_game.enabled,
                exclude_patterns=excludes,
                notes=notes,
            )
        else:
            entry = GameEntry(
                name=name,
                source_paths=list(self.source_paths),
                enabled=True,
                exclude_patterns=excludes,
                notes=notes,
            )

        self.on_save(entry)
        self.destroy()


class RestoreConfirmDialog(ctk.CTkToplevel):
    """Confirmation modal allowing the user to pick overwrite vs clean restore."""

    def __init__(
        self,
        parent: "SaveGuardApp",
        version: VersionInfo,
        on_confirm: Callable[[bool], None],
    ) -> None:
        super().__init__(parent)
        self.version = version
        self.on_confirm = on_confirm
        self.mode_var = tk.StringVar(value="merge")

        self.title("Yedeği Geri Yükle")
        self.geometry("580x390")
        self.minsize(520, 360)
        self.configure(fg_color=COLOR_BG)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(
            container,
            text=f"{version.game_name} — Sürüm Geri Yükle",
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 8))

        targets_txt = "\n".join(f"• {m.get('source', '')}" for m in version.source_mappings)
        ctk.CTkLabel(
            container,
            text=(
                f"Seçilen sürüm: {version.version_name} ({version.file_count} dosya, {format_bytes(version.total_bytes)})\n"
                f"Hedef konum(lar):\n{targets_txt}"
            ),
            justify="left",
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(fill="x", pady=(0, 12))

        mode_card = ctk.CTkFrame(
            container,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        mode_card.pack(fill="x", pady=(0, 12))

        ctk.CTkLabel(
            mode_card,
            text="Geri Yükleme Yöntemi",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=14, pady=(10, 6))

        ctk.CTkRadioButton(
            mode_card,
            text="Üstüne Yaz (Varsayılan) — Yedekteki dosyaları kopyalar, ekstra dosyalara dokunmaz.",
            variable=self.mode_var,
            value="merge",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=14, pady=4)

        ctk.CTkRadioButton(
            mode_card,
            text="Temiz Geri Yükle (Birebir) — Klasörü temizleyip bu yedeği birebir yükler (bozuk yeni dosyaları siler).",
            variable=self.mode_var,
            value="clean",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=14, pady=(4, 12))

        ctk.CTkLabel(
            container,
            text=(
                "Güvenlik: Her iki yöntemde de geri yüklemeden önce mevcut save dosyalarının "
                "'_pre_restore_...' güvenlik kopyası otomatik alınır."
            ),
            justify="left",
            anchor="w",
            wraplength=520,
            font=ctk.CTkFont(size=11),
            text_color=COLOR_PRIMARY,
        ).pack(fill="x", pady=(0, 16))

        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")
        ctk.CTkButton(
            footer,
            text="İptal",
            width=96,
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            footer,
            text="Geri Yüklemeyi Başlat",
            width=165,
            height=34,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=ctk.CTkFont(weight="bold"),
            command=self._confirm,
        ).pack(side="right")

    def _confirm(self) -> None:
        clean = self.mode_var.get() == "clean"
        self.destroy()
        self.on_confirm(clean)


SCAN_PAGE_SIZE = 20
GAMES_PAGE_SIZE = 25


class SaveGuardApp(ctk.CTk):
    """Main desktop application window for SaveGuard."""

    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__()
        self.data_dir = data_dir
        self.config_manager = ConfigManager(data_dir)
        self.config: AppConfig = self.config_manager.load()
        self.state_store = StateStore(data_dir)
        self.logger = setup_logger(data_dir)

        ctk.set_appearance_mode(self.config.appearance_mode or "dark")
        ctk.set_default_color_theme("blue")

        self.title(f"{__app_name__} — Oyun Save Yedekleyici")
        self.geometry("1160x740")
        self.minsize(960, 620)
        self.configure(fg_color=COLOR_BG)

        # Shared pre-allocated fonts so card rendering never leaks/rebuilds hundreds of Tcl fonts
        self._f11 = ctk.CTkFont(size=11)
        self._f11b = ctk.CTkFont(size=11, weight="bold")
        self._f12 = ctk.CTkFont(size=12)
        self._f12b = ctk.CTkFont(size=12, weight="bold")
        self._f14b = ctk.CTkFont(size=14, weight="bold")
        self._f15b = ctk.CTkFont(size=15, weight="bold")

        self._closing = False
        self._busy_backup = False
        self._busy_scan = False
        self._busy_restore = False
        self._active_tab = "games"
        self._scan_candidates: list[ScanCandidate] = []
        self._scan_check_vars: dict[str, tk.BooleanVar] = {}
        self._scan_card_widgets: dict[str, ctk.CTkFrame] = {}
        self._scan_page: int = 0
        self._games_page: int = 0
        self._scan_search_after_id: str | None = None
        self._games_search_after_id: str | None = None
        self._task_status: TaskStatus = TaskStatus(installed=False)
        self._target_entries: list[ctk.CTkEntry] = []
        self._target_usage_bytes: dict[str, int] = {}
        self._game_version_counts: dict[str, dict[str, int]] = {}
        self._game_title_labels: dict[str, ctk.CTkLabel] = {}
        self._game_badge_labels: dict[str, ctk.CTkLabel] = {}

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_layout()
        self._refresh_task_status_async()
        self._show_tab("games")

    @staticmethod
    def _scroll_to_top(scroll_frame: ctk.CTkScrollableFrame) -> None:
        try:
            scroll_frame._parent_canvas.yview_moveto(0.0)
        except Exception:
            pass

    def _on_close(self) -> None:
        self._closing = True
        self.destroy()

    def _safe_ui(self, fn: Callable[[], None]) -> None:
        """Schedule a UI callback safely from any worker thread without crashing on window close."""
        if self._closing:
            return

        def _wrapped() -> None:
            if self._closing:
                return
            try:
                if self.winfo_exists():
                    fn()
            except (tk.TclError, RuntimeError):
                pass

        try:
            self.after(0, _wrapped)
        except (tk.TclError, RuntimeError):
            pass

    # ------------------------------------------------------------------ Layout
    def _build_layout(self) -> None:
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # Sidebar
        self.sidebar = ctk.CTkFrame(self, width=230, corner_radius=0, fg_color=COLOR_SIDEBAR)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)
        self.sidebar.grid_rowconfigure(7, weight=1)

        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=18, pady=(22, 18))
        ctk.CTkLabel(
            brand,
            text=__app_name__,
            font=ctk.CTkFont(size=24, weight="bold"),
            text_color=COLOR_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            brand,
            text=f"Oyun Save Yedekleyici v{__version__}",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(anchor="w")

        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        nav_items = [
            ("games", "  Oyunlarım"),
            ("scanner", "  Otomatik Tara"),
            ("history", "  Yedek Geçmişi"),
            ("settings", "  Ayarlar & Zamanlayıcı"),
            ("logs", "  Kayıtlar (Log)"),
        ]
        for idx, (key, label) in enumerate(nav_items, start=1):
            btn = ctk.CTkButton(
                self.sidebar,
                text=label,
                anchor="w",
                height=42,
                corner_radius=8,
                font=ctk.CTkFont(size=14, weight="bold"),
                fg_color="transparent",
                text_color=COLOR_TEXT,
                hover_color=COLOR_NEUTRAL_BTN,
                command=lambda k=key: self._show_tab(k),
            )
            btn.grid(row=idx, column=0, sticky="ew", padx=12, pady=4)
            self._nav_buttons[key] = btn

        # Sidebar footer: Scheduler quick badge
        self.sidebar_task_card = ctk.CTkFrame(
            self.sidebar,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        self.sidebar_task_card.grid(row=8, column=0, sticky="ew", padx=12, pady=(10, 16))
        ctk.CTkLabel(
            self.sidebar_task_card,
            text="Otomatik Yedekleme",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=12, pady=(10, 2))
        self.sidebar_task_label = ctk.CTkLabel(
            self.sidebar_task_card,
            text="Kontrol ediliyor...",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        )
        self.sidebar_task_label.pack(anchor="w", padx=12, pady=(0, 8))
        ctk.CTkButton(
            self.sidebar_task_card,
            text="Zamanlayıcıyı Yönet",
            height=28,
            font=ctk.CTkFont(size=12),
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=lambda: self._show_tab("settings"),
        ).pack(fill="x", padx=10, pady=(0, 10))

        # Main content host
        self.content_host = ctk.CTkFrame(self, fg_color=COLOR_BG, corner_radius=0)
        self.content_host.grid(row=0, column=1, sticky="nsew")
        self.content_host.grid_columnconfigure(0, weight=1)
        self.content_host.grid_rowconfigure(0, weight=1)

        self._views: dict[str, ctk.CTkFrame] = {
            "games": self._build_games_view(),
            "scanner": self._build_scanner_view(),
            "history": self._build_history_view(),
            "settings": self._build_settings_view(),
            "logs": self._build_logs_view(),
        }
        for frame in self._views.values():
            frame.grid(row=0, column=0, sticky="nsew")

    def _show_tab(self, tab_key: str) -> None:
        self._active_tab = tab_key
        for key, btn in self._nav_buttons.items():
            if key == tab_key:
                btn.configure(fg_color=COLOR_BLUE, text_color="#ffffff", hover_color=COLOR_BLUE_HOVER)
            else:
                btn.configure(fg_color="transparent", text_color=COLOR_TEXT, hover_color=COLOR_NEUTRAL_BTN)

        self._views[tab_key].tkraise()

        if tab_key == "games":
            self._refresh_games_view()
        elif tab_key == "scanner":
            if self._scan_candidates:
                self._sync_scan_candidates_with_config()
        elif tab_key == "history":
            self._refresh_history_selector()
        elif tab_key == "settings":
            self._populate_settings_form()
            self._refresh_task_status_async()
        elif tab_key == "logs":
            self._refresh_logs_view()

    # ----------------------------------------------------------- Games View
    def _build_games_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(4, weight=1)

        # Header
        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 12))
        ctk.CTkLabel(
            header,
            text="Oyunlarım & Yedekleme Kontrolü",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        ctk.CTkButton(
            header,
            text="+ Manuel Oyun Ekle",
            height=36,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=ctk.CTkFont(weight="bold"),
            command=self._open_add_game_dialog,
        ).pack(side="right", padx=(8, 0))
        self.force_backup_btn = ctk.CTkButton(
            header,
            text="Zorla Yedekle",
            height=36,
            width=116,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._start_backup(force=True),
        )
        self.force_backup_btn.pack(side="right", padx=(8, 0))
        self.backup_all_btn = ctk.CTkButton(
            header,
            text="Şimdi Tümünü Yedekle",
            height=36,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=ctk.CTkFont(weight="bold"),
            command=lambda: self._start_backup(force=False),
        )
        self.backup_all_btn.pack(side="right")

        # KPI Cards
        self.kpi_frame = ctk.CTkFrame(view, fg_color="transparent")
        self.kpi_frame.grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 12))
        for i in range(4):
            self.kpi_frame.grid_columnconfigure(i, weight=1)

        self.kpi_games_val, self.kpi_games_sub = self._make_kpi_card(self.kpi_frame, 0, "Kayıtlı Oyunlar")
        self.kpi_t1_val, self.kpi_t1_sub = self._make_kpi_card(self.kpi_frame, 1, "Hedef 1")
        self.kpi_t2_val, self.kpi_t2_sub = self._make_kpi_card(self.kpi_frame, 2, "Hedef 2")
        self.kpi_sched_val, self.kpi_sched_sub = self._make_kpi_card(self.kpi_frame, 3, "Otomatik Görev")

        # Status & Progress bar
        status_bar = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        status_bar.grid(row=2, column=0, sticky="ew", padx=24, pady=(0, 10))
        status_bar.grid_columnconfigure(0, weight=1)

        self.status_label = ctk.CTkLabel(
            status_bar,
            text=f"Hazır. Değişiklik olduğunda hem C: hem D: hedefine kopyalanır (son {self.config.max_versions} sürüm korunur).",
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        )
        self.status_label.grid(row=0, column=0, sticky="ew", padx=14, pady=(8, 4))

        self.progress_bar = ctk.CTkProgressBar(status_bar, height=6, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))
        self.progress_bar.set(0)

        # Games Search & Filter Strip
        games_filter = ctk.CTkFrame(view, fg_color="transparent")
        games_filter.grid(row=3, column=0, sticky="ew", padx=24, pady=(0, 6))

        self.games_search_entry = ctk.CTkEntry(
            games_filter,
            placeholder_text="Oyunlarım içinde ara...",
            width=260,
            height=30,
        )
        self.games_search_entry.pack(side="left", padx=(0, 8))
        self.games_search_entry.bind("<KeyRelease>", self._on_games_search_key)

        self.games_filter_var = tk.StringVar(value="Tümü")
        ctk.CTkOptionMenu(
            games_filter,
            variable=self.games_filter_var,
            values=["Tümü", "Aktif", "Pasif"],
            width=110,
            height=30,
            command=lambda _v: self._reset_games_page_and_render(),
        ).pack(side="left")

        self.games_next_btn = ctk.CTkButton(
            games_filter,
            text="Sonraki ▶",
            width=82,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=lambda: self._change_games_page(1),
        )
        self.games_next_btn.pack(side="right", padx=(4, 0))

        self.games_page_label = ctk.CTkLabel(
            games_filter,
            text="",
            font=self._f12,
            text_color=COLOR_MUTED,
        )
        self.games_page_label.pack(side="right", padx=6)

        self.games_prev_btn = ctk.CTkButton(
            games_filter,
            text="◀ Önceki",
            width=82,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=lambda: self._change_games_page(-1),
        )
        self.games_prev_btn.pack(side="right")

        self.games_count_hint = ctk.CTkLabel(
            games_filter,
            text="",
            font=self._f12,
            text_color=COLOR_MUTED,
        )
        self.games_count_hint.pack(side="right", padx=(0, 12))

        # Games Scroll List
        self.games_list_frame = ctk.CTkScrollableFrame(
            view,
            fg_color="transparent",
        )
        self.games_list_frame.grid(row=4, column=0, sticky="nsew", padx=20, pady=(0, 18))
        self.games_list_frame.grid_columnconfigure(0, weight=1)
        return view

    def _make_kpi_card(self, parent: ctk.CTkFrame, col: int, title: str) -> tuple[ctk.CTkLabel, ctk.CTkLabel]:
        card = ctk.CTkFrame(
            parent,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        pad_l = 0 if col == 0 else 6
        pad_r = 0 if col == 3 else 6
        card.grid(row=0, column=col, sticky="nsew", padx=(pad_l, pad_r))
        ctk.CTkLabel(
            card,
            text=title,
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(anchor="w", padx=14, pady=(10, 2))
        val = ctk.CTkLabel(
            card,
            text="—",
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=COLOR_TEXT,
        )
        val.pack(anchor="w", padx=14)
        sub = ctk.CTkLabel(
            card,
            text="",
            justify="left",
            anchor="w",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_MUTED,
        )
        sub.pack(anchor="w", padx=14, pady=(0, 10))
        return val, sub

    def _on_games_search_key(self, _event=None) -> None:
        if self._games_search_after_id is not None:
            try:
                self.after_cancel(self._games_search_after_id)
            except tk.TclError:
                pass
        self._games_search_after_id = self.after(180, self._reset_games_page_and_render)

    def _reset_games_page_and_render(self) -> None:
        self._games_search_after_id = None
        self._games_page = 0
        self._render_games_cards()

    def _change_games_page(self, delta: int) -> None:
        self._games_page = max(0, self._games_page + delta)
        self._render_games_cards()

    def _format_version_badge(self, counts: dict[str, int] | None) -> tuple[str, str]:
        if counts is None:
            return "  [...]", COLOR_MUTED
        ver_parts = []
        for target_root, cnt in counts.items():
            drv = Path(target_root).anchor.rstrip("\\") or target_root
            ver_parts.append(f"{drv} {'Yok' if cnt < 0 else f'{cnt}/{self.config.max_versions}'}")
        text = f"  [{' | '.join(ver_parts)}]"
        color = COLOR_PRIMARY if any(c > 0 for c in counts.values()) else COLOR_MUTED
        return text, color

    def _refresh_games_view(self) -> None:
        self.state_store.reload()
        self._update_games_kpi_header()
        self._update_target_kpis()
        self._refresh_target_usage_async()
        self._update_scheduler_badges()

        if not self._busy_backup:
            if self.state_store.last_run_at:
                self.status_label.configure(
                    text=f"Son çalışma: {_short_iso(self.state_store.last_run_at)} — {self.state_store.last_summary}"
                )
            else:
                self.status_label.configure(
                    text=f"Hazır. Değişiklik olduğunda tüm hedeflere kopyalanır (son {self.config.max_versions} sürüm korunur)."
                )

        self._render_games_cards()

    def _update_games_kpi_header(self) -> None:
        total_games = len(self.config.games)
        enabled_games = sum(1 for g in self.config.games if g.enabled)
        self.kpi_games_val.configure(text=f"{enabled_games} aktif / {total_games} toplam")
        self.kpi_games_sub.configure(
            text=f"Her oyun için son {self.config.max_versions} sürüm (1 güncel + {self.config.keep_old_versions} eski)"
        )

    def _update_target_kpis(self) -> None:
        targets = self.config.backup_targets
        extra_cnt = max(0, len(targets) - 2)
        for idx, (val_lbl, sub_lbl) in enumerate(
            ((self.kpi_t1_val, self.kpi_t1_sub), (self.kpi_t2_val, self.kpi_t2_sub))
        ):
            if idx < len(targets):
                t = targets[idx]
                ok, free_txt = _drive_free_text(t)
                drive_label = Path(t).anchor.rstrip("\\") or t
                val_lbl.configure(
                    text=f"{drive_label} ({'Hazır' if ok else 'Yok'})",
                    text_color=COLOR_PRIMARY if ok else COLOR_DANGER,
                )
                used = self._target_usage_bytes.get(t)
                used_part = f"Yedek: {format_bytes(used)} • " if used is not None else ""
                extra_part = f" (+{extra_cnt} hedef)" if (idx == 1 and extra_cnt > 0) else ""
                sub_lbl.configure(text=f"{used_part}{free_txt}{extra_part}\n{t}")
            else:
                val_lbl.configure(text="Tanımlı Değil", text_color=COLOR_MUTED)
                sub_lbl.configure(text="Ayarlardan hedef ekleyin")

    def _refresh_target_usage_async(self) -> None:
        games_snapshot = list(self.config.games)

        def _worker():
            engine = BackupEngine(self.config, self.state_store, logger=self.logger)
            usage = engine.get_total_backup_usage()
            counts_map = {g.id: engine.count_versions_per_target(g) for g in games_snapshot}

            def _apply():
                self._target_usage_bytes = usage
                self._game_version_counts = counts_map
                self._update_target_kpis()
                for gid, lbl in list(self._game_badge_labels.items()):
                    if lbl.winfo_exists() and gid in counts_map:
                        txt, col = self._format_version_badge(counts_map[gid])
                        lbl.configure(text=txt, text_color=col)

            self._safe_ui(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _render_games_cards(self) -> None:
        self._game_title_labels.clear()
        self._game_badge_labels.clear()
        for child in self.games_list_frame.winfo_children():
            child.destroy()

        if not self.config.games:
            self.games_count_hint.configure(text="")
            self.games_page_label.configure(text="")
            self.games_prev_btn.configure(state="disabled")
            self.games_next_btn.configure(state="disabled")
            empty = ctk.CTkFrame(
                self.games_list_frame,
                fg_color=COLOR_CARD,
                border_width=1,
                border_color=COLOR_BORDER,
                corner_radius=12,
            )
            empty.pack(fill="x", padx=4, pady=12)
            ctk.CTkLabel(
                empty,
                text="Henüz yedeklenecek oyun eklenmemiş",
                font=ctk.CTkFont(size=18, weight="bold"),
                text_color=COLOR_TEXT,
            ).pack(pady=(28, 6))
            ctk.CTkLabel(
                empty,
                text=(
                    "PC'deki oyun save klasörlerini otomatik tarayabilir veya\n"
                    "istediğin oyunun save klasörünü manuel olarak ekleyebilirsin."
                ),
                font=self._f12,
                text_color=COLOR_MUTED,
            ).pack(pady=(0, 18))

            btn_row = ctk.CTkFrame(empty, fg_color="transparent")
            btn_row.pack(pady=(0, 28))
            ctk.CTkButton(
                btn_row,
                text="Otomatik Tara (Önerilen)",
                height=38,
                width=190,
                fg_color=COLOR_PRIMARY,
                hover_color=COLOR_PRIMARY_HOVER,
                font=self._f12b,
                command=self._go_to_scanner_and_scan,
            ).pack(side="left", padx=8)
            ctk.CTkButton(
                btn_row,
                text="+ Manuel Oyun Ekle",
                height=38,
                width=170,
                fg_color=COLOR_BLUE,
                hover_color=COLOR_BLUE_HOVER,
                font=self._f12b,
                command=self._open_add_game_dialog,
            ).pack(side="left", padx=8)
            return

        q = self.games_search_entry.get().strip().lower()
        mode = self.games_filter_var.get()
        visible_games: list[GameEntry] = []
        for g in self.config.games:
            if mode == "Aktif" and not g.enabled:
                continue
            if mode == "Pasif" and g.enabled:
                continue
            if q and (q not in g.name.lower() and not any(q in sp.lower() for sp in g.source_paths)):
                continue
            visible_games.append(g)

        total_visible = len(visible_games)
        total_pages = max(1, (total_visible + GAMES_PAGE_SIZE - 1) // GAMES_PAGE_SIZE)
        self._games_page = min(self._games_page, total_pages - 1)
        start = self._games_page * GAMES_PAGE_SIZE
        page_games = visible_games[start : start + GAMES_PAGE_SIZE]

        self.games_count_hint.configure(text=f"{total_visible} / {len(self.config.games)} oyun")
        self.games_page_label.configure(text=f"Sayfa {self._games_page + 1}/{total_pages}")
        self.games_prev_btn.configure(state="normal" if self._games_page > 0 else "disabled")
        self.games_next_btn.configure(state="normal" if (self._games_page + 1) < total_pages else "disabled")

        if not page_games:
            ctk.CTkLabel(
                self.games_list_frame,
                text="Arama veya filtreye uyan oyun bulunamadı.",
                text_color=COLOR_MUTED,
            ).pack(pady=28)
            return

        for game in page_games:
            self._render_game_card(game)
        self._scroll_to_top(self.games_list_frame)

    def _render_game_card(self, game: GameEntry) -> None:
        card = ctk.CTkFrame(
            self.games_list_frame,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=8,
        )
        card.pack(fill="x", padx=4, pady=4)
        card.grid_columnconfigure(2, weight=1)

        switch_var = tk.BooleanVar(value=game.enabled)
        sw = ctk.CTkSwitch(
            card,
            text="",
            width=42,
            variable=switch_var,
            progress_color=COLOR_PRIMARY,
            command=lambda g=game, v=switch_var: self._toggle_game_enabled(g, v.get()),
        )
        sw.grid(row=0, column=0, rowspan=2, padx=(12, 6), pady=12)

        name_lbl = ctk.CTkLabel(
            card,
            text=game.name,
            anchor="w",
            font=self._f15b,
            text_color=COLOR_TEXT if game.enabled else COLOR_MUTED,
        )
        name_lbl.grid(row=0, column=1, sticky="w", padx=(0, 4), pady=(8, 1))
        self._game_title_labels[game.id] = name_lbl

        badge_txt, badge_col = self._format_version_badge(self._game_version_counts.get(game.id))
        badge_lbl = ctk.CTkLabel(
            card,
            text=badge_txt,
            anchor="w",
            font=self._f12b,
            text_color=badge_col,
        )
        badge_lbl.grid(row=0, column=2, sticky="w", padx=(2, 8), pady=(8, 1))
        self._game_badge_labels[game.id] = badge_lbl

        last_bk = _short_iso(self.state_store.get_game_last_backup(game.id))
        paths_preview = " ; ".join(game.source_paths)
        if len(paths_preview) > 95:
            paths_preview = paths_preview[:92] + "..."
        sub_text = f"Kaynak: {paths_preview}\nSon Yedek: {last_bk}"
        if game.notes:
            sub_text += f"  •  Not: {game.notes}"
        ctk.CTkLabel(
            card,
            text=sub_text,
            justify="left",
            anchor="w",
            font=self._f11,
            text_color=COLOR_MUTED,
        ).grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 8), pady=(0, 8))

        ctk.CTkButton(
            card,
            text="Yedekle",
            width=72,
            height=28,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f12b,
            command=lambda gid=game.id: self._start_backup(game_ids={gid}, force=False),
        ).grid(row=0, column=3, rowspan=2, padx=3, pady=8)

        ctk.CTkButton(
            card,
            text="Geçmiş",
            width=64,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=lambda gname=game.name: self._open_history_for_game(gname),
        ).grid(row=0, column=4, rowspan=2, padx=3, pady=8)

        ctk.CTkButton(
            card,
            text="Düzenle",
            width=64,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=lambda g=game: self._open_edit_game_dialog(g),
        ).grid(row=0, column=5, rowspan=2, padx=3, pady=8)

        first_src = game.source_paths[0] if game.source_paths else ""
        ctk.CTkButton(
            card,
            text="Aç",
            width=42,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=lambda p=first_src: _open_in_explorer(p) if p else None,
        ).grid(row=0, column=6, rowspan=2, padx=3, pady=8)

        ctk.CTkButton(
            card,
            text="Sil",
            width=42,
            height=28,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            font=self._f12,
            command=lambda g=game: self._delete_game(g),
        ).grid(row=0, column=7, rowspan=2, padx=(3, 10), pady=8)

    def _toggle_game_enabled(self, game: GameEntry, enabled: bool) -> None:
        game.enabled = enabled
        self.config_manager.save(self.config)
        self._update_games_kpi_header()
        lbl = self._game_title_labels.get(game.id)
        if lbl is not None and lbl.winfo_exists():
            lbl.configure(text_color=COLOR_TEXT if enabled else COLOR_MUTED)
        if self.games_filter_var.get() != "Tümü":
            self._render_games_cards()

    def _open_add_game_dialog(self) -> None:
        def _on_saved(new_game: GameEntry) -> None:
            self.config.games.append(new_game)
            self.config_manager.save(self.config)
            self.logger.info("Oyun eklendi: %s (%s)", new_game.name, new_game.source_paths)
            self._refresh_games_view()

        GameEditorDialog(
            self,
            size_warning_mb=self.config.size_warning_mb,
            on_save=_on_saved,
        )

    def _open_edit_game_dialog(self, game: GameEntry) -> None:
        old_name = game.name

        def _on_saved(updated: GameEntry) -> None:
            for idx, existing in enumerate(self.config.games):
                if existing.id == updated.id:
                    self.config.games[idx] = updated
                    break
            self.config_manager.save(self.config)
            if old_name != updated.name:
                engine = BackupEngine(self.config, self.state_store, logger=self.logger)
                ok, rename_msg = engine.rename_game_backups(updated.id, old_name, updated.name)
                if not ok and rename_msg:
                    messagebox.showwarning("Yedek Klasörü Uyarısı", rename_msg, parent=self)
            self.logger.info("Oyun güncellendi: %s", updated.name)
            self._refresh_games_view()

        GameEditorDialog(
            self,
            game=game,
            size_warning_mb=self.config.size_warning_mb,
            on_save=_on_saved,
        )

    def _delete_game(self, game: GameEntry) -> None:
        ok = messagebox.askyesno(
            "Oyunu Listeden Kaldır",
            f"'{game.name}' yedekleme listesinden kaldırılsın mı?\n\n"
            "Not: Orijinal save dosyaların ve diske alınmış mevcut yedeklerin SİLİNMEZ.",
            parent=self,
        )
        if not ok:
            return
        self.config.games = [g for g in self.config.games if g.id != game.id]
        self.config_manager.save(self.config)
        self.state_store.remove_game(game.id)
        self.logger.info("Oyun listeden kaldırıldı: %s", game.name)
        self._refresh_games_view()

    def _start_backup(self, *, game_ids: set[str] | None = None, force: bool = False) -> None:
        if self._busy_backup or self._busy_restore:
            messagebox.showinfo(
                "İşlem Sürüyor",
                "Başka bir yedekleme veya geri yükleme işlemi şu an devam ediyor.",
                parent=self,
            )
            return
        if not self.config.games:
            messagebox.showinfo(
                "Oyun Yok",
                "Önce 'Otomatik Tara' veya '+ Manuel Oyun Ekle' ile en az bir oyun ekleyin.",
                parent=self,
            )
            return
        if game_ids is None and not any(g.enabled for g in self.config.games):
            messagebox.showinfo(
                "Aktif Oyun Yok",
                "Listedeki tüm oyunlar pasif durumda.\nYedeklemek için en az bir oyunun anahtarını açın.",
                parent=self,
            )
            return

        self._busy_backup = True
        self.backup_all_btn.configure(state="disabled", text="Yedekleniyor...")
        self.force_backup_btn.configure(state="disabled")
        self.progress_bar.start()
        self.status_label.configure(text="Yedekleme başlatılıyor...")

        def _worker():
            engine = BackupEngine(self.config, self.state_store, logger=self.logger)

            def _cb(msg: str) -> None:
                self._safe_ui(lambda m=msg: self.status_label.configure(text=m))

            try:
                results = engine.backup_all(game_ids=game_ids, force=force, progress_cb=_cb)
                self._safe_ui(lambda: self._on_backup_finished(results))
            except BackupLockError as exc:
                self._safe_ui(lambda e=str(exc): self._on_backup_locked(e))
            except Exception as exc:
                self._safe_ui(lambda e=str(exc): self._on_backup_locked(f"Beklenmeyen hata: {e}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_backup_locked(self, message: str) -> None:
        self._busy_backup = False
        self.progress_bar.stop()
        self.progress_bar.set(0)
        self.backup_all_btn.configure(state="normal", text="Şimdi Tümünü Yedekle")
        self.force_backup_btn.configure(state="normal")
        self.status_label.configure(text=message)
        messagebox.showinfo("Yedekleme Devam Ediyor", message, parent=self)

    def _on_backup_finished(self, results) -> None:
        self._busy_backup = False
        self.progress_bar.stop()
        self.progress_bar.set(1)
        self.backup_all_btn.configure(state="normal", text="Şimdi Tümünü Yedekle")
        self.force_backup_btn.configure(state="normal")

        backed = [r for r in results if r.any_backed_up]
        unchanged = [r for r in results if r.all_unchanged]
        errors = [r for r in results if r.any_error]

        summary = (
            f"Tamamlandı ({datetime.now().strftime('%H:%M:%S')}): "
            f"{len(backed)} yedeklendi, {len(unchanged)} değişiklik yok, {len(errors)} hata."
        )
        self.status_label.configure(text=summary)
        self._refresh_games_view()

        if errors:
            err_lines = []
            for r in errors:
                for o in r.outcomes:
                    if o.status == "error":
                        err_lines.append(f"• {r.game_name} ({o.target_root}): {o.message}")
            messagebox.showwarning(
                "Yedekleme Uyarıları",
                summary + "\n\n" + "\n".join(err_lines[:8]),
                parent=self,
            )
        elif backed and self.config.show_notifications:
            names = ", ".join(r.game_name for r in backed[:4])
            show_windows_toast("SaveGuard — Yedekleme Tamamlandı", f"{len(backed)} oyun yedeklendi: {names}")

    # --------------------------------------------------------- Scanner View
    def _build_scanner_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(3, weight=1)

        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 6))
        ctk.CTkLabel(
            header,
            text="Otomatik Oyun Save Tarayıcı (Hibrit Keşif)",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        self.scan_btn = ctk.CTkButton(
            header,
            text="PC'yi Tara",
            height=36,
            width=130,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=ctk.CTkFont(weight="bold"),
            command=self._start_scan,
        )
        self.scan_btn.pack(side="right")

        ctk.CTkLabel(
            view,
            text=(
                "Bilinen oyunlar, Documents\\My Games, Saved Games, AppData (Unreal/Unity) ve Steam userdata "
                "klasörlerini tarar. Sadece seçtiklerin listeye eklenir."
            ),
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 10))

        # Filter + Bulk Actions (2 clean rows so controls never crowd)
        toolbar = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        toolbar.grid(row=2, column=0, sticky="ew", padx=24, pady=(0, 10))

        # Row 1: Search & Filter
        filter_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        filter_row.pack(fill="x", padx=12, pady=(10, 6))

        self.scan_search_entry = ctk.CTkEntry(
            filter_row,
            placeholder_text="Oyun adı veya yol ara...",
            width=260,
            height=32,
        )
        self.scan_search_entry.pack(side="left", padx=(0, 8))
        self.scan_search_entry.bind("<KeyRelease>", self._on_scan_search_key)

        self.scan_category_var = tk.StringVar(value="Tümü")
        self.scan_category_menu = ctk.CTkOptionMenu(
            filter_row,
            variable=self.scan_category_var,
            values=["Tümü", "Bilinen Oyun", "My Games", "Saved Games", "Belgeler", "Unreal Engine", "Unity / LocalLow", "Steam"],
            width=165,
            height=32,
            command=lambda _v: self._reset_scan_page_and_render(),
        )
        self.scan_category_menu.pack(side="left", padx=(0, 12))

        self.show_ignored_var = tk.BooleanVar(value=False)
        self.show_ignored_cb = ctk.CTkCheckBox(
            filter_row,
            text="Yoksayılanları Göster (0)",
            variable=self.show_ignored_var,
            font=self._f12,
            command=self._reset_scan_page_and_render,
        )
        self.show_ignored_cb.pack(side="left", padx=(0, 12))

        self.hide_online_var = tk.BooleanVar(value=False)
        self.hide_online_cb = ctk.CTkCheckBox(
            filter_row,
            text="Sunucu / Online Gizle",
            variable=self.hide_online_var,
            font=self._f12,
            command=self._reset_scan_page_and_render,
        )
        self.hide_online_cb.pack(side="left")

        # Row 2: Quick Selection + Primary Actions
        action_row = ctk.CTkFrame(toolbar, fg_color="transparent")
        action_row.pack(fill="x", padx=12, pady=(2, 10))

        ctk.CTkButton(
            action_row,
            text="Hepsini Seç",
            height=30,
            width=102,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._select_all_visible_candidates,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text="Online Hariç Seç",
            height=30,
            width=128,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._select_non_online_candidates,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text="Sadece Online Seç",
            height=30,
            width=132,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=ctk.CTkFont(size=12),
            command=self._select_online_only_candidates,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text="Seçimi Temizle",
            height=30,
            width=108,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=ctk.CTkFont(size=12),
            command=self._clear_scan_selection,
        ).pack(side="left")

        self.add_selected_btn = ctk.CTkButton(
            action_row,
            text="Seçilenleri Listeye Ekle",
            height=32,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._add_selected_scan_candidates,
        )
        self.add_selected_btn.pack(side="right", padx=(6, 0))

        self.ignore_selected_btn = ctk.CTkButton(
            action_row,
            text="Seçilenleri Yoksay",
            height=32,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._ignore_selected_scan_candidates,
        )
        self.ignore_selected_btn.pack(side="right")

        # Results container
        self.scan_results_frame = ctk.CTkScrollableFrame(view, fg_color="transparent")
        self.scan_results_frame.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 6))
        self.scan_results_frame.grid_columnconfigure(0, weight=1)

        # Footer bar: live status + pagination
        scan_footer = ctk.CTkFrame(view, fg_color="transparent")
        scan_footer.grid(row=4, column=0, sticky="ew", padx=24, pady=(0, 14))

        self.scan_status_label = ctk.CTkLabel(
            scan_footer,
            text="Taramak için sağ üstten 'PC'yi Tara' butonuna tıklayın.",
            anchor="w",
            font=self._f12,
            text_color=COLOR_MUTED,
        )
        self.scan_status_label.pack(side="left", fill="x", expand=True)

        self.scan_next_btn = ctk.CTkButton(
            scan_footer,
            text="Sonraki ▶",
            width=86,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            state="disabled",
            command=lambda: self._change_scan_page(1),
        )
        self.scan_next_btn.pack(side="right", padx=(6, 0))

        self.scan_page_label = ctk.CTkLabel(
            scan_footer,
            text="",
            font=self._f12b,
            text_color=COLOR_TEXT,
        )
        self.scan_page_label.pack(side="right", padx=8)

        self.scan_prev_btn = ctk.CTkButton(
            scan_footer,
            text="◀ Önceki",
            width=86,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            state="disabled",
            command=lambda: self._change_scan_page(-1),
        )
        self.scan_prev_btn.pack(side="right")
        return view

    def _on_scan_search_key(self, _event=None) -> None:
        if self._scan_search_after_id is not None:
            try:
                self.after_cancel(self._scan_search_after_id)
            except tk.TclError:
                pass
        self._scan_search_after_id = self.after(180, self._reset_scan_page_and_render)

    def _reset_scan_page_and_render(self) -> None:
        self._scan_search_after_id = None
        self._scan_page = 0
        self._render_scan_results()

    def _change_scan_page(self, delta: int) -> None:
        self._scan_page = max(0, self._scan_page + delta)
        self._render_scan_results()

    def _go_to_scanner_and_scan(self) -> None:
        self._show_tab("scanner")
        self._start_scan()

    def _start_scan(self) -> None:
        if self._busy_scan:
            return
        self._busy_scan = True
        self.scan_btn.configure(state="disabled", text="Taranıyor...")
        self.scan_status_label.configure(text="Tarama başlatılıyor...")

        def _worker():
            def _cb(msg: str) -> None:
                self._safe_ui(lambda m=msg: self.scan_status_label.configure(text=m))

            found = scan_for_game_saves(
                self.config.games,
                ignored_paths=self.config.ignored_scan_paths,
                size_warning_mb=self.config.size_warning_mb,
                progress_cb=_cb,
            )
            self._safe_ui(lambda: self._on_scan_finished(found))

        threading.Thread(target=_worker, daemon=True).start()

    def _sync_scan_candidates_with_config(self) -> None:
        """Keep cached scan results synced after games are deleted or ignored paths changed."""
        existing_norms: set[str] = set()
        for g in self.config.games:
            for sp in g.source_paths:
                try:
                    existing_norms.add(os.path.normcase(os.path.normpath(str(Path(os.path.expandvars(os.path.expanduser(sp))).resolve()))))
                except OSError:
                    existing_norms.add(os.path.normcase(os.path.normpath(sp)))

        ignored_norms: set[str] = set()
        for ip in self.config.ignored_scan_paths:
            try:
                ignored_norms.add(os.path.normcase(os.path.normpath(str(Path(os.path.expandvars(os.path.expanduser(ip))).resolve()))))
            except OSError:
                ignored_norms.add(os.path.normcase(os.path.normpath(ip)))

        for cand in self._scan_candidates:
            try:
                cnorm = os.path.normcase(os.path.normpath(str(Path(cand.path).resolve())))
            except OSError:
                cnorm = os.path.normcase(os.path.normpath(cand.path))
            cand.already_added = cnorm in existing_norms
            cand.ignored = cnorm in ignored_norms
            if (cand.already_added or cand.ignored) and cand.path in self._scan_check_vars:
                self._scan_check_vars[cand.path].set(False)

        self._update_ignored_counter_and_render()

    def _on_scan_finished(self, candidates: list[ScanCandidate]) -> None:
        self._busy_scan = False
        self.scan_btn.configure(state="normal", text="PC'yi Tara")
        self._scan_candidates = candidates
        self._scan_page = 0
        self._scan_check_vars = {
            c.path: tk.BooleanVar(value=False) for c in candidates
        }
        self._update_scan_counters_only()
        self._render_scan_results()

    def _update_scan_counters_only(self) -> None:
        ignored_cnt = sum(1 for c in self._scan_candidates if c.ignored)
        new_cnt = sum(1 for c in self._scan_candidates if not c.already_added and not c.ignored)
        added_cnt = sum(1 for c in self._scan_candidates if c.already_added)
        online_cnt = sum(1 for c in self._scan_candidates if c.likely_online and not c.ignored and not c.already_added)
        self.show_ignored_cb.configure(text=f"Yoksayılanları Göster ({ignored_cnt})")
        self.hide_online_cb.configure(text=f"Sunucu / Online Gizle ({online_cnt})")
        self.scan_status_label.configure(
            text=(
                f"Tarama sonuçları: {len(self._scan_candidates)} klasör "
                f"({new_cnt} yeni, {added_cnt} listede, {ignored_cnt} yoksayılan)."
            )
        )
        self._update_scan_selection_counts()

    def _get_filtered_scan_candidates(self) -> list[ScanCandidate]:
        q = self.scan_search_entry.get().strip().lower()
        cat = self.scan_category_var.get()
        show_ignored = self.show_ignored_var.get()
        hide_online = self.hide_online_var.get()

        filtered: list[ScanCandidate] = []
        for c in self._scan_candidates:
            if c.ignored and not show_ignored:
                continue
            if c.likely_online and hide_online and not c.already_added:
                continue
            if cat != "Tümü" and not c.category.startswith(cat):
                continue
            if q and (q not in c.name.lower() and q not in c.path.lower()):
                continue
            filtered.append(c)
        return filtered

    def _update_scan_selection_counts(self) -> None:
        selected_cnt = sum(
            1
            for c in self._scan_candidates
            if not c.already_added
            and not c.ignored
            and self._scan_check_vars.get(c.path) is not None
            and self._scan_check_vars[c.path].get()
        )
        if selected_cnt > 0:
            self.add_selected_btn.configure(text=f"Seçilenleri Listeye Ekle ({selected_cnt})")
            self.ignore_selected_btn.configure(text=f"Seçilenleri Yoksay ({selected_cnt})")
        else:
            self.add_selected_btn.configure(text="Seçilenleri Listeye Ekle")
            self.ignore_selected_btn.configure(text="Seçilenleri Yoksay")

    def _render_scan_results(self) -> None:
        self._scan_card_widgets.clear()
        for w in self.scan_results_frame.winfo_children():
            w.destroy()

        if not self._scan_candidates:
            self.scan_page_label.configure(text="")
            self.scan_prev_btn.configure(state="disabled")
            self.scan_next_btn.configure(state="disabled")
            ctk.CTkLabel(
                self.scan_results_frame,
                text="Henüz tarama sonucu yok. 'PC'yi Tara' butonunu kullanın.",
                text_color=COLOR_MUTED,
                font=self._f12,
            ).pack(pady=36)
            self._update_scan_selection_counts()
            return

        filtered = self._get_filtered_scan_candidates()
        total = len(filtered)
        total_pages = max(1, (total + SCAN_PAGE_SIZE - 1) // SCAN_PAGE_SIZE)
        self._scan_page = min(self._scan_page, total_pages - 1)

        self.scan_page_label.configure(text=f"Sayfa {self._scan_page + 1} / {total_pages}  ({total} sonuç)")
        self.scan_prev_btn.configure(state="normal" if self._scan_page > 0 else "disabled")
        self.scan_next_btn.configure(state="normal" if (self._scan_page + 1) < total_pages else "disabled")

        if not filtered:
            ctk.CTkLabel(
                self.scan_results_frame,
                text="Arama filtresine uyan kayıt klasörü bulunamadı.",
                text_color=COLOR_MUTED,
            ).pack(pady=28)
            self._update_scan_selection_counts()
            return

        start = self._scan_page * SCAN_PAGE_SIZE
        displayed = filtered[start : start + SCAN_PAGE_SIZE]

        for cand in displayed:
            card = ctk.CTkFrame(
                self.scan_results_frame,
                fg_color=COLOR_CARD,
                border_width=1,
                border_color=COLOR_BORDER,
                corner_radius=8,
            )
            card.pack(fill="x", padx=4, pady=3)
            card.grid_columnconfigure(1, weight=1)
            self._scan_card_widgets[cand.path] = card

            var = self._scan_check_vars.setdefault(cand.path, tk.BooleanVar(value=False))
            cb_disabled = cand.already_added or cand.ignored
            ctk.CTkCheckBox(
                card,
                text="",
                width=24,
                variable=var,
                state="disabled" if cb_disabled else "normal",
                command=self._update_scan_selection_counts,
            ).grid(row=0, column=0, rowspan=2, padx=(10, 6), pady=8)

            # Flattened title + tags into one label to cut CTk Canvas count in half
            tags = [f"[{cand.category}]"]
            title_color = COLOR_MUTED if cb_disabled else COLOR_TEXT
            if cand.ignored:
                tags.append("✕ Yoksayıldı")
            elif cand.already_added:
                tags.append("✓ Zaten Listede")
            else:
                if cand.likely_online:
                    tags.append("☁ Sunucu / Online")
                if cand.is_large:
                    tags.append("⚠ Büyük Klasör")

            title_text = f"{cand.name}   {'  '.join(tags)}"
            ctk.CTkLabel(
                card,
                text=title_text,
                anchor="w",
                font=self._f14b,
                text_color=COLOR_AMBER if (not cb_disabled and (cand.likely_online or cand.is_large)) else title_color,
            ).grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=(7, 1))

            dt_str = datetime.fromtimestamp(cand.last_modified).strftime("%Y-%m-%d %H:%M") if cand.last_modified else "-"
            sub = f"{cand.path}\n{cand.file_count} dosya  •  {format_bytes(cand.total_bytes)}  •  Son değişiklik: {dt_str}"
            ctk.CTkLabel(
                card,
                text=sub,
                justify="left",
                anchor="w",
                font=self._f11,
                text_color=COLOR_MUTED,
            ).grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(0, 7))

            if cand.ignored:
                ctk.CTkButton(
                    card,
                    text="Geri Al",
                    width=74,
                    height=28,
                    fg_color=COLOR_PRIMARY,
                    hover_color=COLOR_PRIMARY_HOVER,
                    font=self._f12b,
                    command=lambda c=cand: self._unignore_scan_candidate(c),
                ).grid(row=0, column=2, rowspan=2, padx=(4, 4), pady=8)
            elif not cand.already_added:
                ctk.CTkButton(
                    card,
                    text="Yoksay",
                    width=70,
                    height=28,
                    fg_color=COLOR_AMBER,
                    hover_color=COLOR_AMBER_HOVER,
                    font=self._f12,
                    command=lambda c=cand: self._ignore_scan_candidate(c),
                ).grid(row=0, column=2, rowspan=2, padx=(4, 4), pady=8)

            ctk.CTkButton(
                card,
                text="Klasörü Aç",
                width=82,
                height=28,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda p=cand.path: _open_in_explorer(p),
            ).grid(row=0, column=3, rowspan=2, padx=(2, 10), pady=8)

        self._scroll_to_top(self.scan_results_frame)
        self._update_scan_selection_counts()

    def _select_all_visible_candidates(self) -> None:
        """Select every selectable candidate matching the active filter across pages."""
        for cand in self._get_filtered_scan_candidates():
            if not cand.already_added and not cand.ignored:
                var = self._scan_check_vars.setdefault(cand.path, tk.BooleanVar(value=False))
                var.set(True)
        self._update_scan_selection_counts()

    def _select_non_online_candidates(self) -> None:
        """Select only offline/single-player candidates matching the active filter across pages."""
        self._clear_scan_selection()
        for cand in self._get_filtered_scan_candidates():
            if not cand.already_added and not cand.ignored and not cand.likely_online and not cand.is_large:
                var = self._scan_check_vars.setdefault(cand.path, tk.BooleanVar(value=False))
                var.set(True)
        self._update_scan_selection_counts()

    def _select_online_only_candidates(self) -> None:
        """Select only server-side/online candidates matching the active filter across pages."""
        self._clear_scan_selection()
        for cand in self._get_filtered_scan_candidates():
            if not cand.already_added and not cand.ignored and cand.likely_online:
                var = self._scan_check_vars.setdefault(cand.path, tk.BooleanVar(value=False))
                var.set(True)
        self._update_scan_selection_counts()

    def _clear_scan_selection(self) -> None:
        for var in self._scan_check_vars.values():
            var.set(False)
        self._update_scan_selection_counts()

    def _ignore_scan_candidate(self, cand: ScanCandidate) -> None:
        norm = os.path.normcase(os.path.normpath(cand.path))
        existing_norms = {os.path.normcase(os.path.normpath(p)) for p in self.config.ignored_scan_paths}
        if norm not in existing_norms:
            self.config.ignored_scan_paths.append(os.path.normpath(cand.path))
            self.config_manager.save(self.config)
            self.logger.info("Oyun tarama dışı bırakıldı (yoksayıldı): %s (%s)", cand.name, cand.path)
        cand.ignored = True
        if cand.path in self._scan_check_vars:
            self._scan_check_vars[cand.path].set(False)

        # Fast path: remove just this single card instantly instead of rebuilding the whole page
        if not self.show_ignored_var.get():
            card = self._scan_card_widgets.pop(cand.path, None)
            if card is not None and card.winfo_exists():
                card.destroy()
            self._update_scan_counters_only()
            filtered = self._get_filtered_scan_candidates()
            total = len(filtered)
            total_pages = max(1, (total + SCAN_PAGE_SIZE - 1) // SCAN_PAGE_SIZE)
            self._scan_page = min(self._scan_page, total_pages - 1)
            self.scan_page_label.configure(text=f"Sayfa {self._scan_page + 1} / {total_pages}  ({total} sonuç)")
            if not self._scan_card_widgets:
                self._render_scan_results()
            return

        self._update_ignored_counter_and_render()

    def _unignore_scan_candidate(self, cand: ScanCandidate) -> None:
        target_norm = os.path.normcase(os.path.normpath(cand.path))
        self.config.ignored_scan_paths = [
            p for p in self.config.ignored_scan_paths
            if os.path.normcase(os.path.normpath(p)) != target_norm
        ]
        self.config_manager.save(self.config)
        self.logger.info("Oyun yoksayma listesinden çıkarıldı: %s", cand.name)
        cand.ignored = False
        self._update_ignored_counter_and_render()

    def _ignore_selected_scan_candidates(self) -> None:
        ignored_now = 0
        existing_norms = {os.path.normcase(os.path.normpath(p)) for p in self.config.ignored_scan_paths}
        for cand in self._scan_candidates:
            if cand.ignored or cand.already_added:
                continue
            var = self._scan_check_vars.get(cand.path)
            if var and var.get():
                norm = os.path.normcase(os.path.normpath(cand.path))
                if norm not in existing_norms:
                    self.config.ignored_scan_paths.append(os.path.normpath(cand.path))
                    existing_norms.add(norm)
                cand.ignored = True
                var.set(False)
                ignored_now += 1
        if ignored_now == 0:
            messagebox.showinfo(
                "Seçim Yapılmadı",
                "Yoksaymak istediğiniz oyunları seçin veya satırındaki 'Yoksay' butonuna tıklayın.",
                parent=self,
            )
            return
        self.config_manager.save(self.config)
        self.logger.info("%d oyun kalıcı olarak tarama dışı bırakıldı.", ignored_now)
        self._update_ignored_counter_and_render()

    def _update_ignored_counter_and_render(self) -> None:
        self._update_scan_counters_only()
        self._render_scan_results()

    def _unique_game_name(self, base_name: str, category: str = "") -> str:
        """Return a unique game name whose sanitized backup folder does not collide with existing games."""
        taken = {sanitize_folder_name(g.name).lower() for g in self.config.games}
        if sanitize_folder_name(base_name).lower() not in taken:
            return base_name
        if category:
            cat_short = category.split("(")[0].strip()
            with_cat = f"{base_name} ({cat_short})"
            if sanitize_folder_name(with_cat).lower() not in taken:
                return with_cat
        for idx in range(2, 100):
            cand_name = f"{base_name} ({idx})"
            if sanitize_folder_name(cand_name).lower() not in taken:
                return cand_name
        return f"{base_name}_{datetime.now().strftime('%H%M%S')}"

    def _add_selected_scan_candidates(self) -> None:
        added = 0
        for cand in self._scan_candidates:
            if cand.already_added or cand.ignored:
                continue
            var = self._scan_check_vars.get(cand.path)
            if var and var.get():
                unique_name = self._unique_game_name(cand.name, cand.category)
                self.config.games.append(
                    GameEntry(
                        name=unique_name,
                        source_paths=[cand.path],
                        enabled=True,
                        notes=f"Otomatik tarama ({cand.category})",
                    )
                )
                cand.already_added = True
                var.set(False)
                added += 1

        if added == 0:
            messagebox.showinfo(
                "Seçim Yapılmadı",
                "Lütfen eklemek istediğiniz en az bir oyun seçin.",
                parent=self,
            )
            return

        self.config_manager.save(self.config)
        self.logger.info("Otomatik taramadan %d oyun listeye eklendi.", added)
        self._update_ignored_counter_and_render()
        messagebox.showinfo(
            "Oyunlar Eklendi",
            f"{added} oyun yedekleme listesine eklendi.\n'Oyunlarım' sekmesinden hemen yedekleyebilirsiniz.",
            parent=self,
        )

    # --------------------------------------------------------- History View
    def _build_history_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 10))
        ctk.CTkLabel(
            header,
            text="Yedek Geçmişi & Tek Tıkla Geri Yükle",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        controls = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        controls.grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 12))

        ctk.CTkLabel(
            controls,
            text="Oyun Seçin:",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left", padx=(14, 8), pady=12)

        self.history_game_var = tk.StringVar(value="")
        self.history_game_menu = ctk.CTkOptionMenu(
            controls,
            variable=self.history_game_var,
            values=["(Oyun yok)"],
            width=280,
            height=34,
            command=lambda _v: self._render_history_versions(),
        )
        self.history_game_menu.pack(side="left", padx=4, pady=12)

        ctk.CTkButton(
            controls,
            text="Yenile",
            width=90,
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self._render_history_versions,
        ).pack(side="left", padx=8, pady=12)

        self.history_status_label = ctk.CTkLabel(
            controls,
            text="",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_AMBER,
        )
        self.history_status_label.pack(side="right", padx=14, pady=12)

        self.history_list_frame = ctk.CTkScrollableFrame(view, fg_color="transparent")
        self.history_list_frame.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 18))
        self.history_list_frame.grid_columnconfigure(0, weight=1)
        return view

    def _open_history_for_game(self, game_name: str) -> None:
        self._show_tab("history")
        if game_name in [g.name for g in self.config.games]:
            self.history_game_var.set(game_name)
            self._render_history_versions()

    def _refresh_history_selector(self) -> None:
        names = [g.name for g in self.config.games]
        if not names:
            self.history_game_menu.configure(values=["(Oyun yok)"])
            self.history_game_var.set("(Oyun yok)")
        else:
            self.history_game_menu.configure(values=names)
            if self.history_game_var.get() not in names:
                self.history_game_var.set(names[0])
        self._render_history_versions()

    def _render_history_versions(self) -> None:
        if not self._busy_restore:
            self.history_status_label.configure(text="")
        for w in self.history_list_frame.winfo_children():
            w.destroy()

        selected_name = self.history_game_var.get()
        game = next((g for g in self.config.games if g.name == selected_name), None)
        if not game:
            ctk.CTkLabel(
                self.history_list_frame,
                text="Görüntülenecek oyun bulunmuyor.",
                text_color=COLOR_MUTED,
            ).pack(pady=32)
            return

        engine = BackupEngine(self.config, self.state_store, logger=self.logger)
        versions = engine.list_versions(game)

        if not versions:
            ctk.CTkLabel(
                self.history_list_frame,
                text=f"'{game.name}' için henüz alınmış yedek bulunamadı.\n'Oyunlarım' sekmesinden yedek alabilirsiniz.",
                text_color=COLOR_MUTED,
                font=ctk.CTkFont(size=13),
            ).pack(pady=36)
            return

        for ver in versions:
            card = ctk.CTkFrame(
                self.history_list_frame,
                fg_color=COLOR_CARD,
                border_width=1,
                border_color=COLOR_BORDER,
                corner_radius=10,
            )
            card.pack(fill="x", padx=4, pady=5)
            card.grid_columnconfigure(1, weight=1)

            drv = Path(ver.target_root).anchor.rstrip("\\") or ver.target_root
            pill_color = COLOR_BLUE if drv.upper().startswith("C") else COLOR_PRIMARY
            ctk.CTkLabel(
                card,
                text=drv,
                width=46,
                height=32,
                corner_radius=6,
                fg_color=pill_color,
                text_color="#ffffff",
                font=self._f12b,
            ).grid(row=0, column=0, rowspan=2, padx=(14, 12), pady=12)

            short_hash = ver.content_hash[:10] if ver.content_hash else "—"
            ctk.CTkLabel(
                card,
                text=f"Sürüm: {ver.version_name}   •   {ver.file_count} dosya ({format_bytes(ver.total_bytes)})",
                anchor="w",
                font=self._f14b,
                text_color=COLOR_TEXT,
            ).grid(row=0, column=1, sticky="ew", pady=(10, 2))

            ctk.CTkLabel(
                card,
                text=f"Konum: {ver.version_path}   •   Özet: #{short_hash}",
                anchor="w",
                font=self._f11,
                text_color=COLOR_MUTED,
            ).grid(row=1, column=1, sticky="ew", pady=(0, 10))

            btns = ctk.CTkFrame(card, fg_color="transparent")
            btns.grid(row=0, column=2, rowspan=2, padx=12)

            ctk.CTkButton(
                btns,
                text="Klasörü Aç",
                width=88,
                height=30,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda p=ver.version_path: _open_in_explorer(p),
            ).pack(side="left", padx=4)

            ctk.CTkButton(
                btns,
                text="Geri Yükle",
                width=96,
                height=30,
                fg_color=COLOR_AMBER,
                hover_color=COLOR_AMBER_HOVER,
                font=self._f12b,
                command=lambda v=ver: self._restore_version_prompt(v),
            ).pack(side="left", padx=4)

    def _restore_version_prompt(self, version: VersionInfo) -> None:
        if self._busy_restore or self._busy_backup:
            messagebox.showinfo(
                "İşlem Sürüyor",
                "Başka bir yedekleme veya geri yükleme işlemi şu an devam ediyor.",
                parent=self,
            )
            return

        RestoreConfirmDialog(
            self,
            version,
            on_confirm=lambda clean: self._start_restore(version, clean_restore=clean),
        )

    def _start_restore(self, version: VersionInfo, *, clean_restore: bool = False) -> None:
        self._busy_restore = True
        self.history_status_label.configure(
            text=f"'{version.game_name}' geri yükleniyor, lütfen bekleyin...",
            text_color=COLOR_AMBER,
        )

        def _worker():
            engine = BackupEngine(self.config, self.state_store, logger=self.logger)
            res = engine.restore_version(
                version,
                create_safety_backup=True,
                clean_restore=clean_restore,
            )
            self._safe_ui(lambda: self._on_restore_finished(res))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_restore_finished(self, res: RestoreResult) -> None:
        self._busy_restore = False
        if res.success:
            self.history_status_label.configure(text="Geri yükleme tamamlandı.", text_color=COLOR_PRIMARY)
            messagebox.showinfo("Geri Yükleme Başarılı", res.message, parent=self)
        else:
            self.history_status_label.configure(text="Geri yükleme başarısız.", text_color=COLOR_DANGER)
            messagebox.showerror("Geri Yükleme Hatası", res.message, parent=self)

    # -------------------------------------------------------- Settings View
    def _build_settings_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            view,
            text="Ayarlar & Otomatik Başlangıç Zamanlayıcısı",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).grid(row=0, column=0, sticky="w", padx=24, pady=(20, 10))

        scroll = ctk.CTkScrollableFrame(view, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 16))
        scroll.grid_columnconfigure(0, weight=1)

        # Section 1: Windows Task Scheduler
        sched_card = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=12,
        )
        sched_card.pack(fill="x", padx=4, pady=(0, 12))

        ctk.CTkLabel(
            sched_card,
            text="Windows Otomatik Yedekleme (Görev Zamanlayıcı)",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            sched_card,
            text="PC açılıp oturum açıldıktan belirtilen dakika sonra arka planda penceresiz olarak çalışır.",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 10))

        self.sched_detail_label = ctk.CTkLabel(
            sched_card,
            text="Durum kontrol ediliyor...",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_MUTED,
        )
        self.sched_detail_label.pack(anchor="w", padx=16, pady=(0, 10))

        sched_row = ctk.CTkFrame(sched_card, fg_color="transparent")
        sched_row.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkLabel(
            sched_row,
            text="Açılıştan sonra gecikme (dakika):",
            font=ctk.CTkFont(size=13),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.delay_entry = ctk.CTkEntry(sched_row, width=70, height=32)
        self.delay_entry.pack(side="left", padx=(8, 16))

        ctk.CTkButton(
            sched_row,
            text="Görevi Kur / Güncelle",
            height=34,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=ctk.CTkFont(weight="bold"),
            command=self._install_scheduler_task,
        ).pack(side="left", padx=4)

        ctk.CTkButton(
            sched_row,
            text="Şimdi Test Et",
            height=34,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._run_scheduler_task_now,
        ).pack(side="left", padx=4)

        ctk.CTkButton(
            sched_row,
            text="Görevi Kaldır",
            height=34,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            command=self._uninstall_scheduler_task,
        ).pack(side="left", padx=4)

        # Section 2: Backup Targets (C: & D: + optional extra)
        targets_card = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=12,
        )
        targets_card.pack(fill="x", padx=4, pady=(0, 12))

        t_hdr = ctk.CTkFrame(targets_card, fg_color="transparent")
        t_hdr.pack(fill="x", padx=16, pady=(14, 6))
        ctk.CTkLabel(
            t_hdr,
            text="Yedekleme Hedef Klasörleri (Hem C: hem D:)",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        ctk.CTkButton(
            t_hdr,
            text="+ Hedef Ekle",
            width=110,
            height=30,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._add_target_row_via_dialog,
        ).pack(side="right")

        self.targets_container = ctk.CTkFrame(targets_card, fg_color="transparent")
        self.targets_container.pack(fill="x", padx=16, pady=(0, 14))

        # Section 3: Versioning, Excludes & Notifications
        gen_card = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=12,
        )
        gen_card.pack(fill="x", padx=4, pady=(0, 12))

        ctk.CTkLabel(
            gen_card,
            text="Versiyonlama, Filtre ve Bildirim Ayarları",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(14, 10))

        row1 = ctk.CTkFrame(gen_card, fg_color="transparent")
        row1.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(
            row1,
            text="Her oyun için tutulacak toplam yedek sayısı:",
            font=ctk.CTkFont(size=13),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.max_versions_entry = ctk.CTkEntry(row1, width=70, height=32)
        self.max_versions_entry.pack(side="left", padx=10)
        ctk.CTkLabel(
            row1,
            text="(Örn: 5 = 1 güncel + 4 eski yedek)",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(side="left")

        row2 = ctk.CTkFrame(gen_card, fg_color="transparent")
        row2.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(
            row2,
            text="Büyük klasör uyarı eşiği (MB):",
            font=ctk.CTkFont(size=13),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.size_warn_entry = ctk.CTkEntry(row2, width=90, height=32)
        self.size_warn_entry.pack(side="left", padx=10)

        row3 = ctk.CTkFrame(gen_card, fg_color="transparent")
        row3.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(
            row3,
            text="Minimum boş disk alanı güvenlik payı (MB):",
            font=ctk.CTkFont(size=13),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.min_free_entry = ctk.CTkEntry(row3, width=90, height=32)
        self.min_free_entry.pack(side="left", padx=10)
        ctk.CTkLabel(
            row3,
            text="(Diskte bundan az yer kalacaksa kopyalamayı durdurur)",
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(side="left")

        ctk.CTkLabel(
            gen_card,
            text="Genel hariç tutulan dosya/klasör desenleri (virgülle ayırın):",
            font=ctk.CTkFont(size=13),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(10, 4))
        self.global_excludes_entry = ctk.CTkEntry(gen_card, height=34)
        self.global_excludes_entry.pack(fill="x", padx=16, pady=(0, 10))

        self.notify_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            gen_card,
            text="Yedekleme sonrası Windows bildirimi göster",
            variable=self.notify_var,
            progress_color=COLOR_PRIMARY,
        ).pack(anchor="w", padx=16, pady=4)

        self.silent_unchanged_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            gen_card,
            text="Değişiklik bulunmadığında bildirim gösterme (sessiz kal)",
            variable=self.silent_unchanged_var,
            progress_color=COLOR_PRIMARY,
        ).pack(anchor="w", padx=16, pady=4)

        theme_row = ctk.CTkFrame(gen_card, fg_color="transparent")
        theme_row.pack(fill="x", padx=16, pady=(10, 14))
        ctk.CTkLabel(
            theme_row,
            text="Görünüm Teması:",
            font=ctk.CTkFont(size=13),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.theme_var = tk.StringVar(value="dark")
        ctk.CTkOptionMenu(
            theme_row,
            variable=self.theme_var,
            values=["dark", "light", "system"],
            width=120,
            command=lambda m: ctk.set_appearance_mode(m),
        ).pack(side="left", padx=10)

        # Section 4: Ignored / Excluded Games from Auto-Scan
        ignored_card = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=12,
        )
        ignored_card.pack(fill="x", padx=4, pady=(0, 12))

        ig_hdr = ctk.CTkFrame(ignored_card, fg_color="transparent")
        ig_hdr.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            ig_hdr,
            text="Tarama Dışı Bırakılan (Yoksayılan) Oyunlar",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        ctk.CTkButton(
            ig_hdr,
            text="+ Klasör Hariç Tut",
            width=126,
            height=30,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            command=self._add_ignored_folder_via_dialog,
        ).pack(side="right")

        ctk.CTkLabel(
            ignored_card,
            text=(
                "Apex Legends gibi sunucu taraflı veya yedeklemek istemediğin oyunları "
                "'Otomatik Tara' sekmesindeki 'Yoksay' butonuyla buraya ekleyebilirsin."
            ),
            font=ctk.CTkFont(size=12),
            text_color=COLOR_MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 8))

        self.ignored_container = ctk.CTkFrame(ignored_card, fg_color="transparent")
        self.ignored_container.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkButton(
            scroll,
            text="Ayarları Kaydet",
            height=40,
            width=180,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=ctk.CTkFont(size=14, weight="bold"),
            command=self._save_settings,
        ).pack(anchor="e", padx=6, pady=(4, 16))
        return view

    def _populate_settings_form(self) -> None:
        self.delay_entry.delete(0, "end")
        self.delay_entry.insert(0, str(self.config.startup_delay_minutes))

        self.max_versions_entry.delete(0, "end")
        self.max_versions_entry.insert(0, str(self.config.max_versions))

        self.size_warn_entry.delete(0, "end")
        self.size_warn_entry.insert(0, str(self.config.size_warning_mb))

        self.min_free_entry.delete(0, "end")
        self.min_free_entry.insert(0, str(self.config.min_free_space_mb))

        self.global_excludes_entry.delete(0, "end")
        self.global_excludes_entry.insert(0, ", ".join(self.config.global_exclude_patterns))

        self.notify_var.set(self.config.show_notifications)
        self.silent_unchanged_var.set(self.config.silent_when_unchanged)
        self.theme_var.set(self.config.appearance_mode)

        self._render_target_rows(self.config.backup_targets)
        self._render_ignored_rows()

    def _render_ignored_rows(self) -> None:
        for w in self.ignored_container.winfo_children():
            w.destroy()
        if not self.config.ignored_scan_paths:
            ctk.CTkLabel(
                self.ignored_container,
                text="Henüz tarama dışı bırakılmış oyun klasörü yok.",
                font=ctk.CTkFont(size=12),
                text_color=COLOR_MUTED,
            ).pack(anchor="w", pady=4)
            return

        for path_str in self.config.ignored_scan_paths:
            row = ctk.CTkFrame(self.ignored_container, fg_color=COLOR_CARD_ALT, corner_radius=6)
            row.pack(fill="x", pady=3)
            ctk.CTkLabel(
                row,
                text=path_str,
                anchor="w",
                font=ctk.CTkFont(size=12),
                text_color=COLOR_TEXT,
            ).pack(side="left", fill="x", expand=True, padx=10, pady=6)
            ctk.CTkButton(
                row,
                text="Listeden Çıkar",
                width=102,
                height=26,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=ctk.CTkFont(size=11),
                command=lambda p=path_str: self._remove_ignored_path(p),
            ).pack(side="right", padx=6, pady=4)

    def _add_ignored_folder_via_dialog(self) -> None:
        chosen = filedialog.askdirectory(parent=self, title="Tarama Dışı Bırakılacak Oyun Klasörünü Seçin")
        if not chosen:
            return
        norm = os.path.normcase(os.path.normpath(chosen))
        existing_norms = {os.path.normcase(os.path.normpath(p)) for p in self.config.ignored_scan_paths}
        if norm not in existing_norms:
            self.config.ignored_scan_paths.append(os.path.normpath(chosen))
            self.config_manager.save(self.config)
            self._render_ignored_rows()

    def _remove_ignored_path(self, path_str: str) -> None:
        target_norm = os.path.normcase(os.path.normpath(path_str))
        self.config.ignored_scan_paths = [
            p for p in self.config.ignored_scan_paths
            if os.path.normcase(os.path.normpath(p)) != target_norm
        ]
        self.config_manager.save(self.config)
        self._render_ignored_rows()

    def _render_target_rows(self, targets: list[str]) -> None:
        for w in self.targets_container.winfo_children():
            w.destroy()
        self._target_entries = []

        for idx, target in enumerate(targets):
            row = ctk.CTkFrame(self.targets_container, fg_color="transparent")
            row.pack(fill="x", pady=4)
            entry = ctk.CTkEntry(row, height=34)
            entry.insert(0, target)
            entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
            self._target_entries.append(entry)

            ctk.CTkButton(
                row,
                text="Gözat...",
                width=80,
                height=34,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                command=lambda e=entry: self._browse_target_into(e),
            ).pack(side="left", padx=3)

            ctk.CTkButton(
                row,
                text="Aç",
                width=46,
                height=34,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                command=lambda e=entry: _open_in_explorer(e.get()),
            ).pack(side="left", padx=3)

            if len(targets) > 1:
                ctk.CTkButton(
                    row,
                    text="Kaldır",
                    width=64,
                    height=34,
                    fg_color=COLOR_DANGER,
                    hover_color=COLOR_DANGER_HOVER,
                    command=lambda i=idx: self._remove_target_row(i),
                ).pack(side="left", padx=(3, 0))

    def _browse_target_into(self, entry: ctk.CTkEntry) -> None:
        chosen = filedialog.askdirectory(parent=self, title="Yedekleme Hedef Klasörünü Seçin")
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, os.path.normpath(chosen))

    def _add_target_row_via_dialog(self) -> None:
        current = [e.get().strip() for e in self._target_entries if e.get().strip()]
        chosen = filedialog.askdirectory(parent=self, title="Yeni Yedekleme Hedef Klasörü Seçin")
        if chosen:
            norm = os.path.normpath(chosen)
            if norm not in current:
                current.append(norm)
            self._render_target_rows(current)

    def _remove_target_row(self, index: int) -> None:
        current = [e.get().strip() for e in self._target_entries]
        if 0 <= index < len(current) and len(current) > 1:
            del current[index]
            self._render_target_rows(current)

    def _save_settings(self) -> None:
        raw_targets = [os.path.normpath(e.get().strip()) for e in self._target_entries if e.get().strip()]
        targets: list[str] = []
        seen_t: set[str] = set()
        for t in raw_targets:
            key = os.path.normcase(t)
            if key not in seen_t:
                seen_t.add(key)
                targets.append(t)

        if not targets:
            messagebox.showwarning("Geçersiz Ayar", "En az bir yedekleme hedef klasörü olmalıdır.", parent=self)
            return

        # Ensure no backup target overlaps any configured game save source path
        for t in targets:
            for g in self.config.games:
                for sp in g.source_paths:
                    if paths_overlap(sp, t):
                        messagebox.showwarning(
                            "Geçersiz Hedef Klasörü",
                            f"Hedef klasör '{g.name}' oyununun kaynak klasörüyle iç içe olamaz:\n{t}\n↔ {sp}",
                            parent=self,
                        )
                        return

        try:
            total_versions = max(1, int(self.max_versions_entry.get().strip()))
            keep_old = total_versions - 1
            delay_min = max(1, int(self.delay_entry.get().strip()))
            size_warn = max(1, int(self.size_warn_entry.get().strip()))
            min_free = max(0, int(self.min_free_entry.get().strip()))
        except ValueError:
            messagebox.showwarning(
                "Geçersiz Sayı",
                "Toplam yedek sayısı, gecikme dakikası, boyut eşiği ve disk alanı tam sayı olmalıdır.",
                parent=self,
            )
            return

        excludes = [p.strip() for p in self.global_excludes_entry.get().split(",") if p.strip()]

        self.config.backup_targets = targets
        self.config.keep_old_versions = keep_old
        self.config.startup_delay_minutes = delay_min
        self.config.size_warning_mb = size_warn
        self.config.min_free_space_mb = min_free
        self.config.global_exclude_patterns = excludes
        self.config.show_notifications = self.notify_var.get()
        self.config.silent_when_unchanged = self.silent_unchanged_var.get()
        self.config.appearance_mode = self.theme_var.get()
        self.config_manager.save(self.config)
        self.logger.info("Ayarlar kaydedildi.")

        # Automatically sync Windows Scheduled Task delay if already installed
        extra_msg = ""
        if self._task_status.installed and self._task_status.delay_minutes != delay_min:
            ok_sched, sched_msg = install_task(delay_minutes=delay_min)
            if ok_sched:
                extra_msg = f"\n\nZamanlanmış görev gecikmesi de {delay_min} dakika olarak güncellendi."
                self._refresh_task_status_async()
            else:
                extra_msg = f"\n\nNot: Zamanlanmış görev güncellenemedi: {sched_msg}"

        messagebox.showinfo("Kaydedildi", "Ayarlar başarıyla kaydedildi." + extra_msg, parent=self)
        self._refresh_games_view()

    def _refresh_task_status_async(self) -> None:
        def _worker():
            st = get_task_status()
            self._safe_ui(lambda: self._apply_task_status(st))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_task_status(self, st: TaskStatus) -> None:
        self._task_status = st
        self._update_scheduler_badges()

    def _update_scheduler_badges(self) -> None:
        st = self._task_status
        if st.installed and st.enabled:
            delay_txt = f"{st.delay_minutes} dk" if st.delay_minutes else f"{self.config.startup_delay_minutes} dk"
            self.sidebar_task_label.configure(text=f"Aktif (Açılıştan {delay_txt} sonra)", text_color=COLOR_PRIMARY)
            self.kpi_sched_val.configure(text=f"Aktif ({delay_txt})", text_color=COLOR_PRIMARY)
            last_txt = f"Son: {st.last_run_time}" if st.last_run_time else "Bir sonraki açılışta çalışacak"
            self.kpi_sched_sub.configure(text=last_txt)
            self.sched_detail_label.configure(
                text=f"Durum: AKTİF — PC açıldıktan {delay_txt} sonra çalışır ({last_txt})",
                text_color=COLOR_PRIMARY,
            )
        else:
            self.sidebar_task_label.configure(text="Kurulu Değil", text_color=COLOR_AMBER)
            self.kpi_sched_val.configure(text="Kurulu Değil", text_color=COLOR_AMBER)
            self.kpi_sched_sub.configure(text="Ayarlar sekmesinden aktifleştirin")
            self.sched_detail_label.configure(
                text="Durum: KURULU DEĞİL — Otomatik yedekleme için 'Görevi Kur / Güncelle' butonuna tıklayın.",
                text_color=COLOR_AMBER,
            )

    def _install_scheduler_task(self) -> None:
        try:
            delay = max(1, int(self.delay_entry.get().strip()))
        except ValueError:
            messagebox.showwarning("Geçersiz Değer", "Gecikme süresi pozitif tam sayı olmalıdır.", parent=self)
            return

        self.config.startup_delay_minutes = delay
        self.config_manager.save(self.config)
        ok, msg = install_task(delay_minutes=delay)
        if ok:
            self.logger.info(msg)
            messagebox.showinfo("Görev Kuruldu", msg, parent=self)
        else:
            self.logger.error(msg)
            messagebox.showerror("Görev Hatası", msg, parent=self)
        self._refresh_task_status_async()

    def _uninstall_scheduler_task(self) -> None:
        ok, msg = uninstall_task()
        if ok:
            self.logger.info(msg)
            messagebox.showinfo("Görev Kaldırıldı", msg, parent=self)
        else:
            messagebox.showwarning("Bilgi", msg, parent=self)
        self._refresh_task_status_async()

    def _run_scheduler_task_now(self) -> None:
        ok, msg = run_task_now()
        if ok:
            messagebox.showinfo("Test Başlatıldı", msg, parent=self)
        else:
            messagebox.showerror("Hata", msg, parent=self)
        self._refresh_task_status_async()

    # ------------------------------------------------------------ Logs View
    def _build_logs_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 10))
        ctk.CTkLabel(
            header,
            text="İşlem Kayıtları (Loglar)",
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        ctk.CTkButton(
            header,
            text="Temizle",
            width=84,
            height=32,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            command=self._clear_logs,
        ).pack(side="right", padx=(6, 0))
        ctk.CTkButton(
            header,
            text="Klasörü Aç",
            width=96,
            height=32,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=lambda: _open_in_explorer(str(self.config_manager.data_dir)),
        ).pack(side="right", padx=6)
        ctk.CTkButton(
            header,
            text="Yenile",
            width=80,
            height=32,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._refresh_logs_view,
        ).pack(side="right")

        self.logs_textbox = ctk.CTkTextbox(
            view,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        self.logs_textbox.grid(row=1, column=0, sticky="nsew", padx=24, pady=(0, 20))
        return view

    def _refresh_logs_view(self) -> None:
        log_path = self.config_manager.data_dir / "saveguard.log"
        self.logs_textbox.configure(state="normal")
        self.logs_textbox.delete("1.0", "end")
        if log_path.exists():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                tail = "\n".join(lines[-400:])
                self.logs_textbox.insert("1.0", tail or "Henüz kayıt bulunmuyor.")
                self.logs_textbox.see("end")
            except OSError as exc:
                self.logs_textbox.insert("1.0", f"Log okunamadı: {exc}")
        else:
            self.logs_textbox.insert("1.0", "Henüz kayıt bulunmuyor.")
        self.logs_textbox.configure(state="disabled")

    def _clear_logs(self) -> None:
        log_path = self.config_manager.data_dir / "saveguard.log"
        try:
            clear_log_file(self.logger, log_path)
        except OSError:
            pass
        self._refresh_logs_view()


def launch_gui(data_dir: Path | None = None) -> None:
    app = SaveGuardApp(data_dir=data_dir)
    app.mainloop()
