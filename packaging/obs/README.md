# Monitorize VKMS Open Build Service (OBS) Integration

This directory packages `monitorize-vkms` as a **DKMS source-only package** (never shipping pre-compiled `.ko` binaries) in the shared `home:vinnavan:monitorize` / `home:vinnavan:monitorize:testing` OBS projects across all 7 targets:

| Target | OBS Repository | Format | Weak Kernel-Header Dependency |
| --- | --- | --- | --- |
| Arch / CachyOS | `Arch_Extra` | PKG (`arch=('any')`) | `optdepends`: `linux-headers`, `linux-cachyos-headers`, `linux-zen-headers`, `linux-lts-headers`, `linux-hardened-headers` |
| Fedora 44 | `Fedora_44` | RPM (`noarch`) | `Recommends: kernel-devel` |
| Fedora 45 | `Fedora_45` | RPM (`noarch`) | `Recommends: kernel-devel` |
| openSUSE Tumbleweed | `openSUSE_Tumbleweed` | RPM (`noarch`) | `Recommends: kernel-default-devel` |
| Ubuntu 24.04 | `xUbuntu_24.04` | DEB (`Architecture: all`) | `Recommends: linux-headers-generic \| linux-headers-amd64` |
| Ubuntu 26.04 | `xUbuntu_26.04` | DEB (`Architecture: all`) | `Recommends: linux-headers-generic \| linux-headers-amd64` |
| Debian 13 | `Debian_13` | DEB (`Architecture: all`) | `Recommends: linux-headers-generic \| linux-headers-amd64` |

## Why Weak Header Dependencies + Universal Running-Kernel Detection?

Hard-requiring stock kernel headers (such as `linux-headers` or `kernel-devel`) forces users running `linux-cachyos`, `linux-zen`, `linux-lts`, or custom-compiled kernels to pull down an unused stock kernel header tree while still failing to build for their running kernel.

Instead, `monitorize-vkms` requires `dkms` and declares stock headers only as weak dependencies (`optdepends` / `Recommends`). During `post-install`, `package_maintenance.py` inspects `/lib/modules/$(uname -r)/build/Makefile`:

- **Present (stock or custom kernel):** builds and installs `monitorize_vkms` via DKMS automatically (with Secure Boot MOK verification intact) and prompts for a reboot.
- **Missing for a recognized kernel flavor:** completes package installation cleanly without failing the package manager and prints the exact header install command (`sudo pacman -S --needed linux-cachyos-headers`, `sudo dnf install kernel-devel-<kver>`, `sudo apt install linux-headers-<kver>`, `sudo zypper install kernel-default-devel`) plus `sudo monitorize-vkms rebuild`.
- **Missing for an unrecognized/custom kernel:** completes DKMS source/service installation cleanly and instructs the user to install matching headers for `<uname -r>` and run `sudo monitorize-vkms rebuild` (or `sudo dkms install -m monitorize-vkms -v <ver> -k $(uname -r)`).

## Usage

```bash
# Credential-free local validation
./packaging/obs/validate.sh

# Sync HEAD to staging (:testing)
./packaging/obs/sync.sh --project home:vinnavan:monitorize:testing

# Promote verified staging builds to stable
./packaging/obs/sync.sh \
  --project home:vinnavan:monitorize:testing \
  --promote home:vinnavan:monitorize
```
