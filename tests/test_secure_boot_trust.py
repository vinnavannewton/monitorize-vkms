import subprocess
import unittest
from unittest.mock import Mock, patch
from monitorize_vkms import secure_boot

CERT = '/var/lib/dkms/mok.pub'


class EnrollmentTests(unittest.TestCase):
    def result(self, code, stdout, stderr=''):
        return Mock(returncode=code, stdout=stdout, stderr=stderr)

    def test_accepts_enrolled_zero_and_fedora_one(self):
        for code in (0, 1):
            with self.subTest(code=code):
                execute = Mock(return_value=self.result(code, CERT+' is already enrolled\n'))
                secure_boot.check_enrollment(CERT, execute=execute)
                self.assertEqual(execute.call_args.kwargs['env']['LC_ALL'], 'C')

    def test_opensuse_accepts_positive_enrollment_with_keyring_warning(self):
        warning = 'Failed to access kernel trusted keyring: Required key not available'
        execute = Mock(return_value=self.result(0, CERT+' is already enrolled', warning))
        secure_boot.check_enrollment(CERT, execute=execute)
        execute.return_value.stdout = CERT+' is not enrolled'
        with self.assertRaisesRegex(RuntimeError, 'enrollment check failed'):
            secure_boot.check_enrollment(CERT, execute=execute)

    def test_serial_match_requires_the_issuer_name(self):
        certificate = ('serial=AABBCCDDEEFF0011\nissuer=\n'
                       '    commonName = DKMS signing key\n'
                       '    11:22:33:44:55:66:77:88')
        for signer in ('DKMS signing key', 'Unexpected issuer'):
            with self.subTest(signer=signer):
                def command(args, **kwargs):
                    if args[0] == 'openssl':
                        return Mock(stdout=certificate)
                    return Mock(stdout=signer if args[2] == 'signer' else 'AA:BB:CC:DD:EE:FF:00:11')
                with patch.object(secure_boot.Path, 'is_file', return_value=True), \
                     patch.object(secure_boot.subprocess, 'run', side_effect=command), \
                     patch.object(secure_boot, 'check_enrollment') as enrollment:
                    if signer == 'DKMS signing key':
                        secure_boot.require_trusted_module('module')
                        enrollment.assert_called_once_with(CERT)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'matches'):
                            secure_boot.require_trusted_module('module')
                        enrollment.assert_not_called()

    def test_issuer_signer_falls_back_to_org_and_email(self):
        self.assertEqual(
            secure_boot.issuer_signer('issuer=\n    organizationName = Org Key\n    commonName = CN Key\n'),
            'CN Key',
        )
        self.assertEqual(
            secure_boot.issuer_signer('issuer=\n    organizationName = Org Key\n    emailAddress = a@b.c\n'),
            'Org Key',
        )
        self.assertEqual(
            secure_boot.issuer_signer('issuer=\n    emailAddress = a@b.c\n'),
            'a@b.c',
        )
        self.assertEqual(secure_boot.issuer_signer('issuer=\n    countryName = US\n'), '')

    def test_rejects_non_enrollment_unknown_and_errors(self):
        for code, output, error in [(1, CERT+' is not enrolled', ''),
                                    (0, CERT+' is blocked in dbx', ''),
                                    (1, '', ''), (1, 'unrecognized result', ''),
                                    (2, CERT+' is already enrolled', ''),
                                    (1, CERT+' is already enrolled', 'EFI read failure')]:
            with self.subTest(output=output, code=code):
                with self.assertRaisesRegex(RuntimeError, 'enrollment check failed'):
                    secure_boot.check_enrollment(CERT, execute=Mock(return_value=self.result(code, output, error)))

    def test_wrong_certificate_never_tests_enrollment(self):
        def command(args, **kwargs):
            return Mock(stdout='AA:BB:CC:DD:EE:FF:00:11' if args[0]=='modinfo'
                        else '11:22:33:44:55:66:77:88')
        with patch.object(secure_boot.Path, 'is_file', return_value=True), patch.object(secure_boot.subprocess, 'run', side_effect=command), patch.object(secure_boot, 'check_enrollment') as enrollment:
            with self.assertRaisesRegex(RuntimeError, 'matches'):
                secure_boot.require_trusted_module('module')
            enrollment.assert_not_called()

    def test_matching_certificate_is_tested(self):
        key='AA:BB:CC:DD:EE:FF:00:11'
        with patch.object(secure_boot.Path, 'is_file', return_value=True), patch.object(secure_boot.subprocess, 'run', return_value=Mock(stdout=key)), patch.object(secure_boot, 'check_enrollment') as enrollment:
            secure_boot.require_trusted_module('module')
            enrollment.assert_called_once_with(CERT)

    def test_actual_process_enrolled_with_status_one(self):
        import os
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'mokutil'
            executable.write_text('#!/bin/sh\nprintf "%s is already enrolled\\n" "$2"\nexit 1\n')
            executable.chmod(0o755)
            with patch.dict(os.environ, {'PATH': directory + os.pathsep + os.environ['PATH']}):
                secure_boot.check_enrollment(CERT)

    def test_dkms_framework_conf_and_dropins_parsed_without_shell_eval(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'etc/dkms/framework.conf.d').mkdir(parents=True)
            (root / 'etc/dkms/framework.conf').write_text(
                '# comment\n'
                'mok_certificate="/etc/custom/first.der"\n'
                'mok_certificate=$HOME/ignored.der\n'
                'mok_certificate=relative/ignored.der\n'
            )
            (root / 'etc/dkms/framework.conf.d/10-local.conf').write_text(
                "mok_certificate = '/etc/custom/second.pem' # trailing\n"
            )
            certs = secure_boot.dkms_mok_certificates(root=root)
            self.assertEqual(certs[0], '/etc/custom/second.pem')
            self.assertEqual(certs[1], '/etc/custom/first.der')
            self.assertIn('/var/lib/dkms/mok.pub', certs)
            self.assertIn('/var/lib/shim-signed/mok/MOK.der', certs)
            self.assertFalse(any('$HOME' in c or 'relative' in c for c in certs))

    def test_pem_fallback_and_unreadable_cert_does_not_abort_loop(self):
        key = 'AA:BB:CC:DD:EE:FF:00:11'
        certs = ('/bad/unreadable.der', '/good/mok.pem')

        def command(*args):
            if args[:3] == ('modinfo', '-F', 'sig_key'):
                return key
            if args[0] == 'openssl':
                inform = args[args.index('-inform') + 1]
                target = args[args.index('-in') + 1]
                if target == '/bad/unreadable.der':
                    raise RuntimeError('corrupt')
                if target == '/good/mok.pem' and inform == 'DER':
                    raise RuntimeError('not DER')
                if target == '/good/mok.pem' and inform == 'PEM':
                    return f'Subject Key Identifier:\n    {key}'
            raise AssertionError(args)

        with patch.object(secure_boot.Path, 'is_file', return_value=True):
            enrollment = Mock()
            matched = secure_boot.verify_module_trust(
                'module',
                run_command=command,
                enrollment_checker=enrollment,
                certificates=certs,
            )
            self.assertEqual(matched, '/good/mok.pem')
            enrollment.assert_called_once_with('/good/mok.pem')

    def test_unsigned_module_reports_explicit_diagnostic(self):
        with self.assertRaisesRegex(RuntimeError, 'unsigned'):
            secure_boot.verify_module_trust(
                'module',
                run_command=lambda *args: '',
            )

    def test_unenrolled_matching_cert_includes_exact_import_path(self):
        key = 'AA:BB:CC:DD:EE:FF:00:11'
        ubuntu_cert = '/var/lib/shim-signed/mok/MOK.der'

        def command(*args):
            if args[:3] == ('modinfo', '-F', 'sig_key'):
                return key
            return f'Subject Key Identifier:\n    {key}'

        with patch.object(secure_boot.Path, 'is_file', return_value=True):
            with self.assertRaisesRegex(RuntimeError, f'mokutil --import {ubuntu_cert}'):
                secure_boot.verify_module_trust(
                    'module',
                    run_command=command,
                    enrollment_checker=Mock(side_effect=RuntimeError('not enrolled')),
                    certificates=(ubuntu_cert,),
                )
