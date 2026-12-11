"""Desktop exit regression tests for the reported Windows quit defects.

Four separate problems were observed when quitting from the real window:

1. The Host inherited pythonw's unusable stderr, so its logging could not be flushed when the interpreter
   finished and CPython reported a clean quit as exit code 120.  The desktop now gives the Host its own output
   stream (``stderr=STDOUT`` into the pipe it already drains).
2. pystray starts a non-daemon setup thread from inside ``Icon.run`` and only releases it once the tray windows
   exist.  When creating them is denied the tray thread died and that thread waited forever, so the interpreter
   could never finish.  The tray thread is a daemon now and a failed tray is logged.
3. Closing the window while there is no tray must not skip the exit a Quit asks for: it asks for the same exit,
   so the page can preview what stops and the user can cancel.
4. ``--start-in-tray`` with a tray that never came up must still produce a visible window.

The delayed teardown of Python.NET is handled at the end of ``Desktop.run``: after its own cleanup the desktop
leaves with the code that cleanup produced (``host.desktop.exit.leave``), because CPython's finalisation crashes
inside the CLR on this platform. That is the only place it happens; startup failures, a second instance handing
over and every other path keep the ordinary ``SystemExit`` with their real code and diagnostics.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from host.desktop import app as desktop_app

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the desktop app is Windows only")

REPO = Path(__file__).resolve().parents[3]


class FakeWindow:
    def __init__(self, url="http://127.0.0.1:8751/"):
        self.url = url
        self.hidden = False
        self.destroyed = False

    def get_current_url(self):
        return self.url

    def hide(self):
        self.hidden = True

    def show(self):
        self.hidden = False

    def destroy(self):
        self.destroyed = True


def listening_state(desktop, dispatched=None):
    state = desktop_app.WindowState()
    state.window = FakeWindow()
    state.ready = True
    state.listening = True
    state.js = lambda script: (dispatched if dispatched is not None else []).append(script)
    desktop.windows = [state]
    desktop.page_shown = lambda *_a, **_kw: None
    desktop.exit_preview = lambda: {"workspaces": [{"workspace": {"workspaceId": "w1"}, "activities": [{"id": "a1"}]}]}
    return state


def test_the_host_is_spawned_with_a_usable_stderr(monkeypatch, tmp_path):
    """The Host must not inherit pythonw's invalid stderr; code 120 comes from finalising that stream."""
    popen_calls: list[dict] = []

    class FakeBackend:
        stdout = iter(["TALYX UI: http://127.0.0.1:8751/\n"])

        def wait(self, timeout=None):
            return 0

    def fake_popen(*_args, **kwargs):
        popen_calls.append(kwargs)
        return FakeBackend()

    monkeypatch.setattr(desktop_app.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(desktop_app, "Job", lambda *_a, **_k: None)
    monkeypatch.setattr(desktop_app, "Bridge", lambda *_a, **_k: None)

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.start_backend()
    desktop.stdout_thread.join(timeout=5)

    assert len(popen_calls) == 1
    assert popen_calls[0]["stderr"] == subprocess.STDOUT
    assert popen_calls[0]["stdout"] == subprocess.PIPE
    assert popen_calls[0]["stdin"] == subprocess.PIPE


def test_confirmed_exit_still_reports_a_backend_that_really_failed(monkeypatch, tmp_path, caplog):
    """A nonzero Host exit is not a formatting problem: it must still fail the quit and keep the real code."""

    class FakeBackend:
        stdin = None

        def wait(self, timeout=None):
            return 3

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.backend = FakeBackend()

    with caplog.at_level(logging.WARNING):
        desktop.confirmed_exit()

    assert desktop.exit_code == 1
    assert "Backend exited with non-zero code 3" in caplog.text


def test_closing_the_window_asks_for_the_quit_that_a_quit_asks_for(monkeypatch, tmp_path):
    """Without a tray, closing asks to quit (preview + confirmation) instead of quitting on the spot."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    state = desktop_app.WindowState()
    state.window = FakeWindow()
    asked: list[str] = []
    monkeypatch.setattr(desktop, "request_exit", lambda *a, **k: asked.append("request_exit"))
    monkeypatch.setattr(desktop, "confirmed_exit", lambda: asked.append("confirmed_exit"))
    monkeypatch.setattr(desktop, "hide", lambda _state: asked.append("hide"))

    desktop.tray_available = False
    desktop.close_window(state)
    assert asked == ["request_exit"]
    assert desktop.quitting is False

    asked.clear()
    desktop.tray_available = True
    desktop.close_window(state)
    assert asked == ["hide"]


def test_cancelling_the_exit_request_keeps_the_window_and_the_host_running(monkeypatch, tmp_path):
    """The page previews the quit; cancelling it must leave the window, the Host and its work untouched."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    dispatched: list[str] = []
    state = listening_state(desktop, dispatched)
    quits: list[str] = []
    monkeypatch.setattr(desktop, "confirmed_exit", lambda: quits.append("confirmed_exit"))

    desktop.request_exit()
    assert desktop.pending_exit is not None
    request_id = desktop.pending_exit["requestId"]
    assert any("talyx-desktop-exit" in script for script in dispatched)
    assert desktop.pending_exit["deliveredTo"] == state.id

    desktop_app.WindowAPI(desktop, state).cancel_exit(request_id)

    assert desktop.pending_exit is None
    assert desktop.quitting is False and desktop.previewing is False
    assert state.window.destroyed is False and state.window.hidden is False
    assert quits == []


def test_confirming_the_exit_request_runs_the_quit(monkeypatch, tmp_path):
    """Confirming the preview is what starts the quit."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    state = listening_state(desktop)
    quits: list[str] = []
    monkeypatch.setattr(desktop, "confirmed_exit", lambda: quits.append("confirmed_exit"))

    desktop.request_exit()
    request_id = desktop.pending_exit["requestId"]
    desktop_app.WindowAPI(desktop, state).confirm_exit(request_id)
    desktop.exit_thread.join(timeout=10)

    assert desktop.pending_exit is None
    assert desktop.quitting is True
    assert quits == ["confirmed_exit"]


def test_start_in_tray_shows_the_window_when_the_tray_failed(monkeypatch, tmp_path):
    """A login start without a tray must not leave a hidden window nobody can reach."""
    created: list[dict] = []

    class Hook:
        """What pywebview's window event lists do with ``+=``."""

        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

    class FakeCreated:
        def __init__(self):
            self.events = type("Events", (), {
                name: Hook() for name in
                ("before_show", "before_load", "loaded", "closing", "closed", "maximized", "restored", "minimized")
            })()

        def hide(self):
            pass

        def show(self):
            pass

    def fake_create_window(*_args, **kwargs):
        created.append(kwargs)
        return FakeCreated()

    monkeypatch.setattr(desktop_app.webview, "create_window", fake_create_window)

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.start_in_tray = True
    desktop.tray_available = False
    desktop.open_window()
    assert created[-1]["hidden"] is False

    desktop2 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop2.start_in_tray = True
    desktop2.tray_available = True
    desktop2.open_window()
    assert created[-1]["hidden"] is True


def test_leave_writes_the_logs_and_keeps_the_real_code(monkeypatch):
    from host.desktop import exit as desktop_exit

    codes: list[int] = []
    monkeypatch.setattr(desktop_exit.os, "_exit", codes.append)
    desktop_exit.leave(0)
    desktop_exit.leave(1)
    assert codes == [0, 1]


def test_a_clean_quit_leaves_with_its_code_only_after_the_cleanup(monkeypatch, tmp_path):
    """The process ends after the Host, the job, the tray and the bridge are gone, with the code they produced."""
    events: list[object] = []

    class FakeStdin:
        def close(self):
            events.append("stdin.close")

    class FakeBackend:
        def __init__(self):
            self.stdin = FakeStdin()
            self._code = None

        def poll(self):
            return self._code

        def wait(self, timeout=None):
            events.append("backend.wait")
            self._code = 0
            return 0

    class FakeJob:
        def close(self):
            events.append("job.close")

    class FakeTray:
        def __init__(self):
            self.visible = False

        def run(self):
            pass

        def stop(self):
            events.append("tray.stop")

    class FakeBridge:
        def close(self):
            events.append("bridge.close")

    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(
        desktop_app, "DesktopActivation",
        lambda *_a, **_kw: type("A", (), {"close": lambda self: events.append("activation.close")})(),
    )
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: FakeTray())
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: None)
    monkeypatch.setattr(desktop_app, "leave", events.append)

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    backend = FakeBackend()
    desktop.stdout_thread = type("T", (), {"join": lambda self, _t: None})()
    monkeypatch.setattr(desktop, "start_backend", lambda: setattr(desktop, "backend", backend))
    monkeypatch.setattr(desktop, "read_language", lambda: None)
    monkeypatch.setattr(desktop, "open_window", lambda _ws=None: None)
    desktop.quitting = True
    desktop.job = FakeJob()
    desktop.bridge = FakeBridge()
    desktop.confirmed_exit()

    desktop.run()

    assert events[-1] == 0
    for earlier in ("stdin.close", "backend.wait", "job.close", "tray.stop", "bridge.close", "activation.close"):
        assert events.index(earlier) < len(events) - 1


def test_a_backend_that_never_stops_ends_the_quit_with_a_failure(monkeypatch, tmp_path, capsys):
    """A Host that does not stop is a failed quit: exit code 1, diagnostics kept, and no silent success."""
    left: list[int] = []

    class FakeBackend:
        def __init__(self):
            self.stdin = None
            self._code = None

        def poll(self):
            return self._code

        def wait(self, timeout=None):
            if timeout == 90:      # confirmed_exit's wait; the finally block's waits still return
                raise subprocess.TimeoutExpired("host", timeout)
            return None

    class FakeTray:
        visible = False

        def run(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: type("A", (), {"close": lambda self: None})())
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: FakeTray())
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: None)
    monkeypatch.setattr(desktop_app, "leave", left.append)

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.backend = FakeBackend()
    desktop.stdout_thread = type("T", (), {"join": lambda self, _t: None})()
    monkeypatch.setattr(desktop, "start_backend", lambda: None)
    monkeypatch.setattr(desktop, "read_language", lambda: None)
    monkeypatch.setattr(desktop, "open_window", lambda _ws=None: None)
    desktop.quitting = True
    desktop.confirmed_exit()

    desktop.run()

    assert desktop.exit_code == 1
    assert left == [1]
    assert "TimeoutExpired" in capsys.readouterr().err


def test_launcher_returns_normally_when_the_desktop_hands_over_to_another_instance(monkeypatch, tmp_path):
    """The second instance returns without an exit of its own: no exit code change, no failure dialog."""
    from installer import launch

    boxes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        launch.ctypes.windll.user32, "MessageBoxW",
        lambda _hwnd, text, caption, _flags: boxes.append((caption, text)),
    )
    monkeypatch.setattr(launch.sys, "executable", r"C:\TALYX\.venv\Scripts\pythonw.exe")
    monkeypatch.setattr(launch, "main", lambda _data, *, on_ready=None: None)

    assert launch.run_launcher(["--data-root", str(tmp_path / "second")]) is None
    assert boxes == []


def test_login_entry_propagates_the_desktop_exit_code(monkeypatch, tmp_path):
    """The login entry leaves the ordinary way: the desktop's SystemExit is the process's exit code."""
    from host.desktop import login

    left: list[int] = []
    monkeypatch.setattr(login.argparse.ArgumentParser, "parse_args",
                        lambda self: type("Args", (), {"data_root": str(tmp_path), "node": sys.executable,
                                                       "start_in_tray": True})())
    monkeypatch.setattr(login.os, "chdir", lambda _path: None)
    monkeypatch.setattr(login, "_ensure_stdio", lambda _root: None)
    import host.desktop.__main__ as desktop_main_module
    monkeypatch.setattr(desktop_main_module, "main",
                        lambda *_a, **_kw: (_ for _ in ()).throw(SystemExit(2)))
    from host.desktop import exit as desktop_exit
    monkeypatch.setattr(desktop_exit, "leave", left.append)

    with pytest.raises(SystemExit) as caught:
        login.main()
    assert caught.value.code == 2
    assert left == []


TRAY_FAILURE = """
import os
import sys
import threading
from pathlib import Path
from host.desktop import app as desktop_app

marker = Path(sys.argv[2])
order = []


class FailedTray:
    \"\"\"pystray with its windows denied: a setup thread waits for readiness and the tray thread dies.\"\"\"

    visible = False

    def run(self):
        never = threading.Event()
        threading.Thread(target=never.wait, name="Thread-1 (setup_handler)").start()
        raise PermissionError("[WinError 5] Access is denied.")

    def stop(self):
        order.append("tray.stop")


def record_leave(code):
    marker.write_text("\\n".join([*order, "leave(%d)" % code]), encoding="utf8")
    os._exit(code)


desktop_app.enable_per_monitor_dpi = lambda: None
desktop_app._apply_native_menu_theme = lambda _polarity: None
desktop_app.pystray.Icon = lambda *_args, **_kwargs: FailedTray()
desktop_app.webview.start = lambda *_args, **_kwargs: None
desktop_app.DesktopActivation = lambda *_args, **_kwargs: type("A", (), {"close": lambda self: None})()
desktop_app.leave = record_leave

desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=Path(sys.argv[1]))
desktop.start_backend = lambda: None
desktop.read_language = lambda: None
desktop.open_window = lambda _workspace=None: None
desktop.run()
marker.write_text("run returned without leaving", encoding="utf8")
sys.exit(3)
"""


def test_a_tray_that_never_starts_cannot_pin_the_desktop_process(tmp_path):
    """pystray's stuck setup thread must not keep the process alive; the quit still reports its own code."""
    script = tmp_path / "tray_failure.py"
    script.write_text(TRAY_FAILURE, encoding="utf8")
    marker = tmp_path / "order.txt"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk")])}

    try:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(script), str(tmp_path / "data"), str(marker)],
            cwd=REPO, env=env, capture_output=True, text=True, encoding="utf8", timeout=90,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the desktop never exited after its tray failed to start (stuck non-daemon thread)")

    assert result.returncode == 0, result.stderr
    assert marker.read_text(encoding="utf8").splitlines() == ["tray.stop", "leave(0)"]
    assert "The TALYX tray did not start" in result.stderr