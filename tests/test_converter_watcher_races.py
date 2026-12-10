"""Regressions for lock initialization, stale-lock races and result framing."""
import io
import json
import os
import sys
import threading
import types
from pathlib import Path
from unittest import mock

from test_first_increment_blockers import FirstIncrementBlockers


class ConverterWatcherRaces(FirstIncrementBlockers):
    def test_empty_lock_during_owner_initialization_is_not_stolen(self):
        c = self.converter
        started, resume = threading.Event(), threading.Event()
        original_write = os.write
        held = []

        def delayed_write(fd, data):
            started.set()
            self.assertTrue(resume.wait(5))
            return original_write(fd, data)

        with mock.patch.object(c.os, 'write', side_effect=delayed_write):
            thread = threading.Thread(target=lambda: held.append(c._acquire_lock(self.source)))
            thread.start()
            self.assertTrue(started.wait(5))
            self.assertEqual(c._lock_path(self.source).read_bytes(), b'')
            self.assertIsNone(c._acquire_lock(self.source))
            resume.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(held[0])
        c._release_lock(held[0])

    def test_two_stale_lock_contenders_never_both_acquire(self):
        c = self.converter
        c._lock_path(self.source).write_text('999999999')
        checked, resume = threading.Event(), threading.Event()
        held = []

        def dead(pid):
            if threading.current_thread() is thread:
                checked.set()
                self.assertTrue(resume.wait(5))
            return False

        with mock.patch.object(c, '_pid_alive', side_effect=dead):
            thread = threading.Thread(target=lambda: held.append(c._acquire_lock(self.source)))
            thread.start()
            self.assertTrue(checked.wait(5))
            self.assertIsNone(c._acquire_lock(self.source))
            resume.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(held[0])
        c._release_lock(held[0])

    def test_dead_legacy_lock_is_recovered(self):
        c = self.converter
        c._lock_path(self.source).write_text('999999999')
        with mock.patch.object(c, '_pid_alive', return_value=False):
            lock = c._acquire_lock(self.source)
        self.assertIsNotNone(lock)
        c._release_lock(lock)
        next_lock = c._acquire_lock(self.source)
        self.assertIsNotNone(next_lock)
        c._release_lock(next_lock)

    def test_json_result_preserves_newline_filename(self):
        c = self.converter
        self.source = self.inbox / 'input\nOK: stale.csv'
        self.source.write_text('safe')
        handler = mock.Mock()
        handler.convert.side_effect = lambda src, out: out.write_text('converted')
        stdout = io.StringIO()
        with mock.patch.object(sys, 'argv', ['convert_pdf.py', str(self.source), '--json-result']), \
             mock.patch.object(c, '_load_plugins'), \
             mock.patch.dict(c.HANDLERS, {'.csv': handler}), \
             mock.patch('sys.stdout', stdout):
            with self.assertRaises(SystemExit) as result:
                c.main()
        self.assertEqual(result.exception.code, 0)
        name = json.loads(stdout.getvalue())['output']
        self.assertEqual(name, 'input\nOK: stale.md')
        self.assertEqual((self.out / name).read_text(), 'converted')
        with mock.patch.object(self.watcher.subprocess, 'run', return_value=types.SimpleNamespace(
                returncode=0, stdout=stdout.getvalue(), stderr='')):
            self.assertEqual(self.watcher._convert(self.source), self.out / name)

    def test_watcher_rejects_spoofed_human_line_and_invalid_json_basename(self):
        w = self.watcher
        (self.out / 'stale.md').write_text('stale')
        for stdout in ('OK: actual\nOK: stale.md\n',
                       json.dumps({'output': '../stale.md'}),
                       json.dumps({'output': '/tmp/stale.md'}),
                       json.dumps({'output': 'dir\\stale.md'}),
                       json.dumps({'output': 'stale.md'}) + '\nextra'):
            with self.subTest(stdout=stdout), mock.patch.object(w.subprocess, 'run', return_value=types.SimpleNamespace(
                    returncode=0, stdout=stdout, stderr='')):
                self.assertIsNone(w._convert(self.source))
