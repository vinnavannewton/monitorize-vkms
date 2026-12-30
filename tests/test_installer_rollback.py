"""Regression checks for upgrade preservation and installer rollback ordering."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "install.sh").read_text()
UNINSTALL_SOURCE = (ROOT / "uninstall.sh").read_text()


def function(name, source=SOURCE):
    start = source.index(name + "() {")
    end = source.index("\n}\n", start) + 3
    return source[start:end]


class InstallerRollbackTest(unittest.TestCase):
    def run_shell(self, functions, body):
        with TemporaryDirectory() as directory:
            script = "set -euo pipefail\n" + "\n".join(function(name) for name in functions)
            script += "\n" + body
            result = subprocess.run(["bash", "-c", script, "test", directory],
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_source_update_checks_idle_and_restores_active_service_under_lock(self):
        main = function('main')
        self.assertLess(main.index('acquire_global_lock'), main.index('stop_idle_host_service'))
        self.assertLess(main.index('stop_idle_host_service'), main.index('remove_legacy_versions'))
        self.assertLess(main.index('restore_host_service'), main.index('INSTALL_COMMITTED=1'))
        with TemporaryDirectory() as directory:
            source = SOURCE.replace('/usr/bin/python3 -I -B "${REPOSITORY_DIR}/monitorize_vkms/managed_install.py" check-idle', 'echo idle >> "$LOG"')
            script = "\n".join(function(name, source) for name in ('stop_idle_host_service', 'restore_host_service', 'rollback_failed_install'))
            script += """

MANAGED_UPDATE=1; RESTORE_HOST_SERVICE=0; REPOSITORY_DIR="$1"
WORK_DIR=""; SYSTEM_MUTATION_STARTED=0; INSTALL_COMMITTED=0
systemctl() { echo "$1" >> "$LOG"; }
LOG="$1/events"
stop_idle_host_service
rollback_failed_install 1 || :
[[ "$(cat "$LOG")" == $'idle\nis-active\nstop\ndaemon-reload\nstart' ]]
"""
            subprocess.run(['bash', '-euc', script, 'test', directory], check=True, timeout=5)

    def test_backup_and_restore_existing_and_previously_absent_files(self):
        self.run_shell(["backup_one_target", "restore_install_targets"], '''
WORK_DIR="$1/backup"
mkdir -p "$WORK_DIR"
BACKUP_TARGETS=(); BACKUP_EXISTS=(); BOOTSTRAP_WAS_ENABLED=0
systemctl() { return 0; }
warn() { echo "$*" >&2; }
printf old > "$1/tool"
backup_one_target "$1/tool"
backup_one_target "$1/absent"
printf new > "$1/tool"
printf new > "$1/absent"
restore_install_targets
[[ "$(cat "$1/tool")" == old && ! -e "$1/absent" ]]
''')

    def test_missing_bootstrap_unit_does_not_fail_rollback(self):
        self.run_shell(["restore_install_targets"], '''
BACKUP_TARGETS=(); BACKUP_EXISTS=(); BOOTSTRAP_WAS_ENABLED=0
systemctl() { [[ "$1" == daemon-reload ]]; }
restore_install_targets
''')

    def test_usr_lib_module_paths_preserve_stock_vkms(self):
        self.run_shell(["remove_legacy_versions", "record_stock_module", "verify_installation"], '''
KERNEL=test-kernel; MODULE_NAME=monitorize_vkms; SECURE_BOOT_STATE=disabled
modinfo() {
  case "${!#}" in
    vkms) printf '/usr/lib/modules/test-kernel/kernel/drivers/gpu/drm/vkms/vkms.ko.zst\\n' ;;
    monitorize_vkms) printf '/usr/lib/modules/test-kernel/updates/monitorize_vkms.ko.zst\\n' ;;
  esac
}
dkms_versions() { :; }
depmod() { :; }
verify_module_file() { :; }
log() { :; }
die() { echo "$*" >&2; exit 1; }
remove_legacy_versions
record_stock_module
verify_installation
''')

    def test_failed_backup_never_registers_partial_snapshot(self):
        self.run_shell(["backup_one_target"], '''
WORK_DIR="$1/backup"
BACKUP_TARGETS=(); BACKUP_EXISTS=()
printf old > "$1/tool"
cp() { return 1; }
if backup_one_target "$1/tool"; then exit 1; fi
[[ ${#BACKUP_TARGETS[@]} == 0 && ${#BACKUP_EXISTS[@]} == 0 ]]
[[ "$(cat "$1/tool")" == old ]]
''')

    def test_cli_install_records_checkout_and_rollback_restores_previous_location(self):
        self.run_shell(["install_cli_and_tools", "backup_one_target", "restore_install_targets"], '''
WORK_DIR="$1/backup"
REPOSITORY_DIR="$1/source with spaces"
PYTHON_LIB_DIR="$1/lib"
CAPABILITIES_PATH="$1/capabilities.json"
mkdir -p "$WORK_DIR" "$PYTHON_LIB_DIR" "$REPOSITORY_DIR"
BACKUP_TARGETS=(); BACKUP_EXISTS=(); BOOTSTRAP_WAS_ENABLED=0
printf '/previous/checkout\\n' > "$PYTHON_LIB_DIR/source-checkout"
backup_one_target "$PYTHON_LIB_DIR"
for variable in HELPER_SOURCE HELPER_PATH AUTHORIZATION_PATH DBUS_SOURCE DBUS_PATH DBUS_UNIT_SOURCE DBUS_UNIT_PATH \\
  DBUS_ACTIVATION_SOURCE DBUS_ACTIVATION_PATH DBUS_POLICY_SOURCE DBUS_POLICY_PATH \\
  DBUS_INTERFACE_SOURCE DBUS_INTERFACE_PATH POLKIT_POLICY_SOURCE POLKIT_POLICY_PATH CLI_SOURCE CLI_PATH; do
  printf -v "$variable" '%s' "$1/unused"
done
install() { :; }
python3() { :; }
systemctl() { :; }
chown() { :; }
chmod() { :; }
log() { :; }
warn() { :; }
install_cli_and_tools
[[ "$(cat "$PYTHON_LIB_DIR/source-checkout")" == "$REPOSITORY_DIR" ]]
restore_install_targets
[[ "$(cat "$PYTHON_LIB_DIR/source-checkout")" == /previous/checkout ]]
''')

    def test_failed_build_of_registered_release_does_not_remove_kernel(self):
        self.run_shell(['install_dkms'], """
PACKAGE_NAME=monitorize-vkms; MODULE_PACKAGE_VERSION=1.6; MODULE_NAME=monitorize_vkms
KERNEL=test-kernel; TARGET_KERNEL_ATTEMPTED=0
source_matches_installed() { return 0; }
log() { :; }
dkms() {
    case "$1" in
        status) echo registered ;;
        build) return 1 ;;
        *) exit 90 ;;
    esac
}
trap '[[ "$TARGET_KERNEL_ATTEMPTED" == 0 ]] && exit 0 || exit 1' ERR
set -E
install_dkms
exit 1
""")

    def test_failed_snapshot_stage_does_not_restore_or_delete_existing_targets(self):
        self.run_shell(["rollback_failed_install"], '''
WORK_DIR="$1/backup"; mkdir "$WORK_DIR"
INSTALL_COMMITTED=0; SYSTEM_MUTATION_STARTED=0
BACKUP_TARGETS=("$1/tool"); BACKUP_EXISTS=(1)
printf old > "$1/tool"
restore_install_targets() { printf bad > "$1/tool"; }
rollback_failed_install 1
[[ "$(cat "$1/tool")" == old ]]
''')

    def test_registered_same_version_can_build_for_another_kernel(self):
        self.run_shell(["install_dkms"], '''
PACKAGE_NAME=monitorize-vkms; MODULE_PACKAGE_VERSION=0.2.4
MODULE_NAME=monitorize_vkms; KERNEL=test-kernel
NEW_PACKAGE_ADDED=0; TARGET_KERNEL_ATTEMPTED=0
CALLS="$1/calls"
dkms() {
  if [[ "$1" == status ]]; then printf 'monitorize-vkms/0.2.4, old-kernel: installed\n'
  else printf '%s\n' "$*" >> "$CALLS"; fi
}
source_matches_installed() { return 0; }
stage_dkms_source() { exit 99; }
depmod() { return 0; }
log() { return 0; }
die() { exit 99; }
install_dkms
[[ "$NEW_PACKAGE_ADDED" == 0 && "$TARGET_KERNEL_ATTEMPTED" == 1 ]]
[[ "$(cat "$CALLS")" == $'build -m monitorize-vkms -v 0.2.4 -k test-kernel\ninstall -m monitorize-vkms -v 0.2.4 -k test-kernel --directive modprobe_on_install= --directive post_transaction=' ]]
''')

    def test_same_version_reuse_compares_build_inputs_and_extra_sources(self):
        self.run_shell(["source_matches_installed"], '''
REPOSITORY_DIR="$1/repository"; SOURCE_DIR="$1/installed"
for directory in "$REPOSITORY_DIR" "$SOURCE_DIR"; do
  mkdir -p "$directory/src/vkms" "$directory/scripts"
  for file in VERSION dkms.conf src/vkms/Makefile scripts/probe-drm-atomic-api.sh src/vkms/a.c src/vkms/a.h; do
    printf original > "$directory/$file"
  done
done
source_matches_installed
printf changed > "$SOURCE_DIR/scripts/probe-drm-atomic-api.sh"
if source_matches_installed; then exit 1; fi
printf original > "$SOURCE_DIR/scripts/probe-drm-atomic-api.sh"
printf extra > "$SOURCE_DIR/src/vkms/extra.c"
if source_matches_installed; then exit 1; fi
''')

    def test_upgrade_snapshots_monitorize_owned_paths_before_mutation(self):
        main = SOURCE.split("main() {", 1)[1].split("\n}\n\nmain", 1)[0]
        self.assertLess(main.index("backup_install_targets"), main.index("remove_legacy_versions"))
        for path in ("$MODPROBE_CONFIG", "$HELPER_PATH", "$CLI_PATH", "$PYTHON_LIB_DIR",
                     "$BOOTSTRAP_UNIT_PATH", "$BOOTSTRAP_PATH", "$KERNEL_HOOK_HELPER_PATH"):
            self.assertIn(path, SOURCE)

    def test_kernel_hooks_install_and_rollback_across_distros(self):
        for family, expected_rel in (
            ("fedora", "etc/kernel/install.d/45-monitorize-vkms.install"),
            ("suse", "etc/kernel/install.d/45-monitorize-vkms.install"),
            ("debian", "etc/kernel/postinst.d/zz-monitorize-vkms"),
            ("arch", "etc/pacman.d/hooks/75-monitorize-vkms.hook"),
        ):
            with self.subTest(family=family):
                self.run_shell(["install_kernel_hooks", "backup_one_target", "restore_install_targets"], f'''
WORK_DIR="$1/backup"
mkdir -p "$WORK_DIR"
BACKUP_TARGETS=(); BACKUP_EXISTS=(); BOOTSTRAP_WAS_ENABLED=0
DISTRO_FAMILY="{family}"
KERNEL_HOOK_HELPER_SOURCE="{ROOT}/hooks/monitorize-vkms-kernel-hook"
KERNEL_HOOK_HELPER_PATH="$1/usr/libexec/monitorize-vkms/monitorize-vkms-kernel-hook"
FEDORA_KERNEL_HOOK_SOURCE="{ROOT}/hooks/45-monitorize-vkms.install"
FEDORA_KERNEL_HOOK_PATH="$1/etc/kernel/install.d/45-monitorize-vkms.install"
DEBIAN_KERNEL_HOOK_SOURCE="{ROOT}/hooks/zz-monitorize-vkms-kernel"
DEBIAN_POSTINST_HOOK_PATH="$1/etc/kernel/postinst.d/zz-monitorize-vkms"
DEBIAN_HEADER_POSTINST_HOOK_PATH="$1/etc/kernel/header_postinst.d/zz-monitorize-vkms"
DEBIAN_POSTRM_HOOK_PATH="$1/etc/kernel/postrm.d/zz-monitorize-vkms"
ARCH_ALPM_HOOK_SOURCE="{ROOT}/packaging/arch/75-monitorize-vkms.hook"
ARCH_ALPM_HOOK_PATH="$1/etc/pacman.d/hooks/75-monitorize-vkms.hook"
install() {{
  local mode="" src="" dst=""
  while (( $# )); do
    case "$1" in
      -D) shift ;;
      -o|-g) shift 2 ;;
      -m) mode="$2"; shift 2 ;;
      *) if [[ -z "$src" ]]; then src="$1"; else dst="$1"; fi; shift ;;
    esac
  done
  mkdir -p "$(dirname -- "$dst")"
  cp "$src" "$dst"
  chmod "$mode" "$dst"
}}
systemctl() {{ return 0; }}
log() {{ :; }}
warn() {{ echo "$*" >&2; }}
backup_one_target "$KERNEL_HOOK_HELPER_PATH"
backup_one_target "$1/{expected_rel}"
install_kernel_hooks
[[ -x "$KERNEL_HOOK_HELPER_PATH" && -f "$1/{expected_rel}" ]]
restore_install_targets
[[ ! -e "$KERNEL_HOOK_HELPER_PATH" && ! -e "$1/{expected_rel}" ]]
''')

    def test_failed_upgrade_restores_snapshots_before_discarding_backup_directory(self):
        rollback = SOURCE.split("rollback_failed_install() {", 1)[1].split("\n}\n\nmain", 1)[0]
        self.assertLess(rollback.index("restore_install_targets"), rollback.index('rm -rf -- "$WORK_DIR"'))
        self.assertIn("INSTALL_COMMITTED", rollback)

    def test_install_does_not_remove_prior_isolated_dkms_releases_mid_transaction(self):
        main = SOURCE.split("main() {", 1)[1].split("\n}\n\nmain", 1)[0]
        self.assertNotIn("remove_old_versions", main)
        self.assertIn("preserving it for manual repair", SOURCE)

    def test_install_ends_with_prominent_reboot_notice(self):
        main = SOURCE.split("main() {", 1)[1].split("\n}\n\nmain", 1)[0]
        self.assertLess(main.index("Standalone CLI commands:"), main.index("print_reboot_notice"))
        with TemporaryDirectory() as directory:
            script = "set -euo pipefail\n" + function("print_reboot_notice") + "\nprint_reboot_notice\n"
            result = subprocess.run(["bash", "-c", script, "test", directory],
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("PLEASE REBOOT TO APPLY CHANGES", result.stdout)
            self.assertIn("sudo reboot", result.stdout)
            self.assertNotIn("\033[", result.stdout)

    def test_dkms_versions_strips_colon_and_comma_delimiters_and_whitespace(self):
        for label, source in (("install.sh", SOURCE), ("uninstall.sh", UNINSTALL_SOURCE)):
            with self.subTest(script=label), TemporaryDirectory() as directory:
                script = (
                    "set -euo pipefail\n"
                    + function("dkms_versions", source)
                    + """
PACKAGE_NAME=monitorize-vkms
dkms() {
  cat <<'EOF'
monitorize-vkms/1.7: added
monitorize-vkms/1.8 : broken
monitorize-vkms/1.8, 6.12.0-arch1-1, x86_64: installed
monitorize-vkms/0.9, 6.11.0, x86_64: built
other-module/2.0: installed
monitorize-vkms/ : broken
EOF
}
dkms_versions
"""
                )
                result = subprocess.run(
                    ["bash", "-c", script, "test", directory],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["0.9", "1.7", "1.8"])


if __name__ == "__main__":
    unittest.main()
