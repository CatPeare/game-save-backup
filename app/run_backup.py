"""Headless CLI and silent background entry point for SaveGuard."""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import sys
import traceback

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.backup_engine import BackupEngine
from src.config import BackupLockError, ConfigManager, StateStore, setup_logger
from src.i18n import set_language, t
from src.notifier import show_windows_toast
from src.scheduler import LAUNCHER_ERROR_LOG_NAME, get_launcher_dir


def _record_fallback_crash(exc: BaseException) -> None:
    """Best-effort crash log in `%LOCALAPPDATA%\\SaveGuard\\launcher_errors.log` if app logger fails."""
    try:
        err_dir = get_launcher_dir()
        err_dir.mkdir(parents=True, exist_ok=True)
        err_path = err_dir / LAUNCHER_ERROR_LOG_NAME
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with err_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] Unhandled crash in run_backup.py: {exc}\n")
            fh.write(traceback.format_exc())
            fh.write("\n")
    except Exception:
        pass


def format_notification(results) -> tuple[str, str] | None:
    """Build a concise localized Windows toast message from backup results."""
    backed = [r.game_name for r in results if r.any_backed_up]
    errors = [r.game_name for r in results if r.any_error]

    if not backed and not errors:
        return None

    parts: list[str] = []
    if backed:
        preview = ", ".join(backed[:4])
        if len(backed) > 4:
            preview += f" (+{len(backed) - 4})"
        parts.append(t("toast_backed_up", count=len(backed), names=preview))
    if errors:
        preview_err = ", ".join(errors[:3])
        parts.append(t("toast_errors", count=len(errors), names=preview_err))

    title = t("toast_title_ok") if not errors else t("toast_title_warn")
    return title, "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    notify_requested = "--notify" in raw_argv
    silent_requested = "--silent" in raw_argv
    logger = None
    config = None

    try:
        parser = argparse.ArgumentParser(
            description="SaveGuard - Automatically backs up game save folders to multiple drives."
        )
        parser.add_argument(
            "--silent",
            action="store_true",
            help="Run silently without console output.",
        )
        parser.add_argument(
            "--notify",
            action="store_true",
            help="Show a Windows toast notification after backup (if enabled in settings).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Force a fresh backup even if no file changes are detected.",
        )
        parser.add_argument(
            "--game",
            action="append",
            dest="games",
            help="Back up only the specified game name or ID (repeatable).",
        )
        parser.add_argument(
            "--data-dir",
            type=Path,
            default=None,
            help="Custom config/state data directory.",
        )
        args = parser.parse_args(raw_argv)
        notify_requested = bool(args.notify)
        silent_requested = bool(args.silent)

        cfg_mgr = ConfigManager(args.data_dir)
        config = cfg_mgr.load()
        set_language(config.language)
        state = StateStore(args.data_dir)
        logger = setup_logger(args.data_dir)

        if not config.games:
            logger.info("No games configured yet; skipping background backup.")
            if not args.silent:
                print(t("cli_no_games"))
            return 0

        selected_ids: set[str] | None = None
        if args.games:
            wanted = {g.strip().lower() for g in args.games}
            selected_ids = {
                g.id
                for g in config.games
                if g.id.lower() in wanted or g.name.strip().lower() in wanted
            }

        engine = BackupEngine(config, state, logger=logger)
        try:
            results = engine.backup_all(game_ids=selected_ids, force=args.force)
        except BackupLockError as exc:
            logger.info("Backup skipped: %s", exc)
            if not args.silent:
                print(str(exc))
            return 0

        if not args.silent:
            for res in results:
                print(f"\n[{res.game_name}]")
                for outcome in res.outcomes:
                    print(f"  - {outcome.target_root}: [{outcome.status}] {outcome.message}")

        if args.notify and config.show_notifications:
            notif = format_notification(results)
            if notif is not None:
                show_windows_toast(notif[0], notif[1], logger=logger)
            elif not config.silent_when_unchanged:
                show_windows_toast("SaveGuard", t("toast_unchanged"), logger=logger)

        has_error = any(r.any_error for r in results)
        return 1 if has_error else 0
    except Exception as exc:
        if logger is not None:
            logger.exception("Unhandled error during backup run: %s", exc)
        else:
            _record_fallback_crash(exc)
        if not silent_requested:
            print(f"[SaveGuard ERROR] {exc}", file=sys.stderr)
        if notify_requested and (config is None or config.show_notifications):
            show_windows_toast(
                t("toast_title_crash"),
                t("toast_crash_body", err=str(exc)[:220]),
                logger=logger,
            )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
