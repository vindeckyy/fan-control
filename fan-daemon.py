#!/usr/bin/env python3
"""Temperature-driven fan control for Clevo/Tongfang barebones."""

from __future__ import annotations

import argparse
import os
import pathlib
import signal
import sys
import time

_ROOT = pathlib.Path(__file__).resolve().parent
for _candidate in (_ROOT, pathlib.Path("/usr/local/lib/fan-control"), pathlib.Path("/usr/lib/fan-control")):
    if (_candidate / "fan_backend.py").is_file():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))
        break

from fan_backend import DemoBackend, detect_backend
from fan_controller import FanController
from fan_diagnostics import diagnose
from fan_rpc import RpcServer
from fan_runtime import ExclusiveLock, runtime_dir

CONFIG_DEFAULT = os.environ.get(
    "FAN_CONTROL_CONFIG",
    str(pathlib.Path(os.environ.get("PROGRAMDATA", "C:\\ProgramData")) / "fan-control" / "fan-control.json")
    if sys.platform == "win32"
    else "/etc/fan-control.json",
)


def _tick_loop(controller, stopped, interval, label="fan daemon"):
    """Run one control iteration; never let a single tick kill the daemon."""
    failures = 0
    while not stopped():
        try:
            controller.tick_sensors()
        except Exception as exc:  # noqa: BLE001 - telemetry must not stop control
            failures += 1
            print(f"{label}: sensor tick failed ({exc})", flush=True)
        try:
            controller.tick_readback()
        except Exception as exc:  # noqa: BLE001 - keep last readback, keep controlling
            failures += 1
            print(f"{label}: readback tick failed ({exc})", flush=True)
        decision = None
        try:
            decision = controller.tick_control()
            failures = 0
        except Exception as exc:  # noqa: BLE001 - control faults stay visible
            failures += 1
            print(f"{label}: control tick failed ({exc})", flush=True)
        try:
            controller.tick_history()
        except Exception as exc:  # noqa: BLE001 - history must never halt control
            print(f"{label}: history tick failed ({exc})", flush=True)
        if failures >= 20:
            print(f"{label}: too many consecutive tick failures; exiting", flush=True)
            break
        yield decision
        # Sleep in slices so a shutdown request ends the loop promptly: Windows
        # kills a console process a few seconds after CTRL_CLOSE_EVENT, and a
        # single long sleep would be cut off before the EC is released.
        deadline = time.monotonic() + interval
        try:
            while not stopped() and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        except (OSError, OverflowError):
            break


def _install_windows_ctrl_handler(stop_callback):
    """Install a Win32 console ctrl handler; returns True when installed.

    ``signal.SIGTERM``/``SIGINT`` do not fire when the console window is
    closed or the session logs off. ``CTRL_CLOSE_EVENT`` /
    ``CTRL_LOGOFF_EVENT`` / ``CTRL_SHUTDOWN_EVENT`` must run the same
    graceful path (backend.release()) as SIGTERM.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    import ctypes.wintypes
    kernel32 = ctypes.windll.kernel32
    handler_routine = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.DWORD)

    def _routine(event_type):
        if event_type in (0, 1):
            # CTRL_C_EVENT / CTRL_BREAK_EVENT: Python's own SIGINT/SIGBREAK
            # handling owns these; claiming them would suppress it.
            return False
        stop_callback()
        # CTRL_CLOSE_EVENT / CTRL_LOGOFF_EVENT / CTRL_SHUTDOWN_EVENT: returning
        # FALSE here lets Windows terminate the process as soon as this handler
        # returns, so the main thread never reaches the finally block that
        # releases the EC - leaving it in manual mode at the last duty.
        return True

    handler = handler_routine(_routine)
    if not kernel32.SetConsoleCtrlHandler(handler, True):
        return False
    # Stash on the function object to prevent garbage collection of the
    # trampoline; ctypes does not keep the callback alive by itself.
    _install_windows_ctrl_handler._handler = handler
    return True


def run(args):
    rdir = runtime_dir(demo=args.dry_run, override=args.runtime_dir)
    default_data = (
        str(pathlib.Path(os.environ.get("PROGRAMDATA", "C:\\ProgramData")) / "fan-control" / "data")
        if sys.platform == "win32"
        else "/var/lib/fan-control"
    )
    data_dir = getattr(args, "data_dir", None) or (
        os.environ.get("FAN_CONTROL_DATA_DIR")
        or (str(rdir) if args.dry_run else default_data)
    )

    if args.dry_run:
        controller = FanController(
            backend=DemoBackend(),
            config_path=args.config,
            runtime_dir=rdir,
            demo=True,
            fan_limit=args.fans,
            data_dir=data_dir,
        )
        stopped = False

        def stop(*_):
            nonlocal stopped
            stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            if _install_windows_ctrl_handler(stop):
                print("fan daemon: Windows console ctrl handler installed", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"fan daemon: ctrl handler install failed: {exc}", file=sys.stderr, flush=True)

        print(f"fan daemon: backend=demo, interval={args.interval}s (dry-run)", flush=True)
        try:
            for decision in _tick_loop(controller, lambda: stopped, args.interval):
                ctrl = controller.control_temp()
                print(
                    f"{ctrl if ctrl is not None else '--'}°C -> {(decision.duties or decision.writes) if decision else {}}",
                    flush=True,
                )
        finally:
            controller.close()
        return

    lock = ExclusiveLock(rdir / "ec.lock")
    if not lock.acquire():
        sys.exit("could not acquire exclusive EC lock")

    server = None
    controller = None
    try:
        if args.backend == "demo":
            # No EC on this machine (installer falls back to demo so the UI
            # stays functional): serve RPC with simulated hardware instead
            # of crash-looping.
            backend = DemoBackend()
        else:
            backend = detect_backend(args.backend, args.device)
        controller = FanController(
            backend=backend,
            config_path=args.config,
            runtime_dir=rdir,
            fan_limit=args.fans,
            data_dir=data_dir,
        )
        server = RpcServer(controller, rdir / "control.sock", pipe_name=args.pipe_name)
        server.start()

        stopped = False

        def stop(*_):
            nonlocal stopped
            stopped = True

        def reload(*_):
            try:
                controller.reload_config()
                print("fan daemon: reloaded configuration", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"reload failed: {exc}", file=sys.stderr, flush=True)

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, reload)
        try:
            if _install_windows_ctrl_handler(stop):
                print("fan daemon: Windows console ctrl handler installed", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"fan daemon: ctrl handler install failed: {exc}", file=sys.stderr, flush=True)

        print(
            f"fan daemon: backend={backend.name}, socket={server.socket_path}, interval={args.interval}s",
            flush=True,
        )
        present = controller.fans()
        if args.fans is not None and any(f > args.fans for f in present):
            print(
                f"fan daemon: backend offers fans {present} but --fans={args.fans} hides "
                f"{sorted(f for f in present if f > args.fans)}",
                flush=True,
            )
        for _decision in _tick_loop(controller, lambda: stopped, args.interval):
            pass
    finally:
        if server is not None:
            try:
                server.close()
            except Exception:
                pass
        if controller is not None:
            try:
                controller.close()
            except Exception:
                pass
        lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--config", default=CONFIG_DEFAULT)
    parser.add_argument("--device", help="tuxedo_io device path (or set FAN_CONTROL_DEVICE)")
    parser.add_argument(
        "--backend",
        choices=("auto", "tuxedo_io", "clevo_acpi", "windows_ec", "windows_wmi", "demo"),
        default=None,
        help="force a backend (or set FAN_CONTROL_BACKEND); auto detects hardware; "
             "demo serves RPC with simulated hardware",
    )
    parser.add_argument("--fans", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print decisions without opening the EC device (foreground only; "
             "it does not serve RPC -- use --backend demo for that)",
    )
    parser.add_argument("--diagnose", action="store_true", help="print system state and exit (no EC access)")
    parser.add_argument("--runtime-dir", help="override runtime directory")
    parser.add_argument("--data-dir", help="override data directory (history database location)")
    parser.add_argument(
        "--pipe-name",
        help="override the Windows named-pipe name (tests and diagnostics; "
             "only used on the named-pipe transport -- Windows builds without "
             "AF_UNIX -- and published in the control file so clients need "
             "not be told it)",
    )
    args = parser.parse_args()

    if args.diagnose:
        sys.stdout.write(diagnose(args.config))
        return
    if args.interval <= 0:
        parser.error("interval must be positive")
    try:
        run(args)
    except PermissionError:
        sys.exit("need administrator privileges" if sys.platform == "win32" else "need root")
    except FileNotFoundError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
