#!/usr/bin/env bash
# Build DKMS native packages for monitorize-vkms across Arch, Fedora,
# openSUSE Tumbleweed, and Debian/Ubuntu inside clean Podman containers.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${ROOT_DIR}/dist/packages"
TARGET="all"

usage() {
    cat <<'EOF'
Usage: packaging/build-packages.sh [--target all|arch|fedora|tumbleweed|deb] [--out-dir DIR]

Builds DKMS binary packages from the current git HEAD inside clean Podman containers:
  - arch       -> monitorize-vkms-<ver>-<rel>-any.pkg.tar.zst
  - fedora     -> monitorize-vkms-<ver>-<rel>-fedora.noarch.rpm
  - tumbleweed -> monitorize-vkms-<ver>-<rel>-opensuse-tumbleweed.noarch.rpm
  - deb        -> monitorize-vkms_<ver>-<rel>_all.deb
EOF
}

while (( $# > 0 )); do
    case "$1" in
        --target)
            (( $# >= 2 )) || { echo "error: --target requires a value" >&2; usage >&2; exit 2; }
            TARGET="$2"; shift 2 ;;
        --out-dir)
            (( $# >= 2 )) || { echo "error: --out-dir requires a value" >&2; usage >&2; exit 2; }
            OUT_DIR="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "error: unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done

case "${TARGET}" in
    all|arch|fedora|tumbleweed|deb) ;;
    *) echo "error: invalid target: ${TARGET}" >&2; exit 2 ;;
esac

for cmd in git podman tar gzip python3; do
    command -v "${cmd}" >/dev/null 2>&1 || { echo "error: missing command: ${cmd}" >&2; exit 1; }
done

VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
[[ -n "${VERSION}" ]] || { echo "error: empty VERSION file" >&2; exit 1; }
SOURCE_EPOCH="$(git -C "${ROOT_DIR}" show -s --format=%ct HEAD)"

mkdir -p "${OUT_DIR}"
WORK_DIR="$(mktemp -d)"
cleanup() {
    chmod -R u+rwX "${WORK_DIR}" 2>/dev/null || true
    rm -rf -- "${WORK_DIR}"
}
trap cleanup EXIT

TARBALL="${WORK_DIR}/monitorize-vkms-${VERSION}.tar.gz"
git -C "${ROOT_DIR}" archive --format=tar --prefix="monitorize-vkms-${VERSION}/" HEAD \
    | gzip -n > "${TARBALL}"

build_arch() {
    echo "==> Building monitorize-vkms ${VERSION} for Arch Linux (any)"
    local stage="${WORK_DIR}/arch"
    mkdir -p "${stage}"
    cp "${TARBALL}" "${stage}/"
    cp "${ROOT_DIR}/packaging/arch/PKGBUILD" "${ROOT_DIR}/packaging/arch/monitorize-vkms.install" "${stage}/"
    # Inject source tarball for isolated container makepkg build
    python3 - "${stage}/PKGBUILD" "monitorize-vkms-${VERSION}.tar.gz" <<'PY'
from pathlib import Path
import re, sys

p = Path(sys.argv[1])
tarname = sys.argv[2]
text = p.read_text(encoding="utf-8")
text = re.sub(r"(?m)^source=\(\)$", f"source=('{tarname}')", text, count=1)
text = re.sub(r"(?m)^sha256sums=\(\)$", "sha256sums=('SKIP')", text, count=1)
p.write_text(text, encoding="utf-8")
PY

    podman run --rm --arch amd64 --security-opt label=disable \
        --env "SOURCE_DATE_EPOCH=${SOURCE_EPOCH}" \
        --volume "${stage}:/work:Z" \
        docker.io/library/archlinux:base \
        bash -euxo pipefail -c '
            sed -i "s/^#DisableSandbox/DisableSandbox/" /etc/pacman.conf || true
            grep -q "^DisableSandbox" /etc/pacman.conf || sed -i "/^\[options\]/a DisableSandbox" /etc/pacman.conf
            pacman -Syu --noconfirm --needed base-devel python python-dbus python-gobject git
            useradd -m builder
            cp -a /work/. /home/builder/
            chown -R builder:builder /home/builder
            su - builder -c "cd /home/builder && SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH} makepkg -df --noconfirm"
            cp /home/builder/monitorize-vkms-*.pkg.tar.zst /work/
        '

    local pkg
    pkg="$(find "${stage}" -maxdepth 1 -name 'monitorize-vkms-*.pkg.tar.zst' ! -name '*-debug-*' | head -n 1)"
    [[ -n "${pkg}" && -s "${pkg}" ]] || { echo "error: Arch package missing" >&2; exit 1; }
    cp "${pkg}" "${OUT_DIR}/$(basename "${pkg}")"
    echo "    Built: ${OUT_DIR}/$(basename "${pkg}")"
}

build_rpm() {
    local flavor="$1"
    local image="$2"
    echo "==> Building monitorize-vkms ${VERSION} RPM for ${flavor} (noarch)"
    local stage="${WORK_DIR}/rpm-${flavor}"
    mkdir -p "${stage}"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
    cp "${TARBALL}" "${stage}/SOURCES/"
    cp "${ROOT_DIR}/packaging/rpm/monitorize-vkms-rpmlintrc" "${stage}/SOURCES/"
    cp "${ROOT_DIR}/packaging/rpm/monitorize-vkms.spec" "${stage}/SPECS/"

    if [[ "${flavor}" == "fedora" ]]; then
        podman run --rm --arch amd64 --security-opt label=disable \
            --env "SOURCE_DATE_EPOCH=${SOURCE_EPOCH}" \
            --volume "${stage}:/work:Z" \
            "${image}" \
            bash -euxo pipefail -c '
                dnf -y install rpm-build make python3 python3-dbus python3-gobject systemd-rpm-macros git
                rpmbuild -bb --define "_topdir /work" /work/SPECS/monitorize-vkms.spec
            '
    else
        podman run --rm --arch amd64 --security-opt label=disable \
            --env "SOURCE_DATE_EPOCH=${SOURCE_EPOCH}" \
            --volume "${stage}:/work:Z" \
            "${image}" \
            bash -euxo pipefail -c '
                zypper --non-interactive --gpg-auto-import-keys refresh
                zypper --non-interactive install --no-recommends rpm-build python3 python3-dbus-python python3-gobject systemd-rpm-macros git-core dbus-1 polkit
                rpmbuild -bb --define "_topdir /work" /work/SPECS/monitorize-vkms.spec
            '
    fi

    local rpm
    rpm="$(find "${stage}/RPMS/noarch" -maxdepth 1 -name 'monitorize-vkms-*.noarch.rpm' | head -n 1)"
    [[ -n "${rpm}" && -s "${rpm}" ]] || { echo "error: ${flavor} RPM missing" >&2; exit 1; }
    local rel
    rel="$(awk '$1 == "Release:" { print $2; exit }' "${ROOT_DIR}/packaging/rpm/monitorize-vkms.spec" | sed 's/%{?dist}//')"
    local dest_name="monitorize-vkms-${VERSION}-${rel}-${flavor}.noarch.rpm"
    cp "${rpm}" "${OUT_DIR}/${dest_name}"
    echo "    Built: ${OUT_DIR}/${dest_name}"
}

build_deb() {
    echo "==> Building monitorize-vkms ${VERSION} DEB (all)"
    local stage="${WORK_DIR}/deb"
    mkdir -p "${stage}"
    tar -xzf "${TARBALL}" -C "${stage}"
    cp -a "${ROOT_DIR}/packaging/deb/debian" "${stage}/monitorize-vkms-${VERSION}/debian"

    podman run --rm --arch amd64 --security-opt label=disable \
        --env "SOURCE_DATE_EPOCH=${SOURCE_EPOCH}" \
        --env "DEBIAN_FRONTEND=noninteractive" \
        --volume "${stage}:/work:Z" \
        docker.io/library/debian:trixie \
        bash -euxo pipefail -c '
            apt-get update
            apt-get install -y --no-install-recommends build-essential debhelper dpkg-dev fakeroot python3 python3-dbus python3-gi git
            cd "/work/monitorize-vkms-'"${VERSION}"'"
            dpkg-buildpackage -us -uc -b
        '

    local deb
    deb="$(find "${stage}" -maxdepth 1 -name 'monitorize-vkms_*_all.deb' | head -n 1)"
    [[ -n "${deb}" && -s "${deb}" ]] || { echo "error: DEB package missing" >&2; exit 1; }
    cp "${deb}" "${OUT_DIR}/$(basename "${deb}")"
    echo "    Built: ${OUT_DIR}/$(basename "${deb}")"
}

case "${TARGET}" in
    all)
        build_arch
        build_rpm fedora registry.fedoraproject.org/fedora:44
        build_rpm opensuse-tumbleweed registry.opensuse.org/opensuse/tumbleweed:latest
        build_deb
        ;;
    arch) build_arch ;;
    fedora) build_rpm fedora registry.fedoraproject.org/fedora:44 ;;
    tumbleweed) build_rpm opensuse-tumbleweed registry.opensuse.org/opensuse/tumbleweed:latest ;;
    deb) build_deb ;;
esac

echo "monitorize-vkms packages ready in ${OUT_DIR}:"
ls -lh "${OUT_DIR}"
