"""Desktop GUI entry point for SaveGuard (also supports `--backup` for single-EXE mode)."""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def main() -> int:
    if "--backup" in sys.argv[1:]:
        from run_backup import main as backup_main

        filtered_args = [a for a in sys.argv[1:] if a != "--backup"]
        return backup_main(filtered_args)

    from src.gui import launch_gui

    launch_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
