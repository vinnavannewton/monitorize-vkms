#!/usr/bin/env bash
# Remove monitorize-vkms without unloading a module used by the current session.

set -euo pipefail
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
umask 022

readonly PACKAGE_NAME="monitorize-vkms"
readonly MODULE_NAME="monitorize_vkms"
readonly MODPROBE_CONFIG="/etc/modprobe.d/monitorize-vkms.conf"
readonly STATE_DIR="/var/lib/monitorize-vkms"
readonly CONFIG_BACKUP="${STATE_DIR}/preexisting-modprobe.conf"
readonly LOCK_PATH="/run/lock/monitorize-vkms.lock"
readonly BOOTSTRAP_PATH="/usr/libexec/monitorize-vkms/monitorize-vkms-bootstrap"
readonly BOOTSTRAP_UNIT_PATH="/etc/systemd/system/monitorize-vkms-bootstrap.service"
readonly AUTHORIZATION_PATH="/usr/libexec/monitorize-vkms/monitorize-vkms-authorization"
readonly HELPER_PATH="/usr/libexec/monitorize-vkms/monitorize-vkms-helper"
readonly DBUS_PATH="/usr/libexec/monitorize-vkms/monitorize-vkms-dbus-service"
readonly DBUS_UNIT_PATH="/etc/systemd/system/monitorize-vkms.service"
readonly DBUS_ACTIVATION_PATH="/usr/share/dbus-1/system-services/io.github.vinnavannewton.MonitorizeVkms1.service"
readonly DBUS_POLICY_PATH="/etc/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf"
readonly DBUS_INTERFACE_PATH="/usr/share/dbus-1/interfaces/io.github.vinnavannewton.MonitorizeVkms1.xml"
readonly POLKIT_POLICY_PATH="/usr/share/polkit-1/actions/io.github.vinnavannewton.monitorize-vkms.policy"
readonly CLI_PATH="/usr/bin/monitorize-vkms"
readonly PYTHON_LIB_DIR="/usr/lib/monitorize-vkms"
readonly KERNEL_HOOK_HELPER_PATH="/usr/libexec/monitorize-vkms/monitorize-vkms-kernel-hook"
readonly FEDORA_KERNEL_HOOK_PATH="/etc/kernel/install.d/45-monitorize-vkms.install"
readonly DEBIAN_POSTINST_HOOK_PATH="/etc/kernel/postinst.d/zz-monitorize-vkms"
readonly DEBIAN_HEADER_POSTINST_HOOK_PATH="/etc/kernel/header_postinst.d/zz-monitorize-vkms"
readonly DEBIAN_POSTRM_HOOK_PATH="/etc/kernel/postrm.d/zz-monitorize-vkms"
readonly ARCH_ALPM_HOOK_PATH="/etc/pacman.d/hooks/75-monitorize-vkms.hook"

log() { printf '[Monitorize VKMS] %s\n' "$*"; }
warn() { printf '[Monitorize VKMS] Warning: %s\n' "$*" >&2; }
die() { printf '[Monitorize VKMS] Error: %s\n' "$*" >&2; exit 1; }

require_root() {
	(( EUID == 0 )) || die "Please run: sudo ./uninstall.sh"
}

acquire_global_lock() {
	# Serialize registered source changes with automatic builds.
	[[ ! -L /run/lock/monitorize-vkms-maintenance.lock ]] || die 'Unsafe maintenance lock'
	if [[ -e /run/lock/monitorize-vkms-maintenance.lock ]]; then
		[[ -f /run/lock/monitorize-vkms-maintenance.lock && -O /run/lock/monitorize-vkms-maintenance.lock ]] || die 'Unsafe maintenance lock'
	fi
	(umask 077; touch /run/lock/monitorize-vkms-maintenance.lock)
	exec 8<>/run/lock/monitorize-vkms-maintenance.lock
	flock -n 8 || die 'Automatic kernel maintenance is running; retry shortly'

	if [[ -L "$LOCK_PATH" ]]; then
		die "Refusing symlinked lifecycle lock: ${LOCK_PATH}"
	fi
	if [[ ! -e "$LOCK_PATH" ]]; then
		( set -o noclobber; : >"$LOCK_PATH" ) 2>/dev/null || true
	fi
	[[ -f "$LOCK_PATH" && -O "$LOCK_PATH" ]] || die "Lifecycle lock must be a root-owned regular file: ${LOCK_PATH}"
	chmod 600 -- "$LOCK_PATH"
	exec 9<>"$LOCK_PATH"
	flock -n 9 || die "Another Monitorize VKMS installation or display operation is running"
}

dkms_versions() {
	local status line version
	status="$(dkms status -m "$PACKAGE_NAME" 2>/dev/null || true)"
	while IFS= read -r line; do
		[[ "$line" == "${PACKAGE_NAME}/"* ]] || continue
		version="${line#"${PACKAGE_NAME}/"}"
		version="${version%%[,:]*}"
		version="${version#"${version%%[![:space:]]*}"}"
		version="${version%"${version##*[![:space:]]}"}"
		[[ -n "$version" ]] || continue
		printf '%s\n' "$version"
	done <<< "$status" | sort -u
}

remove_dkms_packages() {
	local version
	while IFS= read -r version; do
		[[ -n "$version" ]] || continue
		log "Removing ${PACKAGE_NAME}/${version} from DKMS"
		dkms remove -m "$PACKAGE_NAME" -v "$version" --all
	done < <(dkms_versions)
}

restore_legacy_original_modules() {
	local origin_file stored_module original_location kernel_path kernel external_module
	[[ -d "/var/lib/dkms/${PACKAGE_NAME}/original_module" ]] || return
	warn "Recovering legacy distro VKMS backups from retained DKMS state"
	while IFS= read -r -d '' origin_file; do
		stored_module="${origin_file%.origin}"
		[[ -f "$stored_module" ]] || {
			warn "Missing stored module for ${origin_file}"
			continue
		}
		IFS= read -r original_location < "$origin_file" || continue
		case "$original_location" in
			/lib/modules/*/vkms.ko|/lib/modules/*/vkms.ko.*|/lib/modules/*/vkms.ko*) ;;
			*) warn "Refusing unexpected legacy restore target: ${original_location}"; continue ;;
		esac
		install -D -m 0644 "$stored_module" "$original_location"
		log "Restored distro module ${original_location}"
		kernel_path="${original_location#/lib/modules/}"
		kernel="${kernel_path%%/*}"
		while IFS= read -r -d '' external_module; do
			[[ "$external_module" == "$original_location" ]] && continue
			case "$external_module" in
				/lib/modules/"${kernel}"/updates/*|/lib/modules/"${kernel}"/extra/*)
					log "Removing legacy same-name replacement ${external_module}"
					rm -f -- "$external_module"
					;;
			esac
		done < <(find "/lib/modules/${kernel}" -type f -name 'vkms.ko*' -print0 2>/dev/null)
	done < <(find "/var/lib/dkms/${PACKAGE_NAME}/original_module" -type f -name '*.origin' -print0)
}

remove_orphan_custom_modules() {
	local module_file
	while IFS= read -r -d '' module_file; do
		case "$module_file" in
			/lib/modules/*/updates/*|/lib/modules/*/extra/*)
				log "Removing orphan custom module ${module_file}"
				rm -f -- "$module_file"
				;;
		esac
	done < <(find /lib/modules -type f -name "${MODULE_NAME}.ko*" -print0 2>/dev/null)
}

remove_staged_sources() {
	local path
	shopt -s nullglob
	for path in "/usr/src/${PACKAGE_NAME}-"*; do
		[[ -d "$path" ]] || continue
		case "$path" in
			"/usr/src/${PACKAGE_NAME}-"*)
				log "Removing staged source ${path}"
				rm -rf -- "$path"
				;;
		esac
	done
}

restore_modprobe_configuration() {
	if [[ -f "$CONFIG_BACKUP" ]]; then
		install -m 0644 "$CONFIG_BACKUP" "$MODPROBE_CONFIG"
		rm -f -- "$CONFIG_BACKUP"
		log "Restored pre-existing modprobe configuration"
	elif [[ -f "$MODPROBE_CONFIG" ]]; then
		if grep -Fq '# Managed by monitorize-vkms' "$MODPROBE_CONFIG" ||
			{ grep -Fq '# Monitorize creates VKMS devices through configfs' "$MODPROBE_CONFIG" &&
			  grep -Fqx 'options vkms create_default_dev=0' "$MODPROBE_CONFIG"; }; then
			rm -f -- "$MODPROBE_CONFIG"
		fi
	fi
	rm -f -- "${STATE_DIR}/reboot-required.json"
	rm -rf -- "${STATE_DIR}/kernel-builds"
	rmdir "$STATE_DIR" 2>/dev/null || true
}

remove_bootstrap_service() {
	systemctl disable --now monitorize-vkms-kernel-build.timer monitorize-vkms-kernel-build.service >/dev/null 2>&1 || true
	rm -f /usr/lib/systemd/system/monitorize-vkms-kernel-build.service /usr/lib/systemd/system/monitorize-vkms-kernel-build.timer
	if command -v systemctl >/dev/null; then
		systemctl disable monitorize-vkms-bootstrap.service >/dev/null 2>&1 || true
	fi
	rm -f -- "$BOOTSTRAP_UNIT_PATH" "$BOOTSTRAP_PATH"
	rmdir /usr/libexec/monitorize-vkms 2>/dev/null || true
	if command -v systemctl >/dev/null; then
		systemctl daemon-reload || warn 'systemd daemon-reload failed'
	fi
	log 'Removed persistent VKMS bootstrap service; the running GPU was not touched'
}

remove_cli_and_tools() {
	rm -rf -- "${STATE_DIR}/authorization"
	if command -v systemctl >/dev/null; then
		systemctl stop monitorize-vkms.service >/dev/null 2>&1 || true
	fi
	rm -f -- "/usr/libexec/monitorize-vkms/monitorize-vkms-recovery" "$KERNEL_HOOK_HELPER_PATH" "$CLI_PATH" "$POLKIT_POLICY_PATH" "$HELPER_PATH" "$AUTHORIZATION_PATH" "$DBUS_PATH" \
		"$DBUS_UNIT_PATH" "$DBUS_ACTIVATION_PATH" "$DBUS_POLICY_PATH" "$DBUS_INTERFACE_PATH" \
		"$FEDORA_KERNEL_HOOK_PATH" "$DEBIAN_POSTINST_HOOK_PATH" "$DEBIAN_HEADER_POSTINST_HOOK_PATH" "$DEBIAN_POSTRM_HOOK_PATH" "$ARCH_ALPM_HOOK_PATH"
	if command -v systemctl >/dev/null; then
		systemctl daemon-reload || warn 'systemd daemon-reload failed'
	fi
	rm -rf -- "$PYTHON_LIB_DIR"
	rmdir /usr/libexec/monitorize-vkms 2>/dev/null || true
	log "Removed standalone CLI, helper, and Polkit policy"
}

refresh_module_indexes() {
	local kernel_dir kernel
	for kernel_dir in /lib/modules/*; do
		[[ -d "$kernel_dir" ]] || continue
		kernel="${kernel_dir##*/}"
		depmod -a "$kernel" || warn "depmod failed for ${kernel}"
	done
}

verify_removal() {
	local kernel_dir kernel custom stock
	for kernel_dir in /lib/modules/*; do
		[[ -d "$kernel_dir" ]] || continue
		kernel="${kernel_dir##*/}"
		custom="$(modinfo -k "$kernel" -n "$MODULE_NAME" 2>/dev/null || true)"
		[[ -z "$custom" ]] || die "${MODULE_NAME} still resolves for ${kernel}: ${custom}"
		stock="$(modinfo -k "$kernel" -n vkms 2>/dev/null || true)"
		case "$stock" in
			"/lib/modules/${kernel}/kernel/"*|"/usr/lib/modules/${kernel}/kernel/"*) log "Distro VKMS for ${kernel}: ${stock}" ;;
			"(builtin)") log "Kernel ${kernel} provides built-in VKMS" ;;
			"") warn "Kernel ${kernel} does not expose a distro vkms module" ;;
			*) die "An external vkms replacement still resolves for ${kernel}: ${stock}" ;;
		esac
	done
}

main() {
	require_root
	/usr/bin/python3 -I "$(dirname -- "${BASH_SOURCE[0]}")/monitorize_vkms/package_maintenance.py" pre-remove
	command -v find >/dev/null || die "find is required"
	command -v depmod >/dev/null || die "depmod is required"
	command -v modinfo >/dev/null || die "modinfo is required"
	command -v flock >/dev/null || die "flock is required"
	acquire_global_lock
	/usr/bin/python3 -I "$(dirname -- "${BASH_SOURCE[0]}")/monitorize_vkms/package_maintenance.py" pre-remove
	remove_bootstrap_service
	remove_cli_and_tools
	rm -f -- /usr/share/monitorize-vkms/capabilities.json

	if command -v dkms >/dev/null; then
		remove_dkms_packages
	fi
	restore_legacy_original_modules
	remove_orphan_custom_modules
	remove_staged_sources
	restore_modprobe_configuration
	refresh_module_indexes
	verify_removal

	printf '\n==========================================\n'
	printf 'Monitorize VKMS removed successfully\n'
	printf '==========================================\n\n'
	printf 'No running module was forcibly unloaded. Reboot to finish returning to distro VKMS.\n'
}

main "$@"
