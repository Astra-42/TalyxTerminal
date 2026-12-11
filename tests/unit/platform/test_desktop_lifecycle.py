"""Desktop lifecycle tests: graceful exit ordering, launcher exit classification,
suspended Job attach, tray/minimized window wake & visibility, and pending update install."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from host.desktop import app as desktop_app
from host.desktop import install as desktop_install
from host.updates import Updates, current_version, release


def test_desktop_confirmed_exit_and_finally_wait_before_job_close(monkeypatch, tmp_path):
    events: list[str] = []

    class FakeStdin:
        def close(self):
            events.append("stdin.close")

    class FakeBackend:
        def __init__(self):
            self.stdin = FakeStdin()
            self._code: int | None = None

        def poll(self):
            return self._code

        def wait(self, timeout=None):
            events.append(f"backend.wait({self._code})")
            self._code = 0
            return 0

    class FakeJob:
        def __init__(self, backend):
            self.backend = backend

        def close(self):
            if self.backend.poll() is None:
                self.backend._code = 1
            events.append(f"job.close(backend_code={self.backend.poll()})")

    class FakeTray:
        def __init__(self):
            self.stopped = False

        def run(self):
            pass

        def stop(self):
            self.stopped = True
            events.append("tray.stop")

    class FakeBridge:
        def close(self):
            events.append("bridge.close")

    class FakeWindow:
        def destroy(self):
            events.append("window.destroy")

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    backend = FakeBackend()
    desktop.backend = backend
    desktop.job = FakeJob(backend)
    desktop.bridge = FakeBridge()
    desktop.tray = FakeTray()
    state = desktop_app.WindowState()
    state.window = FakeWindow()
    desktop.windows = [state]

    desktop.confirmed_exit()
    assert desktop.exit_code == 0
    assert events.index("window.destroy") < events.index("stdin.close")
    assert events.index("bridge.close") < events.index("stdin.close")
    assert backend.poll() == 0

    events.clear()
    backend2 = FakeBackend()
    job2 = FakeJob(backend2)
    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(
        desktop_app,
        "DesktopActivation",
        lambda *_a, **_kw: SimpleNamespace(close=lambda: events.append("activation.close")),
    )
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: FakeTray())
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: None)

    desktop2 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop2.stdout_thread = SimpleNamespace(join=lambda _t: events.append("stdout.join"), is_alive=lambda: False)

    def fake_start_backend():
        desktop2.backend = backend2
        desktop2.job = job2
        desktop2.bridge = FakeBridge()

    monkeypatch.setattr(desktop2, "start_backend", fake_start_backend)
    monkeypatch.setattr(desktop2, "read_language", lambda: None)
    monkeypatch.setattr(desktop2, "open_window", lambda _ws=None: None)

    ready_seen: list[bool] = []
    rc = desktop2.run(on_ready=lambda inst: ready_seen.append(inst.started))
    assert rc == 0
    assert ready_seen == [True]
    assert events.index("stdin.close") < events.index("job.close(backend_code=0)")


def test_desktop_request_exit_handles_no_open_windows(tmp_path):
    """A quit with no window to ask still quits: the request must not be dropped when nothing can answer it."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8760/", backend_port=8760, data_root=tmp_path)
    desktop.start_in_tray = True
    desktop.windows = []
    desktop.last_active = None
    desktop.exit_preview = lambda: {"workspaces": []}
    exited = threading.Event()
    desktop.confirmed_exit = lambda: exited.set()

    desktop.request_exit()
    assert desktop.quitting is True
    assert desktop.pending_exit is None
    assert desktop.exit_thread is not None
    desktop.exit_thread.join(timeout=5)
    assert exited.is_set()


def test_launcher_distinguishes_startup_failure_from_normal_and_quit_exits(monkeypatch, tmp_path):
    from installer import launch

    boxes: list[tuple[str, str]] = []
    finished: list[int] = []
    monkeypatch.setattr(
        launch.ctypes.windll.user32,
        "MessageBoxW",
        lambda _hwnd, text, caption, _flags: boxes.append((caption, text)),
    )
    monkeypatch.setattr(launch.sys, "executable", r"C:\TALYX\.venv\Scripts\pythonw.exe")
    # The boundary is where the process would end; here it only records the code so the test process survives.
    monkeypatch.setattr(launch, "finish", finished.append)

    boxes.clear()
    monkeypatch.setattr(
        launch,
        "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=True)), (_ for _ in ()).throw(SystemExit(0))),
    )
    launch.run_launcher(["--data-root", str(tmp_path / "d0")])
    assert finished == [0]
    assert boxes == []

    finished.clear()
    boxes.clear()
    monkeypatch.setattr(launch, "main", lambda _data, *, on_ready=None: (_ for _ in ()).throw(SystemExit(1)))
    launch.run_launcher(["--data-root", str(tmp_path / "d1")])
    assert finished == [1]
    assert len(boxes) == 1 and "TALYX could not start" in boxes[0][1]

    finished.clear()
    boxes.clear()
    monkeypatch.setattr(
        launch,
        "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=True)), (_ for _ in ()).throw(SystemExit(1))),
    )
    launch.run_launcher(["--data-root", str(tmp_path / "d2")])
    assert finished == [1]
    assert boxes == []

    finished.clear()
    boxes.clear()
    monkeypatch.setattr(
        launch,
        "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=False)), (_ for _ in ()).throw(RuntimeError("boom"))),
    )
    launch.run_launcher(["--data-root", str(tmp_path / "d3")])
    assert finished == [1]
    assert len(boxes) == 1 and "TALYX exited unexpectedly" in boxes[0][1]


@pytest.mark.slow
def test_desktop_suspended_job_exit_code_guard_and_host_close_update_tasks(monkeypatch, tmp_path):
    """Desktop starts backend suspended on win32 before Job attach, skips update installer when
    backend is still alive, joins tray_thread in finally on exception, and Host.close awaits update tasks."""
    from aiohttp import web

    from host.app import Host, HostConfig
    from host.secrets import MemorySecrets

    popen_calls: list[dict] = []
    job_calls: list[dict] = []

    class _FakeProc:
        def __init__(self, *_a, **kw):
            popen_calls.append(kw)
            self.stdout = iter(["TALYX UI: http://127.0.0.1:8751/\n"])
            self.killed = False

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.killed = True

    with monkeypatch.context() as mp:
        mp.setattr(desktop_app.subprocess, "Popen", _FakeProc)
        mp.setattr(desktop_app, "Job", lambda proc, **kw: job_calls.append(kw) or SimpleNamespace(close=lambda: None))
        mp.setattr(desktop_app, "Bridge", lambda *_a, **_k: SimpleNamespace(close=lambda: None))
        desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
        desktop.start_backend()
        assert len(popen_calls) == 1
        if desktop_app.sys.platform == "win32":
            assert popen_calls[0]["creationflags"] & 0x00000004
            assert job_calls == [{"suspended": True, "allow_breakaway": True}]
        desktop.stdout_thread.join(timeout=5)

    tray_events: list[str] = []
    installer_calls: list[tuple] = []

    class _FakeTray:
        def run(self):
            tray_events.append("tray.run")

        def stop(self):
            tray_events.append("tray.stop")

    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: _FakeTray())
    monkeypatch.setattr(desktop_app.install, "start", lambda *a: installer_calls.append(a))

    desktop2 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    monkeypatch.setattr(desktop2, "start_backend", lambda: None)
    monkeypatch.setattr(desktop2, "read_language", lambda: None)
    monkeypatch.setattr(desktop2, "open_window", lambda _ws=None: None)
    desktop2.quitting = True
    desktop2.exit_code = 1
    desktop2.backend = SimpleNamespace(
        stdin=None, poll=lambda: None,
        wait=lambda timeout=None: (_ for _ in ()).throw(subprocess.TimeoutExpired("host", timeout)),
    )
    desktop2.pending_update = (tmp_path / "update.exe", "0.3.1")
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: None)
    assert desktop2.run() == 1
    assert installer_calls == []
    assert "tray.stop" in tray_events

    tray_events.clear()
    desktop3 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    monkeypatch.setattr(desktop3, "start_backend", lambda: None)
    monkeypatch.setattr(desktop3, "read_language", lambda: None)
    monkeypatch.setattr(desktop3, "open_window", lambda _ws=None: None)
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        desktop3.run()
    assert "tray.stop" in tray_events

    async def async_checks():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "host_data",
                user_dir=tmp_path / "host_user",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        cancelled: list[str] = []

        async def sleeper(name: str):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        host.update_checks = asyncio.create_task(sleeper("update_checks"))
        host.updates.downloading = asyncio.create_task(sleeper("downloading"))
        await asyncio.sleep(0)
        await host.close()
        assert host.update_checks.cancelled()
        assert host.updates.downloading.cancelled()
        assert set(cancelled) == {"update_checks", "downloading"}

        payload = b"TALYX-UPDATE-BINARY" * 2048
        expected_sha = hashlib.sha256(payload).hexdigest()
        app = web.Application()

        async def _serve_installer(_r):
            return web.Response(body=payload)

        app.router.add_get("/installer.exe", _serve_installer)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            host2 = Host(
                HostConfig(
                    data_dir=tmp_path / "host_data2",
                    user_dir=tmp_path / "host_user2",
                    secrets_store=MemorySecrets(),
                    only=set(),
                )
            )
            await host2.updates._fetch(
                {"version": "0.3.9", "notes": "Release notes"},
                {"kind": "Setup", "url": f"http://127.0.0.1:{port}/installer.exe", "sha256": expected_sha, "size": len(payload)},
            )
            dl = host2.updates.state["download"]
            assert dl["state"] == "ready"
            assert Path(dl["path"]).read_bytes() == payload
            assert (host2.updates.folder / "notes-0.3.9.md").read_text(encoding="utf-8") == "Release notes"
            await host2.close()
        finally:
            await runner.cleanup()

    asyncio.run(async_checks())


def test_capture_render_surface_restores_minimized_and_tray_windows(monkeypatch):
    """_render_surface_for_capture transparently wakes minimized/tray windows and always restores them."""
    from host.desktop import capture as desktop_capture

    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    monkeypatch.setattr(desktop_capture.time, "sleep", lambda _secs: None)

    def make_env(*, form_visible: bool, control_visible: bool, iconic: bool, prior_exstyle: int = 0x100):
        calls: list[tuple] = []

        class FakeUser32:
            def IsIconic(self, hwnd):
                calls.append(("IsIconic", hwnd))
                return 1 if iconic else 0

            def GetWindowLongPtrW(self, hwnd, idx):
                calls.append(("GetWindowLongPtrW", hwnd, idx))
                return prior_exstyle

            def SetWindowLongPtrW(self, hwnd, idx, val):
                calls.append(("SetWindowLongPtrW", hwnd, idx, val))
                return prior_exstyle

            def SetLayeredWindowAttributes(self, hwnd, key, alpha, flags):
                calls.append(("SetLayeredWindowAttributes", hwnd, key, alpha, flags))
                return 1

            def ShowWindow(self, hwnd, cmd):
                calls.append(("ShowWindow", hwnd, cmd))
                return 1

        control = SimpleNamespace(Visible=control_visible)
        form = SimpleNamespace(
            Handle=SimpleNamespace(ToInt64=lambda: 0x123456789),
            Visible=form_visible,
            browser=SimpleNamespace(webview=control),
            Invoke=lambda fn: fn(),
        )
        js_calls: list[str] = []
        state = SimpleNamespace(window=SimpleNamespace(native=form), js=lambda code: js_calls.append(code))
        monkeypatch.setattr(desktop_capture, "_win32_user32", lambda: FakeUser32())
        return state, control, calls, js_calls

    state, control, calls, js_calls = make_env(form_visible=False, control_visible=False, iconic=False)
    with pytest.raises(RuntimeError, match="boom"):
        with desktop_capture._render_surface_for_capture(state):
            assert control.Visible is True
            assert (
                "SetWindowLongPtrW",
                0x123456789,
                desktop_capture.GWL_EXSTYLE,
                0x100 | desktop_capture.WS_EX_LAYERED | desktop_capture.WS_EX_NOACTIVATE,
            ) in calls
            assert ("SetLayeredWindowAttributes", 0x123456789, 0, 0, desktop_capture.LWA_ALPHA) in calls
            assert ("ShowWindow", 0x123456789, desktop_capture.SW_SHOWNOACTIVATE) in calls
            assert js_calls == ["void document.body.offsetHeight"]
            raise RuntimeError("boom")
    assert control.Visible is False
    assert ("ShowWindow", 0x123456789, desktop_capture.SW_HIDE) in calls
    assert calls[-1] == ("SetWindowLongPtrW", 0x123456789, desktop_capture.GWL_EXSTYLE, 0x100)

    state, control, calls, _ = make_env(form_visible=True, control_visible=False, iconic=True)
    with desktop_capture._render_surface_for_capture(state):
        assert control.Visible is True
        assert ("ShowWindow", 0x123456789, desktop_capture.SW_SHOWNOACTIVATE) in calls
    assert control.Visible is False
    assert ("ShowWindow", 0x123456789, desktop_capture.SW_SHOWMINNOACTIVE) in calls

    state, control, calls, js_calls = make_env(form_visible=True, control_visible=True, iconic=False)
    with desktop_capture._render_surface_for_capture(state):
        assert control.Visible is True
    assert not any(c[0] in {"SetWindowLongPtrW", "ShowWindow", "SetLayeredWindowAttributes"} for c in calls)
    assert js_calls == []


def test_desktop_restore_shows_webview_before_js_and_never_blocks(monkeypatch, tmp_path):
    """Restoring or maximizing a desktop window makes WebView2 visible immediately and dispatches JS asynchronously."""
    events: list[str] = []
    js_started = threading.Event()
    js_release = threading.Event()
    js_done = threading.Event()
    js_calls: list[str] = []

    class _EventSlot:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

        def fire(self):
            for fn in list(self.handlers):
                fn()

    class _FakeWindow:
        def __init__(self):
            self.events = SimpleNamespace(
                before_show=_EventSlot(),
                before_load=_EventSlot(),
                loaded=_EventSlot(),
                closing=_EventSlot(),
                closed=_EventSlot(),
                maximized=_EventSlot(),
                restored=_EventSlot(),
                minimized=_EventSlot(),
            )
            self.native = SimpleNamespace(Invoke=lambda fn: fn())

        def show(self):
            events.append("window.show")

        def evaluate_js(self, script: str):
            events.append("js.start")
            js_started.set()
            assert js_release.wait(timeout=5.0)
            js_calls.append(script)
            events.append("js.end")
            if len(js_calls) >= 2:
                js_done.set()

    fake_window = _FakeWindow()
    monkeypatch.setattr(desktop_app.webview, "create_window", lambda *_a, **_kw: fake_window)

    desktop = desktop_app.Desktop("http://127.0.0.1:8760/", backend_port=8760, data_root=tmp_path)
    monkeypatch.setattr(desktop, "page_shown", lambda _state, shown: events.append(f"page_shown:{shown}"))

    state = desktop.open_window()
    state.ready = True

    # restored.fire() returns while evaluate_js is still gated on js_release (proves async dispatch deterministically).
    fake_window.events.restored.fire()
    assert events[0] == "page_shown:True"
    assert js_calls == []
    assert js_started.wait(timeout=2.0)

    fake_window.events.maximized.fire()
    assert events.count("page_shown:True") == 2
    js_release.set()

    assert js_done.wait(timeout=3.0)
    assert len(js_calls) == 2
    assert "maximized:false" in js_calls[0].lower()
    assert "maximized:true" in js_calls[1].lower()

    events.clear()
    state.frame = None
    desktop.bring_to_front(state)
    assert events == ["page_shown:True", "window.show"]


def test_notify_maximized_resets_dispatch_flag_on_unexpected_exception():
    """An unexpected exception from WebView2 evaluate_js must log and reset _maximized_dispatching, never wedge."""

    class _CustomJsError(Exception):
        pass

    state = desktop_app.WindowState()
    state.ready = True
    calls: list[str] = []
    done = threading.Event()

    class _FlakyWindow:
        def __init__(self):
            self.fail_once = True

        def evaluate_js(self, script: str):
            if self.fail_once:
                self.fail_once = False
                raise _CustomJsError("WebView2 disposed")
            calls.append(script)
            done.set()

    state.window = _FlakyWindow()
    state.notify_maximized(True)

    deadline = time.monotonic() + 2.0
    while state._maximized_dispatching and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state._maximized_dispatching is False

    state.notify_maximized(False)
    assert done.wait(timeout=2.0)
    assert len(calls) == 1 and "maximized:false" in calls[0].lower()


def test_auto_update_runs_after_nonzero_backend_exit_and_records_install_errors(monkeypatch, tmp_path):
    """Desktop still runs pending update after non-zero backend exit once backend stopped; install script has
    Get-Process fallback + /LOG + error JSON; Updates._settle surfaces install.json error."""
    started_updates: list[tuple[Path, str, Path]] = []
    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _p: None)
    monkeypatch.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(desktop_app.install, "start", lambda inst, ver, folder: started_updates.append((inst, ver, folder)))
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: SimpleNamespace(run=lambda: None, stop=lambda: None))
    monkeypatch.setattr(desktop_app.Image, "open", lambda *_a, **_kw: object())

    desktop = desktop_app.Desktop("http://127.0.0.1:8765/", backend_port=8765, data_root=tmp_path)
    fake_backend = SimpleNamespace(stdin=None, poll=lambda: 1, wait=lambda timeout=None: 1)

    def fake_start_backend():
        desktop.backend = fake_backend
        desktop.bridge = SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(desktop, "start_backend", fake_start_backend)
    monkeypatch.setattr(desktop, "read_language", lambda: None)
    monkeypatch.setattr(desktop, "open_window", lambda *_a, **_kw: None)

    installer_path = tmp_path / "platform" / "updates" / "TALYX-Setup-9.9.9.exe"
    installer_path.parent.mkdir(parents=True, exist_ok=True)
    installer_path.write_bytes(b"MZ")

    def fake_webview_start(*_a, **_kw):
        desktop.quitting = True
        desktop.exit_code = 1
        desktop.pending_update = (installer_path, "9.9.9")

    monkeypatch.setattr(desktop_app.webview, "start", fake_webview_start)

    code = desktop.run()
    assert code == 1
    assert started_updates == [(installer_path, "9.9.9", tmp_path / "platform" / "updates")]

    ps = desktop_install.script(
        4242,
        installer_path,
        "9.9.9",
        installer_path.parent / "install.json",
        [str(tmp_path / "app/.venv/Scripts/pythonw.exe"), "-B", str(tmp_path / "app/launch.py")],
        str(tmp_path / "app"),
        install_dir=tmp_path / "app",
    )
    assert "Get-CimInstance Win32_Process -ErrorAction Stop" in ps
    assert "Get-Process -ErrorAction SilentlyContinue" in ps
    assert f'/LOG="{installer_path.parent / "install.log"}"' in ps
    assert "ConvertTo-Json -Compress" in ps

    major, minor, patch = release(current_version())
    next_ver = f"{major}.{minor}.{patch + 1}"
    updates_dir = tmp_path / "updates-settle"
    updates_dir.mkdir(parents=True)
    (updates_dir / "install.json").write_text(
        json.dumps({"version": next_ver, "installer": f"TALYX-Setup-{next_ver}.exe", "code": -1, "error": "Access is denied"}),
        encoding="utf-8",
    )
    upd = Updates(lambda: False, updates_dir, fresh=True)
    assert upd.state["problem"] is not None
    assert "code -1: Access is denied" in upd.state["problem"]
    assert upd.state["checkedAt"] is None


def test_desktop_visibility_reconciles_win32_state_and_wakes_on_activate(monkeypatch, tmp_path):
    """Late pywebview minimized threads cannot hide a visible window; WM_ACTIVATE/WM_SIZE wake WebView2 synchronously."""
    from host.desktop import frame as desktop_frame

    seen_visibility: list[bool] = []
    win_state = {"visible": True, "iconic": False}

    monkeypatch.setattr(desktop_frame.user32, "IsWindowVisible", lambda _hwnd: 1 if win_state["visible"] else 0)
    monkeypatch.setattr(desktop_frame.user32, "IsIconic", lambda _hwnd: 1 if win_state["iconic"] else 0)
    monkeypatch.setattr(desktop_frame.user32, "CallWindowProcW", lambda *_a: 0)

    frm = object.__new__(desktop_frame.Frame)
    frm.hwnd = 1234
    frm._min_size = (960, 600)
    frm._dpi = 96
    frm._icons = {}
    frm._restore_size = None
    frm._was_zoomed = False
    frm._restoring = False
    frm._pending_restore = False
    frm._pos_depth = 0
    frm._on_visibility = seen_visibility.append
    frm.previous = 0

    win_state["iconic"] = True
    frm._proc(1234, desktop_frame.WM_SIZE, desktop_frame.SIZE_MINIMIZED, 0)
    assert seen_visibility[-1] is False

    win_state["iconic"] = False
    frm._proc(1234, desktop_frame.WM_ACTIVATE, 1, 0)
    assert seen_visibility[-1] is True

    focused: list[bool] = []
    control = SimpleNamespace(Visible=False, Focus=lambda: focused.append(True))
    state = desktop_app.WindowState()
    state.frame = frm
    state.window = SimpleNamespace(native=SimpleNamespace(browser=SimpleNamespace(webview=control)))
    desktop = desktop_app.Desktop("http://127.0.0.1:8760/", backend_port=8760, data_root=tmp_path)

    desktop._apply_page_shown(state, False)
    assert control.Visible is True
    assert focused == [True]

    desktop._apply_page_shown(state, False, force=True)
    assert control.Visible is False


def test_desktop_layout_scale_preloads_zoom_disables_zoom_control_and_validates_set_zoom(monkeypatch, tmp_path):
    """Desktop reads layoutScale before window creation, applies initial ZoomFactor and disables built-in
    WebView2 zoom before load_url, and WindowAPI.set_zoom validates finite numeric bounds."""
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(desktop_app.i18n, "configure", lambda *_a: None)
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Func={"Object": lambda fn: fn}, Object="Object"))

    class _FakeBridge:
        def __init__(self, scale_value):
            self.scale_value = scale_value
            self.keys_requested: list[str] = []

        def call(self, action, payload):
            assert action == "platform.settings.read"
            self.keys_requested = list(payload["keys"])
            return {
                "values": {
                    "language": {"value": "en"},
                    "themePreset": {"value": "dark"},
                    "themeBackground": {"value": None},
                    "layoutScale": {"value": self.scale_value},
                }
            }

    desktop = desktop_app.Desktop("http://127.0.0.1:8761/", backend_port=8761, data_root=tmp_path)
    desktop.bridge = _FakeBridge(125)
    desktop.read_language()
    assert "layoutScale" in desktop.bridge.keys_requested
    assert desktop.zoom_factor == pytest.approx(1.25)

    # Clamps out-of-range and invalid values to declared bounds / default.
    assert desktop_app._layout_scale_factor(200) == pytest.approx(1.5)
    assert desktop_app._layout_scale_factor(50) == pytest.approx(0.8)
    assert desktop_app._layout_scale_factor(True) == pytest.approx(1.0)
    assert desktop_app._layout_scale_factor("125") == pytest.approx(1.0)
    assert desktop_app._layout_scale_factor(float("nan")) == pytest.approx(1.0)

    events: list[tuple] = []

    class _EventSlot:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

        def fire(self):
            for fn in list(self.handlers):
                fn()

    class _FakeSettings:
        def __init__(self):
            self.IsZoomControlEnabled = True

    class _FakeCore:
        def __init__(self):
            self.NavigationStarting = _EventSlot()
            self.Settings = _FakeSettings()

    class _FakeControl:
        def __init__(self):
            self.CoreWebView2 = _FakeCore()
            self._zoom = 1.0

        @property
        def ZoomFactor(self):
            return self._zoom

        @ZoomFactor.setter
        def ZoomFactor(self, value):
            self._zoom = value
            events.append(("zoom", value))

    control = _FakeControl()

    class _FakeWindow:
        def __init__(self):
            self.events = SimpleNamespace(
                before_show=_EventSlot(),
                before_load=_EventSlot(),
                loaded=_EventSlot(),
                closing=_EventSlot(),
                closed=_EventSlot(),
                maximized=_EventSlot(),
                restored=_EventSlot(),
                minimized=_EventSlot(),
            )
            self.native = SimpleNamespace(
                browser=SimpleNamespace(webview=control),
                Invoke=lambda fn: fn(),
            )
            self.url = "http://127.0.0.1:8761/"

        def load_url(self, target):
            events.append(("load_url", target, control.CoreWebView2.Settings.IsZoomControlEnabled, control.ZoomFactor))

        def get_current_url(self):
            return self.url

    fake_window = _FakeWindow()
    captured_api: list[desktop_app.WindowAPI] = []

    def fake_create_window(*_a, **kw):
        captured_api.append(kw["js_api"])
        return fake_window

    monkeypatch.setattr(desktop_app.webview, "create_window", fake_create_window)
    # Build a fake generic Func[Object] callable on System.
    class _FuncType:
        def __class_getitem__(cls, _item):
            return lambda fn: fn

    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Func=_FuncType, Object=object))

    desktop.open_window()
    fake_window.events.loaded.fire()
    assert control.CoreWebView2.Settings.IsZoomControlEnabled is False
    assert control.ZoomFactor == pytest.approx(1.25)
    assert events == [
        ("zoom", 1.25),
        ("load_url", "http://127.0.0.1:8761/", False, 1.25),
    ]

    api = captured_api[0]
    api.set_zoom(1.4)
    assert control.ZoomFactor == pytest.approx(1.4)
    assert desktop.zoom_factor == pytest.approx(1.4)

    # Opening a second (detached workspace) window inherits current desktop.zoom_factor and disables built-in zoom.
    control2 = _FakeControl()
    fake_window2 = _FakeWindow()
    fake_window2.native = SimpleNamespace(browser=SimpleNamespace(webview=control2), Invoke=lambda fn: fn())
    monkeypatch.setattr(desktop_app.webview, "create_window", lambda *_a, **kw: (captured_api.append(kw["js_api"]), fake_window2)[1])
    state1 = desktop.windows[0]
    state1.ready = True
    state1.frame = SimpleNamespace(maximized=lambda: False)
    state1.js = lambda _script: []
    state2 = desktop.open_window("ws-detached")
    fake_window2.events.loaded.fire()
    assert control2.CoreWebView2.Settings.IsZoomControlEnabled is False
    assert control2.ZoomFactor == pytest.approx(1.4)

    # Bridge reconnect re-reads layoutScale and syncs ZoomFactor across all ready windows.
    state2.ready = True
    state2.frame = SimpleNamespace(maximized=lambda: False)
    state1.notify_maximized = lambda _m: None
    state2.notify_maximized = lambda _m: None
    desktop.bridge.scale_value = 115
    desktop._on_bridge_reconnect()
    assert desktop.zoom_factor == pytest.approx(1.15)
    assert control.ZoomFactor == pytest.approx(1.15)
    assert control2.ZoomFactor == pytest.approx(1.15)

    for bad in (0.4, 2.6, float("nan"), float("inf"), True, "bad", None):
        with pytest.raises(ValueError):
            api.set_zoom(bad)

    fake_window.url = "https://untrusted.example/"
    with pytest.raises(PermissionError):
        api.set_zoom(1.0)


def test_capture_handles_fractional_zoom_and_dpi_boundaries():
    """crop_box and rects_close accept fractional zoom/DPI rounding while rejecting genuine resize or movement."""
    from host.desktop import capture as desktop_capture

    # 1279x799 physical client at 133% layout zoom -> float CSS viewport 961.654 x 600.752.
    box_133 = desktop_capture.crop_box((1279, 799), [961.654, 600.752, 0.0, 48.0, 961.654, 600.752])
    assert box_133 == (0, 64, 1279, 799)

    # 1280x800 at 125% OS DPI x 115% layout zoom (= 1.4375x) with integer-truncated innerWidth/innerHeight.
    # Full-width panel reaches right edge within fractional truncation tolerance.
    box_115 = desktop_capture.crop_box((1600, 1000), [1113.0, 695.0, 0.0, 48.0, 1113.0, 695.0])
    assert box_115 == (0, 69, 1600, 1000)

    # Genuine mid-capture aspect change is still rejected.
    with pytest.raises(desktop_capture.PanelNotCapturable, match="changed size"):
        desktop_capture.crop_box((1600, 800), [1000.0, 800.0, 0.0, 0.0, 500.0, 400.0])

    # Subpixel jitter within tolerance passes; real panel movement fails.
    assert desktop_capture.rects_close([961.65, 600.75, 0.0, 48.0, 961.65, 600.75], [961.65, 600.75, 0.2, 48.1, 961.65, 600.75])
    assert not desktop_capture.rects_close([961.65, 600.75, 0.0, 48.0, 961.65, 600.75], [961.65, 600.75, 10.0, 48.0, 961.65, 600.75])
    assert not desktop_capture.rects_close([961.65, 600.75, 0.0, 48.0, 961.65, 600.75], None)


def test_invalidate_stale_web_cache_clears_only_http_caches_and_retries_on_error(monkeypatch, tmp_path):
    """Startup cache invalidation deletes only WebView2 HTTP/code caches on dist build changes,
    preserves Local/Session Storage & IndexedDB, and leaves the stamp untouched on OSError so next launch retries."""
    profile = tmp_path / "desktop"
    dist_dir = tmp_path / "web_dist"
    stamp_file = profile / desktop_app.WEB_CACHE_STAMP_NAME

    cache_dir = profile / "EBWebView" / "Default" / "Cache"
    code_cache_dir = profile / "EBWebView" / "Default" / "Code Cache"
    local_storage = profile / "EBWebView" / "Default" / "Local Storage" / "leveldb"
    session_storage = profile / "EBWebView" / "Default" / "Session Storage"
    indexed_db = profile / "EBWebView" / "Default" / "IndexedDB"

    def populate_profile() -> None:
        (cache_dir / "Cache_Data").mkdir(parents=True, exist_ok=True)
        (cache_dir / "Cache_Data" / "data_0").write_bytes(b"stale-http")
        (code_cache_dir / "js").mkdir(parents=True, exist_ok=True)
        (code_cache_dir / "js" / "index").write_bytes(b"stale-js")
        local_storage.mkdir(parents=True, exist_ok=True)
        (local_storage / "000001.ldb").write_bytes(b"user-local")
        session_storage.mkdir(parents=True, exist_ok=True)
        (session_storage / "000001.log").write_bytes(b"user-session")
        indexed_db.mkdir(parents=True, exist_ok=True)
        (indexed_db / "user.db").write_bytes(b"user-idb")

    populate_profile()

    # Without built web/dist/index.html (dev mode): do nothing.
    assert desktop_app.frontend_build_stamp(dist_dir) is None
    assert desktop_app.invalidate_stale_web_cache(profile, dist_dir) is False
    assert (cache_dir / "Cache_Data" / "data_0").is_file()
    assert not stamp_file.exists()

    # Built dist without prior stamp (<= v0.3.3 upgrade): clear only HTTP caches and write stamp.
    (dist_dir / "shared").mkdir(parents=True)
    (dist_dir / "entries").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>v1</html>", encoding="utf-8")
    (dist_dir / "shared" / "0-11111111.js").write_text("export default 1;", encoding="utf-8")
    (dist_dir / "entries" / "market-22222222.js").write_text("export const m = 1;", encoding="utf-8")

    stamp_v1 = desktop_app.frontend_build_stamp(dist_dir)
    assert stamp_v1 is not None
    assert desktop_app.invalidate_stale_web_cache(profile, dist_dir) is True
    assert not cache_dir.exists()
    assert not code_cache_dir.exists()
    assert (local_storage / "000001.ldb").read_bytes() == b"user-local"
    assert (session_storage / "000001.log").read_bytes() == b"user-session"
    assert (indexed_db / "user.db").read_bytes() == b"user-idb"
    assert stamp_file.read_text(encoding="utf-8").strip() == stamp_v1

    # Same build stamp on next startup: keep newly built cache untouched.
    (cache_dir / "Cache_Data").mkdir(parents=True, exist_ok=True)
    (cache_dir / "Cache_Data" / "fresh").write_bytes(b"fresh-v1")
    assert desktop_app.invalidate_stale_web_cache(profile, dist_dir) is False
    assert (cache_dir / "Cache_Data" / "fresh").read_bytes() == b"fresh-v1"

    # Build change + OSError during deletion: stamp stays at v1 so next startup retries.
    (dist_dir / "entries" / "market-33333333.js").write_text("export const m = 2;", encoding="utf-8")
    (code_cache_dir / "js").mkdir(parents=True, exist_ok=True)
    (code_cache_dir / "js" / "v1").write_bytes(b"v1-code")
    stamp_v2 = desktop_app.frontend_build_stamp(dist_dir)
    assert stamp_v2 != stamp_v1

    real_rmtree = desktop_app.shutil.rmtree

    def flaky_rmtree(path, *args, **kwargs):
        if Path(path) == code_cache_dir:
            raise PermissionError("locked by antivirus")
        return real_rmtree(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(desktop_app.shutil, "rmtree", flaky_rmtree)
        assert desktop_app.invalidate_stale_web_cache(profile, dist_dir) is False
    assert stamp_file.read_text(encoding="utf-8").strip() == stamp_v1
    assert code_cache_dir.exists()

    # Next startup without lock succeeds, clears remaining cache, and writes v2 stamp.
    assert desktop_app.invalidate_stale_web_cache(profile, dist_dir) is True
    assert not code_cache_dir.exists()
    assert stamp_file.read_text(encoding="utf-8").strip() == stamp_v2
    assert (local_storage / "000001.ldb").read_bytes() == b"user-local"

    # Desktop.run() calls invalidate_stale_web_cache strictly before webview.start().
    order: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
        mp.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
        mp.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: SimpleNamespace(close=lambda: None))
        mp.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: SimpleNamespace(run=lambda: None, stop=lambda: None))
        mp.setattr(desktop_app.Image, "open", lambda *_a, **_kw: object())
        mp.setattr(
            desktop_app,
            "invalidate_stale_web_cache",
            lambda prof, dist: order.append(f"invalidate:{prof == profile}:{dist == desktop_app.ROOT / 'web' / 'dist'}"),
        )
        mp.setattr(desktop_app.webview, "start", lambda *_a, **_kw: order.append("webview.start"))
        desktop_run = desktop_app.Desktop("http://127.0.0.1:8766/", backend_port=8766, profile=profile, data_root=tmp_path)
        mp.setattr(desktop_run, "start_backend", lambda: None)
        mp.setattr(desktop_run, "read_language", lambda: None)
        mp.setattr(desktop_run, "open_window", lambda *_a, **_kw: None)
        assert desktop_run.run() == 0
    assert order == ["invalidate:True:True", "webview.start"]


def test_desktop_request_exit_falls_back_when_loaded_window_not_listening(tmp_path):
    """Tray -> Quit falls back to confirmed_exit when loaded window(s) have no exit listener (e.g. error boundary),
    while preserving pending exit for not-yet-ready windows and delivering to another listening window."""
    desktop = desktop_app.Desktop("http://127.0.0.1:8762/", backend_port=8762, data_root=tmp_path)
    exited = threading.Event()
    desktop.confirmed_exit = lambda: exited.set()
    desktop.exit_preview = lambda: (_ for _ in ()).throw(RuntimeError("bridge unavailable"))

    crashed_window = desktop_app.WindowState()
    crashed_window.ready = True
    crashed_window.listening = False
    desktop.windows = [crashed_window]

    desktop.request_exit()
    assert desktop.quitting is True
    assert desktop.pending_exit is None
    assert desktop.exit_thread is not None
    desktop.exit_thread.join(timeout=5)
    assert exited.is_set()

    # A window that is not ready cannot answer either: the quit happens instead of the request being dropped.
    desktop2 = desktop_app.Desktop("http://127.0.0.1:8763/", backend_port=8763, data_root=tmp_path)
    loading_window = desktop_app.WindowState()
    loading_window.ready = False
    loading_window.listening = False
    desktop2.windows = [loading_window]
    desktop2.exit_preview = lambda: {"workspaces": []}
    desktop2.open_interface = lambda: loading_window
    exited2 = threading.Event()
    desktop2.confirmed_exit = lambda: exited2.set()

    desktop2.request_exit()
    assert desktop2.quitting is True
    assert desktop2.pending_exit is None
    assert desktop2.exit_thread is not None
    desktop2.exit_thread.join(timeout=5)
    assert exited2.is_set()

    # When active window is not listening but another loaded window IS listening, deliver to the listening window.
    desktop3 = desktop_app.Desktop("http://127.0.0.1:8764/", backend_port=8764, data_root=tmp_path)
    dispatched: list[str] = []
    healthy = desktop_app.WindowState()
    healthy.ready = True
    healthy.listening = True
    healthy.js = lambda script: dispatched.append(script)
    crashed = desktop_app.WindowState()
    crashed.ready = True
    crashed.listening = False
    desktop3.windows = [healthy, crashed]
    desktop3.exit_preview = lambda: {"workspaces": []}
    desktop3.open_interface = lambda: crashed

    desktop3.request_exit()
    assert desktop3.quitting is False
    assert desktop3.exit_thread is None
    assert len(dispatched) == 1 and "talyx-desktop-exit" in dispatched[0]
    assert desktop3.pending_exit["deliveredTo"] == healthy.id
