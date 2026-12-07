# SPDX-License-Identifier: GPL-2.0-only
"""Render bounded terminal progress independently of diagnostic capture."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import re
import time
import unicodedata

import app_logging

_FILE = ContextVar('clipfittt_progress_file', default=None)
_QUEUE = ContextVar('clipfittt_progress_queue', default=(1, 1))
LABELS = {
    'probe': '读取媒体信息', 'encode': '编码中', 'remux': '重新封装 MP4',
    'mux': '整理 MP4 文件', 'validate': '检查输出视频',
    'save': '保存到源目录', 'verify': '校验大小与 SHA-256',
}


def cell_width(text):
    """Count terminal cells, treating combining marks as zero-width."""
    return sum(0 if unicodedata.combining(c) else
               2 if unicodedata.east_asian_width(c) in 'WF' else 1
               for c in text)


def clipped(text, columns):
    """Remove terminal controls and fit text without splitting wide cells."""
    clean = ''.join(c for c in str(text)
                    if not unicodedata.category(c).startswith('C'))
    result, used = [], 0
    for char in clean:
        width = cell_width(char)
        if used + width > columns:
            break
        result.append(char)
        used += width
    return ''.join(result)


def finite(value, minimum=0):
    """Accept finite numeric protocol values, including numeric strings."""
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= minimum else None
    except (ValueError, TypeError, OverflowError):
        return None


@contextmanager
def queue_item(index, total):
    """Attach file-queue position without changing the compression API."""
    token = _QUEUE.set((index, total))
    try:
        yield
    finally:
        _QUEUE.reset(token)


@contextmanager
def file_scope(source):
    """Own display state for one input; never retain state across files."""
    token = _FILE.set({'name': Path(source).name, 'queue': _QUEUE.get(),
                       'attempt': 0})
    try:
        yield
    finally:
        _FILE.reset(token)


def set_attempt(attempt):
    """Show the current bitrate attempt without implying all four must run."""
    file = _FILE.get()
    if file is not None:
        file['attempt'] = attempt


class Phase:
    """Refresh one four-line terminal region, or emit plain phase messages.

    The owning phase must end before ordinary console messages are printed.
    Every visual write bypasses ConsoleCapture. Only phase transitions enter
    the structured log; percentages, filenames, and ANSI frames do not.
    """

    def __init__(self, name):
        """Bind to the current file and retain no output transcript."""
        self.file = _FILE.get()
        self.name = name
        self.fraction = self.rate = self.eta = None
        self.pass_index = self.pass_count = None
        self.bytes_done = self.bytes_total = None
        self.rows = 0
        self.widths = []
        self.last = 0
        self.transition = None

    def update(self, **values):
        """Update valid state; a renderer failure must never fail media."""
        try:
            for key in ('fraction', 'rate', 'eta', 'pass_index', 'pass_count',
                        'bytes_done', 'bytes_total'):
                if key in values:
                    setattr(self, key, finite(values[key]))
            if values.get('name') in LABELS:
                self.name = values['name']
            if self.fraction is not None:
                self.fraction = min(1, self.fraction)
            self.draw()
        except Exception:
            pass

    def draw(self):
        """Keep frames within current terminal geometry and throttle to 5 Hz."""
        if self.file is None:
            return
        transition = (self.name, self.pass_index, self.pass_count)
        changed = transition != self.transition
        if changed:
            self.transition = transition
            app_logging.event(
                'progress_phase', category='publish' if self.name in
                ('save', 'verify') else 'encode', level='info',
                phase=self.name, pass_index=self.pass_index or 0,
                pass_count=self.pass_count or 0)
        console = app_logging.display_stream()
        try:
            size = os.get_terminal_size(console.fileno())
            interactive = (console.isatty() and os.environ.get('TERM') != 'dumb'
                           and size.columns >= 30 and size.lines >= 6)
        except (AttributeError, OSError, ValueError):
            interactive, size = False, None
        label = LABELS[self.name]
        if self.name == 'encode' and self.pass_index and self.pass_count:
            label = f'编码第 {int(self.pass_index)}/{int(self.pass_count)} 遍'
        if not interactive:
            self.clear()
            if changed:
                index, total = self.file['queue']
                app_logging.display_write(f'文件 {index}/{total} · {label}\n')
            return
        now = time.monotonic()
        if not changed and now - self.last < .2:
            return
        self.last = now
        # Clear using carriage returns, not saved cursor columns. Reserve a
        # column to avoid automatic wrapping at the terminal's right edge.
        self.clear()
        columns = size.columns - 1
        index, total = self.file['queue']
        title = f'ClipFitTT · 文件 {index}/{total}'
        if self.file['attempt']:
            title += f' · 第 {self.file["attempt"]} 次编码'
        percentage = ('处理中' if self.fraction is None else
                      f'{self.fraction * 100:.1f}%')
        bar_size = max(4, min(36, columns - cell_width(percentage) - 3))
        filled = round(bar_size * (self.fraction or 0))
        bar = ('━' * filled + '─' * (bar_size - filled)
               if self.fraction is not None else '·' * bar_size)
        details = label
        if self.bytes_done is not None and self.bytes_total:
            details += f' · {self.bytes_done / 1e6:.1f}/{self.bytes_total / 1e6:.1f} MB'
        elif self.rate:
            details += f' · {self.rate:.0f} fps'
        if self.eta is not None:
            seconds = int(self.eta)
            details += f' · ETA {seconds // 60:02d}:{seconds % 60:02d}'
        lines = [title, self.file['name'], bar + ' ' + percentage, details]
        lines = [clipped(line, columns) for line in lines]
        # A separate screen channel keeps controls out of failure buffers.
        use_color = 'NO_COLOR' not in os.environ
        decorated = [
            '\x1b[36m' + line + '\x1b[0m' if use_color and index in (0, 2)
            else line for index, line in enumerate(lines)]
        text = '\r' + '\n'.join('\x1b[2K' + line for line in decorated)
        if app_logging.display_write(text):
            self.rows = len(lines)
            self.widths = [cell_width(line) for line in lines]

    def clear(self):
        """Erase the live region without adding blank lines to the history."""
        if not self.rows:
            return
        rows = self.rows
        try:
            columns = os.get_terminal_size(app_logging.display_stream().fileno()).columns
            rows = sum(max(1, (width + columns - 1) // columns)
                       for width in self.widths)
        except (AttributeError, OSError, ValueError, ZeroDivisionError):
            pass
        text = '\r\x1b[2K'
        for _ in range(rows - 1):
            text += '\x1b[1A\r\x1b[2K'
        app_logging.display_write(text)
        self.rows = 0

    def advance(self, amount):
        """Report cumulative file I/O while preserving the wrapped operation."""
        self.bytes_done = (self.bytes_done or 0) + amount
        self.update(bytes_done=self.bytes_done, bytes_total=self.bytes_total,
                    fraction=self.bytes_done / self.bytes_total
                    if self.bytes_total else None)

    def monitor(self, handle, total):
        """Wrap reads/writes for copy/hash progress without owning the file."""
        self.bytes_total = total
        done = self.bytes_done or 0
        self.update(fraction=done / total if total else None,
                    bytes_done=done, bytes_total=total)
        return MonitoredIO(handle, self)


class MonitoredIO:
    """Delegate file semantics and count only successfully transferred bytes."""

    def __init__(self, handle, phase):
        """Retain caller-owned file and progress state."""
        self.handle, self.phase = handle, phase

    def __getattr__(self, name):
        """Expose readable(), fileno(), and other original file operations."""
        return getattr(self.handle, name)

    def write(self, data):
        """Delegate writes before updating the display."""
        written = self.handle.write(data)
        self.phase.advance(len(data) if written is None else written)
        return written

    def readinto(self, buffer):
        """Support hashlib.file_digest's bounded readinto loop."""
        amount = self.handle.readinto(buffer)
        self.phase.advance(amount or 0)
        return amount


@contextmanager
def phase(name):
    """Show one blocking processing stage and always remove its live region."""
    view = Phase(name)
    view.update()
    try:
        yield view
    finally:
        try:
            view.clear()
        except Exception:
            pass


class HandBrakeProgress:
    """Consume bounded multi-line JSON progress and retain non-progress text."""

    def __init__(self, view):
        """Start with no partial message; private title/version text is not UI."""
        self.view = view
        self.pending = None

    def __call__(self, line):
        """Return True only for recognized progress protocol lines."""
        text = line.strip()
        if text.startswith('Progress:'):
            self.pending = text[len('Progress:'):].strip()
            if not self.pending.startswith('{'):
                self.pending = None
                return False
        elif self.pending is not None:
            if text and not text.startswith(('{', '}', '[', ']', '"')):
                return False
            self.pending += text
        else:
            # Keep useful progress even when a CLI falls back to text mode.
            match = re.search(r'^Encoding: task (\d+) of (\d+), ([\d.]+) %', text)
            if not match:
                return False
            self.view.update(name='encode', pass_index=match[1],
                             pass_count=match[2],
                             fraction=float(match[3]) / 100)
            return True
        if len(self.pending) > 65536:
            self.pending = None
            return True
        try:
            data = json.loads(self.pending)
        except (ValueError, TypeError):
            return True
        self.pending = None
        state = data.get('State') if isinstance(data, dict) else None
        if state in ('WORKING', 'SEARCHING', 'PAUSED'):
            info = data.get('Working', {})
            if isinstance(info, dict):
                self.view.update(name='encode', fraction=info.get('Progress'),
                                 pass_index=info.get('Pass'),
                                 pass_count=info.get('PassCount'),
                                 rate=info.get('Rate'), eta=info.get('ETASeconds'))
        elif state == 'MUXING':
            self.view.update(name='mux', fraction=None, rate=None, eta=None)
        elif state in ('SCANNING', 'SCANDONE'):
            self.view.update(name='probe', fraction=None, rate=None, eta=None)
        return True


class FFmpegProgress:
    """Consume FFmpeg's -progress protocol without filtering diagnostic lines."""

    def __init__(self, view, duration):
        """Use source duration only to estimate stream-copy progress."""
        self.view, self.duration = view, duration

    def __call__(self, line):
        """Return False for anything outside known progress key/value records."""
        key, sep, value = line.partition('=')
        if not sep or not re.fullmatch(
                r'frame|fps|stream_\d+_\d+_q|bitrate|total_size|out_time_us|'
                r'out_time_ms|out_time|dup_frames|drop_frames|speed|progress', key):
            return False
        if key == 'out_time_us' and self.duration:
            elapsed = finite(value)
            if elapsed is not None:
                self.view.update(fraction=elapsed / 1e6 / self.duration)
        return True
