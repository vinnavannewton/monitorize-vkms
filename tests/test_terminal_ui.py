"""Tests for live build progress UI, reboot banner, and arrow-key reboot selector."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import pty
import re
import select
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest.mock import patch

from monitorize_vkms import cli, kernel_build, kernel_headers, package_maintenance, terminal_ui

ROOT = Path(__file__).resolve().parents[1]
ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub('', text)


def _run_pty_prompt(keys: bytes, *, default_index: int = 1, env_overrides: dict[str, str] | None = None):
    """Run choose_reboot_option / prompt_reboot against a real Linux PTY pair."""
    master_fd, slave_fd = pty.openpty()
    try:
        slave_in = os.fdopen(os.dup(slave_fd), 'r', encoding='utf-8', buffering=1)
        slave_out = os.fdopen(os.dup(slave_fd), 'w', encoding='utf-8', buffering=1)
        os.close(slave_fd)
        slave_fd = -1

        old_attrs = termios.tcgetattr(slave_in.fileno())
        result: dict[str, object] = {}
        reboot_calls: list[list[str]] = []

        def worker():
            try:
                env = {'TERM': 'xterm-256color', 'DEBIAN_FRONTEND': '', 'MONITORIZE_VKMS_NO_REBOOT_PROMPT': ''}
                if env_overrides:
                    env.update(env_overrides)
                with patch.dict(os.environ, env, clear=False):
                    result['choice'] = terminal_ui.prompt_reboot(
                        stdin=slave_in,
                        stdout=slave_out,
                        execute_reboot=True,
                        reboot_runner=lambda cmd: reboot_calls.append(cmd),
                        default_index=default_index,
                    )
            except BaseException as exc:
                result['error'] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        # Give prompt time to render (or return immediately if skipped).
        deadline = time.monotonic() + 2.0
        collected = bytearray()
        sent = False
        while thread.is_alive() and time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if chunk:
                    collected.extend(chunk)
            if not sent and (b'Reboot now?' in collected or time.monotonic() > deadline - 1.5):
                if keys:
                    os.write(master_fd, keys)
                sent = True

        thread.join(timeout=3.0)
        # Drain any remaining PTY output.
        while True:
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if not ready:
                break
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            collected.extend(chunk)

        restored_attrs = termios.tcgetattr(slave_in.fileno())
        slave_in.close()
        slave_out.close()

        if 'error' in result:
            raise result['error']  # type: ignore[misc]
        assert not thread.is_alive(), 'Prompt thread hung waiting on PTY input'
        return result.get('choice'), collected.decode('utf-8', errors='replace'), reboot_calls, old_attrs, restored_attrs
    finally:
        if slave_fd != -1:
            os.close(slave_fd)
        os.close(master_fd)


class BuildProgressTests(unittest.TestCase):
    def test_non_tty_progress_emits_plain_flushed_bars_without_ansi(self):
        buf = io.StringIO()
        with terminal_ui.BuildProgress('Building monitorize_vkms v1.8', stream=buf) as prog:
            self.assertIs(terminal_ui.get_active_progress(), prog)
            prog.step(10, 'Checking kernel headers')
            prog.step(10, 'Checking kernel headers')  # deduplicated
            prog.step(40, 'Compiling via DKMS')
            prog.substatus('Signing module...', percent=68)
            prog.finish('Built and installed monitorize_vkms.', ok=True)
        self.assertIsNone(terminal_ui.get_active_progress())
        output = buf.getvalue()
        self.assertNotIn('\033[', output)
        self.assertNotIn('\r', output)
        self.assertEqual(output.count('Checking kernel headers'), 1)
        self.assertIn('[##------------------]  10%  Checking kernel headers', output)
        self.assertIn('[########------------]  40%  Compiling via DKMS', output)
        self.assertIn('[##############------]  68%  Signing module...', output)
        self.assertIn('[####################] 100%  Built and installed monitorize_vkms.', output)

    def test_tty_progress_renders_bar_and_stops_spinner_cleanly(self):
        master_fd, slave_fd = pty.openpty()
        try:
            slave_out = os.fdopen(slave_fd, 'w', encoding='utf-8', buffering=1)
            slave_fd = -1
            with patch.dict(os.environ, {'TERM': 'xterm-256color'}, clear=False):
                os.environ.pop('NO_COLOR', None)
                with terminal_ui.BuildProgress(
                    'Building monitorize_vkms v1.8',
                    stream=slave_out,
                    refresh_interval=0.05,
                ) as prog:
                    self.assertTrue(prog.tty)
                    prog.step(20, 'Checking headers')
                    time.sleep(0.08)
                    prog.step(60, 'Compiling')
                    prog.finish('Done', ok=True)
                self.assertIsNone(prog._thread)
            slave_out.close()

            chunks = []
            while True:
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    break
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
            rendered = b''.join(chunks).decode('utf-8', errors='replace')
            plain = _strip_ansi(rendered)
            self.assertIn('Building monitorize_vkms v1.8', plain)
            self.assertIn('Checking headers', plain)
            self.assertIn('100%', plain)
            self.assertIn('Done', plain)
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)

    def test_no_color_disables_ansi_on_tty(self):
        master_fd, slave_fd = pty.openpty()
        try:
            slave_out = os.fdopen(slave_fd, 'w', encoding='utf-8', buffering=1)
            slave_fd = -1
            with patch.dict(os.environ, {'NO_COLOR': '1', 'TERM': 'xterm-256color'}, clear=False):
                self.assertFalse(terminal_ui.use_color(slave_out))
            slave_out.close()
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)


class RebootBannerTests(unittest.TestCase):
    def test_banner_alignment_and_zero_ansi_when_plain(self):
        for kernel in (
            None,
            '6.19.1-arch1-1',
            '7.3.10-200.very-long-custom-experimental-kernel-name-for-wrapping-check.fc45.x86_64',
        ):
            with self.subTest(kernel=kernel):
                banner = terminal_ui.format_reboot_banner(kernel=kernel, color=False, unicode_box=True)
                self.assertNotIn('\033[', banner)
                self.assertIn('PLEASE REBOOT TO APPLY CHANGES', banner)
                self.assertIn('REBOOT REQUIRED', banner)
                self.assertIn('sudo reboot', banner)
                box_lines = [line for line in banner.splitlines() if line.strip()]
                widths = {len(line) for line in box_lines}
                self.assertEqual(len(widths), 1, f'Misaligned box lines: {box_lines}')

    def test_banner_color_and_ascii_fallback(self):
        colored = terminal_ui.format_reboot_banner(kernel='6.19.1', color=True, unicode_box=True)
        self.assertIn('\033[', colored)
        self.assertIn('REBOOT REQUIRED', _strip_ansi(colored))
        ascii_only = terminal_ui.format_reboot_banner(kernel='6.19.1', color=False, unicode_box=False)
        self.assertNotIn('╔', ascii_only)
        self.assertIn('+====', ascii_only)


class InteractiveRebootPromptTests(unittest.TestCase):
    def test_non_tty_skips_prompt_without_blocking(self):
        out = io.StringIO()
        calls: list[list[str]] = []
        choice = terminal_ui.prompt_reboot(
            stdin=io.StringIO('\n'),
            stdout=out,
            execute_reboot=True,
            reboot_runner=lambda cmd: calls.append(cmd),
        )
        self.assertEqual(choice, 'skipped')
        self.assertEqual(calls, [])
        self.assertEqual(out.getvalue(), '')

    def test_env_disable_skips_even_on_real_pty(self):
        for env in ({'MONITORIZE_VKMS_NO_REBOOT_PROMPT': '1'}, {'DEBIAN_FRONTEND': 'noninteractive'}):
            with self.subTest(env=env):
                choice, output, calls, _, _ = _run_pty_prompt(b'', env_overrides=env)
                self.assertEqual(choice, 'skipped')
                self.assertEqual(calls, [])
                self.assertNotIn('Reboot now?', output)

    def test_pty_default_enter_selects_later_safely(self):
        choice, output, calls, old_attrs, restored_attrs = _run_pty_prompt(b'\r')
        self.assertEqual(choice, 'later')
        self.assertEqual(calls, [])
        self.assertEqual(old_attrs, restored_attrs)
        self.assertIn('Reboot now?', _strip_ansi(output))
        self.assertIn('Skipping reboot', _strip_ansi(output))
        self.assertIn('\033[?25h', output)

    def test_pty_up_arrow_then_enter_selects_yes_and_reboots(self):
        choice, output, calls, old_attrs, restored_attrs = _run_pty_prompt(b'\x1b[A\r')
        self.assertEqual(choice, 'yes')
        self.assertEqual(len(calls), 1)
        self.assertIn(calls[0][0], ('systemctl', 'reboot'))
        self.assertEqual(old_attrs, restored_attrs)
        self.assertIn('Rebooting system now', _strip_ansi(output))

    def test_pty_left_arrow_and_ss3_arrows_toggle_options(self):
        choice_left, _, calls_left, _, _ = _run_pty_prompt(b'\x1b[D\r')
        self.assertEqual(choice_left, 'yes')
        self.assertEqual(len(calls_left), 1)

        # SS3 Up (-> Yes) then SS3 Down (-> Later) then Enter
        choice_ss3, _, calls_ss3, _, _ = _run_pty_prompt(b'\x1bOA\x1bOB\r')
        self.assertEqual(choice_ss3, 'later')
        self.assertEqual(calls_ss3, [])

        # Up (-> Yes) then Right (-> Later) then Enter
        choice_right, _, calls_right, _, _ = _run_pty_prompt(b'\x1b[A\x1b[C\r')
        self.assertEqual(choice_right, 'later')
        self.assertEqual(calls_right, [])

    def test_pty_escape_and_ctrl_c_cancel_to_later(self):
        for seq in (b'\x1b', b'\x03', b'\x04', b'q'):
            with self.subTest(seq=seq):
                choice, _, calls, old_attrs, restored_attrs = _run_pty_prompt(seq)
                self.assertEqual(choice, 'later')
                self.assertEqual(calls, [])
                self.assertEqual(old_attrs, restored_attrs)


class IntegrationFlowTests(unittest.TestCase):
    def test_post_install_built_now_prints_banner_and_never_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / 'lib/modules/7.3.10-arch1-1/build'
            (build / 'include/generated').mkdir(parents=True)
            (build / 'Makefile').write_text('VERSION = 7\n')
            (build / 'include/generated/utsrelease.h').write_text('#define UTS_RELEASE "7.3.10-arch1-1"\n')
            fake_info = kernel_headers.inspect_kernel_headers(
                '7.3.10-arch1-1', root=root, version='1.8', distro_family='arch'
            )
            rfd, wfd = os.pipe()
            os.close(wfd)
            stderr = io.StringIO()
            with patch('monitorize_vkms.kernel_headers.inspect_kernel_headers', return_value=fake_info), \
                 patch('monitorize_vkms.kernel_build.maintenance_lock', return_value=rfd), \
                 patch('monitorize_vkms.kernel_build.prepare', return_value={'state': 'prepared', 'built_now': True}), \
                 patch('monitorize_vkms.package_maintenance.os.uname', return_value=type('U', (), {'release': '7.3.10-arch1-1'})()), \
                 patch.object(terminal_ui, 'prompt_reboot') as prompt_mock, \
                 patch('sys.stderr', stderr):
                package_maintenance._post_install_running_kernel('1.8')
            prompt_mock.assert_not_called()
            output = stderr.getvalue()
            self.assertIn('100%', output)
            self.assertIn('PLEASE REBOOT TO APPLY CHANGES', output)
            self.assertIn('REBOOT REQUIRED', output)
            self.assertIn('sudo reboot', output)

    def test_cli_rebuild_json_stays_pure_and_text_prompts_only_when_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / 'lib/modules/7.3.10-arch1-1/build'
            (build / 'include/generated').mkdir(parents=True)
            (build / 'Makefile').write_text('VERSION = 7\n')
            (build / 'include/generated/utsrelease.h').write_text('#define UTS_RELEASE "7.3.10-arch1-1"\n')
            fake_info = kernel_headers.inspect_kernel_headers(
                '7.3.10-arch1-1', root=root, version='1.8', distro_family='arch'
            )

            # 1. --json mode never prints progress/banner or calls prompt_reboot
            rfd, wfd = os.pipe()
            os.close(wfd)
            stdout = io.StringIO()
            with patch.object(cli.os, 'geteuid', return_value=0), \
                 patch.object(kernel_build, 'maintenance_lock', return_value=rfd), \
                 patch.object(kernel_build, 'trusted_directory'), \
                 patch.object(kernel_headers, 'inspect_kernel_headers', return_value=fake_info), \
                 patch.object(kernel_build, 'prepare', return_value={'state': 'prepared', 'built_now': True}), \
                 patch.object(terminal_ui, 'prompt_reboot') as prompt_mock, \
                 patch('sys.stdout', stdout):
                rc = cli.main(['rebuild', '--kernel', '7.3.10-arch1-1', '--json'])
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload['success'])
            prompt_mock.assert_not_called()

            # 2. Text mode with built_now=True shows progress + banner and calls prompt_reboot
            rfd, wfd = os.pipe()
            os.close(wfd)
            stdout = io.StringIO()
            with patch.object(cli.os, 'geteuid', return_value=0), \
                 patch.object(kernel_build, 'maintenance_lock', return_value=rfd), \
                 patch.object(kernel_build, 'trusted_directory'), \
                 patch.object(kernel_headers, 'inspect_kernel_headers', return_value=fake_info), \
                 patch.object(kernel_build, 'prepare', return_value={'state': 'prepared', 'built_now': True}), \
                 patch.object(terminal_ui, 'prompt_reboot', return_value='skipped') as prompt_mock, \
                 patch('sys.stdout', stdout):
                rc = cli.main(['rebuild', '--kernel', '7.3.10-arch1-1'])
            self.assertEqual(rc, 0)
            out = stdout.getvalue()
            self.assertIn('100%', out)
            self.assertIn('REBOOT REQUIRED', out)
            prompt_mock.assert_called_once()

            # 3. Text mode with built_now=False does NOT print banner or call prompt_reboot
            rfd, wfd = os.pipe()
            os.close(wfd)
            stdout = io.StringIO()
            with patch.object(cli.os, 'geteuid', return_value=0), \
                 patch.object(kernel_build, 'maintenance_lock', return_value=rfd), \
                 patch.object(kernel_build, 'trusted_directory'), \
                 patch.object(kernel_headers, 'inspect_kernel_headers', return_value=fake_info), \
                 patch.object(kernel_build, 'prepare', return_value={'state': 'prepared', 'built_now': False}), \
                 patch.object(terminal_ui, 'prompt_reboot') as prompt_mock, \
                 patch('sys.stdout', stdout):
                rc = cli.main(['rebuild', '--kernel', '7.3.10-arch1-1'])
            self.assertEqual(rc, 0)
            self.assertNotIn('REBOOT REQUIRED', stdout.getvalue())
            prompt_mock.assert_not_called()

    def test_kernel_build_run_with_progress_streams_dkms_stages_and_handles_timeout(self):
        buf = io.StringIO()
        with terminal_ui.BuildProgress('Test DKMS run', stream=buf) as prog:
            out = kernel_build._run_with_progress(
                (sys.executable, '-c', 'print("Cleaning build area..."); print("Building module:"); print("Signing module")'),
                timeout=10,
                progress=prog,
            )
            self.assertIn('Building module:', out)
        text = buf.getvalue()
        self.assertIn('Cleaning DKMS build area', text)
        self.assertIn('Compiling kernel module via DKMS', text)
        self.assertIn('Signing monitorize_vkms kernel module', text)

        with terminal_ui.BuildProgress('Timeout test', stream=io.StringIO()) as prog:
            with self.assertRaisesRegex(RuntimeError, 'Command timed out'):
                kernel_build._run_with_progress(
                    (sys.executable, '-c', 'import time; time.sleep(5)'),
                    timeout=0.3,
                    progress=prog,
                )

    def test_install_sh_reboot_notice_box_is_aligned_and_prompt_skips_when_managed(self):
        source = (ROOT / 'install.sh').read_text(encoding='utf-8')
        self.assertIn('prompt_reboot_if_interactive', source)
        match = re.search(r'^print_reboot_notice\(\) \{\n.*?^\}', source, re.M | re.S)
        self.assertIsNotNone(match)
        res = subprocess.run(
            ['bash', '-c', f'set -euo pipefail\n{match.group()}\nprint_reboot_notice\n'],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        box_lines = [line for line in res.stdout.splitlines() if line.strip()]
        self.assertEqual(len({len(line) for line in box_lines}), 1, f'Misaligned install.sh box:\n{res.stdout}')

        prompt_match = re.search(r'^prompt_reboot_if_interactive\(\) \{\n.*?^\}', source, re.M | re.S)
        self.assertIsNotNone(prompt_match)
        res2 = subprocess.run(
            ['bash', '-c', f'set -euo pipefail\nMANAGED_UPDATE=1\nREPOSITORY_DIR=/nonexistent\n{prompt_match.group()}\nprompt_reboot_if_interactive\n'],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)


if __name__ == '__main__':
    unittest.main()
