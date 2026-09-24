#!/usr/bin/env python3
r"""JSON-RPC surface shared by the daemon, GUI, tray, and CLI.

The daemon is the only root EC owner. Privileged mutations and telemetry
reach unprivileged clients (fan-gui, the tray, fan-ctl) through a single
root-owned Unix socket carrying one JSON request per line and one JSON
reply per line: ``{"method": ..., "params": {...}}`` ->
``{"ok": true, "result": ...}`` or ``{"ok": false, "error": "..."}``.
Where the Python build does not provide ``AF_UNIX``, the same line protocol
runs over a different transport and the runtime directory publishes which one:
a Windows build uses a named pipe (DACL from ``_WIN32_SDDL``) and publishes the
pipe endpoint -- the literal ``pipe`` for the default ``\\.\pipe\fan-control-rpc``,
or the name the daemon was started with, so a client given only the runtime
directory reaches it; a non-Windows build without ``AF_UNIX`` uses a loopback
TCP socket and publishes its port.
"""

from __future__ import annotations

import ctypes
import errno
import functools
import json
import os
import pathlib
import socket
import sys
import threading
import time
import weakref

try:
    import grp
except ImportError:
    grp = None

SOCKET_NAME = "control.sock"
MAX_MESSAGE = 1 << 20
SOCKET_GROUP = "fan-control"
ACCEPT_TIMEOUT = 0.5
SOCKET_TIMEOUT = 10.0
# Pause before retrying an accept() that failed for an unexpected reason
# (EMFILE/ENFILE/ENOMEM, WSA errors): the loop must survive, but not spin.
ACCEPT_RETRY_DELAY = 0.1
# Accepted connections arm no read bound: the pipe transport has none, and
# CPython's socket.accept() returns a *blocking* socket when the listener has a
# timeout, so the socket path has none either. A client that connects and sends
# nothing would pin one thread per connection forever, so a cap keeps that from
# exhausting the daemon's threads; the shells use one connection at a time, so
# this is far above any legitimate use.
MAX_CONNECTIONS = 32
_USE_AF_UNIX = hasattr(socket, "AF_UNIX")
# Named-pipe transport (Windows, no AF_UNIX): the control file then names the
# pipe endpoint instead of holding a TCP port number -- the literal "pipe" for
# the default name, or the name the daemon was started with.
PIPE_NAME = r"\\.\pipe\fan-control-rpc"


def reply_too_large_message(method=None):
    """Refusal text for a reply that cannot fit the protocol limit.

    The way to narrow a request differs per method, so name the one the caller
    actually has. Both the transport (which discovers the size after building
    the frame) and the daemon (which can refuse earlier) use this, so the
    wording cannot drift.
    """
    hint = (
        "smaller limit/offset pages"
        if method == "history.export"
        else "smaller max_points or time range"
    )
    return (
        f"reply exceeds the {MAX_MESSAGE} byte protocol limit; narrow the "
        f"request ({hint})"
    )


# Stable machine-readable error codes (RPC v2). The frontend branches on the
# code, never on the human-readable message.
INVALID_ARGUMENT = "INVALID_ARGUMENT"
NOT_FOUND = "NOT_FOUND"
REVISION_CONFLICT = "REVISION_CONFLICT"
UNSUPPORTED = "UNSUPPORTED"
BACKEND_ERROR = "BACKEND_ERROR"
PERMISSION_DENIED = "PERMISSION_DENIED"
CONFIG_ERROR = "CONFIG_ERROR"
HISTORY_UNAVAILABLE = "HISTORY_UNAVAILABLE"
INTERNAL = "INTERNAL"


class RpcError(RuntimeError):
    """Error carrying a stable machine-readable code plus a message."""

    def __init__(self, message, code=INVALID_ARGUMENT):
        super().__init__(message)
        self.code = code
        self.message = message


def control_socket_path(runtime_dir):
    return f"{runtime_dir.rstrip('/') if isinstance(runtime_dir, str) else str(runtime_dir)}/{SOCKET_NAME}"


def _pipe_endpoint(marker):
    """The named-pipe endpoint a control file names, or None for any other marker.

    A daemon on the named-pipe transport publishes *which* pipe it bound, so a
    client given only the runtime directory reaches that daemon. The default
    name is still written as the literal "pipe" that pre-discovery daemons used
    (and that older clients parse), so it resolves to PIPE_NAME at call time.
    """
    if marker == "pipe":
        return PIPE_NAME
    if marker.startswith("\\\\"):
        return marker
    return None


def _give_group_access(path):
    """Best-effort: allow the fan-control group to use the socket/dir.

    Only ownership changes here; the modes are set by the caller (socket) and
    by packaging (runtime directory), so a path handed in by mistake is never
    re-permissioned. Unpackaged installs may not have the group; root-only
    access then remains and clients get an actionable permission error.
    """
    if grp is None or not hasattr(os, "chown"):
        return
    try:
        gid = grp.getgrnam(SOCKET_GROUP).gr_gid
    except KeyError:
        return
    try:
        os.chown(path, -1, gid)
    except OSError:
        pass


class _FrameTooLarge(Exception):
    """A single request exceeded MAX_MESSAGE."""


def _read_line(sock, limit=MAX_MESSAGE):
    """Read one newline-terminated frame.

    Returns ``None`` on EOF; raises ``_FrameTooLarge`` when the frame
    exceeds ``limit`` without a newline. Bytes after the newline are kept
    in a per-socket buffer so pipelined requests are not lost.
    """
    buf = _pending_buffer(sock)
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            line = bytes(buf[:nl])
            del buf[:nl + 1]
            if len(line) > limit:
                raise _FrameTooLarge()
            return line
        if len(buf) > limit:
            raise _FrameTooLarge()
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > limit and buf.find(b"\n") == -1:
            raise _FrameTooLarge()


def _pending_buffer(sock):
    """Per-socket leftover buffer; falls back to ephemeral on odd sockets."""
    try:
        return _READ_BUFFERS.setdefault(sock, bytearray())
    except TypeError:
        return bytearray()


_READ_BUFFERS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


# --- Windows named-pipe transport (ctypes only, no pywin32) ----------------

_WIN32_FILE_NOT_FOUND = 2
_WIN32_ACCESS_DENIED = 5
_WIN32_BROKEN_PIPE = 109
_WIN32_NO_DATA = 232
_WIN32_PIPE_BUSY = 231
_WIN32_PIPE_CONNECTED = 535  # winerror.h ERROR_PIPE_CONNECTED
_WIN32_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN32_GENERIC_READ = 0x80000000
_WIN32_GENERIC_WRITE = 0x40000000
_WIN32_OPEN_EXISTING = 3
_WIN32_SDDL = "D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGW;;;IU)"


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_ulong),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


@functools.cache
def _win_kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.CreateNamedPipeW.argtypes = (
        ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
    )
    kernel32.CreateNamedPipeW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = (
        ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
    )
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.ReadFile.argtypes = (
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
    )
    kernel32.ReadFile.restype = ctypes.c_int
    kernel32.WriteFile.argtypes = (
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
    )
    kernel32.WriteFile.restype = ctypes.c_int
    kernel32.ConnectNamedPipe.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    kernel32.ConnectNamedPipe.restype = ctypes.c_int
    kernel32.PeekNamedPipe.argtypes = (
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
    )
    kernel32.PeekNamedPipe.restype = ctypes.c_int
    kernel32.FlushFileBuffers.argtypes = (ctypes.c_void_p,)
    kernel32.DisconnectNamedPipe.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    return kernel32


@functools.cache
def _win_advapi32():
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        ctypes.c_wchar_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_ulong),
    )
    return advapi32


class _WinPipeHandle:
    """Blocking byte-mode named-pipe handle with a socket-like surface
    (``sendall``/``recv``/``settimeout``/``close``), so the existing framing
    helpers keep working unchanged. Windows only."""

    def __init__(self, handle, disconnect_on_close=False, read_timeout=None):
        self._handle = handle
        self._disconnect_on_close = disconnect_on_close
        self._read_timeout = read_timeout

    def sendall(self, data):
        kernel32 = _win_kernel32()
        offset = 0
        while offset < len(data):
            written = ctypes.c_ulong(0)
            chunk = data[offset:offset + (1 << 20)]
            ok = kernel32.WriteFile(self._handle, chunk, len(chunk), ctypes.byref(written), None)
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(err, f"named pipe write failed ({err})")
            offset += written.value

    def recv(self, bufsize):
        kernel32 = _win_kernel32()
        if self._read_timeout:
            # Client side only: byte-mode blocking pipes have no built-in
            # read timeout, so poll with PeekNamedPipe — a half-open
            # connection (zombie instance holding the name, silent client)
            # surfaces as TimeoutError instead of hanging forever. The
            # deadline raise lives outside the guarded region so nothing
            # can swallow it.
            deadline = time.monotonic() + self._read_timeout
            while True:
                peek_ok, avail_value = False, 0
                try:
                    avail = ctypes.c_ulong(0)
                    peek_ok = bool(kernel32.PeekNamedPipe(
                        self._handle, None, 0, None, ctypes.byref(avail), None))
                    avail_value = avail.value
                except Exception:
                    pass  # conversion/env trouble: ReadFile decides
                if not peek_ok:
                    break  # pipe broken: fall through to ReadFile for the real error/EOF
                if avail_value:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"named pipe read timed out after {self._read_timeout:g}s")
                time.sleep(0.05)
        buf = ctypes.create_string_buffer(bufsize)
        read = ctypes.c_ulong(0)
        ok = kernel32.ReadFile(self._handle, buf, bufsize, ctypes.byref(read), None)
        if not ok:
            err = ctypes.get_last_error()
            if err in (_WIN32_BROKEN_PIPE, _WIN32_NO_DATA):
                return b""
            raise OSError(err, f"named pipe read failed ({err})")
        return buf.raw[:read.value]

    def settimeout(self, seconds):
        """Byte-mode pipes are blocking; framing timeouts are not supported."""

    def close(self):
        handle, self._handle = self._handle, None
        if handle is None:
            return
        kernel32 = _win_kernel32()
        if self._disconnect_on_close:
            try:
                kernel32.FlushFileBuffers(handle)
            except Exception:
                pass
            kernel32.DisconnectNamedPipe(handle)
        kernel32.CloseHandle(handle)

    def __del__(self):
        # A dropped handle must release its pipe instance: a connection that
        # is never closed keeps the machine-wide pipe name bound for the life
        # of the process.
        try:
            self.close()
        except Exception:  # noqa: BLE001 - __del__ must never raise
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class _AcceptRetry(Exception):
    """A pending connection vanished before ``accept``; keep listening."""


class _WinPipeServer:
    """Named-pipe listener matching the socket surface RpcServer expects:
    ``accept()`` → ``(conn, None)``; ``close()``. Windows only.

    Instances are synchronous (blocking) handles: ``ConnectNamedPipe``
    blocks in the accept thread, and ``close()`` wakes it by connecting to
    our own pipe. The first instance is created eagerly so a collision
    with another live daemon surfaces as ``ERROR_ACCESS_DENIED`` on
    CreateNamedPipeW."""

    _PIPE_ACCESS_DUPLEX = 0x00000003  # not GENERIC_*; CreateNamedPipe maps access internally
    _FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
    _PIPE_TYPE_BYTE = 0x00000000
    _PIPE_READMODE_BYTE = 0x00000000
    _PIPE_WAIT = 0x00000000
    _PIPE_UNLIMITED_INSTANCES = 255

    def __init__(self, pipe_name, max_message):
        self.pipe_name = pipe_name
        self.max_message = max_message
        self._closed = threading.Event()
        self._in_accept = threading.Event()
        self._handoff_lock = threading.Lock()
        self._handle = None

    def create_listener(self):
        self._handle = self._new_instance(first=True)

    def _new_instance(self, first=False):
        kernel32 = _win_kernel32()
        advapi32 = _win_advapi32()
        sd = ctypes.c_void_p()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                _WIN32_SDDL, 1, ctypes.byref(sd), None):
            raise OSError(ctypes.get_last_error(), "SDDL conversion failed")
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
        sa.lpSecurityDescriptor = sd.value
        sa.bInheritHandle = False
        open_mode = self._PIPE_ACCESS_DUPLEX
        if first:
            open_mode |= self._FILE_FLAG_FIRST_PIPE_INSTANCE
        handle = kernel32.CreateNamedPipeW(
            self.pipe_name, open_mode,
            self._PIPE_TYPE_BYTE | self._PIPE_READMODE_BYTE | self._PIPE_WAIT,
            self._PIPE_UNLIMITED_INSTANCES, self.max_message, self.max_message,
            0, ctypes.byref(sa))
        # CreateNamedPipeW copies the descriptor into the pipe object, so the
        # LocalAlloc'd conversion can be released right here. It used to leak
        # one allocation per accepted connection (this runs once per instance)
        # for the whole lifetime of the daemon.
        kernel32.LocalFree(sd)
        if not handle or handle == _WIN32_INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateNamedPipeW failed ({err})")
        return handle

    def accept(self):
        kernel32 = _win_kernel32()
        # The closed check, the instance creation and _in_accept are one
        # decision under _handoff_lock: close() decides what to tear down under
        # the same lock, so it can never observe "no handle" and return while
        # this thread is about to create one and block on it.
        with self._handoff_lock:
            if self._closed.is_set():
                raise TimeoutError("pipe accept canceled")
            if self._handle is None:
                self._handle = self._new_instance()
            handle = self._handle
            self._in_accept.set()
        try:
            ok = kernel32.ConnectNamedPipe(handle, None)  # blocking
        finally:
            self._in_accept.clear()
        if not ok:
            err = ctypes.get_last_error()
            if err == _WIN32_NO_DATA:
                # Documented race: the client connected and disconnected before
                # ConnectNamedPipe ran. This instance is unusable, so drop it and
                # let the accept loop take a fresh one instead of dying. The swap
                # takes _handoff_lock for the same reason _handoff does: close()
                # must not tear down the same handle concurrently.
                with self._handoff_lock:
                    handle, self._handle = self._handle, None
                if handle is not None:
                    kernel32.DisconnectNamedPipe(handle)
                    kernel32.CloseHandle(handle)
                raise _AcceptRetry
            if err != _WIN32_PIPE_CONNECTED:
                raise OSError(err, f"ConnectNamedPipe failed ({err})")
        if self._closed.is_set():
            # Woken by close()'s self-connect; hand nothing out. The swap is
            # the ownership transfer, so it takes the lock: whichever thread
            # removes the handle from self._handle closes it, which is what
            # keeps a concurrent close() from double-closing it (or closing a
            # recycled value). close() may have got there first, in which case
            # there is nothing left to take.
            with self._handoff_lock:
                handle, self._handle = self._handle, None
            if handle is not None:
                kernel32.DisconnectNamedPipe(handle)
                kernel32.CloseHandle(handle)
            raise TimeoutError("pipe accept canceled")
        return self._handoff()

    def _handoff(self):
        # Serialized against close()'s idle-path teardown: without the lock,
        # close() can tear down the old handle between this method's closed
        # check and the assignment, and the fresh listener then orphans the
        # pipe name (nobody will ever accept on it — future clients hang).
        with self._handoff_lock:
            if self._closed.is_set():
                raise TimeoutError("pipe accept canceled")
            next_handle = self._new_instance()
            handle, self._handle = self._handle, next_handle
        return (_WinPipeHandle(handle, disconnect_on_close=True), None)

    def close(self):
        self._closed.set()
        kernel32 = _win_kernel32()
        # Decide under the lock: accept() creates and flags its handle under
        # the same lock, so either we see the instance it is blocked on (and
        # wake it instead of closing the handle out from under it) or we see no
        # handle at all and accept() observes _closed before creating one.
        with self._handoff_lock:
            if self._handle is None:
                return
            if self._in_accept.is_set():
                # An accept thread is blocked in ConnectNamedPipe on this
                # handle; closing it from here would be unsafe, and that thread
                # owns the cleanup. Waking it is all we do.
                wake = True
                handle = None
            else:
                wake = False
                handle, self._handle = self._handle, None
        if wake:
            # Best effort: the accept thread owns the cleanup either way, and
            # the retry below is what keeps the wake reliable -- the name is
            # briefly unbound between instances. The handle has no overlapped
            # timeout, so a failed wake leaves that thread blocked in
            # ConnectNamedPipe until the process exits; close() joins it only
            # briefly, so shutdown does not wait for it.
            conn, _ = _win_open_pipe(self.pipe_name)
            if conn is not None:
                kernel32.CloseHandle(conn)
            return
        kernel32.DisconnectNamedPipe(handle)
        kernel32.CloseHandle(handle)

    def __del__(self):
        # A dropped listener must not keep the pipe name bound: without this,
        # an instance that is never closed is held for the life of the process
        # and any later daemon silently falls back to loopback TCP.
        try:
            self.close()
        except Exception:  # noqa: BLE001 - __del__ must never raise
            pass


def _start_hint():
    """How to start the daemon on this platform.

    Windows has no ``fan-daemon`` service for ``net start``: the installer
    registers the FanControlDaemon scheduled task (and the dashboard starts it
    with ``schtasks /run``), so that is what a stuck user must be told.
    """
    if sys.platform == "win32":
        return (
            "schtasks /run /tn FanControlDaemon (or run fan-daemon.exe as "
            "Administrator; install it with scripts\\install-service-windows.ps1)"
        )
    return "systemctl start fan-daemon"


def _pipe_open_error_message(err, pipe_name=PIPE_NAME):
    """Map a CreateFileW error code to the client-facing hint. Pure so the
    mapping is testable without touching global DLL loader state; the hint
    text itself comes from _start_hint().

    ``pipe_name`` is the name the connect actually tried, so a client given an
    override (or one following a published endpoint) is not told about a
    different pipe than the one that failed.
    """
    if err == _WIN32_FILE_NOT_FOUND:
        return f"fan-daemon is not running; start it with: {_start_hint()}"
    if err == _WIN32_PIPE_BUSY:
        # A busy pipe means the daemon IS alive (every instance in use), so the
        # not-running hint would send the user to start a second daemon.
        return (
            "the control pipe is busy (all instances are in use); retry "
            "shortly rather than starting a second daemon"
        )
    if err == _WIN32_ACCESS_DENIED:
        return (
            "cannot access the control pipe; run as Administrator "
            "or start the daemon from an elevated session"
        )
    return f"cannot connect to control pipe {pipe_name}: error {err}"


_WIN_PIPE_OPEN_RETRIES = 10
_WIN_PIPE_OPEN_RETRY_S = 0.02


def _win_open_pipe(pipe_name):
    """``CreateFileW`` on ``pipe_name``, retrying while it is momentarily absent.

    A pipe server creates its next instance only after handing out the previous
    one, so there is a window in which no instance of the name exists: a client
    reconnecting inside it gets ``ERROR_FILE_NOT_FOUND`` even though the daemon
    is alive and serving. ``ERROR_PIPE_BUSY`` (every instance in use) is the same
    kind of transient, and retrying is the documented client contract for both.
    Bounded, so a genuinely absent daemon still fails fast.

    Returns ``(handle, None)`` or ``(None, err)`` with the last error code.
    """
    kernel32 = _win_kernel32()
    for attempt in range(_WIN_PIPE_OPEN_RETRIES):
        handle = kernel32.CreateFileW(
            pipe_name,
            _WIN32_GENERIC_READ | _WIN32_GENERIC_WRITE,
            0, None, _WIN32_OPEN_EXISTING, 0, None)
        if handle and handle != _WIN32_INVALID_HANDLE_VALUE:
            return handle, None
        err = ctypes.get_last_error()
        if err not in (_WIN32_FILE_NOT_FOUND, _WIN32_PIPE_BUSY):
            break
        if attempt < _WIN_PIPE_OPEN_RETRIES - 1:
            time.sleep(_WIN_PIPE_OPEN_RETRY_S)
    return None, err


def _win_pipe_connect(pipe_name=None):
    """Open the RPC pipe as a client; ConnectionError messages match the
    TCP path so callers cannot tell the transports apart.

    The default is resolved here rather than bound at import so a caller that
    renames ``PIPE_NAME`` (tests isolating themselves from the live daemon)
    reaches the pipe it actually bound.
    """
    pipe_name = pipe_name or PIPE_NAME
    handle, err = _win_open_pipe(pipe_name)
    if handle is None:
        raise ConnectionError(_pipe_open_error_message(err, pipe_name))
    return _WinPipeHandle(handle, disconnect_on_close=False, read_timeout=SOCKET_TIMEOUT)


# ---------------------------------------------------------------------------



class RpcServer:
    """Serves a ``FanController.handle``-style dispatch over a Unix socket."""

    def __init__(self, controller, socket_path, pipe_name=None):
        self.controller = controller
        self.socket_path = str(socket_path)
        self._pipe_name = pipe_name or PIPE_NAME
        self._sock = None
        self._thread = None
        self._closed = threading.Event()
        self._owns_socket_file = False
        self._error = None
        self._conn_lock = threading.Lock()
        self._conn_threads = set()

    def _setup(self):
        if sys.platform == "win32" and not _USE_AF_UNIX:
            try:
                return self._setup_pipe()
            except Exception as exc:  # noqa: BLE001 - fallback path logs the reason
                print(
                    f"fan-daemon: named pipe unavailable ({exc}); using loopback TCP",
                    file=sys.stderr, flush=True,
                )
                # Another daemon's pipe server may own this control file:
                # stealing the marker with a TCP port would split clients
                # between two servers. Only fall back when the marker is
                # empty/stale (e.g. crashed daemon we re-own via the EC lock).
                marker = ""
                try:
                    marker = pathlib.Path(self.socket_path).read_text().strip()
                except OSError:
                    pass
                if _pipe_endpoint(marker):
                    raise OSError(
                        f"control socket {self.socket_path} is already served by another process"
                    ) from exc
        if _USE_AF_UNIX:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                if os.path.exists(self.socket_path):
                    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    connected = False
                    try:
                        probe.settimeout(ACCEPT_TIMEOUT)
                        try:
                            probe.connect(self.socket_path)
                            connected = True
                        except PermissionError as exc:
                            hint = (
                                f"cannot probe control socket {self.socket_path}: permission denied; "
                                f"check that the runtime directory is owned accessibly ({SOCKET_GROUP} group?)"
                            )
                            raise OSError(hint) from exc
                        except (ConnectionRefusedError, FileNotFoundError):
                            connected = False
                        except OSError:
                            connected = False
                    finally:
                        probe.close()

                    if connected:
                        raise OSError(
                            f"control socket {self.socket_path} is already served by another process"
                        )
                    # Stale file from a crashed daemon; the caller holds the
                    # EC lock, so no live server can be attached to it.
                    try:
                        os.unlink(self.socket_path)
                    except OSError:
                        pass
                sock.bind(self.socket_path)
                try:
                    # 0660 root:fan-control: the group-restricted mode the
                    # daemon, README, and SECURITY.md all promise. The client
                    # needs group membership; anything else gets a clear
                    # permission error instead of silent world access.
                    os.chmod(self.socket_path, 0o660)
                except OSError:
                    pass
                _give_group_access(self.socket_path)
                parent = os.path.dirname(self.socket_path)
                if parent and os.path.abspath(parent) != os.path.abspath(os.sep):
                    # Never re-permission a bare "/" (a socket named
                    # /control.sock has dirname "/").
                    _give_group_access(parent)
                sock.listen(4)
                sock.settimeout(ACCEPT_TIMEOUT)
                return sock
            except BaseException:
                sock.close()
                raise
        else:
            path = pathlib.Path(self.socket_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file():
                port = None
                try:
                    port = int(path.read_text().strip())
                except (ValueError, OSError):
                    port = None
                if port is not None:
                    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    connected = False
                    try:
                        probe.settimeout(ACCEPT_TIMEOUT)
                        probe.connect(("127.0.0.1", port))
                        connected = True
                    except OSError:
                        connected = False
                    finally:
                        probe.close()
                    if connected:
                        raise OSError(
                            f"control socket {self.socket_path} is already served by another process"
                        )
                try:
                    path.unlink()
                except OSError:
                    pass
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                path.write_text(str(port))
                sock.listen(4)
                sock.settimeout(ACCEPT_TIMEOUT)
                return sock
            except BaseException:
                sock.close()
                raise

    def _setup_pipe(self):
        """Windows named-pipe transport. Publishes the pipe endpoint in the
        control file so clients pick the matching transport *and* name; the
        default name is written as the literal "pipe" for older clients."""
        path = pathlib.Path(self.socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            try:
                content = path.read_text().strip()
            except OSError:
                content = ""
            if _pipe_endpoint(content):
                # Marker from a crashed daemon: we hold the EC lock, so no
                # live server can be attached; the pipe name itself is the
                # authoritative check below (first-instance flag).
                pass
            else:
                try:
                    port = int(content)
                except ValueError:
                    port = None
                if port is not None:
                    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    connected = False
                    try:
                        probe.settimeout(ACCEPT_TIMEOUT)
                        probe.connect(("127.0.0.1", port))
                        connected = True
                    except OSError:
                        connected = False
                    finally:
                        probe.close()
                    if connected:
                        raise OSError(
                            f"control socket {self.socket_path} is already served by another process"
                        )
        server = _WinPipeServer(self._pipe_name, MAX_MESSAGE)
        server.create_listener()
        try:
            # Publish the endpoint, not just the transport: a client given only
            # the runtime directory has to reach *this* pipe. The default name
            # keeps the literal "pipe" so pre-discovery clients still parse it.
            path.write_text("pipe" if self._pipe_name == PIPE_NAME else self._pipe_name)
        except OSError:
            server.close()
            raise
        return server

    def serve_forever(self, ready_event=None):
        """Blocking accept loop. Raises if the socket cannot be created."""
        self._sock = self._setup()
        self._owns_socket_file = True
        self._error = None
        if ready_event is not None:
            ready_event.set()
        while not self._closed.is_set():
            try:
                conn, _addr = self._sock.accept()
            except (_AcceptRetry, TimeoutError):
                continue
            except OSError as exc:
                if exc.errno in (
                    errno.EINTR,
                    errno.EAGAIN,
                    errno.EWOULDBLOCK,
                    errno.ECONNABORTED,
                    errno.ECONNRESET,
                ):
                    # Per-connection failures (a client that aborts mid-handshake)
                    # must not end the loop: the daemon would stop serving RPC.
                    continue
                # Anything else (EMFILE/ENFILE/ENOMEM under resource pressure, a
                # Windows WSA code) used to break the loop silently for the rest
                # of the process lifetime: the daemon kept driving the EC while
                # every client hung on a bound-but-unserved listener until its
                # own timeout. Report it and retry after a short pause.
                self._error = exc
                print(f"fan-rpc: accept failed ({exc}); retrying", file=sys.stderr, flush=True)
                if self._closed.wait(ACCEPT_RETRY_DELAY):
                    break
                continue
            thread = threading.Thread(
                target=self._serve_connection, args=(conn,), daemon=True
            )
            with self._conn_lock:
                self._conn_threads = {t for t in self._conn_threads if t.is_alive()}
                if len(self._conn_threads) >= MAX_CONNECTIONS:
                    conn.close()
                    print(
                        "fan-rpc: connection limit reached; refusing a client",
                        file=sys.stderr, flush=True,
                    )
                    continue
                self._conn_threads.add(thread)
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001 - thread/memory exhaustion
                # accept() already removed this connection from the listener
                # slot, so closing it here is the only thing that stops the
                # client waiting out its timeout; the loop itself must survive.
                with self._conn_lock:
                    self._conn_threads.discard(thread)
                conn.close()
                self._error = exc
                print(
                    f"fan-rpc: could not start a connection thread ({exc})",
                    file=sys.stderr, flush=True,
                )
                continue

    def start(self):
        """Serve on a background thread; re-raise setup failures here."""
        ready = threading.Event()

        def _run():
            try:
                self.serve_forever(ready_event=ready)
            except Exception as exc:  # noqa: BLE001 - re-raised in start()
                self._error = exc
                ready.set()

        self._thread = threading.Thread(target=_run, name="fan-rpc", daemon=True)
        self._thread.start()
        ready.wait(timeout=10)
        if self._error is not None:
            raise self._error

    def _serve_connection(self, conn):
        with conn:
            while True:
                if self._closed.is_set():
                    # close() joins these threads before the daemon tears the
                    # controller down, so a late request cannot drive the EC
                    # after the fans have been released to firmware.
                    return
                try:
                    line = _read_line(conn)
                except _FrameTooLarge:
                    self._reply(conn, {"ok": False, "error": "request exceeds 1 MiB"})
                    return
                except OSError:
                    return
                if line is None:
                    return
                if self._closed.is_set():
                    # Checked again here, not just at the top of the loop: a
                    # request that arrived while this thread was blocked in
                    # _read_line() is read after close() and must not be
                    # dispatched, or its duty write could land after the
                    # daemon released the fans to firmware.
                    return
                try:
                    payload = json.loads(line.decode("utf-8"))
                    if not isinstance(payload, dict) or not isinstance(payload.get("method"), str):
                        raise ValueError("request must be an object with a string method")
                    params = payload.get("params") or {}
                    if not isinstance(params, dict):
                        raise ValueError("params must be an object")
                    result = self.controller.handle(payload["method"], params)
                    self._reply(conn, {"ok": True, "result": result}, payload["method"])
                except RpcError as exc:
                    self._reply(conn, {
                        "ok": False,
                        "error": {"code": exc.code, "message": str(exc)},
                    })
                except (TypeError, ValueError) as exc:  # noqa: BLE001 - reported to the client
                    self._reply(conn, {
                        "ok": False,
                        "error": {"code": INVALID_ARGUMENT, "message": str(exc)},
                    })
                except Exception as exc:  # noqa: BLE001 - reported to the client
                    self._reply(conn, {
                        "ok": False,
                        "error": {"code": INTERNAL, "message": str(exc)},
                    })

    @staticmethod
    def _reply(conn, payload, method=None):
        frame = json.dumps(payload, default=str, separators=(",", ":")).encode() + b"\n"
        if len(frame) > MAX_MESSAGE:
            # Clients cap reads at MAX_MESSAGE: an oversized frame would leave
            # them mid-frame and desynchronized, so report the limit instead.
            frame = json.dumps({
                "ok": False,
                "error": {
                    "code": INTERNAL,
                    "message": reply_too_large_message(method),
                },
            }, separators=(",", ":")).encode() + b"\n"
        try:
            conn.sendall(frame)
        except OSError:
            pass

    def close(self):
        self._closed.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2)
        # Drain in-flight handlers: the caller (the daemon) releases the fans
        # to firmware right after this returns, and a request dispatched from
        # a connection thread must not land a duty write after that release.
        # The join is bounded, so a handler slower than 2 s would escape it -
        # duty-writing handlers are EC writes (milliseconds), and a read-blocked
        # idle thread cannot dispatch at all: _serve_connection re-checks
        # _closed after every read.
        with self._conn_lock:
            threads = [t for t in self._conn_threads if t.is_alive()]
            self._conn_threads.clear()
        current = threading.current_thread()
        for conn_thread in threads:
            if conn_thread is not current:
                conn_thread.join(timeout=2)
        if self._owns_socket_file:
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
            self._owns_socket_file = False


class RpcClient:
    """Persistent connection to an ``RpcServer``; safe for one caller per
    client, or for concurrent callers serialized by an internal lock."""

    def __init__(self, socket_path, pipe_name=None):
        self.socket_path = str(socket_path)
        # None means "whatever the daemon published" (PIPE_NAME for a
        # pre-discovery daemon). Resolving the default here would bind the
        # machine-wide name at construction and send a bare client to whatever
        # else holds it.
        self._pipe_name = pipe_name
        self._sock = None
        self._io_lock = threading.Lock()
        self._sent = False

    def connect(self):
        with self._io_lock:
            self._connect()

    def _connect(self):
        if _USE_AF_UNIX:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            target = self.socket_path
        else:
            path = pathlib.Path(self.socket_path)
            if not path.is_file():
                raise ConnectionError(
                    f"fan-daemon is not running; start it with: {_start_hint()}"
                )
            try:
                content = path.read_text().strip()
            except OSError as exc:
                raise ConnectionError(f"invalid control port file {self.socket_path}: {exc}") from exc
            endpoint = _pipe_endpoint(content)
            if endpoint:
                # An explicit pipe name wins; otherwise use the endpoint the
                # daemon published, so the runtime directory alone is enough.
                self._sock = _win_pipe_connect(self._pipe_name or endpoint)
                return
            else:
                try:
                    port = int(content)
                except ValueError as exc:
                    raise ConnectionError(f"invalid control port file {self.socket_path}: {exc}") from exc
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                target = ("127.0.0.1", port)

        try:
            sock.connect(target)
        except PermissionError as exc:
            sock.close()
            hint = (
                "cannot access the control socket; check permissions or run as Administrator"
                if sys.platform == "win32"
                else (
                    "cannot access the control socket; add your user to the "
                    "fan-control group (sudo groupadd --system fan-control && "
                    "sudo usermod -aG fan-control $USER) and re-login, or run "
                    "the dashboard as root"
                )
            )
            raise PermissionError(hint) from exc
        except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            sock.close()
            raise ConnectionError(
                f"fan-daemon is not running; start it with: {_start_hint()}"
            ) from exc
        sock.settimeout(SOCKET_TIMEOUT)
        self._sock = sock

    def call(self, method, params=None):
        with self._io_lock:
            if self._sock is None:
                self._connect()
            self._sent = False
            try:
                return self._exchange(method, params)
            except OSError:
                if self._sent:
                    # The request was fully delivered, so the daemon may have
                    # executed it: re-sending would run a mutation twice and
                    # would report a successful one as a failure. Surface the
                    # error (typically a read timeout) instead.
                    self._close_socket()
                    raise
                # Stale connection (daemon restarted mid-session); the request
                # never reached it, so retry once on a fresh connection.
                self._close_socket()
                self._connect()
                return self._exchange(method, params)

    def _exchange(self, method, params):
        request = json.dumps({"method": method, "params": params or {}}).encode() + b"\n"
        self._sock.sendall(request)
        self._sent = True
        try:
            reply = _read_line(self._sock)
        except _FrameTooLarge as exc:
            # The oversized frame is still buffered and the stream is mid-frame:
            # drop the connection so the next call reconnects cleanly instead of
            # reading the tail as the prefix of every later reply.
            self._close_socket()
            raise ConnectionError("oversized reply from fan-daemon") from exc
        if reply is None:
            raise ConnectionError("fan-daemon closed the connection")
        try:
            payload = json.loads(reply.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ConnectionError("malformed reply from fan-daemon") from exc
        if not isinstance(payload, dict):
            raise ConnectionError("malformed reply from fan-daemon")
        if not payload.get("ok"):
            error = payload.get("error")
            if isinstance(error, dict):
                raise RpcError(
                    str(error.get("message", "unknown error")),
                    str(error.get("code", "UNKNOWN")),
                )
            raise RuntimeError(str(error or "unknown error"))
        return payload.get("result")

    def close(self):
        with self._io_lock:
            self._close_socket()

    def _close_socket(self):
        if self._sock is not None:
            # Any half-read frame dies with the socket; keeping the buffer would
            # prepend its tail to the next connection's first reply.
            _READ_BUFFERS.pop(self._sock, None)
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False
