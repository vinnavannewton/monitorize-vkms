# monitorize-vkms

[![Version 2.0](https://img.shields.io/badge/version-2.0-blue)](VERSION)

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
- [Arch Linux](https://github.com/vinnavannewton/monitorize-vkms/wiki/Arch-installation)
- [Ubuntu / Debian](https://github.com/vinnavannewton/monitorize-vkms/wiki/Ubuntu-installation)
- [openSUSE Tumbleweed](https://github.com/vinnavannewton/monitorize-vkms/wiki/openSUSE-Tumbleweed-installation)
- [Other Distros](https://github.com/vinnavannewton/monitorize-vkms/wiki/Other-Distros-installation)

> **Note:** Immutable distributions (such as Bazzite, Fedora Silverblue/Kinoite, and SteamOS) are not supported for `monitorize-vkms` DKMS kernel modules. Use Monitorize's Flatpak with compositor-native virtual displays instead.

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

## Safety Invariants

- **Isolated Driver**: Module name is `monitorize_vkms`. Distro `vkms` remains at its packaged path.
- **Fail-Closed Secure Boot**: When Secure Boot is enabled, installation requires a signed module and a verified enrolled DKMS MOK certificate.
- **Stock VKMS Coexistence**: Uses a separate `monitorize-vkms` configfs namespace and exports no kernel symbols, allowing coexistence with built-in or loaded distro VKMS.
- **Failure Rollback**: Installation failures trigger rollback of installer-managed changes and restoration of saved state. If rollback is incomplete, the installer reports it and preserves recovery snapshots.

Hyprland VKMS needs **Aquamarine 0.15.1 or newer** for the shared-EGL teardown fix
