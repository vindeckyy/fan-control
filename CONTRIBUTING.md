# Contributing

Thank you for helping improve this unofficial Clevo/Tongfang community project.

## Before opening a change

1. Search existing issues and pull requests.
2. Reproduce the behavior with the latest `main` branch.
3. Use `--demo` whenever real EC access is unnecessary.
4. Keep hardware-specific assumptions documented and narrowly scoped.

For bugs, include the laptop model, operating system (Linux distribution and
kernel version, or Windows edition and build), Python version, selected
backend, relevant service logs, selected profile, and exact steps to
reproduce. Remove serial numbers and other personal information from logs.

## Development checks

Linux:

```bash
python3 -m py_compile fan_*.py fan-*.py test_*.py
python3 -m unittest -v
make lint
cd ui && npm ci && npm test && npm run build
```

`make lint` runs `ruff` plus the packaging checks (`check_versions.py` and
`check_inventories.py`); keep them green when a module is added or a version is
bumped.

`ui/dist` is the committed dashboard bundle: any change under `ui/src` must be
followed by `cd ui && npm run build` and the rebuilt files committed with it,
or the shipped dashboard keeps serving the previous build. `make clean` leaves
`ui/dist` alone for that reason.

Windows (PowerShell):

```powershell
python -m unittest -v
ruff check .
python scripts\check_versions.py
python scripts\check_inventories.py
python fan-gui.py --demo --headless-smoke
pyinstaller --clean -y packaging\windows\fan-control-pyinstaller.spec
```

The Windows CI job runs the full test suite, the headless smoke test, and the
PyInstaller build on `windows-latest`.

For dashboard changes, also run:

```bash
python3 fan-gui.py --demo
```

Verify both desktop and ~900px tiled layouts, manual control, automatic
profiles, custom curves, EC-auto release, light/dark themes, history windows,
and the visual curve editor. `--headless-smoke` covers the controller without
opening a window.

## Hardware-facing changes

Never guess unknown EC registers or enable unverified writes. A hardware-facing
pull request must explain:

- the exact models tested;
- whether the operation is read-only or writes state;
- expected register ranges and safety bounds;
- firmware fallback behavior;
- how the change was validated on real hardware.

Keep pull requests focused. Update tests and documentation with behavior
changes, and clearly call out anything that could not be tested physically.

## Releasing

When bumping versions, update `fan_policy.py` (`APP_VERSION` is the reference), `ui/package.json` and `ui/package-lock.json` (npm rewrites neither from the other), `packaging/PKGBUILD`, `packaging/fan-control.spec`, `packaging/debian/changelog`, `packaging/org.community.FanControl.metainfo.xml` (newest release first), `packaging/windows/launcher.rc` (both the numeric `FILEVERSION`/`PRODUCTVERSION` keywords and the `FileVersion`/`ProductVersion` strings Explorer shows), `packaging/windows/manifest.xml`, the `tag` input default in `.github/workflows/release.yml`, and the release filenames in `README.md`, then verify with:

```bash
python3 scripts/check_versions.py
```

By contributing, you confirm that you have the right to submit the work and
agree that it may be distributed with the project under its applicable terms.
