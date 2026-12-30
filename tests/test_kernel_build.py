import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from monitorize_vkms import kernel_build as worker

ROOT = Path(__file__).resolve().parent.parent


def _make_complete_headers(root, kernel, marker='include/generated/utsrelease.h'):
    build_dir = root / kernel / 'build'
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / 'Makefile').touch()
    marker_path = build_dir / marker
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.touch()


class KernelBuildTests(unittest.TestCase):
    def test_missing_headers_does_not_invoke_dkms(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(worker, 'MODULES', Path(directory)), patch.object(worker, 'save') as save, patch.object(worker, 'run') as run:
                worker.prepare('future-kernel')
                self.assertEqual(save.call_args.args[1]['state'], 'waiting_headers')
                run.assert_not_called()

    def test_partial_headers_without_generated_metadata_waits_for_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'future/build').mkdir(parents=True)
            (root / 'future/build/Makefile').touch()
            with patch.object(worker, 'MODULES', root), patch.object(worker, 'save') as save, patch.object(worker, 'run') as run:
                worker.prepare('future')
                self.assertEqual(save.call_args.args[1]['state'], 'waiting_headers')
                run.assert_not_called()

    def test_headers_with_auto_conf_are_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _make_complete_headers(root, 'future', marker='include/config/auto.conf')
            def command(*args, **kwargs):
                if args[:3] == ('modinfo', '-k', 'future'):
                    return '/lib/modules/future/extra/monitorize_vkms.ko.xz'
                if args[:3] == ('modinfo', '-F', 'version'):
                    return worker.__version__
                return 'future SMP'
            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), patch.object(worker, 'fingerprint', return_value='hash'), patch.object(worker, 'signing_check'), patch.object(worker, 'save') as save, patch.object(worker, 'run', side_effect=command):
                worker.prepare('future')
                self.assertEqual(save.call_args.args[1]['state'], 'prepared')

    def test_force_rebuilds_an_installed_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _make_complete_headers(root, 'future')
            artifact = root / worker.__version__ / 'future/x86_64/module/monitorize_vkms.ko'
            artifact.parent.mkdir(parents=True)
            artifact.touch()

            def command(*args, **kwargs):
                if args[:2] == ('modinfo', '-k'):
                    return '/lib/modules/future/updates/monitorize_vkms.ko'
                if args[:3] == ('modinfo', '-F', 'version'):
                    return worker.__version__
                return 'future SMP'

            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), \
                 patch.object(worker, 'DKMS_TREE', root), patch.object(worker, 'fingerprint', return_value='hash'), \
                 patch.object(worker, 'signing_check'), patch.object(worker, 'save'), \
                 patch.object(worker, 'purge_dangling_dkms_versions'), patch.object(worker, 'remove_old_dkms_versions'), \
                 patch.object(worker, 'run', side_effect=command) as run:
                self.assertTrue(worker.prepare('future', force=True)['built_now'])
                self.assertEqual([call.args[1] for call in run.call_args_list if '--force' in call.args], ['build', 'install'])

    def test_prune_only_removed_kernel_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'live').mkdir()
            for name in ('live.json', 'gone.json', '.invalid.json', 'notes'):
                (root / name).touch()
            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), patch.object(worker, 'trusted_directory'):
                self.assertEqual(worker.prune_removed_kernels(), ['gone'])
                self.assertEqual(worker.prune_removed_kernels(), [])
            self.assertEqual(sorted(item.name for item in root.iterdir()), ['.invalid.json', 'live', 'live.json', 'notes'])

    def test_compile_failure_never_installs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _make_complete_headers(root, 'future')
            def command(*args, **kwargs):
                raise RuntimeError('compile failed')
            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), patch.object(worker, 'fingerprint', return_value='hash'), patch.object(worker, 'save') as save, patch.object(worker, 'run', side_effect=command) as run:
                worker.prepare('future')
                self.assertEqual(save.call_args.args[1]['state'], 'build_failed')
                self.assertFalse(any(call.args[:2] == ('dkms', 'install') for call in run.call_args_list))
                self.assertTrue(any('future' in call.args for call in run.call_args_list))

    def test_secure_boot_disabled_does_not_request_enrollment(self):
        with patch.object(worker.Path, 'exists', return_value=True), patch.object(worker, 'run', return_value='SecureBoot disabled') as run:
            worker.signing_check('module')
            self.assertEqual(run.call_count, 1)

    def test_wrong_certificate_does_not_pass_trust(self):
        def command(*args, **kwargs):
            if args[:2] == ('mokutil', '--sb-state'):
                return 'SecureBoot enabled'
            if args[0] == 'modinfo':
                return 'AA:BB'
            return 'Subject Key Identifier: 11:22:33:44:55:66:77:88'
        with patch.object(worker.Path, 'exists', return_value=True), patch.object(worker.Path, 'is_file', return_value=True), patch.object(worker, 'run', side_effect=command) as run:
            with self.assertRaisesRegex(RuntimeError, 'enroll'):
                worker.signing_check('module')
            self.assertFalse(any(call.args[:2] == ('mokutil', '--test-key') for call in run.call_args_list))

    def test_background_probe_reports_artifact_version_and_keeps_the_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _make_complete_headers(root, 'future')
            (root / 'future.json').write_text('[]')
            module = '/lib/modules/future/updates/monitorize_vkms.ko.zst'

            def command(*args, **kwargs):
                return {'-k': module, 'vermagic': 'future SMP', 'version': '0.0'}[
                    args[1] if args[1] == '-k' else args[2]]

            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), \
                 patch.object(worker, 'fingerprint', return_value='test'), patch.object(worker, 'save') as save, \
                 patch.object(worker, 'remove_old_dkms_versions') as remove, patch.object(worker, 'run', side_effect=command):
                result = worker.prepare('future')
            self.assertEqual(result['state'], 'needs_attention')
            self.assertEqual(result['version'], '0.0')
            self.assertEqual(save.call_args.args[1]['version'], '0.0')
            self.assertIn('rebuild --kernel future --force', result['detail'])
            remove.assert_not_called()

    def test_prepared_artifact_is_checked_without_build_or_load(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _make_complete_headers(root, 'future')
            def command(*args, **kwargs):
                if args[:3] == ('modinfo', '-k', 'future'):
                    return '/lib/modules/future/extra/monitorize_vkms.ko.xz'
                if args[:3] == ('modinfo', '-F', 'version'):
                    return worker.__version__
                return 'future SMP'
            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), patch.object(worker, 'fingerprint', return_value='hash'), patch.object(worker, 'signing_check'), patch.object(worker, 'save') as save, patch.object(worker, 'run', side_effect=command) as run:
                worker.prepare('future')
                self.assertEqual(save.call_args.args[1]['state'], 'prepared')
                self.assertFalse(any(call.args[0] in ('dkms', 'modprobe', 'systemctl') for call in run.call_args_list))

    def test_install_disables_modprobe_on_install_and_post_transaction_per_invocation(self):
        for installed_path in (
            '/lib/modules/future/extra/monitorize_vkms.ko.xz',
            '/lib/modules/future/updates/dkms/monitorize_vkms.ko.zst',
            '/lib/modules/future/updates/monitorize_vkms.ko.zst',
        ):
            with self.subTest(installed_path=installed_path), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _make_complete_headers(root, 'future')
                dkms_tree = root / 'dkms'
                built = dkms_tree / worker.__version__ / 'future/x86_64/module/monitorize_vkms.ko.xz'
                built.parent.mkdir(parents=True)
                built.touch()
                installed = {'done': False}

                def command(*args, **kwargs):
                    if args[:3] == ('modinfo', '-k', 'future'):
                        if not installed['done']:
                            raise RuntimeError('not found')
                        return installed_path
                    if args[:2] == ('dkms', 'install'):
                        installed['done'] = True
                        return ''
                    if args[:3] == ('modinfo', '-F', 'version'):
                        return worker.__version__
                    if args[:2] == ('modinfo', '-F'):
                        return 'future SMP'
                    return ''

                with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), \
                     patch.object(worker, 'trusted_directory'), patch.object(worker, 'DKMS_TREE', dkms_tree), \
                     patch.object(worker, 'fingerprint', return_value='hash'), \
                     patch.object(worker, 'signing_check'), \
                     patch.object(worker, 'save') as save, \
                     patch.object(worker, 'run', side_effect=command) as run:
                    worker.prepare('future', timeout=120)
                    self.assertEqual(save.call_args.args[1]['state'], 'prepared')
                    build_calls = [call for call in run.call_args_list if call.args[:2] == ('dkms', 'build')]
                    self.assertEqual(len(build_calls), 1)
                    self.assertEqual(build_calls[0].kwargs.get('timeout'), 120)
                    install_calls = [call for call in run.call_args_list if call.args[:2] == ('dkms', 'install')]
                    self.assertEqual(
                        [call.args for call in install_calls],
                        [('dkms', 'install', '-m', 'monitorize-vkms', '-v', worker.__version__,
                          '-k', 'future', '--directive', 'modprobe_on_install=',
                          '--directive', 'post_transaction=')],
                    )
                    self.assertEqual(install_calls[0].kwargs.get('timeout'), 120)

    def test_worker_uses_shared_enrollment_check_for_matching_key(self):
        key = 'AA:BB:CC:DD:EE:FF:00:11'
        def command(*args, **kwargs):
            return 'SecureBoot enabled' if args[:2] == ('mokutil', '--sb-state') else key
        with patch.object(worker.Path, 'exists', return_value=True), patch.object(worker.Path, 'is_file', return_value=True), patch.object(worker, 'run', side_effect=command), patch.object(worker, 'check_enrollment') as enrollment:
            worker.signing_check('module')
            enrollment.assert_called_once_with(Path('/var/lib/dkms/mok.pub'))

    def test_worker_accepts_issuer_serial_sig_key(self):
        cases = (
            ('DKMS module signing key', 'serial=1A2B3C4D5E6F7081\nissuer=\n    commonName = DKMS module signing key\n', True),
            ('Custom Org Signer', 'serial=1A2B3C4D5E6F7081\nissuer=\n    organizationName = Custom Org Signer\n', True),
            ('mok@example.org', 'serial=1A2B3C4D5E6F7081\nissuer=\n    emailAddress = mok@example.org\n', True),
            ('Unexpected issuer', 'serial=1A2B3C4D5E6F7081\nissuer=\n    commonName = DKMS module signing key\n', False),
            ('Custom Org Signer', 'serial=1A2B3C4D5E6F7081\nissuer=\n    organizationName = Custom Org Signer\n    commonName = DKMS module signing key\n', False),
        )
        for signer, cert_text, should_match in cases:
            with self.subTest(signer=signer, should_match=should_match):
                def command(*args, _signer=signer, _cert_text=cert_text, **kwargs):
                    if args[:2] == ('mokutil', '--sb-state'):
                        return 'SecureBoot enabled'
                    if args[:3] == ('modinfo', '-F', 'sig_key'):
                        return '1A:2B:3C:4D:5E:6F:70:81'
                    if args[:3] == ('modinfo', '-F', 'signer'):
                        return _signer
                    return _cert_text
                with patch.object(worker.Path, 'exists', return_value=True), patch.object(worker.Path, 'is_file', return_value=True), patch.object(worker, 'run', side_effect=command), patch.object(worker, 'check_enrollment') as enrollment:
                    if should_match:
                        worker.signing_check('module')
                        enrollment.assert_called_once_with(Path('/var/lib/dkms/mok.pub'))
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'Secure Boot'):
                            worker.signing_check('module')
                        enrollment.assert_not_called()

    def test_signing_check_missing_mokutil_uses_efivar_fallback(self):
        from monitorize_vkms import secure_boot
        with tempfile.TemporaryDirectory() as directory:
            efivar = Path(directory) / 'SecureBoot'
            # Secure Boot disabled in efivar -> passes even without mokutil
            efivar.write_bytes(b'\x06\x00\x00\x00\x00')
            with patch.object(worker.Path, 'exists', return_value=True), \
                 patch.object(worker, 'run', side_effect=FileNotFoundError('mokutil')), \
                 patch.object(secure_boot, 'SECURE_BOOT_EFIVAR', efivar):
                worker.signing_check('module')

            # Secure Boot enabled in efivar -> fails closed naming mokutil
            efivar.write_bytes(b'\x06\x00\x00\x00\x01')
            with patch.object(worker.Path, 'exists', return_value=True), \
                 patch.object(worker, 'run', side_effect=FileNotFoundError('mokutil')), \
                 patch.object(secure_boot, 'SECURE_BOOT_EFIVAR', efivar):
                with self.assertRaisesRegex(RuntimeError, 'mokutil'):
                    worker.signing_check('module')

            # Efivar missing -> indeterminate -> fails closed naming mokutil
            efivar.unlink()
            with patch.object(worker.Path, 'exists', return_value=True), \
                 patch.object(worker, 'run', side_effect=FileNotFoundError('mokutil')), \
                 patch.object(secure_boot, 'SECURE_BOOT_EFIVAR', efivar):
                with self.assertRaisesRegex(RuntimeError, 'mokutil'):
                    worker.signing_check('module')

    def test_signing_check_missing_openssl_fails_closed_naming_openssl(self):
        def command(*args, **kwargs):
            if args[:2] == ('mokutil', '--sb-state'):
                return 'SecureBoot enabled'
            if args[0] == 'modinfo':
                return 'AA:BB:CC:DD:EE:FF:00:11'
            if args[0] == 'openssl':
                raise FileNotFoundError('openssl')
            raise AssertionError(args)

        with patch.object(worker.Path, 'exists', return_value=True), \
             patch.object(worker.Path, 'is_file', return_value=True), \
             patch.object(worker, 'run', side_effect=command):
            with self.assertRaisesRegex(RuntimeError, 'openssl'):
                worker.signing_check('module')

    def test_package_umask_does_not_hide_unchanged_build_records_or_expose_grants(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'monitorize-vkms/kernel-builds'
            private = state.parent / 'authorization'
            private.mkdir(parents=True, mode=0o700)
            state.parent.chmod(0o700)
            state.mkdir(mode=0o700)
            record = state / 'future.json'
            record.write_text('{"state":"prepared"}')
            record.chmod(0o600)
            with patch.object(worker, 'STATE', state), patch.object(worker, 'trusted_directory'):
                worker.save('future', {'state': 'prepared'})
            self.assertEqual(state.parent.stat().st_mode & 0o777, 0o711)
            self.assertEqual(state.stat().st_mode & 0o777, 0o755)
            self.assertEqual(record.stat().st_mode & 0o777, 0o644)
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)

    def test_save_skips_rewrite_when_only_updated_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            record = dict(kernel='6.18.0', version=worker.__version__, updated=100,
                          state='prepared', detail='ok', fingerprint='abc')
            with patch.object(worker, 'STATE', state_dir), patch.object(worker, 'trusted_directory'):
                worker.save('6.18.0', record)
                target = state_dir / '6.18.0.json'
                first_inode = target.stat().st_ino
                first_contents = target.read_text()
                worker.save('6.18.0', {**record, 'updated': 200})
                self.assertEqual(target.stat().st_ino, first_inode)
                self.assertEqual(target.read_text(), first_contents)
                worker.save('6.18.0', {**record, 'updated': 300, 'state': 'needs_attention'})
                self.assertEqual(json.loads(target.read_text())['state'], 'needs_attention')

    def test_cli_kernel_and_timeout_prepare_only_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '6.18.0').mkdir()
            (root / '6.18.1').mkdir()
            rfd, wfd = os.pipe()
            os.close(wfd)
            with patch.object(worker, 'MODULES', root), \
                 patch.object(worker.os, 'geteuid', return_value=0), \
                 patch.object(worker, 'maintenance_lock', return_value=rfd), \
                 patch.object(worker, 'trusted_directory'), \
                 patch.object(worker, 'prepare') as prepare:
                rc = worker.main(['--kernel', '6.18.1', '--timeout', '120'])
                self.assertEqual(rc, 0)
                prepare.assert_called_once_with('6.18.1', timeout=120)

    def test_cli_invalid_kernel_rejected(self):
        with self.assertRaises(ValueError):
            worker.parse_args(['--kernel', '../escape'])
        with self.assertRaises(ValueError):
            worker.parse_args(['--prune-kernel', '/etc/passwd'])

    def test_cli_prune_kernel_deletes_record_and_ignores_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            record = state_dir / '6.17.9.json'
            record.write_text('{"state": "prepared"}')
            for _ in range(2):
                rfd, wfd = os.pipe()
                os.close(wfd)
                with patch.object(worker, 'STATE', state_dir), \
                     patch.object(worker.os, 'geteuid', return_value=0), \
                     patch.object(worker, 'maintenance_lock', return_value=rfd), \
                     patch.object(worker, 'trusted_directory'):
                    rc = worker.main(['--prune-kernel', '6.17.9'])
                    self.assertEqual(rc, 0)
                    self.assertFalse(record.exists())

    def test_main_exits_zero_on_lock_contention(self):
        with patch.object(worker.os, 'geteuid', return_value=0), \
             patch.object(worker, 'maintenance_lock', side_effect=BlockingIOError('locked')), \
             patch.object(worker, 'prepare') as prepare:
            rc = worker.main(['--kernel', '6.18.1'])
            self.assertEqual(rc, 0)
            prepare.assert_not_called()

    def test_maintenance_lock_retries_until_released(self):
        rfd, wfd = os.pipe()
        os.close(wfd)
        stat_result = os.stat_result((0o100600, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        attempts = {'count': 0}

        def fake_flock(fd, flags):
            attempts['count'] += 1
            if attempts['count'] < 2:
                raise BlockingIOError('busy')

        with patch.object(worker.os, 'open', return_value=rfd), \
             patch.object(worker.os, 'fstat', return_value=stat_result), \
             patch.object(worker.fcntl, 'flock', side_effect=fake_flock), \
             patch.object(worker.time, 'sleep'):
            fd = worker.maintenance_lock(wait_seconds=1.0, poll_interval=0.01)
            self.assertEqual(fd, rfd)
            self.assertEqual(attempts['count'], 2)
            os.close(fd)

    def test_ordered_kernels_prioritizes_unprepared_newest_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('6.17.2', '6.18.10', '6.18.2', '6.19.1'):
                (root / name).mkdir()
            (root / '6.18.10/extra').mkdir(parents=True)
            (root / '6.18.10/extra/monitorize_vkms.ko.xz').touch()
            (root / '6.17.2/updates/dkms').mkdir(parents=True)
            (root / '6.17.2/updates/dkms/monitorize_vkms.ko.zst').touch()
            with patch.object(worker, 'MODULES', root):
                self.assertEqual(worker.ordered_kernels(), ['6.19.1', '6.18.2', '6.18.10', '6.17.2'])

    def test_hook_scripts_always_exit_zero_even_when_worker_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log_file = root / 'calls.log'
            failing_worker = root / 'failing_worker.py'
            failing_worker.write_text(
                'import sys\n'
                f'with open({str(log_file)!r}, "a") as f:\n'
                '    f.write(" ".join(sys.argv[1:]) + "\\n")\n'
                'raise SystemExit(1)\n'
            )

            def prepare_hook(src_rel, dst_rel):
                dst = root / dst_rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                content = (ROOT / src_rel).read_text().replace(
                    '/usr/lib/monitorize-vkms/monitorize_vkms/kernel_build.py',
                    str(failing_worker),
                )
                dst.write_text(content)
                dst.chmod(0o755)
                return dst

            fedora_hook = prepare_hook('hooks/45-monitorize-vkms.install', '45-monitorize-vkms.install')
            deb_postinst = prepare_hook('hooks/zz-monitorize-vkms-kernel', 'postinst.d/zz-monitorize-vkms')
            deb_postrm = prepare_hook('hooks/zz-monitorize-vkms-kernel', 'postrm.d/zz-monitorize-vkms')
            arch_hook = prepare_hook('hooks/monitorize-vkms-kernel-hook', 'monitorize-vkms-kernel-hook')

            for cmd in (
                [str(fedora_hook), 'add', '6.18.5-fc45'],
                [str(fedora_hook), 'remove', '6.17.1-fc45'],
                [str(deb_postinst), '6.18.5-ubuntu'],
                [str(deb_postrm), '6.17.1-ubuntu'],
                [str(arch_hook)],
            ):
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, f'{cmd} failed: {result.stderr}')

            calls = log_file.read_text().splitlines()
            self.assertEqual(calls, [
                '--kernel 6.18.5-fc45 --timeout 120',
                '--prune-kernel 6.17.1-fc45',
                '--kernel 6.18.5-ubuntu --timeout 120',
                '--prune-kernel 6.17.1-ubuntu',
                '--timeout 120',
            ])

    def test_build_timeout_is_retried_on_subsequent_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / 'state'
            headers = root / 'modules/6.18.5/build'
            (headers / 'include/generated').mkdir(parents=True)
            (headers / 'Makefile').write_text('VERSION = 6\n')
            (headers / 'include/generated/utsrelease.h').write_text('#define UTS_RELEASE "6.18.5"\n')
            calls = []

            def fake_run(*args, timeout=600):
                calls.append((args[:2], timeout))
                if args[:2] == ('modinfo', '-k'):
                    raise RuntimeError('not found')
                if args[:2] == ('dkms', 'build'):
                    raise RuntimeError('Command timed out: dkms')
                return ''

            with patch.object(worker, 'STATE', state_dir), \
                 patch.object(worker, 'MODULES', root / 'modules'), \
                 patch.object(worker, 'trusted_directory'), \
                 patch.object(worker, 'fingerprint', return_value='fp-timeout'), \
                 patch.object(worker, 'run', side_effect=fake_run):
                worker.prepare('6.18.5', timeout=120)
                first = json.loads((state_dir / '6.18.5.json').read_text())
                self.assertEqual(first['state'], 'needs_attention')
                worker.prepare('6.18.5', timeout=600)
                build_calls = [item for item in calls if item[0] == ('dkms', 'build')]
                self.assertEqual(build_calls, [(('dkms', 'build'), 120), (('dkms', 'build'), 600)])


class DanglingDkmsUpgradeTests(unittest.TestCase):
    """1.7 -> 1.8 native upgrade: the old /usr/src tree is gone before postinst."""

    def _tree(self, root, old='1.7'):
        tree = root / 'dkms'
        old_dir = tree / old
        (old_dir / 'k1' / 'x86_64' / 'module').mkdir(parents=True)
        (old_dir / 'source').symlink_to(root / 'usr-src-gone')  # dangling
        (old_dir / 'kernel-k1-x86_64').symlink_to(old_dir / 'k1' / 'x86_64')
        (old_dir / 'kernel-k0-x86_64').symlink_to(old_dir / 'k0' / 'x86_64')  # dangling
        return tree, old_dir

    def test_purge_removes_only_dangling_old_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree, old_dir = self._tree(root)
            current = tree / worker.__version__
            current.mkdir()
            (current / 'marker').touch()
            live = tree / '1.6'
            (root / 'src16').mkdir()
            (root / 'src16' / 'dkms.conf').touch()
            live.mkdir()
            (live / 'source').symlink_to(root / 'src16')
            outside = root / 'outside'
            outside.mkdir()
            (outside / 'keep').touch()
            with patch.object(worker, 'DKMS_TREE', tree), patch.object(worker, 'trusted_directory'):
                self.assertEqual(worker.purge_dangling_dkms_versions(), ['1.7'])
            self.assertFalse(old_dir.exists())
            self.assertTrue((current / 'marker').exists())
            self.assertTrue(live.exists())
            self.assertTrue((outside / 'keep').exists())

    def test_upgrade_only_unlinks_slots_pointing_into_retired_version(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, old = self._tree(Path(directory))
            (tree / 'backup').mkdir()
            relative = tree / 'kernel-k1-x86_64'
            absolute = tree / 'kernel-k2-x86_64'
            relative.symlink_to('1.7/k1/x86_64')
            absolute.symlink_to(old / 'k2' / 'x86_64')
            foreign = tree / 'kernel-k3-x86_64'
            foreign.symlink_to('backup/k3/x86_64')
            with patch.object(worker, 'DKMS_TREE', tree), patch.object(worker, 'trusted_directory'):
                worker.purge_dangling_dkms_versions()
            self.assertFalse(relative.is_symlink())
            self.assertFalse(absolute.is_symlink())
            self.assertTrue(foreign.is_symlink())
            self.assertTrue((tree / 'backup').is_dir())

    def test_purge_unlinks_orphaned_slot_links_after_version_dir_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree = root / 'dkms'
            tree.mkdir()
            (root / 'src16').mkdir()
            (root / 'src16' / 'dkms.conf').touch()
            (tree / '1.6').mkdir()
            (tree / '1.6' / 'source').symlink_to(root / 'src16')

            orphan_rel = tree / 'kernel-k1-x86_64'
            orphan_abs = tree / 'kernel-k2-x86_64'
            current_slot = tree / 'kernel-k3-x86_64'
            non_ver_slot = tree / 'kernel-k4-x86_64'
            escape_slot = tree / 'kernel-k5-x86_64'
            outside_slot = tree / 'kernel-k6-x86_64'
            live_old_slot = tree / 'kernel-k7-x86_64'

            orphan_rel.symlink_to('1.7/k1/x86_64')
            orphan_abs.symlink_to(tree / '1.7.1' / 'k2' / 'x86_64')
            current_slot.symlink_to(f'{worker.__version__}/k3/x86_64')
            non_ver_slot.symlink_to('backup/k4/x86_64')
            escape_slot.symlink_to('../1.7/k5/x86_64')
            outside_slot.symlink_to(root / 'outside' / '1.7' / 'k6' / 'x86_64')
            live_old_slot.symlink_to('1.6/k7/x86_64')

            with patch.object(worker, 'DKMS_TREE', tree), patch.object(worker, 'trusted_directory'):
                self.assertEqual(worker.purge_dangling_dkms_versions(), [])

            self.assertFalse(orphan_rel.is_symlink())
            self.assertFalse(orphan_abs.is_symlink())
            self.assertTrue(current_slot.is_symlink())
            self.assertTrue(non_ver_slot.is_symlink())
            self.assertTrue(escape_slot.is_symlink())
            self.assertTrue(outside_slot.is_symlink())
            self.assertTrue(live_old_slot.is_symlink())

    def test_prepare_purges_dangling_before_install_and_removes_live_old_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _make_complete_headers(root, 'future')
            tree, old_dir = self._tree(root)
            (root / 'src16').mkdir()
            (root / 'src16' / 'dkms.conf').touch()
            live = tree / '1.6'
            live.mkdir()
            (live / 'source').symlink_to(root / 'src16')
            built = tree / worker.__version__ / 'future/x86_64/module/monitorize_vkms.ko'
            built.parent.mkdir(parents=True)
            built.touch()
            events = []

            def command(*args, **kwargs):
                if args[:3] == ('modinfo', '-k', 'future'):
                    if ('dkms', 'install') not in events:
                        raise RuntimeError('not found')
                    return '/lib/modules/future/updates/dkms/monitorize_vkms.ko'
                if args[:2] == ('dkms', 'install'):
                    events.append(('dkms', 'install'))
                    self.assertFalse(old_dir.exists(), 'dangling old metadata must be gone before install')
                    return ''
                if args[:2] == ('dkms', 'remove'):
                    events.append(args)
                    return ''
                if args[:3] == ('modinfo', '-F', 'version'):
                    return worker.__version__
                if args[:2] == ('modinfo', '-F'):
                    return 'future SMP'
                return ''

            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), \
                 patch.object(worker, 'trusted_directory'), patch.object(worker, 'DKMS_TREE', tree), patch.object(worker, 'fingerprint', return_value='h'), \
                 patch.object(worker, 'signing_check'), patch.object(worker, 'save') as save, \
                 patch.object(worker, 'run', side_effect=command):
                worker.prepare('future', replace_older=True)
            self.assertEqual(save.call_args.args[1]['state'], 'prepared')
            removes = [event for event in events if event[:2] == ('dkms', 'remove')]
            self.assertEqual(len(removes), 1)
            self.assertIn('1.6', removes[0])
            self.assertIn('future', removes[0])
