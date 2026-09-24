## Summary

<!-- What changed and why? -->

## Validation

- [ ] `python3 -m py_compile fan_*.py fan-*.py test_*.py`
- [ ] `python3 -m unittest -v` (Linux) and/or `python -m unittest -v` (Windows)
- [ ] `make lint` (ruff plus the packaging checks) or, on Windows, `ruff check .`, `python scripts\check_versions.py`, `python scripts\check_inventories.py`
- [ ] Dashboard changes were checked in `--demo` mode
- [ ] Windows changes: `python fan-gui.py --demo --headless-smoke` and, for packaging, the PyInstaller spec
- [ ] Documentation was updated where behavior changed

## Hardware impact

<!-- Models tested, EC reads/writes affected, safety bounds, and untested paths. Use "None" for non-hardware changes. -->

## Unofficial project acknowledgement

- [ ] I understand this is an unofficial community project with no manufacturer endorsement or support.
