"""Run the TALYX Windows desktop and its backend with one Python command."""

import argparse
import atexit
import gc
import logging
import os
import shutil
import subprocess
import time
import traceback
from pathlib import Path
from typing import NoReturn
from urllib.error import URLError
from urllib.request import urlopen

from talyx_sdk.jobs import Job

from host.files import default_data_dir

from .app import ROOT, Desktop
from .dpi import enable_per_monitor_dpi
from .exit import finish
from .instance import DesktopActivation, DesktopInstance, HostAlreadyRunning, HostInstance


def main(on_ready=None):
    enable_per_monitor_dpi()
    # The desktop's own log: its streams are the data directory's desktop.log under the release launcher, and the
    # quit records what its cleanup finished there, so a quit can be checked after the fact instead of inferred.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s desktop %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ui-url", help="Use an already running UI server")
    parser.add_argument("--frontend-port", type=int, default=5173)
    parser.add_argument("--backend-port", type=int, default=8000)
    parser.add_argument("--profile")
    parser.add_argument("--workspace-id")
    parser.add_argument("--start-in-tray", action="store_true")
    parser.add_argument("--node", default=shutil.which("node"))
    args = parser.parse_args()
    # Python.NET does repeated full collections at exit. Keep the initial library graph out
    # of those scans; all desktop resources and managed wrappers are created after this point.
    gc.collect()
    gc.freeze()
    atexit.register(gc.unfreeze)
    data_root = default_data_dir()
    desktop_lock = DesktopInstance(data_root)
    if not desktop_lock.acquire():
        # Another desktop process already owns this data root (running or starting up).
        # Wait briefly for its activation event and wake it instead of racing its profile.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if DesktopActivation.activate(data_root):
                return
            if desktop_lock.acquire():
                break
            time.sleep(0.1)
        else:
            if DesktopActivation.activate(data_root):
                return
            return
    frontend = job = None
    try:
        existing = HostInstance.running(data_root)
        if existing is not None:
            if DesktopActivation.activate(data_root):
                return
            if existing["port"] is None:
                raise HostAlreadyRunning("The existing Host has no desktop connection address")
            desktop = Desktop(existing["uiUrl"], existing["port"], profile=args.profile,
                              start_in_tray=args.start_in_tray, attach=True, data_root=data_root)
            raise SystemExit(desktop.run(args.workspace_id, on_ready=on_ready))
        ui_url = args.ui_url
        if ui_url is None:
            if (ROOT / "web/dist/index.html").is_file() and (
                args.node is None or os.environ.get("TALYX_RELEASE_LAUNCHER")
            ):
                ui_url = f"http://127.0.0.1:{args.backend_port}/"
            else:
                if args.node is None:
                    raise RuntimeError("Node.js is not installed")
                ui_url = f"http://127.0.0.1:{args.frontend_port}/"
                frontend = subprocess.Popen(
                    [
                        str(Path(args.node).resolve()),
                        str(ROOT / "web/node_modules/vite/bin/vite.js"),
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(args.frontend_port),
                        "--strictPort",
                    ],
                    cwd=ROOT / "web",
                    env={**os.environ, "TALYX_DEV_BACKEND": f"http://127.0.0.1:{args.backend_port}"},
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                job = Job(frontend)
                deadline = time.monotonic() + 60
                while True:
                    if frontend.poll() is not None:
                        raise RuntimeError(f"Desktop frontend exit code: {frontend.returncode}")
                    try:
                        with urlopen(ui_url, timeout=2) as response:
                            if response.status != 200:
                                raise RuntimeError(f"Desktop frontend HTTP status: {response.status}")
                        break
                    except URLError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Desktop frontend did not listen") from None
                        time.sleep(0.1)
        desktop = Desktop(ui_url, args.backend_port, args.profile, start_in_tray=args.start_in_tray,
                          data_root=data_root)
        raise SystemExit(desktop.run(args.workspace_id, on_ready=on_ready))
    finally:
        # Nested so a failing step still lets the next one run: the lock is released whatever the dev frontend did.
        try:
            if job:
                job.close()
        finally:
            try:
                if frontend:
                    frontend.wait(timeout=30)
            finally:
                desktop_lock.close()


def run_module() -> "NoReturn":
    """``python -m host.desktop``: the same boundary the released launcher and the login entry use.

    ``main``'s finally has run by now (dev frontend, single-instance lock), so the process may end without
    interpreter finalisation when a window was built in it, and with the real code (and a traceback) otherwise.
    """
    code = 0
    try:
        main()
    except SystemExit as exit_signal:
        code = exit_signal.code if isinstance(exit_signal.code, int) else (1 if exit_signal.code else 0)
    except BaseException:
        traceback.print_exc()
        code = 1
    finish(code)


if __name__ == "__main__":
    run_module()
