Name: monitorize-vkms
Version: 2.0
Release: 1%{?dist}
Summary: Monitorize virtual display host with protected remote-login lifecycle (DKMS)
License: GPL-2.0-only
URL: https://github.com/vinnavannewton/monitorize-vkms
Source0: %{name}-%{version}.tar.gz
%if 0%{?suse_version}
Source1: monitorize-vkms-rpmlintrc
%endif
BuildArch: noarch
BuildRequires: python3 >= 3.11
BuildRequires: python3-gobject
BuildRequires: systemd-rpm-macros
%if 0%{?suse_version}
BuildRequires: dbus-1
BuildRequires: git-core
BuildRequires: polkit
BuildRequires: python3-dbus-python
Requires: python3 >= 3.11
Requires: python3-dbus-python, python3-gobject, dkms, mokutil, openssl, polkit, systemd, util-linux, wlr-randr
Requires(post): dkms
Requires(postun): dkms
Recommends: kernel-default-devel
%else
BuildRequires: git
BuildRequires: python3-dbus
Requires: python3 >= 3.11
Requires: python3-dbus, python3-gobject, dkms, mokutil, openssl, polkit, systemd, util-linux, wlr-randr
Requires(post): dkms
Requires(postun): dkms
Recommends: kernel-devel
%endif

%description
DKMS kernel module sources and userspace host D-Bus services for Monitorize
virtual displays and protected boot-time remote-login displays.

%prep
%autosetup

%build

%install
python3 scripts/stage-host-assets.py --destdir %{buildroot} --dkms
rm -f %{buildroot}%{_datadir}/licenses/monitorize-vkms/LICENSE
install -Dm755 hooks/45-monitorize-vkms.install %{buildroot}%{_prefix}/lib/kernel/install.d/45-monitorize-vkms.install

%check
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests

%pretrans -p /bin/sh
if [ -f /usr/lib/monitorize-vkms/monitorize_vkms/package_maintenance.py ]; then
    /usr/bin/python3 -I /usr/lib/monitorize-vkms/monitorize_vkms/package_maintenance.py pre-upgrade --target-version %{version} || exit 1
fi

%preun
if [ "$1" = 0 ]; then
    /usr/bin/python3 -I /usr/lib/monitorize-vkms/monitorize_vkms/package_maintenance.py pre-remove || exit 1
fi

%post
if [ "${1:-1}" -gt 1 ]; then
    /usr/bin/python3 -I /usr/lib/monitorize-vkms/monitorize_vkms/package_maintenance.py post-install --upgrade
else
    /usr/bin/python3 -I /usr/lib/monitorize-vkms/monitorize_vkms/package_maintenance.py post-install
fi

%postun
if [ "$1" = 0 ]; then
    if command -v dkms >/dev/null 2>&1 && [ -d "/var/lib/dkms/monitorize-vkms/%{version}" ]; then
        dkms remove -m monitorize-vkms -v %{version} --all || true
    fi
    rm -rf /var/lib/monitorize-vkms/kernel-builds /var/lib/monitorize-vkms/reboot-required.json || true
    rmdir /var/lib/monitorize-vkms 2>/dev/null || true
fi
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi

%files
%{_bindir}/monitorize-vkms
%{_prefix}/lib/monitorize-vkms/
%{_prefix}/libexec/monitorize-vkms/
%{_prefix}/lib/systemd/system/monitorize-vkms*.service
%{_prefix}/lib/systemd/system/monitorize-vkms*.timer
%dir %{_prefix}/lib/kernel
%dir %{_prefix}/lib/kernel/install.d
%{_prefix}/lib/kernel/install.d/45-monitorize-vkms.install
%dir %{_prefix}/lib/modprobe.d
%{_prefix}/lib/modprobe.d/monitorize-vkms.conf
%{_datadir}/monitorize-vkms/
%{_datadir}/dbus-1/system-services/io.github.vinnavannewton.MonitorizeVkms1.service
%{_datadir}/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf
%{_datadir}/dbus-1/interfaces/io.github.vinnavannewton.MonitorizeVkms1.xml
%{_datadir}/polkit-1/actions/io.github.vinnavannewton.monitorize-vkms.policy
%{_prefix}/src/monitorize-vkms-%{version}/
%license LICENSE

%changelog
* Fri Jan 01 2027 vinnavannewton <me@vinnavan.com> - 2.0-1
- Release Monitorize VKMS 2.0.

* Wed Dec 30 2026 vinnavannewton <me@vinnavan.com> - 1.9-1
- Release Monitorize VKMS 1.9.

* Mon Dec 28 2026 vinnavannewton <me@vinnavan.com> - 1.8-1
- Add automatic Clang/LLVM and LTO kernel toolchain selection.

* Sun Dec 27 2026 vinnavannewton <me@vinnavan.com> - 1.7-1
- Release Monitorize VKMS 1.7 with official repo.vinnavan.com packaging and wiki documentation.

* Sat Dec 26 2026 vinnavannewton <vinnavannewton@proton.me> - 1.6-1
- Ship DKMS source package with weak kernel-header dependencies and universal header detection.
