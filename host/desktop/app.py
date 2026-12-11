"""WebView2 windows, a Windows tray loop and the owned backend process."""

import contextlib
import ctypes
import hashlib
import json
import logging
import math
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pystray
import webview
from PIL import Image
from talyx_sdk import i18n
from talyx_sdk.jobs import Job

from host.files import default_data_dir, platform_locale_files
from host.notifications.aumid import APP_USER_MODEL_ID
from host.updates import update_folder

from . import install
from .bridge import Bridge
from .dpi import enable_per_monitor_dpi
from .frame import ICON, Frame
from .instance import DesktopActivation

ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger("talyx.desktop")
ADAPTER = Path(__file__).with_name("adapter.js").read_text(encoding="utf8")
# Below this the top bar and a workspace of a few panels no longer fit.
MIN_SIZE = (960, 600)
DARK_BACKGROUND = "#050506"
LIGHT_BACKGROUND = "#f3f1ed"
MIN_LAYOUT_SCALE = 80
MAX_LAYOUT_SCALE = 150
DEFAULT_LAYOUT_SCALE = 100
# pystray builds its tray windows on the thread that runs the icon and only then marks the icon visible; when
# creating them fails (message filters and window creation can be denied by local policy) that thread ends at once.
TRAY_START_SECONDS = 10.0
TRAY_START_POLL_SECONDS = 0.02
# How long each owned part may take to finish when the desktop is closing. A join that times out is not a finish:
# it is recorded in the cleanup report and makes the quit a failure.
EXIT_THREAD_SECONDS = 100.0
TRAY_THREAD_SECONDS = 10.0
HOST_STOP_SECONDS = 30.0
HOST_JOIN_SECONDS = 10.0
STDOUT_THREAD_SECONDS = 10.0
CLEANUP_DONE_STATES = frozenset({"done", "not needed", "left running (attached)"})
WEB_CACHE_STAMP_NAME = ".talyx-web-cache-stamp"
_WEBVIEW_HTTP_CACHE_DIRS = (
    Path("EBWebView") / "Default" / "Cache",
    Path("EBWebView") / "Default" / "Code Cache",
)


@dataclass
class CleanupReport:
    """What the desktop's own cleanup actually finished when it closed.

    A quit is only clean when every owned part finished: an exit thread still running, a Host that exited with a
    non-zero code or had to be ended through its job, an output thread that never drained or a step that raised are
    all recorded here, and the run then reports a failure instead of calling the exit done. A part that failed
    once stays failed: a later attempt that happens to work cannot rewrite it as finished.
    """

    parts: dict[str, str] = field(default_factory=dict)
    failed_steps: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, part: str, state: str) -> None:
        with self.lock:
            current = self.parts.get(part)
            if current is not None and current not in CLEANUP_DONE_STATES:
                # The first thing that went wrong is what the quit is judged on; a later attempt cannot hide it.
                return
            self.parts[part] = state

    def unfinished(self) -> dict[str, str]:
        with self.lock:
            parts = dict(self.parts)
        return {part: state for part, state in parts.items() if state not in CLEANUP_DONE_STATES}

    @property
    def ok(self) -> bool:
        return not self.unfinished() and not self.failed_steps

    def describe(self) -> str:
        with self.lock:
            parts = dict(self.parts)
        text = ", ".join(f"{part}={state}" for part, state in parts.items()) or "nothing to clean"
        if self.failed_steps:
            text += f"; failed steps: {', '.join(self.failed_steps)}"
        return text


def frontend_build_stamp(dist_dir: Path) -> str | None:
    """Hash web/dist/index.html plus shared/ and entries/ relative paths and bytes, or None if unbuilt."""
    index_html = dist_dir / "index.html"
    if not index_html.is_file():
        return None
    files: list[Path] = [index_html]
    for folder_name in ("shared", "entries"):
        folder = dist_dir / folder_name
        if folder.is_dir():
            files.extend(
                sorted(
                    (item for item in folder.rglob("*") if item.is_file()),
                    key=lambda item: item.relative_to(dist_dir).as_posix(),
                )
            )
    hasher = hashlib.sha256()
    for item in files:
        rel = item.relative_to(dist_dir).as_posix()
        data = item.read_bytes()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(f"{len(data)}\0".encode("ascii"))
        hasher.update(data)
    return hasher.hexdigest()


def invalidate_stale_web_cache(profile: Path, dist_dir: Path) -> bool:
    """Clear only WebView2 HTTP/code caches when web/dist build stamp changes; preserve all user storage."""
    try:
        stamp = frontend_build_stamp(dist_dir)
    except OSError:
        log.warning("Failed to compute frontend build stamp under %s", dist_dir, exc_info=True)
        return False
    if stamp is None:
        return False
    stamp_file = profile / WEB_CACHE_STAMP_NAME
    try:
        current = stamp_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        current = None
    except OSError:
        log.warning("Failed to read WebView2 cache stamp %s", stamp_file, exc_info=True)
        return False
    if current == stamp:
        return False
    for rel_dir in _WEBVIEW_HTTP_CACHE_DIRS:
        cache_dir = profile / rel_dir
        if not cache_dir.exists():
            continue
        try:
            shutil.rmtree(cache_dir)
        except OSError:
            log.warning("Failed to clear stale WebView2 cache %s; will retry next startup", cache_dir, exc_info=True)
            return False
    try:
        profile.mkdir(parents=True, exist_ok=True)
        stamp_file.write_text(stamp + "\n", encoding="utf-8")
    except OSError:
        log.warning("Failed to write WebView2 cache stamp %s", stamp_file, exc_info=True)
        return False
    return True


def _layout_scale_factor(raw) -> float:
    """Convert a persisted layoutScale percentage (80..150) to a WebView2 ZoomFactor (0.8..1.5)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return DEFAULT_LAYOUT_SCALE / 100.0
    return min(MAX_LAYOUT_SCALE, max(MIN_LAYOUT_SCALE, round(raw))) / 100.0


def _hex_polarity(color: str | None, fallback: str) -> tuple[str, str]:
    """Resolve initial window background hex and polarity ('dark' | 'light') before first paint."""
    if isinstance(color, str):
        raw = color.strip()
        if raw.startswith("#") and len(raw) in (4, 7):
            digits = raw[1:]
            if len(digits) == 3:
                digits = "".join(ch * 2 for ch in digits)
            try:
                r, g, b = (int(digits[i : i + 2], 16) / 255.0 for i in (0, 2, 4))
            except ValueError:
                pass
            else:
                lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
                lum = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
                return f"#{digits}", ("light" if lum >= 0.30 else "dark")
    if fallback == "light":
        return LIGHT_BACKGROUND, "light"
    return DARK_BACKGROUND, "dark"


def _apply_native_menu_theme(polarity: str) -> None:
    """Align native Windows tray menu polarity with TALYX via uxtheme SetPreferredAppMode + FlushMenuThemes."""
    try:
        uxtheme = ctypes.WinDLL("uxtheme")
        # 2 = ForceDark, 1 = AllowDark / 3 = ForceLight (Windows 10 1903+)
        uxtheme[135](3 if polarity == "light" else 2)
        uxtheme[136]()
    except (AttributeError, OSError):
        pass


def origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port


class WindowAPI:
    def __init__(self, desktop, state):
        self._desktop, self._state = desktop, state

    def _trusted(self):
        if origin(self._state.window.get_current_url()) != origin(self._desktop.ui_url):
            raise PermissionError("Untrusted desktop page")

    def open_workspace(self, workspace_id):
        self._trusted()
        if not isinstance(workspace_id, str) or not workspace_id:
            raise ValueError("workspaceId is required")
        self._desktop.open_window(workspace_id)

    def _on_ui(self, work):
        from System import Func, Object

        return self._state.window.native.Invoke(Func[Object](work))

    def set_zoom(self, factor):
        """Sets this window's page zoom (1 = 100%), the browser's own zoom so text and canvas stay crisp."""
        self._trusted()
        if isinstance(factor, bool):
            raise ValueError("Zoom factor must be a number")
        try:
            value = float(factor)
        except (TypeError, ValueError) as exc:
            raise ValueError("Zoom factor must be a number") from exc
        if not math.isfinite(value) or not 0.5 <= value <= 2.5:
            raise ValueError("Zoom factor must be between 0.5 and 2.5")

        def work():
            control = self._state.window.native.browser.webview
            if control.ZoomFactor != value:
                control.ZoomFactor = value
            return True

        self._on_ui(work)
        self._desktop.zoom_factor = value

    def minimize_window(self):
        self._trusted()
        self._state.window.minimize()

    def capture_panel(self, workspace, panel):
        from .capture import panel_png, save_png

        self._trusted()
        pixels = panel_png(self._state, workspace, panel)
        return save_png(self._desktop.data_root / "platform" / "captures", pixels)

    def toggle_maximize_window(self):
        self._trusted()
        if self._on_ui(self._state.frame.maximized):
            self._state.window.restore()
        else:
            self._state.window.maximize()

    def close_window(self):
        """The window's own close: the same as the system's, the window goes to the tray."""
        self._trusted()
        self._desktop.close_window(self._state)

    def window_maximized(self):
        self._trusted()
        return bool(self._on_ui(self._state.frame.maximized))

    def drag_window(self):
        self._trusted()
        self._on_ui(self._state.frame.drag)

    def resize_window(self, edge):
        self._trusted()
        if edge not in ("top", "top-left", "top-right"):
            raise ValueError("Unknown window edge")
        self._on_ui(lambda: self._state.frame.resize(edge))

    def open_folder(self, path):
        """Opens a folder in File Explorer."""
        self._trusted()
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_dir():
            raise ValueError("The folder does not exist")
        os.startfile(path)

    def listen_exit(self, listening):
        self._trusted()
        with self._desktop.lock:
            self._state.listening = listening
            if listening:
                return self._desktop.delivery(self._state)

    def request_exit(self):
        self._trusted()
        self._desktop.request_exit()

    def cancel_exit(self, request_id):
        self._trusted()
        with self._desktop.lock:
            self._desktop.check_confirmation(self._state, request_id)
            self._desktop.pending_exit = None
            self._desktop.pending_update = None

    def install_update(self):
        """Quit (the same exit, previewing what stops), then install the downloaded update and open TALYX again."""
        self._trusted()
        self._desktop.install_update()

    def confirm_exit(self, request_id):
        self._trusted()
        with self._desktop.lock:
            self._desktop.check_confirmation(self._state, request_id)
            self._desktop.pending_exit = None
            self._desktop.quitting = True
            thread = threading.Thread(target=self._desktop.confirmed_exit, name="desktop-exit")
            self._desktop.exit_thread = thread
        thread.start()


class WindowState:
    def __init__(self):
        self.id = uuid4().hex
        self.ready = False
        self.initialized = False
        self.frame = None
        self.listening = False
        self.js_lock = threading.Lock()
        self._maximized_lock = threading.Lock()
        self._pending_maximized: bool | None = None
        self._maximized_dispatching = False

    def js(self, script):
        with self.js_lock:
            return self.window.evaluate_js(script)

    def notify_maximized(self, value: bool) -> None:
        """Dispatch the window's maximized state to WebView2 off the UI/event thread so a suspended renderer never
        blocks restoring visibility."""
        if not self.ready:
            return
        with self._maximized_lock:
            self._pending_maximized = bool(value)
            if self._maximized_dispatching:
                return
            self._maximized_dispatching = True

        def deliver() -> None:
            released = False
            try:
                while True:
                    with self._maximized_lock:
                        current = self._pending_maximized
                        self._pending_maximized = None
                        if current is None or not self.ready:
                            self._maximized_dispatching = False
                            released = True
                            return
                    script = (
                        "window.dispatchEvent(new CustomEvent('talyx-desktop-window',{detail:{maximized:"
                        + json.dumps(current)
                        + "}}))"
                    )
                    try:
                        self.js(script)
                    except Exception:
                        log.warning("Failed to dispatch desktop window maximized state", exc_info=True)
                        with self._maximized_lock:
                            self._pending_maximized = None
                            self._maximized_dispatching = False
                            released = True
                        return
            finally:
                if not released:
                    with self._maximized_lock:
                        self._maximized_dispatching = False

        threading.Thread(target=deliver, name="desktop-window-state", daemon=True).start()


class Desktop:
    def __init__(self, ui_url, backend_port=8000, profile=None, *, start_in_tray=False, attach=False,
                 data_root=None):
        parsed = urlsplit(ui_url)
        if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("--ui-url must be loopback HTTP")
        self.ui_url = ui_url
        self.backend_port = backend_port
        self.data_root = Path(data_root) if data_root else default_data_dir()
        self.profile = Path(profile) if profile else self.data_root / "desktop"
        self.start_in_tray, self.attach = start_in_tray, attach
        self.activation = None
        self.windows = []
        self.lock = threading.RLock()
        self.last_active = None
        self.hiding = False
        self.pending_exit = None
        self.pending_update = None   # (installer, version) to run once quit
        self.pending_activate = False
        self.previewing = False
        self.quitting = False
        self.started = False
        self.exit_code = 0
        self.exit_thread = None
        self.running_mutex = None
        self.background_color = DARK_BACKGROUND
        self.theme_polarity = "dark"
        self.zoom_factor = DEFAULT_LAYOUT_SCALE / 100.0
        self.backend = self.bridge = self.job = self.tray = self.stdout_thread = None
        self.tray_available = False
        self.cleanup = CleanupReport()
        self.interface_stopped = False

    def start_backend(self):
        if self.attach:
            deadline = time.monotonic() + 120
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", self.backend_port), timeout=1):
                        break
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("The existing backend did not finish starting") from None
                    time.sleep(0.1)
            self.bridge = Bridge(
                f"ws://127.0.0.1:{self.backend_port}/ws/bridge",
                self.data_root,
                on_reconnect=self._on_bridge_reconnect,
            )
            return
        # --desktop: the Host applies the desktop's General settings and stops when its standard input closes.
        args = ["-B", "-X", "utf8", "-m", "host", "--desktop", "--data-dir", str(self.data_root),
                "--port", str(self.backend_port), "--ui-url", self.ui_url]
        dist_dir = ROOT / "web" / "dist"
        if origin(self.ui_url) in (
            ("http", "127.0.0.1", self.backend_port),
            ("http", "localhost", self.backend_port),
        ) and (dist_dir / "index.html").is_file():
            args.extend(["--web-dist", str(dist_dir)])
        env = {
            **os.environ,
            "UV_PROJECT_ENVIRONMENT": str(Path(sys.executable).resolve().parents[1]),
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TALYX_UI_URL": self.ui_url,
        }
        # Always spawn console-less python.exe (not pythonw.exe) so the Host and module children receive real stdio pipes.
        python = Path(sys.executable).with_name("python.exe")
        executable = str(python) if python.is_file() else sys.executable
        suspended = sys.platform == "win32"
        creationflags = subprocess.CREATE_NO_WINDOW | (0x00000004 if suspended else 0)
        self.backend = subprocess.Popen(
            [executable, *args],   # this environment's Python (the repository's .venv)
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # The Host must never inherit this process's stderr: TALYX's release launcher runs under pythonw.exe,
            # where stderr is an invalid handle, so the Host's logging would buffer into a stream whose flush at
            # interpreter exit fails and CPython would report that as exit code 120 for an otherwise clean quit.
            # Its diagnostics belong in the desktop log with its output, which the reader thread below copies out.
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf8",
            creationflags=creationflags,
        )
        try:
            self.job = Job(self.backend, suspended=suspended, allow_breakaway=True)
        except BaseException:
            self.backend.kill()
            raise
        launches = queue.Queue()

        def stdout():
            for line in self.backend.stdout:
                if line.startswith("TALYX UI: "):
                    launches.put(line[10:].strip())
                else:
                    print(line, end="", flush=True)
            launches.put(None)

        self.stdout_thread = threading.Thread(target=stdout, name="desktop-backend-output")
        self.stdout_thread.start()
        if launches.get(timeout=600) is None:
            raise RuntimeError(f"Backend exited before launch handoff: {self.backend.wait()}")
        self.bridge = Bridge(
            f"ws://127.0.0.1:{self.backend_port}/ws/bridge",
            self.data_root,
            on_reconnect=self._on_bridge_reconnect,
        )

    def _on_bridge_reconnect(self) -> None:
        """Re-sync desktop language/theme/zoom and open windows' state after /ws/bridge reconnects."""
        if self.quitting:
            return
        with contextlib.suppress(OSError, RuntimeError, KeyError):
            self.read_language()
        for state in self.windows.copy():
            if not state.ready or state.frame is None:
                continue
            try:
                from System import Func, Object

                def sync_window(win_state=state):
                    control = win_state.window.native.browser.webview
                    if control.ZoomFactor != self.zoom_factor:
                        control.ZoomFactor = self.zoom_factor
                    return win_state.frame.maximized()

                maximized = bool(state.window.native.Invoke(Func[Object](sync_window)))
            except (ImportError, OSError, RuntimeError):
                continue
            state.notify_maximized(maximized)

    def read_language(self):
        """The tray's words, initial window theme polarity and layout zoom, read once before creating the window and tray."""
        read = self.bridge.call(
            "platform.settings.read",
            {"module": "platform", "workspaceId": "global", "keys": ["language", "themePreset", "themeBackground", "layoutScale"]},
        )
        values = read["values"]
        i18n.configure(platform_locale_files(), values["language"]["value"])
        preset = values["themePreset"]["value"] if "themePreset" in values else "dark"
        custom_bg = values["themeBackground"]["value"] if "themeBackground" in values else None
        self.background_color, self.theme_polarity = _hex_polarity(custom_bg, preset)
        raw_scale = values["layoutScale"]["value"] if "layoutScale" in values else DEFAULT_LAYOUT_SCALE
        self.zoom_factor = _layout_scale_factor(raw_scale)
        _apply_native_menu_theme(self.theme_polarity)

    def _activated(self, state):
        if not self.hiding:
            self.last_active = state.id

    def open_window(self, workspace_id=None):
        for state in self.windows.copy():
            if workspace_id is not None and state.ready:
                identities = state.js(
                    "[new URL(location.href).searchParams.get('workspaceId'),"
                    "...Array.from(document.querySelectorAll('iframe[data-workspace-id]'),"
                    " f=>f.dataset.workspaceId)]"
                )
                if workspace_id in identities:
                    self.bring_to_front(state)
                    state.js(
                        "window.dispatchEvent(new CustomEvent('talyx-desktop-workspace',{detail:"
                        + json.dumps(workspace_id)
                        + "}))"
                    )
                    return state
        parsed = urlsplit(self.ui_url)
        query = parse_qs(parsed.query)
        if workspace_id is not None:
            query["workspaceId"] = [workspace_id]
        target = urlunsplit(parsed._replace(query=urlencode(query, doseq=True), fragment=""))
        state = WindowState()
        state.window = webview.create_window(
            "TALYX",
            html="<!doctype html><title>TALYX</title>",
            js_api=WindowAPI(self, state),
            width=1280,
            height=800,
            min_size=MIN_SIZE,
            background_color=self.background_color,
            # A tray-less desktop has nothing to hide to: with no tray icon the window is the only way back in.
            hidden=self.start_in_tray and self.tray_available and not self.windows,
        )
        self.windows.append(state)

        def before_load():
            state.ready, state.listening = False, False
            with self.lock:
                if self.pending_exit and self.pending_exit.get("deliveredTo") == state.id:
                    self.pending_exit["deliveredTo"] = None

        def before_show():
            from System.Drawing import Size

            def activated(sender, event):
                if state.frame is not None:
                    self._apply_page_shown(state, state.frame.is_showing())
                self._activated(state)

            form = state.window.native
            form.MinimumSize = Size(0, 0)
            form.Activated += activated
            state.frame = Frame(
                form.Handle.ToInt64(),
                MIN_SIZE,
                on_visibility=lambda showing: self._apply_page_shown(state, showing),
            )

        def loaded():
            if not state.initialized:
                from System import Func, Object

                def navigating(sender, event):
                    if origin(str(event.Uri)) != origin(self.ui_url):
                        event.Cancel = True

                def setup():
                    control = state.window.native.browser.webview
                    core = control.CoreWebView2
                    core.NavigationStarting += navigating
                    try:
                        # Disable built-in Ctrl+Wheel / Ctrl++ zoom so accidental input never desyncs from layoutScale.
                        core.Settings.IsZoomControlEnabled = False
                    except (AttributeError, OSError):
                        log.debug("WebView2 IsZoomControlEnabled unavailable", exc_info=True)
                    control.ZoomFactor = self.zoom_factor
                    return True

                state.window.native.Invoke(Func[Object](setup))
                state.initialized = True
                state.window.load_url(target)
            else:
                if origin(state.window.get_current_url()) != origin(self.ui_url):
                    raise PermissionError("Unexpected desktop navigation")
                state.ready = True
                state.js(ADAPTER)

        def closing():
            if self.quitting:
                return None
            self.close_window(state)
            return False

        def on_maximized():
            self.page_shown(state, True)
            state.notify_maximized(True)

        def on_restored():
            self.page_shown(state, True)
            state.notify_maximized(False)

        def closed():
            state.ready = False
            self.windows.remove(state)

        def on_minimized():
            self.page_shown(state, False)

        state.window.events.before_show += before_show
        state.window.events.before_load += before_load
        state.window.events.loaded += loaded
        state.window.events.closing += closing
        state.window.events.closed += closed
        state.window.events.maximized += on_maximized
        state.window.events.restored += on_restored
        state.window.events.minimized += on_minimized
        return state

    def _apply_page_shown(self, state, shown: bool, *, force: bool = False) -> None:
        """Apply WebView2 visibility on the window's UI thread.

        When called from pywebview's unordered event threads (force=False), reconcile against the authoritative
        Win32 window state so a late ``minimized`` event can never hide an already-restored window.
        """
        if not force and not self.hiding and state.frame is not None:
            shown = state.frame.is_showing()
        control = state.window.native.browser.webview
        if control.Visible != shown:
            control.Visible = shown
        if shown:
            control.Focus()  # back in front, the page has the keyboard (and Home's stone moves) at once

    def page_shown(self, state, shown: bool, *, force: bool = False):
        """Minimised or in the tray, WebView2 still reports the page visible and keeps rendering it; hiding the control
        hides the page (visibilityState), so its animations and timers rest until the window is back."""
        from System import Action

        if state.frame is not None:  # the control exists once the page has first loaded
            state.window.native.Invoke(Action(lambda: self._apply_page_shown(state, shown, force=force)))

    def hide(self, state):
        self.hiding = True
        try:
            self.page_shown(state, False, force=True)
            state.window.hide()
        finally:
            self.hiding = False

    def close_window(self, state):
        """The window's own close: to the tray while it is there, otherwise ask to quit like a Quit does.

        Without a tray nothing could bring a hidden window back, so closing has to end the process. It asks for
        the same exit the tray's Quit asks for, so the page can list what would stop, save what it must and let
        the user cancel: the window is only destroyed once that exit is confirmed.
        """
        if self.tray_available:
            if not self.quitting:
                self.hide(state)
            return
        self.request_exit()

    def tray_started(self, thread) -> bool:
        """Whether pystray's tray came up, so the close behaviour and the log can follow the actual interface.

        pystray creates its hidden windows on the thread that runs the icon and marks the icon visible through
        its setup thread only once they exist. A denial there (``ChangeWindowMessageFilterEx`` can be refused by
        local policy) ends this thread at once, which is what a failed tray looks like from here.
        """
        deadline = time.monotonic() + TRAY_START_SECONDS
        while time.monotonic() < deadline:
            if getattr(self.tray, "visible", False):
                return True
            if not thread.is_alive():
                return False
            time.sleep(TRAY_START_POLL_SECONDS)
        return bool(getattr(self.tray, "visible", False))

    def bring_to_front(self, state):
        """Shows a window in front; a minimized one comes back as it was (a maximized one stays maximized)."""
        self.page_shown(state, True)
        state.window.show()
        if state.frame is not None:  # None until the window's page first loads (it may start in the tray)
            from System import Action

            state.window.native.Invoke(Action(state.frame.bring_to_front))
            self.page_shown(state, True, force=True)

    def open_interface(self, icon=None, item=None):
        self.start_in_tray = False
        states = self.windows.copy()
        if not states:
            self.pending_activate = True
            return None
        self.pending_activate = False
        target = next((s for s in states if s.id == self.last_active), states[-1])
        for state in [*(s for s in states if s is not target), target]:
            self.bring_to_front(state)
        return target

    def delivery(self, state):
        if self.pending_exit and state.ready:
            self.pending_exit["deliveredTo"] = state.id
            return {k: self.pending_exit[k] for k in ("requestId", "preview")}

    def request_exit(self, icon=None, item=None):
        fallback_thread = None
        with self.lock:
            if self.quitting or self.previewing:
                return
            ready_states = [s for s in self.windows.copy() if s.ready]
            # No window can show what would stop (none loaded yet, or none is listening): quit straight away, as the
            # tray's Quit already did in the listening case. Asking a window that cannot answer would drop the request.
            if not any(s.listening for s in ready_states):
                self.pending_exit = None
                self.quitting = True
                fallback_thread = threading.Thread(target=self.confirmed_exit, name="desktop-exit")
                self.exit_thread = fallback_thread
            else:
                self.previewing = True
        if fallback_thread is not None:
            fallback_thread.start()
            return
        try:
            if not self.pending_exit:
                self.pending_exit = {"requestId": uuid4().hex, "preview": self.exit_preview()}
            state = self.open_interface()
            with self.lock:
                if state is not None and state.ready and state.listening:
                    target = state
                else:
                    target = next((s for s in reversed(self.windows) if s.ready and s.listening), None)
                payload = self.delivery(target) if target is not None else None
            if payload and target is not None:
                target.js(
                    "window.dispatchEvent(new CustomEvent('talyx-desktop-exit',{detail:"
                    + json.dumps(payload)
                    + "}))"
                )
        finally:
            self.previewing = False

    def install_update(self):
        download = self.bridge.call("platform.updates.read").get("download") or {}
        folder = update_folder(self.data_root).resolve()
        installer = Path(download.get("path") or "").resolve()
        if download.get("state") != "ready" or installer.parent != folder or not installer.is_file():
            raise ValueError(i18n.t("No downloaded update is ready to install."))
        with self.lock:
            self.pending_update = (installer, download["version"])
        self.request_exit()

    def exit_preview(self):
        """What quitting stops: each open workspace with the work running for it (the same the platform lists when
        one workspace closes)."""
        workspaces = []
        for workspace in self.bridge.call("platform.workspace.list_open"):
            activities = self.bridge.call("platform.activity.list", {"workspaceId": workspace["workspaceId"]})
            workspaces.append({"workspace": workspace, "activities": activities["activities"]})
        return {"workspaces": workspaces}

    def check_confirmation(self, state, request_id):
        if (
            not self.pending_exit
            or self.pending_exit["requestId"] != request_id
            or self.pending_exit.get("deliveredTo") != state.id
        ):
            raise PermissionError("No matching delivered exit request")

    def confirmed_exit(self):
        """Quit: the Host this desktop started stops (closing its standard input asks it to, as Ctrl+C would); a Host
        it only attached to keeps running. Close windows and bridge first so open WebSockets do not stall shutdown."""
        try:
            self.stop_interface()
        except Exception:  # noqa: BLE001 - recorded, and the quit is a failure either way
            log.warning("Stopping the desktop interface failed", exc_info=True)
            self.cleanup.failed_steps.append("interface")
            self.exit_code = 1
        if self.bridge is not None:
            self.cleanup.record("bridge", self._cleanup_call("bridge", self.bridge.close))
        try:
            if self.backend is not None:
                if self.backend.stdin is not None:
                    with contextlib.suppress(OSError, ValueError):
                        self.backend.stdin.close()
                try:
                    code = self.backend.wait(timeout=90)
                except subprocess.TimeoutExpired:
                    self.cleanup.record("host", "timeout")
                    raise
                if code != 0:
                    # A Host that ended badly is not a part that finished: keep its real code in the report.
                    self.cleanup.record("host", f"exited (code {code})")
                    log.warning("Backend exited with non-zero code %s during desktop quit", code)
                    raise RuntimeError(f"Backend exit code: {code}")
                self.cleanup.record("host", "done")
            else:
                self.cleanup.record("host", "left running (attached)" if self.attach else "not needed")
        except Exception:
            self.exit_code = 1
            traceback.print_exc()

    def stop_interface(self):
        """Destroy the windows and stop the tray; whatever could not be stopped is recorded for the quit's report."""
        self.interface_stopped = True
        if self.tray is not None:
            self.cleanup.record("tray", self._cleanup_call("tray", self.tray.stop))
        failures = []
        for state in self.windows.copy():
            try:
                state.window.destroy()
            except Exception as exc:  # noqa: BLE001 - one window failing must not stop the others
                log.warning("Destroying a desktop window failed", exc_info=True)
                failures.append(f"{type(exc).__name__}: {exc}")
        if failures:
            self.cleanup.failed_steps.extend(failures)
            self.cleanup.record("windows", "failed")
        else:
            self.cleanup.record("windows", "done")

    def _cleanup_call(self, part: str, action) -> str:
        """Run one cleanup step, recording whether it finished or raised instead of hiding either outcome."""
        try:
            action()
        except Exception:  # noqa: BLE001 - the report carries it, and the quit is then a failure
            log.warning("Cleanup step %s failed", part, exc_info=True)
            self.cleanup.failed_steps.append(part)
            return "failed"
        return "done"

    def _stop_host(self) -> None:
        """Ask the owned Host to stop, then end the tree this desktop owns if it would not, and say which happened."""
        if self.attach:
            self.cleanup.record("host", "left running (attached)")
            return
        if self.backend is None:
            self.cleanup.record("host", "not needed")
            return
        if self.backend.poll() is None:
            if self.backend.stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    self.backend.stdin.close()
            try:
                self.backend.wait(timeout=HOST_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                # Bounded reclamation of a resource this desktop owns, not a normal stop: recorded as such.
                log.warning(
                    "The Host did not stop within %ss during desktop quit; ending the process tree this desktop owns",
                    HOST_STOP_SECONDS,
                )
                self.cleanup.record("host", "forced")
                self.cleanup.failed_steps.append("host")
        if self.job is not None:
            self.cleanup.record("job", self._cleanup_call("job", self.job.close))
        try:
            self.backend.wait(timeout=HOST_JOIN_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("The Host process is still running after its job was closed")
            self.cleanup.record("host", "still running")
        else:
            # What the Host actually ended with, not merely that wait() returned.
            code = self.backend.returncode if getattr(self.backend, "returncode", None) is not None \
                else self.backend.poll()
            if code is None:
                log.warning("The Host process did not report an exit code during desktop quit")
                self.cleanup.record("host", "still running")
            else:
                self.cleanup.record("host", "done" if code == 0 else f"exited (code {code})")
                if code:
                    log.warning("The Host ended with code %s while the desktop was quitting", code)
        if self.stdout_thread is not None:
            self.stdout_thread.join(STDOUT_THREAD_SECONDS)
            self.cleanup.record("stdout_thread", "done" if not self.stdout_thread.is_alive() else "unfinished")

    def run(self, workspace_id=None, started=None, *, on_ready=None):
        enable_per_monitor_dpi()
        # Its own taskbar group, so Windows shows TALYX's icon rather than the Python interpreter's.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
        # Hold AppMutex only for installed builds or the default data directory so isolated trial runs
        # do not block Inno Setup upgrades on the same machine.
        if os.environ.get("TALYX_RELEASE_LAUNCHER") or self.data_root.resolve() == (ROOT / "data/store").resolve():
            self.running_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "TALYX.Desktop")
        # Default native menus to dark until global theme preferences are read from the backend.
        _apply_native_menu_theme(self.theme_polarity)
        tray_thread = None
        try:
            # Register activation listener before backend startup so a second launch during startup wakes this instance.
            self.activation = DesktopActivation(self.data_root, self.open_interface)
            self.start_backend()
            self.read_language()
            # The tray comes up before the window: the window's first state (hidden for --start-in-tray or shown)
            # depends on whether there is a tray to hide to, so that has to be known first.
            self.tray = pystray.Icon(
                "TALYX",
                Image.open(ICON),
                "TALYX",
                menu=pystray.Menu(
                    pystray.MenuItem(i18n.t("Open TALYX"), self.open_interface, default=True),
                    pystray.MenuItem(i18n.t("Quit"), self.request_exit),
                ),
            )
            # Daemon: pystray starts its own setup thread from inside this one and that thread inherits the flag.
            # A tray that never comes up must not keep the process alive after the windows are gone.
            tray_thread = threading.Thread(target=self.tray.run, name="TALYX-tray", daemon=True)
            tray_thread.start()
            self.tray_available = self.tray_started(tray_thread)
            if not self.tray_available:
                log.warning(
                    "The TALYX tray did not start; TALYX keeps a visible window that asks to quit when closed"
                )
            self.open_window(workspace_id)
            if self.pending_activate:
                self.open_interface()
            self.started = True
            if on_ready is not None:
                on_ready(self)
            webview.settings["OPEN_DEVTOOLS_IN_DEBUG"] = False
            invalidate_stale_web_cache(self.profile, ROOT / "web" / "dist")
            webview.start(
                started, gui="edgechromium", private_mode=False, storage_path=str(self.profile)
            )
        finally:
            # Every owned part is joined with a bound and its real outcome recorded: a join that times out is not a
            # finish, and the run turns that into a failure below instead of returning as if the quit were clean.
            # Each step is guarded, so one failing cleanup cannot skip the rest (the Host and the mutex in particular).
            if not self.interface_stopped:
                # An entry that never reached a quit still owns its windows and tray: close them by the same protocol.
                try:
                    self.stop_interface()
                except Exception:  # noqa: BLE001 - recorded; the remaining cleanup still runs
                    log.warning("Stopping the desktop interface failed during exit", exc_info=True)
                    self.cleanup.failed_steps.append("interface")
            if self.exit_thread is not None and self.exit_thread is not threading.current_thread():
                self.exit_thread.join(timeout=EXIT_THREAD_SECONDS)
                self.cleanup.record("exit_thread", "done" if not self.exit_thread.is_alive() else "unfinished")
            if self.activation:
                self.cleanup.record("activation", self._cleanup_call("activation", self.activation.close))
            if self.tray:
                self.cleanup.record("tray", self._cleanup_call("tray", self.tray.stop))
            if tray_thread is not None and tray_thread is not threading.current_thread():
                tray_thread.join(timeout=TRAY_THREAD_SECONDS)
                self.cleanup.record("tray_thread", "done" if not tray_thread.is_alive() else "unfinished")
            if self.bridge:
                self.cleanup.record("bridge", self._cleanup_call("bridge", self.bridge.close))
            try:
                self._stop_host()
            except Exception:  # noqa: BLE001 - the mutex is still released below
                log.warning("Stopping the Host failed during exit", exc_info=True)
                self.cleanup.failed_steps.append("host")
            if self.running_mutex:
                ctypes.windll.kernel32.CloseHandle(self.running_mutex)
                self.running_mutex = None
            self.cleanup.record("mutex", "done" if not self.running_mutex else "failed")
            # A part that did not finish (or a step that raised) makes this quit a failure, before anything else
            # (the pending update in particular) is decided from the exit code.
            if not self.cleanup.ok:
                if self.exit_code == 0:
                    self.exit_code = 1
                log.error("Desktop exit left work unfinished: %s", self.cleanup.describe())
            else:
                log.info("Desktop exit finished its cleanup: %s", self.cleanup.describe())
        if self.quitting and self.pending_update is not None:
            if self.backend is None or self.backend.poll() is not None:
                if self.exit_code != 0:
                    log.warning(
                        "Proceeding with pending update %s despite non-zero desktop exit code %s",
                        self.pending_update[1],
                        self.exit_code,
                    )
                installer, version = self.pending_update
                install.start(installer, version, update_folder(self.data_root))
            else:
                log.error(
                    "Skipping pending update %s because backend process is still running",
                    self.pending_update[1],
                )
        # This method only reports what happened: it never ends the process, so every caller's own finally (the
        # entry's dev frontend and single-instance lock, the launcher's log) still runs. Whether the process is ended
        # deliberately instead of by interpreter finalisation is decided at that outer boundary, in
        # host/desktop/exit.py::finish, once nothing here is left to clean up.
        return self.exit_code
