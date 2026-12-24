"""Headless CLI and silent background entry point for SaveGuard."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.backup_engine import BackupEngine
from src.config import BackupLockError, ConfigManager, StateStore, setup_logger
from src.notifier import show_windows_toast


def format_notification(results) -> tuple[str, str] | None:
    """Build a concise Turkish Windows toast message from backup results."""
    backed = [r.game_name for r in results if r.any_backed_up]
    errors = [r.game_name for r in results if r.any_error]

    if not backed and not errors:
        return None

    parts: list[str] = []
    if backed:
        preview = ", ".join(backed[:4])
        if len(backed) > 4:
            preview += f" (+{len(backed) - 4})"
        parts.append(f"{len(backed)} oyun yedeklendi: {preview}")
    if errors:
        preview_err = ", ".join(errors[:3])
        parts.append(f"Hata ({len(errors)}): {preview_err}")

    title = "SaveGuard — Yedekleme Tamamlandı" if not errors else "SaveGuard — Yedekleme Uyarısı"
    return title, "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SaveGuard - Oyun save dosyalarını C: ve D: hedeflerine otomatik yedekler."
    )
    parser.add_argument(
        "--silent",
        action="store_true",
        help="Konsol çıktısı üretmeden sessizce çalışır.",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Yedekleme sonrası Windows bildirimi gösterir (ayarlardan açıksa).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Değişiklik olmasa bile tüm oyunları zorla yeniden yedekler.",
    )
    parser.add_argument(
        "--game",
        action="append",
        dest="games",
        help="Yalnızca belirtilen oyun adı veya ID'si için çalıştırır (birden çok verilebilir).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Özel yapılandırma/durum klasörü.",
    )
    args = parser.parse_args(argv)

    cfg_mgr = ConfigManager(args.data_dir)
    config = cfg_mgr.load()
    state = StateStore(args.data_dir)
    logger = setup_logger(args.data_dir)

    if not config.games:
        logger.info("Henüz yapılandırılmış oyun yok; arka plan yedeklemesi atlandı.")
        if not args.silent:
            print("Henüz yapılandırılmış oyun yok. Lütfen SaveGuard arayüzünden oyun ekleyin.")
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
        logger.info("Yedekleme atlandı: %s", exc)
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
            show_windows_toast(
                "SaveGuard",
                "Tüm oyun save dosyaları güncel, değişiklik bulunamadı.",
                logger=logger,
            )

    has_error = any(r.any_error for r in results)
    return 1 if has_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
