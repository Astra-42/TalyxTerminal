"""Start the installed desktop with the bundled frontend served directly by the Host."""

import argparse
import contextlib
import ctypes
import os
import socket
import sys
import traceback
from pathlib import Path

from host.desktop.exit import finish

ROOT = Path(__file__).resolve().parent
NODE = ROOT / ".venv/Lib/site-packages/nodejs_wheel/node.exe"
DEFAULT_BACKEND_PORT = 8751


def launch_arguments(argv):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--data-root", type=Path)
    args, desktop_args = parser.parse_known_args(argv)
    data = args.data_root or os.environ.get("TALYX_DATA_DIR") or Path(os.environ["LOCALAPPDATA"]) / "TALYX" / "Data"
    return Path(data).resolve(), desktop_args


def pick_backend_port(preferred: int = DEFAULT_BACKEND_PORT) -> int:
    """Use the preferred loopback port when free; otherwise bind an ephemeral loopback port."""
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
                return int(sock.getsockname()[1])
            except OSError:
                if candidate == 0:
                    raise
    return preferred


def _configure_stdio(log: Path):
    """Under pythonw.exe, redirect standard streams in-process so no outer wrapper process stays alive."""
    log_handle = None
    if sys.stdin is None:
        sys.stdin = open(os.devnull, encoding="utf8")
    if sys.stdout is None or sys.stderr is None:
        log_handle = log.open("a", encoding="utf8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_handle
        if sys.stderr is None:
            sys.stderr = log_handle
    return log_handle


def _notify_exit_failure(log: Path, *, is_pythonw: bool, started: bool, quitting: bool) -> None:
    """Distinguish startup failure from post-startup exit failure; never show 'could not start' on user quit."""
    if not is_pythonw:
        return
    if not started:
        ctypes.windll.user32.MessageBoxW(None, f"TALYX could not start. See {log}", "TALYX", 16)
    elif not quitting:
        ctypes.windll.user32.MessageBoxW(None, f"TALYX exited unexpectedly. See {log}", "TALYX", 16)


def _quitting(lifecycle) -> bool:
    desktop_instance = lifecycle["desktop"]
    return bool(desktop_instance is not None and desktop_instance.quitting)


def main(data, *, on_ready=None):
    os.chdir(ROOT)
    os.environ.update(
        TALYX_DATA_DIR=str(data),
        TALYX_RELEASE_LAUNCHER=str(ROOT / "launch.py"),
        PATH=os.pathsep.join([str(NODE.parent), str(ROOT / ".venv/Scripts"), os.environ["PATH"]]),
        PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "sdk")]),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        UV_CACHE_DIR=str(data / "cache/uv"),
        UV_PYTHON_INSTALL_DIR=str(data / "runtime/python"),
    )
    from host.desktop.__main__ import main as desktop
    from host.desktop.instance import HostInstance

    if sys.argv[1:] == ["--uninstall"]:
        from host.desktop.settings import LoginStartup
        from host.notifications.aumid import unregister_aumid
        LoginStartup(data).configure(False)
        unregister_aumid()
        return
    if HostInstance.running(data):
        desktop(on_ready=on_ready)
        return
    backend_port = pick_backend_port()
    url = f"http://127.0.0.1:{backend_port}/"
    sys.argv.extend(["--ui-url", url, "--backend-port", str(backend_port)])
    desktop(on_ready=on_ready)


def run_launcher(argv):
    data, desktop_args = launch_arguments(argv)
    data.mkdir(parents=True, exist_ok=True)
    log = data / "desktop.log"
    is_pythonw = Path(sys.executable).name.lower() == "pythonw.exe"
    log_handle = _configure_stdio(log)
    lifecycle = {"started": False, "desktop": None}

    def on_ready(desktop_instance):
        lifecycle["started"] = True
        lifecycle["desktop"] = desktop_instance

    code = 0
    try:
        sys.argv[1:] = desktop_args
        main(data, on_ready=on_ready)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
        if code:
            _notify_exit_failure(log, is_pythonw=is_pythonw, started=lifecycle["started"],
                                 quitting=_quitting(lifecycle))
    except BaseException:
        # Anything else (a WebView2 failure after the window exists, an interrupt) is a failure too: it must not
        # escape to interpreter finalisation, where Python.NET's shutdown crashes here.
        traceback.print_exc()
        _notify_exit_failure(log, is_pythonw=is_pythonw, started=lifecycle["started"], quitting=_quitting(lifecycle))
        code = 1
    finally:
        if log_handle is not None:
            # Flushed here and kept open for the one line that says how the process ends; the log file is what this
            # launcher owns, and leaving (below) flushes it before the process ends.
            with contextlib.suppress(Exception):
                log_handle.flush()
    if not lifecycle["started"] and log_handle is not None:
        with contextlib.suppress(Exception):
            log_handle.close()
    # Every finally of this launcher and of the desktop entry has run by now, so this is the process boundary where
    # ending it deliberately (rather than through CPython's CLR teardown) is decided, and only when the desktop
    # actually built a window in this process.
    finish(code)


if __name__ == "__main__":
    run_launcher(sys.argv[1:])
