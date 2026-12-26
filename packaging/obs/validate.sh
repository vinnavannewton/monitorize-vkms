#!/usr/bin/env bash
# Credential-free local validation of Monitorize VKMS OBS packaging,
# DKMS source-only contract, and weak kernel-header dependencies.

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

cd "${PROJECT_ROOT}"

echo "1. Validating OBS shell script syntax..."
bash -n \
    "${SCRIPT_DIR}/prepare.sh" \
    "${SCRIPT_DIR}/validate.sh" \
    "${SCRIPT_DIR}/sync.sh"

echo "2. Validating OBS targets.json and _constraints..."
python3 - "${SCRIPT_DIR}" <<'PYTHON'
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

obs_dir = Path(sys.argv[1])
targets = json.loads((obs_dir / 'targets.json').read_text(encoding='utf-8'))
assert targets['api_url'] == 'https://api.opensuse.org'
assert targets['package_name'] == 'monitorize-vkms'
assert targets['packaging_policy']['dkms_source_only'] is True
assert targets['packaging_policy']['precompiled_ko_shipped'] is False
assert targets['packaging_policy']['weak_header_dependencies'] is True

repos = {r['obs_repository'] for r in targets['repositories']}
expected = {
    'Arch_Extra',
    'Fedora_44',
    'Fedora_45',
    'openSUSE_Tumbleweed',
    'xUbuntu_24.04',
    'xUbuntu_26.04',
    'Debian_13',
}
assert repos == expected, f'Unexpected OBS repo set: {repos}'
ET.fromstring((obs_dir / '_constraints').read_text(encoding='utf-8'))
print('OBS targets.json and _constraints validated successfully.')
PYTHON

echo "3. Preparing OBS package sources (--working-tree) in temporary directory..."
tmp_out="$(mktemp -d)"
trap 'rm -rf "${tmp_out}"' EXIT
"${SCRIPT_DIR}/prepare.sh" --output-dir "${tmp_out}" --working-tree

pkg_dir="${tmp_out}/monitorize-vkms"
version="$(tr -d '[:space:]' < "${PROJECT_ROOT}/VERSION")"

echo "4. Verifying source tarball contains DKMS sources and zero pre-compiled .ko files..."
tar_listing="$(tar -tzf "${pkg_dir}/monitorize-vkms-${version}.tar.gz")"
grep -q '/dkms.conf$' <<<"${tar_listing}"
grep -q '/src/vkms/vkms_drv.c$' <<<"${tar_listing}"
if grep -Eq '\.ko(\.[a-z0-9]+)?$' <<<"${tar_listing}"; then
    echo "Error: pre-compiled .ko file found in OBS source tarball!" >&2
    exit 1
fi

echo "5. Validating generated Arch PKGBUILD (weak optdepends, no hard header depends)..."
bash -n "${pkg_dir}/PKGBUILD"
python3 - "${pkg_dir}/PKGBUILD" <<'PYTHON'
import re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding='utf-8')
depends_block = re.search(r'^depends=\(([^)]*)\)', text, re.MULTILINE).group(1)
assert 'dkms' in depends_block
assert 'headers' not in depends_block, f'Hard header dependency found in PKGBUILD depends: {depends_block}'
for opt in ('linux-headers', 'linux-cachyos-headers', 'linux-zen-headers', 'linux-lts-headers'):
    assert opt in text, f'Missing optdepends flavor {opt} in PKGBUILD'
assert 'monitorize-vkms-${pkgver}.tar.gz' in text
print('Arch PKGBUILD validated successfully.')
PYTHON

echo "6. Validating unified RPM spec for Fedora and openSUSE Tumbleweed..."
if command -v rpmspec >/dev/null 2>&1; then
    fedora_parsed="$(rpmspec --define "_sourcedir ${pkg_dir}" --define "fedora 45" --define "dist .fc45" -P "${pkg_dir}/monitorize-vkms.spec")"
    grep -q '^Recommends: kernel-devel$' <<<"${fedora_parsed}"
    grep -q '^Requires:.*dkms' <<<"${fedora_parsed}"
    ! grep -Eq '^Requires:.*kernel-devel' <<<"${fedora_parsed}"

    suse_parsed="$(rpmspec --define "_sourcedir ${pkg_dir}" --define "suse_version 1699" --undefine fedora -P "${pkg_dir}/monitorize-vkms.spec")"
    grep -q '^Recommends: kernel-default-devel$' <<<"${suse_parsed}"
    grep -q '^Requires:.*python3-dbus-python' <<<"${suse_parsed}"
    grep -q '^Requires:.*dkms' <<<"${suse_parsed}"
    ! grep -Eq '^Requires:.*kernel-default-devel' <<<"${suse_parsed}"
    echo "  rpmspec parsed both Fedora and openSUSE Tumbleweed specs cleanly."
else
    grep -q '^Recommends: kernel-devel$' "${pkg_dir}/monitorize-vkms.spec"
    grep -q '^Recommends: kernel-default-devel$' "${pkg_dir}/monitorize-vkms.spec"
fi

echo "7. Validating Debian/Ubuntu .dsc and weak Recommends..."
dsc="${pkg_dir}/monitorize-vkms.dsc"
test -s "${dsc}"
grep -q '^Format: 3.0 (quilt)$' "${dsc}"
grep -q '^Source: monitorize-vkms$' "${dsc}"
grep -q '^Architecture: all$' "${dsc}"
grep -q '^Build-Depends:' "${dsc}"
grep -q '^Recommends: linux-headers-generic | linux-headers-amd64$' "${PROJECT_ROOT}/packaging/deb/debian/control"
! grep -Eq '^Depends:.*linux-headers' "${PROJECT_ROOT}/packaging/deb/debian/control"

test -s "${pkg_dir}/obs-manifest.json"
echo "All Monitorize VKMS OBS preparation and validation checks passed."
