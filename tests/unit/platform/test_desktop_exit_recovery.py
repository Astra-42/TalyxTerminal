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

The remaining work is about *proving* the exit: ``Desktop.run`` only reports what its cleanup finished (a join
that times out is not a finish, and a Host that had to be ended through its job is recorded as forced), never ends
the process itself, so the desktop entry's and the launcher's own ``finally`` blocks still run. The decision to end
the process deliberately instead of through CPython's crashing CLR teardown is taken by
``host.desktop.exit.finish`` at that outer boundary.
"""

from __future__ import annotations

import gc
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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


class FakeTray:
    """pystray's icon surface as the desktop uses it."""

    def __init__(self, order=None, visible=False):
        self.visible = visible
        self.order = order if order is not None else []

    def run(self):
        return None

    def stop(self):
        self.order.append("tray.stop")


class FakeBackend:
    """A Host stand-in whose poll/wait agree: once wait() has returned a code, poll() reports it."""

    def __init__(self, order=None, code=0, wait_raises=None, stop_on_wait=True):
        self.stdin = None
        self.order = order if order is not None else []
        self.code = code
        self.wait_raises = wait_raises
        self.stop_on_wait = stop_on_wait
        self._code = None

    def poll(self):
        return self._code

    def wait(self, timeout=None):
        self.order.append(f"backend.wait({timeout})")
        if self.wait_raises is not None and timeout == self.wait_raises:
            raise subprocess.TimeoutExpired("host", timeout)
        if self.stop_on_wait:
            self._code = self.code
        return self._code


class FakeJob:
    def __init__(self, backend=None, order=None, raises=None):
        self.backend = backend
        self.order = order if order is not None else []
        self.raises = raises

    def close(self):
        self.order.append("job.close")
        if self.raises is not None:
            raise self.raises
        if self.backend is not None and self.backend.poll() is None:
            self.backend._code = 1


def build_run(monkeypatch, tmp_path, *, backend=None, tray=None, activation=None, order=None, view_start=None):
    """A Desktop whose heavy parts are faked, so the real run()/cleanup code is what is exercised.

    Nothing fakes the exit itself: run() must return on its own (a deliberate process exit here would kill pytest).
    """
    events = order if order is not None else []
    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(
        desktop_app, "DesktopActivation",
        lambda *_a, **_kw: activation or SimpleNamespace(close=lambda: events.append("activation.close")),
    )
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: tray or FakeTray(events))
    monkeypatch.setattr(desktop_app.webview, "start",
                        view_start or (lambda *_a, **_kw: events.append("webview.start")))

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.start_backend = lambda: None
    desktop.read_language = lambda: None
    desktop.open_window = lambda _ws=None: None
    if backend is not None:
        desktop.backend = backend
    return desktop, events


def test_the_host_is_spawned_with_a_usable_stderr(monkeypatch, tmp_path):
    """The Host must not inherit pythonw's invalid stderr; code 120 comes from finalising that stream."""
    popen_calls: list[dict] = []

    class FakeProc:
        stdout = iter(["TALYX UI: http://127.0.0.1:8751/\n"])

        def wait(self, timeout=None):
            return 0

    def fake_popen(*_args, **kwargs):
        popen_calls.append(kwargs)
        return FakeProc()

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
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.backend = FakeBackend(code=3)

    with caplog.at_level(logging.WARNING):
        desktop.confirmed_exit()

    assert desktop.exit_code == 1
    assert "Backend exited with non-zero code 3" in caplog.text
    assert desktop.cleanup.parts["host"] == "exited (code 3)"
    assert not desktop.cleanup.ok


def test_a_failed_cleanup_step_is_not_reported_as_finished_by_a_retry(monkeypatch, tmp_path):
    """Closing twice (quit thread, then the run's finally) must not turn a failure into a clean part."""
    order: list[str] = []
    backend = FakeBackend(order)

    class FlakyBridge:
        def __init__(self):
            self.calls = 0

        def close(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("first close failed")

    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.bridge = FlakyBridge()
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)
    desktop.quitting = True
    desktop.confirmed_exit()

    code = desktop.run()

    assert code == 1
    assert desktop.cleanup.parts["bridge"] == "failed"
    assert not desktop.cleanup.ok


def test_stop_interface_keeps_destroying_the_other_windows(monkeypatch, tmp_path):
    """One window that cannot be destroyed must not stop the rest of the interface cleanup."""
    order: list[str] = []

    class BadWindow(FakeWindow):
        def destroy(self):
            order.append("bad.destroy")
            raise RuntimeError("window already gone")

    class GoodWindow(FakeWindow):
        def destroy(self):
            order.append("good.destroy")
            self.destroyed = True

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    first, second = desktop_app.WindowState(), desktop_app.WindowState()
    first.window, second.window = BadWindow(), GoodWindow()
    desktop.windows = [first, second]

    desktop.stop_interface()

    assert order == ["bad.destroy", "good.destroy"]
    assert second.window.destroyed is True
    assert desktop.cleanup.parts["windows"] == "failed"
    assert not desktop.cleanup.ok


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


def test_a_quit_requested_before_the_window_is_ready_still_quits(monkeypatch, tmp_path):
    """A Quit clicked while the window is still loading must not be dropped: nothing can answer, so it quits."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    state = desktop_app.WindowState()
    state.window = FakeWindow()
    state.ready = False          # the page has not finished loading
    state.listening = False
    desktop.windows = [state]
    quits: list[str] = []
    monkeypatch.setattr(desktop, "confirmed_exit", lambda: quits.append("confirmed_exit"))

    desktop.request_exit()
    desktop.exit_thread.join(timeout=10)

    assert desktop.quitting is True
    assert desktop.pending_exit is None
    assert quits == ["confirmed_exit"]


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


def test_finish_decides_at_the_boundary(monkeypatch):
    """The boundary exits deliberately only for a process whose CLR was loaded; otherwise it is a normal exit."""
    from host.desktop import exit as desktop_exit

    left: list[int] = []

    def fake_leave(code):
        left.append(code)          # what os._exit does, but observable
        raise SystemExit(code)

    monkeypatch.setattr(desktop_exit, "leave", fake_leave)

    monkeypatch.setattr(desktop_exit, "clr_loaded", lambda: False)
    with pytest.raises(SystemExit) as normal:
        desktop_exit.finish(0)
    assert normal.value.code == 0 and left == []

    monkeypatch.setattr(desktop_exit, "clr_loaded", lambda: True)
    with pytest.raises(SystemExit) as left_with:
        desktop_exit.finish(3)
    assert left_with.value.code == 3 and left == [3]


def test_a_clean_quit_returns_after_its_cleanup_and_never_ends_the_process(monkeypatch, tmp_path):
    """run() reports; it does not exit, so the entry's and launcher's finally blocks still run."""
    order: list[str] = []
    backend = FakeBackend(order)
    desktop, events = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: order.append("stdout.join"), is_alive=lambda: False)
    desktop.job = FakeJob(backend, order)
    desktop.bridge = SimpleNamespace(close=lambda: order.append("bridge.close"))
    desktop.quitting = True
    desktop.confirmed_exit()

    code = desktop.run()

    assert code == 0
    assert desktop.cleanup.ok, desktop.cleanup.describe()
    for earlier in ("tray.stop", "bridge.close", "job.close", "stdout.join"):
        assert earlier in order
    assert order.index("job.close") < order.index("stdout.join")


def test_a_quit_that_leaves_a_thread_running_is_a_failure(monkeypatch, tmp_path):
    """A join that times out is not a finish: the quit must report a failure, not a clean exit."""

    class StuckThread:
        def join(self, timeout=None):
            return None

        def is_alive(self):
            return True

    order: list[str] = []
    backend = FakeBackend(order)
    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.exit_thread = StuckThread()
    desktop.job = FakeJob(backend, order)
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: True)

    code = desktop.run()

    assert code == 1
    assert not desktop.cleanup.ok
    assert desktop.cleanup.unfinished()["exit_thread"] == "unfinished"
    assert desktop.cleanup.unfinished()["stdout_thread"] == "unfinished"


def test_a_host_that_had_to_be_forced_stopped_is_a_failure(monkeypatch, tmp_path):
    """Ending our own Host through its job after the timeout is recorded as forced, not as a normal stop."""
    order: list[str] = []
    backend = FakeBackend(order, wait_raises=desktop_app.HOST_STOP_SECONDS, stop_on_wait=False)
    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.job = FakeJob(backend, order)
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)

    code = desktop.run()

    assert code == 1
    assert desktop.cleanup.parts["host"] == "forced"
    assert "host" in desktop.cleanup.failed_steps


def test_a_job_that_cannot_close_is_a_failure(monkeypatch, tmp_path):
    order: list[str] = []
    backend = FakeBackend(order)
    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.job = FakeJob(backend, order, raises=OSError("job handle already closed"))
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)

    code = desktop.run()

    assert code == 1
    assert desktop.cleanup.parts["job"] == "failed"


def test_a_cleanup_step_that_raises_is_a_failure(monkeypatch, tmp_path):
    order: list[str] = []
    backend = FakeBackend(order)

    class AngryBridge:
        def close(self):
            raise RuntimeError("bridge already gone")

    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.bridge = AngryBridge()
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)

    code = desktop.run()

    assert code == 1
    assert desktop.cleanup.parts["bridge"] == "failed"


def test_a_window_that_cannot_be_destroyed_is_a_failure(monkeypatch, tmp_path):
    class AngryWindow(FakeWindow):
        def destroy(self):
            raise RuntimeError("window already gone")

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    state = desktop_app.WindowState()
    state.window = AngryWindow()
    desktop.windows = [state]

    desktop.stop_interface()

    assert desktop.cleanup.parts["windows"] == "failed"


def test_attaching_to_an_existing_host_leaves_it_running(monkeypatch, tmp_path):
    """A Host this desktop did not start belongs to someone else: it must not be stopped or waited for."""
    stopped: list[str] = []
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path, attach=True)
    desktop.backend = SimpleNamespace(
        stdin=SimpleNamespace(close=lambda: stopped.append("stdin.close")),
        poll=lambda: None,
        wait=lambda timeout=None: stopped.append("wait"),
    )
    desktop.job = FakeJob(order=stopped)

    desktop._stop_host()

    assert stopped == []
    assert desktop.cleanup.parts["host"] == "left running (attached)"
    assert desktop.cleanup.ok


def test_a_backend_that_never_stops_ends_the_quit_with_a_failure(monkeypatch, tmp_path, capsys):
    """confirmed_exit's own timeout still fails the quit, with the traceback kept for the log."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop.backend = FakeBackend(wait_raises=90, stop_on_wait=False)

    desktop.confirmed_exit()

    assert desktop.exit_code == 1
    assert desktop.cleanup.parts["host"] == "timeout"
    assert "TimeoutExpired" in capsys.readouterr().err


def test_launcher_finishes_with_the_quit_code(monkeypatch, tmp_path):
    """The release launcher ends at its own boundary with the code the desktop reported."""
    from installer import launch

    boxes: list[tuple[str, str]] = []
    finished: list[int] = []
    monkeypatch.setattr(
        launch.ctypes.windll.user32, "MessageBoxW",
        lambda _hwnd, text, caption, _flags: boxes.append((caption, text)),
    )
    monkeypatch.setattr(launch.sys, "executable", r"C:\TALYX\.venv\Scripts\pythonw.exe")
    monkeypatch.setattr(launch, "finish", finished.append)

    monkeypatch.setattr(
        launch, "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=True)), (_ for _ in ()).throw(SystemExit(0))),
    )
    launch.run_launcher(["--data-root", str(tmp_path / "d0")])
    assert finished == [0] and boxes == []

    finished.clear()
    monkeypatch.setattr(launch, "main", lambda _data, *, on_ready=None: (_ for _ in ()).throw(SystemExit(1)))
    launch.run_launcher(["--data-root", str(tmp_path / "d1")])
    assert finished == [1]
    assert len(boxes) == 1 and "TALYX could not start" in boxes[0][1]

    finished.clear()
    boxes.clear()
    monkeypatch.setattr(
        launch, "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=True)), (_ for _ in ()).throw(SystemExit(1))),
    )
    launch.run_launcher(["--data-root", str(tmp_path / "d2")])
    assert finished == [1] and boxes == []

    finished.clear()
    monkeypatch.setattr(
        launch, "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=False)), (_ for _ in ()).throw(RuntimeError("boom"))),
    )
    launch.run_launcher(["--data-root", str(tmp_path / "d3")])
    assert finished == [1]
    assert len(boxes) == 1 and "TALYX exited unexpectedly" in boxes[0][1]


def test_launcher_returns_normally_when_the_desktop_hands_over_to_another_instance(monkeypatch, tmp_path):
    """The second instance returns without an exit of its own: no exit code change, no failure dialog."""
    from installer import launch

    boxes: list[tuple[str, str]] = []
    finished: list[int] = []
    monkeypatch.setattr(
        launch.ctypes.windll.user32, "MessageBoxW",
        lambda _hwnd, text, caption, _flags: boxes.append((caption, text)),
    )
    monkeypatch.setattr(launch.sys, "executable", r"C:\TALYX\.venv\Scripts\pythonw.exe")
    monkeypatch.setattr(launch, "finish", finished.append)
    monkeypatch.setattr(launch, "main", lambda _data, *, on_ready=None: None)

    launch.run_launcher(["--data-root", str(tmp_path / "second")])

    assert finished == [0] and boxes == []


def test_login_entry_finishes_with_the_desktop_exit_code(monkeypatch, tmp_path):
    """The login entry ends at its boundary with the code the desktop entry produced."""
    from host.desktop import login

    finished: list[int] = []
    monkeypatch.setattr(login.argparse.ArgumentParser, "parse_args",
                        lambda self: type("Args", (), {"data_root": str(tmp_path), "node": sys.executable,
                                                       "start_in_tray": True})())
    monkeypatch.setattr(login.os, "chdir", lambda _path: None)
    monkeypatch.setattr(login, "_ensure_stdio", lambda _root: None)
    import host.desktop.__main__ as desktop_main_module
    monkeypatch.setattr(desktop_main_module, "main",
                        lambda *_a, **_kw: (_ for _ in ()).throw(SystemExit(2)))
    from host.desktop import exit as desktop_exit
    monkeypatch.setattr(desktop_exit, "finish", finished.append)

    login.main()

    assert finished == [2]


def test_login_entry_finishes_with_a_failure_after_an_unexpected_error(monkeypatch, tmp_path):
    """A startup error that is not SystemExit must still reach the boundary, not interpreter finalisation."""
    from host.desktop import login

    finished: list[int] = []
    monkeypatch.setattr(login.argparse.ArgumentParser, "parse_args",
                        lambda self: type("Args", (), {"data_root": str(tmp_path), "node": sys.executable,
                                                       "start_in_tray": True})())
    monkeypatch.setattr(login.os, "chdir", lambda _path: None)
    monkeypatch.setattr(login, "_ensure_stdio", lambda _root: None)
    import host.desktop.__main__ as desktop_main_module
    monkeypatch.setattr(desktop_main_module, "main",
                        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("WebView2 failed")))
    from host.desktop import exit as desktop_exit
    monkeypatch.setattr(desktop_exit, "finish", finished.append)

    login.main()

    assert finished == [1]


def test_the_module_entry_finishes_after_an_unexpected_error(monkeypatch):
    """`python -m host.desktop` uses the same boundary: an error after the window exists is a failure, not a crash."""
    from host.desktop import __main__ as entry
    from host.desktop import exit as desktop_exit

    finished: list[int] = []
    monkeypatch.setattr(entry, "finish", finished.append)
    monkeypatch.setattr(desktop_exit, "finish", finished.append)
    monkeypatch.setattr(entry, "main", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("window loop died")))
    entry.run_module()
    assert finished == [1]

    finished.clear()
    monkeypatch.setattr(entry, "main", lambda *_a, **_kw: (_ for _ in ()).throw(SystemExit(3)))
    entry.run_module()
    assert finished == [3]


def test_the_desktop_entry_closes_its_dev_frontend_and_lock_before_returning(monkeypatch, tmp_path):
    """The source entry's finally really waits for its dev frontend process and releases the lock."""
    import socket

    from host.desktop import __main__ as entry

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    events: list[str] = []
    real_popen = subprocess.Popen
    children: list = []

    class RecordingFrontend:
        """A real dev-frontend process (an HTTP server standing in for vite) whose wait() is observable."""

        def __init__(self, child):
            self.child = child
            self.pid = child.pid
            self.returncode = child.returncode

        def poll(self):
            self.returncode = self.child.poll()
            return self.returncode

        def wait(self, timeout=None):
            events.append(f"frontend.wait({timeout})")
            self.returncode = self.child.wait(timeout=timeout)
            return self.returncode

    def start_frontend(_args, **kwargs):
        child = real_popen(
            [sys.executable, "-B", "-m", "http.server", str(port), "--bind", "127.0.0.1"],
            cwd=kwargs.get("cwd"), env=kwargs.get("env"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        frontend = RecordingFrontend(child)
        children.append(frontend)
        return frontend

    class FakeDesktop:
        def __init__(self, *_a, **_kw):
            self.started = True

        def run(self, *_a, **_kw):
            events.append("desktop.run")
            return 0

    monkeypatch.setenv("TALYX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TALYX_RELEASE_LAUNCHER", raising=False)
    monkeypatch.setattr(entry, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(entry, "Desktop", FakeDesktop)
    monkeypatch.setattr(
        entry, "DesktopInstance",
        lambda root: SimpleNamespace(acquire=lambda: True, close=lambda: events.append("desktop_lock.close")),
    )
    monkeypatch.setattr(entry, "HostInstance", SimpleNamespace(running=lambda root: None))
    monkeypatch.setattr(entry, "HostAlreadyRunning", RuntimeError)
    monkeypatch.setattr(entry.subprocess, "Popen", start_frontend)
    monkeypatch.setattr("sys.argv", ["talyx", "--frontend-port", str(port), "--node", sys.executable,
                                     "--backend-port", "8751"])

    try:
        with pytest.raises(SystemExit) as done:
            entry.main()
    finally:
        # The desktop entry freezes the library graph for its own process; this test leaves the interpreter as it was.
        gc.unfreeze()

    assert done.value.code == 0
    assert events == ["desktop.run", "frontend.wait(30)", "desktop_lock.close"]
    assert len(children) == 1
    assert children[0].child.poll() is not None, "the dev frontend process outlived the desktop entry"


CROSS_LAYER = """
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from host.desktop import __main__ as entry
from host.desktop import app as desktop_app
from installer import launch

marker = Path(sys.argv[1])
data = Path(sys.argv[2])
order = []


class FakeTray:
    visible = False

    def run(self):
        return None

    def stop(self):
        order.append("tray.stop")


class FakeBackend:
    stdin = None

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


desktop_app.enable_per_monitor_dpi = lambda: None
desktop_app._apply_native_menu_theme = lambda _polarity: None
desktop_app.DesktopActivation = lambda *_a, **_kw: SimpleNamespace(close=lambda: order.append("activation.close"))
desktop_app.pystray.Icon = lambda *_a, **_kw: FakeTray()
desktop_app.webview.start = lambda *_a, **_kw: order.append("webview.start")

desktop = desktop_app.Desktop("http://127.0.0.1:1/", backend_port=1, data_root=data)
desktop.backend = FakeBackend()
desktop.start_backend = lambda: None
desktop.read_language = lambda: None
desktop.open_window = lambda _workspace=None: None
real_run = desktop.run


def run_and_mark(*args, **kwargs):
    code = real_run(*args, **kwargs)
    order.append("run.returned(%s)" % code)
    return code


desktop.run = run_and_mark

entry.Desktop = lambda *_a, **_kw: desktop
entry.enable_per_monitor_dpi = lambda: None
entry.DesktopInstance = lambda root: SimpleNamespace(acquire=lambda: True, close=lambda: order.append("desktop_lock.close"))
entry.HostInstance = SimpleNamespace(running=lambda root: None)
entry.HostAlreadyRunning = RuntimeError
launch_log = SimpleNamespace(flush=lambda: order.append("log.flush"), close=lambda: order.append("log.close"))
launch._configure_stdio = lambda log: launch_log


def record_finish(code):
    marker.write_text("\\n".join([*order, "finish(%s)" % code]), encoding="utf8")
    os._exit(code)


launch.finish = record_finish
launch.run_launcher(["--data-root", str(data)])
marker.write_text("run_launcher returned without finishing", encoding="utf8")
sys.exit(9)
"""


def test_a_pending_update_starts_only_after_the_cleanup(monkeypatch, tmp_path):
    """The update runs after the Host, its job and the windows are gone, not before."""
    order: list[str] = []
    backend = FakeBackend(order)
    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)
    desktop.job = FakeJob(backend, order)
    desktop.quitting = True
    desktop.pending_update = (tmp_path / "update.exe", "0.3.5")
    monkeypatch.setattr(desktop_app.install, "start", lambda *_a: order.append("install.start"))
    monkeypatch.setattr(desktop_app, "update_folder", lambda _root: tmp_path)

    code = desktop.run()

    assert code == 0 and desktop.cleanup.ok
    assert order.index("install.start") > order.index("job.close")
    assert desktop.pending_update == (tmp_path / "update.exe", "0.3.5")   # a skipped update keeps its state


def test_a_pending_update_does_not_start_while_the_host_is_still_running(monkeypatch, tmp_path, caplog):
    order: list[str] = []
    backend = FakeBackend(order, stop_on_wait=False)     # nothing ever sets an exit code: the Host keeps running
    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)
    desktop.quitting = True
    desktop.pending_update = (tmp_path / "update.exe", "0.3.5")
    monkeypatch.setattr(desktop_app.install, "start", lambda *_a: order.append("install.start"))
    monkeypatch.setattr(desktop_app, "update_folder", lambda _root: tmp_path)

    with caplog.at_level(logging.WARNING):
        code = desktop.run()

    assert code == 1 and not desktop.cleanup.ok
    assert "install.start" not in order
    assert "Skipping pending update" in caplog.text


def test_a_pending_update_keeps_the_failure_state_and_says_so(monkeypatch, tmp_path, caplog):
    """A quit that left work unfinished still starts a ready update, but never hides the failure."""
    order: list[str] = []
    backend = FakeBackend(order)
    desktop, _ = build_run(monkeypatch, tmp_path, backend=backend, order=order)
    desktop.stdout_thread = SimpleNamespace(join=lambda _t: None, is_alive=lambda: False)
    desktop.quitting = True
    desktop.exit_code = 1                    # e.g. a cleanup step failed earlier
    desktop.pending_update = (tmp_path / "update.exe", "0.3.5")
    monkeypatch.setattr(desktop_app.install, "start", lambda *_a: order.append("install.start"))
    monkeypatch.setattr(desktop_app, "update_folder", lambda _root: tmp_path)

    with caplog.at_level(logging.WARNING):
        code = desktop.run()

    assert code == 1
    assert "install.start" in order
    assert "Proceeding with pending update" in caplog.text
    assert "non-zero desktop exit code 1" in caplog.text


def test_the_inner_result_reaches_every_outer_finally_before_the_process_ends(tmp_path):
    """run() must return through the entry's finally and the launcher's finally before the boundary decides."""
    script = tmp_path / "cross_layer.py"
    script.write_text(CROSS_LAYER, encoding="utf8")
    marker = tmp_path / "order.txt"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "sdk")])}

    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(script), str(marker), str(tmp_path / "data")],
        cwd=REPO, env=env, capture_output=True, text=True, encoding="utf8", timeout=120,
    )

    assert result.returncode == 0, result.stderr
    lines = marker.read_text(encoding="utf8").splitlines()
    assert "run.returned(0)" in lines, lines
    assert lines.index("run.returned(0)") < lines.index("desktop_lock.close") < lines.index("log.flush")
    assert lines[-1] == "finish(0)"
    assert not any(line.startswith("leave") for line in lines)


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
marker.write_text("\\n".join([*order, "run.returned(%s)" % code, "cleanup.ok=%s" % desktop.cleanup.ok]), encoding="utf8")
print("tray_available=%s exit_code=%s" % (desktop.tray_available, code), flush=True)
sys.exit(code)
"""


def test_a_tray_that_never_starts_cannot_pin_the_desktop_process(tmp_path):
    """pystray's stuck setup thread must not keep the process alive; run() still returns its own code."""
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
    assert "tray_available=False exit_code=0" in result.stdout
    lines = marker.read_text(encoding="utf8").splitlines()
    assert lines[0] == "tray.stop"
    assert "run.returned(0)" in lines and "cleanup.ok=True" in lines
    assert "The TALYX tray did not start" in result.stderr