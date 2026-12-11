"""Absolute login entry: independent of the Windows startup working directory."""

import argparse
import os
import sys
import traceback
from pathlib import Path


def _ensure_stdio(data_root: Path):
    if sys.stdin is None:
        sys.stdin = open(os.devnull, encoding="utf-8")
    if sys.stdout is None or sys.stderr is None:
        try:
            data_root.mkdir(parents=True, exist_ok=True)
            log = (data_root / "desktop.log").open("a", encoding="utf-8", buffering=1)
        except OSError:
            log = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = log
        if sys.stderr is None:
            sys.stderr = log


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--start-in-tray", action="store_true", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    os.chdir(root)
    sys.path.insert(0, str(root))
    data_root = Path(args.data_root).resolve()
    _ensure_stdio(data_root)
    if data_root == (root / "data/store").resolve():
        os.environ.pop("TALYX_DATA_DIR", None)
    else:
        os.environ["TALYX_DATA_DIR"] = str(data_root)
    from host.desktop.dpi import enable_per_monitor_dpi

    enable_per_monitor_dpi()
    from host.desktop.__main__ import main as desktop_main
    from host.desktop.exit import finish

    sys.argv = [sys.argv[0], "--start-in-tray", "--node", args.node]
    code = 0
    try:
        desktop_main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
    except BaseException:
        # A WebView2 or startup failure raised after the window exists must not reach interpreter finalisation,
        # where Python.NET's shutdown crashes on this platform.
        traceback.print_exc()
        code = 1
    # The desktop entry's own finally (dev frontend, single-instance lock) has run by now; decide at this boundary.
    finish(code)


if __name__ == "__main__":
    main()
