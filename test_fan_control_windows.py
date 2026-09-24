#!/usr/bin/env python3
"""Unit tests for Windows-specific fan control features, backends, and bridges."""

import argparse
import contextlib
import gc
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# The controller's default data directory is the machine's real one, and a
# `demo=False` controller opens (and flushes) its history database: tests must
# never write there, so pin the documented override to a temp dir for the run.
_TEST_DATA_DIR = tempfile.TemporaryDirectory(prefix="fan-control-test-data-")
os.environ.setdefault("FAN_CONTROL_DATA_DIR", _TEST_DATA_DIR.name)


def load(name, filename):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

import fan_backend as backend
import fan_controller as controller
import fan_diagnostics as diagnostics
import fan_hostops as hostops
import fan_policy as policy
import fan_rpc
import fan_runtime as runtime
import fan_windows_gui as win_gui

# The register values these fixtures depend on are the hardware contract, not
# the map's current contents: 0x0751 bit 6 (0x40) selects the EC user fan mode
# and the Uniwill EC reads duty on a 0-200 scale. Pinning them as literals is
# what catches an EC_MAPS edit that would make the backend write a different
# bit; an expectation read back out of the map moves with it and can never
# fail. The test that does read the map (test_known_barebone_uses_map) asserts
# the backend resolves its offsets from it.


class WindowsRuntimeTests(unittest.TestCase):
    def test_windows_runtime_paths(self):
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.dict(os.environ, {"PROGRAMDATA": "C:\\ProgramData"}):
            os.environ.pop("FAN_CONTROL_RUNTIME", None)
            self.assertEqual(
                runtime.default_runtime(),
                pathlib.Path("C:\\ProgramData") / "fan-control" / "run",
            )

    def test_runtime_dir_creates_the_machine_wide_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "run"
            with mock.patch.object(runtime, "DEFAULT_RUNTIME", target):
                self.assertEqual(runtime.runtime_dir(demo=False), target)
                self.assertTrue(target.is_dir())

    def test_runtime_dir_expands_environment_variables(self):
        name = "FC_RUNTIME_TEST_DIR"
        reference = f"%{name}%" if sys.platform == "win32" else f"${name}"
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "run"
            with mock.patch.dict(os.environ, {name: str(target)}):
                self.assertEqual(runtime.runtime_dir(override=reference), target)
                self.assertTrue(target.is_dir())

    def test_runtime_dir_rejects_relative_paths(self):
        # A relative path used to create debris under whatever working
        # directory the caller happened to run in.
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with self.assertRaises(OSError) as ctx:
                    runtime.runtime_dir(override="relative-run")
                self.assertIn("absolute", str(ctx.exception))
                self.assertFalse((pathlib.Path(tmp) / "relative-run").exists())
            finally:
                os.chdir(cwd)

    def test_exclusive_lock_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = pathlib.Path(tmp) / "test.lock"
            mock_msvcrt = mock.MagicMock()

            # First acquisition succeeds
            with mock.patch.object(sys, "platform", "win32"), \
                 mock.patch.object(runtime, "msvcrt", mock_msvcrt):
                first = runtime.ExclusiveLock(lock_path)
                self.assertTrue(first.acquire())
                mock_msvcrt.locking.assert_called_with(first._fd, mock_msvcrt.LK_NBLCK, 1)

                # Second acquisition fails when msvcrt.locking raises OSError
                mock_msvcrt.locking.side_effect = OSError("Lock violation")
                second = runtime.ExclusiveLock(lock_path)
                self.assertFalse(second.acquire())

                # Release first
                mock_msvcrt.locking.side_effect = None
                first.release()
                mock_msvcrt.locking.assert_called_with(mock.ANY, mock_msvcrt.LK_UNLCK, 1)

                # Second can now acquire
                self.assertTrue(second.acquire())
                second.release()


class WindowsBackendTests(unittest.TestCase):
    def test_windows_ec_backend_missing_driver(self):
        with mock.patch.object(backend.WindowsEcBackend, "find_driver_dll", return_value=None):
            self.assertFalse(backend.WindowsEcBackend.available())
            with self.assertRaises(backend.FanBackendError) as ctx:
                backend.WindowsEcBackend()
            self.assertIn("No Windows fan-control EC driver found", str(ctx.exception))

    def test_windows_ec_backend_mock_driver(self):
        mock_dll = mock.MagicMock()
        mock_dll.DlPortReadPortUchar.return_value = 0  # IBF = 0, OBF = 0

        dll_mock_target = "ctypes.WinDLL" if sys.platform == "win32" else "ctypes.CDLL"
        with mock.patch.object(backend.WindowsEcBackend, "find_driver_dll", return_value="dummy_inpoutx64.dll"), \
             mock.patch(dll_mock_target, return_value=mock_dll):
            ec = backend.WindowsEcBackend("dummy_inpoutx64.dll")
            self.assertEqual(ec.fans(), [1, 2, 3])

            # Write duty
            ec.write_duty(1, 50)
            self.assertEqual(ec.read_duty(1), 50)

            # Release
            ec.release()

            # Invalid duty
            with self.assertRaises(backend.FanBackendError):
                ec.write_duty(1, "invalid")

            ec.close()

    def test_windows_ec_full_duty_never_writes_the_release_value(self):
        """0xFF tells this EC "firmware auto", so 100% must stop at 254."""
        mock_dll = mock.MagicMock()
        # Either driver ABI may be selected, so both read entry points must
        # report IBF = 0 / OBF = 0 for the write sequence to proceed.
        mock_dll.DlPortReadPortUchar.return_value = 0
        mock_dll.ReadIoPortByte.return_value = 0

        dll_mock_target = "ctypes.WinDLL" if sys.platform == "win32" else "ctypes.CDLL"
        with mock.patch.object(backend.WindowsEcBackend, "find_driver_dll", return_value="dummy_inpoutx64.dll"), \
             mock.patch(dll_mock_target, return_value=mock_dll):
            ec = backend.WindowsEcBackend("dummy_inpoutx64.dll")
            ec.write_duty(1, 100)
            write_calls = (mock_dll.DlPortWritePortUchar.call_args_list
                           + mock_dll.WriteIoPortByte.call_args_list)
            written = [call.args[1].value for call in write_calls]
            self.assertNotIn(0xFF, written)
            self.assertEqual(written[-1], 254)
            self.assertEqual(ec.read_duty(1), 100)  # still reported as full speed
            ec.release()
            ec.close()

    def test_duty_scaling_reserves_a_declared_release_value(self):
        clevo = backend.WindowsEcBackend.CLEVO_MAP
        self.assertEqual(clevo.pwm_release, 0xFF)
        self.assertEqual(backend._duty_raw(100, clevo.pwm_max, clevo.pwm_release), 254)
        self.assertEqual(backend._duty_raw(0, clevo.pwm_max, clevo.pwm_release), 0)
        # Maps without a release value keep the full raw range, so a legitimate
        # Uniwill duty (198/200) is untouched.
        uniwill = backend.EC_MAPS[0x10]
        self.assertIsNone(uniwill.pwm_release)
        self.assertEqual(backend._duty_raw(100, uniwill.pwm_max, uniwill.pwm_release), 200)
        self.assertEqual(backend._duty_raw(99, uniwill.pwm_max, uniwill.pwm_release), 198)

    def test_windows_wmi_backend(self):
        class FakeTransport:
            def __init__(self):
                self.regs = {
                    0x043E: 63,
                    0x044F: 50,
                    0x0740: 0x10,
                    0x0751: 0x00,
                    0x1804: 100,
                    0x1809: 80,
                    0x0464: 0x0C,
                    0x0465: 0xD1,
                    0x046C: 0x0C,
                    0x046D: 0x30,
                }
                self.writes = []
                self.closed = False

            def read(self, addr):
                return self.regs.get(addr, 0)

            def write(self, addr, value):
                self.regs[addr] = value & 0xFF
                self.writes.append((addr, value & 0xFF))

            def close(self):
                self.closed = True

        fake = FakeTransport()
        wmi_be = backend.WindowsWmiBackend(transport=fake)
        self.assertEqual(wmi_be.fans(), [1, 2])
        self.assertEqual(wmi_be.read_temp(), 63.0)
        self.assertEqual(wmi_be.read_temp2(), 50.0)
        self.assertEqual(wmi_be.read_rpm(1), 0x0CD1)
        self.assertEqual(wmi_be.read_rpm(2), 0x0C30)
        self.assertIsNone(wmi_be.read_rpm(3))
        self.assertEqual(wmi_be.read_duty(1), 0)

        wmi_be.write_duty(1, 65)
        self.assertEqual(fake.regs[0x0751], 0x40)
        self.assertEqual(fake.regs[0x1804], 130)
        self.assertEqual(wmi_be.read_duty(1), 65)

        wmi_be.write_duty(2, 25)
        self.assertEqual(fake.regs[0x1809], 50)
        self.assertEqual(wmi_be.read_duty(2), 25)

        wmi_be.release()
        self.assertEqual(fake.regs[0x0751] & 0x40, 0)

        with self.assertRaises(backend.FanBackendError):
            wmi_be.write_duty(1, "invalid")
        with self.assertRaises(backend.FanBackendError):
            wmi_be.write_duty(3, 50)

        wmi_be.close()
        self.assertTrue(fake.closed)

    def test_windows_wmi_duty_readback_ignores_noisy_hardware(self):
        class FakeTransport:
            def __init__(self):
                self.regs = {0x0740: 0x10, 0x0751: 0x40, 0x1804: 79, 0x1809: 79}

            def read(self, addr):
                return self.regs.get(addr, 0)

            def write(self, addr, value):
                self.regs[addr] = value & 0xFF

            def close(self):
                pass

        fake = FakeTransport()
        wmi_be = backend.WindowsWmiBackend(transport=fake)
        self.assertEqual(wmi_be.read_duty(1), 0)

        wmi_be.write_duty(1, 30)
        self.assertEqual(wmi_be.read_duty(1), 30)
        self.assertEqual(fake.regs[0x1804], 60)
        # The EC PWM register is not a stable echo; hardware noise (79) must
        # not be reported as duty (40).
        fake.regs[0x1804] = 79
        self.assertEqual(wmi_be.read_duty(1), 30)
        self.assertNotEqual(wmi_be.read_duty(1), round(79 * 100 / 200))

        wmi_be.release()
        wmi_be.close()

    def test_windows_wmi_hold_reapplies_commanded_duty(self):
        class FakeTransport:
            def __init__(self):
                self.regs = {0x0740: 0x10, 0x0751: 0x40, 0x1804: 0, 0x1809: 0}

            def read(self, addr):
                return self.regs.get(addr, 0)

            def write(self, addr, value):
                self.regs[addr] = value & 0xFF

            def close(self):
                pass

        with mock.patch.object(backend, "UNIWILL_HOLD_INTERVAL", 0.01):
            fake = FakeTransport()
            wmi_be = backend.WindowsWmiBackend(transport=fake)
            wmi_be.write_duty(1, 30)
            self.assertEqual(fake.regs[0x1804], 60)

            # Firmware automatic control clobbers the register; the hold loop
            # must restore the commanded duty.
            fake.regs[0x1804] = 0
            deadline = time.time() + 1.0
            while fake.regs[0x1804] != 60 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(fake.regs[0x1804], 60)

            wmi_be.release()
            wmi_be.close()

    def test_windows_wmi_available_requires_exact_class(self):
        found = mock.MagicMock(returncode=0, stdout="AcpiTest_MULong\n")
        missing = mock.MagicMock(returncode=0, stdout="")
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch("subprocess.run", return_value=found) as run:
            self.assertTrue(backend.WindowsWmiBackend.available())
            self.assertIn("-ClassName AcpiTest_MULong", run.call_args[0][0][-1])
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch("subprocess.run", return_value=missing):
            self.assertFalse(backend.WindowsWmiBackend.available())
        with mock.patch.object(sys, "platform", "linux"):
            self.assertFalse(backend.WindowsWmiBackend.available())

    def test_detect_backend_windows(self):
        with mock.patch.object(sys, "platform", "win32"):
            # When auto and drivers unavailable, raises helpful error
            with mock.patch.object(backend.WindowsEcBackend, "available", return_value=False), \
                 mock.patch.object(backend.WindowsWmiBackend, "available", return_value=False):
                with self.assertRaises(backend.FanBackendError) as ctx:
                    backend.detect_backend("auto")
                self.assertIn("No supported fan-control hardware driver found on Windows", str(ctx.exception))

            # When auto and WindowsEcBackend available
            mock_ec_inst = mock.MagicMock()
            with mock.patch.object(backend.WindowsEcBackend, "available", return_value=True), \
                 mock.patch.object(backend, "WindowsEcBackend", return_value=mock_ec_inst):
                res = backend.detect_backend("auto")
                self.assertEqual(res, mock_ec_inst)

            # Linux backend rejected on Windows
            with self.assertRaises(backend.FanBackendError) as ctx:
                backend.detect_backend("tuxedo_io")
            self.assertIn("Linux-only", str(ctx.exception))


class WindowsSensorTests(unittest.TestCase):
    def test_windows_sensor_scanning_wmi_and_nvidia(self):
        sample_ps = "ACPI\\ThermalZone\\TZ00_0|3252\nACPI\\ThermalZone\\TZ01_0|3182\n"
        mock_proc = mock.MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = sample_ps

        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(policy, "_scan_wmi_thermal_zones_clr", return_value=None), \
             mock.patch("subprocess.run", return_value=mock_proc), \
             mock.patch("shutil.which", return_value=None):
            records = policy.scan_sensor_records(demo=False, include_nvidia=False)
            self.assertEqual(len(records), 2)
            # 3252 raw Kelvin tenths = 325.2 K = 52.0 °C
            self.assertEqual(records[0]["temp"], 52.0)
            self.assertEqual(records[0]["name"], "acpi")
            self.assertIn("cpu", records[0]["aliases"])
            self.assertEqual(policy.pick_cpu_temp(records), 52.0)

            sensors = policy.scan_sensors(demo=False, include_nvidia=False)
            self.assertEqual(len(sensors), 2)
            self.assertEqual(sensors[0]["temp"], 52.0)

    def test_windows_sensor_scanning_clr(self):
        fake_zones = [("\\_SB.ECTZ", 65.5)]
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(policy, "_scan_wmi_thermal_zones_clr", return_value=fake_zones), \
             mock.patch("shutil.which", return_value=None):
            records = policy.scan_sensor_records(demo=False, include_nvidia=False)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["temp"], 65.5)
            self.assertEqual(records[0]["label"], "CPU (ECTZ)")
            self.assertIn("cpu", records[0]["aliases"])
            self.assertEqual(policy.pick_cpu_temp(records), 65.5)

    def test_windows_sensor_scanning_3_field_ps(self):
        sample_ps = "\\_SB.ECTZ|3462|346\n"
        mock_proc = mock.MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = sample_ps

        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(policy, "_scan_wmi_thermal_zones_clr", return_value=None), \
             mock.patch("subprocess.run", return_value=mock_proc), \
             mock.patch("shutil.which", return_value=None):
            records = policy.scan_sensor_records(demo=False, include_nvidia=False)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["temp"], 73.0)
            self.assertEqual(records[0]["label"], "CPU (ECTZ)")
            self.assertIn("cpu", records[0]["aliases"])
            self.assertEqual(policy.pick_cpu_temp(records), 73.0)


class WindowsDiagnosticsTests(unittest.TestCase):
    def test_windows_diagnostics(self):
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(policy, "_scan_sensor_records_windows", return_value=[]):
            out = diagnostics.diagnose("C:\\ProgramData\\fan-control\\fan-control.json")
            self.assertIn("Fan Control Windows Diagnostics", out)
            self.assertIn("driver", out)
            self.assertIn("nvidia", out)


class WindowsGuiBridgeTests(unittest.TestCase):
    def test_bridge_http_server_and_rpc(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            dist_dir = tmp_path / "ui" / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text("<html><head><meta http-equiv=\"Content-Security-Policy\" content=\"connect-src 'none'\"></head><body>App</body></html>")
            (dist_dir / "test.js").write_text("console.log('test');")

            mock_adapter = mock.MagicMock()
            mock_adapter.handle.return_value = {"profile": "balanced"}

            handler_cls = win_gui._make_request_handler(mock_adapter, dist_dir)
            server = win_gui.HTTPServer(("127.0.0.1", 0), handler_cls)
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()

            import urllib.request
            try:
                # 1. GET index.html (injected script and modified CSP)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html") as resp:
                    body = resp.read().decode("utf-8")
                    self.assertIn('<script src="/bridge.js"></script>', body)
                    self.assertIn("connect-src 'self'", body)

                # 2. GET bridge.js
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/bridge.js") as resp:
                    js = resp.read().decode("utf-8")
                    self.assertIn("window.__fanControl", js)

                # 3. POST /rpc
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/rpc",
                    data=json.dumps({"method": "config.get", "params": {}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["result"], {"profile": "balanced"})
                    mock_adapter.handle.assert_called_with("config.get", {})
            finally:
                server.shutdown()
                server.server_close()

    def test_a_request_outside_the_bundle_is_refused(self):
        """A path that climbs out of ui/dist must not be served.

        The containment check used to be a string prefix test, so a sibling
        whose path merely started with the bundle's path (ui/dist-secret.txt
        beside ui/dist) was readable. Traversal must be refused, not answered
        with the SPA fallback, and the fallback must still work for routes.
        """
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            dist_dir = tmp_path / "ui" / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text("<html><head></head><body>App</body></html>")
            (dist_dir / "app.js").write_text("console.log('app');")
            sibling = tmp_path / "ui" / "dist-secret.txt"
            sibling.write_text("top secret")

            handler_cls = win_gui._make_request_handler(mock.MagicMock(), dist_dir)
            server = win_gui.HTTPServer(("127.0.0.1", 0), handler_cls)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = f"http://127.0.0.1:{server.server_port}"

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/..%2Fdist-secret.txt")
            self.assertEqual(ctx.exception.code, 403)

            # The SPA fallback still answers unknown routes, and real assets
            # are still served.
            with urllib.request.urlopen(f"{base}/overview") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"App", resp.read())
            with urllib.request.urlopen(f"{base}/app.js") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"console.log", resp.read())


class BrowserProfileTests(unittest.TestCase):
    """A dashboard window's browser profile is temporary state, not debris.

    The window hands Edge a --user-data-dir under %TEMP%, and Edge holds
    handles inside it for a moment after the launcher exits: a single
    best-effort rmtree removes only part of the profile, silently, and a crashed
    or killed window leaves the whole thing behind for good.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(win_gui.tempfile, "gettempdir", return_value=self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_profile(self, pid):
        directory = win_gui.profile_dir_for(pid)
        (directory / "Default" / "Cache").mkdir(parents=True)
        (directory / "Default" / "Cache" / "data.bin").write_bytes(b"cache")
        return directory

    def dead_pid(self):
        """A pid that no longer exists, as a crashed window's pid would be."""
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        return proc.pid

    def test_sweep_removes_a_profile_whose_window_is_gone(self):
        stale = self.make_profile(self.dead_pid())
        self.assertTrue(stale.is_dir(), "test would be vacuous")

        win_gui.sweep_stale_profiles()

        self.assertFalse(stale.exists(), "a dead window's profile was left in %TEMP%")

    def test_sweep_keeps_a_live_window_profile(self):
        live = self.make_profile(os.getpid())

        win_gui.sweep_stale_profiles()

        self.assertTrue((live / "Default" / "Cache" / "data.bin").is_file(),
                        "swept the profile of a running window")

    def test_sweep_keeps_a_profile_whose_owner_is_another_live_process(self):
        """The liveness check itself, not the own-pid shortcut.

        A profile is named after *another* process (the launcher that started
        the browser), so the sweep must ask the OS whether that pid is alive; a
        regression that answered "dead" for a running process would delete an
        open dashboard's profile while the suite stayed green.
        """
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.kill)
        live = self.make_profile(child.pid)
        self.assertTrue(win_gui._pid_alive(child.pid), "test would be vacuous")

        win_gui.sweep_stale_profiles()

        self.assertTrue((live / "Default" / "Cache" / "data.bin").is_file(),
                        "swept a profile whose owner is still running")

    def test_sweep_ignores_names_that_are_not_profiles(self):
        unparseable = pathlib.Path(self.tmp.name) / "fan-control-app-profile-notapid"
        unparseable.mkdir()
        (unparseable / "keep.txt").write_text("x")
        plain_file = pathlib.Path(self.tmp.name) / "fan-control-app-profile"
        plain_file.write_text("not a directory")

        win_gui.sweep_stale_profiles()

        self.assertTrue((unparseable / "keep.txt").is_file())
        self.assertTrue(plain_file.is_file())

    def test_removal_refuses_a_profile_a_browser_still_holds(self):
        """The browser outlives a killed launcher, and its lock file proves it.

        Deleting a held profile tears the cache out from under an open window;
        owner liveness alone cannot tell the two apart.
        """
        profile = self.make_profile(self.dead_pid())
        lock = profile / "lockfile"
        lock.write_bytes(b"")
        with lock.open("rb"):
            self.assertTrue(win_gui._profile_in_use(profile), "a held lock file went unnoticed")
            self.assertFalse(win_gui.remove_profile_dir(profile, deadline_s=0.3),
                             "removed a profile a browser was still holding")
            self.assertTrue(profile.is_dir())

        # Released: the same profile is disposable.
        self.assertFalse(win_gui._profile_in_use(profile))
        self.assertTrue(win_gui.remove_profile_dir(profile))
        self.assertFalse(profile.exists())

    def test_sweep_keeps_a_profile_a_browser_still_holds(self):
        profile = self.make_profile(self.dead_pid())
        (profile / "lockfile").write_bytes(b"")
        with (profile / "lockfile").open("rb"):
            win_gui.sweep_stale_profiles()
            # The lock file alone would stop the rmtree only on itself; the
            # rest of a held profile -- its cache -- must survive too.
            self.assertTrue((profile / "Default" / "Cache" / "data.bin").is_file(),
                            "deleted a running window's cache")

        win_gui.sweep_stale_profiles()
        self.assertFalse(profile.exists(), "a released profile was not reclaimed")

    def test_removal_waits_for_the_browser_to_let_go(self):
        stale = self.make_profile(self.dead_pid())
        real_rmtree = win_gui.shutil.rmtree
        attempts = []

        def browser_still_holding(directory, *args, **kwargs):
            # The first attempts fail exactly as a live profile does: the
            # directory survives until the browser releases its handles.
            attempts.append(directory)
            if len(attempts) >= 3:
                real_rmtree(directory, *args, **kwargs)

        with mock.patch.object(win_gui.shutil, "rmtree", side_effect=browser_still_holding):
            removed = win_gui.remove_profile_dir(stale, deadline_s=10.0)

        self.assertTrue(removed, "gave up while the browser still held the profile")
        self.assertFalse(stale.exists())
        self.assertGreaterEqual(len(attempts), 3, "gave up before the browser released it")

    def test_window_removes_its_profile_on_exit(self):
        app = object.__new__(win_gui.WindowsFanApp)
        app.port = 1
        app._bridge_token = "token"
        app.tracker = {}
        app.args = mock.MagicMock(debug=False)
        app._stop_event = threading.Event()
        app._stop_event.set()  # the window is already closing

        class FakeBrowser:
            def __init__(self, cmd):
                # Edge writes its profile into the directory it is handed.
                for arg in cmd:
                    if str(arg).startswith("--user-data-dir="):
                        target = pathlib.Path(str(arg).split("=", 1)[1])
                        (target / "Default").mkdir(parents=True)
                        (target / "Default" / "Cache").write_bytes(b"cache")

            def poll(self):
                return 0

        with mock.patch.object(win_gui, "_find_app_browser", return_value="msedge.exe"), \
             mock.patch.object(win_gui.subprocess, "Popen", side_effect=FakeBrowser):
            self.assertEqual(app.run_window(), 0)

        self.assertFalse(win_gui.profile_dir_for(os.getpid()).exists(),
                         "the window left its browser profile in %TEMP%")


class _InlineThread:
    """Runs the shell's dialog worker inline so tests stay deterministic."""

    def __init__(self, target=None, args=(), daemon=None):
        self._target = target
        self._args = args
        self.started = False

    def start(self):
        self.started = True
        self._target(*self._args)


class WindowsHostOpsTests(unittest.TestCase):
    """Export, Import and Copy are answered by the shell, not the daemon
    (fan_gtk.py does the same with Gio dialogs); this covers the Windows side,
    including the bridge dispatch that routes to it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.events = []
        self.copied = []
        self.choices = []
        self.open_path = None
        self.rpc = mock.Mock()
        self.rpc.handle.side_effect = self._daemon
        self.ops = win_gui._HostOps(self.rpc, self._choose, self.copied.append, self._emit)

    def _daemon(self, method, params=None):
        return {
            "history.export": {"csv": "ts,control_temp\n1,71.5\n"},
            "diagnostics.snapshot": {
                "daemon": {"version": "2.0.1", "config_path": "C:\\ProgramData\\fan-control\\fan-control.json"},
                "history": {"path": "C:\\ProgramData\\fan-control\\history.db", "rows": 12},
                "sensors": {"cpu": 71.5},
            },
            "curves.export": {"name": "Quiet", "points": [[40, 20], [80, 60]]},
            "curves.set": {"ok": True},
        }[method]

    def _choose(self, mode, suggested):
        self.choices.append((mode, suggested))
        if mode == "open":
            return self.open_path
        return str(self.dir / pathlib.Path(suggested).name)

    def _emit(self, name, payload):
        self.events.append((name, payload))

    def _run(self, method, params=None):
        started = []

        def factory(**kwargs):
            thread = _InlineThread(**kwargs)
            started.append(thread)
            return thread

        with mock.patch.object(win_gui.threading, "Thread", side_effect=factory):
            result = self.ops.handle(method, params or {})
        self.assertTrue(started and started[0].started,
                        "the dialog must not run before the reply is sent")
        return result

    def test_diagnostics_copy_redacts_machine_specific_data(self):
        self.assertEqual(self.ops.handle("diagnostics.copy", {}), {"ok": True})
        payload = json.loads(self.copied[0])
        self.assertEqual(payload["daemon"]["version"], "2.0.1")
        self.assertNotIn("config_path", payload["daemon"])
        self.assertNotIn("path", payload["history"])
        self.assertNotIn("sensors", payload)
        self.assertEqual(self.events, [("toast", {"message": "Diagnostics copied"})])

    def test_history_export_writes_the_daemon_csv(self):
        self.assertEqual(self._run("history.pick_export"), {"ok": True, "async": True})
        self.assertEqual(self.choices, [("save", "fan-history.csv")])
        self.assertEqual((self.dir / "fan-history.csv").read_text(encoding="utf-8"),
                         "ts,control_temp\n1,71.5\n")
        method, params = self.rpc.handle.call_args_list[-1].args[:2]
        self.assertEqual(method, "history.export")
        self.assertEqual(params["limit"], hostops.EXPORT_PAGE_SAMPLES)  # paged, not one call
        self.assertEqual(self.events, [("toast", {"message": "History exported"})])

    def test_diagnostics_export_writes_the_redacted_text(self):
        self._run("diagnostics.pick_export")
        self.assertEqual(self.choices, [("save", "fan-diagnostics.json")])
        written = (self.dir / "fan-diagnostics.json").read_text(encoding="utf-8")
        self.assertEqual(written, diagnostics.diagnostic_export(self.rpc))
        self.assertNotIn("ProgramData", written)
        self.assertEqual(self.events, [("toast", {"message": "Diagnostics exported"})])

    def test_curve_export_names_the_file_after_the_curve(self):
        params = {"id": 1, "name": "Quiet"}
        self._run("curves.pick_export", params)
        self.assertEqual(self.choices, [("save", "Quiet.json")])
        written = json.loads((self.dir / "Quiet.json").read_text(encoding="utf-8"))
        self.assertEqual(written, {"name": "Quiet", "points": [[40, 20], [80, 60]]})
        self.rpc.handle.assert_any_call("curves.export", params)
        self.assertEqual(self.events, [("toast", {"message": "Curve exported"})])

    def test_curve_import_sets_the_picked_curve(self):
        path = self.dir / "frost.json"
        path.write_text(json.dumps(
            {"name": "Frost", "points": [[40, 10], [90, 100]], "temp_source": "cpu"}),
            encoding="utf-8")
        self.open_path = str(path)
        self._run("curves.pick_import")
        self.assertEqual(self.choices, [("open", "curve.json")])
        self.rpc.handle.assert_any_call(
            "curves.set", {"name": "Frost", "points": [[40, 10], [90, 100]], "temp_source": "cpu"})
        self.assertEqual(self.events, [("toast", {"message": "Imported Frost"})])

    def test_curve_import_accepts_older_export_shapes(self):
        path = self.dir / "frozen-profile.json"
        path.write_text(json.dumps({"curve": [[30, 0]]}), encoding="utf-8")
        self.open_path = str(path)
        self._run("curves.pick_import")
        self.rpc.handle.assert_any_call(
            "curves.set", {"name": "frozen-profile", "points": [[30, 0]], "temp_source": "max"})

    def test_cancelled_dialog_changes_nothing(self):
        self.open_path = None
        self._run("curves.pick_import")
        self.assertEqual([call.args[0] for call in self.rpc.handle.call_args_list], [])
        self.assertEqual(self.events, [])

    def test_write_failure_is_reported_instead_of_silently_lost(self):
        self.dir = self.dir / "missing"  # the dialog can return an unwritable path
        self._run("history.pick_export")
        self.assertEqual(len(self.events), 1)
        name, payload = self.events[0]
        self.assertEqual(name, "toast")
        self.assertIn("missing", payload["message"])

    def test_dialog_failure_is_reported_as_a_toast(self):
        """A picker that never opened must say so instead of doing nothing."""
        self._choose = mock.Mock(side_effect=OSError("the file dialog could not open (code 0x3003)"))
        self.ops._choose = self._choose
        self._run("history.pick_export")
        self.assertEqual(len(self.events), 1)
        name, payload = self.events[0]
        self.assertEqual(name, "toast")
        self.assertIn("could not open", payload["message"])

    def test_bridge_answers_host_methods_and_serves_shell_events(self):
        import urllib.request

        dist_dir = self.dir / "ui" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.html").write_text("<html><head></head></html>", encoding="utf-8")
        adapter = mock.MagicMock()
        adapter.handle.return_value = {"profile": "balanced"}
        queued = [{"name": "toast", "payload": {"message": "History exported"}}]

        def drain():
            events, queued[:] = list(queued), []
            return events

        handler_cls = win_gui._make_request_handler(
            adapter, dist_dir, None, "sekret", self.ops, drain)
        server = win_gui.HTTPServer(("127.0.0.1", 0), handler_cls)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        def post(method, params=None):
            req = urllib.request.Request(
                f"{base}/rpc",
                data=json.dumps({"method": method, "params": params or {}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Fan-Token": "sekret"},
            )
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # A host method never reaches the daemon.
        data = post("diagnostics.copy")
        self.assertEqual(data, {"ok": True, "result": {"ok": True}})
        self.assertEqual(json.loads(self.copied[0])["daemon"]["version"], "2.0.1")
        adapter.handle.assert_not_called()

        # Everything else still does.
        self.assertEqual(post("config.get")["result"], {"profile": "balanced"})
        adapter.handle.assert_called_once_with("config.get", {})

        # Shell events are served once, and the endpoint needs the token.
        with urllib.request.urlopen(
                urllib.request.Request(f"{base}/events", headers={"X-Fan-Token": "sekret"})) as resp:
            self.assertEqual(json.loads(resp.read().decode("utf-8")),
                             {"events": [{"name": "toast", "payload": {"message": "History exported"}}]})
        with urllib.request.urlopen(
                urllib.request.Request(f"{base}/events", headers={"X-Fan-Token": "sekret"})) as resp:
            self.assertEqual(json.loads(resp.read().decode("utf-8")), {"events": []})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{base}/events")
        self.assertEqual(ctx.exception.code, 403)


class FileDialogTests(unittest.TestCase):
    """The comdlg32 picker is the only export path on Windows, so its failure
    modes matter: a refused dialog must not look like a cancel, and the open
    picker must not pre-fill a name OFN_FILEMUSTEXIST would reject."""

    def _patch(self, mode, extended_error=0, on_call=None):
        comdlg32 = mock.MagicMock()
        getattr(comdlg32, "GetSaveFileNameW" if mode == "save" else "GetOpenFileNameW").return_value = 0
        if on_call is not None:
            getattr(comdlg32, "GetSaveFileNameW" if mode == "save" else "GetOpenFileNameW").side_effect = on_call
        comdlg32.CommDlgExtendedError.return_value = extended_error
        user32 = mock.MagicMock()
        user32.GetForegroundWindow.return_value = 0  # an HWND, not a MagicMock
        return mock.patch.object(
            win_gui.ctypes,
            "WinDLL",
            side_effect=lambda name, **kw: comdlg32 if name == "comdlg32" else user32,
            create=True,
        )

    def test_a_dialog_that_never_opened_is_reported(self):
        with self._patch("save", 0x3003):  # CDERR_INITIALIZATION
            with self.assertRaises(OSError) as ctx:
                win_gui.file_dialog("save", "fan-history.csv")
        self.assertIn("0x3003", str(ctx.exception))

    def test_a_genuine_cancel_returns_none(self):
        with self._patch("save", 0):
            self.assertIsNone(win_gui.file_dialog("save", "fan-history.csv"))

    def test_open_dialog_does_not_prefill_the_suggested_name(self):
        seen = {}

        def fake_open(info_ptr):
            seen["name"] = info_ptr._obj.lpstrFile or ""
            return 0

        with self._patch("open", 0, on_call=fake_open):
            self.assertIsNone(win_gui.file_dialog("open", "curve.json"))
        self.assertEqual(seen["name"], "")


class WindowsAlertDeliveryTests(unittest.TestCase):
    """Alerts go to the tray balloon; when the tray is unreachable (locked
    session, no shell) they must still reach the user in the dashboard."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        args = argparse.Namespace(
            demo=True, runtime_dir=str(base / "run"), config=str(base / "fan-control.json"))
        self.app = win_gui.WindowsFanApp(args)

    def test_balloon_delivery_does_not_also_toast(self):
        with mock.patch.object(win_gui, "notify", return_value=True):
            self.app._deliver_alert("Fan Control automation", "Fan boost", "rule-hot")
        self.assertEqual(self.app._drain_events(), [])

    def test_unreachable_tray_falls_back_to_an_in_app_toast(self):
        with mock.patch.object(win_gui, "notify", return_value=False):
            self.app._deliver_alert("Fan Control automation", "Fan boost", "rule-hot")
        self.assertEqual(self.app._drain_events(), [
            {"name": "toast", "payload": {"message": "Fan Control automation: Fan boost"}},
        ])

    def _tray(self, shell32):
        """Patch the shell so notify() never touches a real tray icon."""
        patcher = mock.patch.object(
            win_gui.ctypes, "WinDLL", side_effect=lambda name, **kw: shell32, create=True)
        return patcher, mock.patch.multiple(
            win_gui, _tray_data=win_gui._NotifyIconDataW(), _tray_warned=False)

    def test_a_failed_balloon_is_retried_on_the_next_alert(self):
        """There is no latch: a shell that appears later gets alerts again."""
        shell32 = mock.MagicMock()
        shell32.Shell_NotifyIconW.return_value = 0
        patcher, state = self._tray(shell32)
        stderr = io.StringIO()
        with patcher, state, contextlib.redirect_stderr(stderr):
            self.assertFalse(win_gui.notify("Fan Control", "Fan boost"))
            self.assertFalse(win_gui.notify("Fan Control", "Fan boost"))
        self.assertEqual(shell32.Shell_NotifyIconW.call_count, 4)  # modify + add, twice
        self.assertEqual(len(stderr.getvalue().strip().splitlines()), 1)

    def test_a_dropped_tray_icon_is_readded(self):
        """Explorer restarting drops the icon; the next alert puts it back.

        The flags matter: NIM_ADD must carry the identity fields again, and the
        balloon modify must carry only NIF_INFO.
        """
        seen = []
        shell32 = mock.MagicMock()

        def shell_call(message, info_ptr):
            seen.append((message, info_ptr._obj.uFlags))
            return 0 if len(seen) == 1 else 1  # the icon is gone, then re-added

        shell32.Shell_NotifyIconW.side_effect = shell_call
        patcher, state = self._tray(shell32)
        with patcher, state:
            self.assertTrue(win_gui.notify("Fan Control", "Fan boost"))
        identity = win_gui._NIF_MESSAGE | win_gui._NIF_ICON | win_gui._NIF_TIP
        self.assertEqual(seen, [
            (win_gui._NIM_MODIFY, win_gui._NIF_INFO),
            (win_gui._NIM_ADD, identity),
            (win_gui._NIM_MODIFY, win_gui._NIF_INFO),
        ])


class UiHostMethodContractTests(unittest.TestCase):
    """A method the dashboard can request must be answered by the daemon or by a
    shell; a name that is neither is a dead button (the Windows shell used to
    forward every pick_* to the daemon and fail with "unknown method")."""

    def test_every_dashboard_method_is_answered(self):
        import re

        methods = set()
        for path in (ROOT / "ui" / "src").rglob("*.ts*"):
            methods.update(re.findall(r'request(?:<[^>]*>)?\(\s*"([a-z][a-z0-9_.]*)"',
                                      path.read_text(encoding="utf-8")))
        self.assertGreater(len(methods), 10, "the UI scan stopped matching")

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            ctrl = controller.FanController(
                backend.DemoBackend(), base / "fan-control.json", base / "run", demo=True)
            self.addCleanup(ctrl.close)
            shell_only = set()
            for method in sorted(methods):
                try:
                    ctrl.handle(method, {})
                except Exception as exc:
                    if "unknown method" in str(exc):
                        shell_only.add(method)
            self.assertEqual(shell_only, set(hostops.HOST_METHODS))
            ctrl.close()


class WindowsSaveDocumentTests(unittest.TestCase):
    def test_save_document_windows_no_o_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc_path = pathlib.Path(tmp) / "cfg.json"
            cfg, _ = policy.normalize_config(policy.default_config_v2())
            with mock.patch.object(sys, "platform", "win32"):
                policy.save_document(doc_path, cfg)
                self.assertTrue(doc_path.is_file())
                loaded = json.loads(doc_path.read_text())
                self.assertEqual(loaded["version"], 2)


class DefaultConfigSafetyTests(unittest.TestCase):
    def test_default_mode_is_released(self):
        self.assertEqual(policy.default_config()["mode"], "released")
        self.assertEqual(policy.default_config_v2()["mode"], "released")

    def test_unknown_mode_falls_back_to_released(self):
        cfg, _ = policy.normalize_config({"version": 2, "mode": "garbage", "fans": {}})
        self.assertEqual(cfg["mode"], "released")


class ControllerConsentGateTests(unittest.TestCase):
    def test_fresh_config_does_not_lock_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            config_path = base / "fan-control.json"
            be = backend.DemoBackend()
            ctl = controller.FanController(be, config_path, base, demo=True, data_dir=base)
            with mock.patch.object(be, "lock") as lock_mock:
                try:
                    ctl.tick_sensors()
                    ctl.tick_readback()
                    ctl.tick_control()
                    lock_mock.assert_not_called()
                    ctl.handle("mode", {"mode": "manual"})
                    lock_mock.assert_called()
                finally:
                    ctl.close()

    def test_manual_zero_target_floored(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            config_path = base / "fan-control.json"
            be = backend.DemoBackend()
            ctl = controller.FanController(be, config_path, base, demo=True, data_dir=base)
            try:
                ctl.handle("mode", {"mode": "manual"})
                ctl.handle("set", {"fan": 1, "pct": 0})
                ctl.tick_sensors()
                ctl.tick_readback()
                decision = ctl.tick_control()
                self.assertIsNotNone(decision)
                self.assertEqual(decision.duties.get(1), 15)
            finally:
                ctl.close()


class EcRegisterMapTests(unittest.TestCase):
    def test_unknown_barebone_refuses_write(self):
        class FakeTransportWithId:
            def __init__(self):
                self.regs = {0x043E: 60, 0x0751: 0x00}
                self.writes = []

            def read(self, addr):
                return self.regs.get(addr, 0)

            def write(self, addr, val):
                self.regs[addr] = val & 0xFF
                self.writes.append((addr, val & 0xFF))

            def read_barebone_id(self):
                return 0x42

            def close(self):
                pass

        t = FakeTransportWithId()
        be = backend.WindowsWmiBackend(transport=t)
        with self.assertRaises(backend.FanBackendError) as ctx:
            be.write_duty(1, 50)
        self.assertIn("Unsupported Uniwill/Tongfang barebone", str(ctx.exception))
        # Reads still work on unknown chassis (harmless, read-only).
        self.assertEqual(be.read_temp(), 60.0)
        be.close()

    def test_known_barebone_uses_map(self):
        from fan_ec_maps import EC_MAPS

        class LoggingTransport:
            def __init__(self):
                self.regs = {0x043E: 63, 0x0740: 0x10}
                self.reads = []

            def read(self, addr):
                self.reads.append(addr)
                return self.regs.get(addr, 0)

            def write(self, addr, val):
                self.regs[addr] = val & 0xFF

            def close(self):
                pass

        t = LoggingTransport()
        be = backend.WindowsWmiBackend(transport=t, ec_map=EC_MAPS[0x10])
        self.assertEqual(be.read_temp(), 63.0)
        self.assertIn(0x043E, t.reads)
        be.close()


class WatchdogTests(unittest.TestCase):
    def _make_backend(self):
        class FakeTransport:
            def __init__(self):
                self.regs = {
                    0x0740: 0x10,
                    0x0751: 0x40,
                    0x1804: 0,
                    0x1809: 0,
                }

            def read(self, addr):
                return self.regs.get(addr, 0)

            def write(self, addr, val):
                self.regs[addr] = val & 0xFF

            def close(self):
                pass

        t = FakeTransport()
        be = backend.WindowsWmiBackend(transport=t)
        be._manual = True
        return be, t

    def _make_ec_backend(self):
        """A windows_ec backend whose port driver reports IBF/OBF clear."""
        mock_dll = mock.MagicMock()
        mock_dll.DlPortReadPortUchar.return_value = 0
        mock_dll.ReadIoPortByte.return_value = 0
        dll_mock_target = "ctypes.WinDLL" if sys.platform == "win32" else "ctypes.CDLL"
        with mock.patch.object(backend.WindowsEcBackend, "find_driver_dll",
                               return_value="dummy_inpoutx64.dll"), \
             mock.patch(dll_mock_target, return_value=mock_dll):
            be = backend.WindowsEcBackend("dummy_inpoutx64.dll")
        return be, mock_dll

    def test_watchdog_releases_after_silence(self):
        be, t = self._make_backend()
        be._last_watchdog = time.monotonic() - (backend.WindowsWmiBackend.WATCHDOG_RELEASE_AFTER_S + 1)
        be._watchdog_check()
        self.assertEqual(t.regs[0x0751] & 0x40, 0)
        self.assertFalse(be._manual)

    def test_watchdog_not_triggered_when_committing(self):
        be, t = self._make_backend()
        be._last_watchdog = time.monotonic()
        be._watchdog_check()
        self.assertEqual(t.regs[0x0751] & 0x40, 0x40)
        self.assertTrue(be._manual)
        be.close()

    def test_windows_ec_ping_keeps_manual_control_alive(self):
        """The controller pings on every tick that has nothing new to write,
        which is the normal case once a target is settled. If the ping does not
        refresh the stamp, the watchdog cannot tell a live controller from a
        wedged one: it handed the EC back to firmware ten seconds after the last
        duty change and nothing re-locked it while the target stayed put."""
        be, dll = self._make_ec_backend()
        be.write_duty(1, 40)
        self.assertTrue(be._manual)
        for _ in range(int(backend.WindowsEcBackend.WATCHDOG_RELEASE_AFTER_S) + 2):
            be._last_watchdog -= 1.0  # a second passed with no new duty
            be.ping()                 # the controller's idle-tick keep-alive
            be._watchdog_check()
        self.assertTrue(be._manual, "manual control was dropped while the controller was alive")
        written = [call.args[1].value for call in (
            dll.DlPortWritePortUchar.call_args_list + dll.WriteIoPortByte.call_args_list)]
        self.assertNotIn(0xFF, written, "the EC was released to firmware auto")
        be.close()

    def test_windows_ec_watchdog_releases_after_silence(self):
        be, _dll = self._make_ec_backend()
        be.write_duty(1, 40)
        be._last_watchdog -= backend.WindowsEcBackend.WATCHDOG_RELEASE_AFTER_S + 1
        be._watchdog_check()
        self.assertFalse(be._manual, "a wedged controller must not leave the last duty pinned")
        be.close()

    def test_windows_wmi_ping_keeps_manual_control_alive(self):
        """The hold loop keeps the EC registers fresh, but only a controller
        ping proves the daemon is alive, so the ping has to refresh the watchdog
        stamp even when the hold interval has not elapsed."""
        be, t = self._make_backend()
        with mock.patch.object(be, "_start_hold_thread"):
            for _ in range(int(backend.WindowsWmiBackend.WATCHDOG_RELEASE_AFTER_S) + 2):
                be._last_watchdog -= 1.0
                be._last_hold = time.monotonic()  # the hold loop is doing its job
                be.ping()
                be._watchdog_check()
            self.assertTrue(be._manual, "manual control was dropped while the controller was alive")
            self.assertEqual(t.regs[0x0751] & 0x40,
                             0x40)
        be.close()


class GuiElevationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _app_args(self):
        # WindowsFanApp.__init__ resolves args.runtime_dir into a real
        # directory. A bare MagicMock would satisfy pathlib (mock's
        # __fspath__ returns "MagicMock/mock.runtime_dir/<id>") and litter the
        # working directory with that tree, so pin a real path.
        args = mock.MagicMock()
        args.runtime_dir = str(pathlib.Path(self.tmp.name) / "run")
        return args

    def test_try_start_daemon_elevated_uses_runas(self):
        import ctypes
        app = win_gui.WindowsFanApp(self._app_args())
        shell_execute = mock.MagicMock(return_value=42)
        if not hasattr(ctypes, "windll"):
            # Linux: mock.patch("ctypes.windll.shell32.ShellExecuteW") must
            # resolve the attribute chain at patch time; inject a sentinel so
            # resolution succeeds (patch exit restores this sentinel).
            ctypes.windll = mock.MagicMock()
        with mock.patch.object(win_gui.subprocess, "run",
                               return_value=mock.MagicMock(returncode=1)) as run_mock, \
             mock.patch("ctypes.windll.shell32.ShellExecuteW", shell_execute):
            started = app._try_start_daemon_elevated()
        self.assertTrue(started)
        self.assertEqual(run_mock.call_count, 1)
        verb, target = shell_execute.call_args[0][1], shell_execute.call_args[0][2]
        self.assertEqual(verb, "runas")
        self.assertTrue(str(target).endswith("fan-daemon.exe"))

    def test_single_instance_mutex_blocks_second(self):
        fake_k32 = mock.MagicMock()
        fake_k32.CreateMutexW.return_value = 4242
        fake_k32.WaitForSingleObject.return_value = 0x102  # WAIT_TIMEOUT: held elsewhere
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch("ctypes.WinDLL", return_value=fake_k32):
            app = win_gui.WindowsFanApp(self._app_args())
            self.assertFalse(app._acquire_single_instance())
        fake_k32.WaitForSingleObject.return_value = 0  # WAIT_OBJECT_0: acquired
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch("ctypes.WinDLL", return_value=fake_k32):
            app = win_gui.WindowsFanApp(self._app_args())
            self.assertTrue(app._acquire_single_instance())
            self.assertEqual(app._mutex, 4242)


class BridgeTokenTests(unittest.TestCase):
    def _make_server(self, token):
        tmp = tempfile.TemporaryDirectory()
        dist_dir = pathlib.Path(tmp.name) / "ui" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.html").write_text(
            "<html><head></head><body>App</body></html>")
        adapter = mock.MagicMock()
        adapter.handle.return_value = {"profile": "balanced"}
        handler_cls = win_gui._make_request_handler(adapter, dist_dir, None, token)
        server = win_gui.HTTPServer(("127.0.0.1", 0), handler_cls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return tmp, server, dist_dir

    def test_post_requires_token(self):
        tmp, server, _dist = self._make_server(token="sekret")
        import urllib.error
        import urllib.request
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/rpc",
                data=json.dumps({"method": "config.get", "params": {}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 403)

            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/rpc",
                data=json.dumps({"method": "config.get", "params": {}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Fan-Token": "sekret"},
            )
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["result"], {"profile": "balanced"})
        finally:
            server.shutdown()
            server.server_close()
            tmp.cleanup()

    def test_document_requires_the_token(self):
        """The document carries the injected token, so it must not be readable
        without it: a local process could otherwise harvest the token and drive
        the daemon, and the response's Access-Control-Allow-Origin: * would
        hand it to any page the user visits."""
        tmp, server, _dist = self._make_server(token="sekret")
        import urllib.error
        import urllib.request
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for url in (f"{base}/index.html", f"{base}/index.html?token=wrong",
                        f"{base}/index.html?token=%C3%A4", f"{base}/",
                        f"{base}/some/spa/route", f"{base}/favicon.ico"):
                with self.assertRaises(urllib.error.HTTPError, msg=url) as ctx:
                    urllib.request.urlopen(url)
                self.assertEqual(ctx.exception.code, 404, url)

            # A tokened request still gets the document, including through the
            # SPA fallback the launcher's window relies on.
            with urllib.request.urlopen(f"{base}/some/spa/route?token=sekret") as resp:
                body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn('<script>window.__FAN_TOKEN="sekret";</script>', body)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/rpc?token=wrong")
            self.assertEqual(ctx.exception.code, 403)
            with urllib.request.urlopen(f"{base}/rpc?token=sekret") as resp:
                self.assertEqual(resp.status, 200)
        finally:
            server.shutdown()
            server.server_close()
            tmp.cleanup()

    def test_static_assets_load_without_the_token(self):
        """Subresources cannot propagate a query string and hold no secret, so
        they stay public — otherwise the page could not load at all."""
        tmp, server, dist = self._make_server(token="sekret")
        (dist / "app.js").write_text("console.log('app');")
        import urllib.request
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for path in ("/app.js", "/bridge.js"):
                with urllib.request.urlopen(base + path) as resp:
                    body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200, path)
                self.assertNotIn("sekret", body, path)
        finally:
            server.shutdown()
            server.server_close()
            tmp.cleanup()


class WindowsAppSetupTests(unittest.TestCase):
    """A private --runtime-dir must not make setup() start the installed
    service: that daemon runs on the default runtime directory and pipe, so it
    would be a privileged process the caller never asked for, followed by a
    pointless wait and an in-process fallback anyway."""

    class _Unreachable:
        def __init__(self, *args, **kwargs):
            pass

        def connect(self):
            raise ConnectionError("no daemon")

        def close(self):
            pass

    def _setup(self, runtime_dir):
        args = argparse.Namespace(demo=False, runtime_dir=runtime_dir,
                                  config="unused.json", backend=None)
        app = win_gui.WindowsFanApp(args)
        with mock.patch.object(win_gui, "RpcClient", self._Unreachable), \
                mock.patch.object(win_gui.WindowsFanApp,
                                  "_try_start_daemon_elevated") as start_daemon, \
                mock.patch.object(win_gui.WindowsFanApp, "_start_ticker"), \
                mock.patch.object(win_gui.WindowsFanApp, "_start_alert_loop"), \
                mock.patch.object(win_gui, "FanController") as controller, \
                mock.patch("fan_backend.detect_backend", return_value=mock.MagicMock()), \
                mock.patch.object(win_gui.time, "sleep"):
            app.setup()
        return app, start_daemon, controller

    @contextlib.contextmanager
    def _without_data_env(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("FAN_CONTROL_DATA_DIR", None)
            yield

    def test_private_runtime_dir_does_not_start_the_installed_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, start_daemon, _controller = self._setup(str(pathlib.Path(tmp) / "run"))
        start_daemon.assert_not_called()
        self.assertIsNotNone(app.controller)

    def test_default_runtime_dir_starts_the_installed_service(self):
        app, start_daemon, _controller = self._setup(None)
        start_daemon.assert_called_once()

    def test_private_runtime_dir_keeps_history_in_that_directory(self):
        """The in-process fallback is a private instance: demo=False alone
        would point its history at the machine-wide data directory."""
        with tempfile.TemporaryDirectory() as tmp, self._without_data_env():
            run_dir = pathlib.Path(tmp) / "run"
            _app, _start, controller = self._setup(str(run_dir))
        self.assertEqual(controller.call_args.kwargs["data_dir"], str(run_dir))

    def test_default_runtime_dir_keeps_the_machine_wide_history(self):
        with self._without_data_env():
            _app, _start, controller = self._setup(None)
        self.assertIsNone(controller.call_args.kwargs["data_dir"])

    def test_explicit_data_dir_env_wins_over_the_runtime_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_dir = pathlib.Path(tmp) / "data"
            with mock.patch.dict(os.environ, {"FAN_CONTROL_DATA_DIR": str(env_dir)}):
                _app, _start, controller = self._setup(str(pathlib.Path(tmp) / "run"))
        self.assertEqual(controller.call_args.kwargs["data_dir"], str(env_dir))


@unittest.skipUnless(sys.platform == "win32", "named pipes are Windows-only")
class RpcPipeTests(unittest.TestCase):
    def test_pipe_server_roundtrip(self):
        class Stub:
            def handle(self, method, params=None):
                if method == "capabilities":
                    return {"protocol_version": 2, "backend": "stub"}
                raise RuntimeError(f"no such method {method}")

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(pathlib.Path(tmp) / "control.sock")
            pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}"
            srv = fan_rpc.RpcServer(Stub(), sock_path, pipe_name=pipe_name)
            srv.start()
            try:
                marker = pathlib.Path(sock_path).read_text().strip()
                self.assertEqual(marker, pipe_name)
                client = fan_rpc.RpcClient(sock_path, pipe_name=pipe_name)
                client.connect()
                try:
                    caps = client.call("capabilities", {})
                    self.assertEqual(caps["protocol_version"], 2)
                    self.assertEqual(caps["backend"], "stub")
                finally:
                    client.close()
            finally:
                srv.close()
            self.assertFalse(pathlib.Path(sock_path).exists())

    def test_client_finds_a_renamed_pipe_from_the_control_file(self):
        """The control file publishes the endpoint, so a client given only the
        runtime directory reaches a daemon started with --pipe-name. Without
        that, the client dials the machine-wide default and can be answered by
        a foreign server (the live daemon) while looking healthy."""
        class Stub:
            def handle(self, method, params=None):
                if method == "capabilities":
                    return {"protocol_version": 2, "backend": "stub-published"}
                raise RuntimeError(f"no such method {method}")

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(pathlib.Path(tmp) / "control.sock")
            pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-published"
            srv = fan_rpc.RpcServer(Stub(), sock_path, pipe_name=pipe_name)
            self.addCleanup(srv.close)
            srv.start()
            self.assertEqual(pathlib.Path(sock_path).read_text().strip(), pipe_name)
            client = fan_rpc.RpcClient(sock_path)  # never told the name
            self.addCleanup(client.close)
            self.assertEqual(client.call("capabilities", {})["backend"], "stub-published")

    @unittest.skipUnless(
        sys.platform == "win32" and not fan_rpc._USE_AF_UNIX,
        "the TCP fallback guard only runs on the named-pipe transport")
    def test_tcp_fallback_refuses_to_steal_a_pipe_daemons_marker(self):
        """A marker that names a pipe server must stop the TCP fallback: taking
        the marker over would split clients between two servers. Both marker
        forms count -- the bare "pipe" and a published pipe path."""
        for marker in ("pipe", r"\\.\pipe\fan-control-elsewhere"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                sock_path = pathlib.Path(tmp) / "control.sock"
                sock_path.write_text(marker)
                server = fan_rpc.RpcServer(mock.MagicMock(), str(sock_path))
                with mock.patch.object(
                        fan_rpc.RpcServer, "_setup_pipe",
                        side_effect=OSError("pipe unavailable")):
                    with self.assertRaises(OSError) as ctx:
                        server._setup()
                self.assertIn("already served by another process", str(ctx.exception))
                self.assertEqual(sock_path.read_text(), marker)

        # A stale or absent marker is safe to take over, so the fallback runs.
        with tempfile.TemporaryDirectory() as tmp:
            server = fan_rpc.RpcServer(mock.MagicMock(), str(pathlib.Path(tmp) / "control.sock"))
            with mock.patch.object(
                    fan_rpc.RpcServer, "_setup_pipe",
                    side_effect=OSError("pipe unavailable")):
                sock = server._setup()
            try:
                self.assertIsNotNone(sock)
            finally:
                sock.close()

    def test_second_server_on_the_same_pipe_is_reported_as_already_served(self):
        """Two servers must not share a socket path. The second has to refuse
        with "already served" and leave the marker naming the pipe: overwriting
        it with a TCP port would split clients between two servers."""
        class Stub:
            def handle(self, method, params=None):
                return {"ok": True, "method": method}

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(pathlib.Path(tmp) / "control.sock")
            pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-served"
            first = fan_rpc.RpcServer(Stub(), sock_path, pipe_name=pipe_name)
            self.addCleanup(first.close)
            first.start()
            self.assertEqual(pathlib.Path(sock_path).read_text().strip(), pipe_name)

            second = fan_rpc.RpcServer(Stub(), sock_path, pipe_name=pipe_name)
            self.addCleanup(second.close)
            with self.assertRaises(OSError) as ctx:
                second.start()
            self.assertIn("already served", str(ctx.exception))
            self.assertEqual(pathlib.Path(sock_path).read_text().strip(), pipe_name)

    def test_bare_pipe_connect_follows_a_renamed_default(self):
        # _win_pipe_connect()'s default must resolve PIPE_NAME when it is
        # called, not when the module is imported: a caller that renames the
        # constant has to reach the pipe it actually bound. Binding the default
        # at import sent bare calls to the machine-wide name -- i.e. to
        # whatever else holds it -- so the caller could talk to a foreign
        # server and still pass.
        class Stub:
            def handle(self, method, params=None):
                if method == "capabilities":
                    return {"protocol_version": 2, "backend": "stub"}
                raise RuntimeError(f"no such method {method}")

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(pathlib.Path(tmp) / "control.sock")
            pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-latebind"
            srv = fan_rpc.RpcServer(Stub(), sock_path, pipe_name=pipe_name)
            saved = fan_rpc.PIPE_NAME
            fan_rpc.PIPE_NAME = pipe_name
            # Restore even if start() or the connect fails, or every later test
            # in the run inherits the patched name.
            self.addCleanup(setattr, fan_rpc, "PIPE_NAME", saved)
            self.addCleanup(srv.close)
            srv.start()
            conn = fan_rpc._win_pipe_connect()
            self.addCleanup(conn.close)
            conn.sendall(b'{"method": "capabilities", "params": {}}\n')
            reply = json.loads(fan_rpc._read_line(conn).decode())
            self.assertEqual(reply["result"]["backend"], "stub")

    def test_pipe_connect_survives_a_server_rearming_its_instance(self):
        # A server creates its next pipe instance only after handing out the
        # previous one, so a client reconnecting inside that window gets
        # ERROR_FILE_NOT_FOUND from CreateFileW while the daemon is alive and
        # serving. Retrying that transient is the documented client contract;
        # without it the reconnect reports "fan-daemon is not running" for a
        # running daemon (a real dashboard/CLI failure, and the reason
        # DeepCoverageTests.test_rpc_retry_on_broken_pipe flaked).
        class Stub:
            def handle(self, method, params=None):
                return {"method": method}

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(pathlib.Path(tmp) / "control.sock")
            pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-rearm"
            late = fan_rpc.RpcServer(Stub(), sock_path, pipe_name=pipe_name)
            self.addCleanup(late.close)

            def bind_late():
                time.sleep(0.06)
                late.start()

            thread = threading.Thread(target=bind_late, daemon=True)
            self.addCleanup(thread.join, 5)
            thread.start()
            try:
                # Nothing is bound for another ~60ms, so the first attempt
                # always fails: the connect can only succeed by retrying. Widen
                # the retry delay so the client's budget is not the scheduler's
                # to spend on a loaded runner (the default 10 x 20ms leaves only
                # ~120ms of slack for thread start + SDDL + CreateNamedPipeW).
                with mock.patch.object(fan_rpc, "_WIN_PIPE_OPEN_RETRY_S", 0.5):
                    conn = fan_rpc._win_pipe_connect(pipe_name)
            finally:
                thread.join(timeout=5)
            self.addCleanup(conn.close)
            conn.sendall(b'{"method": "capabilities", "params": {}}\n')
            reply = json.loads(fan_rpc._read_line(conn).decode())
            self.assertTrue(reply.get("ok"), reply)

    def test_dropped_listener_releases_the_pipe_name(self):
        # close() is the documented way to release the name, but a listener
        # that is dropped instead of closed must not hold it for the life of
        # the process: a stray instance keeps any later daemon on loopback TCP.
        pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-dropped"
        server = fan_rpc._WinPipeServer(pipe_name, fan_rpc.MAX_MESSAGE)
        server.create_listener()
        self.assertTrue(server._handle, "listener did not bind; test would be vacuous")
        del server
        gc.collect()

        kernel32 = fan_rpc._win_kernel32()
        probe = kernel32.CreateNamedPipeW(
            pipe_name, 0x00000003 | 0x00080000, 0, 255, 4096, 4096, 0, None)
        released = bool(probe) and probe != fan_rpc._WIN32_INVALID_HANDLE_VALUE
        if released:
            kernel32.CloseHandle(probe)
        self.assertTrue(released, "a dropped listener kept the pipe name bound")

    def test_pipe_accept_recovers_when_a_client_leaves_before_accept(self):
        # ConnectNamedPipe reports ERROR_NO_DATA when the client connected and
        # disconnected before it ran (documented race). That must not end the
        # accept loop: the listener has to drop the dead instance and keep
        # handing out connections.
        pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-race"
        server = fan_rpc._WinPipeServer(pipe_name, fan_rpc.MAX_MESSAGE)
        server.create_listener()
        try:
            kernel32 = fan_rpc._win_kernel32()
            gone = kernel32.CreateFileW(
                pipe_name,
                fan_rpc._WIN32_GENERIC_READ | fan_rpc._WIN32_GENERIC_WRITE,
                0, None, fan_rpc._WIN32_OPEN_EXISTING, 0, None)
            self.assertTrue(gone and gone != fan_rpc._WIN32_INVALID_HANDLE_VALUE)
            kernel32.CloseHandle(gone)
            with self.assertRaises(fan_rpc._AcceptRetry):
                server.accept()

            accepted = []
            thread = threading.Thread(
                target=lambda: accepted.append(server.accept()), daemon=True)
            thread.start()
            handle = None
            for _ in range(200):  # the fresh instance is created inside accept()
                handle = kernel32.CreateFileW(
                    pipe_name,
                    fan_rpc._WIN32_GENERIC_READ | fan_rpc._WIN32_GENERIC_WRITE,
                    0, None, fan_rpc._WIN32_OPEN_EXISTING, 0, None)
                if handle and handle != fan_rpc._WIN32_INVALID_HANDLE_VALUE:
                    break
                time.sleep(0.01)
            self.assertTrue(handle and handle != fan_rpc._WIN32_INVALID_HANDLE_VALUE)
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(accepted), 1, "listener did not recover")
            accepted[0][0].close()
            kernel32.CloseHandle(handle)
        finally:
            server.close()

    def test_close_during_instance_creation_leaves_no_orphan_listener(self):
        # close() landing between accept()'s closed check and its blocking
        # ConnectNamedPipe used to let accept() publish a listener nobody was
        # left to wake or close: the instance leaked and the accept thread
        # never returned, so any join() on it hung.
        pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-orphan"
        server = fan_rpc._WinPipeServer(pipe_name, fan_rpc.MAX_MESSAGE)
        real_create = server._new_instance
        closer = threading.Thread(target=server.close, daemon=True)

        def create_then_close(first=False):
            handle = real_create(first)
            closer.start()
            # Give the concurrent close() its chance before accept() publishes
            # the handle. It cannot finish while accept() holds the lock, which
            # is the guarantee under test.
            closer.join(timeout=0.5)
            return handle

        accepted = []

        def accept_once():
            try:
                accepted.append(("connection", server.accept()))
            except (TimeoutError, fan_rpc._AcceptRetry) as exc:
                # No connection was handed out. Usually close() cancels the
                # accept; if the closer's self-connect had already come and gone
                # before ConnectNamedPipe ran, the same shutdown surfaces as the
                # NO_DATA retry instead. Assert the invariant, not the variant.
                accepted.append(("no connection", type(exc).__name__))

        with mock.patch.object(server, "_new_instance", side_effect=create_then_close):
            thread = threading.Thread(target=accept_once, daemon=True)
            thread.start()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "accept() never returned after close()")
        closer.join(timeout=5)
        self.assertFalse(closer.is_alive())
        self.assertEqual([outcome for outcome, _ in accepted], ["no connection"], accepted)
        self.assertIsNone(server._handle)

        kernel32 = fan_rpc._win_kernel32()
        stray = kernel32.CreateFileW(
            pipe_name,
            fan_rpc._WIN32_GENERIC_READ | fan_rpc._WIN32_GENERIC_WRITE,
            0, None, fan_rpc._WIN32_OPEN_EXISTING, 0, None)
        leaked = bool(stray and stray != fan_rpc._WIN32_INVALID_HANDLE_VALUE)
        if leaked:
            kernel32.CloseHandle(stray)
        self.assertFalse(leaked, "a listener instance survived close()")


@unittest.skipUnless(sys.platform == "win32", "console ctrl handlers are Windows-only")
class ConsoleShutdownTests(unittest.TestCase):
    def test_close_event_requests_release_and_keeps_the_process_alive(self):
        # Returning FALSE from CTRL_CLOSE_EVENT lets Windows terminate the
        # process as soon as the handler returns, so the main thread never
        # reaches the daemon's finally block: backend.release() never runs and
        # the EC stays in manual mode at the last duty.
        daemon = load("fan_daemon", "fan-daemon.py")
        stopped = []
        self.assertTrue(daemon._install_windows_ctrl_handler(lambda *_: stopped.append(1)))
        handler = daemon._install_windows_ctrl_handler._handler
        self.assertFalse(handler(0))  # CTRL_C_EVENT stays with Python's SIGINT handler
        self.assertTrue(handler(2))  # CTRL_CLOSE_EVENT: stay alive for the graceful path
        self.assertEqual(stopped, [1])


@unittest.skipUnless(sys.platform == "win32", "installer fallback is exercised on Windows")
class DemoBackendFlagTests(unittest.TestCase):
    """The installer appends ``--backend demo`` when the EC WMI class is
    absent so the task keeps running and the UI stays functional; the daemon
    must accept the flag and serve RPC with simulated hardware."""

    def test_daemon_defaults_to_the_machine_wide_pipe(self):
        # --pipe-name is for tests and diagnostics; the default must stay the
        # name every client (fan-ctl, both shells) dials.
        daemon = load("fan_daemon", "fan-daemon.py")
        with mock.patch.object(daemon, "run") as run, mock.patch("sys.argv", ["fan-daemon"]):
            daemon.main()
        self.assertIsNone(run.call_args[0][0].pipe_name)
        server = fan_rpc.RpcServer(mock.MagicMock(), "unused.sock")
        self.assertEqual(server._pipe_name, fan_rpc.PIPE_NAME)

    def test_demo_daemon_serves_rpc(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            # A dedicated pipe name: the daemon's default is machine-wide, so a
            # daemon already running (or any leftover server holding it) would
            # otherwise make this test unrunnable on a normal desktop.
            pipe_name = rf"\\.\pipe\fan-control-test-{os.getpid()}-daemon"
            env = dict(os.environ)
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "fan-daemon.py"),
                 "--backend", "demo", "--interval", "0.5",
                 "--runtime-dir", tmp,
                 "--pipe-name", pipe_name,
                 "--config", str(pathlib.Path(tmp) / "fan-control.json"),
                 "--data-dir", str(pathlib.Path(tmp) / "data")],
                cwd=str(ROOT), env=env, creationflags=0x08000000,  # CREATE_NO_WINDOW
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                sock = pathlib.Path(tmp) / "control.sock"
                marker = ""
                for _ in range(50):  # up to 10 s for first boot
                    time.sleep(0.2)
                    try:
                        marker = sock.read_text().strip()
                    except OSError:
                        if proc.poll() is not None:
                            break
                        continue
                    if marker:
                        break
                if not marker:
                    self.fail(f"demo daemon never served RPC (rc={proc.poll()})")
                self.assertEqual(
                    marker, pipe_name,
                    f"demo daemon published {marker!r} instead of the requested pipe "
                    f"(rc={proc.poll()})")
                client = fan_rpc.RpcClient(str(sock), pipe_name=pipe_name)
                client.connect()
                try:
                    caps = client.call("capabilities", {})
                    self.assertEqual(caps["backend"], "demo")
                finally:
                    client.close()
            finally:
                proc.terminate()
                proc.wait(timeout=10)
                err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
                if proc.stderr:
                    proc.stderr.close()
            if marker != pipe_name:
                self.fail(f"daemon stderr: {err}")


class DiagnosticsWindowsTests(unittest.TestCase):
    def _diagnose_win32(self, barebone_id):
        fake_transport = mock.MagicMock()
        fake_transport.read_barebone_id.return_value = barebone_id
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(backend.WindowsWmiBackend, "available", return_value=True), \
             mock.patch.object(backend, "_WmiEcTransport", return_value=fake_transport):
            return diagnostics.diagnose(str(ROOT / "fan-control.json"))

    def test_reports_barebone_id(self):
        text = self._diagnose_win32(0x10)
        self.assertIn("ec-id", text)
        self.assertIn("Tongfang GK5NR0O", text)
        self.assertIn("ec-map", text)
        self.assertIn("0x043E", text)

    def test_reports_unknown_barebone(self):
        text = self._diagnose_win32(0x42)
        self.assertIn("UNKNOWN", text)
        self.assertIn("0x42", text)


if __name__ == "__main__":
    unittest.main()
