#!/usr/bin/env python3
"""System diagnostic checks for fan-control hardware and modules."""

from __future__ import annotations

import io
import json
import os
import pathlib
import platform
import subprocess
import sys


def diagnostic_export(rpc):
    """A ``diagnostics.snapshot`` payload as shareable text.

    Both desktop shells fetch this when the user exports diagnostics or copies
    them to the clipboard, so machine-specific paths and live sensor values are
    removed: the text is meant to travel into a bug report.
    """
    data = rpc.handle("diagnostics.snapshot", {})
    (data.get("daemon") or {}).pop("config_path", None)
    (data.get("history") or {}).pop("path", None)
    data.pop("sensors", None)
    return json.dumps(data, indent=2, default=str)


def find_cpu_sensor():
    """Locate the sysfs temp1_input path for supported CPU hwmon chips."""
    for name in ("k10temp", "coretemp", "zenpower"):
        for hwmon in sorted(pathlib.Path("/sys/class/hwmon").glob("hwmon*")):
            try:
                if (hwmon / "name").read_text().strip() == name:
                    return hwmon / "temp1_input"
            except OSError:
                continue
    return None


def diagnose(config_path):
    """Return system state summary for troubleshooting; does not open devices."""
    buf = io.StringIO()

    def p(*args):
        print(*args, file=buf)

    if sys.platform == "win32":
        p("Fan Control Windows Diagnostics")
        p("================================")
        p(f"platform  {platform.platform()} (Python {platform.python_version()})")
        cfg = pathlib.Path(config_path)
        p(f"config    {config_path}  {'exists' if cfg.exists() else 'no file'}")

        drivers = {}
        here = pathlib.Path(__file__).resolve().parent
        windir = pathlib.Path(os.environ.get("WINDIR", "C:\\Windows"))
        for dll_name in ("inpoutx64.dll", "inpout32.dll", "WinRing0x64.dll", "WinRing0.dll"):
            found = False
            for d in (here, pathlib.Path.cwd(), windir / "System32", windir / "SysWOW64"):
                if (d / dll_name).is_file():
                    found = True
                    break
            drivers[dll_name] = found
        for dll, present in drivers.items():
            p(f"  driver  {dll:16s}: {'found' if present else 'not found'}")

        try:
            nvidia_ok = subprocess.run(["nvidia-smi"], capture_output=True, timeout=5).returncode == 0
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            nvidia_ok = False
        p(f"  nvidia  nvidia-smi:       {'available' if nvidia_ok else 'no'}")

        try:
            import fan_backend
            wmi_ok = fan_backend.WindowsWmiBackend.available()
        except Exception:
            wmi_ok = False
        p(f"  backend wmi (clevo/tongfang): {'available' if wmi_ok else 'no'}")

        if wmi_ok:
            try:
                transport = fan_backend._WmiEcTransport()
                ec_id = transport.read_barebone_id()
                from fan_ec_maps import EC_MAPS
                ec_map = EC_MAPS.get(ec_id) if ec_id is not None else None
            except Exception as exc:  # noqa: BLE001 - the reason goes in the report
                ec_id, ec_map = None, None
                ec_id_failed = True
                ec_id_error = exc
            else:
                ec_id_failed = False
            if ec_map is not None:
                p(f"  ec-id    barebone: 0x{ec_id:02X} ({ec_map.chassis_name})")
            elif ec_id_failed:
                # The transport's own message is the actionable part (missing
                # pythonnet, WMI interface unavailable); elevation is only one
                # of the possible causes, so keep the hint for that case only.
                detail = str(ec_id_error) or type(ec_id_error).__name__
                if isinstance(ec_id_error, PermissionError):
                    detail += " (needs Administrator for EC access)"
                p(f"  ec-id    barebone: unknown ({detail})")
            else:
                id_text = f"0x{ec_id:02X}" if ec_id is not None else "unreadable"
                p(f"  ec-id    barebone: {id_text} (UNKNOWN — EC writes refused; add your model to fan_ec_maps.EC_MAPS)")
            if ec_map is not None:
                rpm_fmt = ", ".join(f"{k}: 0x{v:04X}" for k, v in sorted(ec_map.fan_rpm.items()))
                pwm_fmt = ", ".join(f"{k}: 0x{v:04X}" for k, v in sorted(ec_map.pwm_write.items()))
                p(f"  ec-map   cpu=0x{ec_map.cpu_temp:04X} gpu=0x{ec_map.gpu_temp:04X} "
                  f"rpm={{{rpm_fmt}}} pwm={{{pwm_fmt}}} max={ec_map.pwm_max}")

        try:
            import fan_policy
            recs = fan_policy.scan_sensor_records(include_nvidia=True)
            cpu = fan_policy.pick_cpu_temp(recs)
            gpu = fan_policy.pick_gpu_temp(recs)
            p(f"  sensors discovered:       {len(recs)}")
            p(f"  cpu     temperature:      {cpu if cpu is not None else 'not detected'} C")
            p(f"  gpu     temperature:      {gpu if gpu is not None else 'not detected'} C")
        except Exception as exc:
            p(f"  sensors error:            {exc}")

        if not any(drivers.values()) and not wmi_ok:
            p("  >>> no Windows fan-control EC driver found (inpoutx64.dll or WinRing0x64.dll).")
            p("      For physical fan control, place inpoutx64.dll in the fan-control folder.")
            p("      For testing without hardware, run with --demo.")
        return buf.getvalue()

    mods = {}
    try:
        out = subprocess.run(["lsmod"], capture_output=True, text=True, timeout=5).stdout
        for mod in ("tuxedo_io", "clevo_wmi", "uniwill_wmi", "tuxedo_keyboard", "clevo_acpi"):
            mods[mod] = mod in out
    except Exception as exc:  # noqa: BLE001
        mods["_error"] = str(exc)

    devs = sorted(pathlib.Path("/dev").glob("*_io"))
    cfg = pathlib.Path(config_path)
    clevo = pathlib.Path("/sys/class/leds/clevo-acpi::kbd_backlight/device")
    clevo_fans = sorted(clevo.glob("fan*_manual_duty")) if clevo.exists() else []

    p(f"config    {config_path}  {'exists' if cfg.exists() else 'no file'}")
    for mod, loaded in mods.items():
        p(f"  module  {mod}:  {'loaded' if loaded else '—'}")
    p(f"  device  /dev/*_io:  {devs or 'none'}")
    p(f"  clevo   fan attrs: {[f.name for f in clevo_fans] or 'none'}")
    p(f"  sensor  cpu:      {find_cpu_sensor() or 'not found'}")
    try:
        nvidia_ok = subprocess.run(["nvidia-smi"], capture_output=True, timeout=5).returncode == 0
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        nvidia_ok = False
    p(f"  nvidia  nvidia-smi: {'available' if nvidia_ok else 'no'}")
    if not devs and not clevo_fans:
        p("  >>> no fan-control hardware found. See README 'Compatibility' for setup.")

    return buf.getvalue()
