Name:           aurora-thermal-guard
Version:        0.3.0
Release:        1%{?dist}
Summary:        Active thermal protection daemon for fanless Apple Silicon Macs
License:        MIT
URL:            https://github.com/tuxpepe1893/aurora-thermal-guard
Source0:        %{url}/archive/v%{version}/%{name}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  systemd-rpm-macros
BuildRequires:  python3
BuildRequires:  python3-rpm-macros
BuildRequires:  python3-pytest
Requires:       python3
%{?systemd_ordering}

%description
Active thermal protection daemon for fanless Apple Silicon Macs (such as
MacBook Air models). Monitors SoC die, battery, and board sensors plus kernel
SMC thermal-pressure sleep events, applies a 5-tier hysteresis state machine
with CPU frequency QoS caps and power-profile demotion, and cooperates with
aurora-power-budget. On fan-cooled Macs and non-Apple hardware it exits cleanly
in auto mode.

%prep
%autosetup

%build
# Pure Python stdlib script; no compilation required.

%check
pytest -v

%install
install -D -p -m 0755 aurora-thermal-guard %{buildroot}%{_libexecdir}/aurora/aurora-thermal-guard
install -d %{buildroot}%{_bindir}
ln -s ../libexec/aurora/aurora-thermal-guard %{buildroot}%{_bindir}/aurora-thermal-guard
install -D -p -m 0644 thermal-guard.conf %{buildroot}%{_sysconfdir}/aurora/thermal-guard.conf
install -D -p -m 0644 aurora-thermal-guard.service %{buildroot}%{_unitdir}/aurora-thermal-guard.service
install -D -p -m 0644 80-aurora-thermal-guard.preset %{buildroot}%{_presetdir}/80-aurora-thermal-guard.preset

%post
%systemd_post aurora-thermal-guard.service

%preun
%systemd_preun aurora-thermal-guard.service

%postun
%systemd_postun_with_restart aurora-thermal-guard.service

%files
%license LICENSE
%doc README.md
%dir %{_libexecdir}/aurora
%{_libexecdir}/aurora/aurora-thermal-guard
%{_bindir}/aurora-thermal-guard
%dir %{_sysconfdir}/aurora
%config(noreplace) %{_sysconfdir}/aurora/thermal-guard.conf
%{_unitdir}/aurora-thermal-guard.service
%{_presetdir}/80-aurora-thermal-guard.preset

%changelog
* Wed Dec 30 2026 David Tal <95068538+tuxpepe1893@users.noreply.github.com> - 0.3.0-1
- Track and release userspace CPU frequency caps masked beneath tighter kernel
  QoS ceilings (such as apple-clpc low-power) across cooldown, SIGTERM cleanup,
  and crash recovery; release the power-saver hold before releasing CPU caps.
- Read macsmc_hwmon thermal_pressure_level (mTPL 0..4) into sensor telemetry
  and tier escalation/cooldown gating.
- Align die thresholds and power-saver engagement (default power_saver_min_tier=3
  CRITICAL) with macOS and kernel apple-pmp-thermal, and release latched
  power-saver holds after stepping down to WARM so sustained workloads are not
  trapped at apple-clpc low-power.

* Tue Dec 29 2026 David Tal <95068538+tuxpepe1893@users.noreply.github.com> - 0.2.3-1
- Persist applied CPU limits atomically under /run/aurora-thermal-guard/
  with RuntimeDirectoryPreserve=restart so a restarted daemon recovers and
  lifts limits left behind after a SIGKILL or OOM kill.
- Document Performance profile unavailability on supported fanless Macs and
  switch to %%{?systemd_ordering} with python3 + python3-rpm-macros.

* Tue Dec 29 2026 David Tal <95068538+tuxpepe1893@users.noreply.github.com> - 0.2.2-1
- Match explicit fanless Apple Silicon Device Tree compatible strings in auto
  mode while retaining the fan-sensor safety check.
- Rename systemd preset to 80-aurora-thermal-guard.preset, declare directory
  ownership for /usr/libexec/aurora and /etc/aurora, and add %%{?systemd_requires}.

* Sun Dec 27 2026 J715 integration - 0.2.1-1
- Sample thermal limits during power-profile requests and handle missing
  primary temperature channels and conditional SMC mirrors.
- Recheck hot limits each sample, preserve stricter limits and avoid
  restoring limits removed by another writer.

* Fri Dec 25 2026 tuxpepe1893 <tuxpepe1893@users.noreply.github.com> - 0.2.0-1
- Use PPD native HoldProfile by default (zero direct apple-clpc writes), handle
  stale holds and performance demotion, edge-triggered scaling_max_freq writes
  with read-back verification and cooperative aurora-power-budget release,
  entry debounce, load-aware step-down with latched power-saver cooldown,
  rebound bypass, ENODATA sensor caching, and throttled status.json telemetry.

* Fri Dec 25 2026 tuxpepe1893 <tuxpepe1893@users.noreply.github.com> - 0.1.0-1
- Initial release with 5-tier thermal state machine, fanless Mac auto-detection,
  performance profile guard, SMC sleep watcher, and aurora-power-budget cooperation.
