import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from monitorize_vkms import authorization as auth, dbus_service


class AuthorizationTest(unittest.TestCase):
    def test_worker_connection_is_not_attached_to_glib_dispatch(self):
        from unittest.mock import Mock
        bus = Mock()
        bus.get_unix_user.return_value = 1000
        with patch.object(dbus_service.dbus, 'SystemBus', return_value=bus) as connect:
            self.assertEqual(dbus_service._sender_uid(':1.9'), 1000)
        connect.assert_called_once_with(private=True, mainloop=dbus_service.NULL_MAIN_LOOP)
        bus.close.assert_called_once()

    def test_worker_connection_closes_on_disconnected_caller(self):
        from unittest.mock import Mock
        bus = Mock()
        bus.get_unix_user.side_effect = dbus_service.dbus.DBusException('disconnected')
        with patch.object(dbus_service.dbus, 'SystemBus', return_value=bus), self.assertRaises(dbus_service.dbus.DBusException):
            dbus_service._sender_uid(':1.9')
        bus.close.assert_called_once()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'authorization'
        for target, value in [('DIRECTORY', self.directory), ('OWNER_UID', os.getuid())]:
            item = patch.object(auth, target, value)
            item.start()
            self.addCleanup(item.stop)
        item = patch.object(auth, 'identity', return_value=dict(uid=1000, name='test', home_inode=42))
        self.identity = item.start()
        self.addCleanup(item.stop)
        item = patch.object(auth.os, 'geteuid', return_value=0)
        item.start()
        self.addCleanup(item.stop)

    def test_enroll_revoke_and_reload(self):
        self.assertFalse(auth.state(1000)['unattended_enabled'])
        self.assertTrue(auth.set_enabled(1000, True)['unattended_enabled'])
        self.assertEqual((self.directory / '1000.json').stat().st_mode & 0o777, 0o600)
        self.assertFalse(auth.set_enabled(1000, False)['unattended_enabled'])
        self.assertFalse(auth.read(1000)['enabled'])

    def test_abandoned_request_cleanup_does_not_reuse_stale_authority(self):
        with patch.object(auth, 'read', side_effect=auth.StaleAuthorizationError('expired')), \
             patch.object(dbus_service, '_execute_helper') as execute:
            dbus_service._cleanup_abandoned(1000, ['create', '--slot', 'mon2'],
                                            {'created': True, 'generation': 'previous'})
        execute.assert_called_once_with(1000, 'destroy', ['destroy', '--slot', 'mon2', '--generation', 'previous'],
                                        unattended=False)

    def test_setup_rejects_non_ascii_digit_uid(self):
        from monitorize_vkms import authorization_setup as setup
        with patch.object(setup.os, 'geteuid', return_value=0), patch.dict(setup.os.environ, {'PKEXEC_UID': '١٠٠٠'}), \
             patch.object(setup.sys, 'argv', ['setup', 'enable']), patch.object(setup, 'set_enabled') as enroll:
            with self.assertRaises(ValueError):
                setup.main()
            enroll.assert_not_called()

    def test_stale_identity_is_not_authorized(self):
        auth.set_enabled(1000, True)
        self.identity.return_value = dict(uid=1000, name='replacement', home_inode=43)
        with self.assertRaises(PermissionError):
            auth.read(1000)

    def test_untrusted_permissions_and_symlinks_rejected(self):
        auth.set_enabled(1000, True)
        path = self.directory / '1000.json'
        path.chmod(0o666)
        with self.assertRaises(PermissionError):
            auth.read(1000)
        path.unlink()
        path.symlink_to(Path(self.temp.name) / 'missing')
        with self.assertRaises(OSError):
            auth.read(1000)

    def test_nonroot_cannot_enroll(self):
        with patch.object(auth.os, 'geteuid', return_value=1000):
            with self.assertRaises(PermissionError):
                auth.set_enabled(1000, True)

    def test_noninteractive_missing_grant_never_runs_pkcheck_or_helper(self):
        with patch.object(dbus_service.authorization, 'read', return_value=None), patch.object(dbus_service.subprocess, 'run') as run:
            with self.assertRaises(PermissionError):
                dbus_service._request(':1.1', 1000, 'create', ['create'], interactive=False)
            run.assert_not_called()

    def test_grant_skips_pkcheck_but_revocation_blocks_new_create(self):
        with patch.object(dbus_service.authorization, 'read', return_value={'enabled': True}), patch.object(dbus_service, '_execute_helper', return_value='ok') as execute:
            self.assertEqual(dbus_service._request(':1.1', 1000, 'create', ['create'], False), 'ok')
            execute.assert_called_once_with(1000, 'create', ['create'], unattended=True)
        with patch.object(dbus_service.authorization, 'read', return_value={'enabled': False}), patch.object(dbus_service, '_execute_helper', return_value='clean') as execute:
            with self.assertRaises(PermissionError):
                dbus_service._request(':1.1', 1000, 'create', ['create'], False)
            self.assertEqual(dbus_service._request(':1.1', 1000, 'destroy', ['destroy'], False), 'clean')
            execute.assert_called_once_with(1000, 'destroy', ['destroy'], unattended=True)

    def test_abandoned_result_cleans_only_its_explicit_generation(self):
        with patch.object(dbus_service.authorization, 'read', return_value={'enabled': False}), patch.object(dbus_service, '_execute_helper') as execute:
            dbus_service._cleanup_abandoned(1000, ['create', '--slot', 'mon2'], {'created': True, 'generation': 'old-generation'})
            execute.assert_called_once_with(1000, 'destroy', ['destroy', '--slot', 'mon2', '--generation', 'old-generation'], unattended=True)

    def test_stale_bus_identity_never_starts_helper(self):
        with patch.object(dbus_service, '_sender_uid', return_value=1001), patch.object(dbus_service, '_request') as request:
            with self.assertRaises(PermissionError):
                dbus_service._run_live_request(':1.1', 1000, 'create', [], False)
            request.assert_not_called()

    def test_revoked_user_can_still_use_explicit_interactive_manual_create(self):
        from subprocess import CompletedProcess
        with patch.object(dbus_service.authorization, 'read', return_value={'enabled': False}), patch.object(dbus_service.subprocess, 'run', return_value=CompletedProcess([], 0)), patch.object(dbus_service, '_execute_helper', return_value='ok') as execute:
            self.assertEqual(dbus_service._request(':1.1', 1000, 'create', ['create']), 'ok')
            execute.assert_called_once_with(1000, 'create', ['create'], unattended=False)

    def test_invalid_record_and_directory_never_authorize(self):
        auth.set_enabled(1000, True)
        path = self.directory / '1000.json'
        path.write_text('{"version":1,"enabled":"true"}')
        with self.assertRaises(PermissionError):
            auth.read(1000)
        self.directory.chmod(0o777)
        with self.assertRaises(PermissionError):
            auth.read(1000)

    def test_uid_path_injection_and_root_enrollment_are_rejected(self):
        for uid in ('../../other', True, 0, -1):
            with self.subTest(uid=uid), self.assertRaises(ValueError):
                auth.read(uid)

    def test_legacy_mount_device_changes_do_not_invalidate_grant(self):
        auth.set_enabled(1000,True)
        path=self.directory/'1000.json'
        record=json.loads(path.read_text());record['identity']['home_device']=123
        path.write_text(json.dumps(record))
        self.assertTrue(auth.state(1000)['unattended_enabled'])
        self.identity.return_value=dict(uid=1000,name='test',home_inode=99)
        self.assertFalse(auth.state(1000)['unattended_enabled'])
        self.assertTrue(auth.state(1000)['repair_required'])
        with self.assertRaises(auth.StaleAuthorizationError):auth.read(1000)

    def test_stale_record_allows_only_explicit_polkit_fallback(self):
        from subprocess import CompletedProcess
        with patch.object(dbus_service.authorization,'read',side_effect=auth.StaleAuthorizationError('stale')), \
             patch.object(dbus_service.subprocess,'run',return_value=CompletedProcess([],0)) as polkit, \
             patch.object(dbus_service,'_execute_helper',return_value='ok'):
            self.assertEqual(dbus_service._request(':1.1',1000,'create',['create'],True),'ok')
            polkit.assert_called_once()
            with self.assertRaises(auth.StaleAuthorizationError):
                dbus_service._request(':1.1',1000,'create',['create'],False)

    def _root_safe_temp_parent(self):
        """Return a temp parent whose ancestors satisfy root ownership/mode checks."""
        if os.getuid() != 0:
            return Path(self.temp.name)
        for candidate in (Path(self.temp.name), Path.cwd(), Path('/run'), Path('/var/lib')):
            if not candidate.is_dir():
                continue
            try:
                auth._validate_state_dir(candidate)
                for ancestor in candidate.parents:
                    auth._validate_state_dir(ancestor)
            except (PermissionError, OSError):
                continue
            safe_dir = tempfile.TemporaryDirectory(dir=candidate)
            self.addCleanup(safe_dir.cleanup)
            return Path(safe_dir.name)
        self.skipTest('No root-owned non-world-writable parent directory available')

    def test_fresh_install_creates_missing_parent_and_0700_authorization_dir(self):
        base = self._root_safe_temp_parent()
        nested = base / 'monitorize-vkms' / 'authorization'
        with patch.object(auth, 'DIRECTORY', nested):
            self.assertFalse(nested.parent.exists())
            self.assertFalse(auth.state(1000)['unattended_enabled'])
            res = auth.set_enabled(1000, True)
            self.assertTrue(res['unattended_enabled'])
            self.assertEqual(nested.stat().st_mode & 0o777, 0o700)
            self.assertEqual((nested / '1000.json').stat().st_mode & 0o777, 0o600)

    def test_symlink_parent_is_rejected_on_create(self):
        target = Path(self.temp.name) / 'real-dir'
        target.mkdir(mode=0o755)
        link = Path(self.temp.name) / 'linked-state'
        link.symlink_to(target)
        with patch.object(auth, 'DIRECTORY', link / 'authorization'):
            with self.assertRaises(PermissionError):
                auth.set_enabled(1000, True)

    def test_pkcheck_stderr_is_preserved_for_missing_agent_detection(self):
        from subprocess import CompletedProcess
        err_result = CompletedProcess(
            [], 1, stdout='', stderr='No authentication agent found for this session.\n'
        )
        with patch.object(dbus_service.authorization, 'read', return_value=None), \
             patch.object(dbus_service.subprocess, 'run', return_value=err_result):
            with self.assertRaisesRegex(PermissionError, 'No authentication agent found'):
                dbus_service._request(':1.1', 1000, 'create', ['create'], interactive=True)

    def test_authorization_state_returns_structured_failure_on_corrupt_permission_and_root(self):
        root_state = auth.state(0)
        self.assertFalse(root_state['success'])
        self.assertFalse(root_state['unattended_enabled'])
        self.assertFalse(root_state['repair_required'])

        auth.set_enabled(1000, True)
        path = self.directory / '1000.json'
        path.write_text('{not valid json')
        corrupt = auth.state(1000)
        self.assertFalse(corrupt['success'])
        self.assertFalse(corrupt['unattended_enabled'])
        self.assertTrue(corrupt['repair_required'])

        path.chmod(0o666)
        insecure = auth.state(1000)
        self.assertFalse(insecure['success'])
        self.assertFalse(insecure['unattended_enabled'])
        self.assertTrue(insecure['repair_required'])

    def test_authorization_state_returns_structured_failure_when_uid_missing_from_passwd(self):
        auth.set_enabled(1000, True)
        self.identity.side_effect = KeyError('getpwuid(): uid not found: 1000')
        missing = auth.state(1000)
        self.assertFalse(missing['success'])
        self.assertFalse(missing['unattended_enabled'])
        self.assertTrue(missing['repair_required'])
        self.assertIn('1000', missing['message'])

    def test_real_identity_missing_passwd_entry_handled_by_state(self):
        with tempfile.TemporaryDirectory() as directory:
            auth_dir = Path(directory) / 'authorization'
            auth_dir.mkdir(mode=0o700)
            (auth_dir / '1000.json').write_text(json.dumps({
                'version': auth.VERSION,
                'identity': {'uid': 1000, 'name': 'test', 'home': '/tmp', 'home_inode': 42},
                'enabled': True,
            }))
            (auth_dir / '1000.json').chmod(0o600)
            with patch.object(auth, 'DIRECTORY', auth_dir), \
                 patch.object(auth, 'OWNER_UID', os.getuid()):
                # Bypass setUp's identity mock to exercise pwd.getpwuid KeyError directly.
                self.identity.side_effect = lambda u: auth.pwd.getpwuid(u)
                with patch.object(auth.pwd, 'getpwuid', side_effect=KeyError('getpwuid(): uid not found: 1000')):
                    result = auth.state(1000)
            self.assertFalse(result['success'])
            self.assertFalse(result['unattended_enabled'])
            self.assertTrue(result['repair_required'])

    def test_read_only_queries_use_dedicated_executor_when_mutating_pool_is_busy(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import Mock

        gate = threading.Event()
        started = threading.Event()
        query_done = threading.Event()
        query_result = {}

        def fake_live(sender, uid, action, argv, interactive):
            if action == 'create':
                started.set()
                gate.wait(timeout=5)
                return json.dumps({'success': True})
            return json.dumps({'success': True, 'action': action})

        svc = dbus_service.MonitorizeVkmsService.__new__(dbus_service.MonitorizeVkmsService)
        svc.bus = Mock()
        svc.bus.get_unix_user.return_value = 1000

        with ThreadPoolExecutor(max_workers=1) as mut_pool, \
             ThreadPoolExecutor(max_workers=1) as qry_pool, \
             patch.object(dbus_service, 'POOL', mut_pool), \
             patch.object(dbus_service, 'QUERY_POOL', qry_pool), \
             patch.object(dbus_service, '_run_live_request', side_effect=fake_live), \
             patch.object(dbus_service.GLib, 'idle_add', side_effect=lambda fn, arg: fn(arg)):
            svc._dispatch(':1.1', 'create', ['create'], lambda r: None, lambda e: None)
            self.assertTrue(started.wait(timeout=2))
            svc._dispatch(
                ':1.2', 'status', ['status'],
                lambda r: (query_result.update(json.loads(r)), query_done.set()),
                lambda e: query_done.set(),
            )
            self.assertTrue(query_done.wait(timeout=2))
            self.assertEqual(query_result.get('action'), 'status')
            gate.set()
