"""Root-only native package hooks. Never enroll remote login or unload a GPU."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitorize_vkms.boot_runtime import enrollment_uses_vkms, read_enrollment
from monitorize_vkms.lease import read_lease, named_slots


def assert_removal_safe() -> None:
    from monitorize_vkms.recovery import check_admission
    check_admission()
    settings = read_enrollment()
    value = read_lease(Path('/run/monitorize-vkms'), 'mon1')
    if (settings and settings['enabled'] and enrollment_uses_vkms(settings)) or (value and value.get('protected') is True):
        raise RuntimeError('Disable remote login and release its reserved display in Monitorize Settings before removing or downgrading the host package.')

    for slot in named_slots(Path('/run/monitorize-vkms')):
        if read_lease(Path('/run/monitorize-vkms'), slot) is not None:
            raise RuntimeError('Remove all named VKMS displays from their creating sessions before uninstalling.')
    for connector in Path('/sys/class/drm').glob('card*-*'):
        from monitorize_vkms.names import device_slot
        if device_slot((connector / 'device').resolve()) not in (None, 'managed'):
            if (connector / 'status').read_text().strip() == 'connected':
                raise RuntimeError('A named VKMS output remains connected; release it before uninstalling.')


def release_version(value):
    """Accept the same MAJOR.MINOR[.PATCH] syntax as VERSION/bump-version."""
    import re
    raw = value.split('-', 1)[0]
    if not re.fullmatch(r'[0-9]+\.[0-9]+(?:\.[0-9]+)?', raw):
        return None
    return (tuple(map(int, raw.split('.'))) + (0,))[:3]


def installed_release():
    path = Path('/usr/lib/monitorize-vkms/VERSION')
    if not path.exists():
        return None
    from monitorize_vkms.boot_runtime import require_installed
    require_installed(path)
    if path.stat().st_size > 128:
        raise ValueError('Invalid installed host version.')
    version = release_version(path.read_text().strip())
    if version is None:
        raise ValueError('Invalid installed host version; repair it before upgrading.')
    return version


def assert_upgrade_safe(target_version):
    from monitorize_vkms.recovery import check_admission
    check_admission()
    target = release_version(target_version or '')
    # Compatible forward upgrades do not unload a module, unplug a display or
    # re-enroll remote login. Destructive/unknown targets still require release.
    current = installed_release()
    if target is None or target < (0, 3, 0) or (current is not None and target < current):
        assert_removal_safe()


def _shadowed_source_files(root=Path('/')):
    """Detect /etc unit or D-Bus policy files from a source install shadowing native files."""
    root = Path(root)
    pairs = (
        ('etc/systemd/system/monitorize-vkms.service', 'usr/lib/systemd/system/monitorize-vkms.service'),
        ('etc/systemd/system/monitorize-vkms-bootstrap.service', 'usr/lib/systemd/system/monitorize-vkms-bootstrap.service'),
        ('etc/systemd/system/monitorize-vkms-kernel-build.service', 'usr/lib/systemd/system/monitorize-vkms-kernel-build.service'),
        ('etc/systemd/system/monitorize-vkms-kernel-build.timer', 'usr/lib/systemd/system/monitorize-vkms-kernel-build.timer'),
        ('etc/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf',
         'usr/share/dbus-1/system.d/io.github.vinnavannewton.MonitorizeVkms1.conf'),
    )
    shadowed = []
    for etc_rel, usr_rel in pairs:
        etc_path = root / etc_rel
        usr_path = root / usr_rel
        if etc_path.exists() and usr_path.exists():
            shadowed.append('/' + etc_rel)
    return shadowed


def _service_is_idle() -> bool:
    """Return True only when zero VKMS leases, connected outputs, or remote-login units are active."""
    run_dir = Path('/run/monitorize-vkms')
    for slot in ('mon1', 'mon2', *named_slots(run_dir)):
        if read_lease(run_dir, slot) is not None:
            return False
    for connector in Path('/sys/class/drm').glob('card*-*'):
        try:
            if '/faux/monitorize' in str((connector / 'device').resolve()):
                if (connector / 'status').read_text().strip() == 'connected':
                    return False
        except OSError:
            return False
    settings = read_enrollment()
    if not (settings and not enrollment_uses_vkms(settings)):
        active = subprocess.run(
            ['systemctl', 'list-units', '--all', '--no-legend', '--plain', '--no-pager',
             '--state=active,activating,deactivating', 'monitorize-remote-login*.service'],
            capture_output=True, text=True, check=False, timeout=10,
        )
        if active.returncode != 0 or active.stdout.strip():
            return False
    return True


def _try_restart_service_if_idle() -> None:
    """Restart monitorize-vkms.service on upgrade ONLY when active and completely idle."""
    if not Path('/run/systemd/system').is_dir() or shutil.which('systemctl') is None:
        return
    active = subprocess.run(
        ['systemctl', 'is-active', '--quiet', 'monitorize-vkms.service'],
        capture_output=True, text=True, check=False, timeout=10,
    )
    if active.returncode != 0:
        return
    from monitorize_vkms import kernel_build
    try:
        fd = kernel_build.maintenance_lock(wait_seconds=2.0)
    except (BlockingIOError, OSError, ValueError):
        print('[Monitorize VKMS] Skipping monitorize-vkms.service restart (maintenance lock busy).',
              file=sys.stderr)
        return
    try:
        if not _service_is_idle():
            print('[Monitorize VKMS] Leaving running monitorize-vkms.service untouched '
                  '(active displays or remote-login sessions detected).', file=sys.stderr)
            return
        subprocess.run(['systemctl', 'try-restart', 'monitorize-vkms.service'], check=False, timeout=30)
    finally:
        os.close(fd)


def _cleanup_state_files(*, root=Path('/'), purge=False) -> None:
    """Remove transient VKMS build/reboot state on uninstall; authorization only on purge."""
    state_dir = Path(root) / 'var/lib/monitorize-vkms'
    shutil.rmtree(state_dir / 'kernel-builds', ignore_errors=True)
    try:
        (state_dir / 'reboot-required.json').unlink()
    except OSError:
        pass
    if purge:
        shutil.rmtree(state_dir / 'authorization', ignore_errors=True)
    try:
        state_dir.rmdir()
    except OSError:
        pass


def _cleanup_old_dkms_versions() -> None:
    """Unregister superseded DKMS versions and orphaned metadata on full package removal."""
    from monitorize_vkms import kernel_build
    try:
        fd = kernel_build.maintenance_lock(wait_seconds=2.0)
    except (BlockingIOError, OSError, ValueError) as error:
        print(f'[Monitorize VKMS] Skipping old DKMS cleanup ({error}).', file=sys.stderr)
        return
    try:
        if shutil.which('dkms') is not None:
            for entry in kernel_build._old_dkms_versions():
                if not (entry / 'source' / 'dkms.conf').is_file():
                    continue
                try:
                    result = subprocess.run(
                        ['dkms', 'remove', '-m', 'monitorize-vkms', '-v', entry.name, '--all'],
                        capture_output=True, text=True, check=False, timeout=60,
                    )
                    if result.returncode != 0:
                        detail = (result.stderr or result.stdout or f'exit {result.returncode}').strip()
                        print(
                            f'[Monitorize VKMS] Warning: dkms remove for {entry.name} returned '
                            f'{result.returncode}: {detail}',
                            file=sys.stderr,
                        )
                except (OSError, subprocess.SubprocessError) as error:
                    print(
                        f'[Monitorize VKMS] Warning: dkms remove for old version {entry.name} failed: {error}',
                        file=sys.stderr,
                    )
        kernel_build.purge_dangling_dkms_versions()
    except (OSError, ValueError) as error:
        print(f'[Monitorize VKMS] Warning: old DKMS cleanup failed: {error}', file=sys.stderr)
    finally:
        os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('pre-remove', 'pre-upgrade', 'post-install', 'post-remove'))
    parser.add_argument('--target-version')
    parser.add_argument('--purge', action='store_true')
    parser.add_argument('--upgrade', action='store_true')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('Package maintenance requires root.')
    from monitorize_vkms import __version__
    if args.action == 'pre-remove':
        assert_removal_safe()
    elif args.action == 'pre-upgrade':
        assert_upgrade_safe(args.target_version)
    if args.action in ('pre-upgrade', 'pre-remove'):
        # Older installations have no worker units. Do not reject their upgrade.
        if Path('/run/systemd/system').is_dir() and shutil.which('systemctl') is not None:
            units = ['monitorize-vkms-kernel-build.timer', 'monitorize-vkms-kernel-build.service']
            if args.action == 'pre-remove':
                units.append('monitorize-vkms.service')
            for unit in units:
                loaded = subprocess.run(['systemctl', 'show', unit, '--property=LoadState', '--value'],
                                        capture_output=True, text=True, check=False)
                if loaded.stdout.strip() == 'loaded':
                    subprocess.run(['systemctl', 'stop', unit], check=True)
            if args.action == 'pre-remove':
                for unit in ('monitorize-vkms-bootstrap.service', 'monitorize-vkms-kernel-build.timer'):
                    subprocess.run(['systemctl', 'disable', unit], check=False)
        if args.action == 'pre-remove':
            _cleanup_old_dkms_versions()
    elif args.action == 'post-install':
        shadowed = _shadowed_source_files()
        if shadowed:
            print(
                '[Monitorize VKMS] Warning: legacy source-install files in /etc shadow the packaged '
                'systemd/D-Bus files: ' + ', '.join(shadowed) + '. '
                'Remove those /etc copies and run "sudo systemctl daemon-reload" to use the native package files.',
                file=sys.stderr,
            )
        has_dkms = shutil.which('dkms') is not None
        if has_dkms:
            Path('/var/lib/dkms').mkdir(parents=True, exist_ok=True)
            status = subprocess.run(['dkms', 'status', '-m', 'monitorize-vkms', '-v', __version__],
                                    capture_output=True, text=True, check=False)
            if status.returncode != 0 or not status.stdout.strip():
                add = subprocess.run(['dkms', 'add', '-m', 'monitorize-vkms', '-v', __version__],
                                     capture_output=True, text=True, check=False)
                # DKMS exit code 3 means the module/version is already added.
                if add.returncode not in (0, 3):
                    detail = (add.stderr or add.stdout or f'exit {add.returncode}').strip()
                    print(f'[Monitorize VKMS] Warning: dkms add returned {add.returncode}: {detail}',
                          file=sys.stderr)
        else:
            print('[Monitorize VKMS] dkms command not found during post-install; skipping DKMS registration.',
                  file=sys.stderr)
        systemd_running = Path('/run/systemd/system').is_dir()
        if shutil.which('systemctl') is not None:
            if systemd_running:
                subprocess.run(['systemctl', 'daemon-reload'], check=False)
            if args.upgrade:
                # Preserve administrator enable/disable choices on upgrade.
                if systemd_running:
                    enabled = subprocess.run(
                        ['systemctl', 'is-enabled', '--quiet', 'monitorize-vkms-kernel-build.timer'],
                        capture_output=True, text=True, check=False,
                    )
                    if enabled.returncode == 0:
                        subprocess.run(['systemctl', 'start', 'monitorize-vkms-kernel-build.timer'], check=False)
            else:
                if systemd_running:
                    subprocess.run(['systemctl', 'enable', '--now', 'monitorize-vkms-kernel-build.timer'], check=False)
                else:
                    subprocess.run(['systemctl', 'enable', 'monitorize-vkms-kernel-build.timer'], check=False)
                # Bootstrap only affects the next boot. Do not start it against a live GPU.
                subprocess.run(['systemctl', 'enable', 'monitorize-vkms-bootstrap.service'], check=False)
        if has_dkms:
            _post_install_running_kernel(__version__)
        _try_restart_service_if_idle()
    elif args.action == 'post-remove':
        _cleanup_state_files(purge=args.purge)
        if Path('/run/systemd/system').is_dir() and shutil.which('systemctl') is not None:
            subprocess.run(['systemctl', 'daemon-reload'], check=True)
    return 0


def _post_install_running_kernel(version: str) -> None:
    """Detect running-kernel headers and build via DKMS without ever crashing the package manager."""
    from monitorize_vkms import kernel_build, terminal_ui
    from monitorize_vkms.kernel_headers import format_missing_headers_notice, inspect_kernel_headers

    kernel = os.uname().release
    header_info = inspect_kernel_headers(kernel, version=version)

    if not header_info['headers_present']:
        # Record waiting_headers state without invoking DKMS, then print actionable guidance.
        try:
            fd = kernel_build.maintenance_lock(wait_seconds=1.0)
        except (BlockingIOError, OSError, ValueError):
            fd = None
        try:
            if fd is not None:
                kernel_build.prepare(kernel, timeout=180)
        except Exception:
            pass
        finally:
            if fd is not None:
                os.close(fd)
        print(format_missing_headers_notice(header_info), file=sys.stderr)
        return

    print(f'[Monitorize VKMS] Found kernel headers for {kernel} ({header_info["headers_path"]}).',
          file=sys.stderr, flush=True)
    try:
        fd = kernel_build.maintenance_lock(wait_seconds=5.0)
    except BlockingIOError:
        print('[Monitorize VKMS] Another kernel build is already running; the background timer '
              'will finish preparing this kernel automatically.', file=sys.stderr)
        return
    except (OSError, ValueError) as error:
        print(f'[Monitorize VKMS] Skipping immediate DKMS build ({error}); '
              f'run "{header_info["rebuild_command"]}" to build manually.', file=sys.stderr)
        return

    try:
        with terminal_ui.BuildProgress(
            f'Building monitorize_vkms v{version} for kernel {kernel}',
            stream=sys.stderr,
        ) as progress:
            result = kernel_build.prepare(kernel, timeout=180, replace_older=True, retry_failed=True) or {}
            state = result.get('state', '')
            built_now = bool(result.get('built_now'))
            if state == 'prepared':
                if built_now:
                    progress.finish(f'Built and installed monitorize_vkms DKMS module for kernel {kernel}.', ok=True)
                else:
                    progress.finish(f'monitorize_vkms DKMS module is already installed for kernel {kernel}.', ok=True)
            else:
                progress.finish(f'DKMS preparation for {kernel} finished with state "{state}".', ok=False)
    except Exception as error:
        print(f'[Monitorize VKMS] DKMS build for {kernel} did not complete ({error}). '
              f'Package installation succeeded; retry with: {header_info["rebuild_command"]}',
              file=sys.stderr)
        return
    finally:
        os.close(fd)

    state = result.get('state', '')
    detail = str(result.get('detail') or '')
    built_now = bool(result.get('built_now'))
    if state == 'prepared':
        if built_now:
            # Never prompt on stdin inside a package-manager hook; show a high-visibility reboot banner.
            terminal_ui.print_reboot_banner(sys.stderr, kernel=kernel)
    elif 'Secure Boot' in detail or 'enroll' in detail.lower():
        print(f'[Monitorize VKMS] Built DKMS module for {kernel}, but Secure Boot requires MOK enrollment:',
              file=sys.stderr)
        print(f'[Monitorize VKMS]   {detail}', file=sys.stderr)
        print(f'[Monitorize VKMS] After enrolling the MOK key and rebooting, run: {header_info["rebuild_command"]}',
              file=sys.stderr)
    else:
        print(f'[Monitorize VKMS] DKMS preparation for {kernel} finished with state "{state}": {detail}',
              file=sys.stderr)
        print(f'[Monitorize VKMS] Package installation completed cleanly. Retry later with: '
              f'{header_info["rebuild_command"]}', file=sys.stderr)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
