import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from monitorize_vkms import kernel_build as worker


class KernelBuildTests(unittest.TestCase):
    def test_missing_headers_does_not_invoke_dkms(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(worker, 'MODULES', Path(directory)), patch.object(worker, 'save') as save, patch.object(worker, 'run') as run:
                worker.prepare('future-kernel')
                self.assertEqual(save.call_args.args[1]['state'], 'waiting_headers')
                run.assert_not_called()

    def test_compile_failure_never_installs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'future/build').mkdir(parents=True)
            (root / 'future/build/Makefile').touch()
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

    def test_prepared_artifact_is_checked_without_build_or_load(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'future/build').mkdir(parents=True)
            (root / 'future/build/Makefile').touch()
            def command(*args, **kwargs):
                if args[:3] == ('modinfo', '-k', 'future'):
                    return '/lib/modules/future/extra/monitorize_vkms.ko.xz'
                return 'future SMP'
            with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), patch.object(worker, 'fingerprint', return_value='hash'), patch.object(worker, 'signing_check'), patch.object(worker, 'save') as save, patch.object(worker, 'run', side_effect=command) as run:
                worker.prepare('future')
                self.assertEqual(save.call_args.args[1]['state'], 'prepared')
                self.assertFalse(any(call.args[0] in ('dkms', 'modprobe', 'systemctl') for call in run.call_args_list))

    def test_install_disables_modprobe_on_install_per_invocation(self):
        for installed_path in (
            '/lib/modules/future/extra/monitorize_vkms.ko.xz',
            '/lib/modules/future/updates/dkms/monitorize_vkms.ko.zst',
            '/lib/modules/future/updates/monitorize_vkms.ko.zst',
        ):
            with self.subTest(installed_path=installed_path), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'future/build').mkdir(parents=True)
                (root / 'future/build/Makefile').touch()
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
                    if args[:2] == ('modinfo', '-F'):
                        return 'future SMP'
                    return ''

                with patch.object(worker, 'MODULES', root), patch.object(worker, 'STATE', root), \
                     patch.object(worker, 'DKMS_TREE', dkms_tree), \
                     patch.object(worker, 'fingerprint', return_value='hash'), \
                     patch.object(worker, 'signing_check'), \
                     patch.object(worker, 'save') as save, \
                     patch.object(worker, 'run', side_effect=command) as run:
                    worker.prepare('future')
                    self.assertEqual(save.call_args.args[1]['state'], 'prepared')
                    install_calls = [call.args for call in run.call_args_list if call.args[:2] == ('dkms', 'install')]
                    self.assertEqual(
                        install_calls,
                        [('dkms', 'install', '-m', 'monitorize-vkms', '-v', worker.__version__,
                          '-k', 'future', '--directive', 'modprobe_on_install=')],
                    )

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
