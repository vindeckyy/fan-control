Name:           fan-control
Version:        2.0.1
Epoch:          1
Release:        1%{?dist}
Summary:        Safety-focused Linux fan-control daemon and native WebKitGTK workstation

License:        MIT
URL:            https://github.com/vindeckyy/fan-control
Source0:        %{name}-%{version}.tar.gz
# Build the tarball with `make dist`; the version comes from fan_policy.py,
# which scripts/check_versions.py keeps in sync with this spec's Version:.

BuildArch:      x86_64
BuildRequires:  python3-devel
BuildRequires:  nodejs >= 20
BuildRequires:  npm
BuildRequires:  systemd-rpm-macros

Requires:       python3 >= 3.10
Requires:       python3-gobject
Requires:       gtk4
Requires:       webkitgtk6.0
Recommends:     polkit
Requires:       systemd

Recommends:     tuxedo-drivers

%description
Fan Control provides automatic temperature curves, direct manual control,
live CPU/GPU telemetry, dual-axis history graphs, and a native desktop
dashboard for compatible Clevo and Tongfang embedded controller interfaces.

%prep
%autosetup

%build
# Builds the dashboard from ui/src, so the build environment needs the npm
# registry (or a populated cache): %make_build runs `npm ci`.
%make_build ui

%check
python3 -c 'import sqlite3'
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v
cd ui && npm test

%install
%make_install PREFIX=/usr UNITDIR=%{buildroot}%{_unitdir}


%pre
getent group fan-control >/dev/null || groupadd -r fan-control
%post
%systemd_post fan-daemon.service

%preun
%systemd_preun fan-daemon.service

%postun
%systemd_postun_with_restart fan-daemon.service

%files
%license LICENSE
%doc README.md ROADMAP.md
%{_bindir}/fan-daemon
%{_bindir}/fan-gui
%{_bindir}/fan-ctl
%{_prefix}/lib/%{name}
%{_datadir}/%{name}
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg
%{_datadir}/metainfo/org.community.FanControl.metainfo.xml
%{_datadir}/polkit-1/actions/org.community.FanControl.policy
%{_unitdir}/fan-daemon.service
%{_prefix}/lib/tmpfiles.d/%{name}.conf
%{_prefix}/lib/sysusers.d/%{name}.conf

%changelog
* Fri Sep 18 2026 Fan Control Community <fan-control@community.org> - 2.0.1-1
- Windows: real Uniwill/Tongfang WMI fan control, tachometers, and
  scheduled-task service setup.
- Cross-platform test suite and documentation updates.

* Thu Sep 03 2026 Fan Control Community <fan-control@community.org> - 2026.9.1-1
- Initial RPM packaging release.
