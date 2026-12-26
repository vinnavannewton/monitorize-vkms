"""Tests for universal running-kernel header detection, post-install, and OBS weak deps."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from monitorize_vkms import cli, kernel_build, kernel_headers, package_maintenance, verification

ROOT = Path(__file__).resolve().parents[1]


def _write_os_release(root: Path, text: str) -> None:
    target = root / 'etc/os-release'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def _make_headers(root: Path, kernel: str, *, complete: bool = True) -> Path:
    build = root / 'lib/modules' / kernel / 'build'
    build.mkdir(parents=True, exist_ok=True)
    (build / 'Makefile').write_text('VERSION = 7\n', encoding='utf-8')
    if complete:
        uts = build / 'include/generated/utsrelease.h'
        uts.parent.mkdir(parents=True, exist_ok=True)
        uts.write_text(f'#define UTS_RELEASE "{kernel}"\n', encoding='utf-8')
    return build


class KernelHeadersDetectionTests(unittest.TestCase):
    def test_present_headers_detected_for_stock_and_custom_kernels(self):
        for kernel in ('7.3.10-arch1-1', '7.3.10-custom-mykernel'):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_os_release(root, 'ID=arch\n')
                _make_headers(root, kernel, complete=True)
                info = kernel_headers.inspect_kernel_headers(kernel, root=root, version='1.6')
                self.assertTrue(info['headers_present'])
                self.assertTrue(info['makefile_present'])
                self.assertEqual(info['status'], 'ready')
                self.assertEqual(info['headers_path'], f'/lib/modules/{kernel}/build/Makefile')

    def test_incomplete_headers_without_generated_metadata_marked_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_os_release(root, 'ID=arch\n')
            _make_headers(root, '7.3.10-arch1-1', complete=False)
            info = kernel_headers.inspect_kernel_headers('7.3.10-arch1-1', root=root, version='1.6')
            self.assertFalse(info['headers_present'])
            self.assertTrue(info['makefile_present'])
            self.assertEqual(info['status'], 'incomplete')
            self.assertIn('sudo pacman -S --needed linux-headers', info['install_command'])

    def test_missing_headers_recognized_flavors_produce_exact_install_commands(self):
        cases = (
            ('ID=arch\n', '7.3.10-arch1-1', 'arch', 'linux-headers', 'sudo pacman -S --needed linux-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos', 'cachyos', 'linux-cachyos-headers', 'sudo pacman -S --needed linux-cachyos-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-lts', 'cachyos', 'linux-cachyos-lts-headers', 'sudo pacman -S --needed linux-cachyos-lts-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-bore', 'cachyos', 'linux-cachyos-bore-headers', 'sudo pacman -S --needed linux-cachyos-bore-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-lto', 'cachyos', 'linux-cachyos-lto-headers', 'sudo pacman -S --needed linux-cachyos-lto-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-bore-lto', 'cachyos', 'linux-cachyos-bore-lto-headers', 'sudo pacman -S --needed linux-cachyos-bore-lto-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-lts-lto', 'cachyos', 'linux-cachyos-lts-lto-headers', 'sudo pacman -S --needed linux-cachyos-lts-lto-headers'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-gcc', 'cachyos', 'linux-cachyos-gcc-headers', 'sudo pacman -S --needed linux-cachyos-gcc-headers'),
            ('ID=arch\n', '6.14.2-zen1-1-zen', 'zen', 'linux-zen-headers', 'sudo pacman -S --needed linux-zen-headers'),
            ('ID=arch\n', '6.12.20-1-lts', 'lts', 'linux-lts-headers', 'sudo pacman -S --needed linux-lts-headers'),
            ('ID=arch\n', '6.14.2-hardened1-1-hardened', 'hardened', 'linux-hardened-headers', 'sudo pacman -S --needed linux-hardened-headers'),
            ('ID=fedora\n', '7.2.15-300.fc45.x86_64', 'fedora', 'kernel-devel-7.2.15-300.fc45.x86_64', 'sudo dnf install kernel-devel-7.2.15-300.fc45.x86_64'),
            ('ID=opensuse-tumbleweed\nID_LIKE="opensuse suse"\n', '6.14.0-1-default', 'suse-default', 'kernel-default-devel', 'sudo zypper install kernel-default-devel'),
            ('ID=ubuntu\nID_LIKE=debian\n', '6.14.0-20-generic', 'ubuntu', 'linux-headers-6.14.0-20-generic', 'sudo apt install linux-headers-6.14.0-20-generic'),
            ('ID=debian\n', '6.12.20+deb13-amd64', 'debian', 'linux-headers-6.12.20+deb13-amd64', 'sudo apt install linux-headers-6.12.20+deb13-amd64'),
        )
        for os_release, kernel, expected_flavor, expected_pkg, expected_cmd in cases:
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_os_release(root, os_release)
                info = kernel_headers.inspect_kernel_headers(kernel, root=root, version='1.6')
                self.assertFalse(info['headers_present'])
                self.assertEqual(info['status'], 'missing')
                self.assertTrue(info['recognized'])
                self.assertFalse(info['custom_kernel'])
                self.assertEqual(info['flavor'], expected_flavor)
                self.assertEqual(info['header_package'], expected_pkg)
                self.assertEqual(info['install_command'], expected_cmd)
                self.assertIn(expected_cmd, info['message'])

    def test_missing_headers_unrecognized_custom_kernel_gives_clear_guidance(self):
        for os_release, kernel in (
            ('ID=arch\n', '7.3.10-custom-mykernel'),
            ('ID=arch\n', '7.3.10-arch-custom'),
            ('ID=arch\n', '6.14.0-zen-custom'),
            ('ID=arch\n', '6.14.0-lts-custom'),
            ('ID=cachyos\nID_LIKE=arch\n', '6.14.2-2-cachyos-mycustom'),
            ('ID=fedora\n', '7.3.10-mybuild'),
            ('ID=ubuntu\nID_LIKE=debian\n', '6.15.0-tkg-custom'),
            ('ID=opensuse-tumbleweed\n', '6.15.0-custom'),
        ):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_os_release(root, os_release)
                info = kernel_headers.inspect_kernel_headers(kernel, root=root, version='1.6')
                self.assertFalse(info['headers_present'])
                self.assertFalse(info['recognized'])
                self.assertTrue(info['custom_kernel'])
                self.assertEqual(info['header_package'], '')
                self.assertEqual(info['install_command'], '')
                self.assertIn(kernel, info['message'])
                self.assertIn('custom kernel', info['message'].lower())
                self.assertIn('dkms install -m monitorize-vkms -v 1.6', info['message'])
                notice = kernel_headers.format_missing_headers_notice(info)
                self.assertIn('DKMS sources and host services installed successfully', notice)
                self.assertIn(kernel, notice)


class PostInstallFailOpenTests(unittest.TestCase):
    def test_post_install_missing_recognized_headers_prints_command_and_never_crashes(self):
        fake_info = kernel_headers.inspect_kernel_headers(
            '6.14.2-2-cachyos', root=Path('/nonexistent-root'), version='1.6', distro_family='arch'
        )
        stderr = io.StringIO()
        with patch('monitorize_vkms.kernel_headers.inspect_kernel_headers', return_value=fake_info), \
             patch('monitorize_vkms.kernel_build.maintenance_lock', side_effect=BlockingIOError('busy')), \
             patch('monitorize_vkms.kernel_build.prepare') as prepare, \
             patch('sys.stderr', stderr):
            package_maintenance._post_install_running_kernel('1.6')
        prepare.assert_not_called()
        output = stderr.getvalue()
        self.assertIn('sudo pacman -S --needed linux-cachyos-headers', output)
        self.assertIn('DKMS sources and host services installed successfully', output)

    def test_post_install_missing_custom_kernel_headers_completes_cleanly(self):
        fake_info = kernel_headers.inspect_kernel_headers(
            '7.3.10-custom-local', root=Path('/nonexistent-root'), version='1.6', distro_family='arch'
        )
        stderr = io.StringIO()
        with patch('monitorize_vkms.kernel_headers.inspect_kernel_headers', return_value=fake_info), \
             patch('monitorize_vkms.kernel_build.maintenance_lock', side_effect=BlockingIOError('busy')), \
             patch('sys.stderr', stderr):
            package_maintenance._post_install_running_kernel('1.6')
        output = stderr.getvalue()
        self.assertIn('7.3.10-custom-local', output)
        self.assertIn('custom kernel', output.lower())
        self.assertIn('sudo monitorize-vkms rebuild', output)

    def test_post_install_present_headers_builds_and_preserves_secure_boot_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_headers(root, '7.3.10-arch1-1', complete=True)
            fake_info = kernel_headers.inspect_kernel_headers(
                '7.3.10-arch1-1', root=root, version='1.6', distro_family='arch'
            )
            rfd, wfd = __import__('os').pipe()
            __import__('os').close(wfd)
            stderr = io.StringIO()
            mok_result = {
                'state': 'needs_attention',
                'detail': 'Secure Boot: enroll the certificate matching the module signing key. Run "sudo mokutil --import /var/lib/dkms/mok.pub".',
            }
            with patch('monitorize_vkms.kernel_headers.inspect_kernel_headers', return_value=fake_info), \
                 patch('monitorize_vkms.kernel_build.maintenance_lock', return_value=rfd), \
                 patch('monitorize_vkms.kernel_build.prepare', return_value=mok_result) as prepare, \
                 patch('monitorize_vkms.package_maintenance.os.uname', return_value=type('U', (), {'release': '7.3.10-arch1-1'})()), \
                 patch('sys.stderr', stderr):
                package_maintenance._post_install_running_kernel('1.6')
            prepare.assert_called_once_with('7.3.10-arch1-1', timeout=180, replace_older=True, retry_failed=True)
            output = stderr.getvalue()
            self.assertIn('Secure Boot', output)
            self.assertIn('mokutil --import', output)

    def test_post_install_already_installed_does_not_claim_new_build_or_reboot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_headers(root, '7.3.10-arch1-1', complete=True)
            fake_info = kernel_headers.inspect_kernel_headers(
                '7.3.10-arch1-1', root=root, version='1.6', distro_family='arch'
            )
            rfd, wfd = __import__('os').pipe()
            __import__('os').close(wfd)
            stderr = io.StringIO()
            with patch('monitorize_vkms.kernel_headers.inspect_kernel_headers', return_value=fake_info), \
                 patch('monitorize_vkms.kernel_build.maintenance_lock', return_value=rfd), \
                 patch('monitorize_vkms.kernel_build.prepare', return_value={'state': 'prepared', 'built_now': False}), \
                 patch('monitorize_vkms.package_maintenance.os.uname', return_value=type('U', (), {'release': '7.3.10-arch1-1'})()), \
                 patch('sys.stderr', stderr):
                package_maintenance._post_install_running_kernel('1.6')
            output = stderr.getvalue()
            self.assertIn('already installed', output)
            self.assertNotIn('Reboot your system', output)

    def test_pre_remove_and_pre_upgrade_skip_systemctl_when_systemd_not_running(self):
        for action, extra in (('pre-remove', []), ('pre-upgrade', ['--target-version', '1.6'])):
            with self.subTest(action=action), \
                 patch('sys.argv', ['package_maintenance.py', action, *extra]), \
                 patch.object(package_maintenance.os, 'geteuid', return_value=0), \
                 patch.object(package_maintenance, 'assert_removal_safe'), \
                 patch.object(package_maintenance, 'assert_upgrade_safe'), \
                 patch.object(package_maintenance.Path, 'is_dir', return_value=False), \
                 patch.object(package_maintenance.subprocess, 'run') as sub_run:
                self.assertEqual(package_maintenance.main(), 0)
                sub_run.assert_not_called()

    def test_signing_check_enriches_matched_cert_enrollment_error_and_avoids_unmatched_hint(self):
        key = 'AA:BB:CC:DD:EE:FF:00:11'

        def matched_cmd(*args, **kwargs):
            return 'SecureBoot enabled' if args[:2] == ('mokutil', '--sb-state') else key

        with patch.object(kernel_build.Path, 'exists', return_value=True), \
             patch.object(kernel_build.Path, 'is_file', return_value=True), \
             patch.object(kernel_build, 'run', side_effect=matched_cmd), \
             patch.object(kernel_build, 'check_enrollment', side_effect=RuntimeError('Certificate enrollment check failed (exit 0): /var/lib/dkms/mok.pub is not enrolled')):
            with self.assertRaises(RuntimeError) as ctx:
                kernel_build.signing_check('module')
        msg = str(ctx.exception)
        self.assertIn('Secure Boot', msg)
        self.assertIn('sudo mokutil --import /var/lib/dkms/mok.pub', msg)

        def unmatched_cmd(*args, **kwargs):
            if args[:2] == ('mokutil', '--sb-state'):
                return 'SecureBoot enabled'
            if args[0] == 'modinfo':
                return 'AA:BB'
            return 'Subject Key Identifier: 11:22:33:44:55:66:77:88'

        with patch.object(kernel_build.Path, 'exists', return_value=True), \
             patch.object(kernel_build.Path, 'is_file', return_value=True), \
             patch.object(kernel_build, 'run', side_effect=unmatched_cmd):
            with self.assertRaises(RuntimeError) as ctx2:
                kernel_build.signing_check('module')
        self.assertIn('Secure Boot', str(ctx2.exception))
        self.assertNotIn('mokutil --import /var/lib/dkms/mok.pub', str(ctx2.exception))

    def test_prepare_returns_dict_on_waiting_headers_and_retries_build_failed_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            state_dir.mkdir()
            with patch.object(kernel_build, 'MODULES', root), \
                 patch.object(kernel_build, 'STATE', state_dir), \
                 patch.object(kernel_build, 'trusted_directory'):
                wait_res = kernel_build.prepare('7.3.10-custom-missing', replace_older=True, retry_failed=True)
                self.assertIsInstance(wait_res, dict)
                self.assertEqual(wait_res['state'], 'waiting_headers')
                self.assertFalse(wait_res['built_now'])

            _make_headers(root, '7.3.10-arch1-1', complete=True)
            (state_dir / '7.3.10-arch1-1.json').write_text(json.dumps({
                'kernel': '7.3.10-arch1-1', 'version': '1.6', 'state': 'build_failed',
                'fingerprint': 'same-fp', 'detail': 'gcc missing',
            }))
            calls = []

            def fake_run(*args, **kwargs):
                calls.append(args[:2])
                if args[:2] == ('modinfo', '-k'):
                    raise RuntimeError('not found')
                if args[:2] == ('dkms', 'build'):
                    raise RuntimeError('still failing')
                return ''

            with patch.object(kernel_build, 'MODULES', root / 'lib/modules'), \
                 patch.object(kernel_build, 'STATE', state_dir), \
                 patch.object(kernel_build, 'trusted_directory'), \
                 patch.object(kernel_build, 'fingerprint', return_value='same-fp'), \
                 patch.object(kernel_build, 'run', side_effect=fake_run):
                cached = kernel_build.prepare('7.3.10-arch1-1', retry_failed=False)
                self.assertEqual(cached['state'], 'build_failed')
                self.assertEqual(calls, [])
                retried = kernel_build.prepare('7.3.10-arch1-1', replace_older=True, retry_failed=True)
                self.assertEqual(retried['state'], 'build_failed')
                self.assertIn(('dkms', 'build'), calls)

    def test_cli_rebuild_missing_headers_prints_notice_and_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            state_dir.mkdir()
            for use_json in (False, True):
                rfd, wfd = __import__('os').pipe()
                __import__('os').close(wfd)
                stdout = io.StringIO()
                stderr = io.StringIO()
                argv = ['rebuild', '--kernel', '7.3.10-custom-missing'] + (['--json'] if use_json else [])
                with patch.object(cli.os, 'geteuid', return_value=0), \
                     patch.object(kernel_build, 'maintenance_lock', return_value=rfd), \
                     patch.object(kernel_build, 'trusted_directory'), \
                     patch.object(kernel_build, 'MODULES', root), \
                     patch.object(kernel_build, 'STATE', state_dir), \
                     patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                    rc = cli.main(argv)
                self.assertEqual(rc, 1)
                if use_json:
                    payload = json.loads(stdout.getvalue())
                    self.assertFalse(payload['success'])
                    self.assertEqual(payload['results'][0]['state'], 'waiting_headers')
                else:
                    self.assertIn('7.3.10-custom-missing', stderr.getvalue())
                    self.assertIn('sudo monitorize-vkms rebuild', stderr.getvalue())

    def test_obs_sync_rejects_partial_target_live_upload(self):
        result = subprocess.run(
            [str(ROOT / 'packaging/obs/sync.sh'), '--project', 'home:test:proj', '--target', 'rpm'],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--target all', result.stderr)

    def test_verification_reports_missing_headers_when_module_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_os_release(root, 'ID=arch\n')
            ver_file = root / 'usr/lib/monitorize-vkms/VERSION'
            ver_file.parent.mkdir(parents=True)
            ver_file.write_text('1.6\n')

            def fake_run(args, **kwargs):
                return subprocess.CompletedProcess(args, 1, '', 'not found')

            result = verification.verify(root=root, kernel='7.3.10-custom-test', run=fake_run)
            self.assertEqual(result['state'], 'needs_attention')
            self.assertIn('kernel_headers', result)
            self.assertTrue(result['kernel_headers']['custom_kernel'])
            self.assertIn('7.3.10-custom-test', result['header_warning'])
            self.assertIn('custom kernel', result['header_warning'].lower())

    def test_post_install_handles_dkms_status_exit_4_on_fresh_install(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ['dkms', 'status']:
                return subprocess.CompletedProcess(args, 4, '', 'Error! Module not found')
            return subprocess.CompletedProcess(args, 0, '', '')

        with patch('sys.argv', ['package_maintenance.py', 'post-install']), \
             patch.object(package_maintenance.os, 'geteuid', return_value=0), \
             patch.object(package_maintenance.shutil, 'which', return_value='/usr/bin/tool'), \
             patch.object(package_maintenance.Path, 'mkdir'), \
             patch.object(package_maintenance.Path, 'is_dir', return_value=False), \
             patch.object(package_maintenance.subprocess, 'run', side_effect=fake_run), \
             patch.object(package_maintenance, '_post_install_running_kernel') as post_kernel:
            rc = package_maintenance.main()
        self.assertEqual(rc, 0)
        self.assertTrue(any(c[:2] == ['dkms', 'add'] for c in calls))
        post_kernel.assert_called_once()

    def test_cli_rebuild_requires_root(self):
        stdout = io.StringIO()
        with patch.object(cli.os, 'geteuid', return_value=1000), patch('sys.stdout', stdout):
            rc = cli.main(['rebuild', '--json'])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(stdout.getvalue())['error_type'], 'permission_denied')


class WeakHeaderDependencyPackagingTests(unittest.TestCase):
    def test_packaging_uses_weak_header_deps_only(self):
        pkgbuild = (ROOT / 'packaging/arch/PKGBUILD').read_text(encoding='utf-8')
        depends_line = next(line for line in pkgbuild.splitlines() if line.startswith('depends='))
        self.assertIn("'dkms'", depends_line)
        self.assertNotIn('headers', depends_line)
        for flavor in ('linux-headers', 'linux-cachyos-headers', 'linux-zen-headers', 'linux-lts-headers'):
            self.assertIn(flavor, pkgbuild)

        spec = (ROOT / 'packaging/rpm/monitorize-vkms.spec').read_text(encoding='utf-8')
        self.assertIn('Recommends: kernel-devel', spec)
        self.assertIn('Recommends: kernel-default-devel', spec)
        for line in spec.splitlines():
            if line.startswith('Requires:'):
                self.assertNotIn('kernel-devel', line)
                self.assertNotIn('kernel-default-devel', line)

        control = (ROOT / 'packaging/deb/debian/control').read_text(encoding='utf-8')
        self.assertIn('Recommends: linux-headers-generic | linux-headers-amd64', control)
        depends_deb = next(line for line in control.splitlines() if line.startswith('Depends:'))
        self.assertIn('dkms', depends_deb)
        self.assertNotIn('linux-headers', depends_deb)


if __name__ == '__main__':
    unittest.main()
