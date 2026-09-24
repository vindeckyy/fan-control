#!/usr/bin/env python3
"""Runtime files for exclusive EC ownership and directory resolution."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile

if sys.platform == "win32":
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
    fcntl = None
else:
    try:
        import fcntl
    except ImportError:
        fcntl = None
    msvcrt = None


def _expand(raw):
    """Expand ``$VAR``/``%VAR%`` and ``~`` in a configured path."""
    return pathlib.Path(os.path.expandvars(os.path.expanduser(str(raw))))


def default_runtime():
    """The machine-wide runtime directory rule for this platform."""
    if sys.platform == "win32":
        base = pathlib.Path(os.environ.get("PROGRAMDATA", "C:\\ProgramData")) / "fan-control" / "run"
    else:
        base = pathlib.Path("/run/fan-control")
    return _expand(os.environ.get("FAN_CONTROL_RUNTIME", str(base)))


DEFAULT_RUNTIME = default_runtime()

_demo_runtime = None


def _new_demo_runtime():
    """The demo instance's directory for this process.

    Demo state is disposable, but it is state: the lock, the socket, the
    history database and the demo config are all written inside it. A
    predictable name in a shared temporary directory can be claimed first by
    another user - the directory itself, or paths planted inside it - so the
    name carries the uid, and root gets a fresh 0700 directory of its own
    instead of a predictable path under /tmp.
    """
    override = os.environ.get("FAN_CONTROL_DEMO_RUNTIME")
    if override:
        return _expand(override)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return pathlib.Path(tempfile.mkdtemp(prefix="fan-control-demo-"))
    uid = getattr(os, "getuid", None)
    return pathlib.Path(tempfile.gettempdir()) / (f"fan-control-{uid()}" if uid else "fan-control")


def demo_runtime():
    """The demo runtime directory, resolved once per process.

    Every demo component must agree on it - the window resolves it to run its
    controller, the launcher to place the demo config - and a fresh directory
    per call would put the two in different places.
    """
    global _demo_runtime
    if _demo_runtime is None:
        _demo_runtime = _new_demo_runtime()
    return _demo_runtime


def runtime_dir(demo=False, override=None):
    path = _expand(override) if override is not None else (demo_runtime() if demo else DEFAULT_RUNTIME)
    if not os.path.isabs(path):
        # A relative path would quietly create debris under whatever working
        # directory the daemon happened to be started from. (os.path.isabs
        # rather than Path.is_absolute: a rooted Windows path such as
        # "\tmp\run" has no CWD component but no drive either.)
        raise OSError(f"runtime directory must be an absolute path: {path}")
    if path.is_symlink():
        # The runtime directory can be world-writable (demo mode uses /tmp or
        # %TEMP%), and the lock inside it is truncated and rewritten by
        # acquire(): following a planted symlink would make the daemon destroy
        # whatever it points at.
        raise OSError(f"runtime path {path} is a symlink; refusing to use it")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        return path
    except FileExistsError as exc:
        raise OSError(f"runtime path {path} exists and is not a directory") from exc
    if path.exists() and not path.is_dir():
        raise OSError(f"runtime path {path} exists and is not a directory")
    return path


def scoped_data_dir(runtime, override, demo=False):
    """History directory for a controller scoped to an overridden runtime dir.

    A non-demo controller started against an explicit runtime directory is a
    private instance; without this it would open (and write) the machine-wide
    history database. The documented FAN_CONTROL_DATA_DIR override still wins,
    and the default runtime directory keeps the default data directory.
    """
    if demo or not override:
        return None
    return os.environ.get("FAN_CONTROL_DATA_DIR") or str(runtime)


def targets_installed_daemon(args):
    """Whether a client should start and wait for the machine-wide service.

    The installed service (Windows scheduled task, Linux systemd unit) runs on
    the default runtime directory and its default endpoint. A client started
    against an explicit --runtime-dir is aimed at some other instance, so
    starting the installed service would create a privileged daemon the caller
    never asked for, on a directory and endpoint this process is not using.
    """
    return getattr(args, "runtime_dir", None) is None


def caller_chosen_paths(args, default_config):
    """The path arguments a root process must not honour (empty otherwise).

    pkexec and sudo both pass the caller's arguments, and a cached
    authorization is enough for any process of that user to run this as root
    again without a prompt. The environment is not a channel those elevators
    hand over (pkexec strips it, apart from the ``$DISPLAY``/``$XAUTHORITY``
    an ``allow_gui`` action retains), so the arguments are the only
    caller-controlled paths. Honouring ``--config``,
    ``--runtime-dir`` or ``--device`` would let that caller choose where root
    reads and writes: the config is saved, the runtime directory is created and
    locked, the device is opened. The environment is the deliberate channel
    instead, because it cannot arrive through either elevator unless the
    administrator allows it through.
    """
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return []
    flags = []
    if getattr(args, "config", None) not in (None, default_config):
        flags.append("--config")
    if getattr(args, "runtime_dir", None):
        flags.append("--runtime-dir")
    if getattr(args, "device", None):
        flags.append("--device")
    return flags


class ExclusiveLock:
    """Process-lifetime flock. Released automatically if the process dies."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self._fd = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            # acquire() truncates the lock file and writes its pid into it, so
            # a symlink planted in a shared runtime directory would destroy the
            # file it points at. O_NOFOLLOW closes the race on POSIX; the check
            # above covers Windows, where that flag does not exist.
            return False
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            self._fd = os.open(self.path, flags, 0o644)
        except OSError:
            return False

        try:
            if sys.platform == "win32" and msvcrt is not None:
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(self._fd, 0)
            os.write(self._fd, f"{os.getpid()}\n".encode())
            return True
        except OSError:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            return False

    def release(self):
        if self._fd is None:
            return
        try:
            if sys.platform == "win32" and msvcrt is not None:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            elif fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
