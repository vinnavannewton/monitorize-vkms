"""Shared certificate enrollment checks, including Fedora mokutil 0.7.2."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

CERTIFICATES = ('/var/lib/dkms/mok.pub', '/var/lib/shim-signed/mok/MOK.der',
                '/etc/dkms/mok.pub')
SECURE_BOOT_EFIVAR = Path(
    '/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c'
)


def read_secure_boot_efivar(efivar=None):
    """Read the UEFI SecureBoot efivar (4-byte attributes + 1-byte flag)."""
    target = SECURE_BOOT_EFIVAR if efivar is None else efivar
    try:
        data = Path(target).read_bytes()
    except OSError:
        return None
    if len(data) < 5:
        return None
    if data[4] == 1:
        return 'enabled'
    if data[4] == 0:
        return 'disabled'
    return None


def detect_secure_boot_state(*, efi_dir=Path('/sys/firmware/efi'),
                             efivar=None, run_command=None, execute=subprocess.run):
    """Return (state, mokutil_missing) where state is disabled|enabled|indeterminate."""
    if not efi_dir.exists():
        return 'disabled', False
    mokutil_missing = False
    try:
        if run_command is not None:
            output = run_command('mokutil', '--sb-state', timeout=10)
        else:
            result = execute(
                ['mokutil', '--sb-state'],
                capture_output=True, text=True, timeout=10,
                env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'},
            )
            if result.returncode != 0:
                raise RuntimeError((result.stderr or result.stdout).strip())
            output = result.stdout
        if 'SecureBoot disabled' in output:
            return 'disabled', False
        if 'SecureBoot enabled' in output:
            return 'enabled', False
    except FileNotFoundError:
        mokutil_missing = True
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    efivar_state = read_secure_boot_efivar(efivar)
    if efivar_state in ('enabled', 'disabled'):
        return efivar_state, mokutil_missing
    return 'indeterminate', mokutil_missing


def _parse_mok_certificate_file(path):
    """Parse plain key=value mok_certificate entries without shell evaluation."""
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return []
    found = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        match = re.match(r'^mok_certificate\s*=\s*(.+)$', line)
        if not match:
            continue
        value = match.group(1).strip()
        if value and value[0] in ('"', "'"):
            quote = value[0]
            end = value.find(quote, 1)
            if end == -1:
                continue
            value = value[1:end].strip()
        else:
            value = value.split('#', 1)[0].strip()
        # Reject shell variable expansions or non-absolute paths.
        if not value or not value.startswith('/') or '$' in value or '`' in value:
            continue
        found.append(value)
    return found


def dkms_mok_certificates(*, root=Path('/')):
    """Return candidate MOK certificate paths, honoring /etc/dkms/framework.conf(.d)."""
    root = Path(root)
    configured = []
    framework = root / 'etc/dkms/framework.conf'
    if framework.is_file():
        configured.extend(_parse_mok_certificate_file(framework))
    conf_dir = root / 'etc/dkms/framework.conf.d'
    if conf_dir.is_dir():
        try:
            conf_files = sorted(conf_dir.glob('*.conf'))
        except OSError:
            conf_files = []
        for conf_file in conf_files:
            if conf_file.is_file():
                configured.extend(_parse_mok_certificate_file(conf_file))
    # Last configured value takes highest precedence, followed by earlier ones and defaults.
    ordered = []
    for item in (*reversed(configured), *CERTIFICATES):
        if item not in ordered:
            ordered.append(item)
    return tuple(ordered)


def check_enrollment(certificate, *, execute=subprocess.run):
    """Require positive enrollment evidence; status 1 alone is not evidence."""
    result = execute(['mokutil', '--test-key', str(certificate)],
                     capture_output=True, text=True, timeout=10,
                     env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})
    expected = str(certificate) + ' is already enrolled'
    warning = result.stderr.strip()
    # openSUSE mokutil can confirm enrollment via the MOK list even when
    # the kernel trusted keyring is unavailable.
    keyring_unavailable = 'Failed to access kernel trusted keyring: Required key not available'
    if (result.returncode in (0, 1) and result.stdout.strip() == expected
            and (not warning or (result.returncode == 0 and warning == keyring_unavailable))):
        return
    detail = (result.stdout + '\n' + result.stderr).strip()
    raise RuntimeError(f'Certificate enrollment check failed (exit {result.returncode}): '
                       f'{detail or "no enrollment evidence"}')


def issuer_signer(text):
    """Extract the signer label kmod derives from an X.509 issuer DN."""
    for field in ('commonName', 'organizationName', 'emailAddress'):
        match = re.search(rf'^\s*{field}\s*=\s*(.+)$', text, re.MULTILINE)
        if match:
            return match[1].strip()
    return ''


def _inspect_certificate(certificate, run_command):
    """Read X.509 metadata from a DER or PEM certificate without aborting on format mismatch."""
    for fmt in ('DER', 'PEM'):
        try:
            return run_command(
                'openssl', 'x509', '-inform', fmt, '-in', str(certificate),
                '-noout', '-serial', '-issuer', '-nameopt', 'multiline',
                '-ext', 'subjectKeyIdentifier',
            )
        except FileNotFoundError:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
    return None


def verify_module_trust(module, *, root=Path('/'), run_command=None,
                        enrollment_checker=None, certificates=None, path_cls=Path):
    """Verify module signature matches an enrolled MOK certificate; return matched cert path."""
    if run_command is None:
        def run_command(*args):
            result = subprocess.run(list(args), capture_output=True, text=True, check=True, timeout=10)
            return result.stdout.strip()
    if enrollment_checker is None:
        enrollment_checker = check_enrollment

    key = run_command('modinfo', '-F', 'sig_key', module).replace(':', '').lower()
    if not key:
        raise RuntimeError(
            'Secure Boot: module is unsigned (no signature key identifier). '
            'Ensure DKMS signing is configured and openssl is installed, then rebuild.'
        )
    if not re.fullmatch(r'[0-9a-f]{16,}', key):
        raise RuntimeError(
            'Secure Boot: module has no usable signature key identifier; '
            'enroll the matching signing certificate or rebuild with DKMS signing enabled.'
        )

    candidates = dkms_mok_certificates(root=root) if certificates is None else certificates
    signer_value = None
    for name in candidates:
        candidate = path_cls(name)
        if root != Path('/') and str(name).startswith('/'):
            check_path = root / str(name).lstrip('/')
        else:
            check_path = candidate
        if not check_path.is_file():
            continue
        try:
            text = _inspect_certificate(check_path, run_command)
        except FileNotFoundError:
            raise RuntimeError(
                'Secure Boot is enabled, but required tool "openssl" is missing; '
                'install openssl and retry.'
            ) from None
        if not text:
            continue
        identifiers = re.findall(r'(?:[0-9A-Fa-f]{2}:){7,}[0-9A-Fa-f]{2}', text)
        matches_key_id = any(value.replace(':', '').lower() == key for value in identifiers)
        # kmod may report the PKCS#7 issuer and serial instead of the key ID.
        serial = re.search(r'^serial=([0-9a-f]+)$', text, re.MULTILINE | re.IGNORECASE)
        signer = issuer_signer(text)
        matches_issuer_serial = False
        if serial and signer and int(serial[1], 16) == int(key, 16):
            if signer_value is None:
                signer_value = run_command('modinfo', '-F', 'signer', module)
            matches_issuer_serial = signer_value == signer
        if matches_key_id or matches_issuer_serial:
            try:
                enrollment_checker(name)
            except FileNotFoundError:
                raise RuntimeError(
                    'Secure Boot is enabled, but required tool "mokutil" is missing; '
                    'install mokutil and retry.'
                ) from None
            except RuntimeError as exc:
                raise RuntimeError(
                    f'Secure Boot: {exc}. '
                    f'Run "sudo mokutil --import {name}", reboot, and confirm enrollment in MOK Manager '
                    '(or disable Secure Boot in firmware).'
                ) from None
            return str(name)
    raise RuntimeError(
        'Secure Boot: no known DKMS certificate matches the module signing key; '
        'enroll the matching certificate or verify custom signing configuration.'
    )


def require_trusted_module(module):
    matched = verify_module_trust(module)
    print('Secure Boot trusts matching DKMS certificate ' + matched)
    return matched


def check_secure_boot_trust(module, *, root=Path('/'), run=subprocess.run):
    """Read-only Secure Boot MOK trust check for verification and doctor."""
    root = Path(root)
    efi_dir = root / 'sys/firmware/efi'
    if not efi_dir.exists():
        return dict(
            applicable=False, passed=True, state='disabled',
            detail='Non-EFI boot', remedy='',
        )
    efivar = root / 'sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c'
    state, mokutil_missing = detect_secure_boot_state(
        efi_dir=efi_dir, efivar=efivar, execute=run,
    )
    if state == 'disabled':
        return dict(
            applicable=True, passed=True, state='disabled',
            detail='Secure Boot disabled', remedy='',
        )
    if state != 'enabled':
        detail = (
            'Cannot determine Secure Boot state: required tool "mokutil" is missing'
            if mokutil_missing else 'Cannot determine Secure Boot state'
        )
        remedy = 'Install mokutil and verify EFI Secure Boot state.' if mokutil_missing else 'Check mokutil --sb-state.'
        return dict(
            applicable=True, passed=False, state='indeterminate',
            detail=detail, remedy=remedy,
        )
    if mokutil_missing:
        missing = ['mokutil']
        if shutil.which('openssl') is None:
            missing.append('openssl')
        tools = ', '.join(missing)
        return dict(
            applicable=True, passed=False, state='enabled',
            detail=f'Secure Boot enabled, but required tool(s) missing: {tools}',
            remedy=f'Install {tools} and enroll the DKMS MOK certificate.',
        )
    if not module:
        return dict(
            applicable=True, passed=False, state='enabled',
            detail='Secure Boot enabled, but monitorize_vkms module is not installed for this kernel',
            remedy='Run: sudo monitorize-vkms rebuild',
        )

    def _run_cmd(*args):
        result = run(list(args), capture_output=True, text=True, check=False, timeout=10)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip() or f'exit {result.returncode}')
        return result.stdout.strip()

    try:
        matched = verify_module_trust(
            module,
            root=root,
            run_command=_run_cmd,
            enrollment_checker=lambda cert: check_enrollment(cert, execute=run),
        )
        return dict(
            applicable=True, passed=True, state='enabled',
            detail=f'Secure Boot trusts matching DKMS certificate {matched}',
            remedy='',
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        msg = str(exc)
        return dict(
            applicable=True, passed=False, state='enabled',
            detail=msg,
            remedy=msg,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module', required=True)
    args = parser.parse_args()
    try:
        require_trusted_module(args.module)
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
