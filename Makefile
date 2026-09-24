PREFIX ?= /usr/local
DESTDIR ?=
# python3 is the standard name on Linux and macOS; on Windows it resolves to the
# Microsoft Store stub, so probe the interpreter rather than trusting the name.
PYTHON ?= $(shell python3 -c 'pass' >/dev/null 2>&1 && echo python3 || echo python)
LIBDIR = $(DESTDIR)$(PREFIX)/lib/fan-control
BINDIR = $(DESTDIR)$(PREFIX)/bin
SHAREDIR = $(DESTDIR)$(PREFIX)/share/fan-control
APPDIR = $(DESTDIR)$(PREFIX)/share/applications
ICONDIR = $(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps
METAINFODIR = $(DESTDIR)$(PREFIX)/share/metainfo
UNITDIR = $(DESTDIR)/etc/systemd/system
POLICYDIR = $(DESTDIR)$(PREFIX)/share/polkit-1/actions

.PHONY: all ui test lint check clean install uninstall windows-exe dist

all: ui

ui:
	cd ui && npm ci && npm run build

MINGW_CC ?= x86_64-w64-mingw32-gcc
MINGW_WINDRES ?= x86_64-w64-mingw32-windres

windows-exe: packaging/icons/fan-control.ico
	$(MINGW_WINDRES) -I . -i packaging/windows/launcher.rc -o packaging/windows/launcher.res.o
	$(MINGW_CC) -O2 -s -municode -DGUI_APP=1 -mwindows packaging/windows/launcher.c packaging/windows/launcher.res.o -lshlwapi -o fan-control.exe
	$(MINGW_CC) -O2 -s -municode -DGUI_APP=1 -mwindows packaging/windows/launcher.c packaging/windows/launcher.res.o -lshlwapi -o fan-gui.exe
	$(MINGW_CC) -O2 -s -municode -DGUI_APP=0 -mconsole packaging/windows/launcher.c packaging/windows/launcher.res.o -lshlwapi -o fan-ctl.exe
	$(MINGW_CC) -O2 -s -municode -DGUI_APP=0 -mconsole packaging/windows/launcher.c packaging/windows/launcher.res.o -lshlwapi -o fan-daemon.exe

packaging/icons/fan-control.ico: packaging/icons/fan-control.svg
	magick -background none packaging/icons/fan-control.svg -define icon:auto-resize=256,128,64,48,32,16 packaging/icons/fan-control.ico

# Release tarball for rpmbuild's Source0. `%autosetup` strips the leading
# directory, so the archive is prefixed with fan-control-$(VERSION)/. The
# version is read from fan_policy.py itself (check_versions.py keeps that equal
# to the spec's Version:), so the archive name matches %{name}-%{version}.tar.gz.
# The pattern is deliberately unanchored: these files are CRLF on Windows, and a
# trailing $ anchor would never match. `.*` consumes the \r, so the value is
# clean, and a tag must exist as v$(VERSION) - archiving HEAD instead would ship
# unreleased commits under a released version number.
VERSION ?= $(shell sed -n 's/^APP_VERSION = "\([^"]*\)".*/\1/p' fan_policy.py)

# Gated on `check` on purpose: this archives a *tag*, so a module that exists
# only in the working tree would ship as an ImportError in the tarball.
dist: check
	@test -n "$(VERSION)" || { echo "error: could not read APP_VERSION from fan_policy.py" >&2; exit 1; }
	@git rev-parse -q --verify "v$(VERSION)" >/dev/null || { echo "error: no tag v$(VERSION); tag the release before building the tarball" >&2; exit 1; }
	git archive --format=tar.gz --prefix=fan-control-$(VERSION)/ -o fan-control-$(VERSION).tar.gz v$(VERSION)

test:
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -m unittest -v
	cd ui && npm test
check:
	$(PYTHON) scripts/check_versions.py
	$(PYTHON) scripts/check_inventories.py
lint: check
	ruff check .
clean:
	rm -rf packaging/windows/launcher.res.o dist build
# ui/dist is the committed dashboard bundle (rebuild it with `make ui`); it is
# deliberately not removed here, because deleting it would delete tracked files.

# The licence is deliberately not installed here. Each packager already carries
# it by its own convention - the spec's %license, the debian copyright file, the
# PKGBUILD's install line - and a second copy under this target would collide
# with the rpm's, which refuses to own one file twice.
install: ui
	install -d $(BINDIR) $(LIBDIR) $(SHAREDIR)/ui $(APPDIR) $(ICONDIR) $(METAINFODIR) $(POLICYDIR)
	install -Dm755 fan-daemon.py $(BINDIR)/fan-daemon
	install -Dm755 fan-gui.py $(BINDIR)/fan-gui
	install -Dm755 fan-ctl.py $(BINDIR)/fan-ctl
	install -m644 fan_backend.py fan_ec_maps.py fan_policy.py fan_runtime.py fan_controller.py fan_gtk.py fan_windows_gui.py fan_rpc.py fan_diagnostics.py fan_alerts.py fan_hostops.py fan_rules.py fan_engine.py fan_history.py $(LIBDIR)/
	install -Dm755 prepare-ec.sh $(LIBDIR)/prepare-ec.sh
	cp -a ui/dist/. $(SHAREDIR)/ui/
	install -Dm644 packaging/fan-control.desktop $(APPDIR)/fan-control.desktop
	install -Dm644 packaging/icons/fan-control.svg $(ICONDIR)/fan-control.svg
	install -Dm644 packaging/org.community.FanControl.metainfo.xml $(METAINFODIR)/org.community.FanControl.metainfo.xml
	sed 's|/usr/local/bin/fan-gui|$(PREFIX)/bin/fan-gui|' packaging/org.community.FanControl.policy > $(POLICYDIR)/org.community.FanControl.policy.tmp
	install -Dm644 $(POLICYDIR)/org.community.FanControl.policy.tmp $(POLICYDIR)/org.community.FanControl.policy
	rm $(POLICYDIR)/org.community.FanControl.policy.tmp
	sed -e 's|/usr/local/bin/fan-daemon|$(PREFIX)/bin/fan-daemon|' -e 's|/usr/local/lib/fan-control|$(PREFIX)/lib/fan-control|' fan-daemon.service > $(LIBDIR)/fan-daemon.service
	install -Dm644 $(LIBDIR)/fan-daemon.service $(UNITDIR)/fan-daemon.service
	rm $(LIBDIR)/fan-daemon.service
	install -Dm644 packaging/tmpfiles.conf $(DESTDIR)/usr/lib/tmpfiles.d/fan-control.conf
	install -Dm644 packaging/sysusers.conf $(DESTDIR)/usr/lib/sysusers.d/fan-control.conf

uninstall:
	rm -f $(BINDIR)/fan-daemon $(BINDIR)/fan-gui $(BINDIR)/fan-ctl
	rm -rf $(LIBDIR) $(SHAREDIR)
	rm -f $(APPDIR)/fan-control.desktop $(ICONDIR)/fan-control.svg
	rm -f $(METAINFODIR)/org.community.FanControl.metainfo.xml
	rm -f $(POLICYDIR)/org.community.FanControl.policy
	rm -f $(UNITDIR)/fan-daemon.service
	rm -f $(DESTDIR)/usr/lib/tmpfiles.d/fan-control.conf
	rm -f $(DESTDIR)/usr/lib/sysusers.d/fan-control.conf
