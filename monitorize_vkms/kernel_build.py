"""Prepare installed kernels safely via fail-open hooks or background timer."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from monitorize_vkms import __version__
from monitorize_vkms.kernel_headers import inspect_kernel_headers
from monitorize_vkms.secure_boot import (
    check_enrollment,
    detect_secure_boot_state,
    verify_module_trust,
)
from monitorize_vkms.terminal_ui import get_active_progress

STATE = Path('/var/lib/monitorize-vkms/kernel-builds')
MODULES = Path('/lib/modules')
DKMS_TREE = Path('/var/lib/dkms/monitorize-vkms')
SOURCE = Path('/usr/src') / ('monitorize-vkms-' + __version__)
KERNEL_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+~-]{0,200}')
DEFAULT_TIMEOUT = 600
LOCK_WAIT_SECONDS = 5.0
LOCK_POLL_INTERVAL = 0.25


def _report_dkms_line(progress, subcommand, line):
    low = line.strip().lower()
    if not low:
        return
    if 'cleaning build area' in low:
        progress.substatus(
            'Cleaning DKMS build area...',
            percent=38 if subcommand == 'build' else 88,
        )
    elif 'building module' in low:
        progress.substatus('Compiling kernel module via DKMS...', percent=48)
    elif 'signing module' in low:
        progress.substatus('Signing monitorize_vkms kernel module...', percent=68)
    elif 'installing' in low and subcommand == 'install':
        progress.substatus('Installing monitorize_vkms kernel module...', percent=84)
    elif 'depmod' in low:
        progress.substatus('Updating kernel module dependencies (depmod)...', percent=90)


def _run_with_progress(args, timeout, progress):
    subcommand = args[1] if len(args) > 1 else ''
    process = subprocess.Popen(
        list(args),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    assert process.stdout is not None
    pipe_fd = process.stdout.fileno()
    deadline = time.monotonic() + timeout
    tail_bytes = bytearray()
    pending = ''
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise RuntimeError('Command timed out: ' + args[0])
            ready, _, _ = select.select([pipe_fd], [], [], min(0.25, remaining))
            if ready:
                chunk = os.read(pipe_fd, 4096)
                if not chunk:
                    break
                tail_bytes.extend(chunk)
                if len(tail_bytes) > 16384:
                    del tail_bytes[:-16384]
                pending += chunk.decode('utf-8', errors='replace')
                while '\n' in pending or '\r' in pending:
                    sep_n = pending.find('\n')
                    sep_r = pending.find('\r')
                    positions = [p for p in (sep_n, sep_r) if p != -1]
                    cut = min(positions)
                    line = pending[:cut]
                    pending = pending[cut + 1:]
                    _report_dkms_line(progress, subcommand, line)
            elif process.poll() is not None:
                # Drain any remaining buffered output after exit.
                while True:
                    chunk = os.read(pipe_fd, 4096)
                    if not chunk:
                        break
                    tail_bytes.extend(chunk)
                    if len(tail_bytes) > 16384:
                        del tail_bytes[:-16384]
                break
        if pending:
            _report_dkms_line(progress, subcommand, pending)
        remaining = max(0.0, deadline - time.monotonic())
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise RuntimeError('Command timed out: ' + args[0])
    finally:
        try:
            process.stdout.close()
        except OSError:
            pass
    output = tail_bytes[-8000:].decode('utf-8', errors='replace')
    if process.returncode:
        raise RuntimeError(output or str(args))
    return output.strip()


def run(*args, timeout=600):
    progress = get_active_progress()
    if progress is not None and len(args) >= 2 and args[0] == 'dkms' and args[1] in ('build', 'install'):
        return _run_with_progress(args, timeout, progress)
    with tempfile.TemporaryFile(mode='w+') as log:
        process = subprocess.Popen(list(args), stdout=log, stderr=log, start_new_session=True)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise RuntimeError('Command timed out: ' + args[0])
        log.seek(0, 2)
        log.seek(max(0, log.tell() - 8000))
        output = log.read()
        if process.returncode:
            raise RuntimeError(output or str(args))
        return output.strip()


def trusted_directory(path):
    for entry in (path, *path.parents):
        info = entry.lstat()
        if entry.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Unsafe maintenance directory: ' + str(entry))


def maintenance_lock(wait_seconds=LOCK_WAIT_SECONDS, poll_interval=LOCK_POLL_INTERVAL):
    fd = os.open('/run/lock/monitorize-vkms-maintenance.lock',
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        os.close(fd)
        raise ValueError('Unsafe maintenance lock')
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(poll_interval, remaining))
    except BaseException:
        os.close(fd)
        raise


def _state_signature(record):
    return {key: item for key, item in record.items() if key != 'updated'}


def save(kernel, value):
    STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    trusted_directory(STATE)
    # Recursive mkdir inherits the package manager's umask. Make the shared
    # state parent traversable, without exposing the private authorization tree.
    if STATE.parts[-2:] == ('monitorize-vkms', 'kernel-builds'):
        STATE.parent.chmod(stat.S_IMODE(STATE.parent.stat().st_mode) | 0o011)
    STATE.chmod(0o755)
    target = STATE / (kernel + '.json')
    if target.exists() and not target.is_symlink():
        try:
            existing = json.loads(target.read_text())
        except (OSError, ValueError):
            existing = None
        if (isinstance(existing, dict) and _state_signature(existing) == _state_signature(value)
                and stat.S_IMODE(target.stat().st_mode) == 0o644):
            return
    fd, name = tempfile.mkstemp(dir=STATE, prefix='.state-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def validate_kernel_name(kernel):
    if not isinstance(kernel, str) or not KERNEL_RE.fullmatch(kernel):
        raise ValueError('Invalid kernel version: ' + repr(kernel))
    return kernel


def headers_ready(headers):
    return (
        (headers / 'Makefile').is_file()
        and (
            (headers / 'include/generated/utsrelease.h').is_file()
            or (headers / 'include/config/auto.conf').is_file()
        )
    )


def prune_kernel(kernel):
    validate_kernel_name(kernel)
    if not STATE.exists():
        return
    trusted_directory(STATE)
    (STATE / (kernel + '.json')).unlink(missing_ok=True)


def prune_removed_kernels():
    """Remove stale STATE/*.json records for kernels no longer present under MODULES."""
    if not STATE.is_dir():
        return []
    trusted_directory(STATE)
    pruned = []
    for record in sorted(STATE.glob('*.json')):
        kernel = record.stem
        if not KERNEL_RE.fullmatch(kernel):
            continue
        present = (MODULES / kernel).is_dir() or (
            MODULES == Path('/lib/modules') and (Path('/usr/lib/modules') / kernel).is_dir()
        )
        if not present:
            try:
                record.unlink(missing_ok=True)
                pruned.append(kernel)
            except OSError:
                continue
    return pruned


def _version_sort_key(name):
    parts = re.split(r'([0-9]+)', name)
    return tuple((1, int(part)) if part.isdigit() else (0, part) for part in parts if part)


def _has_installed_module(kernel):
    base = MODULES / kernel
    return any(
        any(base.glob(pattern))
        for pattern in (
            'extra/monitorize_vkms.ko*',
            'updates/monitorize_vkms.ko*',
            'updates/dkms/monitorize_vkms.ko*',
        )
    )


def ordered_kernels():
    unprepared = []
    installed = []
    for target in MODULES.iterdir():
        if KERNEL_RE.fullmatch(target.name) and target.is_dir():
            if _has_installed_module(target.name):
                installed.append(target.name)
            else:
                unprepared.append(target.name)
    unprepared.sort(key=_version_sort_key, reverse=True)
    installed.sort(key=_version_sort_key, reverse=True)
    return unprepared + installed


def fingerprint(headers):
    digest = hashlib.sha256()
    for path in sorted(SOURCE.rglob('*')):
        if path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise ValueError('Unsafe registered source: ' + str(path))
        if path.is_file():
            digest.update(str(path.relative_to(SOURCE)).encode())
            digest.update(path.read_bytes())
    for relative in ('Makefile', 'include/generated/utsrelease.h', 'Module.symvers'):
        path = headers / relative
        digest.update(path.read_bytes() if path.is_file() else b'missing')
    return digest.hexdigest()


def signing_check(module):
    state, mokutil_missing = detect_secure_boot_state(
        efi_dir=Path('/sys/firmware/efi'),
        run_command=run,
    )
    if state == 'disabled':
        return
    if state != 'enabled':
        if mokutil_missing:
            raise RuntimeError(
                'Cannot determine Secure Boot trust state: required tool "mokutil" is missing; '
                'install mokutil and retry.'
            )
        raise RuntimeError('Cannot determine Secure Boot trust state')
    if mokutil_missing:
        missing = ['mokutil']
        if shutil.which('openssl') is None:
            missing.append('openssl')
        tools = ', '.join(missing)
        raise RuntimeError(
            f'Secure Boot is enabled, but required tool(s) are missing: {tools}; '
            f'install {tools} and retry.'
        )
    verify_module_trust(
        module,
        run_command=lambda *args: run(*args, timeout=10),
        enrollment_checker=lambda cert: check_enrollment(Path(cert)),
        path_cls=Path,
    )


_DKMS_VERSION_RE = re.compile(r'[0-9]+(?:\.[0-9]+){1,2}')


def _old_dkms_versions():
    """Registered DKMS versions other than the one this package ships."""
    try:
        trusted_directory(DKMS_TREE)
        entries = sorted(DKMS_TREE.iterdir())
    except FileNotFoundError:
        return []
    return [entry for entry in entries
            if entry.name != __version__ and not entry.is_symlink() and entry.is_dir()
            and _DKMS_VERSION_RE.fullmatch(entry.name)]


def purge_dangling_dkms_versions():
    """Drop DKMS metadata of old versions whose source was deleted by a package upgrade.

    DEB upgrades delete /usr/src/monitorize-vkms-<old> before postinst; the
    leftover <tree>/<old>/source symlink dangles, so `dkms install <new>` aborts
    while uninstalling <old> (read_conf_or_die). Only metadata strictly inside
    DKMS_TREE is removed; installed modules under /lib/modules are untouched, so
    a working module survives until its replacement is installed.
    """
    removed = []
    for entry in _old_dkms_versions():
        try:
            (entry / 'source' / 'dkms.conf').stat()
            continue
        except FileNotFoundError:
            if (entry / 'source').exists() and not (entry / 'source').is_symlink():
                continue
        # DKMS keeps kernel slots alongside the version directories.
        # Match the literal version prefix without following foreign links.
        for link in DKMS_TREE.glob('kernel-*-*'):
            if not link.is_symlink():
                continue
            target = link.readlink()
            if not target.is_absolute():
                target = DKMS_TREE / target
            if target.is_relative_to(entry) and '..' not in target.parts:
                link.unlink()
        shutil.rmtree(entry)
        removed.append(entry.name)
    try:
        trusted_directory(DKMS_TREE)
        links = list(DKMS_TREE.glob('kernel-*-*'))
    except FileNotFoundError:
        return removed
    for link in links:
        if not link.is_symlink():
            continue
        target = link.readlink()
        if not target.is_absolute():
            target = DKMS_TREE / target
        if '..' in target.parts or not target.is_relative_to(DKMS_TREE):
            continue
        rel = target.relative_to(DKMS_TREE)
        if not rel.parts:
            continue
        version = rel.parts[0]
        if version == __version__ or not _DKMS_VERSION_RE.fullmatch(version):
            continue
        version_dir = DKMS_TREE / version
        if not version_dir.exists() and not version_dir.is_symlink():
            link.unlink()
    return removed


def remove_old_dkms_versions(kernel):
    """Best effort: unregister superseded versions for `kernel` after the new one is installed."""
    for entry in _old_dkms_versions():
        if not (entry / 'source' / 'dkms.conf').is_file():
            continue
        try:
            run('dkms', 'remove', '-m', 'monitorize-vkms', '-v', entry.name, '-k', kernel, timeout=60)
        except (RuntimeError, OSError):
            pass


def _version_installed_in_dkms(kernel, version):
    try:
        status = run('dkms', 'status', '-m', 'monitorize-vkms', '-v', version, '-k', kernel, timeout=10)
    except RuntimeError:
        return False
    return bool(re.search(r'[:,]\s*(?:installed|weak-installed)(?:$|,)', status, re.M))


def prepare(kernel, *, timeout=DEFAULT_TIMEOUT, replace_older=False, retry_failed=False, force=False):
    validate_kernel_name(kernel)
    headers = MODULES / kernel / 'build'
    if MODULES == Path('/lib/modules') and not headers.exists():
        alt_headers = Path('/usr/lib/modules') / kernel / 'build'
        if alt_headers.exists():
            headers = alt_headers
    value = dict(kernel=kernel, version=__version__, updated=int(time.time()), state='queued')
    built_now = False
    progress = get_active_progress()
    try:
        if progress is not None:
            progress.step(10, f'Checking kernel headers for {kernel}')
        if not headers_ready(headers):
            header_info = inspect_kernel_headers(kernel, modules_dir=headers.parent.parent, version=__version__)
            value.update(
                state='waiting_headers',
                detail=str(header_info['message']),
                headers_status=str(header_info['status']),
                flavor=str(header_info['flavor']),
                custom_kernel=bool(header_info['custom_kernel']),
                header_package=str(header_info['header_package']),
                install_command=str(header_info['install_command']),
                rebuild_command=str(header_info['rebuild_command']),
            )
            return {**value, 'built_now': False}
        if progress is not None:
            progress.step(20, 'Validating DKMS source tree')
        stamp = fingerprint(headers)
        value['fingerprint'] = stamp
        try:
            old = json.loads((STATE / (kernel + '.json')).read_text())
        except (OSError, ValueError):
            old = {}
        if not isinstance(old, dict):
            old = {}
        if not force and not retry_failed and old.get('fingerprint') == stamp and old.get('state') == 'build_failed':
            value.update(state='build_failed', detail=old.get('detail', 'Build failed'))
            return {**value, 'built_now': False}
        if progress is not None:
            progress.step(28, f'Checking installed module for {kernel}')
        # Already installed modules are preserved by the background worker unless
        # replace_older=True (used by package post-install / explicit rebuild).
        try:
            module = run('modinfo', '-k', kernel, '-n', 'monitorize_vkms', timeout=10)
        except RuntimeError:
            module = ''
        need_build = force or not module or (replace_older and not _version_installed_in_dkms(kernel, __version__))
        if need_build:
            value['state'] = 'building'
            save(kernel, value)
            if progress is not None:
                progress.step(35, f'Compiling monitorize_vkms v{__version__} via DKMS')
            try:
                build_args = [
                    'dkms', 'build', '-m', 'monitorize-vkms', '-v', __version__, '-k', kernel,
                    '--directive', 'parallel_jobs=2',
                ]
                if force:
                    build_args.append('--force')
                run(*build_args, timeout=timeout)
            except RuntimeError as error:
                if not str(error).startswith('Command timed out:'):
                    value['state'] = 'build_failed'
                raise
            if progress is not None:
                progress.step(72, 'Checking module signature & Secure Boot trust')
            candidates = list((DKMS_TREE / __version__ / kernel).glob('*/module/monitorize_vkms.ko*'))
            if len(candidates) != 1:
                raise RuntimeError('Cannot identify signed DKMS artifact')
            signing_check(str(candidates[0]))
            value['state'] = 'installing'
            save(kernel, value)
            if progress is not None:
                progress.step(78, f'Installing monitorize_vkms for {kernel}')
            # Clear modprobe_on_install and post_transaction per invocation so
            # distro defaults in /etc/dkms/framework.conf never load modules,
            # restart systemd-modules-load, or regenerate all initramfs images
            # during unattended preparation.
            install_args = [
                'dkms', 'install', '-m', 'monitorize-vkms', '-v', __version__, '-k', kernel,
                '--directive', 'modprobe_on_install=',
                '--directive', 'post_transaction=',
            ]
            if (replace_older or force) and module:
                install_args.append('--force')
            purge_dangling_dkms_versions()
            run(*install_args, timeout=timeout)
            module = run('modinfo', '-k', kernel, '-n', 'monitorize_vkms', timeout=10)
            built_now = True
        if progress is not None:
            progress.step(92, f'Verifying module metadata for {kernel}')
        if not any(part in module for part in ('/extra/', '/updates/')):
            raise RuntimeError('Unexpected external module installation path')
        vermagic = run('modinfo', '-F', 'vermagic', module, timeout=10).split()
        if not vermagic or vermagic[0] != kernel:
            raise RuntimeError('Module kernel identity mismatch')
        # DKMS metadata alone cannot prove which binary modprobe will select.
        # Keep prior releases registered until the replacement itself passes.
        value.pop('version', None)
        installed = run('modinfo', '-F', 'version', module, timeout=10).strip()
        if not re.fullmatch(r'[0-9]+(?:[.][0-9]+){1,2}', installed):
            raise RuntimeError('The installed Monitorize VKMS module has no valid release version.')
        value['version'] = installed
        if installed != __version__:
            raise RuntimeError(f'Kernel {kernel} still selects Monitorize VKMS {installed}, expected {__version__}. '
                               f'Run sudo monitorize-vkms rebuild --kernel {kernel} --force.')
        signing_check(module)
        if built_now:
            remove_old_dkms_versions(kernel)
        value.update(state='prepared', detail='Installed for this kernel; runtime acceptance requires boot verification')
        if built_now and kernel == os.uname().release:
            try:
                from monitorize_vkms.verification import record_reboot
                record_reboot()
            except (OSError, PermissionError, ValueError):
                pass
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        if value['state'] != 'build_failed':
            value['state'] = 'needs_attention'
        value['detail'] = str(error)[-8000:]
    finally:
        save(kernel, value)
    return {**value, 'built_now': built_now}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--kernel', help='Prepare only the specified kernel version.')
    mode.add_argument('--prune-kernel', help='Remove the stored build record for a removed kernel version.')
    parser.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT,
                        help='Per-command timeout in seconds for DKMS build/install.')
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error('--timeout must be a positive integer')
    if args.kernel is not None:
        validate_kernel_name(args.kernel)
    if args.prune_kernel is not None:
        validate_kernel_name(args.prune_kernel)
    return args


def main(argv=None):
    args = parse_args(argv)
    if os.geteuid() != 0:
        raise PermissionError('Kernel maintenance requires root')
    try:
        fd = maintenance_lock()
    except BlockingIOError:
        print('Another monitorize-vkms maintenance task holds the lock; skipping.', file=sys.stderr)
        return 0
    try:
        if args.prune_kernel:
            prune_kernel(args.prune_kernel)
            return 0
        trusted_directory(SOURCE)
        if args.kernel:
            if (MODULES / args.kernel).is_dir():
                prepare(args.kernel, timeout=args.timeout)
            return 0
        prune_removed_kernels()
        for kernel in ordered_kernels():
            prepare(kernel, timeout=args.timeout)
        return 0
    finally:
        os.close(fd)


if __name__ == '__main__':
    raise SystemExit(main())
