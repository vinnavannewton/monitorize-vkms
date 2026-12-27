# monitorize-vkms

[![Version 1.7](https://img.shields.io/badge/version-1.7-blue)](VERSION)

Standalone virtual display tool and out-of-tree VKMS kernel module for Linux.

`monitorize-vkms` enables creating real DRM/KMS virtual monitors with custom resolutions and refresh rates, complete with dynamic EDID generation and desktop layout integration for validated backends.

It can be used as a **standalone CLI tool** or as the backend for [project-monitorize](https://github.com/vinnavannewton/project-monitorize).

Monitorize VKMS is derived from Linux VKMS at commit
`6648301c5bb2ef23f0fb15bcb01d21ff66f36799` (Linux 7.1-rc5),
with VKMS changes from Louis Chauvet’s v5 “Introduce multiple
configFS attributes” patch series and Monitorize-specific adaptations.

See src/vkms/ORIGIN.md for provenance.

---

## Supported desktops

| Desktop Environments          | Compatibility |
| ----------------------------- |:-------------:|
| KDE Plasma                    | ✅             |
| GNOME                         | ✅             |
| Cinnamon X11                  | ✅             |
| Hyprland (Aquamarine 0.15.1+) | ✅             |
| Niri                          | ✅             |
| COSMIC                        | ❌             |

---

## Standalone CLI Usage

After installing and rebooting once, you can manage virtual displays directly from your terminal:

```sh
# Create named displays (quote names containing spaces)
monitorize-vkms create tablet 2340x1080@60
monitorize-vkms create "Monitor 1" 1920x1080@60
monitorize-vkms create "Virtual display 3" 2560x1440@60

# Check active virtual displays
monitorize-vkms list

# Inspect driver, configfs, and DRM status
monitorize-vkms status

# Verify installation without changing displays or services
monitorize-vkms verify

# Diagnose configuration and environment health
monitorize-vkms doctor

# Remove one named display, or omit its name to remove your named displays
monitorize-vkms remove tablet
monitorize-vkms remove "Monitor 1"
monitorize-vkms remove

# Update source and reinstall, reinstall without pulling, or uninstall
monitorize-vkms update
monitorize-vkms reinstall
monitorize-vkms uninstall
```

---

## Installation

`monitorize-vkms` ships as a DKMS package through the official Monitorize repository (`https://repo.vinnavan.com`), direct GitHub Release packages, or source install. Follow your distribution's installation guide:

- [Fedora](https://github.com/vinnavannewton/monitorize-vkms/wiki/Fedora-installation)
- [Arch Linux (including CachyOS & Omarchy)](https://github.com/vinnavannewton/monitorize-vkms/wiki/Arch-installation)
- [Ubuntu / Debian](https://github.com/vinnavannewton/monitorize-vkms/wiki/Ubuntu-installation)
- [openSUSE Tumbleweed](https://github.com/vinnavannewton/monitorize-vkms/wiki/openSUSE-Tumbleweed-installation)
- [Other Distros](https://github.com/vinnavannewton/monitorize-vkms/wiki/Other-Distros-installation)

> **Note:** Immutable distributions (such as Bazzite, Fedora Silverblue/Kinoite, and SteamOS) are not supported for `monitorize-vkms` DKMS kernel modules. Use Monitorize's Flatpak with compositor-native virtual displays instead.

---

## Updating

Run as your normal user:

```sh
monitorize-vkms update
```

For an older installation without a saved checkout location, or if you moved it:

```sh
monitorize-vkms update --source /path/to/monitorize-vkms
```

To rerun installation from the existing source without fetching updates:

```sh
monitorize-vkms reinstall
```

---

## Verification & Troubleshooting

Check health using the built-in doctor command:

```sh
monitorize-vkms doctor
```

Or run the low-level verification script:

```sh
./scripts/verify-install.sh
```

---

## Uninstallation

```sh
monitorize-vkms uninstall
# Or, from the source checkout:
sudo ./uninstall.sh
sudo reboot
```

This removes the DKMS module, bootstrap service, CLI, helper, and Polkit policy, and restores any previous modprobe configuration.

---

## Safety Invariants

- **Isolated Driver**: Module name is `monitorize_vkms`. Distro `vkms` remains at its packaged path.
- **Fail-Closed Secure Boot**: When Secure Boot is enabled, installation requires a signed module and a verified enrolled DKMS MOK certificate.
- **Stock VKMS Coexistence**: Uses a separate `monitorize-vkms` configfs namespace and exports no kernel symbols, allowing coexistence with built-in or loaded distro VKMS.
- **Failure Rollback**: Installation failures trigger rollback of installer-managed changes and restoration of saved state. If rollback is incomplete, the installer reports it and preserves recovery snapshots.

Hyprland VKMS needs **Aquamarine 0.15.1 or newer** for the shared-EGL teardown fix

## Automatic kernel preparation

Monitorize VKMS keeps DKMS `AUTOINSTALL="no"` and `NO_WEAK_MODULES="yes"` so
unchecked DKMS builds never fail OS upgrades. Instead, it combines two layers
that both invoke the same `kernel_build.py` worker:

1. **Fail-open synchronous kernel hooks:**
   - **Fedora / RHEL / openSUSE (`kernel-install`):** `45-monitorize-vkms.install`
     prepares `monitorize_vkms` for the newly installed kernel inside the kernel
     post-install phase (before `dracut` and before the package manager exits)
     and prunes stale build records on kernel removal. This works for both
     terminal upgrades (`dnf upgrade && reboot`) and offline GUI updates
     (KDE Discover / GNOME Software `system-update.target`).
   - **Debian / Ubuntu (`dpkg` / `apt`):** `zz-monitorize-vkms` in
     `/etc/kernel/{postinst.d,header_postinst.d,postrm.d}` builds as soon as
     both kernel and matching headers are unpacked and prunes stale records on
     kernel removal.
   - **Arch Linux (`libalpm`):** `75-monitorize-vkms.hook` triggers once per
     `pacman` transaction on kernel or header changes across all Arch kernel
     flavors (`linux`, `linux-lts`, `linux-zen`, `linux-hardened`, custom AUR
     kernels).
   - Every hook runs with a bounded timeout (`120s`), suppresses redundant
     `modprobe_on_install` and `post_transaction` initramfs rebuilds per DKMS
     invocation, and always exits `0` so missing headers or a compile error can
     never abort an OS update.
2. **Self-healing fallback timer (`monitorize-vkms-kernel-build.timer`):**
   - Runs 2 minutes after boot (`OnBootSec=2min`) and hourly
     (`OnCalendar=hourly`, `Persistent=true`) to recover custom/manual kernels,
     headers installed later, or MOK keys enrolled after a reboot. Unchanged
     per-kernel status records are not rewritten on idle ticks.

Matching kernel development files must be installed. The worker never activates
or unloads a display driver. Reboot normally after preparation, then run
`monitorize-vkms verify`. Per-kernel results appear in `verify --json` and
Monitorize Settings diagnostics.

With Secure Boot disabled, no MOK enrollment is requested. With Secure Boot
enabled, enroll the certificate matching the DKMS signing key (recommended), or
disable Secure Boot in BIOS/UEFI and retry. For the default DKMS certificate:
`sudo mokutil --import /var/lib/dkms/mok.pub`; set a temporary password, reboot,
and confirm Enroll MOK in the machine/VM console. Enrollment is normally once
per signing key, not once per kernel. Custom certificate locations currently
require manual trust verification; the worker reports needs attention.

Failed builds are recorded under `/var/lib/monitorize-vkms/kernel-builds`.
An unchanged failed source/header combination is not rebuilt continuously.
After investigating, remove only that kernel's JSON record as root to retry.
Missing headers and signing-trust failures are retried automatically. Existing
installed artifacts are preserved; this worker does not replace an older
installed module version. Use the normal reinstall/update path for replacement.
Automatic kernel-update acceptance across supported distros remains pending.

### Secure Boot enrollment compatibility (1.0.2)

Installer and automatic kernel preparation accept the exact English mokutil
"is already enrolled" response with exit status 0 or 1, covering the reported
Fedora mokutil 0.7.2 result. Checks run with LC_ALL=C, preserve errors, and require
the certificate key identifier to match the signed module. A nonzero status
alone is never accepted. No new enrollment is needed for an already enrolled
matching certificate. OpenSSL is required for certificate inspection.
