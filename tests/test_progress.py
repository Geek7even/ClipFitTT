# SPDX-License-Identifier: GPL-2.0-only
"""Cover progress protocols, terminal geometry, and diagnostic isolation."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_logging
import progress_ui


class Terminal(io.StringIO):
    """Supply a test terminal without changing the user's real terminal."""

    def fileno(self):
        return 123

    def isatty(self):
        return True


class ProgressTests(unittest.TestCase):
    """Test presentation separately from actual encoder success."""

    def setUp(self):
        """Keep task files disposable and terminal dimensions deterministic."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        version = (Path(__file__).resolve().parents[1] / 'VERSION').read_text()
        (self.root / 'VERSION').write_text(version)
        self.screen = Terminal()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(app_logging, 'NativeBackend', side_effect=OSError).start()
        mock.patch.object(progress_ui.os, 'get_terminal_size',
                          return_value=os.terminal_size((50, 20))).start()
        mock.patch.dict(os.environ, {'TERM': 'xterm-256color'}).start()

    def test_narrow_chinese_panel_fits_and_clears_on_exception(self):
        with contextlib.redirect_stdout(self.screen):
            with self.assertRaisesRegex(RuntimeError, 'original failure'):
                with progress_ui.queue_item(2, 3), progress_ui.file_scope('测试' * 40 + '.mov'):
                    with progress_ui.phase('encode') as view:
                        view.update(fraction=.624, pass_index=2, pass_count=2)
                        raise RuntimeError('original failure')
        text = self.screen.getvalue()
        self.assertIn('文件 2/3', text)
        self.assertIn('62.4%', text)
        self.assertTrue(text.endswith('\r\x1b[2K'))
        plain = re.sub(r'\x1b\[[\d;]*[A-Za-z]', '', text)
        for frame in plain.split('\r'):
            for line in frame.splitlines():
                self.assertLessEqual(progress_ui.cell_width(line), 49)
        self.assertIsNone(progress_ui._FILE.get())

    def test_redirected_or_tiny_terminal_uses_plain_phase_records(self):
        for columns, rows in ((25, 20), (80, 4)):
            console = Terminal()
            with mock.patch.object(progress_ui.os, 'get_terminal_size',
                                   return_value=os.terminal_size((columns, rows))):
                with contextlib.redirect_stdout(console), progress_ui.file_scope('sample.mov'):
                    with progress_ui.phase('encode') as view:
                        for i in range(100):
                            view.update(fraction=i / 100, pass_index=1, pass_count=2)
            self.assertNotIn('\x1b', console.getvalue())
            self.assertLessEqual(len(console.getvalue().splitlines()), 2)

    def test_control_characters_in_names_cannot_control_terminal(self):
        value = progress_ui.clipped('file\x1b[2J\r\nname.mov', 80)
        self.assertNotIn('\x1b', value)
        self.assertNotIn('\n', value)
        self.assertNotIn('\r', value)
        self.assertEqual(progress_ui.cell_width('中a\u0301'), 3)

    def test_resize_accounts_for_rewrapped_previous_rows(self):
        with contextlib.redirect_stdout(self.screen), progress_ui.file_scope('x' * 80):
            with progress_ui.phase('encode') as view:
                with mock.patch.object(progress_ui.os, 'get_terminal_size',
                                       return_value=os.terminal_size((30, 20))):
                    view.clear()
        # Old long rows may now occupy more physical terminal rows.
        self.assertGreaterEqual(self.screen.getvalue().count('\x1b[1A'), 4)

    def test_json_passes_and_unknown_states_do_not_fake_completion(self):
        view = mock.Mock()
        parser = progress_ui.HandBrakeProgress(view)
        record = {'State': 'WORKING', 'Working': {
            'Progress': .42, 'Pass': 2, 'PassCount': 2, 'Rate': 185,
            'ETASeconds': 38}}
        message = 'Progress: ' + json.dumps(record, indent=2)
        self.assertTrue(all(parser(line) for line in message.splitlines()))
        self.assertEqual(view.update.call_args.kwargs['fraction'], .42)
        self.assertEqual(view.update.call_args.kwargs['pass_index'], 2)
        parser('Progress: {"State":"MUXING"}')
        self.assertIsNone(view.update.call_args.kwargs['fraction'])
        self.assertEqual(view.update.call_args.kwargs['name'], 'mux')
        self.assertFalse(parser('Encoding: failed to open output'))
        self.assertFalse(parser('Progress: encoder reported an unexpected error'))
        self.assertFalse(parser('unexpected encoder warning'))

    def test_malformed_or_large_json_stays_bounded_and_can_recover(self):
        view = mock.Mock()
        parser = progress_ui.HandBrakeProgress(view)
        parser('Progress: {')
        for _ in range(100):
            parser('"' + 'x' * 1000)
            self.assertLessEqual(len(parser.pending or ''), 65536)
        self.assertFalse(parser('useful warning outside JSON'))
        parser('Progress: {"State":"WORKING","Working":{"Progress":0.5}}')
        self.assertEqual(view.update.call_args.kwargs['fraction'], .5)

    def test_ffmpeg_filters_only_known_records(self):
        view = mock.Mock()
        parser = progress_ui.FFmpegProgress(view, 10)
        self.assertTrue(parser('out_time_us=5000000'))
        view.update.assert_called_with(fraction=.5)
        self.assertTrue(parser('progress=end'))
        self.assertFalse(parser('error=actual diagnostic'))
        self.assertFalse(parser('muxer warning'))

    def test_display_frames_never_enter_failure_file(self):
        with contextlib.redirect_stdout(self.screen), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'expected error'):
                with app_logging.task_scope(self.root) as task, progress_ui.file_scope('PRIVATE_NAME.mov'):
                    print('USEFUL_DIAGNOSTIC')
                    with progress_ui.phase('encode') as view:
                        view.update(fraction=.5, pass_index=1, pass_count=2)
                    raise RuntimeError('expected error')
        text = task.path.read_text()
        self.assertIn('USEFUL_DIAGNOSTIC', text)
        self.assertIn('expected error', text)
        self.assertIn('progress_phase', text)
        self.assertNotIn('PRIVATE_NAME', text)
        self.assertNotIn('\x1b', text)
        self.assertNotIn('50.0%', text)
        self.assertLessEqual(task.path.stat().st_size, app_logging.MAX_FILE_BYTES)
        self.assertEqual(task.path.stat().st_mode & 0o777, 0o600)

    def test_protocol_flood_retains_stdout_warning_and_stderr_error(self):
        script = (
            'import os,sys\n'
            'for _ in range(2000):\n'
            ' os.write(1,b\'Progress: {"State":"WORKING","Working":{"Progress":0.5}}\\n\')\n'
            'os.write(1,b"IMPORTANT_STDOUT_WARNING\\n")\n'
            'os.write(2,b"IMPORTANT_STDERR_FAILURE\\n")\n'
            'sys.exit(7)\n')
        with contextlib.redirect_stdout(self.screen), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                with app_logging.task_scope(self.root) as task, progress_ui.file_scope('sample.mov'):
                    with progress_ui.phase('encode') as view:
                        code = app_logging.run_process(
                            [sys.executable, '-c', script], task, tool='HandBrakeCLI',
                            progress=progress_ui.HandBrakeProgress(view))
                    self.assertEqual(code, 7)
                    raise RuntimeError('encoder failed')
        text = task.path.read_text()
        self.assertIn('IMPORTANT_STDOUT_WARNING', text)
        self.assertIn('IMPORTANT_STDERR_FAILURE', text)
        # The command is recorded once, but 2,000 progress frames are not.
        self.assertLess(text.count('Progress:'), 3)
        self.assertNotIn('\x1b', text)
        self.assertLess(len(text), 20000)

    def test_consumer_failure_retains_unexpected_stdout(self):
        task = app_logging.TaskLog(self.root, 'process')
        def broken(line):
            raise ValueError('UI unavailable')
        code = app_logging.run_process(
            [sys.executable, '-c', 'print("IMPORTANT_NO_NEWLINE",end="")'],
            task, tool='HandBrakeCLI', progress=broken)
        self.assertEqual(code, 0)
        self.assertIn('IMPORTANT_NO_NEWLINE', task.diagnostics.text())
        self.assertFalse(task.failed)

    def test_copy_and_hash_monitors_preserve_content_and_combined_progress(self):
        source = self.root / 'source'
        target = self.root / 'target'
        data = b'file data' * 100000
        source.write_bytes(data)
        with progress_ui.phase('save') as view:
            with source.open('rb') as first, target.open('wb') as second:
                shutil.copyfileobj(first, view.monitor(second, len(data)), length=1024)
            self.assertEqual(view.bytes_done, len(data))
        with progress_ui.phase('verify') as view:
            with source.open('rb') as first, target.open('rb') as second:
                left = hashlib.file_digest(view.monitor(first, len(data) * 2), 'sha256').digest()
                right = hashlib.file_digest(view.monitor(second, len(data) * 2), 'sha256').digest()
            self.assertEqual(left, right)
            self.assertEqual(view.bytes_done, len(data) * 2)
            self.assertEqual(view.fraction, 1)
        self.assertEqual(target.read_bytes(), data)

    def test_closed_terminal_does_not_change_task_result(self):
        self.screen.close()
        with contextlib.redirect_stdout(self.screen), progress_ui.file_scope('sample.mov'):
            with progress_ui.phase('encode') as view:
                view.update(fraction=.5)

    def test_live_cancellation_reaps_child_and_preserves_failure_diagnostics(self):
        children = []
        popen = subprocess.Popen
        def launch(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child
        selector = (app_logging.selectors.KqueueSelector if sys.platform == 'darwin'
                    else app_logging.selectors.EpollSelector)
        with contextlib.redirect_stdout(self.screen), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                with app_logging.task_scope(self.root) as task, progress_ui.file_scope('sample.mov'):
                    with progress_ui.phase('encode') as view:
                        with mock.patch.object(app_logging.subprocess, 'Popen', side_effect=launch), \
                                mock.patch.object(selector, 'select', side_effect=KeyboardInterrupt):
                            app_logging.run_process(
                                [sys.executable, '-c', 'import time; time.sleep(30)'],
                                task, tool='HandBrakeCLI',
                                progress=progress_ui.HandBrakeProgress(view))
        self.assertIsNotNone(children[0].returncode)
        self.assertEqual(view.rows, 0)
        self.assertIn('KeyboardInterrupt', task.path.read_text())
        self.assertNotIn('\x1b', task.path.read_text())

    def test_native_events_remain_coarse_and_do_not_publish_names(self):
        backend = mock.Mock()
        with mock.patch.object(app_logging, 'NativeBackend', return_value=backend):
            with contextlib.redirect_stdout(self.screen):
                with app_logging.task_scope(self.root) as task, progress_ui.file_scope('PRIVATE_NAME.mov'):
                    with progress_ui.phase('encode') as view:
                        for i in range(200):
                            view.update(fraction=i / 200, pass_index=1, pass_count=2)
        calls = backend.write.call_args_list
        phases = [call for call in calls if call.args[2] == 'progress_phase']
        self.assertEqual(len(phases), 2)
        self.assertNotIn('PRIVATE_NAME', str(calls))
        self.assertIsNone(task.path)
        self.assertFalse(task.failed)


if __name__ == '__main__':
    unittest.main()
