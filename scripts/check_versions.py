#!/usr/bin/env python3
"""Check that release versions are synchronized across packaging specifications."""

from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

CHECKS = {
    "Daemon": (ROOT / "fan_policy.py", r'^APP_VERSION = "([^"]+)"'),
    # Anchored to a top-level key: an unanchored search would validate whichever
    # nested "version" a future field (publishConfig, engines, a tool block)
    # happened to place first.
    "UI package": (ROOT / "ui" / "package.json", r'^  "version":\s*"([^"]+)"'),
    # npm mirrors package.json's version into the lockfile twice - the root and
    # the packages[""] self-entry - and never re-reads package.json to repair
    # either, so a hand bump ships a lock naming the previous release.
    "UI lockfile": (ROOT / "ui" / "package-lock.json", r'^  "version":\s*"([^"]+)"'),
    "UI lockfile self-entry": (
        ROOT / "ui" / "package-lock.json",
        r'"":\s*\{\s*"name":\s*"[^"]+",\s*"version":\s*"([^"]+)"',
    ),
    "PKGBUILD": (ROOT / "packaging" / "PKGBUILD", r"^pkgver=([^\s]+)"),
    "RPM spec": (ROOT / "packaging" / "fan-control.spec", r"^Version:\s*([^\s]+)"),
    "RPM changelog": (
        ROOT / "packaging" / "fan-control.spec",
        r"^%changelog\s*\n\*.*? - ([0-9][0-9.]*)-",
    ),
    "Debian changelog": (ROOT / "packaging" / "debian" / "changelog", r"^fan-control \((?:\d+:)?([^)-]+)"),
    # re.search takes the FIRST <release> element, so this is the newest release
    # only while the file stays newest-first. Appending a new release instead
    # fails the gate loudly (a stale entry cannot equal the new version) rather
    # than silently validating the wrong one.
    "AppStream metainfo": (
        ROOT / "packaging" / "org.community.FanControl.metainfo.xml",
        r'<release\s+version="([^"]+)"',
    ),
    "Windows launcher": (
        ROOT / "packaging" / "windows" / "launcher.rc",
        r"^FILEVERSION\s+([\d,]+)",
    ),
    "Windows launcher product": (
        ROOT / "packaging" / "windows" / "launcher.rc",
        r"^PRODUCTVERSION\s+([\d,]+)",
    ),
    # The numeric keywords above and the strings Explorer displays are separate
    # representations of one version: a bump that edits only the keywords leaves
    # the shell reporting the old release.
    "Launcher file version": (
        ROOT / "packaging" / "windows" / "launcher.rc",
        r'^\s*VALUE\s+"FileVersion",\s+"([\d.]+)"',
    ),
    "Launcher product version": (
        ROOT / "packaging" / "windows" / "launcher.rc",
        r'^\s*VALUE\s+"ProductVersion",\s+"([\d.]+)"',
    ),
    "Windows manifest": (
        ROOT / "packaging" / "windows" / "manifest.xml",
        r'<assemblyIdentity\s+version="([\d.]+)"\s+processorArchitecture',
    ),
    # A manual dispatch pre-fills the tag field from this default, so a stale
    # one publishes assets to the previous release.
    "Release tag default": (
        ROOT / ".github" / "workflows" / "release.yml",
        r"^        default:\s*v([\d.]+)",
    ),
    "Release tag description": (
        ROOT / ".github" / "workflows" / "release.yml",
        r"for example v([\d.]+)",
    ),
    # Copy-paste instructions: a bump that skips them points users at a file the
    # release page no longer has.
    "README AppImage": (ROOT / "README.md", r"fan-control-([\d.]+)-x86_64\.AppImage"),
    "README package version": (ROOT / "README.md", r"Package version ([\d.]+)"),
}


def normalize(version):
    """Release versions may carry a Windows-style fourth component (2.0.1.0)."""
    parts = version.replace(",", ".").split(".")
    if len(parts) == 4 and parts[-1] == "0":
        return ".".join(parts[:3])
    return version


def main():
    versions = {}
    errors = []

    for name, (path, pattern) in CHECKS.items():
        if not path.is_file():
            errors.append(f"Missing file for {name}: {path}")
            continue
        content = path.read_text(encoding="utf-8")
        match = re.search(pattern, content, re.MULTILINE)
        if not match:
            errors.append(f"Could not find version pattern in {name} ({path})")
            continue
        versions[name] = match.group(1).strip()

    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        sys.exit(1)

    distinct = {normalize(value) for value in versions.values()}
    if len(distinct) != 1:
        print("error: version mismatch detected across packaging files:", file=sys.stderr)
        for name, ver in sorted(versions.items()):
            print(f"  {name:26s}: {ver}", file=sys.stderr)
        sys.exit(1)

    version = next(iter(distinct))
    print(f"Versions synchronized at {version}:")
    for name in sorted(versions.keys()):
        print(f"  {name:26s}: {versions[name]}")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
