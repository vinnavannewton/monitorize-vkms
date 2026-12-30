"""Compatible upgrades must not use the destructive removal gate."""
from pathlib import Path
import unittest
from unittest.mock import patch
from monitorize_vkms import package_maintenance as maintenance

ROOT = Path(__file__).resolve().parents[1]


class PackageUpgradeGuardTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        admission=patch('monitorize_vkms.recovery.read_gate',return_value=None)
        admission.start();self.addCleanup(admission.stop)

    def test_release_versions_match_version_file_syntax(self):
        for value, expected in [('1.0', (1, 0, 0)), ('1.0-1', (1, 0, 0)),
                                ('0.3', (0, 3, 0)), ('0.3.0-2', (0, 3, 0)),
                                ('1', None), ('1.0rc1', None), ('1.0.0.0', None)]:
            self.assertEqual(maintenance.release_version(value), expected)

    def test_compatible_forward_or_same_version_upgrade_does_not_require_disable(self):
        with patch.object(maintenance, 'installed_release', return_value=(0, 3, 0)), \
             patch.object(maintenance, 'assert_removal_safe') as removal:
            for version in ('0.3', '0.3.0', '1.0', '1.0.0', '1.0-1'):
                maintenance.assert_upgrade_safe(version)
            removal.assert_not_called()

    def test_unsupported_unknown_or_downgrade_target_keeps_removal_protection(self):
        with patch.object(maintenance, 'installed_release', return_value=(1, 0, 0)), \
             patch.object(maintenance, 'assert_removal_safe', side_effect=RuntimeError('protected')):
            for version in ('0.2.9', '0.3.0', 'unknown', None):
                with self.subTest(version=version), self.assertRaises(RuntimeError):
                    maintenance.assert_upgrade_safe(version)

    def test_source_installer_validates_then_checks_upgrade_target(self):
        main = (ROOT/'install.sh').read_text().split('main() {', 1)[1]
        self.assertLess(main.index('validate_metadata'), main.index(' pre-upgrade'))
        self.assertIn('pre-upgrade --target-version "$MODULE_PACKAGE_VERSION"', main)
        self.assertNotIn(' pre-remove', main)

    def test_native_hooks_distinguish_upgrade_from_remove(self):
        arch = (ROOT/'packaging/arch/monitorize-vkms-guard.hook').read_text()
        self.assertNotIn('Operation = Upgrade', arch)
        self.assertIn('Operation = Remove', arch)
        spec = (ROOT/'packaging/rpm/monitorize-vkms.spec').read_text()
        self.assertIn('pre-upgrade --target-version %{version}', spec.split('%pretrans',1)[1].split('%preun',1)[0])
        self.assertIn('pre-remove', spec.split('%preun',1)[1])
        self.assertIn('pre-upgrade --target-version "$2"', (ROOT/'packaging/deb/debian/prerm').read_text())

    def test_pre_remove_stops_service_and_disables_units_after_safety_check(self):
        import subprocess as sp
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ['systemctl', 'show']:
                return sp.CompletedProcess(cmd, 0, 'loaded\n', '')
            return sp.CompletedProcess(cmd, 0, '', '')

        with patch('sys.argv', ['package_maintenance.py', 'pre-remove']), \
             patch.object(maintenance.os, 'geteuid', return_value=0), \
             patch.object(maintenance, 'assert_removal_safe') as safe, \
             patch.object(maintenance.Path, 'is_dir', return_value=True), \
             patch.object(maintenance.shutil, 'which', return_value='/usr/bin/systemctl'), \
             patch.object(maintenance.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(maintenance.main(), 0)
            safe.assert_called_once()
        self.assertIn(['systemctl', 'stop', 'monitorize-vkms.service'], calls)
        self.assertIn(['systemctl', 'disable', 'monitorize-vkms-bootstrap.service'], calls)
        self.assertIn(['systemctl', 'disable', 'monitorize-vkms-kernel-build.timer'], calls)

    def test_pre_remove_cleans_old_and_dangling_dkms_without_touching_current_version(self):
        import os
        import subprocess as sp
        import tempfile
        from monitorize_vkms import __version__, kernel_build

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dkms_tree = root / 'dkms'
            dkms_tree.mkdir()

            # Live old version (e.g. surviving RPM/Arch upgrade or failed DEB new build).
            src17 = root / 'src17'
            src17.mkdir()
            (src17 / 'dkms.conf').touch()
            old_live = dkms_tree / '1.7'
            old_live.mkdir()
            (old_live / 'source').symlink_to(src17)

            # Dangling old version + slot link.
            old_dangling = dkms_tree / '1.6'
            old_dangling.mkdir()
            (old_dangling / 'source').symlink_to(root / 'src16-gone')
            dangling_slot = dkms_tree / 'kernel-k1-x86_64'
            dangling_slot.symlink_to('1.6/k1/x86_64')

            # Orphaned slot link whose version directory was already deleted.
            orphan_slot = dkms_tree / 'kernel-k0-x86_64'
            orphan_slot.symlink_to('1.5/k0/x86_64')

            # Current package version must be left to %postun/postrm/post_remove.
            src_cur = root / 'src_cur'
            src_cur.mkdir()
            (src_cur / 'dkms.conf').touch()
            current_dir = dkms_tree / __version__
            current_dir.mkdir()
            (current_dir / 'source').symlink_to(src_cur)
            current_slot = dkms_tree / 'kernel-k2-x86_64'
            current_slot.symlink_to(f'{__version__}/k2/x86_64')

            rfd, wfd = os.pipe()
            os.close(wfd)
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if cmd[:2] == ['systemctl', 'show']:
                    return sp.CompletedProcess(cmd, 0, 'loaded\n', '')
                return sp.CompletedProcess(cmd, 0, '', '')

            with patch('sys.argv', ['package_maintenance.py', 'pre-remove']), \
                 patch.object(maintenance.os, 'geteuid', return_value=0), \
                 patch.object(maintenance, 'assert_removal_safe'), \
                 patch.object(maintenance.Path, 'is_dir', return_value=True), \
                 patch.object(maintenance.shutil, 'which', side_effect=lambda name: f'/usr/bin/{name}'), \
                 patch.object(kernel_build, 'DKMS_TREE', dkms_tree), \
                 patch.object(kernel_build, 'trusted_directory'), \
                 patch.object(kernel_build, 'maintenance_lock', return_value=rfd), \
                 patch.object(maintenance.subprocess, 'run', side_effect=fake_run):
                self.assertEqual(maintenance.main(), 0)

            dkms_removes = [cmd for cmd in calls if cmd[:2] == ['dkms', 'remove']]
            self.assertEqual(dkms_removes, [
                ['dkms', 'remove', '-m', 'monitorize-vkms', '-v', '1.7', '--all'],
            ])
            self.assertFalse(old_dangling.exists())
            self.assertFalse(dangling_slot.is_symlink())
            self.assertFalse(orphan_slot.is_symlink())
            self.assertTrue(current_dir.is_dir())
            self.assertTrue(current_slot.is_symlink())

    def test_pre_remove_safety_failure_skips_dkms_cleanup(self):
        with patch('sys.argv', ['package_maintenance.py', 'pre-remove']), \
             patch.object(maintenance.os, 'geteuid', return_value=0), \
             patch.object(maintenance, 'assert_removal_safe', side_effect=RuntimeError('protected')), \
             patch.object(maintenance, '_cleanup_old_dkms_versions') as cleanup:
            with self.assertRaises(RuntimeError):
                maintenance.main()
            cleanup.assert_not_called()

    def test_try_restart_service_if_idle_respects_active_displays(self):
        import os
        import subprocess as sp
        from monitorize_vkms import kernel_build

        for idle in (True, False):
            with self.subTest(idle=idle):
                rfd, wfd = os.pipe()
                os.close(wfd)
                calls = []

                def fake_run(cmd, **kwargs):
                    calls.append(cmd)
                    return sp.CompletedProcess(cmd, 0, '', '')

                with patch.object(maintenance.Path, 'is_dir', return_value=True), \
                     patch.object(maintenance.shutil, 'which', return_value='/usr/bin/systemctl'), \
                     patch.object(kernel_build, 'maintenance_lock', return_value=rfd), \
                     patch.object(maintenance, '_service_is_idle', return_value=idle), \
                     patch.object(maintenance.subprocess, 'run', side_effect=fake_run):
                    maintenance._try_restart_service_if_idle()
                restarted = ['systemctl', 'try-restart', 'monitorize-vkms.service'] in calls
                self.assertEqual(restarted, idle)

    def test_cleanup_state_files_preserves_authorization_unless_purged(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / 'var/lib/monitorize-vkms'
            (state / 'kernel-builds').mkdir(parents=True)
            (state / 'kernel-builds/6.12.json').write_text('{}')
            (state / 'reboot-required.json').write_text('{}')
            (state / 'authorization').mkdir(parents=True)
            (state / 'authorization/1000.json').write_text('{}')

            maintenance._cleanup_state_files(root=root, purge=False)
            self.assertFalse((state / 'kernel-builds').exists())
            self.assertFalse((state / 'reboot-required.json').exists())
            self.assertTrue((state / 'authorization/1000.json').is_file())

            maintenance._cleanup_state_files(root=root, purge=True)
            self.assertFalse((state / 'authorization').exists())

    def test_shadowed_source_files_detected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for rel in (
                'etc/systemd/system/monitorize-vkms.service',
                'usr/lib/systemd/system/monitorize-vkms.service',
                'etc/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf',
                'usr/share/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf',
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('unit')
            shadowed = maintenance._shadowed_source_files(root=root)
            self.assertEqual(shadowed, [
                '/etc/systemd/system/monitorize-vkms.service',
                '/etc/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf',
            ])

    def test_post_remove_scripts_clean_state_and_only_deb_purge_removes_auth(self):
        postrm = (ROOT / 'packaging/deb/debian/postrm').read_text()
        self.assertIn('/var/lib/monitorize-vkms/kernel-builds', postrm)
        self.assertIn('/var/lib/monitorize-vkms/authorization', postrm)
        self.assertIn('purge', postrm)
        spec = (ROOT / 'packaging/rpm/monitorize-vkms.spec').read_text()
        self.assertIn('/var/lib/monitorize-vkms/kernel-builds', spec)
        self.assertNotIn('/var/lib/monitorize-vkms/authorization', spec)
        arch = (ROOT / 'packaging/arch/monitorize-vkms.install').read_text()
        self.assertIn('/var/lib/monitorize-vkms/kernel-builds', arch)
        self.assertNotIn('/var/lib/monitorize-vkms/authorization', arch)

    def test_install_and_uninstall_acquire_global_lock_before_maintenance_hooks(self):
        install_main = (ROOT / 'install.sh').read_text().split('main() {', 1)[1]
        self.assertLess(install_main.index('acquire_global_lock'), install_main.index(' pre-upgrade'))
        uninstall_main = (ROOT / 'uninstall.sh').read_text().split('main() {', 1)[1]
        self.assertEqual(uninstall_main.count(' pre-remove'), 1)
        self.assertLess(uninstall_main.index('acquire_global_lock'), uninstall_main.index(' pre-remove'))

    def test_post_install_upgrade_preserves_admin_disabled_timer_and_tolerates_containers(self):
        import subprocess as sp
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ['systemctl', 'is-enabled']:
                return sp.CompletedProcess(cmd, 1, 'disabled\n', '')
            if cmd[:2] == ['systemctl', 'daemon-reload']:
                return sp.CompletedProcess(cmd, 1, '', 'System has not been booted with systemd')
            return sp.CompletedProcess(cmd, 0, '', '')

        with patch('sys.argv', ['package_maintenance.py', 'post-install', '--upgrade']), \
             patch.object(maintenance.os, 'geteuid', return_value=0), \
             patch.object(maintenance, '_shadowed_source_files', return_value=[]), \
             patch.object(maintenance, '_post_install_running_kernel'), \
             patch.object(maintenance, '_try_restart_service_if_idle'), \
             patch.object(maintenance, '_cleanup_old_dkms_versions') as cleanup, \
             patch.object(maintenance.Path, 'is_dir', return_value=True), \
             patch.object(maintenance.shutil, 'which', side_effect=lambda name: '/usr/bin/systemctl' if name == 'systemctl' else None), \
             patch.object(maintenance.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(maintenance.main(), 0)
            cleanup.assert_not_called()
        self.assertFalse(any(cmd[:2] == ['systemctl', 'enable'] for cmd in calls))
        self.assertFalse(any(cmd[:2] == ['systemctl', 'start'] for cmd in calls))
