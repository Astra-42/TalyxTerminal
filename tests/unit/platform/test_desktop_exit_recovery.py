"""Desktop exit regression tests for the reported Windows quit defects.

Two separate problems were observed when quitting with Settings -> Exit TALYX:

1. The Host, started by the release launcher (``pythonw.exe``), inherited an unusable stderr handle. Its logging
   buffered into that stream, the flush at interpreter exit failed, and CPython reports a failed finalisation as
   exit code 120 - so an otherwise clean quit was logged as ``Backend exited with non-zero code 120 during desktop
   quit``.  The desktop now gives the Host its own output stream (``stderr=STDOUT`` into the pipe it already
   drains), which both removes the false failure and puts Host diagnostics in the desktop log.

2. pystray starts a non-daemon setup thread from inside ``Icon.run`` and only releases it once the tray windows
   exist.  When creating them is denied (``ChangeWindowMessageFilterEx`` raised WinError 5 here), the tray thread
   died while that setup thread waited forever, so the interpreter could never finish and the desktop process
   stayed alive after its window and Host were gone.  The tray thread is now a daemon thread (the setup thread
   inherits the flag, so a failed tray cannot pin the process), a failed tray is logged, and closing the window
   without a tray quits instead of hiding the window with no way back.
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


def test_closing_the_window_quits_when_there_is_no_tray(monkeypatch, tmp_path):
    """Without a tray a hidden window can never come back, so closing must quit instead of hiding."""

    class FakeWindow:
        def __init__(self):
            self.hidden = self.destroyed = False

        def hide(self):
            self.hidden = True

        def destroy(self):
            self.destroyed = True

    state = desktop_app.WindowState()
    state.window = FakeWindow()
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    exits: list[str] = []
    monkeypatch.setattr(desktop, "confirmed_exit", lambda: exits.append("confirmed_exit"))
    monkeypatch.setattr(desktop, "hide", lambda _state: exits.append("hide"))

    desktop.tray_available = True
    desktop.close_window(state)
    assert exits == ["hide"] and not desktop.quitting

    exits.clear()
    desktop.tray_available = False
    desktop.close_window(state)
    assert desktop.exit_thread is not None
    desktop.exit_thread.join(timeout=10)
    assert exits == ["confirmed_exit"] and desktop.quitting


def test_quitting_leaves_with_the_real_code_without_the_clr_teardown(monkeypatch):
    """The desktop's cleanup runs in run(); the process then leaves deliberately with that code.

    CPython's teardown of Python.NET raises inside the CLR on some machines (0xE0434352) after the cleanup has
    already finished, so quitting exits with the code the desktop reported instead of crashing.
    """
    from host.desktop import exit as desktop_exit

    codes: list[int] = []
    monkeypatch.setattr(desktop_exit.os, "_exit", codes.append)
    desktop_exit.leave(0)
    desktop_exit.leave(1)
    assert codes == [0, 1]


TRAY_FAILURE = """
import sys
import threading
from pathlib import Path
from host.desktop import app as desktop_app


class FailedTray:
    \"\"\"pystray with its windows denied: a setup thread waits for readiness and the tray thread dies.\"\"\"

    visible = False

    def run(self):
        never = threading.Event()
        threading.Thread(target=never.wait, name="Thread-1 (setup_handler)").start()
        raise PermissionError("[WinError 5] Access is denied.")

    def stop(self):
        pass


desktop_app.enable_per_monitor_dpi = lambda: None
desktop_app._apply_native_menu_theme = lambda _polarity: None
desktop_app.pystray.Icon = lambda *_args, **_kwargs: FailedTray()
desktop_app.webview.start = lambda *_args, **_kwargs: None
desktop_app.DesktopActivation = lambda *_args, **_kwargs: type("A", (), {"close": lambda self: None})()

desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=Path(sys.argv[1]))
desktop.start_backend = lambda: None
desktop.read_language = lambda: None
desktop.open_window = lambda _workspace=None: None
code = desktop.run()
print("tray_available=%s" % desktop.tray_available)
print("exit_code=%s" % code)
print("reached_end", flush=True)
sys.exit(code)
"""


def test_a_tray_that_never_starts_cannot_pin_the_desktop_process(tmp_path):
    """The tray thread must be a daemon so pystray's stuck setup thread cannot keep the process alive."""
    script = tmp_path / "tray_failure.py"
    script.write_text(TRAY_FAILURE, encoding="utf8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk")])}

    try:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(script), str(tmp_path / "data")],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf8",
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            "the desktop never exited after its tray failed to start (stuck non-daemon thread)"
        )

    assert result.returncode == 0, result.stderr
    assert "reached_end" in result.stdout, result.stdout
    assert "tray_available=False" in result.stdout
    assert "exit_code=0" in result.stdout
    assert "The TALYX tray did not start" in result.stderr
