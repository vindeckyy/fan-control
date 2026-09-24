#!/usr/bin/env python3
"""Windows GUI application launcher for Fan Control.

Hosts the React dashboard locally on loopback, provides the native IPC bridge,
and displays the application using pywebview (Edge WebView2), standalone Edge
app mode, or the system browser.
"""

from __future__ import annotations

import atexit
import collections
import ctypes
import hmac
import json
import mimetypes
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer

from fan_alerts import DesktopAlerts
from fan_backend import DemoBackend
from fan_controller import FanController
from fan_diagnostics import diagnostic_export
from fan_hostops import (
    CURVE_IMPORT_NAME,
    DIAGNOSTICS_EXPORT_NAME,
    HISTORY_EXPORT_NAME,
    HOST_METHODS,
    curve_export_name,
    curve_export_text,
    curve_import_params,
    export_history_csv,
)
from fan_rpc import RpcClient, RpcError, control_socket_path
from fan_runtime import runtime_dir, scoped_data_dir, targets_installed_daemon

APP_TITLE = "Fan Control"

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def clipboard_text(text):
    """Put text on the Windows clipboard (ctypes only, no extra dependency)."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = (wintypes.HWND,)
    user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)

    payload = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        raise OSError(ctypes.get_last_error(), "cannot open the clipboard")
    try:
        if not user32.EmptyClipboard():
            raise OSError(ctypes.get_last_error(), "cannot empty the clipboard")
        handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(payload))
        if not handle:
            raise OSError(ctypes.get_last_error(), "cannot allocate clipboard memory")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            raise OSError(ctypes.get_last_error(), "cannot lock clipboard memory")
        ctypes.memmove(pointer, payload, len(payload))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(_CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise OSError(ctypes.get_last_error(), "cannot set clipboard data")
    finally:
        user32.CloseClipboard()


class _OpenFileNameW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", wintypes.DWORD),
        ("hwndOwner", wintypes.HWND),
        ("hInstance", wintypes.HINSTANCE),
        ("lpstrFilter", wintypes.LPCWSTR),
        ("lpstrCustomFilter", wintypes.LPWSTR),
        ("nMaxCustFilter", wintypes.DWORD),
        ("nFilterIndex", wintypes.DWORD),
        ("lpstrFile", wintypes.LPWSTR),
        ("nMaxFile", wintypes.DWORD),
        ("lpstrFileTitle", wintypes.LPWSTR),
        ("nMaxFileTitle", wintypes.DWORD),
        ("lpstrInitialDir", wintypes.LPCWSTR),
        ("lpstrTitle", wintypes.LPCWSTR),
        ("Flags", wintypes.DWORD),
        ("nFileOffset", wintypes.WORD),
        ("nFileExtension", wintypes.WORD),
        ("lpstrDefExt", wintypes.LPCWSTR),
        ("lCustData", wintypes.LPARAM),
        ("lpfnHook", ctypes.c_void_p),
        ("lpTemplateName", wintypes.LPCWSTR),
        ("pvReserved", ctypes.c_void_p),
        ("dwReserved", wintypes.DWORD),
        ("FlagsEx", wintypes.DWORD),
    ]


_FILE_FILTER = (
    "All files (*.*)\0*.*\0"
    "JSON (*.json)\0*.json\0"
    "CSV (*.csv)\0*.csv\0\0"
)


def file_dialog(mode, suggested):
    """Native save/open dialog; returns the chosen path, or None if cancelled.

    comdlg32 is used directly so the dialog works in every window mode (the
    Edge-app window has no scripting channel, and the frozen bundles exclude
    tkinter). Called from a worker thread: the dialog pumps its own loop.
    """
    comdlg32 = ctypes.WinDLL("comdlg32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # OFN_EXPLORER | OFN_NOCHANGEDIR | OFN_PATHMUSTEXIST
    flags = 0x00080000 | 0x00000008 | 0x00000800
    if mode == "save":
        flags |= 0x00000002  # OFN_OVERWRITEPROMPT
        call = comdlg32.GetSaveFileNameW
    else:
        flags |= 0x00001000  # OFN_FILEMUSTEXIST
        call = comdlg32.GetOpenFileNameW

    buffer = ctypes.create_unicode_buffer(1024)
    # Only a save dialog may pre-fill a name: for open, OFN_FILEMUSTEXIST would
    # reject the suggestion itself instead of letting the user browse.
    buffer.value = suggested if mode == "save" else ""
    info = _OpenFileNameW()
    info.lStructSize = ctypes.sizeof(_OpenFileNameW)
    info.hwndOwner = user32.GetForegroundWindow()
    info.lpstrFilter = _FILE_FILTER
    info.nFilterIndex = 1
    info.lpstrFile = ctypes.cast(buffer, wintypes.LPWSTR)
    info.nMaxFile = len(buffer)
    info.lpstrTitle = APP_TITLE
    info.Flags = flags
    if not call(ctypes.byref(info)):
        # CommDlgExtendedError is per-thread and only meaningful right here: 0
        # means the user cancelled, anything else means the dialog never opened.
        comdlg32.CommDlgExtendedError.restype = wintypes.DWORD
        error = comdlg32.CommDlgExtendedError()
        if error:
            raise OSError(f"the file dialog could not open (code 0x{error:04X})")
        return None  # cancelled; GTK treats that as a no-op too
    return buffer.value


class _NotifyIconDataW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0, 1, 2
_NIF_MESSAGE, _NIF_ICON, _NIF_TIP, _NIF_INFO = 0x01, 0x02, 0x04, 0x10
_NIIF_INFO = 0x01
_WM_APP = 0x8000
_IDI_APPLICATION = 32512

_tray_lock = threading.Lock()
_tray_data = None
_tray_warned = False


def _create_tray_icon():
    """A hidden window holding a tray icon; the balloon is shown on it."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    user32.CreateWindowExW.argtypes = (
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    )
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.LoadIconW.argtypes = (wintypes.HINSTANCE, wintypes.LPCWSTR)
    user32.LoadIconW.restype = wintypes.HICON
    shell32.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(_NotifyIconDataW))
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    # A system window class keeps this to one call: no class registration and
    # no window procedure, the icon never needs to handle its messages.
    hwnd = user32.CreateWindowExW(0, "STATIC", APP_TITLE, 0, 0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
    data = _NotifyIconDataW()
    data.cbSize = ctypes.sizeof(_NotifyIconDataW)
    data.hWnd = hwnd
    data.uID = 1
    data.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
    data.uCallbackMessage = _WM_APP + 1
    data.hIcon = user32.LoadIconW(None, ctypes.cast(ctypes.c_void_p(_IDI_APPLICATION), wintypes.LPCWSTR))
    data.szTip = APP_TITLE
    if not shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(data)):
        error = ctypes.get_last_error()
        user32.DestroyWindow(hwnd)
        raise OSError(error, "Shell_NotifyIcon failed")
    atexit.register(_remove_tray_icon, data)
    return data


def _remove_tray_icon(data):
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(_NotifyIconDataW))
        shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(data))
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.DestroyWindow(data.hWnd)
    except OSError:
        pass


def notify(title, body):
    """Desktop notification (tray balloon); True when the shell took it.

    fan_gtk delivers alerts with Gio.Notification; the Windows shell adds a tray
    icon and shows the balloon on it. A failure is logged once and never breaks
    the app: the caller falls back to an in-app toast, and the next alert tries
    the tray again.
    """
    global _tray_data, _tray_warned
    with _tray_lock:
        try:
            if _tray_data is None:
                _tray_data = _create_tray_icon()
            _tray_data.szInfoTitle = title[:63]
            _tray_data.szInfo = body[:255]
            _tray_data.dwInfoFlags = _NIIF_INFO
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            shell32.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(_NotifyIconDataW))
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            _tray_data.uFlags = _NIF_INFO  # a balloon update only needs the info fields
            if not shell32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(_tray_data)):
                # Explorer can restart under us and drop the icon. NIM_ADD reads
                # the identity fields (message, icon, tooltip), so they have to
                # be in uFlags again before re-adding, and the balloon modify
                # then goes back to NIF_INFO.
                _tray_data.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
                if not shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(_tray_data)):
                    raise OSError(ctypes.get_last_error(), "Shell_NotifyIcon failed")
                _tray_data.uFlags = _NIF_INFO
                if not shell32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(_tray_data)):
                    raise OSError(ctypes.get_last_error(), "Shell_NotifyIcon failed")
            return True
        except OSError as exc:
            # Deliberately no latch: a shell that appears later (login, Explorer
            # restart, session unlock) starts receiving alerts again. Only the
            # warning is deduplicated, so a broken shell cannot spam the log.
            if not _tray_warned:
                _tray_warned = True
                print(f"desktop notifications unavailable: {exc}", file=sys.stderr)
            return False


class _HostOps:
    """The shell side of the dashboard's Export / Import / Copy buttons.

    ``rpc`` needs ``handle(method, params)``; ``choose`` is a
    ``(mode, suggested_name) -> path | None`` dialog; ``clipboard`` takes text;
    ``emit`` reports the outcome as a toast event. All four are injected so the
    operations can be tested without touching real dialogs or the clipboard.
    """

    def __init__(self, rpc, choose, clipboard, emit):
        self.rpc = rpc
        self._choose = choose
        self._clipboard = clipboard
        self._emit = emit

    def handle(self, method, params):
        if method == "diagnostics.copy":
            self._clipboard(diagnostic_export(self.rpc))
            self._emit("toast", {"message": "Diagnostics copied"})
            return {"ok": True}

        jobs = {
            "history.pick_export": self._export_history,
            "diagnostics.pick_export": self._export_diagnostics,
            "curves.pick_export": self._export_curve,
            "curves.pick_import": self._import_curve,
        }
        # The dialog opens after this reply, exactly like the GTK shell: the
        # outcome reaches the user as a toast event.
        threading.Thread(target=jobs[method], args=(params,), daemon=True).start()
        return {"ok": True, "async": True}

    def _guarded(self, action):
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - a silent button is worse
            self._emit("toast", {"message": str(exc)})

    def _save(self, suggested, text):
        path = self._choose("save", suggested)
        if not path:
            return False
        pathlib.Path(path).write_text(text, encoding="utf-8")
        return True

    def _export_history(self, params):
        def run():
            csv_text = export_history_csv(self.rpc)
            if self._save(HISTORY_EXPORT_NAME, csv_text):
                self._emit("toast", {"message": "History exported"})

        self._guarded(run)

    def _export_diagnostics(self, params):
        def run():
            if self._save(DIAGNOSTICS_EXPORT_NAME, diagnostic_export(self.rpc)):
                self._emit("toast", {"message": "Diagnostics exported"})

        self._guarded(run)

    def _export_curve(self, params):
        def run():
            text = curve_export_text(self.rpc.handle("curves.export", params))
            if self._save(curve_export_name(params), text):
                self._emit("toast", {"message": "Curve exported"})

        self._guarded(run)

    def _import_curve(self, params):
        def run():
            path = self._choose("open", CURVE_IMPORT_NAME)
            if not path:
                return
            data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            curve = curve_import_params(data, path)
            self.rpc.handle("curves.set", curve)
            self._emit("toast", {"message": f"Imported {curve['name']}"})

        self._guarded(run)


BRIDGE_JS = """\
(function(){
  if (window.__fanControl) return;
  window.__fanControl = {
    async call(method, params = {}) {
      const response = await fetch('/rpc', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Fan-Token': window.__FAN_TOKEN || ''},
        body: JSON.stringify({method, params})
      });
      const data = await response.json();
      if (data && typeof data === 'object' && data.__fan_error) {
        const err = new Error(data.__fan_error.message || 'daemon error');
        err.code = data.__fan_error.code || 'UNKNOWN';
        throw err;
      }
      if (data && typeof data === 'object' && data.error) {
        const msg = typeof data.error === 'object' ? data.error.message : data.error;
        throw new Error(msg || 'daemon error');
      }
      return (data && data.result !== undefined) ? data.result : data;
    },
    event(name, payload) {
      window.dispatchEvent(new CustomEvent('fan-event', {detail: {name, payload}}));
    }
  };

  let active = true;
  window.addEventListener('beforeunload', () => { active = false; });

  async function pollLive() {
    if (!active) return;
    try {
      const res = await window.__fanControl.call('live');
      window.__fanControl.event('live', res);
    } catch (_) {}
    setTimeout(pollLive, 500);
  }

  async function pollEvents() {
    if (!active) return;
    try {
      const res = await fetch('/events', {headers: {'X-Fan-Token': window.__FAN_TOKEN || ''}});
      const data = await res.json();
      for (const ev of (data && data.events) || []) window.__fanControl.event(ev.name, ev.payload);
    } catch (_) {}
    setTimeout(pollEvents, 500);
  }

  setTimeout(pollLive, 250);
  setTimeout(pollEvents, 400);
})();
"""


def ui_root() -> pathlib.Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = pathlib.Path(sys._MEIPASS)
        candidates = [
            meipass / "ui" / "dist",
            meipass / "ui",
            meipass / "dist",
        ]
        for path in candidates:
            if (path / "index.html").is_file():
                return path
    here = pathlib.Path(__file__).resolve().parent
    exe_dir = pathlib.Path(sys.executable).resolve().parent
    candidates = [
        here / "ui" / "dist",
        exe_dir / "ui" / "dist",
        exe_dir / "ui",
        pathlib.Path("C:\\Program Files\\fan-control\\ui"),
        pathlib.Path("C:\\Program Files (x86)\\fan-control\\ui"),
    ]
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    return here / "ui" / "dist"


def _find_app_browser() -> str | None:
    """The Chromium browser to open the dashboard window with, if installed."""
    for candidate in (
        pathlib.Path("C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"),
        pathlib.Path("C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe"),
        pathlib.Path("C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"),
        pathlib.Path("C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("msedge") or shutil.which("chrome")


_PROFILE_PREFIX = "fan-control-app-profile-"
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_INVALID_PARAMETER = 87
_STILL_ACTIVE = 259


def profile_dir_for(pid: int) -> pathlib.Path:
    """The browser profile one dashboard window uses.

    One directory per process: two windows must not share a profile, and a
    profile left half-written by a crashed run must not be adopted by the next.
    """
    return pathlib.Path(tempfile.gettempdir()) / f"{_PROFILE_PREFIX}{pid}"


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid still exists. It is never signalled.

    Only ever asked about a leftover profile, so a pid that has been reused
    answers "alive" and the directory is kept: the safe direction.
    """
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True  # exists, but not ours to inspect
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # ERROR_INVALID_PARAMETER is the only "no such process" answer: access
        # denied means the process is there, just protected.
        return ctypes.get_last_error() != _ERROR_INVALID_PARAMETER
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _profile_in_use(directory: pathlib.Path) -> bool:
    """Whether a browser still holds this profile open.

    Chromium keeps `<profile>/lockfile` open for as long as the browser runs, so
    an exclusive open the system refuses means a window is still using the
    profile -- and killing the launcher does not close the window it opened. The
    lock file itself outlives a clean exit, so only a successful exclusive open
    proves the profile is free; anything else is treated as "still in use".
    """
    if os.name != "nt":
        # The lock file is Chromium's Windows profile artifact; the GTK shell
        # never passes a user-data-dir at all.
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.CreateFileW(str(directory / "lockfile"), _GENERIC_READ, 0, None,
                                  _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if handle != ctypes.c_void_p(-1).value:
        kernel32.CloseHandle(handle)
        return False
    error = ctypes.get_last_error()
    if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
        return False  # no lock file: no browser ever claimed this profile
    return True


def remove_profile_dir(directory: pathlib.Path, deadline_s: float = 1.5) -> bool:
    """Delete a dashboard profile, but only once no browser is using it.

    The browser holds handles inside its profile -- and holds the lock file --
    for a moment after the launcher's process exits, so one best-effort rmtree
    removes only part of it, silently, or tears the cache out from under a
    window that is still open. Retry while the profile is held instead of
    abandoning tens of megabytes of cache per launch.
    """
    deadline = time.monotonic() + deadline_s
    while True:
        if not _profile_in_use(directory):
            shutil.rmtree(directory, ignore_errors=True)
            if not directory.exists():
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def sweep_stale_profiles() -> list[pathlib.Path]:
    """Remove dashboard profiles whose window is gone.

    A profile is named after the process that created it, so one whose pid no
    longer exists is a candidate -- but a browser outlives a killed launcher, so
    the profile itself decides whether it is still in use.
    """
    removed = []
    for entry in pathlib.Path(tempfile.gettempdir()).glob(f"{_PROFILE_PREFIX}*"):
        suffix = entry.name[len(_PROFILE_PREFIX):]
        if not suffix.isdigit() or not entry.is_dir():
            continue
        pid = int(suffix)
        if pid == os.getpid() or _pid_alive(pid):
            continue
        if remove_profile_dir(entry):
            removed.append(entry)
    return removed


class _InProcessAdapter:
    def __init__(self, controller: FanController):
        self.controller = controller

    def handle(self, method: str, params: dict | None = None):
        return self.controller.handle(method, params or {})

    def close(self):
        self.controller.close()


class _RpcClientAdapter:
    def __init__(self, client: RpcClient):
        self.client = client

    def handle(self, method: str, params: dict | None = None):
        return self.client.call(method, params or {})

    def close(self):
        self.client.close()


def _make_request_handler(rpc_adapter, dist_dir: pathlib.Path, tracker: dict | None = None, token: str | None = None, host_ops=None, events=None):
    class FanRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Silence HTTP server logs

        def _token_ok(self, provided):
            if token is None:
                return True
            if not isinstance(provided, str):
                return False
            # Constant-time compare: this loopback surface is reachable by any
            # local process, so a byte-at-a-time probe must not learn the token.
            return hmac.compare_digest(
                provided.encode("utf-8", "surrogateescape"), token.encode("utf-8"))

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if (parsed.path or "").rstrip("/") == "/rpc":
                # GET /rpc only ever falls through to the document; require the
                # token here too so the path is not an unauthenticated probe.
                if not self._token_ok(urllib.parse.parse_qs(parsed.query).get("token", [None])[0]):
                    self.send_error(403, "Forbidden")
                    return
            if tracker is not None:
                tracker["last_seen"] = time.time()
                tracker["connected"] = True

            if (parsed.path or "").rstrip("/") == "/events":
                # Shell-side events (toasts) for the bridge poller; the Edge-app
                # window has no script channel, so polling is the only delivery.
                if not self._token_ok(self.headers.get("X-Fan-Token")):
                    self.send_error(403, "Forbidden")
                    return
                body = json.dumps({"events": events() if events else []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            req_path = urllib.parse.unquote(parsed.path or "/").lstrip("/") or "index.html"
            if req_path.endswith("/"):
                req_path += "index.html"

            if req_path == "bridge.js":
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(BRIDGE_JS.encode("utf-8"))
                return

            file_path = (dist_dir / req_path).resolve()
            try:
                file_path.relative_to(dist_dir.resolve())
            except ValueError:
                # The request climbed out of the bundle (../ traversal). Refuse
                # it instead of falling back, so a sibling whose path merely
                # shares the dist prefix cannot be read either.
                self.send_error(403, "Forbidden")
                return
            if not file_path.is_file():
                # Fall back to index.html for SPA hash/history routes
                file_path = dist_dir / "index.html"
                if not file_path.is_file():
                    self.send_error(404, "File not found")
                    return

            if file_path.name == "index.html":
                # The document is the one response that carries the injected
                # token, so it must not be readable without it; bundle assets
                # hold no secret and cannot propagate a query string to
                # subresource loads. Answer 404 rather than 403 so a local
                # prober learns nothing and the browser's automatic
                # /favicon.ico request stays silent in the console.
                if not self._token_ok(urllib.parse.parse_qs(parsed.query).get("token", [None])[0]):
                    self.send_error(404, "Not found")
                    return

            try:
                content = file_path.read_bytes()
            except OSError:
                self.send_error(500, "Read error")
                return

            mime_type, _ = mimetypes.guess_type(str(file_path))
            if not mime_type:
                mime_type = "application/octet-stream"

            if file_path.name == "index.html":
                # Inject fan token + bridge script inline (window.__FAN_TOKEN
                # must be set before bridge.js runs its fetches) and loosen
                # CSP to allow localhost fetch
                bridge = '<script src="/bridge.js"></script>'
                if token is not None:
                    bridge = ('<script>window.__FAN_TOKEN="' + token + '";</script>' + bridge)
                content = content.replace(b"<head>", ('<head>' + bridge).encode("utf-8"))
                content = content.replace(b"connect-src 'none'", b"connect-src 'self'")
                mime_type = "text/html; charset=utf-8"

            self.send_response(200)
            self.send_header("Content-Type", mime_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self):
            if tracker is not None:
                tracker["last_seen"] = time.time()
                tracker["connected"] = True
            if self.path != "/rpc":
                self.send_error(404, "Not found")
                return
            # Token required: stops a malicious page in another browser tab
            # from driving the daemon via a cross-origin fetch (CSRF).
            if not self._token_ok(self.headers.get("X-Fan-Token")):
                self.send_error(403, "Forbidden")
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body.decode("utf-8"))
                method = payload.get("method", "")
                params = payload.get("params") or {}
                if host_ops is not None and method in HOST_METHODS:
                    result = host_ops.handle(method, params)
                else:
                    result = rpc_adapter.handle(method, params)
                response = {"ok": True, "result": result}
            except RpcError as exc:
                response = {"ok": False, "__fan_error": {"code": exc.code, "message": str(exc)}}
            except Exception as exc:
                response = {"ok": False, "__fan_error": {"code": "INTERNAL", "message": str(exc)}}

            data = json.dumps(response, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

    return FanRequestHandler


class WindowsFanApp:
    def __init__(self, args):
        self.args = args
        self.runtime = runtime_dir(demo=args.demo, override=args.runtime_dir)
        self.controller = None
        self.rpc_adapter = None
        self._server = None
        self._server_thread = None
        self._tick_thread = None
        self._stop_event = threading.Event()
        self.port = 0
        self.tracker = {"last_seen": time.time(), "connected": False}
        self._bridge_token = secrets.token_urlsafe(16)
        self._mutex = None
        self._events = collections.deque(maxlen=32)
        self._event_lock = threading.Lock()

    def _acquire_single_instance(self) -> bool:
        """Global named mutex so two dashboards cannot fight over the bridge."""
        if sys.platform != "win32":
            return True
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        mutex = kernel32.CreateMutexW(None, False, "Global\\FanControlDashboard")
        if not mutex:
            return True  # cannot enforce the guard; do not block the app
        wait = kernel32.WaitForSingleObject(mutex, 0)
        if wait == 0:  # WAIT_OBJECT_0: we now own the mutex
            self._mutex = mutex
            return True
        # ERROR_ALREADY_EXISTS equivalent: another dashboard owns it.
        kernel32.CloseHandle(mutex)
        return False

    def _release_single_instance(self):
        mutex = self._mutex
        if not mutex:
            return
        import ctypes
        kernel32 = ctypes.windll.kernel32
        try:
            kernel32.ReleaseMutex(mutex)
        except Exception:
            pass
        try:
            kernel32.CloseHandle(mutex)
        except Exception:
            pass
        self._mutex = None

    def _try_start_daemon_elevated(self) -> bool:
        """Returns True if a daemon start was successfully triggered."""
        # 1. Registered Scheduled Task: schtasks /run does not need UAC
        #    because the task itself runs as SYSTEM.
        try:
            res = subprocess.run(
                ["schtasks", "/run", "/tn", "FanControlDaemon"],
                capture_output=True, timeout=5, check=False,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass

        # 2. No task: ShellExecute the daemon exe with the "runas" verb,
        #    which triggers a UAC prompt the user can accept or deny.
        app_dir = pathlib.Path(__file__).resolve().parent
        candidates = [
            app_dir / "fan-daemon.exe",
            pathlib.Path(sys.executable).resolve().parent / "fan-daemon.exe",
        ]
        for cand in candidates:
            if cand.is_file():
                try:
                    import ctypes
                    SW_SHOWNORMAL = 1
                    res = ctypes.windll.shell32.ShellExecuteW(
                        None, "runas", str(cand), None, str(cand.parent), SW_SHOWNORMAL)
                    # ShellExecuteW returns >32 on success.
                    if res > 32:
                        return True
                except Exception:
                    pass
        return False

    def setup(self):
        config_path = pathlib.Path(self.args.config)
        if self.args.demo:
            self.controller = FanController(
                backend=DemoBackend(),
                config_path=config_path,
                runtime_dir=self.runtime,
                demo=True,
            )
            self.rpc_adapter = _InProcessAdapter(self.controller)
            self._start_demo_ticker()
        else:
            sock_path = control_socket_path(self.runtime)
            client = RpcClient(sock_path)
            try:
                client.connect()
            except (ConnectionError, FileNotFoundError):
                # Start the daemon via scheduled task (no UAC needed) or a
                # UAC prompt; both paths try schtasks first. Only the installed
                # service runs with the default runtime dir, so a custom
                # --runtime-dir must not start it: that would be a privileged
                # daemon on another runtime directory and pipe. With no daemon
                # of our own to wait for, fall back in-process immediately.
                if targets_installed_daemon(self.args):
                    self._try_start_daemon_elevated()
                    attempts = 12
                else:
                    attempts = 0

                for _ in range(attempts):
                    time.sleep(0.5)
                    try:
                        client.connect()
                        break
                    except (ConnectionError, FileNotFoundError):
                        continue
                else:
                    # 3. Fall back to in-process controller with detected hardware backend
                    try:
                        from fan_backend import detect_backend
                        backend = detect_backend(getattr(self.args, "backend", None))
                        self.controller = FanController(
                            backend=backend,
                            config_path=config_path,
                            runtime_dir=self.runtime,
                            demo=False,
                            # A private runtime dir means a private history too:
                            # demo=False otherwise writes the machine-wide data
                            # dir even though this instance owns no daemon.
                            data_dir=scoped_data_dir(
                                self.runtime, getattr(self.args, "runtime_dir", None)
                            ),
                        )
                        self.rpc_adapter = _InProcessAdapter(self.controller)
                        self._start_ticker("inprocess-ticker")
                    except Exception as exc:
                        raise RuntimeError(
                            f"fan-daemon is not running and in-process controller could not start: {exc}\n"
                            "Fan control requires Administrator access. Start the background service "
                            "(PowerShell as Administrator):\n"
                            r"  powershell -ExecutionPolicy Bypass -File scripts\install-service-windows.ps1"
                            "\n"
                            "or launch fan-daemon.exe from an Administrator terminal.\n"
                            "If Windows showed a UAC prompt and you clicked No, the daemon cannot start — "
                            "re-run fan-control.exe and click Yes."
                        ) from exc
            except PermissionError as exc:
                raise RuntimeError(str(exc)) from exc
            if self.rpc_adapter is None:
                self.rpc_adapter = _RpcClientAdapter(client)

        dist = ui_root()
        host_ops = _HostOps(self.rpc_adapter, file_dialog, clipboard_text, self._emit_event)
        handler = _make_request_handler(
            self.rpc_adapter, dist, self.tracker, self._bridge_token, host_ops,
            self._drain_events)
        self._server = HTTPServer(("127.0.0.1", 0), handler)
        self.port = self._server.server_port
        print(f"Serving UI at {self._dashboard_url()}", flush=True)
        self._server_thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._server_thread.start()
        self._start_alert_loop()

    def _start_alert_loop(self):
        """Deliver desktop alerts while the dashboard is open (the UI promises
        exactly that); the sink is a tray balloon on Windows."""
        alerts = DesktopAlerts(self._deliver_alert)

        def loop():
            while not self._stop_event.wait(2.0):
                try:
                    alerts.maybe_notify(self.rpc_adapter.handle("live", {}))
                except Exception:
                    pass  # daemon restarting; the next tick retries

        threading.Thread(target=loop, name="alert-loop", daemon=True).start()

    def _deliver_alert(self, title, body, key):
        """Balloon first, in-app toast when the tray is not reachable (locked
        session, no shell); an alert must never be dropped silently."""
        if not notify(title, body):
            self._emit_event("toast", {"message": f"{title}: {body}"})

    def _emit_event(self, name, payload):
        """Queue a dashboard event for the bridge poller.

        fan_gtk injects these with evaluate_javascript; the Windows shell has no
        script channel into an Edge-app window, so /events carries them instead.
        """
        with self._event_lock:
            self._events.append({"name": name, "payload": payload})

    def _drain_events(self):
        with self._event_lock:
            events = list(self._events)
            self._events.clear()
        return events

    def _start_ticker(self, name="ticker"):
        def _loop():
            while not self._stop_event.is_set():
                try:
                    self.controller.tick_sensors()
                    self.controller.tick_readback()
                    self.controller.tick_control()
                    self.controller.tick_history()
                except Exception:
                    pass
                self._stop_event.wait(0.5)

        self._tick_thread = threading.Thread(target=_loop, name=name, daemon=True)
        self._tick_thread.start()

    def _start_demo_ticker(self):
        self._start_ticker("demo-ticker")

    def close(self):
        self._stop_event.set()
        self._release_single_instance()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self.rpc_adapter is not None:
            try:
                self.rpc_adapter.close()
            except Exception:
                pass
            self.rpc_adapter = None

    def _dashboard_url(self):
        """The one URL every entry point opens: the document is served only to
        requests carrying the per-run token, so each site must include it."""
        return f"http://127.0.0.1:{self.port}/index.html?token={self._bridge_token}"

    def run_window(self):
        url = self._dashboard_url()

        # 1. Try Microsoft Edge or Chrome in standalone application mode (--app)
        # Dedicated window without browser tabs/toolbars, isolated profile, exactly like native desktop app
        app_browser = _find_app_browser()

        if app_browser:
            profile_dir = profile_dir_for(os.getpid())
            cmd = [
                app_browser,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1280,800",
                "--no-first-run",
                "--no-default-browser-check",
            ]
            try:
                proc = subprocess.Popen(cmd)
                # If Edge runs as a dedicated process, proc.poll() is None until closed.
                # If Edge delegates to an existing instance, proc exits immediately but tracker detects active UI.
                grace_period_end = time.time() + 15.0
                while not self._stop_event.is_set():
                    time.sleep(0.5)
                    if proc.poll() is None:
                        continue
                    # Process exited. If a client connected and was active, wait until window closed (no requests for 3s).
                    if self.tracker.get("connected"):
                        idle = time.time() - self.tracker.get("last_seen", 0)
                        if idle > 3.0:
                            break
                    elif time.time() > grace_period_end:
                        # Process exited and no UI connected within 15 seconds
                        break
                return 0
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                remove_profile_dir(profile_dir)

        # 2. Try pywebview if installed (native embedded WebView2)
        try:
            import webview
            webview.create_window(
                APP_TITLE,
                url,
                width=1280,
                height=800,
                min_size=(720, 480),
                text_select=True,
            )
            webview.start(debug=bool(self.args.debug))
            return 0
        except (ImportError, Exception):
            pass

        # 3. Fallback: open default web browser
        import webbrowser
        print(f"Opening Fan Control dashboard at {url}")
        webbrowser.open(url)
        try:
            while not self._stop_event.is_set():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        return 0

    def run_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            print("pystray or Pillow not installed. Running background monitor in console.")
            try:
                while not self._stop_event.is_set():
                    time.sleep(2)
            except KeyboardInterrupt:
                pass
            return 0

        def create_icon_image():
            img = Image.new("RGBA", (64, 64), color=(0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            draw.ellipse((8, 8, 56, 56), fill=(40, 160, 240, 255), outline=(255, 255, 255, 255), width=2)
            draw.line((32, 12, 32, 52), fill=(255, 255, 255, 255), width=3)
            draw.line((12, 32, 52, 32), fill=(255, 255, 255, 255), width=3)
            return img

        def set_profile(profile_name):
            def _action():
                try:
                    self.rpc_adapter.handle("profile", {"profile": profile_name})
                except Exception as exc:
                    print(f"Tray set profile failed: {exc}", file=sys.stderr)
            return _action

        def set_mode(mode_name):
            def _action():
                try:
                    self.rpc_adapter.handle("mode", {"mode": mode_name})
                except Exception as exc:
                    print(f"Tray set mode failed: {exc}", file=sys.stderr)
            return _action

        def open_dashboard():
            import webbrowser
            webbrowser.open(self._dashboard_url())

        def exit_tray(icon):
            icon.stop()
            self._stop_event.set()

        menu = pystray.Menu(
            pystray.MenuItem("Open Dashboard", lambda: open_dashboard()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Profiles", pystray.Menu(
                pystray.MenuItem("Silent", set_profile("silent")),
                pystray.MenuItem("Balanced", set_profile("balanced")),
                pystray.MenuItem("Performance", set_profile("performance")),
            )),
            pystray.MenuItem("Modes", pystray.Menu(
                pystray.MenuItem("Curve (Auto)", set_mode("curve")),
                pystray.MenuItem("Manual", set_mode("manual")),
                pystray.MenuItem("Released (Firmware)", set_mode("released")),
            )),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", exit_tray),
        )

        icon = pystray.Icon("fan-control", create_icon_image(), APP_TITLE, menu)
        icon.run()
        return 0


def run_application(args) -> int:
    app = WindowsFanApp(args)
    try:
        if not app._acquire_single_instance():
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(0, "Fan Control is already running.", "Fan Control", 0x40)
            except Exception:
                print("Fan Control is already running.", file=sys.stderr)
            return 0
        app.setup()
        # A crashed or killed window cannot clean up its browser profile, and
        # each one costs tens of megabytes: reclaim them off the startup path.
        threading.Thread(target=sweep_stale_profiles, name="profile-sweep", daemon=True).start()
        if args.tray:
            return app.run_tray()
        return app.run_window()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, f"Error starting Fan Control:\n\n{exc}", "Fan Control Error", 0x10)
        except Exception:
            pass
        return 1
    finally:
        app.close()
