"""Modern CustomTkinter desktop GUI for SaveGuard (English default, Turkish supported)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import queue
import shutil
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Callable

import customtkinter as ctk

from . import __app_name__, __version__
from .backup_engine import BackupEngine, paths_overlap, resolve_restore_mappings
from .config import (
    BackupLockError,
    ConfigManager,
    StateStore,
    clear_log_file,
    export_portable_profile,
    format_bytes,
    import_portable_profile,
    sanitize_folder_name,
    setup_logger,
)
from .hasher import scan_sources
from .i18n import (
    SUPPORTED_LANGUAGES,
    language_code_to_label,
    language_label_to_code,
    localize_category,
    set_language,
    t,
)
from .models import AppConfig, GameEntry, RestoreResult, ScanCandidate, VersionInfo
from .notifier import show_windows_toast
from .scanner import scan_for_game_saves
from .scheduler import (
    TaskHealth,
    TaskStatus,
    compute_stale_backup_hours,
    evaluate_task_health,
    get_task_status,
    install_task,
    run_task_now,
    uninstall_task,
    update_launcher_language,
)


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

SCAN_PAGE_SIZE = 20
GAMES_PAGE_SIZE = 25

# Canonical scanner categories -> translation keys
_CATEGORY_KEYS: list[tuple[str, str]] = [
    ("ALL", "cat_all"),
    ("Known Game", "cat_known"),
    ("My Games", "cat_my_games"),
    ("Saved Games", "cat_saved_games"),
    ("Documents", "cat_documents"),
    ("Unreal Engine", "cat_unreal"),
    ("Unity / LocalLow", "cat_unity"),
    ("Steam", "cat_steam"),
]


def _open_in_explorer(path_str: str) -> None:
    p = Path(os.path.expandvars(os.path.expanduser(path_str)))
    target = p if p.exists() else p.parent
    if not target.exists():
        messagebox.showwarning(
            t("folder_not_found_title"),
            t("folder_not_found_body", path=path_str),
        )
        return
    try:
        os.startfile(str(target))
    except OSError as exc:
        messagebox.showerror(t("msg_error"), t("folder_open_error", err=exc))


def _drive_free_bytes(target_root: str) -> tuple[bool, int | None]:
    p = Path(target_root)
    anchor = Path(p.anchor) if p.anchor else p
    if not anchor.exists():
        return False, None
    try:
        usage = shutil.disk_usage(str(anchor))
        return True, int(usage.free)
    except OSError:
        return True, None


def _short_iso(iso_str: str | None) -> str:
    if not iso_str:
        return t("never_backed_up")
    return iso_str.replace("T", " ")[:16]


class FastScrollableFrame(ctk.CTkScrollableFrame):
    """CTkScrollableFrame with native-speed DPI-aware Windows mousewheel & touchpad scrolling."""

    def __init__(self, master, *, pixels_per_notch: float = 120.0, **kwargs) -> None:
        self._alive = True
        self._pixels_per_notch = pixels_per_notch
        super().__init__(master, **kwargs)

    def destroy(self) -> None:
        self._alive = False
        super().destroy()

    def refresh_scrollregion(self) -> None:
        """Recalculate canvas scrollregion after pooled cards are packed/hidden."""
        if not self._alive:
            return
        try:
            self.update_idletasks()
            bbox = self._parent_canvas.bbox("all")
            if bbox:
                self._parent_canvas.configure(scrollregion=bbox)
        except (tk.TclError, RuntimeError):
            pass

    def _mouse_wheel_all(self, event) -> None:
        if not self._alive or isinstance(event.widget, str):
            return
        try:
            if not self.winfo_exists() or not self.winfo_ismapped():
                return
            if not self._check_if_valid_scroll(event.widget):
                return
        except (tk.TclError, AttributeError):
            return

        if os.name == "nt":
            delta = getattr(event, "delta", 0)
            if not delta:
                return
            scale = self._get_widget_scaling()
            raw_px = -(delta / 120.0) * self._pixels_per_notch * scale
            units = int(round(raw_px))
            if units == 0:
                units = -1 if delta > 0 else 1
            if self._shift_pressed:
                if self._parent_canvas.xview() != (0.0, 1.0):
                    self._parent_canvas.xview("scroll", units, "units")
            else:
                if self._parent_canvas.yview() != (0.0, 1.0):
                    self._parent_canvas.yview("scroll", units, "units")
        else:
            super()._mouse_wheel_all(event)


@dataclass
class _GameCardSlot:
    """Reusable widget slot in `My Games` avoiding widget destroy/create overhead on page flips."""

    frame: ctk.CTkFrame
    select_var: tk.BooleanVar
    select_cb: ctk.CTkCheckBox
    switch_var: tk.BooleanVar
    switch: ctk.CTkSwitch
    name_lbl: ctk.CTkLabel
    badge_lbl: ctk.CTkLabel
    sub_lbl: ctk.CTkLabel
    game: GameEntry | None = None
    updating: bool = False


@dataclass
class _ScanCardSlot:
    """Reusable widget slot in `Auto-Scan` avoiding widget destroy/create overhead on page flips."""

    frame: ctk.CTkFrame
    check_var: tk.BooleanVar
    checkbox: ctk.CTkCheckBox
    title_lbl: ctk.CTkLabel
    sub_lbl: ctk.CTkLabel
    action_btn: ctk.CTkButton
    cand: ScanCandidate | None = None
    action_visible: bool = True
    updating: bool = False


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
        self._size_calc_gen: int = 0

        self.title(t("dialog_edit_game") if game else t("dialog_add_game"))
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

        title_text = t("dialog_edit_game_hdr") if self.editing_game else t("dialog_add_game_hdr")
        ctk.CTkLabel(
            container,
            text=title_text,
            font=ctk.CTkFont(size=20, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 12))

        ctk.CTkLabel(
            container,
            text=t("lbl_game_name"),
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w")
        self.name_entry = ctk.CTkEntry(
            container,
            placeholder_text=t("ph_game_name"),
            height=36,
        )
        self.name_entry.pack(fill="x", pady=(4, 12))
        if self.editing_game:
            self.name_entry.insert(0, self.editing_game.name)

        path_hdr = ctk.CTkFrame(container, fg_color="transparent")
        path_hdr.pack(fill="x", pady=(0, 6))
        ctk.CTkLabel(
            path_hdr,
            text=t("lbl_source_paths"),
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        ctk.CTkButton(
            path_hdr,
            text=t("btn_pick_file"),
            width=96,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self._add_file,
        ).pack(side="right", padx=(6, 0))
        ctk.CTkButton(
            path_hdr,
            text=t("btn_pick_folder"),
            width=108,
            height=28,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._add_folder,
        ).pack(side="right")

        self.paths_frame = FastScrollableFrame(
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
            font=self.parent_app._f12,
            text_color=COLOR_MUTED,
        )
        self.size_info_label.pack(anchor="w", pady=(0, 10))

        ctk.CTkLabel(
            container,
            text=t("lbl_game_excludes"),
            font=self.parent_app._f12b,
            text_color=COLOR_TEXT,
        ).pack(anchor="w")
        self.exclude_entry = ctk.CTkEntry(
            container,
            placeholder_text=t("ph_game_excludes"),
            height=34,
        )
        self.exclude_entry.pack(fill="x", pady=(4, 10))
        if self.editing_game and self.editing_game.exclude_patterns:
            self.exclude_entry.insert(0, ", ".join(self.editing_game.exclude_patterns))

        ctk.CTkLabel(
            container,
            text=t("lbl_notes"),
            font=self.parent_app._f12b,
            text_color=COLOR_TEXT,
        ).pack(anchor="w")
        self.notes_entry = ctk.CTkEntry(
            container,
            placeholder_text=t("ph_notes"),
            height=34,
        )
        self.notes_entry.pack(fill="x", pady=(4, 16))
        if self.editing_game and self.editing_game.notes:
            self.notes_entry.insert(0, self.editing_game.notes)

        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")
        ctk.CTkButton(
            footer,
            text=t("btn_cancel"),
            width=100,
            height=36,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            footer,
            text=t("btn_save"),
            width=120,
            height=36,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self.parent_app._f12b,
            command=self._save,
        ).pack(side="right")

    def _add_folder(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self,
            title=t("dialog_pick_folder_title"),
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
            title=t("dialog_pick_file_title"),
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
                text=t("empty_paths_hint"),
                text_color=COLOR_MUTED,
                font=self.parent_app._f12,
            ).pack(pady=24)
            self.size_info_label.configure(text="", text_color=COLOR_MUTED)
            return

        for p in self.source_paths:
            row = ctk.CTkFrame(self.paths_frame, fg_color=COLOR_CARD_ALT, corner_radius=6)
            row.pack(fill="x", padx=4, pady=3)
            exists = Path(os.path.expandvars(os.path.expanduser(p))).exists()
            badge = t("badge_ok") if exists else t("badge_missing")
            badge_color = COLOR_PRIMARY if exists else COLOR_DANGER
            ctk.CTkLabel(
                row,
                text=badge,
                width=40,
                font=self.parent_app._f11b,
                text_color=badge_color,
            ).pack(side="left", padx=(8, 4), pady=6)
            ctk.CTkLabel(
                row,
                text=p,
                anchor="w",
                font=self.parent_app._f12,
                text_color=COLOR_TEXT,
            ).pack(side="left", fill="x", expand=True, padx=4, pady=6)
            ctk.CTkButton(
                row,
                text=t("btn_remove"),
                width=68,
                height=26,
                fg_color=COLOR_DANGER,
                hover_color=COLOR_DANGER_HOVER,
                command=lambda target=p: self._remove_path(target),
            ).pack(side="right", padx=6, pady=4)

        paths_copy = list(self.source_paths)
        excludes_copy = list(self.parent_app.config.global_exclude_patterns)
        self._size_calc_gen += 1
        req_gen = self._size_calc_gen
        self.size_info_label.configure(text=t("lbl_calculating_size"), text_color=COLOR_MUTED)

        def _calc():
            try:
                snap = scan_sources(
                    paths_copy,
                    excludes_copy,
                    retry_delay=0.0,
                    compute_hash=False,
                )
                total_mb = snap.total_bytes / (1024 * 1024)
                txt = t("lbl_size_total", files=snap.file_count, size=format_bytes(snap.total_bytes))
                color = COLOR_MUTED
                if total_mb >= self.size_warning_mb:
                    txt += t("lbl_size_warning", limit=self.size_warning_mb)
                    color = COLOR_AMBER
                self.parent_app._safe_ui(
                    lambda g=req_gen, t_txt=txt, c=color: self._safe_set_size_label(g, t_txt, c)
                )
            except Exception:
                self.parent_app._safe_ui(lambda g=req_gen: self._safe_set_size_label(g, "", COLOR_MUTED))

        threading.Thread(target=_calc, daemon=True).start()

    def _safe_set_size_label(self, req_gen: int, text: str, color) -> None:
        if req_gen != self._size_calc_gen:
            return
        try:
            if self.winfo_exists():
                self.size_info_label.configure(text=text, text_color=color)
        except (tk.TclError, RuntimeError):
            pass

    def _save(self) -> None:
        name = self.name_entry.get().strip()
        if not name:
            messagebox.showwarning(t("msg_missing_info"), t("warn_enter_name"), parent=self)
            return
        if not self.source_paths:
            messagebox.showwarning(t("msg_missing_info"), t("warn_pick_source"), parent=self)
            return

        candidate_safe = sanitize_folder_name(name).lower()
        editing_id = self.editing_game.id if self.editing_game else None
        for other in self.parent_app.config.games:
            if other.id != editing_id and sanitize_folder_name(other.name).lower() == candidate_safe:
                messagebox.showwarning(
                    t("warn_name_collision_title"),
                    t("warn_name_collision_body", other=other.name),
                    parent=self,
                )
                return

        for sp in self.source_paths:
            for tgt in self.parent_app.config.backup_targets:
                if paths_overlap(sp, tgt):
                    messagebox.showwarning(
                        t("warn_nested_folder_title"),
                        t("warn_nested_folder_body", src=sp, tgt=tgt),
                        parent=self,
                    )
                    return

        excludes = [p.strip() for p in self.exclude_entry.get().split(",") if p.strip()]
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


class RemoveGameDialog(ctk.CTkToplevel):
    """Modal offering one-click 'Remove Only' vs 'Remove & Ignore in Auto-Scan'."""

    def __init__(
        self,
        parent: "SaveGuardApp",
        games: list[GameEntry],
        on_confirm: Callable[[bool], None],
    ) -> None:
        super().__init__(parent)
        self.on_confirm = on_confirm

        self.title(t("delete_game_title"))
        self.geometry("540x240")
        self.minsize(480, 220)
        self.configure(fg_color=COLOR_BG)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        hdr_text = (
            t("remove_dialog_hdr", name=games[0].name)
            if len(games) == 1
            else t("remove_dialog_bulk_hdr", count=len(games))
        )
        ctk.CTkLabel(
            container,
            text=hdr_text,
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 8))

        ctk.CTkLabel(
            container,
            text=t("remove_dialog_info"),
            justify="left",
            anchor="w",
            wraplength=490,
            font=parent._f12,
            text_color=COLOR_MUTED,
        ).pack(fill="x", pady=(0, 18))

        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")

        ctk.CTkButton(
            footer,
            text=t("btn_cancel"),
            width=96,
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            footer,
            text=t("btn_remove_and_ignore"),
            width=152,
            height=34,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=parent._f12b,
            command=lambda: self._finish(also_ignore=True),
        ).pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            footer,
            text=t("btn_remove_only"),
            width=124,
            height=34,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            font=parent._f12b,
            command=lambda: self._finish(also_ignore=False),
        ).pack(side="right")

    def _finish(self, also_ignore: bool) -> None:
        self.destroy()
        self.on_confirm(also_ignore)


class VersionNoteDialog(ctk.CTkToplevel):
    """Modal for editing a backup version's milestone note and pin lock."""

    def __init__(
        self,
        parent: "SaveGuardApp",
        version: VersionInfo,
        on_save: Callable[[bool, str], None],
    ) -> None:
        super().__init__(parent)
        self.version = version
        self.on_save = on_save
        self.pin_var = tk.BooleanVar(value=version.pinned)

        self.title(t("note_dialog_title"))
        self.geometry("540x250")
        self.minsize(480, 230)
        self.configure(fg_color=COLOR_BG)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(
            container,
            text=t("note_dialog_hdr", game=version.game_name, ver=version.version_name),
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 10))

        ctk.CTkLabel(
            container,
            text=t("lbl_version_note"),
            font=parent._f12b,
            text_color=COLOR_TEXT,
        ).pack(anchor="w")

        self.note_entry = ctk.CTkEntry(
            container,
            placeholder_text=t("ph_version_note"),
            height=36,
        )
        self.note_entry.pack(fill="x", pady=(4, 12))
        if version.note:
            self.note_entry.insert(0, version.note)
        self.note_entry.bind("<Return>", lambda _e: self._submit())

        ctk.CTkCheckBox(
            container,
            text=t("cb_pin_this_version"),
            variable=self.pin_var,
            font=parent._f12,
        ).pack(anchor="w", pady=(0, 14))

        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")
        ctk.CTkButton(
            footer,
            text=t("btn_cancel"),
            width=96,
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            footer,
            text=t("btn_save"),
            width=116,
            height=34,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=parent._f12b,
            command=self._submit,
        ).pack(side="right")

        self.after(50, self.note_entry.focus_set)

    def _submit(self) -> None:
        note = self.note_entry.get().strip()
        pinned = bool(self.pin_var.get())
        self.destroy()
        self.on_save(pinned, note)


class DeleteVersionDialog(ctk.CTkToplevel):
    """Confirmation modal to delete a backup version from one target or all target drives."""

    def __init__(
        self,
        parent: "SaveGuardApp",
        version: VersionInfo,
        *,
        has_sibling: bool,
        on_confirm: Callable[[bool], None],
    ) -> None:
        super().__init__(parent)
        self.on_confirm = on_confirm

        self.title(t("delete_ver_title"))
        self.geometry("560x245")
        self.minsize(490, 225)
        self.configure(fg_color=COLOR_BG)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(
            container,
            text=t("delete_ver_hdr", ver=version.version_name),
            font=ctk.CTkFont(size=17, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 8))

        ctk.CTkLabel(
            container,
            text=t("delete_ver_body", game=version.game_name, path=version.version_path),
            justify="left",
            anchor="w",
            wraplength=510,
            font=parent._f12,
            text_color=COLOR_MUTED,
        ).pack(fill="x", pady=(0, 16))

        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")
        ctk.CTkButton(
            footer,
            text=t("btn_cancel"),
            width=92,
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))

        if has_sibling:
            ctk.CTkButton(
                footer,
                text=t("btn_delete_all_drives"),
                width=155,
                height=34,
                fg_color=COLOR_DANGER,
                hover_color=COLOR_DANGER_HOVER,
                font=parent._f12b,
                command=lambda: self._finish(sync_all=True),
            ).pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            footer,
            text=t("btn_delete_this_copy"),
            width=155,
            height=34,
            fg_color=COLOR_AMBER if has_sibling else COLOR_DANGER,
            hover_color=COLOR_AMBER_HOVER if has_sibling else COLOR_DANGER_HOVER,
            font=parent._f12b,
            command=lambda: self._finish(sync_all=False),
        ).pack(side="right")

    def _finish(self, sync_all: bool) -> None:
        self.destroy()
        self.on_confirm(sync_all)


class RestoreConfirmDialog(ctk.CTkToplevel):
    """Confirmation modal allowing overwrite vs clean restore and portable cross-PC path adaptation."""

    def __init__(
        self,
        parent: "SaveGuardApp",
        version: VersionInfo,
        on_confirm: Callable[[bool, bool], None],
    ) -> None:
        super().__init__(parent)
        self.version = version
        self.on_confirm = on_confirm
        self.mode_var = tk.StringVar(value="merge")
        self.adapt_var = tk.BooleanVar(value=True)

        self.title(t("restore_dialog_title"))
        self.geometry("630x445")
        self.minsize(560, 400)
        self.configure(fg_color=COLOR_BG)
        self.transient(parent)
        self.grab_set()

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        ctk.CTkLabel(
            container,
            text=t("restore_dialog_hdr", game=version.game_name),
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", pady=(0, 8))

        self.info_label = ctk.CTkLabel(
            container,
            text="",
            justify="left",
            anchor="w",
            wraplength=580,
            font=parent._f12,
            text_color=COLOR_MUTED,
        )
        self.info_label.pack(fill="x", pady=(0, 8))

        ctk.CTkCheckBox(
            container,
            text=t("cb_adapt_restore_paths"),
            variable=self.adapt_var,
            font=parent._f12,
            command=self._refresh_target_preview,
        ).pack(anchor="w", pady=(0, 10))

        self._refresh_target_preview()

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
            text=t("restore_method_hdr"),
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=14, pady=(10, 6))

        ctk.CTkRadioButton(
            mode_card,
            text=t("restore_mode_merge"),
            variable=self.mode_var,
            value="merge",
            font=parent._f12,
        ).pack(anchor="w", padx=14, pady=4)

        ctk.CTkRadioButton(
            mode_card,
            text=t("restore_mode_clean"),
            variable=self.mode_var,
            value="clean",
            font=parent._f12,
        ).pack(anchor="w", padx=14, pady=(4, 12))

        ctk.CTkLabel(
            container,
            text=t("restore_safety_note"),
            justify="left",
            anchor="w",
            wraplength=580,
            font=parent._f11,
            text_color=COLOR_PRIMARY,
        ).pack(fill="x", pady=(0, 16))

        footer = ctk.CTkFrame(container, fg_color="transparent")
        footer.pack(fill="x", side="bottom")
        ctk.CTkButton(
            footer,
            text=t("btn_cancel"),
            width=96,
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=self.destroy,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            footer,
            text=t("btn_start_restore"),
            width=165,
            height=34,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=parent._f12b,
            command=self._confirm,
        ).pack(side="right")

    def _refresh_target_preview(self) -> None:
        resolved = resolve_restore_mappings(self.version, adapt_paths=bool(self.adapt_var.get()))
        lines: list[str] = []
        for _, target_path, was_adapted in resolved:
            tag = t("restore_adapted_tag") if was_adapted else ""
            lines.append(f"• {target_path}{tag}")
        self.info_label.configure(
            text=t(
                "restore_dialog_info",
                ver=self.version.version_name,
                files=self.version.file_count,
                size=format_bytes(self.version.total_bytes),
                targets="\n".join(lines),
            )
        )

    def _confirm(self) -> None:
        clean = self.mode_var.get() == "clean"
        adapt = bool(self.adapt_var.get())
        self.destroy()
        self.on_confirm(clean, adapt)


class SaveGuardApp(ctk.CTk):
    """Main desktop application window for SaveGuard."""

    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__()
        self.data_dir = data_dir
        self.config_manager = ConfigManager(data_dir)
        self.config: AppConfig = self.config_manager.load()
        set_language(self.config.language)
        self.state_store = StateStore(data_dir)
        self.logger = setup_logger(data_dir)

        ctk.set_appearance_mode(self.config.appearance_mode or "dark")
        ctk.set_default_color_theme("blue")

        self.title(t("app_window_title", app=__app_name__))
        self.geometry("1180x760")
        self.minsize(980, 630)
        self.configure(fg_color=COLOR_BG)

        # Shared pre-allocated fonts so card rendering stays fast and leak-free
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

        # Selection & pagination state
        self._selected_game_ids: set[str] = set()
        self._scan_candidates: list[ScanCandidate] = []
        self._selected_scan_paths: set[str] = set()
        self._scan_page: int = 0
        self._games_page: int = 0
        self._scan_search_after_id: str | None = None
        self._games_search_after_id: str | None = None
        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._ui_pump_after_id: str | None = None

        # Reusable widget pools
        self._game_card_slots: list[_GameCardSlot] = []
        self._games_packed_count: int = 0
        self._scan_card_slots: list[_ScanCardSlot] = []
        self._scan_packed_count: int = 0

        self._task_status: TaskStatus = TaskStatus(installed=False)
        self._task_health: TaskHealth = evaluate_task_health(self._task_status)
        self._task_status_loaded: bool = False
        self._target_entries: list[ctk.CTkEntry] = []
        self._target_usage_bytes: dict[str, int] = {}
        self._target_free_info: dict[str, tuple[bool, int | None]] = {}
        self._game_version_counts: dict[str, dict[str, tuple[int, int]]] = {}
        self._usage_refresh_running: bool = False
        self._usage_refresh_pending: bool = False
        self._usage_last_refresh_ts: float = 0.0
        self._history_render_gen: int = 0
        self._config_corrupt_backup: Path | None = self.config_manager.last_corrupt_backup

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_layout()
        self._drain_ui_queue()
        self._refresh_task_status_async()
        self._show_tab("games")
        if self._config_corrupt_backup is not None:
            backup_path = self._config_corrupt_backup
            self.after(
                200,
                lambda p=backup_path: messagebox.showwarning(
                    t("cfg_corrupt_title"),
                    t("cfg_corrupt_body", backup=str(p)),
                    parent=self,
                ),
            )

    @staticmethod
    def _scroll_to_top(scroll_frame: ctk.CTkScrollableFrame) -> None:
        try:
            scroll_frame._parent_canvas.yview_moveto(0.0)
        except Exception:
            pass

    def _on_close(self) -> None:
        self._closing = True
        if self._ui_pump_after_id is not None:
            try:
                self.after_cancel(self._ui_pump_after_id)
            except (tk.TclError, RuntimeError):
                pass
            self._ui_pump_after_id = None
        self.destroy()

    def _safe_ui(self, fn: Callable[[], None]) -> None:
        """Queue a UI callback thread-safely for execution on the Tk main thread."""
        if self._closing:
            return
        try:
            self._ui_queue.put_nowait(fn)
        except Exception:
            pass

    def _drain_ui_queue(self) -> None:
        """Drain callbacks posted by worker threads on the Tk main thread."""
        if self._closing:
            return
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                if not self._closing and self.winfo_exists():
                    fn()
            except (tk.TclError, RuntimeError):
                pass
        if not self._closing:
            try:
                if self.winfo_exists():
                    self._ui_pump_after_id = self.after(100, self._drain_ui_queue)
            except (tk.TclError, RuntimeError):
                pass

    def _change_language(self, lang_code_or_label: str) -> None:
        """Switch UI language live without requiring an application restart."""
        new_code = language_label_to_code(lang_code_or_label)
        if new_code == self.config.language and hasattr(self, "sidebar"):
            return
        if self._busy_backup or self._busy_scan or self._busy_restore:
            cur_label = language_code_to_label(self.config.language)
            if hasattr(self, "sidebar_lang_var"):
                self.sidebar_lang_var.set(cur_label)
            if hasattr(self, "settings_lang_var"):
                self.settings_lang_var.set(cur_label)
            messagebox.showinfo(t("busy_title"), t("busy_body"), parent=self)
            return

        for timer_attr in ("_scan_search_after_id", "_games_search_after_id"):
            tid = getattr(self, timer_attr, None)
            if tid is not None:
                try:
                    self.after_cancel(tid)
                except tk.TclError:
                    pass
                setattr(self, timer_attr, None)

        self.config.language = new_code
        set_language(new_code)
        self.config_manager.save(self.config)
        if self.data_dir is None:
            update_launcher_language(new_code)
        self.title(t("app_window_title", app=__app_name__))

        current_tab = self._active_tab

        if hasattr(self, "sidebar") and self.sidebar.winfo_exists():
            self.sidebar.destroy()
        if hasattr(self, "content_host") and self.content_host.winfo_exists():
            self.content_host.destroy()

        # Reset widget slot pools so fresh localized cards are constructed
        self._game_card_slots = []
        self._games_packed_count = 0
        self._scan_card_slots = []
        self._scan_packed_count = 0

        self._build_layout()
        if self._task_status_loaded:
            self._task_health = evaluate_task_health(
                self._task_status,
                last_run_at=self.state_store.last_run_at,
                repeat_interval_hours=self.config.repeat_interval_hours,
            )
            self._update_scheduler_badges()
        else:
            self._update_scheduler_badges()
            self._refresh_task_status_async()
        if self._scan_candidates:
            self._update_scan_counters_only()
            self._render_scan_results()
        self._show_tab(current_tab)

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
            text=t("app_subtitle", version=__version__),
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(anchor="w")

        self._nav_buttons: dict[str, ctk.CTkButton] = {}
        nav_items = [
            ("games", t("nav_games")),
            ("scanner", t("nav_scanner")),
            ("history", t("nav_history")),
            ("settings", t("nav_settings")),
            ("logs", t("nav_logs")),
        ]
        for idx, (key, label) in enumerate(nav_items, start=1):
            btn = ctk.CTkButton(
                self.sidebar,
                text=label,
                anchor="w",
                height=42,
                corner_radius=8,
                font=self._f14b,
                fg_color="transparent",
                text_color=COLOR_TEXT,
                hover_color=COLOR_NEUTRAL_BTN,
                command=lambda k=key: self._show_tab(k),
            )
            btn.grid(row=idx, column=0, sticky="ew", padx=12, pady=4)
            self._nav_buttons[key] = btn

        # Sidebar quick language switch
        lang_bar = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        lang_bar.grid(row=8, column=0, sticky="ew", padx=14, pady=(4, 4))
        ctk.CTkLabel(
            lang_bar,
            text=t("sidebar_language"),
            font=self._f11,
            text_color=COLOR_MUTED,
        ).pack(side="left")
        self.sidebar_lang_var = tk.StringVar(value=language_code_to_label(self.config.language))
        ctk.CTkOptionMenu(
            lang_bar,
            variable=self.sidebar_lang_var,
            values=list(SUPPORTED_LANGUAGES.values()),
            width=105,
            height=26,
            font=self._f11,
            command=self._change_language,
        ).pack(side="right")

        # Sidebar footer: Scheduler quick badge
        self.sidebar_task_card = ctk.CTkFrame(
            self.sidebar,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        self.sidebar_task_card.grid(row=9, column=0, sticky="ew", padx=12, pady=(6, 16))
        ctk.CTkLabel(
            self.sidebar_task_card,
            text=t("sidebar_auto_backup"),
            font=self._f12b,
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=12, pady=(10, 2))
        self.sidebar_task_label = ctk.CTkLabel(
            self.sidebar_task_card,
            text=t("sidebar_checking"),
            font=self._f12,
            text_color=COLOR_MUTED,
        )
        self.sidebar_task_label.pack(anchor="w", padx=12, pady=(0, 8))
        ctk.CTkButton(
            self.sidebar_task_card,
            text=t("sidebar_manage_schedule"),
            height=28,
            font=self._f12,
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
        view.grid_rowconfigure(6, weight=1)

        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 12))
        ctk.CTkLabel(
            header,
            text=t("games_title"),
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        ctk.CTkButton(
            header,
            text=t("btn_add_game"),
            height=36,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=self._f12b,
            command=self._open_add_game_dialog,
        ).pack(side="right", padx=(8, 0))
        self.force_backup_btn = ctk.CTkButton(
            header,
            text=t("btn_force_backup"),
            height=36,
            width=116,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12b,
            command=lambda: self._start_backup(force=True),
        )
        self.force_backup_btn.pack(side="right", padx=(8, 0))
        self.backup_all_btn = ctk.CTkButton(
            header,
            text=t("btn_backup_all"),
            height=36,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f12b,
            command=lambda: self._start_backup(force=False),
        )
        self.backup_all_btn.pack(side="right")

        self.kpi_frame = ctk.CTkFrame(view, fg_color="transparent")
        self.kpi_frame.grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 12))
        for i in range(4):
            self.kpi_frame.grid_columnconfigure(i, weight=1)

        self.kpi_games_val, self.kpi_games_sub = self._make_kpi_card(self.kpi_frame, 0, t("kpi_games"))
        self.kpi_t1_val, self.kpi_t1_sub = self._make_kpi_card(self.kpi_frame, 1, t("kpi_target_1"))
        self.kpi_t2_val, self.kpi_t2_sub = self._make_kpi_card(self.kpi_frame, 2, t("kpi_target_2"))
        self.kpi_sched_val, self.kpi_sched_sub = self._make_kpi_card(self.kpi_frame, 3, t("kpi_schedule"))

        # Row 2: Task Health Alert Banner (hidden when healthy or not installed)
        self.task_health_banner = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            border_width=2,
            border_color=COLOR_DANGER,
            corner_radius=10,
        )
        self.task_health_banner.grid(row=2, column=0, sticky="ew", padx=24, pady=(0, 10))
        self.task_health_banner.grid_columnconfigure(0, weight=1)
        banner_txt = ctk.CTkFrame(self.task_health_banner, fg_color="transparent")
        banner_txt.grid(row=0, column=0, sticky="ew", padx=(14, 8), pady=10)
        self.task_banner_title = ctk.CTkLabel(
            banner_txt,
            text="",
            anchor="w",
            font=self._f14b,
            text_color=COLOR_DANGER,
        )
        self.task_banner_title.pack(anchor="w")
        self.task_banner_detail = ctk.CTkLabel(
            banner_txt,
            text="",
            anchor="w",
            justify="left",
            wraplength=680,
            font=self._f12,
            text_color=COLOR_TEXT,
        )
        self.task_banner_detail.pack(anchor="w", pady=(2, 0))
        banner_btns = ctk.CTkFrame(self.task_health_banner, fg_color="transparent")
        banner_btns.grid(row=0, column=1, sticky="e", padx=(0, 12), pady=10)
        self.task_banner_repair_btn = ctk.CTkButton(
            banner_btns,
            text=t("btn_repair_task"),
            height=30,
            width=116,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            font=self._f12b,
            command=self._repair_scheduler_task,
        )
        self.task_banner_repair_btn.pack(side="left", padx=(0, 6))
        self.task_banner_secondary_btn = ctk.CTkButton(
            banner_btns,
            text=t("btn_open_schedule"),
            height=30,
            width=96,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=lambda: self._show_tab("settings"),
        )
        self.task_banner_secondary_btn.pack(side="left")
        self.task_health_banner.grid_remove()

        status_bar = ctk.CTkFrame(
            view,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=10,
        )
        status_bar.grid(row=3, column=0, sticky="ew", padx=24, pady=(0, 10))
        status_bar.grid_columnconfigure(0, weight=1)

        self.status_label = ctk.CTkLabel(
            status_bar,
            text=t("status_ready", max_ver=self.config.max_versions),
            anchor="w",
            font=self._f12,
            text_color=COLOR_MUTED,
        )
        self.status_label.grid(row=0, column=0, sticky="ew", padx=14, pady=(8, 4))

        self.progress_bar = ctk.CTkProgressBar(status_bar, height=6, mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))
        self.progress_bar.set(0)

        # Row 4: Search + Filter + Pagination
        games_filter = ctk.CTkFrame(view, fg_color="transparent")
        games_filter.grid(row=4, column=0, sticky="ew", padx=24, pady=(0, 4))

        self.games_search_entry = ctk.CTkEntry(
            games_filter,
            placeholder_text=t("games_search_placeholder"),
            width=250,
            height=30,
        )
        self.games_search_entry.pack(side="left", padx=(0, 8))
        self.games_search_entry.bind("<KeyRelease>", self._on_games_search_key)

        self._games_filter_map = {
            t("filter_all"): "all",
            t("filter_active"): "active",
            t("filter_inactive"): "inactive",
        }
        self.games_filter_var = tk.StringVar(value=t("filter_all"))
        ctk.CTkOptionMenu(
            games_filter,
            variable=self.games_filter_var,
            values=list(self._games_filter_map.keys()),
            width=102,
            height=30,
            command=lambda _v: self._reset_games_page_and_render(),
        ).pack(side="left", padx=(0, 8))

        self._games_sort_map = {
            t("sort_recent"): "recent",
            t("sort_name"): "name",
            t("sort_size"): "size",
            t("sort_added"): "added",
        }
        self.games_sort_var = tk.StringVar(value=t("sort_recent"))
        ctk.CTkOptionMenu(
            games_filter,
            variable=self.games_sort_var,
            values=list(self._games_sort_map.keys()),
            width=142,
            height=30,
            command=lambda _v: self._reset_games_page_and_render(),
        ).pack(side="left")

        self.games_next_btn = ctk.CTkButton(
            games_filter,
            text=t("btn_next_page"),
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
            text=t("btn_prev_page"),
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

        # Row 5: Bulk Selection & Bulk Actions Toolbar
        bulk_bar = ctk.CTkFrame(view, fg_color="transparent")
        bulk_bar.grid(row=5, column=0, sticky="ew", padx=24, pady=(0, 6))

        ctk.CTkButton(
            bulk_bar,
            text=t("btn_games_select_page"),
            width=92,
            height=26,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=self._select_current_page_games,
        ).pack(side="left", padx=(0, 5))

        ctk.CTkButton(
            bulk_bar,
            text=t("btn_games_select_all"),
            width=88,
            height=26,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=self._select_all_filtered_games,
        ).pack(side="left", padx=(0, 5))

        ctk.CTkButton(
            bulk_bar,
            text=t("btn_games_clear_sel"),
            width=74,
            height=26,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=self._clear_games_selection,
        ).pack(side="left", padx=(0, 14))

        self.bulk_remove_ignore_btn = ctk.CTkButton(
            bulk_bar,
            text=t("btn_bulk_remove_ignore"),
            height=28,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=self._f11b,
            command=lambda: self._bulk_remove_selected_games(also_ignore=True),
        )
        self.bulk_remove_ignore_btn.pack(side="right", padx=(5, 0))

        self.bulk_remove_btn = ctk.CTkButton(
            bulk_bar,
            text=t("btn_bulk_remove"),
            height=28,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            font=self._f11b,
            command=lambda: self._bulk_remove_selected_games(also_ignore=False),
        )
        self.bulk_remove_btn.pack(side="right", padx=5)

        ctk.CTkButton(
            bulk_bar,
            text=t("btn_bulk_pause"),
            width=76,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=lambda: self._bulk_set_enabled_selected_games(False),
        ).pack(side="right", padx=3)

        ctk.CTkButton(
            bulk_bar,
            text=t("btn_bulk_enable"),
            width=76,
            height=28,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f11,
            command=lambda: self._bulk_set_enabled_selected_games(True),
        ).pack(side="right", padx=3)

        self.games_list_frame = FastScrollableFrame(view, fg_color="transparent")
        self.games_list_frame.grid(row=6, column=0, sticky="nsew", padx=20, pady=(0, 18))
        self.games_list_frame.grid_columnconfigure(0, weight=1)

        # Reusable empty-state widgets inside `games_list_frame`
        self.games_empty_frame = self._create_games_empty_widget(self.games_list_frame)
        self.games_filter_empty_lbl = ctk.CTkLabel(
            self.games_list_frame,
            text=t("games_filter_empty"),
            text_color=COLOR_MUTED,
        )
        return view

    def _create_games_empty_widget(self, parent: ctk.CTkScrollableFrame) -> ctk.CTkFrame:
        empty = ctk.CTkFrame(
            parent,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=12,
        )
        ctk.CTkLabel(
            empty,
            text=t("empty_games_title"),
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(pady=(28, 6))
        ctk.CTkLabel(
            empty,
            text=t("empty_games_body"),
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(pady=(0, 18))

        btn_row = ctk.CTkFrame(empty, fg_color="transparent")
        btn_row.pack(pady=(0, 28))
        ctk.CTkButton(
            btn_row,
            text=t("btn_auto_scan_recommended"),
            height=38,
            width=205,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f12b,
            command=self._go_to_scanner_and_scan,
        ).pack(side="left", padx=8)
        ctk.CTkButton(
            btn_row,
            text=t("btn_add_game"),
            height=38,
            width=185,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=self._f12b,
            command=self._open_add_game_dialog,
        ).pack(side="left", padx=8)
        return empty

    def _ensure_game_card_pool(self) -> None:
        if self._game_card_slots:
            return
        for _ in range(GAMES_PAGE_SIZE):
            card = ctk.CTkFrame(
                self.games_list_frame,
                fg_color=COLOR_CARD,
                border_width=1,
                border_color=COLOR_BORDER,
                corner_radius=8,
            )
            card.grid_columnconfigure(3, weight=1)

            select_var = tk.BooleanVar(value=False)
            switch_var = tk.BooleanVar(value=True)

            select_cb = ctk.CTkCheckBox(card, text="", width=22, variable=select_var)
            select_cb.grid(row=0, column=0, rowspan=2, padx=(10, 4), pady=12)

            switch = ctk.CTkSwitch(
                card,
                text="",
                width=40,
                variable=switch_var,
                progress_color=COLOR_PRIMARY,
            )
            switch.grid(row=0, column=1, rowspan=2, padx=(2, 6), pady=12)

            name_lbl = ctk.CTkLabel(
                card,
                text="",
                anchor="w",
                font=self._f15b,
                text_color=COLOR_TEXT,
            )
            name_lbl.grid(row=0, column=2, sticky="w", padx=(0, 4), pady=(8, 1))

            badge_lbl = ctk.CTkLabel(
                card,
                text="",
                anchor="w",
                font=self._f12b,
                text_color=COLOR_MUTED,
            )
            badge_lbl.grid(row=0, column=3, sticky="w", padx=(2, 8), pady=(8, 1))

            sub_lbl = ctk.CTkLabel(
                card,
                text="",
                justify="left",
                anchor="w",
                font=self._f11,
                text_color=COLOR_MUTED,
            )
            sub_lbl.grid(row=1, column=2, columnspan=2, sticky="ew", padx=(0, 8), pady=(0, 8))

            slot = _GameCardSlot(
                frame=card,
                select_var=select_var,
                select_cb=select_cb,
                switch_var=switch_var,
                switch=switch,
                name_lbl=name_lbl,
                badge_lbl=badge_lbl,
                sub_lbl=sub_lbl,
            )
            select_cb.configure(command=lambda s=slot: self._on_game_slot_checked(s))
            switch.configure(command=lambda s=slot: self._on_game_slot_switched(s))

            ctk.CTkButton(
                card,
                text=t("btn_backup_one"),
                width=72,
                height=28,
                fg_color=COLOR_PRIMARY,
                hover_color=COLOR_PRIMARY_HOVER,
                font=self._f12b,
                command=lambda s=slot: self._start_backup(game_ids={s.game.id}, force=False) if s.game else None,
            ).grid(row=0, column=4, rowspan=2, padx=3, pady=8)

            ctk.CTkButton(
                card,
                text=t("btn_history"),
                width=66,
                height=28,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda s=slot: self._open_history_for_game(s.game.name) if s.game else None,
            ).grid(row=0, column=5, rowspan=2, padx=3, pady=8)

            ctk.CTkButton(
                card,
                text=t("btn_edit"),
                width=62,
                height=28,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda s=slot: self._open_edit_game_dialog(s.game) if s.game else None,
            ).grid(row=0, column=6, rowspan=2, padx=3, pady=8)

            ctk.CTkButton(
                card,
                text=t("btn_open"),
                width=50,
                height=28,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda s=slot: (
                    _open_in_explorer(s.game.source_paths[0])
                    if (s.game and s.game.source_paths)
                    else None
                ),
            ).grid(row=0, column=7, rowspan=2, padx=3, pady=8)

            ctk.CTkButton(
                card,
                text=t("btn_delete"),
                width=54,
                height=28,
                fg_color=COLOR_DANGER,
                hover_color=COLOR_DANGER_HOVER,
                font=self._f12,
                command=lambda s=slot: self._delete_game_prompt(s.game) if s.game else None,
            ).grid(row=0, column=8, rowspan=2, padx=(3, 10), pady=8)

            self._game_card_slots.append(slot)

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
            font=self._f12,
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
            font=self._f11,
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

    def _format_version_badge(self, details: dict[str, tuple[int, int]] | None) -> tuple[str, str]:
        if details is None:
            return "  [...]", COLOR_MUTED
        ver_parts = []
        any_present = False
        for target_root, (cnt, pinned_cnt) in details.items():
            drv = Path(target_root).anchor.rstrip("\\") or target_root
            if cnt < 0:
                ver_parts.append(f"{drv} {t('drive_missing')}")
            else:
                if cnt > 0:
                    any_present = True
                if pinned_cnt > 0:
                    unpinned = max(0, cnt - pinned_cnt)
                    ver_parts.append(f"{drv} {unpinned}/{self.config.max_versions} 📌{pinned_cnt}")
                else:
                    ver_parts.append(f"{drv} {cnt}/{self.config.max_versions}")
        text = f"  [{' | '.join(ver_parts)}]"
        return text, (COLOR_PRIMARY if any_present else COLOR_MUTED)

    def _refresh_games_view(self, *, keep_scroll: bool = False, force_usage: bool = False) -> None:
        valid_ids = {g.id for g in self.config.games}
        self._selected_game_ids.intersection_update(valid_ids)
        self.state_store.reload()
        self._update_games_kpi_header()
        self._update_target_kpis()
        self._refresh_target_usage_async(force=force_usage)
        self._update_scheduler_badges()
        self._update_games_bulk_buttons()

        if not self._busy_backup:
            if self.state_store.last_run_at:
                self.status_label.configure(
                    text=t(
                        "status_last_run",
                        time=_short_iso(self.state_store.last_run_at),
                        summary=self.state_store.last_summary,
                    )
                )
            else:
                self.status_label.configure(text=t("status_ready", max_ver=self.config.max_versions))

        self._render_games_cards(keep_scroll=keep_scroll)

    def _update_games_kpi_header(self) -> None:
        total_games = len(self.config.games)
        enabled_games = sum(1 for g in self.config.games if g.enabled)
        self.kpi_games_val.configure(text=t("kpi_games_val", enabled=enabled_games, total=total_games))
        self.kpi_games_sub.configure(
            text=t("kpi_games_sub", max_ver=self.config.max_versions, old_ver=self.config.keep_old_versions)
        )

    def _update_target_kpis(self) -> None:
        targets = self.config.backup_targets
        extra_cnt = max(0, len(targets) - 2)
        for idx, (val_lbl, sub_lbl) in enumerate(
            ((self.kpi_t1_val, self.kpi_t1_sub), (self.kpi_t2_val, self.kpi_t2_sub))
        ):
            if idx < len(targets):
                target_path = targets[idx]
                drive_label = Path(target_path).anchor.rstrip("\\") or target_path
                free_info = self._target_free_info.get(target_path)
                if free_info is None:
                    val_lbl.configure(text=drive_label, text_color=COLOR_MUTED)
                    sub_lbl.configure(text=f"{t('sidebar_checking')}\n{target_path}")
                else:
                    ok, free_bytes = free_info
                    if not ok:
                        free_txt = t("drive_unavailable")
                    elif free_bytes is not None:
                        free_txt = t("drive_free", size=format_bytes(free_bytes))
                    else:
                        free_txt = t("drive_ready")
                    val_lbl.configure(
                        text=f"{drive_label} ({t('drive_ready') if ok else t('drive_missing')})",
                        text_color=COLOR_PRIMARY if ok else COLOR_DANGER,
                    )
                    used = self._target_usage_bytes.get(target_path)
                    used_part = t("kpi_backup_used", size=format_bytes(used)) if used is not None else ""
                    extra_part = t("kpi_extra_targets", count=extra_cnt) if (idx == 1 and extra_cnt > 0) else ""
                    sub_lbl.configure(text=f"{used_part}{free_txt}{extra_part}\n{target_path}")
            else:
                val_lbl.configure(text=t("kpi_target_undefined"), text_color=COLOR_MUTED)
                sub_lbl.configure(text=t("kpi_target_undefined_sub"))

    def _refresh_target_usage_async(self, *, force: bool = False) -> None:
        if not force and self._usage_last_refresh_ts > 0 and (time.monotonic() - self._usage_last_refresh_ts) < 15.0:
            return
        if self._usage_refresh_running:
            if force:
                self._usage_refresh_pending = True
            return

        self._usage_refresh_running = True
        self._usage_refresh_pending = False
        games_snapshot = list(self.config.games)
        targets_snapshot = list(self.config.backup_targets)
        data_dir = self.state_store.data_dir

        def _worker():
            usage: dict[str, int] | None = None
            counts_map: dict[str, dict[str, tuple[int, int]]] | None = None
            free_info_map: dict[str, tuple[bool, int | None]] | None = None
            try:
                snap_cfg = AppConfig(backup_targets=targets_snapshot)
                engine = BackupEngine(snap_cfg, StateStore(data_dir), logger=self.logger)
                free_info_map = {t_path: _drive_free_bytes(t_path) for t_path in targets_snapshot}
                usage = engine.get_total_backup_usage()
                counts_map = {g.id: engine.count_versions_detail_per_target(g) for g in games_snapshot}
            except Exception as exc:
                self.logger.warning("Target usage refresh failed: %s", exc)

            def _apply():
                self._usage_refresh_running = False
                if usage is not None and counts_map is not None and free_info_map is not None:
                    self._usage_last_refresh_ts = time.monotonic()
                    self._target_free_info = free_info_map
                    self._target_usage_bytes = usage
                    self._game_version_counts = counts_map
                    self._update_target_kpis()
                    for slot in self._game_card_slots[: self._games_packed_count]:
                        if slot.game and slot.game.id in counts_map and slot.badge_lbl.winfo_exists():
                            txt, col = self._format_version_badge(counts_map[slot.game.id])
                            slot.badge_lbl.configure(text=txt, text_color=col)
                if self._usage_refresh_pending:
                    self._usage_refresh_pending = False
                    self._refresh_target_usage_async(force=True)

            if self._closing:
                self._usage_refresh_running = False
                return
            self._safe_ui(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _get_visible_games(self) -> list[GameEntry]:
        q = self.games_search_entry.get().strip().lower()
        mode = self._games_filter_map.get(self.games_filter_var.get(), "all")
        sort_by = self._games_sort_map.get(self.games_sort_var.get(), "recent")
        visible: list[GameEntry] = []
        for g in self.config.games:
            if mode == "active" and not g.enabled:
                continue
            if mode == "inactive" and g.enabled:
                continue
            if q and (q not in g.name.lower() and not any(q in sp.lower() for sp in g.source_paths)):
                continue
            visible.append(g)

        if sort_by == "name":
            visible.sort(key=lambda g: g.name.lower())
        elif sort_by == "recent":
            stats_cache = {g.id: self.state_store.get_game_last_stats(g.id)[0] or "" for g in visible}
            visible.sort(key=lambda g: (stats_cache[g.id] != "", stats_cache[g.id]), reverse=True)
        elif sort_by == "size":
            size_cache = {g.id: self.state_store.get_game_last_stats(g.id)[1] or 0 for g in visible}
            visible.sort(key=lambda g: (-size_cache[g.id], g.name.lower()))
        return visible

    def _hide_all_game_slots(self) -> None:
        for i in range(self._games_packed_count):
            self._game_card_slots[i].game = None
            self._game_card_slots[i].frame.pack_forget()
        self._games_packed_count = 0

    def _render_games_cards(self, *, keep_scroll: bool = False) -> None:
        self._update_games_bulk_buttons()

        if not self.config.games:
            self._hide_all_game_slots()
            self.games_filter_empty_lbl.pack_forget()
            self.games_count_hint.configure(text="")
            self.games_page_label.configure(text="")
            self.games_prev_btn.configure(state="disabled")
            self.games_next_btn.configure(state="disabled")
            self.games_empty_frame.pack(fill="x", padx=4, pady=12)
            return

        self.games_empty_frame.pack_forget()

        visible_games = self._get_visible_games()
        total_visible = len(visible_games)
        total_pages = max(1, (total_visible + GAMES_PAGE_SIZE - 1) // GAMES_PAGE_SIZE)
        self._games_page = min(self._games_page, total_pages - 1)
        start = self._games_page * GAMES_PAGE_SIZE
        page_games = visible_games[start : start + GAMES_PAGE_SIZE]

        self.games_count_hint.configure(text=t("games_count_hint", visible=total_visible, total=len(self.config.games)))
        self.games_page_label.configure(text=t("page_short", cur=self._games_page + 1, total=total_pages))
        self.games_prev_btn.configure(state="normal" if self._games_page > 0 else "disabled")
        self.games_next_btn.configure(state="normal" if (self._games_page + 1) < total_pages else "disabled")

        if not page_games:
            self._hide_all_game_slots()
            self.games_filter_empty_lbl.configure(text=t("games_filter_empty"))
            self.games_filter_empty_lbl.pack(pady=28)
            return

        self.games_filter_empty_lbl.pack_forget()
        self._ensure_game_card_pool()

        need_k = len(page_games)
        prev_k = self._games_packed_count

        # Configure active slots in-place without recreating widgets
        for idx, game in enumerate(page_games):
            slot = self._game_card_slots[idx]
            slot.updating = True
            slot.game = game
            slot.select_var.set(game.id in self._selected_game_ids)
            slot.switch_var.set(game.enabled)
            slot.updating = False

            slot.name_lbl.configure(
                text=game.name,
                text_color=COLOR_TEXT if game.enabled else COLOR_MUTED,
            )
            badge_txt, badge_col = self._format_version_badge(self._game_version_counts.get(game.id))
            slot.badge_lbl.configure(text=badge_txt, text_color=badge_col)

            last_iso, last_bytes, last_files = self.state_store.get_game_last_stats(game.id)
            last_bk = _short_iso(last_iso)
            paths_preview = " ; ".join(game.source_paths)
            if len(paths_preview) > 92:
                paths_preview = paths_preview[:89] + "..."
            sub_text = f"{t('card_source', paths=paths_preview)}\n{t('card_last_backup', time=last_bk)}"
            if last_bytes is not None and last_files is not None:
                sub_text += t("card_size_info", size=format_bytes(last_bytes), files=last_files)
            if game.notes:
                sub_text += t("card_note", note=game.notes)
            slot.sub_lbl.configure(text=sub_text)

        # Only pack/unpack the difference between `prev_k` and `need_k`
        if need_k > prev_k:
            for idx in range(prev_k, need_k):
                self._game_card_slots[idx].frame.pack(fill="x", padx=4, pady=4)
        elif need_k < prev_k:
            for idx in range(need_k, prev_k):
                self._game_card_slots[idx].game = None
                self._game_card_slots[idx].frame.pack_forget()
        self._games_packed_count = need_k
        self.after_idle(self.games_list_frame.refresh_scrollregion)

        if not keep_scroll:
            self._scroll_to_top(self.games_list_frame)

    def _on_game_slot_checked(self, slot: _GameCardSlot) -> None:
        if slot.updating or slot.game is None:
            return
        if slot.select_var.get():
            self._selected_game_ids.add(slot.game.id)
        else:
            self._selected_game_ids.discard(slot.game.id)
        self._update_games_bulk_buttons()

    def _on_game_slot_switched(self, slot: _GameCardSlot) -> None:
        if slot.updating or slot.game is None:
            return
        enabled = bool(slot.switch_var.get())
        slot.game.enabled = enabled
        self.config_manager.save(self.config)
        self._update_games_kpi_header()
        slot.name_lbl.configure(text_color=COLOR_TEXT if enabled else COLOR_MUTED)
        if self._games_filter_map.get(self.games_filter_var.get(), "all") != "all":
            self._render_games_cards(keep_scroll=True)

    def _update_games_bulk_buttons(self) -> None:
        cnt = len(self._selected_game_ids)
        if cnt > 0:
            self.bulk_remove_btn.configure(text=t("btn_bulk_remove_n", count=cnt))
            self.bulk_remove_ignore_btn.configure(text=t("btn_bulk_remove_ignore_n", count=cnt))
        else:
            self.bulk_remove_btn.configure(text=t("btn_bulk_remove"))
            self.bulk_remove_ignore_btn.configure(text=t("btn_bulk_remove_ignore"))

    def _sync_visible_game_checkboxes(self) -> None:
        for slot in self._game_card_slots[: self._games_packed_count]:
            if slot.game is not None:
                slot.updating = True
                slot.select_var.set(slot.game.id in self._selected_game_ids)
                slot.updating = False
        self._update_games_bulk_buttons()

    def _select_current_page_games(self) -> None:
        for slot in self._game_card_slots[: self._games_packed_count]:
            if slot.game is not None:
                self._selected_game_ids.add(slot.game.id)
        self._sync_visible_game_checkboxes()

    def _select_all_filtered_games(self) -> None:
        for g in self._get_visible_games():
            self._selected_game_ids.add(g.id)
        self._sync_visible_game_checkboxes()

    def _clear_games_selection(self) -> None:
        self._selected_game_ids.clear()
        self._sync_visible_game_checkboxes()

    def _bulk_set_enabled_selected_games(self, enabled: bool) -> None:
        if not self._selected_game_ids:
            messagebox.showinfo(t("no_selection_title"), t("no_games_selected_body"), parent=self)
            return
        changed = False
        for g in self.config.games:
            if g.id in self._selected_game_ids and g.enabled != enabled:
                g.enabled = enabled
                changed = True
        if changed:
            self.config_manager.save(self.config)
            self._update_games_kpi_header()
            self._render_games_cards(keep_scroll=True)

    def _remove_games_internal(self, target_games: list[GameEntry], *, also_ignore: bool) -> None:
        if not target_games:
            return
        remove_ids = {g.id for g in target_games}
        existing_ignored_norms = {os.path.normcase(os.path.normpath(p)) for p in self.config.ignored_scan_paths}

        if also_ignore:
            for g in target_games:
                for sp in g.source_paths:
                    norm = os.path.normcase(os.path.normpath(sp))
                    if norm not in existing_ignored_norms:
                        existing_ignored_norms.add(norm)
                        self.config.ignored_scan_paths.append(os.path.normpath(sp))

        self.config.games = [g for g in self.config.games if g.id not in remove_ids]
        self.config_manager.save(self.config)

        for gid in remove_ids:
            self.state_store.remove_game(gid)
            self._selected_game_ids.discard(gid)

        names_str = ", ".join(g.name for g in target_games[:5])
        self.logger.info(
            "Removed %d game(s) (also_ignore=%s): %s",
            len(target_games),
            also_ignore,
            names_str,
        )
        self._refresh_games_view(keep_scroll=True, force_usage=True)

    def _delete_game_prompt(self, game: GameEntry) -> None:
        RemoveGameDialog(
            self,
            [game],
            on_confirm=lambda also_ignore: self._remove_games_internal([game], also_ignore=also_ignore),
        )

    def _bulk_remove_selected_games(self, *, also_ignore: bool) -> None:
        if not self._selected_game_ids:
            messagebox.showinfo(t("no_selection_title"), t("no_games_selected_body"), parent=self)
            return
        targets = [g for g in self.config.games if g.id in self._selected_game_ids]
        if not targets:
            return
        if also_ignore:
            confirmed = messagebox.askyesno(
                t("btn_bulk_remove_ignore"),
                t("bulk_remove_ignore_confirm", count=len(targets)),
                parent=self,
            )
            if confirmed:
                self._remove_games_internal(targets, also_ignore=True)
        else:
            RemoveGameDialog(
                self,
                targets,
                on_confirm=lambda ig: self._remove_games_internal(targets, also_ignore=ig),
            )

    def _open_add_game_dialog(self) -> None:
        def _on_saved(new_game: GameEntry) -> None:
            self.config.games.append(new_game)
            self.config_manager.save(self.config)
            self.logger.info("Game added: %s (%s)", new_game.name, new_game.source_paths)
            self._refresh_games_view(force_usage=True)

        GameEditorDialog(
            self,
            size_warning_mb=self.config.size_warning_mb,
            on_save=_on_saved,
        )

    def _open_edit_game_dialog(self, game: GameEntry) -> None:
        old_name = game.name

        def _on_saved(updated: GameEntry) -> None:
            if old_name != updated.name:
                engine = BackupEngine(self.config, self.state_store, logger=self.logger)
                ok, rename_msg = engine.rename_game_backups(updated.id, old_name, updated.name)
                if not ok:
                    if rename_msg:
                        messagebox.showwarning(t("rename_warning_title"), rename_msg, parent=self)
                    return
            for idx, existing in enumerate(self.config.games):
                if existing.id == updated.id:
                    self.config.games[idx] = updated
                    break
            self.config_manager.save(self.config)
            self.logger.info("Game updated: %s", updated.name)
            self._refresh_games_view(keep_scroll=True, force_usage=True)

        GameEditorDialog(
            self,
            game=game,
            size_warning_mb=self.config.size_warning_mb,
            on_save=_on_saved,
        )

    def _start_backup(self, *, game_ids: set[str] | None = None, force: bool = False) -> None:
        if self._busy_backup or self._busy_restore:
            messagebox.showinfo(t("busy_title"), t("busy_body"), parent=self)
            return
        if not self.config.games:
            messagebox.showinfo(t("no_games_title"), t("no_games_body"), parent=self)
            return
        if game_ids is None and not any(g.enabled for g in self.config.games):
            messagebox.showinfo(t("no_active_games_title"), t("no_active_games_body"), parent=self)
            return

        self._busy_backup = True
        self.backup_all_btn.configure(state="disabled", text=t("btn_backing_up"))
        self.force_backup_btn.configure(state="disabled")
        self.progress_bar.start()
        self.status_label.configure(text=t("status_starting_backup"))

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
                self._safe_ui(lambda e=str(exc): self._on_backup_locked(str(e)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_backup_locked(self, message: str) -> None:
        self._busy_backup = False
        self.progress_bar.stop()
        self.progress_bar.set(0)
        self.backup_all_btn.configure(state="normal", text=t("btn_backup_all"))
        self.force_backup_btn.configure(state="normal")
        self.status_label.configure(text=message)
        messagebox.showinfo(t("backup_locked_title"), message, parent=self)

    def _on_backup_finished(self, results) -> None:
        self._busy_backup = False
        self.progress_bar.stop()
        self.progress_bar.set(1)
        self.backup_all_btn.configure(state="normal", text=t("btn_backup_all"))
        self.force_backup_btn.configure(state="normal")

        backed = [r for r in results if r.any_backed_up]
        unchanged = [r for r in results if r.all_unchanged]
        errors = [r for r in results if r.any_error]

        summary = t(
            "backup_summary_done",
            time=datetime.now().strftime("%H:%M:%S"),
            backed=len(backed),
            unchanged=len(unchanged),
            errors=len(errors),
        )
        self.status_label.configure(text=summary)
        self._refresh_games_view(keep_scroll=True, force_usage=True)

        if errors:
            err_lines = []
            for r in errors:
                for o in r.outcomes:
                    if o.status == "error":
                        err_lines.append(f"• {r.game_name} ({o.target_root}): {o.message}")
            messagebox.showwarning(
                t("backup_warnings_title"),
                summary + "\n\n" + "\n".join(err_lines[:8]),
                parent=self,
            )
        elif backed and self.config.show_notifications:
            names = ", ".join(r.game_name for r in backed[:4])
            toast_title = t("toast_title_ok")
            toast_msg = t("toast_backed_up", count=len(backed), names=names)
            threading.Thread(
                target=show_windows_toast,
                args=(toast_title, toast_msg),
                kwargs={"logger": self.logger},
                daemon=True,
            ).start()

    # --------------------------------------------------------- Scanner View
    def _build_scanner_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(3, weight=1)

        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 6))
        ctk.CTkLabel(
            header,
            text=t("scanner_title"),
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        self.scan_btn = ctk.CTkButton(
            header,
            text=t("btn_scan_pc"),
            height=36,
            width=130,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=self._f12b,
            command=self._start_scan,
        )
        self.scan_btn.pack(side="right")

        ctk.CTkLabel(
            view,
            text=t("scanner_desc"),
            anchor="w",
            font=self._f12,
            text_color=COLOR_MUTED,
        ).grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 10))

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
            placeholder_text=t("scanner_search_ph"),
            width=260,
            height=32,
        )
        self.scan_search_entry.pack(side="left", padx=(0, 8))
        self.scan_search_entry.bind("<KeyRelease>", self._on_scan_search_key)

        self._cat_label_to_canonical = {t(k): canon for canon, k in _CATEGORY_KEYS}
        self.scan_category_var = tk.StringVar(value=t("cat_all"))
        self.scan_category_menu = ctk.CTkOptionMenu(
            filter_row,
            variable=self.scan_category_var,
            values=list(self._cat_label_to_canonical.keys()),
            width=165,
            height=32,
            command=lambda _v: self._reset_scan_page_and_render(),
        )
        self.scan_category_menu.pack(side="left", padx=(0, 12))

        self.show_ignored_var = tk.BooleanVar(value=False)
        self.show_ignored_cb = ctk.CTkCheckBox(
            filter_row,
            text=t("cb_show_ignored", count=0),
            variable=self.show_ignored_var,
            font=self._f12,
            command=self._reset_scan_page_and_render,
        )
        self.show_ignored_cb.pack(side="left", padx=(0, 12))

        self.hide_online_var = tk.BooleanVar(value=False)
        self.hide_online_cb = ctk.CTkCheckBox(
            filter_row,
            text=t("cb_hide_online", count=0),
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
            text=t("btn_select_all"),
            height=30,
            width=102,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12b,
            command=self._select_all_visible_candidates,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text=t("btn_select_offline"),
            height=30,
            width=136,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=self._f12b,
            command=self._select_non_online_candidates,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text=t("btn_select_online"),
            height=30,
            width=136,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=self._select_online_only_candidates,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            action_row,
            text=t("btn_clear_selection"),
            height=30,
            width=114,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=self._clear_scan_selection,
        ).pack(side="left")

        self.add_selected_btn = ctk.CTkButton(
            action_row,
            text=t("btn_add_selected"),
            height=32,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f12b,
            command=self._add_selected_scan_candidates,
        )
        self.add_selected_btn.pack(side="right", padx=(6, 0))

        self.ignore_selected_btn = ctk.CTkButton(
            action_row,
            text=t("btn_ignore_selected"),
            height=32,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=self._f12b,
            command=self._ignore_selected_scan_candidates,
        )
        self.ignore_selected_btn.pack(side="right")

        self.scan_results_frame = FastScrollableFrame(view, fg_color="transparent")
        self.scan_results_frame.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 6))
        self.scan_results_frame.grid_columnconfigure(0, weight=1)

        self.scan_empty_label = ctk.CTkLabel(
            self.scan_results_frame,
            text=t("scanner_empty"),
            text_color=COLOR_MUTED,
            font=self._f12,
        )
        self.scan_empty_label.pack(pady=36)

        scan_footer = ctk.CTkFrame(view, fg_color="transparent")
        scan_footer.grid(row=4, column=0, sticky="ew", padx=24, pady=(0, 14))

        self.scan_status_label = ctk.CTkLabel(
            scan_footer,
            text=t("scanner_idle_hint"),
            anchor="w",
            font=self._f12,
            text_color=COLOR_MUTED,
        )
        self.scan_status_label.pack(side="left", fill="x", expand=True)

        self.scan_next_btn = ctk.CTkButton(
            scan_footer,
            text=t("btn_next_page"),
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
            text=t("btn_prev_page"),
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

    def _ensure_scan_card_pool(self) -> None:
        if self._scan_card_slots:
            return
        for _ in range(SCAN_PAGE_SIZE):
            card = ctk.CTkFrame(
                self.scan_results_frame,
                fg_color=COLOR_CARD,
                border_width=1,
                border_color=COLOR_BORDER,
                corner_radius=8,
            )
            card.grid_columnconfigure(1, weight=1)

            check_var = tk.BooleanVar(value=False)
            cb = ctk.CTkCheckBox(card, text="", width=24, variable=check_var)
            cb.grid(row=0, column=0, rowspan=2, padx=(10, 6), pady=8)

            title_lbl = ctk.CTkLabel(
                card,
                text="",
                anchor="w",
                font=self._f14b,
                text_color=COLOR_TEXT,
            )
            title_lbl.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=(7, 1))

            sub_lbl = ctk.CTkLabel(
                card,
                text="",
                justify="left",
                anchor="w",
                font=self._f11,
                text_color=COLOR_MUTED,
            )
            sub_lbl.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(0, 7))

            action_btn = ctk.CTkButton(
                card,
                text=t("btn_ignore"),
                width=74,
                height=28,
                fg_color=COLOR_AMBER,
                hover_color=COLOR_AMBER_HOVER,
                font=self._f12,
            )
            action_btn.grid(row=0, column=2, rowspan=2, padx=(4, 4), pady=8)

            slot = _ScanCardSlot(
                frame=card,
                check_var=check_var,
                checkbox=cb,
                title_lbl=title_lbl,
                sub_lbl=sub_lbl,
                action_btn=action_btn,
            )
            cb.configure(command=lambda s=slot: self._on_scan_slot_checked(s))
            action_btn.configure(command=lambda s=slot: self._on_scan_slot_action(s))

            ctk.CTkButton(
                card,
                text=t("btn_open_folder"),
                width=90,
                height=28,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda s=slot: _open_in_explorer(s.cand.path) if s.cand else None,
            ).grid(row=0, column=3, rowspan=2, padx=(2, 10), pady=8)

            self._scan_card_slots.append(slot)

    def _on_scan_slot_checked(self, slot: _ScanCardSlot) -> None:
        if slot.updating or slot.cand is None:
            return
        if slot.cand.already_added or slot.cand.ignored:
            slot.updating = True
            slot.check_var.set(False)
            slot.updating = False
            return
        if slot.check_var.get():
            self._selected_scan_paths.add(slot.cand.path)
        else:
            self._selected_scan_paths.discard(slot.cand.path)
        self._update_scan_selection_counts()

    def _on_scan_slot_action(self, slot: _ScanCardSlot) -> None:
        if slot.cand is None:
            return
        if slot.cand.ignored:
            self._unignore_scan_candidate(slot.cand)
        elif not slot.cand.already_added:
            self._ignore_scan_candidate(slot.cand)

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
        self.scan_btn.configure(state="disabled", text=t("btn_scanning"))
        self.scan_status_label.configure(text=t("scanner_starting"))

        games_snapshot = list(self.config.games)
        ignored_snapshot = list(self.config.ignored_scan_paths)
        size_warn_snapshot = self.config.size_warning_mb
        cache_dir = self.config_manager.data_dir

        def _worker():
            def _cb(msg: str) -> None:
                self._safe_ui(lambda m=msg: self.scan_status_label.configure(text=m))

            try:
                found = scan_for_game_saves(
                    games_snapshot,
                    ignored_paths=ignored_snapshot,
                    size_warning_mb=size_warn_snapshot,
                    cache_dir=cache_dir,
                    progress_cb=_cb,
                )
            except Exception as exc:
                self.logger.exception("Auto-scan failed: %s", exc)
                self._safe_ui(lambda e=str(exc): self._on_scan_failed(e))
                return
            self._safe_ui(lambda: self._on_scan_finished(found))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_scan_failed(self, err_msg: str) -> None:
        self._busy_scan = False
        self.scan_btn.configure(state="normal", text=t("btn_scan_pc"))
        self.scan_status_label.configure(text=t("scan_error", err=err_msg))

    def _sync_scan_candidates_with_config(self) -> None:
        """Keep cached scan results synced after games are deleted or ignored paths changed."""
        existing_norms: set[str] = set()
        for g in self.config.games:
            for sp in g.source_paths:
                try:
                    existing_norms.add(
                        os.path.normcase(
                            os.path.normpath(str(Path(os.path.expandvars(os.path.expanduser(sp))).resolve()))
                        )
                    )
                except OSError:
                    existing_norms.add(os.path.normcase(os.path.normpath(sp)))

        ignored_norms: set[str] = set()
        for ip in self.config.ignored_scan_paths:
            try:
                ignored_norms.add(
                    os.path.normcase(
                        os.path.normpath(str(Path(os.path.expandvars(os.path.expanduser(ip))).resolve()))
                    )
                )
            except OSError:
                ignored_norms.add(os.path.normcase(os.path.normpath(ip)))

        for cand in self._scan_candidates:
            try:
                cnorm = os.path.normcase(os.path.normpath(str(Path(cand.path).resolve())))
            except OSError:
                cnorm = os.path.normcase(os.path.normpath(cand.path))
            cand.already_added = cnorm in existing_norms or any(
                paths_overlap(cnorm, ep) for ep in existing_norms
            )
            cand.ignored = cnorm in ignored_norms
            if cand.already_added or cand.ignored:
                self._selected_scan_paths.discard(cand.path)

        self._update_ignored_counter_and_render(keep_scroll=True)

    def _on_scan_finished(self, candidates: list[ScanCandidate]) -> None:
        self._busy_scan = False
        self.scan_btn.configure(state="normal", text=t("btn_scan_pc"))
        self._scan_candidates = candidates
        self._scan_page = 0
        self._selected_scan_paths.clear()
        self._update_scan_counters_only()
        self._render_scan_results()

    def _update_scan_counters_only(self) -> None:
        ignored_cnt = sum(1 for c in self._scan_candidates if c.ignored)
        new_cnt = sum(1 for c in self._scan_candidates if not c.already_added and not c.ignored)
        added_cnt = sum(1 for c in self._scan_candidates if c.already_added)
        online_cnt = sum(
            1 for c in self._scan_candidates if c.likely_online and not c.ignored and not c.already_added
        )
        self.show_ignored_cb.configure(text=t("cb_show_ignored", count=ignored_cnt))
        self.hide_online_cb.configure(text=t("cb_hide_online", count=online_cnt))
        self.scan_status_label.configure(
            text=t(
                "scanner_status_summary",
                total=len(self._scan_candidates),
                new=new_cnt,
                added=added_cnt,
                ignored=ignored_cnt,
            )
        )
        self._update_scan_selection_counts()

    def _get_filtered_scan_candidates(self) -> list[ScanCandidate]:
        q = self.scan_search_entry.get().strip().lower()
        cat_canonical = self._cat_label_to_canonical.get(self.scan_category_var.get(), "ALL")
        show_ignored = self.show_ignored_var.get()
        hide_online = self.hide_online_var.get()

        filtered: list[ScanCandidate] = []
        for c in self._scan_candidates:
            if c.ignored and not show_ignored:
                continue
            if c.likely_online and hide_online and not c.already_added:
                continue
            if cat_canonical != "ALL" and not c.category.startswith(cat_canonical):
                continue
            if q and (q not in c.name.lower() and q not in c.path.lower()):
                continue
            filtered.append(c)
        return filtered

    def _update_scan_selection_counts(self) -> None:
        selected_cnt = sum(
            1
            for c in self._scan_candidates
            if not c.already_added and not c.ignored and c.path in self._selected_scan_paths
        )
        if selected_cnt > 0:
            self.add_selected_btn.configure(text=t("btn_add_selected_n", count=selected_cnt))
            self.ignore_selected_btn.configure(text=t("btn_ignore_selected_n", count=selected_cnt))
        else:
            self.add_selected_btn.configure(text=t("btn_add_selected"))
            self.ignore_selected_btn.configure(text=t("btn_ignore_selected"))

    def _hide_all_scan_slots(self) -> None:
        for i in range(self._scan_packed_count):
            self._scan_card_slots[i].cand = None
            self._scan_card_slots[i].frame.pack_forget()
        self._scan_packed_count = 0

    def _render_scan_results(self, *, keep_scroll: bool = False) -> None:
        if not self._scan_candidates:
            self._hide_all_scan_slots()
            self.scan_page_label.configure(text="")
            self.scan_prev_btn.configure(state="disabled")
            self.scan_next_btn.configure(state="disabled")
            self.scan_empty_label.configure(text=t("scanner_empty"))
            self.scan_empty_label.pack(pady=36)
            self._update_scan_selection_counts()
            return

        filtered = self._get_filtered_scan_candidates()
        total = len(filtered)
        total_pages = max(1, (total + SCAN_PAGE_SIZE - 1) // SCAN_PAGE_SIZE)
        self._scan_page = min(self._scan_page, total_pages - 1)

        self.scan_page_label.configure(
            text=t("page_full", cur=self._scan_page + 1, total=total_pages, count=total)
        )
        self.scan_prev_btn.configure(state="normal" if self._scan_page > 0 else "disabled")
        self.scan_next_btn.configure(state="normal" if (self._scan_page + 1) < total_pages else "disabled")

        if not filtered:
            self._hide_all_scan_slots()
            self.scan_empty_label.configure(text=t("scanner_filter_empty"))
            self.scan_empty_label.pack(pady=28)
            self._update_scan_selection_counts()
            return

        self.scan_empty_label.pack_forget()
        self._ensure_scan_card_pool()

        start = self._scan_page * SCAN_PAGE_SIZE
        displayed = filtered[start : start + SCAN_PAGE_SIZE]
        need_k = len(displayed)
        prev_k = self._scan_packed_count

        for idx, cand in enumerate(displayed):
            slot = self._scan_card_slots[idx]
            cb_disabled = cand.already_added or cand.ignored
            slot.updating = True
            slot.cand = cand
            slot.check_var.set((not cb_disabled) and (cand.path in self._selected_scan_paths))
            slot.updating = False
            slot.checkbox.configure(state="disabled" if cb_disabled else "normal")

            tags = [f"[{localize_category(cand.category)}]"]
            title_color = COLOR_MUTED if cb_disabled else COLOR_TEXT
            if cand.ignored:
                tags.append(t("tag_ignored"))
            elif cand.already_added:
                tags.append(t("tag_already_added"))
            else:
                if cand.likely_online:
                    tags.append(t("tag_online"))
                if cand.is_large:
                    tags.append(t("tag_large"))

            title_text = f"{cand.name}   {'  '.join(tags)}"
            slot.title_lbl.configure(
                text=title_text,
                text_color=COLOR_AMBER
                if (not cb_disabled and (cand.likely_online or cand.is_large))
                else title_color,
            )

            dt_str = (
                datetime.fromtimestamp(cand.last_modified).strftime("%Y-%m-%d %H:%M")
                if cand.last_modified
                else "-"
            )
            slot.sub_lbl.configure(
                text=t(
                    "scanner_item_sub",
                    path=cand.path,
                    files=cand.file_count,
                    size=format_bytes(cand.total_bytes),
                    date=dt_str,
                )
            )

            if cand.ignored:
                slot.action_btn.configure(
                    text=t("btn_unignore"),
                    fg_color=COLOR_PRIMARY,
                    hover_color=COLOR_PRIMARY_HOVER,
                )
                if not slot.action_visible:
                    slot.action_btn.grid(row=0, column=2, rowspan=2, padx=(4, 4), pady=8)
                    slot.action_visible = True
            elif cand.already_added:
                if slot.action_visible:
                    slot.action_btn.grid_remove()
                    slot.action_visible = False
            else:
                slot.action_btn.configure(
                    text=t("btn_ignore"),
                    fg_color=COLOR_AMBER,
                    hover_color=COLOR_AMBER_HOVER,
                )
                if not slot.action_visible:
                    slot.action_btn.grid(row=0, column=2, rowspan=2, padx=(4, 4), pady=8)
                    slot.action_visible = True

        if need_k > prev_k:
            for idx in range(prev_k, need_k):
                self._scan_card_slots[idx].frame.pack(fill="x", padx=4, pady=3)
        elif need_k < prev_k:
            for idx in range(need_k, prev_k):
                self._scan_card_slots[idx].cand = None
                self._scan_card_slots[idx].frame.pack_forget()
        self._scan_packed_count = need_k
        self.after_idle(self.scan_results_frame.refresh_scrollregion)

        if not keep_scroll:
            self._scroll_to_top(self.scan_results_frame)
        self._update_scan_selection_counts()

    def _sync_visible_scan_checkboxes(self) -> None:
        for slot in self._scan_card_slots[: self._scan_packed_count]:
            if slot.cand is not None:
                disabled = slot.cand.already_added or slot.cand.ignored
                slot.updating = True
                slot.check_var.set((not disabled) and (slot.cand.path in self._selected_scan_paths))
                slot.updating = False
        self._update_scan_selection_counts()

    def _select_all_visible_candidates(self) -> None:
        for cand in self._get_filtered_scan_candidates():
            if not cand.already_added and not cand.ignored:
                self._selected_scan_paths.add(cand.path)
        self._sync_visible_scan_checkboxes()

    def _select_non_online_candidates(self) -> None:
        self._selected_scan_paths.clear()
        for cand in self._get_filtered_scan_candidates():
            if not cand.already_added and not cand.ignored and not cand.likely_online and not cand.is_large:
                self._selected_scan_paths.add(cand.path)
        self._sync_visible_scan_checkboxes()

    def _select_online_only_candidates(self) -> None:
        self._selected_scan_paths.clear()
        for cand in self._get_filtered_scan_candidates():
            if not cand.already_added and not cand.ignored and cand.likely_online:
                self._selected_scan_paths.add(cand.path)
        self._sync_visible_scan_checkboxes()

    def _clear_scan_selection(self) -> None:
        self._selected_scan_paths.clear()
        self._sync_visible_scan_checkboxes()

    def _ignore_scan_candidate(self, cand: ScanCandidate) -> None:
        norm = os.path.normcase(os.path.normpath(cand.path))
        existing_norms = {os.path.normcase(os.path.normpath(p)) for p in self.config.ignored_scan_paths}
        if norm not in existing_norms:
            self.config.ignored_scan_paths.append(os.path.normpath(cand.path))
            self.config_manager.save(self.config)
            self.logger.info("Game ignored from scan: %s (%s)", cand.name, cand.path)
        cand.ignored = True
        self._selected_scan_paths.discard(cand.path)
        self._update_ignored_counter_and_render(keep_scroll=True)

    def _unignore_scan_candidate(self, cand: ScanCandidate) -> None:
        target_norm = os.path.normcase(os.path.normpath(cand.path))
        self.config.ignored_scan_paths = [
            p
            for p in self.config.ignored_scan_paths
            if os.path.normcase(os.path.normpath(p)) != target_norm
        ]
        self.config_manager.save(self.config)
        self.logger.info("Game removed from ignore list: %s", cand.name)
        cand.ignored = False
        self._update_ignored_counter_and_render(keep_scroll=True)

    def _ignore_selected_scan_candidates(self) -> None:
        ignored_now = 0
        existing_norms = {os.path.normcase(os.path.normpath(p)) for p in self.config.ignored_scan_paths}
        for cand in self._scan_candidates:
            if cand.ignored or cand.already_added:
                continue
            if cand.path in self._selected_scan_paths:
                norm = os.path.normcase(os.path.normpath(cand.path))
                if norm not in existing_norms:
                    self.config.ignored_scan_paths.append(os.path.normpath(cand.path))
                    existing_norms.add(norm)
                cand.ignored = True
                self._selected_scan_paths.discard(cand.path)
                ignored_now += 1
        if ignored_now == 0:
            messagebox.showinfo(t("no_selection_title"), t("no_selection_ignore_body"), parent=self)
            return
        self.config_manager.save(self.config)
        self.logger.info("%d game(s) permanently ignored from scan.", ignored_now)
        self._update_ignored_counter_and_render(keep_scroll=True)

    def _update_ignored_counter_and_render(self, *, keep_scroll: bool = False) -> None:
        self._update_scan_counters_only()
        self._render_scan_results(keep_scroll=keep_scroll)

    def _unique_game_name(self, base_name: str, category: str = "") -> str:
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
            if cand.path in self._selected_scan_paths:
                unique_name = self._unique_game_name(cand.name, cand.category)
                self.config.games.append(
                    GameEntry(
                        name=unique_name,
                        source_paths=[cand.path],
                        enabled=True,
                        notes=t("note_auto_scan", category=localize_category(cand.category)),
                    )
                )
                cand.already_added = True
                self._selected_scan_paths.discard(cand.path)
                added += 1

        if added == 0:
            messagebox.showinfo(t("no_selection_title"), t("no_selection_add_body"), parent=self)
            return

        self.config_manager.save(self.config)
        self.logger.info("Added %d game(s) from auto-scan.", added)
        self._update_ignored_counter_and_render(keep_scroll=True)
        messagebox.showinfo(t("games_added_title"), t("games_added_body", count=added), parent=self)

    # --------------------------------------------------------- History View
    def _build_history_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 10))
        ctk.CTkLabel(
            header,
            text=t("history_title"),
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
            text=t("lbl_select_game"),
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left", padx=(14, 8), pady=12)

        self.history_game_var = tk.StringVar(value="")
        self.history_game_menu = ctk.CTkOptionMenu(
            controls,
            variable=self.history_game_var,
            values=[t("history_no_games_opt")],
            width=280,
            height=34,
            command=lambda _v: self._render_history_versions(),
        )
        self.history_game_menu.pack(side="left", padx=4, pady=12)

        ctk.CTkButton(
            controls,
            text=t("btn_refresh"),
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
            font=self._f12,
            text_color=COLOR_AMBER,
        )
        self.history_status_label.pack(side="right", padx=14, pady=12)

        self.history_list_frame = FastScrollableFrame(view, fg_color="transparent")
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
            empty_opt = t("history_no_games_opt")
            self.history_game_menu.configure(values=[empty_opt])
            self.history_game_var.set(empty_opt)
        else:
            self.history_game_menu.configure(values=names)
            if self.history_game_var.get() not in names:
                self.history_game_var.set(names[0])
        self._render_history_versions()

    @staticmethod
    def _format_version_diff(ver: VersionInfo) -> str:
        if not ver.has_diff:
            return ""
        if ver.is_initial:
            return t("diff_initial", files=ver.file_count)
        if not ver.added_files and not ver.modified_files and not ver.removed_files:
            return t("diff_identical", unchanged=ver.unchanged_count)
        parts: list[str] = []
        if ver.added_files:
            parts.append(t("diff_added_n", count=len(ver.added_files)))
        if ver.modified_files:
            parts.append(t("diff_modified_n", count=len(ver.modified_files)))
        if ver.removed_files:
            parts.append(t("diff_removed_n", count=len(ver.removed_files)))
        if ver.unchanged_count > 0:
            parts.append(t("diff_unchanged_n", count=ver.unchanged_count))
        summary = t("diff_changes", parts=", ".join(parts))
        changed_names = ver.added_files + ver.modified_files + ver.removed_files
        if changed_names:
            preview = ", ".join(changed_names[:2])
            if len(changed_names) > 2:
                preview += f", +{len(changed_names) - 2}"
            summary += f"  ({preview})"
        return summary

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
                text=t("history_empty_game"),
                text_color=COLOR_MUTED,
            ).pack(pady=32)
            return

        self._history_render_gen += 1
        req_gen = self._history_render_gen
        targets_snapshot = list(self.config.backup_targets)
        data_dir = self.state_store.data_dir

        ctk.CTkLabel(
            self.history_list_frame,
            text=t("history_loading"),
            text_color=COLOR_MUTED,
            font=self._f12,
        ).pack(pady=32)

        def _worker():
            try:
                snap_cfg = AppConfig(backup_targets=targets_snapshot)
                engine = BackupEngine(snap_cfg, StateStore(data_dir), logger=self.logger)
                versions = engine.list_versions(game, include_diffs=True)
            except Exception as exc:
                self.logger.warning("Failed to load backup history for %s: %s", game.name, exc)
                self._safe_ui(lambda e=str(exc): self._apply_history_error(req_gen, e))
                return
            self._safe_ui(lambda: self._apply_history_versions(req_gen, game, versions))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_history_error(self, req_gen: int, err_msg: str) -> None:
        if req_gen != self._history_render_gen:
            return
        for w in self.history_list_frame.winfo_children():
            w.destroy()
        ctk.CTkLabel(
            self.history_list_frame,
            text=t("history_load_error", err=err_msg),
            text_color=COLOR_DANGER,
            font=self._f12,
        ).pack(pady=32)

    def _apply_history_versions(self, req_gen: int, game: GameEntry, versions: list[VersionInfo]) -> None:
        if req_gen != self._history_render_gen:
            return
        for w in self.history_list_frame.winfo_children():
            w.destroy()

        if not versions:
            ctk.CTkLabel(
                self.history_list_frame,
                text=t("history_empty_versions", name=game.name),
                text_color=COLOR_MUTED,
                font=self._f12,
            ).pack(pady=36)
            return

        for ver in versions:
            card = ctk.CTkFrame(
                self.history_list_frame,
                fg_color=COLOR_CARD,
                border_width=2 if ver.pinned else 1,
                border_color=COLOR_AMBER if ver.pinned else COLOR_BORDER,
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

            title_txt = t(
                "history_ver_title",
                ver=ver.version_name,
                files=ver.file_count,
                size=format_bytes(ver.total_bytes),
            )
            if ver.pinned:
                title_txt = f"{t('badge_pinned')}   •   {title_txt}"
            if ver.note:
                title_txt += t("history_ver_note", note=ver.note)

            ctk.CTkLabel(
                card,
                text=title_txt,
                anchor="w",
                font=self._f14b,
                text_color=COLOR_AMBER if ver.pinned else COLOR_TEXT,
            ).grid(row=0, column=1, sticky="ew", pady=(9, 2))

            short_hash = ver.content_hash[:10] if ver.content_hash else "—"
            sub_txt = t("history_ver_sub", path=ver.version_path, hash=short_hash)
            diff_line = self._format_version_diff(ver)
            if diff_line:
                sub_txt = f"{diff_line}\n{sub_txt}"
            ctk.CTkLabel(
                card,
                text=sub_txt,
                justify="left",
                anchor="w",
                font=self._f11,
                text_color=COLOR_MUTED,
            ).grid(row=1, column=1, sticky="ew", pady=(0, 9))

            ctk.CTkButton(
                card,
                text=t("btn_unpin") if ver.pinned else t("btn_pin"),
                width=78,
                height=30,
                fg_color=COLOR_PRIMARY if ver.pinned else COLOR_NEUTRAL_BTN,
                hover_color=COLOR_PRIMARY_HOVER if ver.pinned else COLOR_NEUTRAL_HOVER,
                text_color="#ffffff" if ver.pinned else COLOR_TEXT,
                font=self._f12b if ver.pinned else self._f12,
                command=lambda v=ver: self._toggle_version_pin(v),
            ).grid(row=0, column=2, rowspan=2, padx=3, pady=10)

            ctk.CTkButton(
                card,
                text=t("btn_note"),
                width=58,
                height=30,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda v=ver: self._open_version_note_dialog(v),
            ).grid(row=0, column=3, rowspan=2, padx=3, pady=10)

            ctk.CTkButton(
                card,
                text=t("btn_open"),
                width=54,
                height=30,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f12,
                command=lambda p=ver.version_path: _open_in_explorer(p),
            ).grid(row=0, column=4, rowspan=2, padx=3, pady=10)

            ctk.CTkButton(
                card,
                text=t("btn_restore"),
                width=86,
                height=30,
                fg_color=COLOR_AMBER,
                hover_color=COLOR_AMBER_HOVER,
                font=self._f12b,
                command=lambda v=ver: self._restore_version_prompt(v),
            ).grid(row=0, column=5, rowspan=2, padx=3, pady=10)

            ctk.CTkButton(
                card,
                text=t("btn_delete"),
                width=54,
                height=30,
                fg_color=COLOR_DANGER,
                hover_color=COLOR_DANGER_HOVER,
                font=self._f12,
                command=lambda v=ver: self._delete_version_prompt(v),
            ).grid(row=0, column=6, rowspan=2, padx=(3, 12), pady=10)

        self.after_idle(self.history_list_frame.refresh_scrollregion)

    def _delete_version_prompt(self, version: VersionInfo) -> None:
        if self._busy_restore or self._busy_backup:
            messagebox.showinfo(t("busy_title"), t("busy_body"), parent=self)
            return
        if version.pinned:
            messagebox.showwarning(t("delete_ver_title"), t("err_delete_pinned_version"), parent=self)
            return

        engine = BackupEngine(self.config, self.state_store, logger=self.logger)
        has_sib = engine.has_sibling_version(version)
        game = next((g for g in self.config.games if g.name == version.game_name), None)
        gid = game.id if game else None

        def _do_delete(sync_all: bool) -> None:
            ok, _cnt, msg = engine.delete_version(
                version,
                game_id=gid,
                sync_across_targets=sync_all,
            )
            if ok:
                self.history_status_label.configure(text=msg, text_color=COLOR_PRIMARY)
                self._render_history_versions()
                self._refresh_target_usage_async(force=True)
            else:
                messagebox.showerror(t("msg_error"), msg, parent=self)

        DeleteVersionDialog(self, version, has_sibling=has_sib, on_confirm=_do_delete)

    def _toggle_version_pin(self, version: VersionInfo) -> None:
        engine = BackupEngine(self.config, self.state_store, logger=self.logger)
        new_pin = not version.pinned
        try:
            engine.update_version_metadata(
                version.version_path,
                pinned=new_pin,
                sync_across_targets=True,
                game_name=version.game_name,
            )
        except BackupLockError as exc:
            messagebox.showinfo(t("busy_title"), str(exc), parent=self)
            return
        self.logger.info(
            "[%s] Version %s %s",
            version.game_name,
            version.version_name,
            "pinned" if new_pin else "unpinned",
        )
        self._render_history_versions()
        self._refresh_target_usage_async(force=True)

    def _open_version_note_dialog(self, version: VersionInfo) -> None:
        def _on_saved(pinned: bool, note: str) -> None:
            engine = BackupEngine(self.config, self.state_store, logger=self.logger)
            try:
                engine.update_version_metadata(
                    version.version_path,
                    pinned=pinned,
                    note=note,
                    sync_across_targets=True,
                    game_name=version.game_name,
                )
            except BackupLockError as exc:
                messagebox.showinfo(t("busy_title"), str(exc), parent=self)
                return
            self.logger.info(
                "[%s] Version %s updated (pinned=%s, note=%r)",
                version.game_name,
                version.version_name,
                pinned,
                note,
            )
            self._render_history_versions()
            self._refresh_target_usage_async(force=True)

        VersionNoteDialog(self, version, on_save=_on_saved)

    def _restore_version_prompt(self, version: VersionInfo) -> None:
        if self._busy_restore or self._busy_backup:
            messagebox.showinfo(t("busy_title"), t("busy_body"), parent=self)
            return

        RestoreConfirmDialog(
            self,
            version,
            on_confirm=lambda clean, adapt: self._start_restore(
                version,
                clean_restore=clean,
                adapt_paths=adapt,
            ),
        )

    def _start_restore(
        self,
        version: VersionInfo,
        *,
        clean_restore: bool = False,
        adapt_paths: bool = True,
    ) -> None:
        self._busy_restore = True
        self.history_status_label.configure(
            text=t("restore_in_progress", game=version.game_name),
            text_color=COLOR_AMBER,
        )

        def _worker():
            engine = BackupEngine(self.config, self.state_store, logger=self.logger)
            res = engine.restore_version(
                version,
                create_safety_backup=True,
                clean_restore=clean_restore,
                adapt_paths=adapt_paths,
            )
            self._safe_ui(lambda: self._on_restore_finished(res))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_restore_finished(self, res: RestoreResult) -> None:
        self._busy_restore = False
        if res.success:
            self.history_status_label.configure(text=t("restore_done_status"), text_color=COLOR_PRIMARY)
            messagebox.showinfo(t("restore_success_title"), res.message, parent=self)
        else:
            self.history_status_label.configure(text=t("restore_failed_status"), text_color=COLOR_DANGER)
            messagebox.showerror(t("restore_error_title"), res.message, parent=self)

    # -------------------------------------------------------- Settings View
    def _build_settings_view(self) -> ctk.CTkFrame:
        view = ctk.CTkFrame(self.content_host, fg_color=COLOR_BG)
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            view,
            text=t("settings_title"),
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).grid(row=0, column=0, sticky="w", padx=24, pady=(20, 10))

        scroll = FastScrollableFrame(view, fg_color="transparent")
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
            text=t("sched_card_title"),
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            sched_card,
            text=t("sched_card_desc"),
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 10))

        self.sched_detail_label = ctk.CTkLabel(
            sched_card,
            text=t("sidebar_checking"),
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLOR_MUTED,
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self.sched_detail_label.pack(anchor="w", padx=16, pady=(0, 10))

        sched_inputs = ctk.CTkFrame(sched_card, fg_color="transparent")
        sched_inputs.pack(fill="x", padx=16, pady=(0, 8))

        ctk.CTkLabel(
            sched_inputs,
            text=t("lbl_delay_minutes"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.delay_entry = ctk.CTkEntry(sched_inputs, width=64, height=32)
        self.delay_entry.pack(side="left", padx=(8, 20))

        ctk.CTkLabel(
            sched_inputs,
            text=t("lbl_repeat_hours"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.repeat_hours_entry = ctk.CTkEntry(sched_inputs, width=64, height=32)
        self.repeat_hours_entry.pack(side="left", padx=(8, 0))

        sched_row = ctk.CTkFrame(sched_card, fg_color="transparent")
        sched_row.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkButton(
            sched_row,
            text=t("btn_install_task"),
            height=34,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f12b,
            command=self._install_scheduler_task,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            sched_row,
            text=t("btn_test_task"),
            height=34,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._run_scheduler_task_now,
        ).pack(side="left", padx=4)

        ctk.CTkButton(
            sched_row,
            text=t("btn_uninstall_task"),
            height=34,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            command=self._uninstall_scheduler_task,
        ).pack(side="left", padx=4)

        self.sched_repair_btn = ctk.CTkButton(
            sched_row,
            text=t("btn_repair_task"),
            height=34,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            font=self._f12b,
            command=self._repair_scheduler_task,
        )

        # Section 2: Backup Targets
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
            text=t("targets_card_title"),
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        ctk.CTkButton(
            t_hdr,
            text=t("btn_add_target"),
            width=116,
            height=30,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            command=self._add_target_row_via_dialog,
        ).pack(side="right")

        self.targets_container = ctk.CTkFrame(targets_card, fg_color="transparent")
        self.targets_container.pack(fill="x", padx=16, pady=(0, 14))

        # Section 3: Versioning, Filters, Hardlinks, Notifications & Language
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
            text=t("gen_card_title"),
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(14, 10))

        row1 = ctk.CTkFrame(gen_card, fg_color="transparent")
        row1.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(
            row1,
            text=t("lbl_max_versions"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.max_versions_entry = ctk.CTkEntry(row1, width=70, height=32)
        self.max_versions_entry.pack(side="left", padx=10)
        ctk.CTkLabel(
            row1,
            text=t("lbl_max_versions_hint"),
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(side="left")

        row2 = ctk.CTkFrame(gen_card, fg_color="transparent")
        row2.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(
            row2,
            text=t("lbl_size_warn"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.size_warn_entry = ctk.CTkEntry(row2, width=90, height=32)
        self.size_warn_entry.pack(side="left", padx=10)

        row3 = ctk.CTkFrame(gen_card, fg_color="transparent")
        row3.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(
            row3,
            text=t("lbl_min_free"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.min_free_entry = ctk.CTkEntry(row3, width=90, height=32)
        self.min_free_entry.pack(side="left", padx=10)
        ctk.CTkLabel(
            row3,
            text=t("lbl_min_free_hint"),
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(side="left")

        ctk.CTkLabel(
            gen_card,
            text=t("lbl_global_excludes"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(10, 4))
        self.global_excludes_entry = ctk.CTkEntry(gen_card, height=34)
        self.global_excludes_entry.pack(fill="x", padx=16, pady=(0, 10))

        self.use_hardlinks_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            gen_card,
            text=t("sw_use_hardlinks"),
            variable=self.use_hardlinks_var,
            progress_color=COLOR_PRIMARY,
        ).pack(anchor="w", padx=16, pady=4)

        self.notify_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            gen_card,
            text=t("sw_show_notifications"),
            variable=self.notify_var,
            progress_color=COLOR_PRIMARY,
        ).pack(anchor="w", padx=16, pady=4)

        self.silent_unchanged_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            gen_card,
            text=t("sw_silent_unchanged"),
            variable=self.silent_unchanged_var,
            progress_color=COLOR_PRIMARY,
        ).pack(anchor="w", padx=16, pady=4)

        appearance_row = ctk.CTkFrame(gen_card, fg_color="transparent")
        appearance_row.pack(fill="x", padx=16, pady=(10, 14))
        ctk.CTkLabel(
            appearance_row,
            text=t("lbl_theme"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.theme_var = tk.StringVar(value=self.config.appearance_mode)
        ctk.CTkOptionMenu(
            appearance_row,
            variable=self.theme_var,
            values=["dark", "light", "system"],
            width=110,
            command=lambda m: ctk.set_appearance_mode(m),
        ).pack(side="left", padx=(10, 24))

        ctk.CTkLabel(
            appearance_row,
            text=t("lbl_language"),
            font=self._f12,
            text_color=COLOR_TEXT,
        ).pack(side="left")
        self.settings_lang_var = tk.StringVar(value=language_code_to_label(self.config.language))
        ctk.CTkOptionMenu(
            appearance_row,
            variable=self.settings_lang_var,
            values=list(SUPPORTED_LANGUAGES.values()),
            width=120,
            command=self._change_language,
        ).pack(side="left", padx=10)

        # Section 4: Portable Profile Export / Import
        profile_card = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD,
            border_width=1,
            border_color=COLOR_BORDER,
            corner_radius=12,
        )
        profile_card.pack(fill="x", padx=4, pady=(0, 12))

        ctk.CTkLabel(
            profile_card,
            text=t("profile_card_title"),
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(anchor="w", padx=16, pady=(14, 4))
        ctk.CTkLabel(
            profile_card,
            text=t("profile_card_desc"),
            justify="left",
            anchor="w",
            wraplength=850,
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 10))

        prof_btns = ctk.CTkFrame(profile_card, fg_color="transparent")
        prof_btns.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkButton(
            prof_btns,
            text=t("btn_export_profile"),
            height=34,
            fg_color=COLOR_BLUE,
            hover_color=COLOR_BLUE_HOVER,
            font=self._f12b,
            command=self._export_profile_dialog,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            prof_btns,
            text=t("btn_import_profile"),
            height=34,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f12b,
            command=lambda: self._import_profile_dialog(merge=True),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            prof_btns,
            text=t("btn_import_replace"),
            height=34,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            font=self._f12,
            command=lambda: self._import_profile_dialog(merge=False),
        ).pack(side="left")

        # Section 5: Ignored / Excluded Games from Auto-Scan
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
            text=t("ignored_card_title"),
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")
        ctk.CTkButton(
            ig_hdr,
            text=t("btn_add_ignored"),
            width=132,
            height=30,
            fg_color=COLOR_AMBER,
            hover_color=COLOR_AMBER_HOVER,
            command=self._add_ignored_folder_via_dialog,
        ).pack(side="right")

        ctk.CTkLabel(
            ignored_card,
            text=t("ignored_card_desc"),
            font=self._f12,
            text_color=COLOR_MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 8))

        self.ignored_container = ctk.CTkFrame(ignored_card, fg_color="transparent")
        self.ignored_container.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkButton(
            scroll,
            text=t("btn_save_settings"),
            height=40,
            width=180,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=self._f14b,
            command=self._save_settings,
        ).pack(anchor="e", padx=6, pady=(4, 16))
        return view

    def _populate_settings_form(self) -> None:
        self.delay_entry.delete(0, "end")
        self.delay_entry.insert(0, str(self.config.startup_delay_minutes))

        self.repeat_hours_entry.delete(0, "end")
        self.repeat_hours_entry.insert(0, str(self.config.repeat_interval_hours))

        self.max_versions_entry.delete(0, "end")
        self.max_versions_entry.insert(0, str(self.config.max_versions))

        self.size_warn_entry.delete(0, "end")
        self.size_warn_entry.insert(0, str(self.config.size_warning_mb))

        self.min_free_entry.delete(0, "end")
        self.min_free_entry.insert(0, str(self.config.min_free_space_mb))

        self.global_excludes_entry.delete(0, "end")
        self.global_excludes_entry.insert(0, ", ".join(self.config.global_exclude_patterns))

        self.use_hardlinks_var.set(self.config.use_hardlinks)
        self.notify_var.set(self.config.show_notifications)
        self.silent_unchanged_var.set(self.config.silent_when_unchanged)
        self.theme_var.set(self.config.appearance_mode)
        self.settings_lang_var.set(language_code_to_label(self.config.language))

        self._render_target_rows(self.config.backup_targets)
        self._render_ignored_rows()

    def _export_profile_dialog(self) -> None:
        default_name = f"SaveGuard_Profile_{datetime.now().strftime('%Y-%m-%d')}.json"
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title=t("dialog_export_profile"),
            initialfile=default_name,
            defaultextension=".json",
            filetypes=[("JSON Profile", "*.json")],
        )
        if not chosen:
            return
        try:
            payload = export_portable_profile(self.config, chosen)
            self.logger.info("Portable profile exported to: %s", chosen)
            messagebox.showinfo(
                t("profile_exported_title"),
                t(
                    "profile_exported_body",
                    games=len(payload.get("games", [])),
                    ignored=len(payload.get("ignored_scan_paths", [])),
                    path=chosen,
                ),
                parent=self,
            )
        except Exception as exc:
            messagebox.showerror(t("msg_error"), str(exc), parent=self)

    def _import_profile_dialog(self, *, merge: bool = True) -> None:
        if not merge:
            ok = messagebox.askyesno(
                t("btn_import_replace"),
                t("profile_import_replace_confirm"),
                parent=self,
            )
            if not ok:
                return

        chosen = filedialog.askopenfilename(
            parent=self,
            title=t("dialog_import_profile"),
            filetypes=[("JSON Profile", "*.json")],
        )
        if not chosen:
            return
        try:
            added_games, added_ignored = import_portable_profile(
                self.config,
                chosen,
                merge=merge,
                import_settings=not merge,
            )
            self.config_manager.save(self.config)
            self.logger.info(
                "Portable profile imported (merge=%s): +%d games, +%d ignored",
                merge,
                added_games,
                added_ignored,
            )
            self._populate_settings_form()
            self._refresh_games_view(force_usage=True)
            messagebox.showinfo(
                t("profile_imported_title"),
                t("profile_imported_body", games=added_games, ignored=added_ignored),
                parent=self,
            )
        except Exception as exc:
            messagebox.showerror(t("msg_error"), str(exc), parent=self)

    def _render_ignored_rows(self) -> None:
        for w in self.ignored_container.winfo_children():
            w.destroy()
        if not self.config.ignored_scan_paths:
            ctk.CTkLabel(
                self.ignored_container,
                text=t("ignored_empty"),
                font=self._f12,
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
                font=self._f12,
                text_color=COLOR_TEXT,
            ).pack(side="left", fill="x", expand=True, padx=10, pady=6)
            ctk.CTkButton(
                row,
                text=t("btn_unignore_list"),
                width=102,
                height=26,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                font=self._f11,
                command=lambda p=path_str: self._remove_ignored_path(p),
            ).pack(side="right", padx=6, pady=4)

    def _add_ignored_folder_via_dialog(self) -> None:
        chosen = filedialog.askdirectory(parent=self, title=t("dialog_pick_ignored"))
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
            p
            for p in self.config.ignored_scan_paths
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
                text=t("btn_browse"),
                width=82,
                height=34,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                command=lambda e=entry: self._browse_target_into(e),
            ).pack(side="left", padx=3)

            ctk.CTkButton(
                row,
                text=t("btn_open"),
                width=52,
                height=34,
                fg_color=COLOR_NEUTRAL_BTN,
                hover_color=COLOR_NEUTRAL_HOVER,
                text_color=COLOR_TEXT,
                command=lambda e=entry: _open_in_explorer(e.get()),
            ).pack(side="left", padx=3)

            if len(targets) > 1:
                ctk.CTkButton(
                    row,
                    text=t("btn_remove"),
                    width=68,
                    height=34,
                    fg_color=COLOR_DANGER,
                    hover_color=COLOR_DANGER_HOVER,
                    command=lambda i=idx: self._remove_target_row(i),
                ).pack(side="left", padx=(3, 0))

    def _browse_target_into(self, entry: ctk.CTkEntry) -> None:
        chosen = filedialog.askdirectory(parent=self, title=t("dialog_pick_target"))
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, os.path.normpath(chosen))

    def _add_target_row_via_dialog(self) -> None:
        current = [e.get().strip() for e in self._target_entries if e.get().strip()]
        chosen = filedialog.askdirectory(parent=self, title=t("dialog_pick_new_target"))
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
        for tgt in raw_targets:
            key = os.path.normcase(tgt)
            if key not in seen_t:
                seen_t.add(key)
                targets.append(tgt)

        if not targets:
            messagebox.showwarning(t("err_invalid_setting"), t("err_need_one_target"), parent=self)
            return

        for tgt in targets:
            for g in self.config.games:
                for sp in g.source_paths:
                    if paths_overlap(sp, tgt):
                        messagebox.showwarning(
                            t("err_target_overlap_title"),
                            t("err_target_overlap_body", game=g.name, tgt=tgt, src=sp),
                            parent=self,
                        )
                        return

        try:
            total_versions = max(1, int(self.max_versions_entry.get().strip()))
            keep_old = total_versions - 1
            delay_min = max(1, int(self.delay_entry.get().strip()))
            repeat_hours = max(0, int(self.repeat_hours_entry.get().strip()))
            size_warn = max(1, int(self.size_warn_entry.get().strip()))
            min_free = max(0, int(self.min_free_entry.get().strip()))
        except ValueError:
            messagebox.showwarning(
                t("err_invalid_numbers_title"),
                t("err_invalid_numbers_body"),
                parent=self,
            )
            return

        excludes = [p.strip() for p in self.global_excludes_entry.get().split(",") if p.strip()]

        self.config.backup_targets = targets
        self.config.keep_old_versions = keep_old
        self.config.startup_delay_minutes = delay_min
        self.config.repeat_interval_hours = repeat_hours
        self.config.size_warning_mb = size_warn
        self.config.min_free_space_mb = min_free
        self.config.global_exclude_patterns = excludes
        self.config.use_hardlinks = bool(self.use_hardlinks_var.get())
        self.config.show_notifications = self.notify_var.get()
        self.config.silent_when_unchanged = self.silent_unchanged_var.get()
        self.config.appearance_mode = self.theme_var.get()
        self.config.language = language_label_to_code(self.settings_lang_var.get())
        self.config_manager.save(self.config)
        self.logger.info("Settings saved.")

        extra_msg = ""
        if self._task_status.installed and (
            self._task_status.delay_minutes != delay_min
            or self._task_status.repeat_interval_hours != repeat_hours
            or self._task_health.needs_repair
        ):
            ok_sched, sched_msg = install_task(
                delay_minutes=delay_min,
                repeat_interval_hours=repeat_hours,
                language=self.config.language,
            )
            if ok_sched:
                if repeat_hours > 0:
                    extra_msg = t("settings_sched_synced_repeat", delay=delay_min, hours=repeat_hours)
                else:
                    extra_msg = t("settings_sched_synced", delay=delay_min)
                self._refresh_task_status_async()
            else:
                extra_msg = t("settings_sched_sync_fail", msg=sched_msg)
        elif self.data_dir is None:
            update_launcher_language(self.config.language)

        messagebox.showinfo(t("msg_saved_title"), t("settings_saved_body") + extra_msg, parent=self)
        self._refresh_games_view(force_usage=True)

    def _refresh_task_status_async(self) -> None:
        last_run_at = self.state_store.last_run_at
        rep_hours = self.config.repeat_interval_hours

        def _worker():
            st = get_task_status()
            health = evaluate_task_health(
                st,
                last_run_at=last_run_at,
                repeat_interval_hours=rep_hours,
            )
            self._safe_ui(lambda: self._apply_task_status(st, health))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_task_status(self, st: TaskStatus, health: TaskHealth) -> None:
        self._task_status = st
        self._task_health = health
        self._task_status_loaded = True
        self._update_scheduler_badges()

    @staticmethod
    def _compact_sched_time(ts: str | None) -> str:
        if not ts:
            return ""
        clean = ts.replace("T", " ").strip()
        today = datetime.now().strftime("%Y-%m-%d")
        if clean.startswith(today) and len(clean) >= 16:
            return clean[11:16]
        return clean[:16]

    def _update_scheduler_badges(self) -> None:
        if not self._task_status_loaded:
            self.sidebar_task_card.configure(border_color=COLOR_BORDER)
            self.sidebar_task_label.configure(text=t("sidebar_checking"), text_color=COLOR_MUTED)
            self.kpi_sched_val.configure(text=t("sidebar_checking"), text_color=COLOR_MUTED)
            self.kpi_sched_sub.configure(text="")
            self.sched_detail_label.configure(text=t("sidebar_checking"), text_color=COLOR_MUTED)
            self.task_health_banner.grid_remove()
            self.sched_repair_btn.pack_forget()
            return

        st = self._task_status
        health = self._task_health

        # Re-check backup freshness cheaply after local runs without probing disk paths on UI thread
        stale_now = compute_stale_backup_hours(
            self.state_store.last_run_at,
            self.config.repeat_interval_hours,
        )
        effective_status = health.status
        if effective_status == "warning" and health.issues == ["stale_backup"] and stale_now is None:
            effective_status = "ok"

        if not st.installed:
            self.sidebar_task_card.configure(border_color=COLOR_BORDER)
            self.sidebar_task_label.configure(text=t("sched_inactive_short"), text_color=COLOR_AMBER)
            self.kpi_sched_val.configure(text=t("sched_inactive_short"), text_color=COLOR_AMBER)
            self.kpi_sched_sub.configure(text=t("sched_inactive_sub"))
            self.sched_detail_label.configure(text=t("sched_detail_inactive"), text_color=COLOR_AMBER)
            self.task_health_banner.grid_remove()
            self.sched_repair_btn.pack_forget()
            return

        delay = st.delay_minutes or self.config.startup_delay_minutes
        rep = st.repeat_interval_hours
        last_s = self._compact_sched_time(st.last_run_time)
        next_s = self._compact_sched_time(st.next_run_time)
        if last_s and next_s:
            timing_txt = t("sched_last_and_next", last=last_s, next=next_s)
        elif next_s:
            timing_txt = t("sched_next_run", time=next_s)
        elif last_s:
            timing_txt = t("sched_last_run", time=last_s)
        else:
            timing_txt = t("sched_next_logon")

        mode_tag = t("sched_launcher_active_tag") if health.uses_launcher else t("sched_launcher_legacy_tag")
        extra_lines: list[str] = []
        if health.target_dir:
            extra_lines.append(t("sched_target_label", path=health.target_dir))
        if health.result_hint:
            extra_lines.append(t("sched_result_label", hint=health.result_hint))

        if effective_status == "error":
            self.sidebar_task_card.configure(border_color=COLOR_DANGER)
            self.sidebar_task_label.configure(text=t("sched_error_short"), text_color=COLOR_DANGER)
            self.kpi_sched_val.configure(text=t("sched_error_kpi"), text_color=COLOR_DANGER)
            self.kpi_sched_sub.configure(text=(health.result_hint or health.summary)[:70])
            detail_lines = [t("sched_detail_issue", state=t("sched_error_kpi").upper(), detail=health.detail)]
            detail_lines.extend(extra_lines)
            self.sched_detail_label.configure(text="\n".join(detail_lines), text_color=COLOR_DANGER)

            self.task_health_banner.configure(border_color=COLOR_DANGER)
            self.task_banner_title.configure(text=t("sched_banner_error_title"), text_color=COLOR_DANGER)
            self.task_banner_detail.configure(text=health.detail or health.result_hint)
            self.task_banner_repair_btn.configure(fg_color=COLOR_DANGER, hover_color=COLOR_DANGER_HOVER)
            if health.needs_repair:
                self.task_banner_repair_btn.pack(side="left", padx=(0, 6))
                self.sched_repair_btn.configure(fg_color=COLOR_DANGER, hover_color=COLOR_DANGER_HOVER)
                self.sched_repair_btn.pack(side="left", padx=4)
            else:
                self.task_banner_repair_btn.pack_forget()
                self.sched_repair_btn.pack_forget()
            if "last_run_failed" in health.issues:
                self.task_banner_secondary_btn.configure(
                    text=t("btn_open_logs"),
                    command=lambda: self._show_tab("logs"),
                )
            else:
                self.task_banner_secondary_btn.configure(
                    text=t("btn_open_schedule"),
                    command=lambda: self._show_tab("settings"),
                )
            self.task_health_banner.grid()
            return

        if effective_status in ("disabled", "warning"):
            is_dis = (effective_status == "disabled")
            self.sidebar_task_card.configure(border_color=COLOR_AMBER)
            self.sidebar_task_label.configure(
                text=t("sched_disabled_short" if is_dis else "sched_warning_short"),
                text_color=COLOR_AMBER,
            )
            self.kpi_sched_val.configure(
                text=t("sched_disabled_kpi" if is_dis else "sched_warning_kpi"),
                text_color=COLOR_AMBER,
            )
            self.kpi_sched_sub.configure(text=(health.summary or timing_txt)[:70])
            state_lbl = t("sched_disabled_kpi" if is_dis else "sched_warning_kpi").upper()
            detail_lines = [t("sched_detail_issue", state=state_lbl, detail=health.detail)]
            detail_lines.extend(extra_lines)
            self.sched_detail_label.configure(text="\n".join(detail_lines), text_color=COLOR_AMBER)

            self.task_health_banner.configure(border_color=COLOR_AMBER)
            self.task_banner_title.configure(
                text=t("sched_banner_disabled_title" if is_dis else "sched_banner_warn_title"),
                text_color=COLOR_AMBER,
            )
            self.task_banner_detail.configure(text=health.detail or timing_txt)
            self.task_banner_repair_btn.configure(fg_color=COLOR_AMBER, hover_color=COLOR_AMBER_HOVER)
            if health.needs_repair:
                self.task_banner_repair_btn.pack(side="left", padx=(0, 6))
                self.sched_repair_btn.configure(fg_color=COLOR_AMBER, hover_color=COLOR_AMBER_HOVER)
                self.sched_repair_btn.pack(side="left", padx=4)
            else:
                self.task_banner_repair_btn.pack_forget()
                self.sched_repair_btn.pack_forget()
            if "last_run_failed" in health.issues:
                self.task_banner_secondary_btn.configure(
                    text=t("btn_open_logs"),
                    command=lambda: self._show_tab("logs"),
                )
            else:
                self.task_banner_secondary_btn.configure(
                    text=t("btn_open_schedule"),
                    command=lambda: self._show_tab("settings"),
                )
            self.task_health_banner.grid()
            return

        # Healthy ("ok" or "running")
        self.sidebar_task_card.configure(border_color=COLOR_BORDER)
        self.task_health_banner.grid_remove()
        self.sched_repair_btn.pack_forget()
        if rep > 0:
            sidebar_txt = (
                t("sched_running_short")
                if effective_status == "running"
                else t("sched_active_short_repeat", delay=delay, hours=rep)
            )
            if next_s:
                sidebar_txt += f"\n{t('sched_next_run', time=next_s)}"
            self.sidebar_task_label.configure(text=sidebar_txt, text_color=COLOR_PRIMARY)
            self.kpi_sched_val.configure(
                text=t("sched_active_kpi_repeat", delay=delay, hours=rep),
                text_color=COLOR_PRIMARY,
            )
            base_detail = t("sched_detail_active_repeat", delay=delay, hours=rep, last=timing_txt)
        else:
            sidebar_txt = (
                t("sched_running_short")
                if effective_status == "running"
                else t("sched_active_short", delay=delay)
            )
            self.sidebar_task_label.configure(text=sidebar_txt, text_color=COLOR_PRIMARY)
            self.kpi_sched_val.configure(text=t("sched_active_kpi", delay=delay), text_color=COLOR_PRIMARY)
            base_detail = t("sched_detail_active", delay=delay, last=timing_txt)

        detail_lines = [f"{base_detail}  •  {mode_tag}"]
        detail_lines.extend(extra_lines)
        self.sched_detail_label.configure(text="\n".join(detail_lines), text_color=COLOR_PRIMARY)
        self.kpi_sched_sub.configure(text=timing_txt)

    def _repair_scheduler_task(self) -> None:
        delay = max(1, int(self._task_status.delay_minutes or self.config.startup_delay_minutes or 5))
        repeat_hours = max(0, int(self._task_status.repeat_interval_hours or self.config.repeat_interval_hours or 0))
        self.config.startup_delay_minutes = delay
        self.config.repeat_interval_hours = repeat_hours
        self.config_manager.save(self.config)
        ok, msg = install_task(
            delay_minutes=delay,
            repeat_interval_hours=repeat_hours,
            language=self.config.language,
        )
        if ok:
            self.logger.info(msg)
            messagebox.showinfo(t("task_repaired_title"), msg, parent=self)
        else:
            self.logger.error(msg)
            messagebox.showerror(t("task_error_title"), msg, parent=self)
        self._refresh_task_status_async()

    def _install_scheduler_task(self) -> None:
        try:
            delay = max(1, int(self.delay_entry.get().strip()))
            repeat_hours = max(0, int(self.repeat_hours_entry.get().strip()))
        except ValueError:
            messagebox.showwarning(t("err_invalid_numbers_title"), t("err_invalid_delay_body"), parent=self)
            return

        self.config.startup_delay_minutes = delay
        self.config.repeat_interval_hours = repeat_hours
        self.config_manager.save(self.config)
        ok, msg = install_task(
            delay_minutes=delay,
            repeat_interval_hours=repeat_hours,
            language=self.config.language,
        )
        if ok:
            self.logger.info(msg)
            messagebox.showinfo(t("task_installed_title"), msg, parent=self)
        else:
            self.logger.error(msg)
            messagebox.showerror(t("task_error_title"), msg, parent=self)
        self._refresh_task_status_async()

    def _uninstall_scheduler_task(self) -> None:
        ok, msg = uninstall_task()
        if ok:
            self.logger.info(msg)
            messagebox.showinfo(t("task_removed_title"), msg, parent=self)
        else:
            messagebox.showwarning(t("msg_info"), msg, parent=self)
        self._refresh_task_status_async()

    def _run_scheduler_task_now(self) -> None:
        ok, msg = run_task_now()
        if ok:
            messagebox.showinfo(t("task_test_title"), msg, parent=self)
        else:
            messagebox.showerror(t("msg_error"), msg, parent=self)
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
            text=t("logs_title"),
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=COLOR_TEXT,
        ).pack(side="left")

        ctk.CTkButton(
            header,
            text=t("btn_clear"),
            width=84,
            height=32,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER_HOVER,
            command=self._clear_logs,
        ).pack(side="right", padx=(6, 0))
        ctk.CTkButton(
            header,
            text=t("btn_open_folder"),
            width=102,
            height=32,
            fg_color=COLOR_NEUTRAL_BTN,
            hover_color=COLOR_NEUTRAL_HOVER,
            text_color=COLOR_TEXT,
            command=lambda: _open_in_explorer(str(self.config_manager.data_dir)),
        ).pack(side="right", padx=6)
        ctk.CTkButton(
            header,
            text=t("btn_refresh"),
            width=84,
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
                max_tail_bytes = 128 * 1024
                with log_path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    offset = max(0, size - max_tail_bytes)
                    fh.seek(offset)
                    raw = fh.read()
                text = raw.decode("utf-8", errors="replace")
                lines = text.splitlines()
                if offset > 0 and lines:
                    lines = lines[1:]  # Drop potentially truncated leading line
                tail = "\n".join(lines[-400:])
                self.logs_textbox.insert("1.0", tail or t("logs_empty"))
                self.logs_textbox.see("end")
            except OSError as exc:
                self.logs_textbox.insert("1.0", t("logs_read_error", err=exc))
        else:
            self.logs_textbox.insert("1.0", t("logs_empty"))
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
