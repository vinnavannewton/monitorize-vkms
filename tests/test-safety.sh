#!/usr/bin/env bash

set -euo pipefail

readonly ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"

assert_contains() {
	local file="$1" text="$2"
	grep -Fq -- "$text" "$file" || {
		printf 'missing safety contract in %s: %s\n' "$file" "$text" >&2
		exit 1
	}
}

assert_not_contains() {
	local file="$1" text="$2"
	if grep -Fq -- "$text" "$file"; then
		printf 'unsafe text remains in %s: %s\n' "$file" "$text" >&2
		exit 1
	fi
}

# With a script argument, bash treats subsequent paths as positional
# parameters. Parse each entry separately so every hook is actually checked.
for script in \
	"${ROOT}/install.sh" \
	"${ROOT}/uninstall.sh" \
	"${ROOT}/scripts/monitorize-vkms-bootstrap.sh" \
	"${ROOT}/scripts/verify-install.sh" \
	"${ROOT}/scripts/probe-drm-atomic-api.sh" \
	"${ROOT}/scripts/monitorize-vkms-cli" \
	"${ROOT}/hooks/45-monitorize-vkms.install" \
	"${ROOT}/hooks/zz-monitorize-vkms-kernel" \
	"${ROOT}/hooks/monitorize-vkms-kernel-hook" \
	"${ROOT}/packaging/arch/monitorize-vkms.install" \
	"${ROOT}/packaging/build-packages.sh" \
	"${ROOT}/packaging/arch/PKGBUILD"
do
    bash -n "$script"
done
for hook in postinst prerm postrm; do
    sh -n "${ROOT}/packaging/deb/debian/$hook"
done

for package_manager in dnf apt apt-get pacman zypper; do
	if grep -Eq "^[[:space:]]*(sudo[[:space:]]+)?${package_manager}[[:space:]]" "${ROOT}/install.sh"; then
		printf 'installer invokes package manager: %s\n' "$package_manager" >&2
		exit 1
	fi
done

assert_contains "${ROOT}/dkms.conf" 'BUILT_MODULE_NAME[0]="monitorize_vkms"'
assert_contains "${ROOT}/dkms.conf" 'DEST_MODULE_NAME[0]="monitorize_vkms"'
assert_contains "${ROOT}/dkms.conf" 'AUTOINSTALL="no"'
assert_contains "${ROOT}/dkms.conf" 'NO_WEAK_MODULES="yes"'
assert_contains "${ROOT}/install.sh" 'Compiling a disposable compatibility preflight before changing the system'
assert_contains "${ROOT}/install.sh" "trap 'rollback_failed_install \$?' EXIT"
assert_contains "${ROOT}/install.sh" 'mokutil --test-key'
assert_contains "${ROOT}/install.sh" 'Distro VKMS remains untouched'
assert_contains "${ROOT}/install.sh" 'Built-in VKMS remains untouched'
assert_contains "${ROOT}/install.sh" 'remove_legacy_versions'
assert_contains "${ROOT}/install.sh" 'PATH=/usr/sbin:/usr/bin:/sbin:/bin'
assert_contains "${ROOT}/install.sh" 'flock -n 9'
assert_contains "${ROOT}/uninstall.sh" 'restore_legacy_original_modules'
assert_contains "${ROOT}/monitorize_vkms/verification.py" 'Stock VKMS preserved'
assert_contains "${ROOT}/install.sh" 'install_bootstrap_service'
assert_contains "${ROOT}/install.sh" 'install_cli_and_tools'
assert_contains "${ROOT}/install.sh" 'install_kernel_hooks'
assert_contains "${ROOT}/uninstall.sh" 'remove_cli_and_tools'
assert_contains "${ROOT}/hooks/45-monitorize-vkms.install" 'exit 0'
assert_contains "${ROOT}/hooks/zz-monitorize-vkms-kernel" 'exit 0'
assert_contains "${ROOT}/hooks/monitorize-vkms-kernel-hook" 'exit 0'
assert_not_contains "${ROOT}/packaging/arch/75-monitorize-vkms.hook" 'AbortOnFail'
assert_contains "${ROOT}/packaging/io.github.vinnavannewton.monitorize-vkms.policy" 'monitorize-vkms-helper'
assert_contains "${ROOT}/packaging/io.github.vinnavannewton.monitorize-vkms.policy" 'org.freedesktop.policykit.exec.argv1">create-custom'
assert_contains "${ROOT}/packaging/io.github.vinnavannewton.monitorize-vkms.policy" 'org.freedesktop.policykit.exec.argv1">destroy'
assert_contains "${ROOT}/packaging/io.github.vinnavannewton.monitorize-vkms.policy" '<action id="io.github.vinnavannewton.monitorize-vkms.destroy">'
assert_contains "${ROOT}/packaging/io.github.vinnavannewton.monitorize-vkms.policy" '<allow_active>yes</allow_active>'
assert_not_contains "${ROOT}/install.sh" 'systemctl start monitorize-vkms-bootstrap.service'
assert_contains "${ROOT}/systemd/monitorize-vkms-bootstrap.service" 'Before=display-manager.service'
assert_contains "${ROOT}/systemd/monitorize-vkms-bootstrap.service" 'Requires=sys-kernel-config.mount'
assert_contains "${ROOT}/systemd/monitorize-vkms-bootstrap.service" 'After=sys-kernel-config.mount'
assert_contains "${ROOT}/scripts/monitorize-vkms-bootstrap.sh" "printf '1' > \"\${connector}/dynamic\""
assert_contains "${ROOT}/scripts/monitorize-vkms-bootstrap.sh" "printf '2' > \"\${connector}/status\""
assert_contains "${ROOT}/scripts/monitorize-vkms-bootstrap.sh" "printf '1' > \"\${connector}/edid_enabled\""
assert_contains "${ROOT}/scripts/monitorize-vkms-bootstrap.sh" "printf '1' > \"\${connector}/enabled\""
assert_contains "${ROOT}/scripts/monitorize-vkms-bootstrap.sh" 'find_monitorize_drm_card'
printf 'monitorize-vkms safety checks passed\n'
