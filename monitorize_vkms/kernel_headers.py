"""Universal running-kernel header detection and flavor-aware remediation."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex

from monitorize_vkms import __version__

_ARCH_IDS = frozenset({'arch', 'cachyos', 'endeavouros', 'manjaro', 'garuda', 'omarchy'})
_FEDORA_IDS = frozenset({'fedora', 'rhel', 'centos', 'rocky', 'almalinux', 'nobara', 'bazzite'})
_SUSE_IDS = frozenset({'opensuse', 'opensuse-tumbleweed', 'opensuse-leap', 'opensuse-slowroll', 'sles', 'suse'})
_DEBIAN_IDS = frozenset({'debian', 'ubuntu', 'linuxmint', 'pop', 'neon', 'elementary', 'zorin'})

_CACHYOS_SUBFLAVORS = {
    '': 'linux-cachyos-headers',
    'lto': 'linux-cachyos-lto-headers',
    'gcc': 'linux-cachyos-gcc-headers',
    'rt-bore': 'linux-cachyos-rt-bore-headers',
    'rt-bore-lto': 'linux-cachyos-rt-bore-lto-headers',
    'hardened': 'linux-cachyos-hardened-headers',
    'hardened-lto': 'linux-cachyos-hardened-lto-headers',
    'deckify': 'linux-cachyos-deckify-headers',
    'deckify-lto': 'linux-cachyos-deckify-lto-headers',
    'server': 'linux-cachyos-server-headers',
    'server-lto': 'linux-cachyos-server-lto-headers',
    'eevdf': 'linux-cachyos-eevdf-headers',
    'eevdf-lto': 'linux-cachyos-eevdf-lto-headers',
    'bore': 'linux-cachyos-bore-headers',
    'bore-lto': 'linux-cachyos-bore-lto-headers',
    'bmq': 'linux-cachyos-bmq-headers',
    'bmq-lto': 'linux-cachyos-bmq-lto-headers',
    'lts': 'linux-cachyos-lts-headers',
    'lts-lto': 'linux-cachyos-lts-lto-headers',
    'rc': 'linux-cachyos-rc-headers',
    'rc-lto': 'linux-cachyos-rc-lto-headers',
}

_ARCH_STOCK_RE = re.compile(r'-arch[0-9]+-[0-9]+$', re.IGNORECASE)
_CACHYOS_RE = re.compile(r'-cachyos(?:-(?P<subflavor>[a-z0-9-]+))?$', re.IGNORECASE)

_DEBIAN_STOCK_RE = re.compile(
    r'(?:-(?:generic|lowlatency|hwe-[0-9.]+|aws|azure|gcp|oem(?:-[0-9.]+)?'
    r'|amd64|arm64|cloud-amd64|cloud-arm64|rt-amd64|rt-arm64|686(?:-pae)?))$',
    re.IGNORECASE,
)
_FEDORA_STOCK_RE = re.compile(r'\.(?:fc|el)[0-9]+(?:\.|$)', re.IGNORECASE)


def detect_distro_family(root: Path = Path('/')) -> str:
    """Classify the host OS family from /etc/os-release without failing."""
    os_release = Path(root) / 'etc/os-release'
    if not os_release.is_file():
        return 'unknown'
    values: dict[str, str] = {}
    try:
        for raw_line in os_release.read_text(encoding='utf-8', errors='replace').splitlines():
            line = raw_line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip().strip('"').strip("'").lower()
    except OSError:
        return 'unknown'

    distro_id = values.get('ID', '')
    id_like = set(values.get('ID_LIKE', '').split())
    tokens = ({distro_id} if distro_id else set()) | id_like

    if distro_id in _ARCH_IDS or tokens & _ARCH_IDS:
        return 'arch'
    if distro_id in _FEDORA_IDS or tokens & _FEDORA_IDS:
        return 'fedora'
    if distro_id.startswith('opensuse') or distro_id in _SUSE_IDS or any(
        token.startswith('opensuse') or token in _SUSE_IDS for token in tokens
    ):
        return 'suse'
    if distro_id in _DEBIAN_IDS or tokens & _DEBIAN_IDS:
        return 'debian'
    return 'unknown'


def _classify_kernel(kernel: str, distro_family: str) -> tuple[str, bool, str, str]:
    """Return (flavor, recognized, header_package, install_command)."""
    lower = kernel.lower()
    quoted_kernel = shlex.quote(kernel)

    # Arch / CachyOS flavors (strict suffixes so custom derivatives fall through to custom).
    cachyos_match = _CACHYOS_RE.search(lower)
    if cachyos_match:
        subflavor = cachyos_match.group('subflavor') or ''
        pkg = _CACHYOS_SUBFLAVORS.get(subflavor)
        if pkg:
            return ('cachyos', True, pkg, f'sudo pacman -S --needed {pkg}')
        return ('custom', False, '', '')

    if lower.endswith('-zen') and distro_family in ('arch', 'unknown'):
        return ('zen', True, 'linux-zen-headers', 'sudo pacman -S --needed linux-zen-headers')

    if lower.endswith('-hardened') and distro_family in ('arch', 'unknown'):
        return ('hardened', True, 'linux-hardened-headers', 'sudo pacman -S --needed linux-hardened-headers')

    if lower.endswith('-rt-lts') and distro_family == 'arch':
        return ('rt-lts', True, 'linux-rt-lts-headers', 'sudo pacman -S --needed linux-rt-lts-headers')

    if lower.endswith('-rt') and distro_family == 'arch':
        return ('rt', True, 'linux-rt-headers', 'sudo pacman -S --needed linux-rt-headers')

    if lower.endswith('-lts') and distro_family in ('arch', 'unknown'):
        return ('lts', True, 'linux-lts-headers', 'sudo pacman -S --needed linux-lts-headers')

    if _ARCH_STOCK_RE.search(lower) and distro_family in ('arch', 'unknown'):
        return ('arch', True, 'linux-headers', 'sudo pacman -S --needed linux-headers')

    # Fedora / RHEL-family stock kernels.
    if _FEDORA_STOCK_RE.search(kernel) and distro_family in ('fedora', 'unknown'):
        pkg = f'kernel-devel-{kernel}'
        return ('fedora', True, pkg, f'sudo dnf install {shlex.quote(pkg)}')

    # openSUSE Tumbleweed / Leap stock kernels.
    if distro_family == 'suse':
        for suffix in ('default', 'longterm', 'vanilla'):
            if lower.endswith(f'-{suffix}'):
                pkg = f'kernel-{suffix}-devel'
                return (f'suse-{suffix}', True, pkg, f'sudo zypper install {pkg}')

    # Ubuntu / Debian stock kernels.
    if distro_family == 'debian' and _DEBIAN_STOCK_RE.search(kernel):
        pkg = f'linux-headers-{kernel}'
        flavor = 'ubuntu' if any(tok in lower for tok in ('-generic', '-lowlatency', '-hwe-', '-oem')) else 'debian'
        return (flavor, True, pkg, f'sudo apt install {shlex.quote(pkg)}')
    if distro_family == 'unknown' and ('+deb' in lower or lower.endswith('-generic')):
        pkg = f'linux-headers-{kernel}'
        flavor = 'debian' if '+deb' in lower else 'ubuntu'
        return (flavor, True, pkg, f'sudo apt install {shlex.quote(pkg)}')

    # Unrecognized / custom kernel (e.g. local compile, tkg, xanmod, custom suffix).
    _ = quoted_kernel
    return ('custom', False, '', '')


def _resolve_build_dir(kernel: str, *, root: Path = Path('/'), modules_dir: Path | None = None) -> Path:
    if modules_dir is not None:
        return Path(modules_dir) / kernel / 'build'
    root_path = Path(root)
    primary = root_path / 'lib/modules' / kernel / 'build'
    if primary.exists() or not (root_path / 'usr/lib/modules' / kernel / 'build').exists():
        return primary
    return root_path / 'usr/lib/modules' / kernel / 'build'


def inspect_kernel_headers(
    kernel: str | None = None,
    *,
    root: Path = Path('/'),
    modules_dir: Path | None = None,
    version: str | None = None,
    distro_family: str | None = None,
) -> dict[str, object]:
    """Check /lib/modules/<kernel>/build/Makefile and return actionable guidance."""
    target_kernel = kernel or os.uname().release
    pkg_version = (version or __version__).strip()
    build_dir = _resolve_build_dir(target_kernel, root=root, modules_dir=modules_dir)
    makefile = build_dir / 'Makefile'
    makefile_present = makefile.is_file()
    generated_ready = (
        (build_dir / 'include/generated/utsrelease.h').is_file()
        or (build_dir / 'include/config/auto.conf').is_file()
    )
    headers_present = makefile_present and generated_ready
    status = 'ready' if headers_present else ('incomplete' if makefile_present else 'missing')

    family = distro_family or detect_distro_family(root=root)
    flavor, recognized, header_package, install_command = _classify_kernel(target_kernel, family)
    custom_kernel = not recognized

    quoted_ver = shlex.quote(pkg_version)
    quoted_kernel = shlex.quote(target_kernel)
    dkms_rebuild = f'sudo dkms install -m monitorize-vkms -v {quoted_ver} -k {quoted_kernel}'
    rebuild_command = f'sudo monitorize-vkms rebuild'

    headers_path = f'/lib/modules/{target_kernel}/build/Makefile'

    if headers_present:
        message = f'Kernel headers found for {target_kernel} ({headers_path}).'
    elif recognized:
        reason = 'incomplete' if status == 'incomplete' else 'not found'
        message = (
            f'Kernel headers for {target_kernel} were {reason} ({headers_path}). '
            f'Install matching headers with: {install_command} '
            f'— then rebuild with: {rebuild_command} (or {dkms_rebuild}) and reboot.'
        )
    else:
        reason = 'incomplete' if status == 'incomplete' else 'not found'
        message = (
            f'No matching kernel headers were found for custom kernel {target_kernel} '
            f'({headers_path} is {reason}). '
            f'Install matching headers for your custom kernel, then run DKMS rebuild: '
            f'{rebuild_command} (or {dkms_rebuild}) and reboot.'
        )

    return {
        'kernel': target_kernel,
        'headers_path': headers_path,
        'makefile_present': makefile_present,
        'headers_present': headers_present,
        'status': status,
        'distro_family': family,
        'flavor': flavor,
        'recognized': recognized,
        'custom_kernel': custom_kernel,
        'header_package': header_package,
        'install_command': install_command,
        'rebuild_command': rebuild_command,
        'dkms_rebuild_command': dkms_rebuild,
        'message': message,
    }


def format_missing_headers_notice(info: dict[str, object]) -> str:
    """Format a multi-line terminal notice for package post-install output."""
    kernel = str(info['kernel'])
    headers_path = str(info['headers_path'])
    rebuild = str(info['rebuild_command'])
    dkms_rebuild = str(info['dkms_rebuild_command'])
    lines = [
        '[Monitorize VKMS] DKMS sources and host services installed successfully.',
    ]
    if info.get('recognized') and info.get('install_command'):
        lines.extend([
            f'[Monitorize VKMS] Kernel headers for running kernel {kernel} were not found ({headers_path}).',
            '[Monitorize VKMS] Install matching headers with:',
            f"[Monitorize VKMS]   {info['install_command']}",
            '[Monitorize VKMS] Then run DKMS rebuild (or wait for the automatic kernel hook/timer) and reboot:',
            f'[Monitorize VKMS]   {rebuild}',
            f'[Monitorize VKMS]   (or: {dkms_rebuild})',
        ])
    else:
        lines.extend([
            f'[Monitorize VKMS] No matching kernel headers were found for custom kernel {kernel} ({headers_path}).',
            '[Monitorize VKMS] Install matching kernel headers for your custom kernel, then run DKMS rebuild and reboot:',
            f'[Monitorize VKMS]   {rebuild}',
            f'[Monitorize VKMS]   (or: {dkms_rebuild})',
        ])
    return '\n'.join(lines)
