"""Terminal progress UI, reboot banner, and interactive arrow-key reboot prompt."""

from __future__ import annotations

import argparse
import contextvars
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import termios
import textwrap
import threading
import time
import tty
from typing import Callable, TextIO

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_ACTIVE_PROGRESS: contextvars.ContextVar['BuildProgress | None'] = contextvars.ContextVar(
    'monitorize_vkms_active_progress',
    default=None,
)

_SPINNER_UNICODE = ('⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏')
_SPINNER_ASCII = ('|', '/', '-', '\\')


def stream_is_tty(stream: TextIO | None) -> bool:
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def use_color(stream: TextIO | None) -> bool:
    return (
        stream_is_tty(stream)
        and os.environ.get('TERM', '') != 'dumb'
        and not os.environ.get('NO_COLOR')
    )


def use_unicode(stream: TextIO | None) -> bool:
    encoding = (getattr(stream, 'encoding', None) or '').lower()
    if encoding:
        return 'utf' in encoding
    lang = (os.environ.get('LC_ALL') or os.environ.get('LC_CTYPE') or os.environ.get('LANG') or '').lower()
    return 'utf' in lang


def is_interactive_tty(stdin: TextIO | None = None, stdout: TextIO | None = None) -> bool:
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    if os.environ.get('MONITORIZE_VKMS_NO_REBOOT_PROMPT', '').strip().lower() in ('1', 'true', 'yes'):
        return False
    if os.environ.get('DEBIAN_FRONTEND', '').strip().lower() == 'noninteractive':
        return False
    if os.environ.get('TERM', '') == 'dumb':
        return False
    return stream_is_tty(in_stream) and stream_is_tty(out_stream)


def get_active_progress() -> 'BuildProgress | None':
    return _ACTIVE_PROGRESS.get()


def _safe_write(stream: TextIO, text: str) -> None:
    try:
        stream.write(text)
        stream.flush()
    except OSError:
        pass


def _render_bar(percent: int, width: int, *, unicode_mode: bool, color: bool) -> str:
    clamped = max(0, min(100, int(percent)))
    filled = round((clamped / 100.0) * width)
    empty = max(0, width - filled)
    if unicode_mode:
        full_char, empty_char = '█', '░'
    else:
        full_char, empty_char = '#', '-'
    if color:
        return f'\033[1;36m{full_char * filled}\033[2;37m{empty_char * empty}\033[0m'
    return f'{full_char * filled}{empty_char * empty}'


class BuildProgress:
    """Live minimal progress bar + stages on TTY, clean flushed lines when non-TTY."""

    def __init__(
        self,
        title: str,
        *,
        stream: TextIO | None = None,
        bar_width: int = 20,
        refresh_interval: float = 0.12,
    ) -> None:
        self.title = title
        self.stream: TextIO = sys.stderr if stream is None else stream
        self.bar_width = max(10, int(bar_width))
        self.refresh_interval = max(0.05, float(refresh_interval))
        self.tty = stream_is_tty(self.stream) and os.environ.get('TERM', '') != 'dumb'
        self.color = use_color(self.stream)
        self.unicode = use_unicode(self.stream)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._token: contextvars.Token['BuildProgress | None'] | None = None

        self._start_time = time.monotonic()
        self._stage_start = self._start_time
        self._percent = 0
        self._stage_label = ''
        self._detail = ''
        self._frame = 0
        self._line_active = False
        self._finished = False
        self._last_plain: tuple[int, str] | None = None

    def __enter__(self) -> 'BuildProgress':
        self._start_time = time.monotonic()
        self._stage_start = self._start_time
        self._token = _ACTIVE_PROGRESS.set(self)
        if self.tty:
            if self.color:
                _safe_write(self.stream, f'\n\033[1m{self.title}\033[0m\n')
            else:
                _safe_write(self.stream, f'\n{self.title}\n')
            self._thread = threading.Thread(target=self._spin_loop, name='monitorize-vkms-progress', daemon=True)
            self._thread.start()
        else:
            _safe_write(self.stream, f'[Monitorize VKMS] {self.title}\n')
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._stop_spinner()
            with self._lock:
                if self.tty and self._line_active:
                    _safe_write(self.stream, '\r\033[2K')
                    self._line_active = False
        finally:
            if self._token is not None:
                _ACTIVE_PROGRESS.reset(self._token)
                self._token = None

    def _stop_spinner(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._thread = None

    def _spin_loop(self) -> None:
        while not self._stop_event.wait(self.refresh_interval):
            with self._lock:
                if self._finished or not self._stage_label:
                    continue
                self._frame += 1
                self._draw_tty_line_locked()

    def _format_elapsed(self, seconds: float) -> str:
        if seconds < 1.0:
            return ''
        if seconds < 60.0:
            return f' ({int(seconds)}s)'
        mins, secs = divmod(int(seconds), 60)
        return f' ({mins}m{secs:02d}s)'

    def _draw_tty_line_locked(self) -> None:
        frames = _SPINNER_UNICODE if self.unicode else _SPINNER_ASCII
        spinner = frames[self._frame % len(frames)]
        bar = _render_bar(self._percent, self.bar_width, unicode_mode=self.unicode, color=self.color)
        label = self._detail or self._stage_label
        elapsed = self._format_elapsed(time.monotonic() - self._stage_start)
        if self.color:
            line = f'\r\033[2K  \033[1;36m{spinner}\033[0m [{bar}] {self._percent:3d}%  {label}\033[2m{elapsed}\033[0m'
        else:
            line = f'\r\033[2K  {spinner} [{bar}] {self._percent:3d}%  {label}{elapsed}'
        _safe_write(self.stream, line)
        self._line_active = True

    def _complete_stage_locked(self, label: str, *, ok: bool = True) -> None:
        if not label:
            return
        elapsed = self._format_elapsed(time.monotonic() - self._stage_start)
        if self.tty:
            if self._line_active:
                _safe_write(self.stream, '\r\033[2K')
                self._line_active = False
            mark = ('✓' if ok else '✗') if self.unicode else ('OK' if ok else 'FAIL')
            if self.color:
                code = '\033[1;32m' if ok else '\033[1;31m'
                _safe_write(self.stream, f'  {code}{mark}\033[0m {label}\033[2m{elapsed}\033[0m\n')
            else:
                _safe_write(self.stream, f'  {mark} {label}{elapsed}\n')

    def step(self, percent: int, label: str) -> None:
        clamped = max(0, min(100, int(percent)))
        with self._lock:
            if self._finished:
                return
            if self.tty:
                if self._stage_label and self._stage_label != label:
                    self._complete_stage_locked(self._stage_label, ok=True)
                self._stage_label = label
                self._detail = ''
                self._stage_start = time.monotonic()
                self._percent = max(self._percent, clamped)
                self._draw_tty_line_locked()
            else:
                self._stage_label = label
                self._detail = ''
                self._percent = max(self._percent, clamped)
                key = (self._percent, label)
                if key != self._last_plain:
                    bar = _render_bar(self._percent, self.bar_width, unicode_mode=False, color=False)
                    _safe_write(self.stream, f'[Monitorize VKMS] [{bar}] {self._percent:3d}%  {label}\n')
                    self._last_plain = key

    def substatus(self, detail: str, *, percent: int | None = None) -> None:
        with self._lock:
            if self._finished:
                return
            if percent is not None:
                self._percent = max(self._percent, max(0, min(100, int(percent))))
            self._detail = detail
            if self.tty:
                self._draw_tty_line_locked()
            else:
                key = (self._percent, detail)
                if key != self._last_plain:
                    bar = _render_bar(self._percent, self.bar_width, unicode_mode=False, color=False)
                    _safe_write(self.stream, f'[Monitorize VKMS] [{bar}] {self._percent:3d}%  {detail}\n')
                    self._last_plain = key

    def finish(self, message: str, *, ok: bool = True) -> None:
        self._stop_spinner()
        with self._lock:
            if self._finished:
                return
            self._finished = True
            total = self._format_elapsed(time.monotonic() - self._start_time)
            if self.tty:
                if self._stage_label:
                    self._complete_stage_locked(self._stage_label, ok=ok)
                if ok:
                    self._percent = 100
                    bar = _render_bar(100, self.bar_width, unicode_mode=self.unicode, color=self.color)
                    if self.color:
                        _safe_write(self.stream, f'  [{bar}] \033[1;32m100%\033[0m  \033[1m{message}\033[0m\033[2m{total}\033[0m\n')
                    else:
                        _safe_write(self.stream, f'  [{bar}] 100%  {message}{total}\n')
                else:
                    if self.color:
                        _safe_write(self.stream, f'  \033[1;31m[!] {message}\033[0m\n')
                    else:
                        _safe_write(self.stream, f'  [!] {message}\n')
            else:
                if ok:
                    bar = _render_bar(100, self.bar_width, unicode_mode=False, color=False)
                    _safe_write(self.stream, f'[Monitorize VKMS] [{bar}] 100%  {message}{total}\n')
                else:
                    _safe_write(self.stream, f'[Monitorize VKMS] [!] {message}\n')


def format_reboot_banner(
    *,
    kernel: str | None = None,
    color: bool = False,
    unicode_box: bool = True,
) -> str:
    """Render a prominent boxed REBOOT REQUIRED banner (zero ANSI when color=False)."""
    inner = 64
    if unicode_box:
        tl, tr, bl, br, hz, vt = '╔', '╗', '╚', '╝', '═', '║'
    else:
        tl, tr, bl, br, hz, vt = '+', '+', '+', '+', '=', '|'

    border_c = '\033[1;93m' if color else ''
    badge_c = '\033[1;30;103m' if color else ''
    title_c = '\033[1;93m' if color else ''
    bold_c = '\033[1m' if color else ''
    cmd_c = '\033[1;96m' if color else ''
    reset = '\033[0m' if color else ''

    def box_line(visible_text: str, rendered_text: str | None = None, *, centered: bool = False) -> str:
        content = visible_text if rendered_text is None else rendered_text
        pad = max(0, inner - len(visible_text))
        if centered:
            left = pad // 2
            right = pad - left
            body = (' ' * left) + content + (' ' * right)
        else:
            body = '  ' + content + (' ' * max(0, pad - 2))
        return f'{border_c}{vt}{reset}{body}{border_c}{vt}{reset}'

    headline = '  [!]  PLEASE REBOOT TO APPLY CHANGES  [!]  '
    subhead = 'REBOOT REQUIRED'

    lines = [
        '',
        f'{border_c}{tl}{hz * inner}{tr}{reset}',
        box_line(''),
        box_line(headline, f'{badge_c}{headline}{reset}', centered=True),
        box_line(subhead, f'{title_c}{subhead}{reset}', centered=True),
        box_line(''),
    ]

    if kernel:
        intro = f'Monitorize VKMS was built and installed for kernel {kernel}.'
    else:
        intro = 'Monitorize VKMS was built and installed.'
    for wrapped in textwrap.wrap(intro, width=inner - 4):
        lines.append(box_line(wrapped, f'{bold_c}{wrapped}{reset}'))

    detail = 'Reboot your system to load monitorize_vkms and activate virtual displays.'
    for wrapped in textwrap.wrap(detail, width=inner - 4):
        lines.append(box_line(wrapped))

    lines.append(box_line(''))
    cmd_visible = 'Run:  sudo reboot'
    cmd_rendered = f'{bold_c}Run:{reset}  {cmd_c}sudo reboot{reset}'
    lines.append(box_line(cmd_visible, cmd_rendered))
    lines.append(box_line(''))
    lines.append(f'{border_c}{bl}{hz * inner}{br}{reset}')
    lines.append('')
    return '\n'.join(lines)


def print_reboot_banner(stream: TextIO | None = None, *, kernel: str | None = None) -> None:
    target = sys.stdout if stream is None else stream
    banner = format_reboot_banner(
        kernel=kernel,
        color=use_color(target),
        unicode_box=use_unicode(target),
    )
    _safe_write(target, banner + '\n')


def _read_key_from_fd(fd: int) -> str:
    """Read a single logical keypress from a raw/cbreak file descriptor."""
    first = os.read(fd, 1)
    if not first:
        return 'eof'
    if first in (b'\r', b'\n'):
        return 'enter'
    if first == b'\x03':
        return 'ctrl_c'
    if first == b'\x04':
        return 'eof'
    if first == b'\t':
        return 'next'
    if first in (b'y', b'Y'):
        return 'select_yes'
    if first in (b'n', b'N'):
        return 'select_later'
    if first in (b'q', b'Q'):
        return 'cancel'
    if first in (b'k', b'K', b'h', b'H'):
        return 'prev'
    if first in (b'j', b'J', b'l', b'L'):
        return 'next'
    if first == b'\x1b':
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            return 'cancel'
        second = os.read(fd, 1)
        if second in (b'[', b'O'):
            ready2, _, _ = select.select([fd], [], [], 0.05)
            if not ready2:
                return 'unknown'
            third = os.read(fd, 1)
            if third in (b'A', b'D'):
                return 'prev'
            if third in (b'B', b'C'):
                return 'next'
            # Consume any trailing CSI parameter bytes (e.g. modified arrows) cleanly.
            while third and third not in b'~ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz':
                ready_more, _, _ = select.select([fd], [], [], 0.02)
                if not ready_more:
                    break
                third = os.read(fd, 1)
            return 'unknown'
        return 'unknown'
    return 'unknown'


def choose_reboot_option(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    default_index: int = 1,
) -> str:
    """Interactive arrow-key selector for 'Reboot now? [Yes / Later]'.

    Returns 'yes', 'later', or 'skipped' (when stdin/stdout are not interactive TTYs).
    """
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    if not is_interactive_tty(in_stream, out_stream):
        return 'skipped'

    color = use_color(out_stream)
    unicode_mode = use_unicode(out_stream)
    options = (
        ('yes', 'Yes', 'Reboot now'),
        ('later', 'Later', 'I will reboot manually (sudo reboot)'),
    )
    selected = 0 if default_index == 0 else 1
    try:
        fd = in_stream.fileno()
        old_attrs = termios.tcgetattr(fd)
    except (AttributeError, OSError, ValueError, termios.error):
        return 'skipped'

    def render_options(initial: bool) -> None:
        if not initial:
            _safe_write(out_stream, f'\033[{len(options)}A\r')
        pointer = '❯' if unicode_mode else '>'
        dash = '—' if unicode_mode else '-'
        for idx, (_key, title, desc) in enumerate(options):
            active = idx == selected
            if active:
                if color:
                    line = f'\033[2K  \033[1;30;103m {pointer} {title:<5} \033[0m  \033[1m{dash} {desc}\033[0m\n'
                else:
                    line = f'\033[2K  {pointer} [{title}] {dash} {desc}\n'
            else:
                if color:
                    line = f'\033[2K    \033[2m{title:<5}\033[0m    \033[2m{dash} {desc}\033[0m\n'
                else:
                    line = f'\033[2K     {title:<5}  {dash} {desc}\n'
            _safe_write(out_stream, line)

    try:
        tty.setcbreak(fd)
        # Disable echo and ISIG so escape sequences never echo and Ctrl+C is
        # handled cleanly as byte 0x03 with guaranteed terminal restoration.
        new_attrs = termios.tcgetattr(fd)
        new_attrs[3] &= ~(termios.ECHO | termios.ISIG)
        termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)

        hint = '↑/↓ or ←/→ to move, Enter to select' if unicode_mode else 'Arrow keys to move, Enter to select'
        if color:
            _safe_write(out_stream, f'\033[1;93mReboot now?\033[0m \033[2m({hint})\033[0m\n')
        else:
            _safe_write(out_stream, f'Reboot now? ({hint})\n')
        _safe_write(out_stream, '\033[?25l')
        render_options(initial=True)

        while True:
            key = _read_key_from_fd(fd)
            if key == 'prev':
                selected = (selected - 1) % len(options)
                render_options(initial=False)
            elif key == 'next':
                selected = (selected + 1) % len(options)
                render_options(initial=False)
            elif key == 'select_yes':
                selected = 0
                render_options(initial=False)
            elif key == 'select_later':
                selected = 1
                render_options(initial=False)
            elif key == 'enter':
                return options[selected][0]
            elif key in ('cancel', 'ctrl_c', 'eof'):
                selected = 1
                render_options(initial=False)
                return 'later'
    except KeyboardInterrupt:
        return 'later'
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        except termios.error:
            pass
        _safe_write(out_stream, '\033[?25h')


def prompt_reboot(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    execute_reboot: bool = True,
    reboot_runner: Callable[[list[str]], object] | None = None,
    default_index: int = 1,
) -> str:
    """Prompt interactively to reboot and invoke reboot when confirmed."""
    out_stream = sys.stdout if stdout is None else stdout
    choice = choose_reboot_option(stdin, out_stream, default_index=default_index)
    if choice == 'skipped':
        return 'skipped'

    color = use_color(out_stream)
    if choice == 'later':
        if color:
            _safe_write(out_stream, '\n\033[1;33mSkipping reboot.\033[0m Run \033[1;96msudo reboot\033[0m when ready to activate Monitorize VKMS.\n')
        else:
            _safe_write(out_stream, '\nSkipping reboot. Run "sudo reboot" when ready to activate Monitorize VKMS.\n')
        return 'later'

    if color:
        _safe_write(out_stream, '\n\033[1;32mRebooting system now...\033[0m\n')
    else:
        _safe_write(out_stream, '\nRebooting system now...\n')

    if execute_reboot:
        cmd = ['systemctl', 'reboot'] if shutil.which('systemctl') else ['reboot']
        runner = reboot_runner or (lambda args: subprocess.run(args, check=True))
        runner(cmd)
    return 'yes'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    p_banner = sub.add_parser('reboot-banner', help='Print the prominent reboot-required banner')
    p_banner.add_argument('--kernel', default=None)

    p_prompt = sub.add_parser('prompt-reboot', help='Prompt interactively to reboot now or later')
    p_prompt.add_argument('--dry-run', action='store_true', help='Do not actually invoke reboot when Yes is selected')

    args = parser.parse_args(argv)
    if args.command == 'reboot-banner':
        print_reboot_banner(sys.stdout, kernel=args.kernel)
        return 0
    if args.command == 'prompt-reboot':
        prompt_reboot(execute_reboot=not args.dry_run)
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
