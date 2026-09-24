#!/usr/bin/env python3
"""Check that packaging module inventories match the modules in the repository.

Every runtime module is shipped by at least one explicit list (the Makefile
``install`` rule and the PyInstaller specs), while the AppImage script and the
portable-Windows bundle use globs. An explicit list that drifts is invisible
until an installed build fails on import, so verify both directions: a module
missing from a list, and a list naming a module that does not exist.

The parsers and the comparison are exercised by :func:`self_test` on every run:
a guard whose pattern quietly stops matching would otherwise report success.

Beyond the inventories it also compares built artifacts against the tree, since
those are what a release actually ships: the bundle recipe's copies and the
bundled dashboard must match the working tree, the one-file executables must
carry the current dashboard, ``dist/SHA256SUMS.txt`` must hash what it names, and
no artifact may predate the sources it was frozen from.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

SPECS = (
    ROOT / "packaging" / "windows" / "fan-control-pyinstaller.spec",
    ROOT / "packaging" / "windows" / "fan-control-onefile.spec",
)

# Modules a PyInstaller spec must not carry, with the reason. The Makefile
# installs every module, so only these platform-specific exemptions exist.
SPEC_EXEMPT = {
    "fan_gtk.py": "Linux-only GTK4/WebKitGTK shell; imports gi, which the Windows bundles do not ship",
}

# Paths whose contents must be committed: everything the packages ship, the
# checks read, or the release is built from. A file here that only exists in the
# working tree, or that differs from its commit, is invisible to git archive,
# CI and release builds - while every check here reads the working tree.
TRACKED_PATHS = (
    "fan_*.py",
    "fan-*.py",
    "test_*.py",
    "scripts",
    "packaging",
    "ui/src",
    "ui/dist",
    "LICENSE",
    "Makefile",
    "README.md",
    ".github",
    ".gitattributes",
    "requirements-windows.txt",
    "fan-daemon.service",
    "prepare-ec.sh",
)


def modules():
    """Runtime modules (``fan_*.py``) and entry points (``fan-*.py``)."""
    modules = sorted(p.name for p in ROOT.glob("fan_*.py"))
    entry_points = sorted(p.name for p in ROOT.glob("fan-*.py"))
    return modules, entry_points


def committed_paths(root=ROOT):
    """Paths present in HEAD, or ``None`` when there is no commit to compare with.

    The comparison is deliberately against a *commit*, never the index: an
    index-based answer turns green as soon as a file is staged, which is the
    one state where ``git archive`` still omits it.
    """
    try:
        result = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def uncommitted_sources(root=ROOT):
    """Files under :data:`TRACKED_PATHS` that no commit contains, or ``None``.

    The inventories above are read from the working tree, but ``git archive``
    (the rpm tarball) and anything a release builds from a tag only ever see
    commits: a file that is untracked *or merely staged* ships in none of them,
    and the failure surfaces as an ImportError in the built artifact. Ignored
    files are excluded, and a tree with no repository or no commit (an unpacked
    tarball, a fresh ``git init``) returns ``None`` so the check stays usable.
    """
    try:
        known = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", *TRACKED_PATHS],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    committed = committed_paths(root)
    if committed is None:
        return None
    return {
        name
        for name in (line.strip() for line in known.stdout.splitlines())
        if name and name not in committed
    }


def modified_sources(root=ROOT):
    """Tracked files under :data:`TRACKED_PATHS` that differ from ``HEAD``, or ``None``.

    :func:`uncommitted_sources` only sees files no commit contains. Everything
    else here reads the *working tree*, so an edit that was never committed makes
    these checks certify a tree no tag will build, and the release ships the
    committed version of the very file that was tested. Additions are left to
    :func:`uncommitted_sources` so each file is reported once, with the message
    that fits it.
    """
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "HEAD", "--", *TRACKED_PATHS],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    added = uncommitted_sources(root)
    return {
        name
        for name in (line.strip() for line in result.stdout.splitlines())
        if name and (added is None or name not in added)
    }


def ignored_shipped_paths(root=ROOT):
    """Shipped directories ``.gitignore`` would hide, or ``None`` when unknowable.

    ``--exclude-standard`` above hides ignored files on purpose, so this is the
    other half of the same question: a *shipped* path must never be ignored.
    The committed ``dist/`` rule matches ``ui/dist/``, so in a fresh clone a
    rebuilt content-hashed bundle asset is skipped by ``git add`` and the
    release would ship the previous dashboard.
    """
    root = pathlib.Path(root)
    paths = [name for name in TRACKED_PATHS if (root / name).is_dir()]
    if not paths:
        return None
    try:
        result = subprocess.run(
            # --no-index asks about the *rules*, not the current tracking: a
            # tracked path never matches otherwise, which is how the committed
            # dist/ rule hid ui/dist from this very check.
            ["git", "check-ignore", "--no-index", "--", *paths],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode not in (0, 1):  # 1 simply means "nothing ignored"
        return None
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def release_gate_errors(text):
    """The tarball rule must depend on ``check``: it archives a *tag*.

    ``make dist`` produces the rpm Source0 tarball, and a tag can only contain
    committed files, so a module that exists merely in the working tree ships
    as an ImportError unless the inventory checks run first.
    """
    rule = re.search(r"^dist:(?P<prereq>[^\n]*)", text, re.MULTILINE)
    if rule is None:
        return ["Makefile has no dist rule to gate"]
    if "check" not in rule.group("prereq").split():
        return [
            "the dist rule does not depend on check: it archives a tag, so a module "
            "outside the commit would ship as an ImportError (use `dist: check`)"
        ]
    return []


def _workflow_jobs(text):
    """Map job name to its block. Jobs live under the top-level ``jobs:`` key."""
    jobs = {}
    current = None
    in_jobs = False
    for line in text.splitlines():
        if line.startswith("jobs:"):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        header = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if header:
            current = header.group(1)
            jobs[current] = []
        elif current is not None:
            jobs[current].append(line)
    return {name: "\n".join(body) for name, body in jobs.items()}


def _job_needs(block):
    """A job's ``needs:`` entries, in scalar, flow or block form."""
    lines = block.splitlines()
    for index, line in enumerate(lines):
        header = re.match(r"^    needs:\s*(?P<rest>.*)$", line)
        if header is None:
            continue
        rest = header.group("rest").strip()
        if rest.startswith("["):
            return {name.strip("'\" ") for name in rest.strip("[]").split(",") if name.strip("'\" ")}
        if rest:
            return {rest.strip("'\"")}
        listed = set()
        for follow in lines[index + 1 :]:
            item = re.match(r"^      -\s*(?P<name>\S+)", follow)
            if item is None:
                break
            listed.add(item.group("name").strip("'\""))
        return listed
    return set()


def release_workflow_errors(text):
    """The release workflow must gate publishing on the packaging checks.

    ``publish`` uploads assets for a tag, and a tag push gets no verdict from
    any other workflow, so publishing has to depend on a job that runs the
    checks itself. ``make dist`` is that job's work because it already depends
    on ``check`` (see :func:`release_gate_errors`) and because the tarball it
    archives is the rpm Source0: a tag whose version or packaging inventory has
    drifted then fails instead of publishing, and the tarball ships with the
    release instead of having to be reproduced by hand.
    """
    jobs = _workflow_jobs(text)
    errors = []
    verify = jobs.get("verify")
    if verify is None:
        errors.append("the release workflow has no verify job to gate publishing")
    elif "make dist" not in verify:
        errors.append(
            "the release workflow's verify job does not run make dist, so nothing runs "
            "check_versions.py or check_inventories.py before publishing"
        )
    publish = jobs.get("publish")
    if publish is None:
        errors.append("the release workflow has no publish job")
    elif verify is not None and "verify" not in _job_needs(publish):
        errors.append(
            "the release workflow's publish job does not depend on verify, so a tag with "
            "drifted packaging would publish assets anyway (add needs: verify)"
        )
    return errors


def makefile_inventory(text):
    """The ``install -m644 ... $(LIBDIR)/`` list plus the whole install recipe."""
    listing = re.search(
        r"^\s*install -m644 (?P<files>[^\n]*?)\s*\$\(LIBDIR\)/\s*$", text, re.MULTILINE
    )
    listed = (
        {token for token in listing.group("files").split() if token.endswith(".py")}
        if listing
        else None
    )
    # Anchor on end-of-input as well as the next rule: `install` may be the last
    # target in the file, and a bare (?=^\S) then never matches, silently
    # reporting an empty recipe.
    recipe = re.search(r"^install:.*?(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL)
    return listed, (recipe.group(0) if recipe else "")


def portable_bundle_globs(text):
    """``copy /y "<glob>"`` patterns the portable Windows bundler ships."""
    return re.findall(r'^copy /y "([^"]+\.py)"', text, re.MULTILINE | re.IGNORECASE)


def portable_bundle_errors(text, module_names, entry_points, test_names):
    """The portable bundle's copy globs must ship the app and nothing else.

    The bundler is a .bat with no explicit inventory, but a glob only stays
    self-maintaining while it stays narrow: a bare ``*.py`` ships the test
    suite, and a glob that misses a module ships a bundle that fails on import.
    """
    globs = portable_bundle_globs(text)
    if not globs:
        return ["portable bundle: no 'copy /y \"<glob>.py\"' lines found"]
    errors = [
        f"portable bundle does not ship {name}"
        for name in [*module_names, *entry_points]
        if not any(fnmatch.fnmatch(name, pattern) for pattern in globs)
    ]
    errors.extend(
        f"portable bundle ships test file {name}"
        for name in test_names
        if any(fnmatch.fnmatch(name, pattern) for pattern in globs)
    )
    return errors


def spec_inventory(text):
    """Quoted ``fan_*`` module names referenced by a PyInstaller spec."""
    return set(re.findall(r"['\"](fan_[a-z_]+)['\"]", text))


def spec_entry_points(text):
    """Quoted ``fan-*.py`` entry scripts a PyInstaller spec builds.

    The module pattern above cannot match a hyphenated entry script, so a spec
    that silently stops building ``fan-gui.py`` would otherwise stay green.
    """
    return set(re.findall(r"['\"](fan-[a-z-]+\.py)['\"]", text))


def inventory_errors(module_names, entry_points, *, listed, recipe, spec_names, spec_entries):
    """Compare the repository modules with the packaging inventories.

    ``listed`` is the Makefile ``$(LIBDIR)`` list (``None`` when that rule is
    absent); ``spec_names`` and ``spec_entries`` map a spec filename to the
    modules and entry scripts it references.
    """
    errors = []
    if listed is None:
        errors.append("Makefile: could not find the 'install -m644 ... $(LIBDIR)/' rule")
    else:
        errors.extend(
            f"Makefile install list is missing runtime module: {name}"
            for name in module_names
            if name not in listed
        )
        errors.extend(
            f"Makefile install list names a module that does not exist: {name}"
            for name in sorted(listed - set(module_names))
        )

    if not recipe:
        errors.append("Makefile: could not find the 'install:' recipe")
    else:
        errors.extend(
            f"Makefile install rule does not install entry point: {name}"
            for name in entry_points
            if name not in recipe
        )

    known = {name[:-3] for name in module_names}
    for spec, names in spec_names.items():
        errors.extend(
            f"{spec} is missing runtime module: {name}"
            for name in module_names
            if name not in SPEC_EXEMPT and name[:-3] not in names
        )
        errors.extend(
            f"{spec} names a module that does not exist: {name}.py"
            for name in sorted(names - known)
        )
        errors.extend(
            f"{spec} does not build entry point: {name}"
            for name in entry_points
            if name not in spec_entries.get(spec, set())
        )
    return errors


def shipped_files(recipe):
    """Repo files the install rule copies into the package (not its targets)."""
    names = set()
    for token in recipe.split():
        if token.startswith("-") or "$(" in token:
            continue
        if (ROOT / token).is_file():
            names.add(token)
    return sorted(names)


def sed_sources(recipe):
    """Files the install rule pipes through ``sed``, with the expressions used.

    Only these files are rewritten on install; everything else the recipe ships
    arrives verbatim, so applying another file's expressions to them would hide
    a hardcoded path behind an unrelated sed.
    """
    sources = {}
    for line in recipe.splitlines():
        if "sed " not in line:
            continue
        expressions = re.findall(r"s\|([^|]+)\|([^|]+)\|", line)
        if not expressions:
            continue
        for token in line.split():
            if token.startswith("-") or "$(" in token:
                continue
            if (ROOT / token).is_file():
                sources.setdefault(token, []).extend(expressions)
                break
    return sources


def prefix_errors(recipe, files, prefix="/usr"):
    """Every /usr/local path in a shipped file must be rewritten for the prefix.

    The recipe's own ``sed`` expressions are applied to the files it actually
    pipes through ``sed``; a path left behind names a location the package does
    not use (the polkit action's ``exec.path``, a unit's ``ExecStartPre``),
    which silently breaks the installed package - every packager installs with
    ``PREFIX=/usr`` while the recipe defaults to ``/usr/local``.

    A path the file also lists under the packaged prefix is a deliberate probe
    rather than a hard path: fan-daemon.py, fan-gui.py, fan-ctl.py and
    fan_gtk.py each search /usr/local *and* /usr so a non-default prefix still
    works, and rewriting them would break exactly that. Keep this rule - an
    allowlist of those files would have to grow with every new probe.
    """
    rewritten = {
        name: [
            (pattern, replacement.replace("$(PREFIX)", prefix))
            for pattern, replacement in expressions
        ]
        for name, expressions in sed_sources(recipe).items()
    }
    errors = []
    for name in files:
        text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
        for pattern, replacement in rewritten.get(name, ()):
            text = text.replace(pattern, replacement)
        for path in sorted(set(re.findall(r"/usr/local/[^\s\"<>']*", text))):
            if path.replace("/usr/local/", prefix + "/", 1) in text:
                continue
            errors.append(
                f"install rule leaves {path} in {name}; add a sed expression for it "
                f"or point the file at {prefix}"
            )
    return errors


def rpm_macros(text):
    """Expand the standard rpm macros this spec names, as packagers do.

    Kept to the macros the spec actually uses: an unknown macro stays in the
    expanded string, which the checks then report instead of comparing a
    silently wrong path.
    """
    table = {
        "%{name}": "fan-control",
        "%{_prefix}": "/usr",
        "%{_bindir}": "/usr/bin",
        "%{_datadir}": "/usr/share",
        "%{_unitdir}": "/usr/lib/systemd/system",
    }
    for macro, value in table.items():
        text = text.replace(macro, value)
    return text


def expand_variables(text, table):
    """Replace ``$(NAME)`` references with ``table`` values, leaving unknowns.

    An unresolved reference stays literal, so a destination built from a
    variable the parser could not resolve is filtered out rather than compared
    as a wrong path.
    """
    return re.sub(r"\$\((\w+)\)", lambda m: table.get(m.group(1), m.group(0)), text)


def makefile_destinations(text, overrides=None):
    """Absolute paths the install recipe writes, with ``PREFIX=/usr``.

    ``overrides`` are the ``VAR=value`` arguments the spec passes to
    ``%make_install`` (see ``spec_install_overrides``): they replace the
    Makefile defaults, which is what makes the packaged layout differ from a
    source install.

    Every packager installs with ``PREFIX=/usr`` (see ``prefix_errors``), so
    that is the expansion used here. Directories are skipped: the recipe's
    ``install -d`` lines create them, and rpm's ``check-files`` compares only
    ``find -type f -o -type l``. Tokens on a line that removes a file are
    skipped too - the recipe stages the unit inside ``$(LIBDIR)`` and deletes
    it again, and ``.tmp`` files are removed in place, so neither is shipped.
    """
    variables = {"PREFIX": "/usr", "DESTDIR": ""}
    variables.update(overrides or {})
    for name, value in re.findall(r"^([A-Z][A-Z_]*)[ \t]*[?:]?=[ \t]*(.*)$", text, re.MULTILINE):
        variables.setdefault(name, value.strip())
    # Resolve to a fixed point rather than a fixed number of passes: a variable
    # may reference one that is assigned later in the file, and expanding in
    # file order would leave that $(VAR) literal. The bound only guards against
    # a self-referential assignment (which make itself rejects).
    for _ in range(len(variables) + 1):
        resolved = {
            name: expand_variables(value, variables) for name, value in variables.items()
        }
        if resolved == variables:
            break
        variables = resolved
    _, recipe = makefile_inventory(text)
    destinations = set()
    for line in recipe.splitlines():
        stripped = line.strip()
        if (
            stripped.startswith(("#", "rm ", "install -d"))
        ):
            continue
        for token in line.split():
            expanded = expand_variables(token, variables)
            if not expanded.startswith("/") or "$(" in expanded or expanded.endswith(".tmp"):
                continue
            destinations.add(expanded.rstrip("/") or "/")
    return destinations


def spec_install_overrides(spec_text):
    """``VAR=value`` arguments the spec passes to ``%make_install``.

    The spec overrides Makefile defaults on purpose (``UNITDIR`` would
    otherwise be ``/etc/systemd/system``, which packages must not write), so
    modelling them here is what keeps the ownership check following the
    packaged layout - and removing an override re-flags the unpackaged path.
    """
    line = next(
        (
            entry
            for entry in spec_text.splitlines()
            if entry.strip().startswith("%make_install")
        ),
        "",
    )
    overrides = {}
    for token in line.split()[1:]:
        name, separator, value = token.partition("=")
        if not separator:
            continue
        overrides[name] = rpm_macros(value.replace("%{buildroot}", "")).strip()
    return overrides


def rpm_inventory_errors(spec_text, destinations, root=ROOT):
    """Every rpm ``%files`` entry and install destination must agree.

    rpm's ``check-files`` compares the build root's *files* against the
    manifest ("not counting directories", ``find -type f -o -type l``), so a
    written file no entry owns and an entry no rule writes are both fatal
    while an unowned directory is not. Relative ``%license``/``%doc`` entries
    name source files rpm copies in, so they must exist in the repository.
    """
    errors = []
    if "%files" not in spec_text or "%changelog" not in spec_text:
        return ["spec has no %files/%changelog section to check"]
    block = spec_text.split("%files", 1)[1].split("%changelog", 1)[0]
    entries = [line.strip() for line in block.splitlines() if line.strip()]

    for entry in entries:
        if entry.startswith(("%license", "%doc")):
            for name in entry.split()[1:]:
                if not (root / name).is_file():
                    errors.append(
                        f"spec '{entry}' names a file that does not exist: {name}"
                    )

    absolute = {
        rpm_macros(entry) for entry in entries if not entry.startswith(("%license", "%doc"))
    }
    for path in sorted(absolute):
        if "$" in path or "%" in path:
            errors.append(f"spec %files entry uses an unexpanded macro: {path}")
    absolute = {path for path in absolute if "$" not in path and "%" not in path}

    for destination in sorted(destinations):
        if not any(
            destination == entry or destination.startswith(entry + "/") for entry in absolute
        ):
            errors.append(
                f"install recipe writes {destination}, which no %files entry owns"
            )
    for entry in sorted(absolute):
        if not any(
            destination == entry
            or destination.startswith(entry + "/")
            or entry.startswith(destination + "/")
            for destination in destinations
        ):
            errors.append(f"%files lists {entry}, which the install recipe does not write")
    return errors


#: Where the project states its licence, and how to read the id back out. A
#: packager trusts these fields, so one of them drifting from LICENSE ships
#: terms the users of that package never get to see.
LICENSE_DECLARATIONS = (
    ("packaging/fan-control.spec", r"^License:\s*(\S+)"),
    ("packaging/PKGBUILD", r"^license=\(([^)]*)\)"),
    (
        "packaging/org.community.FanControl.metainfo.xml",
        r"<project_license>([^<]+)</project_license>",
    ),
    ("packaging/debian/copyright", r"^License:\s*(\S+)"),
)

#: Build paths that hand a user a copy of the software, each with a substring
#: marking the line that stages a file. None of these has another mechanism to
#: carry the licence (the rpm's ``%license``, the debian copyright file and the
#: PKGBUILD's own install line are the exceptions, and are not listed here), so
#: MIT's notice has to be staged by the build itself.
LICENSE_CONVEYANCE = (
    ("packaging/linux/build-appimage.sh", "install"),
    ("packaging/windows/fan-control-onefile.spec", "join("),
    ("packaging/windows/fan-control-pyinstaller.spec", "join("),
    ("scripts/package-portable-windows.bat", "copy "),
    (".github/workflows/release.yml", "cp "),
)


def license_errors(root=ROOT):
    """Every artifact must state the licence the LICENSE file actually grants.

    Two failures are silent until a packager acts on them: a declaration that
    contradicts the file (a swapped LICENSE, a manifest copied from elsewhere)
    and a bundle that conveys the software without the notice.
    """
    root = pathlib.Path(root)
    errors = []
    license_file = root / "LICENSE"
    if not license_file.is_file():
        return ["LICENSE is missing: no artifact can state the terms it ships under"]
    heading = license_file.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()

    for name, pattern in LICENSE_DECLARATIONS:
        path = root / name
        if not path.is_file():
            errors.append(f"missing licence declaration file: {name}")
            continue
        match = re.search(pattern, path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
        if not match:
            errors.append(f"{name} declares no licence")
            continue
        for ident in match.group(1).replace(",", " ").split():
            ident = ident.strip("'\"")
            if ident and ident.lower() not in heading.lower():
                errors.append(f"{name} declares {ident!r} but LICENSE reads {heading!r}")

    for name, verb in LICENSE_CONVEYANCE:
        path = root / name
        if not path.is_file():
            errors.append(f"missing packaging path: {name}")
            continue
        # Comments are dropped first: a note naming LICENSE does not ship it,
        # and ``REM``/``::`` cover the batch file while ``#`` covers the rest.
        staged = [
            line
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if not line.strip().startswith(("#", "REM ", "rem ", "::"))
        ]
        if not any("LICENSE" in line and verb in line for line in staged):
            errors.append(
                f"{name} stages the software without staging LICENSE: the copy it "
                f"produces ships the code without the notice it is granted under"
            )
    return errors


#: The directory ``build-exe.bat`` stages the frozen onedir bundle into.
BUNDLE_DIR = "dist/fan-control-windows"


def bundle_copies(text):
    """``copy /y "<source>" "<bundle>\\"`` pairs in the Windows builder.

    The onedir bundle is assembled by copying files out of the tree, so the list
    of files to compare comes from the recipe's own copy lines rather than a
    hand-picked set: a file added there is checked without touching this module.
    Copy lines aimed at another directory belong to a different artifact (the
    embeddable-Python bundle ships its own list).
    """
    pairs = []
    for source, target in re.findall(
        r'^\s*copy /y "([^"]+)" "([^"]+)"', text, re.MULTILINE | re.IGNORECASE
    ):
        source = source.replace("\\", "/")
        if target.replace("\\", "/").rstrip("/").lower() == BUNDLE_DIR:
            pairs.append((source, source.rsplit("/", 1)[-1]))
    return tuple(pairs)


def _archive_member(names, prefix, rel):
    """The archive member holding bundle-relative path ``rel``, if any.

    The bundle's own layout nests everything under ``fan-control-windows/``, but
    an archive zipped from inside that folder carries no prefix; both are the
    same artifact.
    """
    for candidate in (prefix + rel, rel):
        if candidate in names:
            return candidate
    return None


def bundle_errors(root=ROOT, copies=None):
    """Copies inside a built Windows bundle must still match the working tree.

    ``build-exe.bat`` copies the service installer, the icon and the licence next
    to the executables, and the dashboard lands in ``_internal/ui/dist``; the
    release zip carries those same copies. They are what users actually run, so a
    copy that lags the tree ships an old script under a fresh version number -
    which is how a fixed EC sentinel guard reached a release zip that still held
    the dead one. Only the *copied* files can be compared, since the executables
    are build outputs, and the whole check is skipped when nothing has been
    built, which is the case in CI.
    """
    dist = root / "dist"
    bundles = sorted(p for p in dist.glob("*") if p.is_dir())
    archives = sorted(dist.glob("fan-control-windows*.zip"))
    # Nothing built here: CI checks out a tree with no dist/ at all, and
    # `make dist` writes only the sdist tarball beside it, so both stay a clean
    # skip. A lone archive is still checked: deleting the bundle folder after
    # zipping it is a state a release can be assembled from, and the members are
    # the only thing left to compare against the tree.
    if not bundles and not archives:
        return []
    if copies is None:
        recipe = root / "scripts" / "build-exe.bat"
        copies = bundle_copies(recipe.read_text(encoding="utf-8", errors="replace")) if recipe.is_file() else ()
    errors = []
    dashboard = root / "ui" / "dist"
    for bundle in bundles:
        for source, name in copies:
            origin = root / source
            copy = bundle / name
            if not origin.is_file():
                continue
            if not copy.is_file():
                # Stale is not the only failure: a bundle that never received the
                # file ships without it, and a comparison that needs both sides to
                # exist would call that a pass.
                errors.append(
                    f"{copy.relative_to(root)} is missing from the bundle "
                    f"(re-run: scripts/build-exe.bat)"
                )
            elif copy.read_bytes() != origin.read_bytes():
                errors.append(
                    f"{copy.relative_to(root)} differs from {source}: the bundle was copied "
                    f"before the current file (re-run: scripts/build-exe.bat)"
                )
        # The dashboard sits at ui/dist in the portable bundle and under _internal
        # in the one-directory bundle PyInstaller writes.
        for copied in sorted(bundle.glob("ui/dist")) + sorted(bundle.glob("_internal/ui/dist")):
            if not dashboard.is_dir() or not copied.is_dir():
                continue
            for page in sorted(dashboard.rglob("*")):
                if not page.is_file():
                    continue
                twin = copied / page.relative_to(dashboard)
                if not twin.is_file() or twin.read_bytes() != page.read_bytes():
                    errors.append(
                        f"{copied.relative_to(root)}/{page.relative_to(dashboard)} differs from "
                        f"ui/dist/{page.relative_to(dashboard)}: the bundled dashboard is stale "
                        f"(re-run: scripts/build-exe.bat)"
                    )
                    break
    by_name = {name: source for source, name in copies}
    prefix = "fan-control-windows/"
    for archive in archives:
        matched = 0
        try:
            zf = zipfile.ZipFile(archive)
        except (zipfile.BadZipFile, OSError) as exc:
            # A truncated or half-written archive is exactly the state a release
            # can be assembled from, so name it rather than dying in a traceback.
            errors.append(
                f"{archive.relative_to(root)} is not a readable zip ({exc}): "
                f"rebuild it from dist/fan-control-windows"
            )
            continue
        with zf:
            names = set(zf.namelist())
            for member in sorted(names):
                # Only exact top-level paths count: the bundle vendors its own
                # LICENSE copies under _internal, and those are not the shipped one.
                name = member[len(prefix):] if member.startswith(prefix) else member
                if name not in by_name:
                    continue
                matched += 1
                origin = root / by_name[name]
                if origin.is_file() and zf.read(member) != origin.read_bytes():
                    errors.append(
                        f"{archive.relative_to(root)} member {member} differs from "
                        f"{by_name[name]}: the archive was built before the current file "
                        f"(rebuild the zip from dist/fan-control-windows, then SHA256SUMS.txt)"
                    )
            for source, name in copies:
                if (root / source).is_file() and _archive_member(names, prefix, name) is None:
                    errors.append(
                        f"{archive.relative_to(root)} carries no {name}: the archive was built "
                        f"before the bundle copy (rebuild the zip from dist/fan-control-windows, "
                        f"then SHA256SUMS.txt)"
                    )
            # Iterating the tree rather than the members also catches a page the
            # archive never carried. A zip built before a ui/dist refresh ships the
            # previous dashboard, which is the drift the committed dist/ ignore rule
            # already caused once.
            if dashboard.is_dir():
                for page in sorted(dashboard.rglob("*")):
                    if not page.is_file():
                        continue
                    rel = page.relative_to(dashboard).as_posix()
                    member = _archive_member(
                        names, prefix, f"_internal/ui/dist/{rel}"
                    ) or _archive_member(names, prefix, f"ui/dist/{rel}")
                    if member is None:
                        errors.append(
                            f"{archive.relative_to(root)} carries no dashboard page {rel}: the "
                            f"archive was built before the current ui/dist (rebuild the zip from "
                            f"dist/fan-control-windows, then SHA256SUMS.txt)"
                        )
                        continue
                    matched += 1
                    if zf.read(member) != page.read_bytes():
                        errors.append(
                            f"{archive.relative_to(root)} member {member} differs from "
                            f"ui/dist/{rel}: the bundled dashboard is stale (rebuild the zip from "
                            f"dist/fan-control-windows, then SHA256SUMS.txt)"
                        )
        if not matched:
            errors.append(
                f"{archive.relative_to(root)} carries none of the files the bundle copies "
                f"({', '.join(sorted(by_name)) or 'none known'}): its layout changed, so "
                f"this check covers nothing"
            )
    return errors


#: One-file spec: ``<var> = analysis('<script>', <datas>, ...)`` per entry point.
ONEFILE_ANALYSIS = re.compile(r"^\s*(\w+)\s*=\s*analysis\('([^']+)',\s*([^,]+),", re.MULTILINE)
#: One-file spec: ``EXE(<pyz>, <var>.scripts, ..., name='<exe>')`` per executable.
ONEFILE_EXE = re.compile(r"EXE\(\s*[^,]+,\s*(\w+)\.scripts,(.*?)name='([^']+)'", re.DOTALL)


def onefile_exes(text):
    """``(exe, script, embeds_data)`` per executable in a PyInstaller spec.

    Which entry points embed their data files comes from the spec itself: the
    dashboard is attached to one analysis, and the CLI and daemon are built with
    an empty data list on purpose. An ``exclude_binaries`` executable is skipped
    -- that is the one-directory layout, whose data files land beside the exe and
    are compared on disk instead.
    """
    analyses = {
        var: (script, datas.strip())
        for var, script, datas in ONEFILE_ANALYSIS.findall(text)
    }
    found = []
    for var, body, name in ONEFILE_EXE.findall(text):
        if "exclude_binaries=True" in body:
            continue
        script, datas = analyses.get(var, ("?", "[]"))
        found.append((f"{name}.exe", script, datas != "[]"))
    return tuple(found)


def onefile_errors(root=ROOT, spec_text=None):
    """A one-file exe must carry the *current* dashboard, not just the folder.

    The exe is the artifact most users download, and its dashboard lives inside
    the archive rather than in a directory, so the folder and zip comparisons
    above cannot see it: an exe built before a ``ui/dist`` refresh keeps the
    superseded content-hashed asset and ships the previous dashboard. PyInstaller
    stores member names verbatim in the archive's table of contents (with the
    host's separator), so the check reads the bytes and needs no build tool; it
    skips cleanly when nothing has been built.
    """
    dist = root / "dist"
    dashboard = root / "ui" / "dist"
    if spec_text is None:
        spec = root / "packaging" / "windows" / "fan-control-onefile.spec"
        if not spec.is_file():
            return []
        spec_text = spec.read_text(encoding="utf-8", errors="replace")
    wanted = onefile_exes(spec_text)
    if not wanted or not dashboard.is_dir():
        return []
    pages = sorted(
        p.relative_to(dashboard).as_posix() for p in dashboard.rglob("*") if p.is_file()
    )

    def needles(page):
        """Archive member names carry the host's separator, so match both."""
        windows = page.replace("/", "\\")
        return (f"ui/dist/{page}".encode(), f"ui\\dist\\{windows}".encode())

    errors = []
    for exe_name, script, embeds in wanted:
        exe = dist / exe_name
        if not exe.is_file():
            continue
        raw = exe.read_bytes()
        if not embeds:
            # The spec builds this entry point without data files on purpose, so
            # a dashboard name inside it means the split silently changed.
            if any(needle in raw for page in pages for needle in needles(page)):
                errors.append(
                    f"{exe.relative_to(root)} carries the dashboard although {script} is "
                    f"built without data files: the one-file spec's datas changed"
                )
            continue
        missing = [page for page in pages if not any(needle in raw for needle in needles(page))]
        if missing:
            errors.append(
                f"{exe.relative_to(root)} was built before the current ui/dist (missing "
                f"{', '.join(missing[:3])}): rebuild it with "
                f"packaging/windows/fan-control-onefile.spec"
            )
    return errors


def checksum_errors(root=ROOT):
    """``dist/SHA256SUMS.txt`` must describe the files it names.

    The manifest is the one dist artifact that goes stale silently: it names
    files instead of containing them, so rebuilding an archive leaves it holding
    the previous digest and every download that verifies against it fails. It is
    hashed with :mod:`hashlib` because ``sha256sum -c`` is unreliable in some
    environments, and the check is skipped when no manifest has been written,
    which is the case in CI.
    """
    manifest = root / "dist" / "SHA256SUMS.txt"
    if not manifest.is_file():
        return []
    lines = manifest.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        return ["dist/SHA256SUMS.txt is empty: it should name every file in dist/"]
    errors = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        target = root / "dist" / name
        if not separator or not name or not target.is_file():
            errors.append(
                f"dist/SHA256SUMS.txt line {number} names {name!r}, which is not in dist/"
            )
            continue
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != digest:
            errors.append(
                f"dist/SHA256SUMS.txt line {number} records {digest[:16]} for {name}, but "
                f"the file hashes to {actual[:16]} (regenerate it after rebuilding)"
            )
    return errors


def build_staleness_errors(root=ROOT):
    """A built executable must be newer than the sources it was frozen from.

    The other build checks compare *copied* files - the bundle recipe's three
    copies and ``ui/dist`` - which cannot see the frozen Python: a rebuild that
    never happened leaves a daemon running last week's logic while every copied
    file still matches, and a re-zip that never happened leaves the previous
    archive beside a fresh bundle. A build always happens after the inputs it
    consumes, so an input last written *after* an artifact means that artifact
    predates the tree - the remedy is to rebuild it. A source rewritten with
    identical bytes (a restore, a ``git checkout``) trips it too, and rebuilding
    is the same answer, so the check errs toward the cheap remedy. Skipped when
    nothing has been built, which is the case in CI.
    """
    dist = root / "dist"
    artifacts = sorted(
        [p for p in dist.glob("*.exe")]
        + [p for p in dist.glob("fan-control-windows*.zip")]
        + [p for p in dist.glob("*/*.exe")]
    )
    if not artifacts:
        return []
    inputs = sorted(
        p for p in [
            *root.glob("fan_*.py"),
            *root.glob("fan-*.py"),
            *(root / "packaging" / "windows").glob("*.spec"),
            *(root / "ui" / "dist").rglob("*"),
        ]
        if p.is_file()
    )
    if not inputs:
        return []
    newest = max(inputs, key=lambda p: p.stat().st_mtime)
    deadline = newest.stat().st_mtime
    return [
        f"dist/{artifact.relative_to(dist)} predates {newest.relative_to(root)}, which was "
        f"last written after it: rebuild the exes and re-zip (scripts/build-exe.bat plus "
        f"packaging/windows/fan-control-onefile.spec)"
        for artifact in artifacts
        if artifact.stat().st_mtime < deadline
    ]


def self_test():
    """Exercise the parsers and the comparison with fixtures.

    Returns ``(checks, failures)``: a drifted Makefile format or an edited spec
    must still produce an error rather than a clean report.
    """
    failures = []
    checks = 0

    def check(label, condition):
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(label)

    listed, recipe = makefile_inventory(
        "install: build\n"
        "\tinstall -m644 fan_backend.py fan_daemon.py $(LIBDIR)/\n"
        "\tinstall -m644 fan-daemon.service $(UNITDIR)/\n"
        "\n"
        "uninstall:\n"
        "\trm -f $(BINDIR)/fan-daemon\n"
    )
    check("Makefile list keeps only .py tokens", listed == {"fan_backend.py", "fan_daemon.py"})
    check("Makefile recipe covers the whole rule", "fan-daemon.service" in recipe)
    check(
        "absent Makefile list rule parses as None",
        makefile_inventory("all:\n\ttrue\n")[0] is None,
    )
    check(
        "spec inventory parses quoted module names",
        spec_inventory("hiddenimports = ['fan_backend', 'fan_daemon']\n")
        == {"fan_backend", "fan_daemon"},
    )
    check(
        "module pattern cannot see hyphenated entry scripts",
        spec_inventory("Analysis(['fan-gui.py'], hiddenimports=['fan_backend'])\n") == {"fan_backend"},
    )
    check(
        "spec entry points parse quoted entry scripts",
        spec_entry_points("Analysis([os.path.join(ROOT_DIR, 'fan-gui.py')])\n") == {"fan-gui.py"},
    )

    clean = inventory_errors(
        ["fan_backend.py", "fan_gtk.py"],
        ["fan-daemon.py"],
        listed={"fan_backend.py", "fan_gtk.py"},
        recipe="install: build\n\tinstall -m644 fan-daemon.py $(BINDIR)/\n",
        spec_names={"clean.spec": {"fan_backend", "fan_gtk"}},
        spec_entries={"clean.spec": {"fan-daemon.py"}},
    )
    check("matching inventories report no errors", not clean)

    mutated = inventory_errors(
        ["fan_backend.py", "fan_gtk.py", "fan_new.py"],
        ["fan-daemon.py"],
        listed={"fan_backend.py", "fan_ghost.py"},
        recipe="install: build\n\ttrue\n",
        spec_names={"mutated.spec": {"fan_backend", "fan_ghost"}},
        spec_entries={"mutated.spec": set()},
    )
    check(
        "module missing from the Makefile list is reported",
        any("Makefile install list is missing runtime module: fan_gtk.py" in e for e in mutated),
    )
    check(
        "Makefile list naming an unknown module is reported",
        any(
            "Makefile install list names a module that does not exist: fan_ghost.py" in e
            for e in mutated
        ),
    )
    check(
        "uninstalled entry point is reported",
        any("does not install entry point: fan-daemon.py" in e for e in mutated),
    )
    check(
        "spec missing a runtime module is reported",
        any("mutated.spec is missing runtime module: fan_new.py" in e for e in mutated),
    )
    check(
        "exempted module is not required in a spec",
        not any("mutated.spec is missing runtime module: fan_gtk.py" in e for e in mutated),
    )
    check(
        "spec naming an unknown module is reported",
        any("mutated.spec names a module that does not exist: fan_ghost.py" in e for e in mutated),
    )
    check(
        "spec that stopped building an entry point is reported",
        any("mutated.spec does not build entry point: fan-daemon.py" in e for e in mutated),
    )
    check(
        "unparsable Makefile list is reported",
        any(
            "could not find the 'install -m644" in e
            for e in inventory_errors(
                ["fan_backend.py"],
                ["fan-daemon.py"],
                listed=None,
                recipe="install: build\n\ttrue\n",
                spec_names={"clean.spec": {"fan_backend"}},
                spec_entries={"clean.spec": {"fan-daemon.py"}},
            )
        ),
    )

    check(
        "install recipe at the end of the file still parses",
        makefile_inventory("install: build\n\ttrue\n")[1] != "",
    )
    # A variable may be assigned after the one that references it; resolution
    # runs to a fixed point, so file order does not matter.
    check(
        "destinations resolve a variable assigned after its referent",
        makefile_destinations(
            "OUTER = $(INNER)/x\n"
            "INNER = $(BASE)/y\n"
            "BASE = /opt/base\n"
            "install: build\n"
            "\tinstall -m644 fan_backend.py $(OUTER)/z\n"
        )
        == {"/opt/base/y/x/z"},
    )
    check(
        "overrides passed by the spec beat the Makefile default",
        makefile_destinations(
            "PREFIX ?= /usr/local\n"
            "BINDIR = $(DESTDIR)$(PREFIX)/bin\n"
            "install: build\n"
            "\tinstall -m755 fan-daemon.py $(BINDIR)/fan-daemon\n",
            overrides={"PREFIX": "/usr"},
        )
        == {"/usr/bin/fan-daemon"},
    )

    check(
        "portable bundle globs must cover every module and entry point",
        any(
            "portable bundle does not ship fan-ctl.py" in e
            for e in portable_bundle_errors(
                'copy /y "fan_*.py" dest\\\n', ["fan-ctl.py"], [], []
            )
        ),
    )
    check(
        "portable bundle must not ship the test suite",
        any(
            "portable bundle ships test file test_fan_control.py" in e
            for e in portable_bundle_errors(
                'copy /y "*.py" dest\\\n',
                ["fan_backend.py"],
                [],
                ["test_fan_control.py"],
            )
        ),
    )
    check(
        "a narrow portable bundle reports no errors",
        not portable_bundle_errors(
            'copy /y "fan_*.py" dest\\\ncopy /y "fan-*.py" dest\\\n',
            ["fan_backend.py"],
            ["fan-daemon.py"],
            ["test_fan_control.py"],
        ),
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "shipped.service").write_text(
            "ExecStartPre=/usr/local/lib/fan-control/prepare-ec.sh\n"
            "ExecStart=/usr/local/bin/fan-daemon\n", encoding="utf-8")
        (root / "shipped.policy").write_text(
            '<annotate key="exec.path">/usr/local/bin/fan-gui</annotate>\n', encoding="utf-8")
        (root / "searching.py").write_text(
            'CANDIDATES = ["/usr/local/share/fan-control/ui", "/usr/share/fan-control/ui"]\n',
            encoding="utf-8")
        (root / "verbatim.py").write_text(
            'LIB = "/usr/local/lib/fan-control"\n', encoding="utf-8")
        original = globals()["ROOT"]
        globals()["ROOT"] = root
        try:
            recipe = (
                "install: build\n"
                "\tinstall -Dm644 shipped.service $(UNITDIR)/shipped.service\n"
                "\tsed -e 's|/usr/local/bin/fan-daemon|$(PREFIX)/bin/fan-daemon|' "
                "shipped.service > out\n"
                "\tinstall -Dm644 shipped.policy $(POLICYDIR)/shipped.policy\n"
                "\tinstall -m644 searching.py verbatim.py $(LIBDIR)/\n"
            )
            files = shipped_files(recipe)
            check(
                "shipped files exclude install targets",
                files == ["searching.py", "shipped.policy", "shipped.service", "verbatim.py"],
            )
            check(
                "only files piped through sed are rewritten",
                sorted(sed_sources(recipe)) == ["shipped.service"],
            )
            check(
                "another file's sed does not mask a verbatim path",
                any("/usr/local/lib/fan-control" in e
                    for e in prefix_errors(recipe, ["verbatim.py"])),
            )
            check(
                "unrewritten path in a shipped file is reported",
                any("/usr/local/bin/fan-gui" in e
                    for e in prefix_errors(recipe, ["shipped.policy"])),
            )
            check(
                "rewritten unit is accepted",
                prefix_errors(
                    recipe + "\tsed -e 's|/usr/local/lib/fan-control|$(PREFIX)/lib/fan-control|'"
                    " shipped.service > out\n",
                    ["shipped.service"],
                )
                == [],
            )
            check(
                "path that also names the packaged prefix is accepted",
                prefix_errors(recipe, ["searching.py"]) == [],
            )
        finally:
            globals()["ROOT"] = original
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
        (root / "README.md").write_text("# fan-control\n", encoding="utf-8")
        clean_spec = (
            "%install\n%make_install PREFIX=/usr UNITDIR=%{buildroot}%{_unitdir}\n\n"
            "%files\n%license LICENSE\n%doc README.md\n"
            "/usr/bin/fan-daemon\n/usr/lib/fan-control\n\n"
            "%changelog\n* Thu Jan 01 2026 x - 1\n"
        )
        clean_destinations = {"/usr/bin/fan-daemon", "/usr/lib/fan-control/fan_backend.py"}
        check(
            "matching rpm %files and destinations report no errors",
            rpm_inventory_errors(clean_spec, clean_destinations, root=root) == [],
        )
        check(
            "spec %license naming a missing file is reported",
            any(
                "names a file that does not exist: COPYING" in e
                for e in rpm_inventory_errors(
                    clean_spec.replace("%license LICENSE", "%license COPYING"), clean_destinations,
                    root=root,
                )
            ),
        )
        check(
            "destination no %files entry owns is reported",
            any(
                "which no %files entry owns" in e
                for e in rpm_inventory_errors(
                    clean_spec,
                    clean_destinations | {"/usr/lib/systemd/system/fan-daemon.service"},
                    root=root,
                )
            ),
        )
        check(
            "%files entry the recipe does not write is reported",
            any(
                "which the install recipe does not write" in e
                for e in rpm_inventory_errors(
                    clean_spec.replace("/usr/bin/fan-daemon", "/usr/bin/fan-daemon\n/usr/bin/fan-ctl"),
                    clean_destinations,
                    root=root,
                )
            ),
        )
        check(
            "unexpanded macro in %files is reported",
            any(
                "uses an unexpanded macro" in e
                for e in rpm_inventory_errors(
                    clean_spec.replace("/usr/bin/fan-daemon", "%{_sbindir}/fan-daemon"),
                    clean_destinations,
                    root=root,
                )
            ),
        )
        check(
            "spec without a %files section is reported",
            rpm_inventory_errors("%install\ntrue\n", clean_destinations, root=root)
            == ["spec has no %files/%changelog section to check"],
        )

    destinations = makefile_destinations(
        "PREFIX ?= /usr/local\nDESTDIR ?=\nBINDIR = $(DESTDIR)$(PREFIX)/bin\n"
        "install: build\n"
        "\tinstall -Dm755 fan-daemon.py $(BINDIR)/fan-daemon\n"
        "\tsed 's|x|y|' a.policy > $(BINDIR)/a.policy.tmp\n"
        "\tinstall -Dm644 $(BINDIR)/a.policy.tmp $(BINDIR)/a.policy\n"
        "\trm $(BINDIR)/a.policy.tmp\n"
        "\nuninstall:\n\trm -f $(BINDIR)/fan-daemon\n"
    )
    check(
        "destinations expand with the packaged prefix",
        destinations == {"/usr/bin/fan-daemon", "/usr/bin/a.policy"},
    )
    # The committed-source check must hold whatever this working tree's own git
    # state is, so assert only its stable answers, then prove the staged-only
    # case in a throwaway repository: that state is precisely the one an
    # index-based check would wrongly pass.
    committed = committed_paths()
    if committed is None:
        check("committed_paths() returns None outside a repository", True)
    else:
        check("a committed module is listed in HEAD", "fan_backend.py" in committed)
        check("a missing file is not listed in HEAD", "fan_nonexistent.py" not in committed)
        check(
            "a committed file is never reported uncommitted",
            "fan_backend.py" not in (uncommitted_sources() or set()),
        )
    with tempfile.TemporaryDirectory() as tmp:
        check("committed_paths() returns None without a repository", committed_paths(tmp) is None)
        check(
            "uncommitted_sources() returns None without a repository",
            uncommitted_sources(tmp) is None,
        )
        try:
            subprocess.run(["git", "--version"], capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError):
            git = False
        else:
            git = True
        if git:
            root = pathlib.Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, capture_output=True, check=True)
            (root / "fan_committed.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", "fan_committed.py"], cwd=root, capture_output=True, check=True
            )
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.email=self-test@example.invalid",
                    "-c",
                    "user.name=self-test",
                    "commit",
                    "-qm",
                    "probe",
                ],
                cwd=root,
                capture_output=True,
                check=True,
            )
            (root / "fan_probe.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "fan_probe.py"], cwd=root, capture_output=True, check=True)
            staged = uncommitted_sources(root) or set()
            check("a staged-only module is reported as uncommitted", "fan_probe.py" in staged)
            check("a committed module is not reported uncommitted", "fan_committed.py" not in staged)

    check(
        "release gate: a dist rule depending on check passes",
        not release_gate_errors("dist: check\n\tgit archive v1\n"),
    )
    check(
        "release gate: an ungated dist rule is reported",
        bool(release_gate_errors("dist:\n\tgit archive v1\n")),
    )
    check(
        "release gate: a Makefile without a dist rule is reported",
        bool(release_gate_errors("all: build\n")),
    )

    check(
        "release workflow: a publish gated on verify passes",
        not release_workflow_errors(
            "jobs:\n"
            "  verify:\n"
            "    steps:\n"
            "      - run: make dist\n"
            "  publish:\n"
            "    needs: [verify, windows-exe]\n"
        ),
    )
    check(
        "release workflow: a publish without the verify dependency is reported",
        any(
            "does not depend on verify" in error
            for error in release_workflow_errors(
                "jobs:\n"
                "  verify:\n"
                "    steps:\n"
                "      - run: make dist\n"
                "  publish:\n"
                "    needs: [windows-exe]\n"
            )
        ),
    )
    check(
        "release workflow: a verify job that does not run make dist is reported",
        any(
            "does not run make dist" in error
            for error in release_workflow_errors(
                "jobs:\n"
                "  verify:\n"
                "    steps:\n"
                "      - run: echo skipped\n"
                "  publish:\n"
                "    needs: verify\n"
            )
        ),
    )
    check(
        "release workflow: block-form needs are understood",
        not release_workflow_errors(
            "jobs:\n"
            "  verify:\n"
            "    steps:\n"
            "      - run: make dist\n"
            "  publish:\n"
            "    needs:\n"
            "      - verify\n"
        ),
    )
    check(
        "release workflow: a workflow without a verify job is reported",
        bool(release_workflow_errors("jobs:\n  publish:\n    runs-on: ubuntu-latest\n")),
    )

    # A shipped path must never be ignored, so prove the rule is *seen*: a
    # repository whose .gitignore hides ui/dist must be reported. Asserting
    # this working tree's own .gitignore would make the self-test depend on it.
    with tempfile.TemporaryDirectory() as tmp:
        check(
            "ignored_shipped_paths() returns None without a repository",
            ignored_shipped_paths(tmp) is None,
        )
        if git:
            root = pathlib.Path(tmp)
            (root / "ui" / "dist" / "assets").mkdir(parents=True)
            (root / "ui" / "dist" / "assets" / "x.js").write_text("x\n", encoding="utf-8")
            (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=root, capture_output=True, check=True)
            # Track the asset before asserting: check-ignore skips tracked
            # paths, so this is exactly what makes the check fail unless it
            # asks about the rules with --no-index.
            subprocess.run(
                ["git", "add", "-f", "ui/dist/assets/x.js"],
                cwd=root,
                capture_output=True,
                check=True,
            )
            check(
                "an ignored shipped directory is reported",
                "ui/dist" in (ignored_shipped_paths(root) or set()),
            )

    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        for sub in (
            "packaging/debian",
            "packaging/linux",
            "packaging/windows",
            "scripts",
            ".github/workflows",
        ):
            (root / sub).mkdir(parents=True)
        (root / "LICENSE").write_text("MIT License\n\nCopyright (c) 2026 x\n", encoding="utf-8")
        fixture = {
            "packaging/fan-control.spec": "License:        MIT\n",
            "packaging/PKGBUILD": "license=('MIT')\n",
            "packaging/org.community.FanControl.metainfo.xml": (
                "<component>\n  <project_license>MIT</project_license>\n</component>\n"
            ),
            "packaging/debian/copyright": "Format: x\nLicense: MIT\n",
            "packaging/linux/build-appimage.sh": (
                'install -Dm644 "${ROOT}/LICENSE" "${APPDIR}/usr/share/licenses/x/LICENSE"\n'
            ),
            "packaging/windows/fan-control-onefile.spec": (
                "license_datas = [(os.path.join(ROOT_DIR, 'LICENSE'), '.')]\n"
            ),
            "packaging/windows/fan-control-pyinstaller.spec": (
                "license_path = os.path.join(ROOT_DIR, 'LICENSE')\n"
            ),
            "scripts/package-portable-windows.bat": 'copy /y "LICENSE" "%TARGET_DIR%\\" >nul\n',
            ".github/workflows/release.yml": "          cp artifacts/sdist/LICENSE out/\n",
        }
        for name, text in fixture.items():
            (root / name).write_text(text, encoding="utf-8")

        check("a consistent licence inventory passes", license_errors(root) == [])
        (root / "packaging" / "PKGBUILD").write_text(
            "license=('GPL-3.0-or-later')\n", encoding="utf-8"
        )
        check(
            "a licence declaration contradicting LICENSE is reported",
            any("PKGBUILD" in e and "GPL-3.0-or-later" in e for e in license_errors(root)),
        )
        (root / "packaging" / "PKGBUILD").write_text("license=('MIT')\n", encoding="utf-8")
        check("restoring the declaration clears it", license_errors(root) == [])
        # Prose naming LICENSE is not a staged copy, so the check has to require
        # the staging verb as well; a comment alone must not satisfy it.
        (root / "packaging" / "linux" / "build-appimage.sh").write_text(
            '# LICENSE ships on the release page\necho "see LICENSE"\n', encoding="utf-8"
        )
        check(
            "a build path that only mentions LICENSE is reported",
            any("build-appimage.sh" in e for e in license_errors(root)),
        )
        (root / "packaging" / "linux" / "build-appimage.sh").write_text(
            'install -Dm644 "${ROOT}/LICENSE" "${APPDIR}/usr/share/licenses/x/LICENSE"\n',
            encoding="utf-8",
        )
        check("restoring the staging line clears it", license_errors(root) == [])
        (root / "LICENSE").unlink()
        check(
            "a missing LICENSE is reported",
            any("LICENSE is missing" in e for e in license_errors(root)),
        )

    # The copies inside a built bundle are what users actually run, so a copy
    # that lags the tree has to be reported - and the vendored LICENSE copies
    # PyInstaller leaves under _internal must not be mistaken for the shipped one.
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "scripts").mkdir()
        (root / "scripts" / "build-exe.bat").write_bytes(
            b'copy /y "scripts\\install-service-windows.ps1" "dist\\fan-control-windows\\" >nul\r\n'
            b'copy /y "packaging\\icons\\fan-control.ico" "dist\\fan-control-windows\\" >nul\r\n'
            b'copy /y "LICENSE" "dist\\fan-control-windows\\" >nul\r\n'
            b'copy /y "requirements-windows.txt" "%TARGET_DIR%\\" >nul\r\n'
        )
        check(
            "the builder's bundle copy lines are parsed, and other targets ignored",
            bundle_copies((root / "scripts" / "build-exe.bat").read_text(encoding="utf-8"))
            == (
                ("scripts/install-service-windows.ps1", "install-service-windows.ps1"),
                ("packaging/icons/fan-control.ico", "fan-control.ico"),
                ("LICENSE", "LICENSE"),
            ),
        )
        # The fixture above proves the comparison works; this proves the *real*
        # recipe still parses. A rewrite (xcopy, a for loop, a dropped /y) would
        # otherwise leave bundle_errors comparing nothing while reporting success.
        real_recipe = ROOT / "scripts" / "build-exe.bat"
        check(
            "the real Windows builder's bundle copy lines are still parsed",
            real_recipe.is_file()
            and bundle_copies(real_recipe.read_text(encoding="utf-8", errors="replace"))
            == (
                ("scripts/install-service-windows.ps1", "install-service-windows.ps1"),
                ("packaging/icons/fan-control.ico", "fan-control.ico"),
                ("LICENSE", "LICENSE"),
            ),
        )
        (root / "dist" / "fan-control-windows" / "_internal" / "pkg").mkdir(parents=True)
        bundle = root / "dist" / "fan-control-windows"
        # write_bytes, not write_text: text mode translates \n to \r\n on Windows,
        # and this check compares bytes, so the fixture has to control them.
        (root / "LICENSE").write_bytes(b"MIT\n")
        (root / "scripts" / "install-service-windows.ps1").write_bytes(b"fresh\n")
        (root / "ui" / "dist").mkdir(parents=True)
        (root / "ui" / "dist" / "index.html").write_bytes(b"<html>fresh</html>\n")
        (bundle / "LICENSE").write_bytes(b"MIT\n")
        (bundle / "install-service-windows.ps1").write_bytes(b"fresh\n")
        (bundle / "_internal" / "pkg" / "LICENSE").write_bytes(b"vendored\n")
        (bundle / "_internal" / "ui" / "dist").mkdir(parents=True)
        (bundle / "_internal" / "ui" / "dist" / "index.html").write_bytes(b"<html>fresh</html>\n")
        check("a bundle whose copies match the tree passes", bundle_errors(root) == [])
        (bundle / "install-service-windows.ps1").write_bytes(b"stale\n")
        check(
            "a bundle copy that lags the tree is reported",
            any("install-service-windows.ps1" in e for e in bundle_errors(root)),
        )
        (bundle / "install-service-windows.ps1").write_bytes(b"fresh\n")
        check("restoring the copy clears it", bundle_errors(root) == [])
        (bundle / "install-service-windows.ps1").unlink()
        check(
            "a bundle copy that was never made is reported",
            any("is missing from the bundle" in e for e in bundle_errors(root)),
        )
        (bundle / "install-service-windows.ps1").write_bytes(b"fresh\n")
        check("restoring the missing copy clears it", bundle_errors(root) == [])
        (bundle / "_internal" / "ui" / "dist" / "index.html").write_bytes(b"<html>old</html>\n")
        check(
            "a bundled dashboard that lags ui/dist is reported",
            any(
                "bundled dashboard is stale" in e and "build-exe.bat" in e
                for e in bundle_errors(root)
            ),
        )
        (bundle / "_internal" / "ui" / "dist" / "index.html").write_bytes(b"<html>fresh</html>\n")
        check("restoring the dashboard clears it", bundle_errors(root) == [])
        archive = root / "dist" / "fan-control-windows-x86_64.zip"

        def zip_bundle(path, **overrides):
            """Write a release zip from the bundle's expected contents; None omits."""
            members = {
                "fan-control-windows/install-service-windows.ps1": "fresh\n",
                "fan-control-windows/LICENSE": "MIT\n",
                "fan-control-windows/_internal/ui/dist/index.html": "<html>fresh</html>\n",
            }
            members.update(overrides)
            with zipfile.ZipFile(path, "w") as zf:
                for name, text in members.items():
                    if text is not None:
                        zf.writestr(name, text)

        zip_bundle(archive, **{"fan-control-windows/install-service-windows.ps1": "stale\n"})
        check(
            "a stale archive member is reported",
            any(".zip" in e and "install-service-windows.ps1" in e for e in bundle_errors(root)),
        )
        zip_bundle(archive)
        check("a matching archive member passes", bundle_errors(root) == [])
        zip_bundle(archive, **{"fan-control-windows/LICENSE": None})
        check(
            "an archive missing a bundle copy is reported",
            any("carries no LICENSE" in e for e in bundle_errors(root)),
        )
        zip_bundle(archive, **{"fan-control-windows/_internal/ui/dist/index.html": "stale\n"})
        check(
            "an archive shipping the previous dashboard is reported",
            any("dashboard is stale" in e and "SHA256SUMS" in e for e in bundle_errors(root)),
        )
        zip_bundle(archive, **{"fan-control-windows/_internal/ui/dist/index.html": None})
        check(
            "an archive that never carried a dashboard page is reported",
            any("carries no dashboard page index.html" in e for e in bundle_errors(root)),
        )
        # A zip made from inside the bundle folder has no prefix; the same files
        # must still be compared, and an unrecognised layout must be reported
        # rather than silently checking nothing.
        prefixless = {
            "fan-control-windows/install-service-windows.ps1": None,
            "fan-control-windows/LICENSE": None,
            "fan-control-windows/_internal/ui/dist/index.html": None,
            "install-service-windows.ps1": "stale\n",
            "LICENSE": "MIT\n",
            "_internal/ui/dist/index.html": "<html>fresh</html>\n",
        }
        zip_bundle(archive, **prefixless)
        check(
            "an archive zipped from inside the folder is compared too",
            any(".zip" in e and "install-service-windows.ps1" in e for e in bundle_errors(root)),
        )
        zip_bundle(archive, **{**prefixless, "install-service-windows.ps1": "fresh\n"})
        check("a prefix-less member that matches passes", bundle_errors(root) == [])
        zip_bundle(
            archive,
            **{
                "fan-control-windows/install-service-windows.ps1": None,
                "fan-control-windows/LICENSE": None,
                "fan-control-windows/_internal/ui/dist/index.html": None,
                "somewhere-else/install-service-windows.ps1": "fresh\n",
            },
        )
        check(
            "an archive layout that matches nothing is reported",
            any("covers nothing" in e for e in bundle_errors(root)),
        )
        # A lone archive is still checked: the bundle folder can be deleted after
        # zipping, and then the members are the only copy of the shipped files
        # left to compare against. Renaming it out of dist/ stands in for the
        # delete - the check only ever globs dist/.
        bundle.rename(root / "moved-away")
        zip_bundle(archive, **{"fan-control-windows/install-service-windows.ps1": "stale\n"})
        check(
            "a lone archive with a stale member is still reported",
            any(".zip" in e and "install-service-windows.ps1" in e for e in bundle_errors(root)),
        )
        zip_bundle(archive)
        check("a lone archive whose members match passes", bundle_errors(root) == [])
        archive.write_bytes(b"not a zip at all\n")
        check(
            "an unreadable archive is reported rather than crashing the check",
            any("is not a readable zip" in e for e in bundle_errors(root)),
        )

    # The one-file exe embeds the dashboard inside its own archive, where no
    # directory comparison can reach it; the archive's table of contents names
    # the members verbatim, so the check reads the bytes.
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "dist").mkdir()
        (root / "ui" / "dist" / "assets").mkdir(parents=True)
        (root / "ui" / "dist" / "index.html").write_bytes(b"<html>fresh</html>\n")
        (root / "ui" / "dist" / "assets" / "index-abcdefgh.js").write_bytes(b"console.log(1)\n")
        spec_text = (
            "def analysis(script, datas, excludes):\n    return None\n\n"
            "a_gui = analysis('fan-gui.py', gui_datas, EXCLUDES)\n"
            "a_ctl = analysis('fan-ctl.py', [], EXCLUDES)\n"
            "a_daemon = analysis('fan-daemon.py', [], EXCLUDES)\n\n"
            "exe_gui = EXE(pyz_gui, a_gui.scripts, [], exclude_binaries=False, name='fan-control')\n"
            "exe_ctl = EXE(pyz_ctl, a_ctl.scripts, [], exclude_binaries=False, name='fan-ctl')\n"
            "exe_daemon = EXE(pyz_daemon, a_daemon.scripts, [], exclude_binaries=False, name='fan-daemon')\n"
        )
        check(
            "the spec decides which entry points embed data files",
            onefile_exes(spec_text)
            == (
                ("fan-control.exe", "fan-gui.py", True),
                ("fan-ctl.exe", "fan-ctl.py", False),
                ("fan-daemon.exe", "fan-daemon.py", False),
            ),
        )
        check("no exe built means no check", onefile_errors(root, spec_text) == [])
        gui = root / "dist" / "fan-control.exe"
        gui.write_bytes(
            b"bootloader" + b"ui\\dist\\index.html" + b"ui\\dist\\assets\\index-abcdefgh.js"
        )
        (root / "dist" / "fan-ctl.exe").write_bytes(b"bootloader" + b"PYZ")
        check("an exe carrying the current dashboard passes", onefile_errors(root, spec_text) == [])
        gui.write_bytes(b"bootloader" + b"ui\\dist\\index.html" + b"ui\\dist\\assets\\index-oldoldol.js")
        check(
            "an exe built before the current ui/dist is reported",
            any("built before the current ui/dist" in e for e in onefile_errors(root, spec_text)),
        )
        gui.write_bytes(b"bootloader" + b"ui\\dist\\index.html" + b"ui\\dist\\assets\\index-abcdefgh.js")
        (root / "dist" / "fan-ctl.exe").write_bytes(b"bootloader" + b"ui\\dist\\index.html")
        check(
            "an exe that should not embed data files but does is reported",
            any("carries the dashboard although" in e for e in onefile_errors(root, spec_text)),
        )
        (root / "dist" / "fan-ctl.exe").write_bytes(b"bootloader" + b"PYZ")
        check("restoring the exes clears it", onefile_errors(root, spec_text) == [])
        onedir_text = spec_text.replace("exclude_binaries=False", "exclude_binaries=True")
        check(
            "one-directory exes are left to the on-disk comparison",
            onefile_errors(root, onedir_text) == [],
        )
        # The fixture proves the comparison; this proves the *real* spec still
        # parses. A rewrite of the analysis/EXE calls would otherwise leave this
        # check covering nothing while reporting success.
        real_spec = ROOT / "packaging" / "windows" / "fan-control-onefile.spec"
        check(
            "the real one-file spec's entry points are still parsed",
            real_spec.is_file()
            and onefile_exes(real_spec.read_text(encoding="utf-8", errors="replace"))
            == (
                ("fan-control.exe", "fan-gui.py", True),
                ("fan-ctl.exe", "fan-ctl.py", False),
                ("fan-daemon.exe", "fan-daemon.py", False),
            ),
        )

    # The release path builds the sdist tarball into dist/ with no Windows
    # bundle at all, so that must stay a clean skip: `make check` is what the
    # dist rule depends on, and failing it there would block a release over an
    # artifact the release never built.
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "dist").mkdir()
        (root / "dist" / "fan-control-1.0.0.tar.gz").write_bytes(b"tarball\n")
        check("a dist holding only the sdist tarball is a clean skip", bundle_errors(root) == [])

    # The manifest names the files it covers rather than containing them, so it
    # is the one dist artifact that can go stale with no other symptom.
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "dist").mkdir()
        archive = root / "dist" / "fan-control-windows-x86_64.zip"
        archive.write_bytes(b"zip bytes\n")
        manifest = root / "dist" / "SHA256SUMS.txt"
        good = hashlib.sha256(b"zip bytes\n").hexdigest()
        check("no manifest means no check", checksum_errors(root) == [])
        manifest.write_bytes(b"")
        check(
            "an empty manifest is reported rather than passing silently",
            any("is empty" in e for e in checksum_errors(root)),
        )
        manifest.write_bytes(f"{good}  fan-control-windows-x86_64.zip\n".encode("ascii"))
        check("a manifest that matches the file passes", checksum_errors(root) == [])
        manifest.write_bytes(f"{'0' * 64}  fan-control-windows-x86_64.zip\n".encode("ascii"))
        check(
            "a stale digest is reported",
            any("hashes to" in e for e in checksum_errors(root)),
        )
        manifest.write_bytes(f"{good}  fan-control-windows-x86_64.zip\ndeadbeef  gone.zip\n".encode("ascii"))
        check(
            "a manifest naming a missing file is reported",
            any("not in dist" in e for e in checksum_errors(root)),
        )

    # A built artifact must postdate the sources it was frozen from; the copied
    # files are compared elsewhere, so this is the only check that can see a
    # stale executable or a zip that was never regenerated. Fixture: explicit
    # mtimes, because the check is exactly about their order.
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "dist").mkdir()
        (root / "ui" / "dist").mkdir(parents=True)
        (root / "packaging" / "windows").mkdir(parents=True)
        module = root / "fan_probe.py"
        module.write_bytes(b"VALUE = 1\n")
        (root / "ui" / "dist" / "index.html").write_bytes(b"<html></html>\n")
        (root / "packaging" / "windows" / "fan-control-onefile.spec").write_bytes(b"# spec\n")
        exe = root / "dist" / "fan-probe.exe"
        archive = root / "dist" / "fan-control-windows-x86_64.zip"
        exe.write_bytes(b"exe\n")
        archive.write_bytes(b"zip\n")
        built = module.stat().st_mtime + 60
        for artifact in (exe, archive):
            os.utime(artifact, (built, built))
        check("artifacts newer than their sources pass", build_staleness_errors(root) == [])
        os.utime(module, (built + 60, built + 60))
        stale = build_staleness_errors(root)
        check(
            "an executable older than its sources is reported",
            any("fan-probe.exe predates fan_probe.py" in e for e in stale)
            and any("fan-control-windows-x86_64.zip predates fan_probe.py" in e for e in stale),
        )
        os.utime(module, (built - 60, built - 60))
        check("restoring the source order clears it", build_staleness_errors(root) == [])
        os.utime(root / "ui" / "dist" / "index.html", (built + 60, built + 60))
        check(
            "a dashboard newer than the exe is reported",
            any("fan-probe.exe predates" in e and "index.html" in e
                for e in build_staleness_errors(root)),
        )
        for artifact in (exe, archive):
            artifact.unlink()
        check("no build means no check", build_staleness_errors(root) == [])

    # The checks read the working tree, so an uncommitted edit makes them answer
    # for a tree no tag will build. Fixture: a throwaway repository where a
    # tracked file is edited, then staged, after its commit.
    with tempfile.TemporaryDirectory() as tmp:
        repo = pathlib.Path(tmp)

        def git(*args):
            return subprocess.run(
                ["git", "-c", "user.email=check@example.invalid", "-c", "user.name=check", *args],
                cwd=repo,
                capture_output=True,
                text=True,
            )

        probe = repo / "fan_probe.py"
        probe.write_text("VALUE = 1\n", encoding="utf-8")
        if git("init", "-q").returncode == 0:
            git("add", "fan_probe.py")
            if git("commit", "-q", "-m", "initial").returncode == 0:
                check("a clean checkout reports no modified sources", not modified_sources(repo))
                probe.write_text("VALUE = 2\n", encoding="utf-8")
                check(
                    "an edited tracked file is reported",
                    "fan_probe.py" in (modified_sources(repo) or set()),
                )
                git("add", "fan_probe.py")
                check(
                    "a staged edit is still reported",
                    "fan_probe.py" in (modified_sources(repo) or set()),
                )
                probe.unlink()
                check(
                    "a deleted tracked file is reported",
                    "fan_probe.py" in (modified_sources(repo) or set()),
                )

    return checks, failures


def main():
    checks, failures = self_test()
    if failures:
        for label in failures:
            print(f"error: self-test failed: {label}", file=sys.stderr)
        sys.exit(2)

    module_names, entry_points = modules()
    errors = []
    uncommitted = uncommitted_sources()
    if uncommitted is not None:
        errors.extend(
            f"{name} is in no commit: git archive, CI checkouts and release builds "
            f"would omit it (run: git add {name} && git commit)"
            for name in sorted(uncommitted)
        )
    modified = modified_sources()
    if modified:
        errors.extend(
            f"{name} has uncommitted changes: these checks and the packages read the "
            f"working tree, but a tag builds the commit (run: git add {name} && git commit)"
            for name in sorted(modified)
        )
    ignored = ignored_shipped_paths()
    if ignored:
        errors.extend(
            f"{name} is ignored by .gitignore: a rebuilt file there would be skipped by "
            f"git add and never reach a release (un-ignore it, e.g. !{name}/)"
            for name in sorted(ignored)
        )
    errors.extend(release_gate_errors((ROOT / "Makefile").read_text(encoding="utf-8")))
    workflow = ROOT / ".github" / "workflows" / "release.yml"
    if workflow.is_file():
        errors.extend(release_workflow_errors(workflow.read_text(encoding="utf-8")))
    else:
        errors.append(f"missing release workflow: {workflow.relative_to(ROOT)}")
    listed, recipe = makefile_inventory((ROOT / "Makefile").read_text(encoding="utf-8"))
    spec_names = {}
    spec_entries = {}
    for spec in SPECS:
        if spec.is_file():
            text = spec.read_text(encoding="utf-8")
            spec_names[spec.name] = spec_inventory(text)
            spec_entries[spec.name] = spec_entry_points(text)
        else:
            errors.append(f"missing PyInstaller spec: {spec.relative_to(ROOT)}")
    errors.extend(
        inventory_errors(
            module_names,
            entry_points,
            listed=listed,
            recipe=recipe,
            spec_names=spec_names,
            spec_entries=spec_entries,
        )
    )
    errors.extend(prefix_errors(recipe, shipped_files(recipe)))
    bundle_path = ROOT / "scripts" / "package-portable-windows.bat"
    if bundle_path.is_file():
        errors.extend(
            portable_bundle_errors(
                bundle_path.read_text(encoding="utf-8", errors="replace"),
                module_names,
                entry_points,
                sorted(p.name for p in ROOT.glob("test_*.py")),
            )
        )
    else:
        errors.append("missing portable bundler: scripts/package-portable-windows.bat")
    errors.extend(bundle_errors())
    errors.extend(onefile_errors())
    errors.extend(checksum_errors())
    errors.extend(build_staleness_errors())
    spec_path = ROOT / "packaging" / "fan-control.spec"
    destinations = set()
    if spec_path.is_file():
        spec_text = spec_path.read_text(encoding="utf-8")
        destinations = makefile_destinations(
            (ROOT / "Makefile").read_text(encoding="utf-8"),
            overrides=spec_install_overrides(spec_text),
        )
        errors.extend(rpm_inventory_errors(spec_text, destinations))
    else:
        errors.append("missing rpm spec: packaging/fan-control.spec")
    errors.extend(license_errors())

    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        sys.exit(1)

    print(
        f"Packaging inventories cover {len(module_names)} runtime modules and "
        f"{len(entry_points)} entry points."
    )
    print(f"  Makefile install list: {len(module_names)} modules")
    for name, reason in SPEC_EXEMPT.items():
        print(f"  exempt from {', '.join(spec_names)}: {name} ({reason})")
    for spec, names in spec_names.items():
        entries = len(spec_entries.get(spec, ()))
        print(f"  {spec}: {len(names)} modules, {entries} entry points")
    print(f"  self-test: {checks} parser/comparison checks passed")
    print(f"  rpm spec: {len(destinations)} install destinations, all owned by %files")
    print(
        f"  licence: {len(LICENSE_DECLARATIONS)} declarations agree with LICENSE and "
        f"{len(LICENSE_CONVEYANCE)} build paths stage it"
    )
    if uncommitted is None:
        print("  git: no commit here, committed-source check skipped")
    else:
        print("  git: every shipped module, test, script, spec and ui/dist file is in HEAD")
    print("  Makefile: the dist tarball depends on check, so it cannot archive an ungated tree")
    if ignored is None:
        print("  git: no repository here, ignored-path check skipped")
    else:
        print("  git: no shipped directory is hidden by .gitignore")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
