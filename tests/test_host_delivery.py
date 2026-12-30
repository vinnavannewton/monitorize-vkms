import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

ROOT=Path(__file__).resolve().parents[1]


class HostDeliveryTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        admission=patch('monitorize_vkms.recovery.read_gate',return_value=None)
        admission.start();self.addCleanup(admission.stop)

    def test_stage_produces_matching_helpers_and_no_enrollment_or_service_enablement(self):
        script=ROOT/'scripts/stage-host-assets.py'
        spec=importlib.util.spec_from_file_location('stage_host',script)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with TemporaryDirectory() as directory:
            stage=Path(directory)
            mask=os.umask(0o077)
            try:module.stage_host_assets(stage)
            finally:os.umask(mask)
            helper=stage/'usr/libexec/monitorize-vkms/monitorize-vkms-helper'
            self.assertEqual((stage/'usr/libexec/monitorize-vkms/monitorize-vkms-authorization').read_bytes(), (ROOT/'monitorize_vkms/authorization_setup.py').read_bytes())
            package=stage/'usr/lib/monitorize-vkms/monitorize_vkms/helper.py'
            self.assertEqual(helper.read_bytes(),package.read_bytes())
            self.assertTrue((stage/'usr/lib/monitorize-vkms/monitorize_vkms/boot_display.py').is_file())
            for name in ('verification.py','managed_install.py'):
                self.assertEqual((stage/'usr/lib/monitorize-vkms/monitorize_vkms'/name).read_bytes(),(ROOT/'monitorize_vkms'/name).read_bytes())
            manifest=json.loads((stage/'usr/share/monitorize-vkms/capabilities.json').read_text())
            self.assertEqual(manifest['version'],(ROOT/'VERSION').read_text().strip())
            self.assertEqual(manifest['remote_login_protocols']['idle_display'],1)
            self.assertEqual(helper.stat().st_mode & 0o777,0o755)
            kernel_hook=stage/'usr/libexec/monitorize-vkms/monitorize-vkms-kernel-hook'
            self.assertEqual(kernel_hook.read_bytes(),(ROOT/'hooks/monitorize-vkms-kernel-hook').read_bytes())
            self.assertEqual(kernel_hook.stat().st_mode & 0o777,0o755)
            self.assertFalse((stage/'etc/monitorize').exists())
            self.assertFalse(list(stage.rglob('*.wants')))
            self.assertFalse(list(stage.rglob('*.ko')))
            self.assertFalse((stage/'usr/lib/systemd/system/monitorize-vkms-boot-display.service').exists())
            for path in stage.rglob('*'):
                if path.is_dir():self.assertEqual(path.stat().st_mode & 0o777,0o755)

    def test_removal_guard_rejects_enabled_or_protected_ownership(self):
        from unittest.mock import patch
        from monitorize_vkms import package_maintenance as maintenance
        virtual_login = {'enabled': True, 'desktop_backend': 'compositor', 'create_login_virtual_display': True}
        for settings,value in (({'enabled':True},None),({'enabled':False},{'protected':True}),(virtual_login,None)):
            with patch.object(maintenance,'read_enrollment',return_value=settings), \
                 patch.object(maintenance,'read_lease',return_value=value):
                with self.assertRaises(RuntimeError):maintenance.assert_removal_safe()
        for settings in (None, {'enabled': True, 'desktop_backend': 'compositor'}):
            with patch.object(maintenance,'read_enrollment',return_value=settings), \
                 patch.object(maintenance,'read_lease',return_value=None):
                maintenance.assert_removal_safe()

    def test_source_update_leaves_existing_display_remote_login_running(self):
        from unittest.mock import patch
        from monitorize_vkms import managed_install

        settings = {'enabled': True, 'desktop_backend': 'compositor'}
        with patch('monitorize_vkms.boot_runtime.read_enrollment', return_value=settings), \
             patch('monitorize_vkms.lease.read_lease', return_value=None), \
             patch('monitorize_vkms.lease.named_slots', return_value=[]), \
             patch.object(managed_install.Path, 'glob', return_value=[]), \
             patch.object(managed_install.Path, 'exists', lambda path: path.name == 'remote-login.json'), \
             patch.object(managed_install.subprocess, 'run') as run:
            self.assertIsNone(managed_install.remote_lifecycle(1000))
            managed_install.check_idle()
            run.assert_not_called()


class WlrDependencyDeliveryTests(unittest.TestCase):
    def test_native_runtime_packages_require_wlr_randr(self):
        arch=(ROOT/'packaging/arch/PKGBUILD').read_text().split('makedepends=',1)[0]
        self.assertIn("'wlr-randr'",arch.split('depends=',1)[1])
        control=(ROOT/'packaging/deb/debian/control').read_text().split('\nDepends:',1)[1]
        self.assertIn('wlr-randr',control.split('\n\n',1)[0])
        rpm=(ROOT/'packaging/rpm/monitorize-vkms.spec').read_text()
        self.assertRegex(rpm,r'(?m)^Requires:.*\bwlr-randr\b')
        self.assertIn('monitorize-vkms*.timer', rpm)
        self.assertIn('45-monitorize-vkms.install', rpm)
        rules=(ROOT/'packaging/deb/debian/rules').read_text()
        for target in ('postinst.d/zz-monitorize-vkms', 'header_postinst.d/zz-monitorize-vkms', 'postrm.d/zz-monitorize-vkms'):
            self.assertIn(target, rules)
        pkgbuild=(ROOT/'packaging/arch/PKGBUILD').read_text()
        self.assertIn('75-monitorize-vkms.hook', pkgbuild)
        alpm_hook=(ROOT/'packaging/arch/75-monitorize-vkms.hook').read_text()
        self.assertNotIn('AbortOnFail', alpm_hook)
        self.assertIn('Exec = /usr/libexec/monitorize-vkms/monitorize-vkms-kernel-hook', alpm_hook)
        timer=(ROOT/'systemd/monitorize-vkms-kernel-build.timer').read_text()
        self.assertIn('OnBootSec=2min', timer)
        self.assertIn('OnCalendar=hourly', timer)

    def test_native_runtime_packages_require_mokutil_and_openssl(self):
        arch = (ROOT / 'packaging/arch/PKGBUILD').read_text().split('makedepends=', 1)[0]
        depends = arch.split('depends=', 1)[1]
        for tool in ('mokutil', 'openssl'):
            self.assertIn(f"'{tool}'", depends)
        control = (ROOT / 'packaging/deb/debian/control').read_text().split('\nDepends:', 1)[1]
        dep_line = control.split('\n\n', 1)[0]
        for tool in ('mokutil', 'openssl'):
            self.assertRegex(dep_line, rf'\b{tool}\b')
        rpm = (ROOT / 'packaging/rpm/monitorize-vkms.spec').read_text()
        requires_lines = [line for line in rpm.splitlines() if line.startswith('Requires:')]
        self.assertGreaterEqual(len(requires_lines), 2)
        for line in requires_lines:
            if 'dkms' in line:
                self.assertRegex(line, r'\bmokutil\b')
                self.assertRegex(line, r'\bopenssl\b')
